import errno
import fcntl
import json
import os
import stat
import subprocess
import threading
import time
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow import wal_monitor as wal
from oduflow.docker_ops import system_ops
from oduflow.errors import BusyError, PrerequisiteNotMetError
from oduflow.settings import BackupSettings, Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        base_data_dir=str(tmp_path),
        prod_enabled=True,
        backup=BackupSettings(bucket="test", access_key="a", secret_key="s"),
    )


@pytest.fixture(autouse=True)
def reset_monitors():
    from oduflow import walg

    for registry in (
        wal._monitors,
        wal._emergency,
        wal._policies,
        wal._unsettled,
        wal._on_disk,
        walg._readiness,
    ):
        registry.clear()
    yield
    for registry in (
        wal._monitors,
        wal._emergency,
        wal._policies,
        wal._unsettled,
        wal._on_disk,
        walg._readiness,
    ):
        registry.clear()


def sample(now=1000, free=10 * wal.GIB, queued=5, archived=0):
    return {
        "sampled_at": now,
        "disk_total_bytes": 100 * wal.GIB,
        "disk_free_bytes": free,
        "wal_bytes": 80 * 1024**2,
        "ready_count": queued,
        "ready_bytes": queued * 16 * 1024**2,
        "oldest_ready_seconds": 900 if queued else 0,
        "pg_status": "running",
        "archiver": {
            "archived_count": archived,
            "archive_mode": "on",
            "archive_command": "/bin/sh /opt/oduflow-bin/wal-archive.sh 120",
            "stats_reset": "epoch",
        },
    }


def test_idle_is_not_stalled(settings):
    result = wal.assess(
        settings, sample(queued=0, free=30 * wal.GIB), {"last_progress_at": 0}, [], {}
    )
    assert result["status"] == "ok"
    assert result["no_progress_seconds"] == 0


def test_pending_without_success_is_stalled_even_without_failed_count(settings):
    result = wal.assess(settings, sample(), {"last_progress_at": 0}, [], {})
    assert result["status"] == "error"
    assert "stopped making progress" in result["detail"]


def test_successful_archiving_resets_stall_clock(settings):
    previous = sample(now=985)
    previous["last_progress_at"] = 0
    result = wal.assess(settings, sample(archived=1), previous, [], {})
    assert result["last_progress_at"] == 1000
    assert result["status"] == "warn"  # old backlog is still worth showing


def test_disk_guard_uses_available_bytes_and_predicts_reserve(settings):
    history = [sample(now=940, free=16 * wal.GIB)]
    previous = {**history[0], "projected_breach": True}
    result = wal.assess(settings, sample(free=10 * wal.GIB), previous, history, {})
    assert result["critical_disk"] is True
    assert result["seconds_to_reserve"] == 80
    result = wal.assess(settings, sample(free=23 * 1024**2), None, [], {"paused": True})
    assert result["critical_disk"] is True
    assert result["status"] == "error"


def test_single_disk_burst_does_not_latch_the_whole_cluster(settings):
    # df covers the whole filesystem: a filestore copy or image pull can
    # project a breach for one sample without ever reaching the reserve.
    history = [sample(now=940, free=16 * wal.GIB)]
    burst = wal.assess(settings, sample(free=10 * wal.GIB), history[0], history, {})
    assert burst["projected_breach"] is True
    assert burst["critical_disk"] is False

    # The burst is over: the five-minute average still projects a breach, but
    # nothing is consuming the disk right now, so nothing may latch.
    calmed = wal.assess(
        settings,
        sample(now=1060, free=10 * wal.GIB),
        burst,
        history + [sample(free=10 * wal.GIB)],
        {},
    )
    assert calmed["seconds_to_reserve"] is not None
    assert calmed["projected_breach"] is False
    assert calmed["critical_disk"] is False

    # A leak that keeps consuming does latch, one sample later.
    sustained = wal.assess(
        settings,
        sample(now=1060, free=4 * wal.GIB),
        burst,
        history + [sample(free=10 * wal.GIB)],
        {},
    )
    assert sustained["critical_disk"] is True


def test_burst_projection_does_not_stop_containers(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()

    def tick(now, free):
        with (
            patch.object(wal, "sample_local", return_value=sample(now=now, free=free)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)

    tick(940, 16 * wal.GIB)
    tick(1000, 10 * wal.GIB)  # the burst itself may not latch
    assert events == []
    assert wal.state(settings)["latched"] is False

    tick(1060, 4 * wal.GIB)  # a leak that continues still stops production
    assert events == [app.name, pg.name]
    assert wal.state(settings)["latched"] is True


def test_unpersisted_restart_policies_are_not_lost_to_a_full_disk(settings):
    client, pg, app, events = containers(settings)
    with patch.object(wal, "_save", side_effect=OSError(errno.ENOSPC, "full")):
        wal.enforce_stop(client, settings, {"version": 1, "latched": True})
    assert "restart_policies" not in wal.state(settings)
    # The first pass already disabled restarts, so Docker now reports "no".
    for container in [app, pg]:
        container.attrs = {"HostConfig": {"RestartPolicy": {"Name": "no"}}}

    wal._save(settings, {"version": 1, "latched": True})
    wal.enforce_stop(client, settings, wal.state(settings))
    saved = wal.state(settings)["restart_policies"]
    assert saved == {
        app.id: {"Name": "unless-stopped"},
        pg.id: {"Name": "unless-stopped"},
    }


def test_release_restores_the_original_restart_policy(settings):
    client, pg, app, events = containers(settings)
    with patch.object(wal, "_save", side_effect=OSError(errno.ENOSPC, "full")):
        wal.enforce_stop(client, settings, {"version": 1, "latched": True})
    for container in [app, pg]:
        container.attrs = {"HostConfig": {"RestartPolicy": {"Name": "no"}}}
        container.update.reset_mock()

    wal._save(
        settings,
        {"version": 1, "latched": True, "recovering": True, "recovery_started_at": 900},
    )
    current = sample(queued=0)
    current["archiver"]["last_archived_time"] = "1970-01-01 00:16:00+00:00"
    with (
        patch.object(wal, "sample_local", return_value=current),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        patch.object(wal, "recovery_fence"),
        patch("oduflow.walg.ensure_managed_archive"),
    ):
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
    for container in [app, pg]:
        container.update.assert_called_with(restart_policy={"Name": "unless-stopped"})


def test_healthy_sample_clears_a_stale_preflight_failure(settings):
    from oduflow import walg

    client, pg, app, events = containers(settings)
    walg._readiness[settings.base_data_dir] = {
        "status": "error",
        "detail": "WAL-G storage probe timed out",
        "checked_at": time.time() - 10 * wal.STALE_AFTER,
    }
    monitor = wal._monitor(settings)
    with (
        patch.object(
            wal,
            "sample_local",
            return_value=sample(now=time.time(), queued=0, free=50 * wal.GIB),
        ),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert walg.readiness_status(settings) == {}
    assert wal.status(settings)["status"] == "ok"


def test_recent_preflight_failure_still_drives_the_status(settings):
    from oduflow import walg

    walg._readiness[settings.base_data_dir] = {
        "status": "error",
        "detail": "WAL-G storage access denied; check credentials and permissions",
        "checked_at": time.time(),
    }
    monitor = wal._monitor(settings)
    monitor.latest = {
        **sample(now=time.time(), queued=0, free=50 * wal.GIB),
        "status": "ok",
    }
    result = wal.status(settings)
    assert result["status"] == "error"
    assert "access denied" in result["detail"]
    walg._readiness.clear()


def test_oversized_queue_during_outage_allows_recovery_and_release(settings):
    client, pg, app, events = containers(settings)
    current = sample(free=50 * wal.GIB, queued=600)
    with (
        patch.object(wal, "sample_local", return_value=current),
        patch(
            "oduflow.walg.storage_status",
            return_value={"status": "error", "detail": "unreachable"},
        ),
        patch("oduflow.walg.ensure_managed_archive"),
        patch.object(wal, "recovery_fence"),
    ):
        wal.Monitor().tick(settings, client)
        assert not wal.state(settings)["latched"]
        assert not events
        # Legacy latch from an older version.
        wal._save(settings, {"version": 1, "latched": True, "recovering": True})
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
        assert not wal.state(settings)["latched"]


def test_archive_incident_repeats_and_closes_once_after_restart(settings, caplog):
    caplog.set_level("INFO", logger="oduflow")

    def tick(now, count, reachable, last=None):
        current = sample(now=now, queued=count, free=50 * wal.GIB)
        current["oldest_ready_seconds"] = 1
        if last:
            current["last_attempt"] = {"finished_at": last, "exit_code": 0}
        with (
            patch.object(wal, "sample_local", return_value=current),
            patch(
                "oduflow.walg.storage_status",
                return_value={
                    "status": "ok" if reachable else "error",
                    "detail": "storage probe",
                },
            ),
            patch("oduflow.walg.generate_segment"),
        ):
            monitor = wal.Monitor()
            monitor.tick(settings, MagicMock())
            return monitor.latest

    tick(1000, 130, True)
    tick(1015, 600, False)
    tick(1030, 600, False)
    tick(1316, 600, False)
    assert tick(1331, 0, True, 999)["archive_status"] == "warn"
    assert tick(1346, 0, True, 1345)["archive_status"] == "ok"
    tick(1361, 0, True, 1345)
    assert [
        r.levelname for r in caplog.records if "event=wal_archive_degraded" in r.message
    ] == ["WARNING", "ERROR", "ERROR"]
    assert caplog.text.count("event=wal_archive_recovered") == 1


def _incident_tick(settings, current, storage="ok", monitor=None):
    monitor = monitor or wal.Monitor()
    with (
        patch.object(wal, "sample_local", side_effect=[current]),
        patch(
            "oduflow.walg.storage_status",
            return_value={"status": storage, "detail": "storage probe"},
        ),
        patch("oduflow.walg.generate_segment") as segment,
    ):
        try:
            monitor.tick(settings, MagicMock())
        except RuntimeError:
            pass
    return monitor.latest, segment.call_count


def test_idle_cluster_generates_wal_to_close_an_incident(settings, caplog):
    caplog.set_level("INFO", logger="oduflow")

    def idle(now, **extra):
        return {**sample(now=now, queued=0, free=50 * wal.GIB), **extra}

    # A cluster without an incident never generates WAL of its own.
    assert _incident_tick(settings, idle(985))[1] == 0
    assert _incident_tick(settings, idle(1000), storage="error")[1] == 0
    latest, segments = _incident_tick(settings, idle(1015))
    assert (latest["archive_status"], segments) == ("warn", 1)
    # Across servers: bounded while waiting, retried if it got lost.
    assert _incident_tick(settings, idle(1030))[1] == 0
    assert _incident_tick(settings, idle(1315))[1] == 1
    uploaded = {"finished_at": 1316, "exit_code": 0}
    latest, segments = _incident_tick(settings, idle(1330, last_attempt=uploaded))
    assert (latest["archive_status"], segments) == ("ok", 0)
    assert "event=wal_archive_recovered" in caplog.text


def test_disk_protection_never_generates_wal(settings):
    current = sample(queued=0, free=50 * wal.GIB)
    _incident_tick(settings, current, storage="error")
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    with patch.object(wal, "enforce_stop"):
        assert _incident_tick(settings, {**current, "sampled_at": 1015})[1] == 0


def test_incident_lock_held_elsewhere_never_blocks_disk_protection(
    settings, tmp_path, caplog
):
    with (tmp_path / "wal_incident.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        latest, _ = _incident_tick(settings, sample(), storage="error")
    assert latest["archive_status"] == "error"
    assert "wal_archive_degraded" not in caplog.text
    assert "Could not record" not in caplog.text
    _incident_tick(settings, sample(), storage="error")
    assert caplog.text.count("event=wal_archive_degraded") == 1


def test_incident_is_logged_after_the_lock_is_released(settings, tmp_path):
    def log(*args):
        with (tmp_path / "wal_incident.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)

    with patch.object(wal.logger, "log", side_effect=log) as logged:
        _incident_tick(settings, sample(), storage="error")
    logged.assert_called_once()
    assert (tmp_path / "wal_incident.json").exists()


def test_incident_is_logged_when_it_cannot_be_saved(settings, caplog):
    with patch.object(wal, "_save_incident", side_effect=OSError(errno.ENOSPC, "full")):
        _incident_tick(settings, sample(), storage="error")
    assert "event=wal_archive_degraded" in caplog.text


@pytest.mark.parametrize("read_only", [False, True])
def test_unsaved_incident_is_not_logged_on_every_sample(
    settings, tmp_path, caplog, read_only
):
    caplog.set_level("INFO", logger="oduflow")
    monitor = wal.Monitor()
    if read_only:
        (tmp_path / "wal_incident.lock").mkdir()  # opening it fails

    def degraded():
        return [
            r.levelname
            for r in caplog.records
            if "event=wal_archive_degraded" in r.message
        ]

    def tick(now, storage="error", **extra):
        current = sample(now=now, queued=0, free=50 * wal.GIB)
        return _incident_tick(settings, {**current, **extra}, storage, monitor)

    with patch.object(wal, "_save_incident", side_effect=OSError(errno.ENOSPC, "full")):
        # A rising severity is still logged at once.
        tick(985, storage="ok", ready_bytes=3 * wal.GIB)
        assert degraded() == ["WARNING"]
        for now in (1000, 1015, 1030):
            tick(now)
        assert degraded() == ["WARNING", "ERROR"]
        tick(1300)
        assert degraded() == ["WARNING", "ERROR", "ERROR"]
        assert caplog.text.count("Could not record") == 1
        # Without a saved incident nothing bounds generated WAL across servers.
        assert tick(1315, storage="ok")[1] == 0
    assert tick(1330, storage="ok")[1] == 0

    # The incident only ever existed in memory, and still closes exactly once.
    uploaded = {"finished_at": 1340, "exit_code": 0}
    for now in (1345, 1360):
        tick(now, storage="ok", last_attempt=uploaded)
    assert caplog.text.count("event=wal_archive_recovered") == 1
    # Memory is a fallback: a new incident is not suppressed by the old one.
    tick(1375)
    assert len(degraded()) == 4


def test_failed_sampling_opens_an_incident(settings, caplog):
    latest, _ = _incident_tick(settings, RuntimeError("exec failed"))
    assert "event=wal_archive_degraded" in caplog.text
    assert "sampling failed" in caplog.text
    assert "sampled_at" not in latest  # never pretend the sample is fresh


@pytest.mark.parametrize("created_since", [False, True])
def test_failed_sampling_without_a_cluster_opens_no_incident(
    settings, caplog, created_since
):
    monitor = wal.Monitor()
    client = MagicMock()
    if created_since:
        client.containers.get.return_value.status = "running"
    else:
        client.containers.get.side_effect = RuntimeError("Docker is unreachable")
    for error in (docker.errors.NotFound("pg"), RuntimeError("a"), RuntimeError("b")):
        with patch.object(wal, "sample_local", side_effect=error), ExitStack() as stack:
            if isinstance(error, RuntimeError):
                stack.enter_context(pytest.raises(RuntimeError))
            monitor.tick(settings, client)
    assert monitor.latest["status"] == "error"
    assert ("wal_archive_degraded" in caplog.text) is created_since


def test_failed_sampling_right_after_startup_opens_no_incident(settings, caplog):
    monitor = wal.Monitor()
    client = MagicMock()
    client.containers.get.side_effect = RuntimeError("Docker is still starting")
    for _ in range(2):
        with pytest.raises(RuntimeError):
            monitor.tick(settings, client)
    assert monitor.latest["status"] == "error"
    assert "wal_archive_degraded" not in caplog.text
    assert not (Path(settings.base_data_dir) / "wal_incident.json").exists()


def test_storage_outage_is_not_hidden_during_the_next_probe(settings):
    monitor = wal._monitor(settings)
    seen = []

    def probe(client, current):
        seen.append(wal.status(settings)["archive_status"])
        return {"status": "error", "detail": "unreachable"}

    for _ in range(2):
        current = sample(now=time.time(), queued=0, free=50 * wal.GIB)
        with (
            patch.object(wal, "sample_local", return_value=current),
            patch("oduflow.walg.storage_status", side_effect=probe),
        ):
            monitor.tick(settings, MagicMock())
    assert seen == ["ok", "error"]  # nothing is known before the first probe


def test_refused_start_is_not_reported_as_a_disk_problem(settings):
    from oduflow import walg

    wal._monitor(settings).latest = {
        **sample(now=time.time()),
        "status": "error",
        "disk_status": "error",
        "detail": "WAL sampling failed; data may be stale",
    }
    walg._readiness[settings.base_data_dir] = {
        "status": "error",
        "detail": "archive_mode is off",
        "checked_at": time.time(),
    }
    result = wal.status(settings)
    assert result["detail"] == "archive_mode is off"
    assert "sampling failed" in result["disk_detail"]
    wal._save(settings, {"version": 1, "latched": True, "reason": "disk reserve"})
    assert wal.status(settings)["disk_detail"] == "disk reserve"


def test_failed_protective_stop_still_records_the_incident(settings, caplog):
    client, pg, app, events = containers(settings)
    app.stop.side_effect = RuntimeError("stuck app")
    monitor = wal.Monitor()
    with (
        patch.object(
            wal, "sample_local", return_value=sample(free=wal.GIB, queued=600)
        ),
        pytest.raises(PrerequisiteNotMetError, match="will retry"),
    ):
        monitor.tick(settings, client)
    assert "event=wal_archive_degraded" in caplog.text


@pytest.mark.parametrize("contents", ["", "{", "[]", "{}", '{"opened_at": "x"}'])
def test_corrupt_incident_is_rewritten_and_still_closes(
    settings, tmp_path, caplog, contents
):
    caplog.set_level("INFO", logger="oduflow")
    path = tmp_path / "wal_incident.json"
    path.write_text(contents)
    _incident_tick(settings, sample(queued=0, free=50 * wal.GIB))
    assert caplog.text.count("event=wal_archive_degraded") == 1
    assert "Could not record" not in caplog.text
    assert json.loads(path.read_text())["opened_at"] == 1000
    current = sample(now=1015, queued=0, free=50 * wal.GIB)
    current["last_attempt"] = {"finished_at": 1010, "exit_code": 0}
    _incident_tick(settings, current)
    assert "event=wal_archive_recovered" in caplog.text
    assert not path.exists()


def test_incident_survives_a_clock_set_back(settings, caplog):
    caplog.set_level("INFO", logger="oduflow")

    def idle(now, **extra):
        return {**sample(now=now, queued=0, free=50 * wal.GIB), **extra}

    _incident_tick(settings, idle(4600), storage="error")
    _, segments = _incident_tick(settings, idle(4615))
    assert segments == 1
    # Another server's slightly older sample is no reason to repeat the alert.
    _incident_tick(settings, idle(4590), storage="error")
    assert caplog.text.count("event=wal_archive_degraded") == 1

    _, segments = _incident_tick(settings, idle(1000))
    assert segments == 1
    assert caplog.text.count("event=wal_archive_degraded") == 2
    _incident_tick(settings, idle(1015))
    assert caplog.text.count("event=wal_archive_degraded") == 2
    uploaded = {"finished_at": 1020, "exit_code": 0}
    latest, _ = _incident_tick(settings, idle(1030, last_attempt=uploaded))
    assert latest["archive_status"] == "ok"
    assert "event=wal_archive_recovered" in caplog.text


def test_unprovisioned_cluster_has_no_disk_error(settings):
    monitor = wal._monitor(settings)
    with patch.object(wal, "sample_local", side_effect=docker.errors.NotFound("pg")):
        monitor.tick(settings, MagicMock())
    assert wal.status(settings)["disk_status"] == "off"


def test_container_state_follows_protective_stop_and_failed_sampling(settings):
    client, pg, app, events = containers(settings)
    pg.stop.side_effect = lambda timeout: setattr(pg, "status", "exited")
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
        monitor.tick(settings, client)
    assert monitor.latest["pg_status"] == "exited"
    with (
        patch.object(wal, "sample_local", side_effect=RuntimeError("failed")),
        pytest.raises(RuntimeError),
    ):
        monitor.tick(settings, client)
    assert "pg_status" not in monitor.latest


def test_failed_sampling_publishes_only_complete_samples(settings):
    published = []

    class Recorder(wal.Monitor):
        def __setattr__(self, name, value):
            if name == "latest":
                published.append(set(value))
            super().__setattr__(name, value)

    monitor = Recorder()
    monitor.latest = sample()
    with (
        patch.object(wal, "sample_local", side_effect=RuntimeError("failed")),
        pytest.raises(RuntimeError),
    ):
        monitor.tick(settings, MagicMock())
    # Unlocked readers copy whatever was assigned.
    assert "pg_status" not in published[-1]
    assert published[-1] == set(monitor.latest)


@pytest.mark.parametrize("queued", [130, 600])  # warning and critical size
def test_queue_size_does_not_hide_a_pause(settings, queued):
    current = sample(free=50 * wal.GIB, queued=queued)
    result = wal.assess(settings, current, None, [], {"paused": True})
    assert result["status"] == ("error" if result["critical_queue"] else "warn")
    assert "paused" in result["detail"]


def test_queue_size_does_not_hide_stalled_or_unreachable_archiving(settings):
    current = sample(free=50 * wal.GIB, queued=600)
    result = wal.assess(settings, current, {"last_progress_at": 0}, [], {})
    assert result["critical_queue"] and "stopped making progress" in result["detail"]
    latest, _ = _incident_tick(settings, current, storage="error")
    assert latest["critical_queue"] and latest["detail"] == "storage probe"


@pytest.mark.parametrize("queued", [130, 600])  # warning and critical size
def test_queue_size_does_not_hide_a_failed_upload(settings, queued):
    current = sample(free=50 * wal.GIB, queued=queued)
    current.update(oldest_ready_seconds=30, last_attempt={"exit_code": 1})
    result = wal.assess(settings, current, None, [], {})
    assert result["status"] == ("error" if result["critical_queue"] else "warn")
    assert result["detail"] == result["archive_detail"] == wal._UPLOAD_FAILED
    # Unreachable storage explains the failed upload itself.
    latest, _ = _incident_tick(settings, current, storage="error")
    assert latest["detail"] == latest["archive_detail"] == "storage probe"


@pytest.mark.parametrize(
    ("stalled_for", "oldest", "status"),
    [
        (0, 30, "warn"),
        (0, 900, "warn"),  # draining an old backlog
        (150, 150, "warn"),  # wal_warn_after
        (900, 900, "error"),  # wal_stall_after
    ],
)
@pytest.mark.parametrize("queued", [5, 130])
def test_queue_age_does_not_hide_a_failed_upload(
    settings, queued, stalled_for, oldest, status
):
    current = sample(free=50 * wal.GIB, queued=queued)
    current.update(oldest_ready_seconds=oldest, last_attempt={"exit_code": 1})
    previous = {"last_progress_at": current["sampled_at"] - stalled_for}
    result = wal.assess(settings, current, previous, [], {})
    assert result["status"] == result["archive_status"] == status
    assert result["detail"] == result["archive_detail"] == wal._UPLOAD_FAILED
    # Unreachable storage explains the failed upload itself.
    latest, _ = _incident_tick(settings, current, storage="error")
    assert latest["detail"] == latest["archive_detail"] == "storage probe"


def test_storage_error_does_not_hide_a_local_cause(settings):
    current = sample(free=50 * wal.GIB, queued=600)
    current["archiver"]["archive_command"] = "/bin/true"
    latest, _ = _incident_tick(settings, current, storage="error")
    assert "command is not active" in latest["detail"]
    assert "command is not active" in latest["archive_detail"]

    wal._save(settings, {"version": 1, "latched": False, "paused": True})
    latest, _ = _incident_tick(
        settings, sample(free=50 * wal.GIB, queued=600), storage="error"
    )
    assert "paused" in latest["detail"]


def test_storage_error_does_not_hide_disk_protection(settings):
    wal._save(
        settings,
        {"version": 1, "latched": True, "recovering": True, "reason": "disk reserve"},
    )
    with patch.object(wal, "enforce_stop"):
        latest, _ = _incident_tick(
            settings, sample(free=50 * wal.GIB, queued=600), storage="error"
        )
    assert latest["detail"] == "disk reserve"
    assert latest["archive_detail"] == "storage probe"


def test_queue_warning_is_visible_before_stop(settings):
    current = sample(free=50 * wal.GIB, queued=130)
    result = wal.assess(settings, current, None, [], {})
    assert result["status"] == "warn"
    assert "warning size" in result["detail"]
    assert result["critical_queue"] is False


@pytest.mark.parametrize("queued, status", [(5, "off"), (130, "warn"), (600, "error")])
def test_queue_size_is_reported_without_backup_configuration(settings, queued, status):
    current = sample(free=50 * wal.GIB, queued=queued)
    result = wal.assess(replace(settings, backup=None), current, None, [], {})
    assert result["status"] == status


def test_leftover_pause_does_not_hide_the_queue_without_backups(settings):
    settings = replace(settings, backup=None)
    current = sample(now=time.time(), free=50 * wal.GIB, queued=600)
    guard = {"version": 1, "latched": False, "paused": True}
    result = wal.assess(settings, current, None, [], guard)
    assert result["detail"] == result["archive_detail"] == wal._QUEUE_CRITICAL
    wal._save(settings, guard)
    wal._monitor(settings).latest = {**result, "status": "off", "detail": "off"}
    assert wal.status(settings)["status"] == "off"


def test_pause_is_reported_before_the_next_sample(settings):
    current = sample(now=time.time(), free=50 * wal.GIB, queued=0)
    wal._monitor(settings).latest = wal.assess(settings, current, None, [], {})
    assert wal.status(settings)["archive_status"] == "ok"
    wal._save(settings, {"version": 1, "latched": False, "paused": True})
    result = wal.status(settings)
    assert result["status"] == result["archive_status"] == "warn"
    assert "paused" in result["detail"] and "paused" in result["archive_detail"]


def test_parse_sample_counts_real_segment_sizes_and_non_root_free_space():
    text = """DISK
Filesystem 1-blocks Used Available Capacity Mounted
/dev/test 100000 70000 23000 75% /var/lib/postgresql/data
WAL
000000010000000000000001 16777216
000000010000000000000002 16777216
READY
000000010000000000000001.ready 900.0
CURRENT
77 990 000000010000000000000001
LAST
970 980 124 000000010000000000000001
END
"""
    result = wal.parse_sample(text, 1000)
    assert result["disk_free_bytes"] == 23000
    assert result["wal_bytes"] == 33554432
    assert result["ready_bytes"] == 16777216
    assert result["ready_count"] == 1
    assert result["oldest_ready_seconds"] == 100
    assert result["attempt"]["seconds"] == 10
    assert result["last_attempt"]["exit_code"] == 124


_IDLE_SAMPLE = """DISK
Filesystem 1-blocks Used Available Capacity Mounted
/dev/test 100000 70000 23000 75% /data
WAL
READY
CURRENT
LAST
END
"""


@pytest.mark.parametrize(
    "output,section",
    [
        ("", "DISK"),
        ("WAL\nREADY\nCURRENT\nLAST\n", "DISK"),
        ("DISK\nWAL\nREADY\nCURRENT\nLAST\n", "DISK"),
        (_IDLE_SAMPLE.replace("23000", "private-data"), "DISK"),
        (_IDLE_SAMPLE.replace("WAL\n", "WAL\nsegment private-data\n"), "WAL"),
        (_IDLE_SAMPLE.replace("WAL\n", "WAL\nsegment -1\n"), "WAL"),
        (_IDLE_SAMPLE.replace("READY\n", ""), "READY"),
        (_IDLE_SAMPLE.replace("READY\n", "READY\nsegment.ready\n"), "READY"),
        (_IDLE_SAMPLE.replace("READY\n", "READY\nsegment.ready nan\n"), "READY"),
        (_IDLE_SAMPLE.replace("CURRENT\n", "CURRENT\n77 990\n"), "CURRENT"),
        (_IDLE_SAMPLE.removesuffix("LAST\nEND\n"), "LAST"),
        (_IDLE_SAMPLE.removesuffix("END\n"), "END"),
        (_IDLE_SAMPLE.replace("END", "LAST"), "LAST"),
        (_IDLE_SAMPLE.replace("END", "970 980 0"), "END"),
        (_IDLE_SAMPLE.replace("END", "970 980 0\nEND"), "LAST"),
    ],
)
def test_invalid_sample_rejects_unsafe_or_incomplete_data(output, section):
    with pytest.raises(PrerequisiteNotMetError, match=section) as error:
        wal.parse_sample(output, 1000)
    assert "private-data" not in str(error.value)


def test_negative_disk_availability_still_trips_guard(settings):
    result = wal.parse_sample(_IDLE_SAMPLE.replace("23000", "-1"), 1000)
    assert wal.assess(settings, result, None, [], {})["critical_disk"] is True


def test_failed_sample_command_is_not_retried(settings):
    client, pg, _, _ = containers(settings)
    pg.exec_run.return_value = (124, _IDLE_SAMPLE.encode())
    with pytest.raises(PrerequisiteNotMetError, match="exit 124"):
        wal.sample_local(client, settings)
    pg.exec_run.assert_called_once()


def test_sampler_adds_end_marker_only_for_new_monitor(settings, tmp_path):
    client, pg, _, _ = containers(settings)
    wal_dir = tmp_path / "pg_wal"
    (wal_dir / "archive_status").mkdir(parents=True)
    # Run the actual shell protocol without GNU utilities or live PG files.
    stubs = """
df() {
    echo 'Filesystem 1-blocks Used Available Capacity Mounted on'
    echo '/dev/test 100000 70000 23000 75% /data'
}
find() { return 0; }
cat() { return 1; }
"""

    def run(script):
        return subprocess.check_output(
            ["sh", "-c", stubs + script], env={"PGDATA": str(tmp_path)}
        )

    template = Path(wal.__file__).parent / "templates" / "wal-sample.sh"
    assert run(template.read_text()).endswith(b"LAST\n")

    def execute(command, user):
        if "psql" in command:
            return 0, b"{}"
        return 0, run(command[-1])

    pg.exec_run.side_effect = execute
    result = wal.sample_local(client, settings)
    assert result["disk_free_bytes"] == 23000
    assert "last_attempt" not in result


@pytest.mark.parametrize("first", [(0, b""), (None, b"")])
def test_invalid_sample_retries_before_querying_archiver(settings, first):
    client, pg, _, _ = containers(settings)
    pg.exec_run.side_effect = [
        first,
        (0, _IDLE_SAMPLE.encode()),
        (0, b'{"archived_count": 2}'),
    ]
    result = wal.sample_local(client, settings)
    assert result["disk_free_bytes"] == 23000
    assert result["ready_count"] == 0
    assert result["archiver"]["archived_count"] == 2
    assert pg.exec_run.call_count == 3
    assert pg.exec_run.call_args_list[0] == pg.exec_run.call_args_list[1]


def test_invalid_sample_twice_preserves_guard_and_stale_timestamp(settings, caplog):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    monitor.latest = sample(now=1234)
    pg.exec_run.return_value = (
        0,
        _IDLE_SAMPLE.replace("23000", "private-data").encode(),
    )
    with pytest.raises(PrerequisiteNotMetError, match="DISK") as error:
        monitor.tick(settings, client)
    assert "private-data" not in caplog.text + str(error.value)
    assert pg.exec_run.call_count == 2
    assert monitor.latest["sampled_at"] == 1234
    assert monitor.latest["disk_status"] == "error"
    assert not monitor.history
    assert wal.state(settings)["latched"] is True
    assert events == [app.name, pg.name]


def _partial_sample(free):
    return (
        _IDLE_SAMPLE.replace(
            "100000 70000 23000", f"{100 * wal.GIB} {100 * wal.GIB - free} {free}"
        )
        .removesuffix("LAST\nEND\n")
        .encode()
    )


@pytest.mark.parametrize("busy", [False, True])
@pytest.mark.parametrize(
    "code, message", [(0, "LAST"), (None, "exit code"), (124, "exit 124")]
)
def test_partial_sample_still_trips_disk_guard(settings, busy, code, message):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    monitor.latest = sample(now=1234)
    pg.exec_run.return_value = (code, _partial_sample(wal.GIB))
    with ExitStack() as stack:
        if busy:
            stack.enter_context(wal._guard_lock(settings, 0))
        with pytest.raises(PrerequisiteNotMetError, match=message):
            monitor.tick(settings, client)
    pg.exec_run.assert_called_once()  # do not delay an observed breach for a retry
    assert events == [app.name, pg.name]
    assert wal.state(settings)["latched"] is True
    assert monitor.latest["disk_free_bytes"] == wal.GIB
    assert monitor.latest["critical_disk"] is True
    assert monitor.latest["archive_status"] == "error"
    assert monitor.latest["sampled_at"] == 1234
    assert not monitor.history


@pytest.mark.parametrize("hba_file", [None, "/custom/pg_hba.conf"])
def test_partial_sample_cannot_assume_managed_hba(settings, hba_file):
    client, pg, _, _ = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "hba_file": wal._MANAGED_HBA})
    monitor = wal._monitor(settings)
    if hba_file:
        monitor.latest = {**sample(), "archiver": {"hba_file": hba_file}}
    pg.exec_run.return_value = (0, _partial_sample(wal.GIB))
    with pytest.raises(PrerequisiteNotMetError, match="LAST"):
        monitor.tick(settings, client)
    assert wal.state(settings)["hba_file"] == hba_file
    pg.status = "exited"
    helper = client.containers.run.return_value
    helper.wait.return_value = {"StatusCode": 0}
    helper.logs.return_value = _partial_sample(50 * wal.GIB) + b"LAST\nEND\n"
    with (
        patch.object(wal, "recovery_fence") as fence,
        pytest.raises(PrerequisiteNotMetError, match="managed PostgreSQL HBA"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    fence.assert_not_called()
    pg.start.assert_not_called()


@pytest.mark.parametrize("code", [None, 124])
def test_unconfirmed_df_does_not_trigger_shutdown(settings, code):
    client, pg, _, events = containers(settings)
    pg.exec_run.return_value = (code, _partial_sample(wal.GIB).split(b"WAL\n")[0])
    with pytest.raises(PrerequisiteNotMetError, match="exit"):
        wal.Monitor().tick(settings, client)
    assert not wal.state(settings)["latched"]
    assert not events


def test_partial_sample_on_retry_stops_recovery(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    pg.exec_run.side_effect = [(0, b""), (0, _partial_sample(2 * wal.GIB))]
    with pytest.raises(PrerequisiteNotMetError, match="LAST"):
        wal.Monitor().tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal.state(settings)["recovering"] is False


@pytest.mark.parametrize("action", ["recover", "release"])
def test_partial_sample_cannot_authorize_recovery(settings, action):
    client, pg, _, events = containers(settings)
    guard = {"version": 1, "latched": True, "recovering": action == "release"}
    wal._save(settings, guard)
    pg.exec_run.return_value = (0, _partial_sample(50 * wal.GIB) + b"LAST\n")
    with pytest.raises(PrerequisiteNotMetError, match="END"):
        wal.control(settings, client, action, "ALL-PRODUCTIONS")
    assert pg.exec_run.call_count == 2
    assert wal.state(settings) == guard
    pg.start.assert_not_called()
    assert not events


def test_invalid_disk_does_not_trip_guard(settings):
    client, pg, _, events = containers(settings)
    pg.exec_run.return_value = (0, _partial_sample(wal.GIB).replace(b"75%", b"bad"))
    with pytest.raises(PrerequisiteNotMetError, match="DISK"):
        wal.Monitor().tick(settings, client)
    assert pg.exec_run.call_count == 2
    assert not wal.state(settings)["latched"]
    assert not events


def test_invalid_sample_recreates_and_removes_read_only_helper(settings):
    client, pg, _, _ = containers(settings)
    pg.status = "exited"
    helpers = [MagicMock(), MagicMock()]
    client.containers.run.side_effect = helpers
    for helper, output in zip(helpers, [b"DISK\n", _IDLE_SAMPLE.encode()]):
        helper.wait.return_value = {"StatusCode": 0}
        helper.logs.return_value = output
    assert wal.sample_local(client, settings)["disk_free_bytes"] == 23000
    for helper in helpers:
        helper.remove.assert_called_once_with(force=True, v=True)
    pg.exec_run.assert_not_called()


def test_corrupt_state_blocks_production_start(settings):
    Path(wal._path(settings)).write_text("{broken")
    with pytest.raises(PrerequisiteNotMetError, match="protection is active"):
        system_ops.ensure_prod_infra(MagicMock(), settings, force=True)


def test_guard_blocks_base_backup_and_pitr_before_touching_cluster(settings):
    from oduflow import walg

    wal._save(settings, {"version": 1, "latched": True})
    client = MagicMock()
    with pytest.raises(PrerequisiteNotMetError):
        walg.backup_push(client, settings)
    client.containers.get.assert_not_called()
    with patch("oduflow.docker_ops.client.get_client") as get_client:
        with pytest.raises(PrerequisiteNotMetError):
            walg.pitr_restore_cluster(settings)
    get_client.assert_not_called()


def test_full_disk_can_overwrite_reserved_state(settings):
    wal._save(settings, {"version": 1, "latched": False})
    with patch.object(
        wal.tempfile, "mkstemp", side_effect=OSError(errno.ENOSPC, "full")
    ):
        wal._save(settings, {"version": 1, "latched": True, "reason": "disk full"})
    assert wal.state(settings)["latched"] is True
    assert Path(wal._path(settings)).stat().st_size >= wal._STATE_SIZE


def test_status_reads_do_not_contact_docker_or_wait_for_monitor(settings):
    monitor = wal._monitor(settings)
    monitor.latest = {**sample(now=time.time()), "status": "ok", "detail": "healthy"}
    assert wal.status(settings)["stale"] is False
    monitor.latest["sampled_at"] = 1
    assert wal.status(settings)["status"] == "error"
    assert wal.status(settings)["stale"] is True


def test_shared_sample_preserves_errors_then_ages_without_refresh(settings):
    monitor = wal.Monitor()
    now = time.time()
    with (
        patch.object(
            wal, "sample_local", side_effect=[sample(now=now), RuntimeError("failed")]
        ),
        patch(
            "oduflow.walg.storage_status",
            return_value={"status": "error", "detail": "unreachable"},
        ),
    ):
        monitor.tick(settings, MagicMock())
        assert wal.status(settings)["detail"] == "unreachable"
        with pytest.raises(RuntimeError, match="failed"):
            monitor.tick(settings, MagicMock())

    result = wal.status(settings)
    assert result["status"] == "error" and "sampling failed" in result["detail"]
    assert result["sampled_at"] == now
    with patch.object(wal.time, "time", return_value=now + wal.STALE_AFTER + 1):
        expired = wal.status(settings)
    assert expired["status"] == "error" and expired["stale"]
    assert expired["ready_bytes"] == result["ready_bytes"]
    assert not wal._monitor(settings).latest  # never seed local safety decisions


def test_status_cache_is_best_effort_even_during_disk_protection(settings, tmp_path):
    client, pg, app, events = containers(settings)
    monitor = wal._monitor(settings)
    with (
        patch.object(
            wal, "sample_local", return_value=sample(now=time.time(), free=wal.GIB)
        ),
        patch.object(
            wal.tempfile,
            "NamedTemporaryFile",
            side_effect=OSError(errno.ENOSPC, "full"),
        ),
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal.status(settings)["critical_disk"]
    assert not (tmp_path / "wal_status.json").exists()
    wal._monitors.clear()
    result = wal.status(settings)
    assert result["stale"] and result["guard"]["latched"]
    assert "reserve" in result["detail"]


@pytest.mark.parametrize("contents", [None, "{", "[]", '{"sampled_at":"bad"}'])
def test_unavailable_shared_sample_is_stale_and_respects_live_guard(
    settings, tmp_path, contents
):
    if contents is not None:
        (tmp_path / "wal_status.json").write_text(contents)
    assert wal.status(settings)["stale"]
    wal._save(settings, {"version": 1, "latched": True, "reason": "operator recovery"})
    result = wal.status(settings)
    assert result["stale"] and result["detail"] == "operator recovery"


def containers(settings):
    events = []
    client = MagicMock()
    pg, app = MagicMock(), MagicMock()
    for container, name in [(pg, settings.prod_db_container), (app, "production-odoo")]:
        container.name = name
        container.id = name + "-id"
        container.status = "running"
        container.attrs = {"HostConfig": {"RestartPolicy": {"Name": "unless-stopped"}}}
        container.stop.side_effect = lambda timeout, name=name: events.append(name)
    client.containers.list.return_value = [pg, app]
    client.containers.get.side_effect = lambda name: (
        pg if name in {pg.name, pg.id} else app
    )
    return client, pg, app, events


def test_critical_disk_stops_apps_then_pg_and_survives_restart(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    with (
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status") as probe,
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    for container in [app, pg]:
        container.update.assert_called_with(restart_policy={"Name": "no"})
    probe.assert_not_called()  # protection precedes remote probes
    wal._emergency.clear()  # simulate a server restart
    assert wal.state(settings)["latched"] is True
    with patch.object(system_ops, "ensure_prod_infra") as ensure:
        system_ops.reconcile_prod_workloads(client, settings)
    ensure.assert_not_called()


def test_release_from_another_process_is_respected(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    # `oduflow wal release` runs elsewhere: only the guard file changes here.
    wal._save(settings, {"version": 1, "latched": False, "recovering": False})
    events.clear()
    with (
        patch.object(
            wal, "sample_local", return_value=sample(now=1015, free=50 * wal.GIB)
        ),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert not events
    assert not wal.state(settings)["latched"]


def test_unsaved_latch_stays_in_memory_until_it_is_saved(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False})
    guard = {"version": 1, "latched": True}
    with patch.object(wal, "_save", side_effect=OSError(errno.ENOSPC, "full")):
        wal.enforce_stop(client, settings, guard)
    assert wal.state(settings)["latched"]
    wal.enforce_stop(client, settings, guard)
    assert not wal._emergency
    assert wal.state(settings)["latched"]


def test_failed_app_stop_still_stops_pg_and_retries_next_tick(settings):
    client, pg, app, events = containers(settings)
    app.stop.side_effect = RuntimeError("stuck app")
    with pytest.raises(PrerequisiteNotMetError, match="will retry"):
        wal.enforce_stop(client, settings, {"version": 1, "latched": True})
    pg.stop.assert_called_once()
    assert wal.state(settings)["latched"] is True


def test_pg_only_recovery_never_restarts_apps(settings):
    client, pg, app, events = containers(settings)
    pg.exec_run.return_value = (0, b"")
    wal._save(settings, {"version": 1, "latched": True})
    pg.start.side_effect = lambda: setattr(pg, "status", "running")
    wal._monitor(settings).latest = {**sample(), "pg_status": "exited"}
    with (
        patch.object(wal, "sample_local", return_value=sample()),
        patch("oduflow.walg.write_walg_config"),
        patch("oduflow.walg.apply_walg_config_ownership"),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(wal, "recovery_fence"),
        patch("oduflow.walg.ensure_managed_archive"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    assert wal._monitor(settings).latest["pg_status"] == "running"
    pg.start.assert_called_once()
    app.start.assert_not_called()
    assert wal.state(settings)["recovering"] is True
    assert wal.state(settings)["latched"] is True


def test_cli_control_reports_the_current_container_state(settings, tmp_path):
    # A CLI process has no sample of its own, only the one the server published.
    (tmp_path / "wal_status.json").write_text(
        json.dumps(
            {
                **sample(now=time.time()),
                "pg_status": "exited",
                "status": "ok",
                "detail": "Archiving WAL",
            }
        )
    )
    client, pg, app, events = containers(settings)
    with patch.object(wal, "cancel_attempt"):
        result = wal.control(settings, client, "retry", "ALL-PRODUCTIONS")
    assert result["pg_status"] == "running"
    assert not result["stale"]


def _tick_elsewhere(settings, client):
    """What the monitor of another process would do at this very moment."""
    other = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        other.tick(settings, client)
    return other.latest


def test_recovery_is_not_undone_by_another_process(settings):
    client, pg, app, events = containers(settings)
    pg.status = "exited"
    wal._save(settings, {"version": 1, "latched": True})

    def start():
        pg.status = "running"
        # Started, but recovering=True is only saved once PostgreSQL is ready.
        assert _tick_elsewhere(settings, client)["pg_status"] == "running"
        with patch.object(wal, "_GUARD_WAIT", 0):  # a server starting right now
            system_ops.reconcile_prod_workloads(client, settings)

    pg.start.side_effect = start
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.write_walg_config"),
        patch("oduflow.walg.apply_walg_config_ownership"),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(wal, "recovery_fence"),
        patch("oduflow.walg.ensure_managed_archive"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    assert pg.name not in events
    assert wal.state(settings)["recovering"] is True
    with patch("oduflow.walg.storage_status", return_value={"status": "ok"}):
        assert _tick_elsewhere(settings, client)["pg_status"] == "running"
    assert pg.name not in events


def test_release_is_not_undone_by_another_process(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.ensure_managed_archive"),
        patch.object(
            wal,
            "recovery_fence",
            side_effect=lambda *a, **k: _tick_elsewhere(settings, client),
        ) as fence,
    ):
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
    fence.assert_called_once()
    assert not wal.state(settings)["latched"]
    for container in [app, pg]:
        assert {"restart_policy": {"Name": "no"}} not in [
            call.kwargs for call in container.update.call_args_list
        ]


def test_startup_waits_for_a_release_in_another_process(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    with (
        patch.object(system_ops, "ensure_prod_infra") as ensure,
        patch.object(system_ops, "_prod_pg_running", return_value=True),
    ):
        startup = threading.Thread(
            target=system_ops.reconcile_prod_workloads, args=(client, settings)
        )
        with wal._guard_lock(settings, 0):
            startup.start()
            startup.join(0.2)
            assert startup.is_alive()
            wal._save(settings, {"version": 1, "latched": False})
        startup.join(10)
    assert not startup.is_alive()
    assert not events
    ensure.assert_called_once()


def test_hung_process_does_not_switch_protection_off(settings, caplog):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
        with wal._guard_lock(settings, 0):
            monitor.tick(settings, client)
            assert not events
            monitor.guard_busy_since -= wal._GUARD_STUCK
            for _ in range(2):
                monitor.tick(settings, client)
        assert events[:2] == [app.name, pg.name]
        assert caplog.text.count("without its lock") == 1
        monitor.tick(settings, client)
    assert monitor.guard_busy_since is None


def _hang(settings, client, monitor):
    """Tick against a holder that has kept the lock for too long."""
    monitor.tick(settings, client)
    monitor.guard_busy_since -= wal._GUARD_STUCK
    monitor.tick(settings, client)


def _next_holder(settings):
    # File timestamps are coarse; a real successor starts much later.
    time.sleep(0.02)
    return wal._guard_lock(settings, 0)


def test_new_lock_holder_gets_its_own_time(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        with wal._guard_lock(settings, 0):
            _hang(settings, client, monitor)
        assert events == [app.name, pg.name]
        events.clear()
        # The operator kills it and starts another recovery between two ticks.
        with _next_holder(settings):
            monitor.tick(settings, client)
            assert not events
            # That one may hang as well.
            _hang(settings, client, monitor)
            assert events == [app.name, pg.name]


@pytest.mark.parametrize("fails", [False, True])
@pytest.mark.parametrize("finished", [False, True])
def test_recovery_started_while_sampling_is_not_undone(settings, fails, finished):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    recovering = {"version": 1, "latched": True, "recovering": True}
    with ExitStack() as hung, ExitStack() as operator:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()

        def recover(*args):
            if not recover.done:  # a changed state is measured again
                recover.done = True
                hung.close()
                operator.enter_context(_next_holder(settings))
                wal._save(settings, recovering)
                if finished:
                    operator.close()
            if fails:
                raise RuntimeError("failed")
            return healthy

        recover.done = False
        with (
            patch.object(wal, "sample_local", side_effect=recover),
            pytest.raises(RuntimeError) if fails else nullcontext(),
        ):
            monitor.tick(settings, client)
    assert pg.name not in events
    assert wal.state(settings)["recovering"] is True


def test_unknown_lock_holder_does_not_switch_protection_off(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        wal._guard_lock(settings, 0),
    ):
        monitor.tick(settings, client)
        monitor.guard_busy_since -= wal._GUARD_STUCK
        with patch.object(wal.LockManager, "holder_mark", return_value=None):
            monitor.tick(settings, client)
    assert events == [app.name, pg.name]


def test_first_known_lock_holder_keeps_its_time(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        with wal._guard_lock(settings, 0):
            with patch.object(wal.LockManager, "holder_mark", return_value=None):
                monitor.tick(settings, client)
            monitor.guard_busy_since -= wal._GUARD_STUCK
            # Its mark is read for the first time just as its time runs out.
            monitor.tick(settings, client)
            assert events == [app.name, pg.name]
        events.clear()
        with _next_holder(settings):
            monitor.tick(settings, client)
    assert not events
    assert time.monotonic() - monitor.guard_busy_since < wal._GUARD_STUCK


@pytest.mark.parametrize("writes", [False, True])
@pytest.mark.parametrize("during", ["listing", "stopping apps"])
def test_recovery_started_while_stopping_is_not_undone(settings, during, writes):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    recovering = {"version": 1, "latched": True, "recovering": True}
    with ExitStack() as hung, ExitStack() as operator:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            _hang(settings, client, monitor)
            events.clear()

            def recover():
                hung.close()
                operator.enter_context(_next_holder(settings))
                if writes:
                    wal._save(settings, recovering)
                pg.status = "running"  # not recorded yet without `writes`

            if during == "listing":
                listed = client.containers.list.return_value
                client.containers.list.side_effect = lambda **kw: [recover(), listed][1]
            else:
                app.stop.side_effect = lambda timeout: [
                    events.append(app.name),
                    recover(),
                ]
            monitor.tick(settings, client)
    assert pg.name not in events
    assert (app.name in events) is (during == "stopping apps")
    if writes:
        assert wal.state(settings) == recovering


def test_reached_reserve_is_enforced_while_the_holder_changes(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    with ExitStack() as first, ExitStack() as second:

        def successor(timeout):
            events.append(app.name)
            first.close()
            second.enter_context(_next_holder(settings))

        app.stop.side_effect = successor
        first.enter_context(wal._guard_lock(settings, 0))
        with (
            patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal.state(settings)["latched"] is True


def _during(client, app, during, change):
    """Run *change* while protection lists containers or stops the apps."""
    if during == "listing":
        listed = client.containers.list.return_value
        client.containers.list.side_effect = lambda **kw: [change(), listed][1]
    else:
        stop = app.stop.side_effect
        app.stop.side_effect = lambda timeout: [stop(timeout=timeout), change()]


@pytest.mark.parametrize("during", ["listing", "stopping apps"])
def test_reached_reserve_is_enforced_when_a_hung_holder_is_replaced(settings, during):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with ExitStack() as hung, ExitStack() as successor:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            _hang(settings, client, monitor)
        events.clear()

        def replace_holder():
            hung.close()
            successor.enter_context(_next_holder(settings))

        _during(client, app, during, replace_holder)
        with (
            patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal._stored(settings)["latched"] is True


@pytest.mark.parametrize(
    "during, stale",
    [("listing", False), ("stopping apps", False), ("stopping apps", True)],
)
def test_pause_elsewhere_does_not_cancel_a_stop_at_the_reserve(settings, during, stale):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    before = wal._stored(settings)

    def pause():
        # `wal pause` in another process; a stale one read before our write.
        wal._save(
            settings, {**(before if stale else wal._stored(settings)), "paused": True}
        )

    _during(client, app, during, pause)
    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    stored = wal._stored(settings)
    assert stored["latched"] is True and stored["paused"] is True
    assert stored["restart_policies"]


@pytest.mark.parametrize("during", ["listing", "stopping apps"])
@pytest.mark.parametrize("newer", ["recover", "release"])
def test_newer_recovery_or_release_is_kept_at_the_reserve(settings, during, newer):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    monitor = wal.Monitor()
    decided = {
        "recover": {"version": 1, "latched": True, "recovering": True, "at": 1},
        "release": {"version": 1, "latched": False, "recovering": False},
    }[newer]
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            monitor.tick(settings, client)
            monitor.guard_busy_since -= wal._GUARD_STUCK
        _during(client, app, during, lambda: wal._save(settings, decided))
        with (
            patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert pg.name not in events
    assert wal._stored(settings) == decided


def _half_written(settings, then=None):
    """A save that reaches the file and still fails, like fsync on a full disk."""
    save = wal._save

    def failing(path_settings, value, **kwargs):
        save(path_settings, value, **kwargs)
        if then is not None:
            save(path_settings, then)  # another process, right after
        raise OSError(errno.ENOSPC, "full")

    return patch.object(wal, "_save", side_effect=failing)


@pytest.mark.parametrize("hold", ["hung holder", "reserve"])
@pytest.mark.parametrize("recovered", [False, True])
def test_own_failed_write_does_not_cancel_the_stop(settings, hold, recovered):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    recovering = {"version": 1, "latched": True, "recovering": True}
    with ExitStack() as held:
        if hold == "hung holder":
            wal._save(settings, {"version": 1, "latched": True})
            held.enter_context(wal._guard_lock(settings, 0))
            with patch.object(
                wal, "sample_local", return_value=sample(free=50 * wal.GIB)
            ):
                _hang(settings, client, monitor)
            events.clear()
            free = 50 * wal.GIB
        else:
            held.enter_context(wal._guard_lock(settings, 0))
            free = wal.GIB
        with (
            _half_written(settings, recovering if recovered else None),
            patch.object(wal, "sample_local", return_value=sample(free=free)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    if recovered:
        # Seen before any Docker change; the file is authoritative.
        assert not events
        assert settings.base_data_dir not in wal._emergency
        assert wal._stored(settings) == recovering
    else:
        assert events == [app.name, pg.name]
        assert settings.base_data_dir in wal._emergency


def test_unusable_lock_after_a_busy_one_forgets_the_old_holder(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        with wal._guard_lock(settings, 0):
            monitor.tick(settings, client)
        assert not events
        with (
            patch.object(
                wal, "_guard_lock", side_effect=PrerequisiteNotMetError("unusable")
            ),
            patch.object(wal.LockManager, "holder_mark", return_value=1),
        ):
            monitor.tick(settings, client)
    assert events == [app.name, pg.name]


def _invalid(free):
    exc = wal._InvalidSample("partial sample", retryable=False)
    exc.disk_free_bytes = free
    return exc


def _stuck(settings, client, monitor, free=50):
    """A first tick against a busy lock, then its holder's time runs out."""
    with patch.object(wal, "sample_local", return_value=sample(free=free * wal.GIB)):
        monitor.tick(settings, client)
    monitor.guard_busy_since -= wal._GUARD_STUCK


_RELEASED = {
    "version": 1,
    "latched": False,
    "recovering": False,
    "reason": "",
    "restart_policies": {},
}


@pytest.mark.parametrize("pause", [False, True])
@pytest.mark.parametrize("failed", [False, True])
@pytest.mark.parametrize("free, stopped", [(1, True), (50, False)])
def test_new_holder_while_sampling_does_not_delay_the_reserve(
    settings, pause, failed, free, stopped
):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    monitor = wal.Monitor()
    with ExitStack() as hung, ExitStack() as successor:
        hung.enter_context(wal._guard_lock(settings, 0))
        _stuck(settings, client, monitor)
        events.clear()

        def replaced(*args):
            hung.close()
            successor.enter_context(_next_holder(settings))  # it may hang too
            if pause:
                wal._save(settings, {**wal._stored(settings), "paused": True})
            if failed:
                raise _invalid(free * wal.GIB)
            return sample(free=free * wal.GIB)

        with (
            patch.object(wal, "sample_local", side_effect=replaced),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
            pytest.raises(PrerequisiteNotMetError) if failed else nullcontext(),
        ):
            monitor.tick(settings, client)
    stored = wal._stored(settings)
    if stopped:
        assert events == [app.name, pg.name]
        assert stored["latched"] is True and stored["recovering"] is False
    else:  # not at the reserve: the new holder gets its own time
        assert not events
        assert stored["recovering"] is True
    assert stored.get("paused", False) is pause


@pytest.mark.parametrize("first, then, stopped", [(1, 50, False), (50, 1, True)])
def test_release_while_sampling_is_measured_again(settings, first, then, stopped):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    monitor = wal.Monitor()
    samples = []
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        _stuck(settings, client, monitor)
        events.clear()

        def sampling(*args):
            if not samples:
                hung.close()
                with _next_holder(settings):
                    wal._save(settings, _RELEASED)
            samples.append(then if samples else first)
            return sample(free=samples[-1] * wal.GIB)

        with (
            patch.object(wal, "sample_local", side_effect=sampling),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert samples == [first, then]
    if stopped:  # the disk filled up again after the release
        assert events == [app.name, pg.name]
        assert wal._stored(settings)["latched"] is True
    else:  # the first sample predates the release
        assert not events
        assert wal._stored(settings) == _RELEASED


@pytest.mark.parametrize("during", ["listing", "stopping apps"])
@pytest.mark.parametrize("why", ["reserve", "unknown holder"])
def test_recover_is_kept_over_a_latch_once_unreadable(settings, during, why):
    client, pg, app, events = containers(settings)
    latched = {"version": 1, "latched": True, "reason": wal._UNREADABLE}
    wal._save(settings, latched)
    monitor = wal.Monitor()
    recovering = {**latched, "recovering": True, "recovery_started_at": 1}
    with ExitStack() as held:
        if why == "unknown holder":
            held.enter_context(
                patch.object(wal.LockManager, "holder_mark", return_value=None)
            )
        held.enter_context(wal._guard_lock(settings, 0))
        _stuck(settings, client, monitor)
        events.clear()
        _during(client, app, during, lambda: wal._save(settings, recovering))
        free = 1 if why == "reserve" else 50
        with (
            patch.object(wal, "sample_local", return_value=sample(free=free * wal.GIB)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert pg.name not in events
    assert wal._stored(settings) == recovering


@pytest.mark.parametrize("path", ["rename", "in place"])
def test_write_landing_during_our_write_is_kept(settings, path):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    recovering = {"version": 1, "latched": True, "recovering": True}
    fsync, mkstemp = wal.os.fsync, wal.tempfile.mkstemp
    with ExitStack() as hung, ExitStack() as operator:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            _hang(settings, client, monitor)
        events.clear()
        landed = []

        def recover():
            if not landed:
                landed.append(True)
                hung.close()
                operator.enter_context(_next_holder(settings))
                wal._save(settings, recovering)

        def slow_fsync(fd):
            fsync(fd)
            recover()  # finishes while our write still syncs

        def full_disk(*args, **kwargs):
            if landed:
                return mkstemp(*args, **kwargs)
            recover()  # just before our in-place write
            raise OSError(errno.ENOSPC, "full")

        with (
            patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
            patch.object(wal.os, "fsync", side_effect=slow_fsync)
            if path == "rename"
            else patch.object(wal.tempfile, "mkstemp", side_effect=full_disk),
        ):
            monitor.tick(settings, client)
    assert landed
    assert not events
    assert wal._stored(settings) == recovering


def test_release_after_own_failed_write_lifts_the_memory_latch(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    save = wal._save
    healthy = sample(free=50 * wal.GIB)
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()

        def release():
            hung.close()
            with _next_holder(settings):
                save(settings, _RELEASED)
                for container in (pg, app):
                    container.update(restart_policy={"Name": "unless-stopped"})

        _during(client, app, "stopping apps", release)
        with (
            patch.object(wal, "sample_local", return_value=healthy),
            patch.object(wal, "_save", side_effect=OSError(errno.ENOSPC, "full")),
        ):
            monitor.tick(settings, client)
    assert events == [app.name]
    assert settings.base_data_dir not in wal._emergency
    assert settings.base_data_dir not in wal._policies
    for container in (pg, app):
        assert container.update.call_args.kwargs == {
            "restart_policy": {"Name": "unless-stopped"}
        }
    events.clear()
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert not events
    assert wal._stored(settings) == _RELEASED


@pytest.mark.parametrize("latched_again", [False, True])
def test_release_between_policy_changes_gets_its_policies(settings, latched_again):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    latch = {"version": 1, "latched": True, "reason": "another server"}
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()
        for container in (pg, app):
            container.update.reset_mock()

        policies = {}

        def release():
            hung.close()
            with _next_holder(settings):
                wal._save(settings, _RELEASED)
                for container in (pg, app):
                    container.update(restart_policy={"Name": "unless-stopped"})
            if latched_again:
                wal._save(settings, latch)

        def tracked(container):
            def update(restart_policy):
                if container is pg and restart_policy == {"Name": "no"}:
                    if not policies:
                        release()  # while Docker applies this very change
                policies[container.name] = restart_policy["Name"]

            return update

        for container in (pg, app):
            container.update.side_effect = tracked(container)
        with patch.object(wal, "sample_local", return_value=healthy):
            monitor.tick(settings, client)
    assert not events
    # The release restored both; the change that landed after it is undone,
    # unless another process has latched again since.
    expected = "no" if latched_again else "unless-stopped"
    assert policies == {pg.name: expected, app.name: "unless-stopped"}
    if not latched_again:
        events.clear()
        with (
            patch.object(wal, "sample_local", return_value=healthy),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
        assert not events
        assert wal._stored(settings) == _RELEASED


def _fsync_hook(which, change):
    """Run *change* once, during the first fsync of a temporary file or of the
    data directory after it is armed: the slow part of a write."""
    fsync = os.fsync
    armed = [True]

    def hooked(fd):
        fsync(fd)
        directory = stat.S_ISDIR(os.fstat(fd).st_mode)
        if armed[0] and directory == (which == "directory"):
            armed[0] = False
            change()

    return patch.object(wal.os, "fsync", side_effect=hooked), armed


@pytest.mark.parametrize("recovered", [False, True])
def test_failed_directory_sync_never_writes_again(settings, recovered):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    recovering = {"version": 1, "latched": True, "recovering": True}
    healthy = sample(free=50 * wal.GIB)
    with ExitStack() as hung, ExitStack() as operator:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()
        fsync = os.fsync

        def sync_fails():
            if recovered:  # while this write syncs its directory
                hung.close()
                operator.enter_context(_next_holder(settings))
                with patch.object(wal.os, "fsync", side_effect=fsync):
                    wal._save(settings, recovering)
            raise OSError(errno.EIO, "directory sync failed")

        hook, _ = _fsync_hook("directory", sync_fails)
        with patch.object(wal, "sample_local", return_value=healthy), hook:
            monitor.tick(settings, client)
    if recovered:  # kept, and seen before any Docker change
        assert wal._stored(settings) == recovering
        assert not events
        assert settings.base_data_dir not in wal._emergency
    else:  # the write is in place but perhaps not durable: protection stays
        assert wal._stored(settings)["latched"] is True
        assert events == [app.name, pg.name]
        assert settings.base_data_dir in wal._emergency


def test_recovery_during_the_rewrite_is_not_stopped(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    before = wal._stored(settings)
    recovering = {"version": 1, "latched": True, "recovering": True, "at": 2}
    fsync = os.fsync
    hook, armed = _fsync_hook(
        "directory",
        lambda: wal._save(settings, recovering),
    )
    armed[0] = False

    def stale_pause():
        # Read before this monitor latched; then a recovery lands while the
        # monitor writes the latch again.
        with patch.object(wal.os, "fsync", side_effect=fsync):
            wal._save(settings, {**before, "paused": True})
        armed[0] = True

    _during(client, app, "stopping apps", stale_pause)
    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        hook,
    ):
        monitor.tick(settings, client)
    assert not armed[0]  # the recovery landed
    assert events == [app.name]
    assert wal._stored(settings) == recovering


def test_release_after_a_failed_write_lifts_the_memory_latch_in_time(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        _stuck(settings, client, monitor)
        # The last write of this process failed on a full disk.
        wal._emergency.add(settings.base_data_dir)
        wal._policies[settings.base_data_dir] = {app.id: {"Name": "always"}}
        released = []

        def sampling(*args):
            if not released:
                released.append(True)
                hung.close()
                with _next_holder(settings):
                    wal._save(settings, _RELEASED)
            return healthy

        with (
            patch.object(wal, "sample_local", side_effect=sampling),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert not events
    assert wal._stored(settings) == _RELEASED
    assert settings.base_data_dir not in wal._emergency
    assert settings.base_data_dir not in wal._policies


def test_unchanged_released_file_keeps_the_memory_latch(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    wal._on_disk[settings.base_data_dir] = wal._stored(settings)  # never latched
    wal._emergency.add(settings.base_data_dir)  # the latch could not be written
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal._stored(settings)["latched"] is True


@pytest.mark.parametrize("pause", [False, True])
@pytest.mark.parametrize("free, stopped", [(1, True), (3, False)])
def test_new_holder_during_our_write_cancels_only_a_projection(
    settings, pause, free, stopped
):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    fsync = os.fsync
    with ExitStack() as hung, ExitStack() as successor:
        hung.enter_context(wal._guard_lock(settings, 0))
        _stuck(settings, client, monitor)
        monitor.latest = {**sample(now=985), "projected_breach": True}
        monitor.history.clear()
        monitor.history.append(sample(now=985))
        falling = sample(free=free * wal.GIB)
        assert wal.assess(settings, falling, monitor.latest, list(monitor.history), {})[
            "critical_disk"
        ]

        def take_over():
            hung.close()
            successor.enter_context(_next_holder(settings))
            if pause:
                with patch.object(wal.os, "fsync", side_effect=fsync):
                    wal._save(settings, {**wal._stored(settings), "paused": True})

        hook, armed = _fsync_hook("file", take_over)
        with (
            patch.object(wal, "sample_local", return_value=falling),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
            hook,
        ):
            monitor.tick(settings, client)
        assert not armed[0]
        stored = wal._stored(settings)
        assert stored.get("paused", False) is pause
        if stopped:  # a reached reserve waits for no holder
            assert events == [app.name, pg.name]
            assert stored["latched"] is True
            return
        # The projection is abandoned before anything is written or stopped,
        # and leaves no memory latch to enforce later.
        assert not events
        assert stored["latched"] is False
        assert settings.base_data_dir not in wal._emergency
        assert wal.state(settings)["latched"] is False
        successor.close()
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert not events
    assert wal._stored(settings)["latched"] is False


@pytest.mark.parametrize("latched_again", [False, True])
def test_late_policy_change_is_settled_after_the_release(settings, latched_again):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    policies = {}
    with ExitStack() as hung, ExitStack() as releasing:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()

        def tracked(container):
            def update(restart_policy):
                if container is pg and restart_policy == {"Name": "no"}:
                    if not releasing._exit_callbacks:
                        # `wal release` takes the lock and restores the
                        # policies while Docker still applies this change.
                        hung.close()
                        releasing.enter_context(_next_holder(settings))
                        for each in (pg, app):
                            each.update(restart_policy={"Name": "unless-stopped"})
                policies[container.name] = restart_policy["Name"]

            return update

        for container in (pg, app):
            container.update.side_effect = tracked(container)
        with patch.object(wal, "sample_local", return_value=healthy):
            monitor.tick(settings, client)
        assert not events
        assert policies[pg.name] == "no"  # landed after the release restored it
        # Then it lifts the connection fence and records the release.
        wal._save(settings, _RELEASED)
        if latched_again:
            wal._save(settings, {"version": 1, "latched": True, "reason": "again"})
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    if latched_again:  # the new latch takes the policy over for its release
        assert events == [app.name, pg.name]
        assert policies == {pg.name: "no", app.name: "no"}
        stored = wal._stored(settings)
        assert stored["restart_policies"][pg.id] == {"Name": "unless-stopped"}
    else:
        assert not events
        assert policies == {pg.name: "unless-stopped", app.name: "unless-stopped"}
    assert not wal._unsettled


def test_recover_written_in_place_with_the_same_metadata_is_kept(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    recovering = {"version": 1, "latched": True, "recovering": True}
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            _hang(settings, client, monitor)
        events.clear()
        path = Path(wal._path(settings))

        def in_place():
            # Same inode and, on a coarse clock, the same mtime.
            before = path.stat()
            payload = json.dumps(recovering).encode().ljust(before.st_size, b" ")
            with path.open("r+b") as f:
                f.write(payload)
            os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
            after = path.stat()
            assert (after.st_ino, after.st_mtime_ns) == (
                before.st_ino,
                before.st_mtime_ns,
            )

        with patch.object(wal.LockManager, "holder_mark", return_value=None):
            _during(client, app, "listing", in_place)
            with patch.object(
                wal, "sample_local", return_value=sample(free=50 * wal.GIB)
            ):
                monitor.tick(settings, client)
    assert not events
    assert wal._stored(settings) == recovering


def test_reserving_the_guard_file_keeps_a_latch_created_meanwhile(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    latch = {"version": 1, "latched": True, "reason": "another server"}
    fsync = os.fsync

    def create():
        with patch.object(wal.os, "fsync", side_effect=fsync):
            wal._save(settings, latch)

    with wal._guard_lock(settings, 0):
        _stuck(settings, client, monitor)
        assert not Path(wal._path(settings)).exists()
        hook, armed = _fsync_hook("file", create)
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            with hook:
                monitor.tick(settings, client)
    assert not armed[0]
    stored = wal._stored(settings)
    assert stored["latched"] is True and stored["reason"] == "another server"


def _directory_syncs(fail=(), then=None):
    """Directory fsyncs, counted from 1: fail the ones in *fail*, run *then*
    (count) after each, with real fsyncs for anything it writes."""
    fsync = os.fsync
    seen = [0]
    inside = [False]

    def hooked(fd):
        if inside[0] or not stat.S_ISDIR(os.fstat(fd).st_mode):
            return fsync(fd)
        fsync(fd)
        seen[0] += 1
        if then is not None:
            inside[0] = True
            try:
                then(seen[0])
            finally:
                inside[0] = False
        if seen[0] in fail:
            raise OSError(errno.EIO, "directory sync failed")

    return patch.object(wal.os, "fsync", side_effect=hooked), seen


def _released(settings):
    """`wal release` of the latch on disk: it keeps the incident's time."""
    return {
        **wal._stored(settings),
        "latched": False,
        "recovering": False,
        "reason": "",
        "restart_policies": {},
    }


def test_failed_read_between_two_unlatched_files_proves_no_release(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    path = Path(wal._path(settings))
    with (
        wal._guard_lock(settings, 0),  # a fresh holder: nothing is decided
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
        # The latch lives in memory only: its write failed on a full disk.
        wal._emergency.add(settings.base_data_dir)
        content = path.read_bytes()
        path.write_bytes(b"{torn")
        monitor.tick(settings, client)
        path.write_bytes(content)
        monitor.tick(settings, client)
    assert settings.base_data_dir in wal._emergency
    assert wal.state(settings)["latched"] is True
    assert not events


def test_vanished_guard_keeps_an_active_latch(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    with (
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name] and wal._stored(settings)["latched"]
    events.clear()
    Path(wal._path(settings)).unlink()  # a cleanup, a restored data directory
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    stored = wal._stored(settings)
    assert stored["latched"] is True
    assert stored["restart_policies"][app.id] == {"Name": "unless-stopped"}


def test_first_start_without_a_guard_is_not_latched(settings):
    client, pg, app, events = containers(settings)
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        wal.Monitor().tick(settings, client)
    assert not events
    assert wal._stored(settings)["latched"] is False


@pytest.mark.parametrize(
    "then", ["stays", "resumed", "conflict", "write fails", "released"]
)
def test_pause_that_puts_the_old_state_back_is_written_over(settings, then):
    client, pg, app, events = containers(settings)
    original = {"version": 1, "latched": False, "paused": True}
    wal._save(settings, original)
    monitor = wal.Monitor()
    save = wal._save
    writes = []

    def monitor_save(path_settings, value, **kwargs):
        writes.append(value)
        if then == "write fails" and len(writes) == 2:
            raise OSError(errno.ENOSPC, "full")
        if then == "conflict" and len(writes) == 2:
            # `wal resume` lands while the latch is written again.
            save(settings, {**original, "paused": False})
        return save(path_settings, value, **kwargs)

    def elsewhere(count):
        if count == 1:
            # A second `wal pause`, which read the state before this latch,
            # puts it back while the latch syncs: the file equals the state
            # this stop rests on again.
            save(settings, original)

    hook, _ = _directory_syncs(then=elsewhere)

    def during_stop():
        if then == "released":
            save(settings, _released(settings))
        elif then == "resumed":
            save(settings, {**original, "paused": False})

    _during(client, app, "stopping apps", during_stop)
    with (
        wal._guard_lock(settings, 0),  # `wal pause` holds it
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        patch.object(wal, "_save", side_effect=monitor_save),
        hook,
    ):
        monitor.tick(settings, client)
    stored = wal._stored(settings)
    if then == "released":  # a real release of this very latch
        assert events == [app.name]
        assert stored["latched"] is False
        assert settings.base_data_dir not in wal._emergency
        return
    assert events == [app.name, pg.name]
    # The latch, written again; once more after a conflict.
    assert len(writes) == (3 if then == "conflict" else 2)
    if then == "write fails":  # the latch stays in memory
        assert settings.base_data_dir in wal._emergency
        assert wal.state(settings)["latched"] is True
        return
    assert stored["latched"] is True and stored["restart_policies"]
    assert stored["paused"] is (then == "stays")


@pytest.mark.parametrize("hung", [False, True])
def test_release_after_an_unsynced_latch_is_seen(settings, hung):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    monitor = wal.Monitor()
    with ExitStack() as held:
        if hung:
            held.enter_context(wal._guard_lock(settings, 0))
            _stuck(settings, client, monitor)
        hook, _ = _directory_syncs(fail={1})
        with (
            patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
            hook,
        ):
            monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert wal._stored(settings)["latched"] is True  # replaced, not synced
    assert settings.base_data_dir in wal._emergency
    events.clear()
    # `wal recover` and `wal release` between two samples.
    wal._save(settings, {**wal._stored(settings), "recovering": True})
    wal._save(settings, _released(settings))
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert not events
    assert settings.base_data_dir not in wal._emergency
    assert wal._stored(settings)["latched"] is False


def test_recover_fails_when_its_record_may_not_last(settings):
    client, pg, app, events = containers(settings)
    pg.status = "exited"
    wal._save(settings, {"version": 1, "latched": True})
    hook, syncs = _directory_syncs(fail={2})  # the record of the recovery
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.write_walg_config"),
        patch("oduflow.walg.apply_walg_config_ownership"),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(wal, "recovery_fence"),
        patch("oduflow.walg.ensure_managed_archive"),
        hook,
        pytest.raises(OSError, match="directory sync failed"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    assert syncs[0] == 2
    pg.start.assert_not_called()


def test_release_keeps_protection_when_its_record_may_not_last(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    hook, syncs = _directory_syncs(fail={1})  # the record of the release
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.ensure_managed_archive"),
        patch.object(wal, "recovery_fence"),
        hook,
        pytest.raises(OSError, match="directory sync failed"),
    ):
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
    assert events == [app.name, pg.name]
    assert wal._stored(settings)["latched"] is True


def _unsettled(settings, pg, policy="always"):
    wal._unsettled[settings.base_data_dir] = {pg.id: {"Name": policy}}


@pytest.mark.parametrize("failure", ["get", "update"])
def test_docker_failure_while_restoring_is_tried_again(settings, failure):
    client, pg, app, events = containers(settings)
    wal._save(settings, _RELEASED)
    _unsettled(settings, pg)
    get = client.containers.get.side_effect
    failed = []

    def flaky(name):
        if failure == "get" and name == pg.id and not failed:
            failed.append(name)
            raise docker.errors.APIError("daemon busy")
        return get(name)

    def update(restart_policy):
        if failure == "update" and not failed:
            failed.append(restart_policy)
            raise docker.errors.APIError("daemon busy")

    client.containers.get.side_effect = flaky
    pg.update.side_effect = update
    monitor = wal.Monitor()
    with (
        patch.object(
            wal, "sample_local", return_value=sample(free=50 * wal.GIB)
        ) as sampled,
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
        assert failed and sampled.called  # the sample was not skipped
        assert wal._unsettled[settings.base_data_dir] == {pg.id: {"Name": "always"}}
        monitor.tick(settings, client)
    assert pg.update.call_args.kwargs == {"restart_policy": {"Name": "always"}}
    assert not wal._unsettled
    assert not events


@pytest.mark.parametrize("why", ["unreadable", "memory latch"])
def test_uncertain_latch_takes_over_the_policies_instead(settings, why):
    client, pg, app, events = containers(settings)
    wal._save(settings, _RELEASED)
    _unsettled(settings, pg)
    if why == "unreadable":
        Path(wal._path(settings)).write_bytes(b"{torn")
    else:
        wal._emergency.add(settings.base_data_dir)
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        wal.Monitor().tick(settings, client)
    assert {"restart_policy": {"Name": "always"}} not in [
        call.kwargs for call in pg.update.call_args_list
    ]
    # The latch keeps restarts off, and its release restores the policy.
    assert wal._stored(settings)["restart_policies"][pg.id] == {"Name": "always"}
    assert not wal._unsettled


def test_restore_failing_after_a_release_is_tried_again_with_the_lock(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    policies = {}
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=healthy):
            _hang(settings, client, monitor)
        events.clear()
        restores = []

        def tracked(container):
            def update(restart_policy):
                name = restart_policy["Name"]
                if container is pg and name == "no" and not policies:
                    hung.close()
                    with _next_holder(settings):
                        for each in (pg, app):
                            each.update(restart_policy={"Name": "unless-stopped"})
                        wal._save(settings, _released(settings))
                elif container is pg and name == "unless-stopped" and policies:
                    restores.append(name)
                    if len(restores) == 1:  # this monitor's first restore
                        raise docker.errors.APIError("daemon busy")
                policies[container.name] = name

            return update

        for container in (pg, app):
            container.update.side_effect = tracked(container)
        with patch.object(wal, "sample_local", return_value=healthy):
            monitor.tick(settings, client)
    assert policies[pg.name] == "no"  # the restore failed: still to do
    assert pg.id in wal._unsettled[settings.base_data_dir]
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert policies == {pg.name: "unless-stopped", app.name: "unless-stopped"}
    assert not wal._unsettled
    assert not events


def test_late_pause_never_puts_an_older_state_over_the_latch(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    monitor = wal.Monitor()
    fsync = os.fsync
    go, ready = threading.Event(), threading.Event()
    pausing = []

    def slow_fsync(fd):
        fsync(fd)
        if threading.current_thread().name == "pause" and not ready.is_set():
            ready.set()  # read, written, syncing: not yet in place
            go.wait(10)

    def pause():
        wal._set_paused(settings, True)

    thread = threading.Thread(target=pause, name="pause")
    stop = pg.stop.side_effect

    def stop_pg(timeout):
        stop(timeout=timeout)
        go.set()  # the pause lands while PostgreSQL stops
        thread.join(10)
        pausing.append(thread.is_alive())

    pg.stop.side_effect = stop_pg
    with (
        wal._guard_lock(settings, 0),  # held by `wal pause`
        patch.object(wal.os, "fsync", side_effect=slow_fsync),
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        thread.start()
        assert ready.wait(10)
        monitor.tick(settings, client)
    assert pausing == [False]
    assert events == [app.name, pg.name]
    stored = wal._stored(settings)
    assert stored["latched"] is True and stored["paused"] is True
    assert stored["restart_policies"]
    with pytest.raises(PrerequisiteNotMetError):
        wal.assert_writable(settings)
    healthy = sample(free=50 * wal.GIB)
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)  # no release: still protected
        with pytest.raises(PrerequisiteNotMetError):
            wal.assert_writable(settings)
        wal._save(settings, _released(settings))
        monitor.tick(settings, client)
    wal.assert_writable(settings)


@pytest.mark.parametrize("hba_file", [None, "/custom/pg_hba.conf", "absent"])
def test_restored_guard_keeps_what_restricts_a_start(settings, hba_file):
    client, pg, app, events = containers(settings)
    latch = {"version": 1, "latched": True, "protected_at": 7.0, "reason": "full"}
    if hba_file != "absent":
        latch["hba_file"] = hba_file
    wal._save(settings, latch)
    monitor = wal.Monitor()
    healthy = sample(free=50 * wal.GIB)
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
        Path(wal._path(settings)).unlink()
        monitor.tick(settings, client)
    stored = wal._stored(settings)
    assert stored["latched"] is True
    assert stored["protected_at"] == 7.0 and stored["reason"] == "full"
    assert stored["hba_file"] == (None if hba_file == "absent" else hba_file)
    pg.status = "exited"
    with (
        patch.object(wal, "sample_local", return_value=healthy),
        patch("oduflow.walg.write_walg_config"),
        patch("oduflow.walg.apply_walg_config_ownership"),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(wal, "recovery_fence"),
        patch("oduflow.walg.ensure_managed_archive"),
        pytest.raises(PrerequisiteNotMetError, match="managed PostgreSQL HBA"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    pg.start.assert_not_called()


def test_own_reservation_does_not_measure_the_reserve_again(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    with wal._guard_lock(settings, 0):
        _stuck(settings, client, monitor)
        assert not Path(wal._path(settings)).exists()
        with (
            patch.object(
                wal,
                "sample_local",
                side_effect=[sample(free=wal.GIB), RuntimeError("not again")],
            ) as sampled,
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    assert sampled.call_count == 1
    assert events == [app.name, pg.name]
    assert wal._stored(settings)["latched"] is True


def _in_place(settings, fail):
    """Writes on a full disk: no temporary file, only the in-place one, which
    fails its fsync or stops half way."""
    real_open = open

    class Partial:
        def __init__(self, f):
            self.f = f

        def __enter__(self):
            return self

        def __exit__(self, *exc):
            self.f.close()

        def fileno(self):
            return self.f.fileno()

        def write(self, data):
            self.f.write(data[: len(data) // 3])
            self.f.flush()
            raise OSError(errno.ENOSPC, "full")

        def flush(self):
            self.f.flush()

    def opener(path, mode="r", *args, **kwargs):
        f = real_open(path, mode, *args, **kwargs)
        return Partial(f) if mode == "r+b" and fail == "half" else f

    fsync = os.fsync

    def sync(fd):
        if (
            fail == "fsync"
            and os.fstat(fd).st_ino == os.stat(wal._path(settings)).st_ino
        ):
            raise OSError(errno.EIO, "fsync failed")
        return fsync(fd)

    stack = ExitStack()
    stack.enter_context(
        patch.object(wal.tempfile, "mkstemp", side_effect=OSError(errno.ENOSPC, "full"))
    )
    stack.enter_context(patch.object(wal, "open", create=True, new=opener))
    stack.enter_context(patch.object(wal.os, "fsync", side_effect=sync))
    return stack


@pytest.mark.parametrize("fail", ["fsync", "half"])
def test_unsynced_in_place_latch_is_known_only_when_whole(settings, fail):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    monitor = wal.Monitor()
    with (
        _in_place(settings, fail),
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert events == [app.name, pg.name]
    assert settings.base_data_dir in wal._emergency  # until durable or released
    assert wal.state(settings)["latched"] is True
    known = wal._on_disk[settings.base_data_dir]
    if fail == "half":  # a torn write is nothing to compare a release with
        assert known["latched"] is False
        return
    assert known == wal._stored(settings) and known["latched"] is True
    events.clear()
    wal._save(settings, {**wal._stored(settings), "recovering": True})
    wal._save(settings, _released(settings))
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
    assert not events
    assert settings.base_data_dir not in wal._emergency
    assert wal._stored(settings)["latched"] is False


def test_latch_during_docker_get_keeps_restarts_off(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, _RELEASED)
    _unsettled(settings, pg)
    get = client.containers.get.side_effect

    def slow_get(name):
        if name == pg.id:  # another server latches at the reserve meanwhile
            wal._save(settings, {"version": 1, "latched": True, "reason": "other"})
        return get(name)

    client.containers.get.side_effect = slow_get
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        wal.Monitor().tick(settings, client)
    assert {"restart_policy": {"Name": "always"}} not in [
        call.kwargs for call in pg.update.call_args_list
    ]
    assert wal._unsettled[settings.base_data_dir] == {pg.id: {"Name": "always"}}


def test_unlocked_stop_keeps_a_policy_still_to_restore(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": False, "paused": False})
    _unsettled(settings, pg)  # Docker shows the "no" of an earlier stop
    pg.attrs = {"HostConfig": {"RestartPolicy": {"Name": "no"}}}
    monitor = wal.Monitor()
    with (
        patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        with wal._guard_lock(settings, 0):  # a busy lock, at the reserve
            monitor.tick(settings, client)
        assert wal._stored(settings)["restart_policies"][pg.id] == {"Name": "always"}
        monitor.tick(settings, client)  # with the lock
    assert not wal._unsettled
    assert wal._stored(settings)["restart_policies"][pg.id] == {"Name": "always"}
    wal._save(settings, {**wal._stored(settings), "recovering": True})
    pg.update.reset_mock()
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.ensure_managed_archive"),
        patch.object(wal, "recovery_fence"),
    ):
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
    assert {"restart_policy": {"Name": "always"}} in [
        call.kwargs for call in pg.update.call_args_list
    ]


def test_policy_another_process_recorded_is_kept(settings):
    client, pg, app, events = containers(settings)
    wal._save(
        settings,
        {
            "version": 1,
            "latched": True,
            "restart_policies": {pg.id: {"Name": "unless-stopped"}},
        },
    )
    _unsettled(settings, pg)
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        wal.Monitor().tick(settings, client)
    stored = wal._stored(settings)
    assert stored["restart_policies"][pg.id] == {"Name": "unless-stopped"}
    assert not wal._unsettled


def test_release_while_sampling_forgets_the_old_restart_policies(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    old = {"Name": "always"}
    with ExitStack() as hung:
        hung.enter_context(wal._guard_lock(settings, 0))
        with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
            _hang(settings, client, monitor)
        wal._policies[settings.base_data_dir] = {app.id: old}

        def release(*args):
            if not release.done:  # a changed state is measured again
                release.done = True
                hung.close()
                with _next_holder(settings):
                    wal._save(settings, {"version": 1, "latched": False})
            return sample(free=wal.GIB)  # and the disk fills up again at once

        release.done = False

        with (
            patch.object(wal, "sample_local", side_effect=release),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
        ):
            monitor.tick(settings, client)
    guard = wal.state(settings)
    assert guard["latched"] is True
    assert guard["restart_policies"][app.id] == {"Name": "unless-stopped"}


def test_production_start_is_checked_after_another_process_was_busy(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)):
        with wal._guard_lock(settings, 0):
            monitor.tick(settings, client)
        monitor.tick(settings, client, local_only=True)
    assert events == [app.name, pg.name]


@pytest.mark.parametrize("free, stopped", [(1, True), (50, False)])
def test_busy_lock_never_delays_samples_or_a_reached_reserve(settings, free, stopped):
    client, pg, app, events = containers(settings)
    monitor = wal._monitor(settings)
    current = sample(now=time.time(), free=free * wal.GIB)
    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "sample_local", return_value=current),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        monitor.tick(settings, client)
        assert events == ([app.name, pg.name] if stopped else [])
        assert not wal.status(settings)["stale"]
        assert wal.state(settings)["latched"] is stopped
    if not stopped:
        # Nothing is written to a guard that its holder may be changing.
        assert not Path(wal._path(settings)).exists()


def test_busy_lock_never_stops_on_a_projection_or_failed_sampling(settings):
    client, pg, app, events = containers(settings)
    monitor = wal.Monitor()
    monitor.latest = {**sample(now=985), "projected_breach": True}
    monitor.history.append(sample(now=985))
    falling = sample(free=3 * wal.GIB)
    assert wal.assess(settings, falling, monitor.latest, list(monitor.history), {})[
        "critical_disk"
    ]
    with (
        wal._guard_lock(settings, 0),
        patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
    ):
        with patch.object(wal, "sample_local", return_value=falling):
            monitor.tick(settings, client)
        wal._save(settings, {"version": 1, "latched": True})
        with (
            patch.object(wal, "sample_local", side_effect=RuntimeError("failed")),
            pytest.raises(RuntimeError),
        ):
            monitor.tick(settings, client)
    assert not events


def test_startup_enforces_the_latch_with_an_unusable_lock(settings, tmp_path):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True})
    (tmp_path / ".locks").touch()  # not a directory
    system_ops.reconcile_prod_workloads(client, settings)
    assert events == [app.name, pg.name]


@pytest.mark.parametrize("busy", [True, False])
def test_production_start_is_checked_even_without_the_lock(settings, tmp_path, busy):
    client, pg, app, events = containers(settings)
    with ExitStack() as held:
        if busy:
            held.enter_context(wal._guard_lock(settings, 0))
        else:
            (tmp_path / ".locks").touch()  # not a directory
        with (
            patch.object(wal, "_GUARD_WAIT", 0),
            patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)),
        ):
            wal.Monitor().tick(settings, client, local_only=True)
    assert events == [app.name, pg.name]


def test_production_start_never_stops_a_recovery_in_another_process(settings):
    client, pg, app, events = containers(settings)
    # Latched and started, but recovering=True is not saved yet.
    wal._save(settings, {"version": 1, "latched": True})
    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "_GUARD_WAIT", 0),
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
    ):
        wal.Monitor().tick(settings, client, local_only=True)
    assert not events


def test_unusable_lock_never_stops_the_monitor_but_refuses_control(
    settings, tmp_path, caplog
):
    client, pg, app, events = containers(settings)
    (tmp_path / ".locks").touch()  # not a directory
    with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
        monitor = wal.Monitor()
        for _ in range(2):
            monitor.tick(settings, client)
        assert events[:2] == [app.name, pg.name]
        assert caplog.text.count("without its lock") == 1
        with pytest.raises(PrerequisiteNotMetError, match="Cannot take a lock"):
            wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    pg.start.assert_not_called()


def test_control_refuses_while_another_process_decides(settings):
    client, pg, app, events = containers(settings)
    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "_GUARD_WAIT", 0),
        pytest.raises(BusyError, match="Another Oduflow process"),
    ):
        wal.control(settings, client, "pause", "ALL-PRODUCTIONS")
    assert not wal.state(settings)["paused"]


def test_storage_probe_does_not_hold_up_other_processes(settings):
    def probe(*args):
        with wal._guard_lock(settings, 0):
            return {"status": "ok"}

    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch("oduflow.walg.storage_status", side_effect=probe) as probed,
    ):
        wal.Monitor().tick(settings, MagicMock())
    probed.assert_called_once()


def test_release_refuses_ineffective_archive_command(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "latched": True, "recovering": True})
    with (
        patch.object(wal, "sample_local", return_value=sample()),
        patch(
            "oduflow.walg.ensure_managed_archive",
            side_effect=PrerequisiteNotMetError("archive_mode"),
        ),
        pytest.raises(PrerequisiteNotMetError, match="archive_mode"),
    ):
        wal.control(settings, client, "release", "ALL-PRODUCTIONS")
    assert wal.state(settings)["latched"]
    app.start.assert_not_called()


def test_recovery_refuses_insufficient_headroom(settings):
    wal._save(settings, {"version": 1, "latched": True})
    client = MagicMock()
    with patch.object(wal, "sample_local", return_value=sample(free=3 * wal.GIB)):
        with pytest.raises(PrerequisiteNotMetError, match="Free more space"):
            wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    client.containers.get.assert_not_called()


def test_pause_retains_archive_command_and_persists(settings):
    client, pg, app, events = containers(settings)
    with (
        patch.object(wal, "cancel_attempt"),
        patch("oduflow.walg.apply_archive_command") as archive,
    ):
        wal.control(settings, client, "pause", "ALL-PRODUCTIONS")
    archive.assert_not_called()
    assert wal.state(settings)["paused"] is True
    assert (Path(settings.base_data_dir) / "walg/archive-paused").exists()


@pytest.mark.parametrize("action", ["pause", "resume"])
def test_pause_and_resume_keep_a_latch_saved_meanwhile(settings, action):
    client, pg, app, events = containers(settings)
    paused = action == "resume"
    wal._save(settings, {"version": 1, "latched": False, "paused": paused})

    def reserve_reached(*args, **kwargs):
        # The server's monitor does not wait for this process's guard lock.
        with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
            wal.Monitor().tick(settings, client)
        assert events == [app.name, pg.name]

    step = "mark_paused" if action == "pause" else "ensure_managed_archive"
    with (
        patch("oduflow.walg.write_walg_config"),
        patch("oduflow.walg.apply_walg_config_ownership"),
        patch(f"oduflow.walg.{step}", side_effect=reserve_reached),
        patch.object(wal, "cancel_attempt"),
    ):
        wal.control(settings, client, action, "ALL-PRODUCTIONS")
    guard = wal.state(settings)
    assert guard["latched"] is True
    assert guard["paused"] is not paused
    assert guard["restart_policies"][app.id] == {"Name": "unless-stopped"}


def test_latching_without_the_lock_keeps_its_holders_change(settings):
    client, pg, app, events = containers(settings)

    def pause_elsewhere(*args):
        wal._save(settings, {"version": 1, "latched": False, "paused": True})
        return sample(free=wal.GIB)

    with (
        wal._guard_lock(settings, 0),
        patch.object(wal, "sample_local", side_effect=pause_elsewhere),
    ):
        wal.Monitor().tick(settings, client)
    assert events == [app.name, pg.name]
    guard = wal.state(settings)
    assert guard["latched"] is True and guard["paused"] is True


def test_pause_does_not_block_recovery_after_backups_were_removed(settings):
    settings = replace(settings, backup=None)
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "paused": True, "latched": True})
    with (
        patch.object(wal, "sample_local", return_value=sample(free=50 * wal.GIB)),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(wal, "recovery_fence"),
    ):
        wal.control(settings, client, "recover", "ALL-PRODUCTIONS")
    pg.start.assert_called_once()
    assert wal.state(settings)["recovering"] is True


def test_root_cli_keeps_the_guard_readable_for_the_server(settings, tmp_path):
    owner = tmp_path.stat()
    root = MagicMock(st_uid=owner.st_uid + 1)  # what a root process creates
    with (
        patch.object(wal.os, "geteuid", return_value=0),
        patch.object(wal.os, "fstat", return_value=root),
        patch.object(wal.os, "fchown") as fchown,
    ):
        wal._save(settings, {"version": 1, "latched": False})
        assert fchown.call_args.args[1:] == (owner.st_uid, owner.st_gid)
        # A refused change of owner must not lose the state, even on a first run.
        Path(wal._path(settings)).unlink()
        fchown.side_effect = PermissionError(errno.EPERM, "user namespace")
        wal._save(settings, {"version": 1, "latched": True})
    assert wal.state(settings)["latched"] is True


def test_pause_does_not_disable_disk_protection(settings):
    client, pg, app, events = containers(settings)
    wal._save(settings, {"version": 1, "paused": True, "latched": False})
    with patch.object(wal, "sample_local", return_value=sample(free=wal.GIB)):
        wal.Monitor().tick(settings, client)
    pg.stop.assert_called_once()


def test_stopped_sampling_uses_read_only_daemon_volume(settings):
    client = MagicMock()
    client.containers.get.return_value.status = "exited"
    helper = client.containers.run.return_value
    helper.wait.return_value = {"StatusCode": 1}
    helper.logs.return_value = b"unavailable"
    with pytest.raises(PrerequisiteNotMetError):
        wal.sample_local(client, settings)
    args = client.containers.run.call_args.kwargs
    assert args["volumes"][settings.prod_db_volume]["mode"] == "ro"
    assert args["user"] == "postgres"
    helper.remove.assert_called_once_with(force=True, v=True)


def test_missing_image_is_not_a_missing_cluster(settings):
    client, pg, app, events = containers(settings)
    pg.status = "exited"
    client.containers.run.side_effect = docker.errors.ImageNotFound("postgres")
    wal._save(settings, {"version": 1, "latched": True})
    monitor = wal.Monitor()
    with pytest.raises(PrerequisiteNotMetError, match="image not found"):
        monitor.tick(settings, client)
    assert monitor.latest["disk_status"] == "error"
    assert events == [app.name]  # the latch is still enforced


@pytest.mark.parametrize(
    "paused,command,expected",
    [
        (False, "exit 0", 0),
        (False, "exit 137", 1),
        (True, "exit 0", 1),
        (False, "sleep 30", 1),
    ],
)
def test_archive_wrapper_never_acknowledges_failure(
    tmp_path, paused, command, expected
):
    if not paused:
        import shutil

        if not shutil.which("timeout"):
            pytest.skip("The WAL image provides GNU timeout")
    root = Path(__file__).parents[1] / "src/oduflow/templates/wal-archive.sh"
    script = (
        root.read_text()
        .replace("/tmp/oduflow-wal", str(tmp_path / "runtime"))
        .replace("/etc/walg", str(tmp_path))
        .replace("/opt/oduflow-bin", str(tmp_path))
    )
    binary = tmp_path / "wal-g"
    binary.write_text("#!/bin/sh\n" + command + "\n")
    binary.chmod(0o755)
    if paused:
        (tmp_path / "archive-paused").touch()
    result = subprocess.run(
        ["sh", "-c", script, "archive", "1", "pg_wal/segment", "segment"],
        timeout=8,
        capture_output=True,
    )
    assert result.returncode == expected
    if command == "sleep 30":
        assert "124" in (tmp_path / "runtime/last").read_text()
    if paused:
        assert not (tmp_path / "runtime/current").exists()


def test_actions_require_cluster_confirmation(settings):
    client = MagicMock()
    with pytest.raises(PrerequisiteNotMetError, match="ALL-PRODUCTIONS"):
        wal.control(settings, client, "pause", "")
    client.containers.get.assert_not_called()


def test_disk_protection_also_works_without_backup_configuration(settings):
    result = wal.assess(
        replace(settings, backup=None), sample(free=wal.GIB), None, [], {}
    )
    assert result["critical_disk"] is True
    assert result["status"] == "error"

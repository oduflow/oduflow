"""Host cron and the console share schedules without sharing a process."""

import fcntl
import json
import sys
from datetime import datetime, timezone

import pytest

from oduflow import maintenance


@pytest.fixture
def dispatcher(tmp_path, monkeypatch):
    now = datetime(2026, 12, 13, 3, 59, tzinfo=timezone.utc)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)
    lock = tmp_path / "maintenance.lock"
    calls = tmp_path / "calls"
    commands = {
        job: [
            sys.executable,
            "-c",
            "import sys; open(sys.argv[1], 'a').write(sys.argv[2] + '\\n')",
            str(calls),
            job,
        ]
        for job in maintenance.JOBS
    }
    maintenance.dispatch(tmp_path, lock, commands)
    initial = maintenance.state(tmp_path)
    schedule = {
        job: {"enabled": True, "cron": cron} for job, cron in maintenance.JOBS.items()
    }
    assert not calls.exists()
    assert initial["active"]
    assert all(not job["enabled"] for job in initial["jobs"].values())
    maintenance.save_schedule(
        tmp_path, {"paused": False, "jobs": schedule}, initial["revision"]
    )
    return lock, commands, calls


def test_upcoming_slots_and_duplicate_ticks(dispatcher, tmp_path, monkeypatch):
    lock, commands, calls = dispatcher
    assert (
        maintenance.state(tmp_path)["jobs"]["refresh-template"]["next_run"]
        == "2026-12-13T04:00+00:00"
    )
    now = datetime(2026, 12, 13, 4, 0, 3, tzinfo=timezone.utc)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)
    maintenance.dispatch(tmp_path, lock, commands)
    maintenance.dispatch(tmp_path, lock, commands)

    assert calls.read_text().splitlines() == ["refresh-template"]
    job = maintenance.state(tmp_path)["jobs"]["refresh-template"]
    assert maintenance.state(tmp_path)["history"][0]["result"] == "succeeded"
    assert job["next_run"] == "2026-12-14T04:00+00:00"


def test_busy_slot_is_recorded_and_never_retried(dispatcher, tmp_path, monkeypatch):
    lock, commands, calls = dispatcher
    now = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)

    with lock.open("a") as legacy_lock:
        fcntl.flock(legacy_lock, fcntl.LOCK_EX)
        maintenance.dispatch(tmp_path, lock, commands)
    maintenance.dispatch(tmp_path, lock, commands)

    assert not calls.exists()
    last = maintenance.state(tmp_path)["history"][0]
    assert last["result"] == "skipped"
    assert "lock was busy" in last["detail"]


def test_same_slot_and_failed_restart_result(dispatcher, tmp_path, monkeypatch):
    lock, commands, calls = dispatcher
    current = maintenance.state(tmp_path)
    schedule = {
        job: {"enabled": True, "cron": cron} for job, cron in maintenance.JOBS.items()
    }
    schedule["refresh-template"]["cron"] = "1 4 * * *"
    schedule["cleanup"]["cron"] = "1 4 * * *"
    maintenance.save_schedule(
        tmp_path, {"paused": False, "jobs": schedule}, current["revision"]
    )
    now = datetime(2026, 12, 13, 4, 1, tzinfo=timezone.utc)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)
    maintenance.dispatch(tmp_path, lock, commands)
    maintenance.dispatch(tmp_path, lock, commands)
    assert calls.read_text().splitlines() == ["refresh-template"]
    results = {
        run["job"]: run["result"] for run in maintenance.state(tmp_path)["history"]
    }
    assert results == {"refresh-template": "succeeded", "cleanup": "skipped"}

    now = now.replace(hour=6, minute=0)
    commands["restart"] = [
        sys.executable,
        "-c",
        "import sys; print('A' * 5000, flush=True); print('<restart error>', file=sys.stderr, flush=True); raise SystemExit(4)",
    ]
    maintenance.dispatch(tmp_path, lock, commands)
    status = json.loads((tmp_path / maintenance.STATUS_FILE).read_text())
    run = status["history"]["restart"][0]
    assert run["slot"] == "2026-12-13T06:00+00:00"
    assert run["result"] == "failed"
    assert run["exit_code"] == 4
    assert run["started_at"] == run["finished_at"] == now.isoformat()
    assert run["duration_seconds"] >= 0
    assert run["output_truncated"]
    assert run["output"].endswith("<restart error>\n")
    assert len(run["output"].encode()) == maintenance.OUTPUT_LIMIT
    assert len(maintenance.state(tmp_path)["history"]) == 3


@pytest.mark.parametrize(
    ("expression", "start", "expected"),
    [
        ("*/15 8-10 * * 1-5", "2026-12-13T10:00", "2026-12-14T08:00"),
        ("10,40 8,12 * * *", "2026-12-14T08:10", "2026-12-14T08:40"),
        ("0 6 15 * 7", "2026-12-13T06:00", "2026-12-15T06:00"),
        ("0 6 15 * 7", "2026-12-15T06:00", "2026-12-20T06:00"),
        ("0 0 29 2 *", "2096-03-01T00:00", "2104-02-29T00:00"),
        ("0 4 31 2 *", "2026-12-13T00:00", None),
    ],
)
def test_cron_next_run_matches_dispatch(expression, start, expected):
    cron = maintenance.Cron(expression)
    now = datetime.fromisoformat(start + "+00:00")
    next_run = cron.next_after(now)
    if expected is None:
        assert next_run is None
    else:
        assert next_run == expected + "+00:00"
        assert cron.matches(datetime.fromisoformat(next_run))


def test_legacy_schedule_and_status_upgrade_then_pause(
    dispatcher, tmp_path, monkeypatch
):
    lock, commands, calls = dispatcher
    (tmp_path / maintenance.HEARTBEAT_FILE).unlink()
    (tmp_path / maintenance.SCHEDULE_FILE).write_text(
        json.dumps(
            {
                job: {"enabled": job == "cleanup", "time": "05:00"}
                for job in maintenance.JOBS
            }
        )
    )
    (tmp_path / maintenance.STATUS_FILE).write_text(
        json.dumps(
            {
                "heartbeat": "2026-12-13T03:59:00+00:00",
                "runs": {
                    "cleanup": {
                        "slot": "2026-12-12T05:00+00:00",
                        "result": "succeeded",
                        "detail": "Exit code 0.",
                    }
                },
            }
        )
    )
    legacy = maintenance.state(tmp_path)
    assert legacy["jobs"]["cleanup"]["cron"] == "0 5 * * *"
    assert legacy["history"][0]["slot"] == "2026-12-12T05:00+00:00"
    assert not legacy["ready"]
    maintenance.dispatch(tmp_path, lock, commands)
    jobs = {
        job: {"enabled": entry["enabled"], "cron": entry["cron"]}
        for job, entry in legacy["jobs"].items()
    }
    paused = maintenance.save_schedule(
        tmp_path, {"paused": True, "jobs": jobs}, legacy["revision"]
    )
    now = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)
    maintenance.dispatch(tmp_path, lock, commands)
    assert not calls.exists()
    assert maintenance.state(tmp_path)["jobs"]["cleanup"]["next_run"] is None

    maintenance.save_schedule(
        tmp_path, {"paused": False, "jobs": jobs}, paused["revision"]
    )
    now = now.replace(day=14)
    maintenance.dispatch(tmp_path, lock, commands)
    assert calls.read_text().splitlines() == ["cleanup"]
    assert len(maintenance.state(tmp_path)["history"]) == 2


def test_long_run_result_survives_newer_skipped_slots(
    dispatcher, tmp_path, monkeypatch
):
    lock, commands, calls = dispatcher
    monkeypatch.setattr(maintenance, "HISTORY_LIMIT", 2)
    now = datetime(2026, 12, 13, 5, 0, tzinfo=timezone.utc)
    history = {}
    maintenance._claim(
        history,
        "cleanup",
        now.isoformat(timespec="minutes"),
        now,
        "running",
        "Command started.",
    )
    for minute in range(1, 4):
        skip = now.replace(minute=minute)
        maintenance._claim(
            history,
            "cleanup",
            skip.isoformat(timespec="minutes"),
            skip,
            "skipped",
            "The maintenance lock was busy.",
        )
    maintenance._write_history(tmp_path, history)
    now = now.replace(minute=4)
    monkeypatch.setattr(maintenance, "_utcnow", lambda: now)
    # The runner can recover the abandoned slot after the shared lock is released.
    maintenance.dispatch(tmp_path, lock, commands)
    records = maintenance.state(tmp_path)["history"]
    assert [run["result"] for run in records] == ["interrupted", "skipped"]
    assert records[0]["slot"] == "2026-12-13T05:00+00:00"
    assert not calls.exists()

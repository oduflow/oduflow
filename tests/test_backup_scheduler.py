import datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from oduflow import backup_scheduler as sched
from oduflow import production_registry, wal_monitor, walg
from oduflow.locking import LockManager
from oduflow.settings import BackupSettings, Settings, TeamSettings

TZ = datetime.timezone.utc


def _dt(day: int, hour: int, minute: int = 0) -> datetime.datetime:
    return datetime.datetime(2026, 7, day, hour, minute, tzinfo=TZ)


class TestLastFireTime:
    def test_today_when_passed(self):
        now = _dt(10, 8, 30)
        assert sched.last_fire_time(now, "02:00") == _dt(10, 2, 0)

    def test_yesterday_when_not_yet(self):
        now = _dt(10, 1, 30)
        assert sched.last_fire_time(now, "02:00") == _dt(9, 2, 0)

    def test_weekly_constrained(self):
        # 2026-07-10 is a Friday; the previous Sunday is 2026-07-05.
        now = _dt(10, 12, 0)
        fire = sched.last_fire_time(now, "04:30", weekday=6)
        assert fire == _dt(5, 4, 30)
        assert fire.weekday() == 6


class TestIsDue:
    def test_fire_rule_catch_up(self):
        # Server down at 02:00, first tick at 08:00: due exactly once.
        now = _dt(10, 8, 0)
        fire = _dt(10, 2, 0)
        assert sched.is_due(now, fire, _dt(9, 2, 1), None, 0) is True
        # After a success at 08:01 the same slot is no longer due.
        assert sched.is_due(now, fire, _dt(10, 8, 1), None, 0) is False

    def test_restart_after_success_does_not_double_fire(self):
        now = _dt(10, 2, 5)
        fire = _dt(10, 2, 0)
        assert sched.is_due(now, fire, _dt(10, 2, 3), None, 0) is False

    def test_failed_attempts_retry_until_cap(self):
        now = _dt(10, 3, 0)
        fire = _dt(10, 2, 0)
        last_attempt = _dt(10, 2, 30)
        assert sched.is_due(now, fire, None, last_attempt, 1) is True
        assert sched.is_due(now, fire, None, last_attempt, 3) is False
        # The next day's slot resets the attempt budget (attempt < fire).
        tomorrow_fire = _dt(11, 2, 0)
        assert sched.is_due(_dt(11, 2, 1), tomorrow_fire, None, last_attempt, 3)

    def test_future_fire_not_due(self):
        assert sched.is_due(_dt(10, 1, 0), _dt(10, 2, 0), None, None, 0) is False


@pytest.fixture
def team(tmp_path):
    data_dir = tmp_path / "team_1"
    data_dir.mkdir()
    return TeamSettings(team_id="1", data_dir=str(data_dir))


@pytest.fixture
def settings(team, tmp_path):
    return Settings(
        base_data_dir=str(tmp_path),
        prod_enabled=True,
        backup=BackupSettings(
            bucket="b", access_key="a", secret_key="s", snapshot_time="02:00"
        ),
        teams={"1": team},
    )


class TestTick:
    def test_no_backup_config_is_noop(self, team, tmp_path):
        settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
        with patch.object(sched, "_run_snapshot_job") as job:
            sched.tick(settings, LockManager())
        job.assert_not_called()

    def test_disabled_production_is_noop(self, settings):
        settings = Settings(
            base_data_dir=settings.base_data_dir,
            prod_enabled=False,
            backup=settings.backup,
            teams=settings.teams,
        )
        with patch.object(sched, "_run_snapshot_job") as job:
            sched.tick(settings, LockManager())
        job.assert_not_called()

    def test_disabled_production_does_not_start_scheduler(self, settings):
        settings = Settings(
            base_data_dir=settings.base_data_dir,
            prod_enabled=False,
            backup=settings.backup,
            teams=settings.teams,
        )
        with patch("threading.Thread") as thread:
            assert sched.start_backup_scheduler(lambda: settings, LockManager()) is None
        thread.assert_not_called()

    def test_due_snapshot_fires(self, settings, team):
        production_registry.create_production(team, "erp", {})
        with (
            patch.object(sched, "_run_snapshot_job") as job,
            patch(
                "oduflow.docker_ops.system_ops.prod_infra_exists",
                return_value=False,
            ),
        ):
            sched.tick(settings, LockManager())
        job.assert_called_once()
        assert job.call_args[0][3] == "erp"

    def test_off_schedule_skipped(self, settings, team):
        production_registry.create_production(team, "erp", {})
        production_registry.set_nested(team, "erp", "backup", {"schedule": "off"})
        with (
            patch.object(sched, "_run_snapshot_job") as job,
            patch(
                "oduflow.docker_ops.system_ops.prod_infra_exists",
                return_value=False,
            ),
        ):
            sched.tick(settings, LockManager())
        job.assert_not_called()

    def test_recent_success_not_refired(self, settings, team):
        production_registry.create_production(team, "erp", {})
        now = datetime.datetime.now().astimezone()
        production_registry.set_nested(
            team,
            "erp",
            "backup",
            {"last_snapshot_at": now.isoformat()},
        )
        with (
            patch.object(sched, "_run_snapshot_job") as job,
            patch(
                "oduflow.docker_ops.system_ops.prod_infra_exists",
                return_value=False,
            ),
        ):
            sched.tick(settings, LockManager())
        job.assert_not_called()

    def test_busy_lock_skips_and_stays_due(self, settings, team):
        production_registry.create_production(team, "erp", {})
        locks = LockManager()
        locks.acquire_env("prod:1:erp")  # simulate a deploy in flight
        now = datetime.datetime.now().astimezone()
        with patch("oduflow.backup_ops.snapshot_production") as snap:
            sched._run_snapshot_job(settings, team, locks, "erp", now, now)
        snap.assert_not_called()


class TestSlotAttemptsReset:
    """A new schedule slot resets the retry budget (the counter previously
    only ever cleared on success, starving later slots of retries)."""

    def test_new_slot_resets_attempts(self, settings, team):
        production_registry.create_production(team, "erp", {})
        # Yesterday's slot exhausted its attempts.
        production_registry.set_nested(
            team,
            "erp",
            "backup",
            {"slot_attempts": 3, "last_attempt_at": _dt(9, 2, 1).isoformat()},
        )
        fire = _dt(10, 2, 0)  # today's slot, newer than the last attempt
        with patch(
            "oduflow.backup_ops.snapshot_production", side_effect=Exception("boom")
        ):
            sched._run_snapshot_job(
                settings, team, LockManager(), "erp", _dt(10, 8), fire
            )
        backup = production_registry.get_production(team, "erp")["backup"]
        assert backup["slot_attempts"] == 1  # reset to 0, then this attempt

    def test_same_slot_increments_attempts(self, settings, team):
        production_registry.create_production(team, "erp", {})
        production_registry.set_nested(
            team,
            "erp",
            "backup",
            {"slot_attempts": 1, "last_attempt_at": _dt(10, 2, 5).isoformat()},
        )
        fire = _dt(10, 2, 0)  # same slot the last attempt already belonged to
        with patch(
            "oduflow.backup_ops.snapshot_production", side_effect=Exception("boom")
        ):
            sched._run_snapshot_job(
                settings, team, LockManager(), "erp", _dt(10, 8), fire
            )
        backup = production_registry.get_production(team, "erp")["backup"]
        assert backup["slot_attempts"] == 2  # kept and incremented


class TestBusyLockKeepsSlotDue:
    """P-M6: lock contention is not a failed try. Recording the attempt before
    acquiring the lock let three contended ticks burn the whole retry budget
    and silently skip the day's base backup / the week's prune."""

    def test_basebackup_busy_lock_does_not_spend_attempts(self, settings):
        locks = LockManager()
        locks.acquire_env("prod:__cluster__", operation="restore_cluster_pitr")
        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
            patch("oduflow.walg.backup_push") as push,
        ):
            sched._run_basebackup_job(settings, locks, _dt(10, 8), _dt(10, 3, 30))
        push.assert_not_called()
        # No attempt recorded: the slot is still due on the next tick.
        assert sched._load_cluster_state(settings).get("basebackup", {}) == {}

    def test_prune_busy_locks_do_not_spend_attempts(self, settings, team):
        from oduflow.locking import prod_backups_lock_key

        locks = LockManager()
        locks.acquire_env(
            prod_backups_lock_key(team.team_id), operation="snapshot_production"
        )
        with patch("oduflow.backup_ops.prune_backups") as prune:
            sched._run_prune_job(settings, locks, _dt(10, 8), _dt(10, 4, 30))
        prune.assert_not_called()
        assert sched._load_cluster_state(settings).get("prune", {}) == {}

    def test_basebackup_attempt_recorded_once_lock_acquired(self, settings):
        # Real work that fails still consumes an attempt (unchanged behaviour).
        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value={"status": "ok"}),
            patch("oduflow.walg.backup_push", side_effect=Exception("boom")),
        ):
            sched._run_basebackup_job(
                settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
            )
        base = sched._load_cluster_state(settings)["basebackup"]
        assert base["slot_attempts"] == 1
        assert "boom" in base["last_error"]

    def test_denied_listing_does_not_stop_base_backups(self, settings):
        storage = {"status": "error", "detail": walg.STORAGE_DENIED}
        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value=storage),
            patch("oduflow.walg.backup_push", side_effect=Exception("denied")) as push,
        ):
            sched._run_basebackup_job(
                settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
            )
        push.assert_called_once()
        assert sched._load_cluster_state(settings)["basebackup"]["slot_attempts"] == 1

    def test_waiting_for_storage_is_logged_but_not_on_every_tick(
        self, settings, caplog
    ):
        clock = 1000.0
        storage = {"status": "error", "detail": "unreachable"}
        with (
            patch.object(sched, "_storage_warn_at", 0.0),
            patch.object(sched.time, "monotonic", side_effect=lambda: clock),
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value=storage) as probe,
        ):
            for expected in (1, 1, 2):
                sched._run_basebackup_job(
                    settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
                )
                assert caplog.text.count("base backup is waiting") == expected
                clock += sched._STORAGE_WARN_SECONDS / 2
        assert probe.call_args.kwargs["timeout"] > 5  # slow storage is not down

    @pytest.mark.parametrize("status", ["ok", "error"])
    def test_backup_taken_by_another_process_during_the_probe(self, settings, status):
        done = {"last_success_at": _dt(10, 8).isoformat(), "last_error": ""}

        def probe(*args, **kwargs):
            sched._save_cluster_state(settings, {"basebackup": done})
            return {"status": status, "detail": "unreachable"}

        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", side_effect=probe),
            patch("oduflow.walg.backup_push") as push,
        ):
            sched._run_basebackup_job(
                settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
            )
        push.assert_not_called()
        assert sched._load_cluster_state(settings)["basebackup"] == done

    def test_storage_error_during_pitr_is_not_recorded(self, settings):
        # The restore itself makes the probe fail: PostgreSQL is stopped.
        locks = LockManager()
        locks.acquire_system(operation="restore_cluster_pitr")
        storage = {"status": "error", "detail": "unreachable"}
        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value=storage),
        ):
            sched._run_basebackup_job(settings, locks, _dt(10, 8), _dt(10, 3, 30))
        assert sched._load_cluster_state(settings) == {}

    def test_storage_probe_does_not_block_operator_actions(self, settings):
        locks = LockManager()

        def probe(*args, **kwargs):
            locks.acquire_system(operation="control_production_wal")
            locks.release_system()
            return {"status": "error", "detail": "unreachable"}

        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", side_effect=probe) as storage,
        ):
            sched._run_basebackup_job(settings, locks, _dt(10, 8), _dt(10, 3, 30))
        storage.assert_called_once()

    def test_basebackup_waits_for_storage_without_spending_attempts(self, settings):
        storage = {"status": "error", "detail": "unreachable"}
        with (
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.storage_status", return_value=storage),
            patch("oduflow.walg.delete_retain"),
            patch("oduflow.walg.backup_push") as push,
        ):
            for _ in range(sched._MAX_ATTEMPTS_PER_SLOT + 1):
                sched._run_basebackup_job(
                    settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
                )
            push.assert_not_called()
            base = sched._load_cluster_state(settings)["basebackup"]
            assert base == {"last_error": "unreachable"}
            storage["status"] = "ok"
            sched._run_basebackup_job(
                settings, LockManager(), _dt(10, 8), _dt(10, 3, 30)
            )
        push.assert_called_once()
        assert sched._load_cluster_state(settings)["basebackup"]["last_success_at"]


class TestRequestBaseBackup:
    @pytest.fixture(autouse=True)
    def walg_binary(self, settings, monkeypatch):
        monkeypatch.setattr(sched, "_walg_retry_at", 0.0)
        path = Path(settings.base_data_dir) / "bin" / "wal-g"
        path.parent.mkdir()
        path.touch()
        return path

    def test_next_tick_takes_a_base_backup(self, settings):
        # A recreated production cluster: the last success predates its archive.
        sched._save_cluster_state(
            settings,
            {
                "basebackup": {
                    "last_success_at": datetime.datetime.now().astimezone().isoformat()
                }
            },
        )
        sched.request_base_backup(settings)
        with (
            patch.object(sched, "_run_basebackup_job") as job,
            patch("oduflow.docker_ops.system_ops.prod_infra_exists", return_value=True),
            patch("oduflow.docker_ops.system_ops._prod_pg_running", return_value=True),
            patch("oduflow.docker_ops.client.get_client"),
        ):
            sched.tick(settings, LockManager())
        job.assert_called_once()

    def test_missing_walg_is_downloaded_without_a_deploy(self, settings, walg_binary):
        walg_binary.unlink()
        sched.request_base_backup(settings)
        clock = 1000.0
        with (
            patch.object(sched, "_run_basebackup_job") as job,
            patch.object(sched, "_run_prune_job") as prune,
            patch.object(sched.time, "monotonic", side_effect=lambda: clock),
            patch("oduflow.docker_ops.system_ops.prod_infra_exists", return_value=True),
            patch("oduflow.docker_ops.system_ops._prod_pg_running", return_value=True),
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.ensure_walg", side_effect=RuntimeError("offline")) as e,
        ):
            sched.tick(settings, LockManager())
            clock += sched.TICK_SECONDS
            sched.tick(settings, LockManager())
            assert e.call_count == 1  # an offline server is not retried every tick
            assert prune.call_count == 2  # other jobs do not need wal-g
            job.assert_not_called()  # and the slot keeps its attempts
            e.side_effect = None
            clock += sched._WALG_RETRY_SECONDS
            sched.tick(settings, LockManager())
            assert e.call_count == 2
            job.assert_called_once()

    def test_missing_walg_is_downloaded_while_protection_is_active(
        self, settings, walg_binary
    ):
        # Recovery must be able to upload the queue that filled the disk.
        walg_binary.unlink()
        wal_monitor._save(settings, {"version": 1, "latched": True})
        with (
            patch.object(sched, "_run_snapshot_job") as snapshot,
            patch.object(sched, "_run_basebackup_job") as job,
            patch.object(sched, "_run_prune_job") as prune,
            patch("oduflow.docker_ops.system_ops.prod_infra_exists", return_value=True),
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.ensure_walg") as ensure,
        ):
            sched.tick(settings, LockManager())
        ensure.assert_called_once()
        for other in (snapshot, job, prune):
            other.assert_not_called()

    def test_installed_walg_is_not_downloaded_again(self, settings):
        with (
            patch.object(sched, "_run_basebackup_job"),
            patch.object(sched, "_run_prune_job"),
            patch("oduflow.docker_ops.system_ops.prod_infra_exists", return_value=True),
            patch("oduflow.docker_ops.system_ops._prod_pg_running", return_value=True),
            patch("oduflow.docker_ops.client.get_client"),
            patch("oduflow.walg.ensure_walg") as ensure,
        ):
            sched.tick(settings, LockManager())
        ensure.assert_not_called()

    def test_stopped_cluster_waits_without_spending_attempts(self, settings):
        sched.request_base_backup(settings)
        with (
            patch.object(sched, "_run_basebackup_job") as job,
            patch("oduflow.docker_ops.system_ops.prod_infra_exists", return_value=True),
            patch("oduflow.docker_ops.system_ops._prod_pg_running", return_value=False),
            patch("oduflow.docker_ops.client.get_client"),
        ):
            sched.tick(settings, LockManager())
        job.assert_not_called()
        assert sched._load_cluster_state(settings)["basebackup"] == {}


def test_prune_retries_only_the_busy_team(settings, tmp_path):
    from dataclasses import replace

    from oduflow.locking import prod_backups_lock_key

    busy = TeamSettings(team_id="2", data_dir=str(tmp_path / "busy"))
    settings = replace(settings, teams={**settings.teams, "2": busy})
    locks = LockManager()
    with patch(
        "oduflow.backup_ops.prune_backups", return_value={"deleted_snapshots": []}
    ) as prune:
        with locks.env_lock(prod_backups_lock_key("2")):
            for i in range(3):
                sched._run_prune_job(settings, locks, _dt(10, 8, i), _dt(10, 4, 30))
        sched._run_prune_job(settings, locks, _dt(10, 9), _dt(10, 4, 30))
        assert [c.args[1].team_id for c in prune.call_args_list] == ["1", "2"]


def test_prune_does_not_overwrite_concurrent_base_backup_state(settings):
    saved = {"basebackup": {"last_success_at": _dt(10, 8).isoformat()}}

    def finish_backup(*args):
        sched._save_cluster_state(settings, saved)
        return {"deleted_snapshots": []}

    with patch("oduflow.backup_ops.prune_backups", side_effect=finish_backup):
        sched._run_prune_job(settings, LockManager(), _dt(10, 8), _dt(10, 4, 30))
    assert sched._load_cluster_state(settings)["basebackup"] == saved["basebackup"]


def test_retention_failure_does_not_repeat_committed_base_backup(settings):
    locks = LockManager()
    with (
        patch("oduflow.docker_ops.client.get_client"),
        patch.object(walg, "storage_status", return_value={"status": "ok"}),
        patch.object(walg, "backup_push") as push,
        patch.object(
            walg, "delete_retain", side_effect=RuntimeError("storage unavailable")
        ),
    ):
        for _ in range(2):
            sched._run_basebackup_job(settings, locks, _dt(10, 8), _dt(10, 3, 30))
    push.assert_called_once()
    state = sched._load_cluster_state(settings)["basebackup"]
    assert state["last_success_at"] == _dt(10, 8).isoformat()
    assert "retention" in state["last_error"]

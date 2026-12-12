import os
import subprocess
import threading
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow import wal_monitor, walg
from oduflow.docker_ops import production_ops, system_ops
from oduflow.errors import PrerequisiteNotMetError
from oduflow.settings import BackupSettings, Settings


@pytest.fixture
def settings(tmp_path):
    return Settings(
        base_data_dir=str(tmp_path),
        backup=BackupSettings(bucket="test", access_key="a", secret_key="s"),
    )


@pytest.fixture(autouse=True)
def reset_registries():
    for registry in (
        wal_monitor._monitors,
        wal_monitor._emergency,
        wal_monitor._policies,
        walg._readiness,
    ):
        registry.clear()
    yield
    for registry in (
        wal_monitor._monitors,
        wal_monitor._emergency,
        wal_monitor._policies,
        walg._readiness,
    ):
        registry.clear()


@pytest.fixture
def monitor():
    with (
        patch.object(wal_monitor.Monitor, "tick"),
        patch.object(wal_monitor, "cancel_attempt"),
    ):
        yield


@pytest.mark.parametrize("initial", ["/bin/true", "", "legacy wal-push"])
def test_start_confirms_managed_command_without_storage(settings, monitor, initial):
    expected = walg.archive_command(True)
    with (
        patch.object(walg, "_pg_probe", side_effect=["on", initial, expected]),
        patch.object(walg, "apply_archive_command") as apply,
        patch.object(walg, "storage_status") as storage,
    ):
        walg.prepare_archiving(MagicMock(), settings)
    assert apply.call_args.kwargs == {"enabled": True}
    storage.assert_not_called()


def test_start_rejects_disabled_archive_mode(settings, monitor):
    with patch.object(walg, "_pg_probe", return_value="off"):
        with pytest.raises(PrerequisiteNotMetError, match="archive_mode"):
            walg.prepare_archiving(MagicMock(), settings)
    readiness = walg.readiness_status(settings)
    assert readiness["status"] == "error"
    assert "archive_mode" in readiness["detail"]


@pytest.mark.parametrize("step", ["tick", "command"])
def test_docker_failure_is_reported_as_a_readable_error(settings, step):
    failure = docker.errors.APIError("secret-data")
    with (
        patch.object(
            wal_monitor.Monitor,
            "tick",
            side_effect=failure if step == "tick" else None,
        ),
        patch.object(walg, "ensure_managed_archive", side_effect=failure),
        pytest.raises(PrerequisiteNotMetError, match="readiness check failed"),
    ):
        walg.prepare_archiving(MagicMock(), settings)
    assert walg.readiness_status(settings)["detail"] == (
        "Production WAL readiness check failed"
    )


def test_start_rejects_noop_that_survived_reload(settings, monitor):
    with (
        patch.object(walg, "_pg_probe", side_effect=["on", "/bin/true", "/bin/true"]),
        patch.object(walg, "apply_archive_command"),
        patch.object(walg.time, "monotonic", side_effect=[0, 11]),
        pytest.raises(PrerequisiteNotMetError, match="did not become active"),
    ):
        walg.prepare_archiving(MagicMock(), settings)


def test_latch_blocks_preflight_before_generating_wal(settings):
    wal_monitor._save(settings, {"version": 1, "latched": True})
    with patch.object(walg, "_pg_probe") as sql:
        with pytest.raises(PrerequisiteNotMetError, match="protection"):
            walg.prepare_archiving(MagicMock(), settings)
    sql.assert_not_called()


def test_provisioning_propagates_preflight_failure(settings):
    client = MagicMock()
    with (
        patch.object(walg, "ensure_walg"),
        patch.object(walg, "write_walg_config"),
        patch.object(walg, "apply_walg_config_ownership"),
        patch.object(system_ops, "_ensure_prod_pg_container"),
        patch.object(system_ops, "restrict_maintenance_databases"),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "_reconcile_pg_hba"),
        patch.object(
            walg,
            "prepare_archiving",
            side_effect=PrerequisiteNotMetError("upload denied"),
        ),
        patch.object(walg, "apply_archive_command") as command,
    ):
        with pytest.raises(PrerequisiteNotMetError, match="upload denied"):
            system_ops.ensure_prod_infra(client, settings, force=True)
    command.assert_not_called()


@pytest.mark.parametrize("operation", ["start_production", "restart_production"])
def test_failed_admission_never_starts_or_restarts_application(settings, operation):
    from oduflow.settings import TeamSettings

    client = MagicMock()
    with (
        patch("oduflow.production_registry.get_production"),
        patch.object(production_ops, "get_client", return_value=client),
        patch.object(
            production_ops,
            "ensure_prod_infra",
            side_effect=PrerequisiteNotMetError("write denied"),
        ),
        patch.object(production_ops, "_require_container") as app,
    ):
        with pytest.raises(PrerequisiteNotMetError, match="write denied"):
            getattr(production_ops, operation)(
                settings, TeamSettings(team_id="1"), "erp"
            )
    app.assert_not_called()


def _run_sample_script(pgdata):
    script = (
        Path(__file__).parents[1] / "src/oduflow/templates/wal-sample.sh"
    ).read_text()
    return subprocess.run(
        ["sh", "-c", script],
        env={**os.environ, "PGDATA": str(pgdata)},
        capture_output=True,
        timeout=60,
    )


def test_sampling_survives_segments_vanishing_mid_scan(tmp_path):
    if subprocess.run(["df", "-B1", str(tmp_path)], capture_output=True).returncode:
        pytest.skip("The PostgreSQL image provides GNU df -B1")
    # The archiver recycles segments and .ready files while we walk them, so a
    # strict find would fail the sample and block every production operation.
    wal_dir = tmp_path / "pg_wal"
    (wal_dir / "archive_status").mkdir(parents=True)

    def populate():
        for index in range(300):
            (wal_dir / f"{index:024X}").write_bytes(b"x" * 16)
            (wal_dir / "archive_status" / f"{index:024X}.ready").touch()

    def churn():
        for path in sorted(wal_dir.rglob("*")):
            if path.is_file():
                path.unlink(missing_ok=True)

    for _ in range(5):
        populate()
        worker = threading.Thread(target=churn)
        worker.start()
        try:
            result = _run_sample_script(tmp_path)
        finally:
            worker.join()
        assert result.returncode == 0, result.stderr
        assert b"READY" in result.stdout


def test_sampling_fails_when_the_wal_directory_is_missing(tmp_path):
    (tmp_path / "pg_wal").mkdir()
    assert _run_sample_script(tmp_path).returncode != 0  # no archive_status

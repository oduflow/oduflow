"""Unit tests for backup_ops helpers that need no Docker/S3."""

from __future__ import annotations

import datetime as dt
import hashlib
import os
from contextlib import ExitStack
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from oduflow import backup_ops
from oduflow.docker_ops import pgvector, production_ops
from oduflow.errors import ExternalCommandError, PrerequisiteNotMetError
from oduflow.naming import get_filestore_paths, get_restore_db_names
from oduflow.settings import BackupSettings, Settings, TeamSettings


class TestBackupStatus:
    @pytest.mark.parametrize("failed_part", ["archiver", "inventory"])
    def test_partial_status_survives_independent_probe_failure(
        self, tmp_path, failed_part
    ):
        team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team_1"))
        settings = Settings(
            base_data_dir=str(tmp_path),
            backup=BackupSettings(bucket="b", access_key="a", secret_key="s"),
            teams={"1": team},
        )
        archiver = {"archived_count": 0, "failed_count": 50}
        with (
            patch.object(backup_ops, "get_client"),
            patch.object(
                backup_ops.production_registry, "list_productions", return_value={}
            ),
            patch.object(backup_ops.s3_client, "check_s3", return_value={"ok": True}),
            patch(
                "oduflow.walg.archiver_status",
                return_value=archiver,
                side_effect=RuntimeError("PG unavailable")
                if failed_part == "archiver"
                else None,
            ),
            patch(
                "oduflow.walg.backup_list",
                return_value=[],
                side_effect=RuntimeError("TLS failure")
                if failed_part == "inventory"
                else None,
            ),
        ):
            result = backup_ops.backup_status(settings, team)
        if failed_part == "inventory":
            assert result["walg"]["archiver"] == archiver
            assert result["walg"]["error"] == "TLS failure"
        else:
            assert result["walg"]["archiver_error"] == "PG unavailable"
            assert result["walg"]["base_backups"] == 0


class _FakeApi:
    def __init__(self, frames, exit_code):
        self._frames = frames
        self._exit = exit_code

    def exec_create(self, container_id, cmd):
        return {"Id": "exec-1"}

    def exec_start(self, exec_id, stream, demux):
        return iter(self._frames)

    def exec_inspect(self, exec_id):
        return {"ExitCode": self._exit}


class _FakeContainer:
    def __init__(self, frames, exit_code):
        self.id = "cid"
        self.client = type("_C", (), {"api": _FakeApi(frames, exit_code)})()


class TestDumpStream:
    def test_yields_stdout_and_ignores_stderr_on_success(self):
        container = _FakeContainer(
            [(b"a", None), (None, b"NOTICE: ..."), (b"b", None)], exit_code=0
        )
        assert list(backup_ops._dump_stream(container, "odoo", "db")) == [b"a", b"b"]

    def test_raises_on_nonzero_exit_after_streaming(self):
        # pg_dump emits some output, then dies mid-dump (exit 1). The generator
        # must raise after the last frame so the snapshot fails before the
        # manifest is written (no truncated dump recorded as success).
        container = _FakeContainer([(b"partial", None)], exit_code=1)
        gen = backup_ops._dump_stream(container, "odoo", "db")
        assert next(gen) == b"partial"
        with pytest.raises(ExternalCommandError):
            next(gen)

    def test_unreadable_exit_code_is_a_failure(self):
        # P-M12: exec_inspect returning ExitCode=None means the dump's status is
        # unknown — `if exit_code:` treated that as success and recorded a
        # possibly-truncated archive as a healthy snapshot.
        container = _FakeContainer([(b"partial", None)], exit_code=None)
        gen = backup_ops._dump_stream(container, "odoo", "db")
        assert next(gen) == b"partial"
        with pytest.raises(ExternalCommandError, match="could not be read"):
            next(gen)


class TestFilestoreRestore:
    def test_manifest_requires_explicit_revision(self):
        with pytest.raises(PrerequisiteNotMetError, match="no filestore revision"):
            backup_ops._filestore_revision_from_manifest({"filestore": {}})

    def test_revision_zero_is_valid(self):
        assert (
            backup_ops._filestore_revision_from_manifest({"filestore": {"revision": 0}})
            == 0
        )

    def test_empty_staged_filestore_replaces_old_files(self, tmp_path):
        live = tmp_path / "filestore"
        staged = tmp_path / "staged"
        old = tmp_path / "old"
        live.mkdir()
        staged.mkdir()
        (live / "attachment").write_text("old")

        had_previous = backup_ops._swap_restored_filestore(
            str(staged), str(live), str(old)
        )

        assert had_previous is True
        assert list(live.iterdir()) == []
        assert (old / "attachment").read_text() == "old"

    def test_failed_filestore_swap_restores_old_files(self, tmp_path, monkeypatch):
        live = tmp_path / "filestore"
        staged = tmp_path / "staged"
        old = tmp_path / "old"
        live.mkdir()
        staged.mkdir()
        (live / "attachment").write_text("old")
        (staged / "attachment").write_text("new")
        real_replace = os.replace

        def fail_staged(src, dst):
            if src == str(staged):
                raise OSError("swap failed")
            return real_replace(src, dst)

        monkeypatch.setattr(backup_ops.os, "replace", fail_staged)

        with pytest.raises(OSError, match="swap failed"):
            backup_ops._swap_restored_filestore(str(staged), str(live), str(old))

        assert (live / "attachment").read_text() == "old"
        assert (staged / "attachment").read_text() == "new"


def _restore_settings(tmp_path):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team"))
    settings = Settings(
        base_data_dir=str(tmp_path),
        db_user="odoo",
        db_password="secret",
        backup=BackupSettings(bucket="bucket", access_key="key", secret_key="secret"),
        teams={"1": team},
    )
    return settings, team


def _manifest(revision=1):
    dump = b"database dump"
    return {
        "id": "snap",
        "db": {
            "bytes": len(dump),
            "key": "db/snap.pgdump",
            "sha256": hashlib.sha256(dump).hexdigest(),
        },
        "filestore": {"revision": revision},
    }


def _restore_patches(manifest, *, container=None):
    client = MagicMock()
    pg = MagicMock()
    pg.exec_run.return_value = (0, b"")
    client.containers.get.return_value = pg
    s3 = MagicMock()

    def download(_bucket, _key, destination):
        with open(destination, "wb") as f:
            f.write(b"database dump")

    s3.download_file.side_effect = download
    return (
        client,
        pg,
        s3,
        (
            patch.object(
                backup_ops.production_registry, "get_production", return_value={}
            ),
            patch.object(backup_ops, "_load_manifest", return_value=manifest),
            patch.object(backup_ops, "get_client", return_value=client),
            patch.object(production_ops, "_get_container", return_value=container),
            patch.object(backup_ops.s3_client, "make_client", return_value=s3),
            patch.object(backup_ops, "restore_archive_as_role"),
            patch.object(
                backup_ops, "_dump_vector", return_value=pgvector.DumpVector()
            ),
            patch.object(
                production_ops,
                "load_credentials",
                return_value={"pg_user": "prod_user", "pg_password": "pw"},
            ),
            patch.object(backup_ops, "reassign_db_ownership"),
            patch.object(backup_ops, "drop_signaling_sequences"),
            patch.object(backup_ops, "filestore_storage", return_value=MagicMock()),
        ),
    )


@pytest.mark.parametrize("revision,files", [(0, 0), (1, 3)])
def test_snapshot_restore_records_actual_filestore_count(tmp_path, revision, files):
    settings, team = _restore_settings(tmp_path)
    # Older manifests may contain a revision without a file count.
    _client, _pg, _s3, patches = _restore_patches(_manifest(revision))
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        restore = stack.enter_context(
            patch.object(
                backup_ops.chunkstore, "restore", return_value={"files": files}
            )
        )
        nested = stack.enter_context(
            patch.object(backup_ops.production_registry, "set_nested")
        )
        backup_ops.restore_production(settings, team, "erp", "snap")

    assert restore.called == bool(revision)
    nested.assert_called_once_with(
        team,
        "erp",
        "backup",
        {"last_restore_id": "snap", "last_filestore_files": files},
    )


def test_chunk_restore_failure_happens_before_live_database_swap(tmp_path):
    settings, team = _restore_settings(tmp_path)
    manifest = _manifest()
    _client, _pg, _s3, patches = _restore_patches(manifest)
    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(
            patch.object(
                backup_ops.chunkstore, "restore", side_effect=OSError("chunk failed")
            )
        )
        sql = stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        with pytest.raises(OSError, match="chunk failed"):
            backup_ops.restore_production(settings, team, "erp", "snap")

    statements = [call.args[2] for call in sql.call_args_list]
    assert not any("ALTER DATABASE" in statement for statement in statements)


def test_filestore_preparation_failure_does_not_stop_production(tmp_path):
    settings, team = _restore_settings(tmp_path)
    container = MagicMock(status="running")
    manifest = _manifest()
    _client, _pg, _s3, patches = _restore_patches(manifest, container=container)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(
            patch.object(
                backup_ops.chunkstore, "restore", side_effect=OSError("chunk failed")
            )
        )
        with pytest.raises(OSError, match="chunk failed"):
            backup_ops.restore_production(settings, team, "erp", "snap")

    container.stop.assert_not_called()
    container.start.assert_not_called()


def test_filestore_swap_failure_rolls_database_back(tmp_path):
    settings, team = _restore_settings(tmp_path)
    manifest = _manifest()
    _client, _pg, _s3, patches = _restore_patches(manifest)
    db_name = production_ops.prod_db_name(team, "erp")
    staged, previous = get_restore_db_names(team.team_id, "erp")

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(patch.object(backup_ops.chunkstore, "restore"))
        nested = stack.enter_context(
            patch.object(backup_ops.production_registry, "set_nested")
        )
        stack.enter_context(
            patch.object(
                backup_ops,
                "_swap_restored_filestore",
                side_effect=OSError("filestore swap failed"),
            )
        )
        sql = stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        with pytest.raises(OSError, match="filestore swap failed"):
            backup_ops.restore_production(settings, team, "erp", "snap")

    nested.assert_not_called()
    statements = [call.args[2] for call in sql.call_args_list]
    assert f'ALTER DATABASE "{db_name}" RENAME TO "{previous}";' in statements
    assert f'ALTER DATABASE "{staged}" RENAME TO "{db_name}";' in statements
    assert f'ALTER DATABASE "{db_name}" RENAME TO "{staged}";' in statements
    assert f'ALTER DATABASE "{previous}" RENAME TO "{db_name}";' in statements


def _env_restore_settings(tmp_path):
    """Settings WITHOUT [backup]: restore-from-environment needs no S3."""
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team"))
    settings = Settings(
        base_data_dir=str(tmp_path),
        db_user="odoo",
        db_password="secret",
        teams={"1": team},
    )
    return settings, team


def _env_restore_patches(*, container=None, source_env=None, copy_result=None):
    client = MagicMock()
    pg = MagicMock()
    pg.exec_run.return_value = (0, b"")
    client.containers.get.return_value = pg
    if source_env is None:
        source_env = {
            "container": MagicMock(status="running"),
            "template": "",
            "head_commit": "",
        }
    return (
        client,
        source_env,
        (
            patch.object(
                backup_ops.production_registry, "get_production", return_value={}
            ),
            patch.object(backup_ops.production_registry, "update_production"),
            patch.object(backup_ops.production_registry, "set_nested"),
            patch.object(backup_ops, "database_uses_vector", return_value=False),
            patch.object(backup_ops, "get_client", return_value=client),
            patch.object(production_ops, "_source_env_info", return_value=source_env),
            patch.object(production_ops, "_get_container", return_value=container),
            patch.object(
                production_ops,
                "_copy_env_data_into_production",
                return_value=copy_result or [],
            ),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch.object(production_ops, "append_deploy"),
            patch.object(
                production_ops,
                "load_credentials",
                return_value={"pg_user": "prod_user", "pg_password": "pw"},
            ),
            patch.object(backup_ops, "reassign_db_ownership"),
            patch.object(backup_ops, "drop_signaling_sequences"),
        ),
    )


def test_env_restore_swaps_staged_pair_without_backup_config(tmp_path):
    settings, team = _env_restore_settings(tmp_path)
    prod_container = MagicMock(status="running")
    _client, _env, patches = _env_restore_patches(container=prod_container)
    db_name = production_ops.prod_db_name(team, "erp")
    staged, previous = get_restore_db_names(team.team_id, "erp")

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        sql = stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        nested = stack.enter_context(
            patch.object(backup_ops.production_registry, "set_nested")
        )
        result = backup_ops.restore_production_from_environment(
            settings, team, "erp", "feature-x"
        )

    # A restored (possibly empty) filestore must not trip the empty-mount guard.
    nested.assert_called_once_with(team, "erp", "backup", {"last_filestore_files": 0})
    statements = [call.args[2] for call in sql.call_args_list]
    # The scoped role takes ownership after extension provisioning.
    assert [
        call.args[0][-1]
        for call in _client.containers.get.return_value.exec_run.call_args_list
    ] == [
        f'CREATE DATABASE "{staged}" OWNER "{settings.db_user}" TEMPLATE template0;',
        f'REVOKE ALL ON DATABASE "{staged}" FROM PUBLIC;',
        f'ALTER DATABASE "{staged}" OWNER TO "prod_user";',
        'ALTER SCHEMA public OWNER TO "prod_user";',
    ]
    assert f'ALTER DATABASE "{db_name}" RENAME TO "{previous}";' in statements
    assert f'ALTER DATABASE "{staged}" RENAME TO "{db_name}";' in statements
    prod_container.stop.assert_called_once_with()
    prod_container.start.assert_called_once_with()
    assert result["healthy"] is True
    assert result["source_environment"] == "feature-x"
    assert result["warning"] == ""


def test_snapshot_skips_occupied_keys_without_a_local_cache(tmp_path):
    from oduflow.chunkstore import LocalStorage

    settings, team = _restore_settings(tmp_path)
    backup_ops.production_registry.create_production(team, "erp", {})
    storage = LocalStorage(str(tmp_path / "store"))
    # Neither a manifest with a missing dump nor an orphan dump may be reused.
    storage.put("manifests/20241231T235959Z.json", b"existing manifest")
    storage.put("db/20250101T000000Z.pgdump", b"existing dump")
    now = dt.datetime(2024, 12, 31, 23, 59, 59, tzinfo=dt.timezone.utc)
    with (
        patch.object(backup_ops, "_now_utc", return_value=now),
        patch.object(backup_ops, "get_client"),
        patch.object(backup_ops, "scoped_dump_role", return_value="prod_user"),
        patch.object(backup_ops.s3_client, "make_client") as s3,
        patch.object(
            backup_ops.s3_client.S3Storage, "exists", side_effect=storage.exists
        ),
        patch.object(
            backup_ops.s3_client, "multipart_upload_stream", return_value=42
        ) as upload,
    ):
        snapshot = backup_ops.snapshot_production(settings, team, "erp")

    prefix = backup_ops._snapshot_prefix(settings.backup, team, "erp")
    assert snapshot["id"] == "20250101T000001Z"
    assert snapshot["created_at"] == now.isoformat()
    assert upload.call_args.args[2] == f"{prefix}/db/20250101T000001Z.pgdump"
    assert s3.return_value.put_object.call_args.kwargs["Key"] == (
        f"{prefix}/manifests/20250101T000001Z.json"
    )


def test_snapshot_does_not_upload_when_key_lookup_fails(tmp_path):
    settings, team = _restore_settings(tmp_path)
    backup_ops.production_registry.create_production(team, "erp", {})
    with (
        patch.object(backup_ops, "get_client"),
        patch.object(backup_ops, "scoped_dump_role", return_value="prod_user"),
        patch.object(backup_ops.s3_client, "make_client") as s3,
        patch.object(
            backup_ops.s3_client.S3Storage, "exists", side_effect=TimeoutError
        ),
        patch.object(
            backup_ops.s3_client, "multipart_upload_stream", return_value=42
        ) as upload,
        pytest.raises(TimeoutError),
    ):
        backup_ops.snapshot_production(settings, team, "erp")
    upload.assert_not_called()
    s3.return_value.put_object.assert_not_called()


def test_env_restore_keeps_empty_mount_guard_for_next_snapshot(tmp_path):
    settings, team = _restore_settings(tmp_path)
    registry = backup_ops.production_registry
    registry.create_production(team, "erp", {"backup": {"last_filestore_files": 9}})
    set_nested = registry.set_nested
    _client, _env, patches = _env_restore_patches()

    def stage_files(*args, filestore_dest):
        root = Path(filestore_dest)
        (root / "aa").mkdir()
        (root / "aa" / "attachment").write_bytes(b"data")
        (root / "empty").touch()
        (root / "link").symlink_to("aa/attachment")
        (root / "linked-dir").symlink_to("aa")
        return []

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        stack.enter_context(patch.object(registry, "set_nested", set_nested))
        stack.enter_context(
            patch.object(
                production_ops,
                "_copy_env_data_into_production",
                side_effect=stage_files,
            )
        )
        backup_ops.restore_production_from_environment(settings, team, "erp", "feature")

    assert registry.get_production(team, "erp")["backup"]["last_filestore_files"] == 2
    live = Path(production_ops.prod_filestore_dir(team, "erp"))
    live.rename(live.with_name("offline"))
    with (
        patch.object(backup_ops, "get_client"),
        patch.object(backup_ops, "scoped_dump_role", return_value="prod_user"),
        patch.object(backup_ops.s3_client, "make_client") as s3,
        patch.object(backup_ops.s3_client.S3Storage, "exists", return_value=False),
        patch.object(backup_ops.s3_client, "multipart_upload_stream", return_value=42),
        pytest.raises(PrerequisiteNotMetError, match="unexpectedly became empty"),
    ):
        backup_ops.snapshot_production(settings, team, "erp")
    s3.return_value.put_object.assert_not_called()


def test_env_restore_copy_failure_leaves_production_running(tmp_path):
    settings, team = _env_restore_settings(tmp_path)
    prod_container = MagicMock(status="running")
    _client, _env, patches = _env_restore_patches(container=prod_container)
    staged, _ = get_restore_db_names(team.team_id, "erp")

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(
            patch.object(
                production_ops,
                "_copy_env_data_into_production",
                side_effect=OSError("copy failed"),
            )
        )
        sql = stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        with pytest.raises(OSError, match="copy failed"):
            backup_ops.restore_production_from_environment(
                settings, team, "erp", "feature-x"
            )

    statements = [call.args[2] for call in sql.call_args_list]
    assert not any("ALTER DATABASE" in statement for statement in statements)
    # The staged database is cleaned, the live one untouched.
    assert f'DROP DATABASE IF EXISTS "{staged}" WITH (FORCE);' in statements
    prod_container.stop.assert_not_called()


def test_env_restore_does_not_probe_a_stopped_production(tmp_path):
    """A production stopped before the restore is left stopped on purpose, so
    probing it would burn the full 180 s timeout and then brand a successful
    restore as a failed deploy."""
    settings, team = _env_restore_settings(tmp_path)
    prod_container = MagicMock(status="exited")
    _client, _env, patches = _env_restore_patches(container=prod_container)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        wait = stack.enter_context(
            patch.object(production_ops, "wait_production_healthy", return_value=False)
        )
        update = stack.enter_context(
            patch.object(backup_ops.production_registry, "update_production")
        )
        deploy = stack.enter_context(patch.object(production_ops, "append_deploy"))
        stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        result = backup_ops.restore_production_from_environment(
            settings, team, "erp", "feature-x"
        )

    wait.assert_not_called()
    assert result["healthy"] is True
    # Not marked unhealthy, and the deploy record is a success.
    assert not any(
        call.args[2].get("unhealthy") for call in update.call_args_list if call.args[2:]
    )
    assert deploy.call_args[0][2]["status"] == "success"
    assert "stopped" in deploy.call_args[0][2]["note"]


def test_env_restore_still_probes_a_running_production(tmp_path):
    settings, team = _env_restore_settings(tmp_path)
    prod_container = MagicMock(status="running")
    _client, _env, patches = _env_restore_patches(container=prod_container)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        wait = stack.enter_context(
            patch.object(production_ops, "wait_production_healthy", return_value=False)
        )
        deploy = stack.enter_context(patch.object(production_ops, "append_deploy"))
        stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        result = backup_ops.restore_production_from_environment(
            settings, team, "erp", "feature-x"
        )

    wait.assert_called_once()
    assert result["healthy"] is False
    assert deploy.call_args[0][2]["status"] == "rollback_failed"


def test_env_restore_refuses_when_filestore_does_not_fit(tmp_path):
    """The staging directory shares a volume with the live production's
    filestore and PGDATA, so an oversized source must be refused up front."""
    settings, team = _env_restore_settings(tmp_path)
    _client, _env, patches = _env_restore_patches(container=MagicMock(status="running"))

    src = get_filestore_paths("feature-x", team.workspaces_dir)["merged"]
    os.makedirs(src, exist_ok=True)
    with open(os.path.join(src, "blob"), "wb") as fh:
        fh.write(b"x" * 4096)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(
            patch.object(
                backup_ops.shutil,
                "disk_usage",
                return_value=SimpleNamespace(total=0, used=0, free=1),
            )
        )
        sql = stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        with pytest.raises(PrerequisiteNotMetError, match="Not enough free disk"):
            backup_ops.restore_production_from_environment(
                settings, team, "erp", "feature-x"
            )

    # Refused before any database work.
    sql.assert_not_called()


def test_env_restore_warns_about_sanitized_provenance(tmp_path):
    settings, team = _env_restore_settings(tmp_path)
    source_env = {
        "container": MagicMock(status="running"),
        "template": "prod-erp",
        "head_commit": "",
    }
    _client, _env, patches = _env_restore_patches(source_env=source_env)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(patch.object(backup_ops, "_exec_sql"))
        result = backup_ops.restore_production_from_environment(
            settings, team, "erp", "feature-x"
        )

    assert any("sanitized" in note for note in result["notes"])


def test_failed_database_compensation_keeps_production_stopped(tmp_path):
    settings, team = _restore_settings(tmp_path)
    container = MagicMock(status="running")
    manifest = _manifest()
    _client, _pg, _s3, patches = _restore_patches(manifest, container=container)

    with ExitStack() as stack:
        for patcher in patches:
            stack.enter_context(patcher)
        stack.enter_context(patch.object(backup_ops.chunkstore, "restore"))
        stack.enter_context(
            patch.object(
                backup_ops,
                "_swap_restored_filestore",
                side_effect=OSError("filestore swap failed"),
            )
        )
        stack.enter_context(
            patch.object(
                backup_ops,
                "_rollback_database_swap",
                side_effect=OSError("database rollback failed"),
            )
        )
        with pytest.raises(OSError, match="database rollback failed"):
            backup_ops.restore_production(settings, team, "erp", "snap")

    container.stop.assert_called_once_with()
    container.start.assert_not_called()


class TestClusterPitr:
    """Operator-only cluster PITR (moved off the MCP surface): a failed
    restore must not leave every production stopped, a missing [backup]
    section must fail before anything is stopped, and the system lock must
    exclude running production operations."""

    @staticmethod
    def _settings_with_backup(tmp_path):
        return Settings(
            base_data_dir=str(tmp_path),
            backup=BackupSettings(bucket="b", access_key="k", secret_key="s"),
            teams={"1": TeamSettings(team_id="1", data_dir=str(tmp_path / "team_1"))},
        )

    @staticmethod
    def _locks():
        from oduflow.locking import LockManager

        return LockManager()

    def test_wrong_confirmation_is_rejected_before_locking(self, tmp_path):
        locks = MagicMock()
        with pytest.raises(PrerequisiteNotMetError, match="RESTORE-CLUSTER"):
            backup_ops.restore_cluster_pitr(
                self._settings_with_backup(tmp_path), locks, confirm="yes"
            )
        locks.acquire_system.assert_not_called()

    def test_failed_restore_restarts_stopped_productions(self, tmp_path):
        container = MagicMock(status="running")
        settings = self._settings_with_backup(tmp_path)

        with (
            patch.object(backup_ops, "get_client", return_value=MagicMock()),
            patch.object(
                backup_ops.production_registry,
                "list_productions",
                return_value={"erp": {}},
            ),
            patch.object(
                backup_ops.production_ops, "_get_container", return_value=container
            ),
            patch.object(production_ops, "start_production") as start,
            patch.object(production_ops, "recheck_production_health") as check,
            patch(
                "oduflow.walg.pitr_restore_cluster",
                side_effect=PrerequisiteNotMetError("wal-g exploded"),
            ),
        ):
            with pytest.raises(PrerequisiteNotMetError, match="wal-g exploded"):
                backup_ops.restore_cluster_pitr(
                    settings,
                    self._locks(),
                    confirm="RESTORE-CLUSTER",
                )

        # The production we stopped was brought back up before the error
        # surfaced, instead of every team being left offline.
        container.stop.assert_called_once()
        start.assert_called_once_with(
            settings, settings.teams["1"], "erp", defer_health=True
        )
        check.assert_called_once()

    def test_all_stopped_productions_start_before_health_checks(
        self, tmp_path, monkeypatch
    ):
        from oduflow import production_registry, walg

        settings = self._settings_with_backup(tmp_path)
        team = settings.teams["1"]
        containers = {
            name: MagicMock(status="running") for name in ("crm", "erp", "web")
        }
        containers["crm"].start.side_effect = RuntimeError("start failed")
        for name in containers:
            production_registry.create_production(
                team, name, {"unhealthy": name == "erp"}
            )
        checked = []
        monkeypatch.setattr(backup_ops, "get_client", MagicMock())
        monkeypatch.setattr(production_ops, "get_client", MagicMock())
        monkeypatch.setattr(production_ops, "ensure_prod_infra", MagicMock())
        monkeypatch.setattr(
            production_ops,
            "_get_container",
            lambda client, settings, team, name: containers[name],
        )
        monkeypatch.setattr(
            walg,
            "pitr_restore_cluster",
            lambda *a, **kw: {"target_time": "", "displaced_data_dir": "previous"},
        )

        def check(client, settings, team, name):
            assert all(container.start.called for container in containers.values())
            checked.append(name)
            # The restored database can break an app that was healthy before PITR.
            return name != "web"

        monkeypatch.setattr(production_ops, "wait_production_healthy", check)
        result = backup_ops.restore_cluster_pitr(
            settings, self._locks(), confirm="RESTORE-CLUSTER"
        )
        assert sorted(checked) == ["erp", "web"]
        assert result["restarted"] == ["1/erp", "1/web"]
        assert result["failed"] == ["1/crm"]
        assert result["unhealthy"] == ["1/web"]
        assert production_registry.get_production(team, "web")["unhealthy"] is True
        assert production_registry.get_production(team, "erp")["unhealthy"] is False

    def test_failed_stop_loop_restarts_already_stopped_productions(self, tmp_path):
        # Two productions: the first stops cleanly, the second fails to stop.
        # The failure happens before the restore ever runs (PostgreSQL is
        # untouched), so the first production must be brought back up instead
        # of being left offline.
        ok = MagicMock(status="running")
        broken = MagicMock(status="running")
        broken.stop.side_effect = RuntimeError("stop exploded")
        settings = self._settings_with_backup(tmp_path)

        with (
            patch.object(backup_ops, "get_client", return_value=MagicMock()),
            patch.object(
                backup_ops.production_registry,
                "list_productions",
                return_value={"erp": {}, "crm": {}},
            ),
            patch.object(
                backup_ops.production_ops, "_get_container", side_effect=[ok, broken]
            ),
            patch.object(production_ops, "start_production") as start,
            patch.object(production_ops, "recheck_production_health") as check,
            patch("oduflow.walg.pitr_restore_cluster") as restore,
        ):
            with pytest.raises(RuntimeError, match="stop exploded"):
                backup_ops.restore_cluster_pitr(
                    settings,
                    self._locks(),
                    confirm="RESTORE-CLUSTER",
                )

        restore.assert_not_called()
        ok.stop.assert_called_once()
        start.assert_called_once_with(
            settings, settings.teams["1"], "erp", defer_health=True
        )
        check.assert_called_once()

    def test_missing_backup_section_fails_before_stopping(self, tmp_path):
        container = MagicMock(status="running")
        settings = Settings(
            base_data_dir=str(tmp_path),
            backup=None,
            teams={"1": TeamSettings(team_id="1", data_dir=str(tmp_path / "team_1"))},
        )
        locks = self._locks()

        with (
            patch.object(
                backup_ops.production_registry,
                "list_productions",
                return_value={"erp": {}},
            ) as list_prods,
            patch.object(
                backup_ops.production_ops, "_get_container", return_value=container
            ),
        ):
            with pytest.raises(PrerequisiteNotMetError, match=r"\[backup\]"):
                backup_ops.restore_cluster_pitr(
                    settings, locks, confirm="RESTORE-CLUSTER"
                )

        # Validation happened before the stop loop even enumerated productions,
        # and the system lock was handed back.
        list_prods.assert_not_called()
        container.stop.assert_not_called()
        locks.acquire_system(operation="test")
        locks.release_system()

    def test_cluster_pitr_excludes_a_running_production_operation(self, tmp_path):
        from oduflow.errors import BusyError
        from oduflow.locking import prod_lock_key

        locks = self._locks()
        locks.acquire_env(prod_lock_key("1", "erp"), operation="update_production")
        try:
            with pytest.raises(BusyError, match="update_production"):
                backup_ops.restore_cluster_pitr(
                    self._settings_with_backup(tmp_path),
                    locks,
                    confirm="RESTORE-CLUSTER",
                )
        finally:
            locks.release_env(prod_lock_key("1", "erp"))


@pytest.mark.parametrize(
    "failure", ["timeout", "malformed", "revision", "mismatch", "cache", "dump"]
)
def test_prune_requires_complete_manifest_inventory(tmp_path, monkeypatch, failure):
    import json

    from oduflow.chunkstore import LocalStorage

    settings, team = _restore_settings(tmp_path)
    storage = LocalStorage(str(tmp_path / "store"))
    for i in (1, 2):
        sid = f"2024010{i}T000000Z"
        manifest = {
            **_manifest(i),
            "id": sid,
            "team": team.team_id,
            "production": "erp",
            "created_at": f"2024-01-0{i}T00:00:00+00:00",
        }
        manifest["db"]["key"] = (
            f"{backup_ops._snapshot_prefix(settings.backup, team, 'erp')}/db/{sid}.pgdump"
        )
        backup_ops._cache_manifest(team, "erp", manifest)
        if i == 1 and failure == "dump":
            del manifest["db"]
        if i == 1 and failure == "revision":
            del manifest["filestore"]["revision"]
        if i == 1 and failure == "mismatch":
            manifest["id"] = "2"
        storage.put(
            f"manifests/{sid}.json",
            b"{"
            if i == 1 and failure == "malformed"
            else json.dumps(manifest).encode(),
        )
    read = storage.get

    def load(key):
        if failure == "timeout" and key == "manifests/20240101T000000Z.json":
            raise TimeoutError("S3 unavailable")
        return read(key)

    monkeypatch.setattr(
        backup_ops.production_registry, "list_productions", lambda _: {"erp": {}}
    )
    monkeypatch.setattr(backup_ops.production_registry, "get_production", lambda *_: {})
    monkeypatch.setattr(backup_ops.s3_client, "S3Storage", lambda *_: storage)
    monkeypatch.setattr(storage, "get", load)
    if failure == "cache":
        monkeypatch.setattr(
            backup_ops, "_cache_manifest", MagicMock(side_effect=OSError("disk full"))
        )
    with patch.object(backup_ops.chunkstore, "prune") as prune:
        with pytest.raises(PrerequisiteNotMetError, match="manifest"):
            backup_ops.prune_backups(settings, team)
        prune.assert_not_called()
    assert storage.list("manifests/") == [
        "manifests/20240101T000000Z.json",
        "manifests/20240102T000000Z.json",
    ]
    assert [m["id"] for m in backup_ops.list_snapshots(settings, team, "erp")] == [
        "20240101T000000Z",
        "20240102T000000Z",
    ]


def test_interactive_refresh_skips_unreadable_manifests(tmp_path, monkeypatch):
    """One truncated manifest made every refresh fail, so the operator could
    not list the valid snapshots at all. Only pruning needs all of them."""
    import json

    from oduflow.chunkstore import LocalStorage

    settings, team = _restore_settings(tmp_path)
    storage = LocalStorage(str(tmp_path / "store"))
    for i in (1, 2):
        sid = f"2024010{i}T000000Z"
        manifest = {
            **_manifest(i),
            "id": sid,
            "team": team.team_id,
            "production": "erp",
            "created_at": f"2024-01-0{i}T00:00:00+00:00",
        }
        manifest["db"]["key"] = (
            f"{backup_ops._snapshot_prefix(settings.backup, team, 'erp')}/db/{sid}.pgdump"
        )
        backup_ops._cache_manifest(team, "erp", manifest)
        storage.put(
            f"manifests/{sid}.json", b"{" if i == 1 else json.dumps(manifest).encode()
        )
    monkeypatch.setattr(
        backup_ops.production_registry, "list_productions", lambda _: {"erp": {}}
    )
    monkeypatch.setattr(backup_ops.production_registry, "get_production", lambda *_: {})
    monkeypatch.setattr(backup_ops.s3_client, "S3Storage", lambda *_: storage)

    with pytest.raises(PrerequisiteNotMetError, match="retry before pruning"):
        backup_ops.list_snapshots(settings, team, "erp", refresh=True)

    skipped: list[str] = []
    listed = backup_ops.list_snapshots(
        settings, team, "erp", refresh=True, skipped=skipped
    )
    assert [m["id"] for m in listed] == ["20240102T000000Z"]
    assert skipped == ["manifests/20240101T000000Z.json"]
    # A failed read proves nothing, so the cached copy survives.
    assert [m["id"] for m in backup_ops.list_snapshots(settings, team, "erp")] == [
        "20240101T000000Z",
        "20240102T000000Z",
    ]
    with patch.object(backup_ops.chunkstore, "prune") as prune:
        with pytest.raises(PrerequisiteNotMetError, match="manifest"):
            backup_ops.prune_backups(settings, team)
        prune.assert_not_called()


def test_failed_filestore_compensation_keeps_production_stopped(tmp_path, monkeypatch):
    settings, _ = _restore_settings(tmp_path)
    container = MagicMock()
    live, staged, old = (tmp_path / name for name in ("live", "staged", ".old-erp"))
    live.mkdir()
    staged.mkdir()
    (live / "attachment").write_text("original")
    replace = os.replace

    def fail_install(src, dst):
        if dst == str(live):
            raise OSError("read only")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_install)
    with (
        patch.object(backup_ops, "_exec_sql"),
        pytest.raises(PrerequisiteNotMetError, match=r"\.old-erp"),
    ):
        backup_ops._commit_restored_pair(
            None,
            settings,
            "erp",
            container,
            True,
            "live",
            "restore",
            "old",
            str(staged),
            str(live),
            str(old),
            "pg",
        )
    container.start.assert_not_called()
    assert (old / "attachment").read_text() == "original"


def test_failed_install_without_previous_filestore_restarts_production(
    tmp_path, monkeypatch
):
    """A production that never stored an attachment has no filestore. A failed
    install leaves exactly that state, so the rollback is complete and the
    production must come back up instead of staying stopped."""
    settings, _ = _restore_settings(tmp_path)
    container = MagicMock()
    live, staged, old = (tmp_path / name for name in ("live", "staged", ".old-erp"))
    staged.mkdir()
    replace = os.replace

    def fail_install(src, dst):
        if dst == str(live):
            raise OSError("cross-device link")
        return replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_install)
    with (
        patch.object(backup_ops, "_exec_sql"),
        patch("oduflow.wal_monitor.assert_writable"),
        pytest.raises(OSError, match="cross-device link"),
    ):
        backup_ops._commit_restored_pair(
            None,
            settings,
            "erp",
            container,
            True,
            "live",
            "restore",
            "old",
            str(staged),
            str(live),
            str(old),
            "pg",
        )
    container.stop.assert_called_once()
    container.start.assert_called_once()
    assert not live.exists()
    assert not old.exists()


def test_pre_update_snapshot_respects_other_process_pruning(tmp_path, monkeypatch):
    from oduflow.errors import BusyError
    from oduflow.locking import LockManager, prod_backups_lock_key

    settings, team = _restore_settings(tmp_path)
    directory = str(tmp_path / ".locks")
    monkeypatch.setattr(production_ops, "pre_update_hooks", [])
    monkeypatch.setattr(backup_ops, "_PRE_UPDATE_BACKUP_WAIT_SECONDS", 0.2)
    backup_ops.register_pre_update_hook(LockManager(directory))
    (hook,) = production_ops.pre_update_hooks
    with patch.object(backup_ops, "snapshot_production") as snapshot:
        with (
            LockManager(directory).env_lock(prod_backups_lock_key(team.team_id)),
            pytest.raises(BusyError, match="Skipped the pre-update snapshot"),
        ):
            hook(settings, team, "erp")
        snapshot.assert_not_called()
        hook(settings, team, "erp")
        snapshot.assert_called_once_with(settings, team, "erp", trigger="pre-update")


def test_pre_update_snapshot_waits_for_a_running_backup(tmp_path, monkeypatch):
    """A scheduled snapshot of another production holds the team's store. The
    deploy used to skip its own snapshot at once and upgrade without one."""
    import threading

    from oduflow.locking import LockManager, prod_backups_lock_key

    settings, team = _restore_settings(tmp_path)
    directory = str(tmp_path / ".locks")
    key = prod_backups_lock_key(team.team_id)
    monkeypatch.setattr(production_ops, "pre_update_hooks", [])
    locks = LockManager(directory)
    backup_ops.register_pre_update_hook(locks)
    (hook,) = production_ops.pre_update_hooks
    other = LockManager(directory)
    other.acquire_env(key, operation="scheduled backup")
    release = threading.Timer(0.3, other.release_env, args=(key,))
    release.start()
    try:
        with patch.object(backup_ops, "snapshot_production") as snapshot:
            hook(settings, team, "erp")
    finally:
        release.cancel()
    snapshot.assert_called_once_with(settings, team, "erp", trigger="pre-update")
    # The hook released the store again.
    with locks.env_lock(key):
        pass


def test_restore_checks_snapshot_identity_and_dump_prefix(tmp_path):
    settings, team = _restore_settings(tmp_path)
    with pytest.raises(PrerequisiteNotMetError, match="snapshot ID"):
        backup_ops._load_manifest(settings, team, "erp", "../other")
    sid = "20240101T000000Z"
    manifest = dict(
        _manifest(),
        id=sid,
        created_at="2024-01-01T00:00:00+00:00",
        team=team.team_id,
        production="erp",
    )
    manifest["db"]["key"] = (
        f"{backup_ops._snapshot_prefix(settings.backup, team, 'other')}/db/{sid}.pgdump"
    )
    backup_ops._cache_manifest(team, "erp", manifest)
    with pytest.raises(PrerequisiteNotMetError, match="mismatched"):
        backup_ops._load_manifest(settings, team, "erp", sid)


def test_purge_retires_only_the_confirmed_productions_snapshots(tmp_path, monkeypatch):
    import json

    from oduflow import chunkstore

    settings, team = _restore_settings(tmp_path)
    backup_ops.production_registry.create_production(team, "erp", {})
    source = tmp_path / "source"
    source.mkdir()
    (source / "shared").write_bytes(b"shared")
    store = chunkstore.LocalStorage(str(tmp_path / "chunks"))
    chunkstore.backup(str(source), store, "other")
    (source / "private").write_bytes(b"private")
    chunkstore.backup(str(source), store, "erp")
    dumps = chunkstore.LocalStorage(str(tmp_path / "dumps"))
    sid = "20240101T000000Z"
    prefix = backup_ops._snapshot_prefix(settings.backup, team, "erp")
    manifest = dict(
        _manifest(),
        id=sid,
        created_at="2024-01-01T00:00:00+00:00",
        team=team.team_id,
        production="erp",
    )
    manifest["db"]["key"] = f"{prefix}/db/{sid}.pgdump"
    dumps.put(f"manifests/{sid}.json", json.dumps(manifest).encode())
    dumps.put(f"db/{sid}.pgdump", b"database dump")
    dumps.put("db/20230101T000000Z.pgdump", b"abandoned")
    dumps.put("db/unrelated", b"untouched")

    def get_store(backup, requested):
        assert requested == prefix
        return dumps

    monkeypatch.setattr(backup_ops.s3_client, "S3Storage", get_store)
    monkeypatch.setattr(dumps, "abort_stale_dumps", MagicMock(), raising=False)
    monkeypatch.setattr(backup_ops, "filestore_storage", lambda *_: store)

    with patch.object(dumps, "delete", side_effect=OSError("storage unavailable")):
        with pytest.raises(PrerequisiteNotMetError, match="purge incomplete"):
            backup_ops.purge_production_backups(settings, team, "erp")
    assert chunkstore.list_revisions(store, "erp") == [1]
    assert backup_ops.purge_production_backups(settings, team, "erp") == 1
    assert backup_ops.list_snapshots(settings, team, "erp") == []
    assert dumps.list("") == ["db/unrelated"]
    assert chunkstore.list_revisions(store, "erp") == []
    assert chunkstore.list_revisions(store, "other") == [1]
    chunkstore.restore(store, "other", 1, str(tmp_path / "restored"))
    assert (tmp_path / "restored" / "shared").read_bytes() == b"shared"
    assert backup_ops.purge_production_backups(settings, team, "erp") == 0

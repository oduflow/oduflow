"""Crash, rollback and visibility regressions for template imports."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from unittest.mock import MagicMock

import pytest

from oduflow.docker_ops import env_ops, system_ops
from oduflow.errors import ConflictError, PrerequisiteNotMetError
from oduflow.fsutil import atomic_write_private_json
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def publication(tmp_path, monkeypatch):
    team = TeamSettings(team_id="7", data_dir=str(tmp_path))
    settings = Settings(teams={team.team_id: team})
    client = MagicMock()
    name = "shop/main"
    live_db = system_ops.get_template_db_name(name, team.team_id)
    incoming, previous = system_ops._template_scratch_databases(team, name)
    catalog = {live_db: "100", incoming: "200"}

    def sql(_client, _settings, statement, **kwargs):
        if statement.startswith("SELECT oid"):
            return catalog.get(live_db, "")
        for old, new in re.findall(
            r'ALTER DATABASE "([^"]+)" RENAME TO "([^"]+)";', statement
        ):
            assert new not in catalog
            catalog[new] = catalog.pop(old)
        return ""

    def discard(_client, _settings, _team, name, *, previous_oid=""):
        if previous_oid:
            assert catalog.get(name) == previous_oid
        catalog.pop(name, None)

    @contextmanager
    def overlays(*_args, before_unmount=None, interrupted=None):
        if before_unmount is not None:
            before_unmount({"feature": True, "stopped": False})
        if interrupted is not None:
            assert interrupted == {"feature": True, "stopped": False}
        yield env_ops.RemountResult([])

    monkeypatch.setattr(system_ops, "_exec_sql", sql)
    monkeypatch.setattr(system_ops, "_discard_import_database", discard)
    monkeypatch.setattr(system_ops, "_db_exists", lambda c, s, db: db in catalog)
    monkeypatch.setattr(env_ops, "remount_template_overlays", overlays)
    live = Path(team.get_template_dir(name))
    (live / "filestore").mkdir(parents=True)
    (live / "filestore" / "attachment").write_text("old attachment")
    (live / "dump.pgdump").write_text("old dump")
    atomic_write_private_json(str(live / "metadata.json"), {"source_dump_etag": "old"})
    staging = Path(team.get_import_staging_dir(name))
    (staging / "filestore").mkdir(parents=True)
    (staging / "filestore" / "attachment").write_text("new attachment")
    (staging / "dump.sql").write_text("new dump")
    return (
        settings,
        team,
        client,
        name,
        live_db,
        incoming,
        previous,
        catalog,
        live,
        staging,
    )


def test_restart_recovers_an_interrupted_swap_before_a_clone(publication, monkeypatch):
    (
        settings,
        team,
        client,
        name,
        live_db,
        incoming,
        previous,
        catalog,
        live,
        staging,
    ) = publication

    def process_stopped(*_args):
        raise SystemExit("process stopped before rollback")

    with monkeypatch.context() as override:
        override.setattr(system_ops, "_rollback_template_publication", process_stopped)
        with (
            pytest.raises(SystemExit),
            system_ops.publish_imported_template(
                client,
                settings,
                team,
                name,
                reload_db=True,
                dump=str(staging / "dump.sql"),
                filestore=str(staging / "filestore"),
            ),
        ):
            assert catalog == {live_db: "200", previous: "100"}
            (live / "metadata.json").write_text('{"source_dump_etag": "new"}')
            raise RuntimeError("interrupted publication")

    with pytest.raises(ConflictError, match="unfinished import"):
        with system_ops.template_snapshot_lock(team, name):
            pytest.fail("A clone could read an unfinished publication")
    system_ops.recover_template_publications(client, settings)

    with system_ops.template_snapshot_lock(team, name):
        assert catalog == {live_db: "100", incoming: "200"}
        assert (live / "dump.pgdump").read_text() == "old dump"
        assert (live / "filestore" / "attachment").read_text() == "old attachment"
        assert json.loads((live / "metadata.json").read_text()) == {
            "source_dump_etag": "old"
        }
        assert (staging / "dump.sql").read_text() == "new dump"
        assert (staging / "filestore" / "attachment").read_text() == "new attachment"


def test_clone_waits_for_the_template_and_two_replacements_commit(publication):
    (
        settings,
        team,
        client,
        name,
        live_db,
        incoming,
        previous,
        catalog,
        live,
        staging,
    ) = publication

    def publish():
        return system_ops.publish_imported_template(
            client,
            settings,
            team,
            name,
            reload_db=True,
            dump=str(staging / "dump.sql"),
            filestore=None,
        )

    clone_entered = Event()

    def clone():
        clone_entered.set()
        with system_ops.template_snapshot_lock(team, name):
            return (
                catalog[live_db],
                (live / "dump.sql").read_text(),
                (live / "metadata.json").read_text(),
            )

    with ThreadPoolExecutor(max_workers=1) as pool:
        with publish():
            read = pool.submit(clone)
            assert clone_entered.wait(timeout=2)
            assert not read.done()
            (live / "metadata.json").write_text("new metadata")
        assert read.result(timeout=2) == ("200", "new dump", "new metadata")

    catalog[incoming] = "300"
    (staging / "dump.sql").write_text("another dump")
    with publish():
        (live / "metadata.json").write_text("another metadata")
    assert catalog == {live_db: "300"}
    assert previous not in catalog
    assert (live / "filestore" / "attachment").read_text() == "old attachment"


@pytest.mark.parametrize("kind", ["dev", "prod"])
def test_collation_mismatch_blocks_network_admission(kind, monkeypatch):
    settings = Settings()
    name = settings.shared_db_container if kind == "dev" else settings.prod_db_container
    client, container = MagicMock(), MagicMock()
    container.attrs = {"NetworkSettings": {"Networks": {f"{name}-startup": {}}}}
    monkeypatch.setattr(system_ops, "_wait_pg_ready", MagicMock())
    monkeypatch.setattr(
        system_ops,
        "_exec_sql",
        MagicMock(return_value='WARNING: version mismatch\n["customer"]'),
    )

    with pytest.raises(PrerequisiteNotMetError, match="customer"):
        system_ops._admit_pg_container(client, settings, container, name)
    client.networks.get.assert_not_called()
    container.remove.assert_called_once_with(force=True)


def test_recovery_remounts_absent_overlays_and_restarts_only_the_running_environment(
    monkeypatch, tmp_path
):
    team = TeamSettings(team_id="7", data_dir=str(tmp_path))
    settings = Settings(teams={team.team_id: team})
    affected = ["feature", "stopped"]
    containers = {
        env_ops.get_resource_name(
            name, "odoo", settings.prefix, team.team_id
        ): MagicMock(status="exited")
        for name in affected
    }
    client = MagicMock()
    client.containers.get.side_effect = containers.__getitem__
    monkeypatch.setattr(
        env_ops,
        "list_environments",
        lambda *_args: [
            {"env_name": name, "template_name": "prod", "odoo_image": "odoo:18.0"}
            for name in affected
        ],
    )
    monkeypatch.setattr(
        env_ops, "overlay_mount_state", lambda path: env_ops.MOUNT_ABSENT
    )
    monkeypatch.setattr(env_ops, "_wait_unmounted", MagicMock())
    mount = MagicMock()
    monkeypatch.setattr(env_ops, "_mount_filestore", mount)

    with env_ops.remount_template_overlays(
        client, settings, team, "prod", interrupted={"feature": True, "stopped": False}
    ) as remount:
        assert remount.affected == affected
    assert [call.args[3] for call in mount.call_args_list] == affected
    running, stopped = containers.values()
    running.start.assert_called_once()
    stopped.start.assert_not_called()

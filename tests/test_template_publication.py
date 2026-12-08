"""Crash, rollback and visibility regressions for template imports."""

import json
import re
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

import docker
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


@pytest.fixture(params=["dev", "prod"])
def pg(request, tmp_path, monkeypatch):
    """A shared PostgreSQL container, started the way Oduflow starts it."""
    settings = Settings(base_data_dir=str(tmp_path), etc_dir=str(tmp_path / "etc"))
    dev = request.param == "dev"
    name = settings.shared_db_container if dev else settings.prod_db_container
    container = MagicMock(status="running")
    client = MagicMock()
    networks = {
        network: MagicMock() for network in (settings.shared_network, f"{name}-startup")
    }
    client.networks.get.side_effect = networks.__getitem__
    client.containers.get.return_value = container
    client.containers.run.return_value = container
    monkeypatch.setattr(system_ops, "_wait_pg_ready", MagicMock())
    monkeypatch.setattr(system_ops, "_resolve_conf", MagicMock())
    monkeypatch.setattr(system_ops, "_ensure_prod_pg_conf", MagicMock(return_value=""))
    sql = MagicMock(return_value="[]")
    recovery = MagicMock(return_value="f\n")
    monkeypatch.setattr(
        system_ops,
        "_exec_sql",
        lambda c, s, query, **kwargs: (
            recovery() if "pg_is_in_recovery" in query else sql(query)
        ),
    )
    monkeypatch.setattr(system_ops.time, "sleep", MagicMock())

    def attach(*attached):
        container.attrs = {"NetworkSettings": {"Networks": dict.fromkeys(attached, {})}}

    ensure = (
        system_ops._ensure_pg_container if dev else system_ops._ensure_prod_pg_container
    )
    return SimpleNamespace(
        name=name,
        settings=settings,
        client=client,
        container=container,
        sql=sql,
        recovery=recovery,
        attach=attach,
        shared=settings.shared_network,
        startup=f"{name}-startup",
        shared_net=networks[settings.shared_network],
        startup_net=networks[f"{name}-startup"],
        start=lambda: ensure(client, settings, {}),
    )


MISMATCH = 'WARNING: version mismatch\n["customer", "template1"]'


@pytest.mark.parametrize("created", [True, False], ids=["created", "interrupted"])
def test_collation_mismatch_blocks_network_admission(pg, created):
    pg.attach(pg.startup)
    pg.sql.return_value = MISMATCH
    if created:
        pg.client.containers.get.side_effect = docker.errors.NotFound("nf")

    with pytest.raises(PrerequisiteNotMetError, match="customer, template1"):
        pg.start()

    assert pg.client.containers.run.called is created
    pg.shared_net.connect.assert_not_called()
    pg.container.remove.assert_called_once_with(force=True)


@pytest.mark.parametrize("finishing", [False, True], ids=["running", "interrupted"])
def test_collation_mismatch_is_reported_for_a_connected_container(
    pg, finishing, caplog
):
    """A start interrupted after joining the shared network was already checked."""
    pg.attach(pg.shared, *([pg.startup] if finishing else []))
    pg.sql.return_value = MISMATCH

    pg.start()

    (warning,) = [r for r in caplog.records if "collation" in r.getMessage()]
    message = warning.getMessage()
    assert warning.levelname == "WARNING"
    assert f"{pg.name}: customer, template1." in message
    assert 0 < message.index("REINDEX") < message.index("REFRESH COLLATION VERSION")
    pg.container.remove.assert_not_called()
    pg.client.containers.run.assert_not_called()
    pg.shared_net.connect.assert_not_called()
    assert pg.startup_net.disconnect.called is finishing
    assert pg.startup_net.remove.called is finishing


def test_interrupted_start_is_admitted_when_collations_match(pg, caplog):
    pg.attach(pg.startup)

    pg.start()

    pg.shared_net.connect.assert_called_once_with(pg.container)
    pg.startup_net.disconnect.assert_called_once_with(pg.container)
    pg.container.remove.assert_not_called()
    assert "collation" not in caplog.text


@pytest.mark.parametrize("network", ["startup", "shared"])
@pytest.mark.parametrize("failure", ["unready", "query", "unreadable"])
def test_failed_collation_check_is_an_error_that_keeps_the_container(
    pg, network, failure, monkeypatch
):
    """PostgreSQL that does not answer yet may be replaying WAL."""
    pg.attach(getattr(pg, network))
    error = PrerequisiteNotMetError("no answer")
    if failure == "unready":
        monkeypatch.setattr(system_ops, "_wait_pg_ready", MagicMock(side_effect=error))
    elif failure == "query":
        pg.sql.side_effect = error
    else:
        pg.sql.return_value = "unexpected output"

    with pytest.raises(PrerequisiteNotMetError, match="no answer|Could not verify"):
        pg.start()

    pg.container.remove.assert_not_called()
    pg.shared_net.connect.assert_not_called()


def test_networks_are_switched_only_after_recovery(pg):
    """A restored cluster is still downloading WAL over the startup network."""
    pg.attach(pg.startup)
    answers = iter(["t\n", "t\n", "f\n"])

    def recovery():
        pg.shared_net.connect.assert_not_called()
        pg.startup_net.disconnect.assert_not_called()
        return next(answers)

    pg.recovery.side_effect = recovery

    pg.start()

    assert pg.recovery.call_count == 3
    pg.shared_net.connect.assert_called_once_with(pg.container)


def test_unfinished_recovery_is_an_error_that_keeps_the_container(pg, monkeypatch):
    pg.attach(pg.startup)
    pg.recovery.return_value = "t\n"
    clock = iter(range(0, 1000, 20))
    monkeypatch.setattr(system_ops.time, "monotonic", lambda: next(clock))

    with pytest.raises(PrerequisiteNotMetError, match="did not finish recovery"):
        pg.start()

    pg.container.remove.assert_not_called()
    pg.shared_net.connect.assert_not_called()


def test_startup_network_reaches_the_backup_storage(pg):
    """A restored cluster fetches WAL before it can be checked."""
    pg.client.networks.get.side_effect = docker.errors.NotFound("nf")
    system_ops._pg_startup_network(pg.client, pg.name, {})
    assert not pg.client.networks.create.call_args.kwargs.get("internal")


@pytest.mark.parametrize("admitted", [False, True])
def test_team_network_waits_for_admission(pg, admitted):
    """Applications reach PostgreSQL over their team network."""
    pg.attach(pg.startup, *([pg.shared] if admitted else []))
    team_net = MagicMock()
    pg.client.networks.get.side_effect = None
    pg.client.networks.get.return_value = team_net

    def get(name):
        if name != pg.name:
            raise docker.errors.NotFound("nf")
        return pg.container

    pg.client.containers.get.side_effect = get
    system_ops.ensure_team_network(pg.client, pg.settings, TeamSettings(team_id="7"))
    assert team_net.connect.called is admitted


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

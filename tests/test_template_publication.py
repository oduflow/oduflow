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
from oduflow import secret_store, template_import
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


@pytest.mark.parametrize("failure", ["remount", "restart"])
def test_committed_import_retries_overlay_recovery_without_republishing(
    publication, monkeypatch, failure
):
    (
        settings,
        team,
        client,
        name,
        live_db,
        _incoming,
        previous,
        catalog,
        live,
        staging,
    ) = publication
    receipt = Path(system_ops.import_publication_receipt(str(staging), "token"))
    result = {"status": "imported", "template_name": name}
    overlays = env_ops.remount_template_overlays

    @contextmanager
    def fail_on_exit(*args, **kwargs):
        with overlays(*args, **kwargs) as remount:
            yield remount
        remount.failures.append(("feature", f"{failure}: unavailable"))

    with monkeypatch.context() as override:
        override.setattr(env_ops, "remount_template_overlays", fail_on_exit)
        with (
            pytest.raises(ConflictError, match="was published.*feature"),
            system_ops.publish_imported_template(
                client,
                settings,
                team,
                name,
                reload_db=True,
                dump=str(staging / "dump.sql"),
                filestore=str(staging / "filestore"),
                receipt=str(receipt),
                result=result,
            ),
        ):
            (live / "metadata.json").write_text('{"source_dump_etag": "new"}')

        assert catalog == {live_db: "200", previous: "100"}
        assert (live / "filestore" / "attachment").read_text() == "new attachment"
        assert not receipt.exists()
        with pytest.raises(ConflictError, match="recover all overlays"):
            system_ops.recover_template_publications(client, settings)
        assert system_ops.template_publication_pending(team, name)
        assert not receipt.exists()
        assert catalog == {live_db: "200", previous: "100"}

    # A finalize retry recovers the original running states and returns the
    # saved receipt even though the upload has already moved into place.
    monkeypatch.setattr(system_ops, "get_client", lambda: client)
    assert (
        system_ops.finalize_imported_template(
            settings, team, name, str(staging), token="token"
        )
        == result
    )
    assert not system_ops.template_publication_pending(team, name)
    assert json.loads(receipt.read_text()) == result
    assert catalog == {live_db: "200"}
    assert (live / "dump.sql").read_text() == "new dump"


@pytest.mark.parametrize("operation", ["create", "rotate", "retire"])
@pytest.mark.parametrize("committed", [False, True])
def test_secret_follows_publication_after_interruption(
    publication, monkeypatch, operation, committed
):
    settings, team, client, name, *_, live, staging = publication
    if operation != "create":
        secret_store.set_secret(team, "source", "original")
    if operation == "retire":
        secret_store.set_secret(team, "external", "shared")
        change = secret_store.TemplateSecretChange(
            "external", expected="shared", retire="source"
        )
    else:
        change = secret_store.TemplateSecretChange(
            "source", "replacement", require_new=operation == "create"
        )
    journal = system_ops._template_publication_dir(team, name) / "journal.json"
    write = system_ops.atomic_write_private_json

    def stop_before_commit(path, data, **kwargs):
        if Path(path) == journal and data.get("committed"):
            raise OSError("journal write failed")
        write(path, data, **kwargs)

    def interrupted(*args):
        raise SystemExit("interrupted")

    with monkeypatch.context() as patch:
        if committed:
            patch.setattr(system_ops, "_finish_template_publication", interrupted)
        else:
            patch.setattr(system_ops, "atomic_write_private_json", stop_before_commit)
            patch.setattr(system_ops, "_rollback_template_publication", interrupted)
        with (
            pytest.raises(SystemExit, match="interrupted"),
            system_ops.publish_imported_template(
                client,
                settings,
                team,
                name,
                reload_db=True,
                dump=str(staging / "dump.sql"),
                filestore=str(staging / "filestore"),
                credentials=change,
            ),
        ):
            (live / "metadata.json").write_text('{"source_dump_etag": "new"}')
    assert "replacement" not in journal.read_text()
    with pytest.raises(ConflictError):
        secret_store.set_secret(team, "source", "concurrent")
    secret_store.set_secret(team, "other", "unrelated")
    system_ops.recover_template_publications(client, settings)
    system_ops.recover_template_publications(client, settings)
    meta = json.loads((live / "metadata.json").read_text())
    assert meta["source_dump_etag"] == ("new" if committed else "old")
    expected = (
        change.value if committed else (None if operation == "create" else "original")
    )
    if expected is None:
        assert "source" not in {e["name"] for e in secret_store.list_secrets(team)}
    else:
        assert secret_store.resolve_env_secrets(team, {"K": "secret:source"}) == {
            "K": expected
        }
    assert not journal.exists()
    secret_store.set_secret(team, "source", "after recovery")


@pytest.mark.parametrize("overwrite", [False, True])
def test_recovery_holds_team_lock_but_download_does_not(
    publication, monkeypatch, overwrite
):
    settings, team, client, name, *_ = publication
    held = False
    events = []

    @contextmanager
    def lock():
        nonlocal held
        assert not held
        held = True
        try:
            yield
        finally:
            held = False

    def recover(*args):
        assert held
        events.append("recover")

    def download(*args, **kwargs):
        assert not held
        events.append("download")
        with kwargs["lock"]():
            assert held is overwrite
        return {}

    monkeypatch.setattr(system_ops, "template_publication_pending", lambda *_: True)
    monkeypatch.setattr(system_ops, "recover_template_publication", recover)
    monkeypatch.setattr(template_import, "import_from_s3_prefix", download)
    system_ops.import_template(
        settings,
        team,
        source="s3://bucket/shop",
        template_name=name,
        overwrite=overwrite,
        lock=lock,
    )
    assert events == ["recover", "download"]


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
    container = MagicMock(status="exited")
    client = MagicMock()
    client.containers.get.return_value = container
    client.containers.run.return_value = container
    monkeypatch.setattr(system_ops, "_wait_pg_ready", MagicMock())
    monkeypatch.setattr(system_ops, "_resolve_conf", MagicMock())
    monkeypatch.setattr(system_ops, "_ensure_prod_pg_conf", MagicMock(return_value=""))
    sql = MagicMock(return_value="[]")
    monkeypatch.setattr(system_ops, "_exec_sql", sql)

    def attach(*networks):
        container.attrs = {"NetworkSettings": {"Networks": dict.fromkeys(networks, {})}}

    attach(settings.shared_network)
    ensure = (
        system_ops._ensure_pg_container if dev else system_ops._ensure_prod_pg_container
    )
    return SimpleNamespace(
        name=settings.shared_db_container if dev else settings.prod_db_container,
        shared=settings.shared_network,
        client=client,
        container=container,
        sql=sql,
        attach=attach,
        start=lambda: ensure(client, settings, {}),
    )


MISMATCH = 'WARNING: version mismatch\n["customer", "template1"]'
TEAM_NETWORK = "oduflow-7-net"


def test_new_container_lives_on_a_network_that_stays(pg):
    """Docker cannot restart a container whose original network is gone."""
    pg.client.containers.get.side_effect = docker.errors.NotFound("nf")

    pg.start()

    assert pg.client.containers.run.call_args.kwargs["network"] == pg.shared
    pg.client.networks.create.assert_not_called()
    pg.client.networks.get.assert_not_called()
    pg.container.remove.assert_not_called()


@pytest.mark.parametrize("created", [True, False], ids=["created", "interrupted"])
def test_collation_mismatch_refuses_a_container_not_in_use(pg, created):
    """An interrupted start leaves it off the team networks as well."""
    pg.sql.return_value = MISMATCH
    if created:
        pg.client.containers.get.side_effect = docker.errors.NotFound("nf")

    with pytest.raises(PrerequisiteNotMetError, match="customer, template1"):
        pg.start()

    assert pg.client.containers.run.called is created
    pg.container.remove.assert_called_once_with(force=True)


def test_collation_mismatch_is_reported_for_a_container_in_use(pg, caplog):
    pg.attach(pg.shared, TEAM_NETWORK)
    pg.sql.return_value = MISMATCH

    pg.start()

    (warning,) = [r for r in caplog.records if "collation" in r.getMessage()]
    message = warning.getMessage()
    assert warning.levelname == "WARNING"
    assert f"{pg.name}: customer, template1." in message
    assert 0 < message.index("REINDEX") < message.index("REFRESH COLLATION VERSION")
    pg.container.start.assert_called_once_with()
    pg.container.remove.assert_not_called()
    pg.client.containers.run.assert_not_called()


@pytest.mark.parametrize("in_use", [False, True])
def test_matching_collations_are_not_reported(pg, in_use, caplog):
    pg.attach(pg.shared, *([TEAM_NETWORK] if in_use else []))

    pg.start()

    pg.container.remove.assert_not_called()
    assert "collation" not in caplog.text


@pytest.mark.parametrize("in_use", [False, True])
@pytest.mark.parametrize("failure", ["unready", "query", "unreadable"])
def test_failed_collation_check_is_an_error_that_keeps_the_container(
    pg, in_use, failure, monkeypatch
):
    """PostgreSQL that does not answer yet may be replaying WAL."""
    pg.attach(pg.shared, *([TEAM_NETWORK] if in_use else []))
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

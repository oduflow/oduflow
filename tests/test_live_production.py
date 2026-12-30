"""Real production data paths. Run serially on the gated disposable Linux engine.

Traefik needs port 80. The backup cases additionally need a bridge gateway
reachable from pytest and Docker, SeaweedFS, and the release binary used by WAL-G.
Nothing in this module loads an installed server's configuration.
"""

from __future__ import annotations

import datetime as dt
import hashlib
import json
import os
import re
import secrets
import subprocess
import sys
import time
import zipfile
from dataclasses import dataclass, replace
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, EndpointConnectionError
from live_git import serve_repo

import docker
from oduflow import (
    backup_ops,
    backup_scheduler,
    chunkstore,
    postgres_migration,
    production_registry,
    s3_client,
    wal_monitor,
    walg,
)
from oduflow.docker_ops import env_ops, odoo_ops, system_ops
from oduflow.docker_ops import production_ops as prod
from oduflow.docker_ops.client import get_client
from oduflow.errors import ExternalCommandError, PrerequisiteNotMetError
from oduflow.locking import LockManager
from oduflow.naming import get_db_name, prod_env_name
from oduflow.settings import BackupSettings

pytestmark = pytest.mark.integration

NAME = "erp"
DOMAIN = "erp.example.test"
IMAGE = "odoo:19.0"
PROD = prod_env_name(NAME)
SEAWEEDFS = "chrislusf/seaweedfs:3.80"


def _git(repo, *args):
    return subprocess.check_output(["git", "-C", str(repo), *args], text=True).strip()


def _commit(repo, message):
    _git(repo, "add", ".")
    _git(
        repo,
        "-c",
        "user.name=Integration",
        "-c",
        "user.email=test@example.test",
        "-c",
        "commit.gpgsign=false",
        "commit",
        "-m",
        message,
    )
    return _git(repo, "rev-parse", "HEAD")


@dataclass(frozen=True)
class _Repo:
    path: Path
    url: str


@pytest.fixture
def repo(tmp_path):
    origin = tmp_path / "origin"
    addon = origin / "live_probe"
    addon.mkdir(parents=True)
    _git(origin, "init", "-b", "main")
    (addon / "__init__.py").touch()
    (addon / "__manifest__.py").write_text(
        repr(
            {
                "name": "Live probe",
                "version": "19.0.1.0.0",
                "depends": ["base"],
                "license": "LGPL-3",
                "data": ["probe.xml"],
            }
        )
    )
    (addon / "probe.xml").write_text("<odoo/>\n")
    _commit(origin, "Initial working addon")
    with serve_repo(origin) as url:
        yield _Repo(origin, url)


@pytest.fixture
def production_settings(live_environment, repo):
    settings, team = live_environment
    team = replace(
        team,
        hostname="dev.example.test",
        production_token=secrets.token_hex(24),
        port_range_start=52100,
        port_range_end=52199,
    )
    settings = replace(
        settings,
        teams={team.team_id: team},
        routing_mode="traefik",
        routing_tls=False,
        public_scheme_setting="http",
        prod_enabled=True,
        prod_workers_cap=2,
        # The optional OduMCP connector is not part of these data contracts.
        # Missing series follows the normal warning path without fetching GitHub.
        prod_odumcp_repo_url=repo.url,
    )
    try:
        yield settings, team
    finally:
        # A soft deletion leaves a protected tombstone. Explicitly drop only
        # this disposable production so the outer fixture can destroy its cluster.
        if NAME in production_registry.list_productions(team):
            deleted = prod.delete_production(settings, team, NAME, drop_database=True)
            assert deleted["database_dropped"] and not deleted["warnings"]


@pytest.fixture
def backed_up_settings(production_settings, tmp_path, monkeypatch):
    settings, team = production_settings
    client = get_client()
    gateway = client.networks.get("bridge").attrs["IPAM"]["Config"][0]["Gateway"]
    # VM runners may proxy public image/binary downloads. S3 is private to
    # this daemon and must never be sent through the ambient HTTP proxy.
    bypass = os.environ.get("no_proxy") or os.environ.get("NO_PROXY", "")
    for variable in ("no_proxy", "NO_PROXY"):
        monkeypatch.setenv(variable, ",".join(filter(None, [bypass, gateway])))
    key, secret = secrets.token_hex(10), secrets.token_hex(24)
    config = tmp_path / "s3.json"
    config.touch(mode=0o600)
    config.write_text(
        json.dumps(
            {
                "identities": [
                    {
                        "name": "integration",
                        "credentials": [{"accessKey": key, "secretKey": secret}],
                        "actions": ["Admin", "Read", "Write", "List", "Tagging"],
                    }
                ]
            }
        )
    )
    # Publish only on the disposable VM's bridge gateway, not its LAN or
    # loopback. The default-network PITR helper must reach the same URL as PG.
    container = client.containers.run(
        SEAWEEDFS,
        [
            "server",
            "-dir=/data",
            "-s3",
            "-s3.config=/etc/s3.json",
            "-volume.max=2",
            "-master.volumeSizeLimitMB=100",
        ],
        name=settings.prefix + "s3",
        detach=True,
        volumes={str(config): {"bind": "/etc/s3.json", "mode": "ro"}},
        ports={"8333/tcp": (gateway, None)},
        labels={settings.managed_label: "true"},
    )
    try:
        container.reload()
        port = int(container.ports["8333/tcp"][0]["HostPort"])
        backup = BackupSettings(
            endpoint=f"http://{gateway}:{port}",
            bucket="live-" + secrets.token_hex(8),
            access_key=key,
            secret_key=secret,
            region="us-east-1",
            keep=("0:1",),
        )
        s3 = s3_client.make_client(backup)
        deadline = time.monotonic() + 60
        while True:
            try:
                s3.list_buckets()
                break
            except (EndpointConnectionError, ClientError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        s3.create_bucket(Bucket=backup.bucket)
        # The filer can list buckets before a data volume accepts writes.
        # Verify the object path before asking PostgreSQL to enable archiving.
        deadline = time.monotonic() + 60
        while True:
            try:
                s3.put_object(Bucket=backup.bucket, Key="ready", Body=b"ready")
                with s3.get_object(Bucket=backup.bucket, Key="ready")["Body"] as body:
                    assert body.read() == b"ready"
                s3.delete_object(Bucket=backup.bucket, Key="ready")
                break
            except (EndpointConnectionError, ClientError):
                if time.monotonic() >= deadline:
                    raise
                time.sleep(0.5)
        yield replace(settings, backup=backup), team
    finally:
        container.remove(force=True, v=True)
        config.unlink()


def _create(settings, team, repo, source=None):
    info = prod.create_production(
        settings,
        team,
        NAME,
        "" if source else repo.url,
        "" if source else "main",
        DOMAIN,
        "" if source else IMAGE,
        from_environment=source,
    )
    assert info["commit"] == _git(repo.path, "rev-parse", "HEAD")
    assert prod.wait_production_healthy(get_client(), settings, team, NAME)
    return info


@pytest.mark.parametrize(
    "command", [("wal", "status"), ("call", "production_wal_status")]
)
def test_wal_status_in_fresh_cli(live_environment, tmp_path, command):
    settings, _ = live_environment
    settings = replace(settings, prod_enabled=True)
    config = tmp_path / "oduflow.toml"
    config.write_text(
        f'[storage]\ndata_dir = "{settings.base_data_dir}"\n'
        '[production]\nenabled = true\n[team.1]\nhostname = "wal.example.test"\n'
        "[server]\ndisable_telemetry = true\n"
    )
    client = get_client()
    pg = client.containers.run(
        settings.postgres_image,
        ["postgres", "-c", "archive_mode=on", "-c", "archive_command=false"],
        name=settings.prod_db_container,
        environment={"POSTGRES_USER": settings.db_user, "POSTGRES_PASSWORD": "test"},
        labels={settings.managed_label: "true"},
        network_disabled=True,
        detach=True,
    )
    try:
        system_ops._wait_pg_ready(client, settings, container_name=pg.name, timeout=120)
        code, output = pg.exec_run(
            [
                "psql",
                "-U",
                settings.db_user,
                "-d",
                "postgres",
                "-Atc",
                "SELECT pg_create_restore_point('queue_test'); SELECT pg_switch_wal()",
            ]
        )
        assert code == 0, output
        monitor = wal_monitor.Monitor()
        monitor.tick(settings, client)
        assert monitor.latest["ready_bytes"] >= 16 * 1024**2
        assert monitor.latest["disk_free_bytes"] > 0

        # Only the monitor needs Docker. A reader must not tick (which can stop PG).
        cli = subprocess.run(
            [Path(sys.executable).with_name("oduflow"), "--no-telemetry", *command],
            env={
                **os.environ,
                "PYTHONPATH": str(Path(wal_monitor.__file__).resolve().parents[1]),
                "ODUFLOW_TOML": str(config),
                "DOCKER_HOST": f"unix://{tmp_path}/no-reader.sock",
            },
            text=True,
            capture_output=True,
            timeout=30,
        )
        assert cli.returncode == 0, cli.stderr
        result = json.loads(cli.stdout[cli.stdout.index("{") :])
        assert not result["stale"], result
        for field in (
            "ready_count",
            "ready_bytes",
            "disk_free_bytes",
            "archiver",
            "sampled_at",
        ):
            assert result[field] == monitor.latest[field]
    finally:
        pg.remove(force=True, v=True)


def _attachment(settings, team, env_name, expected, *, write=False):
    """Assert the DB row points to a file and Odoo actually reads its bytes."""
    if env_name == PROD:
        settings = replace(settings, shared_db_container=settings.prod_db_container)
    script = """
model = env['ir.attachment'].sudo()
row = model.search([('name', '=', 'live-proof.bin')])
"""
    if write:
        script += f"""
if row:
    row.write({{'raw': {expected!r}}})
else:
    row = model.create({{'name': 'live-proof.bin', 'raw': {expected!r}, 'type': 'binary'}})
"""
    script += """
row.ensure_one()
assert row.store_fname and not row.db_datas
print('FILE=' + row.store_fname + ' BYTES=' + row.raw.hex())
"""
    result = odoo_ops.run_odoo_shell(settings, team, env_name, script)
    assert result["exit_code"] == 0, result["output"]
    digest = hashlib.sha1(expected).hexdigest()
    relative = f"{digest[:2]}/{digest}"
    assert f"FILE={relative} BYTES={expected.hex()}" in result["output"]
    return relative


def test_reconfigure_replaces_only_the_odoo_volume(production_settings, repo):
    settings, team = production_settings
    system_ops.init_system(settings)
    info = _create(settings, team, repo)
    client = get_client()

    def odoo_volume(container):
        return next(
            mount["Name"]
            for mount in container.attrs["Mounts"]
            if mount["Destination"] == "/var/lib/odoo"
        )

    _attachment(settings, team, PROD, b"preserve me", write=True)
    previous = client.containers.get(info["odoo_container"])
    old_volume = odoo_volume(previous)
    before = {volume.name for volume in client.volumes.list()}
    assert old_volume in before

    # A previous retune could have staged the current config while an old
    # process still wrote to the image volume. Leave that volume attached.
    legacy = f"/var/lib/odoo/filestore/{prod.prod_db_name(team, NAME)}/live-proof"
    assert previous.exec_run(["mkdir", "-p", os.path.dirname(legacy)]).exit_code == 0
    assert previous.exec_run(["touch", legacy]).exit_code == 0
    with pytest.raises(PrerequisiteNotMetError, match="outside the workspace"):
        prod.reconfigure_production(settings, team, NAME, force_recreate=True)
    previous.reload()
    assert previous.status == "running"
    assert {volume.name for volume in client.volumes.list()} == before
    assert previous.exec_run(["rm", legacy]).exit_code == 0

    settings = replace(settings, docker_log_max_size_mb=20, docker_log_max_files=3)
    prod.reconfigure_production(settings, team, NAME, force_recreate=True)
    current = client.containers.get(info["odoo_container"])
    new_volume = odoo_volume(current)
    assert new_volume != old_volume
    assert {volume.name for volume in client.volumes.list()} == (
        before - {old_volume}
    ) | {new_volume}
    log_config = current.attrs["HostConfig"]["LogConfig"]
    assert log_config["Type"] == "json-file"
    assert log_config["Config"]["max-size"] == "20m"
    assert log_config["Config"]["max-file"] == "3"
    _attachment(settings, team, PROD, b"preserve me")


def test_promotion_copy_and_lifecycle(production_settings, repo):
    settings, team = production_settings
    system_ops.init_system(settings)
    env_ops.create_environment(settings, team, "main", repo.url, IMAGE, env_name="dev")
    _attachment(settings, team, "dev", b"source", write=True)
    info = _create(settings, team, repo, source="dev")
    _attachment(settings, team, PROD, b"source")
    _attachment(settings, team, "dev", b"new dev", write=True)
    _attachment(settings, team, PROD, b"source")

    restored = backup_ops.restore_production_from_environment(
        settings, team, NAME, "dev"
    )
    assert restored["healthy"]
    record = production_registry.get_production(team, NAME)
    assert record["backup"]["last_filestore_files"] > 0
    relative = _attachment(settings, team, PROD, b"new dev")
    _attachment(settings, team, "dev", b"new dev")
    assert prod.get_production_info(settings, team, NAME)["commit"] == info["commit"]

    system_ops.publish_production_as_template(settings, team, NAME, "prod-erp")
    env_ops.create_environment(
        settings,
        team,
        "main",
        repo.url,
        IMAGE,
        env_name="copy",
        template_name="prod-erp",
    )
    _attachment(settings, team, "copy", b"new dev")
    _attachment(settings, team, "copy", b"copy only", write=True)
    _attachment(settings, team, PROD, b"new dev")

    client = get_client()
    prod.stop_production(settings, team, NAME)
    assert client.containers.get(info["odoo_container"]).status == "exited"
    prod.start_production(settings, team, NAME)
    assert prod.wait_production_healthy(client, settings, team, NAME)
    prod.delete_production(settings, team, NAME)
    assert prod.list_productions(settings, team) == []
    with pytest.raises(docker.errors.NotFound):
        client.containers.get(info["odoo_container"])
    assert system_ops._db_exists(
        client, settings, info["database"], container_name=settings.prod_db_container
    )
    assert (
        Path(prod.prod_filestore_dir(team, NAME)) / relative
    ).read_bytes() == b"new dev"
    purged = prod.purge_deleted_productions(settings, team)
    assert purged["purged"] == [NAME] and not purged["warnings"]
    assert not system_ops._db_exists(
        client, settings, info["database"], container_name=settings.prod_db_container
    )
    assert not Path(info["workspace"]).exists()


def test_failed_upgrade_and_manual_code_rollback(production_settings, repo):
    settings, team = production_settings
    system_ops.init_system(settings)
    initial = _create(settings, team, repo)["commit"]
    (repo.path / "README.md").write_text("Deploy the probe addon.\n")
    good = _commit(repo.path, "Install working version")
    success = prod.update_production(settings, team, NAME, install=["live_probe"])
    assert success["deploy"]["status"] == "success" and success["commit"] == good
    _attachment(settings, team, PROD, b"keep me", write=True)

    (repo.path / "live_probe" / "probe.xml").write_text("<odoo><unclosed></odoo>")
    bad = _commit(repo.path, "Invalid module data")
    result = prod.update_production(settings, team, NAME, upgrade=["live_probe"])
    assert (result["action"], result["failed_commit"]) == ("rolled_back", bad)
    info = prod.get_production_info(settings, team, NAME)
    assert info["healthy"] and info["commit"] == good
    assert info["deploys"][-1]["failed_step"] == "upgrade"
    _attachment(settings, team, PROD, b"keep me")
    assert prod.rollback_production(settings, team, NAME, initial)["healthy"]
    assert prod.get_production_info(settings, team, NAME)["commit"] == initial
    _attachment(settings, team, PROD, b"keep me")


def test_snapshot_pair_integrity_and_retention(backed_up_settings, repo, monkeypatch):
    settings, team = backed_up_settings
    system_ops.init_system(settings)
    commit = _create(settings, team, repo)["commit"]
    _attachment(settings, team, PROD, b"snapshot A", write=True)
    # Force both snapshots into one UTC second, even on a slow Docker host.
    now = dt.datetime.now(dt.timezone.utc)
    with monkeypatch.context() as clock:
        clock.setattr(backup_ops, "_now_utc", lambda: now)
        a = backup_ops.snapshot_production(settings, team, NAME)
        b_file = Path(prod.prod_filestore_dir(team, NAME)) / _attachment(
            settings, team, PROD, b"snapshot B", write=True
        )
        b = backup_ops.snapshot_production(settings, team, NAME)
    assert a["id"] < b["id"]
    assert a["db"]["key"] != b["db"]["key"]
    assert backup_ops.list_snapshots(settings, team, NAME, refresh=True) == [a, b]
    assert a["commit_sha"] == b["commit_sha"] == commit
    assert a["filestore"]["revision"] < b["filestore"]["revision"]
    assert b_file.read_bytes() == b"snapshot B"
    assert backup_ops.restore_production(settings, team, NAME, a["id"])["healthy"]
    record = production_registry.get_production(team, NAME)
    assert record["backup"]["last_filestore_files"] == a["filestore"]["files"] > 0
    assert not b_file.exists()  # DB-only rollback would leave this blob live.
    _attachment(settings, team, PROD, b"snapshot A")

    storage = s3_client.S3Storage(settings.backup, "")
    # Break only the old dump in the private bucket. The live pair differs
    # from that snapshot, so even a partial restore would be observable.
    _attachment(settings, team, PROD, b"live C", write=True)
    storage.put(a["db"]["key"], b"truncated")
    with pytest.raises(ExternalCommandError, match="sha256"):
        backup_ops.restore_production(settings, team, NAME, a["id"])
    _attachment(settings, team, PROD, b"live C")

    # Seed a historical date in the persisted manifest rather than mock time.
    manifest_key = f"{settings.backup.prefix}/snapshots/{team.team_id}/{NAME}/manifests/{a['id']}.json"
    aged = {
        **a,
        "created_at": (
            dt.datetime.now(dt.timezone.utc) - dt.timedelta(days=7)
        ).isoformat(),
    }
    storage.put(manifest_key, json.dumps(aged).encode())
    prune = backup_ops.prune_backups(settings, team)
    assert prune["deleted_snapshots"] == [f"{NAME}/{a['id']}"]
    assert not storage.exists(manifest_key) and not storage.exists(a["db"]["key"])
    assert chunkstore.list_revisions(
        backup_ops.filestore_storage(settings, team), NAME
    ) == [b["filestore"]["revision"]]
    assert backup_ops.list_snapshots(settings, team, NAME, refresh=True) == [b]
    assert backup_ops.restore_production(settings, team, NAME, b["id"])["healthy"]
    _attachment(settings, team, PROD, b"snapshot B")


@pytest.mark.parametrize("empty_cluster", [False, True], ids=["existing", "empty"])
def test_cluster_pitr_replays_only_through_target(
    backed_up_settings, repo, empty_cluster
):
    settings, team = backed_up_settings
    system_ops.init_system(settings)
    _create(settings, team, repo)
    client = get_client()
    role = prod.production_db_credentials(settings, team, NAME)["pg_user"]
    db = prod.prod_db_name(team, NAME)

    def sql(statement, *, tenant=False):
        return system_ops._exec_sql(
            client,
            settings,
            statement,
            db=db if tenant else "postgres",
            user=role if tenant else None,
            container_name=settings.prod_db_container,
        ).strip()

    sql("CREATE TABLE live_replay (value text PRIMARY KEY)", tenant=True)
    locks = LockManager()
    backup_scheduler.tick(settings, locks)
    snapshots = backup_ops.list_snapshots(settings, team, NAME, refresh=True)
    assert [s["trigger"] for s in snapshots] == ["schedule"]
    bases = walg.backup_list(client, settings)
    assert len(bases) == 1
    backup_scheduler.tick(settings, locks)
    assert backup_ops.list_snapshots(settings, team, NAME, refresh=True) == snapshots
    assert walg.backup_list(client, settings) == bases
    # Exercise a real outage on the fixture's isolated S3 service. Lower the
    # alert threshold to one segment instead of writing 8 GiB on the runner.
    storage = client.containers.get(settings.prefix + "s3")
    outage = replace(settings, wal_warn_queue_gb=0.001, wal_critical_queue_gb=0.01)
    storage.pause()
    try:
        prod.stop_production(outage, team, NAME)
        prod.start_production(outage, team, NAME)
        assert prod.wait_production_healthy(client, outage, team, NAME)
        sql("INSERT INTO live_replay VALUES ('before')", tenant=True)
        target = sql("SELECT clock_timestamp()::text")
        sql("INSERT INTO live_replay VALUES ('after')", tenant=True)
        assert sql("SELECT count(*) FROM live_replay", tenant=True) == "2"
        segment = sql("SELECT pg_walfile_name(pg_switch_wal())")
        monitor = wal_monitor.Monitor()
        monitor.tick(outage, client)
        assert monitor.latest["critical_queue"]
        assert not wal_monitor.state(outage)["latched"]
    finally:
        storage.unpause()
    assert re.fullmatch(r"[0-9A-F]{24}", segment)
    deadline = time.monotonic() + settings.wal_upload_timeout + 75
    while True:
        last = walg.archiver_status(client, settings).get("last_archived_wal", "")
        if last[:8] == segment[:8] and last >= segment:
            break
        if time.monotonic() >= deadline:
            pytest.fail(f"WAL segment {segment} was not archived (last: {last})")
        time.sleep(1)

    if empty_cluster:
        # Only the archived cluster can supply the restored data here.
        prod.stop_production(settings, team, NAME)
        pg = client.containers.get(settings.prod_db_container)
        pg.stop()
        pg.remove(v=True)
        client.volumes.get(settings.prod_db_volume).remove()
        settings = replace(settings, shared_network=settings.shared_network + "-fresh")
    restored = backup_ops.restore_cluster_pitr(
        settings, LockManager(), target_time=target, confirm="RESTORE-CLUSTER"
    )
    assert restored["restarted"] == (
        [] if empty_cluster else [f"{team.team_id}/{NAME}"]
    )
    pg = client.containers.get(settings.prod_db_container)
    data_dir = sql("SHOW data_directory")
    old = f"{data_dir}/{restored['displaced_data_dir']}"
    assert (pg.exec_run(["test", "-s", f"{old}/global/pg_control"]).exit_code == 0) == (
        not empty_cluster
    )
    assert sql("SELECT pg_is_in_recovery()") == "f"
    assert sql("SELECT value FROM live_replay", tenant=True) == "before"
    if empty_cluster:
        prod.start_production(settings, team, NAME)
    assert prod.wait_production_healthy(client, settings, team, NAME)


def test_pitr_fetch_failure_keeps_original_cluster(
    backed_up_settings, repo, monkeypatch
):
    settings, team = backed_up_settings
    system_ops.init_system(settings)
    _create(settings, team, repo)
    _attachment(settings, team, PROD, b"keep on fetch failure", write=True)
    # Simulate a base that disappeared after the archive inventory was read.
    # An empty inventory would now abort before PGDATA is even mounted.
    monkeypatch.setattr(
        walg,
        "_select_pitr_base_backup",
        lambda *_: ("base_000000010000000000000001", 1),
    )
    with pytest.raises(ExternalCommandError, match="backup-fetch"):
        backup_ops.restore_cluster_pitr(
            settings, LockManager(), confirm="RESTORE-CLUSTER"
        )
    prod.start_production(settings, team, NAME)
    assert prod.wait_production_healthy(get_client(), settings, team, NAME)
    _attachment(settings, team, PROD, b"keep on fetch failure")
    pg = get_client().containers.get(settings.prod_db_container)
    assert pg.exec_run(
        ["find", "/var/lib/postgresql/data", "-maxdepth", "1", "-name", ".pitr-*"]
    ) == (0, b"")


def test_wal_disk_guard_stops_and_releases_cluster(backed_up_settings, repo):
    settings, team = backed_up_settings
    system_ops.init_system(settings)
    info = _create(settings, team, repo)
    client = get_client()
    monitor = wal_monitor.Monitor()
    # Raise the reserve above total capacity rather than filling the host disk.
    total = wal_monitor.sample_local(client, settings)["disk_total_bytes"] / 2**30
    monitor.tick(replace(settings, wal_stop_free_gb=total + 1), client)
    assert wal_monitor.state(settings)["latched"]
    pg = client.containers.get(settings.prod_db_container)
    app = client.containers.get(info["odoo_container"])
    assert pg.status == app.status == "exited"
    assert app.attrs["HostConfig"]["RestartPolicy"]["Name"] == "no"
    wal_monitor.control(settings, client, "recover", "ALL-PRODUCTIONS")
    wal_monitor.control(settings, client, "release", "ALL-PRODUCTIONS")
    app.reload()
    assert not wal_monitor.state(settings)["latched"] and app.status == "exited"
    assert app.attrs["HostConfig"]["RestartPolicy"]["Name"] == "unless-stopped"
    prod.start_production(settings, team, NAME)
    assert prod.wait_production_healthy(client, settings, team, NAME)


def test_shared_pg_upgrade_preserves_production(production_settings, repo):
    settings, team = production_settings
    before = replace(
        settings, postgres_image="postgres:16", postgres_image_explicit=True
    )
    after = replace(before, postgres_image="postgres:17")
    system_ops.init_system(before)
    info = _create(before, team, repo)
    _attachment(before, team, PROD, b"through major upgrade", write=True)
    postgres_migration.preflight(after)
    postgres_migration.upgrade(after)
    client = get_client()
    for name in (after.prod_db_container, after.shared_db_container):
        version = system_ops._exec_sql(
            client, after, "SHOW server_version_num", container_name=name
        )
        assert int(version.strip()) // 10000 == 17
    assert prod.wait_production_healthy(client, after, team, NAME)
    assert prod.get_production_info(after, team, NAME)["commit"] == info["commit"]
    _attachment(after, team, PROD, b"through major upgrade")


def test_s3_template_import_archive_and_prefix(backed_up_settings, repo, tmp_path):
    settings, team = backed_up_settings
    settings = replace(settings, prod_enabled=False)
    system_ops.init_system(settings)
    env_ops.create_environment(settings, team, "main", repo.url, IMAGE, env_name="seed")
    _attachment(settings, team, "seed", b"remote template", write=True)
    system_ops.publish_env_as_template(settings, team, "seed", "exported")
    backup = settings.backup
    s3 = s3_client.make_client(backup)
    root = Path(team.get_template_filestore_path("exported"))
    pg = get_client().containers.get(settings.shared_db_container)
    rc, (dump, log) = pg.exec_run(
        [
            "pg_dump",
            "--no-owner",
            "--no-acl",
            "-U",
            settings.db_user,
            get_db_name("seed", team.team_id),
        ],
        demux=True,
    )
    assert rc == 0, log
    s3.put_object(Bucket=backup.bucket, Key="raw/dump.sql", Body=dump)
    archive = tmp_path / "export.zip"
    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as out:
        out.writestr("dump.sql", dump)
        for path in root.rglob("*"):
            if path.is_file():
                name = "filestore/" + path.relative_to(root).as_posix()
                out.write(path, name)
                s3.upload_file(str(path), backup.bucket, "raw/" + name)
    s3.upload_file(str(archive), backup.bucket, "export.zip")
    for key, name in (("export.zip", "archive"), ("raw", "prefix")):
        source = f"s3://{backup.bucket}/{key}"
        params = dict(source=source, template_name=name, s3_endpoint=backup.endpoint)
        imported = system_ops.import_template(settings, team, **params)
        assert imported["dump_reloaded"] and imported["includes_filestore"]
        env_ops.create_environment(
            settings,
            team,
            "main",
            repo.url,
            IMAGE,
            env_name=name,
            template_name=name,
        )
        _attachment(settings, team, name, b"remote template")
        again = system_ops.import_template(settings, team, overwrite=True, **params)
        assert not again["dump_reloaded"] and again["downloaded_files"] == 0

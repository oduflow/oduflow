"""PostgreSQL major upgrades of the managed clusters, on operator request.

A cluster is upgraded when an explicit ``[database].image`` names a newer major
than its data; a new default image never upgrades anything. The development and
production clusters share that image and are upgraded together.

Development environments are not carried over and must be deleted first.
Service databases and production databases (soft-deleted ones included) are
dumped with every role and restored into the new cluster; template databases
are restored from their dumps on disk. An old cluster is removed only after all
dumps have been taken and verified. With backups configured, the production
cluster's WAL-G archive is deleted too: its base backups cannot restore into a
newer major.

A journal resumes the work after a failure without resetting a new cluster.
Until an old cluster is removed, a restart plans the upgrade again from scratch,
so setting the image back cancels it.
"""

from __future__ import annotations

import contextlib
import gzip
import io
import json
import logging
import os
import re
import shutil
import tarfile
import threading
import time
from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import docker
from docker import DockerClient
from oduflow import (
    instance_lock,
    production_registry,
    s3_client,
    service_database_credentials,
    template_generations,
)
from oduflow.docker_ops import pgvector, system_ops
from oduflow.docker_ops.client import get_client, pull_with_progress, run_for_output
from oduflow.env_credentials import load_credentials
from oduflow.errors import ExternalCommandError, PrerequisiteNotMetError
from oduflow.fsutil import atomic_write_private_json, atomic_write_private_text
from oduflow.naming import (
    PROD_ENV_PREFIX,
    TEMPLATE_SCRATCH_DB_RE,
    get_db_name,
    get_tablespace_name,
    get_template_db_name,
    is_env_refresh_db_name,
    prod_env_name,
)
from oduflow.settings import DEFAULT_POSTGRES_IMAGE, Settings

logger = logging.getLogger("oduflow")
_JOURNAL = "postgres-upgrade.json"
# v1.85.0's one-time PG15 replacement; taken over when it was left unfinished.
_LEGACY_JOURNAL = "postgres16-migration.json"
_DUMP_DIR = "pg-upgrade"
_HELPER = "pg-upgrade-helper"
_PGDATA = "/var/lib/postgresql/data"
# Docker Hub's implicit forms of one repository name.
_DOCKER_HUB_PREFIXES = ("docker.io/", "index.docker.io/", "registry-1.docker.io/")
# postgres:18+ images keep PGDATA under a major-specific path and refuse the
# /var/lib/postgresql/data volume Oduflow mounts.
_SUPPORTED_MAJORS = range(15, 18)
_HEARTBEAT_SECONDS = 60.0
_POLL_SECONDS = 2.0
# Image IDs are content addresses, so one ID always runs one PostgreSQL major.
_BINARY_MAJORS: dict[str, int] = {}
# Names databases an operator lets the superuser dump and restore; see
# _dump_database and _restore_database.
SUPERUSER_RESTORE_ENV = "ODUFLOW_PG_UPGRADE_SUPERUSER_RESTORE"
# ``pg_restore --create -n <schema>`` restores the database itself and its
# properties, and of the rest only what lies in that schema. No database has
# this one: PostgreSQL reserves the ``pg_`` prefix, so nobody can create it.
_NO_SCHEMA = "pg_oduflow_no_such_schema"
_TRUSTED_MARKER = "---trusted---"
# Restoring a database with pgvector filters its archive TOC through a bash
# script (see pgvector.archive_command), so the target image needs bash.
_BASH_MARKER = "---bash---"
_GZIP_MARKER = "---gzip---"
# What a database's own role cannot carry over. pg_dump leaves two things
# out, with a warning at most, when it is not run by a superuser:
# subscriptions, and the options of user mappings it may not see (a password,
# usually). An event trigger it does dump, and then no role but a superuser
# can create it again, which would stop the restore after the old cluster is
# gone. None of the three exists without something a superuser set up (the
# right to subscribe, a foreign-data wrapper, a dump an older version loaded
# as the superuser). Every name is spelled out: the superuser reads a
# tenant's database here.
_ROLE_DUMP_OMISSIONS_SQL = (
    "SELECT 'a subscription' WHERE EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_subscription s "
    "JOIN pg_catalog.pg_database d ON d.oid OPERATOR(pg_catalog.=) s.subdbid "
    "WHERE d.datname OPERATOR(pg_catalog.=) pg_catalog.current_database()) "
    "UNION ALL SELECT 'a user mapping' WHERE EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_user_mapping) "
    "UNION ALL SELECT 'an event trigger' WHERE EXISTS ("
    "SELECT 1 FROM pg_catalog.pg_event_trigger);"
)
# Control files that mark their extension trusted: its database's owner may
# create it without being a superuser.
_TRUSTED_CONTROL_RE = "^[[:space:]]*trusted[[:space:]]*=[[:space:]]*.?(true|on|yes|1)"

# Every role except the bootstrap superuser, which a new cluster creates itself.
# Password hashes are copied, so credentials files stay valid.
_ROLES_SQL = r"""
SELECT format(
  'DO $r$BEGIN CREATE ROLE %1$I; EXCEPTION WHEN duplicate_object THEN NULL; END$r$; '
  'ALTER ROLE %1$I WITH %2$s %3$s %4$s %5$s %6$s %7$s %8$s '
  'CONNECTION LIMIT %9$s PASSWORD %10$L%11$s;',
  rolname,
  CASE WHEN rolsuper THEN 'SUPERUSER' ELSE 'NOSUPERUSER' END,
  CASE WHEN rolinherit THEN 'INHERIT' ELSE 'NOINHERIT' END,
  CASE WHEN rolcreaterole THEN 'CREATEROLE' ELSE 'NOCREATEROLE' END,
  CASE WHEN rolcreatedb THEN 'CREATEDB' ELSE 'NOCREATEDB' END,
  CASE WHEN rolcanlogin THEN 'LOGIN' ELSE 'NOLOGIN' END,
  CASE WHEN rolreplication THEN 'REPLICATION' ELSE 'NOREPLICATION' END,
  CASE WHEN rolbypassrls THEN 'BYPASSRLS' ELSE 'NOBYPASSRLS' END,
  rolconnlimit,
  rolpassword,
  CASE WHEN rolvaliduntil IS NULL THEN ''
       ELSE format(' VALID UNTIL %L', rolvaliduntil) END)
FROM pg_authid
WHERE rolname !~ '^pg_' AND rolname <> current_user
ORDER BY rolname;
"""
_MEMBERSHIPS_SQL = r"""
SELECT format('GRANT %I TO %I%s;', r.rolname, m.rolname,
              CASE WHEN a.admin_option THEN ' WITH ADMIN OPTION' ELSE '' END)
FROM pg_auth_members a
JOIN pg_roles r ON r.oid = a.roleid
JOIN pg_roles m ON m.oid = a.member
WHERE m.rolname !~ '^pg_' AND m.rolname <> current_user
ORDER BY 1;
"""


def _repository(image: str) -> str:
    """Repository of an image reference without Docker Hub's implicit prefixes."""
    name = image.split("@", 1)[0]
    # A colon after the last slash starts the tag; one before it is a port.
    if ":" in name.rsplit("/", 1)[-1]:
        name = name.rsplit(":", 1)[0]
    for prefix in _DOCKER_HUB_PREFIXES:
        if name.startswith(prefix):
            name = name[len(prefix) :]
            break
    return name.removeprefix("library/")


def _image_major(image: str) -> int | None:
    """Major from a recognized postgres or pgvector tag; otherwise probe the binary.

    Other repositories put their own version first (pgvector:0.8.0-pg16).
    """
    if _repository(image) == "pgvector/pgvector":
        pinned = re.fullmatch(r".*:([0-9.]+)-pg(\d+)-(?:bookworm|trixie)", image)
        return int(pinned[2]) if pinned else None
    if _repository(image) != "postgres":
        return None
    tag = image.split("@", 1)[0].rsplit("/", 1)[-1].partition(":")[2]
    match = re.match(r"(\d+)(?:[.\-]|$)", tag)
    return int(match[1]) if match else None


def _local_image(client: DockerClient, image: str) -> Any:
    """The image from the local store, pulled only when it is missing."""
    try:
        return client.images.get(image)
    except docker.errors.ImageNotFound:
        _download_image(client, image)
        return client.images.get(image)


def _configured_major(client: DockerClient, settings: Settings) -> int:
    image = settings.postgres_image
    major = _image_major(image)
    if major is None:
        major = _binary_major(client, _local_image(client, image).id)
    return major


def _clusters(settings: Settings) -> tuple[tuple[str, str, str], ...]:
    return (
        ("dev", settings.shared_db_container, settings.shared_db_volume),
        ("prod", settings.prod_db_container, settings.prod_db_volume),
    )


def _initialized(
    client: DockerClient, settings: Settings
) -> Iterator[tuple[str, str, str, Any, int]]:
    """Each cluster that holds data, with its PostgreSQL major."""
    for kind, name, volume in _clusters(settings):
        container = _container(client, name)
        if container is None:
            continue
        try:
            data_major = _data_major(container)
        except docker.errors.NotFound:
            continue  # not initialized yet
        yield kind, name, volume, container, data_major


def validate_configuration(settings: Settings) -> None:
    """Reject image selections no start can honour, before anything changes.

    Runs on every start and in ``oduflow upgrade``. A newer major than a
    cluster's data requests an upgrade only when ``[database].image`` is set
    explicitly; Oduflow never downgrades a cluster.
    """
    client = get_client()
    major = _configured_major(client, settings)
    _validate_supported_major(settings, major)
    _validate_cluster_majors(client, settings, major)


def validate_image_change(settings: Settings, running: Settings | None) -> None:
    """Check a console candidate without pulling or executing images.

    Only recognized tags encode a reliable major. Other images still need
    the startup binary probe. Consult existing cluster data only on changes
    to the image or its explicit opt-in to a major upgrade.
    """
    major = _image_major(settings.postgres_image)
    if major is None:
        return
    _validate_supported_major(settings, major)
    if running is not None and (
        settings.postgres_image != running.postgres_image
        or settings.postgres_image_explicit != running.postgres_image_explicit
    ):
        _validate_cluster_majors(get_client(), settings, major)


def _validate_supported_major(settings: Settings, major: int) -> None:
    image = settings.postgres_image
    toml = settings.toml_path or "oduflow.toml"
    if major not in _SUPPORTED_MAJORS:
        raise PrerequisiteNotMetError(
            "This Oduflow version supports PostgreSQL 15 to 17, but "
            f"[database].image '{image}' is PostgreSQL {major}. Update it in "
            f"{toml}. The configuration has not been changed."
        )


def _validate_cluster_majors(
    client: DockerClient, settings: Settings, major: int
) -> None:
    image = settings.postgres_image
    toml = settings.toml_path or "oduflow.toml"
    for _, name, _, _, data_major in _initialized(client, settings):
        if data_major > major:
            raise PrerequisiteNotMetError(
                f"{name} holds PostgreSQL {data_major} data, but [database].image "
                f"'{image}' is PostgreSQL {major}. Set [database].image in {toml} "
                f"to a PostgreSQL {data_major} image; clusters cannot be downgraded."
            )
        if data_major < major and not settings.postgres_image_explicit:
            raise PrerequisiteNotMetError(
                f"{name} holds PostgreSQL {data_major} data and {toml} does not set "
                "[database].image, whose default is now "
                f"'{DEFAULT_POSTGRES_IMAGE}'. Set it to 'postgres:{data_major}' to "
                f"keep the cluster, or to '{image}' to upgrade it (see Upgrading "
                "PostgreSQL in the installation guide)."
            )


def _container(client: DockerClient, name: str) -> Any:
    try:
        return client.containers.get(name)
    except docker.errors.NotFound:
        return None


def _volume(client: DockerClient, name: str) -> Any:
    try:
        return client.volumes.get(name)
    except docker.errors.NotFound:
        return None


def _intact(client: DockerClient, cluster: dict[str, Any]) -> bool:
    """The planned old cluster still exists: same container, same volume."""
    container = _container(client, cluster["container"])
    volume = _volume(client, cluster["volume"])
    return (
        container is not None
        and container.id == cluster["old_container_id"]
        and volume is not None
        and volume.attrs["CreatedAt"] == cluster["old_volume_created"]
    )


def _data_major(container: Any) -> int:
    # Read the data format even when the server is stopped; image tags may lie.
    stream, _ = container.get_archive(f"{_PGDATA}/PG_VERSION")
    with tarfile.open(fileobj=io.BytesIO(b"".join(stream))) as archive:
        member = archive.extractfile("PG_VERSION")
        if member is None:
            raise PrerequisiteNotMetError(f"Cannot read PG_VERSION in {container.name}")
        return int(member.read().decode().strip())


def _download_image(client: DockerClient, image: str) -> None:
    logger.info("Downloading PostgreSQL image %s", image)
    pull_with_progress(client, image, "PostgreSQL image")


def _binary_major(client: DockerClient, image: str) -> int:
    if image in _BINARY_MAJORS:
        return _BINARY_MAJORS[image]
    output = run_for_output(
        client,
        image,
        ["--version"],
        entrypoint="postgres",
        network_disabled=True,
    ).decode()
    match = re.search(r"PostgreSQL\) (\d+)\.", output)
    if not match:
        raise PrerequisiteNotMetError(f"Cannot determine PostgreSQL version in {image}")
    _BINARY_MAJORS[image] = int(match[1])
    return _BINARY_MAJORS[image]


def _pull_target(client: DockerClient, image: str) -> tuple[str, int]:
    target = _local_image(client, image)
    # The binary is authoritative: tags can lie.
    major = _binary_major(client, target.id)
    if major not in _SUPPORTED_MAJORS:
        raise PrerequisiteNotMetError(
            f"A PostgreSQL upgrade needs a PostgreSQL 15 to 17 image, got {image}: "
            f"PostgreSQL {major}."
        )
    return str(target.id), major


def _templates(settings: Settings) -> list[dict[str, str]]:
    """Templates whose dump can recreate their database on the new cluster.

    Names may be nested (``customer/prod``); metadata is optional, as elsewhere.
    A directory without a dump is skipped: if the old cluster still holds its
    database, the database check refuses the upgrade instead of losing it.
    """
    result = []
    for team in settings.teams.values():
        root = Path(team.data_dir) / "templates"
        for directory, dirs, files in os.walk(root):
            dirs[:] = sorted(
                d for d in dirs if d != "filestore" and not d.startswith(".")
            )
            if Path(directory) == root:
                continue
            name = Path(directory).relative_to(root).as_posix()
            try:
                dump = Path(team.get_template_sql_path(name))
            except ValueError:
                continue  # an invalid template name is never a template
            if not dump.is_file() or not dump.stat().st_size:
                if "metadata.json" in files:
                    logger.warning(
                        "Template '%s' (team %s) has no dump; its database "
                        "cannot be restored on the new PostgreSQL cluster",
                        name,
                        team.team_id,
                    )
                continue
            with dump.open("rb") as handle:
                handle.read(1)
            result.append({"team": team.team_id, "name": name})
    return result


def _is_production(container: Any) -> bool:
    return container.labels.get("oduflow.prod") == "true" or bool(
        container.labels.get("oduflow.prod_name")
    )


def _keep_hint(old_major: int) -> str:
    return (
        "Nothing has been changed; to keep the current cluster instead, set "
        f"[database].image back to 'postgres:{old_major}' (or another "
        f"PostgreSQL {old_major} image)."
    )


def _check_environments(
    client: DockerClient, settings: Settings, old_major: int
) -> None:
    containers = client.containers.list(
        all=True, filters={"label": f"{settings.managed_label}=true"}
    )
    envs = sorted(
        c.name
        for c in containers
        if c.name.startswith(settings.prefix)
        and c.labels.get(settings.branch_label)
        and not _is_production(c)
    )
    if envs:
        raise PrerequisiteNotMetError(
            "Delete these environments before upgrading PostgreSQL, stopped ones "
            f"included: {', '.join(envs)}. Their databases are not carried over. "
            + _keep_hint(old_major)
        )


def _carried_roles(settings: Settings, kind: str) -> dict[str, tuple[str, str] | None]:
    """Databases of one cluster that are dumped and restored, each with the
    scoped role (name, password) that restores it, per Oduflow's own records.

    The records decide, not ``pg_database.datdba``: a production restored from
    a snapshot by an older version is owned by the superuser. ``None`` marks a
    database without a scoped role on record.
    """
    roles: dict[str, tuple[str, str] | None] = {}
    for team in settings.teams.values():
        for name in service_database_credentials.list_names(team):
            record = service_database_credentials.load(team, name)
            if (record.get("cluster") or "dev") == kind:
                roles[record["database"]] = _scoped(
                    settings, record.get("username"), record.get("password")
                )
        if kind != "prod":
            continue
        # Registered productions and those deleted with their data kept.
        productions = set(production_registry.list_productions(team))
        if os.path.isdir(team.workspaces_dir):
            productions.update(
                entry[len(PROD_ENV_PREFIX) :]
                for entry in os.listdir(team.workspaces_dir)
                if entry.startswith(PROD_ENV_PREFIX)
            )
        for production in productions:
            try:
                env_name = prod_env_name(production)
            except ValueError:
                continue  # a development branch such as prod/Feature_X
            try:
                creds = load_credentials(
                    env_name,
                    team.workspaces_dir,
                    settings.db_user,
                )
            except (OSError, ValueError):
                creds = {}  # an unreadable file is no role on record either
            roles[get_db_name(env_name, team.team_id)] = _scoped(
                settings, creds.get("pg_user"), creds.get("pg_password")
            )
    return roles


def _scoped(settings: Settings, user: Any, password: Any) -> tuple[str, str] | None:
    """A role on record, unless it is missing or is the superuser itself."""
    if not isinstance(user, str) or not isinstance(password, str):
        return None
    if not user or not password or user == settings.db_user:
        return None
    return user, password


def _carried_databases(settings: Settings, kind: str) -> set[str]:
    """Databases of one cluster that are dumped and restored."""
    return set(_carried_roles(settings, kind))


def _superuser_restores() -> set[str]:
    """Databases the operator lets the superuser carry over: dump and restore
    (SUPERUSER_RESTORE_ENV)."""
    raw = os.environ.get(SUPERUSER_RESTORE_ENV, "")
    return {name.strip() for name in raw.split(",") if name.strip()}


def _superuser_restore_hint(name: str) -> str:
    return (
        "If you trust everything that database contains, start Oduflow with "
        f"{SUPERUSER_RESTORE_ENV}={name} (comma-separated for several) to let "
        "the superuser dump and restore it."
    )


def _inventory(
    client: DockerClient,
    settings: Settings,
    cluster: dict[str, Any],
    templates: list[dict[str, str]],
) -> tuple[list[str], set[str], set[str], int]:
    """Databases to dump, the extensions in use, those of them a scoped role
    will have to create, and the total size of the databases.

    Refuses when the cluster holds anything that would be lost, or a database
    that no scoped role could restore.
    """
    container = cluster["container"]
    present = system_ops._exec_sql(
        client,
        settings,
        "SELECT datname FROM pg_database WHERE datname NOT IN ('template0', 'template1');",
        container_name=container,
    ).splitlines()
    roles = _carried_roles(settings, cluster["kind"])
    carried = set(roles)
    bootstrap = {"postgres", settings.db_user}
    restored_from_disk = (
        {get_template_db_name(t["name"], t["team"]) for t in templates}
        if cluster["kind"] == "dev"
        else set()
    )
    # Old ambiguous names can belong to a published or user database.
    # Recognize the new namespace only with a managed team's tablespace.
    scratch: set[str] = set()
    if cluster["kind"] == "dev":
        candidates = [
            name for name in present if TEMPLATE_SCRATCH_DB_RE.fullmatch(name)
        ]
        if candidates:
            tablespaces = {
                get_tablespace_name(team.team_id) for team in settings.teams.values()
            }
            listed = ", ".join(f"'{name}'" for name in candidates)
            placements = system_ops._exec_sql(
                client,
                settings,
                "SELECT d.datname, t.spcname FROM pg_database d "
                "JOIN pg_tablespace t ON t.oid = d.dattablespace "
                f"WHERE d.datname IN ({listed});",
                container_name=container,
            )
            for line in placements.splitlines():
                name, _, tablespace = line.partition("|")
                if name in candidates and tablespace in tablespaces:
                    scratch.add(name)
    # An environment refresh's scratch databases are disposable the same way,
    # but only once no journal claims one: a journal means a refresh is still
    # running or crashed, and then one of them is the environment's own data.
    # Recovery is the operator's, and it needs the old cluster.
    refresh = (
        {name for name in present if is_env_refresh_db_name(name)}
        if cluster["kind"] == "dev"
        else set()
    )
    if refresh:
        journals, unreadable = template_generations.all_refresh_journal_databases(
            settings
        )
        claimed = sorted(refresh.intersection(journals))
        if claimed:
            raise PrerequisiteNotMetError(
                f"Cluster {container} holds the databases of an unfinished "
                "environment refresh: "
                + ", ".join(f"{name} (journal {journals[name]})" for name in claimed)
                + ". One of them holds the environment's own data, so finish "
                "the recovery its journal describes, which removes the "
                "journal, before upgrading PostgreSQL. "
                + _keep_hint(cluster["old_major"])
            )
        if unreadable:
            raise PrerequisiteNotMetError(
                f"Cluster {container} holds environment refresh databases "
                f"({', '.join(sorted(refresh))}) and these refresh journals "
                f"cannot be read: {', '.join(sorted(unreadable))}. A journal "
                "is what tells a leftover apart from an environment's own "
                "data, so inspect it before upgrading PostgreSQL. "
                + _keep_hint(cluster["old_major"])
            )
    unexpected = (
        set(present) - carried - bootstrap - restored_from_disk - scratch - refresh
    )
    if unexpected:
        raise PrerequisiteNotMetError(
            f"Cluster {container} contains databases the upgrade would lose: "
            f"{', '.join(sorted(unexpected))}. Remove leftovers of deleted "
            "environments with `oduflow cleanup --force` and drop or move anything "
            "else. " + _keep_hint(cluster["old_major"])
        )
    # The automatically created databases must be empty: operators sometimes
    # use them for services without registering a managed service database.
    # Whoever did could also have left an operator there; _exec_sql pins the
    # superuser's search_path, so this catalog query resolves none of it.
    for name in bootstrap.intersection(present):
        count = system_ops._exec_sql(
            client,
            settings,
            "SELECT count(*) FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "WHERE n.nspname NOT LIKE 'pg_%' AND n.nspname <> 'information_schema' "
            "AND c.relkind IN ('r', 'p', 'v', 'm', 'S', 'f');",
            db=name,
            container_name=container,
        )
        if int(count):
            raise PrerequisiteNotMetError(
                f"Database '{name}' in {container} contains user objects that the "
                "upgrade would lose. Move them into a service database first."
            )
    databases = sorted(carried.intersection(present))
    by_superuser = _superuser_restores()
    unowned = [
        name for name in databases if roles[name] is None and name not in by_superuser
    ]
    if unowned:
        raise PrerequisiteNotMetError(
            f"Cluster {container} contains databases without a scoped role on "
            f"record: {', '.join(unowned)}. A database is restored into the new "
            "cluster by its own role, never by the superuser, and their "
            "credentials files are missing. "
            + _superuser_restore_hint(",".join(unowned))
            + " Nothing has been changed."
        )
    extensions: set[str] = set()
    restricted: set[str] = set()
    # Templates are restored from disk, but need the same extensions.
    for name in sorted(set(databases) | restored_from_disk.intersection(present)):
        # The superuser reads a tenant's database here: a catalog table only,
        # with the session's search_path pinned by _exec_sql and every name
        # spelled out besides. The owner may have put a schema of its own
        # ahead of pg_catalog (ALTER DATABASE ... SET search_path).
        used = system_ops._exec_sql(
            client,
            settings,
            "SELECT extname FROM pg_catalog.pg_extension "
            "WHERE extname OPERATOR(pg_catalog.<>) 'plpgsql'::pg_catalog.name;",
            db=name,
            container_name=container,
        ).splitlines()
        extensions.update(used)
        has_vector = "vector" in used and system_ops.database_uses_vector(
            client, settings, name, container_name=container
        )
        if name in databases and name not in by_superuser:
            by_role = set(used)
            if has_vector:
                cluster.setdefault("public_vector_databases", []).append(name)
                by_role.remove("vector")
            restricted.update(by_role)

            # The dump is all that is left of a database once its cluster is
            # removed, and its role takes it (see _dump_database) and has to
            # be able to restore all of it (see _restore_database).
            omitted = system_ops._exec_sql(
                client,
                settings,
                _ROLE_DUMP_OMISSIONS_SQL,
                db=name,
                container_name=container,
            ).splitlines()
            if omitted:
                raise PrerequisiteNotMetError(
                    f"Database '{name}' in {container} contains "
                    f"{' and '.join(omitted)}, which only a superuser can "
                    "carry into the new cluster. A database is dumped and "
                    "restored by its own role, never by the superuser. Drop "
                    "what the database does not need, or: "
                    + _superuser_restore_hint(name)
                    + " Nothing has been changed."
                )
    size = 0
    if databases:
        listed = ", ".join(f"'{name}'" for name in databases)
        size = int(
            system_ops._exec_sql(
                client,
                settings,
                "SELECT sum(pg_database_size(datname)) FROM pg_database "
                f"WHERE datname IN ({listed});",
                container_name=container,
            )
        )
    return databases, extensions, restricted, size


def _check_extensions(
    client: DockerClient,
    image: str,
    image_id: str,
    needed: set[str],
    restricted: set[str] | frozenset[str] = frozenset(),
    *,
    needs_bash: bool = False,
    needs_gzip: bool = False,
) -> None:
    """Refuse before removing anything when the new image cannot restore an
    extension: it lacks one of *needed*, or does not mark one of *restricted*
    as trusted. The latter are created by a database's own role, which is no
    superuser (see _restore_database).
    """
    if not (needed or needs_bash or needs_gzip):
        return
    find = "find / -xdev -path '*/extension/*.control'"
    output = run_for_output(
        client,
        image_id,
        [
            "-c",
            f"command -v bash >/dev/null 2>&1 && echo {_BASH_MARKER}; "
            f"command -v gzip >/dev/null 2>&1 && command -v gunzip >/dev/null 2>&1 && echo {_GZIP_MARKER}; "
            f"{find} 2>/dev/null; echo {_TRUSTED_MARKER}; "
            f"{find} -exec grep -lEi '{_TRUSTED_CONTROL_RE}' {{}} + 2>/dev/null; true",
        ],
        entrypoint="sh",
        network_disabled=True,
    ).decode()
    has_bash = _BASH_MARKER in output
    has_gzip = _GZIP_MARKER in output
    listing, _, marked = (
        output.replace(_BASH_MARKER, "")
        .replace(_GZIP_MARKER, "")
        .partition(_TRUSTED_MARKER)
    )
    available, trusted = (
        {os.path.basename(p).removesuffix(".control") for p in part.split()}
        for part in (listing, marked)
    )
    if "plpgsql" not in available:
        raise PrerequisiteNotMetError(
            f"Cannot list the extensions available in {image}. Nothing has been changed."
        )
    missing = needed - available
    if missing:
        raise PrerequisiteNotMetError(
            f"[database].image '{image}' lacks extensions that the databases use: "
            f"{', '.join(sorted(missing))}. Choose an image that provides them. "
            "Nothing has been changed."
        )
    if (needs_bash and not has_bash) or (needs_gzip and not has_gzip):
        tools = "bash and gzip" if needs_gzip else "bash"
        raise PrerequisiteNotMetError(
            f"[database].image '{image}' lacks the {tools} tools needed by a restore. "
            "Choose a compatible PostgreSQL image. Nothing has been changed."
        )
    if not restricted:
        return
    # plpgsql is trusted in every PostgreSQL that knows the word.
    if "plpgsql" not in trusted:
        raise PrerequisiteNotMetError(
            f"Cannot tell which extensions {image} marks as trusted. Nothing has "
            "been changed."
        )
    untrusted = restricted - trusted
    if untrusted:
        raise PrerequisiteNotMetError(
            f"The databases use extensions that [database].image '{image}' does "
            f"not mark as trusted: {', '.join(sorted(untrusted))}. A database is "
            "restored into the new cluster by its own role, never by the "
            "superuser, and only a superuser may create an untrusted extension. "
            "Use an image whose control file for the extension says "
            "`trusted = true`, or drop the extension. To let the superuser "
            f"restore a database whose content you trust, set {SUPERUSER_RESTORE_ENV} "
            "to its name. Nothing has been changed."
        )


def _check_disk_space(settings: Settings, size: int) -> None:
    path = _dump_path(settings)
    usage = shutil.disk_usage(settings.base_data_dir)
    reserve = system_ops._reserve_bytes(usage.total)
    if usage.free - size < reserve:
        raise PrerequisiteNotMetError(
            f"Dumping the databases to {path} may need up to {size / 1024**3:.1f} GiB, "
            f"but {usage.free / 1024**3:.1f} GiB is free there and "
            f"{reserve / 1024**3:.1f} GiB must stay free. Nothing has been changed."
        )


@contextlib.contextmanager
def _started(
    client: DockerClient, settings: Settings, cluster: dict[str, Any]
) -> Iterator[Any]:
    """The old cluster, running meanwhile; a stopped one is stopped again."""
    container = client.containers.get(cluster["container"])
    if container.id != cluster["old_container_id"]:
        raise PrerequisiteNotMetError(
            f"{cluster['container']} changed during the PostgreSQL upgrade."
        )
    started = container.status != "running"
    if started:
        container.start()
    try:
        system_ops._wait_pg_ready(client, settings, container_name=container.name)
        yield container
    finally:
        # A deliberately stopped cluster (disabled production) stays stopped,
        # whether or not the upgrade goes ahead.
        if started:
            container.stop()


def _plan(
    client: DockerClient, settings: Settings, *, preflight: bool = False
) -> dict[str, Any] | None:
    """Check the upgrade prerequisites and describe it; nothing is changed.

    Returns None when no cluster is older than ``[database].image``.
    ``preflight`` stays read-only for ``oduflow upgrade``: stopped clusters are
    not started (startup checks them) and no image is pulled.
    """
    major = _configured_major(client, settings)
    clusters = []
    for kind, name, volume_name, container, data_major in _initialized(
        client, settings
    ):
        if data_major >= major:
            continue
        volume = _volume(client, volume_name)
        mounts = container.attrs.get("Mounts", [])
        if volume is None or not any(
            m.get("Destination") == _PGDATA
            and m.get("Type") == "volume"
            and m.get("Name") == volume_name
            for m in mounts
        ):
            raise PrerequisiteNotMetError(
                f"Unexpected PGDATA mount on {name}; refusing the PostgreSQL upgrade."
            )
        if container.labels.get(settings.managed_label) != "true":
            raise PrerequisiteNotMetError(
                f"{name} is not an Oduflow-managed container."
            )
        if kind == "dev":
            expected = os.path.realpath(system_ops._pg_tablespaces_host_dir(settings))
            if any(
                m.get("Destination") == "/tablespaces"
                and os.path.realpath(m.get("Source", "")) != expected
                for m in mounts
            ):
                raise PrerequisiteNotMetError(
                    f"The tablespace mount of {name} does not match the configured "
                    "data directory; refusing to delete PostgreSQL files."
                )
        clusters.append(
            {
                "kind": kind,
                "container": name,
                "volume": volume_name,
                "old_container_id": container.id,
                "old_image": container.attrs["Config"]["Image"],
                "old_volume_created": volume.attrs["CreatedAt"],
                "old_major": data_major,
                "was_running": container.status == "running",
                "databases": [],
                "restored_databases": [],
                "roles_restored": False,
                "phase": "dump",
            }
        )
    if not clusters:
        return None
    kinds = {c["kind"] for c in clusters}
    if "dev" in kinds:
        _check_environments(
            client,
            settings,
            next(c["old_major"] for c in clusters if c["kind"] == "dev"),
        )
    if "prod" in kinds:
        from oduflow import wal_monitor

        if wal_monitor.state(settings).get("latched"):
            raise PrerequisiteNotMetError(
                "Production disk protection is active. Recover WAL archiving and "
                "release the cluster protection before upgrading PostgreSQL."
            )
    if "dev" in kinds:
        for team in settings.teams.values():
            if any(
                Path(team.data_dir, ".template-publications").glob("*/journal.json")
            ):
                raise PrerequisiteNotMetError(
                    "A template import needs recovery. Start Oduflow on the current PostgreSQL "
                    "image and recover the import before upgrading the cluster."
                )
    templates = _templates(settings) if "dev" in kinds else []
    extensions: set[str] = set()
    restricted: set[str] = set()
    size = 0
    for cluster in clusters:
        if preflight and not cluster["was_running"]:
            continue
        with _started(client, settings, cluster):
            databases, used, by_role, nbytes = _inventory(
                client, settings, cluster, templates
            )
        cluster["databases"] = databases
        extensions |= used
        restricted |= by_role
        size += nbytes
    state: dict[str, Any] = {
        "version": 2,
        "image": settings.postgres_image,
        "stopped": [],
        "clusters": clusters,
        "templates": templates,
        "restored": [],
        "skipped": [],
    }
    if preflight:
        return state
    # Pin one image for both clusters before either old cluster is removed.
    image_id, target_major = _pull_target(client, settings.postgres_image)
    if any(c["old_major"] >= target_major for c in clusters):
        raise PrerequisiteNotMetError(
            f"{settings.postgres_image} is PostgreSQL {target_major}, not newer "
            "than the clusters it would upgrade."
        )
    needs_bash = any(cluster.get("public_vector_databases") for cluster in clusters)
    needs_gzip = False
    for template in templates:
        team = settings.teams[template["team"]]
        dump = team.get_template_sql_path(template["name"])
        gzipped = dump.endswith(".gz")
        text_dump = system_ops._is_text_dump(dump)
        try:
            if gzipped and not text_dump:
                # A TOC read can stop before gzip reaches its checksum.
                with gzip.open(dump, "rb") as stream:
                    while stream.read(1024 * 1024):
                        pass
            with system_ops._inspected_template_dump(
                client, settings, team, image_id, dump
            ) as (restore_path, vector):
                if vector.required:
                    extensions.add("vector")
                use_gzip = gzipped and restore_path == dump
                needs_gzip |= use_gzip
                needs_bash |= use_gzip or vector.filter_comment
        except (
            OSError,
            EOFError,
            ExternalCommandError,
            PrerequisiteNotMetError,
        ) as exc:
            raise PrerequisiteNotMetError(
                f"Cannot restore template {template['team']}/{template['name']} on the target "
                f"PostgreSQL image: {exc}. Nothing has been changed."
            ) from exc
    _check_extensions(
        client,
        settings.postgres_image,
        image_id,
        extensions,
        restricted,
        needs_bash=needs_bash,
        needs_gzip=needs_gzip,
    )
    _check_disk_space(settings, size)
    state["image_id"] = image_id
    state["major"] = target_major
    return state


def _journal_path(settings: Settings) -> str:
    return os.path.join(settings.base_data_dir, _JOURNAL)


def _dump_path(settings: Settings, kind: str = "") -> str:
    return os.path.join(settings.base_data_dir, _DUMP_DIR, kind)


def _save(settings: Settings, state: dict[str, Any]) -> None:
    atomic_write_private_json(_journal_path(settings), state)


def _run_helper(
    client: DockerClient,
    settings: Settings,
    image_id: str,
    cluster_container: str,
    command: list[str],
    directory: str,
    label: str,
    *,
    progress_path: str = "",
    password: str = "",
    superuser: bool = False,
    options: str = "",
    writable: bool = True,
) -> None:
    """Run a client tool of the new image against a cluster, to completion.

    The helper shares the cluster's network namespace and connects to
    127.0.0.1, which the image's default pg_hba trusts, and reads or writes
    dumps through a bind mount, which keeps an archive seekable for a parallel
    restore. Progress is logged only after a successful container poll, so the
    startup watchdog still notices a wedged Docker daemon.

    The helper is given the password of the role its command connects as and
    no other: ``password`` is a scoped role's, ``superuser=True`` asks for the
    superuser's, and a command that does not connect (``pg_restore --list``)
    gets none. The superuser's password opens both clusters from every team
    network for as long as it is valid, long after this container is gone, so
    it goes only where the superuser itself has to act. ``options`` are
    session settings for the connection (PGOPTIONS). ``writable=False`` mounts
    the dumps read-only, for a restore.

    The tools only read and write files and talk to a socket, so the helper
    keeps one capability: reading and writing the dump directory whoever owns
    it. Without the rest, a client that an archive or a server's answer got
    the better of cannot sniff or spoof on the cluster's networks.
    """
    name = f"{settings.prefix}{_HELPER}"
    stale = _container(client, name)
    if stale is not None:
        stale.remove(force=True, v=True)
    environment = {}
    if superuser:
        environment["PGPASSWORD"] = settings.db_password
    elif password:
        environment["PGPASSWORD"] = password
    if options:
        environment["PGOPTIONS"] = options
    helper = client.containers.run(
        image_id,
        command[1:],
        entrypoint=command[0],
        name=name,
        detach=True,
        network_mode=f"container:{cluster_container}",
        environment=environment,
        volumes={directory: {"bind": "/dump", "mode": "rw" if writable else "ro"}},
        cap_drop=["ALL"],
        cap_add=["DAC_OVERRIDE"],
        security_opt=["no-new-privileges"],
        log_config={"type": "json-file"},
    )
    started = last_beat = time.monotonic()
    try:
        while True:
            helper.reload()
            if helper.status not in ("created", "running", "restarting"):
                break
            now = time.monotonic()
            if now - last_beat >= _HEARTBEAT_SECONDS:
                detail = ""
                if progress_path and os.path.isfile(progress_path):
                    written = os.path.getsize(progress_path) / 1024**2
                    detail = f", {written:.0f} MiB written"
                logger.info("%s for %.0fs%s", label, now - started, detail)
                last_beat = now
            time.sleep(_POLL_SECONDS)
        code = int(helper.attrs.get("State", {}).get("ExitCode", 1))
        if code:
            output = helper.logs().decode("utf-8", errors="replace")
            raise ExternalCommandError(command[0], code, output[-2000:])
    finally:
        with contextlib.suppress(docker.errors.APIError):
            helper.remove(force=True, v=True)


def _stop_applications(
    client: DockerClient, settings: Settings, state: dict[str, Any]
) -> None:
    """Stop services and production Odoo, so nothing changes after its dump."""
    prod = any(c["kind"] == "prod" for c in state["clusters"])
    running = client.containers.list(
        filters={"label": f"{settings.managed_label}=true"}
    )
    for container in sorted(running, key=lambda c: c.name):
        labels = container.labels
        # Another Oduflow instance on the same daemon has its own prefix.
        if not container.name.startswith(settings.prefix):
            continue
        if not (
            labels.get("oduflow.service")
            or (
                prod
                and labels.get("oduflow.prod") == "true"
                and container.name != settings.prod_db_container
            )
        ):
            continue
        # Recorded first: a crash right after the stop must still restart it.
        state["stopped"].append(container.name)
        _save(settings, state)
        logger.info("Stopping %s for the PostgreSQL upgrade", container.name)
        container.stop()


def _start(client: DockerClient, name: str) -> None:
    try:
        client.containers.get(name).start()
        logger.info("Started %s again", name)
    except docker.errors.NotFound:
        logger.warning("%s was stopped for the PostgreSQL upgrade and is gone", name)
    except docker.errors.APIError:
        logger.exception("Could not start %s again", name)


def _cancel(client: DockerClient, settings: Settings, state: dict[str, Any]) -> None:
    """Drop an upgrade that has not removed an old cluster yet."""
    for cluster in state["clusters"]:
        # The removal phase stops an old cluster first.
        container = _container(client, cluster["container"])
        if (
            cluster["was_running"]
            and container is not None
            and container.id == cluster["old_container_id"]
            and container.status != "running"
        ):
            _start(client, cluster["container"])
    for name in state["stopped"]:
        _start(client, name)
    if state.get("archive_deletion_started") and settings.backup is not None:
        from oduflow import backup_scheduler

        # The kept cluster's archive may be partly deleted: a new base
        # backup makes it restorable again.
        backup_scheduler.request_base_backup(settings)
    shutil.rmtree(_dump_path(settings), ignore_errors=True)
    with contextlib.suppress(FileNotFoundError):
        os.remove(_journal_path(settings))


def _dump_cluster(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
) -> None:
    directory = _dump_path(settings, cluster["kind"])
    os.makedirs(directory, mode=0o700, exist_ok=True)
    with _started(client, settings, cluster) as container:
        roles = [
            system_ops._exec_sql(client, settings, sql, container_name=container.name)
            for sql in (_ROLES_SQL, _MEMBERSHIPS_SQL)
        ]
        atomic_write_private_text(
            os.path.join(directory, "roles.sql"), "\n".join(roles) + "\n"
        )
        for name in cluster["databases"]:
            _dump_database(client, settings, state, cluster, container.name, name)
            # Read the archive back before anything is removed. Nothing is
            # connected to, so the helper is given no password.
            _run_helper(
                client,
                settings,
                state["image_id"],
                container.name,
                ["pg_restore", "--list", "-f", "/dev/null", f"/dump/{name}.pgdump"],
                directory,
                f"Verifying the dump of {name}",
                writable=False,
            )


def _dump_database(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
    container: str,
    name: str,
) -> None:
    """Dump one carried database out of the old cluster, as its own role.

    The role that restores a database (see _restore_database) also dumps it:
    pg_dump reads what the tenant defined, and an old cluster is the one most
    likely to run a release in which reading could be turned into running
    (CVE-2024-7348). The helper gets that role's password, not the
    superuser's. Roles are dumped apart from this, by the superuser from the
    cluster's own catalog (see _dump_cluster).

    What a role cannot read fails the dump, and with it the upgrade, while
    every old cluster is still intact. What it would leave out without
    failing is refused when the upgrade is planned (see _inventory).

    A database named in SUPERUSER_RESTORE_ENV is dumped by the superuser, as
    every database was before: it holds what only a superuser can recreate,
    and may hold what only a superuser can read. The server is told not to
    expand what is not a plain relation, when it is recent enough to know how.
    """
    directory = _dump_path(settings, cluster["kind"])
    dump = f"{name}.pgdump"
    command = ["-Fc", "-f", f"/dump/{dump}", name]
    label = f"Dumping database {name}"
    progress = os.path.join(directory, dump)
    if name in _superuser_restores():
        logger.warning(
            "Dumping database %s as the PostgreSQL superuser, as %s asks",
            name,
            SUPERUSER_RESTORE_ENV,
        )
        guard = system_ops.superuser_dump_environment(
            client, settings, name, container_name=container
        )
        _run_helper(
            client,
            settings,
            state["image_id"],
            container,
            ["pg_dump", "-h", "127.0.0.1", "-U", settings.db_user, *command],
            directory,
            label,
            progress_path=progress,
            superuser=True,
            options=guard.get("PGOPTIONS", ""),
        )
        return
    role = _carried_roles(settings, cluster["kind"]).get(name)
    if role is None:
        raise PrerequisiteNotMetError(
            f"Database {name} has no scoped role on record, and is not dumped "
            "by the superuser. Put its credentials file back and restart "
            "Oduflow to retry. "
            + _superuser_restore_hint(name)
            + " Nothing has been changed."
        )
    user, password = role
    try:
        _run_helper(
            client,
            settings,
            state["image_id"],
            container,
            ["pg_dump", "-h", "127.0.0.1", "-U", user, *command],
            directory,
            label,
            progress_path=progress,
            password=password,
        )
    except ExternalCommandError as exc:
        raise PrerequisiteNotMetError(
            f"Database {name} could not be dumped by its own role '{user}': "
            f"{exc.output.strip()}. A database is carried into the new cluster "
            "by its own role, never by the superuser, so that role has to be "
            "able to connect to it and to read everything in it. "
            + _superuser_restore_hint(name)
            + " "
            + _keep_hint(cluster["old_major"])
        ) from exc


def _remove_old(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
) -> None:
    container = _container(client, cluster["container"])
    if container is not None:
        if container.id != cluster["old_container_id"]:
            raise PrerequisiteNotMetError(
                "PostgreSQL container changed during the upgrade; refusing to remove it."
            )
        container.stop()
        container.remove()
    volume = _volume(client, cluster["volume"])
    if volume is not None:
        if volume.attrs["CreatedAt"] != cluster["old_volume_created"]:
            raise PrerequisiteNotMetError(
                "PostgreSQL volume changed during the upgrade; refusing to remove it."
            )
        volume.remove()
    if cluster["kind"] == "dev":
        # Use the container's root user to remove postgres-owned physical files.
        # Leave team directories (and their XFS project IDs) in place.
        tablespaces = system_ops._pg_tablespaces_host_dir(settings)
        if os.path.isdir(tablespaces):
            run_for_output(
                client,
                state["image_id"],
                [
                    "-c",
                    "find /tablespaces -mindepth 2 -maxdepth 2 -type d "
                    f"-name 'PG_{int(cluster['old_major'])}_*' -exec rm -rf -- {{}} +",
                ],
                entrypoint="sh",
                user="root",
                network_disabled=True,
                volumes={tablespaces: {"bind": "/tablespaces", "mode": "rw"}},
            )


def _retire_archive(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
) -> None:
    """Delete the old production archive before any old cluster is removed.

    S3 can refuse for reasons unrelated to PostgreSQL; failing here, with every
    old cluster intact, cancels the upgrade instead of stranding it halfway.
    """
    container = _container(client, cluster["container"])
    if container is not None and container.id == cluster["old_container_id"]:
        container.stop()  # archives nothing after its archive is gone
    state["archive_deletion_started"] = True
    _save(settings, state)
    try:
        _delete_walg_archive(settings)
    except Exception:
        if all(_intact(client, c) for c in state["clusters"]):
            _cancel(client, settings, state)
        raise
    state["archive_deleted"] = True
    _save(settings, state)


def _delete_walg_archive(settings: Settings) -> None:
    """Delete the stopped old cluster's WAL-G archive before the new one archives.

    The new cluster restarts at timeline 1, so its segments would overwrite old
    ones piecemeal and PITR could still pick an old base backup. Operators take
    their own backup before upgrading; this archive has no further use.
    """
    backup = settings.backup
    assert backup is not None
    client = s3_client.make_client(backup)
    # Trailing slash: WAL-G's prefix only, never a sibling such as walg-old/.
    prefix = f"{backup.prefix}/walg/"
    deleted = 0
    for page in client.get_paginator("list_objects_v2").paginate(
        Bucket=backup.bucket, Prefix=prefix
    ):
        objects = [{"Key": item["Key"]} for item in page.get("Contents", [])]
        if not objects:
            continue
        response = client.delete_objects(
            Bucket=backup.bucket, Delete={"Objects": objects, "Quiet": True}
        )
        if response.get("Errors"):
            error = response["Errors"][0]
            raise PrerequisiteNotMetError(
                f"Cannot delete the old WAL-G archive object {error.get('Key')}: "
                f"{error.get('Code')} {error.get('Message')}"
            )
        deleted += len(objects)
    logger.info(
        "Deleted %d objects of the old WAL-G archive at s3://%s/%s",
        deleted,
        backup.bucket,
        prefix,
    )


def _create_new(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
) -> None:
    labels = {settings.managed_label: "true", settings.system_label: "true"}
    pinned = replace(settings, postgres_image=state["image_id"])
    if _volume(client, cluster["volume"]) is None:
        client.volumes.create(cluster["volume"], labels=labels)
    if cluster["kind"] == "dev":
        system_ops._ensure_pg_container(client, pinned, labels)
    else:
        system_ops._ensure_prod_pg_container(client, pinned, labels)
    system_ops._wait_pg_ready(
        client, settings, timeout=120, container_name=cluster["container"]
    )
    if _data_major(client.containers.get(cluster["container"])) != state["major"]:
        raise PrerequisiteNotMetError(
            f"Replacement PostgreSQL cluster is not version {state['major']}."
        )
    if cluster["kind"] == "prod":
        from oduflow import walg

        # The production configuration keeps WAL until an archive command is
        # set; a large restore would fill the disk before archiving is enabled.
        walg.apply_archive_command(client, settings, enabled=False)


def _restore_cluster(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
) -> None:
    container = cluster["container"]
    directory = _dump_path(settings, cluster["kind"])
    if cluster["kind"] == "dev":
        # A dump records its database's tablespace.
        for team in settings.teams.values():
            system_ops.ensure_team_tablespace(client, settings, team)
    if not cluster["roles_restored"]:
        roles = Path(directory, "roles.sql").read_text().strip()
        if roles:
            system_ops._exec_sql(client, settings, roles, container_name=container)
        cluster["roles_restored"] = True
        _save(settings, state)
    for name in cluster["databases"]:
        if name in cluster["restored_databases"]:
            continue
        logger.info("Restoring database %s into the new PostgreSQL cluster", name)
        # A failed attempt may have left part of it behind.
        system_ops._exec_sql(
            client,
            settings,
            f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE);',
            container_name=container,
        )
        dump = f"{name}.pgdump"
        try:
            _restore_database(client, settings, state, cluster, name)
        except ExternalCommandError as exc:
            # The database's own role restores it; what only a superuser can
            # recreate is the one failure an operator cannot fix in the data.
            way_out = (
                ""
                if name in _superuser_restores()
                else " It is restored by its own role, not by the superuser. "
                + _superuser_restore_hint(name)
            )
            raise PrerequisiteNotMetError(
                f"Database {name} could not be restored into the new PostgreSQL "
                f"cluster: {exc.output}. Its dump is kept at "
                f"{os.path.join(directory, dump)}. Fix the cause and restart "
                f"Oduflow to retry.{way_out}"
            ) from exc
        cluster["restored_databases"].append(name)
        _save(settings, state)


def _restore_database(
    client: DockerClient,
    settings: Settings,
    state: dict[str, Any],
    cluster: dict[str, Any],
    name: str,
) -> None:
    """Restore one dumped database into the new cluster, as its own role.

    The content of a database is its tenant's, and restoring it runs what that
    content defines: a function in a CHECK constraint is called for every
    copied row, and one behind a domain already when an aggregate or a
    partition that uses the domain is created. So the superuser restores none
    of it. It restores what describes the database itself — CREATE DATABASE
    with its locale and tablespace, ALTER DATABASE ... SET, the database's
    comment and privileges — which is all ``--create`` leaves of an archive
    filtered to a schema that cannot exist, and makes the scoped role on
    Oduflow's records the owner. That role then restores everything inside,
    with ``--no-owner``: it may not give objects to anyone else, and a managed
    database belongs to its one role anyway. Privileges are restored as
    recorded.

    The role connects through the cluster's own network namespace like the
    superuser does, so pg_hba decides whether its password is asked for; the
    helper is given that password and no other. Unlike psql, pg_restore has no
    commands an archive's SQL could address, and the archive is one Oduflow
    wrote itself.

    A database named in SUPERUSER_RESTORE_ENV is restored whole by the
    superuser, as every database was before: the operator's way out for
    content only a superuser can recreate.
    """
    container = cluster["container"]
    directory = _dump_path(settings, cluster["kind"])
    archive = f"/dump/{name}.pgdump"
    connect = ["pg_restore", "-h", "127.0.0.1", "-U", settings.db_user]
    create = ["-d", "postgres", "--create", "--exit-on-error"]
    jobs = ["-j", str(system_ops._pg_restore_jobs())]
    if name in _superuser_restores():
        logger.warning(
            "Restoring database %s as the PostgreSQL superuser, as %s asks: "
            "whatever its content defines runs with superuser rights",
            name,
            SUPERUSER_RESTORE_ENV,
        )
        # An archive the superuser restores may create event triggers, and
        # what follows them in it (a materialized view's refresh, every
        # further connection of a parallel restore) would fire them. A
        # server that can keep them quiet for the session is told to.
        quiet = system_ops.superuser_session_environment(
            settings, client.containers.get(container)
        )
        _run_helper(
            client,
            settings,
            state["image_id"],
            container,
            [*connect, *create, *jobs, archive],
            directory,
            f"Restoring database {name}",
            superuser=True,
            options=quiet.get("PGOPTIONS", ""),
            writable=False,
        )
        return
    role = _carried_roles(settings, cluster["kind"]).get(name)
    if role is None:
        raise PrerequisiteNotMetError(
            f"Database {name} has no scoped role on record, and is not restored "
            "into the new PostgreSQL cluster by the superuser. Its dump is kept "
            f"at {os.path.join(directory, f'{name}.pgdump')}. Put its credentials "
            "file back and restart Oduflow to retry. " + _superuser_restore_hint(name)
        )
    user, password = role
    prepare_vector = name in cluster.get("public_vector_databases", [])
    if prepare_vector:
        create.append("--no-owner")
    _run_helper(
        client,
        settings,
        state["image_id"],
        container,
        [*connect, *create, "-n", _NO_SCHEMA, archive],
        directory,
        f"Creating database {name}",
        superuser=True,
        writable=False,
    )
    restore = [
        "pg_restore",
        "-h",
        "127.0.0.1",
        "-U",
        user,
        "-d",
        name,
        "--no-owner",
        "--exit-on-error",
        *jobs,
    ]
    if prepare_vector:
        if not system_ops.enable_vector_in_empty_database(
            client, settings, name, container_name=container
        ):
            raise PrerequisiteNotMetError(
                f"The target PostgreSQL image lacks pgvector for {name}."
            )
        restore = pgvector.archive_command(restore, archive)
    else:
        restore.append(archive)
    system_ops._exec_sql(
        client,
        settings,
        f'ALTER DATABASE "{name}" OWNER TO "{user}";',
        container_name=container,
    )
    _run_helper(
        client,
        settings,
        state["image_id"],
        container,
        restore,
        directory,
        f"Restoring database {name}",
        password=password,
        writable=False,
    )


@contextlib.contextmanager
def _restore_heartbeat(settings: Settings, label: str, tpl_db: str) -> Iterator[None]:
    """Log restore activity so the startup watchdog sees a long restore progress.

    Each beat is a query through Docker, never a bare timer: if the daemon
    wedges, the probe blocks too, logging stops and the watchdog still fires.
    """
    done = threading.Event()
    started = time.monotonic()

    def run() -> None:
        client = get_client()
        while not done.wait(_HEARTBEAT_SECONDS):
            try:
                activity = system_ops._exec_sql(
                    client,
                    settings,
                    "SELECT left(query, 120) FROM pg_stat_activity "
                    f"WHERE datname = '{tpl_db}' AND state = 'active' LIMIT 1;",
                )
            except Exception:
                logger.debug("Template restore probe failed", exc_info=True)
                continue
            logger.info(
                "Restoring template %s for %.0fs: %s",
                label,
                time.monotonic() - started,
                activity or "copying or converting the dump",
            )

    thread = threading.Thread(
        target=run, name="oduflow-template-restore-heartbeat", daemon=True
    )
    thread.start()
    try:
        yield
    finally:
        done.set()


def _restore_templates(settings: Settings, state: dict[str, Any]) -> None:
    skipped = state.setdefault("skipped", [])
    for template in state["templates"]:
        key = [template["team"], template["name"]]
        if key in state["restored"] or key in skipped:
            continue
        team = settings.teams.get(template["team"])
        # Resolve the dump again: an operator may have fixed it under another
        # name, or deleted the template (or its team) to skip a broken restore.
        dump = team.get_template_sql_path(template["name"]) if team else ""
        if team is None or not os.path.isfile(dump):
            logger.warning(
                "Template %s/%s was removed before its restore on the new "
                "PostgreSQL cluster; skipping it",
                *key,
            )
            skipped.append(key)
            _save(settings, state)
            continue
        logger.info("Restoring template %s/%s on the new PostgreSQL cluster", *key)
        tpl_db = get_template_db_name(template["name"], template["team"])
        try:
            with _restore_heartbeat(settings, "/".join(key), tpl_db):
                system_ops.reload_template(
                    settings,
                    team,
                    template["name"],
                    dump_path=dump,
                    persist_dump=False,
                    strict=True,
                )
        except Exception as exc:
            raise PrerequisiteNotMetError(
                f"Template {key[0]}/{key[1]} could not be restored on the new "
                f"PostgreSQL cluster: {str(exc)[-2000:]}. Fix its dump and restart "
                "Oduflow to retry, or skip it by deleting it: "
                f"`oduflow delete-template {key[1]} --team {key[0]}`."
            ) from exc
        state["restored"].append(key)
        _save(settings, state)


def _start_applications(
    client: DockerClient, settings: Settings, state: dict[str, Any]
) -> None:
    """Bring production and services back before the templates are restored.

    They do not depend on templates: a broken template dump must not keep
    them down until it is fixed.
    """
    clusters = {c["kind"]: c for c in state["clusters"]}
    # init_system attaches the clusters to the team networks and reconciles
    # pg_hba only after this; the applications started below need both now.
    for team in settings.teams.values():
        system_ops.ensure_team_network(client, settings, team)
    if "dev" in clusters:
        system_ops._reconcile_pg_hba(
            client, settings, container_name=settings.shared_db_container
        )
    prod = clusters.get("prod")
    if prod is not None:
        if prod["was_running"] and settings.prod_enabled:
            # Production starts only once PostgreSQL retains WAL for archiving.
            system_ops.ensure_prod_infra(client, settings, force=True)
        elif not prod["was_running"]:
            client.containers.get(settings.prod_db_container).stop()
        if settings.backup is not None:
            from oduflow import backup_scheduler

            # The new archive has no base backup to recover from yet.
            backup_scheduler.request_base_backup(settings)
    for name in state["stopped"]:
        _start(client, name)


def _finish(client: DockerClient, settings: Settings, state: dict[str, Any]) -> None:
    for image in {c["old_image"] for c in state["clusters"]} - {
        settings.postgres_image
    }:
        try:
            client.images.remove(image)
        except docker.errors.ImageNotFound:
            pass
        except docker.errors.APIError:
            logger.info("Keeping old PostgreSQL image %s (still referenced)", image)
    shutil.rmtree(_dump_path(settings), ignore_errors=True)
    os.remove(_journal_path(settings))
    logger.info(
        "PostgreSQL upgrade to %s complete (%d clusters, %d databases, "
        "%d templates, %d skipped)",
        settings.postgres_image,
        len(state["clusters"]),
        sum(len(c["databases"]) for c in state["clusters"]),
        len(state["restored"]),
        len(state["skipped"]),
    )


def _run(client: DockerClient, settings: Settings, state: dict[str, Any]) -> None:
    clusters = state["clusters"]
    if any(c["phase"] == "dump" for c in clusters):
        try:
            _stop_applications(client, settings, state)
            for cluster in clusters:
                _dump_cluster(client, settings, state, cluster)
        except Exception:
            # Nothing has been removed: leave everything as it was.
            _cancel(client, settings, state)
            raise
        for cluster in clusters:
            cluster["phase"] = "remove_old"
        _save(settings, state)
    prod = next((c for c in clusters if c["kind"] == "prod"), None)
    if (
        prod is not None
        and prod["phase"] == "remove_old"
        and settings.backup is not None
        and not state.get("archive_deleted")
    ):
        _retire_archive(client, settings, state, prod)
    for cluster in clusters:
        if cluster["phase"] == "remove_old":
            logger.info("Removing old PostgreSQL cluster %s", cluster["container"])
            _remove_old(client, settings, state, cluster)
            cluster["phase"] = "create_new"
            _save(settings, state)
        if cluster["phase"] == "create_new":
            _create_new(client, settings, state, cluster)
            cluster["new_container_id"] = client.containers.get(cluster["container"]).id
            cluster["phase"] = "restore"
            _save(settings, state)
        container = _container(client, cluster["container"])
        if container is None or container.id != cluster["new_container_id"]:
            raise PrerequisiteNotMetError(
                f"Replacement cluster {cluster['container']} changed or disappeared. "
                "Restore it before resuming the PostgreSQL upgrade."
            )
        if container.status != "running":
            container.start()
        system_ops._wait_pg_ready(client, settings, container_name=container.name)
        if cluster["phase"] == "restore":
            _restore_cluster(client, settings, state, cluster)
            cluster["phase"] = "done"
            _save(settings, state)
    if not state.get("applications_started"):
        _start_applications(client, settings, state)
        state["applications_started"] = True
        _save(settings, state)
    _restore_templates(settings, state)
    _finish(client, settings, state)


def _legacy_finished(legacy: dict[str, Any]) -> bool:
    done = {
        tuple(key) for key in legacy.get("restored", []) + legacy.get("skipped", [])
    }
    return all(c["phase"] == "restore" for c in legacy.get("clusters", [])) and all(
        (t["team"], t["name"]) in done for t in legacy.get("templates", [])
    )


def _legacy_pending(settings: Settings) -> bool:
    path = os.path.join(settings.base_data_dir, _LEGACY_JOURNAL)
    return os.path.isfile(path) and not _legacy_finished(
        json.loads(Path(path).read_text())
    )


def _adopt_legacy(client: DockerClient, settings: Settings, path: str) -> None:
    """Take over a v1.85.0 replacement that removed an old cluster.

    Its plan only allowed clusters without databases to remove, so templates
    are all that is left to restore. A cluster it left intact is not taken
    over: it may hold databases created since, so a regular plan upgrades it.
    A finished replacement, or one that removed nothing, needs no journal.
    """
    legacy = json.loads(Path(path).read_text())
    intact = [
        c
        for c in legacy.get("clusters", [])
        if c["phase"] == "remove_old" and _intact(client, c)
    ]
    clusters = [c for c in legacy.get("clusters", []) if c not in intact]
    for cluster in intact:
        # v1.85.0 stopped it before its failed removal.
        if cluster["kind"] == "dev" or settings.prod_enabled:
            _container(client, cluster["container"]).start()
    if clusters and not _legacy_finished(legacy):
        _save(
            settings,
            {
                "version": 2,
                "image": clusters[0]["image"],
                "image_id": clusters[0]["image_id"],
                "major": clusters[0].get("major", 16),
                "stopped": [],
                # Removing a production cluster began with its archive.
                "archive_deleted": True,
                "clusters": [
                    {
                        **c,
                        "old_major": 15,
                        "was_running": True,
                        "databases": [],
                        "restored_databases": [],
                        "roles_restored": True,
                    }
                    for c in clusters
                ],
                "templates": legacy.get("templates", []),
                "restored": legacy.get("restored", []),
                "skipped": legacy.get("skipped", []),
            },
        )
    os.remove(path)


def _resume(client: DockerClient, settings: Settings) -> dict[str, Any] | None:
    path = _journal_path(settings)
    legacy = os.path.join(settings.base_data_dir, _LEGACY_JOURNAL)
    if not os.path.isfile(path) and os.path.isfile(legacy):
        _adopt_legacy(client, settings, legacy)
    if not os.path.isfile(path):
        return None
    state: dict[str, Any] = json.loads(Path(path).read_text())
    if all(
        c["phase"] == "dump" or (c["phase"] == "remove_old" and _intact(client, c))
        for c in state["clusters"]
    ):
        # No old cluster has been removed: plan again from the current state,
        # so a changed configuration, including a reverted image, takes effect.
        _cancel(client, settings, state)
        return None
    # An interrupted upgrade already pinned its target by image ID. Resume
    # journals written with the former implicit default after a code upgrade.
    previous_default = (
        not settings.postgres_image_explicit
        and settings.postgres_image == DEFAULT_POSTGRES_IMAGE
        and state["image"] in {"postgres:16", "pgvector/pgvector:0.8.7-pg16-bookworm"}
    )
    if settings.postgres_image != state["image"] and not previous_default:
        raise PrerequisiteNotMetError(
            f"Keep [database].image '{state['image']}' configured until the "
            "PostgreSQL upgrade finishes: an old cluster has already been removed."
        )
    return state


def preflight(settings: Settings) -> None:
    """Refuse an ``oduflow upgrade`` whose restart could not start or upgrade.

    ``oduflow upgrade`` runs this with the new code before ``self-update``
    restarts the service, so the old server keeps serving while the operator
    resolves what is listed.
    """
    if os.path.isfile(_journal_path(settings)) or _legacy_pending(settings):
        return  # under way; the next start resumes it
    validate_configuration(settings)
    _plan(get_client(), settings, preflight=True)


def _outdated(client: DockerClient, settings: Settings) -> bool:
    """Some cluster is older than ``[database].image``."""
    major = _configured_major(client, settings)
    return any(m < major for *_, m in _initialized(client, settings))


def upgrade(settings: Settings) -> None:
    """Upgrade every cluster older than ``[database].image``, or resume doing so.

    Runs on every start after :func:`validate_configuration`; returns at once
    when no upgrade is requested or under way.
    """
    client = get_client()
    legacy = os.path.join(settings.base_data_dir, _LEGACY_JOURNAL)
    if not (
        os.path.isfile(_journal_path(settings))
        or os.path.isfile(legacy)
        or _outdated(client, settings)
    ):
        return
    with instance_lock.exclusive(settings, "upgrade PostgreSQL"):
        state = _resume(client, settings)
        if state is not None:
            _run(client, settings, state)
        # A taken-over v1.85.0 replacement can leave a cluster to upgrade.
        state = _plan(client, settings)
        if state is None:
            return
        _save(settings, state)
        logger.info(
            "Upgrading PostgreSQL clusters %s to %s",
            ", ".join(c["container"] for c in state["clusters"]),
            settings.postgres_image,
        )
        _run(client, settings, state)


def refuse_pending(settings: Settings) -> None:
    """Refuse a CLI command while a PostgreSQL upgrade is requested or under way.

    Only the server upgrades: a separate process doing so could remove
    clusters from under a running server.
    """
    if (
        os.path.isfile(_journal_path(settings))
        or _legacy_pending(settings)
        or _outdated(get_client(), settings)
    ):
        raise PrerequisiteNotMetError(
            "A PostgreSQL upgrade is requested or under way. Restart the Oduflow "
            "server to run it, then run this command again."
        )

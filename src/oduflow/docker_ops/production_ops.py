"""Production environment lifecycle (create/update/rollback/delete).

A production environment is, at the docker_ops layer, a *namespaced*
environment: its internal env name is ``prod-{name}`` flowing through the
shared :mod:`oduflow.naming` chain, so container naming, PG roles, module
install/upgrade, logs and exec primitives are reused untouched — while a
separate metadata plane (the per-team ``productions.json`` registry, no
``oduflow.branch`` label on containers) keeps productions invisible to
every dev-side code path (dev listing, reaper, dev quotas) by construction.

Key differences from dev environments:

- databases live in the dedicated production PostgreSQL cluster
  (``settings.prod_db_container``), never the shared dev one;
- a custom domain per production (Traefik ``Host(...)`` rule) instead of
  the ``{slug}.{team.hostname}`` scheme — traefik routing mode required;
- full git clone (commit history is the point: rollback targets, deploy
  history) instead of ``--depth 1``;
- a production odoo.conf chain (team ``odoo.prod.conf`` > bundled
  ``odoo-prod.conf``; never the repo) with auto-tuned workers/limits
  injected on top (see :mod:`oduflow.prod_tune`);
- no ``--dev=xml``, no sanitize/neutralize, plain filestore directory
  (no overlay), no reaper.
"""

from __future__ import annotations

import configparser
import datetime
import fcntl
import json
import logging
import os
import re
import shutil
import tempfile
import time
from contextlib import ExitStack, nullcontext
from dataclasses import replace
from pathlib import Path, PurePosixPath
from typing import Any, Callable, ContextManager, overload

import docker
from docker import DockerClient
from oduflow import secret_store
from oduflow.docker_ops import image_cleanup
from oduflow.docker_ops.bounded import execute
from oduflow.docker_ops.client import (
    chown_recursive,
    container_env,
    container_log_config,
    get_client,
    get_odoo_uid_gid,
    run_for_output,
)
from oduflow.docker_ops.image_policy import inspected_image_id, resolve_image
from oduflow.docker_ops.stats import default_env_limits
from oduflow.docker_ops.system_ops import (
    _CONTAINER_CONF_MODE,
    _container_archive_stream,
    _copy_file_from_container,
    _copy_file_to_container,
    _create_pg_role,
    _db_exists,
    _drop_pg_role,
    _exec_sql,
    _own_public_schema,
    _resolve_conf,
    _resolve_instance_conf,
    check_traefik_for_mcp,
    database_uses_vector,
    drop_signaling_sequences,
    enable_vector_in_empty_database,
    ensure_prod_infra,
    ensure_team_network,
    explain_dump_failure,
    mcp_routing_problems,
    mcp_routing_refusal,
    provision_scoped_role,
    reassign_db_ownership,
    require_postgres_for_odoo,
    restore_archive_as_role,
    restrict_database_access,
    scoped_dump_role,
    superuser_dump_environment,
    template_dump_role,
    template_snapshot_lock,
)
from oduflow.domains import (
    NameIndex,
    assert_public_hostname_free,
    build_name_index,
    claim_public_hostnames,
    default_production_domain,
    validate_production_domain,
)
from oduflow.env_credentials import (
    create_credentials,
    generate_pg_username,
    load_credentials,
    new_credentials,
)
from oduflow.errors import (
    ConflictError,
    ExternalCommandError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.extra_addons import (
    DB_CONN_CONF_KEYS,
    LISTEN_INTERFACE_ALIASES,
    LISTEN_INTERFACE_CONF,
    validate_extra_repo_name,
)
from oduflow.fsutil import copy_tenant_tree
from oduflow.naming import (
    PRODUCTION_TEMPLATE_PREFIX,
    get_db_name,
    get_filestore_paths,
    get_repo_path,
    get_resource_name,
    get_team_network_name,
    get_template_db_name,
    get_workspace_path,
    is_prod_env_name,
    normalize_env_vars,
    odoo_filestore_path,
    prod_env_name,
    sanitize_repo_url,
    validate_prod_name,
)
from oduflow.resource_plan import ResourcePlan
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

_DEPLOYS_FILENAME = "deploys.json"
_DEPLOYS_CAP = 100

# Written into the kept workspace by delete_production(drop_database=False):
# the marker that these bytes belong to a *deleted* production. Only
# tombstoned leftovers are ever purged (by the reaper after
# [lifecycle] prod_purge_hours, or by `oduflow cleanup
# --purge-deleted-productions`); anything without a tombstone is presumed
# alive and never touched.
TOMBSTONE_FILENAME = "deleted.json"

# Hooks fired by update_production once the pull found something to apply,
# with the checkout rewound to the pre-deploy commits (see
# _run_pre_update_hooks). The backup subsystem registers a pre-update snapshot
# here; failures are logged and never block the deploy.
# Signature: hook(settings, team, name) -> None.
pre_update_hooks: list[Callable[[Settings, TeamSettings, str], None]] = []

# How a production serves HTTP (record["server_mode"]; a missing key reads
# as "workers"). Both run Odoo's prefork server, which always spawns the
# gevent process on 8072 next to the HTTP workers on 8069:
# - "workers" (sync): Traefik routes to the HTTP workers on 8069, except the
#   bus paths, which only the gevent process can hold open (a prefork worker
#   refuses /websocket: "Is the connection opened on the evented port?");
# - "gevent" (async): Traefik routes everything to the gevent process on
#   8072; a single HTTP worker keeps 8069 up for in-container calls.
SERVER_MODES = ("workers", "gevent")
DEFAULT_SERVER_MODE = "workers"
_SERVER_MODE_LABEL = "oduflow.server_mode"
_HTTP_PORT = "8069"
_GEVENT_PORT = "8072"
_PROD_DATA_DIR = "/var/lib/odoo/.local/share/Odoo"
_PROD_CONFIG = "/etc/odoo/odoo.conf"
# Odoo 16+ bus websocket and the <=15 longpolling endpoint. Both are routed
# regardless of version: the one a version lacks 404s on either port.
_BUS_PATH_RULE = "PathPrefix(`/websocket`) || PathPrefix(`/longpolling`)"
# Listen settings forced into every production conf, over the base conf chain
# (team odoo.prod.conf, bundled odoo-prod.conf) and the overrides: Traefik
# and the health probe target these ports whatever the conf says.
# gevent_port (16+) and longpolling_port (<=15) are both pinned; a version
# ignores the key it does not know. The listen interface is pinned by
# generate_odoo_conf for every conf, dev and production alike.
_PINNED_LISTEN_CONF = {
    "http_enable": "True",
    "http_port": _HTTP_PORT,
    "gevent_port": _GEVENT_PORT,
    "longpolling_port": _GEVENT_PORT,
}
# Base-conf keys that could move a listener away from what Traefik targets
# (legacy xmlrpc_* aliases of the pinned http_* keys); dropped.
_DROPPED_LISTEN_CONF_KEYS = (
    "xmlrpc",
    "xmlrpc_port",
)
# odoo.conf [options] keys a per-production override may not touch:
# addons_path is generated from the repo + extra addon worktrees, data_dir
# anchors the filestore bind mount, the db_* connection keys are managed
# via container env vars (a conf value would override them inside Odoo), and
# every listen key the generated conf pins or drops is what the Traefik
# routes target (see SERVER_MODES) — refused rather than silently replaced.
# Compared lowercased: Odoo lowercases option names on read.
RESERVED_ODOO_CONF_KEYS = frozenset(
    {
        "addons_path",
        "data_dir",
        *DB_CONN_CONF_KEYS,
        *LISTEN_INTERFACE_CONF,
        *LISTEN_INTERFACE_ALIASES,
        *_PINNED_LISTEN_CONF,
        *_DROPPED_LISTEN_CONF_KEYS,
    }
)
# Both Odoo processes must answer for a production to be healthy: the
# workers on 8069 and the gevent process on 8072, which carries the bus in
# "workers" mode and every page in "gevent" mode.
_HEALTH_PORTS = (_HTTP_PORT, _GEVENT_PORT)
# Odoo's config loader (odoo/tools/config.py load()) turns *only* these exact
# strings into booleans; every other value stays a non-empty string, which is
# truthy. So `list_db = 0`, `list_db = no` and even `list_db = FALSE` all
# ENABLE database management. Refused rather than stored as a footgun.
_ODOO_CONF_TRUE = ("True", "true")
_ODOO_CONF_FALSE = ("False", "false")
# odoo.conf overrides whose value is a credential. Masked on the MCP read
# surfaces (get_production_info, set_production_odoo_conf) so an agent that
# can read a production never receives its master password. The dashboard is
# the operator's own console and keeps showing the values.
SENSITIVE_ODOO_CONF_KEYS = frozenset({"admin_passwd", "smtp_password"})
MASKED_VALUE = "********"
# Odoo's compiled-in default master password is the literal "admin", and the
# generated conf does not set one — database management is closed by
# list_db = False instead. Unlocking it therefore means choosing a real
# password first, and "admin" is not one.
_MIN_ADMIN_PASSWD_LEN = 12


def validate_server_mode(value: str) -> str:
    """Normalize a requested server mode; raise ValueError when unknown."""
    mode = str(value).strip().lower()
    if mode not in SERVER_MODES:
        raise ValueError(
            f"Invalid server_mode '{value}': expected one of {', '.join(SERVER_MODES)}."
        )
    return mode


def server_mode_of(record: dict[str, Any]) -> str:
    """The record's server mode; records created before the field read as
    the default."""
    return str(record.get("server_mode") or DEFAULT_SERVER_MODE)


@overload
def resolve_server_mode(value: str | None, default: str) -> str: ...
@overload
def resolve_server_mode(value: str | None, default: None) -> str | None: ...
def resolve_server_mode(value: str | None, default: str | None) -> str | None:
    """A server mode from an API argument: blank (None/"") means *default*
    (the create default, or None = "leave unchanged" for reconfigure)."""
    if value is None or not str(value).strip():
        return default
    return validate_server_mode(value)


def reserved_odoo_conf_overrides(record: dict[str, Any]) -> list[str]:
    """Stored odoo.conf overrides that Oduflow ignores because the key is
    managed (e.g. a listen port saved before ports became reserved)."""
    return sorted(
        str(k).lower()
        for k in (record.get("odoo_conf") or {})
        if str(k).lower() in RESERVED_ODOO_CONF_KEYS
    )


def validate_workers_override(value: object) -> None:
    """Both server modes need prefork: workers=0 would switch Odoo to the
    threaded server, which never listens on the gevent port Traefik targets."""
    try:
        ok = int(str(value).strip()) >= 1
    except ValueError:
        ok = False
    if not ok:
        raise ValueError(
            f"odoo.conf 'workers' must be a positive integer for a production, "
            f"got '{value}': both server modes run Odoo's multi-process server, "
            "which serves the gevent port Traefik routes to."
        )


def parse_list_db_override(value: object) -> bool:
    """Whether a ``list_db`` value leaves Odoo's database manager reachable.

    Mirrors Odoo's own conf parsing: only the exact strings True/true/False/
    false become booleans, so anything else is a truthy string that *enables*
    database management. Raises ValueError for such a value instead of
    storing an override that reads the opposite of what it looks like.
    """
    text = str(value).strip()
    if text in _ODOO_CONF_TRUE:
        return True
    if text in _ODOO_CONF_FALSE:
        return False
    raise ValueError(
        f"odoo.conf 'list_db' must be exactly True or False, got '{value}': "
        "Odoo converts only those spellings to a boolean and reads every "
        "other value as a non-empty (truthy) string, which would enable "
        "database management."
    )


def validate_admin_passwd_override(value: object) -> None:
    """A master password that actually locks Odoo's database manager."""
    text = str(value)
    if text != text.strip() or "\n" in text or "\r" in text:
        raise ValueError(
            "odoo.conf 'admin_passwd' must be a single line without leading "
            "or trailing whitespace (Odoo strips it when reading the conf)."
        )
    if text.lower() == "admin" or len(text) < _MIN_ADMIN_PASSWD_LEN:
        raise ValueError(
            f"odoo.conf 'admin_passwd' must be at least "
            f"{_MIN_ADMIN_PASSWD_LEN} characters and not 'admin': it is the "
            "master password for creating, dropping, backing up and restoring "
            "databases."
        )


def effective_admin_passwd(
    settings: Settings, team: TeamSettings, name: str, conf: dict[str, str]
) -> str:
    """The master password the next generated conf would carry.

    The per-production override when set, otherwise whatever the base conf
    chain (team odoo.prod.conf > bundled) defines. The bundled conf sets
    none, so this is empty unless an operator put one somewhere.
    """
    if "admin_passwd" in conf:
        return str(conf["admin_passwd"])
    base = configparser.RawConfigParser()
    base.read(
        _prod_base_conf_path(
            settings, team, get_repo_path(prod_env_name(name), team.workspaces_dir)
        )
    )
    return base.get("options", "admin_passwd", fallback="")


def validate_db_manager_overrides(
    settings: Settings, team: TeamSettings, name: str, conf: dict[str, str]
) -> None:
    """Refuse an override set that opens Odoo's database manager unlocked.

    ``list_db = True`` makes /web/database/* reachable (Odoo gates every
    database management function on it), and the only thing between that page
    and the databases is the master password — which Oduflow never generates,
    so unset means Odoo's default "admin". The two settings are therefore
    validated as a pair, in whichever order they are sent.
    """
    if "list_db" in conf:
        parse_list_db_override(conf["list_db"])
    if "admin_passwd" in conf:
        validate_admin_passwd_override(conf["admin_passwd"])
    if not parse_list_db_override(conf.get("list_db", "False")):
        return
    passwd = effective_admin_passwd(settings, team, name, conf)
    if not passwd:
        raise ValueError(
            "odoo.conf 'list_db = True' exposes Odoo's database manager, so "
            "it also needs an 'admin_passwd' override (or one in the team "
            "odoo.prod.conf): without it Odoo falls back to its default "
            "master password 'admin', which would let anyone who reaches the "
            "domain create, drop, back up and restore databases."
        )
    if "admin_passwd" not in conf:
        # It came from the base conf chain, so it has not been checked above.
        validate_admin_passwd_override(passwd)


def mask_odoo_conf(conf: dict[str, str] | None) -> dict[str, str]:
    """A copy of the overrides with credential values replaced by a mask."""
    return {
        key: (MASKED_VALUE if key in SENSITIVE_ODOO_CONF_KEYS and value else value)
        for key, value in (conf or {}).items()
    }


def prod_url(settings: Settings, team: TeamSettings, record: dict[str, Any]) -> str:
    # The domain is free-form (not necessarily under team.hostname); the owning
    # team's scheme assumes it is fronted the same way as the team's other
    # hosts (documented in docs/traefik.md). There is no per-production scheme.
    return f"{settings.public_scheme_for(team)}://{record['domain']}"


def _odoo_container_name(settings: Settings, team: TeamSettings, name: str) -> str:
    return get_resource_name(prod_env_name(name), "odoo", settings.prefix, team.team_id)


def _workspace(team: TeamSettings, name: str) -> str:
    return get_workspace_path(prod_env_name(name), team.workspaces_dir)


def production_owning_workspace(team: TeamSettings, env_name: str) -> str | None:
    """Name of the production whose on-disk workspace *env_name* resolves to.

    The name-independent backstop under :func:`naming.is_prod_env_name`. That
    predicate rejects the dev names known to fold onto a production; this
    answers the question the destructive dev paths actually need answered —
    "is the directory I am about to rmtree a production's?" — from the
    filesystem rather than from the spelling, so a folding nobody anticipated
    still cannot cost a production its filestore, checkout and deploy history.

    A workspace belongs to a production whether or not a container is there:
    after ``delete_production(drop_database=False)`` only the workspace and
    its tombstone remain, and that tombstone is what keeps the retained
    database discoverable by the purge sweep.
    """
    from oduflow import production_registry

    target = get_workspace_path(env_name, team.workspaces_dir)
    try:
        resolved = os.path.realpath(target)
    except OSError:
        return None
    for name in production_registry.list_productions(team):
        try:
            if os.path.realpath(_workspace(team, name)) == resolved:
                return name
        except (OSError, ValueError):
            # An unusable registry name cannot be compared; it also cannot be
            # the production this workspace belongs to.
            continue
    # A tombstone marks the kept leftovers of a deleted production, which no
    # longer has a registry record. Trust it only when the name it records
    # maps back to this very directory: a stray file called deleted.json in a
    # dev workspace must not be able to make that environment undeletable.
    tombstone = os.path.join(target, TOMBSTONE_FILENAME)
    if os.path.isfile(tombstone):
        try:
            with open(tombstone, encoding="utf-8") as f:
                recorded = str(json.load(f).get("name") or "")
        except Exception:
            recorded = ""
        if recorded:
            try:
                if os.path.realpath(_workspace(team, recorded)) == resolved:
                    return recorded
            except (OSError, ValueError):
                pass
    return None


def prod_db_name(team: TeamSettings, name: str) -> str:
    return get_db_name(prod_env_name(name), team.team_id)


def prod_filestore_dir(team: TeamSettings, name: str) -> str:
    return os.path.join(_workspace(team, name), "filestore")


def _get_container(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    require_ownership: bool = False,
) -> Any | None:
    try:
        container = client.containers.get(_odoo_container_name(settings, team, name))
    except docker.errors.NotFound:
        return None
    if require_ownership:
        _check_production_owner(container, settings, team, name)
    label = container.labels.get(settings.team_label)
    if label is not None and label != team.team_id:
        return None
    return container


def _check_production_owner(
    container: Any, settings: Settings, team: TeamSettings, name: str
) -> None:
    expected = {
        settings.managed_label: "true",
        settings.team_label: team.team_id,
        "oduflow.prod": "true",
        "oduflow.prod_name": name,
    }
    if any((container.labels or {}).get(k) != v for k, v in expected.items()):
        raise ConflictError(
            f"Cannot verify container ownership for production '{name}'. "
            "Check the managed, team and production labels before retrying."
        )


def _installed_text(container: Any, path: str) -> str:
    with _container_archive_stream(container, path) as archive:
        member = archive.next()
        if not member or not member.isfile() or member.size > 1024 * 1024:
            raise ValueError("Invalid container file")
        data: bytes = archive.extractfile(member).read()
        return data.decode()


def _installed_data_dir(container: Any) -> str:
    """Read the installed config, including on stopped containers. The host
    copy and the registry can already describe a different configuration.
    """
    env = container_env(container)
    if env.get("ODOO_RC") != _PROD_CONFIG or "ODOO_DATA_DIR" in env:
        raise ValueError("Unexpected Odoo configuration environment")
    parser = configparser.RawConfigParser()
    parser.read_string(_installed_text(container, _PROD_CONFIG))
    options = parser["options"]
    if "data_dir" in options:
        return options["data_dir"]

    # Older generated configs relied on the Odoo user's home. Docker may
    # supply HOME at runtime only, so absence from inspect proves nothing.
    if "XDG_DATA_HOME" in env:
        raise ValueError("Unexpected XDG data directory")
    home = env.get("HOME")
    if home is None:
        # Docker resolves the image user even when HOME isn't in Config.Env.
        # Reading passwd also works for an exited or crash-looping container.
        user = container.attrs["Config"]["User"].split(":", 1)[0]
        field = 2 if user.isdecimal() else 0
        homes = [
            fields[5]
            for line in _installed_text(container, "/etc/passwd").splitlines()
            if len(fields := line.split(":")) == 7 and fields[field] == user
        ]
        if len(homes) != 1 or not homes[0].startswith("/"):
            raise ValueError("Cannot determine Odoo home")
        home = homes[0]
    return f"{home}/.local/share/Odoo"


def _production_data_binds(team: TeamSettings, name: str) -> dict[str, str]:
    """The host directories the replacement will reuse, by container path."""
    return {
        odoo_filestore_path(prod_db_name(team, name)): prod_filestore_dir(team, name),
        f"{_PROD_DATA_DIR}/sessions": os.path.join(_workspace(team, name), "sessions"),
    }


def _has_unbound_data(container: Any) -> bool:
    """Inspect the writable layer and the underlying volumes, without the
    workspace binds masking old files. retune may have staged a new config
    while Odoo still writes to a previous, possibly custom, data_dir.
    """
    for change in container.diff() or []:
        if change["Kind"] != 2 and "filestore" in PurePosixPath(change["Path"]).parts:
            return True

    # Use the installed image and read-only mounts, also for stopped Odoo.
    # Don't stream caches or attachment contents through the Docker socket.
    mounts: list[docker.types.Mount] = []
    for mount in container.attrs["Mounts"]:
        if mount["Type"] == "volume":
            if not mount.get("Name"):
                raise ValueError("Unidentified volume")
            mounts.append(
                docker.types.Mount(
                    target=f"/scan/{len(mounts)}{mount['Destination']}",
                    source=mount["Name"],
                    type="volume",
                    read_only=True,
                    no_copy=True,
                )
            )
    if not mounts:
        return False
    # Require an explicit result. Missing helper output cannot prove safety.
    probe = r"""
        found=$(find /scan ! -type d \( -name filestore -o -name sessions \
            -o -path '*/filestore/*' -o -path '*/sessions/*' \) -print -quit)
        if [ -n "$found" ]; then echo data; else echo empty; fi
    """
    output = run_for_output(
        container.client,
        container.attrs["Image"],
        [probe],
        entrypoint=["/bin/sh", "-ec"],
        mounts=mounts,
        network_disabled=True,
        read_only=True,
        user="0",
        cap_drop=["ALL"],
        cap_add=["DAC_OVERRIDE"],
        security_opt=["no-new-privileges"],
    )
    if output.strip() not in (b"empty", b"data"):
        raise ValueError("Missing storage inspection result")
    return output.strip() == b"data"


def _check_production_storage(container: Any, team: TeamSettings, name: str) -> None:
    """Never switch data roots or retire a volume with the only copy of data."""
    db = prod_db_name(team, name)

    def unsafe(reason: str) -> PrerequisiteNotMetError:
        return PrerequisiteNotMetError(
            f"Cannot verify persistent storage for production '{name}'. {reason} "
            "Back up and migrate any misplaced filestore and sessions before retrying."
        )

    # The managed command never overrides the config or data directory.
    if (container.attrs.get("Config") or {}).get("Cmd") != ["odoo", "-d", db]:
        raise unsafe("Unexpected Odoo command.")
    try:
        data_dir = _installed_data_dir(container)
    except Exception:
        # Config parser errors may include a line containing credentials.
        raise unsafe("Check /etc/odoo/odoo.conf, ODOO_RC and HOME.") from None
    if os.path.normpath(data_dir) != _PROD_DATA_DIR:
        raise unsafe(f"Expected data_dir = {_PROD_DATA_DIR}. Check odoo.conf and HOME.")

    mounts = container.attrs.get("Mounts") or []
    for target, source in _production_data_binds(team, name).items():
        # A nested volume can hide part of an otherwise correct bind.
        matches = [
            mount
            for mount in mounts
            if os.path.normpath(mount.get("Destination", "")) == target
            or os.path.normpath(mount.get("Destination", "")).startswith(target + "/")
        ]
        if len(matches) != 1:
            raise unsafe(f"Missing or overlapping mounts at {target}.")
        mount = matches[0]
        if (
            os.path.normpath(mount.get("Destination", "")) != target
            or mount.get("Type") != "bind"
            or os.path.normpath(mount.get("Source", "")) != os.path.normpath(source)
            or mount.get("RW") is not True
        ):
            raise unsafe(f"Expected a writable workspace bind at {target}.")

    try:
        misplaced = _has_unbound_data(container)
    except Exception:
        raise unsafe("Cannot inspect the old filestore and volumes.") from None
    if misplaced:
        raise unsafe("Found data outside the workspace filestore or sessions binds.")


def _container_env_refs(container: Any) -> dict[str, str]:
    """The ``secret:<name>`` references a container was created with, from its
    ``oduflow.env_vars`` label (reference form, never values)."""
    try:
        declared = json.loads((container.labels or {}).get("oduflow.env_vars", "{}"))
    except (TypeError, ValueError):
        return {}
    if not isinstance(declared, dict):
        return {}
    return secret_store.secret_env_refs(declared)


def _require_container(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> Any:
    container = _get_container(client, settings, team, name)
    if container is None:
        raise NotFoundError(
            f"Production '{name}' has no container. It may need to be "
            "recreated (delete_production + create_production) or restored."
        )
    return container


# ---------------------------------------------------------------------------
# odoo.conf (production profile)
# ---------------------------------------------------------------------------


def _prod_base_conf_path(settings: Settings, team: TeamSettings, repo_path: str) -> str:
    """Resolve the production base conf: team > bundled.

    A separate chain from the dev one on purpose: a repo's dev conf
    (workers=0) must never leak into production, so the file names are
    explicit (``odoo.prod.conf`` / bundled ``odoo-prod.conf``). The repo is
    never consulted: whoever can push to the branch must not get to tune the
    production server. Per-production settings go through the operator-only
    overrides (set_production_odoo_conf). A repo ``.oduflow/odoo.prod.conf``
    (honoured by earlier versions) is logged as ignored.
    """
    repo_conf = os.path.join(repo_path, ".oduflow", "odoo.prod.conf")
    if os.path.isfile(repo_conf):
        logger.warning(
            "Ignoring %s: production odoo.conf comes from the team "
            "odoo.prod.conf and per-production overrides only",
            repo_conf,
        )
    team_conf = _resolve_instance_conf("odoo.prod.conf", team.data_dir)
    if team_conf.exists():
        return str(team_conf)
    return str(_resolve_conf("odoo-prod.conf", settings))


def _build_prod_odoo_conf(
    settings: Settings,
    team: TeamSettings,
    name: str,
    repo_path: str,
    extra_container_paths: list[str],
    *,
    plan: ResourcePlan | None = None,
    output_path: str | None = None,
    odoo_image: str = "",
    candidate: dict[str, Any] | None = None,
) -> str:
    """Generate the merged production odoo.conf; return the host path."""
    from oduflow.extra_addons import generate_odoo_conf, resolve_main_addons_path
    from oduflow.pg_tune import detect_resources
    from oduflow.prod_tune import compute_odoo_worker_settings
    from oduflow.resource_plan import build_resource_plan

    if plan is None:
        res = detect_resources()
        plan = build_resource_plan(
            res["total_ram_mb"],
            res["cpu_count"],
            production_enabled=True,
        )
    from oduflow import production_registry

    record = candidate or production_registry.get_production(team, name)
    overrides = compute_odoo_worker_settings(
        plan.host_cpu_count,
        plan.host_ram_mb,
        workers_cap=settings.prod_workers_cap,
        plan=plan,
        server_mode=server_mode_of(record),
    )
    # Per-production user overrides (registry record) win over auto-tuning:
    # an explicit `workers = 2` must beat the computed value. Reserved keys
    # and a non-positive workers value are dropped defensively —
    # set_production_odoo_conf refuses them (and purges reserved keys stored
    # before they were reserved), but a hand-edited productions.json must
    # not break the managed conf.
    reserved = reserved_odoo_conf_overrides(record)
    if reserved:
        logger.warning(
            "Ignoring reserved odoo.conf overrides for '%s': %s",
            name,
            ", ".join(reserved),
        )
    stored = {
        str(k).lower(): str(v) for k, v in (record.get("odoo_conf") or {}).items()
    }
    for key, value in stored.items():
        if key in RESERVED_ODOO_CONF_KEYS:
            continue
        if key == "workers":
            try:
                validate_workers_override(value)
            except ValueError as exc:
                logger.warning("Ignoring odoo.conf override for '%s': %s", name, exc)
                continue
        overrides[key] = str(value)
    # Fail closed on the database manager: set_production_odoo_conf refuses
    # these combinations, but a hand-edited productions.json must not end up
    # serving /web/database/* behind Odoo's default master password. Dropping
    # the override restores the managed list_db = False.
    if "list_db" in overrides:
        try:
            validate_db_manager_overrides(settings, team, name, stored)
        except ValueError as exc:
            logger.warning("Database management stays disabled for '%s': %s", name, exc)
            overrides["list_db"] = "False"
    from oduflow.production_mcp import (
        MOUNT,
        extra_worktree_paths,
        mounts_managed_module,
    )

    extra_container_paths = list(extra_container_paths)
    # Mounted only while the client repositories do not ship odumcp: the
    # same rule as _container_spec, so conf and mounts always agree.
    if mounts_managed_module(team, name, extra_worktree_paths(team, name, record)):
        extra_container_paths.append(MOUNT)
    generated = output_path or os.path.join(_workspace(team, name), "odoo.conf")
    generate_odoo_conf(
        _prod_base_conf_path(settings, team, repo_path),
        generated,
        extra_container_paths,
        resolve_main_addons_path(repo_path),
        overrides=overrides,
        pinned={**_PINNED_LISTEN_CONF, "data_dir": _PROD_DATA_DIR},
        remove_keys=_DROPPED_LISTEN_CONF_KEYS,
        odoo_image=odoo_image,
        # A production conf may carry admin_passwd (the only secret that can
        # reach it — db_* credentials travel as container env vars), so the
        # host copy is owner-only. The copy inside the container is widened
        # to _CONTAINER_CONF_MODE: Odoo reads it as a non-root user.
        mode=0o600,
    )
    return generated


def preflight_prod_odoo_conf(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> Any | None:
    """Verify every target before changing registry intent or staging files."""
    container = _get_container(client, settings, team, name, require_ownership=True)
    if container is not None:
        _check_production_storage(container, team, name)
    return container


def stage_prod_odoo_conf(container: Any, generated_path: str) -> str:
    """Copy the config into the same container verified during preflight."""
    _copy_file_to_container(
        container, generated_path, "/etc/odoo", mode=_CONTAINER_CONF_MODE
    )
    return str(container.name)


def reapply_prod_odoo_conf(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> bool:
    """Rebuild and re-copy /etc/odoo/odoo.conf into a production container.

    The production counterpart of env_ops._reapply_odoo_conf (which
    delegates here based on the ``oduflow.prod`` label). Always returns
    True: the bundled odoo-prod.conf guarantees a base conf exists.
    """
    # Overwriting an unsafe legacy config would hide the original data root
    # from the next reconfigure, even before the container restarts.
    _check_production_owner(container, settings, team, name)
    _check_production_storage(container, team, name)
    return _apply_checked_conf(settings, team, name, container)


def _apply_checked_conf(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> bool:
    from oduflow.extra_addons import resolve_extra_addons_path

    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    extra_addons_json = (container.labels or {}).get("oduflow.extra_addons", "")
    extra_paths: list[str] = []
    if extra_addons_json:
        extra_dir = os.path.join(_workspace(team, name), "extra")
        try:
            extra_paths = [
                resolve_extra_addons_path(os.path.join(extra_dir, rn), rn)
                for rn in json.loads(extra_addons_json)
            ]
        except (json.JSONDecodeError, TypeError):
            extra_paths = []
    generated = _build_prod_odoo_conf(
        settings,
        team,
        name,
        repo_path,
        extra_paths,
        odoo_image=(container.labels or {}).get(settings.image_label, ""),
    )
    _copy_file_to_container(
        container, generated, "/etc/odoo", mode=_CONTAINER_CONF_MODE
    )
    return True


# ---------------------------------------------------------------------------
# Deploy history
# ---------------------------------------------------------------------------


def _deploys_path(team: TeamSettings, name: str) -> str:
    return os.path.join(_workspace(team, name), _DEPLOYS_FILENAME)


def append_deploy(team: TeamSettings, name: str, record: dict[str, Any]) -> None:
    """Append a deploy record (newest last, capped at _DEPLOYS_CAP)."""
    path = _deploys_path(team, name)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        deploys = read_deploys(team, name, limit=0)
        deploys.append(record)
        deploys = deploys[-_DEPLOYS_CAP:]
        tmp_fd, tmp_path = tempfile.mkstemp(
            prefix="deploys.", suffix=".tmp", dir=os.path.dirname(path)
        )
        with os.fdopen(tmp_fd, "w") as f:
            json.dump(deploys, f, indent=2)
        os.replace(tmp_path, path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def read_deploys(
    team: TeamSettings, name: str, limit: int = 20
) -> list[dict[str, Any]]:
    """Deploy history, newest last; ``limit=0`` returns everything."""
    path = _deploys_path(team, name)
    if not os.path.isfile(path):
        return []
    try:
        with open(path) as f:
            deploys = json.load(f)
    except (json.JSONDecodeError, OSError):
        return []
    if not isinstance(deploys, list):
        return []
    return deploys[-limit:] if limit else deploys


# Diagnostics stored on a failed deploy record. Whoever started the deploy may
# never read its response (an MCP client gives up long before a big -u ends; a
# webhook has no caller), so the record itself must explain the failure. Kept
# bounded: deploys.json holds _DEPLOYS_CAP records.
_OUTPUT_TAIL_LINES = 200
_OUTPUT_TAIL_CHARS = 16 * 1024
_EXCERPT_LINES = 80
_EXCERPT_CHARS = 8 * 1024
_CAUSE_CHARS = 300
# The header of one Odoo log record ("2026-10-18 13:57:01,123 42 CRITICAL db
# odoo.service.server: ..."); traceback lines under it have none.
_ODOO_LOG_RECORD_RE = re.compile(
    r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2},\d{3} \d+ (?P<level>[A-Z]+) "
)
# pip ("ERROR: ...") and apt ("E: ...") state their failure on such a line.
_TOOL_ERROR_RE = re.compile(r"^(ERROR|E):\s")


def _output_tail(output: str) -> str:
    """The last lines of *output*, bounded for a deploy record."""
    tail = "\n".join(output.splitlines()[-_OUTPUT_TAIL_LINES:])
    if len(tail) > _OUTPUT_TAIL_CHARS:
        tail = tail[-_OUTPUT_TAIL_CHARS:]
        # Drop the line the cut went through.
        _, newline, rest = tail.partition("\n")
        if newline:
            tail = rest
    return tail


def _failure_excerpt(output: str) -> str:
    """The log record that explains a failed Odoo run, with its traceback.

    A failed ``-i``/``-u`` ends with Odoo's CRITICAL "Failed to initialize
    database" record (``preload_registries`` returns -1: exit code 255) and
    the traceback under it, so the last CRITICAL record wins, then the last
    ERROR one — but a bare CRITICAL summary (some Odoo versions log it
    without ``exc_info``) yields to an earlier ERROR record that carries the
    traceback, the actual cause. Output without Odoo log records (a crash
    before logging is set up) falls back to its last Python traceback; empty
    when there is neither.
    """
    lines = output.splitlines()
    records = [
        (i, match.group("level"))
        for i, line in enumerate(lines)
        if (match := _ODOO_LOG_RECORD_RE.match(line))
    ]

    def _last_record(level: str) -> int | None:
        return next((i for i, lv in reversed(records) if lv == level), None)

    def _record_block(start: int) -> list[str]:
        end = next((i for i, _ in records if i > start), len(lines))
        return lines[start:end]

    def _has_traceback(candidate: list[str]) -> bool:
        return any(
            line.startswith("Traceback (most recent call last):") for line in candidate
        )

    block: list[str] | None = None
    start = _last_record("CRITICAL")
    if start is not None:
        block = _record_block(start)
    error_start = _last_record("ERROR")
    if error_start is not None and (block is None or not _has_traceback(block)):
        error_block = _record_block(error_start)
        if block is None or _has_traceback(error_block):
            block = error_block
    if block is None:
        start = next(
            (
                i
                for i in range(len(lines) - 1, -1, -1)
                if lines[i].startswith("Traceback (most recent call last):")
            ),
            None,
        )
        if start is None:
            return ""
        block = _record_block(start)
    if len(block) > _EXCERPT_LINES:
        # The record's own line, then the end of the traceback: the exception.
        block = [block[0], "..."] + block[-(_EXCERPT_LINES - 2) :]
    excerpt = "\n".join(block).rstrip()
    if len(excerpt) > _EXCERPT_CHARS:
        head = block[0][:512]
        excerpt = f"{head}\n...\n{excerpt[-(_EXCERPT_CHARS - len(head) - 5) :]}"
    return excerpt


def _failure_cause(step: str, excerpt: str, output: str) -> str:
    """One line naming the failure, for the deploy's error message: the
    exception closing the excerpt's traceback, else the last pip/apt error
    line; an Oduflow exception is its own first line."""
    lines = [line.strip() for line in excerpt.splitlines() if line.strip()]
    if not lines:
        lines = [
            line.strip()
            for line in output.splitlines()
            if _TOOL_ERROR_RE.match(line.strip())
        ]
    if not lines and step == "exception":
        lines = [line.strip() for line in output.splitlines()[:1] if line.strip()]
    return lines[-1][:_CAUSE_CHARS] if lines else ""


def _container_log_tail(settings: Settings, team: TeamSettings, name: str) -> str:
    """The production container's recent log: the evidence for a deploy whose
    module commands succeeded but whose server never answered the health
    check."""
    try:
        return production_logs(settings, team, name, n_lines=_OUTPUT_TAIL_LINES)
    except Exception as exc:  # noqa: BLE001 - diagnostics only
        return f"(container logs unavailable: {exc})"


def _failure_diagnostics(step: str, output: str) -> tuple[dict[str, str], str]:
    """Deploy-record fields describing a failed *step*, plus its one-line
    cause (empty when the output names none)."""
    excerpt = _failure_excerpt(output)
    tail = _output_tail(output)
    fields = {"failed_step": step}
    if excerpt:
        fields["failure_excerpt"] = excerpt
    if tail:
        fields["output_tail"] = tail
    return fields, _failure_cause(step, excerpt, output)


def strip_deploy_output(deploys: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Deploy records without ``output_tail`` (up to 16 KB each), for the
    summaries an agent reads unless it asks for the output."""
    return [{k: v for k, v in d.items() if k != "output_tail"} for d in deploys]


# ---------------------------------------------------------------------------
# Health probe
# ---------------------------------------------------------------------------


def _probe_odoo_health(container: Any) -> bool:
    """One-shot /web/health probe from inside the container.

    In-container on purpose: the external URL depends on DNS for the custom
    domain being set up, which must not fail a deploy verification (or
    trigger a rollback) on a production whose DNS is still propagating.
    Every port in _HEALTH_PORTS must answer 200, whatever the server mode:
    a dead gevent process breaks the bus even when the workers serve pages.
    """
    code, _ = execute(
        container,
        [
            "python3",
            "-c",
            "import urllib.request,sys;"
            f"ports={list(_HEALTH_PORTS)!r};"
            "ok=all(urllib.request.urlopen("
            "f'http://localhost:{p}/web/health',timeout=5).status==200"
            " for p in ports);"
            "sys.exit(0 if ok else 1)",
        ],
        seconds=15,
        limit=64 * 1024,
    )
    return bool(code == 0)


# Restarts by Docker's restart policy, during one health wait, that count as a
# crash loop. More than one: a single restart can be a transient failure.
_CRASH_LOOP_RESTARTS = 2


def _restart_count(container: Any) -> int:
    """Docker's restart-policy counter for *container* (0 when unknown)."""
    try:
        return int((container.attrs or {}).get("RestartCount") or 0)
    except (AttributeError, TypeError, ValueError):
        return 0


def wait_production_healthy(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    timeout: int | None = None,
) -> bool:
    """Poll the production's Odoo until healthy or timeout.

    The timeout defaults to ``[production] health_timeout``. Gives up early
    on a crash loop: once Docker has restarted the container
    :data:`_CRASH_LOOP_RESTARTS` times during the wait, its main process keeps
    dying (an env var that hides the Python packages, a broken import) and
    waiting out the timeout only holds the production's lock longer.
    """
    if timeout is None:
        timeout = settings.prod_health_timeout
    deadline = time.monotonic() + timeout
    baseline: int | None = None
    while time.monotonic() < deadline:
        container = _get_container(client, settings, team, name)
        if container is not None:
            try:
                container.reload()
                restarts = _restart_count(container)
                # A manual start/restart resets the counter: re-baseline.
                if baseline is None or restarts < baseline:
                    baseline = restarts
                # Probe before the crash-loop verdict: a container that
                # restarted transiently but answers NOW is healthy.
                if container.status == "running" and _probe_odoo_health(container):
                    return True
                if restarts - baseline >= _CRASH_LOOP_RESTARTS:
                    logger.error(
                        "Production '%s' is crash-looping (%d restarts while "
                        "waiting for health); giving up early",
                        name,
                        restarts - baseline,
                    )
                    return False
            except docker.errors.APIError:
                pass
        time.sleep(3)
    return False


# ---------------------------------------------------------------------------
# Create / delete
# ---------------------------------------------------------------------------


def prod_host_rule(record: dict[str, Any]) -> str:
    """The production router's Traefik rule: one router matches the primary
    domain and every extra domain; with TLS the letsencrypt resolver issues
    certificates covering all of them. Shared with the Stack drift check so
    intent and container always compare the same expression."""
    names = [record.get("domain", ""), *(record.get("extra_domains") or [])]
    return " || ".join(f"Host(`{d}`)" for d in names if d)


def _traefik_router(team: TeamSettings, name: str) -> str:
    return f"oduflow-{team.team_id}-{prod_env_name(name)}"


def prod_routing_labels(
    settings: Settings, team: TeamSettings, name: str, record: dict[str, Any]
) -> dict[str, str]:
    """The complete set of ``traefik.*`` labels for a production container.

    One router per target port, each with its own service (Traefik requires
    an explicit router→service binding once a container defines several).
    In "workers" mode a second router sends the bus paths to the gevent
    port; its rule is longer than the catch-all's, so Traefik's default
    rule-length priority picks it for those paths. Shared with the drift
    checks: a container whose traefik labels differ from this set is
    recreated by reconfigure_production / Stack apply.
    """
    router = _traefik_router(team, name)
    host_rule = prod_host_rule(record)
    if server_mode_of(record) == "gevent":
        routes = [(router, host_rule, _GEVENT_PORT)]
    else:
        # "_bus" cannot collide with another production's router: production
        # names are [a-z0-9-] only.
        routes = [
            (router, host_rule, _HTTP_PORT),
            (f"{router}_bus", f"({host_rule}) && ({_BUS_PATH_RULE})", _GEVENT_PORT),
        ]
    labels = {
        "traefik.enable": "true",
        "traefik.docker.network": get_team_network_name(team.team_id, settings.prefix),
    }
    for route, rule, port in routes:
        prefix = f"traefik.http.routers.{route}"
        labels[f"{prefix}.rule"] = rule
        labels[f"{prefix}.service"] = route
        labels[f"traefik.http.services.{route}.loadbalancer.server.port"] = port
        if settings.routing_tls:
            labels[f"{prefix}.entrypoints"] = "websecure"
            labels[f"{prefix}.tls"] = "true"
            if settings.uses_acme:
                labels[f"{prefix}.tls.certresolver"] = "letsencrypt"
        else:
            labels[f"{prefix}.entrypoints"] = "web"
    return labels


def routing_drift(
    settings: Settings,
    team: TeamSettings,
    name: str,
    record: dict[str, Any],
    labels: dict[str, str],
) -> bool:
    """True when a container's traefik labels or server-mode label differ
    from what the record dictates (e.g. a container created before the bus
    route existed). Docker labels are immutable, so only a recreate fixes it."""
    actual = {k: v for k, v in labels.items() if k.startswith("traefik.")}
    return actual != prod_routing_labels(settings, team, name, record) or labels.get(
        _SERVER_MODE_LABEL
    ) != server_mode_of(record)


def _assert_domain_free(
    settings: Settings,
    domain: str,
    *,
    own_team: str,
    own_name: str,
    index: NameIndex | None = None,
) -> None:
    """A domain maps to one global Traefik Host() rule — enforce uniqueness
    across the whole namespace (all teams' productions incl. extra domains,
    team hostnames and zones, static routes, live environment and service
    containers), not just the caller's. Pass ``index`` to reuse one namespace
    snapshot across a batch of related claims."""
    assert_public_hostname_free(
        settings,
        domain,
        own_team=own_team,
        exclude_production=own_name,
        index=index,
        purpose="a production domain",
    )


def _normalize_extra_domains(
    settings: Settings,
    team: TeamSettings,
    name: str,
    primary_domain: str,
    extra_domains: list[str] | None,
) -> list[str]:
    """Validate extra production domains: syntactically valid, deduplicated,
    distinct from the primary domain, outside other teams' zones and globally
    unused. Order is preserved.

    One namespace snapshot is shared by every domain in the list: built per
    call, this re-read each team's productions.json (and re-listed containers)
    once per extra domain.
    """
    result: list[str] = []
    index = build_name_index(settings) if extra_domains else None
    for raw in extra_domains or []:
        extra = validate_production_domain(
            settings, team, name, str(raw), is_primary=False
        )
        if extra == primary_domain or extra in result:
            continue
        assert_public_hostname_free(
            settings,
            extra,
            own_team=team.team_id,
            exclude_production=name,
            index=index,
            purpose=f"an extra domain of production '{name}'",
        )
        result.append(extra)
    return result


def production_db_credentials(
    settings: Settings, team: TeamSettings, name: str
) -> dict[str, str]:
    """The scoped PostgreSQL role a production's data is restored as.

    Database content is never restored by the cluster superuser (see
    system_ops.restore_archive_as_role), so a production whose credentials
    file is gone is refused instead of falling back to it. Recreating its
    container is what gives it a role again (see _credentials_for_recreate).
    """
    creds = load_credentials(
        prod_env_name(name),
        team.workspaces_dir,
        settings.db_user,
    )
    if creds["pg_user"] == settings.db_user:
        raise PrerequisiteNotMetError(
            f"Production '{name}' has no scoped database credentials "
            f"(env_credentials.json is missing from {_workspace(team, name)}). "
            "Its data is restored by the production's own PostgreSQL role, "
            "never by the cluster superuser. Run reconfigure_production (no "
            "settings need to change) to give the production its role back, "
            "or restore the credentials file, then retry."
        )
    return creds


def _credentials_for_recreate(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> tuple[dict[str, str], bool]:
    """The role a recreated container connects as, and whether to provision it.

    A production is created with a role of its own, on record in its
    workspace. Without the record a recreated container would have had to
    connect as the cluster superuser, whose password does not go into an Odoo
    container; the role is provisioned again instead
    (system_ops.provision_scoped_role), which this reports as the second
    value. So it does for a container an older version recreated as the
    superuser: what Odoo created since belongs to the superuser.

    While the record is gone, the container usually still runs as the role.
    Its name and password are then kept: a new password would lock that
    container out the moment it is set, and it is the container a failed
    provisioning falls back to. Only the derived role name is accepted from
    it. Otherwise the role gets a new password.
    """
    env_name = prod_env_name(name)
    creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
    held = container_env(container) if container is not None else {}
    if creds["pg_user"] != settings.db_user:
        return creds, held.get("USER") == settings.db_user
    role = generate_pg_username(env_name, team.team_id)
    if held.get("USER") == role and held.get("PASSWORD"):
        return {"pg_user": role, "pg_password": held["PASSWORD"]}, True
    return new_credentials(env_name, team.team_id), True


def _copy_db_into_prod_cluster(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    source_db: str,
    target_db: str,
    label: str,
    creds: dict[str, str],
    *,
    source_role: str,
) -> None:
    """Copy a dev-cluster database into the production cluster.

    ``CREATE DATABASE ... TEMPLATE`` cannot cross clusters, so this dumps the
    source from the dev instance and restores it into the production one
    (pg_dump -Fc | pg_restore --no-owner). The production image's pg_restore
    is same-or-newer than the dev dump's format, so defaults are compatible.

    The source is a tenant's database, and restoring it runs what it defines
    (a function in a CHECK constraint is called for every copied row). So the
    restore is done by the production's own scoped role — ``creds``, which
    must already own *target_db* — from a throwaway client container, never by
    the production cluster's superuser.

    The dump is taken by *source_role*, the source database's own role: the
    environment's, or the template owner. Only a template an older version
    loaded as the superuser is still dumped by the superuser (see
    system_ops.template_dump_role), with the server told not to expand what
    is not a plain relation.
    """
    dev = client.containers.get(settings.shared_db_container)
    dump_in_container = f"/tmp/{target_db}.seed.pgdump"

    environment = (
        superuser_dump_environment(client, settings, source_db)
        if source_role == settings.db_user
        else {}
    )
    # Under the data directory: the restore client mounts the dump, and the
    # Docker daemon resolves that path, not this process.
    tmp_root = os.path.join(team.data_dir, "tmp")
    os.makedirs(tmp_root, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=tmp_root) as tmpdir:
        host_dump = os.path.join(tmpdir, "seed.pgdump")
        try:
            exit_code, output = execute(
                dev,
                [
                    "pg_dump",
                    "-U",
                    source_role,
                    "-Fc",
                    "-f",
                    dump_in_container,
                    source_db,
                ],
                environment=environment,
                seconds=6 * 3600,
            )
            if exit_code != 0:
                text = output.decode("utf-8", errors="replace") if output else ""
                raise ExternalCommandError(
                    f"pg_dump ({label})",
                    exit_code,
                    explain_dump_failure(text, tail=2000),
                )
            _copy_file_from_container(dev, dump_in_container, host_dump)
        finally:
            # Even a timeout or output-limit failure may leave a partial dump.
            execute(dev, ["rm", "-f", dump_in_container], seconds=30)
        restore_archive_as_role(
            client,
            settings,
            team,
            host_dump,
            database=target_db,
            role=creds["pg_user"],
            password=creds["pg_password"],
            container_name=settings.prod_db_container,
            label=f"pg_restore ({label})",
        )


def _seed_db_from_template(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    target_db: str,
    creds: dict[str, str],
) -> None:
    """Copy a (dev-cluster) template database into the production cluster."""
    tpl_db = get_template_db_name(template_name, team.team_id)
    if not _db_exists(client, settings, tpl_db):
        raise NotFoundError(
            f"Template database '{tpl_db}' not found. Import or create the "
            f"template '{template_name}' first."
        )
    _copy_db_into_prod_cluster(
        client,
        settings,
        team,
        tpl_db,
        target_db,
        "template seed",
        creds,
        source_role=template_dump_role(client, settings, team, tpl_db),
    )


def _seed_db_from_environment(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    source_env: str,
    target_db: str,
    creds: dict[str, str],
) -> None:
    """Copy a dev environment's database into the production cluster."""
    src_db = get_db_name(source_env, team.team_id)
    if not _db_exists(client, settings, src_db):
        raise NotFoundError(
            f"Environment database '{src_db}' not found for environment '{source_env}'."
        )
    _copy_db_into_prod_cluster(
        client,
        settings,
        team,
        src_db,
        target_db,
        "environment seed",
        creds,
        source_role=scoped_dump_role(client, settings, team, source_env),
    )


def _production_env_vars(raw: object) -> dict[str, str]:
    """Validate user variables without allowing replacement of managed DB access."""
    env_vars = normalize_env_vars(raw)
    reserved = {"HOST", "PORT", "USER", "PASSWORD"} & env_vars.keys()
    if reserved:
        raise ValueError(
            "Managed production environment variables: " + ", ".join(sorted(reserved))
        )
    return env_vars


# Variables the production container's layout depends on: Odoo's data_dir (the
# bind-mounted filestore and sessions) is under HOME, and the requirements
# Oduflow installs live in the odoo user's pip --user site. Every process in
# the container inherits them — the server, the deploy's `odoo -u`, pip — so
# an override hides the installed packages or moves data out of the mounts.
_LAYOUT_ENV_VARS = (
    "ODOO_RC",
    "ODOO_DATA_DIR",
    "HOME",
    "PYTHONHOME",
    "PYTHONNOUSERSITE",
    "PYTHONUSERBASE",
)


def _check_new_production_env_vars(env_vars: dict[str, str]) -> None:
    """Refuse variables that break the container's Python/data layout.

    Validate the full candidate, including values inherited from the registry.
    """
    layout = [key for key in _LAYOUT_ENV_VARS if key in env_vars]
    if layout:
        raise ValueError(
            "Cannot set " + ", ".join(layout) + " on a production: Odoo keeps "
            "its filestore and sessions under HOME and the repositories' pip "
            "requirements are installed into the odoo user's pip --user site; "
            "overriding them hides the installed packages or moves data out "
            "of the mounted volumes."
        )
    site_dirs = [
        entry
        for entry in env_vars.get("PYTHONPATH", "").split(":")
        if PurePosixPath(entry).name in ("site-packages", "dist-packages")
    ]
    if site_dirs:
        raise ValueError(
            "PYTHONPATH must not list a site-packages directory. "
            "Python searches PYTHONPATH before the standard library, so a "
            "backport installed there (such as dataclasses) shadows the "
            "stdlib module and Odoo fails to start. The pip --user site is "
            "already on sys.path."
        )


def _resolve_candidate_env(
    team: TeamSettings, env_vars: dict[str, str]
) -> dict[str, str]:
    # Validate stored settings as well as secret-backed PYTHONPATH. Never
    # include resolved values in validation errors.
    _check_new_production_env_vars(env_vars)
    resolved = secret_store.resolve_env_secrets(team, env_vars) or {}
    if resolved != env_vars:
        _check_new_production_env_vars(resolved)
    return resolved


def _check_image_data_env(image: Any) -> None:
    # Docker merges image defaults with our environment. An image-level
    # ODOO_DATA_DIR takes precedence even over a pinned configuration.
    env = container_env(image)
    if "ODOO_DATA_DIR" in env or env.get("ODOO_RC", _PROD_CONFIG) != _PROD_CONFIG:
        raise PrerequisiteNotMetError(
            "Production image overrides ODOO_DATA_DIR or ODOO_RC. "
            "Use an image that reads the managed /etc/odoo/odoo.conf."
        )


def _source_env_info(
    client: DockerClient, settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, Any]:
    """Resolve the source dev environment of a promotion from its container
    labels: repo/branch/image/git_user/extra_addons defaults plus the template
    provenance (to warn when the data was sanitized on its way from prod)."""
    if is_prod_env_name(env_name):
        raise ValueError(
            f"'{env_name}' is in the production namespace, not a dev environment."
        )
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        container = client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' not found (no container '{container_name}')."
        )
    from oduflow.docker_ops.env_ops import _assert_team_owns, _normalize_extra_addons
    from oduflow.git_ops import rev_parse

    _assert_team_owns(container, settings, team, env_name)
    labels = container.labels or {}
    try:
        extra_addons = _normalize_extra_addons(
            json.loads(labels.get("oduflow.extra_addons", "{}"))
        )
    except (json.JSONDecodeError, TypeError):
        extra_addons = {}
    # The env's actual checked-out commit: promotion copies the env's DATA, so
    # the caller can warn when the cloned remote tip diverges from it.
    head_commit = ""
    try:
        head_commit = rev_parse(get_repo_path(env_name, team.workspaces_dir))
    except Exception:
        pass
    try:
        env_vars = json.loads(labels.get("oduflow.env_vars", "{}"))
        if not isinstance(env_vars, dict):
            raise ValueError
    except (ValueError, TypeError):
        raise PrerequisiteNotMetError(
            "Source environment variables metadata is invalid."
        ) from None
    return {
        "env_vars": _production_env_vars(env_vars),
        "container": container,
        "repo_url": sanitize_repo_url(labels.get(settings.repo_label, "")),
        "branch": labels.get("oduflow.git_branch", env_name),
        "odoo_image": labels.get(settings.image_label, ""),
        "git_user": labels.get("oduflow.git_user", ""),
        "extra_addons": extra_addons,
        "template": labels.get("oduflow.template", ""),
        "head_commit": head_commit,
    }


def _copy_env_data_into_production(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    source_env: dict[str, Any],
    source: str,
    name: str,
    env_db: str,
    creds: dict[str, str],
    filestore_dest: str | None = None,
) -> list[str]:
    """Copy the source environment's database and filestore into a
    production, with the environment's Odoo stopped over both copies for a
    consistent pair. The environment itself is left as it was (not reset).
    ``creds`` is the production's scoped role, which owns ``env_db`` and
    restores the copy into it. ``filestore_dest`` overrides the filestore
    target — a restore stages into a scratch sibling directory instead of the
    live filestore.
    Returns user-facing notes (e.g. when the env could not be restarted)."""
    container = source_env["container"]
    # The cached SDK object may be minutes old (fetched before infra checks
    # and the full clone); refresh so the stop/restart decision is current.
    try:
        container.reload()
    except Exception:
        pass
    was_running = getattr(container, "status", "") == "running"
    if was_running:
        container.stop(timeout=60)
    notes: list[str] = []
    try:
        _seed_db_from_environment(client, settings, team, source, env_db, creds)
        src_filestore = get_filestore_paths(source, team.workspaces_dir)["merged"]
        if not os.path.isdir(src_filestore):
            # A dead overlay mount (or missing dir) would silently promote a
            # DB without its attachments; refuse the inconsistent pair.
            raise PrerequisiteNotMetError(
                f"Source environment filestore is not accessible at "
                f"{src_filestore}; restart the environment and retry."
            )
        filestore_path = filestore_dest or prod_filestore_dir(team, name)
        os.makedirs(filestore_path, mode=0o777, exist_ok=True)
        copy_tenant_tree(src_filestore, filestore_path, dirs_exist_ok=True)
    finally:
        if was_running:
            try:
                container.start()
            except Exception as exc:
                logger.warning(
                    "Could not restart source environment '%s': %s", source, exc
                )
                notes.append(
                    f"Source environment '{source}' could not be restarted "
                    f"after the copy ({exc}); start it manually."
                )
    return notes


def _cleanup_partial_production(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    db_created: bool,
) -> None:
    """Teardown of a half-created production (rollback path), its registry
    record included. create_production refused any leftovers of the name, so
    everything here belongs to this attempt.

    The database is dropped only if this attempt issued CREATE DATABASE. If
    that drop fails, the database would be orphaned once the record goes:
    nothing could ever reclaim it. The workspace, which holds the PG
    credentials, is then kept and tombstoned instead, so the purge sweep
    drops the database, role and workspace later.
    """
    from oduflow import production_registry

    try:
        container = _get_container(client, settings, team, name)
        if container is not None:
            container.remove(force=True, v=True)
    except Exception:
        pass
    db_left = False
    if db_created:
        db_dropped, warnings = _destroy_leftovers(
            client, settings, team, name, require_db_drop=True
        )
        db_left = not db_dropped
        for warning in warnings:
            logger.warning("Rollback of production '%s': %s", name, warning)
    else:
        # No database means no PG role either: it is created after it.
        _remove_workspace(team, name)
    production_registry.delete_production(team, name)
    if db_left:
        # Only once the record is gone: the purge sweep clears a tombstone it
        # finds on a registered production as stale.
        try:
            _write_tombstone(team, name, prod_db_name(team, name))
            logger.warning(
                "Tombstoned failed create of production '%s'; "
                "`oduflow cleanup --purge-deleted-productions` reclaims it",
                name,
            )
        except Exception as exc:
            logger.warning(
                "Could not tombstone failed create of production '%s': %s",
                name,
                exc,
            )


def _refuse_leftovers(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> None:
    """Refuse a name whose database or workspace is still around with no
    registered production, naming the remedy that applies: delete_production
    cannot help, since it needs a registry record.

    A kept workspace is refused too. Creating over it would collide with its
    repo and worktrees, and would mix the old filestore and deploy history
    into the new production; so a deleted production's leftovers are purged
    before its name is reused.
    """
    from oduflow import production_registry

    env_db = prod_db_name(team, name)
    workspace = _workspace(team, name)
    db_exists = _db_exists(
        client, settings, env_db, container_name=settings.prod_db_container
    )
    workspace_exists = os.path.isdir(workspace)
    if not db_exists and not workspace_exists:
        return
    # A concurrent create may have registered the name since the early
    # check: its resources are not leftovers.
    production_registry.ensure_name_free(team, name)
    kept = []
    if db_exists:
        kept.append(f"database '{env_db}'")
    if workspace_exists:
        kept.append(f"workspace '{workspace}'")
    leftovers = " and ".join(kept)
    if os.path.isfile(_tombstone_path(team, name)):
        raise ConflictError(
            f"Leftovers of production '{name}' are still kept: {leftovers}. "
            "It was deleted without drop_database, or its failed create could "
            "not drop the database. Copy anything you still need out of the "
            f"workspace, run `oduflow cleanup --team {team.team_id} "
            "--purge-deleted-productions` to review the leftovers, then add "
            "--force to purge them permanently (it also removes the orphaned "
            "dev resources it lists), and retry."
        )
    message = (
        f"No production '{name}' is registered, and nothing marks these "
        f"leftovers as deleted: {leftovers}. A production deleted before "
        "deletions were tombstoned, or a failed create, can leave them behind. "
        "Check that they hold nothing you need, remove them, and retry."
    )
    if db_exists:
        message += (
            f" Drop the database with: docker exec {settings.prod_db_container} "
            f"psql -U {settings.db_user} -d postgres -c "
            f"'DROP DATABASE \"{env_db}\" WITH (FORCE);'"
        )
    raise ConflictError(message)


def _container_spec(
    settings: Settings,
    team: TeamSettings,
    name: str,
    record: dict[str, Any],
    env_creds: dict[str, str],
    extra_mount_paths: list[tuple[str, str]],
) -> tuple[dict[str, str], dict[str, dict[str, str]], dict[str, str]]:
    """Env vars, volume binds and labels for a production Odoo container.

    Derived entirely from the authoritative registry record, so that
    create_production and reconfigure_production produce identical
    containers for the same record. The referenced host paths (repo,
    worktrees, filestore, sessions) must already exist.
    """
    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    if env_creds["pg_user"] == settings.db_user:
        # Every caller hands over the production's own role; this is the last
        # point before a container would exist with the superuser's login.
        raise PrerequisiteNotMetError(
            f"Production '{name}' has no PostgreSQL role of its own; its "
            "container is not created with the cluster superuser's credentials."
        )
    odoo_env = {
        "ODOO_RC": _PROD_CONFIG,
        "HOST": settings.prod_db_container,
        "USER": env_creds["pg_user"],
        "PASSWORD": env_creds["pg_password"],
    }
    user_env = _production_env_vars(record.get("env_vars"))
    odoo_env.update(_resolve_candidate_env(team, user_env))
    odoo_volumes: dict[str, dict[str, str]] = {
        repo_path: {"bind": "/mnt/extra-addons", "mode": "rw"}
    }
    # A production's main repository is mounted read-write too, and the host
    # runs git in it on every deploy; see add_repo_git_mount.
    from oduflow.docker_ops.env_ops import add_repo_git_mount

    add_repo_git_mount(odoo_volumes, repo_path, "/mnt/extra-addons")
    from oduflow.production_mcp import MOUNT, managed_module, mounts_managed_module

    # The managed odumcp copy is mounted only while the client repositories
    # (main repo and extra worktrees) do not ship the module: any recreate
    # drops the mount once they do, before the checkout itself is retired.
    if mounts_managed_module(team, name, [host for host, _ in extra_mount_paths]):
        odoo_volumes[str(managed_module(team, name))] = {
            "bind": MOUNT + "/odumcp",
            "mode": "ro",
        }
    for host_path, container_path in extra_mount_paths:
        odoo_volumes[host_path] = {"bind": container_path, "mode": "ro"}
    for target, source in _production_data_binds(team, name).items():
        odoo_volumes[source] = {"bind": target, "mode": "rw"}

    # Deliberately NO branch label (keeps dev listings/reaper blind) and
    # NO scoped-MCP token (productions are not agent playgrounds).
    labels = {
        settings.managed_label: "true",
        settings.team_label: team.team_id,
        settings.repo_label: record["repo_url"],
        settings.image_label: record["odoo_image"],
        "oduflow.prod": "true",
        "oduflow.prod_name": name,
        "oduflow.domain": record["domain"],
        "oduflow.git_branch": record["branch"],
        "oduflow.created_at": record["created_at"],
        _SERVER_MODE_LABEL: server_mode_of(record),
    }
    labels.update(prod_routing_labels(settings, team, name, record))
    if user_env:
        labels["oduflow.env_vars"] = json.dumps(user_env, sort_keys=True)
    if record.get("extra_addons"):
        labels["oduflow.extra_addons"] = json.dumps(record["extra_addons"])
    if record.get("git_user"):
        labels["oduflow.git_user"] = record["git_user"]
    return odoo_env, odoo_volumes, labels


def _run_odoo_container(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    odoo_image: str,
    odoo_env: dict[str, str],
    odoo_volumes: dict[str, dict[str, str]],
    labels: dict[str, str],
    generated_conf: str,
    repo_path: str,
    extra_mount_paths: list[tuple[str, str]] | None = None,
) -> tuple[Any, list[str]]:
    """Run the production Odoo container and finish its in-container setup
    (odoo.conf copy, apt/pip requirements from the main repo and every
    extra-addons worktree, one restart picking everything up)."""
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow.docker_ops.env_ops import _install_repo_dependencies

    container = client.containers.run(
        image=odoo_image,
        name=_odoo_container_name(settings, team, name),
        detach=True,
        network=get_team_network_name(team.team_id, settings.prefix),
        extra_hosts={"host.docker.internal": "host-gateway"},
        **default_env_limits(),
        environment=odoo_env,
        labels=labels,
        volumes=odoo_volumes,
        restart_policy={"Name": "unless-stopped"},
        log_config=container_log_config(settings),
        # No --dev=xml: production serves with workers>0 and never
        # auto-reloads assets; any change requires at least a restart.
        command=f"odoo -d {prod_db_name(team, name)}",
    )
    _copy_file_to_container(
        container, generated_conf, "/etc/odoo", mode=_CONTAINER_CONF_MODE
    )
    dep_paths = [(repo_path, "/mnt/extra-addons")] + list(extra_mount_paths or [])
    dep_status, _, setup_logs = _install_repo_dependencies(container, dep_paths)
    if dep_status:
        raise PrerequisiteNotMetError(
            f"Production '{name}' dependency installation failed (exit {dep_status})."
        )
    # One restart picks up both the copied odoo.conf and pip packages.
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    container.restart()
    return container, setup_logs


def create_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    repo_url: str,
    branch: str,
    domain: str,
    odoo_image: str,
    *,
    extra_domains: list[str] | None = None,
    git_user: str = "",
    extra_addons: dict[str, str] | None = None,
    auto_update: bool = False,
    allow_copy_to_dev_mcp: bool = True,
    template_name: str | None = None,
    from_environment: str | None = None,
    env_vars: dict[str, str] | None = None,
    env_lock: Callable[[], ContextManager[None]] | None = None,
    stack_metadata: dict[str, Any] | None = None,
    server_mode: str = DEFAULT_SERVER_MODE,
) -> dict[str, Any]:
    """Provision a production environment.

    The registry record is created first (reserving the name and — on the
    team's first production — generating the webhook secret); on infrastructure
    failure the partial resources AND the record are rolled back. Optional
    OduMCP setup failures leave production running with a warning.

    ``from_environment`` promotes a dev environment: its database and
    filestore are copied (under a briefly stopped Odoo, for consistency) and
    empty ``repo_url``/``branch``/``odoo_image``/``git_user``/``extra_addons``
    default to the environment's own. The source environment is left as it
    was — unlike the save-as-template path, nothing is reset. ``env_lock``
    (a context-manager factory for the source environment's lock) is held
    only over the stop/copy/restart slice, so the env is not blocked for the
    remaining multi-minute provisioning.
    """
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry
    from oduflow.docker_ops.env_ops import _clone_repo, _init_empty_database

    validate_prod_name(name)
    server_mode = validate_server_mode(server_mode)
    if not team.production_token:
        raise PrerequisiteNotMetError(
            "Set [team."
            + team.team_id
            + "].production_token before creating production."
        )
    if settings.routing_mode != "traefik":
        raise PrerequisiteNotMetError(
            'Production hosting requires routing_mode = "traefik" (custom '
            "domains are routed via Traefik Host rules)."
        )
    # A registered production owns its database and workspace: report the
    # name as taken before the leftover check below can mistake them for
    # debris.
    production_registry.ensure_name_free(team, name)
    if not domain:
        # In a base-domain team the first production defaults to the zone
        # apex, later ones to <name>.<base_domain>.
        domain = default_production_domain(settings, team, name)
    domain = validate_production_domain(settings, team, name, domain, is_primary=True)
    extra_domains = _normalize_extra_domains(
        settings, team, name, domain, extra_domains
    )
    if template_name is not None and from_environment:
        raise ConflictError("Pass either template_name or from_environment, not both.")
    if not from_environment and not (repo_url and branch and odoo_image):
        raise ValueError(
            "repo_url, branch and odoo_image are required "
            "(or pass from_environment to inherit them)."
        )
    _assert_domain_free(settings, domain, own_team=team.team_id, own_name=name)

    start_time = time.time()
    client = get_client()
    source_env: dict[str, Any] | None = None
    if from_environment:
        source_env = _source_env_info(client, settings, team, from_environment)
        if env_vars is None:
            env_vars = source_env["env_vars"]
        repo_url = repo_url or source_env["repo_url"]
        branch = branch or source_env["branch"]
        odoo_image = odoo_image or source_env["odoo_image"]
        git_user = git_user or source_env["git_user"]
        if extra_addons is None and source_env["extra_addons"]:
            extra_addons = dict(source_env["extra_addons"])
        if not repo_url:
            raise PrerequisiteNotMetError(
                f"Environment '{from_environment}' has no repository URL "
                "(local-path environment?); pass repo_url explicitly."
            )
        if not odoo_image:
            raise PrerequisiteNotMetError(
                f"Environment '{from_environment}' has no image label; pass "
                "odoo_image explicitly."
            )
    for repo_name in extra_addons or {}:
        validate_extra_repo_name(repo_name)
    env_name = prod_env_name(name)
    env_db = prod_db_name(team, name)
    container_name = _odoo_container_name(settings, team, name)
    workspace = _workspace(team, name)

    env_vars = _production_env_vars(env_vars)
    # Fail before creating resources or interrupting the source environment.
    _resolve_candidate_env(team, env_vars)

    # Bring up (or verify) the production tier before touching anything else.
    ensure_prod_infra(client, settings, force=True)
    require_postgres_for_odoo(
        client, settings, odoo_image, container_name=settings.prod_db_container
    )

    # Refuse to clobber leftovers: a database or workspace with no registered
    # production (kept by delete_production(drop_database=False), or left by
    # a failed create) must be dealt with explicitly.
    _refuse_leftovers(client, settings, team, name)
    try:
        client.containers.get(container_name)
        raise ConflictError(f"Production '{name}' container already exists.")
    except docker.errors.NotFound:
        pass

    # Reserve the name in the registry (authoritative record).
    with claim_public_hostnames(client, settings, team, domain, *extra_domains):
        record = production_registry.create_production(
            team,
            name,
            {
                "domain": domain,
                "extra_domains": extra_domains,
                "repo_url": sanitize_repo_url(repo_url),
                "branch": branch,
                "odoo_image": odoo_image,
                "git_user": git_user,
                "extra_addons": extra_addons or {},
                "env_vars": env_vars,
                "auto_update": bool(auto_update),
                "allow_copy_to_dev_mcp": bool(allow_copy_to_dev_mcp),
                "server_mode": server_mode,
                "meta": {"stack": stack_metadata} if stack_metadata else {},
                "created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
            },
        )

    db_created = False
    promo_notes: list[str] = []
    try:
        ensure_team_network(client, settings, team)
        os.makedirs(workspace, exist_ok=True)

        # Full clone — commit history is the point for production.
        repo_path = get_repo_path(env_name, team.workspaces_dir)
        _clone_repo(
            repo_url, branch, repo_path, team, git_user=git_user, depth=0, timeout=300
        )
        if source_env is not None and source_env.get("head_commit"):
            from oduflow.git_ops import rev_parse

            env_head = source_env["head_commit"]
            cloned_head = rev_parse(repo_path)
            if env_head != cloned_head:
                # Data comes from the env, code from the remote tip: warn when
                # the pair may be inconsistent (unpushed commits, or the
                # remote moved ahead of the env's last pull).
                promo_notes.append(
                    f"Environment '{from_environment}' has commit "
                    f"{env_head[:10]} checked out but the remote tip of "
                    f"branch '{branch}' is {cloned_head[:10]}; the promoted "
                    "code may not match the copied database (push or pull "
                    "the environment first if this is unexpected)."
                )

        extra_mount_paths: list[tuple[str, str]] = []
        extra_conf_paths: list[str] = []
        if extra_addons:
            from oduflow.extra_addons import create_worktree, resolve_extra_addons_path

            extra_dir = os.path.join(workspace, "extra")
            os.makedirs(extra_dir, exist_ok=True)
            for repo_name, addon_branch in extra_addons.items():
                wt_path = os.path.join(extra_dir, repo_name)
                create_worktree(team, repo_name, addon_branch, wt_path)
                extra_mount_paths.append((wt_path, f"/mnt/extra-addons-{repo_name}"))
                extra_conf_paths.append(resolve_extra_addons_path(wt_path, repo_name))

        # Pulled before the OduMCP addon is chosen: an unversioned custom tag
        # is asked for its Odoo version, and a stale local copy of a moving tag
        # would pick the wrong addon series.
        image_cleanup.note_image_requested(odoo_image)
        image_id = resolve_image(client, odoo_image, team)
        _check_image_data_env(client.images.get(image_id))

        from oduflow import production_mcp

        mcp_warning = ""
        mcp_status = "sync_failed"
        try:
            production_mcp.prepare_addon(
                settings, team, name, extra_mount_paths, odoo_image
            )
        except PrerequisiteNotMetError as exc:
            # Our own explanation (unsupported or undetectable Odoo version,
            # repository without odumcp) says more than the generic warning.
            if isinstance(exc, production_mcp.UnsupportedOdooVersion):
                mcp_status = "unsupported"
            mcp_warning = (
                f"Production created, but Odoo MCP tools are unavailable: {exc} "
                "Production infrastructure tools work."
            )
        except Exception:
            # The cause goes to the server log only: a clone error can quote
            # the repository URL with credentials.
            logger.warning(
                "%s: OduMCP addon source preparation failed", name, exc_info=True
            )
            mcp_warning = (
                "Production created, but OduMCP addon source preparation failed. "
                "Odoo MCP tools are unavailable; check the connector repository "
                "and retry sync_production_mcp."
            )

        # Set before the statement: a database PG created despite an error
        # (a lost connection, a timeout) is still this attempt's to drop.
        db_created = True
        _exec_sql(
            client,
            settings,
            f'CREATE DATABASE "{env_db}" TEMPLATE template0;',
            container_name=settings.prod_db_container,
        )
        restrict_database_access(
            client, settings, env_db, container_name=settings.prod_db_container
        )
        # Hold the source still from the check of what it needs to the end of
        # the copy: replaced in between, it would no longer match the database
        # prepared for it. Not for the whole build, which can take minutes.
        source_lock: ContextManager[None] = nullcontext()
        if template_name is not None:
            source_lock = template_snapshot_lock(team, template_name)
        elif source_env is not None and env_lock is not None:
            source_lock = env_lock()
        with source_lock:
            vector_source = (
                get_template_db_name(template_name, team.team_id)
                if template_name is not None
                else get_db_name(from_environment, team.team_id)
                if from_environment is not None
                else None
            )
            needs_vector = vector_source is not None and database_uses_vector(
                client, settings, vector_source
            )
            if vector_source is None or needs_vector:
                enabled = enable_vector_in_empty_database(
                    client, settings, env_db, container_name=settings.prod_db_container
                )
                if needs_vector and not enabled:
                    raise PrerequisiteNotMetError(
                        "The production PostgreSQL image lacks source extension pgvector."
                    )
            # The role comes before the data: a seed is the content of a tenant's
            # database, and it is restored by the production's own role, never by
            # the cluster superuser (see _copy_db_into_prod_cluster).
            env_creds = create_credentials(env_name, team.team_id, team.workspaces_dir)
            _create_pg_role(
                client,
                settings,
                env_creds["pg_user"],
                env_creds["pg_password"],
                env_db,
                container_name=settings.prod_db_container,
            )
            if template_name is not None or source_env is not None:
                _own_public_schema(
                    client,
                    settings,
                    env_db,
                    env_creds["pg_user"],
                    container_name=settings.prod_db_container,
                )
            if source_env is not None:
                assert from_environment is not None
                promo_notes.extend(
                    _copy_env_data_into_production(
                        client,
                        settings,
                        team,
                        source_env,
                        from_environment,
                        name,
                        env_db,
                        env_creds,
                    )
                )

            # Production takes its own filestore copy.
            filestore_path = prod_filestore_dir(team, name)
            os.makedirs(filestore_path, mode=0o777, exist_ok=True)
            os.chmod(filestore_path, 0o777)
            if template_name is not None:
                _seed_db_from_template(
                    client, settings, team, template_name, env_db, env_creds
                )
                tpl_filestore = team.get_template_filestore_path(template_name)
                if os.path.isdir(tpl_filestore):
                    copy_tenant_tree(tpl_filestore, filestore_path, dirs_exist_ok=True)

        if template_name is not None or source_env is not None:
            reassign_db_ownership(
                client,
                settings,
                env_db,
                env_creds["pg_user"],
                container_name=settings.prod_db_container,
            )
            drop_signaling_sequences(
                client,
                settings,
                env_db,
                container_name=settings.prod_db_container,
            )

        uid_str, gid_str = get_odoo_uid_gid(client, image_id).split(":")
        chown_recursive(filestore_path, int(uid_str), int(gid_str), client, image_id)

        sessions_path = os.path.join(workspace, "sessions")
        os.makedirs(sessions_path, mode=0o777, exist_ok=True)
        os.chmod(sessions_path, 0o777)
        chown_recursive(sessions_path, int(uid_str), int(gid_str), client, image_id)

        odoo_env, odoo_volumes, labels = _container_spec(
            settings, team, name, record, env_creds, extra_mount_paths
        )

        generated_conf = _build_prod_odoo_conf(
            settings,
            team,
            name,
            repo_path,
            extra_conf_paths,
            odoo_image=odoo_image,
        )

        setup_logs: list[str] = []
        if template_name is None and source_env is None:
            setup_logs.append(
                _init_empty_database(
                    client,
                    settings,
                    team,
                    image_id,
                    env_db,
                    odoo_env,
                    odoo_volumes,
                    env_name,
                    generated_conf,
                )
            )
            # Odoo seeds a localhost URL before it sees an admin login. Set the
            # advertised URL before workers cache it or OduMCP builds a link.
            # Leave custom image defaults and seeded databases alone.
            _exec_sql(
                client,
                settings,
                f"UPDATE ir_config_parameter SET value = '{prod_url(settings, team, record)}' "
                f"WHERE key = 'web.base.url' AND value = 'http://localhost:{_HTTP_PORT}'",
                db=env_db,
                container_name=settings.prod_db_container,
                user=env_creds["pg_user"],
            )

        container, run_logs = _run_odoo_container(
            client,
            settings,
            team,
            name,
            image_id,
            odoo_env,
            odoo_volumes,
            labels,
            generated_conf,
            repo_path,
            extra_mount_paths,
        )
        setup_logs.extend(run_logs)
        if not mcp_warning:
            try:
                production_mcp.provision(settings, team, name)
            except PrerequisiteNotMetError as exc:
                # Our own explanation (no production_token, an addon of
                # another Odoo series, a failed shell step) names the fix; it
                # never carries the token.
                mcp_warning = (
                    "Production created, but OduMCP installation or key setup "
                    f"failed: {exc} Odoo MCP tools are unavailable; fix the cause, "
                    "then retry sync_production_mcp."
                )
            except Exception:
                logger.warning(
                    "%s: OduMCP installation or key setup failed", name, exc_info=True
                )
                mcp_warning = (
                    "Production created, but OduMCP installation or key setup failed. "
                    "Odoo MCP tools are unavailable; check production logs and addon "
                    "compatibility, then retry sync_production_mcp."
                )
        if mcp_warning:
            production_registry.update_production(
                team, name, {"mcp": {"status": mcp_status}}
            )
            logger.warning("%s: %s", name, mcp_warning)
            promo_notes.append(mcp_warning)
            setup_logs.append(mcp_warning)
        else:
            setup_logs.append(
                "OduMCP installed and production credential synchronized."
            )

        from oduflow.git_ops import rev_parse

        head = rev_parse(repo_path)
        append_deploy(
            team,
            name,
            {
                "ts_start": record["created_at"],
                "ts_end": datetime.datetime.now(datetime.timezone.utc).isoformat(),
                "trigger": "create",
                "from_commit": "",
                "to_commit": head,
                "action": "create",
                "status": "success",
                # Extra-addon worktree HEADs at this deployed state, so a later
                # rollback to this commit can revert the addons in lockstep.
                "worktrees": _worktree_heads(team, name),
            },
        )
    except BaseException:
        logger.error(
            "create_production('%s') failed; rolling back partial resources", name
        )
        _cleanup_partial_production(client, settings, team, name, db_created=db_created)
        raise

    logger.info(
        "Production created",
        extra={"env_name": env_name, "domain": domain},
    )
    notes: list[str] = list(promo_notes)
    if source_env is not None and str(source_env.get("template", "")).startswith(
        PRODUCTION_TEMPLATE_PREFIX
    ):
        notes.append(
            f"Environment '{from_environment}' was created from production "
            "data that was sanitized on copy; this production starts with "
            "that sanitized data."
        )
    return {
        "name": name,
        "url": prod_url(settings, team, record),
        "domain": domain,
        "server_mode": server_mode,
        "notes": notes,
        "odoo_container": container_name,
        "database": env_db,
        "workspace": workspace,
        "commit": head,
        "setup_logs": setup_logs,
        "webhook_secret_hint": (
            "GitHub webhook: POST /api/webhooks/github with the team secret "
            "(see get_production_info / the dashboard Production tab)."
        ),
        "elapsed_seconds": round(time.time() - start_time, 1),
    }


_ODOO_CONF_KEY_RE = re.compile(r"^[A-Za-z0-9_.\-]+$")


def set_production_odoo_conf(
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    set_options: dict[str, str] | None = None,
    unset_options: list[str] | None = None,
    restart: bool = True,
    replace: bool = False,
) -> dict[str, Any]:
    """Update a production's odoo.conf [options] overrides and re-apply.

    Overrides live in the registry record and are merged into the managed
    conf chain (base conf > auto-tuned workers > these overrides) on every
    conf rebuild, so they survive deploys, retunes and reconfigures. With
    ``replace`` the passed options become the complete new override set
    (removals are computed here, so callers need no stale client-side diff).
    Option names are lowercased — Odoo lowercases them on read anyway, and a
    case-variant must not bypass the reserved-key refusal. A call that leaves
    the overrides unchanged returns early without touching (or restarting)
    the container. The caller must hold the production's lock.

    ``list_db`` and ``admin_passwd`` are validated as a pair: enabling
    Odoo's database manager without a real master password is refused (see
    validate_db_manager_overrides).
    """
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry

    record = production_registry.get_production(team, name)
    cleaned = {str(k).strip().lower(): str(v) for k, v in (set_options or {}).items()}
    unset_list = [
        str(k).strip().lower() for k in (unset_options or []) if str(k).strip()
    ]
    old_conf = {
        str(k).lower(): str(v) for k, v in (record.get("odoo_conf") or {}).items()
    }
    # Reserved keys stored before they became reserved are purged on every
    # save; a client echoing such a stored value back (the dashboard sends
    # the full set) is not refused for it.
    purged = reserved_odoo_conf_overrides(record)
    for key in purged:
        if key in cleaned and cleaned[key] == old_conf.get(key):
            del cleaned[key]
    reserved = sorted(k for k in cleaned if k in RESERVED_ODOO_CONF_KEYS)
    if reserved:
        raise ValueError(
            f"odoo.conf keys managed by Oduflow cannot be overridden: "
            f"{', '.join(reserved)}. addons_path and data_dir are generated; "
            "db_* connection keys come from container env vars; the listen "
            "settings (interface, ports, http_enable and their legacy xmlrpc* "
            "aliases) are pinned to what Traefik routes to (use server_mode to "
            "pick the serving port)."
        )
    invalid = sorted(k for k in cleaned if not _ODOO_CONF_KEY_RE.match(k))
    if invalid:
        raise ValueError(f"Invalid odoo.conf option names: {', '.join(invalid)}.")
    if "workers" in cleaned:
        validate_workers_override(cleaned["workers"])

    if replace:
        conf = dict(cleaned)
    else:
        conf = {k: v for k, v in old_conf.items() if k not in RESERVED_ODOO_CONF_KEYS}
        conf.update(cleaned)
        for key in unset_list:
            conf.pop(key, None)
    # Validated on the resulting set, not on this call's keys: list_db and
    # admin_passwd guard each other, and either can arrive (or be dropped) in
    # a separate call.
    validate_db_manager_overrides(settings, team, name, conf)
    notes = (
        [
            f"Removed odoo.conf overrides Oduflow manages and ignores: "
            f"{', '.join(purged)}."
        ]
        if purged
        else []
    )
    if conf == old_conf:
        return {
            "name": name,
            "odoo_conf": conf,
            "applied": False,
            "restarted": False,
            "message": "Overrides unchanged; the container was left alone.",
        }
    container = preflight_prod_odoo_conf(get_client(), settings, team, name)
    production_registry.update_production(team, name, {"odoo_conf": conf})
    applied = False
    restarted = False
    if container is not None:
        _apply_checked_conf(settings, team, name, container)
        applied = True
        if restart and container.status == "running":
            from oduflow.wal_monitor import assert_writable

            assert_writable(settings)
            container.restart()
            restarted = True
    return {
        "name": name,
        "odoo_conf": conf,
        "applied": applied,
        "restarted": restarted,
        "notes": notes,
    }


def _refresh_odumcp_for_image(
    settings: Settings,
    team: TeamSettings,
    name: str,
    extra_mount_paths: list[tuple[str, str]],
    odoo_image: str,
) -> None:
    """Point the managed OduMCP checkout at a changed image's Odoo series.

    Only an existing managed checkout is touched; adopting a production that
    never had one stays with sync_production_mcp. A checkout the client
    repository has since taken over is removed instead (the container is
    recreated by the caller either way). Optional like the rest of OduMCP: a
    failure is recorded on the production (and logged), never fails the
    reconfiguration.
    """
    from oduflow import production_mcp, production_registry

    if not production_mcp.addon_checkout(team, name).exists():
        return
    try:
        production_mcp.prepare_addon(
            settings, team, name, extra_mount_paths, odoo_image
        )
    except Exception as exc:
        status = (
            "unsupported"
            if isinstance(exc, production_mcp.UnsupportedOdooVersion)
            else "sync_failed"
        )
        production_registry.update_production(team, name, {"mcp": {"status": status}})
        # Our own errors explain themselves; anything else (an OSError while
        # retiring the checkout, a clone failure) keeps its traceback.
        logger.warning(
            "%s: OduMCP addon not updated for image %s: %s",
            name,
            odoo_image,
            exc,
            exc_info=not isinstance(exc, FlowError),
        )


def reconfigure_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    domain: str | None = None,
    extra_domains: list[str] | None = None,
    odoo_image: str | None = None,
    branch: str | None = None,
    repo_url: str | None = None,
    git_user: str | None = None,
    extra_addons: dict[str, str] | None = None,
    env_vars: dict[str, str] | None = None,
    server_mode: str | None = None,
    force_recreate: bool = False,
) -> dict[str, Any]:
    """Change a production's infrastructure settings and recreate its
    container to match. Only the passed (non-None) fields change.

    The database and filestore live outside the container and are
    preserved; expect a brief downtime while the container is replaced.
    Candidate images and repositories are staged before stopping the
    serving container. Registry intent changes only after the replacement
    starts. A request that changes nothing
    still repairs a missing container or repo checkout, a container
    whose Traefik routing no longer matches the record (e.g. one created
    before the bus route existed), or a checkout/container still on a
    branch the record has moved away from, instead of reporting a no-op.
    The same goes for a production without a PostgreSQL role of its own on
    record (or whose container connects as the cluster superuser): the role
    is provisioned while the container is stopped, and a failure there puts
    the old container back and raises (see _credentials_for_recreate).
    Changing
    ``server_mode`` re-tunes odoo.conf and re-points Traefik at the other
    Odoo port. Changing ``odoo_image`` does NOT migrate the
    database: a major Odoo version bump additionally needs an explicit
    module upgrade plan. The caller must hold the production's lock.
    ``force_recreate`` lets Stack repair verified runtime drift or complete an
    interrupted apply whose registry intent already matches the request.
    """
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry
    from oduflow.docker_ops.env_ops import _clone_repo
    from oduflow.extra_addons import (
        create_worktree,
        remove_worktree,
        resolve_extra_addons_path,
    )
    from oduflow.git_ops import (
        checkout_branch,
        current_branch,
        fetch_branch,
        is_git_repository,
        rev_parse,
    )

    record = production_registry.get_production(team, name)
    start_time = time.time()
    client = get_client()
    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    workspace = _workspace(team, name)

    updates: dict[str, Any] = {}
    if domain is not None:
        new_domain = validate_production_domain(
            settings, team, name, domain, is_primary=True
        )
        if new_domain != record.get("domain"):
            _assert_domain_free(
                settings, new_domain, own_team=team.team_id, own_name=name
            )
            updates["domain"] = new_domain
    effective_domain = updates.get("domain", record.get("domain", ""))
    if extra_domains is not None:
        new_extra = _normalize_extra_domains(
            settings, team, name, effective_domain, extra_domains
        )
        if new_extra != (record.get("extra_domains") or []):
            updates["extra_domains"] = new_extra
    elif "domain" in updates:
        # Promoting one of the record's own extra domains to primary: the
        # exclude_production=name check above lets it through, so drop it from
        # the extras or prod_host_rule emits Host(`x`) || Host(`x`).
        kept = [d for d in (record.get("extra_domains") or []) if d != effective_domain]
        if kept != (record.get("extra_domains") or []):
            updates["extra_domains"] = kept
    if odoo_image is not None and odoo_image != record.get("odoo_image"):
        updates["odoo_image"] = odoo_image
    if repo_url is not None:
        clean_url = sanitize_repo_url(repo_url)
        if clean_url != record.get("repo_url"):
            updates["repo_url"] = clean_url
    if branch is not None and branch != record.get("branch"):
        updates["branch"] = branch
    if git_user is not None and git_user != record.get("git_user", ""):
        updates["git_user"] = git_user
    if extra_addons is not None:
        for repo_name in extra_addons:
            # Keys become path components under the workspace; a ".." or
            # absolute-path key must never reach the rmtree below.
            validate_extra_repo_name(repo_name)
        if dict(extra_addons) != (record.get("extra_addons") or {}):
            updates["extra_addons"] = dict(extra_addons)

    if env_vars is not None:
        env_vars = _production_env_vars(env_vars)
        stored_env = record.get("env_vars") or {}
        if env_vars != stored_env:
            _check_new_production_env_vars(env_vars)
            updates["env_vars"] = env_vars
    server_mode = resolve_server_mode(server_mode, None)
    if server_mode is not None and server_mode != server_mode_of(record):
        updates["server_mode"] = server_mode
    purged_conf = reserved_odoo_conf_overrides(record)
    if purged_conf:
        # Stored before those keys became reserved; the rebuilt conf ignores
        # them, so the record must stop showing them.
        updates["odoo_conf"] = {
            k: v
            for k, v in (record.get("odoo_conf") or {}).items()
            if str(k).lower() not in RESERVED_ODOO_CONF_KEYS
        }

    # No-op only when the request changes nothing AND actual state matches
    # the record; a missing container, a missing or corrupt checkout (a
    # previous run failed mid-way) or stale routing labels are drift that
    # the run below repairs from the record.
    container = _get_container(client, settings, team, name, require_ownership=True)
    # A rotated team secret keeps its reference, so only the values the
    # container runs with reveal it; recreating applies the new value.
    secret_drift: list[str] = []
    rotated_secrets: list[str] = []
    effective_env = _production_env_vars(
        updates.get("env_vars", record.get("env_vars"))
    )
    if container is not None:
        secret_drift = secret_store.drifted_secret_keys(
            team, effective_env, container_env(container)
        )
        # Only a reference the container was created with can have been
        # rotated; a key added or re-pointed by this call (or by an
        # interrupted earlier one) is a configuration change, not a rotation.
        created_refs = _container_env_refs(container)
        rotated_secrets = [
            key for key in secret_drift if created_refs.get(key) == effective_env[key]
        ]
    # The branch the production actually runs: deploys resolve it from the
    # container's oduflow.git_branch label and pull into the checkout, so a
    # record whose branch neither of them matches (an earlier reconfigure
    # updated the registry, then failed before converging) would keep
    # deploying the old branch forever if this call early-returned as a no-op.
    # "branch" not in updates covers both an explicit no-change value and a
    # retry whose intent the registry already holds.
    target_branch = record.get("branch", "")
    label_branch = (
        (container.labels or {}).get("oduflow.git_branch", "")
        if container is not None
        else ""
    )
    repo_ok = is_git_repository(repo_path)
    checked_out = current_branch(repo_path) if repo_ok else ""
    branch_drift = (
        "branch" not in updates
        and bool(target_branch)
        and (
            (bool(label_branch) and label_branch != target_branch)
            or (bool(checked_out) and checked_out != target_branch)
        )
    )
    # The role the container connects as. A production without one on record
    # (its credentials file is gone), or one an older version recreated as
    # the cluster superuser for that reason, is drift like the rest: this
    # call gives it its role back while the container is replaced.
    env_creds, provision_role = _credentials_for_recreate(
        settings, team, name, container
    )
    extra_dir = os.path.join(workspace, "extra")
    extra_drift = any(
        not os.path.isdir(os.path.join(extra_dir, repo))
        for repo in record.get("extra_addons") or {}
    )
    drift = (
        extra_drift
        or force_recreate
        or container is None
        or not repo_ok
        or routing_drift(settings, team, name, record, container.labels or {})
        or bool(secret_drift)
        or branch_drift
        or provision_role
    )
    if not updates and not drift:
        return {
            "name": name,
            "changed": [],
            "message": "No settings changed; the container was left alone.",
        }

    _resolve_candidate_env(team, effective_env)
    if container is not None:
        _check_production_storage(container, team, name)
    if settings.backup is not None:
        ensure_prod_infra(client, settings, force=True)

    # Resolve before changing registry intent, the checkout or the live container.
    if "odoo_image" in updates:
        require_postgres_for_odoo(
            client,
            settings,
            updates["odoo_image"],
            container_name=settings.prod_db_container,
        )
    old_head = ""
    try:
        old_head = rev_parse(repo_path)
    except Exception:
        pass

    old_extras_record: dict[str, str] = dict(record.get("extra_addons") or {})
    record = {**record, **updates}
    odoo_image_new = record["odoo_image"]
    image_cleanup.note_image_requested(odoo_image_new)
    if "odoo_image" in updates or container is None:
        image_id = resolve_image(client, odoo_image_new, team)
        _check_image_data_env(client.images.get(image_id))
    else:
        # Keep the exact image already serving this production, even offline.
        image_id = inspected_image_id(container.image)

    from oduflow.extra_addons import move_worktree
    from oduflow.git_ops import restore_checkout

    new_extras: dict[str, str] = record.get("extra_addons") or {}
    extra_mount_paths: list[tuple[str, str]] = []
    extra_conf_paths: list[str] = []
    os.makedirs(workspace, exist_ok=True)
    stage = tempfile.mkdtemp(dir=workspace, prefix=".reconfigure-")
    staged_clone = os.path.join(stage, "repo.new")
    reclone = "repo_url" in updates or "git_user" in updates or not repo_ok
    switch = not reclone and (
        "branch" in updates or (branch_drift and checked_out != target_branch)
    )
    previous = container
    was_running = previous is not None and previous.status == "running"
    container_name = _odoo_container_name(settings, team, name)
    staged: dict[str, str] = {}
    retired: dict[str, str] = {}
    rollback_incomplete = False

    def undo(action: Any, *args: Any, **kwargs: Any) -> None:
        nonlocal rollback_incomplete
        try:
            action(*args, **kwargs)
        except Exception:
            rollback_incomplete = True
            logger.exception(
                "Production %s needs manual recovery, retaining %s", name, stage
            )

    def discard_candidate() -> None:
        candidate = _get_container(client, settings, team, name, require_ownership=True)
        if candidate is not None and (previous is None or candidate.id != previous.id):
            candidate.remove(force=True, v=True)

    try:
        # Resolve all network-dependent inputs with the original trees serving.
        if reclone:
            _clone_repo(
                record["repo_url"],
                record["branch"],
                staged_clone,
                team,
                git_user=record.get("git_user", ""),
                depth=0,
                timeout=300,
            )
        elif switch:
            fetch_branch(repo_path, record["branch"], team.git_credentials_file())
        for repo, ref in new_extras.items():
            validate_extra_repo_name(repo)
            live = os.path.join(extra_dir, repo)
            if old_extras_record.get(repo) != ref or not os.path.isdir(live):
                staged[repo] = os.path.join(stage, "new-" + repo)
                create_worktree(team, repo, ref, staged[repo])
            extra_mount_paths.append((live, f"/mnt/extra-addons-{repo}"))
            extra_conf_paths.append(
                resolve_extra_addons_path(staged.get(repo, live), repo)
            )

        changed_hosts = (
            [effective_domain, *(record.get("extra_domains") or [])]
            if "domain" in updates or "extra_domains" in updates
            else []
        )
        with (
            claim_public_hostnames(
                client, settings, team, *changed_hosts, exclude_production=name
            ),
            ExitStack() as rollback,
        ):
            if provision_role:
                assert_writable(settings)
            if previous is not None:
                previous.stop(timeout=30)
                if was_running:
                    rollback.callback(undo, previous.start)
                # Close the window for writes between preflight and stop.
                # A refusal here still restarts the previous container.
                _check_production_storage(previous, team, name)
                previous.rename(container_name + "-previous-" + os.path.basename(stage))
                rollback.callback(undo, previous.rename, container_name)
            if reclone:
                if os.path.isdir(repo_path):
                    old_clone = os.path.join(stage, "old-repo")
                    os.rename(repo_path, old_clone)
                    rollback.callback(undo, os.rename, old_clone, repo_path)
                os.rename(staged_clone, repo_path)
                rollback.callback(undo, os.rename, repo_path, staged_clone)
            elif switch:
                if old_head:
                    rollback.callback(
                        undo, restore_checkout, repo_path, checked_out, old_head
                    )
                checkout_branch(repo_path, record["branch"])

            if staged:
                os.makedirs(extra_dir, exist_ok=True)
            for repo in set(old_extras_record) | set(staged):
                validate_extra_repo_name(repo)
                live = os.path.join(extra_dir, repo)
                if repo in new_extras and repo not in staged:
                    continue
                if os.path.isdir(live):
                    retired[repo] = os.path.join(stage, "old-" + repo)
                    move_worktree(team, repo, live, retired[repo])
                    rollback.callback(
                        undo, move_worktree, team, repo, retired[repo], live
                    )
                if repo in staged:
                    move_worktree(team, repo, staged[repo], live)
                    rollback.callback(
                        undo, move_worktree, team, repo, live, staged[repo]
                    )
            if "odoo_image" in updates and previous is not None:
                old_image = previous.image.id
                old_uid, old_gid = get_odoo_uid_gid(client, old_image).split(":")
                for path in (
                    prod_filestore_dir(team, name),
                    os.path.join(workspace, "sessions"),
                ):
                    if os.path.isdir(path):
                        rollback.callback(
                            undo,
                            chown_recursive,
                            path,
                            int(old_uid),
                            int(old_gid),
                            client,
                            old_image,
                        )

            if "odoo_image" in updates:
                # Re-establish the create-time invariant: data dirs owned by the
                # image's odoo uid/gid (a different image may use a different uid).
                uid_str, gid_str = get_odoo_uid_gid(client, image_id).split(":")
                filestore_path = prod_filestore_dir(team, name)
                if os.path.isdir(filestore_path):
                    chown_recursive(
                        filestore_path, int(uid_str), int(gid_str), client, image_id
                    )
                sessions_path = os.path.join(workspace, "sessions")
                if os.path.isdir(sessions_path):
                    chown_recursive(
                        sessions_path, int(uid_str), int(gid_str), client, image_id
                    )
                _refresh_odumcp_for_image(
                    settings, team, name, extra_mount_paths, odoo_image_new
                )

            # Restore the generated host config as well as the running copy
            # when a failed candidate used a different Odoo configuration.
            conf_path = os.path.join(workspace, "odoo.conf")
            if os.path.isfile(conf_path):
                saved_conf = os.path.join(stage, "old-odoo.conf")
                os.rename(conf_path, saved_conf)
                rollback.callback(undo, os.replace, saved_conf, conf_path)
            else:
                rollback.callback(undo, Path(conf_path).unlink, missing_ok=True)
            # Built after the addon refresh above: both mount the managed checkout.
            generated_conf = _build_prod_odoo_conf(
                settings,
                team,
                name,
                repo_path,
                extra_conf_paths,
                odoo_image=odoo_image_new,
                candidate=record,
            )
            odoo_env, odoo_volumes, labels = _container_spec(
                settings, team, name, record, env_creds, extra_mount_paths
            )

            if provision_role:
                # With Odoo stopped and its container still there: the ownership
                # transfer wants no session in the database, and a failure can still
                # put the production back the way it was.
                try:
                    env_creds = provision_scoped_role(
                        client,
                        settings,
                        team,
                        env_name,
                        creds=env_creds,
                        container_name=settings.prod_db_container,
                    )
                except Exception as exc:
                    raise PrerequisiteNotMetError(
                        f"Production '{name}' has no PostgreSQL role of its own on "
                        f"record, and one could not be provisioned: {exc} The "
                        "container was left as it was, and is not recreated with the "
                        "cluster superuser's credentials. Fix the cause and run "
                        "reconfigure_production again."
                    ) from exc
            rollback.callback(undo, discard_candidate)
            container, setup_logs = _run_odoo_container(
                client,
                settings,
                team,
                name,
                image_id,
                odoo_env,
                odoo_volumes,
                labels,
                generated_conf,
                repo_path,
                extra_mount_paths,
            )
            healthy = wait_production_healthy(client, settings, team, name)
            if not healthy and was_running:
                raise PrerequisiteNotMetError(
                    f"Production '{name}' did not become healthy. Restoring the previous container."
                )
            production_registry.update_production(
                team, name, {**updates, "unhealthy": not healthy}
            )
            rollback.pop_all()
        if previous is not None:
            try:
                previous.remove(force=True, v=True)
            except Exception:
                logger.exception("Could not remove previous container for %s", name)
    finally:
        if not rollback_incomplete:
            for repo, tree in [*staged.items(), *retired.items()]:
                if os.path.isdir(tree):
                    try:
                        remove_worktree(team, repo, tree)
                    except Exception:
                        logger.exception("Could not unregister worktree %s", tree)
            shutil.rmtree(stage, ignore_errors=True)

    new_head = ""
    try:
        new_head = rev_parse(repo_path)
    except Exception:
        pass
    # A drift repair that moved the checkout changed the running code just as
    # an explicit branch change does: it must land in the deploy ledger (the
    # rollback target) and trigger the module-upgrade note below. An unknown
    # head ("") proves nothing moved, so it never counts on its own.
    code_changed = bool({"branch", "repo_url", "extra_addons"} & set(updates)) or (
        bool(old_head) and bool(new_head) and old_head != new_head
    )
    if code_changed:
        append_deploy(
            team,
            name,
            {
                "ts_start": _now_iso(),
                "ts_end": _now_iso(),
                "trigger": "reconfigure",
                "from_commit": old_head,
                "to_commit": new_head,
                "action": "reconfigure",
                "status": "success" if healthy else "failed",
                "worktrees": _worktree_heads(team, name),
            },
        )

    notes: list[str] = []
    if provision_role:
        notes.append(
            "The production had no PostgreSQL role of its own in use or on "
            f"record. It now connects as '{env_creds['pg_user']}', which owns "
            "its database, and the credentials are recorded in its workspace."
        )
    if rotated_secrets:
        notes.append(
            "Recreated to apply rotated secret values: "
            + ", ".join(rotated_secrets)
            + "."
        )
    if force_recreate and not updates:
        notes.append("The container was recreated on request.")
    elif not updates and not rotated_secrets and not provision_role:
        notes.append(
            "No settings changed, but drifted state was repaired (the "
            "container, its Traefik routing, the repo checkout and/or its "
            "branch did not match the record and have been recreated from it)."
        )
    if purged_conf:
        notes.append(
            "Removed odoo.conf overrides Oduflow manages and ignores: "
            f"{', '.join(purged_conf)}."
        )
    if "server_mode" in updates:
        notes.append(
            f"Server mode is now '{record['server_mode']}': Traefik routes "
            + (
                "all traffic to the gevent port 8072."
                if record["server_mode"] == "gevent"
                else "pages to the workers on 8069 and the bus to 8072."
            )
        )
    if "odoo_image" in updates:
        notes.append(
            "The database was NOT migrated to the new image's Odoo version; "
            "a major version bump needs an explicit module upgrade plan."
        )
    if code_changed:
        notes.append(
            "The new code is running but no modules were installed/upgraded; "
            "use update_production(install=..., upgrade=...) if the new code "
            "needs them."
        )
    logger.info(
        "Production reconfigured",
        extra={
            "env_name": env_name,
            "changed": sorted(updates),
            "rotated_secrets": rotated_secrets,
        },
    )
    return {
        "name": name,
        "changed": sorted(updates),
        "rotated_secrets": rotated_secrets,
        "domain": record["domain"],
        "server_mode": server_mode_of(record),
        "url": prod_url(settings, team, record),
        "odoo_container": _odoo_container_name(settings, team, name),
        "commit": new_head,
        "healthy": healthy,
        "setup_logs": setup_logs,
        "notes": notes,
        "db_role_provisioned": provision_role,
        "elapsed_seconds": round(time.time() - start_time, 1),
    }


def delete_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    drop_database: bool = False,
) -> dict[str, Any]:
    """Remove a production. The database and workspace (filestore, repo,
    deploy history) are KEPT unless ``drop_database`` — productions are
    precious, deleting bytes is opt-in."""
    from oduflow import production_registry

    production_registry.get_production(team, name)  # NotFoundError if absent
    client = get_client()
    env_name = prod_env_name(name)
    env_db = prod_db_name(team, name)
    workspace = _workspace(team, name)
    warnings: list[str] = []

    container = _get_container(client, settings, team, name)
    if container is not None:
        try:
            container.stop()
            container.remove(v=True)
        except docker.errors.APIError as exc:
            warnings.append(f"Container removal: {exc}")

    if drop_database:
        drop_database, destroy_warnings = _destroy_leftovers(
            client, settings, team, name, require_db_drop=True
        )
        warnings.extend(destroy_warnings)

    production_registry.delete_production(team, name)
    if not drop_database:
        _write_tombstone(team, name, env_db)
    logger.info("Production deleted", extra={"env_name": env_name})
    return {
        "name": name,
        "database_dropped": drop_database,
        "kept": [] if drop_database else [f"database {env_db}", workspace],
        "warnings": warnings,
    }


def _tombstone_path(team: TeamSettings, name: str) -> str:
    return os.path.join(_workspace(team, name), TOMBSTONE_FILENAME)


def _write_tombstone(team: TeamSettings, name: str, env_db: str) -> None:
    """Mark the kept leftovers as deleted. The workspace is created if the
    production never had one on disk, so the tombstone (and with it the
    kept database) is always discoverable by the purge sweep."""
    workspace = _workspace(team, name)
    os.makedirs(workspace, exist_ok=True)
    payload = {
        "name": name,
        "db_name": env_db,
        "deleted_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }
    with open(_tombstone_path(team, name), "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2)


def clear_tombstone(team: TeamSettings, name: str) -> None:
    try:
        os.remove(_tombstone_path(team, name))
    except FileNotFoundError:
        pass


def _destroy_leftovers(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    require_db_drop: bool = False,
) -> tuple[bool, list[str]]:
    """Drop a production's database, PG role and workspace. Returns
    (db_dropped, warnings). With ``require_db_drop`` the workspace is kept
    when the DROP DATABASE fails, so the tombstone survives and a later
    sweep retries instead of orphaning the database silently."""
    env_name = prod_env_name(name)
    env_db = prod_db_name(team, name)
    warnings: list[str] = []

    db_dropped = True
    try:
        _exec_sql(
            client,
            settings,
            f'DROP DATABASE IF EXISTS "{env_db}" WITH (FORCE);',
            container_name=settings.prod_db_container,
        )
    except Exception as exc:
        db_dropped = False
        warnings.append(f'Failed to drop database "{env_db}": {exc}')
    if require_db_drop and not db_dropped:
        return False, warnings
    try:
        creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
        _drop_pg_role(
            client,
            settings,
            creds["pg_user"],
            container_name=settings.prod_db_container,
        )
    except Exception as exc:
        warnings.append(f"Failed to drop PG role: {exc}")
    _remove_workspace(team, name)
    return db_dropped, warnings


def _remove_workspace(team: TeamSettings, name: str) -> None:
    """Delete a production workspace, unregistering its extra-addons
    worktrees from their shared bare clones first."""
    workspace = _workspace(team, name)
    if not os.path.isdir(workspace):
        return
    extra_dir = os.path.join(workspace, "extra")
    if os.path.isdir(extra_dir):
        from oduflow.extra_addons import remove_worktree

        for repo_name in os.listdir(extra_dir):
            wt_path = os.path.join(extra_dir, repo_name)
            if os.path.isdir(wt_path):
                remove_worktree(team, repo_name, wt_path)
    shutil.rmtree(workspace, ignore_errors=True)


def purge_deleted_productions(
    settings: Settings,
    team: TeamSettings,
    *,
    older_than_hours: float = 0,
    dry_run: bool = False,
    locks: Any | None = None,
) -> dict[str, Any]:
    """Permanently remove the leftovers (database, PG role, workspace) of
    soft-deleted productions — those whose workspace carries a tombstone
    written by delete_production(drop_database=False).

    ``older_than_hours`` keeps leftovers younger than the cutoff (the reaper
    passes ``[lifecycle] prod_purge_hours``); ``0`` purges immediately (the
    ``cleanup --purge-deleted-productions`` CLI). A tombstone on a registered
    production is stale (create_production refuses a tombstoned name): it is
    removed and the leftovers are NOT touched. Pass the server's LockManager
    as ``locks`` to skip productions busy with another operation.

    Returns ``{"dry_run", "purged", "pending", "warnings"}`` where purged and
    pending are lists of production names (with dry_run, "purged" means
    "would be purged").
    """
    from oduflow import production_registry
    from oduflow.locking import prod_lock_key
    from oduflow.naming import PROD_ENV_PREFIX

    purged: list[str] = []
    pending: list[str] = []
    warnings: list[str] = []
    client: DockerClient | None = None
    now = time.time()

    if not os.path.isdir(team.workspaces_dir):
        return {"dry_run": dry_run, "purged": [], "pending": [], "warnings": []}

    for entry in sorted(os.listdir(team.workspaces_dir)):
        if not entry.startswith(PROD_ENV_PREFIX):
            continue
        name = entry[len(PROD_ENV_PREFIX) :]
        ts_path = os.path.join(team.workspaces_dir, entry, TOMBSTONE_FILENAME)
        if not os.path.isfile(ts_path):
            continue
        if locks is not None:
            try:
                locks.acquire_env(
                    prod_lock_key(team.team_id, name), operation="prod-purge"
                )
            except Exception:
                pending.append(name)
                continue
        try:
            if not os.path.isfile(ts_path):
                continue
            if name in production_registry.list_productions(team):
                warnings.append(
                    f"Stale tombstone on registered production '{name}' — removed."
                )
                if not dry_run:
                    clear_tombstone(team, name)
                continue
            try:
                with open(ts_path, encoding="utf-8") as f:
                    deleted_at = datetime.datetime.fromisoformat(
                        json.load(f)["deleted_at"]
                    ).timestamp()
            except Exception:
                # Unreadable tombstone: restart its clock instead of guessing an
                # age (a purge must never fire off a corrupt timestamp).
                warnings.append(
                    f"Unreadable tombstone for '{name}' — deletion clock restarted."
                )
                if not dry_run:
                    _write_tombstone(team, name, prod_db_name(team, name))
                continue
            if older_than_hours > 0 and now - deleted_at < older_than_hours * 3600:
                pending.append(name)
                continue
            if dry_run:
                purged.append(name)
                continue
            client = client or get_client()
            db_dropped, destroy_warnings = _destroy_leftovers(
                client, settings, team, name, require_db_drop=True
            )
            warnings.extend(destroy_warnings)
            if db_dropped:
                purged.append(name)
                logger.info(
                    "Purged leftovers of deleted production '%s'",
                    name,
                    extra={"env_name": prod_env_name(name)},
                )
            else:
                pending.append(name)
        finally:
            if locks is not None:
                locks.release_env(prod_lock_key(team.team_id, name))

    return {
        "dry_run": dry_run,
        "purged": purged,
        "pending": pending,
        "warnings": warnings,
    }


# ---------------------------------------------------------------------------
# Start / stop / restart
# ---------------------------------------------------------------------------


def recheck_production_health(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> bool:
    from oduflow import production_registry

    healthy = wait_production_healthy(client, settings, team, name)
    production_registry.update_production(team, name, {"unhealthy": not healthy})
    return healthy


def _rejudge_unhealthy(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    record: dict[str, Any],
    result: dict[str, Any],
) -> dict[str, Any]:
    """Re-judge a production flagged unhealthy once it was (re)started.

    Starting or restarting is how operators recover a flagged production, so
    either must drop a stale flag (e.g. from a rollback whose restart outlived
    the health wait) once Odoo answers again; ``result`` then reports the
    verdict as ``healthy``. An unflagged production stays instant: no wait,
    no verdict. (A routing-drift recreate re-judges in reconfigure_production.)
    """
    if not record.get("unhealthy"):
        return result
    healthy = recheck_production_health(client, settings, team, name)
    return {**result, "healthy": healthy}


def start_production(
    settings: Settings, team: TeamSettings, name: str, *, defer_health: bool = False
) -> dict[str, Any]:
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry

    record = production_registry.get_production(team, name)
    client = get_client()
    # The production DB must be up before Odoo.
    ensure_prod_infra(client, settings, force=True)
    container = _require_container(client, settings, team, name)
    container.start()
    logger.info("Production started", extra={"env_name": prod_env_name(name)})
    result = {"name": name, "odoo_container": container.name, "status": "running"}
    if defer_health:
        # Cluster recovery checks every restarted production in a second pass.
        return result
    return _rejudge_unhealthy(client, settings, team, name, record, result)


def stop_production(
    settings: Settings, team: TeamSettings, name: str
) -> dict[str, Any]:
    from oduflow import production_registry

    production_registry.get_production(team, name)
    client = get_client()
    container = _require_container(client, settings, team, name)
    container.stop()
    logger.info("Production stopped", extra={"env_name": prod_env_name(name)})
    return {"name": name, "odoo_container": container.name, "status": "stopped"}


def _can_reapply_conf(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> bool:
    """A code rollback can restart the original container without rewriting
    its config. Ownership conflicts must always abort before changing code.
    """
    _check_production_owner(container, settings, team, name)
    try:
        _check_production_storage(container, team, name)
    except PrerequisiteNotMetError as exc:
        logger.warning("Keeping the installed production config: %s", exc)
        return False
    return True


def restart_production(
    settings: Settings, team: TeamSettings, name: str
) -> dict[str, Any]:
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry

    record = production_registry.get_production(team, name)
    client = get_client()
    if settings.backup is not None:
        ensure_prod_infra(client, settings, force=True)
    container = _require_container(client, settings, team, name)
    _check_production_owner(container, settings, team, name)
    warning = ""
    if _has_routing_drift(settings, team, name, container):
        try:
            _resolve_candidate_env(team, _production_env_vars(record.get("env_vars")))
            _check_production_storage(container, team, name)
        except (PrerequisiteNotMetError, ValueError) as exc:
            warning = f"Routing remains outdated. Restarting the existing container with its installed config. {exc}"
            logger.warning("%s", warning)
        else:
            return _restart_with_new_routing(settings, team, name)
    assert_writable(settings)
    container.restart()
    logger.info("Production restarted", extra={"env_name": prod_env_name(name)})
    result = {"name": name, "odoo_container": container.name, "status": "running"}
    if warning:
        result["warning"] = warning
    return _rejudge_unhealthy(client, settings, team, name, record, result)


def _restart_with_new_routing(
    settings: Settings, team: TeamSettings, name: str
) -> dict[str, Any]:
    # Labels are immutable: a restart would keep the outdated routing.
    # Recreating costs the same downtime the restart would.
    check_traefik_for_mcp(settings, "restart_production")
    reconfigure_production(settings, team, name)
    logger.info(
        "Production recreated instead of restarted (routing drift)",
        extra={"env_name": prod_env_name(name)},
    )
    return {
        "name": name,
        "odoo_container": _odoo_container_name(settings, team, name),
        "status": "running",
        "recreated": True,
    }


def _has_routing_drift(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> bool:
    from oduflow import production_registry

    record = production_registry.get_production(team, name)
    return routing_drift(settings, team, name, record, container.labels or {})


def _deploy_would_recreate(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> bool:
    """Whether a successful deploy would recreate *container*, as known now.

    Routing drift is repaired after the deploy, and a checkout that already
    ships odumcp completes the takeover of a still-mounted managed copy.
    """
    from oduflow import production_mcp

    if _has_routing_drift(settings, team, name, container):
        return True
    return production_mcp._has_managed_mount(
        container
    ) and production_mcp.repository_provides_addon(team, name)


def _repair_routing_after_deploy(
    settings: Settings, team: TeamSettings, name: str, container: Any
) -> str:
    """Recreate a just-deployed container whose Traefik routing predates the
    record (e.g. created before the bus route existed); return a note, or ""
    when nothing was needed. Runs only after a deploy that restarted Odoo
    anyway, so legacy productions converge without a separate maintenance
    window. Never fails the (already successful) deploy."""
    if not _has_routing_drift(settings, team, name, container):
        return ""
    routing_problems = mcp_routing_problems(settings)
    if routing_problems:
        return (
            "The container's Traefik routing is outdated, and it was not "
            "recreated: "
            + mcp_routing_refusal(
                "recreating the container", routing_problems, settings
            )
        )
    try:
        result = reconfigure_production(settings, team, name)
    except Exception as exc:
        logger.exception("Routing repair after deploy of '%s' failed", name)
        return (
            f"The container's Traefik routing is outdated and recreating it "
            f"failed ({exc}); run reconfigure_production to retry."
        )
    return "Container recreated to apply its current Traefik routing" + (
        "." if result.get("healthy", True) else ", but it is NOT healthy yet."
    )


def _complete_odumcp_takeover(
    settings: Settings,
    team: TeamSettings,
    name: str,
    container: Any,
    progress_key: str,
) -> tuple[str, str]:
    """After a SUCCESSFUL deploy: when the pulled code now ships odumcp and the
    running container still mounts Oduflow's managed copy, recreate the
    container (the builders no longer mount the copy once the repository
    provides the module) and then retire the checkout.

    Keyed on the repository state after the pull, not on the changed-files
    list: a deploy classified "none" still completes the takeover. Returns
    ``(status, note)`` — ``("", "")`` when nothing applied, ``"completed"``,
    ``"failed"`` when the recreate did not succeed, or ``"deferred"`` when a
    stdio MCP request found Traefik unable to route the new container; the
    still-mounted checkout is then left intact for sync_production_mcp to
    finish the job.
    A recreated container that did not become healthy still completes the
    takeover (the repository copy was already the one Odoo loaded), but the
    note says so instead of reporting a clean recreate. Never fails the
    (already successful) deploy.
    """
    from oduflow import production_mcp
    from oduflow.locking import report_progress

    if not production_mcp.repository_provides_addon(team, name):
        return "", ""
    if not production_mcp._has_managed_mount(container):
        return "", ""
    routing_problems = mcp_routing_problems(settings)
    if routing_problems:
        # The managed copy stays mounted and checked out, so
        # sync_production_mcp or the next deploy completes the takeover.
        return (
            "deferred",
            "The repository now ships odumcp, but the container still mounts "
            "the managed copy and was not recreated: "
            + mcp_routing_refusal(
                "recreating the container", routing_problems, settings
            ),
        )
    report_progress(progress_key, "removing the managed odumcp copy")
    try:
        outcome = reconfigure_production(settings, team, name, force_recreate=True)
    except Exception as exc:
        logger.warning(
            "%s: the repository now ships odumcp, but recreating the container "
            "without the managed copy failed",
            name,
            exc_info=True,
        )
        # Our own errors explain themselves; anything else stays in the server
        # log (same policy as create_production: a git error can quote URLs).
        cause = f" ({exc})" if isinstance(exc, FlowError) else ""
        return (
            "failed",
            "The repository now ships odumcp, but recreating the container to "
            f"drop the managed copy failed{cause}; run sync_production_mcp to "
            "complete the takeover.",
        )
    # reconfigure_production records an unhealthy recreate instead of raising.
    health = (
        ""
        if outcome.get("healthy", True)
        else (
            " The recreated container did not become healthy within the health "
            "timeout; check production_logs."
        )
    )
    try:
        production_mcp.retire_managed_checkout(team, name)
    except OSError:
        logger.warning(
            "%s: the container runs without the managed odumcp copy, but its "
            "checkout could not be removed",
            name,
            exc_info=True,
        )
        return (
            "completed",
            "odumcp now comes from the repository; the container was recreated "
            "without the managed copy, whose directory could not be removed yet "
            "(the next sync_production_mcp retries)." + health,
        )
    return (
        "completed",
        "odumcp now comes from the repository; the managed copy was removed and "
        "the container recreated without it." + health,
    )


# ---------------------------------------------------------------------------
# Update engine with automatic code rollback
# ---------------------------------------------------------------------------


def _now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _worktree_heads(team: TeamSettings, name: str) -> dict[str, str]:
    """HEAD of every extra-addon worktree (rollback targets)."""
    from oduflow.git_ops import rev_parse

    heads: dict[str, str] = {}
    extra_dir = os.path.join(_workspace(team, name), "extra")
    if not os.path.isdir(extra_dir):
        return heads
    for repo_name in os.listdir(extra_dir):
        wt_path = os.path.join(extra_dir, repo_name)
        if os.path.isdir(os.path.join(wt_path, ".git")) or os.path.isfile(
            os.path.join(wt_path, ".git")
        ):
            try:
                heads[wt_path] = rev_parse(wt_path)
            except Exception:
                continue
    return heads


def _reset_code(repo_path: str, old_head: str, worktree_heads: dict[str, str]) -> None:
    """git reset --hard the main repo and every extra worktree."""
    from oduflow.git_ops import reset_hard

    failures = []
    for path, head in [(repo_path, old_head), *worktree_heads.items()]:
        try:
            reset_hard(path, head)
        except Exception as exc:
            failures.append(f"{path}: {exc}")
    if failures:
        raise FlowError("Could not reset production checkouts: " + "; ".join(failures))


def _run_pre_update_hooks(
    settings: Settings,
    team: TeamSettings,
    name: str,
    repo_path: str,
    old_head: str,
    old_worktrees: dict[str, str],
) -> None:
    """Run :data:`pre_update_hooks` against the pre-deploy code.

    Called from inside the pull, after the checkouts moved and the classifier
    found something to apply (issue #309: a deploy with nothing to apply must
    not pay for a snapshot that can take many minutes). The checkouts are
    rewound to the pre-deploy commits for the hooks' duration and moved
    forward again afterwards: the snapshot records the commit its database
    ran against, and the running server must not serve new code against the
    old schema for that long (a recycled worker imports from disk).
    """
    from oduflow.git_ops import rev_parse

    if not pre_update_hooks:
        return
    new_head = rev_parse(repo_path)
    new_worktrees = _worktree_heads(team, name)
    moved = new_head != old_head or new_worktrees != old_worktrees
    if moved:
        _reset_code(repo_path, old_head, old_worktrees)
    try:
        for hook in list(pre_update_hooks):
            try:
                hook(settings, team, name)
            except Exception as exc:
                logger.warning(
                    "pre-update hook %s failed (deploy continues): %s",
                    getattr(hook, "__name__", hook),
                    exc,
                )
    finally:
        if moved:
            _reset_code(repo_path, new_head, new_worktrees)


def _worktrees_for_commit(
    team: TeamSettings, name: str, target: str
) -> dict[str, str] | None:
    """Extra-addon worktree HEADs recorded for the deploy that produced
    *target* (most recent match), or None when no deploy recorded them (e.g.
    a manual rollback to an arbitrary commit)."""
    for entry in reversed(read_deploys(team, name, limit=0)):
        worktrees = entry.get("worktrees")
        if entry.get("to_commit") == target and isinstance(worktrees, dict):
            return {str(k): str(v) for k, v in worktrees.items()}
    return None


def update_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    install: list[str] | None = None,
    upgrade: list[str] | None = None,
    restart: bool = False,
    trigger: str = "mcp",
) -> dict[str, Any]:
    """Pull the production's branch and apply the right action — with
    automatic CODE rollback on failure.

    Reuses the shared pull→classify→apply engine
    (:func:`env_ops.pull_environment`), with production semantics on top:

    - ``refresh`` is promoted to ``restart`` (no ``--dev=xml`` in prod —
      any changed file Odoo loads requires at least a container restart).
      A ``none`` outcome (Markdown-only changes) is left alone: there is
      nothing for the server to pick up;
    - the pre-update hooks (snapshot) run only when the pull found something
      to apply (or an explicit action was requested), with the code still at
      the pre-deploy commits — see :func:`_run_pre_update_hooks`;
    - each step is reported under the production's lock key
      (:func:`locking.report_progress`), so a caller rejected by the lock and
      the dashboard can tell a long snapshot from a hung deploy;
    - the deploy is verified (module exit codes + in-container health
      poll); on failure the checkout (and extra worktrees) are reset to
      the pre-update commits, the conf is re-applied and the container
      restarted. The DATABASE is never rolled back automatically —
      restoring a snapshot is a manual, explicit operation;
    - every outcome lands in deploys.json and the registry flags.

    The caller must hold the production's lock.
    """
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow.locking import clear_progress, prod_lock_key

    progress_key = prod_lock_key(team.team_id, name)
    try:
        return _update_production(
            settings,
            team,
            name,
            progress_key,
            install=install,
            upgrade=upgrade,
            restart=restart,
            trigger=trigger,
        )
    finally:
        clear_progress(progress_key)


def _update_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    progress_key: str,
    *,
    install: list[str] | None,
    upgrade: list[str] | None,
    restart: bool,
    trigger: str,
) -> dict[str, Any]:
    from oduflow import production_registry
    from oduflow.docker_ops.env_ops import pull_environment
    from oduflow.git_ops import rev_parse
    from oduflow.locking import report_progress

    production_registry.get_production(team, name)  # NotFoundError if absent
    client = get_client()
    if settings.backup is not None:
        ensure_prod_infra(client, settings, force=True)
    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    if not os.path.isdir(repo_path):
        raise NotFoundError(
            f"Production '{name}' has no repository checkout at {repo_path}."
        )
    container = _require_container(client, settings, team, name)
    if container.status in (
        "exited",
        "created",
        "paused",
        "dead",
        "removing",
        "restarting",
    ):
        return {
            "action": "none",
            "name": name,
            "message": "Production is stopped. Start it before deploying.",
        }
    routing_problems = mcp_routing_problems(settings)
    if routing_problems and _deploy_would_recreate(settings, team, name, container):
        # Known before the pull: the deploy would end by recreating the
        # container. Changes discovered only by the pull are checked there.
        raise PrerequisiteNotMetError(
            mcp_routing_refusal("update_production", routing_problems, settings)
        )

    rewrite_conf = _can_reapply_conf(settings, team, name, container)
    ts_start = _now_iso()
    old_head = rev_parse(repo_path)
    old_worktrees = _worktree_heads(team, name)
    production_registry.update_production(team, name, {"deploy_in_progress": True})

    deploy: dict[str, Any] = {
        "ts_start": ts_start,
        "trigger": trigger,
        "from_commit": old_head,
        "to_commit": old_head,
        "action": "none",
        "modules_installed": [],
        "modules_upgraded": [],
        "exit_code": 0,
        "status": "success",
        "error": "",
        "changed_files_count": 0,
    }

    applying = False

    def _before_apply() -> None:
        nonlocal applying
        applying = True
        # The snapshot reports its own progress under the same key.
        _run_pre_update_hooks(settings, team, name, repo_path, old_head, old_worktrees)
        report_progress(progress_key, "applying changes")

    try:
        report_progress(progress_key, "fetching code")
        # Shared module checks use shared_db_container. Scope that dependency
        # to production without changing the settings used by concurrent dev
        # requests or the production-specific configuration/health helpers.
        apply_settings = replace(
            settings, shared_db_container=settings.prod_db_container
        )
        try:
            result = pull_environment(
                apply_settings,
                team,
                env_name,
                install=install,
                upgrade=upgrade,
                restart=restart,
                before_apply=_before_apply,
            )
            # Production runs without --dev=xml: a "refresh" outcome (XML/JS
            # only) still requires a restart to serve the new code.
            if result.get("action") == "refresh":
                applying = True
                from oduflow.wal_monitor import assert_writable

                assert_writable(settings)
                container.restart()
                result["action"] = "restart"
                result["message"] = (
                    "Changes applied; container restarted (production serves "
                    "without --dev=xml)."
                )
        except Exception as exc:
            if (
                not applying
                and rev_parse(repo_path) == old_head
                and _worktree_heads(team, name) == old_worktrees
            ):
                # A failed fetch has not changed what is serving.
                raise
            # A preflight SQL error can happen after Git advanced. Route it
            # through the same code rollback as a nonzero module exit code.
            result = {
                "action": "error",
                "exit_code": 1,
                "output": str(exc),
                "failed_step": "exception",
                "failed_step_output": f"{type(exc).__name__}: {exc}",
            }
        new_head = rev_parse(repo_path)
        deploy.update(
            {
                "to_commit": new_head,
                "action": result.get("action", "none"),
                "modules_installed": result.get("modules_installed", []),
                "modules_upgraded": result.get("modules_upgraded", []),
                "exit_code": int(result.get("exit_code", 0) or 0),
                "changed_files_count": len(result.get("changed_files", []) or []),
            }
        )
        if "dependencies_exit_code" in result:
            deploy["dependencies_exit_code"] = int(
                result["dependencies_exit_code"] or 0
            )

        if result.get("action") == "none" and new_head == old_head:
            # Nothing pulled, nothing applied — not a deploy.
            production_registry.update_production(
                team, name, {"deploy_in_progress": False}
            )
            return {**result, "name": name, "commit": new_head}

        report_progress(progress_key, "verifying health")
        ok = deploy["exit_code"] == 0 and wait_production_healthy(
            client, settings, team, name
        )
        if ok:
            production_registry.update_production(
                team, name, {"deploy_in_progress": False, "unhealthy": False}
            )
            # Extra-addon worktree HEADs at this deployed state (pull advanced
            # them), so a later rollback to new_head reverts them in lockstep.
            deploy["worktrees"] = _worktree_heads(team, name)
            takeover, takeover_note = _complete_odumcp_takeover(
                settings, team, name, container, progress_key
            )
            if takeover:
                deploy["odumcp_takeover"] = takeover
            deploy["ts_end"] = _now_iso()
            append_deploy(team, name, deploy)
            # The takeover recreated the container from the record, routing
            # included; otherwise legacy routing labels get their repair here.
            routing_note = (
                ""
                if takeover == "completed"
                else _repair_routing_after_deploy(settings, team, name, container)
            )
            notes = [result.get("message", ""), takeover_note, routing_note]
            if takeover_note or routing_note:
                result["message"] = " ".join(filter(None, notes))
            return {
                **result,
                "name": name,
                "commit": new_head,
                "deploy": deploy,
            }

        # ------------------------- rollback (code only) -------------------
        # Record the evidence before the rollback restart buries it: the
        # failed step's own output, or the server log when every command
        # succeeded and the health check did not.
        if deploy["exit_code"]:
            step = str(result.get("failed_step") or "apply")
            failed_output = str(
                result.get("failed_step_output") or result.get("output") or ""
            )
        else:
            step = "health"
            failed_output = _container_log_tail(settings, team, name)
        diagnostics, cause = _failure_diagnostics(step, failed_output)
        deploy.update(diagnostics)
        failure = f"Deploy failed at step '{step}' (exit_code={deploy['exit_code']})"
        cause_note = f" Cause: {cause}" if cause else ""
        evidence = diagnostics.get("failure_excerpt") or "\n".join(
            diagnostics.get("output_tail", "").splitlines()[-40:]
        )
        logger.error(
            "Production '%s' deploy failed at step '%s' (exit_code=%s) — rolling "
            "back code %s -> %s%s",
            name,
            step,
            deploy["exit_code"],
            new_head[:10],
            old_head[:10],
            f"\n{evidence}" if evidence else "",
        )
        report_progress(progress_key, "rolling back code")
        rollback_error = ""
        try:
            _reset_code(repo_path, old_head, old_worktrees)
            if rewrite_conf:
                _apply_checked_conf(settings, team, name, container)
            from oduflow.wal_monitor import assert_writable

            assert_writable(settings)
            container.restart()
            recovered = wait_production_healthy(client, settings, team, name)
        except Exception as exc:
            recovered = False
            rollback_error = str(exc)

        deploy["ts_end"] = _now_iso()
        if recovered:
            deploy["status"] = "rolled_back"
            deploy["error"] = (
                f"{failure}; code reverted to {old_head[:10]}.{cause_note}"
            )
            production_registry.update_production(
                team, name, {"deploy_in_progress": False, "unhealthy": False}
            )
            append_deploy(team, name, deploy)
            return {
                "action": "rolled_back",
                "name": name,
                "commit": old_head,
                "failed_commit": new_head,
                "exit_code": deploy["exit_code"],
                "output": result.get("output", ""),
                "deploy": deploy,
                "message": (
                    f"Deploy of {new_head[:10]} FAILED at step '{step}'"
                    + (f" ({cause})" if cause else "")
                    + f"; code was rolled back to {old_head[:10]} and the "
                    "production is healthy again. "
                    "The DATABASE was NOT rolled back — if module upgrades "
                    "left it inconsistent, restore a snapshot manually "
                    "(restore_production)."
                ),
            }

        deploy["status"] = "rollback_failed"
        rollback_problem = (
            rollback_error
            or (
                "the restart did not become healthy within "
                f"{settings.prod_health_timeout}s (configurable as [production] "
                "health_timeout); a later healthy start or restart clears the flag"
            )
        ).rstrip(".")
        deploy["error"] = (
            f"{failure}; the rollback did not recover: {rollback_problem}.{cause_note}"
        )
        production_registry.update_production(
            team, name, {"deploy_in_progress": False, "unhealthy": True}
        )
        append_deploy(team, name, deploy)
        return {
            "action": "rollback_failed",
            "name": name,
            "commit": old_head,
            "failed_commit": new_head,
            "exit_code": deploy["exit_code"],
            "output": result.get("output", ""),
            "deploy": deploy,
            "message": (
                f"Deploy of {new_head[:10]} FAILED and the rollback to "
                f"{old_head[:10]} did not recover either — the production is "
                "marked UNHEALTHY. The container is left running for "
                "diagnosis (production_logs). The database was not touched."
            ),
        }
    except BaseException as exc:
        # Unexpected failure (network, docker, ...): record and re-flag. Only
        # mark unhealthy if the running container is actually not serving — a
        # transient pull failure (e.g. a GitHub blip on an auto_update deploy)
        # leaves the code unchanged and the site up, and must not flag a
        # healthy production (the flag would otherwise stick, since a later
        # no-op poll does not clear it).
        deploy["ts_end"] = _now_iso()
        deploy["status"] = "error"
        deploy["error"] = str(exc) or type(exc).__name__
        deploy.setdefault("failed_step", "exception")
        try:
            serving = wait_production_healthy(client, settings, team, name, timeout=15)
        except Exception:
            serving = False
        if not serving and "output_tail" not in deploy:
            # The record may be the caller's only evidence (a timed-out MCP
            # client, a webhook): keep the server log and the failure record
            # it names alongside the exception. Skipped when the site still
            # serves — the log then predates this failure.
            try:
                diagnostics, cause = _failure_diagnostics(
                    str(deploy["failed_step"]),
                    _container_log_tail(settings, team, name),
                )
                deploy.update(diagnostics)
                if cause:
                    deploy["error"] += f" Cause: {cause}"
            except Exception:  # noqa: BLE001 - diagnostics must not mask exc
                pass
        production_registry.update_production(
            team, name, {"deploy_in_progress": False, "unhealthy": not serving}
        )
        append_deploy(team, name, deploy)
        raise


def rollback_production(
    settings: Settings,
    team: TeamSettings,
    name: str,
    to_commit: str = "",
    *,
    trigger: str = "mcp",
) -> dict[str, Any]:
    """Manual code-only rollback to *to_commit* (default: the previous
    deploy's starting commit). The caller must hold the production's lock."""
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    from oduflow import production_registry
    from oduflow.git_ops import rev_parse

    production_registry.get_production(team, name)
    client = get_client()
    if settings.backup is not None:
        ensure_prod_infra(client, settings, force=True)
    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    container = _require_container(client, settings, team, name)

    current = rev_parse(repo_path)
    target = (to_commit or "").strip()
    if not target:
        deploys = read_deploys(team, name, limit=0)
        # Latest deploy that actually moved the code forward.
        for entry in reversed(deploys):
            if entry.get("from_commit") and entry["from_commit"] != current:
                target = entry["from_commit"]
                break
    if not target:
        raise PrerequisiteNotMetError(
            f"No previous commit recorded for production '{name}'. Pass "
            "to_commit explicitly (see get_production_info commits)."
        )
    # Validate the target exists in the checkout before resetting. The
    # ^{commit} peel forces git to resolve the object (a bare 40-hex sha
    # would otherwise "parse" without existing).
    try:
        target = rev_parse(repo_path, f"{target}^{{commit}}")
    except Exception:
        raise NotFoundError(f"Commit '{target}' not found in the production checkout.")

    ts_start = _now_iso()
    # Revert extra-addon worktrees in lockstep with the main repo when the
    # target deploy recorded their HEADs; otherwise reset only the main
    # checkout (an arbitrary manual commit has no recorded worktree state).
    matched_worktrees = _worktrees_for_commit(team, name, target)
    deploy: dict[str, Any] = {
        "ts_start": ts_start,
        "trigger": trigger,
        "from_commit": current,
        "to_commit": target,
        "action": "rollback",
    }
    rewrite_conf = _can_reapply_conf(settings, team, name, container)
    try:
        _reset_code(repo_path, target, matched_worktrees or {})
    except FlowError as exc:
        production_registry.update_production(team, name, {"unhealthy": True})
        deploy.update(
            ts_end=_now_iso(), exit_code=1, status="rollback_failed", error=str(exc)
        )
        append_deploy(team, name, deploy)
        raise
    worktree_note = ""
    if matched_worktrees is None and _worktree_heads(team, name):
        worktree_note = (
            " Extra-addon worktrees were left at their current HEAD (no "
            "recorded worktree state for this commit)."
        )
    if rewrite_conf:
        _apply_checked_conf(settings, team, name, container)
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)
    container.restart()
    healthy = wait_production_healthy(client, settings, team, name)

    production_registry.update_production(team, name, {"unhealthy": not healthy})
    deploy.update(
        ts_end=_now_iso(),
        exit_code=0,
        status="success" if healthy else "rollback_failed",
        error="" if healthy else "Health check failed after rollback.",
    )
    append_deploy(team, name, deploy)
    return {
        "action": "rollback",
        "name": name,
        "commit": target,
        "previous_commit": current,
        "healthy": healthy,
        "message": (
            f"Code rolled back {current[:10]} -> {target[:10]}"
            + ("." if healthy else ", but the health check FAILED — check logs.")
            + worktree_note
        ),
    }


# ---------------------------------------------------------------------------
# List / info / logs
# ---------------------------------------------------------------------------


def _runtime_status(container: Any, record: dict[str, Any]) -> str:
    if record.get("deploy_in_progress"):
        return "deploying"
    if record.get("unhealthy"):
        return "unhealthy"
    if container is None:
        return "broken"
    return "running" if container.status == "running" else "stopped"


def _current_progress(team: TeamSettings, name: str) -> dict[str, Any] | None:
    """What the holder of the production's lock reported doing right now
    (deploy step, snapshot progress), or None."""
    from oduflow.locking import current_progress, prod_lock_key

    return current_progress(prod_lock_key(team.team_id, name))


def _queued(team: TeamSettings, name: str) -> list[dict[str, Any]]:
    """Operations waiting for the production's lock (queued deploys)."""
    from oduflow.locking import current_waiters, prod_lock_key

    return current_waiters(prod_lock_key(team.team_id, name))


def record_skipped_deploy(
    team: TeamSettings, name: str, *, trigger: str, queued_at: float, reason: str
) -> None:
    """Record a queued deploy that gave up waiting for the production's lock.

    Without it the deploy just vanishes: the caller was told it started, and
    nothing ran. No commits are recorded — nothing moved, and an empty
    ``from_commit`` keeps the entry out of rollback-target selection.
    """
    append_deploy(
        team,
        name,
        {
            "ts_start": datetime.datetime.fromtimestamp(
                queued_at, datetime.timezone.utc
            ).isoformat(),
            "ts_end": _now_iso(),
            "trigger": trigger,
            "from_commit": "",
            "to_commit": "",
            "action": "none",
            "modules_installed": [],
            "modules_upgraded": [],
            "exit_code": 0,
            "status": "skipped",
            "error": reason,
            "changed_files_count": 0,
        },
    )


def list_productions(settings: Settings, team: TeamSettings) -> list[dict[str, Any]]:
    """Registry records merged with runtime facts (container status, HEAD)."""
    from oduflow import production_registry
    from oduflow.git_ops import rev_parse

    client = get_client()
    result = []
    for name, record in sorted(production_registry.list_productions(team).items()):
        container = _get_container(client, settings, team, name)
        head = ""
        repo_path = get_repo_path(prod_env_name(name), team.workspaces_dir)
        if os.path.isdir(repo_path):
            try:
                head = rev_parse(repo_path)
            except Exception:
                head = ""
        deploys = read_deploys(team, name, limit=1)
        result.append(
            {
                "name": name,
                "domain": record.get("domain", ""),
                "extra_domains": record.get("extra_domains") or [],
                "url": prod_url(settings, team, record),
                "status": _runtime_status(container, record),
                "progress": _current_progress(team, name),
                "queued": _queued(team, name),
                "repo_url": record.get("repo_url", ""),
                "branch": record.get("branch", ""),
                "odoo_image": record.get("odoo_image", ""),
                # The dashboard's "create environment from production" dialog
                # pre-fills the code origin from these.
                "git_user": record.get("git_user", ""),
                "extra_addons": record.get("extra_addons") or {},
                "server_mode": server_mode_of(record),
                "auto_update": bool(record.get("auto_update")),
                "allow_copy_to_dev_mcp": bool(
                    record.get("allow_copy_to_dev_mcp", True)
                ),
                # "ready" / "sync_failed"; empty for records from before
                # OduMCP provisioning. The dashboard flags "sync_failed".
                "mcp_status": (record.get("mcp") or {}).get("status", ""),
                "commit": head,
                "commit_short": head[:10],
                "created_at": record.get("created_at", ""),
                "db_name": prod_db_name(team, name),
                "last_deploy": deploys[-1] if deploys else None,
                "backup": record.get("backup", {}),
            }
        )
    return result


def get_production_info(
    settings: Settings, team: TeamSettings, name: str
) -> dict[str, Any]:
    from oduflow import production_registry
    from oduflow.git_ops import log_commits, rev_parse

    record = production_registry.get_production(team, name)
    client = get_client()
    container = _get_container(client, settings, team, name)
    env_name = prod_env_name(name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)

    head = ""
    commits: list[dict[str, Any]] = []
    if os.path.isdir(repo_path):
        try:
            head = rev_parse(repo_path)
            commits = log_commits(repo_path, n=20)
        except Exception:
            pass

    healthy = None
    if container is not None and container.status == "running":
        try:
            healthy = _probe_odoo_health(container)
        except Exception:
            healthy = None

    return {
        "name": name,
        "domain": record.get("domain", ""),
        "extra_domains": record.get("extra_domains") or [],
        "url": prod_url(settings, team, record),
        "status": _runtime_status(container, record),
        "progress": _current_progress(team, name),
        "queued": _queued(team, name),
        "healthy": healthy,
        "repo_url": record.get("repo_url", ""),
        "branch": record.get("branch", ""),
        "odoo_image": record.get("odoo_image", ""),
        "server_mode": server_mode_of(record),
        "git_user": record.get("git_user", ""),
        "extra_addons": record.get("extra_addons", {}),
        "env_vars": record.get("env_vars") or {},
        "auto_update": bool(record.get("auto_update")),
        "odoo_conf": record.get("odoo_conf", {}),
        "allow_copy_to_dev_mcp": bool(record.get("allow_copy_to_dev_mcp", True)),
        "unhealthy_flag": bool(record.get("unhealthy")),
        "deploy_in_progress": bool(record.get("deploy_in_progress")),
        "created_at": record.get("created_at", ""),
        "db_name": prod_db_name(team, name),
        "database_container": settings.prod_db_container,
        "workspace": _workspace(team, name),
        "odoo_container": _odoo_container_name(settings, team, name),
        "container_status": container.status if container is not None else "missing",
        "commit": head,
        "commits": commits,
        "deploys": strip_deploy_output(read_deploys(team, name, limit=5)),
        "backup": record.get("backup", {}),
    }


def production_logs(
    settings: Settings,
    team: TeamSettings,
    name: str,
    n_lines: int = 100,
    grep: str = "",
    level: str = "",
) -> str:
    from oduflow import production_registry
    from oduflow.docker_ops.odoo_ops import get_environment_logs

    production_registry.get_production(team, name)
    return get_environment_logs(
        settings,
        prod_env_name(name),
        n_lines=n_lines,
        grep=grep,
        level=level,
        team=team,
    )

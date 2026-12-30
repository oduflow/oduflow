from __future__ import annotations

import contextlib
import datetime
import errno
import json
import logging
import math
import os
import pathlib
import re
import shutil
import ssl
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Collection, Iterator
from dataclasses import dataclass
from typing import Any

import docker
from docker import DockerClient
from oduflow import (
    activity,
    agent_uids,
    branding,
    connect_tokens,
    env_share,
    env_tokens,
    secret_store,
    settings,
)
from oduflow import settings as settings_module
from oduflow.docker_ops import image_cleanup
from oduflow.docker_ops.bounded import execute
from oduflow.docker_ops.bounded import logs as bounded_logs
from oduflow.docker_ops.client import (
    chown_recursive,
    get_client,
    get_odoo_uid_gid,
    pull_with_progress,
    run_for_output,
)
from oduflow.docker_ops.image_policy import inspected_image_id, resolve_image
from oduflow.docker_ops.stats import default_env_limits
from oduflow.docker_ops.system_ops import (
    _CONTAINER_CONF_MODE,
    ENV_DATABASE_OWNERS_SQL,
    _copy_file_to_container,
    _create_pg_role,
    _db_exists,
    _drop_pg_role,
    _exec_sql,
    _resolve_instance_conf,
    check_db_quota,
    check_disk_space,
    check_traefik_for_mcp,
    drop_signaling_sequences,
    enable_vector_in_empty_database,
    ensure_team_network,
    ensure_team_tablespace,
    estimate_new_db_bytes,
    mcp_routing_problems,
    mcp_routing_refusal,
    owns_dev_database,
    owns_dev_pg_name,
    pg_clone_strategy_clause,
    provision_scoped_role,
    reassign_db_ownership,
    require_postgres_for_odoo,
    restrict_database_access,
    template_snapshot_lock,
)
from oduflow.domains import claim_public_hostnames, env_hostname
from oduflow.env_credentials import create_credentials, load_credentials
from oduflow.env_tokens import invalidate_cache
from oduflow.errors import (
    BusyError,
    ConflictError,
    ExternalCommandError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
    ProtectedError,
)
from oduflow.fsutil import TenantPathError, copy_tenant_tree, read_tenant_file
from oduflow.git_ops import RepoAuthError, base_git_env, git_env_for_team
from oduflow.hostname_registry import (
    CAPACITY_RESERVATION,
    allocate_hostname,
    clear_hostname_assignment,
    get_hostname,
    release_hostname,
    reserve_environment_slot,
)
from oduflow.hostname_registry import rename_env as rename_hostname_env
from oduflow.locking import LockManager, env_wake_key, keyed_mutex
from oduflow.naming import (
    env_key,
    get_agent_checkout_dir,
    get_agent_container_name,
    get_agent_env_home_dir,
    get_agent_env_tmp_dir,
    get_agent_home_volume_name,
    get_agent_upload_dir,
    get_agent_workspace_volume_name,
    get_db_name,
    get_env_short_hostname,
    get_filestore_paths,
    get_repo_path,
    get_resource_name,
    get_team_network_name,
    get_template_db_name,
    get_workspace_path,
    is_prod_env_name,
    odoo_filestore_path,
    redact_url_credentials,
    sanitize_repo_url,
    slugify_branch,
    split_team_hostname,
    team_hostname_parent,
    validate_env_hostname,
    validate_env_name,
)
from oduflow.port_registry import (
    PortReservation,
    release_port,
    reserve_port,
    rollback_port,
)
from oduflow.port_registry import rename_env as rename_port_env
from oduflow.settings import Settings, TeamSettings
from oduflow.tunnels import manager as tunnel_manager

logger = logging.getLogger("oduflow")

AGENT_USER = "agent"
AGENT_HOME = "/home/agent"
# The environment-scoped MCP server in every agent config: its tools appear as
# development_* (OpenCode) or mcp__development__* (Claude, Codex). Checkouts
# written by earlier releases named it "oduflow"; that entry is dropped.
AGENT_MCP_SERVER = "development"
LEGACY_AGENT_MCP_SERVER = "oduflow"
# Root-run identity management inside the coder image (docker/agent/).
AGENT_ENV_USER_SCRIPT = "/usr/local/bin/env-user.sh"
ENV_HOSTNAME_LABEL = "oduflow.hostname"
ENV_HOSTNAME_SOURCE_LABEL = "oduflow.hostname_source"
HOSTNAME_SOURCE_CUSTOM = "custom"
HOSTNAME_SOURCE_SLOT = "slot"


def _hostname_registry_path(team: TeamSettings) -> str:
    if team.hostname_registry_path:
        return team.hostname_registry_path
    if team.data_dir:
        return os.path.join(team.data_dir, "hostnames.json")
    raise ValueError("Team data_dir is required for environment hostname allocation.")


def _trace(msg: str, *args: object) -> None:
    if settings.TRACE:
        logger.info("[TRACE] " + msg, *args)


_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]


def _normalize_extra_addons(raw_addons: object) -> dict[str, str]:
    """Convert old list format or new dict format to {name: branch} dict."""
    if isinstance(raw_addons, dict):
        return raw_addons
    if isinstance(raw_addons, list):
        logger.warning(
            "Legacy list format for extra_addons (no branch info), skipping: %s",
            raw_addons,
        )
        return {}
    return {}


def _extra_checkout_sources(
    container: Any, repo_names: Iterator[str]
) -> dict[str, str]:
    """Map extra-repo names to their current host bind sources."""
    targets = {f"/mnt/extra-addons-{name}": name for name in repo_names}
    sources: dict[str, str] = {}
    for bind in container.attrs.get("HostConfig", {}).get("Binds") or []:
        parts = bind.rsplit(":", 2)
        if len(parts) < 2:
            continue
        host_path, container_path = parts[0], parts[1]
        repo_name = targets.get(container_path)
        if repo_name:
            sources[repo_name] = host_path
    return sources


def _prune_extra_checkout_mounts(
    volumes: dict[str, dict[str, str]], keep: Collection[str]
) -> None:
    """Keep the main repo and only the requested extra repositories."""
    prefix = "/mnt/extra-addons-"
    for source, spec in list(volumes.items()):
        target = spec.get("bind", "")
        if target.startswith(prefix) and target.removeprefix(prefix) not in keep:
            del volumes[source]


def _replace_extra_checkout_mounts(
    volumes: dict[str, dict[str, str]],
    labels: dict[str, str],
    checkouts: dict[str, str],
    revisions: dict[str, str],
) -> None:
    """Replace extra-addons bind sources while keeping container paths stable."""
    _prune_extra_checkout_mounts(volumes, ())
    for repo_name, source in checkouts.items():
        volumes[source] = {
            "bind": f"/mnt/extra-addons-{repo_name}",
            "mode": "ro",
        }
    labels["oduflow.extra_addons_revisions"] = json.dumps(revisions)


def _cleanup_legacy_extra_worktrees(
    team: TeamSettings, env_name: str, repo_names: Iterator[str]
) -> None:
    """Remove old per-environment worktrees after their mounts were migrated."""
    extra_dir = os.path.join(get_workspace_path(env_name, team.workspaces_dir), "extra")
    if not os.path.isdir(extra_dir):
        return
    from oduflow.extra_addons import remove_worktree

    for repo_name in repo_names:
        path = os.path.join(extra_dir, repo_name)
        if os.path.isdir(path):
            remove_worktree(team, repo_name, path)
    with contextlib.suppress(OSError):
        os.rmdir(extra_dir)


def _redact_repo_urls(text: str, *urls: str) -> str:
    """Remove embedded credentials from known repository URLs in output."""
    redacted = text
    for url in urls:
        if url:
            redacted = redacted.replace(url, sanitize_repo_url(url))
    return redacted


def _move_inline_repo_credentials(
    repo_url: str, cred_file: str, git_user: str
) -> tuple[str, str]:
    """Store inline credentials and make their username authoritative."""
    from oduflow.git_ops import extract_and_store_inline_credentials

    clean_url, extracted_user = extract_and_store_inline_credentials(
        repo_url, cred_file
    )
    if clean_url != repo_url:
        # An explicit credential-bearing URL overrides template metadata. This
        # also clears a stale username for token-as-username URLs, whose secret
        # must not be copied into the Docker label.
        git_user = extracted_user
    return clean_url, git_user


def _get_used_ports(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    exclude_env: str,
) -> set[int]:
    """Collect published ports on the Docker host, including unmanaged containers."""
    own_name = "/" + get_resource_name(
        exclude_env, "odoo", settings.prefix, team.team_id
    )
    used: set[int] = set()
    # Docker's list summaries include active port publications. Avoid inspecting
    # every container (and its environment) just to find occupied host ports.
    for container in client.containers.list(sparse=True):
        if own_name in container.attrs.get("Names", []):
            continue
        for binding in container.attrs.get("Ports") or []:
            if binding.get("Type") == "tcp" and binding.get("PublicPort"):
                used.add(int(binding["PublicPort"]))
    return used


def _reserve_env_port(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    image: str,
    container: Any = None,
    *,
    keep_port_binding: bool = False,
) -> PortReservation:
    traefik = settings.routing_mode == "traefik"
    if traefik and not _supports_loopback_publication(client):
        return PortReservation(None, None)

    preferred_port = _configured_odoo_port(container) if container is not None else None
    if not traefik and keep_port_binding and preferred_port is not None:
        return PortReservation(preferred_port, preferred_port)

    def probe(port: int) -> bool:
        # The port already belongs to this environment while Docker publishes it.
        active = (
            container.attrs.get("NetworkSettings", {}).get("Ports")
            if container is not None
            else None
        )
        if (
            active
            and container.status == "running"
            and any(
                binding.get("HostPort") == str(port)
                and binding.get("HostIp") in ("127.0.0.1", "0.0.0.0")
                for binding in active.get("8069/tcp") or []
            )
        ):
            return True
        return _probe_loopback_port(client, settings, team, image, port)

    return reserve_port(
        team.port_registry_path,
        env_name,
        team.port_range_start,
        team.port_range_end,
        used_ports=_get_used_ports(client, settings, team, exclude_env=env_name),
        preferred_port=preferred_port,
        probe=probe if traefik else None,
    )


def _supports_loopback_publication(client: DockerClient) -> bool:
    """Check the daemon's Engine release, independent of the client/API version."""
    try:
        version = client.version().get("Version")
    except Exception:
        logger.warning("Could not verify Docker Engine version for loopback publishing")
        return False
    if not isinstance(version, str):
        return False
    match = re.fullmatch(
        r"(\d+)\.(\d+)\.(\d+)(-[0-9A-Za-z.-]+)?(?:\+[0-9A-Za-z.-]+)?", version
    )
    if match is None:
        return False
    release = tuple(int(part) for part in match.groups()[:3])
    return release > (28, 0, 0) or (release == (28, 0, 0) and match[4] is None)


def _is_port_bind_conflict(exc: docker.errors.APIError) -> bool:
    message = str(exc.explanation or exc).lower()
    return any(
        reason in message
        for reason in (
            "address already in use",
            "port is already allocated",
            "port is already in use",
        )
    )


def _probe_loopback_port(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    image: str,
    port: int,
) -> bool:
    """Try the same Docker publication with a disposable, inert process."""
    probe = client.containers.create(
        image=image,
        entrypoint=["/bin/sleep"],
        command=["30"],
        **default_env_limits(),
        network=get_team_network_name(team.team_id, settings.prefix),
        ports=_odoo_port_binding(settings, port),
    )
    try:
        probe.start()
    except docker.errors.APIError as exc:
        if _is_port_bind_conflict(exc):
            return False
        raise
    finally:
        with contextlib.suppress(docker.errors.NotFound):
            probe.remove(force=True, v=True)
    return True


def _stage_odoo_conf(container: Any, path: str) -> None:
    """Give the initializer and serving process the same readable config."""
    _copy_file_to_container(
        container,
        path,
        "/etc/odoo",
        archive_name="odoo.conf",
        mode=_CONTAINER_CONF_MODE,
    )


def _run_env_container(
    client: DockerClient,
    settings: Settings,
    port: int | None,
    run_kwargs: dict[str, Any],
    setup_logs: list[str],
    *,
    prestart_conf: str | None = None,
) -> tuple[Any, int | None]:
    """Start Odoo, staging any prestart config again on a loopback retry."""
    while True:
        kwargs = run_kwargs.copy()
        if port is not None:
            kwargs["ports"] = _odoo_port_binding(settings, port)
        loopback = port is not None and settings.routing_mode == "traefik"
        if prestart_conf is None and not loopback:
            return client.containers.run(**kwargs), port

        # Retain the handle so a failed copy or start cannot leave the name
        # or anonymous volumes behind. Only start can trigger a port retry.
        container = client.containers.create(**kwargs)
        started = False
        try:
            if prestart_conf is not None:
                _stage_odoo_conf(container, prestart_conf)
            try:
                container.start()
            except docker.errors.APIError as exc:
                if not loopback or not _is_port_bind_conflict(exc):
                    raise
            else:
                started = True
                return container, port
        finally:
            if not started:
                with contextlib.suppress(docker.errors.NotFound):
                    container.remove(force=True, v=True)

        warning = (
            f"Loopback port {port} became unavailable during startup. "
            "The environment will use its public Traefik URL only."
        )
        logger.warning(warning)
        setup_logs.append(warning)
        port = None


def _rollback_env_port(
    team: TeamSettings, env_name: str, reservation: PortReservation
) -> None:
    try:
        rollback_port(team.port_registry_path, env_name, reservation)
    except OSError:
        logger.exception("Could not roll back the port reservation for '%s'", env_name)


def _set_canonical_web_url(
    client: DockerClient,
    settings: Settings,
    env_db: str,
    pg_user: str,
    url: str,
    *,
    managed_only: bool = False,
) -> None:
    # A frozen value different from our last write belongs to the operator.
    # Use the scoped role and write all three parameters in one statement,
    # before any serving worker can cache them.
    literal = "'" + url.replace("'", "''") + "'"
    # Without a second address, refresh a previously managed URL only. An
    # ordinary port-mode database should retain Odoo's automatic URL policy.
    condition = "config.url = config.managed"
    if not managed_only:
        condition += (
            " OR coalesce(config.freeze, '') = '' OR coalesce(config.url, '') = ''"
        )
    _exec_sql(
        client,
        settings,
        f"""
        WITH config AS (
            SELECT
                max(value) FILTER (WHERE key = 'web.base.url') AS url,
                max(value) FILTER (WHERE key = 'web.base.url.freeze') AS freeze,
                max(value) FILTER (WHERE key = 'oduflow.managed_web_base_url') AS managed
            FROM public.ir_config_parameter
            WHERE key IN ('web.base.url', 'web.base.url.freeze', 'oduflow.managed_web_base_url')
        )
        INSERT INTO public.ir_config_parameter (key, value)
        SELECT setting.key, setting.value
        FROM config CROSS JOIN (VALUES
            ('web.base.url', {literal}),
            ('web.base.url.freeze', 'True'),
            ('oduflow.managed_web_base_url', {literal})
        ) AS setting(key, value)
        WHERE {condition}
        ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value
        """,
        db=env_db,
        user=pg_user,
    )


def _odoo_port_binding(
    settings: Settings, port: int
) -> dict[str, int | tuple[str, int]]:
    if settings.routing_mode == "traefik":
        return {"8069/tcp": ("127.0.0.1", port)}
    return {"8069/tcp": port}


def _configured_odoo_port(container: Any, *, loopback_only: bool = False) -> int | None:
    # HostConfig is also present on a stopped container.
    bindings = container.attrs.get("HostConfig", {}).get("PortBindings") or {}
    for binding in bindings.get("8069/tcp") or []:
        if loopback_only and binding.get("HostIp") != "127.0.0.1":
            continue
        try:
            return int(binding["HostPort"])
        except (KeyError, ValueError, TypeError):
            continue
    return None


def _local_address(port: int | None) -> dict[str, Any]:
    if port is None:
        return {}
    return {"local_port": port, "local_url": f"http://127.0.0.1:{port}"}


def _active_environment_names(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    *,
    exclude_env: str = "",
) -> set[str]:
    active_envs: set[str] = set()
    filters = {
        "label": [
            f"{settings.managed_label}=true",
            f"{settings.team_label}={team.team_id}",
        ]
    }
    for container in client.containers.list(all=True, filters=filters):
        env_name = container.labels.get(settings.branch_label, "")
        if env_name and env_name != exclude_env:
            active_envs.add(env_name)
    return active_envs


def _team_parent_domain(team: TeamSettings) -> str:
    """The domain environment/service hostnames are allocated under: the
    team's base_domain when set, else the parent of the team hostname
    (slots/custom-hostname legacy layout)."""
    if team.base_domain:
        return team.base_domain
    return team_hostname_parent(team.hostname)


@contextlib.contextmanager
def _claim_env_route(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    route_hostname: str,
) -> Iterator[None]:
    if settings.routing_mode != "traefik":
        yield
        return
    with claim_public_hostnames(
        client, settings, team, env_hostname(team, env_name, route_hostname)
    ):
        yield


def _assert_env_hostname_available(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    route_hostname: str,
    *,
    exclude_env: str | None = None,
) -> None:
    """Refuse an environment hostname already claimed elsewhere in the global
    Host() namespace (dashboard hostnames, production domains, static routes,
    other teams' zones, live environment and service containers)."""
    if settings.routing_mode != "traefik":
        return
    from oduflow.domains import assert_public_hostname_free

    fqdn = env_hostname(team, env_name, route_hostname)
    assert_public_hostname_free(
        settings,
        fqdn,
        own_team=team.team_id,
        # update_environment re-runs this while the environment's own
        # container still carries its Host() rule; it must not collide
        # with itself.
        exclude_env=env_name if exclude_env is None else exclude_env,
        purpose=f"the hostname of environment '{env_name}'",
    )


def container_route_host(container: Any) -> str:
    """The FQDN a container's Traefik router rule actually matches, or ''.

    Traefik labels are frozen at container creation, so this — not a recompute
    from current settings — is what an existing environment really answers on.
    It matters after ``base_domain`` is turned on for a team that already has
    environments: ADR 0064 deliberately performs no migration, so those keep
    their old nested hostname until their next ``update_environment``.
    """
    from oduflow.domains import _HOST_RULE_RE

    for key, value in (container.labels or {}).items():
        if key.startswith("traefik.http.routers.") and key.endswith(".rule"):
            found = _HOST_RULE_RE.findall(value)
            if found:
                return str(found[0]).lower()
    return ""


def _environment_hostname_usage(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    *,
    exclude_env: str = "",
) -> tuple[set[str], set[str]]:
    """Return active environment names and their short routing hostnames.

    Both sets come from one container listing: allocation runs on every create
    and update, so a second pass over the same containers would only double the
    Docker round trips.
    """
    active_envs: set[str] = set()
    used_hostnames: set[str] = set()
    from oduflow import production_registry

    suffix = f".{_team_parent_domain(team)}".lower().rstrip(".")

    def include(fqdn: str) -> None:
        fqdn = fqdn.lower().rstrip(".")
        if fqdn.endswith(suffix):
            used_hostnames.add(fqdn[: -len(suffix)])

    for configured_team in settings.teams.values():
        include(configured_team.hostname)
        for record in production_registry.list_productions(configured_team).values():
            include(record.get("domain") or "")
            for domain in record.get("extra_domains") or []:
                include(domain)
    for route in settings.extra_routes:
        include(route.host)
    from oduflow.tunnels.store import reserved_hosts

    for hostname in reserved_hosts(settings):
        include(hostname)
    # Hostnames are global, but only this team's environments consume slots.
    filters = {"label": [f"{settings.managed_label}=true"]}
    for container in client.containers.list(all=True, filters=filters):
        own_team = container.labels.get(settings.team_label) == team.team_id
        env_name = container.labels.get(settings.branch_label, "")
        if own_team and env_name and env_name == exclude_env:
            continue
        for key, value in container.labels.items():
            if not key.startswith("traefik.http.routers.") or not key.endswith(".rule"):
                continue
            for fqdn in re.findall(r"Host\(`([^`]+)`\)", value):
                include(fqdn)
        if own_team and env_name:
            active_envs.add(env_name)
            used_hostnames.add(
                get_env_short_hostname(
                    env_name, container.labels.get(ENV_HOSTNAME_LABEL, "")
                )
            )
    return active_envs, used_hostnames


def _legacy_hostname_is_automatic(
    team: TeamSettings, env_name: str, route_hostname: str
) -> bool:
    """Recognize hostname slots created before source labels were introduced."""
    if not route_hostname:
        return False
    try:
        registered = get_hostname(_hostname_registry_path(team), env_name)
        hostname_prefix, _parent_domain = split_team_hostname(team.hostname)
    except (OSError, ValueError):
        return False
    return registered == route_hostname and bool(
        re.fullmatch(rf"{re.escape(hostname_prefix)}[1-9][0-9]*", route_hostname)
    )


def _reconcile_environment_hostname_for_update(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    labels: dict[str, str],
) -> bool:
    """Apply hostname policy before a recreate; return whether assignment clears."""
    route_hostname = labels.get(ENV_HOSTNAME_LABEL, "")
    source = labels.get(ENV_HOSTNAME_SOURCE_LABEL, "")

    if team.environment_hostname_mode == "slots":
        if route_hostname:
            if not source:
                labels[ENV_HOSTNAME_SOURCE_LABEL] = (
                    HOSTNAME_SOURCE_SLOT
                    if _legacy_hostname_is_automatic(team, env_name, route_hostname)
                    else HOSTNAME_SOURCE_CUSTOM
                )
            return False

        hostname_prefix, _parent_domain = split_team_hostname(team.hostname)
        active_envs, used_hostnames = _environment_hostname_usage(
            client, settings, team, exclude_env=env_name
        )
        labels[ENV_HOSTNAME_LABEL] = allocate_hostname(
            _hostname_registry_path(team),
            env_name,
            team.environment_slots,
            hostname_prefix=hostname_prefix,
            active_envs=active_envs,
            used_hostnames=used_hostnames,
        )
        labels[ENV_HOSTNAME_SOURCE_LABEL] = HOSTNAME_SOURCE_SLOT
        return False

    if route_hostname and (
        source == HOSTNAME_SOURCE_SLOT
        or (
            not source and _legacy_hostname_is_automatic(team, env_name, route_hostname)
        )
    ):
        labels.pop(ENV_HOSTNAME_LABEL, None)
        labels.pop(ENV_HOSTNAME_SOURCE_LABEL, None)
        return True
    if route_hostname and not source:
        labels[ENV_HOSTNAME_SOURCE_LABEL] = HOSTNAME_SOURCE_CUSTOM
    elif not route_hostname:
        labels.pop(ENV_HOSTNAME_SOURCE_LABEL, None)
        try:
            registered = get_hostname(_hostname_registry_path(team), env_name)
        except ValueError:
            return False
        return bool(registered and registered != CAPACITY_RESERVATION)
    return False


def _ensure_system_ready(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str | None = None,
    odoo_image: str = "",
) -> None:
    try:
        db_container = client.containers.get(settings.shared_db_container)
        if db_container.status != "running":
            raise PrerequisiteNotMetError(
                f"{settings.shared_db_container} is not running. System not initialized. Restart Oduflow."
            )
    except docker.errors.NotFound:
        raise PrerequisiteNotMetError(
            f"{settings.shared_db_container} not found. System not initialized. Restart Oduflow."
        )
    if odoo_image:
        require_postgres_for_odoo(client, settings, odoo_image)

    if template_name is not None:
        from oduflow.docker_ops.system_ops import require_template_ready

        require_template_ready(team, template_name)
        tpl_db = get_template_db_name(template_name, team.team_id)
        if not _db_exists(client, settings, tpl_db, require_template=True):
            raise PrerequisiteNotMetError(
                f"Template '{template_name}' has no restored database ('{tpl_db}'). "
                "Restore the template with import-template --refresh before "
                "creating an environment, or explicitly choose template_name='none' "
                "to initialize an empty database."
            )

    if settings.routing_mode == "traefik":
        try:
            t = client.containers.get(settings.traefik_container)
            if t.status != "running":
                raise PrerequisiteNotMetError(
                    f"{settings.traefik_container} is not running. System not initialized. Restart Oduflow."
                )
        except docker.errors.NotFound:
            raise PrerequisiteNotMetError(
                f"{settings.traefik_container} not found. System not initialized. Restart Oduflow."
            )


def _dir_size_mb(path: str) -> float:
    total = 0
    for dirpath, _dirnames, filenames in os.walk(path):
        for f in filenames:
            fp = os.path.join(dirpath, f)
            try:
                total += os.path.getsize(fp)
            except OSError:
                pass
    return total / (1024 * 1024)


def _read_template_metadata(team: TeamSettings, template_name: str) -> dict[str, Any]:
    """Template metadata.json, or an empty dict when it is absent/unreadable."""
    metadata_path = team.get_template_metadata_path(template_name)
    if not os.path.isfile(metadata_path):
        return {}
    try:
        with open(metadata_path) as f:
            loaded: dict[str, Any] = json.load(f)
            return loaded
    except (json.JSONDecodeError, OSError):
        return {}


def _template_code_lineage(
    team: TeamSettings,
    template_name: str | None,
    repo_path: str,
    *,
    current_branch: str = "",
    fetch_missing_history: bool = False,
) -> dict[str, Any]:
    """Drift between this checkout and the commit the template DB came from.

    Advisory only: templates predating provenance (and imported ones, which have
    no commit of ours behind them) yield status ``unknown`` and say nothing.
    """
    empty: dict[str, Any] = {
        "status": "unknown",
        "message": "",
        "modules_to_install": [],
        "modules_to_upgrade": [],
    }
    if template_name is None:
        return empty
    from oduflow import git_analysis, git_ops

    metadata = _read_template_metadata(team, template_name)
    try:
        template_commit = str(metadata.get("source_commit", ""))
        source_branch = str(metadata.get("source_branch", ""))
        if template_commit and fetch_missing_history:
            git_ops.ensure_lineage_history(
                repo_path,
                template_commit,
                current_branch,
                source_branch,
                team.git_credentials_file(),
            )
        return git_analysis.template_lineage(
            repo_path,
            template_commit,
            source_branch,
        )
    except Exception:  # noqa: BLE001 - never fail creation over an advisory check
        logger.warning("Template lineage check failed", exc_info=True)
        return empty


# A dead ``fuse-overlayfs`` daemon leaves its mount table entry behind, and
# every access to the mountpoint then fails with ENOTCONN ("Transport endpoint
# is not connected"). Restarting Oduflow *in Docker* produces this on every
# overlay environment at once: the daemon lives in the container's PID
# namespace and dies with it, while the mount lives in the host's mount
# namespace and survives — it has to live there, because Odoo containers
# bind-mount the merged path and Docker resolves that on the host. Running
# Oduflow directly on the host, the daemon is detached from the Oduflow process
# and a restart leaves it alone; there a mount only goes stale to an OOM kill
# or a full disk.
#
# ``os.path.ismount()`` cannot see this state: it swallows the ENOTCONN from
# its own ``lstat`` and returns False, exactly as for a path that is not
# mounted at all (``os.path.isdir()`` returns False for the same reason). So a
# stale overlay is indistinguishable from an absent one unless we probe the
# mountpoint and look at errno — which is what this module does everywhere it
# needs to know whether an overlay is usable.
_STALE_MOUNT_ERRNOS = frozenset({errno.ENOTCONN, errno.ECONNABORTED})

MOUNT_ALIVE = "alive"
MOUNT_STALE = "stale"
MOUNT_ABSENT = "absent"


def _is_directory_strict(path: str) -> bool:
    """Like ``isdir``, but propagate permission and filesystem I/O errors."""
    try:
        mode = os.stat(path).st_mode
    except FileNotFoundError:
        return False
    return stat.S_ISDIR(mode)


def overlay_mount_state(merged: str) -> str:
    """Liveness of a filestore mountpoint.

    ``MOUNT_ALIVE`` — mounted and serving; ``MOUNT_STALE`` — mounted but its
    daemon is gone (needs detaching and remounting); ``MOUNT_ABSENT`` — no
    overlay mount here, which also covers a copy-mode filestore directory and a
    path that does not exist.
    """
    try:
        os.stat(merged)
    except FileNotFoundError:
        return MOUNT_ABSENT
    except OSError as exc:
        if exc.errno in _STALE_MOUNT_ERRNOS:
            return MOUNT_STALE
        # Permission and I/O failures are not evidence that a mount is absent.
        # Let operational callers fail closed and let the health check surface
        # the probe error instead of reporting a false green.
        raise
    return MOUNT_ALIVE if os.path.ismount(merged) else MOUNT_ABSENT


def overlay_mount_issues(settings: Settings) -> list[dict[str, str]]:
    """Stale or unexpectedly absent workspace overlay mounts.

    A plain filesystem walk with no Docker calls, for the health check — there
    the question is only whether anything needs repair, not what to do about it.
    An existing ``upper`` directory makes an absent mount an error: it contains
    environment-specific deltas that a plain template copy would ignore.
    """
    issues: list[dict[str, str]] = []
    for team in settings.teams.values():
        try:
            entries = list(os.scandir(team.workspaces_dir))
        except FileNotFoundError:
            continue  # team never initialized
        for entry in entries:
            try:
                if not entry.is_dir(follow_symlinks=False):
                    continue
            except FileNotFoundError:
                continue  # workspace disappeared during the health scan
            paths = get_filestore_paths(entry.name, team.workspaces_dir)
            state = overlay_mount_state(paths["merged"])
            expected = _is_directory_strict(paths["upper"])
            if state == MOUNT_STALE or (state == MOUNT_ABSENT and expected):
                issues.append(
                    {
                        "team_id": team.team_id,
                        "env_name": entry.name,
                        "state": state,
                        "path": paths["merged"],
                    }
                )
    return sorted(issues, key=lambda item: (item["team_id"], item["env_name"]))


def stale_overlay_paths(settings: Settings) -> list[str]:
    """Compatibility helper returning only dead-daemon mount paths."""
    return [
        issue["path"]
        for issue in overlay_mount_issues(settings)
        if issue["state"] == MOUNT_STALE
    ]


def _mount_filestore(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    env_db: str,
    odoo_image: str,
    odoo_volumes: dict[str, Any],
    *,
    template_name: str,
    force_overlay: bool = False,
    generation: str = "",
    paths_override: dict[str, str] | None = None,
) -> None:
    from oduflow.template_generations import lower_paths

    template_filestore, metadata_path = lower_paths(
        team, env_name, template_name, generation
    )
    if not template_filestore or not os.path.isdir(template_filestore):
        if force_overlay:
            raise PrerequisiteNotMetError(
                f"Template filestore is missing: {template_filestore}"
            )
        logger.debug(
            "Dump filestore not found at %s, skipping overlay mount", template_filestore
        )
        return

    paths = paths_override or get_filestore_paths(env_name, team.workspaces_dir)
    if force_overlay and not _is_directory_strict(paths["upper"]):
        raise PrerequisiteNotMetError(
            f"Overlay upper layer is missing: {paths['upper']}"
        )

    # Detach a stale mount before anything else, whichever mode we end up in:
    # mounting over it would stack a live overlay on a dead one, and the copy
    # path (like the makedirs/chmod below) would just fail with ENOTCONN.
    if overlay_mount_state(paths["merged"]) == MOUNT_STALE:
        logger.warning(
            "Stale filestore overlay at %s (fuse-overlayfs is gone); detaching",
            paths["merged"],
            extra={"env_name": env_name},
        )
        _unmount_filestore(env_name, team, paths_override=paths)
        _wait_unmounted(paths["merged"])
        if overlay_mount_state(paths["merged"]) != MOUNT_ABSENT:
            raise PrerequisiteNotMetError(
                f"Could not detach stale filestore overlay at {paths['merged']}"
            )

    # Read use_overlay flag from template metadata (avoids slow filestore scan)
    use_overlay = None
    if os.path.isfile(metadata_path):
        try:
            with open(metadata_path) as f:
                metadata = json.load(f)
            use_overlay = metadata.get("use_overlay")
        except (json.JSONDecodeError, OSError):
            pass

    if force_overlay:
        # A stale/live mount plus an existing upper layer proves that this
        # environment is overlay-backed. Recovery must preserve those deltas
        # even if the template's mutable default has since changed to copy.
        use_overlay = True
    elif use_overlay is None:
        # Fallback for old templates without the flag
        size_mb = _dir_size_mb(template_filestore)
        use_overlay = size_mb >= settings.overlay_threshold_mb

    # fuse-overlayfs is a Linux/FUSE binary; it cannot run on macOS. Off Linux,
    # always fall back to a plain filestore copy instead of failing.
    if use_overlay and not sys.platform.startswith("linux"):
        if force_overlay:
            raise PrerequisiteNotMetError(
                "Cannot preserve an overlay filestore on a non-Linux platform"
            )
        logger.info(
            "Non-Linux platform (%s): using filestore copy instead of overlay",
            sys.platform,
        )
        use_overlay = False

    if not use_overlay:
        logger.info("Template use_overlay=False, using copy")
        merged = paths["merged"]
        if os.path.exists(merged):
            shutil.rmtree(merged)
        copy_tenant_tree(template_filestore, merged)
        odoo_uid_gid = get_odoo_uid_gid(client, odoo_image)
        uid_str, gid_str = odoo_uid_gid.split(":")
        chown_recursive(merged, int(uid_str), int(gid_str), client, odoo_image)
        odoo_volumes[merged] = {
            "bind": odoo_filestore_path(env_db),
            "mode": "rw",
        }
        return

    logger.info("Template use_overlay=True, using overlay")
    for d in (paths["upper"], paths["work"], paths["merged"]):
        os.makedirs(d, mode=0o777, exist_ok=True)
        os.chmod(d, 0o777)

    odoo_uid_gid = get_odoo_uid_gid(client, odoo_image)
    uid_str, gid_str = odoo_uid_gid.split(":")
    for d in (paths["upper"], paths["work"], paths["merged"]):
        chown_recursive(d, int(uid_str), int(gid_str), client, odoo_image)

    if not shutil.which("fuse-overlayfs"):
        raise PrerequisiteNotMetError(
            "fuse-overlayfs is not installed. "
            "Install it with: sudo apt install fuse-overlayfs"
        )

    result = subprocess.run(
        [
            "fuse-overlayfs",
            "-o",
            f"lowerdir={template_filestore},upperdir={paths['upper']},workdir={paths['work']},allow_other",
            paths["merged"],
        ],
        capture_output=True,
    )
    if result.returncode != 0:
        error_msg = (
            result.stderr.decode("utf-8", errors="replace").strip()
            if result.stderr
            else ""
        )
        hint = ""
        if "allow_other" in error_msg or "permission" in error_msg.lower():
            hint = (
                " Hint: Oduflow normally runs as root, where 'allow_other' needs "
                "no extra config. If you run it as a non-root user, uncomment "
                "'user_allow_other' in /etc/fuse.conf."
            )
        raise PrerequisiteNotMetError(
            f"Failed to mount filestore overlay: {error_msg}.{hint}"
        )

    deadline = time.monotonic() + 2.0
    while time.monotonic() < deadline:
        if os.path.ismount(paths["merged"]):
            try:
                os.listdir(paths["merged"])
                break
            except OSError:
                pass
        time.sleep(0.05)
    else:
        # A mounted but unreadable overlay must not pass a later start's
        # existing-mount check, including when staging an alternate path.
        _unmount_filestore(env_name, team, paths_override=paths)
        raise PrerequisiteNotMetError(
            f"Filestore overlay mount at {paths['merged']} did not become ready"
        )

    odoo_volumes[paths["merged"]] = {
        "bind": odoo_filestore_path(env_db),
        "mode": "rw",
    }
    logger.info("Filestore overlay mounted", extra={"env_name": env_name})


def _unmount_filestore(
    env_name: str, team: TeamSettings, *, paths_override: dict[str, str] | None = None
) -> None:
    paths = paths_override or get_filestore_paths(env_name, team.workspaces_dir)
    merged = paths["merged"]
    # Deliberately not ``isdir``/``ismount``: both report False for a stale
    # mount, because the stat they rely on fails with ENOTCONN — and that is
    # exactly the mount that most needs detaching.
    if overlay_mount_state(merged) == MOUNT_ABSENT:
        return

    # Prefer a direct, clean ``umount``: Oduflow runs as root, and umount(2) is
    # not mediated by the AppArmor ``fusermount3`` profile shipped on Ubuntu
    # 24.04+ (which otherwise DENIES the setuid ``fusermount`` helper, forcing
    # the lazy fallback). ``fusermount3``/``fusermount`` stay in the chain for
    # unprivileged/rootless deployments where umount(2) needs the helper. Lazy
    # ``umount -l`` is the last resort only — it detaches even a busy mount,
    # which can leave a still-bound container with a broken filestore.
    for cmd in (
        ["umount", merged],
        ["fusermount3", "-u", merged],
        ["fusermount", "-u", merged],
        ["umount", "-l", merged],
    ):
        try:
            subprocess.run(cmd, check=True, capture_output=True)
            logger.info(
                "Filestore overlay unmounted via '%s'",
                " ".join(cmd[:-1]),
                extra={"env_name": env_name},
            )
            return
        except (FileNotFoundError, subprocess.CalledProcessError):
            continue

    logger.warning("Could not unmount filestore overlay at %s", merged)


def _wait_unmounted(merged: str, timeout: float = 3.0) -> None:
    """Poll until ``merged`` is no longer a mount point (best-effort)."""
    deadline = time.time() + timeout
    while time.time() < deadline and overlay_mount_state(merged) != MOUNT_ABSENT:
        time.sleep(0.1)


def _require_unmounted(merged: str) -> None:
    """A best-effort detach must be confirmed before changing the lower layer."""
    _wait_unmounted(merged)
    if overlay_mount_state(merged) != MOUNT_ABSENT:
        raise ConflictError(f"Filestore overlay is still mounted at {merged}.")


class RemountResult:
    """Outcome of :func:`remount_template_overlays`."""

    def __init__(self, affected: list[str], pinned: list[str] | None = None) -> None:
        self.affected = affected
        self.failures: list[tuple[str, str]] = []
        # Environments a scheduled sync pinned to a retained filestore
        # generation: deliberately left on it, never remounted here.
        self.pinned: list[str] = pinned or []


@contextlib.contextmanager
def remount_template_overlays(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    *,
    reset_upper: bool = False,
    exclude_envs: tuple[str, ...] = (),
    before_unmount: Callable[[dict[str, bool]], None] | None = None,
    interrupted: dict[str, bool] | None = None,
) -> Iterator[RemountResult]:
    """Safely mutate a template's lower filestore layer under live overlay envs.

    Non-destructive template update (see issue #2): fuse-overlayfs keeps each
    environment's changes in a separate ``upper`` layer, so we can unmount an
    overlay while preserving its ``upper``/``work`` dirs, swap the read-only
    lower layer (the template filestore), and remount against the new lower with
    the same ``upper`` — keeping the environment's data.

    Usage::

        with remount_template_overlays(client, settings, team, name) as r:
            # ... mutate team.get_template_filestore_path(name) ...
        # r.affected / r.failures now describe what happened

    On enter: for every overlay-mounted environment that uses ``template_name``
    (excluding ``exclude_envs``), stop its Odoo container and unmount the
    overlay, keeping ``upper``/``work``. The caller mutates the template
    filestore inside the ``with`` block. On exit (always — even if the block
    raised, so envs are never left without a lower layer): remount each
    environment against the new lower reusing its preserved ``upper`` (unless
    ``reset_upper=True``) and restart the container if it had been running.

    A publisher may record the running state before the first stop. Recovery
    reuses it for overlays whose mounts disappeared during an interrupted swap.

    Copy-mode environments (``use_overlay=False``) are not mounted, so they are
    skipped — updating the lower layer does not affect their independent copy.
    """
    from oduflow.template_generations import is_pinned

    exclude = set(exclude_envs)
    interrupted = interrupted or {}
    affected: list[dict[str, Any]] = []
    pinned: list[str] = []

    for env in list_environments(settings, team):
        env_name = env["env_name"]
        if env_name in exclude:
            continue
        if env.get("template_name") != template_name:
            continue
        if is_pinned(team, env_name):
            logger.info("Leaving %s on its retained filestore generation", env_name)
            pinned.append(env_name)
            continue
        merged = get_filestore_paths(env_name, team.workspaces_dir)["merged"]
        # Stale mounts are included: they need the very same stop / unmount /
        # remount treatment, and skipping them left them broken and unnoticed.
        if overlay_mount_state(merged) == MOUNT_ABSENT and env_name not in interrupted:
            continue

        container_name = get_resource_name(
            env_name, "odoo", settings.prefix, team.team_id
        )
        image = env.get("odoo_image") or "odoo:19.0"
        was_running = False
        try:
            container = client.containers.get(container_name)
            was_running = container.status == "running"
            if container.image.tags:
                image = container.image.tags[0]
        except docker.errors.NotFound:
            pass

        affected.append(
            {
                "env_name": env_name,
                "container_name": container_name,
                "image": image,
                "env_db": get_db_name(env_name, team.team_id),
                "was_running": interrupted.get(env_name, False) or was_running,
            }
        )

    if before_unmount is not None:
        before_unmount({a["env_name"]: a["was_running"] for a in affected})

    result = RemountResult([a["env_name"] for a in affected], pinned)

    # Stop containers and unmount overlays (keeping upper/work).
    for a in affected:
        try:
            try:
                client.containers.get(a["container_name"]).stop(timeout=10)
            except docker.errors.NotFound:
                pass
            _unmount_filestore(a["env_name"], team)
            _require_unmounted(
                get_filestore_paths(a["env_name"], team.workspaces_dir)["merged"]
            )
            logger.info("Unmounted overlay for env %s", a["env_name"])
        except Exception as exc:  # noqa: BLE001 - best-effort, reported via result
            logger.warning("Could not unmount overlay for %s: %s", a["env_name"], exc)
            result.failures.append((a["env_name"], f"unmount: {exc}"))

    completed = False
    try:
        yield result
        completed = True
    finally:
        for a in affected:
            env_name = a["env_name"]
            paths = get_filestore_paths(env_name, team.workspaces_dir)
            try:
                if overlay_mount_state(paths["merged"]) == MOUNT_ALIVE:
                    # Unmount failed earlier — don't stack a second mount. A
                    # stale mount is not a reason to skip: _mount_filestore
                    # detaches it first.
                    result.failures.append((env_name, "still mounted, skipped remount"))
                else:
                    if reset_upper and completed:
                        for key in ("upper", "work"):
                            d = paths[key]
                            if os.path.isdir(d):
                                shutil.rmtree(d)
                                os.makedirs(d, mode=0o777, exist_ok=True)
                    _mount_filestore(
                        client,
                        settings,
                        team,
                        env_name,
                        a["env_db"],
                        a["image"],
                        {},
                        template_name=template_name,
                        force_overlay=True,
                    )
                    logger.info("Remounted overlay for env %s", env_name)
                if a["was_running"]:
                    try:
                        client.containers.get(a["container_name"]).start()
                    except docker.errors.NotFound:
                        pass
                    except docker.errors.APIError as exc:
                        result.failures.append((env_name, f"restart: {exc}"))
                        logger.warning(
                            "Could not restart %s after remount: %s", env_name, exc
                        )
            except Exception as exc:  # noqa: BLE001 - best-effort, reported via result
                logger.warning("Could not remount overlay for %s: %s", env_name, exc)
                result.failures.append((env_name, f"remount: {exc}"))


def reconcile_overlay_mounts(settings: Settings) -> list[dict[str, Any]]:
    """Repair stale or unexpectedly absent filestore overlays.

    Run on every server start. When Oduflow itself runs in Docker this is the
    normal case rather than an exception (see :func:`overlay_mount_state`), and
    until this existed every overlay environment came back from a restart with
    a filestore that raised ENOTCONN on first access — with nothing in Oduflow
    noticing, reporting or repairing it.

    Each affected environment is stopped, detached when needed, remounted
    against its template's lower layer keeping its own ``upper`` deltas, and
    started again if it had been running. The container restart is required
    rather than incidental: a running container's bind mount still points at
    the dead mount, so remounting on the host alone would not reach it.

    Best-effort per environment — a failure is logged and reported, never
    raised, so one broken environment cannot keep the server from starting.
    Returns one record per environment that needed attention.
    """
    results: list[dict[str, Any]] = []
    client = get_client()
    locks = LockManager(
        os.path.join(settings.base_data_dir, ".locks")
        if settings.base_data_dir
        else None
    )
    busy: list[TeamSettings] = []
    for team in settings.teams.values():
        try:
            locks.acquire_team(team.team_id, operation="reconcile_overlays")
        except BusyError:
            busy.append(team)
            continue
        try:
            _reconcile_team_overlays(settings, team, client, results)
        finally:
            locks.release_team(team.team_id)
    if busy:
        # Another process (a scheduled template sync) holds these teams. This
        # pass runs only at startup, so skipping them would leave their stale
        # filestores broken until the next restart: repair once they are free.
        logger.info(
            "Overlay reconciliation deferred for busy teams: %s",
            ", ".join(team.team_id for team in busy),
        )
        threading.Thread(
            target=_reconcile_when_free,
            args=(settings, busy, locks),
            name="oduflow-overlay-reconcile",
            daemon=True,
        ).start()
    return results


# How often the deferred startup reconciliation retries a busy team.
_RECONCILE_RETRY_POLL = 5.0


def _reconcile_when_free(
    settings: Settings, teams: list[TeamSettings], locks: LockManager
) -> None:
    client = get_client()
    for team in teams:
        while True:
            try:
                locks.acquire_team_blocking(
                    team.team_id,
                    3600,
                    operation="reconcile_overlays",
                    poll=_RECONCILE_RETRY_POLL,
                )
                break
            except BusyError:
                continue
        results: list[dict[str, Any]] = []
        try:
            _reconcile_team_overlays(settings, team, client, results)
        except Exception:  # noqa: BLE001 - a background repair must not die loudly
            logger.warning(
                "[team.%s] Deferred overlay reconciliation failed",
                team.team_id,
                exc_info=True,
            )
        finally:
            locks.release_team(team.team_id)
        if results:
            logger.warning(
                "[team.%s] Deferred overlay reconciliation: %d repaired, %d need attention",
                team.team_id,
                sum(1 for r in results if r["repaired"]),
                sum(1 for r in results if not r["repaired"]),
            )


def _reconcile_team_overlays(
    settings: Settings,
    team: TeamSettings,
    client: DockerClient,
    results: list[dict[str, Any]],
) -> None:
    """One team's pass of :func:`reconcile_overlay_mounts`, under its team lock."""
    from oduflow.template_generations import require_no_recovery

    try:
        envs = list_environments(settings, team)
    except Exception as exc:  # noqa: BLE001 - startup must survive this
        logger.warning(
            "[team.%s] Could not list environments to reconcile overlays: %s",
            team.team_id,
            exc,
        )
        return

    for env in envs:
        env_name = env["env_name"]
        paths = get_filestore_paths(env_name, team.workspaces_dir)
        record: dict[str, Any] = {
            "team_id": team.team_id,
            "env_name": env_name,
            "repaired": False,
            "detail": "",
        }
        try:
            require_no_recovery(team, env_name)
            mount_state = overlay_mount_state(paths["merged"])
            has_overlay_upper = _is_directory_strict(paths["upper"])
        except (OSError, PrerequisiteNotMetError) as exc:
            record["detail"] = f"mount probe failed: {exc}"
            logger.error(
                "Could not inspect filestore overlay for %s: %s", env_name, exc
            )
            results.append(record)
            continue
        if mount_state != MOUNT_STALE and not (
            mount_state == MOUNT_ABSENT and has_overlay_upper
        ):
            continue
        if not has_overlay_upper:
            record["detail"] = "overlay upper layer is missing"
            logger.error(
                "Broken filestore overlay for %s has no upper layer at %s; "
                "leaving the mount alone for manual recovery",
                env_name,
                paths["upper"],
            )
            results.append(record)
            continue

        template_name = env.get("template_name") or ""
        if not template_name or template_name == "none":
            # Without a template there is no lower layer to remount against,
            # and only an operator can decide what to restore this from.
            record["detail"] = "no template to remount against"
            logger.error(
                "Broken filestore overlay for %s has no template: %s needs "
                "manual recovery",
                env_name,
                paths["merged"],
            )
            results.append(record)
            continue

        # _mount_filestore returns quietly when the lower layer is gone, so
        # check it here — before detaching anything. Otherwise this pass
        # would unmount the environment and report a repair it never made.
        from oduflow.template_generations import lower_paths

        try:
            template_filestore, _ = lower_paths(team, env_name, template_name)
        except (OSError, PrerequisiteNotMetError) as exc:
            record["detail"] = f"lower layer lookup failed: {exc}"
            logger.error(
                "Could not resolve the filestore lower layer for %s: %s",
                env_name,
                exc,
            )
            results.append(record)
            continue
        if not template_filestore or not os.path.isdir(template_filestore):
            record["detail"] = f"template filestore missing: {template_filestore}"
            logger.error(
                "Broken filestore overlay for %s: template '%s' has no "
                "filestore at %s; leaving the mount alone for manual recovery",
                env_name,
                template_name,
                template_filestore,
            )
            results.append(record)
            continue

        logger.warning(
            "[team.%s] Broken filestore overlay for %s (%s); repairing",
            team.team_id,
            env_name,
            mount_state,
        )
        container_name = get_resource_name(
            env_name, "odoo", settings.prefix, team.team_id
        )
        image = env.get("odoo_image") or "odoo:19.0"
        was_running = False
        container = None
        try:
            container = client.containers.get(container_name)
            was_running = container.status == "running"
            if container.image.tags:
                image = container.image.tags[0]
        except docker.errors.NotFound:
            pass
        except Exception as exc:  # noqa: BLE001 - fail closed per environment
            record["detail"] = f"container lookup failed: {exc}"
            logger.error("Could not inspect %s: %s", container_name, exc)
            results.append(record)
            continue

        if container is not None:
            status = container.status
            if status == "running":
                try:
                    container.stop(timeout=10)
                    container.reload()
                except Exception as exc:  # noqa: BLE001 - fail closed
                    record["detail"] = f"stop failed: {exc}"
                    logger.error("Could not stop %s: %s", container_name, exc)
                    results.append(record)
                    continue
                if container.status == "running":
                    record["detail"] = "stop failed: container is still running"
                    logger.error("Container %s is still running", container_name)
                    results.append(record)
                    continue
            elif status not in {"created", "exited", "dead"}:
                record["detail"] = f"unsafe container state: {status}"
                logger.error(
                    "Will not detach overlay while %s is %s",
                    container_name,
                    status,
                )
                results.append(record)
                continue

        try:
            _unmount_filestore(env_name, team)
            _wait_unmounted(paths["merged"])
            if overlay_mount_state(paths["merged"]) != MOUNT_ABSENT:
                raise PrerequisiteNotMetError("mount did not detach")
            _mount_filestore(
                client,
                settings,
                team,
                env_name,
                get_db_name(env_name, team.team_id),
                image,
                {},
                template_name=template_name,
                force_overlay=True,
            )
            state = overlay_mount_state(paths["merged"])
            if state != MOUNT_ALIVE:
                raise PrerequisiteNotMetError(
                    f"remount did not become live (state: {state})"
                )
        except Exception as exc:  # noqa: BLE001 - never block startup
            record["detail"] = str(exc)
            logger.error("Could not repair filestore overlay for %s: %s", env_name, exc)
            # Do not restart against an absent or unverified filestore.
            results.append(record)
            continue

        if was_running and container is not None:
            try:
                container.start()
                container.reload()
                if container.status != "running":
                    raise RuntimeError(
                        f"container status after start is {container.status}"
                    )
            except Exception as exc:  # noqa: BLE001 - best-effort
                record["detail"] = f"restart failed: {exc}"
                logger.error("Could not restart %s: %s", container_name, exc)
                results.append(record)
                continue

        record["repaired"] = True
        logger.warning(
            "Remounted filestore overlay for %s (upper deltas kept)",
            env_name,
        )
        results.append(record)


# A Debian package name, optionally architecture-qualified (``libc6:i386``)
# and pinned to a version or a release. Each whitespace-separated package
# in .oduflow/apt_packages.txt becomes an apt-get argument, so validate
# each one to keep options out of the command line.
_APT_PACKAGE_RE = re.compile(
    r"^[a-z0-9][a-z0-9+.-]*(:[a-z0-9][a-z0-9-]*)?"
    r"(=[A-Za-z0-9.+:~-]+|/[a-z0-9.-]+)?$"
)


def add_repo_git_mount(
    volumes: dict[str, dict[str, str]], repo_path: str, container_base: str
) -> None:
    """Shadow the checkout's ``.git`` with a read-only mount of itself.

    The checkout is bind-mounted read-write so the code in it can be edited
    from inside the container, and that mount carries ``.git`` with it. But
    Oduflow runs ``git`` in this very directory **on the host**, as the
    account it was started with (root by default): pull, fetch,
    ``reset --hard``, ``checkout`` (which runs the repository's hooks),
    ``rev-parse`` and ``archive`` for an image build. Git honours the
    repository's own ``config`` and ``hooks/``, and both have plenty of ways
    to name a program to execute — ``core.fsmonitor``,
    ``credential.helper = !cmd``, an ``ext::`` remote, a ``filter`` smudge
    command, any file under ``hooks/``. A tenant who is root in its own
    container could write them, and the next pull ran them on the host with
    every team's data, the Docker socket and oduflow.toml in reach.

    Mounting the same directory read-only over the writable one takes that
    away without taking away the point of the mount: the working tree stays
    writable, only the metadata is frozen, and a mount point cannot be
    unlinked from inside the container. Oduflow's own git keeps working, since
    the host writes the real directory, not the mount.

    Nothing legitimate loses: Oduflow never runs git inside this container,
    the coding agent works in its own full clone (``/workspace/<slug>``), and
    this checkout carries no git credentials, so only purely local commands
    could ever have worked here — in a tree the next pull resets with
    ``reset --hard`` anyway.

    No-op when there is no ``.git`` directory (a live-mounted path that is not
    a checkout), so Docker is never asked to create one.
    """
    git_dir = os.path.join(repo_path, ".git")
    if os.path.isdir(git_dir):
        volumes[git_dir] = {"bind": f"{container_base}/.git", "mode": "ro"}


def backfill_repo_git_mount(volumes: dict[str, dict[str, str]]) -> None:
    """Add :func:`add_repo_git_mount` to binds carried over from a container.

    ``update_environment`` rebuilds the container from the *old* one's bind
    list rather than from scratch, so an environment created before the
    read-only ``.git`` shadow existed would carry a writable ``.git`` into
    every new container it ever gets — while the host keeps running git in
    that checkout on each pull. Update is the operation an existing
    environment actually receives, so the mount is backfilled here; create and
    recreate build the set themselves.
    """
    for source in [
        source
        for source, spec in volumes.items()
        if spec.get("bind") == "/mnt/extra-addons"
    ]:
        add_repo_git_mount(volumes, source, "/mnt/extra-addons")


def _install_apt_packages(container: Any, repo_path: str) -> str:
    """Install apt packages. Returns a human-readable log of what happened."""
    apt_file = os.path.join(repo_path, ".oduflow", "apt_packages.txt")
    if not os.path.isfile(apt_file):
        logger.debug("No .oduflow/apt_packages.txt in repo, skipping apt install")
        return ""

    # The file comes out of a checkout the tenant can write, and what it holds
    # is echoed back in this function's return value, so a link out of the
    # checkout would read any file the host account can and hand it over.
    try:
        content = read_tenant_file(apt_file, repo_path)
    except TenantPathError as exc:
        warning = f"[APT] WARNING: .oduflow/apt_packages.txt skipped: {exc}"
        logger.warning(warning)
        return warning

    packages = [
        package
        for line in content.splitlines()
        if not line.lstrip().startswith("#")
        for package in line.split()
    ]
    if not packages:
        return ""

    rejected = [pkg for pkg in packages if not _APT_PACKAGE_RE.match(pkg)]
    if rejected:
        warning = (
            "[APT] WARNING: .oduflow/apt_packages.txt skipped: "
            f"not package names: {', '.join(rejected[:5])}"
        )
        logger.warning(warning)
        return warning

    logger.info("Updating apt and installing packages: %s", " ".join(packages))
    exit_code, output = execute(container, "apt-get update", user="root", seconds=1800)
    output_str = _decode_exec_output(output)
    if exit_code != 0:
        logger.warning("apt-get update failed (exit %d): %s", exit_code, output_str)
        return f"[APT] apt-get update FAILED (exit {exit_code}): {output_str}"

    cmd = "apt-get install -y " + " ".join(packages)
    exit_code, output = execute(container, cmd, user="root", seconds=1800)
    output_str = _decode_exec_output(output)
    if exit_code != 0:
        logger.warning("apt install failed (exit %d): %s", exit_code, output_str)
        return f"[APT] install FAILED (exit {exit_code}): {output_str}"
    else:
        logger.info("apt packages installed")
        return f"[APT] Installed: {' '.join(packages)}"


def _ensure_user_site_packages(container: Any) -> None:
    """Create the user site-packages directory for the odoo user and fix ownership.

    This allows ``pip install --user`` to work inside containers where
    ``/var/lib/odoo/.local`` may not exist or may be owned by root.

    Only the pip target dirs are chowned, never recursively into
    ``.local/share``: the Odoo filestore is bind-mounted at
    ``.local/share/Odoo/filestore/<db>`` from an overlay's read-only lower
    layer, so ``chown -R /var/lib/odoo/.local`` would change ownership on every
    filestore file and force fuse-overlayfs to copy the entire template
    filestore up into this environment's upper layer — defeating the overlay
    (each env would duplicate the full filestore instead of sharing the
    template's lower layer).
    """
    execute(
        container,
        "mkdir -p /var/lib/odoo/.local/lib /var/lib/odoo/.local/bin",
        user="root",
    )
    # Non-recursive on .local so .local/share (the bind-mounted filestore) is
    # never touched; recursive only on the pip dirs, which never hold it.
    execute(
        container,
        "chown odoo:odoo /var/lib/odoo/.local",
        user="root",
    )
    execute(
        container,
        "chown -R odoo:odoo /var/lib/odoo/.local/lib /var/lib/odoo/.local/bin",
        user="root",
    )
    logger.debug("Ensured pip user dirs under /var/lib/odoo/.local are owned by odoo")


def _install_pip_requirements(
    container: Any,
    repo_path: str,
    *,
    restart: bool = True,
    container_base: str = "/mnt/extra-addons",
) -> tuple[bool, str]:
    """Install pip requirements from repo.

    Returns (installed, log) — *installed* is True when packages were
    installed, *log* is a human-readable summary of what happened.

    When *restart* is False the caller is responsible for restarting the
    container after all setup steps are done.

    ``container_base`` is where *repo_path* is mounted inside the container:
    ``/mnt/extra-addons`` for the main repo, ``/mnt/extra-addons-{name}`` for
    an extra-addons checkout.
    """
    # Prefer .oduflow/requirements.txt; fall back to the repo root for
    # compatibility with conventions used elsewhere (e.g. odoo.sh).
    oduflow_req = os.path.join(repo_path, ".oduflow", "requirements.txt")
    root_req = os.path.join(repo_path, "requirements.txt")
    if os.path.isfile(oduflow_req):
        container_req = f"{container_base}/.oduflow/requirements.txt"
    elif os.path.isfile(root_req):
        container_req = f"{container_base}/requirements.txt"
    else:
        logger.debug("No requirements.txt in repo, skipping pip install")
        return False, ""

    # Ensure the odoo user can write to its local site-packages
    _ensure_user_site_packages(container)

    cmd = f"pip3 install --user --break-system-packages -r {container_req}"
    logger.info("Installing pip requirements from %s", container_req)
    exit_code, output = execute(container, cmd, user="odoo", seconds=1800)
    output_str = _decode_exec_output(output)
    if exit_code != 0 and "no such option" in output_str.lower():
        logger.info("--break-system-packages not supported, retrying without it")
        cmd = f"pip3 install --user -r {container_req}"
        exit_code, output = execute(container, cmd, user="odoo", seconds=1800)
        output_str = _decode_exec_output(output)
    if exit_code != 0:
        logger.warning("pip install failed (exit %d): %s", exit_code, output_str)
        return False, f"[PIP] install FAILED (exit {exit_code}):\n{output_str}"
    else:
        logger.info("pip requirements installed")
        if restart:
            container.restart()
            logger.info("Container restarted after pip install")
        return True, f"[PIP] Requirements installed successfully:\n{output_str}"


def _environment_dependency_paths(
    container: Any, repo_path: str, extra_addons: dict[str, str]
) -> list[tuple[str, str]]:
    """List the main repo and extra checkouts actually mounted in a container."""
    paths = [(repo_path, "/mnt/extra-addons")]
    sources = _extra_checkout_sources(container, iter(extra_addons))
    paths.extend(
        (sources[name], f"/mnt/extra-addons-{name}")
        for name in extra_addons
        if sources.get(name)
    )
    return paths


def _install_repo_dependencies(
    container: Any, dep_paths: list[tuple[str, str]]
) -> tuple[int, bool, list[str]]:
    """Install apt + pip dependencies for each ``(host_path, container_base)``.

    The main repo comes first, then extra-addons checkouts, apt before pip
    within each repo (same order as before extra-repo deps existed). Never
    restarts — callers restart once after all setup steps.

    Returns ``(exit_code, pip_installed_any, logs)`` where *exit_code* is 1 if
    any apt or pip step failed.
    """
    exit_code = 0
    pip_installed_any = False
    logs: list[str] = []
    for host_path, container_base in dep_paths:
        apt_log = _install_apt_packages(container, host_path)
        if apt_log:
            logs.append(apt_log)
            if "FAILED" in apt_log:
                exit_code = 1
        installed, pip_log = _install_pip_requirements(
            container, host_path, restart=False, container_base=container_base
        )
        pip_installed_any = pip_installed_any or installed
        if pip_log:
            logs.append(pip_log)
            if not installed:  # log present but not installed => FAILED
                exit_code = 1
    return exit_code, pip_installed_any, logs


def _decode_exec_output(output: Any) -> str:
    """Text of Docker exec output, never raising on odd bytes.

    Odoo's own output is UTF-8, but a traceback can quote bytes from a module's
    data files or a third-party library's log, and a strict decode would then
    raise over the :class:`ExternalCommandError` that carries the real failure.
    """
    if isinstance(output, bytes):
        return output.decode("utf-8", errors="replace")
    return str(output)


def _odoo_registry_probe(env_db: str, *, accept_http_errors: bool = False) -> list[str]:
    """Build an in-container probe that forces the target registry to load.

    With *accept_http_errors* any HTTP response counts, error statuses
    included: the request for ``env_db`` was served, so the registry for it
    was at least set up, even if serving the page then failed.
    """
    answered = (
        [
            "except urllib.error.HTTPError:",
            "    sys.exit(0)",
        ]
        if accept_http_errors
        else []
    )
    script = "\n".join(
        [
            "import http.cookiejar",
            "import signal",
            "import sys",
            "import urllib.error",
            "import urllib.parse",
            "import urllib.request",
            f"db = {env_db!r}",
            "jar = http.cookiejar.CookieJar()",
            "opener = urllib.request.build_opener(",
            "    urllib.request.HTTPCookieProcessor(jar)",
            ")",
            "url = 'http://127.0.0.1:8069/web/login?' + urllib.parse.urlencode({'db': db})",
            "try:",
            # urllib resets socket timeouts on redirects. One real-time timer
            # bounds the whole login, including database selection.
            "    signal.signal(signal.SIGALRM, lambda *_: sys.exit(124))",
            "    signal.setitimer(signal.ITIMER_REAL, float(sys.argv[1]))",
            "    response = opener.open(url, timeout=None)",
            "    if response.status != 200:",
            "        raise RuntimeError(f'HTTP {response.status}')",
            *answered,
            "except Exception as exc:",
            "    print(f'{type(exc).__name__}: {exc}', file=sys.stderr)",
            "    sys.exit(1)",
        ]
    )
    return ["python3", "-c", script]


@dataclass(frozen=True)
class _OdooReadinessResult:
    ready: bool
    elapsed_seconds: float
    attempts: int
    timeout_seconds: int
    last_error: str = ""


def _wait_for_container_odoo_ready(
    container: Any,
    env_db: str,
    timeout: int = 120,
    *,
    accept_http_errors: bool = False,
) -> _OdooReadinessResult:
    """Wait until the serving Odoo process has finished registry startup.

    The probe runs inside the container so readiness does not depend on public
    DNS, TLS, Traefik, or a published host port. It requests ``/web/login`` with
    a cookie-aware opener: Odoo's first response selects ``env_db`` and the
    redirected request must pass through that database's registry. A secondary
    Odoo command must not start before this succeeds: on cloned Odoo 15
    databases both processes can otherwise race while re-creating the registry
    signaling sequences. ``/web/health`` is not sufficient here because it is
    database-independent and can respond before registry preloading completes.

    *accept_http_errors* relaxes "ready" to "answered": an HTTP 500 for
    ``env_db`` still means the serving process set up that registry's
    signaling. Only the pre-readiness template upgrade uses it — the one
    secondary command that has to run while the page cannot render yet.
    """
    probe = _odoo_registry_probe(env_db, accept_http_errors=accept_http_errors)
    started = time.monotonic()
    deadline = started + timeout
    attempts = 0
    last_error = "readiness probe has not run"
    next_progress_log = 30.0
    now = started
    while now < deadline:
        remaining = deadline - now
        attempts += 1
        try:
            # Give Docker a little extra time to start Python and drain output.
            exit_code, output = execute(
                container,
                [*probe, str(remaining)],
                seconds=math.ceil(remaining) + 2,
                limit=64 * 1024,
            )
            output_str = (
                output.decode("utf-8", errors="replace")
                if isinstance(output, bytes)
                else str(output)
            ).strip()
            if exit_code == 0:
                return _OdooReadinessResult(
                    ready=True,
                    elapsed_seconds=round(time.monotonic() - started, 1),
                    attempts=attempts,
                    timeout_seconds=timeout,
                )
            # Odoo keeps serving an abandoned request. Retrying after a
            # timeout can exhaust its connection pool during a cold start.
            if exit_code == 124:
                last_error = output_str or "registry probe timed out (exit 124)"
                now = time.monotonic()
                break
            # Before the deadline, 137 is not our timeout: the container died
            # or restarted under the probe. The deadline check below still
            # ends the wait when the outer timeout killed it.
            last_error = output_str or (
                "registry probe was killed (exit 137)"
                if exit_code == 137
                else f"probe exited with code {exit_code}"
            )
        except (docker.errors.APIError, FlowError) as exc:
            # Restarting containers and exhausted I/O slots can reject execs.
            # execute() reports its own timeout only after our deadline.
            last_error = f"Docker exec failed: {exc}"
        now = time.monotonic()
        elapsed = now - started
        if now >= deadline:
            break
        if elapsed >= next_progress_log:
            logger.info(
                "Still waiting for serving Odoo registry for '%s' after %.0f seconds: %s",
                env_db,
                elapsed,
                last_error[-500:],
            )
            # One probe can outlast several intervals.
            next_progress_log = elapsed + 30.0
        time.sleep(min(2, deadline - now))
        now = time.monotonic()

    return _OdooReadinessResult(
        ready=False,
        elapsed_seconds=round(now - started, 1),
        attempts=attempts,
        timeout_seconds=timeout,
        last_error=last_error[-2000:],
    )


def _recent_container_logs(container: Any, tail: int = 200) -> str:
    """Return a bounded log tail without masking the readiness failure."""
    try:
        output = bounded_logs(container, tail=tail, stdout=True, stderr=True)
    except Exception as exc:
        return f"Could not read container logs: {exc}"
    output_str = (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    ).strip()
    return output_str[-20_000:] or "(container produced no logs)"


def _readiness_error(
    container: Any,
    env_db: str,
    result: _OdooReadinessResult,
    *,
    action: str,
) -> PrerequisiteNotMetError:
    logs = _recent_container_logs(container)
    return PrerequisiteNotMetError(
        f"{action}: serving Odoo did not load registry for database '{env_db}' "
        f"within {result.timeout_seconds} seconds ({result.attempts} probes). "
        f"Last readiness error: {result.last_error}\n\n"
        f"Recent Odoo container logs:\n{logs}"
    )


def _template_module_upgrades(
    client: DockerClient,
    settings: Settings,
    env_db: str,
    odoo_volumes: dict[str, Any],
    odoo_conf_path: str | None,
    env_name: str,
    *,
    db_user: str,
) -> tuple[dict[str, tuple[str, str]], str | None]:
    """Installed modules whose checkout manifest is newer than the cloned DB.

    The database is a template's content, so it is read as *db_user*, the
    environment's own role, not as the superuser: ``ir_module_module`` may be
    a view over a function the template's dump defined.

    Compares ``ir_module_module.latest_version`` with the manifests the
    serving Odoo will load: the generated odoo.conf's addons_path, mapped back
    to host paths through the container mounts. Returns ``({name: (installed,
    checkout)}, failure_reason)``.

    Best-effort: a failed check upgrades nothing, so creation continues as it
    did before this check existed. But skipping it silently would leave only
    the generic readiness timeout to explain a broken environment, so the
    reason is returned for the caller to report.
    """
    from oduflow import module_versions

    try:
        raw = _exec_sql(
            client,
            settings,
            "SELECT COALESCE(json_object_agg(name, latest_version), '{}'::json)::text "
            "FROM ir_module_module WHERE state = 'installed';",
            db=env_db,
            user=db_user,
        )
        installed = json.loads(raw or "{}")
        # Without a generated conf the image's own odoo.conf applies, which
        # points at the repository mount only.
        addons_path = (
            module_versions.addons_path_from_conf(odoo_conf_path)
            if odoo_conf_path
            else ["/mnt/extra-addons"]
        )
        mounts = {spec["bind"]: host for host, spec in odoo_volumes.items()}
        available = module_versions.checkout_module_versions(
            module_versions.host_addons_dirs(addons_path, mounts),
            roots=list(mounts.values()),
        )
        return module_versions.modules_newer_than_installed(installed, available), None
    except Exception as exc:  # noqa: BLE001 - never fail creation over the check
        logger.warning(
            "Template module version check failed",
            exc_info=True,
            extra={"env_name": env_name},
        )
        return {}, f"{type(exc).__name__}: {exc}"


def _upgrade_template_modules(
    container: Any,
    env_db: str,
    upgrades: dict[str, tuple[str, str]],
    env_name: str,
) -> str:
    """Upgrade modules whose checkout is newer than the template database.

    A plain start loads these modules' current models against the template's
    old tables, so ``/web/login`` fails with ``column ... does not exist``
    until ``-u`` adds the columns. The upgrade runs inside the serving
    container, where the generated odoo.conf and the repository's pip/apt
    packages are already in place — the same way ``pull_and_apply`` upgrades.
    It cannot wait for full readiness (that is what it fixes), so it waits for
    Odoo to answer at all, which already rules out the signaling race.
    """
    from oduflow.docker_ops.odoo_ops import _validate_module_names

    modules = sorted(upgrades)
    _validate_module_names(modules)
    modules_str = ",".join(modules)
    readiness = _wait_for_container_odoo_ready(
        container, env_db, accept_http_errors=True
    )
    if not readiness.ready:
        raise _readiness_error(
            container,
            env_db,
            readiness,
            action=f"Upgrade of template modules {modules_str} was not attempted",
        )

    logger.info(
        "Upgrading modules newer than the template database: %s",
        modules_str,
        extra={"env_name": env_name},
    )
    upgrade_cmd = (
        f"/entrypoint.sh odoo -d {env_db} -u {modules_str} --stop-after-init --no-http"
    )
    exit_code, output = execute(container, upgrade_cmd, seconds=3610, keep_tail=True)
    output_str = _decode_exec_output(output)
    if exit_code != 0:
        logger.error(
            "Template module upgrade failed (exit %d): %s",
            exit_code,
            output_str,
            extra={"env_name": env_name},
        )
        raise ExternalCommandError(upgrade_cmd, exit_code, output_str[-20_000:])
    details = ", ".join(
        f"{name} {installed} -> {checkout}"
        for name, (installed, checkout) in sorted(upgrades.items())
    )
    return (
        f"[TEMPLATE-UPGRADE] odoo -u {modules_str} completed successfully "
        f"(newer than the template: {details})"
    )


def _auto_install_modules(
    container: Any,
    settings: Settings,
    team: TeamSettings,
    env_db: str,
    modules: list[str],
    env_name: str,
) -> str:
    """Install modules after the serving registry is ready and return its log."""
    from oduflow.docker_ops.odoo_ops import (
        _require_installed_modules,
        _validate_module_names,
    )

    _validate_module_names(modules)
    modules_str = ",".join(modules)
    logger.info(
        "Waiting for serving Odoo before auto-installing modules",
        extra={"env_name": env_name},
    )
    readiness = _wait_for_container_odoo_ready(container, env_db)
    if not readiness.ready:
        error = _readiness_error(
            container,
            env_db,
            readiness,
            action=f"Auto-install of modules {modules_str} was not attempted",
        )
        logger.error(str(error), extra={"env_name": env_name})
        raise error

    install_cmd = (
        f"/entrypoint.sh odoo -d {env_db} -i {modules_str} --stop-after-init --no-http"
    )
    exit_code, output = execute(container, install_cmd, seconds=3610, keep_tail=True)
    output_str = _decode_exec_output(output)
    if exit_code != 0:
        logger.error(
            "Auto-install modules failed (exit %d): %s",
            exit_code,
            output_str,
            extra={"env_name": env_name},
        )
        raise ExternalCommandError(install_cmd, exit_code, output_str[-20_000:])
    _require_installed_modules(settings, team, env_name, tuple(modules))
    return f"[AUTO-INSTALL] odoo -i {modules_str} completed successfully"


def _configure_serving_environment(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    container: Any,
    repo_path: str,
    env_db: str,
    env_name: str,
    template_name: str | None,
    sanitize: bool,
    auto_install_modules: list[str] | None,
    odoo_conf_to_copy: str | None,
    extra_mount_paths: list[tuple[str, str]] | None = None,
    template_upgrades: dict[str, tuple[str, str]] | None = None,
    *,
    conf_preloaded: bool = False,
) -> list[str]:
    """Run required post-start setup before the environment is declared ready.

    *template_upgrades* are installed modules whose checkout is newer than the
    template database (see :func:`_template_module_upgrades`).
    """
    setup_logs: list[str] = []
    if odoo_conf_to_copy and not conf_preloaded:
        _copy_file_to_container(container, odoo_conf_to_copy, "/etc/odoo")

    dep_paths = [(repo_path, "/mnt/extra-addons")] + list(extra_mount_paths or [])
    dep_status, pip_installed, dep_logs = _install_repo_dependencies(
        container, dep_paths
    )
    if dep_status:
        raise ExternalCommandError(
            "install environment dependencies", dep_status, "\n".join(dep_logs)
        )
    setup_logs.extend(dep_logs)

    # A live checkout can gain dependencies between the preflight and start.
    # Always reload a late config or package install (including apt alone).
    if not conf_preloaded or pip_installed or dep_logs:
        container.restart()
    if template_upgrades:
        # Before the strict gate: until these upgrades add the new columns, the
        # serving registry cannot render /web/login and the gate would only
        # time out on HTTP 500 and roll the environment back.
        setup_logs.append(
            _upgrade_template_modules(container, env_db, template_upgrades, env_name)
        )
        # The serving process still holds the pre-upgrade registry.
        container.restart()
    logger.info(
        "Waiting for serving Odoo after configuration",
        extra={"env_name": env_name},
    )
    readiness = _wait_for_container_odoo_ready(container, env_db)
    if not readiness.ready:
        raise _readiness_error(
            container,
            env_db,
            readiness,
            action="Environment setup did not complete",
        )

    # Install first so neutralization includes SQL shipped by the new modules.
    if auto_install_modules:
        modules_str = ",".join(auto_install_modules)
        logger.info(
            "Auto-installing modules: %s",
            modules_str,
            extra={"env_name": env_name},
        )
        setup_logs.append(
            _auto_install_modules(
                container,
                settings,
                team,
                env_db,
                auto_install_modules,
                env_name,
            )
        )

    if sanitize and template_name is not None:
        from oduflow.sanitizer import neutralize_environment, sanitize_environment

        setup_logs.extend(neutralize_environment(client, settings, team, env_name))
        setup_logs.extend(sanitize_environment(client, settings, team, env_name))

    if auto_install_modules:
        # Reload only after sanitization has disabled the newly-installed
        # modules' crons and external credentials.
        container.restart()
        logger.info(
            "Waiting for serving Odoo after auto-install setup",
            extra={"env_name": env_name},
        )
        readiness = _wait_for_container_odoo_ready(container, env_db)
        if not readiness.ready:
            raise _readiness_error(
                container,
                env_db,
                readiness,
                action="Environment setup did not complete",
            )

    return setup_logs


def _reject_production_target(
    team: TeamSettings,
    env_name: str,
    *,
    verb: str,
    container_labels: dict[str, str] | None,
) -> None:
    """Refuse a dev operation whose resources are a production's.

    :func:`naming.is_prod_env_name` guards the *name*: it rejects every
    spelling known to fold onto the reserved namespace. This guards the
    *resources*, from the state on disk and in Docker — the container's
    ``oduflow.prod`` label and the workspace's registry record or tombstone.
    The two are deliberately redundant: the name test is what gives a caller
    a clear error, while this one is what still holds if a future
    name-derived helper folds in a way the prefix test does not see. The
    paths it protects delete a production's filestore, checkout, deploy
    history and the tombstone that keeps its retained database discoverable.

    *container_labels* are the labels of an already-fetched container, or
    ``None`` when there is no container to check.
    """
    from oduflow.docker_ops.production_ops import production_owning_workspace

    owner = production_owning_workspace(team, env_name)
    if owner is None:
        if not container_labels or container_labels.get("oduflow.prod") != "true":
            return
        owner = container_labels.get("oduflow.prod_name") or env_name
    raise ConflictError(
        f"'{env_name}' resolves onto production '{owner}': they share a "
        "container, workspace directory and database. Dev environments "
        f"cannot {verb} a production — use the *_production tools."
    )


def _cleanup_old_environment(
    client: "DockerClient",
    settings: Settings,
    team: TeamSettings,
    env_name: str,
) -> None:
    # Only called to undo provisioning after this operation created the DB.
    # Refuse production targets even on this error path.
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    try:
        old = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        old = None
    _reject_production_target(
        team,
        env_name,
        verb="replace",
        container_labels=old.labels if old is not None else None,
    )
    if old is not None and (
        old.labels.get(settings.team_label) == team.team_id
        and old.labels.get(settings.branch_label) == env_name
        and not old.labels.get("oduflow.service")
    ):
        try:
            old.stop()
            old.remove(v=True)
            logger.info("Removed old container %s", odoo_container_name)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError:
            with contextlib.suppress(Exception):
                old.remove(v=True, force=True)

    env_db = get_db_name(env_name, team.team_id)

    if _db_exists(client, settings, env_db):
        _exec_sql(client, settings, f'DROP DATABASE IF EXISTS "{env_db}" WITH (FORCE);')
    # DROP ROLE must follow DROP DATABASE while the role owns the DB.
    try:
        creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
        if creds["pg_user"] != settings.db_user:
            _drop_pg_role(client, settings, creds["pg_user"])
    except Exception:
        logger.exception("Could not drop the role of '%s' during rollback", env_name)

    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    if os.path.exists(workspace_path):
        _unmount_filestore(env_name, team)
        shutil.rmtree(workspace_path)


def _rollback_partial_environment(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
) -> None:
    """Best-effort rollback that preserves the original provisioning error."""
    try:
        _cleanup_old_environment(client, settings, team, env_name)
    except Exception:
        logger.exception("Failed to fully roll back environment '%s'", env_name)


def _init_empty_database(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    odoo_image: str,
    env_db: str,
    odoo_env: dict[str, Any],
    odoo_volumes: dict[str, Any],
    env_name: str,
    odoo_conf_path: str,
) -> str:
    """Initialize a fresh empty database with ``-i base`` in an isolated,
    short-lived container, then remove it. Returns a setup-log line; a
    non-zero init exit raises ExternalCommandError — the database is empty or
    half-initialized, and serving it anyway would surface only as a readiness
    timeout much later.

    The init reads the same generated *odoo_conf_path* as the serving
    container, not the image's stock conf: options that only take effect
    when a database is created — demo data above all — would otherwise be
    decided by the image, whatever the repository or team conf says.

    This runs *before* the long-running serving container exists, so the init
    is the only Odoo process touching the database. It avoids the registry
    signaling race that occurs when the serving PID1 (``odoo -d <db> --dev=xml``)
    and an in-container ``-i base`` exec set up the registry concurrently and
    collide on ``CREATE TABLE orm_signaling_registry`` (``UniqueViolation`` in
    the pg catalog). ``-i base`` is explicit, so it works regardless of whether
    the image build auto-initializes an empty DB on plain ``-d``.
    """
    init_name = get_resource_name(env_name, "odoo-init", settings.prefix, team.team_id)
    try:
        previous = client.containers.get(init_name)
        if (
            previous.labels.get("oduflow.init") != env_name
            or previous.labels.get(settings.team_label) != team.team_id
            or previous.labels.get("oduflow.service")
        ):
            raise ConflictError(
                f"Container '{init_name}' is not this environment's initializer."
            )
        previous.remove(force=True, v=True)
    except docker.errors.NotFound:
        pass

    init_cmd = f"odoo -d {env_db} -i base --stop-after-init --no-http"
    init_container = client.containers.create(
        image=odoo_image,
        name=init_name,
        labels={"oduflow.init": env_name, settings.team_label: team.team_id},
        network=get_team_network_name(team.team_id, settings.prefix),
        extra_hosts={"host.docker.internal": "host-gateway"},
        **default_env_limits(),
        environment=odoo_env,
        volumes=odoo_volumes,
        command=init_cmd,
    )
    exit_code: int = -1
    logs = ""
    try:
        _stage_odoo_conf(init_container, odoo_conf_path)
        init_container.start()
        result = init_container.wait(timeout=600)
        exit_code = (
            result.get("StatusCode", -1) if isinstance(result, dict) else int(result)
        )
        try:
            logs = bounded_logs(init_container).decode("utf-8", errors="replace")
        except Exception:
            logs = ""
    finally:
        try:
            init_container.remove(force=True, v=True)
        except docker.errors.APIError:
            pass

    if exit_code != 0:
        logger.error(
            "Base init failed (exit %s)", exit_code, extra={"env_name": env_name}
        )
        raise ExternalCommandError(init_cmd, exit_code, logs[-4000:])
    logger.info("Base init completed", extra={"env_name": env_name})
    return "[INIT] odoo -i base completed successfully"


def _clone_repo(
    repo_url: str,
    branch: str,
    repo_path: str,
    team: TeamSettings,
    *,
    git_user: str = "",
    depth: int = 1,
    timeout: int = 60,
) -> None:
    """Clone *branch* of *repo_url* into *repo_path* with team credentials.

    ``depth=1`` (default) is the dev-environment shallow clone; production
    passes ``depth=0`` for a full clone — commit history is the point there
    (rollback targets, deploy history display).
    """
    git_env = git_env_for_team(team.git_credentials_file(), team.ssh_dir())

    from oduflow.git_ops import inject_credential_user

    clone_url = inject_credential_user(repo_url, git_user)

    auth_keywords = (
        "Authentication failed",
        "could not read Username",
        "Permission denied",
        "Repository not found",
        "terminal prompts disabled",
        "Invalid username or password",
    )

    cmd = ["git", "clone", "--branch", branch]
    if depth > 0:
        cmd += ["--depth", str(depth)]
    # "--" so neither positional can be read as an option. The URL is
    # validated at the entry points; this is the argv-level backstop, and it
    # matters most for the destination: it is the only positional git sees if
    # the URL ever parses as an option, and a path holding a ":" passes
    # clone's existence pre-check as if it were a URL.
    cmd += ["--", clone_url, repo_path]
    try:
        subprocess.run(
            cmd,
            check=True,
            capture_output=True,
            timeout=timeout,
            env=git_env,
        )
    except subprocess.CalledProcessError as e:
        error_msg = redact_url_credentials(
            e.stderr.decode("utf-8") if e.stderr else str(e)
        )
        # A missing branch is the user's mistake, not an infrastructure
        # failure: raise NotFoundError so the actionable message reaches the
        # dashboard instead of the generic ExternalCommandError banner
        # (same translation as git_ops.fetch_branch does for switch_branch).
        # Depending on git version the warning line ("Could not find remote
        # branch ... to clone") may be absent, so also match the fatal line
        # ("Remote branch ... not found in upstream ...").
        lowered = error_msg.lower()
        if (
            "could not find remote branch" in lowered
            or "not found in upstream" in lowered
        ):
            raise NotFoundError(
                f"Branch '{branch}' does not exist on origin. Push it first "
                f"(git push -u origin {branch}), then retry."
            )
        if any(kw.lower() in error_msg.lower() for kw in auth_keywords):
            from oduflow.git_ops import is_ssh_url

            # SSH and HTTPS remotes have different remedies: pointing an SSH
            # failure at setup_repo_auth (the PAT flow) is a dead end.
            if is_ssh_url(repo_url):
                raise RepoAuthError(
                    f"Git authentication failed for {sanitize_repo_url(repo_url)}. "
                    "The remote uses SSH: register the team deploy key "
                    "(get_ssh_public_key) with the git host, or use an "
                    "HTTPS URL with setup_repo_auth."
                )
            raise RepoAuthError(
                f"Git authentication failed for {sanitize_repo_url(repo_url)}. "
                f"Call 'setup_repo_auth' first to cache credentials."
            )
        raise ExternalCommandError("git clone", e.returncode, error_msg)
    except subprocess.TimeoutExpired:
        raise ExternalCommandError(
            "git clone",
            -1,
            f"Repository clone timed out ({timeout}s). Repository may be too "
            "large or network is slow.",
        )


# git's wording when the remote refuses a push for lack of rights: HTTPS
# (403 / "Permission to ... denied"), SSH deploy keys ("marked as read only")
# and a credential store that cannot authenticate at all.
_PUSH_DENIED_KEYWORDS = (
    "permission",
    "denied",
    "403",
    "read only",
    "read-only",
    "write access",
    "authentication failed",
    "could not read username",
    "terminal prompts disabled",
    "invalid username or password",
)


def _clone_or_start_branch(
    repo_url: str,
    branch: str,
    repo_path: str,
    team: TeamSettings,
    *,
    git_user: str = "",
    base_branch: str = "",
) -> bool:
    """Clone *branch*, or start it from *base_branch* when origin lacks it.

    A new branch is pushed to origin straight away: every later step fetches
    the branch from there (pull_and_apply, switch_branch, the agent's own
    checkout), so a branch that exists only in this checkout would break them.
    Returns whether the branch was created.
    """
    try:
        _clone_repo(repo_url, branch, repo_path, team, git_user=git_user)
        return False
    except NotFoundError:
        if not base_branch or base_branch == branch:
            raise
    try:
        _clone_repo(repo_url, base_branch, repo_path, team, git_user=git_user)
    except NotFoundError:
        raise NotFoundError(
            f"Branch '{branch}' does not exist on origin, and neither does its "
            f"base branch '{base_branch}'."
        ) from None
    _push_new_branch(repo_url, branch, base_branch, repo_path, team)
    logger.info(
        "Created branch '%s' from '%s' on %s",
        branch,
        base_branch,
        sanitize_repo_url(repo_url),
    )
    return True


def _push_new_branch(
    repo_url: str,
    branch: str,
    base_branch: str,
    repo_path: str,
    team: TeamSettings,
    *,
    timeout: int = 60,
) -> None:
    """Start *branch* at the checked-out base tip and publish it on origin."""
    git_env = git_env_for_team(team.git_credentials_file(), team.ssh_dir())
    steps = (
        ("git checkout", ["git", "-C", repo_path, "checkout", "-b", branch]),
        # HEAD:refs/heads/<branch> names exactly the new branch and can never
        # be read as an option. No --force: a branch someone else pushed in
        # the meantime is never overwritten.
        (
            "git push",
            [
                "git",
                "-C",
                repo_path,
                "push",
                "--set-upstream",
                "origin",
                f"HEAD:refs/heads/{branch}",
            ],
        ),
    )
    for label, cmd in steps:
        try:
            subprocess.run(
                cmd, check=True, capture_output=True, timeout=timeout, env=git_env
            )
        except subprocess.CalledProcessError as e:
            error_msg = redact_url_credentials(
                e.stderr.decode("utf-8") if e.stderr else str(e)
            )
            lowered = error_msg.lower()
            if label == "git push" and any(
                kw in lowered for kw in _PUSH_DENIED_KEYWORDS
            ):
                raise RepoAuthError(
                    f"Branch '{branch}' does not exist on origin and could not "
                    f"be created from '{base_branch}': the git credential cannot "
                    f"push to {sanitize_repo_url(repo_url)}. Push the branch "
                    f"yourself (git push -u origin {branch}) or use a credential "
                    "with write access, then retry."
                )
            raise ExternalCommandError(label, e.returncode, error_msg)
        except subprocess.TimeoutExpired:
            raise ExternalCommandError(label, -1, f"{label} timed out ({timeout}s).")


# Set on the environment's container when _clone_or_start_branch created the
# branch (as opposed to cloning one that already existed on origin). Only a
# hint for the dashboard's delete dialog default — an explicit delete_branch
# request is honoured for any branch.
GIT_BRANCH_CREATED_LABEL = "oduflow.git_branch_created"
# The base branch named when the environment was created. delete_branch
# accepts "merged into the base" as merged: in a repository with one branch
# per Odoo version the work lands on 17.0, not on origin's default branch.
GIT_BASE_BRANCH_LABEL = "oduflow.git_base_branch"
# Both describe the branch the environment was created on: recreate carries
# them over, switch_branch drops them.
_GIT_BRANCH_PROVENANCE_LABELS = (GIT_BRANCH_CREATED_LABEL, GIT_BASE_BRANCH_LABEL)

# History depths fetched, in turn, to decide whether a branch is merged. The
# managed clone is shallow; an unbounded fetch of another branch into it can
# pull that branch's entire history, so the check deepens in bounded steps and
# gives up (the branch is kept) past the last one.
_MERGE_CHECK_DEPTHS = (50, 1000)

_GitRunner = Callable[..., "subprocess.CompletedProcess[str]"]


def _parse_ls_remote(output: str) -> tuple[str, dict[str, str]]:
    """Parse ``git ls-remote --symref origin HEAD refs/heads/...`` output.

    Returns origin's default branch ('' when the remote does not advertise
    where HEAD points) and the tip of every listed branch, the default
    included when it could be named.
    """
    default = ""
    head_sha = ""
    tips: dict[str, str] = {}
    for line in output.splitlines():
        value, _, ref = line.partition("\t")
        ref = ref.strip()
        if value.startswith("ref: refs/heads/") and ref == "HEAD":
            default = value.removeprefix("ref: refs/heads/").strip()
        elif ref == "HEAD":
            head_sha = value.strip()
        elif ref.startswith("refs/heads/"):
            tips[ref.removeprefix("refs/heads/")] = value.strip()
    if default and head_sha:
        tips.setdefault(default, head_sha)
    return default, tips


def _branch_merged_into(
    git: _GitRunner, branch: str, targets: list[str]
) -> tuple[str, str, str]:
    """Find the branch among *targets* that contains origin's *branch* tip.

    Returns ``(target, tip, "")`` when the fetched tip is an ancestor of that
    target — *tip* being the exact commit that was checked, for the caller to
    pin its delete to — else ``("", "", reason)``. Only a real ancestry
    counts: a squash- or rebase-merge
    leaves the branch's own commits outside the target, so it reads as
    unmerged. History is fetched to a bounded depth and deepened once; a
    shallow graph is a subgraph of the real one, so it can miss an old merge
    (the branch is then kept) but never invent one.
    """
    names = " or ".join(f"'{target}'" for target in targets)
    # Only on the two "not merged" verdicts, not on a failed git command.
    by_hand = (
        ". A squash- or rebase-merged branch is not recognised as merged; if "
        "this one is no longer needed, delete it yourself "
        f"(git push origin --delete {branch})."
    )
    depth = 0
    for depth in _MERGE_CHECK_DEPTHS:
        # Scratch refs, fresh for every depth: git only deepens the refs it
        # has to download, and silently skips one whose local copy is already
        # at origin's tip — which the environment's own branch always is. The
        # clone is removed with the workspace right after, refs included.
        scratch = f"refs/oduflow/merge-check/{depth}"
        fetch = git(
            "fetch",
            f"--depth={depth}",
            "origin",
            # Full refspecs: a branch name can never be read as an option.
            *(f"+refs/heads/{name}:{scratch}/{name}" for name in (*targets, branch)),
        )
        if fetch.returncode != 0:
            stderr = redact_url_credentials(fetch.stderr or "").strip()
            return "", "", f"git fetch failed: {stderr}"
        branch_ref = f"{scratch}/{branch}"
        histories_meet = True
        for target in targets:
            target_ref = f"{scratch}/{target}"
            ancestor = git("merge-base", "--is-ancestor", branch_ref, target_ref)
            if ancestor.returncode == 0:
                tip = git("rev-parse", "--verify", f"{branch_ref}^{{commit}}")
                if tip.returncode != 0 or not tip.stdout.strip():
                    stderr = redact_url_credentials(tip.stderr or "").strip()
                    return "", "", f"could not read the checked tip: {stderr}"
                return target, tip.stdout.strip(), ""
            if ancestor.returncode != 1:
                stderr = redact_url_credentials(ancestor.stderr or "").strip()
                return "", "", f"could not compare it with '{target}': {stderr}"
            # A common ancestor in view means the two histories already meet
            # at this depth and the branch tip is simply not part of the
            # target. Without one the fetch was too shallow to tell.
            if git("merge-base", branch_ref, target_ref).returncode != 0:
                histories_meet = False
        if histories_meet:
            return "", "", f"it has commits that are not merged into {names}{by_hand}"
    return (
        "",
        "",
        (
            f"it could not be confirmed as merged into {names} (the most recent "
            f"{depth} commits of history were checked){by_hand}"
        ),
    )


def _delete_branch_on_origin(
    repo_url: str,
    branch: str,
    repo_path: str,
    team: TeamSettings,
    *,
    base_branch: str = "",
    timeout: int = 60,
) -> str | None:
    """Delete *branch* on origin, pushing from the clone at *repo_path*.

    The branch is deleted only when its tip is contained in origin's default
    branch or in *base_branch* (the base recorded at creation, when known), so
    no commit is lost with it; the delete is pinned to the checked tip, so a
    commit pushed meanwhile keeps the branch. Returns a warning string when the branch is left
    alone (not merged, push denied, undeterminable default branch, ...) and
    None when it was deleted. Never raises: the caller is tearing the
    environment down, and the teardown must not fail over git.
    """
    git_env = git_env_for_team(team.git_credentials_file(), team.ssh_dir())
    pretty_url = sanitize_repo_url(repo_url) or "origin"
    not_deleted = f"Branch '{branch}' was not deleted on {pretty_url}"

    def git(*args: str) -> "subprocess.CompletedProcess[str]":
        return subprocess.run(
            ["git", "-C", repo_path, *args],
            capture_output=True,
            text=True,
            timeout=timeout,
            env=git_env,
        )

    try:
        # One round trip for everything the decision needs from origin: where
        # HEAD points (the managed clone is single-branch and cannot say) and
        # the tips of the branches involved.
        wanted = [branch]
        if base_branch and base_branch != branch:
            wanted.append(base_branch)
        listing = git(
            "ls-remote",
            "--symref",
            "origin",
            "HEAD",
            *(f"refs/heads/{name}" for name in wanted),
        )
        if listing.returncode != 0:
            stderr = redact_url_credentials(listing.stderr or "").strip()
            return f"{not_deleted}: git ls-remote failed: {stderr}"
        default, tips = _parse_ls_remote(listing.stdout)
        if not default:
            return f"{not_deleted}: could not determine the default branch of origin."
        if branch == default:
            return (
                f"Branch '{branch}' was not deleted: it is the default branch "
                f"of {pretty_url}."
            )
        if branch not in tips:
            return f"Branch '{branch}' no longer exists on {pretty_url}; nothing to delete."

        # A base branch that is gone from origin is simply not a candidate.
        targets = [
            name
            for name in dict.fromkeys((base_branch, default))
            if name and name != branch and name in tips
        ]
        if not targets:
            return (
                f"{not_deleted}: origin's default branch '{default}' has no "
                "commits to compare it with."
            )
        # Same tip as a target (a branch that never got a commit of its own):
        # merged by definition, nothing to fetch.
        merged_into = next((t for t in targets if tips[t] == tips[branch]), "")
        checked_tip = tips[branch]
        if not merged_into:
            merged_into, checked_tip, reason = _branch_merged_into(git, branch, targets)
            if not merged_into:
                return f"{not_deleted}: {reason}"

        # Pinned to the commit that was checked: a push to the branch since
        # then (a laptop, a CI bot, GitHub's "Update branch") makes origin
        # refuse the delete instead of taking unmerged commits down with it.
        push = git(
            "push",
            f"--force-with-lease=refs/heads/{branch}:{checked_tip}",
            "origin",
            "--delete",
            f"refs/heads/{branch}",
        )
        if push.returncode != 0:
            stderr = redact_url_credentials(push.stderr or "")
            if "stale info" in stderr:
                return (
                    f"{not_deleted}: it received new commits while it was "
                    "being checked."
                )
            if any(kw in stderr.lower() for kw in _PUSH_DENIED_KEYWORDS):
                return (
                    f"Branch '{branch}' was not deleted: the git credential "
                    f"cannot delete branches on {pretty_url}. Delete it "
                    f"yourself (git push origin --delete {branch})."
                )
            return f"{not_deleted}: git push failed: {stderr.strip()}"
    except subprocess.TimeoutExpired:
        return f"{not_deleted}: git timed out."
    except OSError as exc:
        return f"{not_deleted}: {exc}"
    logger.info(
        "Deleted branch '%s' on %s (merged into '%s')",
        branch,
        pretty_url,
        merged_into,
        extra={"branch": branch},
    )
    return None


def _maybe_delete_env_branch(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    labels: dict[str, str],
) -> str | None:
    """Policy gate for delete_environment's opt-in git-branch deletion.

    *labels* are the environment container's labels, captured before the
    container was removed. Returns a warning (the branch is left alone) or
    None (deleted). All refusals are warnings, never errors: the environment
    teardown must not fail over git state.
    """
    if not labels:
        # No container (or one of another team): which branch and repository
        # the environment tracked, and whether it was live-mounted, is unknown.
        # Its name is not evidence — an environment "staging" may well have
        # been created from "develop" — so never guess for an irreversible
        # deletion.
        return (
            "No git branch was deleted on origin: the environment's container "
            "is gone, so the branch it tracked cannot be confirmed. Delete the "
            "branch yourself if it is no longer needed."
        )
    if labels.get("oduflow.local_path"):
        return (
            "delete_branch does not apply to a live-mounted environment: its "
            "git state belongs to the local checkout, not to Oduflow."
        )
    # Containers older than the git_branch label track the branch they are
    # named after; the same fallback applies to the other environments below.
    branch = labels.get("oduflow.git_branch") or env_name
    repo_url = labels.get(settings.repo_label, "")
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    if not os.path.isdir(os.path.join(repo_path, ".git")):
        return (
            f"Branch '{branch}' was not deleted on origin: the environment has "
            "no local git clone to push from."
        )

    # Several environments can sit on one branch; include stopped containers —
    # same scan mechanics as the extra-repo consumer checks.
    try:
        containers = client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{settings.managed_label}=true",
                    f"{settings.team_label}={team.team_id}",
                ]
            },
            ignore_removed=True,
        )
    except Exception as exc:
        return (
            f"Branch '{branch}' was not deleted on origin: could not check "
            f"whether another environment uses it: {exc}"
        )
    others = set()
    for c in containers:
        other_env = c.labels.get(settings.branch_label)
        # Only environment containers carry the branch (name) label.
        if not other_env or other_env == env_name:
            continue
        if (c.labels.get("oduflow.git_branch") or other_env) != branch:
            continue
        if repo_url and c.labels.get(settings.repo_label, "") != repo_url:
            continue
        others.add(other_env)
    if others:
        return (
            f"Branch '{branch}' was not deleted on origin: still used by "
            f"environment(s) {', '.join(sorted(others))}."
        )
    return _delete_branch_on_origin(
        repo_url,
        branch,
        repo_path,
        team,
        base_branch=labels.get(GIT_BASE_BRANCH_LABEL, ""),
    )


def build_env_traefik_labels(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    route_hostname: str = "",
) -> dict[str, str]:
    """Traefik docker-provider routing labels for an environment's Odoo container.

    Empty in port mode. This is the single source of an environment's routing
    labels, shared by :func:`create_environment` and :func:`update_environment`
    so a container recreated by an update always reflects the *current*
    ``routing_mode`` / ``routing_tls`` / team ``hostname`` — labels are frozen at
    container creation, so this is what lets a mode/TLS/hostname switch be
    repaired by a plain ``update_environment`` instead of a destroy+create.
    """
    if settings.routing_mode != "traefik":
        return {}
    slug = slugify_branch(env_name)
    router = f"oduflow-{team.team_id}-{slug}"
    host = env_hostname(team, env_name, route_hostname)
    labels: dict[str, str] = {
        "traefik.enable": "true",
        f"traefik.http.routers.{router}.rule": f"Host(`{host}`)",
        f"traefik.http.services.{router}.loadbalancer.server.port": "8069",
        "traefik.docker.network": get_team_network_name(team.team_id, settings.prefix),
    }
    if settings.routing_tls:
        labels[f"traefik.http.routers.{router}.entrypoints"] = "websecure"
        labels[f"traefik.http.routers.{router}.tls"] = "true"
        if settings.uses_acme:
            labels[f"traefik.http.routers.{router}.tls.certresolver"] = "letsencrypt"
    else:
        # Upstream (e.g. Cloudflare tunnel) terminates TLS; Traefik routes plain
        # HTTP on the web entrypoint. Public URLs use the team's resolved
        # public scheme (the upstream's scheme, https unless overridden), not
        # this entrypoint's.
        labels[f"traefik.http.routers.{router}.entrypoints"] = "web"
    return labels


def adopt_existing_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    branch: str = "",
) -> dict[str, Any] | None:
    """Describe an environment that already exists, starting it when stopped.

    The agent-facing create path calls this first, so asking for an environment
    that is already provisioned is a fast successful answer ("here is its URL")
    instead of an error the agent has to recover from — no `list_environments`
    round-trip needed before every create.

    Returns ``None`` when nothing is provisioned under *env_name*, so the caller
    goes on to create it for real. A **different git branch is never adopted**:
    the database, the URL and the running code are shared state, and moving them
    onto another branch is a decision for the person driving the task
    (``switch_branch``), not a side effect of a create call.
    """
    try:
        client = get_client()
    except PrerequisiteNotMetError:
        # This lookup is an optimisation, not the place to report a dead Docker
        # daemon — the creation path right after it says that properly.
        return None
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        return None
    _assert_team_owns(container, settings, team, env_name)

    labels = container.labels
    # Adopting means starting what was found: on a production that would undo
    # a deliberate stop_production and hand a dev caller its URL.
    _reject_production_target(team, env_name, verb="adopt", container_labels=labels)
    _require_canonical_name(labels, settings, env_name)
    current_branch = labels.get("oduflow.git_branch", env_name)
    if branch and branch != current_branch:
        raise ConflictError(
            f"Environment '{env_name}' already exists and tracks branch "
            f"'{current_branch}', not '{branch}'. Move it with switch_branch "
            f"(env_name='{env_name}', branch='{branch}'), which keeps its "
            "database and URL, or delete it first if you want a fresh one."
        )

    started = container.status != "running"
    if started:
        start_environment(settings, env_name, team)
        container.reload()
    # Adoption is work even when no start was needed. A container started
    # outside Oduflow can also still have a recorded stop to clear.
    activity.mark_started(team, env_name)

    try:
        url = get_env_base_url(settings, team, env_name, container)[0]
    except NotFoundError:
        # Port mode with no published port (container stopped mid-start).
        url = ""

    return {
        "env_name": env_name,
        "url": url,
        **_local_address(_configured_odoo_port(container, loopback_only=True)),
        "git_branch": current_branch,
        "odoo_image": labels.get(settings.image_label, ""),
        "template_name": labels.get("oduflow.template", "none"),
        "hostname": get_env_short_hostname(
            env_name, labels.get(ENV_HOSTNAME_LABEL, "")
        ),
        "odoo_container": odoo_container_name,
        "database": get_db_name(env_name, team.team_id),
        "workspace": get_workspace_path(env_name, team.workspaces_dir),
        "local_path": labels.get("oduflow.local_path", ""),
        "status": container.status,
        "started": started,
    }


def _check_role_owner(
    team: TeamSettings, env_name: str, *, excluding: str = ""
) -> None:
    from oduflow.env_credentials import generate_pg_username, recorded_roles

    role = generate_pg_username(env_name, team.team_id)
    for workspace, owner in recorded_roles(team.workspaces_dir).items():
        if owner == role and workspace != excluding.replace("/", "-"):
            raise ConflictError(
                f"Database role '{role}' belongs to workspace '{workspace}'. Choose another environment name."
            )


def assert_environment_storage_free(
    client: DockerClient, settings: Settings, team: TeamSettings, env_name: str
) -> None:
    """A missing container is not permission to discard retained data."""
    workspace = get_workspace_path(env_name, team.workspaces_dir)
    if os.path.lexists(workspace) or _db_exists(
        client, settings, get_db_name(env_name, team.team_id)
    ):
        raise ConflictError(
            f"Environment '{env_name}' has a retained workspace or database. Recover it or explicitly clean up the retained data first."
        )
    _check_role_owner(team, env_name)


def create_environment(
    settings: Settings,
    team: TeamSettings,
    branch: str,
    repo_url: str,
    odoo_image: str,
    env_name: str = "",
    template_name: str | None = None,
    extra_addons: dict[str, str] | None = None,
    git_user: str = "",
    sanitize: bool = True,
    auto_install_modules: list[str] | None = None,
    env_vars: dict[str, str] | None = None,
    local_path: str = "",
    stack_labels: dict[str, str] | None = None,
    hostname: str = "",
    hostname_source: str = "",
    base_branch: str = "",
    branch_provenance: dict[str, str] | None = None,
    *,
    _preflight_port: PortReservation | None = None,
    _image_id: str | None = None,
    _preserve_access: bool = False,
) -> dict[str, Any]:
    """Allocate routing state, then provision the environment itself.

    *base_branch*, when given, is where a *branch* missing on origin starts
    from. The new branch is pushed to origin and stays there even when a later
    provisioning step fails: a retry then simply clones it.

    *branch_provenance* is recreate_environment handing over the replaced
    container's git-branch provenance labels (created-by-Oduflow hint, base
    branch): on a recreate the branch already exists, so they cannot be
    derived again.
    """
    resolved_env_name = env_name or branch
    # The ops layer owns this check, so every caller gets it: the MCP tool and
    # Stack's build_plan validate the URL themselves, but the dashboard create
    # route handed the request body's value straight down, and recreate hands
    # down whatever an older create recorded. Without it the host clones
    # whatever the server process can read — another team's checkout under the
    # predictable workspaces path, a file:// URL, the metadata endpoint — and mounts
    # the result into this team's environment. It also refuses a value that is
    # a git option rather than a URL (see the "--" in _clone_repo).
    # Live-mount never clones, so it has no URL to validate.
    if repo_url and not local_path:
        from oduflow.git_ops import validate_repo_url

        validate_repo_url(repo_url)
    # Before the slot reservation and the hostname allocation below: a name in
    # the production namespace is refused outright, so it never takes a slot
    # it would only have to release again.
    if is_prod_env_name(resolved_env_name):
        raise ConflictError(
            f"'{resolved_env_name}' resolves into the production namespace, "
            "which is reserved: its container, workspace and database are a "
            "production's. Use create_production instead."
        )
    validate_env_name(resolved_env_name)
    requested_hostname = validate_env_hostname(hostname) if hostname else ""
    if requested_hostname and settings.routing_mode != "traefik":
        raise ValueError("hostname is supported only when routing.mode = 'traefik'.")

    assigned_hostname = ""
    assigned_hostname_source = ""
    reservation_active = False
    needs_docker_state = team.environment_slots > 0 or bool(requested_hostname)
    if needs_docker_state:
        try:
            client = get_client()
        except Exception as exc:
            raise PrerequisiteNotMetError(
                f"Failed to connect to Docker daemon: {exc}. Ensure Docker is running."
            ) from exc
        container_name = get_resource_name(
            resolved_env_name, "odoo", settings.prefix, team.team_id
        )
        try:
            client.containers.get(container_name)
        except docker.errors.NotFound:
            # Read the team's Docker state once; both the capacity reservation
            # and the hostname allocation below are driven from this snapshot.
            wants_hostname = bool(requested_hostname) or (
                team.environment_hostname_mode == "slots"
            )
            hostname_prefix = ""
            used_hostnames: set[str] = set()
            if wants_hostname:
                if not requested_hostname:
                    # Only an automatic slot name is built from the team
                    # prefix; an explicit name needs none, so a bare team
                    # hostname like example.com must not be split here.
                    hostname_prefix, _parent_domain = split_team_hostname(team.hostname)
                active_envs, used_hostnames = _environment_hostname_usage(
                    client, settings, team, exclude_env=resolved_env_name
                )
            else:
                active_envs = _active_environment_names(
                    client, settings, team, exclude_env=resolved_env_name
                )
            if team.environment_slots > 0:
                reserve_environment_slot(
                    _hostname_registry_path(team),
                    resolved_env_name,
                    team.environment_slots,
                    active_envs=active_envs,
                )
                reservation_active = True
            if wants_hostname:
                try:
                    assigned_hostname = allocate_hostname(
                        _hostname_registry_path(team),
                        resolved_env_name,
                        team.environment_slots,
                        requested_hostname=requested_hostname,
                        hostname_prefix=hostname_prefix,
                        active_envs=active_envs,
                        used_hostnames=used_hostnames,
                    )
                    reservation_active = True
                    assigned_hostname_source = (
                        hostname_source
                        if requested_hostname
                        and hostname_source
                        in (HOSTNAME_SOURCE_CUSTOM, HOSTNAME_SOURCE_SLOT)
                        else (
                            HOSTNAME_SOURCE_CUSTOM
                            if requested_hostname
                            else HOSTNAME_SOURCE_SLOT
                        )
                    )
                except Exception:
                    if reservation_active:
                        release_hostname(
                            _hostname_registry_path(team), resolved_env_name
                        )
                    raise

    try:
        snapshot = (
            template_snapshot_lock(team, template_name)
            if template_name is not None
            else contextlib.nullcontext()
        )
        with snapshot, contextlib.ExitStack() as rollback:
            result = _create_environment_impl(
                settings,
                team,
                branch,
                repo_url,
                odoo_image,
                env_name=env_name,
                template_name=template_name,
                extra_addons=extra_addons,
                git_user=git_user,
                sanitize=sanitize,
                auto_install_modules=auto_install_modules,
                env_vars=env_vars,
                local_path=local_path,
                stack_labels=stack_labels,
                hostname=assigned_hostname,
                hostname_source=assigned_hostname_source,
                base_branch=base_branch,
                branch_provenance=branch_provenance,
                preflight_port=_preflight_port,
                rollback=rollback,
                image_id=_image_id,
                preserve_access=_preserve_access,
            )
            rollback.pop_all()
            return result
    except Exception:
        if reservation_active:
            try:
                get_client().containers.get(
                    get_resource_name(
                        resolved_env_name, "odoo", settings.prefix, team.team_id
                    )
                )
            except docker.errors.NotFound:
                release_hostname(_hostname_registry_path(team), resolved_env_name)
            except Exception:
                # Keep the reservation when Docker state cannot be checked; a
                # later retry of the same environment will reuse it safely.
                pass
        raise


def _create_environment_impl(
    settings: Settings,
    team: TeamSettings,
    branch: str,
    repo_url: str,
    odoo_image: str,
    env_name: str = "",
    template_name: str | None = None,
    extra_addons: dict[str, str] | None = None,
    git_user: str = "",
    sanitize: bool = True,
    auto_install_modules: list[str] | None = None,
    env_vars: dict[str, str] | None = None,
    local_path: str = "",
    stack_labels: dict[str, str] | None = None,
    hostname: str = "",
    hostname_source: str = "",
    base_branch: str = "",
    branch_provenance: dict[str, str] | None = None,
    preflight_port: PortReservation | None = None,
    *,
    rollback: contextlib.ExitStack,
    image_id: str | None,
    preserve_access: bool,
) -> dict[str, Any]:
    env_name = env_name or branch
    if is_prod_env_name(env_name):
        raise ConflictError(
            f"'{env_name}' resolves into the production namespace, which is "
            "reserved: its container, workspace and database are a "
            "production's. Use create_production instead."
        )
    if auto_install_modules:
        # Fail before anything is provisioned: a malformed module name would
        # otherwise only surface at the auto-install step, after the clone,
        # template restore, container start and dependency installs — all of
        # which the setup rollback then discards.
        from oduflow.docker_ops.odoo_ops import _validate_module_names

        _validate_module_names(auto_install_modules)
    start_time = time.time()
    try:
        client = get_client()
    except Exception as e:
        raise PrerequisiteNotMetError(
            f"Failed to connect to Docker daemon: {e}. Ensure Docker is running."
        )

    _ensure_system_ready(client, settings, team, template_name, odoo_image)

    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    try:
        existing = client.containers.get(odoo_container_name)
        _require_canonical_name(existing.labels, settings, env_name)
        if existing.status == "running":
            existing.reload()
            try:
                url = get_env_base_url(settings, team, env_name, existing)[0]
            except NotFoundError:
                url = ""
            raise ConflictError(
                f"Environment '{env_name}' already exists and is running"
                + (f" at {url}." if url else ".")
            )
        raise ConflictError(
            f"Environment '{env_name}' already exists (status: {existing.status})."
        )
    except docker.errors.NotFound:
        pass

    # Different branch names can normalise to the same database name (the
    # container name keeps case/punctuation but get_db_name slugifies). Refuse
    # if the target DB is already owned by another live environment — otherwise
    # the cleanup below would DROP a running environment's database (#41).
    target_db = get_db_name(env_name, team.team_id)
    for other in client.containers.list(
        all=True,
        filters={
            "label": [
                f"{settings.managed_label}=true",
                f"{settings.team_label}={team.team_id}",
            ]
        },
    ):
        if other.name == odoo_container_name:
            continue
        other_branch = other.labels.get(settings.branch_label)
        if other_branch and get_db_name(other_branch, team.team_id) == target_db:
            raise ConflictError(
                f"Environment '{env_name}' maps to database '{target_db}', which "
                f"is already used by environment '{other_branch}'. Choose a name "
                "that does not normalise to the same database."
            )

    # Claim the public name before anything is provisioned or destroyed: the
    # cleanup below drops a leftover database, role and workspace, and the
    # credential move writes to the team store, so a name rejected further
    # down would still have had side effects.
    _assert_env_hostname_available(settings, team, env_name, hostname)

    est_db_bytes = estimate_new_db_bytes(client, settings, team, template_name)
    check_db_quota(client, settings, team, estimated_new_db_bytes=est_db_bytes)
    check_disk_space(
        client,
        settings,
        team,
        template_name,
        estimated_db_bytes=est_db_bytes,
        local_mount=bool(local_path),
        env_name=env_name,
    )
    ensure_team_network(client, settings, team)

    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    # Live-mount mode: bind-mount the agent's own checkout
    # directly instead of cloning. The repo lives OUTSIDE the managed
    # workspace, so it is never touched by cleanup/delete.
    local_mount = bool(local_path)
    repo_path = (
        os.path.abspath(local_path)
        if local_mount
        else get_repo_path(env_name, team.workspaces_dir)
    )
    if local_mount and settings_module.TRANSPORT == "http":
        raise PrerequisiteNotMetError("Live-mount requires the local CLI or stdio MCP.")
    if local_mount and not settings.allow_local_path:
        raise PrerequisiteNotMetError(
            "local_path (live-mount) is disabled. Set allow_local_path = true "
            "in oduflow.toml [server] to enable it."
        )
    env_db = get_db_name(env_name, team.team_id)

    # Keep inline git credentials (https://user:PAT@host/...) out of the Docker
    # label (world-readable via `docker inspect`, copied into template metadata):
    # move them into the team credential store, then persist only a sanitized URL.
    # Clone/recreate/agent paths already authenticate via that store. No-op for
    # clean URLs and for live-mount (which never clones).
    if not local_mount and repo_url:
        repo_url, git_user = _move_inline_repo_credentials(
            repo_url, team.git_credentials_file(), git_user
        )

    # Fail fast on dangling secret references, before any database, checkout
    # or container work. The oduflow.env_vars label below keeps the references;
    # only the container environment receives the resolved values.
    resolved_env_vars = secret_store.resolve_env_secrets(team, env_vars)

    labels = {
        settings.managed_label: "true",
        settings.team_label: team.team_id,
        settings.branch_label: env_name,
        settings.repo_label: repo_url,
        settings.image_label: odoo_image,
        "oduflow.template": template_name if template_name is not None else "none",
        "oduflow.sanitize": str(sanitize).lower(),
        "oduflow.git_branch": branch,
        "oduflow.created_at": datetime.datetime.now(datetime.timezone.utc).isoformat(),
    }

    if extra_addons:
        labels["oduflow.extra_addons"] = json.dumps(extra_addons)
    if git_user:
        labels["oduflow.git_user"] = git_user
    if local_mount:
        labels["oduflow.local_path"] = repo_path
    if auto_install_modules:
        labels["oduflow.auto_install_modules"] = ",".join(auto_install_modules)
    if env_vars:
        labels["oduflow.env_vars"] = json.dumps(env_vars)
    if stack_labels:
        labels.update(stack_labels)
    if hostname:
        labels[ENV_HOSTNAME_LABEL] = hostname
        labels[ENV_HOSTNAME_SOURCE_LABEL] = hostname_source or HOSTNAME_SOURCE_CUSTOM

    labels.update(build_env_traefik_labels(settings, team, env_name, hostname))

    logger.info(
        "Creating environment",
        extra={
            "env_name": env_name,
            "branch": branch,
            "repo": sanitize_repo_url(repo_url),
            "image": odoo_image,
            "prefix": settings.prefix,
            "routing_mode": settings.routing_mode,
            "hostname": hostname or get_env_short_hostname(env_name),
            "workspaces_dir": team.workspaces_dir,
        },
    )

    assert_environment_storage_free(client, settings, team, env_name)
    image_cleanup.note_image_requested(odoo_image)
    image_id = image_id or resolve_image(client, odoo_image, team)
    os.makedirs(workspace_path, exist_ok=False)
    # Until CREATE DATABASE succeeds this operation owns only the workspace.
    # A concurrent collision at CREATE must never trigger a DROP.
    rollback.callback(shutil.rmtree, workspace_path, ignore_errors=True)
    if not preserve_access:
        # An interrupted recreate may have left credentials for this free name.
        tunnel_manager.pause_environment(settings, team, env_name, delete=True)
        _revoke_environment_access(team, env_name)

    branch_created = False
    if local_mount:
        # No clone: the agent's checkout is bind-mounted live. The directory
        # must already exist on the host (validated in the tool layer too).
        if not os.path.isdir(repo_path):
            raise PrerequisiteNotMetError(
                f"local_path does not exist or is not a directory: {repo_path}"
            )
        logger.info("Live-mount mode: using local checkout at %s", repo_path)
        # Baseline for local change detection: first pull_and_apply diffs
        # against this snapshot. Git is deliberately ignored in live-mount mode.
        _write_local_snapshot(repo_path, env_name, team)
    else:
        branch_created = _clone_or_start_branch(
            repo_url,
            branch,
            repo_path,
            team,
            git_user=git_user,
            base_branch=base_branch,
        )
        if branch_provenance:
            # Recreate: the branch exists by now, so what the replaced
            # container recorded about it is carried over as is.
            labels.update(
                {
                    key: value
                    for key, value in branch_provenance.items()
                    if key in _GIT_BRANCH_PROVENANCE_LABELS and value
                }
            )
        if base_branch and base_branch != branch:
            # delete_branch treats "merged into the base" as merged.
            labels[GIT_BASE_BRANCH_LABEL] = base_branch
        if branch_created:
            # Only a UI hint (the delete dialog's default for "also delete the
            # git branch on origin") — deletion itself is allowed for any
            # branch when explicitly requested.
            labels[GIT_BRANCH_CREATED_LABEL] = "true"

    # The template database is a snapshot of some commit; this checkout may sit
    # before or after it. Report the drift now, while the agent is still deciding
    # what its first pull_and_apply should do.
    lineage = _template_code_lineage(
        team,
        template_name,
        repo_path,
        current_branch=branch,
        fetch_missing_history=not local_mount,
    )

    # --- Shared immutable extra-addons checkouts ---
    extra_mount_paths: list[tuple[str, str]] = []
    extra_conf_paths: list[str] = []
    extra_revisions: dict[str, str] = {}
    if extra_addons:
        from oduflow.extra_addons import (
            ensure_shared_checkout,
            resolve_extra_addons_path,
        )

        for repo_name, addon_branch in extra_addons.items():
            checkout = ensure_shared_checkout(team, repo_name, addon_branch)
            container_path = f"/mnt/extra-addons-{repo_name}"
            extra_mount_paths.append((checkout["path"], container_path))
            extra_conf_paths.append(
                resolve_extra_addons_path(str(checkout["path"]), repo_name)
            )
            extra_revisions[repo_name] = checkout["revision"]
        labels["oduflow.extra_addons_revisions"] = json.dumps(extra_revisions)

    ts_name = ensure_team_tablespace(client, settings, team)
    if template_name is not None:
        tpl_db = get_template_db_name(template_name, team.team_id)
        # PG 15+ defaults to STRATEGY WAL_LOG, which writes the entire clone
        # through WAL — a large template transiently doubles its disk cost and
        # can fill PGDATA mid-clone. FILE_COPY keeps transient WAL small.
        strategy = pg_clone_strategy_clause(client, settings)
        _exec_sql(
            client,
            settings,
            f'CREATE DATABASE "{env_db}" TEMPLATE "{tpl_db}"{strategy} '
            f'TABLESPACE "{ts_name}";',
        )
    else:
        _exec_sql(
            client,
            settings,
            f'CREATE DATABASE "{env_db}" TEMPLATE template0 TABLESPACE "{ts_name}";',
        )
    rollback.pop_all()
    rollback.callback(_rollback_partial_environment, client, settings, team, env_name)
    if template_name is not None:
        # The scheduled-sync snapshot this database came from, so a later sync
        # of the same snapshot does not reset it.
        from oduflow.template_generations import record_provenance

        record_provenance(team, env_name, template_name)
    # A copy does not inherit its template's privileges: PUBLIC may connect to
    # it again. The role created next becomes the owner and keeps its access.
    restrict_database_access(client, settings, env_db)
    if template_name is None:
        enable_vector_in_empty_database(client, settings, env_db)

    env_creds = create_credentials(env_name, team.team_id, team.workspaces_dir)
    _create_pg_role(
        client, settings, env_creds["pg_user"], env_creds["pg_password"], env_db
    )

    if template_name is not None:
        # A template DB's objects belong to the team's template owner role
        # (see system_ops.reload_template), or to the superuser or a source
        # env's role in a template loaded by an older version. DDL during
        # module upgrades requires ownership; Odoo connects as the env role
        # and never SET ROLEs, so per-object ownership — not role membership
        # — is what actually enables its DDL.
        reassign_db_ownership(client, settings, env_db, env_creds["pg_user"])
        drop_signaling_sequences(client, settings, env_db)
        logger.info(
            "Post-clone fixup done for '%s': ownership transferred, signaling sequences dropped",
            env_db,
        )

    odoo_env = {
        "HOST": settings.shared_db_container,
        "USER": env_creds["pg_user"],
        "PASSWORD": env_creds["pg_password"],
        **(resolved_env_vars or {}),
    }
    odoo_volumes = {repo_path: {"bind": "/mnt/extra-addons", "mode": "rw"}}
    add_repo_git_mount(odoo_volumes, repo_path, "/mnt/extra-addons")

    for host_path, container_path in extra_mount_paths:
        odoo_volumes[host_path] = {"bind": container_path, "mode": "ro"}

    from oduflow.extra_addons import generate_odoo_conf, resolve_main_addons_path

    odoo_conf_to_copy = os.path.join(workspace_path, "odoo.conf")
    base_conf, base_conf_root = _dev_base_conf_path(team, repo_path)
    generate_odoo_conf(
        base_conf,
        odoo_conf_to_copy,
        extra_conf_paths,
        resolve_main_addons_path(repo_path),
        pinned=tunnel_manager.proxy_overrides(settings, team, env_name),
        odoo_image=odoo_image,
        base_conf_root=base_conf_root,
    )

    template_upgrades: dict[str, tuple[str, str]] = {}
    template_check_error: str | None = None
    if template_name is not None:
        template_upgrades, template_check_error = _template_module_upgrades(
            client,
            settings,
            env_db,
            odoo_volumes,
            odoo_conf_to_copy,
            env_name,
            db_user=env_creds["pg_user"],
        )
        if template_upgrades:
            logger.info(
                "Checkout is newer than the template database for modules: %s",
                ", ".join(sorted(template_upgrades)),
                extra={"env_name": env_name},
            )
        _mount_filestore(
            client,
            settings,
            team,
            env_name,
            env_db,
            image_id,
            odoo_volumes,
            template_name=template_name,
        )
    if not any(
        bind["bind"] == odoo_filestore_path(env_db) for bind in odoo_volumes.values()
    ):
        # Greenfield or a dump-only template. Always persist attachments.
        filestore_path = os.path.join(workspace_path, "filestore")
        os.makedirs(filestore_path, mode=0o777, exist_ok=True)
        os.chmod(filestore_path, 0o777)
        _uid, _gid = get_odoo_uid_gid(client, image_id).split(":")
        chown_recursive(filestore_path, int(_uid), int(_gid), client, image_id)
        odoo_volumes[filestore_path] = {
            "bind": odoo_filestore_path(env_db),
            "mode": "rw",
        }

    sessions_path = os.path.join(workspace_path, "sessions")
    os.makedirs(sessions_path, mode=0o777, exist_ok=True)
    os.chmod(sessions_path, 0o777)
    uid_str, gid_str = get_odoo_uid_gid(client, image_id).split(":")
    chown_recursive(sessions_path, int(uid_str), int(gid_str), client, image_id)
    odoo_volumes[sessions_path] = {
        "bind": "/var/lib/odoo/.local/share/Odoo/sessions",
        "mode": "rw",
    }

    run_kwargs: dict[str, Any] = dict(
        image=image_id,
        name=odoo_container_name,
        detach=True,
        network=get_team_network_name(team.team_id, settings.prefix),
        extra_hosts={"host.docker.internal": "host-gateway"},
        **default_env_limits(),
        environment=odoo_env,
        labels=labels,
        volumes=odoo_volumes,
        restart_policy={"Name": "unless-stopped"},
        command=f"odoo -d {env_db} --dev=xml",
    )

    setup_logs: list[str] = []
    if template_check_error:
        # Without the comparison no module gets `-u`, so a checkout that moved
        # ahead of the template fails the readiness gate below with nothing but
        # a timeout to go on. Say why the check did not run.
        setup_logs.append(
            "[TEMPLATE-UPGRADE] version check skipped, modules newer than the "
            f"template were not upgraded: {template_check_error}"
        )

    # Greenfield (no template): initialize the empty DB with `-i base` in an
    # isolated, short-lived container BEFORE the serving container exists, so
    # the init is the only Odoo process touching the DB. This avoids the
    # registry-signaling race between the serving PID1 and an in-container
    # `-i base` exec (UniqueViolation on orm_signaling_registry).
    if template_name is None:
        logger.info(
            "No template — initialising Odoo with -i base (isolated container)",
            extra={"env_name": env_name},
        )
        init_log = _init_empty_database(
            client,
            settings,
            team,
            image_id,
            env_db,
            odoo_env,
            odoo_volumes,
            env_name,
            odoo_conf_to_copy,
        )
        setup_logs.append(init_log)

    # A custom config can load modules that need the repo's packages. Keep
    # the stock boot + install + restart sequence for those checkouts. With
    # no dependency files we can start directly with the final config.
    from oduflow.git_analysis import DEP_FILE_PATHS

    has_dependency_files = any(
        os.path.isfile(os.path.join(root, path))
        for root in [repo_path, *(host for host, _ in extra_mount_paths)]
        for path in DEP_FILE_PATHS
    )
    prestart_conf = None if has_dependency_files else odoo_conf_to_copy
    reservation = preflight_port
    try:
        if reservation is None:
            reservation = _reserve_env_port(client, settings, team, env_name, image_id)
        if settings.routing_mode == "traefik":
            url = f"{settings.public_scheme_for(team)}://{env_hostname(team, env_name, hostname)}"
            if reservation.port is not None:
                _set_canonical_web_url(
                    client, settings, env_db, env_creds["pg_user"], url
                )
        else:
            url = f"{settings.public_scheme_for(team)}://{team.hostname}:{reservation.port}"
        with _claim_env_route(client, settings, team, env_name, hostname):
            container, host_port = _run_env_container(
                client,
                settings,
                reservation.port,
                run_kwargs,
                setup_logs,
                prestart_conf=prestart_conf,
            )
        if host_port is None:
            _rollback_env_port(team, env_name, reservation)
        setup_logs.extend(
            _configure_serving_environment(
                client,
                settings,
                team,
                container,
                repo_path,
                env_db,
                env_name,
                template_name,
                sanitize,
                auto_install_modules,
                odoo_conf_to_copy,
                extra_mount_paths,
                template_upgrades,
                conf_preloaded=prestart_conf is not None,
            )
        )
    except BaseException:
        logger.error(
            "Environment startup or setup failed for '%s'; rolling back partial environment",
            env_name,
        )
        if reservation is not None:
            _rollback_env_port(team, env_name, reservation)
        raise

    logger.info(
        "Environment created",
        extra={"env_name": env_name, "url": url, "container": odoo_container_name},
    )

    # Add this environment's checkout to the team's agent container
    # (best-effort; ensures the container exists; only when enabled). Live-mount
    # environments have no repo to clone — clone-env.sh skips on an empty URL.
    _agent_add_env(
        client,
        settings,
        team,
        env_name,
        "" if local_mount else repo_url,
        branch,
        git_user,
    )

    result: dict[str, Any] = {
        "url": url,
        **(_local_address(host_port) if settings.routing_mode == "traefik" else {}),
        "hostname": hostname or get_env_short_hostname(env_name),
        "odoo_container": odoo_container_name,
        "database": env_db,
        "workspace": workspace_path,
        "setup_logs": setup_logs,
    }
    result["extra_addons"] = extra_addons or {}
    result["extra_addons_revisions"] = extra_revisions
    result["local_path"] = repo_path if local_mount else ""
    # Set when the branch was missing on origin and was started (and pushed)
    # from this base branch.
    result["branch_created_from"] = base_branch if branch_created else ""
    result["template_lineage"] = lineage
    result["elapsed_seconds"] = round(time.time() - start_time, 1)
    activity.touch(team, env_name)
    # Personal token authorizing the scoped MCP endpoint /mcp/<env>. Minted on
    # first create; a recreate under the same name finds the preserved record
    # and keeps already-configured MCP clients working. Best-effort: an
    # unwritable registry must not fail an environment that already works
    # (MCP Access then reports no token).
    try:
        env_tokens.create_or_get(team, env_name)
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not store MCP token for '%s': %s",
            env_name,
            e,
            extra={"env_name": env_name},
        )
    invalidate_cache()
    return result


_AGENT_PROVIDER_CREDENTIALS = (
    "CLAUDE_CODE_OAUTH_TOKEN",
    "ANTHROPIC_API_KEY",
    "OPENAI_API_KEY",
    "OPENCODE_API_KEY",
)


def _agent_env_vars(settings: Settings, team: TeamSettings) -> dict[str, str]:
    """Variables injected into the team's agent container.

    Two sources, in order of increasing precedence:
      1. Known provider keys present in the SERVER environment (convenient for
         headless/prod: CLAUDE_CODE_OAUTH_TOKEN / ANTHROPIC_API_KEY /
         OPENAI_API_KEY / OPENCODE_API_KEY) — but only in single-team
         deployments; with several teams a server-level key would leak the
         operator's credential into every tenant's container.
      2. The team's ``[team.X.agent_env]`` TOML table (arbitrary KEY=VALUE,
         including those same credentials).

    For Claude the OAuth token and the API key are mutually exclusive — the key
    would silently override the subscription — so when a non-empty token is
    present the API key is dropped.
    """
    env: dict[str, str] = {}
    if len(settings.teams) == 1:
        for key in _AGENT_PROVIDER_CREDENTIALS:
            value = os.environ.get(key, "").strip()
            if value:
                env[key] = value
    env.update(team.agent_env)

    # Credentials are routinely pasted from another terminal. Normalize only
    # the known secret values (arbitrary user variables may intentionally carry
    # surrounding whitespace), and make an explicitly blank team override mask
    # a same-named server credential instead of injecting an empty value.
    for key in _AGENT_PROVIDER_CREDENTIALS:
        if key not in env:
            continue
        value = env[key].strip()
        if value:
            env[key] = value
        else:
            env.pop(key)

    if env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        env.pop("ANTHROPIC_API_KEY", None)
    return env


def _claude_auth_mode(settings: Settings, team: TeamSettings) -> str:
    """Return the one effective Claude credential mode, without secrets.

    Environment credentials are alternatives, not an automatic fallback
    chain: a setup token wins over an API key, and a persisted interactive
    login is used only when neither environment credential is present.
    """
    env = _agent_env_vars(settings, team)
    if env.get("CLAUDE_CODE_OAUTH_TOKEN"):
        return "setup_token"
    if env.get("ANTHROPIC_API_KEY"):
        return "api_key"
    return "interactive"


def _codex_auth_mode(settings: Settings, team: TeamSettings) -> str:
    """Return the effective Codex credential mode, without secrets.

    A non-empty OPENAI_API_KEY is signed in by the agent container on every
    start (``codex login --with-api-key``), replacing any ChatGPT sign-in made
    from Agent CLI; otherwise Codex uses that persisted interactive sign-in.
    """
    if _agent_env_vars(settings, team).get("OPENAI_API_KEY"):
        return "api_key"
    return "interactive"


def get_agent_mcp_url(settings: Settings, team: TeamSettings, env_name: str) -> str:
    """This environment's SCOPED MCP endpoint as seen from the agent container.

    The scoped ``/mcp/<env>`` endpoint + per-environment token (ADR 0028) is
    the only Oduflow access the agent gets — the team ``auth_token`` never
    enters the agent container. In Traefik mode agents use the team's public
    TLS endpoint, matching the dashboard's MCP Access URL. In port mode they use
    the Docker host gateway and do not hairpin through an external tunnel."""
    from urllib.parse import quote

    if settings.routing_mode == "traefik":
        base = f"{settings.public_scheme_for(team)}://{team.hostname}"
    else:
        base = f"http://host.docker.internal:{settings.port}"
    return f"{base}/mcp/{quote(env_name, safe='/')}"


def agent_exec_identity(uid: int) -> tuple[str, dict[str, str]]:
    """``docker exec`` user and environment for an environment's own uid.

    Every console/chat session, checkout hook and attachment operation of an
    environment runs as that environment's uid with its private HOME and
    TMPDIR, so the kernel keeps environments of one team apart inside their
    shared agent container (specs/0079-per-environment-agent-identities.md).
    The image sets CLAUDE_CONFIG_DIR/CODEX_HOME to the shared ``agent`` HOME;
    they are overridden here. Claude Code's self-updater is off: the shared
    install is read-only to environments and refreshed by the container
    entrypoint.
    """
    home = get_agent_env_home_dir(uid)
    return f"{uid}:{uid}", {
        "HOME": home,
        "CLAUDE_CONFIG_DIR": f"{home}/.claude",
        "CODEX_HOME": f"{home}/.codex",
        "TMPDIR": get_agent_env_tmp_dir(uid),
        "DISABLE_AUTOUPDATER": "1",
    }


def agent_session_command(cmd: list[str]) -> list[str]:
    """Wrap a console/chat command so everything it creates is private.

    ``docker exec`` has no umask option and starts with 022. Files a session
    writes outside its own 0700 directories (``/dev/shm``, a tool that
    hard-codes ``/tmp``) would then be readable by every other environment's
    uid in the container.
    """
    return ["sh", "-c", 'umask 077; exec "$@"', "sh", *cmd]


def agent_env_uid(
    container: docker.models.containers.Container,
    team: TeamSettings,
    env_name: str,
) -> int | None:
    """The environment's uid if its identity and checkout are usable, else None.

    A uid is returned only when that uid has an account, a HOME and a TMPDIR
    in the (possibly recreated) container and the checkout belongs to it, so
    an environment from before per-environment uids, a lost account or a
    missing clone all route through :func:`ensure_agent_env_checkout`.
    """
    uid = agent_uids.get_uid(team, env_name)
    if uid is None:
        return None
    user, env = agent_exec_identity(uid)
    code, _ = execute(
        container,
        [
            "sh",
            "-c",
            'getent passwd "$(id -u)" >/dev/null && [ -d "$HOME" ] '
            '&& [ -w "$TMPDIR" ] && [ -w "$1/.git" ]',
            "sh",
            get_agent_checkout_dir(env_name),
        ],
        user=user,
        environment=env,
    )
    return uid if code == 0 else None


def refresh_agent_mcp_config(
    container: docker.models.containers.Container,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    uid: int,
) -> None:
    """Refresh an existing Claude checkout's generated MCP entries and identity.

    Agent workspaces persist across Oduflow/coder upgrades, so a checkout may
    still contain an old host-gateway URL, the old ``oduflow`` server name or
    predate the built-in Agent Browser. Rewrite only the generated
    ``development`` and ``agent_browser`` entries and drop the legacy one,
    preserving any user-added servers. The token remains an environment
    placeholder and is never written to disk. A generated per-checkout commit
    email (``<user>@<slug>.local``) follows the brand. Runs as the
    environment's own ``uid`` (the only one that can write its checkout).
    """
    user, env = agent_exec_identity(uid)
    config_path = os.path.join(get_agent_checkout_dir(env_name), ".mcp.json")
    script = """\
set -eu
config_path=$1
mcp_url=$2
brand_slug=$3
[ -f "$config_path" ] || exit 0
checkout=$(dirname "$config_path")
if git -C "$checkout" ls-files --error-unmatch -- .mcp.json >/dev/null 2>&1 || [ -L "$config_path" ]; then
    echo "[clone-env] WARNING: preserving repository MCP configuration" >&2
    exit 0
fi
tmp_path=$(mktemp "$config_path.tmp.XXXXXX")
trap 'rm -f "$tmp_path"' EXIT
jq --arg url "$mcp_url" --arg name "$4" --arg legacy "$5" \
  '.mcpServers = ((if (.mcpServers | type) == "object" then .mcpServers else {} end)
    | del(.[$legacy])
    | .agent_browser = {type: "stdio", command: "agent-browser", args: ["mcp", "--tools", "all"]}
    | .[$name] = {type: "http", url: $url, headers: {Authorization: "Bearer ${ODUFLOW_MCP_TOKEN}"}})' \
  "$config_path" > "$tmp_path"
mv "$tmp_path" "$config_path"
checkout=$(dirname "$config_path")
email=$(git -C "$checkout" config --local user.email 2>/dev/null || true)
case "$email" in
  *@*.local) git -C "$checkout" config user.email "${email%@*}@${brand_slug}.local" ;;
esac
"""
    _agent_exec(
        container,
        [
            "sh",
            "-c",
            script,
            "sh",
            config_path,
            get_agent_mcp_url(settings, team, env_name),
            branding.current().slug,
            AGENT_MCP_SERVER,
            LEGACY_AGENT_MCP_SERVER,
        ],
        f"Agent MCP config refresh for '{env_name}'",
        user=user,
        environment=env,
    )


def _agent_container_config(
    settings: Settings, team: TeamSettings, env: dict[str, str]
) -> dict[str, Any]:
    """Docker run configuration for the long-lived per-team agent container.

    This dictionary is both hashed and passed to ``containers.run``. Keeping a
    single declarative representation makes every material container-spec
    change trigger recreation without a separately maintained runtime epoch.
    """
    return {
        "image": settings.agent_image,
        "detach": True,
        "user": AGENT_USER,
        "network": get_team_network_name(team.team_id, settings.prefix),
        "environment": env,
        "volumes": {
            get_agent_home_volume_name(team.team_id, settings.prefix): {
                "bind": AGENT_HOME,
                "mode": "rw",
            },
            get_agent_workspace_volume_name(team.team_id, settings.prefix): {
                "bind": "/workspace",
                "mode": "rw",
            },
        },
        "extra_hosts": {"host.docker.internal": "host-gateway"},
        "shm_size": "1g",
        # A real PID 1 reaps the orphans of ended sessions and of the
        # processes env-user.sh kills when an environment is deleted.
        "init": True,
        "restart_policy": {"Name": "unless-stopped"},
    }


def _agent_config_hash(
    container_config: dict[str, Any],
    has_git_credentials: bool,
    ssh_key_fingerprint: str = "",
    git_fingerprint: str = "",
) -> str:
    """Fingerprint of the config the agent container was created with.

    Stored as a container label; a mismatch on ensure means the image, injected
    config, or Docker run specification changed, so the container is recreated.
    HOME and /workspace are volumes — nothing is lost. Git credentials and the
    team SSH key are copied into HOME by the volume init step at container
    creation, so their presence is also part of the fingerprint: a container
    created before setup_repo_auth (or before the key existed) would otherwise
    keep matching forever and never pick up the file. The SSH part is the key's
    fingerprint, not a boolean, so a regenerated key also recreates the
    container."""
    import hashlib

    payload = json.dumps(
        {
            "container": container_config,
            "has_git_credentials": has_git_credentials,
            "git_fingerprint": git_fingerprint,
            "ssh_key_fingerprint": ssh_key_fingerprint,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:16]


def _prepare_agent_volumes(
    client: DockerClient,
    image: str,
    home_volume: str,
    workspace_volume: str,
    cred_file: str | None,
    ssh_key_file: str | None = None,
) -> None:
    """Make persistent agent data usable by the unprivileged image user.

    Older coder images mounted HOME at ``/root`` and consequently left both
    named volumes root-owned. A short-lived, networkless init container runs
    as root only to migrate that existing data and copy the host credential
    store and team SSH deploy key (the sources env-user.sh copies into every
    environment's HOME); the long-lived container runs as ``agent`` and every
    session as its environment's own uid. Marker files avoid recursively
    walking large checkouts after migration.
    """
    volumes: dict[str, dict[str, str]] = {
        home_volume: {"bind": AGENT_HOME, "mode": "rw"},
        workspace_volume: {"bind": "/workspace", "mode": "rw"},
    }
    if cred_file:
        volumes[cred_file] = {
            "bind": "/run/oduflow/git-credentials",
            "mode": "ro",
        }
    if ssh_key_file:
        volumes[ssh_key_file] = {
            "bind": "/run/oduflow/ssh-key",
            "mode": "ro",
        }

    script = """
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
if ! id agent >/dev/null 2>&1; then
    echo "incompatible coder image: missing required user 'agent'" >&2
    echo "build the current docker/agent image and configure [agent].image to that tag" >&2
    exit 64
fi
if [ ! -x /usr/local/bin/env-user.sh ]; then
    echo "incompatible coder image: missing per-environment identities (env-user.sh)" >&2
    echo "build the current docker/agent image and configure [agent].image to that tag" >&2
    exit 64
fi
if [ ! -f /home/agent/.oduflow-owner-v2 ]; then
    chown -R agent:agent /home/agent
    touch /home/agent/.oduflow-owner-v2
    chown agent:agent /home/agent/.oduflow-owner-v2
fi
if [ ! -f /workspace/.oduflow-owner-v2 ]; then
    chown -R agent:agent /workspace
    touch /workspace/.oduflow-owner-v2
    chown agent:agent /workspace/.oduflow-owner-v2
fi
if [ -f /run/oduflow/git-credentials ]; then
    install -m 600 -o agent -g agent \
        /run/oduflow/git-credentials /home/agent/.git-credentials
else
    rm -f -- /home/agent/.git-credentials
fi
if [ -f /run/oduflow/ssh-key ]; then
    install -d -m 700 -o agent -g agent /home/agent/.ssh
    install -m 600 -o agent -g agent \
        /run/oduflow/ssh-key /home/agent/.ssh/id_ed25519
fi
"""
    run_for_output(
        client,
        image=image,
        command=["-eu", "-c", script],
        entrypoint=["/bin/sh"],
        user="root",
        network_disabled=True,
        volumes=volumes,
    )


def refresh_agent_credentials(settings: Settings, team: TeamSettings) -> None:
    """Apply the new credential fingerprint and re-seed every private HOME."""
    if team.agent_enabled:
        try:
            _ensure_agent_container(get_client(), settings, team)
        except Exception:
            logger.warning(
                "Cannot refresh agent credentials for team %s",
                team.team_id,
                exc_info=True,
            )


def _ensure_agent_container(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> None:
    with keyed_mutex(f"agent-container:{team.team_id}"):
        _ensure_agent_container_locked(client, settings, team)


def _ensure_agent_container_locked(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> None:
    """Ensure the team's coding-agent container (best-effort, opt-in).

    One container serves every environment of the team, each environment as
    its own uid with a private HOME (logins + sessions) and checkout
    (/workspace/<slug>), all on persistent named volumes, so they survive
    recreation. Identities and checkouts are created by ``_agent_add_env`` and
    restored for every environment after a (re)creation; the agent reaches
    each environment only through the Oduflow MCP server (git push ->
    pull_and_apply). Config (oduflow.toml) is the source of truth: an existing
    container created with a different agent config (credentials, image, port)
    is recreated automatically. Never fatal to the caller.
    See specs/0029-agent-console-and-chat.md and
    specs/0079-per-environment-agent-identities.md.
    """
    if not team.agent_enabled:
        return

    try:
        agent_labels = {
            settings.managed_label: "true",
            settings.system_label: "true",
            settings.team_label: team.team_id,
        }
        home_volume = get_agent_home_volume_name(team.team_id, settings.prefix)
        workspace_volume = get_agent_workspace_volume_name(
            team.team_id, settings.prefix
        )
        for volume in (home_volume, workspace_volume):
            try:
                client.volumes.get(volume)
            except docker.errors.NotFound:
                client.volumes.create(volume, labels=agent_labels)

        # Provider/user vars only. Deliberately NO Oduflow MCP credentials
        # here: the container-wide env is readable from any agent console
        # (`env`, /proc/1/environ), so the team auth_token must never enter
        # the container. Each console/chat session injects its environment's
        # SCOPED token + /mcp/<env> URL into its own `docker exec` env instead
        # (see web_ui.ws_agent_console / ws_agent_acp and ADR 0028).
        agent_env = dict(_agent_env_vars(settings, team))
        brand = branding.current()
        if brand.white_label:
            # The agent's default commit identity follows the brand. Stock adds
            # nothing, so existing containers keep their hash and are not
            # recreated; a brand change does recreate the container.
            agent_env.setdefault("ODUFLOW_BRAND_SLUG", brand.slug)
        cred_file = team.git_credentials_file()
        has_git_credentials = os.path.isfile(cred_file)
        from oduflow import git_ops

        ssh_key_file = git_ops.ssh_key_path(team.ssh_dir())
        ssh_fingerprint = git_ops.ssh_key_fingerprint(team.ssh_dir())
        container_config = _agent_container_config(settings, team, agent_env)
        import hashlib

        git_fingerprint = ""
        if has_git_credentials:
            with contextlib.suppress(FileNotFoundError):
                git_fingerprint = hashlib.sha256(
                    pathlib.Path(cred_file).read_bytes()
                ).hexdigest()
        config_hash = _agent_config_hash(
            container_config, has_git_credentials, ssh_fingerprint, git_fingerprint
        )

        container_name = get_agent_container_name(team.team_id, settings.prefix)
        existing_container = None
        try:
            existing_container = client.containers.get(container_name)
            if (
                existing_container.labels.get("oduflow.agent_config_hash", "")
                == config_hash
            ):
                if existing_container.status != "running":
                    existing_container.start()
                return
        except docker.errors.NotFound:
            pass

        # Resolve the exact immutable image before touching a working
        # container. A failed pull therefore leaves the previous agent
        # available and its old config hash ensures a later restart retries.
        # Any config drift lands here, not only a new image: a tag that is
        # already local costs one registry round-trip, a new pinned tag a
        # ~1 GB download that blocks server startup. Hence the reason up
        # front, periodic progress, and the duration either way.
        reason = (
            "Agent container missing"
            if existing_container is None
            else "Agent config changed"
        )
        logger.info(
            "%s; pulling agent image %s",
            reason,
            settings.agent_image,
            extra={"container": container_name},
        )
        pull_started = time.monotonic()
        try:
            pull_with_progress(client, settings.agent_image, "Agent image")
            logger.info(
                "Pulled agent image %s in %.1fs",
                settings.agent_image,
                time.monotonic() - pull_started,
                extra={"container": container_name},
            )
        except Exception:
            outcome = (
                "keeping existing container"
                if existing_container is not None
                else "agent container was not created"
            )
            logger.warning(
                "Could not pull agent image %s after %.1fs; %s",
                settings.agent_image,
                time.monotonic() - pull_started,
                outcome,
                extra={"container": container_name},
                exc_info=True,
            )
            return

        if existing_container is not None:
            # Config changed — recreate with the already-pulled image. HOME and
            # /workspace are volumes, so auth, sessions and checkouts survive.
            logger.info(
                "Recreating agent container",
                extra={"container": container_name},
            )
            existing_container.remove(force=True)

        ensure_team_network(client, settings, team)

        labels = dict(agent_labels)
        labels.update(
            {
                "oduflow.agent": "true",
                "oduflow.agent_config_hash": config_hash,
                "oduflow.created_at": datetime.datetime.now(
                    datetime.timezone.utc
                ).isoformat(),
            }
        )

        _prepare_agent_volumes(
            client,
            settings.agent_image,
            home_volume,
            workspace_volume,
            cred_file if has_git_credentials else None,
            # Gate the mount on the key file itself; the fingerprint only
            # feeds the config hash and may be "" while the key is usable.
            ssh_key_file if os.path.isfile(ssh_key_file) else None,
        )
        container = client.containers.run(
            name=container_name,
            labels=labels,
            **container_config,
        )
        logger.info("Agent container ensured", extra={"container": container_name})
        # Accounts live in the container layer, so a fresh container needs
        # every environment's identity back (and re-seeds every HOME with the
        # possibly changed config) before any session starts.
        _agent_sync_identities(client, settings, team, container)
        # Report which Claude credential the (re)created container will use, so
        # authentication failures can be diagnosed from the logs. The secret
        # value is never logged, only the selected mode.
        auth_label = {
            "setup_token": "subscription (CLAUDE_CODE_OAUTH_TOKEN)",
            "api_key": "Console API (ANTHROPIC_API_KEY)",
            "interactive": "interactive /login",
        }.get(_claude_auth_mode(settings, team), "unknown")
        logger.info("Claude auth: %s", auth_label, extra={"container": container_name})
    except Exception:
        logger.warning("Agent container ensure failed", exc_info=True)


def _agent_exec(
    container: docker.models.containers.Container,
    cmd: list[str],
    what: str,
    **kwargs: Any,
) -> bool:
    """Run one agent-container exec; log a non-zero exit and report success."""
    if kwargs.get("user") == "root":
        kwargs["environment"] = {
            "PATH": "/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
        }
    exit_code, output = execute(container, cmd, seconds=300, **kwargs)
    if exit_code in (0, None):
        if isinstance(output, bytes) and b"[clone-env] WARNING:" in output:
            logger.warning(
                "%s: checkout or local configuration preserved. Review the agent workspace before continuing.",
                what,
            )
        return True
    detail = (
        output.decode("utf-8", "replace")
        if isinstance(output, (bytes, bytearray))
        else output
    )
    logger.warning("%s exited %s: %s", what, exit_code, detail)
    return False


def _team_env_names(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> list[str]:
    """Names of the team's environments, from their container labels."""
    containers = client.containers.list(
        all=True,
        filters={
            "label": [
                f"{settings.managed_label}=true",
                f"{settings.team_label}={team.team_id}",
            ]
        },
        ignore_removed=True,
    )
    names = {
        container.labels.get(settings.branch_label)
        for container in containers
        if container.name.startswith(settings.prefix)
    }
    return sorted(name for name in names if name)


def _agent_purge_removed(
    container: docker.models.containers.Container, team: TeamSettings
) -> None:
    """Finish the cleanup of deleted environments (best-effort).

    A deletion while the agent container was stopped or gone, or a failed
    ``env-user.sh remove``, leaves the retired uid's checkout, attachments and
    HOME behind. They are removed before any environment is provisioned, so a
    new environment that reuses the slug never inherits them. A uid stays
    pending until its removal succeeds.
    """
    try:
        for uid, slug in agent_uids.pending_removals(team).items():
            if _agent_exec(
                container,
                [AGENT_ENV_USER_SCRIPT, "remove", slug, str(uid)],
                f"Agent cleanup of deleted environment '{slug}' (uid {uid})",
                user="root",
            ):
                agent_uids.forget_removed(team, uid)
    except Exception:
        logger.warning("Agent cleanup of deleted environments failed", exc_info=True)


def _agent_sync_identities(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    container: docker.models.containers.Container,
) -> None:
    """Give every environment of the team its identity in a fresh container.

    First finishes pending cleanups of deleted environments, then assigns
    uids to environments that predate per-environment identities (the
    one-time migration then hands their checkouts, attachments and transcripts
    over to them) and restores the accounts of the others. Best-effort.
    """
    _agent_purge_removed(container, team)
    try:
        pairs = []
        for env_name in _team_env_names(client, settings, team):
            slug = slugify_branch(env_name)
            if slug:
                pairs.append(f"{slug}:{agent_uids.allocate_uid(team, env_name)}")
        _agent_exec(
            container,
            [AGENT_ENV_USER_SCRIPT, "sync", *pairs],
            "Agent identity sync",
            user="root",
        )
    except Exception:
        logger.warning("Agent identity sync failed", exc_info=True)


def _agent_add_env(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    repo_url: str,
    branch: str,
    git_user: str,
) -> None:
    """Create/refresh one environment's identity and checkout.

    Ensures the container exists, gives the environment its own uid and
    private HOME (env-user.sh, as root), then execs clone-env.sh AS THAT UID to
    clone/fetch the branch into /workspace/<slug> and write that checkout's
    Claude .mcp.json. Best-effort: never fatal to environment creation.
    """
    if not team.agent_enabled:
        return
    try:
        _ensure_agent_container(client, settings, team)
        container = client.containers.get(
            get_agent_container_name(team.team_id, settings.prefix)
        )
        _agent_purge_removed(container, team)
        slug = slugify_branch(env_name)
        uid = agent_uids.allocate_uid(team, env_name)
        if not _agent_exec(
            container,
            [AGENT_ENV_USER_SCRIPT, "provision", slug, str(uid)],
            f"Agent identity setup for '{env_name}'",
            user="root",
        ):
            return
        user, env = agent_exec_identity(uid)
        # The scoped per-env URL only; no token argument — the checkout's
        # .mcp.json holds a ${ODUFLOW_MCP_TOKEN} placeholder that each session
        # resolves from its own exec env.
        cmd = [
            "/usr/local/bin/clone-env.sh",
            repo_url,
            branch,
            slug,
            get_agent_mcp_url(settings, team, env_name),
            git_user,
        ]
        _agent_exec(
            container,
            cmd,
            f"Agent checkout setup for '{env_name}'",
            user=user,
            environment=env,
        )
    except Exception:
        logger.warning("Agent checkout setup failed for '%s'", env_name, exc_info=True)


def ensure_agent_env_checkout(
    settings: Settings, team: TeamSettings, env_name: str
) -> None:
    """Ensure an environment's identity and checkout in the agent container.

    Provisions and clones on demand (idempotent) by reading repo/branch/git_user
    from the environment's Odoo container labels. Used when opening a
    console/chat so that environments created before the agent feature (or
    before per-environment identities), or a fresh workspace volume, get their
    uid and ``/workspace/<slug>`` checkout without a full recreate.
    Best-effort.
    """
    if not team.agent_enabled:
        return
    try:
        client = get_client()
        odoo = client.containers.get(
            get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
        )
    except docker.errors.NotFound:
        return
    except Exception:
        logger.warning("Agent checkout ensure failed for '%s'", env_name, exc_info=True)
        return
    labels = odoo.labels or {}
    # Live-mount environments have no repo to clone from; skip (clone-env.sh
    # would skip on the empty URL anyway).
    repo_url = (
        "" if labels.get("oduflow.local_path") else labels.get(settings.repo_label, "")
    )
    branch = labels.get("oduflow.git_branch", env_name)
    git_user = labels.get("oduflow.git_user", "")
    _agent_add_env(client, settings, team, env_name, repo_url, branch, git_user)


def _agent_rename_env(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    old_name: str,
    new_name: str,
) -> None:
    """Move an environment's agent checkout and attachments to its new name.

    Deliberately a move, not remove + re-clone: the checkout can hold the coding
    agent's uncommitted work, which ``_agent_remove_env`` would delete. The
    environment keeps its uid (and with it its HOME, logins and the ownership
    of what is moved). The caller follows with :func:`_agent_add_env`, which
    rewrites that checkout's ``.mcp.json`` with the renamed environment's
    scoped MCP URL. Best-effort, like every other agent-container side effect.
    """
    # The uid follows the environment even while the agent is disabled, so a
    # later re-enable finds the renamed environment's data under its owner.
    try:
        agent_uids.rename_env(team, old_name, new_name)
    except Exception:
        logger.warning("Agent identity rename failed for '%s'", old_name, exc_info=True)
    if not team.agent_enabled:
        return
    # Same guard as _agent_remove_env: an empty slug would make the paths below
    # the shared /workspace volume itself.
    if not slugify_branch(old_name) or not slugify_branch(new_name):
        return
    try:
        container = client.containers.get(
            get_agent_container_name(team.team_id, settings.prefix)
        )
    except docker.errors.NotFound:
        return
    except Exception:
        logger.warning("Agent checkout move failed for '%s'", old_name, exc_info=True)
        return
    for old_dir, new_dir in (
        (get_agent_checkout_dir(old_name), get_agent_checkout_dir(new_name)),
        (get_agent_upload_dir(old_name), get_agent_upload_dir(new_name)),
    ):
        if old_dir == new_dir:
            continue
        # Root: the parents belong to the shared agent user, the directories
        # to the environment.
        with contextlib.suppress(Exception):
            execute(
                container,
                [
                    "sh",
                    "-c",
                    f'[ -d "{old_dir}" ] || exit 0; rm -rf -- "{new_dir}"; '
                    f'mv -- "{old_dir}" "{new_dir}"',
                ],
                user="root",
            )


def _agent_remove_env(
    client: DockerClient, settings: Settings, team: TeamSettings, env_name: str
) -> None:
    """Remove one environment's identity, checkout, attachments and HOME.

    Its uid is retired first (never handed out again), then its running
    sessions are killed and its files removed. If the agent container cannot
    do that now (stopped, gone, or the removal fails), the uid stays pending
    and the cleanup is retried before any environment is provisioned again.
    Best-effort; the container itself keeps running (it serves other envs).
    """
    # A name that slugifies to nothing would make the checkout dir /workspace/
    # itself — never rm -rf the shared volume holding every env's checkout.
    # (clone-env.sh has the matching guard on the create side.)
    if not slugify_branch(env_name):
        logger.warning("Agent checkout removal skipped: empty slug for '%s'", env_name)
        return
    try:
        uid = agent_uids.retire_uid(team, env_name)
    except Exception:
        logger.warning("Agent identity lookup failed for '%s'", env_name, exc_info=True)
        uid = None
    try:
        container = client.containers.get(
            get_agent_container_name(team.team_id, settings.prefix)
        )
    except docker.errors.NotFound:
        return
    except Exception:
        logger.warning(
            "Agent checkout removal failed for '%s'", env_name, exc_info=True
        )
        return
    if uid is not None:
        _agent_purge_removed(container, team)
        return
    # An environment from before per-environment identities: its checkout
    # and attachments still belong to the shared agent user.
    with contextlib.suppress(Exception):
        execute(
            container,
            [
                "rm",
                "-rf",
                "--",
                get_agent_checkout_dir(env_name),
                get_agent_upload_dir(env_name),
            ],
            user="root",
        )


def _forget_agent_environment(
    client: DockerClient, settings: Settings, team: TeamSettings, env_name: str
) -> None:
    from oduflow import agent_sessions

    _agent_remove_env(client, settings, team, env_name)
    with contextlib.suppress(Exception):
        agent_sessions.clear_session(team, env_name)


def _remove_agent_container(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> None:
    """Remove the team's agent container (best-effort).

    Volumes are left intact so auth/sessions and checkouts survive.
    """
    try:
        client.containers.get(
            get_agent_container_name(team.team_id, settings.prefix)
        ).remove(force=True)
    except docker.errors.NotFound:
        pass
    except Exception:
        logger.warning("Agent container removal failed", exc_info=True)


def is_protected(settings: Settings, team: TeamSettings, env_name: str) -> bool:
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    return os.path.exists(os.path.join(workspace_path, ".protected"))


def _get_note_text(env_name: str, workspaces_dir: str) -> str:
    note_path = os.path.join(get_workspace_path(env_name, workspaces_dir), ".note")
    if os.path.exists(note_path):
        try:
            with open(note_path) as f:
                return f.read().strip()
        except OSError:
            return ""
    return ""


def protect_environment(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, Any]:
    """Mark environment as protected by creating .protected marker file."""
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    marker = os.path.join(workspace_path, ".protected")
    open(marker, "w").close()
    logger.info("Environment protected", extra={"env_name": env_name})
    return {"env_name": env_name, "protected": True}


def unprotect_environment(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, Any]:
    """Remove protection from environment by deleting .protected marker file."""
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    marker = os.path.join(workspace_path, ".protected")
    if os.path.exists(marker):
        os.remove(marker)
    logger.info("Environment unprotected", extra={"env_name": env_name})
    return {"env_name": env_name, "protected": False}


def require_environment(settings: Settings, team: TeamSettings, env_name: str) -> None:
    """Raise NotFoundError unless the team owns an environment by that name.

    The name must match exactly. Container names fold ``/`` to ``-``, so a
    lookup alone would accept ``feature-x`` for ``feature/x``, or ``prod/shop``
    for a production (which carries no branch label).
    """
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        container = client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    if container.labels.get(settings.branch_label) != env_name:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")


def get_env_token(settings: Settings, team: TeamSettings, env_name: str) -> str | None:
    """Return the per-environment MCP access token.

    Only the team registry can authorize an existing environment.
    """
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    return env_tokens.get(team, env_name)


def get_note(settings: Settings, team: TeamSettings, env_name: str) -> str:
    return _get_note_text(env_name, team.workspaces_dir)


def set_note(
    settings: Settings, team: TeamSettings, env_name: str, note: str
) -> dict[str, Any]:
    """Set or clear a note for an environment."""
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    try:
        client.containers.get(container_name)
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)
    note_path = os.path.join(workspace_path, ".note")
    note = note.strip()
    if note:
        with open(note_path, "w") as f:
            f.write(note)
    elif os.path.exists(note_path):
        os.remove(note_path)
    logger.info("Environment note updated", extra={"env_name": env_name, "note": note})
    return {"env_name": env_name, "note": note}


def _require_canonical_name(
    labels: dict[str, str], settings: Settings, env_name: str
) -> None:
    if labels.get("oduflow.service"):
        raise ConflictError(
            f"Container for '{env_name}' belongs to an auxiliary service."
        )
    canonical = labels.get(settings.branch_label)
    if isinstance(canonical, str) and canonical and canonical != env_name:
        raise ConflictError(
            f"Use this environment's recorded name '{canonical}' instead of '{env_name}'."
        )


def _revoke_environment_access(team: TeamSettings, env_name: str) -> None:
    # Both removals are idempotent. Try both even if one registry is unavailable.
    errors = (env_share.remove(team, env_name), env_tokens.remove(team, env_name))
    if any(errors):
        raise FlowError(" ".join(error for error in errors if error))


def delete_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    preserve_access: bool = False,
    delete_branch: bool = False,
) -> list[str]:
    """Tear the environment down.

    ``preserve_access=True`` (the recreate paths) keeps the environment's
    name-keyed credentials — the dashboard share secret and the scoped MCP
    token — so links and MCP clients configured against this name keep working
    on the replacement environment. Its agent UID, HOME, checkout, attachments
    and chat sessions also survive. A plain delete revokes both credentials: a *future*
    unrelated environment under the same name must not be reachable with
    credentials handed out for this one.

    ``delete_branch=True`` additionally deletes the environment's git branch
    on origin (strictly opt-in; recreate never passes it). Any refusal —
    live-mount, another environment on the branch, unmerged commits, denied
    push — is a returned warning, never a failure: git state must not block
    the teardown. The push runs only once the container and database are
    gone: it is irreversible, so a teardown that fails half-way must not
    leave a working environment whose branch no longer exists.
    """
    if is_protected(settings, team, env_name):
        raise ProtectedError(
            f"Environment '{env_name}' is protected. Unprotect it before deleting."
        )
    from oduflow.template_generations import (
        collect_best_effort,
        has_pin,
        require_no_recovery,
    )

    require_no_recovery(team, env_name)
    retained_generation = has_pin(team, env_name)

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    env_db = get_db_name(env_name, team.team_id)
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)

    # Defence in depth before the rmtree below: env_name is validated at creation,
    # but reject any name whose derived path escapes (or equals) the workspaces
    # dir — a "." / ".." env_name must never let a delete reach outside it.
    _ws_root = os.path.realpath(team.workspaces_dir)
    _target = os.path.realpath(workspace_path)
    if _target == _ws_root or os.path.commonpath([_ws_root, _target]) != _ws_root:
        raise NotFoundError(f"Environment '{env_name}' does not exist.")

    try:
        existing = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        existing = None
    container_labels = dict(existing.labels or {}) if existing is not None else {}

    # Before the first irreversible step: a production is deleted through
    # delete_production, which keeps its record, tombstone and retained
    # database consistent. Covers the dashboard route too, which reaches this
    # function without the MCP tool's namespace check.
    _reject_production_target(
        team,
        env_name,
        verb="delete",
        container_labels=container_labels,
    )

    # Never stop/remove a container that belongs to another team (issue #39).
    # Its labels cannot guide branch deletion either.
    label = container_labels.get(settings.team_label)
    if label is not None and label != team.team_id:
        existing = None
        container_labels = {}
    _require_canonical_name(container_labels, settings, env_name)
    if existing is None and not os.path.exists(workspace_path):
        raise NotFoundError(f"Environment '{env_name}' does not exist.")

    # Validate both the workspace record and the cluster's own catalog
    # before removing the container, credentials or other recovery state.
    creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
    role = creds["pg_user"]
    if not owns_dev_pg_name(settings, team, env_db) or (
        role != settings.db_user
        and not owns_dev_pg_name(settings, team, role, role=True)
    ):
        raise ConflictError(
            "Cannot verify ownership of the environment database or role."
        )
    predicate = f"d.datname = '{env_db}'"
    if role != settings.db_user:
        # A renamed environment can legitimately use its original role.
        # That role must never be dropped while it owns a different DB.
        predicate += f" OR pg_get_userbyid(d.datdba) = '{role}'"
    rows = _exec_sql(client, settings, ENV_DATABASE_OWNERS_SQL + f"WHERE {predicate};")
    for row in rows.splitlines():
        db_name, _, rest = row.partition("|")
        placement, _, owner = rest.partition("|")
        if (
            db_name != env_db
            or not owns_dev_database(settings, team, db_name, placement, owner)
            or (role != settings.db_user and owner not in {role, settings.db_user})
        ):
            raise ConflictError(
                "Cannot verify ownership of the environment database or role."
            )

    warnings: list[str] = []

    if not preserve_access:
        # Keep the container and workspace available for retry on registry errors.
        _revoke_environment_access(team, env_name)
    connect_tokens.discard_env_links(team.team_id, env_name)

    logger.info("Deleting environment", extra={"env_name": env_name})

    tunnel_manager.pause_environment(
        settings, team, env_name, delete=not preserve_access
    )

    if not preserve_access:
        _forget_agent_environment(client, settings, team, env_name)
        if team.hostname_registry_path or team.data_dir:
            release_hostname(_hostname_registry_path(team), env_name)

    if existing is not None:
        try:
            existing.stop()
            existing.remove(v=True)
        except docker.errors.NotFound:
            pass

    if not preserve_access:
        release_port(team.port_registry_path, env_name)

    try:
        _exec_sql(
            client,
            settings,
            f'DROP DATABASE IF EXISTS "{env_db}" WITH (FORCE);',
        )
    except Exception as exc:
        # Keep the workspace (including the role credentials and filestore)
        # as the retry anchor even if the container has already gone.
        invalidate_cache()
        raise FlowError(
            f'Failed to drop database "{env_db}". The workspace was retained. '
            "Check PostgreSQL and retry deletion."
        ) from exc

    if role != settings.db_user:
        try:
            _drop_pg_role(client, settings, role)
        except Exception as exc:
            msg = f'Failed to drop PG role "{role}": {exc}'
            logger.warning(msg, extra={"env_name": env_name})
            warnings.append(msg)

    if delete_branch:
        # Deliberately late: every step that can still abort the teardown
        # (agent cleanup, container stop/remove) is behind us, so the
        # irreversible push never outlives a failed delete. And before the
        # rmtree below: it pushes from the environment's own clone with the
        # team's git credentials.
        try:
            branch_warning = _maybe_delete_env_branch(
                client, settings, team, env_name, container_labels
            )
        except Exception as exc:
            branch_warning = f"The git branch was not deleted on origin: {exc}"
        if branch_warning:
            logger.warning(branch_warning, extra={"env_name": env_name})
            warnings.append(branch_warning)

    if os.path.exists(workspace_path):
        _unmount_filestore(env_name, team)
        extra_dir = os.path.join(workspace_path, "extra")
        if os.path.isdir(extra_dir):
            from oduflow.extra_addons import remove_worktree

            for repo_name in os.listdir(extra_dir):
                wt_path = os.path.join(extra_dir, repo_name)
                if os.path.isdir(wt_path):
                    remove_worktree(team, repo_name, wt_path)
        shutil.rmtree(workspace_path)
    if retained_generation:
        # Its pin is gone: free the retained filestore if nothing else uses it.
        # Callers hold the environment lock with the team (the shared team gate).
        collect_best_effort(team)

    activity.remove(team, env_name)
    invalidate_cache()
    logger.info("Environment deleted", extra={"env_name": env_name})
    return warnings


def _preflight_extras(team: TeamSettings, extras: dict[str, str] | None) -> None:
    if extras:
        from oduflow.extra_addons import ensure_shared_checkout, validate_extra_addons

        validate_extra_addons(extras)
        for repo, ref in extras.items():
            ensure_shared_checkout(team, repo, ref)


def recreate_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    allow_host_paths: bool = True,
    check_unsanitized: Callable[[TeamSettings, str, str], None] | None = None,
) -> dict[str, Any]:
    """Tear the environment down and provision it again from its recorded
    configuration (repo, image, template, extra addons, git user, env vars,
    live-mount path, hostname).

    Unlike delete + create, the environment's *identity* is kept: the dashboard
    share link and the scoped MCP token are preserved (``preserve_access``), so
    a link already handed to a client and an MCP client already configured
    against ``/mcp/<env>`` keep working on the replacement.

    Shared by the dashboard Recreate action and the MCP tool; the caller holds
    the environment lock.
    """
    if is_prod_env_name(env_name):
        raise ConflictError(
            f"Environment '{env_name}' uses a name reserved for production. "
            "Ask an operator to migrate the development environment to a "
            "name outside the production namespace."
        )

    from oduflow.docker_ops import system_ops
    from oduflow.docker_ops.client import get_client as _get_client

    client = _get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    try:
        container = client.containers.get(odoo_container_name)
        labels = container.labels
    except docker.errors.NotFound:
        raise NotFoundError(f"Environment '{env_name}' not found.")

    _require_canonical_name(labels, settings, env_name)
    validate_env_name(env_name)
    repo_url = labels.get(settings.repo_label, "")
    odoo_image = labels.get(settings.image_label, "")
    template_raw = labels.get("oduflow.template", "")
    template_name = template_raw if template_raw and template_raw != "none" else None
    extra_addons = json.loads(labels.get("oduflow.extra_addons", "{}")) or None
    git_user = labels.get("oduflow.git_user", "")
    env_vars = json.loads(labels.get("oduflow.env_vars", "{}")) or None
    local_path = labels.get("oduflow.local_path", "")
    if local_path and (not allow_host_paths or settings_module.TRANSPORT == "http"):
        raise PrerequisiteNotMetError(
            "Recreating a live-mounted environment requires the local CLI or stdio MCP."
        )
    if local_path and not settings.allow_local_path:
        raise PrerequisiteNotMetError(
            "local_path (live-mount) is disabled. Set allow_local_path = true "
            "in oduflow.toml [server] to enable it."
        )
    sanitize = (
        labels.get("oduflow.sanitize", labels.get("oduflow.stack-sanitize", "true"))
        != "false"
    )
    if not sanitize and template_name and check_unsanitized is not None:
        # The production owner may have changed the MCP copy policy since
        # creation. An unreadable provenance file must not bypass that gate.
        try:
            with open(team.get_template_metadata_path(template_name)) as stream:
                metadata = json.load(stream)
        except FileNotFoundError:
            metadata = {}
        except (ValueError, OSError) as exc:
            raise PrerequisiteNotMetError(
                f"Cannot verify the source of template '{template_name}'."
            ) from exc
        if not isinstance(metadata, dict):
            raise PrerequisiteNotMetError(
                f"Cannot verify the source of template '{template_name}'."
            )
        if metadata.get("source_production"):
            check_unsanitized(team, metadata["source_production"], template_name)
    # The environment name and the git branch it tracks can differ (several
    # environments off one branch), so recreate from the recorded branch label
    # rather than from the environment name.
    git_branch = labels.get("oduflow.git_branch", env_name)
    # The branch exists by the time the environment is created again, so the
    # new container cannot re-derive what this one knows about its origin.
    branch_provenance = {
        key: labels[key] for key in _GIT_BRANCH_PROVENANCE_LABELS if labels.get(key)
    }
    recreate_labels = dict(labels)
    if settings.routing_mode == "traefik":
        clear_hostname = _reconcile_environment_hostname_for_update(
            client, settings, team, env_name, recreate_labels
        )
        hostname = recreate_labels.get(ENV_HOSTNAME_LABEL, "")
        hostname_source = recreate_labels.get(ENV_HOSTNAME_SOURCE_LABEL, "")
        if hostname:
            hostname = validate_env_hostname(hostname)
    else:
        # A previous Traefik label is not a valid create argument in port mode.
        clear_hostname = bool(labels.get(ENV_HOSTNAME_LABEL))
        hostname = hostname_source = ""
    _assert_env_hostname_available(settings, team, env_name, hostname)

    # Check disk space BEFORE deleting the old environment: refusing here loses
    # nothing, while failing after delete_environment would destroy a working
    # environment. Conservative on purpose — the old environment's own space is
    # not yet freed at measurement time.
    est_db_bytes = system_ops.estimate_new_db_bytes(
        client, settings, team, template_name
    )
    system_ops.check_disk_space(
        client,
        settings,
        team,
        template_name,
        estimated_db_bytes=est_db_bytes,
        local_mount=bool(local_path),
        env_name=env_name,
    )

    # Same reasoning as the disk-space check: a dangling secret reference must
    # refuse the recreate here, while refusing loses nothing —
    # create_environment would only re-check after delete_environment has
    # already destroyed the working environment.
    secret_store.resolve_env_secrets(team, env_vars)
    # Same for the recorded repository URL: create_environment refuses one that
    # is not a supported remote, and an environment created before that gate
    # existed (the dashboard route used to hand the body's value straight down)
    # can hold exactly such a value. Checked here, the recreate is refused with
    # the environment still standing instead of after delete_environment.
    if repo_url and not local_path:
        from oduflow.git_ops import validate_repo_url

        validate_repo_url(repo_url)
    # Same for a stopped database server or a template without its database.
    _ensure_system_ready(client, settings, team, template_name, odoo_image)
    system_ops.check_db_quota(
        client,
        settings,
        team,
        estimated_new_db_bytes=est_db_bytes,
        replacing_database=get_db_name(env_name, team.team_id),
    )

    if local_path and not os.path.isdir(local_path):
        raise PrerequisiteNotMetError("The live-mounted checkout is missing.")
    if repo_url and not local_path:
        from oduflow.git_ops import inject_credential_user

        try:
            subprocess.run(
                [
                    "git",
                    "ls-remote",
                    "--exit-code",
                    "--heads",
                    "--",
                    inject_credential_user(repo_url, git_user),
                    f"refs/heads/{git_branch}",
                ],
                env=git_env_for_team(team.git_credentials_file(), team.ssh_dir()),
                capture_output=True,
                timeout=60,
                check=True,
            )
        except (OSError, subprocess.SubprocessError) as exc:
            raise PrerequisiteNotMetError(
                f"Cannot fetch branch '{git_branch}'. Existing environment retained."
            ) from exc
    _preflight_extras(team, extra_addons)
    image_id = resolve_image(client, odoo_image, team) if odoo_image else None

    # A legacy Traefik environment can have no port yet. Check capacity while
    # the existing environment is still intact, and retain the reservation
    # across the delete/create gap.
    # Use the inspected immutable image for the inert publication probe.
    probe_image = image_id or str(container.attrs.get("Image") or odoo_image)
    reservation = _reserve_env_port(
        client, settings, team, env_name, probe_image, container
    )
    try:
        delete_environment(settings, team, env_name, preserve_access=True)
    except BaseException:
        _rollback_env_port(team, env_name, reservation)
        raise
    try:
        result = create_environment(
            settings,
            team,
            git_branch,
            repo_url,
            odoo_image,
            env_name=env_name,
            template_name=template_name,
            extra_addons=extra_addons,
            git_user=git_user,
            env_vars=env_vars,
            local_path=local_path,
            hostname=hostname,
            hostname_source=hostname_source,
            branch_provenance=branch_provenance or None,
            auto_install_modules=[
                m
                for m in labels.get("oduflow.auto_install_modules", "").split(",")
                if m
            ]
            or None,
            stack_labels={
                k: v for k, v in labels.items() if k.startswith("oduflow.stack")
            }
            or None,
            sanitize=sanitize,
            _preflight_port=reservation,
            _image_id=image_id,
            _preserve_access=True,
        )
    except BaseException:
        # The old environment is gone and its replacement never appeared, so
        # the preserved credentials now reference nothing. Revoke them before
        # propagating: a future unrelated environment created under this name
        # must not be reachable with them (delete_environment's invariant).
        _rollback_env_port(team, env_name, reservation)
        if team.hostname_registry_path or team.data_dir:
            release_hostname(_hostname_registry_path(team), env_name)
        with contextlib.suppress(Exception):
            tunnel_manager.pause_environment(settings, team, env_name, delete=True)
        try:
            _revoke_environment_access(team, env_name)
        finally:
            invalidate_cache()
            _forget_agent_environment(client, settings, team, env_name)
        raise
    if clear_hostname and (team.hostname_registry_path or team.data_dir):
        try:
            clear_hostname_assignment(
                _hostname_registry_path(team),
                env_name,
                retain_slot=team.environment_slots > 0,
            )
        except OSError:
            logger.exception("Could not clear stale hostname for '%s'", env_name)
    return result


def _template_auto_refresh(team: TeamSettings, env_name: str) -> bool:
    from oduflow.template_sync import env_policy

    return bool(env_policy(team, env_name).get("auto_refresh", False))


def list_environments(
    settings: Settings, team: TeamSettings, *, lifecycle_env: str | None = None
) -> list[dict[str, Any]]:
    """Return full environment info, or a lightweight reaper view ("" for all)."""
    client = get_client()
    filters = {
        "label": [
            f"{settings.managed_label}=true",
            f"{settings.team_label}={team.team_id}",
        ]
    }
    if lifecycle_env:
        filters["label"].append(f"{settings.branch_label}={lifecycle_env}")
    containers = client.containers.list(
        all=True,
        filters=filters,
        ignore_removed=True,
    )

    envs: dict[str, dict[str, Any]] = {}
    for container in containers:
        if not container.name.startswith(settings.prefix):
            continue
        env_name = container.labels.get(settings.branch_label)
        if not env_name:
            continue

        if lifecycle_env is not None:
            if env_name not in envs:
                envs[env_name] = {
                    "env_name": env_name,
                    "protected": is_protected(settings, team, env_name),
                    "containers": [],
                }
            state = container.attrs.get("State", {})
            envs[env_name]["containers"].append(
                {
                    "id": container.id,
                    "status": container.status,
                    "started": state.get("StartedAt"),
                    "finished": state.get("FinishedAt"),
                }
            )
            continue

        if env_name not in envs:
            git_branch = container.labels.get("oduflow.git_branch", env_name)
            envs[env_name] = {
                "env_name": env_name,
                "branch": env_name,  # backward compat alias
                "git_branch": git_branch,
                "git_branch_created": container.labels.get(GIT_BRANCH_CREATED_LABEL)
                == "true",
                "containers": [],
                "status": "running",
                "url": None,
                "odoo_image": container.labels.get(settings.image_label, ""),
                "repo_url": sanitize_repo_url(
                    container.labels.get(settings.repo_label, "")
                ),
                "local_path": container.labels.get("oduflow.local_path", ""),
                "template_name": container.labels.get("oduflow.template", ""),
                "extra_addons": _normalize_extra_addons(
                    json.loads(container.labels.get("oduflow.extra_addons", "{}")),
                ),
                "extra_addons_revisions": json.loads(
                    container.labels.get("oduflow.extra_addons_revisions", "{}")
                ),
                "db_name": get_db_name(env_name, team.team_id),
                "protected": is_protected(settings, team, env_name),
                "auto_refresh_template": _template_auto_refresh(team, env_name),
                "auto_install_modules": container.labels.get(
                    "oduflow.auto_install_modules", ""
                ),
                "created_at": container.labels.get("oduflow.created_at", "")
                or container.attrs.get("Created", ""),
                "note": _get_note_text(env_name, team.workspaces_dir),
                "stack": container.labels.get("oduflow.stack", ""),
                "stack_resource": container.labels.get("oduflow.stack-resource", ""),
                "stack_spec_hash": container.labels.get("oduflow.stack-spec-hash", ""),
                "stack_sanitize": container.labels.get("oduflow.stack-sanitize", ""),
                "hostname": get_env_short_hostname(
                    env_name, container.labels.get(ENV_HOSTNAME_LABEL, "")
                ),
            }

        try:
            image_name = container.image.tags[0] if container.image.tags else "unknown"
        except Exception:
            image_name = container.attrs.get("Config", {}).get("Image", "unknown")

        container_info = {
            "name": container.name,
            "status": container.status,
            "image": image_name,
        }

        if "-odoo" in container.name:
            envs[env_name].update(
                _local_address(_configured_odoo_port(container, loopback_only=True))
            )
            try:
                envs[env_name]["url"] = (
                    get_env_base_url(settings, team, env_name, container)[0]
                    + "/web?debug=1"
                )
            except NotFoundError:
                # Port mode with no published port: leave the URL unset.
                pass

        envs[env_name]["containers"].append(container_info)

    if lifecycle_env is not None:
        for env in envs.values():
            env["containers"].sort(key=lambda c: c["id"])
        return list(envs.values())

    records = activity.get_all(team)
    for env_name, env in envs.items():
        total = len(env["containers"])
        running = sum(1 for c in env["containers"] if c["status"] == "running")
        if total and running == 0:
            env["status"] = "stopped"
        elif running < total:
            env["status"] = "partial"
        else:
            env["status"] = "running"
        rec = records.get(env_name.replace("/", "-"), {})
        env["last_activity"] = rec.get("last_activity", "")
        env["stopped_at"] = rec.get("stopped_at", "")
        env["stopped_by"] = rec.get("stopped_by", "")
        env["auto_stopped"] = rec.get("stopped_by") == "auto"

    return list(envs.values())


def wait_for_odoo_ready(
    settings: Settings, team: TeamSettings, env_name: str, timeout: int = 120
) -> bool:
    """Poll Odoo /web/health until it responds 200 or timeout."""
    import time
    import urllib.error
    import urllib.request

    # Path-free base URL: `get_environment_info()["url"]` ends in "/web?debug=1",
    # so appending "/web/health" to it probed "/web" instead — readiness then
    # meant "the login page renders", not "Odoo is healthy".
    try:
        base_url, _cookie_domain = get_env_base_url(settings, team, env_name)
    except NotFoundError:
        return False

    url = f"{base_url}/web/health"
    context = public_url_ssl_context(settings)
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=5, context=context) as resp:
                if resp.status == 200:
                    return True
        except Exception:
            pass
        time.sleep(2)
    return False


def ensure_running(settings: Settings, env_name: str, team: TeamSettings) -> bool:
    """Start the environment's Odoo container if it is stopped.

    Returns True when a start was needed (the caller may want to tell the
    agent the environment was woken up), False when it was already running.
    """
    # Callers reach this without the environment lock (the lock-free odoo_* and
    # http tools), so two of them can find the same stopped container at once.
    # The wake key makes read-status-then-start atomic per environment: the
    # second caller waits, then sees "running" and reports no wake-up.
    with keyed_mutex(env_wake_key(team.team_id, env_name)):
        client = get_client()
        odoo_container_name = get_resource_name(
            env_name, "odoo", settings.prefix, team.team_id
        )
        try:
            container = client.containers.get(odoo_container_name)
        except docker.errors.NotFound:
            raise NotFoundError(
                f"Environment '{env_name}' does not exist. Use create_environment first."
            )
        _assert_team_owns(container, settings, team, env_name)
        if container.status == "running":
            return False
        start_environment(settings, env_name, team)
        return True


def _assert_team_owns(
    container: Any, settings: Settings, team: TeamSettings, env_name: str
) -> None:
    """Reject operating on a container that belongs to another team.

    Defence in depth on top of team-scoped container names (issue #39): even
    if a name unexpectedly resolves across teams, the team label must match.
    The NotFound message is reused so the existence of another team's env is
    not disclosed.
    """
    label = container.labels.get(settings.team_label)
    if container.labels.get("oduflow.service") or (
        label is not None and label != team.team_id
    ):
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )


def restart_environment(
    settings: Settings, env_name: str, team: TeamSettings
) -> dict[str, str]:
    from oduflow.template_generations import require_no_recovery

    require_no_recovery(team, env_name)

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        odoo_container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )
    _assert_team_owns(odoo_container, settings, team, env_name)
    ensure_overlay_mounted(
        client,
        settings,
        team,
        env_name,
        odoo_container.labels,
        _container_image(odoo_container, settings),
    )
    odoo_container.restart()

    logger.info("Environment restarted", extra={"env_name": env_name})
    return {"odoo_container": odoo_container_name}


def stop_environment(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, Any]:
    if is_protected(settings, team, env_name):
        raise ProtectedError(
            f"Environment '{env_name}' is protected. Unprotect it before stopping."
        )
    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        odoo_container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )
    _assert_team_owns(odoo_container, settings, team, env_name)
    tunnel_manager.pause_environment(settings, team, env_name)
    odoo_container.stop()

    activity.mark_stopped(team, env_name, by="manual")
    logger.info("Environment stopped", extra={"env_name": env_name})
    return {"odoo_container": odoo_container_name, "stopped": [odoo_container_name]}


def _container_image(container: Any, settings: Settings) -> str:
    """Best-effort image reference for a container (label first, then tag)."""
    image = container.labels.get(settings.image_label, "")
    if image:
        return str(image)
    try:
        if container.image.tags:
            return str(container.image.tags[0])
    except Exception:
        pass
    return str(container.attrs.get("Config", {}).get("Image", ""))


def ensure_overlay_mounted(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    labels: dict[str, str],
    odoo_image: str,
) -> bool:
    """Re-mount an overlay-mode env's filestore if the mount is missing or stale.

    fuse-overlayfs mounts do not survive a host reboot, so a container started
    (or auto-restarted) afterwards would serve an *empty* filestore directory —
    attachments 404 and Odoo scribbles assets into the raw merged dir that a
    later remount then shadows. Returns True if a remount was performed. Only
    overlay-mode envs (an existing ``upper`` dir) are touched; copy-mode and
    already-alive mounts are left alone.
    """
    paths = get_filestore_paths(env_name, team.workspaces_dir)
    if not os.path.isdir(paths["upper"]):
        return False  # copy-mode env: nothing to overlay-mount
    if overlay_mount_state(paths["merged"]) == MOUNT_ALIVE:
        return False
    template_name = labels.get("oduflow.template", "none")
    if not template_name or template_name == "none":
        return False
    _mount_filestore(
        client,
        settings,
        team,
        env_name,
        get_db_name(env_name, team.team_id),
        odoo_image,
        {},
        template_name=template_name,
        force_overlay=True,
    )
    logger.info("Re-mounted filestore overlay", extra={"env_name": env_name})
    return True


def start_environment(
    settings: Settings, env_name: str, team: TeamSettings
) -> dict[str, Any]:
    from oduflow.template_generations import require_no_recovery

    require_no_recovery(team, env_name)

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        db_container = client.containers.get(settings.shared_db_container)
        if db_container.status != "running":
            db_container.start()
    except docker.errors.NotFound:
        raise PrerequisiteNotMetError(
            f"{settings.shared_db_container} not found. System not initialized. Restart Oduflow."
        )

    started = [settings.shared_db_container]

    try:
        odoo_container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )
    _assert_team_owns(odoo_container, settings, team, env_name)

    # A stopped env's overlay may be gone (host reboot) — remount before start,
    # or the container comes up on an empty filestore. A failed remount must
    # abort the start: running on the raw merged directory loses attachments,
    # and writes made there are hidden by a later successful remount
    # (reconcile_overlay_mounts likewise leaves such containers stopped).
    try:
        ensure_overlay_mounted(
            client,
            settings,
            team,
            env_name,
            odoo_container.labels,
            _container_image(odoo_container, settings),
        )
    except Exception as exc:
        raise PrerequisiteNotMetError(
            f"Cannot start '{env_name}': its filestore overlay could not be "
            f"re-mounted ({exc}). Starting without it would run Odoo on an "
            "empty filestore and hide any files written there."
        ) from exc

    odoo_container.start()
    started.append(odoo_container_name)

    logger.info("Environment started", extra={"env_name": env_name})
    return {"odoo_container": odoo_container_name, "started": started}


def public_url_ssl_context(settings: Settings) -> ssl.SSLContext | None:
    """Verification policy for Oduflow's own HTTPS calls to a URL it hands out.

    ``None`` means "use the default verifying context". With ``tls = {}``
    Traefik terminates HTTPS using its default certificate, which is
    self-signed unless the operator supplied one — there is no trust anchor a
    verifying client could succeed against, so every internal probe would fail
    the handshake and report the environment as unreachable. These calls only
    ever target Oduflow's own Traefik, and choosing that mode is already an
    acceptance of its certificate, so verification is disabled there. Every
    other mode keeps full verification.
    """
    if not settings.uses_default_tls_cert:
        return None
    context = ssl.create_default_context()
    context.check_hostname = False
    context.verify_mode = ssl.CERT_NONE
    return context


def get_env_base_url(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    container: Any = None,
) -> tuple[str, str]:
    """Return ``(base_url, cookie_domain)`` for an environment's Odoo web UI.

    ``base_url`` is scheme + host (+ published port) with no path; ``cookie_domain``
    is the bare host an Odoo ``session_id`` cookie must be scoped to. This is
    the single source of the URL rule (traefik subdomain vs. published host
    port): ``adopt_existing_environment``, ``create_environment``,
    ``list_environments``, ``get_environment_info`` and ``connect_as_user`` all
    build their URLs from it. Pass ``container`` when it is already in hand to
    skip the Docker lookup. ``update_environment`` is the one deliberate
    exception: right after recreating the container it builds the URL from its
    own authoritative locals instead of re-reading fresh container attrs.
    """
    if settings.routing_mode == "traefik":
        if container is None:
            client = get_client()
            try:
                container = client.containers.get(
                    get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
                )
            except docker.errors.NotFound:
                raise NotFoundError(
                    f"Environment '{env_name}' does not exist. Use create_environment first."
                )
        # The container's own router rule wins over a recompute from current
        # settings: an environment created before the team gained a
        # base_domain still routes on its old nested name, and reporting the
        # zone name would hand out a URL Traefik does not serve.
        host = container_route_host(container) or env_hostname(
            team, env_name, container.labels.get(ENV_HOSTNAME_LABEL, "")
        )
        return f"{settings.public_scheme_for(team)}://{host}", host

    # Port routing: read the container's published 8069 port. Cookies are not
    # port-scoped, so the domain is just the host.
    if container is None:
        client = get_client()
        try:
            container = client.containers.get(
                get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
            )
        except docker.errors.NotFound:
            raise NotFoundError(
                f"Environment '{env_name}' does not exist. Use create_environment first."
            )
    ports = container.attrs.get("NetworkSettings", {}).get("Ports", {}) or {}
    mappings = ports.get("8069/tcp") or []
    host_port = mappings[0].get("HostPort") if mappings else None
    if not host_port:
        raise NotFoundError(
            f"Environment '{env_name}' has no published HTTP port; "
            "is the environment running?"
        )
    return (
        f"{settings.public_scheme_for(team)}://{team.hostname}:{host_port}",
        team.hostname,
    )


def get_environment_info(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, Any]:
    from oduflow.docker_ops.stats import _get_one_container_stats

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    result: dict[str, Any] = {
        "env_name": env_name,
        "branch": env_name,  # backward compat alias
        "db_name": get_db_name(env_name, team.team_id),
        "workspace": get_workspace_path(env_name, team.workspaces_dir),
        "odoo": {"name": odoo_container_name, "running": False, "status": "not found"},
        "db": {
            "name": settings.shared_db_container,
            "running": False,
            "status": "not found",
        },
    }

    try:
        odoo_container = client.containers.get(odoo_container_name)
        result["odoo"]["status"] = odoo_container.status
        result["odoo"]["running"] = odoo_container.status == "running"

        labels = odoo_container.labels
        result["template_name"] = labels.get("oduflow.template", "none")
        result["repo_url"] = sanitize_repo_url(labels.get(settings.repo_label, ""))
        result["local_path"] = labels.get("oduflow.local_path", "")
        result["odoo_image"] = labels.get(settings.image_label, "")
        result["git_branch"] = labels.get("oduflow.git_branch", env_name)
        result["git_branch_created"] = labels.get(GIT_BRANCH_CREATED_LABEL) == "true"
        result["git_user"] = labels.get("oduflow.git_user", "")
        result["extra_addons"] = _normalize_extra_addons(
            json.loads(labels.get("oduflow.extra_addons", "{}")),
        )
        result["extra_addons_revisions"] = json.loads(
            labels.get("oduflow.extra_addons_revisions", "{}")
        )
        result["auto_install_modules"] = labels.get("oduflow.auto_install_modules", "")
        result["env_vars"] = json.loads(labels.get("oduflow.env_vars", "{}"))
        result["created_at"] = labels.get(
            "oduflow.created_at", ""
        ) or odoo_container.attrs.get("Created", "")
        result["note"] = _get_note_text(env_name, team.workspaces_dir)
        result["stack"] = labels.get("oduflow.stack", "")
        result["stack_resource"] = labels.get("oduflow.stack-resource", "")
        result["stack_spec_hash"] = labels.get("oduflow.stack-spec-hash", "")
        result["stack_sanitize"] = labels.get("oduflow.stack-sanitize", "")
        result["hostname"] = get_env_short_hostname(
            env_name, labels.get(ENV_HOSTNAME_LABEL, "")
        )

        result.update(
            _local_address(_configured_odoo_port(odoo_container, loopback_only=True))
        )
        try:
            result["url"] = (
                get_env_base_url(settings, team, env_name, odoo_container)[0]
                + "/web?debug=1"
            )
        except NotFoundError:
            # Port mode with no published port: leave the URL unset.
            pass

        stats = _get_one_container_stats(odoo_container)
        if stats:
            result["odoo"]["cpu_percent"] = stats["cpu_percent"]
            result["odoo"]["mem_usage_mb"] = stats["mem_usage_mb"]
            result["odoo"]["mem_percent"] = stats["mem_percent"]
    except docker.errors.NotFound:
        # Every field above is derived from the name alone, so without a
        # container or a workspace there is nothing real to report on.
        if not os.path.isdir(result["workspace"]):
            raise NotFoundError(
                f"Environment '{env_name}' does not exist. Use create_environment first."
            )

    rec = activity.get_all(team).get(env_name.replace("/", "-"), {})
    result["protected"] = is_protected(settings, team, env_name)
    result["last_activity"] = rec.get("last_activity", "")
    result["stopped_at"] = rec.get("stopped_at", "")
    result["stopped_by"] = rec.get("stopped_by", "")
    result["auto_stopped"] = rec.get("stopped_by") == "auto"

    try:
        db_container = client.containers.get(settings.shared_db_container)
        result["db"]["status"] = db_container.status
        result["db"]["running"] = db_container.status == "running"
        stats = _get_one_container_stats(db_container)
        if stats:
            result["db"]["cpu_percent"] = stats["cpu_percent"]
            result["db"]["mem_usage_mb"] = stats["mem_usage_mb"]
            result["db"]["mem_percent"] = stats["mem_percent"]
    except docker.errors.NotFound:
        pass

    creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
    result["db_user"] = creds["pg_user"]

    result["all_running"] = result["odoo"]["running"] and result["db"]["running"]
    return result


_LOCAL_SNAPSHOT_SKIP_DIRS = {
    ".git",
    ".mypy_cache",
    ".pytest_cache",
    ".ruff_cache",
    ".venv",
    "__pycache__",
    ".idea",
    ".vscode",
    "node_modules",
}
_LOCAL_SNAPSHOT_SKIP_SUFFIXES = (".pyc", ".pyo")


def _scan_local_snapshot(root: str) -> dict[str, dict[str, int]]:
    """Map relative paths to cheap file fingerprints for live-mount mode."""
    out: dict[str, dict[str, int]] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in _LOCAL_SNAPSHOT_SKIP_DIRS]
        for f in filenames:
            if f.endswith(_LOCAL_SNAPSHOT_SKIP_SUFFIXES):
                continue
            fp = os.path.join(dirpath, f)
            try:
                st = os.stat(fp)
            except OSError:
                continue
            out[os.path.relpath(fp, root)] = {
                "size": int(st.st_size),
                "mtime_ns": int(st.st_mtime_ns),
            }
    return out


def _local_snapshot_path(env_name: str, team: TeamSettings) -> str:
    return os.path.join(
        get_workspace_path(env_name, team.workspaces_dir), ".oduflow_local_state.json"
    )


def _load_local_snapshot(
    env_name: str, team: TeamSettings
) -> dict[str, dict[str, int]]:
    snap_path = _local_snapshot_path(env_name, team)
    if not os.path.isfile(snap_path):
        return {}
    try:
        with open(snap_path) as f:
            raw = json.load(f)
    except (json.JSONDecodeError, OSError):
        return {}

    if not isinstance(raw, dict):
        return {}

    # Current format stores {"version": 1, "files": {...}}. Older dev builds
    # stored the file map directly; accept both so existing environments recover.
    files = raw.get("files") if "files" in raw else raw
    if not isinstance(files, dict):
        return {}
    return files


def _write_local_snapshot(repo_path: str, env_name: str, team: TeamSettings) -> None:
    snap_path = _local_snapshot_path(env_name, team)
    try:
        os.makedirs(os.path.dirname(snap_path), exist_ok=True)
        with open(snap_path, "w") as f:
            json.dump(
                {
                    "version": 1,
                    "repo_path": repo_path,
                    "files": _scan_local_snapshot(repo_path),
                },
                f,
                sort_keys=True,
            )
    except OSError:
        logger.warning(
            "Could not write live-mount snapshot for %s", env_name, exc_info=True
        )


def _detect_local_changes(
    repo_path: str, env_name: str, team: TeamSettings
) -> tuple[str | None, list[str]]:
    """Return ``(base_ref, changed_files)`` for a live-mounted checkout.

    Live-mount mode is independent of Git: commits are the user's choice, and
    Oduflow tracks only what has been successfully applied to Odoo. The diff is
    computed from a per-env file snapshot and the snapshot is advanced only
    after a successful apply.
    """
    current = _scan_local_snapshot(repo_path)
    old = _load_local_snapshot(env_name, team)
    changed = sorted(
        {p for p, fingerprint in current.items() if old.get(p) != fingerprint}
        | {p for p in old if p not in current}
    )
    return None, changed


def _dev_base_conf_path(team: TeamSettings, repo_path: str) -> tuple[str, str]:
    """Resolve the dev base conf: repo ``.oduflow/odoo.conf`` > team > bundled.

    Returns ``(path, tenant_root)``. *tenant_root* is the checkout when the
    conf came from the repository, so :func:`generate_odoo_conf` knows it is
    reading a tenant's file and must not follow it out of that tree; it is
    empty for the team and bundled confs, which the operator owns.

    Always a path: :func:`_resolve_instance_conf` falls back to the bundled
    ``odoo.conf``.
    """
    repo_conf = os.path.join(repo_path, ".oduflow", "odoo.conf")
    if os.path.isfile(repo_conf):
        logger.info("Using odoo.conf from repository")
        return repo_conf, repo_path
    return str(_resolve_instance_conf("odoo.conf", team.data_dir)), ""


def _reapply_odoo_conf(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    container: Any,
) -> bool:
    """Reconstruct ``/etc/odoo/odoo.conf`` inside *container*.

    Resolves the base config (:func:`_dev_base_conf_path`), regenerates the
    merged conf with *container*'s current extra-addons paths, and copies it
    into the container. Always returns ``True``, like
    :func:`~oduflow.docker_ops.production_ops.reapply_prod_odoo_conf`: a base
    conf always exists.

    The container reads ``/etc/odoo/odoo.conf`` as a *copy* made at create/update
    time — a plain restart reuses the stale copy, so this must run before a
    restart whenever the source ``odoo.conf`` changed.
    """
    labels = container.labels if isinstance(container.labels, dict) else {}
    if labels.get("oduflow.prod") == "true":
        # Production uses its own conf chain (team odoo.prod.conf + tuned
        # worker overrides). Local import: production_ops composes env_ops helpers.
        from oduflow.docker_ops.production_ops import reapply_prod_odoo_conf

        return reapply_prod_odoo_conf(
            settings, team, labels.get("oduflow.prod_name", ""), container
        )
    repo_path = labels.get("oduflow.local_path") or get_repo_path(
        env_name, team.workspaces_dir
    )
    workspace_path = get_workspace_path(env_name, team.workspaces_dir)

    from oduflow.extra_addons import (
        generate_odoo_conf,
        resolve_extra_addons_path,
        resolve_main_addons_path,
    )

    extra_addons_json = (container.labels or {}).get("oduflow.extra_addons", "")
    extra_container_paths: list[str] = []
    if extra_addons_json:
        extra_dict = _normalize_extra_addons(json.loads(extra_addons_json))
        sources = _extra_checkout_sources(container, iter(extra_dict))
        extra_container_paths = [
            resolve_extra_addons_path(sources.get(rn, ""), rn) for rn in extra_dict
        ]
    generated_conf = os.path.join(workspace_path, "odoo.conf")
    main_addons_path = resolve_main_addons_path(repo_path)
    base_conf, base_conf_root = _dev_base_conf_path(team, repo_path)
    generate_odoo_conf(
        base_conf,
        generated_conf,
        extra_container_paths,
        main_addons_path,
        pinned=tunnel_manager.proxy_overrides(settings, team, env_name),
        odoo_image=labels.get(settings.image_label, ""),
        base_conf_root=base_conf_root,
    )
    _copy_file_to_container(container, generated_conf, "/etc/odoo")
    return True


def _dependency_failure_result(
    env_name: str,
    changed_files: list[str],
    to_install: list[str],
    to_upgrade: list[str],
    do_restart: bool,
    do_refresh: bool,
    config_changed: bool,
    exit_code: int,
    output: str,
) -> dict[str, Any]:
    """Keep the unexecuted plan after checkout has consumed its source diff."""
    arguments = {
        "env_name": env_name,
        "install": ",".join(to_install),
        "upgrade": ",".join(to_upgrade),
        "restart": do_restart or do_refresh or config_changed,
    }
    return {
        "action": "error",
        "exit_code": exit_code,
        "env_name": env_name,
        "changed_files": changed_files,
        "pending_actions": {
            "install": to_install,
            "upgrade": to_upgrade,
            "restart": do_restart,
            "refresh": do_refresh,
            "config_changed": config_changed,
        },
        "retry": [
            {"tool": "update_environment", "arguments": {"env_name": env_name}},
            {"tool": "pull_and_apply", "arguments": arguments},
        ],
        "message": (
            "Dependency installation failed; module actions were not run. "
            f"Fix the dependency error, run update_environment for '{env_name}' "
            "to restore dependencies, then call pull_and_apply explicitly with "
            + json.dumps(arguments)
            + ". The automatic diff has already been consumed."
        ),
        "output": output,
    }


def _failure_details(
    dep_units: list[tuple[str, str]] | None,
    dep_exit: int,
    dep_logs: list[str],
    failed_step: str = "",
    failed_output: str = "",
) -> dict[str, Any]:
    """Diagnostic keys of an :func:`_apply_actions` result.

    ``failed_step`` names the step whose code the result reports as
    ``exit_code`` (``install`` / ``upgrade``, else ``dependencies``) and
    ``failed_step_output`` is that step's own output, not the combined log.
    ``dependencies_exit_code`` is reported whenever a reinstall ran, so a
    failed module command can be told apart from one that failed because a
    dependency did not install.
    """
    details: dict[str, Any] = {}
    if dep_units:
        details["dependencies_exit_code"] = dep_exit
    if not failed_step and dep_exit:
        failed_step = "dependencies"
        failed_output = "\n".join(log for log in dep_logs if "FAILED" in log)
    if failed_step:
        details["failed_step"] = failed_step
        details["failed_step_output"] = failed_output
    return details


def _apply_actions(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    odoo_container_name: str,
    *,
    to_install: list[str],
    to_upgrade: list[str],
    do_restart: bool,
    changed_files: list[str],
    do_refresh: bool = False,
    config_changed: bool = False,
    dep_units: list[tuple[str, str]] | None = None,
    deps_changed: bool | None = None,
) -> dict[str, Any]:
    """Run install/upgrade/restart and build the result dict (shared by the
    explicit and auto paths of :func:`pull_environment`).

    ``dep_units`` lists the ``(host_path, container_base)`` repos whose
    dependencies must be checked. ``deps_changed=False`` distinguishes a full
    restore from changed descriptors: repos without dependencies do not restart
    a fresh container merely because they were checked."""
    from oduflow.docker_ops.odoo_ops import (
        install_odoo_modules,
        upgrade_odoo_modules,
    )

    # Restoring a fresh container checks every repo, even ones without any
    # dependency files. That is different from a changed descriptor (including
    # a deleted one), which still requires a restart on an ordinary pull.
    if deps_changed is None:
        deps_changed = bool(dep_units)
    # Reinstall apt/pip deps up front so a subsequent module install/upgrade can
    # import newly-added libs (same apt-then-pip order as create/update). Never
    # restart here — a single restart happens in the branches below.
    dep_logs: list[str] = []
    dep_exit = 0
    if dep_units:
        dep_container = client.containers.get(odoo_container_name)
        dep_exit, _, dep_logs = _install_repo_dependencies(dep_container, dep_units)
        if dep_exit:
            return {
                **_dependency_failure_result(
                    env_name,
                    changed_files,
                    to_install,
                    to_upgrade,
                    do_restart,
                    do_refresh,
                    config_changed,
                    dep_exit,
                    "\n".join(dep_logs),
                ),
                # Diagnostic keys the production deploy record reads
                # (failed_step / failed_step_output / dependencies_exit_code).
                **_failure_details(dep_units, dep_exit, dep_logs),
            }

    if to_install or to_upgrade:
        messages: list[str] = []
        odoo_output_parts: list[str] = []
        # Keep the FIRST non-zero code: a failed install followed by a
        # successful upgrade must still report failure. Callers treat this as
        # the whole apply's status (the compact pull_and_apply summary hides the
        # log behind an output_id, and the live-mount snapshot is only written
        # on 0), so a later success must not overwrite an earlier failure.
        apply_exit_code = 0
        # The command that set apply_exit_code, with its own output: a
        # production deploy records both, since its caller may be gone (an MCP
        # client timeout, a webhook) by the time the command fails.
        failed_step, failed_output = "", ""
        if to_install:
            res = install_odoo_modules(settings, team, env_name, *to_install)
            if res["exit_code"] and not apply_exit_code:
                apply_exit_code = res["exit_code"]
                failed_step, failed_output = "install", res.get("output", "")
            if res["exit_code"]:
                messages.append(
                    f"Module install FAILED (exit {res['exit_code']}): "
                    f"{','.join(to_install)}."
                )
            else:
                messages.append(f"Installed modules: {','.join(to_install)}")
            if res.get("output"):
                odoo_output_parts.append(res["output"])
        if to_upgrade:
            res = upgrade_odoo_modules(settings, team, env_name, *to_upgrade)
            if res["exit_code"] and not apply_exit_code:
                apply_exit_code = res["exit_code"]
                failed_step, failed_output = "upgrade", res.get("output", "")
            if res["exit_code"]:
                messages.append(
                    f"Module upgrade FAILED (exit {res['exit_code']}): "
                    f"{','.join(to_upgrade)}."
                )
            else:
                messages.append(f"Upgraded modules: {','.join(to_upgrade)}")
            if res.get("output"):
                odoo_output_parts.append(res["output"])
        if dep_logs:
            messages.insert(0, "Reinstalled dependencies.")
        container = client.containers.get(odoo_container_name)
        if config_changed and _reapply_odoo_conf(settings, team, env_name, container):
            messages.append("Reapplied odoo.conf.")
        container.restart()
        messages.append("Container restarted.")
        logger.info(
            "Container restarted after module update", extra={"env_name": env_name}
        )
        return {
            "action": "install" if to_install else "upgrade",
            "modules_installed": to_install,
            "modules_upgraded": to_upgrade,
            "exit_code": apply_exit_code,
            "changed_files": changed_files,
            "message": " ".join(messages),
            "output": "\n".join(dep_logs + odoo_output_parts),
            **_failure_details(
                dep_units, dep_exit, dep_logs, failed_step, failed_output
            ),
        }

    if do_restart or deps_changed or dep_logs:
        container = client.containers.get(odoo_container_name)
        reapplied = config_changed and _reapply_odoo_conf(
            settings, team, env_name, container
        )
        container.restart()
        logger.info("Container restarted", extra={"env_name": env_name})
        parts: list[str] = []
        if reapplied:
            parts.append("Reapplied odoo.conf.")
        if dep_logs:
            parts.append("Reinstalled dependencies.")
        elif deps_changed:
            # A dependency file changed but nothing was installed (e.g. it was
            # deleted, or only removed lines). Removed packages are not
            # uninstalled until the container is rebuilt (update_environment).
            parts.append("Dependencies changed.")
        parts.append("Container restarted.")
        return {
            "action": "restart",
            "changed_files": changed_files,
            "message": " ".join(parts),
            "output": "\n".join(dep_logs),
            "exit_code": dep_exit,
            **_failure_details(dep_units, dep_exit, dep_logs),
        }

    if do_refresh:
        return {
            "action": "refresh",
            "changed_files": changed_files,
            "message": (
                "Only XML/JS changes detected. Refresh your browser "
                "(--dev=xml is active)."
            ),
        }
    return {
        "action": "none",
        "changed_files": changed_files,
        "message": (
            "Only Markdown files changed. No Odoo action required."
            if changed_files
            else "No changes detected."
        ),
    }


def _owning_module(file_path: str, unit_path: str) -> str | None:
    """The module that owns *file_path*, or None for a file outside any module.

    Stricter than ``git_analysis._get_module_name``, which falls back to the
    top-level directory: a live ``tools/patch.py`` must not be mistaken for an
    uninstalled module named ``tools``. Only a top-level directory that no
    longer exists (a module this pull removed) keeps that fallback.
    """
    parts = file_path.split("/")
    if len(parts) < 2:
        return None
    dir_parts = parts[:-1]
    for i in range(len(dir_parts), 0, -1):
        if os.path.isfile(os.path.join(unit_path, *dir_parts[:i], "__manifest__.py")):
            return dir_parts[i - 1]
    if os.path.isdir(os.path.join(unit_path, parts[0])):
        return None
    return parts[0]


def _residual_action(recommendation: dict[str, Any]) -> str:
    """What a recommendation still needs once its module operations are gone.

    An ``install``/``upgrade`` action masks the lesser changes that came with
    it: a changed ``.py`` (restart) or view XML / JS (refresh).
    """
    action = str(recommendation.get("action", "none"))
    if action not in ("install", "upgrade"):
        return action
    details = recommendation.get("details") or {}
    if (
        details.get("py_changed")
        or details.get("restart_required")
        or details.get("deps_changed")
    ):
        return "restart"
    if details.get("xml_hot") or details.get("js_changed"):
        return "refresh"
    return "none"


def _narrow_auto_plan(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    unit_recs: list[tuple[tuple[str, str | None, list[str]], dict[str, Any]]],
    *,
    is_production: bool,
) -> tuple[dict[str, Any], list[str]]:
    """Narrow an auto-classified module plan to what the database can act on.

    Auto mode derives module names purely from changed file paths, but an
    extra-addons repo bundles many modules of which only a few are installed,
    and a routine fast-forward touches lots of them. Upgrading an uninstalled
    module is a hard preflight error in the apply step (and installing one was
    never asked for), so the plan is narrowed instead of failing the whole
    apply; explicit install/upgrade requests keep the strict error.

    Files of uninstalled modules are inert (Odoo never loads them), so they
    are dropped and the rest of each unit is classified again: a JS change in
    an installed module still refreshes, and a live ``.py`` still restarts,
    when the merged ``upgrade`` was only for an uninstalled module. A module
    the classifier calls new but the database already has (moved between
    directories or repos, so git found no old manifest) is upgraded instead.
    A production never auto-installs.

    ``unit_recs`` pairs each ``(repo_path, base_ref, files)`` classification
    unit with its :func:`~oduflow.git_analysis.recommend` result. Returns the
    narrowed plan in the :func:`~oduflow.git_analysis.merge_recommendations`
    shape, plus warnings naming what was skipped.
    """
    from oduflow.docker_ops.odoo_ops import _MODULE_NAME_RE, _get_module_states
    from oduflow.git_analysis import merge_recommendations, recommend

    new_modules = {m for _unit, rec in unit_recs for m in rec["modules_to_install"]}
    names = set(new_modules)
    owners: list[list[str | None]] = []
    for (unit_path, _ref, files), rec in unit_recs:
        unit_owners = [_owning_module(f, unit_path) for f in files]
        owners.append(unit_owners)
        names.update(m for m in unit_owners if m)
        names.update(rec["modules_to_upgrade"])

    # A data file can sit outside any module. Invalid directory names
    # cannot be passed to the upgrade command, even when lookup fails.
    invalid = {m for m in names if not _MODULE_NAME_RE.fullmatch(m)}
    lookup = tuple(sorted(names - invalid))
    states: dict[str, str] = {}
    if lookup:
        try:
            states = _get_module_states(settings, team, env_name, lookup)
        except Exception as exc:
            # Best-effort narrowing: without the database the plan stays as
            # classified, and the apply step's own preflight reports the failure.
            logger.warning(
                "Could not read module states to narrow the auto plan (%s); "
                "applying it unfiltered",
                exc,
                extra={"env_name": env_name},
            )
            lookup = ()
    known = set(lookup)

    def installed(module: str) -> bool:
        return states.get(module) in ("installed", "to upgrade")

    def inert(module: str | None) -> bool:
        # A dev environment still auto-installs new modules: their files stay.
        return (
            module is not None
            and module in known
            and not installed(module)
            and (is_production or module not in new_modules)
        )

    dropped: set[str] = set()
    recs: list[dict[str, Any]] = []
    for ((unit_path, ref, files), rec), unit_owners in zip(unit_recs, owners):
        unit_dropped = {m for m in unit_owners if m is not None and inert(m)}
        if unit_dropped:
            dropped |= unit_dropped
            kept = [f for f, m in zip(files, unit_owners) if m not in unit_dropped]
            rec = recommend(kept, unit_path, ref)
        recs.append(rec)

    skipped_new = dropped & new_modules
    not_installed = dropped - new_modules
    narrowed: list[dict[str, Any]] = []
    for rec in recs:
        to_install: list[str] = []
        to_upgrade: list[str] = []
        for module in rec["modules_to_upgrade"]:
            if module in invalid:
                continue
            if module in known and not installed(module):
                not_installed.add(module)
            else:
                to_upgrade.append(module)
        for module in rec["modules_to_install"]:
            if module in invalid:
                continue
            if installed(module):
                to_upgrade.append(module)
            elif is_production:
                skipped_new.add(module)
            else:
                to_install.append(module)
        if to_install or to_upgrade:
            action = "install" if to_install else "upgrade"
        else:
            action = _residual_action(rec)
        narrowed.append(
            {
                **rec,
                "action": action,
                "modules_to_install": to_install,
                "modules_to_upgrade": to_upgrade,
            }
        )

    warnings: list[str] = []
    if invalid:
        warnings.append(f"Skipped invalid module names: {', '.join(sorted(invalid))}.")
    if skipped_new:
        warnings.append(
            "Skipped new modules (auto mode never installs modules on a "
            f"production): {', '.join(sorted(skipped_new))}. Install explicitly "
            "with update_production(install=...) if they are wanted."
        )
    if not_installed:
        warnings.append(
            "Skipped modules that are not installed in this database: "
            f"{', '.join(sorted(not_installed))}. Auto mode only upgrades "
            "installed modules; install them explicitly if they are wanted."
        )
    return merge_recommendations(narrowed), warnings


def _apply_marker(team: TeamSettings, env_name: str) -> pathlib.Path:
    return (
        pathlib.Path(get_workspace_path(env_name, team.workspaces_dir))
        / ".pending-apply.json"
    )


def _pending_apply(team: TeamSettings, env_name: str) -> dict[str, Any]:
    try:
        pending = json.loads(_apply_marker(team, env_name).read_text())
    except FileNotFoundError:
        return {}
    if not isinstance(pending, dict):
        raise PrerequisiteNotMetError("The pending module update record is unreadable.")
    return pending


def pull_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    install: list[str] | None = None,
    upgrade: list[str] | None = None,
    restart: bool = False,
    strict: bool = False,
    presynced: tuple[str, list[str]] | None = None,
    before_apply: Callable[[], None] | None = None,
    reinstall_all_deps: bool = False,
    rename_to: str | None = None,
) -> dict[str, Any]:
    """Sync code into an environment and apply the right Odoo action.

    Code-delivery mode is chosen from the env's labels:

    * **git** (default) — ``git pull`` the branch into the managed clone. Dev
      extra-addons resolve to immutable shared SHA checkouts; production keeps
      its private mutable worktrees for independent rollback.
    * **live-mount** (``oduflow.local_path`` label, gated by allow_local_path) — the
      agent's checkout is already bind-mounted, so there is nothing to pull;
      changes are detected from Oduflow's last successful local snapshot.

    ``presynced`` is for callers that already moved the checkout themselves and
    hold the resulting ``(old_head, changed_files)`` — currently
    :func:`switch_environment_branch`. Pulling again would find the clone
    already at origin's tip and report "up to date", losing the very diff that
    has to be applied, so the sync step is skipped and those values are used.

    ``reinstall_all_deps`` restores dependencies after a caller recreated the
    container. All mounted repos are installed, even with an empty diff. A
    strict refusal still restores the currently mounted code's dependencies,
    but does not switch pending extra mounts or apply Odoo module actions.

    ``rename_to`` combines a same-branch rename with any extra-mount recreate,
    after strict guardrails accept the action and before module actions run.

    Action selection:

    * **explicit** — when any of ``install`` / ``upgrade`` / ``restart`` is
      given, do exactly that. A guardrail compares the request against what the
      changed files suggest and returns non-blocking ``warnings`` (or, with
      ``strict=True``, refuses with ``action="blocked"``).
    * **auto** — otherwise fall back to ``classify_changes`` in git mode or
      path-only ``shallow_classify`` in live-mount mode.

    ``before_apply`` runs once, after the code is synced and the action is
    decided, and only when something will be applied (an explicit action, or
    an auto action other than ``none``). Production hangs its pre-update
    snapshot here, so a deploy with nothing to apply never pays for it.
    """
    from oduflow.fsutil import atomic_write_private_json
    from oduflow.git_analysis import (
        _is_active_dep_file,
        guardrail_warnings,
        merge_recommendations,
        recommend,
    )
    from oduflow.git_ops import diff_names, pull_repo

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    try:
        container_obj = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    _assert_team_owns(container_obj, settings, team, env_name)
    local_path = container_obj.labels.get("oduflow.local_path", "")
    is_local = bool(local_path)
    is_production = container_obj.labels.get("oduflow.prod") == "true"
    repo_path = local_path or get_repo_path(env_name, team.workspaces_dir)

    if not os.path.isdir(repo_path):
        raise NotFoundError(
            f"Repository for environment '{env_name}' not found at {repo_path}"
        )

    # --- 1. Sync code + detect changed files and a diff base ---
    # Each (repo_path, base_ref, files) unit is classified against its OWN repo
    # and old HEAD; extra-addon checkouts must not be classified against the main
    # repo's tree or their changes are misread (issue #51).
    classify_units: list[tuple[str, str | None, list[str]]] = []
    pending_extra_checkouts: dict[str, str] = {}
    pending_extra_revisions: dict[str, str] = {}
    extra_mount_switch_needed = False
    # A checkout can move before dependencies or module upgrades succeed.
    # Retain the last applied base outside the bind mount until all steps pass.
    tracked = not is_local and not is_production
    pending = _pending_apply(team, env_name) if tracked else {}
    retry_head = pending.get("head")
    reinstall_all_deps = reinstall_all_deps or bool(pending.get("dependencies"))

    def remember_base(head: str) -> None:
        if not tracked:
            return
        pending.setdefault("head", head)
        if reinstall_all_deps:
            pending["dependencies"] = True
        atomic_write_private_json(str(_apply_marker(team, env_name)), pending)

    def complete_apply() -> None:
        if tracked and pending:
            _apply_marker(team, env_name).unlink(missing_ok=True)

    if is_local:
        _trace("pull_environment(%s): live-mount, detecting local changes", env_name)
        base_ref, all_changed = _detect_local_changes(repo_path, env_name, team)
        classify_units.append((repo_path, base_ref, all_changed))
        main_changed_files = all_changed
    else:
        if presynced is not None:
            _trace("pull_environment(%s): using pre-synced checkout", env_name)
            old_head, changed_files = presynced
        else:
            _trace("pull_environment(%s): git pull started", env_name)
            git_branch = container_obj.labels.get("oduflow.git_branch", env_name)
            old_head, changed_files = pull_repo(
                repo_path,
                git_branch,
                cred_file=team.git_credentials_file(),
                before_reset=remember_base if tracked else None,
            )
        if tracked and (changed_files or reinstall_all_deps):
            remember_base(old_head)
        if retry_head and retry_head != old_head:
            old_head = retry_head
            changed_files = diff_names(repo_path, old_head)
        base_ref = old_head
        classify_units.append((repo_path, old_head, changed_files))

        all_changed = changed_files
        # Main-repo files for the per-repo dependency check below (extra-addons
        # checkouts contribute their own units via extra_dep_candidates).
        main_changed_files = changed_files

    try:
        extra_addons = _normalize_extra_addons(
            json.loads(container_obj.labels.get("oduflow.extra_addons", "{}"))
        )
    except (json.JSONDecodeError, TypeError):
        extra_addons = {}

    extra_changed_files: list[str] = []
    # (host_path, container_base, changed_files) per extra repo, for the
    # per-repo dependency-descriptor check below.
    extra_dep_candidates: list[tuple[str, str, list[str]]] = []
    if extra_addons:
        if is_production:
            # Production retains one mutable worktree per deployment. Its
            # deploy log records these HEADs and rollback resets them in place.
            from oduflow.extra_addons import pull_extra_worktree

            extra_dir = os.path.join(
                get_workspace_path(env_name, team.workspaces_dir), "extra"
            )
            for repo_name, branch in extra_addons.items():
                wt_path = os.path.join(extra_dir, repo_name)
                if not os.path.isdir(wt_path):
                    continue
                extra_old, extra_files = pull_extra_worktree(
                    team, repo_name, branch, wt_path
                )
                extra_changed_files.extend(extra_files)
                if extra_files:
                    classify_units.append((wt_path, extra_old, extra_files))
                    extra_dep_candidates.append(
                        (wt_path, f"/mnt/extra-addons-{repo_name}", extra_files)
                    )
        else:
            from oduflow.extra_addons import checkout_revision, ensure_shared_checkout

            try:
                stored_revisions = json.loads(
                    container_obj.labels.get("oduflow.extra_addons_revisions", "{}")
                )
            except (json.JSONDecodeError, TypeError):
                stored_revisions = {}
            if not isinstance(stored_revisions, dict):
                stored_revisions = {}
            if tracked and "extras" not in pending:
                pending["extras"] = dict(stored_revisions)
                remember_base(old_head)
            current_sources = _extra_checkout_sources(container_obj, iter(extra_addons))
            for repo_name, branch in extra_addons.items():
                source = current_sources.get(repo_name, "")
                current_revision = str(
                    pending.get("extras", stored_revisions).get(repo_name, "")
                )
                if not current_revision and source:
                    current_revision = checkout_revision(source)
                checkout = ensure_shared_checkout(
                    team,
                    repo_name,
                    branch,
                    current_revision=current_revision,
                )
                checkout_path = str(checkout["path"])
                revision = str(checkout["revision"])
                pending_extra_checkouts[repo_name] = checkout_path
                pending_extra_revisions[repo_name] = revision
                extra_mount_switch_needed = extra_mount_switch_needed or (
                    source != checkout_path or current_revision != revision
                )
                extra_files = list(checkout["changed_files"])
                extra_changed_files.extend(extra_files)
                if extra_files:
                    classify_units.append(
                        (checkout_path, current_revision or None, extra_files)
                    )
                    extra_dep_candidates.append(
                        (checkout_path, f"/mnt/extra-addons-{repo_name}", extra_files)
                    )

    all_changed = all_changed + extra_changed_files

    _trace(
        "pull_environment(%s): %d changed files: %s",
        env_name,
        len(all_changed),
        all_changed,
    )
    if extra_mount_switch_needed or rename_to:
        # Both recreate the container below. Refuse before any action runs,
        # keeping the pulled code's base so that a retry applies the same diff.
        routing_problems = mcp_routing_problems(settings)
        if routing_problems:
            if tracked:
                remember_base(old_head)
            raise PrerequisiteNotMetError(
                mcp_routing_refusal(
                    "pull_and_apply",
                    routing_problems,
                    settings,
                    "pulled the code but did not recreate the container or apply "
                    "it; a retry applies the same changes",
                )
            )

    # --- 2. Determine actions: explicit (agent-driven) vs auto (classify) ---
    explicit = bool(install) or bool(upgrade) or restart
    # Per-unit results are kept: auto mode re-classifies a unit when it drops
    # the files of modules this database never installed.
    unit_recs = [
        ((rp, ref, files), recommend(files, rp, ref))
        for rp, ref, files in classify_units
        if files
    ]
    recommended = (
        merge_recommendations(rec for _unit, rec in unit_recs)
        if all_changed
        else {"action": "none", "modules_to_install": [], "modules_to_upgrade": []}
    )
    # A changed .oduflow/odoo.conf must be reconstructed and re-copied into the
    # container before any restart (a plain restart reuses the stale copy).
    details = recommended.get("details")
    config_changed = isinstance(details, dict) and bool(details.get("restart_required"))
    # A changed dependency descriptor (requirements.txt / apt_packages.txt) in
    # the main repo or an extra-addons repo must reinstall apt/pip deps into
    # the running container and restart. Checked per repo — the "active" rule
    # (.oduflow/ shadows the repo root) applies within each repo separately;
    # applies to both explicit and auto modes (a prerequisite, not an agent action).
    # With reinstall_all_deps the full list (one container inspection per extra
    # repo) is computed lazily below, only once it is clear the container
    # survives: an extra-mount switch or rename recreates it, and
    # update_environment then reinstalls every repo's dependencies itself.
    dep_units: list[tuple[str, str]] = []
    if not reinstall_all_deps:
        if any(_is_active_dep_file(f, repo_path) for f in main_changed_files):
            dep_units.append((repo_path, "/mnt/extra-addons"))
        for dep_host, dep_base, dep_files in extra_dep_candidates:
            if any(_is_active_dep_file(f, dep_host) for f in dep_files):
                dep_units.append((dep_host, dep_base))

    warnings: list[str] = []
    do_refresh = False
    auto_narrowed = False
    if explicit:
        to_install = list(install or [])
        to_upgrade = list(upgrade or [])
        do_restart = bool(restart)
        if all_changed:
            warnings = guardrail_warnings(
                recommended, to_install, to_upgrade, do_restart
            )
        if strict and warnings:
            recovery: dict[str, Any] = {}
            if reinstall_all_deps:
                recovery = _apply_actions(
                    client,
                    settings,
                    team,
                    env_name,
                    odoo_container_name,
                    to_install=[],
                    to_upgrade=[],
                    do_restart=False,
                    changed_files=all_changed,
                    dep_units=_environment_dependency_paths(
                        container_obj, repo_path, extra_addons
                    ),
                    deps_changed=False,
                )
                if recovery.get("exit_code"):
                    # Recovery itself applied no modules. Retain the original
                    # plan and guardrail warnings, rather than its empty lists;
                    # the dict merge keeps recovery's diagnostic keys
                    # (failed_step etc.) while replacing the plan.
                    recovery = {
                        **recovery,
                        **_dependency_failure_result(
                            env_name,
                            all_changed,
                            to_install,
                            to_upgrade,
                            do_restart,
                            do_refresh,
                            config_changed,
                            recovery["exit_code"],
                            recovery["output"],
                        ),
                    }
                    recovery["warnings"] = warnings
                    return recovery
            return {
                "action": "blocked",
                "warnings": warnings,
                "changed_files": all_changed,
                "output": recovery.get("output", ""),
                "message": (
                    (
                        "Restored dependencies for the currently mounted code. "
                        if recovery.get("output")
                        else ""
                    )
                    + "Guardrail (strict) blocked apply: the requested action looks "
                    "incomplete for the detected changes. Re-call with the suggested "
                    "install/upgrade, or pass strict=False to apply anyway."
                ),
            }
    else:
        if not all_changed and not reinstall_all_deps and not rename_to:
            if extra_mount_switch_needed:
                # install_dependencies is on because this recreates the
                # container, and pip --user packages live in the container
                # filesystem (/var/lib/odoo/.local/lib), not in a volume — a
                # recreate destroys them. update_environment reinstalls apt +
                # pip for the main repo and every extra checkout from the new
                # mount sources, which is exactly the recovery needed here.
                if tracked:
                    pending["dependencies"] = True
                    remember_base(old_head)
                updated = update_environment(
                    settings,
                    team,
                    env_name,
                    extra_checkout_overrides=pending_extra_checkouts,
                    extra_revision_overrides=pending_extra_revisions,
                    pull_image=False,
                    install_dependencies=True,
                )
                _cleanup_legacy_extra_worktrees(
                    team, env_name, iter(pending_extra_checkouts)
                )
                if updated.get("exit_code"):
                    return _dependency_failure_result(
                        env_name,
                        all_changed,
                        [],
                        [],
                        False,
                        False,
                        False,
                        updated["exit_code"],
                        "\n".join(updated["setup_logs"]),
                    )
                complete_apply()
                return {
                    "action": "none",
                    "extra_addons_cache_migrated": True,
                    "output": "\n".join(updated.get("setup_logs", [])),
                    "message": (
                        "Already up to date. Extra-addons mounts now use the "
                        "shared immutable checkout cache."
                    ),
                }
            complete_apply()
            return {
                "action": "none",
                "message": (
                    "No local changes detected." if is_local else "Already up to date."
                ),
            }
        to_install = list(recommended.get("modules_to_install", []))
        to_upgrade = list(recommended.get("modules_to_upgrade", []))
        do_restart = recommended.get("action") == "restart"
        do_refresh = recommended.get("action") == "refresh"
        if to_install or to_upgrade:
            narrowed, narrow_warnings = _narrow_auto_plan(
                settings, team, env_name, unit_recs, is_production=is_production
            )
            warnings.extend(narrow_warnings)
            auto_narrowed = bool(narrow_warnings)
            to_install = list(narrowed["modules_to_install"])
            to_upgrade = list(narrowed["modules_to_upgrade"])
            do_restart = narrowed["action"] == "restart"
            do_refresh = narrowed["action"] == "refresh"

    if before_apply is not None and (
        explicit
        or to_install
        or to_upgrade
        or do_restart
        or do_refresh
        or dep_units
        or extra_mount_switch_needed
        or rename_to
    ):
        before_apply()

    # --- 3. Switch immutable mounts, then execute ---
    # Do this only after strict guardrails have accepted the requested action.
    # The checkout itself was prepared off to the side and is safe to cache even
    # when strict mode blocks without touching the running container.
    setup_logs: list[str] = []
    identity: dict[str, Any] = {}
    if extra_mount_switch_needed or rename_to:
        # See the note on the early-return recreate above: the container is
        # replaced, so its pip --user packages go with it and have to be
        # reinstalled unconditionally, not just for the repos whose dependency
        # descriptor happens to be in this diff.
        recreate_kwargs: dict[str, Any] = {}
        if extra_mount_switch_needed:
            recreate_kwargs.update(
                extra_checkout_overrides=pending_extra_checkouts,
                extra_revision_overrides=pending_extra_revisions,
            )
        if rename_to:
            recreate_kwargs["rename_to"] = rename_to
        if tracked:
            pending["dependencies"] = True
            remember_base(old_head)
        updated = update_environment(
            settings,
            team,
            env_name,
            pull_image=False,
            install_dependencies=True,
            **recreate_kwargs,
        )
        setup_logs = updated.get("setup_logs", [])
        if rename_to:
            identity = {"env_name": rename_to, "renamed_from": env_name}
            env_name = rename_to
            odoo_container_name = get_resource_name(
                env_name, "odoo", settings.prefix, team.team_id
            )
        # The new container already has every repo's dependencies, including
        # those whose descriptors changed. Do not install them a second time.
        dep_units = []
        _cleanup_legacy_extra_worktrees(team, env_name, iter(pending_extra_checkouts))
        if updated.get("exit_code"):
            result = _dependency_failure_result(
                env_name,
                all_changed,
                to_install,
                to_upgrade,
                do_restart,
                do_refresh,
                config_changed,
                updated["exit_code"],
                "\n".join(setup_logs),
            )
            result.update(identity)
            result["warnings"] = warnings
            return result
    elif reinstall_all_deps:
        # The container survives this pull, so restore every repo's
        # dependencies into it (deferred from above).
        dep_units = _environment_dependency_paths(
            container_obj, repo_path, extra_addons
        )

    result = _apply_actions(
        client,
        settings,
        team,
        env_name,
        odoo_container_name,
        to_install=to_install,
        to_upgrade=to_upgrade,
        do_restart=do_restart,
        do_refresh=do_refresh,
        changed_files=all_changed,
        config_changed=config_changed,
        dep_units=dep_units,
        deps_changed=bool(dep_units) and not reinstall_all_deps,
    )
    result.update(identity)
    if setup_logs:
        result["dependencies_restored"] = True
        result["output"] = "\n".join(setup_logs + [result.get("output", "")]).rstrip()
        result["message"] = "Reinstalled dependencies. " + result["message"]
    if warnings:
        result["warnings"] = warnings
    if auto_narrowed and result.get("action") == "none":
        # The default "none" message blames Markdown files; here the pull did
        # change code, it just belongs to modules this database never installed.
        result["message"] = (
            "Nothing to apply: the pulled changes only touch modules that are "
            "not installed in this database (see warnings)."
        )
    if int(result.get("exit_code", 0)) == 0:
        complete_apply()
        if is_local:
            _write_local_snapshot(repo_path, env_name, team)
    return result


def switch_environment_branch(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    branch: str,
    *,
    install: list[str] | None = None,
    upgrade: list[str] | None = None,
    restart: bool = False,
    strict: bool = False,
    extra_addons: dict[str, str] | None = None,
    new_name: str | None = None,
) -> dict[str, Any]:
    """Point an existing environment at another git branch and apply the diff.

    The environment is the reusable unit. Its database, filestore, hostname,
    ports, credentials and scoped MCP token all stay exactly as they are — only
    the code it serves changes. That is what turns a finished branch's
    environment into the starting point for the next task instead of something
    to delete and provision again ([[0048]] pooled the hostname; this pools the
    whole environment).

    Order matters:

    1. Fetch the target branch. A branch that was never pushed fails here, with
       nothing mutated.
    2. Flip the ``oduflow.git_branch`` label — deliberately *before* the
       checkout. Labels are frozen at container creation, so this recreates the
       container; if it fails, the environment is still on the old branch in
       both label and tree. The reverse order would leave a switched tree that
       the next pull silently resets back to the old branch.
    3. Check out the branch and hand the resulting diff to
       :func:`pull_environment`, so the switch shares one implementation of
       classification, the guardrail, extra-addons mounts and apply.

    ``new_name`` optionally renames the environment along the way, so a slot
    whose name still echoes a finished branch can be relabelled instead of
    re-provisioned. It rides on the same container recreate as the label flip
    (step 2), which keeps the whole switch at one recreate; everything after
    that point works under the new name.
    """
    from oduflow.git_ops import checkout_branch, fetch_branch, is_git_repository

    # Productions deploy from productions.json and keep a deploy log for
    # rollback; moving their branch behind that record would strand both. The
    # MCP tool is already fenced off by the dev-tool namespace check, so this is
    # the guard for the REST route and any direct caller.
    if is_prod_env_name(env_name):
        raise ConflictError(
            f"'{env_name}' is a production environment. Change the branch it "
            "deploys with update_production, which records the deploy and keeps "
            "rollback available."
        )

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    try:
        container_obj = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    _assert_team_owns(container_obj, settings, team, env_name)
    labels = dict(container_obj.labels or {})
    if labels.get("oduflow.prod") == "true":
        raise ConflictError(
            f"Environment '{env_name}' is a production container. Change the "
            "branch it deploys with update_production."
        )
    local_path = labels.get("oduflow.local_path", "")
    if local_path:
        raise PrerequisiteNotMetError(
            f"Environment '{env_name}' is live-mounted from {local_path}, so its "
            "git state belongs to that checkout, not to Oduflow. Switch the "
            "branch there and call pull_and_apply."
        )

    rename_to = (new_name or "").strip()
    if rename_to == env_name:
        rename_to = ""
    if rename_to:
        # Everything below this point mutates; a bad or taken target name must
        # fail here.
        check_rename_target(
            settings=settings,
            team=team,
            client=client,
            env_name=env_name,
            new_name=rename_to,
            container_id=container_obj.id,
            source_labels=labels,
        )

    current_branch = labels.get("oduflow.git_branch", env_name)
    repo_path = get_repo_path(env_name, team.workspaces_dir)
    if not is_git_repository(repo_path):
        raise NotFoundError(
            f"Repository for environment '{env_name}' not found at {repo_path}"
        )

    extra_override = (
        _normalize_extra_addons(extra_addons) if extra_addons is not None else None
    )
    if rename_to or branch != current_branch or extra_override is not None:
        # Each of these recreates the container. Otherwise this is a pull,
        # which checks Traefik itself if extra mounts must switch.
        check_traefik_for_mcp(settings, "switch_branch")

    if branch == current_branch and extra_override is None:
        # Not an error: the caller wanted this environment on this branch, and it
        # is. Pull instead, so "switch" is safe to call at the start of any task.
        result = pull_environment(
            settings,
            team,
            env_name,
            install=install,
            upgrade=upgrade,
            restart=restart,
            strict=strict,
            rename_to=rename_to or None,
        )
        final_env_name = str(result.get("env_name") or env_name)
        result["branch"] = branch
        result["previous_branch"] = current_branch
        result["branch_switched"] = False
        result["env_name"] = final_env_name
        renamed = (
            f"Renamed '{env_name}' to '{final_env_name}'. "
            if result.get("renamed_from")
            else ""
        )
        not_renamed = (
            f" The rename to '{rename_to}' was not applied."
            if rename_to and not result.get("renamed_from")
            else ""
        )
        result["message"] = (
            f"{renamed}Environment '{final_env_name}' is already on branch '{branch}'; "
            f"pulled it instead. {result.get('message', '')}".strip()
            + not_renamed
        )
        return result

    fetch_branch(repo_path, branch, cred_file=team.git_credentials_file())
    _preflight_extras(team, extra_override)

    # fetch_branch above succeeded, so the target branch exists on origin and
    # was not created by this switch: what the container recorded about the
    # previous branch (created-by-Oduflow hint, base branch) no longer applies.
    label_overrides = {"oduflow.git_branch": branch}
    if extra_override is not None:
        label_overrides["oduflow.extra_addons"] = json.dumps(extra_override)
    logger.info(
        "Switching environment branch",
        extra={
            "env_name": env_name,
            "from_branch": current_branch,
            "to_branch": branch,
        },
    )
    # The checkout is still on the old branch. Defer dependency installation
    # until after checkout, then restore ALL repos: this recreate loses even
    # dependencies whose descriptors are unchanged between the two branches.
    # A requested rename rides on this same recreate.
    previous_env_name = env_name
    # A failed checkout after label replacement still needs to restore all
    # dependencies on the next pull, including on an otherwise empty diff.
    marker = _apply_marker(team, env_name)
    if marker.parent.is_dir():
        from oduflow.fsutil import atomic_write_private_json

        atomic_write_private_json(
            str(marker), {**_pending_apply(team, env_name), "dependencies": True}
        )
    update_environment(
        settings,
        team,
        env_name,
        label_overrides=label_overrides,
        remove_labels=_GIT_BRANCH_PROVENANCE_LABELS,
        pull_image=False,
        install_dependencies=False,
        rename_to=rename_to or None,
        # update_environment moves the agent checkout; the .mcp.json rewrite it
        # would follow with is the same clone-env.sh run as _agent_add_env
        # below, which also carries the target branch.
        sync_agent_checkout=False,
    )
    if rename_to:
        _agent_rename_env(client, settings, team, env_name, rename_to)
        env_name = rename_to
        repo_path = get_repo_path(env_name, team.workspaces_dir)

    try:
        old_head, new_head, changed_files = checkout_branch(repo_path, branch)
    except FlowError as exc:
        raise ExternalCommandError(
            "git checkout",
            1,
            f"Environment '{env_name}' is now labelled with branch '{branch}', but "
            f"its checkout is still on '{current_branch}': {exc} Re-run "
            "switch_branch (or pull_and_apply) once the clone is healthy.",
        ) from exc

    # The coding agent's own checkout for this environment follows the switch;
    # uncommitted work there is preserved by clone-env.sh, which warns instead.
    _agent_add_env(
        client,
        settings,
        team,
        env_name,
        labels.get(settings.repo_label, ""),
        branch,
        labels.get("oduflow.git_user", ""),
    )

    result = pull_environment(
        settings,
        team,
        env_name,
        install=install,
        upgrade=upgrade,
        restart=restart,
        strict=strict,
        presynced=(old_head, changed_files),
        reinstall_all_deps=True,
    )

    if rename_to:
        switched = (
            f"Switched '{previous_env_name}' from '{current_branch}' to '{branch}' "
            f"and renamed it to '{env_name}'."
        )
    else:
        switched = f"Switched '{env_name}' from '{current_branch}' to '{branch}'."
    # "Already up to date" is the pull vocabulary and reads as a contradiction
    # right after a switch; what it means here is that the two branches leave
    # the running Odoo with nothing to catch up on.
    tail = (
        "No code difference to apply."
        if result.get("action") == "none" and not result.get("dependencies_restored")
        else str(result.get("message", ""))
    )
    result["branch"] = branch
    result["previous_branch"] = current_branch
    result["branch_switched"] = True
    result["env_name"] = env_name
    if rename_to:
        result["renamed_from"] = previous_env_name
    result["old_head"] = old_head
    result["new_head"] = new_head
    result["message"] = f"{switched} {tail}".strip()
    return result


def check_rename_target(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    new_name: str,
    *,
    container_id: str = "",
    source_labels: dict[str, str] | None = None,
) -> None:
    """Reject a rename target before anything is mutated.

    A name keys three independent resources — a container, a workspace directory
    and a database — and slugification is lossy (``feature/x`` and ``feature-x``
    collide on all three). Every check therefore compares against the resource
    the *target* name derives, and skips the case where that resource is the
    environment's own (a rename whose slug does not change).

    ``source_labels`` are the renamed container's own labels, which say whether
    the name is Oduflow's to change at all: a production's name is recorded in
    productions.json and a stack member's in the stack definition.
    """
    labels = source_labels or {}
    if is_prod_env_name(env_name) or labels.get("oduflow.prod") == "true":
        raise ConflictError(
            f"'{env_name}' is a production environment. Its name is recorded in "
            "productions.json and cannot be changed here; use the *_production "
            "tools instead."
        )
    stack = labels.get("oduflow.stack")
    if stack:
        raise ConflictError(
            f"Environment '{env_name}' belongs to stack '{stack}', which "
            "reconciles environments by name. Rename it in the stack definition "
            "instead."
        )

    validate_env_name(new_name)
    if is_prod_env_name(new_name):
        raise ConflictError(
            f"'{new_name}' is reserved for production environments; choose "
            "another name."
        )

    target_container = get_resource_name(
        new_name, "odoo", settings.prefix, team.team_id
    )
    try:
        existing = client.containers.get(target_container)
    except docker.errors.NotFound:
        pass
    else:
        if not container_id or existing.id != container_id:
            raise ConflictError(
                f"An environment named '{new_name}' already exists. Delete it "
                "first or pick another name."
            )

    old_workspace = get_workspace_path(env_name, team.workspaces_dir)
    new_workspace = get_workspace_path(new_name, team.workspaces_dir)
    if os.path.normpath(old_workspace) != os.path.normpath(
        new_workspace
    ) and os.path.exists(new_workspace):
        raise ConflictError(
            f"A workspace directory for '{new_name}' already exists at "
            f"{new_workspace}. Remove it first or pick another name."
        )

    old_db = get_db_name(env_name, team.team_id)
    new_db = get_db_name(new_name, team.team_id)
    _check_role_owner(team, new_name, excluding=env_name)
    if new_db != old_db and _db_exists(client, settings, new_db):
        raise ConflictError(
            f"Database '{new_db}' (derived from '{new_name}') already exists. "
            "Pick another name."
        )


def _repair_extra_worktrees(workspace_path: str) -> None:
    """Re-point legacy per-workspace extra-addon worktrees after a move.

    A worktree and its bare repository record each other's absolute path, so
    moving the workspace directory breaks the pair. ``git worktree repair`` run
    inside the moved worktree rewrites both sides. Environments on the shared
    SHA-keyed checkouts keep their addons outside the workspace and are not
    affected. Best-effort: a broken legacy worktree is re-created by the next
    pull.
    """
    extra_dir = os.path.join(workspace_path, "extra")
    if not os.path.isdir(extra_dir):
        return
    for repo_name in sorted(os.listdir(extra_dir)):
        worktree_path = os.path.join(extra_dir, repo_name)
        if not os.path.exists(os.path.join(worktree_path, ".git")):
            continue
        try:
            subprocess.run(
                ["git", "-C", worktree_path, "worktree", "repair"],
                check=True,
                capture_output=True,
                timeout=60,
                env=base_git_env(),
            )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.warning("Could not repair extra worktree %s: %s", worktree_path, exc)


def _rebase_volumes(
    volumes: dict[str, dict[str, str]],
    old_workspace: str,
    new_workspace: str,
    old_db: str,
    new_db: str,
) -> dict[str, dict[str, str]]:
    """Re-point an existing container's binds at the renamed environment.

    Two things move with the name: the host side of every bind under the
    workspace directory, and the filestore's container-side path, which Odoo
    derives from the database name.
    """
    rebased: dict[str, dict[str, str]] = {}
    for source, spec in volumes.items():
        if source == old_workspace or source.startswith(old_workspace + os.sep):
            source = new_workspace + source[len(old_workspace) :]
        bind = spec.get("bind", "")
        if old_db != new_db and bind.endswith(f"/filestore/{old_db}"):
            spec = {**spec, "bind": bind[: -len(old_db)] + new_db}
        rebased[source] = spec
    return rebased


def _relocate_environment_state(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    old_name: str,
    new_name: str,
) -> None:
    """Move everything an environment's *name* keys, with its container down.

    Called from :func:`update_environment` in the window between removing the
    old container and creating the new one — the only moment at which the
    workspace directory can be moved and the database renamed. No transaction
    spans a directory rename, an ``ALTER DATABASE`` and three registries, so the
    order is chosen to keep the environment's *data* whole under exactly one of
    the two names. The container itself is already gone either way — a failure
    here leaves the environment containerless, which :func:`update_environment`
    reports explicitly instead of pretending to roll back:

    1. Unmount the filestore overlay and move the workspace directory. The move
       is atomic within one filesystem.
    2. Rename the database. This is the one step that can fail on its own (a
       connection that survived container removal), so a failure moves the
       directory back and re-raises, leaving the environment whole under its old
       name.
    3. Move the registry keys — port, hostname, activity, agent sessions — which
       carry the environment's port, URL, idle clock and chat history over.
    """
    old_workspace = get_workspace_path(old_name, team.workspaces_dir)
    new_workspace = get_workspace_path(new_name, team.workspaces_dir)
    old_db = get_db_name(old_name, team.team_id)
    new_db = get_db_name(new_name, team.team_id)

    moved = False
    if os.path.normpath(old_workspace) != os.path.normpath(
        new_workspace
    ) and os.path.isdir(old_workspace):
        _unmount_filestore(old_name, team)
        _wait_unmounted(get_filestore_paths(old_name, team.workspaces_dir)["merged"])
        os.makedirs(os.path.dirname(new_workspace) or ".", exist_ok=True)
        os.rename(old_workspace, new_workspace)
        moved = True
        _repair_extra_worktrees(new_workspace)

    if new_db != old_db and _db_exists(client, settings, old_db):
        try:
            # The container is gone, but a psql session or a pooled connection
            # can still hold the database and make RENAME fail.
            _exec_sql(
                client,
                settings,
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                f"WHERE datname = '{old_db}' AND pid <> pg_backend_pid();",
            )
            _exec_sql(
                client, settings, f'ALTER DATABASE "{old_db}" RENAME TO "{new_db}";'
            )
        except Exception:
            if moved:
                with contextlib.suppress(OSError):
                    os.rename(new_workspace, old_workspace)
            raise

    connect_tokens.discard_env_links(team.team_id, old_name)
    if team.hostname_registry_path or team.data_dir:
        rename_hostname_env(_hostname_registry_path(team), old_name, new_name)
    activity.rename(team, old_name, new_name)
    env_share.rename(team, old_name, new_name)
    env_tokens.rename(team, old_name, new_name)

    from oduflow import agent_sessions

    with contextlib.suppress(Exception):
        agent_sessions.rename(team, old_name, new_name)

    # The scoped MCP endpoint is /mcp/<env>, and its token->environment mapping
    # is cached; the renamed environment answers on a different path.
    invalidate_cache()
    # Move the port last, so an error before this point leaves the old key
    # available to the caller's reservation rollback.
    rename_port_env(team.port_registry_path, old_name, new_name)
    logger.info(
        "Environment state relocated",
        extra={"env_name": new_name, "previous_env_name": old_name},
    )


def update_environment(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    env_override: dict[str, str] | None = None,
    image_override: str | None = None,
    hostname_override: str | None = None,
    extra_checkout_overrides: dict[str, str] | None = None,
    extra_revision_overrides: dict[str, str] | None = None,
    pull_image: bool = True,
    install_dependencies: bool = True,
    label_overrides: dict[str, str] | None = None,
    remove_labels: Collection[str] | None = None,
    rename_to: str | None = None,
    sync_agent_checkout: bool = True,
    allow_host_paths: bool = True,
) -> dict[str, Any]:
    """Re-create an environment's container, preserving DB, repo and filestore.

    With no overrides this simply rebuilds the container from its current image
    and configuration (useful when the container is broken). Optionally pulls a
    different ``image_override`` and/or fully replaces the user-supplied
    environment variables with ``env_override`` (an explicit dict; an empty dict
    clears them). Internal extra-checkout overrides atomically switch immutable
    SHA mounts during pull_and_apply; that path disables image pulls and
    restores dependencies from the new mounts. The PostgreSQL connection variables
    (HOST/USER/PASSWORD) are always re-derived from the environment credentials,
    and image-baked env comes from the image itself. An environment without
    credentials of its own (one created before per-environment roles existed)
    is given a role first, while its container is stopped: the cluster
    superuser's login is never put into the new container. A failure there
    leaves the old container in place and raises.

    Dependency installer failures are returned as a nonzero ``exit_code`` with
    setup logs and the resulting identity, after rename bookkeeping finishes.
    Callers must inspect that status before applying further work. A failed
    setup does not undo the recreated container or the rename.

    ``hostname_override`` changes the short public hostname in Traefik mode.
    Empty or omitted values keep the current hostname policy. Conflicts are
    rejected before stopping the current container.

    ``label_overrides`` sets labels on the new container and ``remove_labels``
    drops them; every other label is carried over unchanged.

    ``rename_to`` additionally moves the environment onto another name. The
    container has to be re-created for that anyway — it carries the name in its
    own name, its labels and its bind mounts — so the rename rides on the same
    recreate instead of adding a second one: the name-keyed state is relocated
    (see :func:`_relocate_environment_state`) while the container is down, and
    everything the rest of this function derives from ``env_name`` is then
    derived from the new one. The coding agent's checkout for the environment
    follows the name as well, unless ``sync_agent_checkout`` is False:
    switch_branch refreshes that checkout itself once it is on the target
    branch, and clone-env.sh is too expensive to run twice.
    """
    requested_hostname = (hostname_override or "").strip()
    if requested_hostname:
        requested_hostname = validate_env_hostname(requested_hostname)
        if settings.routing_mode != "traefik":
            raise ValueError(
                "hostname is supported only when routing.mode = 'traefik'."
            )

    from oduflow.template_generations import require_no_recovery

    require_no_recovery(team, env_name)

    client = get_client()
    odoo_container_name = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )

    # ------------------------------------------------------------------
    # 1. Look up existing container and extract its configuration
    # ------------------------------------------------------------------
    try:
        container = client.containers.get(odoo_container_name)
    except docker.errors.NotFound:
        raise NotFoundError(
            f"Environment '{env_name}' does not exist. Use create_environment first."
        )

    if container.labels.get("oduflow.local_path") and (
        not allow_host_paths or settings_module.TRANSPORT == "http"
    ):
        raise PrerequisiteNotMetError(
            "Updating a live-mounted environment requires the local CLI or stdio MCP."
        )

    _require_canonical_name(container.labels, settings, env_name)
    if rename_to == env_name:
        rename_to = None
    if rename_to:
        # Before the first mutation: a taken name must not cost the environment
        # its container.
        check_rename_target(
            client,
            settings,
            team,
            env_name,
            rename_to,
            container_id=container.id,
            source_labels=dict(container.labels),
        )

    # Labels. They are frozen at container creation, so this recreate is the
    # only point where one can be changed (label_overrides) or dropped
    # (remove_labels).
    labels = dict(container.labels)
    if label_overrides:
        labels.update(label_overrides)
    for key in remove_labels or ():
        labels.pop(key, None)

    # Image (current → target). A digest-pinned recreation leaves Config.Image
    # as sha256:..., so prefer the persisted tag before falling back to it.
    # Capture the current digest so we can report whether the running image
    # actually changed after the pull.
    odoo_image = image_override or _container_image(container, settings)
    if image_override:
        require_postgres_for_odoo(client, settings, odoo_image)
    try:
        old_digest = container.image.id
    except Exception:
        old_digest = container.attrs.get("Image", "")

    # User-supplied environment variables: an explicit override wins (full
    # replace), otherwise restore from the persisted label. The DB connection
    # variables are added back from the credentials below.
    if env_override is not None:
        user_env = dict(env_override)
    else:
        user_env = json.loads(labels.get("oduflow.env_vars", "{}"))

    # Resolve secret references while the old container is still intact — a
    # dangling reference must fail the update here, not after the removal. The
    # label keeps the references; only the container env gets real values.
    resolved_user_env = secret_store.resolve_env_secrets(team, user_env) or {}

    # Volumes / bind mounts – parse "host:container:mode" strings
    raw_binds = container.attrs.get("HostConfig", {}).get("Binds") or []
    volumes: dict[str, dict[str, str]] = {}
    for bind in raw_binds:
        parts = bind.split(":")
        if len(parts) >= 3:
            volumes[parts[0]] = {"bind": parts[1], "mode": parts[2]}
        elif len(parts) == 2:
            volumes[parts[0]] = {"bind": parts[1], "mode": "rw"}

    backfill_repo_git_mount(volumes)

    if extra_checkout_overrides is not None:
        _replace_extra_checkout_mounts(
            volumes,
            labels,
            extra_checkout_overrides,
            extra_revision_overrides or {},
        )
    elif label_overrides and "oduflow.extra_addons" in label_overrides:
        # A branch switch updates labels before it pulls the new checkouts.
        # If retained repos are unchanged, this is the only container rebuild.
        wanted = _normalize_extra_addons(json.loads(labels["oduflow.extra_addons"]))
        _prune_extra_checkout_mounts(volumes, wanted)
        revisions = json.loads(labels.get("oduflow.extra_addons_revisions", "{}"))
        if isinstance(revisions, dict):
            labels["oduflow.extra_addons_revisions"] = json.dumps(
                {name: rev for name, rev in revisions.items() if name in wanted}
            )

    # Command
    raw_cmd = container.attrs["Config"].get("Cmd") or []
    command = " ".join(raw_cmd) if raw_cmd else None

    # Resolve before touching the old container. A failed pull must not
    # select an arbitrary image from another team's local cache.
    image_cleanup.note_image_requested(odoo_image)
    if pull_image or image_override:
        run_image = resolve_image(client, odoo_image, team)
    else:
        run_image = inspected_image_id(container.image)
    image_updated = bool(old_digest) and run_image != old_digest

    target_env = rename_to or env_name
    if requested_hostname:
        _assert_env_hostname_available(
            settings, team, target_env, requested_hostname, exclude_env=env_name
        )
        active_envs, used_hostnames = _environment_hostname_usage(
            client, settings, team, exclude_env=env_name
        )
        # Reserve before stopping: conflicts leave the current container intact.
        # A simultaneous rename moves this reservation with the environment.
        labels[ENV_HOSTNAME_LABEL] = allocate_hostname(
            _hostname_registry_path(team),
            env_name,
            0,  # An update does not consume a new environment slot.
            requested_hostname=requested_hostname,
            hostname_prefix="",  # Only automatic slot names use the prefix.
            active_envs=active_envs,
            used_hostnames=used_hostnames,
        )
        labels[ENV_HOSTNAME_SOURCE_LABEL] = HOSTNAME_SOURCE_CUSTOM
        clear_hostname_after_update = False
    else:
        clear_hostname_after_update = _reconcile_environment_hostname_for_update(
            client, settings, team, env_name, labels
        )
        _assert_env_hostname_available(
            settings,
            team,
            target_env,
            labels.get(ENV_HOSTNAME_LABEL, ""),
            exclude_env=env_name,
        )

    # Replace old router labels with the current policy, including the final
    # environment name when this update also renames it.
    was_traefik = labels.get("traefik.enable") == "true"
    labels = {k: v for k, v in labels.items() if not k.startswith("traefik.")}
    route_hostname = labels.get(ENV_HOSTNAME_LABEL, "")
    labels.update(build_env_traefik_labels(settings, team, target_env, route_hostname))

    # The connection variables of the new container. Without a role of its own
    # on record the environment would have to connect as the cluster
    # superuser, which is how environments older than per-environment roles
    # were created — and its password must not enter a container whose tenant
    # is root in it. Such an environment gets its role below, once Odoo is
    # stopped.
    creds = load_credentials(env_name, team.workspaces_dir, settings.db_user)
    role_provisioned = False
    was_running = container.status == "running"

    ensure_overlay_mounted(client, settings, team, env_name, labels, run_image)
    reservation = _reserve_env_port(
        client, settings, team, env_name, run_image, container, keep_port_binding=True
    )
    setup_logs: list[str] = []
    stopped_after_rename = False

    try:
        logger.info(
            "Updating environment – stopping old container",
            extra={"env_name": env_name, "container": odoo_container_name},
        )

        # ------------------------------------------------------------------
        # 2. Stop and remove ONLY the container
        # ------------------------------------------------------------------
        if rename_to and env_key(rename_to) != env_key(env_name):
            # A failed recreate may have left publication intent behind even
            # when the target has no workspace, database or container.
            tunnel_manager.pause_environment(settings, team, rename_to, delete=True)
        tunnel_manager.pause_environment(settings, team, env_name)
        try:
            container.stop()
        except Exception:
            pass
        if creds["pg_user"] == settings.db_user:
            # Between the stop and the removal: the ownership transfer wants no
            # Odoo session in the database, and a failure can still leave the
            # environment as it was.
            try:
                creds = provision_scoped_role(client, settings, team, env_name)
            except Exception as exc:
                if was_running:
                    with contextlib.suppress(Exception):
                        container.start()
                raise PrerequisiteNotMetError(
                    f"Environment '{env_name}' has no PostgreSQL role of its own, "
                    f"and one could not be provisioned: {exc} The environment was "
                    "left as it was. Its container is not recreated with the "
                    "cluster superuser's credentials; fix the cause and retry, or "
                    "use recreate_environment to rebuild the environment from "
                    "its template."
                ) from exc
            role_provisioned = True
        try:
            container.remove(v=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError:
            try:
                container.remove(v=True, force=True)
            except docker.errors.NotFound:
                pass
            except Exception as exc:
                raise FlowError(
                    f"Could not remove the old container for '{env_name}'. "
                    "The workspace and database have not been moved."
                ) from exc

        # ------------------------------------------------------------------
        # 2b. Rename: relocate the name-keyed state, then work under the new name
        # ------------------------------------------------------------------
        renamed_from = ""
        if rename_to:
            # Until removal succeeds the old environment may resume.
            tunnel_manager.pause_environment(settings, team, env_name, delete=True)
            old_workspace = get_workspace_path(env_name, team.workspaces_dir)
            old_db_name = get_db_name(env_name, team.team_id)
            try:
                _relocate_environment_state(client, settings, team, env_name, rename_to)
            except Exception as exc:
                # The old container is already removed and cannot be brought back
                # from here; a bare ALTER DATABASE / rename error would hide that.
                # Registry errors can follow a successful workspace and DB
                # move. Report only state we can still establish.
                workspace_names = [
                    n
                    for n in (env_name, rename_to)
                    if os.path.isdir(get_workspace_path(n, team.workspaces_dir))
                ]
                database_names = []
                try:
                    database_names = [
                        n
                        for n in (env_name, rename_to)
                        if _db_exists(client, settings, get_db_name(n, team.team_id))
                    ]
                except Exception:
                    logger.warning("Cannot inspect databases after rename failure")
                raise FlowError(
                    f"Renaming '{env_name}' to '{rename_to}' failed after the old "
                    f"container was already removed: {exc} "
                    f"Workspace found under {', '.join(workspace_names) or 'an unknown name'}. "
                    f"Database found under {', '.join(database_names) or 'an unknown name'}. "
                    f"Check registry entries under both '{env_name}' and '{rename_to}' "
                    "before recovery. The environment currently has no container."
                ) from exc
            renamed_from = env_name
            # A move, not a re-clone: the checkout can hold the agent's uncommitted
            # work. Its .mcp.json still points at the old scoped URL and is
            # rewritten below, once the environment answers on the new name.
            env_name = rename_to
            if sync_agent_checkout:
                _agent_rename_env(client, settings, team, renamed_from, env_name)
            odoo_container_name = get_resource_name(
                env_name, "odoo", settings.prefix, team.team_id
            )
            # The environment's identity in every listing (see list_environments).
            labels[settings.branch_label] = env_name
            new_db_name = get_db_name(env_name, team.team_id)
            volumes = _rebase_volumes(
                volumes,
                old_workspace,
                get_workspace_path(env_name, team.workspaces_dir),
                old_db_name,
                new_db_name,
            )
            if command and old_db_name != new_db_name:
                # The command is "odoo -d <db> ...", captured from the old container.
                command = command.replace(old_db_name, new_db_name)

        # ------------------------------------------------------------------
        # Re-create PG role in case PG container was recreated
        if not role_provisioned:
            env_db = get_db_name(env_name, team.team_id)
            try:
                _create_pg_role(
                    client, settings, creds["pg_user"], creds["pg_password"], env_db
                )
            except Exception as exc:
                logger.warning("Could not re-create PG role: %s", exc)

        # Build the container environment from fresh credentials + user env, and
        # keep the persisted labels (image + env vars) in sync with the new config.
        env_dict = {
            "HOST": settings.shared_db_container,
            "USER": creds["pg_user"],
            "PASSWORD": creds["pg_password"],
            **resolved_user_env,
        }
        labels[settings.image_label] = odoo_image
        if user_env:
            labels["oduflow.env_vars"] = json.dumps(user_env)
        else:
            labels.pop("oduflow.env_vars", None)

        # Verify extra addons checkouts are intact. New environments use persistent
        # SHA-keyed shared paths; legacy environments keep per-workspace worktrees
        # until their next pull_and_apply migrates the mounts.
        extra_addons_json = labels.get("oduflow.extra_addons", "")
        if extra_addons_json:
            parsed = json.loads(extra_addons_json)
            extra_dict = _normalize_extra_addons(parsed)
            revisions = json.loads(labels.get("oduflow.extra_addons_revisions", "{}"))
            extra_dir = os.path.join(
                get_workspace_path(env_name, team.workspaces_dir), "extra"
            )
            for rn in extra_dict:
                revision = revisions.get(rn, "") if isinstance(revisions, dict) else ""
                wt = (
                    os.path.join(team.shared_extra_checkouts_dir, rn, revision)
                    if revision
                    else os.path.join(extra_dir, rn)
                )
                if not os.path.isdir(wt):
                    logger.warning("Extra addons checkout missing: %s", wt)

        # ------------------------------------------------------------------
        # 4. Re-create the container with the same settings
        # ------------------------------------------------------------------
        run_kwargs: dict[str, Any] = dict(
            image=run_image,
            name=odoo_container_name,
            detach=True,
            network=get_team_network_name(team.team_id, settings.prefix),
            extra_hosts={"host.docker.internal": "host-gateway"},
            **default_env_limits(),
            environment=env_dict,
            labels=labels,
            volumes=volumes,
            restart_policy={"Name": "unless-stopped"},
        )
        if command:
            run_kwargs["command"] = command
        # Recheck after relocation in case a competing route appeared during
        # the update. Failures here roll back the port at the current name.
        _assert_env_hostname_available(settings, team, env_name, route_hostname)
        if settings.routing_mode == "traefik":
            url = f"{settings.public_scheme_for(team)}://{env_hostname(team, env_name, route_hostname)}"
        else:
            url = f"{settings.public_scheme_for(team)}://{team.hostname}:{reservation.port}"
        loopback = settings.routing_mode == "traefik" and reservation.port is not None
        if loopback or was_traefik:
            _set_canonical_web_url(
                client,
                settings,
                get_db_name(env_name, team.team_id),
                creds["pg_user"],
                url,
                managed_only=not loopback,
            )
        # A rename unmounts the overlay. If it cannot be restored, keep the
        # replacement inspectable under its new name and retain its port.
        # Docker must never start Odoo against the raw merged directory.
        if renamed_from:
            try:
                ensure_overlay_mounted(
                    client, settings, team, env_name, labels, run_image
                )
            except Exception as exc:
                if reservation.port is not None:
                    run_kwargs["ports"] = _odoo_port_binding(settings, reservation.port)
                with _claim_env_route(client, settings, team, env_name, route_hostname):
                    stopped = client.containers.create(**run_kwargs)
                stopped_after_rename = True
                try:
                    _reapply_odoo_conf(settings, team, env_name, stopped)
                except Exception:
                    logger.exception("Could not stage configuration for '%s'", env_name)
                raise FlowError(
                    f"Renamed to '{env_name}', but the filestore could not be mounted. "
                    "The replacement container remains stopped. Repair the mount "
                    "and run update_environment to finish setup."
                ) from exc
        with _claim_env_route(client, settings, team, env_name, route_hostname):
            new_container, host_port = _run_env_container(
                client, settings, reservation.port, run_kwargs, setup_logs
            )
        if host_port is None:
            _rollback_env_port(team, env_name, reservation)
    except BaseException:
        if not stopped_after_rename:
            _rollback_env_port(team, env_name, reservation)
        raise

    if clear_hostname_after_update:
        try:
            clear_hostname_assignment(
                _hostname_registry_path(team),
                env_name,
                retain_slot=team.environment_slots > 0,
            )
        except OSError as exc:
            # The serving container already has the correct route. Keep the
            # update successful and retry registry normalization next time.
            logger.warning(
                "Could not clear stale hostname assignment for '%s': %s",
                env_name,
                exc,
            )

    # Regenerate and copy odoo.conf into the new container (repo .oduflow/ takes
    # priority over the instance conf; extra-addons paths merged from labels).
    repo_path = labels.get("oduflow.local_path") or get_repo_path(
        env_name, team.workspaces_dir
    )
    conf_applied = _reapply_odoo_conf(settings, team, env_name, new_container)

    # ------------------------------------------------------------------
    # 5. Re-install apt packages and pip requirements
    # ------------------------------------------------------------------
    if role_provisioned:
        setup_logs.append(
            f"[DB-ROLE] The environment now connects as its own PostgreSQL "
            f"role '{creds['pg_user']}' instead of the cluster superuser; its "
            "database and everything in it were handed to that role."
        )
    deps_installed = False
    dep_exit = 0
    if install_dependencies:
        try:
            extra_dict = _normalize_extra_addons(
                json.loads(labels.get("oduflow.extra_addons", "{}"))
            )
        except (json.JSONDecodeError, TypeError):
            extra_dict = {}
        dep_paths = _environment_dependency_paths(new_container, repo_path, extra_dict)
        dep_exit, pip_installed, dep_logs = _install_repo_dependencies(
            new_container, dep_paths
        )
        setup_logs.extend(dep_logs)
        # A log from any repo means apt or pip did something worth restarting
        # for. This over-approximates only when a pip step failed outright, and
        # an extra restart is the harmless side of that trade.
        deps_installed = pip_installed or bool(dep_logs)

    # The recreated container booted Odoo before the conf was reapplied and the
    # dependencies reinstalled; one restart picks up both (same order as create).
    # Skipped when neither landed — nothing inside the fresh container changed
    # since it started, so a restart would only cost a registry reload.
    if conf_applied or deps_installed:
        new_container.restart()

    # ------------------------------------------------------------------
    # 5b. Point the agent checkout at the renamed environment
    # ------------------------------------------------------------------
    if renamed_from and sync_agent_checkout:
        # The checkout itself was moved above; this rewrites its .mcp.json with
        # the scoped MCP URL, which carries the environment name in its path.
        # Live-mounted environments have no repo to clone from (clone-env.sh
        # skips on an empty URL).
        _agent_add_env(
            client,
            settings,
            team,
            env_name,
            ""
            if labels.get("oduflow.local_path")
            else labels.get(settings.repo_label, ""),
            labels.get("oduflow.git_branch", renamed_from),
            labels.get("oduflow.git_user", ""),
        )

    # ------------------------------------------------------------------
    # 6. Return the public URL used for the canonical link above.
    # ------------------------------------------------------------------
    env_db = get_db_name(env_name, team.team_id)
    workspace = get_workspace_path(env_name, team.workspaces_dir)
    message = (
        f"Environment '{env_name}' was recreated, but dependency installation failed. "
        "Fix the error and retry update_environment."
        if dep_exit
        else f"Environment '{env_name}' updated successfully."
    )
    logger.log(
        logging.WARNING if dep_exit else logging.INFO,
        message,
        extra={"env_name": env_name, "url": url, "container": odoo_container_name},
    )

    return {
        "exit_code": dep_exit,
        "message": message,
        # "recreate", not "restart": the pull-result vocabulary
        # (none/refresh/restart/install/upgrade) describes what was applied to a
        # running container, while this function always rebuilt it — and the
        # post-boot restart above is skipped when nothing landed after boot.
        "action": "error" if dep_exit else "recreate",
        "output": "\n".join(setup_logs),
        "url": url,
        **(_local_address(host_port) if settings.routing_mode == "traefik" else {}),
        "env_name": env_name,
        "renamed_from": renamed_from,
        "hostname": get_env_short_hostname(env_name, route_hostname),
        "odoo_container": odoo_container_name,
        "database": env_db,
        "workspace": workspace,
        "image": odoo_image,
        "image_updated": image_updated,
        "env_vars": user_env,
        "setup_logs": setup_logs,
        "db_role_provisioned": role_provisioned,
    }

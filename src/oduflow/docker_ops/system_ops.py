from __future__ import annotations

import contextlib
import contextvars
import fcntl
import gzip
import hashlib
import io
import json
import logging
import os
import pathlib
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile
import threading
import time
import uuid
from collections import Counter
from collections.abc import Callable, Iterator
from importlib.metadata import PackageNotFoundError, version
from ipaddress import IPv4Address
from typing import Any
from urllib.parse import urlsplit

import docker
from docker import DockerClient
from oduflow import image_builds, pg_hba, secret_store, service_database_credentials
from oduflow import settings as settings_module
from oduflow.docker_ops import build_ops, image_cleanup, pgvector
from oduflow.docker_ops.client import (
    chown_recursive,
    container_env,
    container_log_config,
    find_own_container_for_routing,
    get_client,
    get_odoo_uid_gid,
    run_for_output,
)
from oduflow.docker_ops.stats import default_env_limits
from oduflow.errors import (
    ConflictError,
    ExternalCommandError,
    NotFoundError,
    PrerequisiteNotMetError,
    TemplateRestoreError,
)
from oduflow.fsutil import (
    atomic_write_private_json,
    atomic_write_private_text,
    copy_tenant_tree,
)
from oduflow.module_versions import odoo_series
from oduflow.naming import (
    PROD_ENV_PREFIX,
    TEMPLATE_SCRATCH_DB_RE,
    get_db_name,
    get_service_database_name,
    get_tablespace_name,
    get_team_network_name,
    get_template_db_name,
    get_template_owner_role,
    get_template_scratch_db_name,
    is_env_refresh_db_name,
    is_team_env_refresh_db_name,
    normalize_env_vars,
    validate_template_name,
)
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

_PACKAGE_ROOT = pathlib.Path(__file__).resolve().parents[1]
_BUNDLED_PG_CONF = _PACKAGE_ROOT / "templates" / "postgresql.conf"
_BUNDLED_ODOO_CONF = _PACKAGE_ROOT / "templates" / "odoo.conf"
_BUNDLED_SANITIZE_DIR = _PACKAGE_ROOT / "templates"
_PG_RESTORE_HELPER_IMAGE = "postgres:17"
_DOCKER_HOST_GATEWAY = "host.docker.internal"
_FILESTORE_HASH_RE = re.compile(r"^[0-9a-f]{40}$", re.IGNORECASE)
_ARCHIVE_SUFFIXES = (
    ".zip",
    ".tar",
    ".tar.gz",
    ".tgz",
    ".tar.bz2",
    ".tbz2",
    ".tar.xz",
    ".txz",
)


def _is_within_directory(directory: str, target: str) -> bool:
    """Return True if ``target`` resolves to a path inside ``directory``.

    Guards archive extraction against path traversal ("zip-slip"): a member
    named ``../../etc/x`` would otherwise be written outside the destination.
    """
    directory = os.path.realpath(directory)
    target = os.path.realpath(target)
    return target == directory or target.startswith(directory + os.sep)


def _get_oduflow_version() -> str:
    """Return the installed package version."""
    try:
        return version("oduflow")
    except PackageNotFoundError:
        return "dev"


def _file_size_mb(path: str) -> float:
    """Return file size in MB, or 0.0 if file does not exist."""
    try:
        return os.path.getsize(path) / (1024 * 1024)
    except OSError:
        return 0.0


def _filestore_present(path: str) -> bool:
    """Whether a template filestore holds files (``includes_filestore``)."""
    return os.path.isdir(path) and bool(os.listdir(path))


def _update_template_sizes(
    team: TeamSettings,
    settings: Settings,
    template_name: str,
    metadata: dict[str, Any] | None = None,
    *,
    persist: bool = True,
) -> dict[str, Any]:
    """Compute filestore/dump sizes and persist them into template metadata."""
    from oduflow.docker_ops.env_ops import _dir_size_mb

    metadata_path = team.get_template_metadata_path(template_name)
    if metadata is None:
        if os.path.isfile(metadata_path):
            with open(metadata_path) as f:
                metadata = json.load(f)
        else:
            metadata = {}

    fs_path = team.get_template_filestore_path(template_name)
    dump_path = team.get_template_sql_path(template_name)
    fs_size = round(_dir_size_mb(fs_path), 1) if os.path.isdir(fs_path) else 0.0
    metadata["filestore_size_mb"] = fs_size
    metadata["dump_size_mb"] = round(_file_size_mb(dump_path), 1)
    if "use_overlay" not in metadata or metadata["use_overlay"] is None:
        metadata["use_overlay"] = fs_size >= settings.overlay_threshold_mb

    # Owner-only like the credential stores: metadata records the source
    # environment's env vars, which may hold plaintext values (migration 0007
    # brings pre-existing files forward).
    if persist:
        atomic_write_private_json(metadata_path, metadata, sort_keys=False)
    return metadata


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


def _is_filestore_relpath(rel_path: str) -> bool:
    parts = rel_path.strip("/").split("/")
    if len(parts) != 2:
        return False
    chunk, filename = parts
    return (
        len(chunk) == 2
        and all(c in "0123456789abcdefABCDEF" for c in chunk)
        and bool(_FILESTORE_HASH_RE.match(filename))
        and filename[:2].lower() == chunk.lower()
    )


def _clean_archive_member_name(name: str) -> str:
    normalized = name.replace("\\", "/").strip("/")
    if (
        not normalized
        or normalized.startswith("../")
        or "/../" in normalized
        or normalized == ".."
    ):
        return ""
    return normalized


def _detect_filestore_strip_prefix(paths: list[str]) -> str:
    candidates: dict[str, int] = {}
    for path in paths:
        clean = _clean_archive_member_name(path)
        if not clean:
            continue
        parts = clean.split("/")
        for idx in range(len(parts) - 1):
            rel = "/".join(parts[idx : idx + 2])
            if _is_filestore_relpath(rel):
                prefix = "/".join(parts[:idx])
                candidates[prefix] = candidates.get(prefix, 0) + 1
                break
    # Odoo's garbage-collection checklist mirrors the attachment hash paths
    # with empty marker files. It isn't a second filestore (and may have more
    # entries than the real one). A database wrapper itself named 'checklist'
    # is still valid when its parent isn't a filestore candidate.
    for prefix in list(candidates):
        parent, _, leaf = prefix.rpartition("/")
        if leaf == "checklist" and parent in candidates:
            del candidates[prefix]
    if not candidates:
        raise PrerequisiteNotMetError(
            "Could not detect an Odoo filestore layout. Expected files like "
            "'60/609e7ca59cc05bf0de7233c6781a381b742a2931'. "
            "Use --strip-prefix if the archive has an unusual wrapper path."
        )
    best_count = max(candidates.values())
    best = sorted(prefix for prefix, count in candidates.items() if count == best_count)
    if len(best) > 1:
        shown = ", ".join(prefix or "<none>" for prefix in best[:5])
        raise PrerequisiteNotMetError(
            "Could not choose a unique filestore prefix; candidates: "
            f"{shown}. Pass --strip-prefix explicitly."
        )
    return best[0]


def _normalize_strip_prefix(strip_prefix: str, paths: list[str]) -> str:
    value = (strip_prefix or "auto").strip().strip("/")
    if value == "auto":
        return _detect_filestore_strip_prefix(paths)
    if value in {"", ".", "none"}:
        return ""
    return value


def _strip_filestore_prefix(path: str, prefix: str) -> str:
    clean = _clean_archive_member_name(path)
    if not clean:
        return ""
    if not prefix:
        return clean
    if clean == prefix:
        return ""
    prefix_slash = prefix.rstrip("/") + "/"
    if not clean.startswith(prefix_slash):
        return ""
    return clean[len(prefix_slash) :]


def _copy_normalized_filestore_tree(
    source_dir: str, dest_dir: str, strip_prefix: str = "auto"
) -> tuple[int, str]:
    file_paths: list[str] = []
    for root, _dirs, files in os.walk(source_dir):
        for name in files:
            path = os.path.join(root, name)
            rel = os.path.relpath(path, source_dir).replace(os.sep, "/")
            file_paths.append(rel)
    prefix = _normalize_strip_prefix(strip_prefix, file_paths)
    written = 0
    for rel in file_paths:
        stripped = _strip_filestore_prefix(rel, prefix)
        if not stripped or not _is_filestore_relpath(stripped):
            continue
        src = os.path.join(source_dir, rel.replace("/", os.sep))
        if os.path.islink(src):
            logger.warning("Skipping symlink in filestore source: %s", rel)
            continue
        target = os.path.join(dest_dir, stripped)
        if not _is_within_directory(dest_dir, target):
            continue
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copy2(src, target)
        written += 1
    if written == 0:
        raise PrerequisiteNotMetError(
            "No filestore files were copied. Check the source path or pass "
            "--strip-prefix explicitly."
        )
    return written, prefix


def _is_archive_source(source: str) -> bool:
    return source.lower().endswith(_ARCHIVE_SUFFIXES)


def _zip_member_is_symlink(info: Any) -> bool:
    return stat.S_IFMT(info.external_attr >> 16) == stat.S_IFLNK


def _extract_zip_filestore(
    archive_path: str, dest_dir: str, strip_prefix: str = "auto"
) -> tuple[int, str]:
    import zipfile

    with zipfile.ZipFile(archive_path, "r") as zf:
        file_infos = [
            info
            for info in zf.infolist()
            if not info.is_dir() and not _zip_member_is_symlink(info)
        ]
        prefix = _normalize_strip_prefix(
            strip_prefix, [info.filename for info in file_infos]
        )
        written = 0
        for info in file_infos:
            stripped = _strip_filestore_prefix(info.filename, prefix)
            if not stripped or not _is_filestore_relpath(stripped):
                continue
            target = os.path.join(dest_dir, stripped)
            if not _is_within_directory(dest_dir, target):
                logger.warning(
                    "Skipping unsafe archive member outside filestore: %s",
                    info.filename,
                )
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with zf.open(info) as src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            written += 1
    if written == 0:
        raise PrerequisiteNotMetError(
            "No filestore files were extracted. Check the archive or pass "
            "--strip-prefix explicitly."
        )
    return written, prefix


def _extract_tar_filestore(
    archive_path: str, dest_dir: str, strip_prefix: str = "auto"
) -> tuple[int, str]:
    with tarfile.open(archive_path, "r:*") as tf:
        members = [member for member in tf.getmembers() if member.isfile()]
        prefix = _normalize_strip_prefix(
            strip_prefix, [member.name for member in members]
        )
        written = 0
        for member in members:
            stripped = _strip_filestore_prefix(member.name, prefix)
            if not stripped or not _is_filestore_relpath(stripped):
                continue
            target = os.path.join(dest_dir, stripped)
            if not _is_within_directory(dest_dir, target):
                logger.warning(
                    "Skipping unsafe tar member outside filestore: %s", member.name
                )
                continue
            src = tf.extractfile(member)
            if src is None:
                continue
            os.makedirs(os.path.dirname(target), exist_ok=True)
            with src, open(target, "wb") as dst:
                shutil.copyfileobj(src, dst)
            written += 1
    if written == 0:
        raise PrerequisiteNotMetError(
            "No filestore files were extracted. Check the archive or pass "
            "--strip-prefix explicitly."
        )
    return written, prefix


def _extract_archive_filestore(
    archive_path: str, dest_dir: str, strip_prefix: str = "auto"
) -> tuple[int, str]:
    if archive_path.lower().endswith(".zip"):
        return _extract_zip_filestore(archive_path, dest_dir, strip_prefix)
    return _extract_tar_filestore(archive_path, dest_dir, strip_prefix)


def _is_remote_rsync_source(source: str) -> bool:
    if source.startswith("rsync://"):
        return True
    if os.path.exists(source):
        return False
    return bool(re.match(r"^[^/\s:]+:.+", source))


def _run_rsync_source(source: str, dest: str) -> None:
    source_arg = source.rstrip("/") + "/"
    dest_arg = dest.rstrip("/") + "/"
    logger.info("Rsync filestore source: %s -> %s", source_arg, dest_arg)
    subprocess.run(
        ["rsync", "-rt", "--delete", "--", source_arg, dest_arg],
        timeout=6 * 3600,
        check=True,
        capture_output=True,
    )


def _stage_filestore_source(
    source: str,
    raw_dir: str,
    prepared_dir: str,
    strip_prefix: str = "auto",
) -> tuple[int, str, str]:
    if settings_module.TRANSPORT == "http":
        raise PrerequisiteNotMetError(
            "Local filestore paths and remote rsync require the local CLI or stdio MCP."
        )

    if os.path.isfile(source):
        if not _is_archive_source(source):
            raise PrerequisiteNotMetError(
                "Filestore source file must be a supported archive: "
                ".zip, .tar, .tar.gz, .tgz, .tar.bz2, .tbz2, .tar.xz, or .txz."
            )
        files, prefix = _extract_archive_filestore(source, prepared_dir, strip_prefix)
        return files, prefix, "archive"

    if os.path.isdir(source):
        _run_rsync_source(source, raw_dir)
        files, prefix = _copy_normalized_filestore_tree(
            raw_dir, prepared_dir, strip_prefix
        )
        return files, prefix, "rsync"

    if _is_remote_rsync_source(source):
        _run_rsync_source(source, raw_dir)
        files, prefix = _copy_normalized_filestore_tree(
            raw_dir, prepared_dir, strip_prefix
        )
        return files, prefix, "rsync"

    raise NotFoundError(f"Filestore source not found: {source}")


def _read_template_manifest_from_db(
    client: DockerClient, settings: Settings, team: TeamSettings, template_db: str
) -> dict[str, object]:
    """Build Odoo backup-like manifest metadata from a restored database.

    The queries run as the team's template owner, not the superuser: the
    database holds whatever its dump defined, and ``ir_module_module`` may just
    as well be a view over a function of the dump's own.
    """
    owner = get_template_owner_role(team.team_id)
    version = _exec_sql(
        client,
        settings,
        "SELECT COALESCE(latest_version, '') FROM ir_module_module "
        "WHERE name='base' AND state='installed' LIMIT 1;",
        db=template_db,
        user=owner,
    ).strip()
    major_version = odoo_series(version)
    pg_version = _exec_sql(client, settings, "SHOW server_version;")
    modules_raw = _exec_sql(
        client,
        settings,
        "SELECT COALESCE(json_object_agg(name, latest_version), '{}'::json)::text "
        "FROM ir_module_module WHERE state='installed';",
        db=template_db,
        user=owner,
    )
    try:
        modules = json.loads(modules_raw) if modules_raw else {}
    except json.JSONDecodeError:
        logger.warning(
            "Could not parse module manifest from %s: %s", template_db, modules_raw
        )
        modules = {}
    return {
        "version": version,
        "major_version": major_version,
        "pg_version": pg_version,
        "modules": modules,
    }


def _resolve_conf(name: str, settings: Settings) -> pathlib.Path:
    """Return ``{settings.etc_dir}/{name}`` if present, otherwise the bundled copy.

    Always the Settings value, never a module-level guess: this path is handed
    to the Docker daemon as a bind source, and ``[storage].etc_dir`` is how an
    operator makes it one the daemon can see.
    """
    etc_path = pathlib.Path(settings.etc_dir) / name
    if etc_path.is_file():
        return etc_path
    bundled = _PACKAGE_ROOT / "templates" / name
    return bundled


def _resolve_instance_conf(name: str, data_dir: str) -> pathlib.Path:
    """Return {data_dir}/{name} if present, otherwise the bundled copy."""
    inst_path = pathlib.Path(data_dir) / name
    if inst_path.is_file():
        return inst_path
    return _PACKAGE_ROOT / "templates" / name


def _trusts_upstream_headers(settings: Settings) -> bool:
    """Whether Traefik's ``web`` entrypoint should trust incoming X-Forwarded-*.

    Only true for the "upstream terminates TLS" shape: ``tls = false`` plus a
    public scheme of https, i.e. a Cloudflare-tunnel-style terminator in front
    that must be able to tell us the browser spoke HTTPS. When the deployment is
    plain HTTP end to end (``public_scheme = "http"``) there is no trusted hop,
    so the headers stay untrusted and any client-supplied ones are overwritten.

    The check is per deployment, not per team: Traefik's forwardedHeaders
    setting is entrypoint-scoped and the ``web`` entrypoint is shared, so if
    *any* team resolves to https (per-team ``public_scheme`` override) the
    headers must be trusted or the terminator's ``X-Forwarded-Proto: https``
    would be overwritten. The trust is then entrypoint-wide: every client that
    can reach :80 directly becomes a "trusted hop" for **every** router on the
    entrypoint, across teams — including production Odoo, which runs with
    proxy_mode and rebuilds absolute URLs (web.base.url, password-reset links)
    from ``X-Forwarded-Host`` and reads client IPs for logging and login
    throttling from ``X-Forwarded-For``. In a mixed http/https deployment :80
    must therefore stay reachable only from networks trusted for *all* teams
    (see docs/traefik.md).
    """
    return not settings.routing_tls and settings.any_public_scheme_https


def _route_entrypoint(settings: Settings) -> dict[str, Any]:
    """Entrypoint/TLS fragment shared by team and extra-route routers.

    TLS mode routes on ``websecure`` with ACME or the default certificate;
    otherwise (behind an upstream TLS terminator such as a Cloudflare tunnel)
    plain HTTP on ``web``.
    """
    if settings.routing_tls:
        return {
            "entryPoints": ["websecure"],
            "tls": {"certResolver": "letsencrypt"} if settings.uses_acme else {},
        }
    return {"entryPoints": ["web"]}


def _resolve_upstream_url(url: str, host_gateway: str = _DOCKER_HOST_GATEWAY) -> str:
    """Make a host-loopback upstream reachable from inside the Traefik container.

    A route target of ``http://127.0.0.1:PORT`` (or ``localhost``) means "a
    service listening on the host", but inside the Traefik container 127.0.0.1 is
    the container's own loopback. Rewrite it to the reachable host gateway.

    Only ``http://`` loopbacks are rewritten. Rewriting an ``https://localhost``
    upstream would make Traefik verify the backend certificate against
    ``host.docker.internal`` while the host's cert is issued for ``localhost`` /
    ``127.0.0.1`` — a guaranteed TLS mismatch (502). A TLS loopback backend is an
    advanced case: point it at the host's real name, or use a drop-in dynamic
    file with a ``serversTransport``. Non-loopback upstreams pass through.
    """
    return re.sub(
        r"^http://(127\.0\.0\.1|localhost)(?=[:/]|$)",
        f"http://{host_gateway}",
        url,
    )


_TRAEFIK_ENDPOINT_RECORD = ".oduflow-traefik-endpoint.json"
_TRAEFIK_ENDPOINT_KEYS = frozenset({"network_id", "container_id", "endpoint_id"})
_FULL_DOCKER_ID_RE = re.compile(r"^[0-9a-f]{64}$")


def _traefik_endpoint_record_path(settings: Settings) -> pathlib.Path:
    # Outside traefik-dynamic/: Traefik watches that directory.
    return pathlib.Path(settings.etc_dir) / _TRAEFIK_ENDPOINT_RECORD


def _write_json_atomically(path: pathlib.Path, data: Any) -> None:
    temporary = path.with_name(f"{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8") as f:
            json.dump(data, f, indent=2)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _is_system_network(network: Any, settings: Settings) -> bool:
    labels = network.attrs.get("Labels") or {}
    return (
        labels.get(settings.managed_label) == "true"
        and labels.get(settings.system_label) == "true"
    )


def _verified_shared_endpoint(
    network: Any, network_name: str, container: docker.models.containers.Container
) -> dict[str, str] | None:
    """The container's endpoint on *network*, or None unless it is complete.

    A network key alone proves nothing: Docker checks endpoint names, and a
    failed attach can leave an entry without IDs. The entry must name the
    network's actual ID and carry a full endpoint ID.
    """
    networks = (container.attrs.get("NetworkSettings") or {}).get("Networks") or {}
    entry = networks.get(network_name) if isinstance(networks, dict) else None
    if not isinstance(entry, dict):
        return None
    network_id = network.id
    endpoint_id = entry.get("EndpointID")
    if entry.get("NetworkID") != network_id or not all(
        isinstance(value, str) and _FULL_DOCKER_ID_RE.match(value)
        for value in (network_id, container.id, endpoint_id)
    ):
        return None
    return {
        "network_id": network_id,
        "container_id": container.id,
        "endpoint_id": endpoint_id,
    }


def _record_traefik_endpoint(
    settings: Settings, network: Any, record: dict[str, str]
) -> None:
    """Remember an endpoint Oduflow created, so destroy can release it.

    Called only after this process connected the container itself and
    verified the new endpoint. Destroy may run in another process, so the
    proof is a file, not process state.
    """
    if not _is_system_network(network, settings):
        return
    try:
        _write_json_atomically(_traefik_endpoint_record_path(settings), record)
    except OSError as exc:
        logger.warning(
            "Could not record the new %s endpoint of the Oduflow container; "
            "destroy will leave it connected: %s",
            settings.shared_network,
            exc,
        )


def _read_traefik_endpoint_record(settings: Settings) -> dict[str, str] | None:
    try:
        with _traefik_endpoint_record_path(settings).open(encoding="utf-8") as f:
            record = json.load(f)
    except FileNotFoundError:
        return None
    except (OSError, ValueError):
        logger.warning("Ignoring unreadable Traefik endpoint record")
        return None
    if (
        not isinstance(record, dict)
        or set(record) != _TRAEFIK_ENDPOINT_KEYS
        or not all(
            isinstance(value, str) and _FULL_DOCKER_ID_RE.match(value)
            for value in record.values()
        )
    ):
        logger.warning("Ignoring invalid Traefik endpoint record")
        return None
    return record


def _release_traefik_endpoint(client: DockerClient, settings: Settings) -> None:
    """Disconnect the Oduflow container only from the endpoint Oduflow created.

    Destroy must run in the recorded container (for example through
    ``docker exec``), and every ID is compared with a fresh inspect. A
    container reconnected by hand, a Compose attachment or any other endpoint
    stays connected; the shared network removal then fails and destroy
    reports it as before.
    """
    from oduflow.self_update import in_container

    record = _read_traefik_endpoint_record(settings)
    if record is None:
        return
    try:
        container = (
            find_own_container_for_routing(
                client, mount_paths=(settings.base_data_dir, settings.etc_dir)
            )
            if in_container()
            else None
        )
        if container is None or container.id != record["container_id"]:
            logger.info(
                "Leaving the recorded Oduflow endpoint on %s: destroy does not "
                "run in the container that created it",
                settings.shared_network,
            )
            return
        network = client.networks.get(settings.shared_network)
    except docker.errors.NotFound:
        return
    except docker.errors.APIError as exc:
        logger.warning(
            "Could not inspect the Oduflow endpoint on %s: %s",
            settings.shared_network,
            exc,
        )
        return
    endpoint = (container.attrs.get("NetworkSettings", {}).get("Networks") or {}).get(
        settings.shared_network
    ) or {}
    if (
        network.id != record["network_id"]
        or not _is_system_network(network, settings)
        or container.id != record["container_id"]
        or endpoint.get("NetworkID") != record["network_id"]
        or endpoint.get("EndpointID") != record["endpoint_id"]
    ):
        logger.info(
            "Leaving the Oduflow container connected to %s: the endpoint is "
            "not the one Oduflow created",
            settings.shared_network,
        )
        return
    try:
        network.disconnect(container)
    except docker.errors.APIError as exc:
        logger.warning(
            "Could not disconnect the Oduflow container from %s: %s",
            settings.shared_network,
            exc,
        )
        return
    _traefik_endpoint_record_path(settings).unlink(missing_ok=True)
    logger.info("Disconnected the Oduflow container from %s", settings.shared_network)


def _own_traefik_upstream(client: DockerClient, settings: Settings) -> str:
    """Reach a containerized Oduflow over Docker DNS on the shared bridge.

    The container name is returned only after a fresh inspect shows the
    container attached to the shared network's actual ID with a complete
    endpoint. Anything less raises before the caller publishes a route, so a
    working route file is never replaced by one that Traefik cannot reach.
    """
    container = find_own_container_for_routing(
        client, mount_paths=(settings.base_data_dir, settings.etc_dir)
    )
    if container is None:
        logger.warning(
            "Cannot identify the Oduflow container for direct Traefik routing; "
            "routing through %s instead. Traefik then reaches Oduflow through "
            "the Docker host, so TCP port %s must be reachable at Docker's "
            "host-gateway address from the %s bridge. See 'Traefik mode' in "
            "the Docker documentation.",
            _DOCKER_HOST_GATEWAY,
            settings.port,
            settings.shared_network,
        )
        return _DOCKER_HOST_GATEWAY
    name = container.name
    container_id = container.id
    host_config = container.attrs.get("HostConfig") or {}
    network_mode = host_config.get("NetworkMode") or ""
    if (
        not isinstance(name, str)
        or not name
        or network_mode == "host"
        or network_mode.startswith("container:")
    ):
        # A container sharing a network namespace cannot join another network.
        return _DOCKER_HOST_GATEWAY

    network = client.networks.get(settings.shared_network)
    connected = False
    networks = container.attrs.get("NetworkSettings", {}).get("Networks") or {}
    if settings.shared_network not in networks:
        try:
            network.connect(container)
        except docker.errors.APIError as exc:
            # A concurrent start or the operator attached it first. That
            # endpoint is not ours; it is used below only once verified.
            if "already exists" not in str(exc).lower():
                raise
        else:
            connected = True
        try:
            container.reload()
        except docker.errors.DockerException as exc:
            raise ConflictError(
                f"Could not inspect the Oduflow container after attaching it "
                f"to {settings.shared_network}; Traefik routes were not "
                f"updated: {exc}"
            ) from exc

    endpoint = (
        _verified_shared_endpoint(network, settings.shared_network, container)
        if container.id == container_id
        else None
    )
    if endpoint is None:
        raise ConflictError(
            f"The Oduflow container {name} is not verifiably attached to "
            f"{settings.shared_network}, so Traefik could not reach it by name; "
            "Traefik routes were not updated. Inspect the container's "
            f"networks with 'docker inspect {name}' and the network with "
            f"'docker network inspect {settings.shared_network}', fix or remove "
            "the stale attachment, then start Oduflow again."
        )
    if connected:
        _record_traefik_endpoint(settings, network, endpoint)

    bindings = host_config.get("PortBindings") or {}
    if bindings.get(f"{settings.port}/tcp"):
        logger.warning(
            "The Oduflow container publishes TCP port %s on the host. "
            "Traefik uses Docker DNS directly; remove the backend port mapping "
            "from the container configuration and recreate it to limit access "
            "to Traefik's published ports.",
            settings.port,
        )
    return name


def _local_bridge_gateway(
    client: DockerClient, network_name: str
) -> tuple[str, str] | None:
    if sys.platform != "linux":
        return None
    try:
        network = client.networks.get(network_name)
    except docker.errors.NotFound:
        return None
    if network.attrs.get("Driver") != "bridge":
        return None
    options = network.attrs.get("Options") or {}
    bridge = options.get("com.docker.network.bridge.name") or "br-" + network.id[:12]
    # Docker Desktop and remote daemons have a different host network namespace.
    if not pathlib.Path("/sys/class/net", bridge).is_dir():
        return None
    for config in network.attrs.get("IPAM", {}).get("Config") or []:
        gateway = config.get("Gateway")
        if gateway and ":" not in gateway:
            return bridge, str(IPv4Address(gateway))
    return None


def _traefik_upstream_hosts(
    client: DockerClient, settings: Settings
) -> tuple[str, str]:
    """Return Oduflow's upstream host and the host used for local static routes."""
    from oduflow.self_update import in_container

    traefik_enabled = settings.routing_mode == "traefik"
    if in_container():
        upstream = (
            _own_traefik_upstream(client, settings)
            if traefik_enabled
            else _DOCKER_HOST_GATEWAY
        )
        return upstream, _DOCKER_HOST_GATEWAY

    local_bridge = _local_bridge_gateway(client, settings.shared_network)
    if local_bridge is None:
        return _DOCKER_HOST_GATEWAY, _DOCKER_HOST_GATEWAY

    bridge, gateway = local_bridge
    ports = {settings.port} if traefik_enabled else set()
    if traefik_enabled:
        for route in settings.extra_routes:
            target = urlsplit(_resolve_upstream_url(route.url, gateway))
            if target.scheme == "http" and target.hostname == gateway:
                ports.add(target.port if target.port is not None else 80)
    _ensure_iptables_accept(bridge, gateway, ports, settings.shared_network)
    return gateway, gateway


def _write_traefik_dynamic_config(
    settings: Settings,
    config_path: str,
    *,
    upstream_host: str | None = _DOCKER_HOST_GATEWAY,
    host_gateway: str = _DOCKER_HOST_GATEWAY,
) -> None:
    """Render the HTTP server's routes or only static routes without one."""
    routers: dict[str, Any] = {}
    services: dict[str, Any] = {}
    if upstream_host is not None:
        services["oduflow"] = {
            "loadBalancer": {
                "servers": [{"url": f"http://{upstream_host}:{settings.port}"}]
            }
        }

        for team_id, team in settings.teams.items():
            if not team.hostname:
                continue
            routers[f"oduflow-team-{team_id}"] = {
                "rule": f"Host(`{team.hostname}`)",
                "service": "oduflow",
                **_route_entrypoint(settings),
            }

    # Cross-subdomain Connect As landing: ``/oduflow-connect`` on any env host is
    # routed to Oduflow (not the env's Odoo) so Oduflow can set the session
    # cookie host-only on that host. High priority so it beats the env's docker
    # ``Host(...)`` router for this path only; every other path still hits Odoo.
    if routers:
        routers["oduflow-connect"] = {
            "rule": "PathPrefix(`/oduflow-connect`)",
            "service": "oduflow",
            "priority": 100000,
            **_route_entrypoint(settings),
        }

    # Static extra routes: an external hostname → an arbitrary upstream URL for a
    # service Oduflow does not manage (see [route.*] in oduflow.toml).
    for route in settings.extra_routes:
        name = f"oduflow-route-{route.name}"
        routers[name] = {
            "rule": f"Host(`{route.host}`)",
            "service": name,
            **_route_entrypoint(settings),
        }
        services[name] = {
            "loadBalancer": {
                "servers": [{"url": _resolve_upstream_url(route.url, host_gateway)}]
            }
        }

    config = {"http": {"routers": routers, "services": services}}

    # Written to a ``.yml`` file: Traefik's file provider only accepts
    # .toml/.yaml/.yml (it rejects .json), and JSON is a valid subset of YAML,
    # so json.dump output parses fine. Do not switch the extension back to .json.
    parent = os.path.dirname(config_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    # Traefik watches the directory. Publish a complete file in one operation
    # while the caller holds the lock shared by HTTP startup and standalone CLI.
    _write_json_atomically(pathlib.Path(config_path), config)
    logger.info("Traefik dynamic config written to %s", config_path)


def _can_refresh_static_traefik_config(config_path: str) -> bool:
    """Standalone CLI can own a fresh file or one generated for static routes."""
    try:
        with open(config_path, encoding="utf-8") as f:
            config = json.load(f)
    except FileNotFoundError:
        return True
    except ValueError:
        return False

    if not isinstance(config, dict) or set(config) != {"http"}:
        return False
    config = config["http"]
    if not isinstance(config, dict) or set(config) != {"routers", "services"}:
        return False
    routers, services = config["routers"], config["services"]
    return (
        isinstance(routers, dict)
        and isinstance(services, dict)
        and routers.keys() == services.keys()
        and all(name.startswith("oduflow-route-") for name in routers)
    )


def _ensure_traefik(
    client: DockerClient, settings: Settings, *, serving_http: bool = True
) -> None:
    if settings.routing_mode != "traefik":
        if serving_http:
            # Clear managed host rules after a switch to port mode.
            _traefik_upstream_hosts(client, settings)
        return

    dynamic_dir = pathlib.Path(settings.etc_dir) / "traefik-dynamic"
    # Serialize the ownership check, route publication and container drift check
    # across processes. The lock is in the same shared directory as the config.
    with _traefik_lock(dynamic_dir):
        _reconcile_traefik(client, settings, dynamic_dir, serving_http=serving_http)


@contextlib.contextmanager
def _traefik_lock(dynamic_dir: pathlib.Path) -> Iterator[None]:
    dynamic_dir.mkdir(parents=True, exist_ok=True)
    with (dynamic_dir / ".oduflow.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        yield


def _reconcile_traefik(
    client: DockerClient,
    settings: Settings,
    dynamic_dir: pathlib.Path,
    *,
    serving_http: bool,
) -> None:
    config_path = str(dynamic_dir / "oduflow.yml")
    if not serving_http and not _can_refresh_static_traefik_config(config_path):
        # Keep the HTTP server's route file and Traefik command in sync. A
        # standalone run may start that same container, but cannot recreate it
        # with new entrypoints, TLS or forwarded-header settings.
        logger.warning(
            "Traefik routes were not updated: %s holds routes generated by the "
            "Oduflow HTTP server, so changes to [route.*], TLS or ACME settings "
            "are not applied by this run. Start Oduflow in HTTP mode to apply "
            "them. If this installation never runs the HTTP server, move that "
            "file out of %s once and run this command again; see 'Static routes "
            "without the HTTP server' in the Traefik documentation.",
            config_path,
            dynamic_dir,
        )
        try:
            existing = client.containers.get(settings.traefik_container)
        except docker.errors.NotFound:
            logger.warning(
                "Traefik is missing while the HTTP route file exists. "
                "Start Oduflow in HTTP mode to recreate Traefik."
            )
        else:
            if existing.status != "running":
                existing.start()
        return

    system_labels = {settings.managed_label: "true", settings.system_label: "true"}
    # Keep the certificate store when the resolver is disabled.
    if settings.acme_enabled:
        try:
            client.volumes.get(settings.traefik_acme_volume)
        except docker.errors.NotFound:
            client.volumes.create(settings.traefik_acme_volume, labels=system_labels)
            logger.info("Created volume %s", settings.traefik_acme_volume)

    if serving_http:
        upstream_host, host_gateway = _traefik_upstream_hosts(client, settings)
        _write_traefik_dynamic_config(
            settings,
            config_path,
            upstream_host=upstream_host,
            host_gateway=host_gateway,
        )
    else:
        _write_traefik_dynamic_config(settings, config_path, upstream_host=None)

    try:
        t = client.containers.get(settings.traefik_container)
        # Self-correcting drift control: _ensure_traefik never rewrites an
        # existing container's args, so config that changed since the container
        # was created would otherwise be ignored until a manual recreate.
        # Recreate on configuration drift:
        #   - routing tls: the HTTP->HTTPS redirect arg is present only in TLS
        #     mode, so its presence must match routing_tls.
        #   - ACME: the resolver args are present only when acme_enabled
        #     (traefik TLS with an acme_email), so toggling acme_email — or
        #     tls = false — must recreate. tls = {} <-> tls = true with the
        #     same email keeps the container; only route config changes.
        #     This is a presence check, not a value check: changing acme_email
        #     from one address to another leaves the container (and the address
        #     Let's Encrypt has on file) alone until a manual recreate.
        #   - forwarded headers: trusted only in front of an upstream TLS
        #     terminator, so its presence must match _trusts_upstream_headers
        #     (which public_scheme can flip without touching tls).
        #   - file provider: older containers watch a single file
        #     (--providers.file.filename); we now watch the dynamic directory
        #     (--providers.file.directory), which is what lets operator drop-in
        #     *.yml load. Recreate anything not already on the directory
        #     provider. This supersedes a startup migration: it self-heals even
        #     when the container was left over from a prior traefik-mode setup
        #     while the server ran in port mode.
        cmd = t.attrs.get("Config", {}).get("Cmd") or []
        has_acme = any(
            "certificatesresolvers.letsencrypt.acme." in str(arg) for arg in cmd
        )
        has_redirect = any("redirections" in str(arg) for arg in cmd)
        has_forwarded = any("forwardedHeaders.insecure" in str(arg) for arg in cmd)
        wants_forwarded = _trusts_upstream_headers(settings)
        on_dir_provider = any(
            str(arg).startswith("--providers.file.directory=") for arg in cmd
        )
        if (
            has_redirect != settings.routing_tls
            or has_acme != settings.acme_enabled
            or has_forwarded != wants_forwarded
            or not on_dir_provider
        ):
            logger.info(
                "Recreating %s: config drift (tls container=%s wanted=%s, "
                "forwarded_headers container=%s wanted=%s, on_dir_provider=%s, "
                "acme container=%s wanted=%s)",
                settings.traefik_container,
                has_redirect,
                settings.routing_tls,
                has_forwarded,
                wants_forwarded,
                on_dir_provider,
                has_acme,
                settings.acme_enabled,
            )
            t.stop()
            t.remove()
        else:
            if t.status != "running":
                t.start()
            return
    except docker.errors.NotFound:
        pass

    volumes = {
        "/var/run/docker.sock": {"bind": "/var/run/docker.sock", "mode": "ro"},
        str(dynamic_dir): {"bind": "/etc/traefik/dynamic", "mode": "ro"},
    }
    command = [
        "--log.level=INFO",
        "--providers.docker=true",
        "--providers.docker.exposedbydefault=false",
        "--providers.file.directory=/etc/traefik/dynamic",
        "--providers.file.watch=true",
        "--entrypoints.web.address=:80",
    ]
    if settings.routing_tls:
        ports = {"80/tcp": 80, "443/tcp": 443}
        command += [
            "--entrypoints.websecure.address=:443",
            "--entrypoints.web.http.redirections.entryPoint.to=websecure",
            "--entrypoints.web.http.redirections.entryPoint.scheme=https",
        ]
    else:
        # Plain HTTP on :80 only — either an upstream (e.g. Cloudflare tunnel)
        # terminates TLS and forwards here over HTTP, or the deployment really
        # is plain HTTP end to end (public_scheme = "http").
        ports = {"80/tcp": 80}
        if _trusts_upstream_headers(settings):
            # Trust the upstream's X-Forwarded-* headers. Without this Traefik
            # overwrites X-Forwarded-Proto with the actual connection scheme
            # (http on this entrypoint), so the tunnel's `X-Forwarded-Proto:
            # https` would be lost and Oduflow would treat the request as
            # insecure (dropping the cookie Secure flag and generating http://
            # links). This entrypoint is only meant to receive traffic from the
            # trusted TLS terminator, so trusting all forwarded headers here is
            # intended. Without such a terminator the entrypoint is directly
            # exposed and anyone could forge the header, so it stays off.
            command.append("--entrypoints.web.forwardedHeaders.insecure=true")

    if settings.acme_enabled:
        volumes[settings.traefik_acme_volume] = {"bind": "/acme", "mode": "rw"}
        command += [
            "--certificatesresolvers.letsencrypt.acme.httpchallenge.entrypoint=web",
            f"--certificatesresolvers.letsencrypt.acme.email={settings.acme_email}",
            "--certificatesresolvers.letsencrypt.acme.storage=/acme/acme.json",
        ]

    traefik = client.containers.run(
        "traefik:v3",
        name=settings.traefik_container,
        detach=True,
        network=settings.shared_network,
        ports=ports,
        extra_hosts={"host.docker.internal": "host-gateway"},
        volumes=volumes,
        command=command,
        labels=system_labels,
        restart_policy={"Name": "unless-stopped"},
        log_config=container_log_config(settings),
    )
    # Reconnect existing routes before any blocking PostgreSQL work.
    for team in settings.teams.values():
        try:
            network = client.networks.get(
                get_team_network_name(team.team_id, settings.prefix)
            )
            network.connect(traefik)
        except docker.errors.NotFound:
            continue  # First startup creates missing networks later.
        except docker.errors.APIError as exc:
            if "already exists" not in str(exc).lower():
                raise
    logger.info("Created container %s", settings.traefik_container)


def _traefik_args(cmd: Any) -> dict[str, str]:
    """``--key=value`` Traefik arguments, keys lowercased (Traefik ignores case)."""
    args: dict[str, str] = {}
    for arg in cmd if isinstance(cmd, list) else []:
        text = str(arg)
        if not text.startswith("--"):
            continue
        key, _, value = text.partition("=")
        args[key.lower()] = value
    return args


def _traefik_stack_mismatches(client: DockerClient, settings: Settings) -> list[str]:
    """How the live proxy falls short of what Stack routes need, or ``[]``.

    Read-only. Environment, production and service labels follow the
    current settings: ``websecure`` with TLS, ``web`` without, a certificate
    resolver when :attr:`Settings.uses_acme`, and the certificate store, as a
    volume mounted on the proxy, whenever :attr:`Settings.acme_enabled`
    declares one. Forwarded-header
    trust and static route targets do not affect those labels.
    """
    try:
        proxy = client.containers.get(settings.traefik_container)
    except docker.errors.NotFound:
        return [f"the Traefik container {settings.traefik_container} is missing"]

    problems: list[str] = []
    if proxy.status != "running":
        problems.append(f"{settings.traefik_container} is {proxy.status}, not running")
    args = _traefik_args((proxy.attrs.get("Config") or {}).get("Cmd"))
    redirect_to = args.get("--entrypoints.web.http.redirections.entrypoint.to")
    redirect_scheme = args.get("--entrypoints.web.http.redirections.entrypoint.scheme")
    if args.get("--entrypoints.web.address") != ":80":
        problems.append("it has no web entrypoint on :80")
    if settings.routing_tls:
        if args.get("--entrypoints.websecure.address") != ":443":
            problems.append("it has no websecure entrypoint on :443")
        if (redirect_to or "").lower() != "websecure" or (
            redirect_scheme or ""
        ).lower() != "https":
            problems.append("it does not redirect web to websecure over HTTPS")
    elif any(key.startswith("--entrypoints.web.http.redirections.") for key in args):
        problems.append("it redirects web traffic although TLS is off")

    if settings.uses_acme and args.get(
        "--certificatesresolvers.letsencrypt.acme.storage"
    ) != ("/acme/acme.json"):
        problems.append("it does not declare the letsencrypt resolver")
    if settings.acme_enabled:
        # Services mount this store read-only whenever it is declared.
        store_mounted = any(
            isinstance(mount, dict)
            and mount.get("Type") == "volume"
            and mount.get("Name") == settings.traefik_acme_volume
            and os.path.normpath(str(mount.get("Destination") or "")) == "/acme"
            for mount in proxy.attrs.get("Mounts") or []
        )
        if not store_mounted:
            problems.append(
                f"it does not mount the certificate store "
                f"{settings.traefik_acme_volume} at /acme"
            )
        try:
            client.volumes.get(settings.traefik_acme_volume)
        except docker.errors.NotFound:
            problems.append(
                f"the certificate store volume {settings.traefik_acme_volume} "
                "is missing"
            )
    return problems


def check_traefik_for_stack(settings: Settings) -> None:
    """Refuse Stack work that the running Traefik proxy cannot route.

    A standalone run preserves a route file and proxy that belong to the HTTP
    server (see :func:`_reconcile_traefik`), so a TLS or ACME change made
    since then is not applied. Stack resources created now would carry labels
    for entrypoints, a resolver or a certificate store the proxy lacks. This
    check runs before any Stack build or mutation and changes nothing itself:
    it never starts, recreates or reconfigures Traefik, writes route files or
    creates the store.
    """
    if settings.routing_mode != "traefik":
        return
    problems = _traefik_stack_mismatches(get_client(), settings)
    if not problems:
        return
    raise PrerequisiteNotMetError(
        _traefik_mismatch_message(
            settings,
            "so the Stack was not applied and no Stack resource was changed",
            problems,
            "run the Stack again",
        )
    )


def _traefik_mismatch_message(
    settings: Settings, outcome: str, problems: list[str], retry: str
) -> str:
    config_path = pathlib.Path(settings.etc_dir) / "traefik-dynamic" / "oduflow.yml"
    return (
        f"Traefik does not match the current [routing] settings, {outcome}: "
        + "; ".join(problems)
        + ". Standalone commands keep the Traefik container and "
        f"{config_path} when that file holds routes of the Oduflow HTTP "
        "server. Start Oduflow in HTTP mode once to apply the settings, then "
        f"{retry}. If this installation never runs the HTTP "
        "server, follow 'Static routes without the HTTP server' in the "
        "Traefik documentation."
    )


# Set by the MCP tool wrapper for requests served over stdio: that server never
# reconciled Traefik with the current settings (see _reconcile_traefik), so a
# tool that publishes routing labels checks the live proxy first. Unset for
# HTTP requests, ``oduflow call``, startup Stack runs and background threads.
MCP_ROUTING_GUARD: contextvars.ContextVar[bool] = contextvars.ContextVar(
    "oduflow_mcp_routing_guard", default=False
)


def mcp_routing_problems(settings: Settings) -> list[str]:
    """Why the live proxy cannot route new labels for this MCP request, or ``[]``.

    Empty outside a stdio MCP request (see :data:`MCP_ROUTING_GUARD`) and
    outside Traefik mode. Read-only and evaluated on every call, so a repaired
    proxy is accepted on the next attempt in the same session.
    """
    if not MCP_ROUTING_GUARD.get() or settings.routing_mode != "traefik":
        return []
    return _traefik_stack_mismatches(get_client(), settings)


def mcp_routing_refusal(
    operation: str,
    problems: list[str],
    settings: Settings,
    outcome: str = "",
) -> str:
    """The refusal text for *operation* given :func:`mcp_routing_problems`.

    *outcome* replaces the default "was refused before it changed anything"
    for a caller that already did in-place work, such as a code pull.
    """
    return _traefik_mismatch_message(
        settings,
        f"so {operation} {outcome or 'was refused before it changed anything'}",
        problems,
        "retry",
    )


def check_traefik_for_mcp(settings: Settings, operation: str) -> None:
    """Refuse a stdio MCP *operation* whose routing labels Traefik lacks.

    Called before the operation pulls images, creates or deletes anything, so
    the refused request leaves containers, route files, volumes and firewall
    rules exactly as they were. Changes nothing itself.
    """
    problems = mcp_routing_problems(settings)
    if problems:
        raise PrerequisiteNotMetError(
            mcp_routing_refusal(operation, problems, settings)
        )


def _destroy_traefik(
    client: DockerClient, settings: Settings, removed: list[str]
) -> None:
    try:
        t = client.containers.get(settings.traefik_container)
        t.stop()
        t.remove(v=True)
        removed.append(settings.traefik_container)
    except docker.errors.NotFound:
        pass

    try:
        v = client.volumes.get(settings.traefik_acme_volume)
        v.remove()
        removed.append(settings.traefik_acme_volume)
    except docker.errors.NotFound:
        pass


def _exec_exit_code(
    client: DockerClient,
    container: Any,
    cmd: list[str],
    *,
    timeout: float = 10.0,
) -> int:
    """Run *cmd* in *container* and return its exit code within *timeout*.

    ``container.exec_run`` cannot be used where a hang must not be fatal:
    docker-py reads the exec output off a socket whose timeout it deliberately
    disables (``APIClient._disable_socket_timeout``), so an exec that never
    finishes — a container wedged by a daemon restart, for instance — blocks the
    caller forever. Starting the exec detached and polling ``exec_inspect``
    keeps every Docker call under the client's own request timeout and makes the
    wait genuinely bounded.

    Raises ``TimeoutError`` when the command is still running at the deadline;
    Docker API failures propagate as ``docker.errors.APIError``.
    """
    exec_id = client.api.exec_create(container.id, cmd)["Id"]
    client.api.exec_start(exec_id, detach=True)
    deadline = time.monotonic() + timeout
    while True:
        info = client.api.exec_inspect(exec_id)
        if not info.get("Running"):
            exit_code = info.get("ExitCode")
            # A finished exec with no reported code is not a success.
            return 1 if exit_code is None else int(exit_code)
        if time.monotonic() >= deadline:
            raise TimeoutError(
                f"'{' '.join(cmd)}' in {container.name} did not finish "
                f"within {timeout:.0f}s"
            )
        time.sleep(0.5)


_PG_READY_TIMEOUT = 30


def _wait_pg_ready(
    client: DockerClient,
    settings: Settings,
    timeout: int = _PG_READY_TIMEOUT,
    *,
    container_name: str | None = None,
    exec_timeout: float = 10.0,
) -> None:
    # container_name selects the PostgreSQL instance: the shared dev one by
    # default, or the production cluster (settings.prod_db_container).
    container = client.containers.get(container_name or settings.shared_db_container)
    deadline = time.monotonic() + timeout
    for _ in range(timeout):
        try:
            # Over TCP: on a fresh volume the official entrypoint first runs a
            # temporary socket-only server for its setup, then stops it.
            ready = _exec_exit_code(
                client,
                container,
                ["pg_isready", "-h", "127.0.0.1", "-U", settings.db_user],
                timeout=exec_timeout,
            )
            if ready == 0:
                probe = _exec_exit_code(
                    client,
                    container,
                    [
                        "psql",
                        "-U",
                        settings.db_user,
                        "-d",
                        "postgres",
                        "-tAc",
                        "SELECT 1;",
                    ],
                    timeout=exec_timeout,
                )
                if probe == 0:
                    return
        except docker.errors.APIError:
            # The DB container isn't running yet — still starting, or restarting
            # after a crash (e.g. the disk filled up). Docker's exec_create then
            # returns 409. Treat it as "not ready" and retry instead of letting a
            # transient state crash the whole server startup (which systemd would
            # turn into a restart loop).
            pass
        except TimeoutError as exc:
            # A wedged exec is also just "not ready": retry, and let the loop's
            # own deadline decide when to give up.
            logger.warning("PostgreSQL readiness probe timed out: %s", exc)
        if time.monotonic() >= deadline:
            break
        time.sleep(1)
    raise PrerequisiteNotMetError(
        f"PostgreSQL ({container.name}) did not become ready within "
        f"{timeout}s. Check its logs: docker logs {container.name}"
    )


def _exec_sql(
    client: DockerClient,
    settings: Settings,
    sql: str,
    db: str = "postgres",
    *,
    container_name: str | None = None,
    user: str | None = None,
) -> str:
    # ``user`` runs the statement as a specific PostgreSQL role instead of the
    # shared-cluster superuser (settings.db_user). Repo-controlled sanitize SQL
    # must run as the environment's scoped, non-superuser role so it cannot
    # ``COPY ... TO PROGRAM`` (RCE) or reach another team's database. The role
    # confines SQL only: psql runs here inside the PostgreSQL container, so the
    # caller must keep psql meta-commands out of ``sql`` (the sanitizer rejects
    # them; caller-written SQL goes through odoo_ops.run_db_query instead).
    #
    # Without ``user`` (or with the superuser named as it) the statement runs
    # as the superuser, and then nothing in it may resolve to an object a
    # tenant controls: an unqualified operator or function is looked up along
    # ``search_path``, where the owner of a database can plant a closer match
    # (``public.!~~(name, name)`` beats the built-in ``LIKE`` for a ``name``
    # column) and set the path itself with ``ALTER DATABASE ... SET``. So
    # every superuser session pins the path before the statement; see
    # _superuser_psql.
    #
    # A session that enters a database other than the maintenance one also
    # switches event triggers off where the server can (PostgreSQL 17+): one
    # ``ON login`` runs its function while the session is being set up, before
    # any statement of ours. See superuser_session_environment, and
    # disable_event_triggers for the statements that are DDL.
    container = client.containers.get(container_name or settings.shared_db_container)
    as_superuser = not user or user == settings.db_user
    cmd = (
        _superuser_psql(settings, db, sql)
        if as_superuser
        else ["psql", "-U", str(user), "-d", db, "-tAc", sql]
    )
    environment = (
        superuser_session_environment(settings, container)
        if as_superuser and db != MAINTENANCE_DATABASE
        else {}
    )
    # Passed only when there is something to pass: the option is a superuser's
    # to set, so a scoped role's session must never carry it.
    exit_code, output = (
        container.exec_run(cmd, environment=environment, demux=True)
        if environment
        else container.exec_run(cmd, demux=True)
    )
    stdout, stderr = output if isinstance(output, tuple) else (output, None)
    result = _container_output(stdout or b"")
    diagnostic = _container_output(stderr or b"")
    if exit_code != 0:
        raise ExternalCommandError("psql", exit_code, diagnostic or result)
    if diagnostic:
        logger.debug("PostgreSQL diagnostic: %s", diagnostic[-2000:])
    return result.strip()


# Session setting for every statement the superuser runs. pg_temp is named so
# that it comes last: left out, it would be searched before pg_catalog.
SUPERUSER_SEARCH_PATH_SQL = "SET search_path = pg_catalog, pg_temp"


def _superuser_psql(settings: Settings, db: str, sql: str) -> list[str]:
    """``psql`` argv running *sql* as the superuser with a pinned search_path.

    The pin is a statement of its own, issued once the session exists:
    ``ALTER DATABASE/ROLE ... SET search_path`` takes effect while
    connecting, and a ``SET`` sent afterwards is what replaces it whatever
    the database or the role says. Each ``-c`` is a separate transaction in
    one session, which keeps statements such as CREATE DATABASE outside a
    transaction block.
    ``ON_ERROR_STOP`` makes a failed pin fail the call instead of letting the
    statement run without it, and ``-q`` keeps the pin's ``SET`` tag out of
    the result.
    """
    return [
        "psql",
        "-q",
        "-v",
        "ON_ERROR_STOP=1",
        "-U",
        settings.db_user,
        "-d",
        db,
        "-c",
        SUPERUSER_SEARCH_PATH_SQL,
        "-tAc",
        sql,
    ]


# The database every cluster is born with. Oduflow connects to it for what
# concerns the cluster (roles, CREATE / DROP DATABASE); no tenant owns it.
MAINTENANCE_DATABASE = "postgres"

# An event trigger runs its function with the rights of whoever issues the
# statement that fires it — every DDL statement of that database, and since
# PostgreSQL 17 every login to it (``ON login``). Only a superuser can create
# one, but a dump loaded as the superuser by an older version could, and
# ``CREATE DATABASE ... TEMPLATE`` copies it into every clone, where the
# function it calls ends up owned by the clone's tenant. It is called by OID,
# so the pinned search_path does not come into it.
#
# PostgreSQL 17 has a switch for the session, which only a superuser may set.
# Sent with the connection, it is in force before a login trigger would fire,
# and it outranks whatever ALTER DATABASE / ALTER ROLE ... SET says. Older
# servers do not know the setting and would refuse the connection over it;
# they have no login triggers either, and DDL is covered by
# disable_event_triggers on every release.
EVENT_TRIGGERS_OFF_OPTIONS = "-c event_triggers=off"
_EVENT_TRIGGER_SWITCH_VERSION = 170000

# server_version_num per PostgreSQL container id. A container never changes
# its image, so neither does the answer; an upgraded cluster is a new one.
_SERVER_VERSIONS: dict[str, int] = {}


def _server_version_num(settings: Settings, container: Any) -> int:
    """``server_version_num`` of the cluster in *container*, asked for once.

    Asked in the maintenance database, which is why sessions there go
    without the event trigger switch: this one could not know yet.
    """
    key = getattr(container, "id", None)
    if isinstance(key, str) and key in _SERVER_VERSIONS:
        return _SERVER_VERSIONS[key]
    exit_code, output = container.exec_run(
        _superuser_psql(settings, MAINTENANCE_DATABASE, "SHOW server_version_num;")
    )
    result = output.decode("utf-8") if isinstance(output, bytes) else str(output)
    if exit_code != 0:
        raise ExternalCommandError("psql", exit_code, result)
    try:
        version = int(result.strip())
    except ValueError:
        raise ExternalCommandError(
            "psql", exit_code, f"Unexpected server_version_num: {result.strip()!r}"
        ) from None
    if isinstance(key, str) and key:
        _SERVER_VERSIONS[key] = version
    return version


def event_trigger_switch_supported(version_num: int) -> bool:
    """Whether a server (``server_version_num``) knows ``event_triggers``."""
    return version_num >= _EVENT_TRIGGER_SWITCH_VERSION


def superuser_session_environment(settings: Settings, container: Any) -> dict[str, str]:
    """Environment of a superuser client entering a tenant's database.

    For ``psql``, ``pg_dump`` and ``pg_restore`` alike: ``PGOPTIONS`` that
    keeps event triggers from firing in the session, on a server that has
    the setting, and nothing on one that does not.
    """
    if event_trigger_switch_supported(_server_version_num(settings, container)):
        return {"PGOPTIONS": EVENT_TRIGGERS_OFF_OPTIONS}
    return {}


def _json_answer(output: str, kind: type) -> Any:
    """The JSON value of type *kind* a query printed, else None.

    psql's stderr arrives in the same stream as the row (a collation version
    warning on connect, for one), so the row is looked for, not assumed.
    """
    for line in output.splitlines():
        line = line.strip()
        if not line.startswith(("[", "{")):
            continue
        try:
            value = json.loads(line)
        except ValueError:
            continue
        if isinstance(value, kind):
            return value
    return None


# Catalog only, every name spelled out: this is the superuser reading a
# database whose content is a tenant's. Names go through text on their way
# into JSON, which looks up a cast for no built-in type.
_ENABLED_EVENT_TRIGGERS_SQL = (
    "SELECT COALESCE(pg_catalog.json_agg(pg_catalog.json_build_object("
    "'name', t.evtname::pg_catalog.text, "
    "'event', t.evtevent::pg_catalog.text, "
    "'function', t.evtfoid::pg_catalog.regprocedure::pg_catalog.text)), "
    "'[]'::pg_catalog.json) FROM pg_catalog.pg_event_trigger t "
    "WHERE t.evtenabled OPERATOR(pg_catalog.<>) 'D';"
)
# The names are quoted by the server (%I): they are whatever a dump said.
_DISABLE_EVENT_TRIGGERS_SQL = (
    "DO $$ DECLARE r RECORD; BEGIN "
    "SET LOCAL search_path = pg_catalog; "
    "FOR r IN SELECT t.evtname FROM pg_event_trigger t WHERE t.evtenabled <> 'D' "
    "LOOP EXECUTE format('ALTER EVENT TRIGGER %I DISABLE', r.evtname); "
    "END LOOP; END $$;"
)


def enabled_event_triggers(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> list[dict[str, str]]:
    """Event triggers of *database* that would fire: name, event, function.

    A read of one catalog table, which fires nothing itself. An answer that
    cannot be read is an error, not "none": the callers are about to run DDL
    as the superuser on the strength of it.
    """
    output = _exec_sql(
        client,
        settings,
        _ENABLED_EVENT_TRIGGERS_SQL,
        database,
        container_name=container_name,
    )
    found = _json_answer(output, list)
    if found is None:
        raise ExternalCommandError(
            "psql",
            0,
            f"Could not read the event triggers of database '{database}': "
            f"{output[-500:] or 'no answer'}",
        )
    return [
        {key: str(entry.get(key, "")) for key in ("name", "event", "function")}
        for entry in found
        if isinstance(entry, dict)
    ]


def disable_event_triggers(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> list[str]:
    """Disable the event triggers of *database* that would fire; return them.

    Call it before the superuser runs DDL inside a database that holds, or
    was copied from, a tenant's content: ``ALTER ... OWNER``, ``REASSIGN
    OWNED``, ``DROP OWNED`` and ``DROP SEQUENCE`` all fire
    ``ddl_command_start``, and the function behind an event trigger is the
    tenant's to rewrite once the clone's objects are handed to its role. One
    catalog query when there is nothing to do, which is every database loaded
    since dumps stopped being the superuser's.

    Disabled, not dropped and not refused. Dropping would destroy something
    the operator may want to look at. Refusing would stop every environment
    made from such a template, and the remedy it would name — loading the
    template again — fails on the very same statement, since the role that
    loads dumps now cannot create an event trigger. Disabled is also what a
    rebuilt template amounts to, and it lasts: altering an event trigger takes
    a superuser, so no tenant can turn one back on. Commands on event
    triggers fire no event trigger themselves, on any release.
    """
    found = enabled_event_triggers(
        client, settings, database, container_name=container_name
    )
    if not found:
        return []
    _exec_sql(
        client,
        settings,
        _DISABLE_EVENT_TRIGGERS_SQL,
        database,
        container_name=container_name,
    )
    left = enabled_event_triggers(
        client, settings, database, container_name=container_name
    )
    if left:
        raise PrerequisiteNotMetError(
            f"Database '{database}' still has enabled event triggers "
            f"({', '.join(_plain(entry['name']) for entry in left)}), which would run "
            "with the PostgreSQL superuser's rights. Drop them as the "
            "superuser (DROP EVENT TRIGGER ...) and retry."
        )
    logger.warning(
        "Disabled %d event trigger(s) in database %s of %s before running DDL "
        "there as the PostgreSQL superuser: %s. An event trigger runs its "
        "function with the rights of whoever issues the statement, and only a "
        "superuser can create one, so these came with a dump that an older "
        "version loaded as the superuser. They stay disabled; rebuild the "
        "template they came from to be rid of them (see 'What an older load "
        "may have left behind' in the templates guide).",
        len(found),
        database,
        container_name or settings.shared_db_container,
        "; ".join(
            f"{_plain(entry['name'])} (on {_plain(entry['event'])}, "
            f"runs {_plain(entry['function'])})"
            for entry in found
        ),
    )
    return [entry["name"] for entry in found]


def get_team_db_usage_bytes(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    *,
    excluding_database: str | None = None,
) -> int:
    """Combined on-disk size of the team's PostgreSQL databases (environments,
    templates, and auxiliary-service databases).

    One catalog query: ``pg_database_size()`` stats the database's files under
    PGDATA (each database is one directory there) — it does not scan table
    contents, so this is milliseconds, not a table walk. Names are filtered in
    Python to avoid LIKE-pattern escaping of the team id.

    Environment and template databases are matched by prefix, which is what
    their released naming allows. A clone of a template is the size of a whole
    database and has to count against the team that asked for it, and only
    that team. An import's scratch databases live outside every team's
    prefix, so they are billed by tablespace. A refresh's scratch databases
    sit inside the team's environment prefix, but one of team ``a_b`` also
    starts with team ``a``'s prefix, so they are billed to the team their name
    designates instead. The legacy, team-less refresh namespace
    (``oduflow_sync_*``/``oduflow_previous_*``) belongs to no team, so it is no
    one's to pay for — not even a team called ``sync`` or ``previous`` whose
    prefix it shares.

    Service databases are matched by exact name instead: team ids are
    unvalidated, so a prefix like ``oduflow_service_<team>_`` would also
    capture the *environment* databases of a team literally named
    ``service_<team>`` and bill them to the wrong quota. The credential
    records are authoritative for which service databases a team owns, so the
    exact set is cheap to derive.
    """
    rows = _exec_sql(
        client,
        settings,
        "SELECT d.datname, pg_database_size(d.datname), t.spcname FROM pg_database d "
        "JOIN pg_tablespace t ON t.oid = d.dattablespace "
        "WHERE d.datname NOT IN ('template0','template1','postgres');",
    )
    tablespace = get_tablespace_name(team.team_id)
    prefixes = (
        f"oduflow_{team.team_id}_",
        f"oduflow_template_{team.team_id}_",
    )
    service_databases = {
        get_service_database_name(item, team.team_id)
        for item in service_database_credentials.list_names(team)
    }
    total = 0
    for line in rows.splitlines():
        name, _, rest = line.partition("|")
        if name == excluding_database:
            continue
        size, _, placement = rest.partition("|")
        if not size.strip().isdigit():
            continue
        if TEMPLATE_SCRATCH_DB_RE.fullmatch(name):
            if placement == tablespace:
                total += int(size)
        elif is_env_refresh_db_name(name):
            # A refresh database is billed to the team it names, never to one
            # whose prefix it merely shares (team "a" vs "a_b"); legacy names
            # name no team at all.
            if is_team_env_refresh_db_name(name, team.team_id):
                total += int(size)
        elif name.startswith(prefixes) or name in service_databases:
            total += int(size)
    return total


def check_db_quota(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    estimated_new_db_bytes: int = 0,
    *,
    replacing_database: str | None = None,
) -> None:
    """Raise if the team's PostgreSQL usage is at or over its ``db_quota_gb``.

    Called before operations that create a *new* database (environment or
    template); replacement operations (refresh/reload) are not gated so a
    team at its quota can still shrink or refresh what it has. 0 disables
    the quota. ``estimated_new_db_bytes`` (the predicted size of the database
    about to be created) makes the check predictive: a clone that would land
    over the quota is refused before CREATE DATABASE starts, not after it
    fails halfway. For a destructive recreate, omit only the exact database
    that teardown will drop, matching the subsequent create-time check.
    """
    if team.db_quota_gb <= 0:
        return
    used = get_team_db_usage_bytes(
        client, settings, team, excluding_database=replacing_database
    )
    quota = team.db_quota_gb * 1024**3
    projected = used + max(estimated_new_db_bytes, 0)
    if projected >= quota:
        raise PrerequisiteNotMetError(
            f"Team '{team.team_id}' database quota exceeded: "
            f"{used / 1024**3:.1f} GB used plus an estimated "
            f"{max(estimated_new_db_bytes, 0) / 1024**3:.1f} GB for the new "
            f"database exceeds the {team.db_quota_gb} GB quota "
            "(db_quota_gb in oduflow.toml). Delete unused environments, "
            "templates, or service databases, or raise the quota."
        )


# Disk admission control for environment creation: refuse to start when a
# target filesystem would be left without breathing room. Deliberately
# constants, not TOML options — the reserve exists so PostgreSQL never hits
# 0 bytes free (at which point even deleting environments fails).
_DISK_MIN_FREE_GB = 5.0  # production floor; comfort target on dev-only hosts
_DISK_MIN_FREE_PERCENT = 5.0  # relative floor for small disks
_DISK_RESERVE_CAP_GB = 10.0  # cap on the percent leg (large/dev-machine disks)
_DISK_RECOVERY_FLOOR_BYTES = 1024**3  # minimum reserve on dev-only devices
_DISK_DEV_RESERVE_PERCENT = 1.0  # dev-only devices: relative reserve leg
_DISK_DEV_RESERVE_CAP_GB = 2.0  # cap on the dev reserve (large dev disks)
_PGDATA_WAL_BUDGET_BYTES = 1024**3  # WAL + catalogs written during a clone
_DISK_ESTIMATE_MARGIN = 1.2  # safety multiplier on the write estimate
_CLONE_BUDGET_BYTES = 512 * 1024**2  # remote git checkout allowance
_OVERLAY_HEADROOM_BYTES = 512 * 1024**2  # upper/work layer of an overlay
_GREENFIELD_DB_BYTES = 1024**3  # `-i base` init without a template


def estimate_new_db_bytes(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str | None,
) -> int:
    """Predicted on-disk size of the environment database about to be created.

    ``CREATE DATABASE ... TEMPLATE`` physically copies the template, so
    ``pg_database_size()`` of the template DB is the exact answer. Estimation
    failures fall back to the greenfield budget rather than blocking creation.
    """
    if template_name is None:
        return _GREENFIELD_DB_BYTES
    tpl_db = get_template_db_name(template_name, team.team_id)
    try:
        return int(_exec_sql(client, settings, f"SELECT pg_database_size('{tpl_db}');"))
    except Exception:
        logger.warning("Could not measure template DB '%s' size", tpl_db, exc_info=True)
        return _GREENFIELD_DB_BYTES


def _estimate_template_filestore_bytes(
    settings: Settings, team: TeamSettings, template_name: str
) -> int:
    """Bytes the new environment's filestore will occupy on the host.

    Mirrors the mode selection in ``env_ops._mount_filestore``: an overlay
    mount (Linux only) does not copy the lower layer and needs only headroom
    for the upper/work dirs; a plain copy needs the full template size.
    """
    fs_path = team.get_template_filestore_path(template_name)
    if not os.path.isdir(fs_path):
        return 0
    metadata: dict[str, Any] = {}
    metadata_path = team.get_template_metadata_path(template_name)
    if os.path.isfile(metadata_path):
        try:
            with open(metadata_path) as f:
                metadata = json.load(f)
        except (json.JSONDecodeError, OSError):
            metadata = {}
    fs_size_mb = metadata.get("filestore_size_mb")
    if not isinstance(fs_size_mb, (int, float)):
        from oduflow.docker_ops.env_ops import _dir_size_mb

        logger.info(
            "Template '%s' metadata lacks filestore_size_mb; scanning filestore",
            template_name,
        )
        fs_size_mb = _dir_size_mb(fs_path)
    use_overlay = metadata.get("use_overlay")
    if use_overlay is None:
        use_overlay = fs_size_mb >= settings.overlay_threshold_mb
    if use_overlay and sys.platform.startswith("linux"):
        return _OVERLAY_HEADROOM_BYTES
    return int(fs_size_mb * 1024**2)


def _existing_anchor(path: str) -> str | None:
    """Nearest existing ancestor of ``path`` (which may not exist yet)."""
    p = os.path.realpath(path)
    while p and not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            return None
        p = parent
    return p or None


def _reserve_bytes(total: int) -> int:
    """max(5 GiB, min(5% of the disk, 10 GiB)) — the percent leg is capped so
    a large disk (e.g. a 1 TB dev machine) is not held to a ~50 GiB reserve."""
    percent_leg = min(
        total * _DISK_MIN_FREE_PERCENT / 100, _DISK_RESERVE_CAP_GB * 1024**3
    )
    return int(max(_DISK_MIN_FREE_GB * 1024**3, percent_leg))


def _headroom_bytes(total: int, reserve: int, *, prod_shared: bool) -> int:
    """Bytes that must remain free after the estimated write.

    Devices holding production data keep the full reserve. Dev-only devices
    relax it to max(1 GiB, min(1% of total, 2 GiB)) — derived from the disk
    size, never from current free space, so repeated creations face the same
    threshold instead of ratcheting the remaining space toward zero.
    """
    if prod_shared:
        return reserve
    percent_leg = min(
        total * _DISK_DEV_RESERVE_PERCENT / 100, _DISK_DEV_RESERVE_CAP_GB * 1024**3
    )
    return min(reserve, int(max(_DISK_RECOVERY_FLOOR_BYTES, percent_leg)))


def _prod_shared_devices(client: DockerClient, settings: Settings) -> set[int] | None:
    """``st_dev`` values of devices holding production data.

    Empty set when production is disabled. ``None`` when production is enabled
    but the device cannot be determined (volume missing or mountpoint not
    visible, e.g. Docker Desktop): callers must then assume every checked
    filesystem may be shared with production.
    """
    if not settings.prod_enabled:
        return set()
    try:
        volume = client.volumes.get(settings.prod_db_volume)
        attrs = volume.attrs if isinstance(volume.attrs, dict) else {}
        mountpoint = attrs.get("Mountpoint", "")
        if isinstance(mountpoint, str) and mountpoint and os.path.isdir(mountpoint):
            return {os.stat(mountpoint).st_dev}
    except docker.errors.NotFound:
        # Dev can be provisioned before prod PG. Keep the conservative reserve.
        return None
    except Exception:
        logger.warning("Could not locate production DB volume device", exc_info=True)
    return None


def _pgdata_usage_via_df(
    client: DockerClient, settings: Settings
) -> tuple[int, int] | None:
    """(total, free) bytes of PGDATA measured inside the shared DB container.

    Fallback for hosts where the named volume's mountpoint is not visible
    (macOS / Docker Desktop). Returns None when the container or df is
    unavailable — the check is then skipped, never fatal.
    """
    try:
        container = client.containers.get(settings.shared_db_container)
        exit_code, output = container.exec_run(
            ["df", "-Pk", "/var/lib/postgresql/data"]
        )
        if exit_code != 0:
            return None
        text = output.decode("utf-8") if isinstance(output, bytes) else str(output)
        fields = text.strip().splitlines()[-1].split()
        # POSIX df -Pk: Filesystem 1024-blocks Used Available Capacity Mounted
        return int(fields[1]) * 1024, int(fields[3]) * 1024
    except Exception:
        logger.warning("Could not measure PGDATA disk usage via df", exc_info=True)
        return None


def check_disk_space(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str | None,
    *,
    estimated_db_bytes: int,
    local_mount: bool = False,
    env_name: str = "",
) -> None:
    """Refuse environment creation when a target filesystem lacks room.

    Estimates the bytes each target directory will receive (database
    tablespace, workspace filestore + checkout, a WAL/catalog budget for the
    PGDATA volume), groups targets that share a device via ``st_dev``, and
    requires ``free - estimate*margin`` to stay at or above
    ``max(5 GiB, min(5% of total, 10 GiB))`` on devices that hold production
    data (the production DB volume's device; every device when it cannot be
    determined). Dev-only devices relax this to
    ``max(1 GiB, min(1% of total, 2 GiB))`` — a function of the disk size, not
    of current free space. Like ``check_db_quota``, only new creation is
    gated — delete/cleanup paths stay available so a full disk can always be
    recovered.
    """
    fs_bytes = (
        _estimate_template_filestore_bytes(settings, team, template_name)
        if template_name is not None
        else 0
    )
    clone_bytes = 0 if local_mount else _CLONE_BUDGET_BYTES
    targets: list[tuple[str, str, int]] = [
        (
            "database tablespace",
            os.path.join(_pg_tablespaces_host_dir(settings), f"team_{team.team_id}"),
            max(estimated_db_bytes, 0),
        ),
        (
            "workspace (filestore + checkout)",
            team.workspaces_dir,
            fs_bytes + clone_bytes,
        ),
    ]

    pgdata_df: tuple[int, int] | None = None
    mountpoint = ""
    try:
        volume = client.volumes.get(settings.shared_db_volume)
        attrs = volume.attrs if isinstance(volume.attrs, dict) else {}
        raw = attrs.get("Mountpoint", "")
        mountpoint = raw if isinstance(raw, str) else ""
    except Exception:
        logger.warning("Could not inspect shared DB volume", exc_info=True)
    if mountpoint and os.path.isdir(mountpoint):
        targets.append(("PostgreSQL data (WAL)", mountpoint, _PGDATA_WAL_BUDGET_BYTES))
    else:
        pgdata_df = _pgdata_usage_via_df(client, settings)

    prod_devices = _prod_shared_devices(client, settings)

    groups: dict[int, dict[str, Any]] = {}
    for label, path, nbytes in targets:
        anchor = _existing_anchor(path)
        if anchor is None:
            logger.warning("Disk check: no existing ancestor for %s (%s)", path, label)
            continue
        try:
            dev = os.stat(anchor).st_dev
        except OSError:
            logger.warning("Disk check: cannot stat %s (%s)", anchor, label)
            continue
        group = groups.setdefault(dev, {"anchor": anchor, "bytes": 0, "labels": []})
        group["bytes"] += nbytes
        group["labels"].append(label)

    problems: list[str] = []
    checked: list[dict[str, Any]] = []
    for dev, group in groups.items():
        try:
            usage = shutil.disk_usage(group["anchor"])
        except OSError:
            logger.warning("Disk check: disk_usage failed for %s", group["anchor"])
            continue
        required = int(group["bytes"] * _DISK_ESTIMATE_MARGIN)
        reserve = _reserve_bytes(usage.total)
        headroom = _headroom_bytes(
            usage.total,
            reserve,
            prod_shared=prod_devices is None or dev in prod_devices,
        )
        checked.append(
            {
                "anchor": group["anchor"],
                "components": group["labels"],
                "free_gb": round(usage.free / 1024**3, 1),
                "required_gb": round(required / 1024**3, 1),
                "reserve_gb": round(reserve / 1024**3, 1),
                "headroom_gb": round(headroom / 1024**3, 1),
            }
        )
        if usage.free - required < headroom:
            problems.append(
                f"{' + '.join(group['labels'])} on '{group['anchor']}': "
                f"{usage.free / 1024**3:.1f} GiB free, creation needs "
                f"~{required / 1024**3:.1f} GiB and {headroom / 1024**3:.1f} GiB "
                "must stay free"
            )
    if pgdata_df is not None:
        total, free = pgdata_df
        required = int(_PGDATA_WAL_BUDGET_BYTES * _DISK_ESTIMATE_MARGIN)
        reserve = _reserve_bytes(total)
        # The in-container device cannot be compared against the production
        # volume's st_dev, so fall back to the host-wide production flag.
        headroom = _headroom_bytes(total, reserve, prod_shared=settings.prod_enabled)
        checked.append(
            {
                "anchor": "PGDATA (in-container)",
                "components": ["PostgreSQL data (WAL)"],
                "free_gb": round(free / 1024**3, 1),
                "required_gb": round(required / 1024**3, 1),
                "reserve_gb": round(reserve / 1024**3, 1),
                "headroom_gb": round(headroom / 1024**3, 1),
            }
        )
        if free - required < headroom:
            problems.append(
                f"PostgreSQL data volume '{settings.shared_db_volume}': "
                f"{free / 1024**3:.1f} GiB free, creation needs "
                f"~{required / 1024**3:.1f} GiB of WAL and "
                f"{headroom / 1024**3:.1f} GiB must stay free"
            )

    logger.info(
        "Disk space check for environment creation",
        extra={
            "env_name": env_name,
            "template": template_name or "none",
            "estimated_db_bytes": estimated_db_bytes,
            "estimated_filestore_bytes": fs_bytes,
            "clone_budget_bytes": clone_bytes,
            "filesystems": checked,
            "problems": len(problems),
        },
    )
    if problems:
        raise PrerequisiteNotMetError(
            f"Not enough free disk space to create environment '{env_name}'. "
            + "; ".join(problems)
            + ". Delete unused environments or templates and retry."
        )


def pg_clone_strategy_clause(client: DockerClient, settings: Settings) -> str:
    """`` STRATEGY FILE_COPY`` when the server supports it (PG 15+), else "".

    PG 15 changed the CREATE DATABASE default to WAL_LOG, which writes the
    whole template clone through WAL — a large template can transiently double
    its disk cost and fill PGDATA mid-clone. FILE_COPY copies at file level
    and keeps WAL small.
    """
    try:
        version = int(_exec_sql(client, settings, "SHOW server_version_num;"))
    except Exception:
        logger.warning("Could not determine PostgreSQL version", exc_info=True)
        return ""
    return " STRATEGY FILE_COPY" if version >= 150000 else ""


def require_postgres_for_odoo(
    client: DockerClient,
    settings: Settings,
    odoo_image: str,
    *,
    container_name: str | None = None,
) -> None:
    """Refuse an Odoo 20+ image on a PostgreSQL 15 cluster.

    Odoo 20 needs PostgreSQL 16 or newer. Clusters stay on their major until
    the operator raises ``[database].image``, so an older cluster is a normal
    state that must fail before anything is created, not when Odoo starts.
    Images without a version in their reference are not checked.
    """
    from oduflow.odoo_version import major_from_image_reference

    odoo_major = major_from_image_reference(odoo_image)
    if odoo_major is None or odoo_major < 20:
        return
    version = int(
        _exec_sql(
            client, settings, "SHOW server_version_num;", container_name=container_name
        )
    )
    if version < 160000:
        raise PrerequisiteNotMetError(
            f"Odoo {odoo_major} needs PostgreSQL 16 or newer, but "
            f"{container_name or settings.shared_db_container} runs PostgreSQL "
            f"{version // 10000}. Set [database].image to 'postgres:16' or newer "
            "and restart Oduflow to upgrade the clusters; see Upgrading "
            "PostgreSQL in the installation guide."
        )


def _create_pg_role(
    client: DockerClient,
    settings: Settings,
    username: str,
    password: str,
    db_name: str,
    *,
    container_name: str | None = None,
) -> None:
    safe_pw = password.replace("'", "''")
    connection_limit = 64 if container_name == settings.prod_db_container else 16
    _exec_sql(
        client,
        settings,
        f"DO $$ BEGIN "
        f"IF NOT EXISTS (SELECT FROM pg_roles WHERE rolname = '{username}') THEN "
        f"CREATE ROLE \"{username}\" LOGIN PASSWORD '{safe_pw}' CONNECTION LIMIT {connection_limit}; "
        f"END IF; "
        f"END $$;",
        container_name=container_name,
    )
    # Always sync the password — the role may already exist with a stale password
    # from a previously deleted environment.
    _exec_sql(
        client,
        settings,
        f"ALTER ROLE \"{username}\" WITH LOGIN PASSWORD '{safe_pw}' CONNECTION LIMIT {connection_limit};",
        container_name=container_name,
    )
    _exec_sql(
        client,
        settings,
        f'ALTER DATABASE "{db_name}" OWNER TO "{username}";',
        container_name=container_name,
    )
    # Ensure the env role is NOT a member of the superuser role. Ownership of
    # template objects (needed for DDL during module upgrades) is handled by the
    # per-object reassignment in create_environment instead; superuser-role
    # membership would let the env role SET ROLE to superuser — a cross-tenant
    # RCE (#40). The REVOKE also de-escalates roles created before this change.
    _exec_sql(
        client,
        settings,
        f'REVOKE "{settings.db_user}" FROM "{username}";',
        container_name=container_name,
    )
    _exec_sql(
        client,
        settings,
        f'GRANT CONNECT ON DATABASE postgres TO "{_quote_ident(username)}";',
        container_name=container_name,
    )
    logger.info("Created/ensured PG role '%s' for database '%s'", username, db_name)


def _drop_pg_role(
    client: DockerClient,
    settings: Settings,
    username: str,
    *,
    container_name: str | None = None,
) -> None:
    if username == settings.db_user:
        return
    try:
        _exec_sql(
            client,
            settings,
            f'REVOKE "{settings.db_user}" FROM "{username}";',
            container_name=container_name,
        )
    except Exception:
        pass
    try:
        _exec_sql(
            client,
            settings,
            f'DROP OWNED BY "{username}";',
            container_name=container_name,
        )
    except Exception:
        pass
    _exec_sql(
        client,
        settings,
        f'DROP ROLE IF EXISTS "{username}";',
        container_name=container_name,
    )
    logger.info("Dropped PG role '%s'", username)


def reassign_db_ownership(
    client: DockerClient,
    settings: Settings,
    db_name: str,
    new_user: str,
    *,
    container_name: str | None = None,
) -> None:
    """Reassign every object in *db_name* not owned by *new_user* to it.

    A restored/cloned database's objects are owned by whatever role created
    them — a team's template owner for a clone, the superuser for a database
    an older version restored, or a source env's role in an old template. (A
    production's data is restored by the production's own role nowadays, which
    leaves this nothing to do there.) DDL during module
    upgrades requires ownership, so transfer it per-object instead of granting
    superuser-role membership (which would be a cross-tenant RCE, #40). Linked
    (SERIAL/identity) sequences are skipped: they follow their table's owner
    automatically. System roles (pg_*) are left untouched.

    This runs as the superuser inside a database holding tenant-defined
    objects, so the block pins ``search_path`` first: with ``public`` on the
    path, an operator such as ``public.!~~(name, name)`` from a template dump
    is a better match for ``rolname NOT LIKE '...'`` than the built-in one and
    would run with superuser rights. Every statement here is DDL, so the
    database's event triggers are disabled first (see disable_event_triggers):
    they fire for the superuser like for anyone else.
    """
    disable_event_triggers(client, settings, db_name, container_name=container_name)
    _exec_sql(
        client,
        settings,
        f'ALTER SCHEMA public OWNER TO "{new_user}";',
        db=db_name,
        container_name=container_name,
    )
    _exec_sql(
        client,
        settings,
        rf"""
        DO $$
        DECLARE r RECORD;
        BEGIN
          SET LOCAL search_path = pg_catalog;
          FOR r IN SELECT n.nspname FROM pg_namespace n JOIN pg_roles o ON n.nspowner = o.oid
                   WHERE o.rolname <> '{new_user}' AND o.rolname NOT LIKE 'pg\_%'
                     AND n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
          LOOP EXECUTE format('ALTER SCHEMA %I OWNER TO %I', r.nspname, '{new_user}'); END LOOP;

          FOR r IN SELECT c.relkind AS kind, n.nspname AS sch, c.relname AS rel
                   FROM pg_class c
                   JOIN pg_namespace n ON c.relnamespace = n.oid
                   JOIN pg_roles o ON c.relowner = o.oid
                   WHERE o.rolname <> '{new_user}' AND o.rolname NOT LIKE 'pg\_%'
                     AND n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
                     AND c.relkind IN ('r', 'p', 'S', 'v', 'm', 'f')
                     AND NOT (c.relkind = 'S' AND EXISTS (
                         SELECT 1 FROM pg_depend d
                         WHERE d.classid = 'pg_class'::regclass AND d.objid = c.oid
                           AND d.refclassid = 'pg_class'::regclass AND d.deptype IN ('a', 'i')))
          LOOP EXECUTE format('ALTER %s %I.%I OWNER TO %I',
               CASE r.kind WHEN 'S' THEN 'SEQUENCE' WHEN 'v' THEN 'VIEW'
                           WHEN 'm' THEN 'MATERIALIZED VIEW' WHEN 'f' THEN 'FOREIGN TABLE'
                           ELSE 'TABLE' END, r.sch, r.rel, '{new_user}'); END LOOP;

          FOR r IN SELECT p.oid::regprocedure AS sig
                   FROM pg_proc p
                   JOIN pg_namespace n ON p.pronamespace = n.oid
                   JOIN pg_roles o ON p.proowner = o.oid
                   WHERE o.rolname <> '{new_user}' AND o.rolname NOT LIKE 'pg\_%'
                     AND n.nspname NOT LIKE 'pg\_%' AND n.nspname <> 'information_schema'
                     AND NOT EXISTS (
                         SELECT 1 FROM pg_depend d JOIN pg_extension e ON e.oid = d.refobjid
                         WHERE d.classid = 'pg_proc'::regclass AND d.objid = p.oid
                           AND d.refclassid = 'pg_extension'::regclass AND d.deptype = 'e'
                           AND e.extname = 'vector')
          LOOP EXECUTE format('ALTER ROUTINE %s OWNER TO %I', r.sig, '{new_user}'); END LOOP;
        END $$;
        """,
        db=db_name,
        container_name=container_name,
    )


def drop_signaling_sequences(
    client: DockerClient,
    settings: Settings,
    db_name: str,
    *,
    container_name: str | None = None,
) -> None:
    """Drop Odoo signaling sequences carried over from a source database.

    Odoo re-creates them on first startup (CREATE SEQUENCE without IF NOT
    EXISTS), so leftovers cause DuplicateTable errors.

    Like reassign_db_ownership, this is the superuser inside tenant content:
    ``search_path`` is pinned, the sequences are named with their schema, and
    event triggers are disabled before the DROP that would fire them.
    """
    disable_event_triggers(client, settings, db_name, container_name=container_name)
    _exec_sql(
        client,
        settings,
        "DO $$ DECLARE r RECORD; BEGIN "
        "SET LOCAL search_path = pg_catalog; "
        "FOR r IN SELECT n.nspname, c.relname FROM pg_class c "
        "JOIN pg_namespace n ON n.oid = c.relnamespace "
        "WHERE c.relkind = 'S' AND n.nspname = 'public' "
        "AND (c.relname LIKE 'base_registry_signaling%' "
        "OR c.relname LIKE 'base_cache_signaling%') "
        "LOOP EXECUTE format('DROP SEQUENCE IF EXISTS %I.%I', r.nspname, r.relname); "
        "END LOOP; END $$;",
        db=db_name,
        container_name=container_name,
    )


def restrict_database_access(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> None:
    """Take away what PostgreSQL gives every role on a new *database*.

    A new database lets PUBLIC connect and create temporary tables, and a
    copy of a template starts with those defaults again whatever the template
    had. Every role of a cluster reaches it over the team networks, so
    another tenant could read this database's catalog (table and column
    names, function bodies), call what it leaves executable by PUBLIC, fill
    its tablespace with temporary tables, or hold a session on a template
    and block every clone of it. The owner's own rights are not PUBLIC's and
    stay; they follow the database when its owner changes.

    Call it right after CREATE DATABASE, while the superuser still owns the
    database or its future owner has not connected yet.
    """
    _exec_sql(
        client,
        settings,
        f'REVOKE ALL ON DATABASE "{_quote_ident(database)}" FROM PUBLIC;',
        container_name=container_name,
    )


def _quote_ident(name: str) -> str:
    """*name* for use between double quotes in SQL."""
    return name.replace('"', '""')


def provision_scoped_role(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    creds: dict[str, str] | None = None,
    container_name: str | None = None,
) -> dict[str, str]:
    """Give the existing database of *env_name* a role of its own; return it.

    For an environment created before per-environment roles existed, and for
    a production whose credentials file is gone: both would otherwise have to
    connect as the cluster superuser, whose password must not enter a
    container a tenant has a shell in. The result is what create_environment
    leaves a new environment in — the role owns the database and everything
    in it, nobody else may connect, the credentials are on record — reached
    without rebuilding the database.

    Call it with the database's Odoo container stopped: the ownership
    transfer locks every relation it moves, and until now the content was the
    superuser's, which nothing takes away from a session already open. The
    superuser runs utility statements and the pinned catalog blocks only
    (see reassign_db_ownership); nothing here resolves a name of the tenant's.

    The credentials file is written last, so a failure leaves no record of a
    role that may not own its database, and a retry starts over: every
    statement is idempotent. ``creds`` reuses a role name and password (the
    ones a production's container already runs with) instead of generating
    new ones; ``container_name`` selects the cluster.
    """
    from oduflow.env_credentials import new_credentials, save_credentials

    database = get_db_name(env_name, team.team_id)
    if not _db_exists(client, settings, database, container_name=container_name):
        raise PrerequisiteNotMetError(
            f"Database '{database}' does not exist, so there is nothing to "
            "give a PostgreSQL role of its own."
        )
    creds = dict(creds) if creds else new_credentials(env_name, team.team_id)
    role = creds["pg_user"]
    if role == settings.db_user:
        raise PrerequisiteNotMetError(
            f"Refusing to record the cluster superuser as the role of '{database}'."
        )
    restrict_database_access(client, settings, database, container_name=container_name)
    _create_pg_role(
        client,
        settings,
        role,
        creds["pg_password"],
        database,
        container_name=container_name,
    )
    reassign_db_ownership(
        client, settings, database, role, container_name=container_name
    )
    save_credentials(env_name, team.workspaces_dir, creds)
    logger.info(
        "Provisioned PG role '%s' for existing database '%s'",
        role,
        database,
        extra={"env_name": env_name},
    )
    return creds


def superuser_credential_holders(client: DockerClient, settings: Settings) -> list[str]:
    """Environment and production containers created with the superuser's login.

    An environment created before per-environment roles existed connects as
    the cluster superuser, and so does a production recreated by an older
    version after its credentials file was lost. A container's environment
    is fixed when it is created, so each keeps the password until it is
    recreated — which is when provision_scoped_role gives it a role of its
    own. The PostgreSQL containers themselves are not listed: they are not a
    tenant's.
    """
    holders: list[str] = []
    for container in client.containers.list(
        all=True, filters={"label": f"{settings.managed_label}=true"}
    ):
        labels = container.labels or {}
        if labels.get(settings.system_label) == "true" or not (
            labels.get(settings.branch_label) or labels.get("oduflow.prod") == "true"
        ):
            continue
        env = container_env(container)
        if (
            env.get("USER") == settings.db_user
            and env.get("PASSWORD") == settings.db_password
        ):
            holders.append(str(container.name))
    return sorted(holders)


def _warn_superuser_credential_holders(
    client: DockerClient, settings: Settings
) -> None:
    """Name the containers a tenant can read the superuser's password in.

    Reported, not repaired, on start: the repair recreates a container and
    rewrites the ownership of its database, which interrupts whoever works in
    it and can fail for reasons an operator has to see (an image that is no
    longer pullable, a failing dependency install). It happens with the next
    update_environment / reconfigure_production of each one instead.
    """
    try:
        holders = superuser_credential_holders(client, settings)
    except Exception:
        logger.warning(
            "Could not check containers for the PostgreSQL superuser's credentials",
            exc_info=True,
        )
        return
    if holders:
        logger.warning(
            "%d container(s) run with the PostgreSQL superuser's credentials, "
            "which anyone with a shell in them can read: %s. Recreate each "
            "(update_environment, or reconfigure_production for a production) "
            "to give it a role of its own, then change the superuser's "
            "password (ALTER ROLE in each cluster, then [database].password).",
            len(holders),
            ", ".join(holders),
        )


# Managed databases PUBLIC still has a privilege on. grantee 0 is PUBLIC; a
# database nobody ran GRANT or REVOKE on has no ACL and its defaults apply.
_PUBLIC_DATABASE_ACCESS_SQL = (
    "SELECT d.datname FROM pg_catalog.pg_database d WHERE EXISTS ("
    "SELECT 1 FROM pg_catalog.aclexplode(COALESCE(d.datacl, "
    "pg_catalog.acldefault('d', d.datdba))) a "
    "WHERE a.grantee OPERATOR(pg_catalog.=) 0::pg_catalog.oid);"
)
# Everything Oduflow creates in a cluster: environments and productions
# (oduflow_<team>_), templates, service databases, staged and build copies.
_MANAGED_DATABASE_PREFIX = "oduflow_"


def restrict_managed_databases(
    client: DockerClient,
    settings: Settings,
    *,
    container_name: str | None = None,
) -> list[str]:
    """Close managed databases that PUBLIC may still connect to; return them.

    Databases created before :func:`restrict_database_access` existed keep
    PostgreSQL's defaults, and a cluster restored to a point in time gets its
    old privileges back, so this runs on every start rather than once. It
    finds nothing to do afterwards: one catalog query per cluster.

    The owner keeps its access. A database whose role on record is *not* its
    owner — a production an older version restored stays owned by the
    superuser — reached it through PUBLIC, so that role is granted the same
    two privileges first, in the same transaction as the revoke. Databases
    outside the ``oduflow_`` namespace are an operator's own and are left
    alone. Failures are logged per database and do not stop the others.
    """
    from oduflow.env_credentials import recorded_roles

    rows = _exec_sql(
        client, settings, _PUBLIC_DATABASE_ACCESS_SQL, container_name=container_name
    )
    databases = [
        name for name in rows.splitlines() if name.startswith(_MANAGED_DATABASE_PREFIX)
    ]
    if not databases:
        return []
    on_record = {
        get_db_name(entry, team.team_id): role
        for team in settings.teams.values()
        for entry, role in recorded_roles(team.workspaces_dir).items()
    }
    existing = set(
        _exec_sql(
            client,
            settings,
            "SELECT rolname FROM pg_catalog.pg_roles;",
            container_name=container_name,
        ).splitlines()
    )
    cluster = container_name or settings.shared_db_container
    restricted: list[str] = []
    for database in sorted(databases):
        role = on_record.get(database)
        keep = (
            f'GRANT CONNECT, TEMPORARY ON DATABASE "{_quote_ident(database)}" '
            f'TO "{_quote_ident(role)}"; '
            if role and role != settings.db_user and role in existing
            else ""
        )
        try:
            _exec_sql(
                client,
                settings,
                f'{keep}REVOKE ALL ON DATABASE "{_quote_ident(database)}" FROM PUBLIC;',
                container_name=container_name,
            )
        except ExternalCommandError as exc:
            logger.warning(
                "Could not revoke PUBLIC access to database %s in %s: %s",
                database,
                cluster,
                exc,
            )
            continue
        restricted.append(database)
    if restricted:
        logger.info(
            "Revoked PUBLIC access to %d database(s) in %s: %s",
            len(restricted),
            cluster,
            ", ".join(restricted),
        )
    return restricted


# What a dump could create only because an older version loaded it as the
# superuser, and what is still the superuser's in a database that has a role
# of its own. Template dumps are loaded by a role that can create none of it
# nowadays (see reload_template), but a database loaded before that keeps it,
# and CREATE DATABASE ... TEMPLATE copies most of it into every clone.
#
# One row of JSON per database, catalog tables only. The session's
# search_path is pinned to pg_catalog before this runs, which is what the
# unqualified names rely on. 16384 is the first OID a user's object can have.
# Members of an extension are the image's code, not a dump's, and are left
# out; the extension itself is listed when the image does not mark it trusted.
_NOT_EXTENSION_MEMBER = (
    "NOT EXISTS (SELECT 1 FROM pg_depend d WHERE d.classid = '{catalog}'::regclass "
    "AND d.objid = {oid} AND d.deptype = 'e')"
)


def _json_list(query: str) -> str:
    """Subquery aggregating up to 20 values ``v`` of *query* into a JSON array."""
    return (
        "(SELECT COALESCE(json_agg(x.v), '[]'::json) "
        f"FROM ({query} ORDER BY 1 LIMIT 20) x)"
    )


_SUPERUSER_ONLY_OBJECTS_SQL = (
    "SELECT json_build_object("
    "'database', current_database()::text, "
    # Fired by DDL or a login, as whoever issues it.
    "'event_triggers', (SELECT COALESCE(json_agg(json_build_object("
    "'name', t.evtname::text, 'event', t.evtevent::text, "
    "'enabled', t.evtenabled <> 'D', "
    "'function', t.evtfoid::regprocedure::text, "
    "'function_owner', pg_get_userbyid(p.proowner)::text)), '[]'::json) "
    "FROM pg_event_trigger t JOIN pg_proc p ON p.oid = t.evtfoid), "
    # C, internal and untrusted procedural languages: no role's limits apply
    # to what they do, whoever calls them.
    "'untrusted_functions', "
    + _json_list(
        "SELECT p.oid::regprocedure::text || ' in ' || l.lanname::text AS v "
        "FROM pg_proc p JOIN pg_language l ON l.oid = p.prolang "
        "WHERE p.oid >= 16384 AND NOT l.lanpltrusted AND "
        + _NOT_EXTENSION_MEMBER.format(catalog="pg_proc", oid="p.oid")
    )
    # Run with the superuser's rights for whoever may call them.
    + ", 'definer_functions', "
    + _json_list(
        "SELECT p.oid::regprocedure::text AS v "
        "FROM pg_proc p JOIN pg_roles r ON r.oid = p.proowner "
        "WHERE p.oid >= 16384 AND p.prosecdef AND r.rolsuper AND "
        + _NOT_EXTENSION_MEMBER.format(catalog="pg_proc", oid="p.oid")
    )
    # Read their tables with the superuser's rights.
    + ", 'superuser_views', "
    + _json_list(
        "SELECT c.oid::regclass::text AS v "
        "FROM pg_class c JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE c.oid >= 16384 AND c.relkind IN ('v', 'm') AND r.rolsuper AND "
        + _NOT_EXTENSION_MEMBER.format(catalog="pg_class", oid="c.oid")
    )
    + ", 'untrusted_extensions', "
    + _json_list(
        "SELECT e.extname::text AS v FROM pg_extension e "
        "WHERE e.extname <> 'plpgsql' AND NOT (e.extname = 'vector' "
        "AND COALESCE(e.extnamespace = to_regnamespace('public'), false)) AND NOT EXISTS ("
        "SELECT 1 FROM pg_available_extension_versions a "
        "WHERE a.name = e.extname AND a.version = e.extversion AND a.trusted)"
    )
    # A cast between two built-in types takes the owner of one of them.
    + ", 'casts', "
    + _json_list(
        "SELECT format_type(c.castsource, NULL) || ' to ' || "
        "format_type(c.casttarget, NULL) AS v FROM pg_cast c "
        "WHERE c.oid >= 16384 AND c.castsource < 16384 AND c.casttarget < 16384"
    )
    + ", 'superuser_operators', "
    + _json_list(
        "SELECT o.oid::regoperator::text AS v "
        "FROM pg_operator o JOIN pg_roles r ON r.oid = o.oprowner "
        "WHERE o.oid >= 16384 AND r.rolsuper AND "
        + _NOT_EXTENSION_MEMBER.format(catalog="pg_operator", oid="o.oid")
        + " UNION ALL SELECT 'operator class ' || c.opcname::text "
        "FROM pg_opclass c JOIN pg_roles r ON r.oid = c.opcowner "
        "WHERE c.oid >= 16384 AND r.rolsuper AND "
        + _NOT_EXTENSION_MEMBER.format(catalog="pg_opclass", oid="c.oid")
    )
    # Libraries loaded into every session of this database, ours included.
    + ", 'preload_settings', "
    + _json_list(
        "SELECT DISTINCT split_part(cfg, '=', 1) AS v "
        "FROM pg_db_role_setting s JOIN pg_database d ON d.oid = s.setdatabase "
        "CROSS JOIN LATERAL unnest(s.setconfig) AS cfg "
        "WHERE d.datname = current_database() AND split_part(cfg, '=', 1) "
        "IN ('session_preload_libraries', 'local_preload_libraries')"
    )
    + ", 'publications', "
    + _json_list(
        "SELECT p.pubname::text AS v "
        "FROM pg_publication p JOIN pg_roles r ON r.oid = p.pubowner "
        "WHERE p.puballtables OR r.rolsuper"
    )
    + ", 'subscriptions', "
    + _json_list(
        "SELECT s.subname::text AS v "
        "FROM pg_subscription s JOIN pg_database d ON d.oid = s.subdbid "
        "WHERE d.datname = current_database()"
    )
    # A server and a mapping decide where, and as whom, a foreign table
    # connects for whoever may read it.
    + ", 'foreign_servers', "
    + _json_list("SELECT s.srvname::text AS v FROM pg_foreign_server s")
    + ", 'user_mappings', (SELECT count(*) FROM pg_user_mapping)"
    # A rule's actions are checked against the rights of its table's owner.
    + ", 'rules', "
    + _json_list(
        "SELECT w.ev_class::regclass::text || ': ' || w.rulename::text AS v "
        "FROM pg_rewrite w JOIN pg_class c ON c.oid = w.ev_class "
        "JOIN pg_roles r ON r.oid = c.relowner "
        "WHERE w.rulename <> '_RETURN' AND c.oid >= 16384 AND r.rolsuper"
    )
    + ")::text;"
)
# Managed databases that accept connections, whether each is a template, and
# whether its owner is a superuser (a template an older version loaded).
_SCAN_DATABASES_SQL = (
    "SELECT d.datname, d.datistemplate, r.rolsuper FROM pg_catalog.pg_database d "
    "JOIN pg_catalog.pg_roles r ON r.oid OPERATOR(pg_catalog.=) d.datdba "
    "WHERE d.datallowconn;"
)
# Names Oduflow gives its databases; anything else is not passed to a shell.
_SCANNED_DATABASE_RE = re.compile(rf"^{_MANAGED_DATABASE_PREFIX}[A-Za-z0-9_.-]+$")
_SCAN_FAILED_MARKER = "oduflow-scan-failed"
# For the whole cluster, and for one database: a session waits while its
# database is being copied (CREATE DATABASE ... TEMPLATE locks the source
# against new connections), and one large clone must not hold up the rest.
_SCAN_TIMEOUT_SECONDS = 120
_SCAN_DATABASE_TIMEOUT_SECONDS = 10
# One psql per database, all of them in a single exec: a start should not
# cost a round trip through Docker for every environment. The query and the
# names reach the shell as environment and arguments, never as its text.
# A session of a few milliseconds does not get in a clone's way either:
# CREATE DATABASE waits five seconds for its template to be left alone.
_SCAN_SCRIPT = (
    'for db in "$@"; do '
    f"timeout {_SCAN_DATABASE_TIMEOUT_SECONDS} "
    'psql -X -q -tA -v ON_ERROR_STOP=1 -U "$ODUFLOW_SCAN_ROLE" -d "$db" '
    '-c "$ODUFLOW_SCAN_PIN" -c "$ODUFLOW_SCAN_SQL" 2>&1 '
    f'|| echo "{_SCAN_FAILED_MARKER} $db"; done'
)

# kind -> how a report names it. Those in _RISK_KINDS can hand a tenant, or
# code a tenant controls, rights it should not have, and are warned about;
# the rest only cannot be recreated by a rebuild and are mentioned.
_OBJECT_KINDS = {
    "event_triggers": "event triggers",
    "untrusted_functions": "functions in an untrusted language",
    "definer_functions": "SECURITY DEFINER functions owned by a superuser",
    "superuser_views": "views owned by a superuser",
    "casts": "casts between built-in types",
    "preload_settings": "libraries preloaded by ALTER DATABASE ... SET",
    "subscriptions": "subscriptions",
    "foreign_servers": "foreign servers",
    "user_mappings": "user mappings",
    "untrusted_extensions": "extensions the image does not mark trusted",
    "superuser_operators": "operators owned by a superuser",
    "publications": "publications of a superuser",
    "rules": "rules on tables owned by a superuser",
}
_RISK_KINDS = frozenset(
    {
        "event_triggers",
        "untrusted_functions",
        "definer_functions",
        "superuser_views",
        "casts",
        "preload_settings",
        "subscriptions",
        "foreign_servers",
        "user_mappings",
    }
)
# In a template the superuser still owns, everything is the superuser's;
# these say nothing more than that.
_OWNERSHIP_KINDS = frozenset(
    {"definer_functions", "superuser_views", "superuser_operators", "rules"}
)


def _plain(value: object, limit: int = 120) -> str:
    """*value* for a log line: it is a name out of a tenant's catalog."""
    text = "".join(ch if ch.isprintable() else "?" for ch in str(value))
    return text if len(text) <= limit else text[: limit - 1] + "…"


def superuser_only_objects(
    client: DockerClient,
    settings: Settings,
    *,
    container_name: str | None = None,
) -> dict[str, dict[str, Any]]:
    """What only a superuser could have left in each managed database.

    Per database of the ``oduflow_`` namespace that accepts connections:
    ``template`` and ``superuser_owned`` (a template an older version loaded
    is both), ``checked``, and ``objects`` — the kinds of _OBJECT_KINDS found
    there, each a list of names (a count for user mappings; name, event,
    function and state for event triggers).

    Read-only. The superuser reads catalog tables in every database, with
    its search_path pinned and, on PostgreSQL 17+, event triggers off for the
    session, so that looking runs nothing of what it is looking for.
    """
    cluster = container_name or settings.shared_db_container
    rows = _exec_sql(
        client, settings, _SCAN_DATABASES_SQL, container_name=container_name
    )
    databases: dict[str, dict[str, Any]] = {}
    for line in rows.splitlines():
        parts = line.rsplit("|", 2)
        if len(parts) == 3 and _SCANNED_DATABASE_RE.match(parts[0]):
            databases[parts[0]] = {
                "template": parts[1] == "t",
                "superuser_owned": parts[2] == "t",
                "checked": False,
                "objects": {},
            }
    if not databases:
        return {}
    container = client.containers.get(cluster)
    exit_code, output = container.exec_run(
        [
            "timeout",
            str(_SCAN_TIMEOUT_SECONDS),
            "sh",
            "-c",
            _SCAN_SCRIPT,
            "sh",
            *sorted(databases),
        ],
        environment={
            **superuser_session_environment(settings, container),
            "ODUFLOW_SCAN_ROLE": settings.db_user,
            "ODUFLOW_SCAN_PIN": SUPERUSER_SEARCH_PATH_SQL,
            "ODUFLOW_SCAN_SQL": _SUPERUSER_ONLY_OBJECTS_SQL,
        },
    )
    text = _container_output(output)
    for line in text.splitlines():
        found = _json_answer(line, dict)
        entry = databases.get(str(found.get("database"))) if found else None
        if entry is None:
            continue
        entry["checked"] = True
        entry["objects"] = {
            kind: found[kind] for kind in _OBJECT_KINDS if found.get(kind)
        }
    if exit_code != 0 and not any(entry["checked"] for entry in databases.values()):
        raise ExternalCommandError("psql", exit_code, text[-2000:])
    return databases


def _describe_objects(objects: dict[str, Any]) -> str:
    """The findings of one database, for a log line."""
    parts = []
    for kind, label in _OBJECT_KINDS.items():
        found = objects.get(kind)
        if not found:
            continue
        if kind == "event_triggers":
            names = [
                f"{_plain(t.get('name'))} (on {_plain(t.get('event'))}, runs "
                f"{_plain(t.get('function'))} of {_plain(t.get('function_owner'))}, "
                f"{'enabled' if t.get('enabled') else 'disabled'})"
                for t in found
                if isinstance(t, dict)
            ]
        elif isinstance(found, list):
            names = [_plain(name) for name in found]
        else:
            names = [_plain(found)]
        shown = ", ".join(names[:5])
        if len(names) > 5:
            shown += f" and {len(names) - 5} more"
        parts.append(f"{label}: {shown}")
    return "; ".join(parts)


def _is_risk(kind: str, found: Any) -> bool:
    """Whether a finding is warned about rather than mentioned."""
    if kind == "event_triggers":
        # A disabled one fires for nobody, and only a superuser enables it.
        return any(isinstance(t, dict) and t.get("enabled") for t in found)
    return kind in _RISK_KINDS


def _report_superuser_only_objects(
    client: DockerClient, settings: Settings, container_name: str
) -> None:
    """Name the managed databases of one cluster that hold such objects.

    Reported on start, never repaired: what to do with a function in an
    untrusted language or a view of the superuser's is the operator's call,
    and nothing here is needed for Oduflow's own safety — its superuser
    sessions do not fire event triggers (see disable_event_triggers) and
    resolve no name of a tenant's. Never fails the start.
    """
    try:
        _log_superuser_only_objects(
            superuser_only_objects(client, settings, container_name=container_name),
            container_name,
        )
    except Exception:
        logger.warning(
            "Could not check the databases of %s for objects only a "
            "PostgreSQL superuser can create",
            container_name,
            exc_info=True,
        )


def _log_superuser_only_objects(
    databases: dict[str, dict[str, Any]], container_name: str
) -> None:
    """One warning per database with a finding that matters, the rest in brief."""
    legacy_templates: list[str] = []
    mentioned: list[str] = []
    for name in sorted(databases):
        entry = databases[name]
        legacy = entry["template"] and entry["superuser_owned"]
        objects = {
            kind: found
            for kind, found in entry["objects"].items()
            if not (legacy and kind in _OWNERSHIP_KINDS)
        }
        if any(_is_risk(kind, found) for kind, found in objects.items()):
            logger.warning(
                "Database %s in %s holds what only a PostgreSQL superuser can "
                "create or still owns: %s.%s See 'What an older load may have "
                "left behind' in the templates guide.",
                name,
                container_name,
                _describe_objects(objects),
                " It is a template an older version loaded as the superuser, "
                "and every environment created from it gets a copy: rebuild "
                "the template."
                if legacy
                else "",
            )
            continue
        if objects:
            mentioned.append(f"{name} ({_describe_objects(objects)})")
        if legacy:
            legacy_templates.append(name)
    if mentioned:
        logger.info(
            "%d database(s) in %s hold what a rebuild cannot recreate, because "
            "only a PostgreSQL superuser can create it: %s",
            len(mentioned),
            container_name,
            "; ".join(mentioned[:10])
            + (f" and {len(mentioned) - 10} more" if len(mentioned) > 10 else ""),
        )
    if legacy_templates:
        logger.info(
            "%d template database(s) in %s were loaded by an older version and "
            "still belong to the PostgreSQL superuser: %s. They work as before; "
            "rebuild each when convenient (import it again with --overwrite or "
            "--refresh, or publish an environment over it).",
            len(legacy_templates),
            container_name,
            ", ".join(legacy_templates),
        )
    unchecked = sorted(
        name for name, entry in databases.items() if not entry["checked"]
    )
    if unchecked:
        logger.info(
            "%d database(s) in %s could not be checked for objects only a "
            "PostgreSQL superuser can create: %s",
            len(unchecked),
            container_name,
            ", ".join(unchecked[:10]),
        )


def _db_exists(
    client: DockerClient,
    settings: Settings,
    db_name: str,
    *,
    container_name: str | None = None,
    require_template: bool = False,
) -> bool:
    clause = " AND datistemplate" if require_template else ""
    result = _exec_sql(
        client,
        settings,
        f"SELECT 1 FROM pg_database WHERE datname='{db_name}'{clause};",
        container_name=container_name,
    )
    return result == "1"


def _is_text_dump(path: str) -> bool:
    """Check if dump is text format (SQL) or binary (pgdump). Handles gzip files."""
    try:
        # Handle gzip files by reading header directly
        if path.endswith(".gz"):
            with gzip.open(path, "rb") as f:
                header = f.read(5)
        else:
            with open(path, "rb") as f:
                header = f.read(5)
        return header != b"PGDMP"
    except OSError:
        return False


# The odoo.conf inside a container: Odoo reads it as a non-root user, so it
# cannot inherit the owner-only mode an owner-only host copy carries.
_CONTAINER_CONF_MODE = 0o644


def _copy_file_to_container(
    container: docker.models.containers.Container,
    src_path: str,
    dest_dir: str,
    *,
    archive_name: str | None = None,
    mode: int | None = None,
) -> None:
    """Stream one host file into a container directory as a tar archive.

    The archive carries the host file's mode unless ``mode`` overrides it —
    needed when the host copy is deliberately stricter than what the process
    inside the container (a non-root user) must still be able to read.

    Docker's archive API requires tar input, but materialising that tar in
    ``tempfile.gettempdir()`` duplicates the whole source file. On hosts where
    ``/tmp`` is a small tmpfs, importing a multi-gigabyte database therefore
    failed before Docker received a byte. A pipe keeps only the kernel buffer
    in memory while ``tarfile`` produces and Docker consumes the archive.
    """

    def _set_mode(info: tarfile.TarInfo) -> tarfile.TarInfo:
        if mode is not None:
            info.mode = mode
        return info

    read_fd, write_fd = os.pipe()
    producer_error: list[BaseException] = []

    def _write_archive() -> None:
        try:
            with os.fdopen(write_fd, "wb") as pipe:
                with tarfile.open(fileobj=pipe, mode="w|") as tar:
                    tar.add(
                        src_path,
                        arcname=archive_name or os.path.basename(src_path),
                        filter=_set_mode,
                    )
        except BaseException as exc:
            producer_error.append(exc)

    producer = threading.Thread(
        target=_write_archive,
        name="oduflow-put-archive",
        daemon=True,
    )
    read_pipe = os.fdopen(read_fd, "rb", buffering=0)
    try:
        try:
            producer.start()
        except BaseException:
            # The thread never ran, so nothing else will close the write end.
            os.close(write_fd)
            raise
        try:
            # Do not pass the pipe object itself to requests: fstat() reports
            # a pipe size of zero, which requests can turn into
            # Content-Length: 0. An iterator has no misleading length and is
            # sent chunked instead.
            archive_chunks = iter(lambda: read_pipe.read(1024 * 1024), b"")
            container.put_archive(dest_dir, archive_chunks)
        except BaseException as exc:
            # A producer failure truncates the tar, so Docker usually rejects
            # it first with an opaque "unexpected EOF". Surface the real cause.
            # Closing the read end wakes a producer blocked in write(2); the
            # BrokenPipeError it then records is our doing, not the cause, so
            # Docker's own error stays on top in that case.
            read_pipe.close()
            producer.join()
            if producer_error and not isinstance(producer_error[0], BrokenPipeError):
                raise producer_error[0] from exc
            raise
    finally:
        # Closing the read end also wakes a producer blocked in write(2)
        # when Docker rejects the request before consuming the whole archive.
        read_pipe.close()
        if producer.is_alive():
            producer.join()

    # Docker accepted the archive. A broken pipe then only means the consumer
    # stopped reading before the producer's final write — not a lost payload.
    if producer_error and not isinstance(producer_error[0], BrokenPipeError):
        raise producer_error[0]


# An archive the cluster's own pg_restore cannot read — one written by a newer
# pg_dump — is first rewritten as plain SQL by a newer client. That client
# parses a file its tenant supplied, so a flaw in the parser is the tenant's to
# use. It is therefore held tighter than the restore client: it connects to
# nothing, so it gets no network; it is never root and has no capabilities; it
# sees the archive read-only and, to write to, one scratch directory made for
# this conversion and nothing else of the host. What it leaves there is not
# trusted either: Oduflow takes the one file it expects out of the helper's
# reach and checks it before anything reads it.
_CONVERT_INPUT = "/convert/in"
_CONVERT_OUTPUT_DIR = "/convert/out"
_CONVERT_SQL_NAME = "dump.sql"
_CONVERT_SCRATCH_DIRNAME = ".dump_convert"
_CONVERT_TIMEOUT_SECONDS = 6 * 3600
_CONVERT_POLL_SECONDS = 1.0
_CONVERT_HEARTBEAT_SECONDS = 60.0
# A scratch directory changes when its conversion starts and when the SQL is
# taken out of the helper's reach, so one untouched for this long was left by
# a crash — or belongs to a load that already holds its SQL open.
_CONVERT_STALE_SECONDS = 24 * 3600
# pg_restore writing SQL is one process; the gzip pipeline adds two.
_CONVERT_PIDS_LIMIT = 64


def sweep_dump_conversions(settings: Settings) -> None:
    """Remove, for every team, what interrupted dump conversions left behind."""
    for team in settings.teams.values():
        _sweep_conversion_scratch(os.path.join(team.data_dir, _CONVERT_SCRATCH_DIRNAME))


def _sweep_conversion_scratch(root: str) -> None:
    """Remove the scratch directories of conversions a crash interrupted.

    Each can hold the whole database as SQL, counted against the team's disk.
    A CLI command may be converting while a server starts, so only directories
    older than any conversion can run are treated as abandoned.
    """
    cutoff = time.time() - _CONVERT_STALE_SECONDS
    try:
        entries = list(os.scandir(root))
    except OSError:
        return
    for entry in entries:
        try:
            if (
                not entry.is_dir(follow_symlinks=False)
                or entry.stat(follow_symlinks=False).st_mtime > cutoff
            ):
                continue
        except OSError:
            continue
        shutil.rmtree(entry.path, ignore_errors=True)
        logger.info("Removed stale dump conversion directory %s", entry.path)


def _conversion_helper_account(dump_path: str) -> tuple[int, int, bool]:
    """The uid and gid the conversion helper runs as, and whether the archive
    has to be copied for it.

    Never root. The helper has no capabilities, so it reads the archive by
    plain permissions: as ``nobody`` when anyone may read it, else as its
    owner. Root's own private archive is the one case with no such account;
    the helper then gets a copy it may read rather than root's uid.
    """
    euid = os.geteuid()
    if euid != 0:
        # Oduflow cannot give the scratch directory to another account, so the
        # helper is this one: it reads what Oduflow reads and owns the scratch
        # directory Oduflow just made.
        return euid, os.getegid(), False
    nobody_uid, nobody_gid = (int(part) for part in _RESTORE_CLIENT_NOBODY.split(":"))
    st = os.stat(dump_path)
    if st.st_mode & stat.S_IROTH:
        return nobody_uid, nobody_gid, False
    if st.st_uid != 0:
        return st.st_uid, st.st_gid, False
    return nobody_uid, nobody_gid, True


def _await_conversion(helper: Any, out_dir: str) -> tuple[int, str]:
    """Wait for the conversion helper; return its exit code and its output.

    The helper is stopped when it runs past its deadline, and when the disk it
    writes to is nearly full: an archive of a few megabytes can expand without
    bound, and the helper must not be what fills the host.
    """
    produced = os.path.join(out_dir, _CONVERT_SQL_NAME)
    started = last_beat = time.monotonic()
    while True:
        helper.reload()
        if helper.status not in ("created", "running", "restarting"):
            break
        now = time.monotonic()
        stopped = ""
        if now - started > _CONVERT_TIMEOUT_SECONDS:
            stopped = (
                f"it did not finish within {_CONVERT_TIMEOUT_SECONDS // 3600} hours"
            )
        elif shutil.disk_usage(out_dir).free < _DISK_RECOVERY_FLOOR_BYTES:
            stopped = (
                "less than "
                f"{_DISK_RECOVERY_FLOOR_BYTES // 1024**3} GiB of disk space is left"
            )
        if stopped:
            with contextlib.suppress(Exception):
                helper.kill()
            raise ExternalCommandError(
                "pg_restore", -1, f"The dump conversion was stopped: {stopped}."
            )
        if now - last_beat >= _CONVERT_HEARTBEAT_SECONDS:
            written = 0.0
            with contextlib.suppress(OSError):
                written = os.lstat(produced).st_size / 1024**2
            logger.info(
                "Converting the dump to SQL for %.0fs, %.0f MiB written",
                now - started,
                written,
            )
            last_beat = now
        time.sleep(_CONVERT_POLL_SECONDS)
    from oduflow.docker_ops.bounded import logs

    exit_code = int(helper.wait(timeout=30).get("StatusCode", -1))
    output = logs(helper, stdout=True, stderr=True, tail=200).decode(
        "utf-8", errors="replace"
    )
    return exit_code, output


def _take_converted_sql(scratch: str, out_dir: str) -> str:
    """Move the helper's SQL out of its reach, check it, and return its path.

    The directory the helper wrote to is as untrusted as the archive: where
    the SQL should be there may be a link to a host file, a FIFO, or nothing.
    The entry is renamed into the private parent first — a rename moves a link
    as a link — and only then looked at, so what is checked is what is used.
    """
    produced = os.path.join(out_dir, _CONVERT_SQL_NAME)
    taken = os.path.join(scratch, _CONVERT_SQL_NAME)
    try:
        os.rename(produced, taken)
        st = os.lstat(taken)
    except OSError as exc:
        raise ExternalCommandError(
            "pg_restore", -1, f"The dump conversion produced no SQL file: {exc}"
        ) from exc
    if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
        raise ExternalCommandError(
            "pg_restore",
            -1,
            "The dump conversion left something other than a regular file "
            "where its SQL was expected; it was not used.",
        )
    if st.st_size == 0:
        raise ExternalCommandError(
            "pg_restore", -1, "The dump conversion produced an empty SQL file."
        )
    # The helper's account owns it; from here on it is an ordinary dump.
    if (st.st_uid, st.st_gid) != (os.geteuid(), os.getegid()):
        os.chown(taken, os.geteuid(), os.getegid(), follow_symlinks=False)
    os.chmod(taken, 0o644)
    return taken


def _convert_dump_in_helper(
    client: DockerClient,
    settings: Settings,
    dump_path: str,
    scratch: str,
    *,
    is_gzipped: bool,
) -> str:
    """Convert the archive at *dump_path* to SQL in *scratch*; return its path."""
    uid, gid, needs_copy = _conversion_helper_account(dump_path)
    out_dir = os.path.join(scratch, "out")
    os.mkdir(out_dir, 0o700)
    source = os.path.abspath(dump_path)
    if needs_copy:
        # Readable by anyone, but only through the mount: the scratch
        # directory around it is closed to every other account on the host.
        source = os.path.join(scratch, "in")
        shutil.copyfile(dump_path, source)
        os.chmod(source, 0o644)
    if (uid, gid) != (os.geteuid(), os.getegid()):
        os.chown(out_dir, uid, gid)

    target = f"{_CONVERT_OUTPUT_DIR}/{_CONVERT_SQL_NAME}"
    if is_gzipped:
        command = [
            "bash",
            "-c",
            f"set -o pipefail; gunzip -c {_CONVERT_INPUT} | "
            f"pg_restore --no-owner -f {target}",
        ]
    else:
        command = ["pg_restore", "--no-owner", "-f", target, _CONVERT_INPUT]

    image_cleanup.note_image_requested(_PG_RESTORE_HELPER_IMAGE)
    with contextlib.suppress(Exception):
        client.images.pull(_PG_RESTORE_HELPER_IMAGE)

    helper = None
    try:
        helper = client.containers.run(
            _PG_RESTORE_HELPER_IMAGE,
            command[1:],
            # Not the image's entrypoint, which prepares a server.
            entrypoint=command[0],
            name=f"{settings.prefix}pg-restore-helper-{uuid.uuid4().hex[:12]}",
            detach=True,
            user=f"{uid}:{gid}",
            network_mode="none",
            read_only=True,
            tmpfs={"/tmp": "rw,noexec,nosuid,nodev,size=16m"},
            # An arbitrary uid has no home directory to look up.
            environment={"HOME": "/tmp"},
            volumes={
                source: {"bind": _CONVERT_INPUT, "mode": "ro"},
                out_dir: {"bind": _CONVERT_OUTPUT_DIR, "mode": "rw"},
            },
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            mem_limit=default_env_limits()["mem_limit"],
            pids_limit=_CONVERT_PIDS_LIMIT,
            # The output is read back below, whatever the daemon's default.
            log_config={"type": "json-file"},
            labels={settings.managed_label: "true", settings.system_label: "true"},
        )
        exit_code, output = _await_conversion(helper, out_dir)
    except docker.errors.APIError as exc:
        raise ExternalCommandError(
            "pg_restore",
            -1,
            f"The {_PG_RESTORE_HELPER_IMAGE} conversion helper could not run: {exc}",
        ) from exc
    finally:
        # Before its output is looked at: nothing may still be writing there.
        if helper is not None:
            with contextlib.suppress(Exception):
                helper.remove(force=True, v=True)
    if exit_code != 0:
        raise ExternalCommandError("pg_restore", exit_code, output)
    return _take_converted_sql(scratch, out_dir)


@contextlib.contextmanager
def _converted_sql_dump(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    dump_path: str,
    *,
    is_gzipped: bool,
) -> Iterator[str]:
    """Yield the path of plain SQL converted from the archive at *dump_path*.

    The conversion runs in a throwaway ``postgres:17`` container (see the
    notes above) and fails with ExternalCommandError. The SQL lives in a
    scratch directory under the team's data directory — where the Docker
    daemon can mount it from and the team's disk quota counts it — and is
    removed on exit, so a caller that wants to keep it moves it away first.
    """
    root = os.path.join(team.data_dir, _CONVERT_SCRATCH_DIRNAME)
    os.makedirs(root, mode=0o700, exist_ok=True)
    _sweep_conversion_scratch(root)
    scratch = os.path.join(root, uuid.uuid4().hex)
    os.mkdir(scratch, 0o700)
    try:
        yield _convert_dump_in_helper(
            client, settings, dump_path, scratch, is_gzipped=is_gzipped
        )
    finally:
        shutil.rmtree(scratch, ignore_errors=True)


def _keep_converted_dump(sql_path: str, archive_path: str) -> None:
    """Make the converted SQL the template's dump, in place of its archive.

    The cluster cannot read the archive, so keeping it would repeat the
    conversion on every reload. Best effort: when the SQL cannot be moved the
    archive stays the template's dump, which is still correct.
    """
    dest = os.path.join(os.path.dirname(os.path.abspath(archive_path)), "dump.sql")
    try:
        try:
            os.replace(sql_path, dest)
        except OSError:
            # Both sit under the team data dir, so this is normally a rename;
            # XFS refuses it across quota projects (see _staged_db_dump).
            shutil.move(sql_path, dest)
    except OSError as exc:
        logger.warning(
            "Could not keep the converted dump as %s (%s); the archive stays",
            dest,
            exc,
        )
        return
    if os.path.abspath(archive_path) != dest:
        with contextlib.suppress(OSError):
            os.remove(archive_path)


def _is_pg_restore_archive_version_error(output: str) -> bool:
    output = output.lower()
    return "unsupported version" in output and "file header" in output


class _ChunkReader(io.RawIOBase):
    """Read-only file object over an iterator of byte chunks.

    ``container.get_archive`` hands back a generator; wrapping it here lets
    ``tarfile`` consume the archive as it arrives instead of spooling the whole
    thing to a temp file first (a full-size extra write + read per dump).
    """

    def __init__(self, chunks: Any) -> None:
        self._chunks = iter(chunks)
        self._buf = b""

    def readable(self) -> bool:
        return True

    def readinto(self, buffer: Any) -> int:
        while not self._buf:
            try:
                self._buf = next(self._chunks)
            except StopIteration:
                return 0
        size = min(len(buffer), len(self._buf))
        buffer[:size] = self._buf[:size]
        self._buf = self._buf[size:]
        return size


@contextlib.contextmanager
def _container_archive_stream(
    container: docker.models.containers.Container, container_path: str
) -> Any:
    """Open the container's tar stream for sequential reading (``r|``).

    Stream mode has no random access: members must be extracted while the
    iteration is positioned on them, and ``getmembers()`` is unavailable.
    """
    chunks, _ = container.get_archive(container_path)
    reader = io.BufferedReader(_ChunkReader(chunks))
    with tarfile.open(fileobj=reader, mode="r|") as tar:
        yield tar


def _copy_file_from_container(
    container: docker.models.containers.Container, container_path: str, dest_path: str
) -> None:
    with _container_archive_stream(container, container_path) as tar:
        for member in tar:
            if not member.isfile():
                continue
            src = tar.extractfile(member)
            if src is None:
                break
            with open(dest_path, "wb") as out:
                shutil.copyfileobj(src, out)
            return
    raise ExternalCommandError(
        "get_archive", -1, f"Could not extract {container_path} from tar"
    )


def _extract_archive_from_container(
    container: docker.models.containers.Container,
    container_path: str,
    dest_dir: str,
    prefix: str,
) -> int:
    extracted = 0
    with _container_archive_stream(container, container_path) as tar:
        for member in tar:
            if not member.name.startswith(prefix) and member.name != prefix.rstrip("/"):
                continue
            rel = member.name[len(prefix) :]
            if not rel:
                continue
            member.name = rel
            # Reject members that escape dest_dir via traversal or an
            # absolute/symlink target (defence in depth; source is our own
            # template-builder container).
            if not _is_within_directory(dest_dir, os.path.join(dest_dir, rel)):
                logger.warning("Skipping unsafe archive member: %s", rel)
                continue
            if member.issym() or member.islnk():
                link_target = os.path.join(dest_dir, os.path.dirname(rel))
                if not _is_within_directory(
                    dest_dir, os.path.join(link_target, member.linkname)
                ):
                    logger.warning("Skipping unsafe link member: %s", rel)
                    continue
            tar.extract(member, dest_dir)
            if not member.isdir():
                extracted += 1
    return extracted


_EXEC_EXIT_POLL_SECONDS = 5.0


def _wait_exec_exit_code(api: Any, exec_id: str) -> int:
    """Exit code of a finished exec, tolerating a briefly lagging daemon."""
    deadline = time.monotonic() + _EXEC_EXIT_POLL_SECONDS
    while True:
        code = api.exec_inspect(exec_id).get("ExitCode")
        if code is not None:
            return int(code)
        if time.monotonic() >= deadline:
            return -1
        time.sleep(0.05)


def _stream_exec_to_file(
    client: DockerClient,
    container: docker.models.containers.Container,
    cmd: list[str],
    dest_path: str,
    *,
    tool: str,
) -> int:
    """Run ``cmd`` in ``container``, streaming its stdout straight to ``dest_path``.

    Replaces the exec-to-/tmp + ``get_archive`` route, which wrote every dump
    three times at full size (container writable layer, host temp tar, final
    file) and left the container copy behind to grow the writable layer. Here
    the payload lands only at its destination.

    ``tty=False`` is required: with a TTY the daemon stops multiplexing the
    streams and mangles binary output. ``demux=True`` then keeps stderr out of
    the payload bytes. The exit code is checked explicitly — without it a
    truncated dump looks like success.
    """
    api = client.api
    exec_id = api.exec_create(container.id, cmd, tty=False, stdout=True, stderr=True)[
        "Id"
    ]
    stderr = bytearray()
    written = 0
    part_path = dest_path + ".part"
    try:
        with open(part_path, "wb") as out:
            for stdout_chunk, stderr_chunk in api.exec_start(
                exec_id, stream=True, demux=True
            ):
                if stdout_chunk:
                    out.write(stdout_chunk)
                    written += len(stdout_chunk)
                if stderr_chunk:
                    stderr.extend(stderr_chunk)
        exit_code = _wait_exec_exit_code(api, exec_id)
        message = stderr.decode("utf-8", errors="replace")
        if exit_code != 0:
            raise ExternalCommandError(tool, exit_code, message)
        os.replace(part_path, dest_path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(part_path)
        raise
    if message.strip():
        logger.debug("%s stderr: %s", tool, message.strip())
    return written


def _pg_restore_jobs() -> int:
    """Worker count for parallel ``pg_restore``.

    Derived from the host CPUs rather than configured: the shared PostgreSQL
    container serves every team, so the cap keeps one restore from taking the
    whole cluster.
    """
    return max(1, min(4, os.cpu_count() or 1))


_PG_TABLESPACES_MOUNT = "/tablespaces"
_PG_EXCHANGE_MOUNT = "/exchange"


def _pg_tablespaces_host_dir(settings: Settings) -> str:
    return os.path.join(settings.base_data_dir, "pg_tablespaces")


def _pg_exchange_host_dir(settings: Settings) -> str:
    return os.path.join(settings.base_data_dir, "pg_exchange")


def _pg_exchange_dirs(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    *,
    container: docker.models.containers.Container | None = None,
) -> tuple[str, str] | None:
    """Host and in-container paths of the team's dump exchange dir, if mounted.

    Returns None when the shared PostgreSQL container predates the mount (it is
    only attached at creation time, and an existing container is never recreated
    behind the operator's back). Callers fall back to streaming the dump out
    through the exec API, so nothing has to be migrated: an installation picks
    up the faster path whenever its PostgreSQL container is next recreated.
    ``container`` passes an already fetched shared PostgreSQL container.
    """
    if container is None:
        try:
            container = client.containers.get(settings.shared_db_container)
        except (docker.errors.NotFound, docker.errors.APIError):
            return None
    attrs = getattr(container, "attrs", None)
    mounts = attrs.get("Mounts") if isinstance(attrs, dict) else None
    if not isinstance(mounts, list):
        return None
    if not any(
        isinstance(m, dict) and m.get("Destination") == _PG_EXCHANGE_MOUNT
        for m in mounts
    ):
        return None
    leaf = f"team_{team.team_id}"
    return (
        os.path.join(_pg_exchange_host_dir(settings), leaf),
        f"{_PG_EXCHANGE_MOUNT}/{leaf}",
    )


# pg_dump reads a database whose content is its tenant's. It pins search_path
# and qualifies every name itself, so reading does not run tenant code — as
# long as what it reads is what it listed: until 12.20 / 13.16 / 14.13 / 15.8
# / 16.4 (CVE-2024-7348) a session that swapped a sequence for a view in
# between had the view's functions run by whoever dumped. Whatever the next
# such flaw is, it is worth nothing against a dump taken by the database's own
# role, so that is who dumps; see scoped_dump_role and template_dump_role.
# pg_dump is not psql: it reads no input of the tenant's that could reconnect
# or shell out, so it may run next to PostgreSQL, where the local socket takes
# the role's name without a password and the dump is written in place.
#
# Where the superuser still has to dump, the server is told not to expand
# what a tenant can put in a relation's place. A patched pg_dump sets this
# itself; passing it with the connection does not depend on the client.
_PG_DUMP_GUARD_MINORS = {12: 20, 13: 16, 14: 13, 15: 8, 16: 4}
PG_DUMP_GUARD_OPTIONS = "-c restrict_nonsystem_relation_kind=view,foreign-table"
# PostgreSQL's own refusals, as it words them. The operating system's
# "Permission denied" (an output file that cannot be written) is not one.
_OWNER_DUMP_MARKERS = (
    "permission denied for ",
    "must be owner of ",
    "row-level security policy",
)
_OWNER_DUMP_HINT = (
    "\n\nA database is dumped by its own PostgreSQL role, never by the cluster "
    "superuser, so that role has to be able to read everything in it. "
    "Objects that belong to another role (created while an older version ran "
    "the container as the superuser) are handed over by update_environment, "
    "or by reconfigure_production for a production. A table with FORCE ROW "
    "LEVEL SECURITY has to let its owner read every row."
)


def pg_dump_guard_supported(version_num: int) -> bool:
    """Whether a server (``server_version_num``) has the fix for CVE-2024-7348.

    That is the release that knows ``restrict_nonsystem_relation_kind``;
    PostgreSQL 17 had it from the start.
    """
    major, minor = divmod(version_num, 10000)
    if major >= 17:
        return True
    fixed = _PG_DUMP_GUARD_MINORS.get(major)
    return fixed is not None and minor >= fixed


def superuser_dump_environment(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> dict[str, str]:
    """Environment of a ``pg_dump`` that the superuser has to run.

    Only two dumps are left to it. A template database an older version
    loaded as the superuser: no tenant role can connect to one, so the second
    session CVE-2024-7348 needs cannot exist there. And a database an
    operator names for a PostgreSQL upgrade, on the operator's word that its
    content is trusted. The setting returned here closes the flaw on the
    server whatever the client's release. A server too old to know the
    setting cannot be given it (the connection would fail), so that is
    reported instead.

    A dump runs no DDL, but it logs in, and since PostgreSQL 17 a database
    can hold an event trigger ``ON login`` — which a template loaded as the
    superuser may have brought along, and which runs its function as whoever
    connects. Such a server is told to fire no event trigger in the session
    (see superuser_session_environment); older ones have no login triggers.
    """
    version = int(
        _exec_sql(
            client, settings, "SHOW server_version_num;", container_name=container_name
        )
    )
    options = []
    if pg_dump_guard_supported(version):
        options.append(PG_DUMP_GUARD_OPTIONS)
    else:
        logger.warning(
            "Dumping database %s as the PostgreSQL superuser on PostgreSQL %d.%d "
            "(%s), a release without the fix for CVE-2024-7348: an open session in "
            "that database could run SQL as the superuser during the dump. Move "
            "the cluster to a current minor release of its PostgreSQL image.",
            database,
            version // 10000,
            version % 10000,
            container_name or settings.shared_db_container,
        )
    if event_trigger_switch_supported(version):
        options.append(EVENT_TRIGGERS_OFF_OPTIONS)
    return {"PGOPTIONS": " ".join(options)} if options else {}


def scoped_dump_role(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    *,
    container_name: str | None = None,
) -> str:
    """The role that dumps the database of an environment or a production.

    It is the database's own scoped role, the one its Odoo connects as:
    whatever a dump could be made to run, it runs with rights the tenant has
    anyway. *env_name* is a production's ``prod_env_name``; ``container_name``
    selects its cluster.

    A dump runs next to PostgreSQL, where a role needs no password, so only
    the name is taken from the credentials file, and a lost file does not
    stop a backup: the name is then the derived one the role was created
    with. The cluster has the last word on it. A role that does not exist
    means the database never had one (an environment older than scoped
    roles) and is refused with the remedy, as everywhere else; a superuser is
    refused whatever the file says.
    """
    from oduflow.env_credentials import (
        MissingCredentialsError,
        generate_pg_username,
        load_credentials,
        missing_credentials_message,
    )

    role = load_credentials(env_name, team.workspaces_dir, settings.db_user).get(
        "pg_user"
    )
    if not isinstance(role, str) or not role or role == settings.db_user:
        role = generate_pg_username(env_name, team.team_id)
    literal = role.replace("'", "''")
    superuser = _exec_sql(
        client,
        settings,
        f"SELECT rolsuper FROM pg_roles WHERE rolname = '{literal}';",
        container_name=container_name,
    )
    if superuser == "f":
        return role
    if superuser == "t":
        raise PrerequisiteNotMetError(
            f"Refusing to dump the database of '{env_name}' as '{role}': that "
            "role is a PostgreSQL superuser, and a database is dumped by a "
            "scoped role of its own."
        )
    raise MissingCredentialsError(missing_credentials_message(env_name))


def template_dump_role(
    client: DockerClient, settings: Settings, team: TeamSettings, tpl_db: str
) -> str:
    """The role that dumps the template database *tpl_db*: its owner.

    That is the team's template owner for everything loaded since templates
    stopped being the superuser's (see ensure_template_owner_role). A
    template an older version loaded still belongs to the superuser, and
    nobody else can read all of it; it is dumped as before until it is
    loaded again (see superuser_dump_environment for why that holds). A
    database owned by anyone else is a load that did not finish.
    """
    owner = _exec_sql(
        client,
        settings,
        "SELECT r.rolname FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba "
        f"WHERE d.datname = '{tpl_db}';",
    )
    if owner == get_template_owner_role(team.team_id):
        return owner
    if owner == settings.db_user:
        logger.info(
            "Template database %s was loaded by an older version and still "
            "belongs to the PostgreSQL superuser; it is dumped as the "
            "superuser until the template is imported or published again",
            tpl_db,
        )
        return owner
    raise PrerequisiteNotMetError(
        f"Template database '{tpl_db}' belongs to '{owner or 'nobody'}', not "
        "to the team's template owner: its load did not finish. Import or "
        "publish the template again, then retry."
    )


def explain_dump_failure(output: str, *, tail: int = 0) -> str:
    """A failed pg_dump's *output*, explained when a privilege is the cause.

    ``tail`` keeps only that many trailing characters of the output; the cause
    is looked for in all of it.
    """
    text = output[-tail:] if tail else output
    if any(marker in output for marker in _OWNER_DUMP_MARKERS):
        text += _OWNER_DUMP_HINT
    return text


@contextlib.contextmanager
def _staged_db_dump(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    db_name: str,
    dest_path: str,
    *,
    role: str,
    container_name: str | None = None,
) -> Any:
    """Dump *db_name* as *role* for *dest_path*, as cheaply as possible here.

    *role* is the database's own (see scoped_dump_role), never the superuser:
    the callers dump an environment's or a production's database.

    Yields the host path of the staged dump. With the pg_exchange mount,
    ``pg_dump`` writes it there itself: one write to its final filesystem, and
    an archive whose TOC offsets are intact, which a parallel ``pg_restore``
    uses; a dump streamed from stdout cannot carry them.

    ``container_name`` selects the PostgreSQL instance to dump from: the shared
    dev cluster by default, or ``settings.prod_db_container``. Only the shared
    container has the exchange dir mounted, so a dump from any other cluster is
    streamed out through the exec API — still straight into the exchange dir
    when there is one.

    On a clean exit the staged dump is moved to *dest_path*; on failure nothing
    is left behind, and *dest_path* is never half-written.
    """
    source_name = container_name or settings.shared_db_container
    db_container = client.containers.get(source_name)
    dump_in_place = source_name == settings.shared_db_container
    exchange = _pg_exchange_dirs(client, settings, team)
    if role == settings.db_user:
        raise PrerequisiteNotMetError(
            f"Refusing to dump database '{db_name}' as the PostgreSQL superuser."
        )
    dump_cmd = ["pg_dump", "-U", role, "-Fc"]
    container_path: str | None = None

    if exchange is None:
        host_path = f"{dest_path}.staged"
    else:
        host_dir, container_dir = exchange
        os.makedirs(host_dir, exist_ok=True)
        name = f"{db_name}-{uuid.uuid4().hex}.pgdump"
        host_path = os.path.join(host_dir, name)
        container_path = f"{container_dir}/{name}"

    try:
        try:
            if container_path is None or not dump_in_place:
                _stream_exec_to_file(
                    client,
                    db_container,
                    [*dump_cmd, db_name],
                    host_path,
                    tool="pg_dump",
                )
            else:
                exit_code, output = db_container.exec_run(
                    [*dump_cmd, "-f", container_path, db_name]
                )
                if exit_code != 0:
                    raise ExternalCommandError(
                        "pg_dump", exit_code, _container_output(output)
                    )
        except ExternalCommandError as exc:
            raise ExternalCommandError(
                exc.cmd, exc.exit_code, explain_dump_failure(exc.output)
            ) from exc

        yield host_path
        try:
            os.replace(host_path, dest_path)
        except OSError as exc:
            # Both paths sit under the base data dir, so this is normally a free
            # rename. XFS also refuses it (-EXDEV) when the exchange dir was
            # never stamped with the team's quota project — see quotas.py.
            logger.warning(
                "Could not move the staged dump into place (%s); copying instead",
                exc,
            )
            shutil.move(host_path, dest_path)
    finally:
        with contextlib.suppress(OSError):
            os.remove(host_path)


# Template dumps are tenant input: an import pulls one from a URL, bucket or
# path its caller names, and a published environment's dump carries whatever
# that tenant defined in its database. So a dump is executed by a throwaway
# role that owns nothing but the database being loaded, and it is read by a
# client in a throwaway container. Neither half may be skipped: SQL run by the
# cluster superuser can ``COPY ... FROM PROGRAM``, and a client inside the
# shared PostgreSQL container is not held to its role at all — psql's ``\!``
# is a root shell there, and the local socket trusts ``\c - <superuser>``.
_TEMPLATE_LOADER_PREFIX = "oduflow_load_"
_TEMPLATE_LOADER_RE = re.compile(rf"^{_TEMPLATE_LOADER_PREFIX}[0-9a-f]{{16}}$")
_RESTORE_CLIENT_DUMP = "/restore/dump"
# An account every PostgreSQL image has. A world-readable dump is read as it,
# so the client does not have to run as the dump's owner.
_RESTORE_CLIENT_NOBODY = "65534:65534"
# One per object in a plain-SQL dump that records owners, and expected: the
# loader may not give objects away (PG 15 / PG 16+ wording).
_OWNERSHIP_DENIED_RE = re.compile(
    r"ERROR:\s+(must be member of role|must be able to SET ROLE)\b"
)
_TEMPLATE_SQL_ERROR_RE = re.compile(
    r"^psql:(?:/restore/dump|<stdin>):(?P<line>\d+): ERROR:\s+(?P<message>.*)$"
)
_TOLERATED_TEMPLATE_SQL_ERRORS = {
    'unrecognized configuration parameter "transaction_timeout"',
    "must be owner of extension plpgsql",
}
_RESTRICTED_LOAD_MARKERS = (
    "permission denied to create extension",
    "must be owner of extension",
    "must be superuser",
)
_RESTRICTED_LOAD_HINT = (
    "\n\nTemplate dumps are loaded by a restricted PostgreSQL role, never by "
    "the cluster superuser, so a dump cannot use what only a superuser may: "
    "an extension PostgreSQL does not mark as trusted (pg_trgm, unaccent and "
    "the other trusted extensions load fine), an untrusted language, an event "
    "trigger, or a comment on an extension it did not create. See 'How a dump "
    "is loaded' in the templates guide."
)
_RESTRICTED_RESTORE_HINT = (
    "\n\nDatabase content is restored by the database's own PostgreSQL role, "
    "never by the cluster superuser, so it cannot contain what only a "
    "superuser may create: an extension PostgreSQL does not mark as trusted "
    "(pg_trgm, unaccent and the other trusted extensions restore fine), an "
    "untrusted language, an event trigger. An operator who needs such an "
    "extension marks it trusted in the PostgreSQL image "
    "(`trusted = true` in its control file)."
)


def _restricted_load_failure(output: str, hint: str, *, tail: int = 0) -> str:
    """*output* of a failed restricted load, explained when a privilege is why.

    ``tail`` keeps only that many trailing characters of the output; the cause
    is looked for in all of it.
    """
    text = output[-tail:] if tail else output
    if any(marker in output.lower() for marker in _RESTRICTED_LOAD_MARKERS):
        text += hint
    return text


# Only primary schema diagnostics with ordinary identifiers are browser-safe.
# DETAIL, COPY input, command text and quoted data can contain credentials.
_PUBLIC_SCHEMA_ERROR = re.compile(
    r'(?:type|relation|table|column|schema|role|extension) "[A-Za-z0-9_.$-]{1,128}" '
    r"(?:does not exist|already exists|is not available)"
    r'|permission denied to create extension "[A-Za-z0-9_-]{1,63}"'
)


def _template_restore_diagnostic(tool: str, output: str) -> str:
    for line in output.splitlines():
        if "ERROR:" in line:
            primary = line.partition("ERROR:")[2].strip()
            if _PUBLIC_SCHEMA_ERROR.fullmatch(primary):
                return f"PostgreSQL restore failed: {primary}."
    return f"{tool} could not restore the template database. See the server log for details."


def ensure_template_owner_role(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> str:
    """Ensure the role that owns the team's template databases; return its name.

    What a dump defines must not end up owned by the superuser: a view is
    checked against its owner's rights and a SECURITY DEFINER function runs
    with them, so either would hand superuser rights to whoever may use it.
    The owner is an ordinary role instead. It can log in, because Oduflow reads
    template databases as it through the local socket, but nothing can
    authenticate as it over the network: it has no password, and one would be
    expired from the start — a role may set its own password, and a SECURITY
    DEFINER function from a dump runs as this role.
    """
    role = get_template_owner_role(team.team_id)
    _exec_sql(
        client,
        settings,
        f'DO $$ BEGIN CREATE ROLE "{role}" WITH LOGIN NOSUPERUSER NOCREATEDB '
        "NOCREATEROLE NOINHERIT NOREPLICATION NOBYPASSRLS VALID UNTIL 'epoch'; "
        # Loads of two templates of one team may get here together.
        "EXCEPTION WHEN duplicate_object OR unique_violation THEN NULL; END $$; "
        f'ALTER ROLE "{role}" CONNECTION LIMIT 16;',
    )
    return role


def _template_loader_prefix(database: str) -> str:
    """Start of the name of every loader role that loads *database*."""
    return _TEMPLATE_LOADER_PREFIX + hashlib.sha256(database.encode()).hexdigest()[:12]


def _retire_stale_template_loaders(
    client: DockerClient, settings: Settings, database: str
) -> None:
    """Retire loaders of *database* that an interrupted load left able to log in.

    A loader takes over its database only once the superuser has prepared it
    (see _create_load_db), so a crash before then leaves no owner to find the
    loader by. Its name, derived from the database, still finds it. Loads of
    one database are serialized, so none of these is in use.
    """
    prefix = _template_loader_prefix(database)
    rows = _exec_sql(
        client,
        settings,
        f"SELECT rolname FROM pg_roles WHERE rolcanlogin AND starts_with(rolname, '{prefix}');",
    )
    for role in rows.splitlines():
        if _TEMPLATE_LOADER_RE.match(role):
            _retire_template_loader(client, settings, role)


def _create_template_loader(
    client: DockerClient, settings: Settings, database: str
) -> tuple[str, str]:
    """Create the role a load of *database* runs as; return its name and password."""
    _retire_stale_template_loaders(client, settings, database)
    role = f"{_template_loader_prefix(database)}{secrets.token_hex(2)}"
    password = secrets.token_urlsafe(24)
    _exec_sql(
        client,
        settings,
        f'CREATE ROLE "{role}" WITH LOGIN NOSUPERUSER NOCREATEDB NOCREATEROLE '
        f"NOINHERIT NOREPLICATION NOBYPASSRLS PASSWORD '{password}' CONNECTION LIMIT 16;",
    )
    return role, password


def enable_vector_in_empty_database(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> bool:
    """Provision the image's extension before the first tenant connection.

    Never run the extension install script over an imported schema. Legacy
    and custom images without pgvector still support ordinary Odoo databases.
    """
    if (
        _exec_sql(
            client,
            settings,
            "SELECT 1 FROM pg_catalog.pg_available_extensions WHERE name = 'vector';",
            container_name=container_name,
        )
        != "1"
    ):
        return False
    disable_event_triggers(client, settings, database, container_name=container_name)
    _exec_sql(
        client,
        settings,
        "CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public;",
        database,
        container_name=container_name,
    )
    return True


def database_uses_vector(
    client: DockerClient,
    settings: Settings,
    database: str,
    *,
    container_name: str | None = None,
) -> bool:
    """Read the extension's schema from the source database's catalog."""
    output = _exec_sql(
        client,
        settings,
        "SELECT coalesce(json_agg(n.nspname), '[]'::json) FROM pg_catalog.pg_extension e "
        "JOIN pg_catalog.pg_namespace n ON n.oid OPERATOR(pg_catalog.=) e.extnamespace "
        "WHERE e.extname OPERATOR(pg_catalog.=) 'vector'::pg_catalog.name;",
        db=database,
        container_name=container_name,
    )
    schemas = _json_answer(output, list)
    if schemas is None:
        raise PrerequisiteNotMetError(
            f"Could not inspect extensions in PostgreSQL database {database!r}."
        )
    for schema in schemas:
        pgvector.require_public_schema(schema)
    return bool(schemas)


def _create_load_db(
    client: DockerClient,
    settings: Settings,
    database: str,
    owner: str,
    *,
    tablespace: str | None = None,
    container_name: str | None = None,
    prepare_vector: bool = False,
) -> bool:
    """Create the empty *database* for the non-superuser *owner* to restore into.

    ``container_name`` selects the cluster, like everywhere else: the shared
    development one by default, or the production cluster.
    """
    # An existing production role may already be connected to the cluster.
    # Give it ownership only after the privileged installation is complete.
    placement = f' TABLESPACE "{tablespace}"' if tablespace else ""
    _exec_sql(
        client,
        settings,
        f'CREATE DATABASE "{database}" OWNER "{_quote_ident(settings.db_user)}"{placement} TEMPLATE template0;',
        container_name=container_name,
    )
    restrict_database_access(client, settings, database, container_name=container_name)
    has_vector = prepare_vector and enable_vector_in_empty_database(
        client, settings, database, container_name=container_name
    )
    if prepare_vector and not has_vector:
        host = container_name or settings.shared_db_container
        major = _server_version_num(settings, client.containers.get(host)) // 10000
        raise PrerequisiteNotMetError(
            f"This dump requires pgvector. The running {host} container does not provide "
            f'the "vector" extension. Use a compatible pgvector image for PostgreSQL {major}.'
        )
    _exec_sql(
        client,
        settings,
        f'ALTER DATABASE "{database}" OWNER TO "{owner}";',
        container_name=container_name,
    )
    _own_public_schema(client, settings, database, owner, container_name=container_name)
    return has_vector


def _own_public_schema(
    client: DockerClient,
    settings: Settings,
    database: str,
    owner: str,
    *,
    container_name: str | None = None,
) -> None:
    """Give the ``public`` schema of a still empty *database* to *owner*.

    A dump may grant on, comment on or re-own the public schema, which takes
    its owner. Nothing from the dump is in the database yet, so the superuser
    runs this utility statement over no tenant content. It is DDL all the
    same, and the rule has no exceptions: event triggers are disabled first,
    which here means whatever ``template1`` handed down.
    """
    disable_event_triggers(client, settings, database, container_name=container_name)
    _exec_sql(
        client,
        settings,
        f'ALTER SCHEMA public OWNER TO "{owner}";',
        database,
        container_name=container_name,
    )


def _stale_template_loader(
    client: DockerClient, settings: Settings, tpl_db: str
) -> str | None:
    """The loader still owning *tpl_db*: its load did not outlive the server."""
    owner = _exec_sql(
        client,
        settings,
        "SELECT r.rolname FROM pg_database d JOIN pg_roles r ON r.oid = d.datdba "
        f"WHERE d.datname = '{tpl_db}';",
    )
    return owner if _TEMPLATE_LOADER_RE.match(owner) else None


def _retire_template_loader(
    client: DockerClient,
    settings: Settings,
    loader: str,
    *,
    handover: tuple[str, str] | None = None,
) -> None:
    """Remove a loader role, or at least leave it unable to connect.

    ``handover`` is ``(database, owner)``: everything the loader restored into
    that database goes to its owner first.
    """
    # Its client container is gone, but a dump could have made that client copy
    # the password out, or leave a session behind.
    _exec_sql(client, settings, f'ALTER ROLE "{loader}" PASSWORD NULL;')
    _exec_sql(
        client,
        settings,
        "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
        f"WHERE usename = '{loader}' AND pid <> pg_backend_pid();",
    )
    if handover is not None and _db_exists(client, settings, handover[0]):
        # Both are utility statements: they run no code from the database, so
        # the superuser can issue them over tenant content. DROP OWNED only
        # has privileges and default privileges left to remove. What they do
        # fire is an event trigger. The loader cannot create one, but an
        # extension the operator's image marks trusted can, since its script
        # runs as the bootstrap superuser; so they are disabled first.
        disable_event_triggers(client, settings, handover[0])
        _exec_sql(
            client,
            settings,
            f'REASSIGN OWNED BY "{loader}" TO "{handover[1]}"; '
            f'DROP OWNED BY "{loader}";',
            handover[0],
        )
    try:
        # A template builder, unlike a restore loader, also ran Odoo.
        _exec_sql(
            client, settings, f'REVOKE CONNECT ON DATABASE postgres FROM "{loader}";'
        )
        _exec_sql(client, settings, f'DROP ROLE IF EXISTS "{loader}";')
    except ExternalCommandError as exc:
        # Only a dump that connected to another database and created something
        # there gets here; the role then stays, with nothing left to it.
        _exec_sql(client, settings, f'ALTER ROLE "{loader}" NOLOGIN;')
        logger.warning(
            "Template loader role %s could not be dropped and was disabled instead: %s",
            loader,
            exc,
        )


def _template_restore_command(
    *,
    text_dump: bool,
    gzipped: bool,
    database: str,
    strict: bool,
    jobs: int | None = None,
    filter_vector_comment: bool = False,
) -> list[str]:
    """The client command restoring the dump mounted in a restore client.

    The connection comes from the client's environment. ``-w`` keeps either
    tool from waiting on a password prompt nobody can answer. ``jobs`` fixes
    the parallelism of an archive restore; by default it follows the host.
    """
    if text_dump:
        # -X: no psqlrc. -q: errors and notices only — a command tag per
        # statement would otherwise fill the container log.
        tool = ["psql", "-X", "-q", "-w"]
    else:
        # --no-owner leaves every object with the role restoring it instead of
        # the one the archive recorded. An environment's dump names its own
        # role, which is dropped with the environment.
        tool = ["pg_restore", "--no-owner", "-w", "-d", database]
        if strict:
            tool += ["--no-acl", "--exit-on-error"]
        # Parallel index and constraint builds need a seekable archive.
        if not gzipped:
            if jobs is None:
                jobs = _pg_restore_jobs()
            if jobs > 1:
                tool += ["-j", str(jobs)]
        if filter_vector_comment:
            return pgvector.archive_command(tool, _RESTORE_CLIENT_DUMP, gzipped=gzipped)
    if gzipped:
        if text_dump:
            tool += ["-f", "-"]  # Keep file/line diagnostics for piped SQL.
        return [
            "bash",
            "-c",
            f"set -o pipefail; gunzip -c {_RESTORE_CLIENT_DUMP} | {shlex.join(tool)}",
        ]
    if text_dump:
        return [*tool, "-f", _RESTORE_CLIENT_DUMP]
    return [*tool, _RESTORE_CLIENT_DUMP]


def _dump_vector(
    client: DockerClient,
    image: str,
    path: str,
    *,
    text_dump: bool,
    gzipped: bool,
) -> pgvector.DumpVector:
    """Inspect a dump using the same client image that will restore it."""
    if text_dump:
        return pgvector.inspect_sql(path, gzipped=gzipped)

    def inspect(command: list[str]) -> bytes:
        try:
            return run_for_output(
                client,
                image,
                command[1:],
                entrypoint=command[0],
                network_mode="none",
                user=_restore_client_user(path),
                volumes={
                    os.path.abspath(path): {"bind": _RESTORE_CLIENT_DUMP, "mode": "ro"}
                },
                cap_drop=["ALL"],
                security_opt=["no-new-privileges"],
            )
        except docker.errors.ContainerError as exc:
            err = exc.stderr or b""
            if isinstance(err, bytes):
                err = err.decode(errors="replace")
            raise ExternalCommandError(
                "pg_restore --list", exc.exit_status, err[-2000:]
            ) from exc

    archive = shlex.quote(_RESTORE_CLIENT_DUMP)
    listing = f"pg_restore --list {archive}"
    if gzipped:
        listing = f"gzip -dc {archive} | pg_restore --list"
        toc = inspect(["sh", "-c", listing])
    else:
        toc = inspect(["pg_restore", "--list", _RESTORE_CLIENT_DUMP])
    if not pgvector.archive_declares_vector(toc):
        return pgvector.DumpVector()

    # The TOC names the extension, but omits its schema. Ask pg_restore to
    # emit only that entry. This helper has no database credentials or network.
    restore = 'pg_restore --schema-only --use-list="$toc" --file=-'
    restore = f"gzip -dc {archive} | {restore}" if gzipped else f"{restore} {archive}"
    sql = inspect(
        [
            "sh",
            "-ec",
            """toc=$(mktemp); trap 'rm -f "$toc"' EXIT; """
            f"({listing}) | sed -nE '/^[0-9]+; [0-9]+ [0-9]+ EXTENSION - vector[[:space:]]*$/p' "
            '> "$toc"; test -s "$toc"; ' + restore,
        ]
    )
    if not pgvector.sql_declares_vector(iter(sql.splitlines(keepends=True))):
        raise PrerequisiteNotMetError(
            "The dump's pgvector TOC entry has no CREATE EXTENSION statement."
        )
    return pgvector.DumpVector(
        required=True, filter_comment=pgvector.archive_vector_comment(toc)
    )


def _restore_client_user(dump_path: str) -> str:
    """The uid:gid a restore client reads *dump_path* as.

    The client runs without capabilities, so not even root in it can read a
    file it does not own: a private dump is read as its owner.
    """
    st = os.stat(dump_path)
    if st.st_mode & stat.S_IROTH:
        return _RESTORE_CLIENT_NOBODY
    return f"{st.st_uid}:{st.st_gid}"


def _container_image(container: Any, default: str) -> str:
    """The image reference *container* was created from, else *default*."""
    attrs = getattr(container, "attrs", None)
    config = attrs.get("Config") if isinstance(attrs, dict) else None
    image = config.get("Image") if isinstance(config, dict) else None
    return image if isinstance(image, str) and image else default


def _run_restore_client(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    db_container: Any,
    command: list[str],
    *,
    role: str,
    password: str,
    database: str,
    dump_path: str,
    host: str | None = None,
    purpose: str = "template-restore",
) -> tuple[int, str]:
    """Run a restore *command* as *role* from a throwaway client container.

    The client is the cluster's own image, so its tools match the server. It
    reaches PostgreSQL over the team network like the team's Odoo containers
    do, which makes every connection password-authenticated: the dump can only
    act as *role*, whose password is the only secret in the container. It sees
    the dump read-only and nothing else of the host.

    ``host`` is the cluster to restore into: *db_container*'s name on the team
    network, the shared development cluster by default. Both clusters are
    attached to every team network. ``purpose`` names the client container.
    """
    container = None
    try:
        container = client.containers.run(
            _container_image(db_container, settings.postgres_image),
            command[1:],
            entrypoint=command[0],
            name=f"{settings.prefix}{purpose}-{uuid.uuid4().hex[:12]}",
            detach=True,
            network=ensure_team_network(client, settings, team),
            user=_restore_client_user(dump_path),
            environment={
                "PGHOST": host or settings.shared_db_container,
                "PGUSER": role,
                "PGPASSWORD": password,
                "PGDATABASE": database,
                # An arbitrary uid has no home directory to look up.
                "HOME": "/tmp",
            },
            volumes={
                os.path.abspath(dump_path): {
                    "bind": _RESTORE_CLIENT_DUMP,
                    "mode": "ro",
                }
            },
            cap_drop=["ALL"],
            security_opt=["no-new-privileges"],
            labels={settings.managed_label: "true", settings.system_label: "true"},
            log_config={
                "type": "json-file",
                "config": {"max-size": "16m", "max-file": "2"},
            },
            **default_env_limits(),
        )
        exit_code = int(container.wait(timeout=6 * 3600).get("StatusCode", -1))
        # psql continues after compatibility errors. Do not silently drop
        # earlier diagnostics and declare a partial restore successful.
        logs = container.logs(stdout=True, stderr=True, stream=True)
        buffer = bytearray()
        for block in (logs,) if isinstance(logs, bytes) else logs:
            if len(buffer) + len(block) > 8 * 1024**2:
                raise PrerequisiteNotMetError("Restore diagnostics exceed 8 MiB.")
            buffer.extend(block)
        output = buffer.decode("utf-8", errors="replace")
        return exit_code, output
    finally:
        if container is not None:
            with contextlib.suppress(Exception):
                container.remove(force=True, v=True)


def restore_archive_as_role(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    dump_path: str,
    *,
    database: str,
    role: str,
    password: str,
    container_name: str | None = None,
    jobs: int = 1,
    label: str = "pg_restore",
    vector: pgvector.DumpVector | None = None,
) -> None:
    """Restore a ``pg_dump -Fc`` archive into *database* as its owner *role*.

    The restricted load of reload_template, for a database whose owner already
    exists: a production's scoped role restoring that production's own data.
    The content of a database is its tenant's — a function in a CHECK
    constraint, an index expression or a column default runs during the
    restore with the rights of whoever restores — so no superuser does it, in
    either cluster. *role* must own *database* and be an ordinary role; the
    superuser is refused rather than trusted to be one.

    The archive is read by a throwaway client container (see
    _run_restore_client), never inside the PostgreSQL container, and must lie
    where the Docker daemon can mount it from: under the data directory.
    ``--no-owner`` leaves everything with *role*, and trusted extensions
    (pg_trgm, unaccent) are created and owned by it. pg_restore exits non-zero
    after any failed statement, so content that needs a superuser fails the
    restore instead of being half applied.
    """
    if role == settings.db_user:
        raise PrerequisiteNotMetError(
            f"Refusing to restore database content into '{database}' as the "
            "PostgreSQL superuser: the database has no scoped role."
        )
    host = container_name or settings.shared_db_container
    db_container = client.containers.get(host)
    if vector is None:
        vector = _dump_vector(
            client,
            _container_image(db_container, settings.postgres_image),
            dump_path,
            text_dump=False,
            gzipped=False,
        )
        has_vector = database_uses_vector(
            client, settings, database, container_name=host
        )
        if vector.required != has_vector:
            raise PrerequisiteNotMetError(
                "The archive and destination database disagree about pgvector. "
                "Check the target image and retry from a fresh source dump."
            )

    exit_code, output = _run_restore_client(
        client,
        settings,
        team,
        db_container,
        _template_restore_command(
            text_dump=False,
            gzipped=False,
            database=database,
            strict=False,
            jobs=jobs,
            filter_vector_comment=vector.filter_comment,
        ),
        role=role,
        password=password,
        database=database,
        dump_path=dump_path,
        host=host,
        purpose="db-restore",
    )
    if exit_code != 0:
        raise ExternalCommandError(
            label,
            exit_code,
            _restricted_load_failure(output, _RESTRICTED_RESTORE_HINT, tail=2000),
        )


def _summarize_restore_output(output: str) -> str:
    """Fold the ownership statements a restricted load skips into one line."""
    kept = []
    skipped = 0
    for line in output.splitlines():
        if _OWNERSHIP_DENIED_RE.search(line):
            skipped += 1
        else:
            kept.append(line)
    if skipped:
        kept.append(
            f"{skipped} ownership statement(s) in the dump were not applied: "
            "the template keeps one owner."
        )
    return "\n".join(kept)


# Dumps staged by _staged_db_dump, including incomplete .part files from
# _stream_exec_to_file, and the restore inputs older versions hardlinked in.
# Normal exits clean these up; a process crash can leave either a complete
# dump or a partial stream behind.
_PG_EXCHANGE_STAGED_RE = re.compile(
    r"^(oduflow-restore-[0-9a-f]{32}|.+-[0-9a-f]{32}\.pgdump(?:\.part)?)$"
)
# CLI commands such as ``stack apply`` may restore while a server starts, so
# only files clearly older than any restore are treated as abandoned.
_PG_EXCHANGE_STALE_SECONDS = 24 * 3600


def sweep_pg_exchange(settings: Settings) -> int:
    """Remove staging files a crashed restore or dump left in pg_exchange.

    A leftover hardlink keeps a full-size dump alive on the host and counts
    against the team's disk quota until someone deletes it. Age is judged by
    ``st_ctime``: linking updates it, whereas ``st_mtime`` is the source
    dump's and may be arbitrarily old. Returns the number of files removed.
    """
    removed = 0
    cutoff = time.time() - _PG_EXCHANGE_STALE_SECONDS
    exchange_dir = _pg_exchange_host_dir(settings)
    try:
        team_dirs = [
            os.path.join(exchange_dir, leaf)
            for leaf in os.listdir(exchange_dir)
            if leaf.startswith("team_")
        ]
    except OSError:
        return 0
    for team_dir in team_dirs:
        try:
            entries = list(os.scandir(team_dir))
        except OSError:
            continue
        for entry in entries:
            if not _PG_EXCHANGE_STAGED_RE.match(entry.name):
                continue
            try:
                st = entry.stat(follow_symlinks=False)
                if not stat.S_ISREG(st.st_mode) or st.st_ctime > cutoff:
                    continue
                os.remove(entry.path)
            except OSError as exc:
                logger.warning("Could not remove stale %s: %s", entry.path, exc)
                continue
            removed += 1
            logger.info("Removed stale pg_exchange staging file %s", entry.path)
    return removed


def _collation_mismatches(
    client: DockerClient, settings: Settings, container_name: str, ready_timeout: int
) -> list[str]:
    """Databases whose recorded collation version is not the image's."""
    _wait_pg_ready(
        client, settings, timeout=ready_timeout, container_name=container_name
    )
    output = _exec_sql(
        client,
        settings,
        "SELECT coalesce(json_agg(datname ORDER BY datname), '[]'::json) FROM pg_database "
        "WHERE datallowconn AND datcollversion IS DISTINCT FROM "
        "pg_database_collation_actual_version(oid);",
        container_name=container_name,
    )
    mismatches = _json_answer(output, list)
    if mismatches is None:
        raise PrerequisiteNotMetError(
            f"Could not verify PostgreSQL collations in {container_name}."
        )
    return [str(name) for name in mismatches]


def _admit_pg_container(
    client: DockerClient,
    settings: Settings,
    container: Any,
    name: str,
    *,
    ready_timeout: int = _PG_READY_TIMEOUT,
) -> None:
    """Check a PostgreSQL container's collations before connecting apps to it.

    Applications reach PostgreSQL over their team networks, which a new
    container has yet to join: it starts on the shared network alone. There a
    mismatch refuses it, since its image would search existing text indexes in
    another order. A container with any other network is already in use.
    Failing over it would only take Oduflow down, so it is just reported.
    """
    container.reload()
    in_use = set(container.attrs["NetworkSettings"]["Networks"]) - {
        settings.shared_network
    }
    # An error here leaves the container alone: it may be replaying WAL.
    mismatches = _collation_mismatches(client, settings, name, ready_timeout)
    if not mismatches:
        return
    if not in_use:
        # Preserve the named volume and let a compatible image recreate the
        # container on the next attempt.
        container.remove(force=True)
        raise PrerequisiteNotMetError(
            f"PostgreSQL collation versions differ in {name}: {', '.join(mismatches)}. "
            "Choose a compatible [database].image for the existing volume, or migrate and "
            "rebuild dependent indexes before refreshing the collation versions."
        )
    logger.warning(
        "PostgreSQL collation versions differ in %s: %s. Text indexes in these "
        "databases may return wrong results, and PostgreSQL refuses to create "
        "databases from them. Back up, then in each one first rebuild the objects "
        "that depend on the collation (REINDEX DATABASE for indexes), and only "
        "then run ALTER DATABASE ... REFRESH COLLATION VERSION.",
        name,
        ", ".join(mismatches),
    )


def _ensure_pg_container(
    client: DockerClient, settings: Settings, system_labels: dict[str, str]
) -> None:
    """Start (or create) the shared PostgreSQL container.

    Mounts only dedicated base-level directories into the container — never the
    whole data dir: PostgreSQL has no business seeing team workspaces or
    credentials. Per-team subdirectories are created inside these mounts, so
    adding a team never requires recreating the container (see
    ensure_team_tablespace).

    pg_tablespaces holds the databases themselves. pg_exchange is where dumps
    are staged: writing one there costs a single write to its final filesystem
    instead of a full-size copy through the container's writable layer. It
    carries no new exposure — a dump is a subset of the cluster this container
    already serves. Nothing is restored through the mount: a dump is tenant
    input and is read by a separate client container (see reload_template).
    """
    tablespaces_dir = _pg_tablespaces_host_dir(settings)
    exchange_dir = _pg_exchange_host_dir(settings)
    for mount_parent in (tablespaces_dir, exchange_dir):
        os.makedirs(mount_parent, exist_ok=True)
        # Only shared mount parents are public/searchable. Team directories
        # retain their own ownership and restrictive data permissions. Repair
        # parents created under a restrictive umask even for existing servers.
        os.chmod(mount_parent, 0o755)
    try:
        db_container = client.containers.get(settings.shared_db_container)
        if db_container.status != "running":
            db_container.start()
        _admit_pg_container(
            client, settings, db_container, settings.shared_db_container
        )
        return
    except docker.errors.NotFound:
        pass

    db_container = client.containers.run(
        settings.postgres_image,
        name=settings.shared_db_container,
        detach=True,
        network=settings.shared_network,
        volumes={
            settings.shared_db_volume: {
                "bind": "/var/lib/postgresql/data",
                "mode": "rw",
            },
            str(_resolve_conf("postgresql.conf", settings)): {
                "bind": "/etc/postgresql/postgresql.conf",
                "mode": "ro",
            },
            tablespaces_dir: {"bind": _PG_TABLESPACES_MOUNT, "mode": "rw"},
            exchange_dir: {"bind": _PG_EXCHANGE_MOUNT, "mode": "rw"},
        },
        command=["postgres", "-c", "config_file=/etc/postgresql/postgresql.conf"],
        environment={
            "POSTGRES_USER": settings.db_user,
            "POSTGRES_PASSWORD": settings.db_password,
        },
        labels=system_labels,
        restart_policy={"Name": "unless-stopped"},
        log_config=container_log_config(settings),
    )
    _admit_pg_container(client, settings, db_container, settings.shared_db_container)
    logger.info("Created container %s", settings.shared_db_container)


def _prod_pg_conf_path(settings: Settings) -> str:
    return os.path.join(settings.etc_dir, "postgresql-prod.conf")


def _ensure_prod_pg_conf(settings: Settings) -> str:
    """Auto-generate the production postgresql.conf once (``# KEEP`` contract:
    an existing file is never rewritten; use ``retune-postgres`` explicitly)."""
    path = _prod_pg_conf_path(settings)
    if os.path.isfile(path):
        _warn_stale_prod_pg_conf(settings, path)
        return path
    from oduflow import prod_tune
    from oduflow.pg_tune import detect_resources
    from oduflow.resource_plan import build_resource_plan

    res = detect_resources()
    plan = build_resource_plan(
        res["total_ram_mb"],
        res["cpu_count"],
        production_enabled=True,
    )
    content = prod_tune.generate_prod_postgresql_conf(
        res["total_ram_mb"],
        res["cpu_count"],
        source=res["source"],
        oduflow_version=_get_oduflow_version(),
        plan=plan,
    )
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)
    # This non-secret bind mount must be readable by the PostgreSQL user,
    # including when the Oduflow service uses a restrictive umask.
    os.chmod(path, 0o644)
    logger.info(
        "Config: %s (auto-tuned production profile: %d vCPU, %d MB RAM)",
        path,
        res["cpu_count"],
        int(res["total_ram_mb"]),
    )
    return path


def _warn_stale_prod_pg_conf(settings: Settings, path: str) -> None:
    """Warn when the managed production config predates the current plan."""
    try:
        from oduflow.pg_tune import detect_resources
        from oduflow.resource_plan import (
            build_resource_plan,
            tune_marker,
            tune_status,
        )

        with open(path, encoding="utf-8", errors="replace") as f:
            content = f.read()
        res = detect_resources()
        plan = build_resource_plan(
            res["total_ram_mb"],
            res["cpu_count"],
            production_enabled=True,
        )
        status = tune_status(content, tune_marker(plan, "production"))
        if status in {"stale", "legacy"}:
            logger.warning(
                "Auto-generated production PostgreSQL config %s is %s for "
                "the current host resource plan; run `oduflow "
                "retune-postgres` to preview the update",
                path,
                status,
            )
    except Exception:
        logger.debug(
            "Could not check production PostgreSQL tuning fingerprint",
            exc_info=True,
        )


def _ensure_prod_pg_container(
    client: DockerClient,
    settings: Settings,
    system_labels: dict[str, str],
    *,
    ready_timeout: int = _PG_READY_TIMEOUT,
) -> None:
    """Start (or create) the production PostgreSQL container.

    Unlike the dev instance there is no /tablespaces mount: everything stays
    inside PGDATA so cluster-level WAL archiving and base backups (WAL-G)
    cover the whole state. The wal-g binary and config directories are
    bind-mounted read-only so backups can be enabled or reconfigured later
    without recreating the container. No ports are published — production
    Odoo containers reach it over the team networks.
    """
    from oduflow import walg
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)

    try:
        db_container = client.containers.get(settings.prod_db_container)
        if db_container.status != "running":
            db_container.start()
        conf_path = _prod_pg_conf_path(settings)
        if os.path.isfile(conf_path):
            _warn_stale_prod_pg_conf(settings, conf_path)
        _admit_pg_container(
            client,
            settings,
            db_container,
            settings.prod_db_container,
            ready_timeout=ready_timeout,
        )
        return
    except docker.errors.NotFound:
        pass

    conf_path = _ensure_prod_pg_conf(settings)
    os.makedirs(walg.bin_host_dir(settings), exist_ok=True)
    os.makedirs(walg.conf_host_dir(settings), exist_ok=True)
    db_container = client.containers.run(
        settings.postgres_image,
        name=settings.prod_db_container,
        detach=True,
        network=settings.shared_network,
        volumes={
            settings.prod_db_volume: {
                "bind": "/var/lib/postgresql/data",
                "mode": "rw",
            },
            conf_path: {
                "bind": "/etc/postgresql/postgresql.conf",
                "mode": "ro",
            },
            walg.bin_host_dir(settings): {"bind": walg.BIN_MOUNT, "mode": "ro"},
            walg.conf_host_dir(settings): {"bind": walg.CONF_MOUNT, "mode": "ro"},
        },
        command=["postgres", "-c", "config_file=/etc/postgresql/postgresql.conf"],
        environment={
            "POSTGRES_USER": settings.db_user,
            "POSTGRES_PASSWORD": settings.db_password,
        },
        labels={**system_labels, "oduflow.prod": "true"},
        restart_policy={"Name": "unless-stopped"},
        log_config=container_log_config(settings),
    )
    _admit_pg_container(
        client,
        settings,
        db_container,
        settings.prod_db_container,
        ready_timeout=ready_timeout,
    )
    logger.info("Created container %s", settings.prod_db_container)


def prod_infra_exists(client: DockerClient, settings: Settings) -> bool:
    try:
        client.containers.get(settings.prod_db_container)
        return True
    except docker.errors.NotFound:
        return False


def _prod_infra_required(client: DockerClient, settings: Settings) -> bool:
    if prod_infra_exists(client, settings):
        return True
    from oduflow import production_registry

    return any(
        production_registry.list_productions(team) for team in settings.teams.values()
    )


def ensure_prod_infra(
    client: DockerClient,
    settings: Settings,
    *,
    force: bool = False,
) -> bool:
    """Provision the production tier (idempotent, lazy).

    Runs on every server start and from create_production (``force=True``).
    Dev-only installs never grow a second PostgreSQL: without ``force`` this
    is a no-op until a production exists or the container is already there.
    Returns True when the production infra is up.
    """
    from oduflow import walg
    from oduflow.wal_monitor import assert_writable

    assert_writable(settings)

    if not force and not _prod_infra_required(client, settings):
        return False

    system_labels = {settings.managed_label: "true", settings.system_label: "true"}

    try:
        client.volumes.get(settings.prod_db_volume)
    except docker.errors.NotFound:
        client.volumes.create(settings.prod_db_volume, labels=system_labels)
        logger.info("Created volume %s", settings.prod_db_volume)

    # WAL-G binary + config. A download outage does not prevent PostgreSQL
    # from retaining WAL locally until the archiver can upload it.
    try:
        walg.ensure_walg(settings)
    except Exception as exc:
        logger.warning("wal-g unavailable (configured WAL will be retained): %s", exc)
    walg.write_walg_config(settings)

    _ensure_prod_pg_container(client, settings, system_labels)
    # walg.json must be readable by the container's postgres user (see
    # apply_walg_config_ownership); do it once the PG image is present.
    walg.apply_walg_config_ownership(settings, client)
    _wait_pg_ready(client, settings, container_name=settings.prod_db_container)

    # A lazily created production cluster did not exist during init_system.
    restrict_maintenance_databases(client, settings, settings.prod_db_container)

    # Attach the (possibly new) prod DB to every team network.
    for team in settings.teams.values():
        ensure_team_network(client, settings, team)
    _reconcile_pg_hba(
        client,
        settings,
        container_name=settings.prod_db_container,
    )

    # Verify local retention before admitting applications, including when
    # enabling backups again after a period with the no-op command.
    if settings.backup is not None:
        walg.prepare_archiving(client, settings)
    else:
        walg.apply_archive_command(client, settings, enabled=False)

    return True


def _prod_pg_running(client: DockerClient, settings: Settings) -> bool:
    """True when the dedicated production PostgreSQL container is up."""
    try:
        container = client.containers.get(settings.prod_db_container)
    except docker.errors.NotFound:
        return False
    return bool(container.status == "running")


def reconcile_prod_workloads(client: DockerClient, settings: Settings) -> None:
    """Apply the global production-hosting switch to managed containers.

    Disabling production is an active shutdown: stop production Odoo
    containers before the dedicated PostgreSQL container, preserving every
    container and volume.  Re-enabling does the inverse: ensure PostgreSQL
    first, then resume only the applications we stopped. Individual
    container failures are logged so production drift never prevents the
    development tier from starting.

    Only the durable list written before shutdown authorizes automatic starts.
    Older installations without it may have applications stopped by hand.
    """
    resume_path = pathlib.Path(settings.base_data_dir) / ".prod-resume.json"
    try:
        resume = set(json.loads(resume_path.read_text())["containers"])
    except FileNotFoundError:
        resume = set()

    label_filters = [
        f"{settings.managed_label}=true",
        "oduflow.prod=true",
    ]

    if settings.prod_enabled:
        from oduflow import wal_monitor

        with wal_monitor.guard_decision(settings) as decided:
            guard = wal_monitor.state(settings)
            if guard.get("latched"):
                # Otherwise the monitor enforces it, once the lock is free or
                # its holder has had time to finish any operator action.
                if decided:
                    wal_monitor.enforce_stop(client, settings, guard)
                return
        # Leave the pending list intact through every stage of PG startup.
        # A retry must still resume the apps if PG started but setup failed.
        ensure_prod_infra(client, settings)
        if not resume:
            return
        containers = client.containers.list(all=True, filters={"label": label_filters})
        names = {c.name for c in containers} - {settings.prod_db_container}
        if resume - names:
            resume.intersection_update(names)
            atomic_write_private_json(str(resume_path), {"containers": sorted(resume)})
        for container in sorted(containers, key=lambda item: item.name):
            if container.name not in resume:
                continue
            try:
                if container.status != "running":
                    container.start()
                resume.discard(container.name)
                atomic_write_private_json(
                    str(resume_path), {"containers": sorted(resume)}
                )
                logger.info("Started production container %s", container.name)
            except Exception:
                logger.exception(
                    "Could not start production container %s", container.name
                )
        return

    containers = client.containers.list(all=True, filters={"label": label_filters})
    resume.update(
        c.name
        for c in containers
        if c.status == "running" and c.name != settings.prod_db_container
    )
    atomic_write_private_json(str(resume_path), {"containers": sorted(resume)})
    # PostgreSQL is deliberately last so applications cannot keep writing while
    # the shared production database is being stopped.
    containers.sort(key=lambda item: item.name == settings.prod_db_container)
    for container in containers:
        if container.status != "running":
            continue
        try:
            container.stop()
            logger.info("Stopped disabled production container %s", container.name)
        except Exception:
            logger.exception(
                "Could not stop disabled production container %s", container.name
            )


def ensure_team_tablespace(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> str:
    """Ensure the team's PostgreSQL tablespace exists; return its name.

    The tablespace lives in base_data_dir/pg_tablespaces/team_{id} on the
    host. Hosting setups assign this directory the same XFS project ID as
    team_{id}/, so one disk quota covers the team's files AND its databases.
    Idempotent and cheap (one catalog query) — called before every
    CREATE DATABASE.
    """
    ts_name = get_tablespace_name(team.team_id)
    exists = _exec_sql(
        client,
        settings,
        f"SELECT 1 FROM pg_tablespace WHERE spcname = '{ts_name}';",
    )
    if exists.strip() == "1":
        return ts_name

    host_dir = os.path.join(_pg_tablespaces_host_dir(settings), f"team_{team.team_id}")
    os.makedirs(host_dir, exist_ok=True)
    target = f"{_PG_TABLESPACES_MOUNT}/team_{team.team_id}"
    container = client.containers.get(settings.shared_db_container)
    # PostgreSQL requires the location to be owned by its OS user (postgres,
    # regardless of POSTGRES_USER) with private permissions.
    for cmd in (["chown", "postgres:postgres", target], ["chmod", "700", target]):
        exit_code, output = container.exec_run(cmd, user="root")
        if exit_code != 0:
            out = (
                output.decode("utf-8", errors="replace")
                if isinstance(output, bytes)
                else str(output)
            )
            raise ExternalCommandError(cmd[0], exit_code, out)
    try:
        _exec_sql(
            client,
            settings,
            f"CREATE TABLESPACE \"{ts_name}\" LOCATION '{target}';",
        )
    except ExternalCommandError as exc:
        # Another branch may have created it after our initial catalog check.
        try:
            location = _exec_sql(
                client,
                settings,
                f"SELECT pg_tablespace_location(oid) FROM pg_tablespace "
                f"WHERE spcname = '{ts_name}';",
            )
        except ExternalCommandError:
            raise exc from None
        if location != target:
            raise
        return ts_name
    logger.info("Created tablespace %s at %s", ts_name, target)
    return ts_name


def ensure_team_network(
    client: DockerClient, settings: Settings, team: TeamSettings
) -> str:
    """Ensure the team's isolated network exists and infra is attached to it.

    Environment/service containers join only their team network, so one
    tenant's code can never reach another tenant's containers. The shared
    PostgreSQL containers (password-protected, per-env roles; dev and — when
    provisioned — production) and Traefik (in traefik mode) are attached to
    every team network — they are the only cross-team surface. Idempotent
    and cheap.
    """
    net_name = get_team_network_name(team.team_id, settings.prefix)
    try:
        net = client.networks.get(net_name)
    except docker.errors.NotFound:
        net = client.networks.create(
            net_name,
            labels={
                settings.managed_label: "true",
                settings.system_label: "true",
                settings.team_label: team.team_id,
            },
        )
        logger.info("Created network %s", net_name)

    # The production DB is lazily provisioned; the get-or-skip below already
    # tolerates its absence.
    infra = [settings.shared_db_container, settings.prod_db_container]
    if settings.routing_mode == "traefik":
        infra.append(settings.traefik_container)
    for container_name in infra:
        try:
            container = client.containers.get(container_name)
        except docker.errors.NotFound:
            continue
        try:
            net.connect(container)
        except docker.errors.APIError as exc:
            if "already exists" not in str(exc).lower():
                raise
    return net_name


def _managed_pg_network_cidrs(client: DockerClient, settings: Settings) -> list[str]:
    """Return the real IPAM subnets from every Oduflow-managed client network."""
    network_names = {settings.shared_network}
    network_names.update(
        get_team_network_name(team.team_id, settings.prefix)
        for team in settings.teams.values()
    )

    cidrs: list[str] = []
    for network_name in sorted(network_names):
        try:
            network = client.networks.get(network_name)
        except docker.errors.NotFound:
            continue
        attrs = getattr(network, "attrs", {})
        ipam = attrs.get("IPAM", {}) if isinstance(attrs, dict) else {}
        configs = ipam.get("Config", []) if isinstance(ipam, dict) else []
        if not isinstance(configs, list):
            continue
        for config in configs:
            if isinstance(config, dict) and config.get("Subnet"):
                cidrs.append(str(config["Subnet"]))

    try:
        return pg_hba.normalize_cidrs(cidrs)
    except ValueError as exc:
        raise PrerequisiteNotMetError(
            f"Docker reported an invalid network subnet for PostgreSQL: {exc}"
        ) from exc


def _container_output(output: bytes | str) -> str:
    return (
        output.decode("utf-8", errors="replace")
        if isinstance(output, bytes)
        else str(output)
    )


def _install_pg_hba_content(container: Any, hba_path: str, content: str) -> None:
    """Atomically install *content* at the active HBA path in the PG volume."""

    destination_dir = os.path.dirname(hba_path)
    staged_name = f".pg_hba.oduflow-{uuid.uuid4().hex}"
    staged_path = os.path.join(destination_dir, staged_name)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", delete=False) as tmp:
        tmp.write(content)
        tmp_path = tmp.name
    try:
        _copy_file_to_container(
            container,
            tmp_path,
            destination_dir,
            archive_name=staged_name,
        )
        command = [
            "sh",
            "-c",
            "set -eu; "
            f"chown postgres:postgres {shlex.quote(staged_path)}; "
            f"chmod 600 {shlex.quote(staged_path)}; "
            f"mv -f {shlex.quote(staged_path)} {shlex.quote(hba_path)}",
        ]
        exit_code, output = container.exec_run(command, user="root")
        if exit_code != 0:
            raise ExternalCommandError(
                "install pg_hba.conf", exit_code, _container_output(output)
            )
    finally:
        os.remove(tmp_path)
        with contextlib.suppress(Exception):
            container.exec_run(["rm", "-f", staged_path], user="root")


def _pg_hba_errors(
    client: DockerClient,
    settings: Settings,
    *,
    container_name: str,
) -> str:
    return _exec_sql(
        client,
        settings,
        "SELECT COALESCE(string_agg(line_number::text || ': ' || error, "
        "E'\\n' ORDER BY line_number), '') FROM pg_hba_file_rules "
        "WHERE error IS NOT NULL;",
        container_name=container_name,
    )


def _pg_hba_auth_method(
    client: DockerClient,
    settings: Settings,
    *,
    container_name: str,
) -> str:
    """The HBA auth method every existing role can still authenticate with.

    ``password_encryption`` only governs how *new* passwords are hashed, so a
    data volume initialized by a pre-14 PostgreSQL image can report
    ``scram-sha-256`` while its roles still hold md5 verifiers — and a strict
    ``scram-sha-256`` rule locks those roles out. ``md5`` is the compatible
    choice: PostgreSQL upgrades the exchange to SCRAM whenever the stored
    verifier is SCRAM, so it costs nothing once every role has migrated.
    """
    legacy_md5 = _exec_sql(
        client,
        settings,
        "SELECT EXISTS (SELECT 1 FROM pg_authid WHERE rolpassword LIKE 'md5%');",
        container_name=container_name,
    )
    if legacy_md5.strip().lower() in {"t", "true"}:
        return "md5"
    return _exec_sql(
        client,
        settings,
        "SHOW password_encryption;",
        container_name=container_name,
    )


def _reconcile_pg_hba(
    client: DockerClient,
    settings: Settings,
    *,
    container_name: str,
) -> bool:
    """Allow password-authenticated access from the current managed networks."""
    cidrs = _managed_pg_network_cidrs(client, settings)
    if not cidrs:
        raise PrerequisiteNotMetError(
            "No Docker IPAM subnets were found for Oduflow-managed networks"
        )

    hba_path = _exec_sql(
        client,
        settings,
        "SHOW hba_file;",
        container_name=container_name,
    )
    auth_method = _pg_hba_auth_method(
        client,
        settings,
        container_name=container_name,
    )
    container = client.containers.get(container_name)
    exit_code, output = container.exec_run(["cat", hba_path])
    if exit_code != 0:
        raise ExternalCommandError(
            "cat pg_hba.conf", exit_code, _container_output(output)
        )
    current = _container_output(output)

    try:
        candidate = pg_hba.reconcile_managed_block(current, cidrs, auth_method)
    except ValueError as exc:
        raise PrerequisiteNotMetError(
            f"Could not generate PostgreSQL host authentication rules: {exc}"
        ) from exc
    if candidate == current:
        return False

    existing_errors = _pg_hba_errors(client, settings, container_name=container_name)
    if existing_errors:
        raise PrerequisiteNotMetError(
            "The existing pg_hba.conf contains parse errors; refusing to modify it: "
            f"{existing_errors}"
        )

    try:
        _install_pg_hba_content(container, hba_path, candidate)
        _exec_sql(
            client,
            settings,
            "SELECT pg_reload_conf();",
            container_name=container_name,
        )
        new_errors = _pg_hba_errors(client, settings, container_name=container_name)
        if new_errors:
            raise PrerequisiteNotMetError(
                f"Generated pg_hba.conf contains parse errors: {new_errors}"
            )
    except Exception:
        with contextlib.suppress(Exception):
            _install_pg_hba_content(container, hba_path, current)
            _exec_sql(
                client,
                settings,
                "SELECT pg_reload_conf();",
                container_name=container_name,
            )
        raise

    logger.info(
        "Reconciled %s access for Docker networks: %s",
        container_name,
        ", ".join(cidrs),
    )
    return True


def _ensure_iptables_accept(
    bridge: str, gateway: str, ports: set[int], network_name: str
) -> None:
    """Reconcile the tagged host INPUT rules for Traefik's HTTP upstreams."""
    comment = f"oduflow-traefik:{network_name}"
    iptables = ["iptables", "-w", "5"]
    try:
        current = subprocess.run(
            [*iptables, "-S", "INPUT"], check=True, capture_output=True, text=True
        )
        rules: Counter[tuple[str, ...]] = Counter()
        for line in current.stdout.splitlines():
            if line == f"-A INPUT -i {bridge} -j ACCEPT":
                logger.warning(
                    "Unrestricted INPUT rule on %s may be left over from an "
                    "older Oduflow version. Verify its origin before removing "
                    "it. Untagged rules are left unchanged.",
                    bridge,
                )
            if line.startswith("-A INPUT ") and comment in line:
                existing = tuple(shlex.split(line)[2:])
                if (
                    "--comment" in existing
                    and existing[existing.index("--comment") + 1] == comment
                ):
                    rules[existing] += 1

        desired = {
            (
                "-d",
                f"{gateway}/32",
                "-i",
                bridge,
                "-p",
                "tcp",
                "-m",
                "tcp",
                "--dport",
                str(port),
                "-m",
                "comment",
                "--comment",
                comment,
                "-j",
                "ACCEPT",
            )
            for port in ports
        }
        for rule in sorted(desired - rules.keys()):
            subprocess.run(
                [*iptables, "-I", "INPUT", *rule],
                check=True,
                capture_output=True,
                text=True,
            )
            logger.info("Added Traefik firewall rule: %s", shlex.join(rule))
        # Concurrent starts or a restored ruleset can leave multiple copies.
        for obsolete_rule in sorted((rules - Counter(desired)).elements()):
            subprocess.run(
                [*iptables, "-D", "INPUT", *obsolete_rule],
                check=True,
                capture_output=True,
                text=True,
            )
    except (subprocess.CalledProcessError, FileNotFoundError) as exc:
        detail = (
            (exc.stderr or "").strip()
            if isinstance(exc, subprocess.CalledProcessError)
            else ""
        )
        logger.warning(
            "Could not reconcile Traefik firewall rules for %s: %s",
            bridge,
            detail or exc,
        )


def restrict_maintenance_databases(
    client: DockerClient, settings: Settings, container_name: str
) -> None:
    """Close template1, and give Odoo only the connection its startup requires.

    Both the official image and Odoo itself connect to postgres. Upgrade
    existing Odoo logins in the same transaction as the PUBLIC revocation,
    including renamed environments and older superuser-owned databases.
    """
    _exec_sql(
        client,
        settings,
        """
        REVOKE ALL ON DATABASE template1, postgres FROM PUBLIC;
        REVOKE CREATE ON SCHEMA public FROM PUBLIC;
        REVOKE EXECUTE ON FUNCTION pg_catalog.lo_create(oid),
            pg_catalog.lo_creat(integer), pg_catalog.lo_from_bytea(oid, bytea)
            FROM PUBLIC;
        DO $maintenance$
        DECLARE login name;
        BEGIN
            FOR login IN
                SELECT r.rolname FROM pg_catalog.pg_roles r
                WHERE r.rolcanlogin AND NOT r.rolsuper
                    AND starts_with(r.rolname, 'u_')
                    AND EXISTS (
                        SELECT FROM pg_catalog.pg_database d
                        WHERE starts_with(d.datname, 'oduflow_')
                            AND NOT starts_with(d.datname, 'oduflow_service_')
                            AND (d.datdba = r.oid
                                OR d.datname = 'oduflow_' || substr(r.rolname, 3)
                                OR EXISTS (
                                    SELECT FROM pg_catalog.aclexplode(d.datacl) a
                                    WHERE a.grantee = r.oid AND a.privilege_type = 'CONNECT'
                                ))
                    )
                    AND NOT pg_catalog.has_database_privilege(r.oid, 'postgres', 'CONNECT')
            LOOP
                EXECUTE format('GRANT CONNECT ON DATABASE postgres TO %I', login);
            END LOOP;
        END $maintenance$;
        """,
        container_name=container_name,
    )


def _restrict_cluster_databases(
    client: DockerClient, settings: Settings, container_name: str
) -> None:
    """restrict_managed_databases for one cluster, never failing the start."""
    try:
        restrict_maintenance_databases(client, settings, container_name)
    except Exception:
        logger.exception(
            "Could not restrict maintenance databases in %s", container_name
        )
    try:
        restrict_managed_databases(client, settings, container_name=container_name)
    except Exception:
        logger.exception(
            "Could not check database privileges in %s; managed databases "
            "created by an older version may still accept connections from "
            "every role of the cluster",
            container_name,
        )


def init_system(
    settings: Settings,
    *,
    serving_http: bool = True,
) -> dict[str, str]:
    client = get_client()
    logger.info("Initializing system (version %s)", _get_oduflow_version())

    system_labels = {settings.managed_label: "true", settings.system_label: "true"}

    try:
        client.networks.get(settings.shared_network)
    except docker.errors.NotFound:
        client.networks.create(settings.shared_network, labels=system_labels)
        logger.info("Created network %s", settings.shared_network)

    _ensure_traefik(client, settings, serving_http=serving_http)

    try:
        client.volumes.get(settings.shared_db_volume)
    except docker.errors.NotFound:
        client.volumes.create(settings.shared_db_volume, labels=system_labels)
        logger.info("Created volume %s", settings.shared_db_volume)

    _ensure_pg_container(client, settings, system_labels)

    _wait_pg_ready(client, settings)
    recover_template_publications(client, settings)
    try:
        _sweep_template_loaders(client, settings)
    except Exception:
        logger.exception("Could not clean up interrupted template loads")

    for team in settings.teams.values():
        ensure_team_network(client, settings, team)
    _reconcile_pg_hba(
        client,
        settings,
        container_name=settings.shared_db_container,
    )
    _restrict_cluster_databases(client, settings, settings.shared_db_container)
    _report_superuser_only_objects(client, settings, settings.shared_db_container)

    # Production hosting is a strict opt-in. Disabled installations stop all
    # managed production workloads without deleting them; enabled installations
    # ensure PostgreSQL first and then resume the recorded applications.
    # Best-effort so production drift never blocks dev environments from starting.
    try:
        reconcile_prod_workloads(client, settings)
    except Exception:
        logger.exception("Production workload reconciliation failed")
    # Not while the WAL guard holds the cluster: it must not be written to.
    from oduflow import wal_monitor

    if _prod_pg_running(client, settings) and not wal_monitor.state(settings).get(
        "latched"
    ):
        _restrict_cluster_databases(client, settings, settings.prod_db_container)
        _report_superuser_only_objects(client, settings, settings.prod_db_container)

    # A server that died mid-deploy leaves deploy_in_progress flags behind.
    # This belongs to startup and only to startup: ensure_prod_infra is also
    # reached at runtime (create_production, start_production, creating a
    # prod-cluster service database) without the team lock that would make
    # clearing another operation's live flag safe.
    from oduflow import production_registry

    for team in settings.teams.values():
        production_registry.clear_stale_deploy_flags(team)

    _warn_superuser_credential_holders(client, settings)

    # Per-team coding-agent containers. init_system runs on every server
    # start, so oduflow.toml is applied here: enabled teams get their container
    # ensured (recreated on config drift), disabled teams get a leftover
    # container removed. Best-effort either way.
    from oduflow.docker_ops.env_ops import (
        _ensure_agent_container,
        _remove_agent_container,
    )

    for team in settings.teams.values():
        if team.agent_enabled:
            _ensure_agent_container(client, settings, team)
        else:
            _remove_agent_container(client, settings, team)

    logger.info("System initialized")
    return {"status": "initialized"}


def reload_template(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    dump_path: str | None = None,
    *,
    persist_dump: bool = True,
    strict: bool = False,
) -> dict[str, Any]:
    """Rebuild the template database from its dump.

    A dump is tenant input, so nothing in it runs as the cluster superuser.
    The superuser only prepares the load: it creates a one-off loader role and
    an empty database owned by it. The dump is then restored as that role by a
    client in a throwaway container (see _run_restore_client), and afterwards
    everything the loader owns goes to the team's template owner and the
    loader is dropped. A dump that needs superuser rights fails on exactly
    those statements.

    ``persist_dump=False`` lets a caller install its staged file atomically
    after this restore succeeds instead of making a second full-size copy here.
    ``strict=True`` makes archive restores stop at the first error and omit
    ACLs, which may name roles missing from a new cluster. Plain SQL continues
    past known compatibility errors, but any other SQL error fails the load.
    """
    team.check_template_identity(template_name)
    client = get_client()
    tpl_db = get_template_db_name(template_name, team.team_id)
    return _load_template_database(
        client,
        settings,
        team,
        template_name,
        tpl_db,
        dump_path,
        persist_dump=persist_dump,
        strict=strict,
        update_sizes=True,
    )


@contextlib.contextmanager
def _direct_template_load(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str, tpl_db: str
) -> Iterator[None]:
    """Mark direct loads only after validating their input.

    Staged imports have their own journal. During a save-as-template the
    outer publish owns the marker until both halves are installed.
    """
    marker = _incomplete_template(team, name)
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.touch()
    try:
        yield
    except BaseException:
        try:
            partial = _exec_sql(
                client,
                settings,
                f"SELECT 1 FROM pg_database WHERE datname='{tpl_db}' AND NOT datistemplate;",
            )
            if partial == "1":
                _exec_sql(client, settings, f'DROP DATABASE "{tpl_db}" WITH (FORCE);')
        except Exception:
            logger.exception("Could not remove incomplete database %s", tpl_db)
        raise
    if not (marker.parent / ".publishing").exists():
        marker.unlink(missing_ok=True)


def restore_import_database(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    dump_path: str,
    *,
    read_manifest: bool = False,
) -> dict[str, Any]:
    """Restore and validate a staged upload before replacing the published DB."""
    client = get_client()
    incoming, _ = _template_scratch_databases(team, template_name)
    _discard_import_database(client, settings, team, incoming)
    try:
        result = _load_template_database(
            client,
            settings,
            team,
            template_name,
            incoming,
            dump_path,
            persist_dump=False,
            strict=False,
            update_sizes=False,
        )
        if read_manifest:
            result["manifest"] = _read_template_manifest_from_db(
                client, settings, team, incoming
            )
    except BaseException:
        try:
            _discard_import_database(client, settings, team, incoming)
        except Exception:
            logger.exception("Could not remove failed import database %s", incoming)
        raise
    result["template_db"] = get_template_db_name(template_name, team.team_id)
    return result


def _template_scratch_databases(
    team: TeamSettings, template_name: str
) -> tuple[str, str]:
    return (
        get_template_scratch_db_name(template_name, team.team_id, "import"),
        get_template_scratch_db_name(template_name, team.team_id, "previous"),
    )


def _discard_import_database(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    database: str,
    *,
    previous_oid: str = "",
) -> None:
    if _db_exists(client, settings, database):
        tablespace = get_tablespace_name(team.team_id).replace("'", "''")
        ownership = (
            f"d.oid = {int(previous_oid)}"
            if previous_oid
            else f"t.spcname = '{tablespace}'"
        )
        owned = _exec_sql(
            client,
            settings,
            "SELECT 1 FROM pg_database d JOIN pg_tablespace t ON t.oid = d.dattablespace "
            f"WHERE d.datname = '{database}' AND {ownership};",
        )
        if owned != "1":
            raise ConflictError(
                f"Could not verify ownership of import database {database!r}."
            )
        stale_loader = _stale_template_loader(client, settings, database)
        _exec_sql(client, settings, f'ALTER DATABASE "{database}" IS_TEMPLATE false;')
        _exec_sql(client, settings, f'DROP DATABASE "{database}" WITH (FORCE);')
        if stale_loader:
            _retire_template_loader(client, settings, stale_loader)
    _retire_stale_template_loaders(client, settings, database)


def discard_template_scratch_databases(
    client: DockerClient, settings: Settings, team: TeamSettings, template_name: str
) -> None:
    for database in _template_scratch_databases(team, template_name):
        _discard_import_database(client, settings, team, database)


def _template_publication_dir(team: TeamSettings, name: str) -> pathlib.Path:
    key = get_template_scratch_db_name(name, team.team_id, "import").rsplit("_", 1)[1]
    return pathlib.Path(team.data_dir, ".template-publications", key)


@contextlib.contextmanager
def template_snapshot_lock(
    team: TeamSettings, name: str, *, publishing: bool = False
) -> Iterator[None]:
    """Serialize a DB+files publish against readers that consume both."""
    directory = _template_publication_dir(team, name)
    directory.parent.mkdir(parents=True, exist_ok=True)
    with (directory.parent / (directory.name + ".lock")).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX if publishing else fcntl.LOCK_SH)
        team.check_template_identity(name)
        if not publishing and (directory / "journal.json").exists():
            raise ConflictError(
                f"Template {name!r} has an unfinished import. Retry the import to recover it."
            )
        yield


def _publication_db_lock(database: str) -> str:
    key = int.from_bytes(
        hashlib.sha256(database.encode()).digest()[:8], "big", signed=True
    )
    return f"SELECT pg_advisory_xact_lock({key}); "


def _publication_swap(
    client: DockerClient, settings: Settings, old: str, staged: str, backup: str
) -> None:
    # One transaction and a database-side lock for recovery if psql outlives
    # a killed Oduflow process while PostgreSQL is still committing the swap.
    rename = (
        f'ALTER DATABASE "{_quote_ident(old)}" RENAME TO "{_quote_ident(backup)}"; '
        if backup
        else ""
    )
    _exec_sql(
        client,
        settings,
        _publication_db_lock(old)
        + rename
        + f'ALTER DATABASE "{_quote_ident(staged)}" RENAME TO "{_quote_ident(old)}";',
    )


def _rollback_template_publication(
    client: DockerClient, settings: Settings, team: TeamSettings, state: dict[str, Any]
) -> None:
    name = state["template"]
    if transaction := state.get("secret_transaction"):
        secret_store.finish_template_secret(team, transaction, commit=False)
    directory = _template_publication_dir(team, name)
    live_dir = pathlib.Path(team.get_template_dir(name))
    for part, source, existed in reversed(state["parts"]):
        live = live_dir / part
        backup = directory / part
        if source and not os.path.lexists(source) and os.path.lexists(live):
            os.replace(live, source)
        elif not existed or os.path.lexists(backup):
            if live.is_dir() and not live.is_symlink():
                shutil.rmtree(live)
            else:
                live.unlink(missing_ok=True)
        if os.path.lexists(backup):
            os.replace(backup, live)
    if not state["had_dir"] and live_dir.exists():
        live_dir.rmdir()
    if state["reload_db"]:
        incoming, previous = _template_scratch_databases(team, name)
        live_db = get_template_db_name(name, team.team_id)
        _exec_sql(client, settings, _publication_db_lock(live_db))
        if _db_exists(client, settings, previous):
            _publication_swap(client, settings, live_db, previous, incoming)
        elif not state["replacing"] and not _db_exists(client, settings, incoming):
            if _db_exists(client, settings, live_db):
                _exec_sql(
                    client,
                    settings,
                    f'ALTER DATABASE "{live_db}" RENAME TO "{incoming}";',
                )


def _finish_template_publication(
    client: DockerClient, settings: Settings, team: TeamSettings, state: dict[str, Any]
) -> None:
    directory = _template_publication_dir(team, state["template"])
    if transaction := state.get("secret_transaction"):
        secret_store.finish_template_secret(team, transaction, commit=True)
    if state["reload_db"]:
        _, previous = _template_scratch_databases(team, state["template"])
        _discard_import_database(
            client, settings, team, previous, previous_oid=state["previous_oid"]
        )
    if state.get("receipt"):
        receipt, result = state["receipt"]
        atomic_write_private_json(receipt, result)
    # Once the journal is removed, only retired files remain in this directory.
    (directory / "journal.json").unlink()
    shutil.rmtree(directory, ignore_errors=True)


def _recover_template_publication(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> None:
    directory = _template_publication_dir(team, name)
    journal = directory / "journal.json"
    try:
        state = json.loads(journal.read_text())
    except FileNotFoundError:
        return
    if state["template"] != name:
        raise ConflictError(f"Unexpected publication journal for template {name!r}.")
    from oduflow.docker_ops import env_ops

    overlays = (
        contextlib.nullcontext(env_ops.RemountResult([]))
        if state.get("metadata_only")
        else env_ops.remount_template_overlays(
            client, settings, team, name, interrupted=state.get("overlays", {})
        )
    )
    with overlays as remount:
        if remount.failures:
            raise ConflictError(
                f"Could not unmount all overlays for template {name!r}."
            )
        if not state["committed"]:
            _rollback_template_publication(client, settings, team, state)
    if remount.failures:
        raise ConflictError(f"Could not recover all overlays for template {name!r}.")
    if state["committed"]:
        _finish_template_publication(client, settings, team, state)
    else:
        journal.unlink()
        shutil.rmtree(directory, ignore_errors=True)


def template_publication_pending(team: TeamSettings, name: str) -> bool:
    return (_template_publication_dir(team, name) / "journal.json").exists()


def recover_template_publication(
    settings: Settings, team: TeamSettings, name: str
) -> None:
    with template_snapshot_lock(team, name, publishing=True):
        if template_publication_pending(team, name):
            _recover_template_publication(get_client(), settings, team, name)


def import_publication_receipt(staging: str, token: str) -> str:
    key = hashlib.sha256(token.encode()).hexdigest()
    return os.path.join(staging, f".publication-{key}.json")


def recover_template_publications(client: DockerClient, settings: Settings) -> None:
    """Resolve interrupted publications before startup reconciles overlay mounts."""
    from oduflow import template_generations

    for team in settings.teams.values():
        for warning in template_generations.retry_refresh_cleanup(
            client, settings, team
        ):
            logger.warning("Template cleanup: %s", warning)
        root = pathlib.Path(team.data_dir, ".template-publications")
        for journal in root.glob("*/journal.json"):
            try:
                name = json.loads(journal.read_text())["template"]
            except FileNotFoundError:
                continue
            with template_snapshot_lock(team, name, publishing=True):
                _recover_template_publication(client, settings, team, name)


def prepare_template_import(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> None:
    """Recover and reclaim only this template's scratch DBs before quota admission."""
    with template_snapshot_lock(team, name, publishing=True):
        _recover_template_publication(client, settings, team, name)
        discard_template_scratch_databases(client, settings, team, name)


@contextlib.contextmanager
def publish_imported_template(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    name: str,
    *,
    reload_db: bool,
    dump: str | None,
    filestore: str | None,
    receipt: str | None = None,
    result: dict[str, object] | None = None,
    credentials: secret_store.TemplateSecretChange | None = None,
    metadata_only: bool = False,
) -> Iterator[Any]:
    """Promote DB and files, with the old snapshot available for rollback."""
    from oduflow.docker_ops import env_ops

    live_dir = pathlib.Path(team.get_template_dir(name))
    sources: dict[str, str | None] = {
        "metadata.json": None,
        ".incomplete": None,
        ".publishing": None,
    }
    if metadata_only:
        if reload_db or dump or filestore:
            raise ValueError("A metadata update cannot replace template data")
        sources = {"metadata.json": None}
    elif filestore or not (live_dir / "filestore").is_dir():
        sources["filestore"] = filestore
    if dump is not None:
        for part in (
            "dump.pgdump",
            "dump.sql",
            "dump.pgdump.gz",
            "dump.sql.gz",
            "db.dump",
            "db.dump.gz",
        ):
            sources[part] = dump if part == os.path.basename(dump) else None

    with template_snapshot_lock(team, name, publishing=True):
        directory = _template_publication_dir(team, name)
        journal = directory / "journal.json"
        if journal.exists():
            raise ConflictError(f"Template {name!r} has an unfinished publication.")
        if directory.is_dir():
            shutil.rmtree(directory)
        directory.mkdir(mode=0o700)

        incoming, previous = _template_scratch_databases(team, name)
        live_db = get_template_db_name(name, team.team_id)
        previous_oid = ""
        if reload_db:
            previous_oid = _exec_sql(
                client,
                settings,
                "SELECT oid FROM pg_database WHERE datname = '"
                + live_db.replace("'", "''")
                + "';",
            )
            if previous_oid and not previous_oid.isdecimal():
                raise ConflictError(
                    f"Could not identify published database {live_db!r}."
                )
        state: dict[str, Any] = {
            "template": name,
            "had_dir": live_dir.is_dir(),
            "parts": [
                (part, source, os.path.lexists(live_dir / part))
                for part, source in sources.items()
            ],
            "reload_db": reload_db,
            "replacing": bool(previous_oid),
            "previous_oid": previous_oid,
            "committed": False,
            "metadata_only": metadata_only,
        }
        # The journal owns the transaction before any secret can be staged.
        # Only the team secret store ever contains the pending value.
        if credentials:
            state["secret_transaction"] = secrets.token_hex(16)
        atomic_write_private_json(str(journal), state)

        def record_overlays(overlays: dict[str, bool]) -> None:
            state["overlays"] = overlays
            atomic_write_private_json(str(journal), state)

        rolled_back = False
        remount = None
        try:
            overlays = (
                contextlib.nullcontext(env_ops.RemountResult([]))
                if metadata_only
                else env_ops.remount_template_overlays(
                    client, settings, team, name, before_unmount=record_overlays
                )
            )
            with overlays as remount:
                if remount.failures:
                    raise ConflictError(
                        f"Could not unmount all overlays for template {name!r}."
                    )
                try:
                    live_dir.mkdir(parents=True, exist_ok=True)
                    for part, source, existed in state["parts"]:
                        live = live_dir / part
                        if existed:
                            os.replace(live, directory / part)
                        if source is not None:
                            os.replace(source, live)
                    if reload_db:
                        _publication_swap(
                            client,
                            settings,
                            live_db,
                            incoming,
                            previous if previous_oid else "",
                        )
                    if credentials:
                        secret_store.stage_template_secret(
                            team, state["secret_transaction"], credentials
                        )
                    yield remount
                    if receipt is not None:
                        state["receipt"] = [receipt, result]
                    state["committed"] = True
                    atomic_write_private_json(str(journal), state)
                except BaseException:
                    _rollback_template_publication(client, settings, team, state)
                    rolled_back = True
                    raise
        except BaseException:
            if (remount is None and not state.get("overlays")) or (
                rolled_back and remount is not None and not remount.failures
            ):
                journal.unlink()
                shutil.rmtree(directory, ignore_errors=True)
            raise
        # Remounts and restarts run on context exit, after the new snapshot
        # has committed. Keep the journal and its original running states so
        # recovery can finish the work without undoing the publication.
        if remount.failures:
            failed = ", ".join(sorted({env for env, _ in remount.failures}))
            raise ConflictError(
                f"Template {name!r} was published, but these environments could "
                f"not be remounted or restarted: {failed}. Retry the import to recover."
            )
        _finish_template_publication(client, settings, team, state)


@contextlib.contextmanager
def _inspected_template_dump(
    client: DockerClient, settings: Settings, team: TeamSettings, image: str, path: str
) -> Iterator[tuple[str, pgvector.DumpVector]]:
    text_dump = _is_text_dump(path)
    gzipped = path.endswith(".gz")
    try:
        vector = _dump_vector(client, image, path, text_dump=text_dump, gzipped=gzipped)
    except ExternalCommandError as exc:
        if text_dump or not _is_pg_restore_archive_version_error(str(exc)):
            raise
        # The helper only converts to SQL and never connects to a server.
        with _converted_sql_dump(
            client, settings, team, path, is_gzipped=gzipped
        ) as sql:
            yield sql, pgvector.inspect_sql(sql, gzipped=False)
    else:
        yield path, vector


@contextlib.contextmanager
def _loader_gate(settings: Settings, *, sweep: bool = False) -> Iterator[bool]:
    """A startup sweep must never retire another process's running loader."""
    if not settings.base_data_dir:
        yield True
        return
    directory = pathlib.Path(settings.base_data_dir) / ".locks"
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    with (directory / "template-loaders.lock").open("a") as gate:
        try:
            fcntl.flock(
                gate, (fcntl.LOCK_EX | fcntl.LOCK_NB) if sweep else fcntl.LOCK_SH
            )
        except BlockingIOError:
            yield False
        else:
            yield True


def _sweep_template_loaders(client: DockerClient, settings: Settings) -> None:
    with _loader_gate(settings, sweep=True) as acquired:
        if not acquired:
            return
        prefix = settings.prefix + "template-restore-"
        for container in client.containers.list(
            all=True,
            filters={
                "label": [
                    f"{settings.managed_label}=true",
                    f"{settings.system_label}=true",
                ]
            },
        ):
            if re.fullmatch(re.escape(prefix) + r"[0-9a-f]{12}", str(container.name)):
                container.remove(force=True, v=True)
        names = _exec_sql(
            client,
            settings,
            "SELECT rolname FROM pg_roles WHERE rolcanlogin AND starts_with(rolname, 'oduflow_load_');",
        )
        for role in names.splitlines():
            if _TEMPLATE_LOADER_RE.fullmatch(role):
                _retire_template_loader(client, settings, role)


def _load_template_database(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    tpl_db: str,
    dump_path: str | None,
    *,
    persist_dump: bool,
    strict: bool,
    update_sizes: bool,
) -> dict[str, Any]:
    resolved_dump = dump_path or team.get_template_sql_path(template_name)

    if not os.path.isfile(resolved_dump):
        raise NotFoundError(f"Dump file not found: {resolved_dump}")

    _wait_pg_ready(client, settings)
    image = _container_image(
        client.containers.get(settings.shared_db_container), settings.postgres_image
    )
    text_dump = _is_text_dump(resolved_dump)
    gzipped = resolved_dump.endswith(".gz")
    with (
        _loader_gate(settings),
        _inspected_template_dump(client, settings, team, image, resolved_dump) as (
            restore_dump,
            vector,
        ),
        _direct_template_load(client, settings, team, template_name, tpl_db)
        if update_sizes
        else contextlib.nullcontext(),
    ):
        result = _restore_template_database(
            client,
            settings,
            team,
            template_name,
            tpl_db,
            dump_path,
            resolved_dump=resolved_dump,
            restore_dump=restore_dump,
            vector=vector,
            use_psql=text_dump,
            is_gzipped=gzipped,
            persist_dump=persist_dump,
            strict=strict,
            update_sizes=update_sizes,
        )
        if restore_dump != resolved_dump and dump_path is None:
            _keep_converted_dump(restore_dump, resolved_dump)
        return result


def _restore_template_database(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    tpl_db: str,
    dump_path: str | None,
    *,
    resolved_dump: str,
    restore_dump: str,
    vector: pgvector.DumpVector,
    use_psql: bool,
    is_gzipped: bool,
    persist_dump: bool,
    strict: bool,
    update_sizes: bool,
) -> dict[str, Any]:
    if _db_exists(client, settings, tpl_db):
        stale_loader = _stale_template_loader(client, settings, tpl_db)
        _exec_sql(
            client,
            settings,
            f"UPDATE pg_database SET datistemplate=false WHERE datname='{tpl_db}';",
        )
        _exec_sql(client, settings, f'DROP DATABASE "{tpl_db}" WITH (FORCE);')
        logger.info("Dropped template DB %s", tpl_db)
        if stale_loader:
            _retire_template_loader(client, settings, stale_loader)

    ts_name = ensure_team_tablespace(client, settings, team)
    owner = ensure_template_owner_role(client, settings, team)
    db_container = client.containers.get(settings.shared_db_container)
    loader, loader_password = _create_template_loader(client, settings, tpl_db)

    def restore(dump: str, *, text_dump: bool, gzipped: bool) -> tuple[int, str]:
        exit_code, output = _run_restore_client(
            client,
            settings,
            team,
            db_container,
            _template_restore_command(
                text_dump=text_dump,
                gzipped=gzipped,
                database=tpl_db,
                strict=strict,
                filter_vector_comment=vector.filter_comment,
            ),
            role=loader,
            password=loader_password,
            database=tpl_db,
            dump_path=dump,
        )
        # ON_ERROR_STOP would abort on harmless errors before loading the rest
        # of an older (ownership) or newer (transaction_timeout) dump.
        if text_dump and exit_code == 0:
            vector_comments: set[int] = set()
            for line in output.splitlines():
                error = _TEMPLATE_SQL_ERROR_RE.match(line)
                if (
                    error
                    and error["message"] not in _TOLERATED_TEMPLATE_SQL_ERRORS
                    and not _OWNERSHIP_DENIED_RE.search(line)
                ):
                    if (
                        has_vector
                        and error["message"] == "must be owner of extension vector"
                    ):
                        vector_comments.add(int(error["line"]))
                    else:
                        return 1, output
            if not pgvector.only_dump_comments(dump, vector_comments, gzipped=gzipped):
                return 1, output
        return exit_code, output

    converted = restore_dump != resolved_dump
    restore_tool = "psql" if use_psql or converted else "pg_restore"
    try:
        has_vector = _create_load_db(
            client,
            settings,
            tpl_db,
            loader,
            tablespace=ts_name,
            prepare_vector=vector.required,
        )

        logger.info(
            "DB restore started, template_db=%s, dump=%s", tpl_db, resolved_dump
        )
        restore_start = time.monotonic()
        exit_code, output_str = restore(
            restore_dump,
            text_dump=use_psql or converted,
            gzipped=is_gzipped and not converted,
        )
        restore_elapsed = time.monotonic() - restore_start

        output_str = _summarize_restore_output(output_str)
        if exit_code != 0:
            logger.error(
                "DB restore failed after %.1fs: %s", restore_elapsed, output_str
            )
            if 'permission denied to create extension "vector"' in output_str:
                raise PrerequisiteNotMetError(
                    "PostgreSQL refused to create the vector extension with the restore role. "
                    "The target database needs pgvector enabled before loading the dump."
                )
            raise TemplateRestoreError(
                restore_tool,
                exit_code,
                _restricted_load_failure(output_str, _RESTRICTED_LOAD_HINT),
                _template_restore_diagnostic(restore_tool, output_str),
            )
    except BaseException:
        # The loader must not outlive a failed load either; whatever it left
        # in the database is still handed over, so a retry starts clean.
        try:
            _retire_template_loader(client, settings, loader, handover=(tpl_db, owner))
        except Exception:
            logger.warning(
                "Could not retire template loader role %s", loader, exc_info=True
            )
        raise
    _retire_template_loader(client, settings, loader, handover=(tpl_db, owner))

    if output_str.strip():
        logger.info("DB restore output: %s", output_str)

    logger.info("DB restore finished in %.1fs", restore_elapsed)

    # Read as the template owner: a query over what a dump defined runs the
    # dump's own operators and functions with the rights of whoever asks.
    table_count = _exec_sql(
        client,
        settings,
        "SELECT COUNT(*) FROM information_schema.tables WHERE table_schema='public' AND table_type='BASE TABLE';",
        tpl_db,
        user=owner,
    ).strip()

    try:
        num_tables = int(table_count)
    except ValueError:
        num_tables = 0

    if num_tables == 0:
        error_msg = f"Dump restore succeeded but no tables found in database {tpl_db}"
        logger.error(error_msg)
        raise TemplateRestoreError(
            "restore",
            1,
            error_msg,
            "The restored database contains no tables in the public schema.",
        )

    logger.info("Verified %d tables in restored database %s", num_tables, tpl_db)

    if dump_path and persist_dump:
        tpl_dir = team.get_template_dir(template_name)
        os.makedirs(tpl_dir, exist_ok=True)
        base = "dump.sql" if use_psql else "dump.pgdump"
        if is_gzipped:
            base += ".gz"
        dest_path = os.path.join(tpl_dir, base)
        for old_name in (
            "dump.sql",
            "dump.pgdump",
            "dump.sql.gz",
            "dump.pgdump.gz",
        ):
            old_path = os.path.join(tpl_dir, old_name)
            if old_path == dest_path:
                continue
            if os.path.isfile(old_path):
                os.remove(old_path)
                logger.info("Removed old dump %s", old_path)
        if not os.path.exists(dest_path) or not os.path.samefile(dump_path, dest_path):
            shutil.copy2(dump_path, dest_path)
        logger.info("Saved dump to workspace: %s", dest_path)

    _exec_sql(
        client,
        settings,
        f"UPDATE pg_database SET datistemplate=true WHERE datname='{tpl_db}';",
    )

    if update_sizes:
        _update_template_sizes(team, settings, template_name)
    logger.info(
        "Template DB reloaded, template_db=%s, restore_time=%.1fs, tables=%d",
        tpl_db,
        restore_elapsed,
        num_tables,
    )
    return {
        "status": "reloaded",
        "template_db": tpl_db,
        "restore_seconds": round(restore_elapsed, 1),
        "tables": str(num_tables),
        "message": output_str,
    }


def init_template(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    odoo_image: str = "odoo:19.0",
    modules: str = "base",
    force: bool = False,
) -> dict[str, str]:
    team.check_template_identity(template_name)
    template_sql_path = team.get_template_sql_path(template_name)
    template_filestore_path = team.get_template_filestore_path(template_name)

    existing_dump = os.path.exists(template_sql_path)
    existing_filestore = os.path.exists(template_filestore_path) and any(
        True for _ in pathlib.Path(template_filestore_path).rglob("*") if _.is_file()
    )

    if (existing_dump or existing_filestore) and not force:
        parts = []
        if existing_dump:
            parts.append(f"dump.sql ({template_sql_path})")
        if existing_filestore:
            parts.append(f"filestore ({template_filestore_path})")
        raise RuntimeError(
            f"Existing data found: {', '.join(parts)}. Use --force to overwrite."
        )

    client = get_client()
    logger.info(
        "Generating template dump from clean Odoo",
        extra={"image": odoo_image, "modules": modules},
    )

    system_labels = {settings.managed_label: "true", settings.system_label: "true"}

    try:
        client.networks.get(settings.shared_network)
    except docker.errors.NotFound:
        client.networks.create(settings.shared_network, labels=system_labels)
        logger.info("Created network %s", settings.shared_network)

    try:
        client.volumes.get(settings.shared_db_volume)
    except docker.errors.NotFound:
        client.volumes.create(settings.shared_db_volume, labels=system_labels)
        logger.info("Created volume %s", settings.shared_db_volume)

    _ensure_pg_container(client, settings, system_labels)

    _wait_pg_ready(client, settings)
    # The standalone init-template CLI can provision PostgreSQL itself.
    restrict_maintenance_databases(client, settings, settings.shared_db_container)
    require_postgres_for_odoo(client, settings, odoo_image)

    # Build and restore entirely outside the published template. The same
    # journal as HTTP/S3 imports covers both the database and overlay swap.
    os.makedirs(team.data_dir, exist_ok=True)
    with (
        _loader_gate(settings),
        tempfile.TemporaryDirectory(
            prefix=".init-template-", dir=team.data_dir
        ) as stage,
    ):
        dump = os.path.join(stage, "dump.sql")
        filestore = os.path.join(stage, "filestore")
        _build_template(
            client, settings, team, template_name, odoo_image, modules, dump, filestore
        )
        prepare_template_import(client, settings, team, template_name)
        result = restore_import_database(settings, team, template_name, dump)
        with publish_imported_template(
            client,
            settings,
            team,
            template_name,
            reload_db=True,
            dump=dump,
            filestore=filestore,
        ):
            _update_template_sizes(
                team,
                settings,
                template_name,
                {
                    "odoo_image": odoo_image,
                    "snapshot_at": _utc_now_iso(),
                },
            )
    template_sql_path = team.get_template_sql_path(template_name)
    result["generated_dump"] = template_sql_path
    result["generated_filestore"] = template_filestore_path
    result["filestore_files"] = sum(
        1 for _ in pathlib.Path(template_filestore_path).rglob("*") if _.is_file()
    )
    return result


def _build_template(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    odoo_image: str,
    modules: str,
    template_sql_path: str,
    template_filestore_path: str,
) -> None:
    from oduflow.odoo_version import major_from_image_reference

    token = hashlib.sha256(f"{team.team_id}/{template_name}".encode()).hexdigest()[:16]
    build_db = f"oduflow_template_build_{token}"
    temp_container_name = f"{settings.prefix}template-builder-{token}"

    if _db_exists(client, settings, build_db):
        stale_builder = _stale_template_loader(client, settings, build_db)
        _exec_sql(client, settings, f"DROP DATABASE {build_db} WITH (FORCE);")
        if stale_builder:
            _retire_template_loader(client, settings, stale_builder)

    # The build runs whatever the image holds, as root in its container, and
    # the image may be one a tenant built. It gets a one-off role that owns
    # the build database and nothing else, like a template load, instead of
    # the superuser's login. The public schema keeps its owner, as in an
    # environment created without a template: the dump below then carries no
    # privilege that names a role dropped at the end of the build.
    builder, builder_password = _create_template_loader(client, settings, build_db)

    def drop_build_db() -> None:
        _exec_sql(client, settings, f"DROP DATABASE IF EXISTS {build_db} WITH (FORCE);")
        _retire_template_loader(client, settings, builder)

    try:
        _exec_sql(
            client,
            settings,
            f'CREATE DATABASE {build_db} OWNER "{builder}" TEMPLATE template0;',
        )
        restrict_database_access(client, settings, build_db)
        enable_vector_in_empty_database(client, settings, build_db)
        _exec_sql(
            client,
            settings,
            f'GRANT CONNECT ON DATABASE postgres TO "{builder}";',
        )
    except Exception:
        drop_build_db()
        raise
    logger.info("Created temporary database %s", build_db)

    try:
        old = client.containers.get(temp_container_name)
        old.remove(force=True, v=True)
    except docker.errors.NotFound:
        pass

    logger.info(
        "Starting Odoo container for base init (image=%s, modules=%s)",
        odoo_image,
        modules,
    )
    init_start = time.monotonic()

    volumes = {}
    odoo_conf = _resolve_instance_conf("odoo.conf", team.data_dir)
    if odoo_conf.exists():
        volumes[str(odoo_conf)] = {"bind": "/etc/odoo/odoo.conf", "mode": "ro"}

    temp_container = None
    try:
        temp_container = client.containers.run(
            odoo_image,
            name=temp_container_name,
            detach=True,
            network=ensure_team_network(client, settings, team),
            **default_env_limits(),
            environment={
                "HOST": settings.shared_db_container,
                "USER": builder,
                "PASSWORD": builder_password,
            },
            volumes=volumes,
            # Odoo 19 made --without-demo a boolean; "=all" (the pre-19 module
            # list) still disables demo there but logs a deprecation warning,
            # while bare/boolean forms don't exist before 19. The flag stays
            # explicit on 19+ too, so the instance odoo.conf cannot turn demo
            # data on in a template.
            command=(
                f"odoo -d {build_db} -i {modules} --stop-after-init "
                + (
                    "--without-demo=True"
                    if (major_from_image_reference(odoo_image) or 0) >= 19
                    else "--without-demo=all"
                )
            ),
            labels={settings.managed_label: "true"},
        )

        exit_info = temp_container.wait(timeout=600)
        init_elapsed = time.monotonic() - init_start
        exit_code = exit_info.get("StatusCode", -1)

        if exit_code != 0:
            logs = temp_container.logs(tail=50).decode("utf-8", errors="replace")
            raise ExternalCommandError(
                "odoo --stop-after-init",
                exit_code,
                f"Odoo init failed after {init_elapsed:.1f}s.\nLast logs:\n{logs}",
            )

        logger.info("Odoo init completed in %.1fs", init_elapsed)

        os.makedirs(os.path.dirname(template_sql_path), exist_ok=True)

        db_container = client.containers.get(settings.shared_db_container)
        # Dump as the builder and omit owners so the restricted loader can
        # restore the SQL after the one-off builder role has been dropped.
        dump_cmd = ["pg_dump", "-U", builder, "-Fp", "--no-owner", build_db]
        _stream_exec_to_file(
            client, db_container, dump_cmd, template_sql_path, tool="pg_dump"
        )

        logger.info("Dump saved to %s", template_sql_path)

        if os.path.exists(template_filestore_path):
            shutil.rmtree(template_filestore_path)
        os.makedirs(template_filestore_path, exist_ok=True)

        odoo_data_container_path = "/var/lib/odoo/.local/share/Odoo"
        try:
            src_fs_prefix = f"Odoo/filestore/{build_db}/"
            extracted = _extract_archive_from_container(
                temp_container,
                odoo_data_container_path,
                template_filestore_path,
                src_fs_prefix,
            )
            logger.info(
                "Filestore extracted to %s (%d files)",
                template_filestore_path,
                extracted,
            )

        except docker.errors.NotFound:
            logger.info(
                "Odoo did not create data dir during init (normal for --stop-after-init). "
                "The template filestore at %s is empty; environments will start with an empty filestore.",
                template_filestore_path,
            )

        odoo_uid_gid = get_odoo_uid_gid(client, odoo_image)
        uid_str, gid_str = odoo_uid_gid.split(":")
        uid, gid = int(uid_str), int(gid_str)
        chown_recursive(template_filestore_path, uid, gid, client, odoo_image)
    finally:
        # Best-effort teardown on every exit, including a wait() timeout or an
        # unexpected extraction/chown failure: the builder and the build DB
        # are per-run scratch, and leaving them behind wastes disk until the
        # next init run cleans them up. force=True because after a wait()
        # timeout the container may still be running.
        if temp_container is not None:
            with contextlib.suppress(Exception):
                temp_container.remove(v=True, force=True)
        with contextlib.suppress(Exception):
            drop_build_db()
    logger.info("Temporary container removed and database dropped")


def _utc_now_iso() -> str:
    import datetime

    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _commit_provenance(branch: str, repo_path: str) -> dict[str, str]:
    """Which code a template's database was snapshotted from.

    A template DB is a snapshot of *branch* at a moment in time; without that
    anchor nothing can tell a later environment whether its checkout predates
    the data it was handed. Recorded best-effort — a missing checkout only means
    the lineage check is skipped later (see git_analysis.template_lineage).
    """
    from oduflow.git_ops import is_git_repository, rev_parse

    provenance: dict[str, str] = {"snapshot_at": _utc_now_iso()}
    if branch:
        provenance["source_branch"] = branch
    if is_git_repository(repo_path):
        try:
            provenance["source_commit"] = rev_parse(repo_path)
        except (ExternalCommandError, OSError) as exc:
            logger.debug(
                "No snapshot commit for template source %s: %s", repo_path, exc
            )
    return provenance


def _code_provenance(
    team: TeamSettings, env_name: str, labels: dict[str, Any]
) -> dict[str, str]:
    """Provenance of an environment's checkout, read from its container labels."""
    from oduflow.naming import get_repo_path

    repo_path = labels.get("oduflow.local_path", "") or get_repo_path(
        env_name, team.workspaces_dir
    )
    return _commit_provenance(labels.get("oduflow.git_branch", ""), repo_path)


def _source_env_metadata(settings: Settings, labels: dict[str, Any]) -> dict[str, Any]:
    """Template metadata describing the source environment's code origin.

    A live-mounted environment (``oduflow.local_path`` label) has no repo URL;
    record the path instead so create-from-template can re-establish the
    live-mount when allow_local_path is enabled.
    """
    metadata: dict[str, object] = {"odoo_image": labels.get(settings.image_label, "")}
    live_path = labels.get("oduflow.local_path", "")
    if live_path:
        metadata["local_path"] = live_path
        metadata["repo_url"] = ""
    else:
        metadata["repo_url"] = labels.get(settings.repo_label, "")
    metadata["git_user"] = labels.get("oduflow.git_user", "")
    raw_extras = labels.get("oduflow.extra_addons", "")
    if raw_extras:
        try:
            parsed = json.loads(raw_extras)
            metadata["extra_addons"] = _normalize_extra_addons(parsed)
        except (json.JSONDecodeError, TypeError):
            pass
    raw_auto = labels.get("oduflow.auto_install_modules", "")
    if raw_auto:
        metadata["auto_install_modules"] = raw_auto
    raw_env = labels.get("oduflow.env_vars", "")
    if raw_env:
        try:
            env_vars = normalize_env_vars(json.loads(raw_env))
        except (json.JSONDecodeError, TypeError, ValueError) as exc:
            logger.warning("Could not record env vars on the template: %s", exc)
        else:
            if env_vars:
                metadata["env_vars"] = env_vars
    return metadata


def _snapshot_filestore(
    source: str, dest: str, *, link_dests: list[str]
) -> list[str] | None:
    """Materialise *source* at *dest*, reusing files from *link_dests*.

    *source* is the environment's merged filestore (for an overlay env, the
    fuse-overlayfs mount: template baseline plus the environment's own upper
    deltas, whiteouts already applied). Copying it wholesale copies the entire
    baseline again, which is almost always the bulk of the data and almost
    always unchanged.

    Each ``--link-dest`` directory lets rsync hardlink instead of copy any file
    that already matches there, so only the environment's actual deltas hit the
    disk. Sharing inodes is safe here: Odoo filestore entries are content
    addressed (the name is the checksum) and never rewritten in place, and the
    baseline being linked against is replaced by this snapshot moments later —
    ``rmtree`` only drops one name, the inode survives through the new link.

    Returns the paths rsync transferred, relative to *dest*, or None when the
    whole tree was copied (in which case every file needs its ownership fixed).
    """
    if os.path.exists(dest):
        shutil.rmtree(dest)

    def _full_copy(reason: str) -> None:
        # Never silent: falling back here costs exactly the full-size copy this
        # function exists to avoid, so it must be visible in the logs.
        logger.warning("Filestore snapshot fell back to a full copy: %s", reason)
        copy_tenant_tree(source, dest)

    if not shutil.which("rsync"):
        _full_copy("rsync not found on PATH")
        return None

    # -a keeps a symbolic link as a link (the copies made from a template do
    # too, see copy_tenant_tree). Device nodes, FIFOs and sockets are left out:
    # an Odoo filestore has none, and as root rsync would recreate a device
    # node a tenant made in its container on the host.
    cmd = [
        "rsync",
        "-a",
        "--no-devices",
        "--no-specials",
        "--delete",
        "--out-format=%n",
    ]
    for link_dest in link_dests:
        if os.path.isdir(link_dest):
            # Relative paths would be resolved against dest, not the cwd.
            cmd.append(f"--link-dest={os.path.abspath(link_dest)}")
    cmd += [source.rstrip("/") + "/", dest.rstrip("/") + "/"]

    os.makedirs(dest, exist_ok=True)
    result = subprocess.run(cmd, capture_output=True)
    if result.returncode == 24:
        # "Some files vanished before they could be transferred": routine on a
        # live source (a running production unlinks attachments), and rsync has
        # still copied everything else. Falling back to a full copy of a tree
        # that is changing underneath would only fail the same way, later.
        logger.warning(
            "Filestore snapshot: some source files vanished during rsync; "
            "continuing without them"
        )
    elif result.returncode != 0:
        shutil.rmtree(dest, ignore_errors=True)
        _full_copy(
            f"rsync exited {result.returncode}: "
            f"{result.stderr.decode('utf-8', errors='replace').strip()}"
        )
        return None

    return [
        line
        for line in result.stdout.decode("utf-8", errors="replace").splitlines()
        if line and not line.startswith("deleting ")
    ]


def _baselines_owned_by(link_dests: list[str], uid: int, gid: int) -> bool:
    """Whether the linkable baselines already carry the target ownership.

    A hardlinked file keeps whatever ownership the publish that created it gave
    it, so chowning only the transferred files is complete only while that
    ownership still matches. It stops matching when a team moves to an Odoo
    image with a different uid — rare, but then the whole tree has to be walked
    or the old files would keep the previous uid forever.

    Checking each baseline's root is enough: a mismatch forces the full walk,
    which leaves root and contents consistent again.
    """
    for path in link_dests:
        if not os.path.isdir(path):
            continue
        info = os.stat(path)
        if info.st_uid != uid or info.st_gid != gid:
            logger.info(
                "Baseline %s is owned by %d:%d, not %d:%d; chowning the whole "
                "template filestore",
                path,
                info.st_uid,
                info.st_gid,
                uid,
                gid,
            )
            return False
    return True


def _chown_filestore(
    root: str,
    rel_paths: list[str] | None,
    uid: int,
    gid: int,
    client: DockerClient,
    image: str,
) -> None:
    """Give *root* to *uid*:*gid*, touching only *rel_paths* when they are known.

    Files hardlinked from the previous baseline already carry the right
    ownership — they are the very inodes a previous publish chowned — so only
    the files rsync actually transferred need fixing. With *rel_paths* None
    (full copy fallback) the whole tree is walked as before.
    """
    if rel_paths is None:
        chown_recursive(root, uid, gid, client, image)
        return
    try:
        os.chown(root, uid, gid)
        for rel in rel_paths:
            target = os.path.join(root, rel)
            if _is_within_directory(root, target) and os.path.lexists(target):
                # A link pointing back into the tree is given away as a link.
                os.chown(target, uid, gid, follow_symlinks=False)
    except PermissionError:
        # macOS and other non-root hosts: fall back to the container-based chown.
        chown_recursive(root, uid, gid, client, image)


def _check_template_publish_allowed(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    tpl_db: str,
    *,
    overwrite: bool,
) -> None:
    """Gate a publish into *template_name*.

    Never silently clobber an existing template: publishing over one is a
    deliberate re-baseline, so it must be requested explicitly (overwrite=True).
    Republishing replaces the template (no net growth), so only a brand-new
    template database is charged against the team's quota.
    """
    team.check_template_identity(template_name)
    tpl_db_exists = _db_exists(client, settings, tpl_db)
    if not overwrite and (
        os.path.exists(team.get_template_dir(template_name)) or tpl_db_exists
    ):
        raise ConflictError(
            f"Template '{template_name}' already exists. Choose a new name "
            f"(or pass overwrite=True to re-baseline it)."
        )
    if not tpl_db_exists:
        check_db_quota(client, settings, team)


@contextlib.contextmanager
def _publishing_template(
    client: DockerClient,
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    source_db: str,
    *,
    role: str,
    container_name: str | None = None,
) -> Iterator[str]:
    """Stage a dump, replace the database and guard the matching filestore.

    A failed pg_dump has no effect on a previous publication. Once restoration
    begins, keep the template unavailable until the caller has installed the
    corresponding filestore and metadata, including on a first publication.
    """
    template_dir = team.get_template_dir(template_name)
    created = not os.path.isdir(template_dir)
    os.makedirs(template_dir, exist_ok=True)
    dump_path = os.path.join(template_dir, "dump.pgdump")
    marker = _incomplete_template(team, template_name)
    publishing = marker.parent / ".publishing"
    replacing = restored = False
    try:
        logger.info("Dumping database %s as %s", source_db, role)
        with _staged_db_dump(
            client,
            settings,
            team,
            source_db,
            dump_path,
            role=role,
            container_name=container_name,
        ) as staged_dump:
            # The staged file is installed only after PostgreSQL accepts it.
            publishing.touch()
            replacing = True
            marker.touch()
            reload_template(
                settings,
                team,
                template_name=template_name,
                dump_path=staged_dump,
                persist_dump=False,
            )
            restored = True
        _remove_legacy_dumps(template_dir)
        yield dump_path
        marker.unlink(missing_ok=True)
    except BaseException:
        # A failed restore can itself leave a database behind. Only remove a
        # new directory (and its guard) when there cannot be a database to use.
        discard = created and not replacing
        if created and replacing and not restored:
            try:
                discard = not _db_exists(
                    client, settings, get_template_db_name(template_name, team.team_id)
                )
            except Exception:
                logger.exception(
                    "Could not verify cleanup of template %s", template_name
                )
        if discard:
            shutil.rmtree(template_dir, ignore_errors=True)
        elif replacing:
            with contextlib.suppress(OSError):
                os.remove(team.get_template_metadata_path(template_name))
            logger.warning(
                "Template %s is incomplete after a failed publish. Republish it before use.",
                template_name,
            )
        raise
    finally:
        if replacing:
            publishing.unlink(missing_ok=True)


def _remove_legacy_dumps(template_dir: str) -> None:
    """Drop the dump formats an older template may carry next to ``dump.pgdump``.

    A publish always produces an uncompressed custom-format archive; the
    previous dump is only removed once the new one has been installed.
    """
    for old_name in ("dump.sql", "dump.sql.gz", "dump.pgdump.gz"):
        old_path = os.path.join(template_dir, old_name)
        if os.path.isfile(old_path):
            os.remove(old_path)
            logger.info("Removed old dump %s", old_path)


def _odoo_uid_gid(client: DockerClient, image: str) -> tuple[int, int]:
    uid_str, gid_str = get_odoo_uid_gid(client, image).split(":")
    return int(uid_str), int(gid_str)


def _install_filestore_snapshot(
    client: DockerClient,
    snapshot_dir: str,
    template_filestore_path: str,
    *,
    transferred: list[str] | None,
    link_dests: list[str],
    uid: int,
    gid: int,
    image: str,
    source_label: str,
) -> None:
    """Make *snapshot_dir* the template's filestore baseline, owned by Odoo.

    Runs while the template's overlay consumers are unmounted (inside
    ``env_ops.remount_template_overlays``): this is where the lower layer is
    swapped.
    """
    target = pathlib.Path(os.path.normpath(template_filestore_path))
    target.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix=".snapshot-", dir=target.parent) as stage:
        incoming = os.path.join(stage, "filestore")
        try:
            os.rename(snapshot_dir, incoming)
        except OSError:
            # Slow path across filesystems: finish copying before cutover.
            copy_tenant_tree(snapshot_dir, incoming)
        _chown_filestore(
            incoming,
            transferred if _baselines_owned_by(link_dests, uid, gid) else None,
            uid,
            gid,
            client,
            image,
        )
        previous = target.parent / (".previous-" + uuid.uuid4().hex)
        if target.exists():
            os.replace(target, previous)
        try:
            os.replace(incoming, target)
        except BaseException:
            if previous.exists():
                os.replace(previous, target)
            raise
        if previous.exists():
            shutil.rmtree(previous, ignore_errors=True)
    logger.info("Template filestore replaced from %s", source_label)


def _finalize_template_metadata(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    metadata: dict[str, Any],
) -> dict[str, Any]:
    """Decide the overlay mode from the new baseline's size and persist metadata."""
    from oduflow import template_import
    from oduflow.docker_ops import env_ops

    # Publishing from an environment or a production rebuilds metadata from that
    # source, so an S3 lineage does not survive it — the data no longer comes
    # from the bucket. Release the secret Oduflow stored for it rather than
    # leaving it in the team's secret store with nothing referencing it.
    if "source_secret_key" not in metadata:
        template_import.delete_managed_secret(
            team, template_import._load_carried_metadata(team, template_name)
        )

    template_filestore_path = team.get_template_filestore_path(template_name)
    fs_size = (
        env_ops._dir_size_mb(template_filestore_path)
        if os.path.isdir(template_filestore_path)
        else 0.0
    )
    metadata["use_overlay"] = fs_size >= settings.overlay_threshold_mb
    metadata = _update_template_sizes(team, settings, template_name, metadata)
    logger.info(
        "Template metadata saved (use_overlay=%s, filestore=%.0f MB)",
        metadata["use_overlay"],
        fs_size,
    )
    return metadata


def _incomplete_template(team: TeamSettings, name: str) -> pathlib.Path:
    return pathlib.Path(team.get_template_dir(name), ".incomplete")


def require_template_ready(team: TeamSettings, template_name: str) -> None:
    if _incomplete_template(
        team, template_name
    ).exists() or template_publication_pending(team, template_name):
        raise PrerequisiteNotMetError(
            f"Template '{template_name}' has an incomplete load. Reload it before cloning."
        )


def template_is_ready(
    settings: Settings, team: TeamSettings, template_name: str
) -> bool:
    """Whether *template_name* is a complete, usable template.

    Metadata is the last artefact a publish writes and the template database is
    what environments are cloned from, so both must exist. A bare template
    directory is not enough: a publish that failed halfway can leave one behind,
    and a stale database can outlive its directory.
    """
    if (
        template_publication_pending(team, template_name)
        or _incomplete_template(team, template_name).exists()
    ):
        return False
    if not os.path.isfile(team.get_template_metadata_path(template_name)):
        return False
    tpl_db = get_template_db_name(template_name, team.team_id)
    return _db_exists(get_client(), settings, tpl_db)


def publish_env_as_template(
    settings: Settings,
    team: TeamSettings,
    env_name: str,
    template_name: str,
    *,
    reset_env_changes: bool = False,
    overwrite: bool = False,
) -> dict[str, object]:
    from oduflow import template_generations
    from oduflow.docker_ops import env_ops
    from oduflow.naming import get_db_name, get_filestore_paths, get_resource_name

    client = get_client()
    tpl_db = get_template_db_name(template_name, team.team_id)
    env_db = get_db_name(env_name, team.team_id)

    if not _db_exists(client, settings, env_db):
        raise NotFoundError(
            f"Database '{env_db}' for environment '{env_name}' not found."
        )
    _check_template_publish_allowed(
        client, settings, team, template_name, tpl_db, overwrite=overwrite
    )
    _wait_pg_ready(client, settings)
    # The environment's own role dumps it, never the superuser; an
    # environment without one is refused before anything is touched.
    dump_role = scoped_dump_role(client, settings, team, env_name)

    env_paths = get_filestore_paths(env_name, team.workspaces_dir)
    branch_merged = env_paths["merged"]
    template_filestore_path = team.get_template_filestore_path(template_name)
    source_container = get_resource_name(
        env_name, "odoo", settings.prefix, team.team_id
    )
    sc = client.containers.get(source_container)
    source_image = sc.image.tags[0] if sc.image.tags else "odoo:19.0"
    source_template = sc.labels.get("oduflow.template", "") or ""
    env_ops.ensure_overlay_mounted(
        client, settings, team, env_name, sc.labels, source_image
    )
    mount_state = env_ops.overlay_mount_state(branch_merged)
    if (
        mount_state == env_ops.MOUNT_STALE
        or not os.path.isdir(branch_merged)
        or (os.path.isdir(env_paths["upper"]) and mount_state != env_ops.MOUNT_ALIVE)
    ):
        raise PrerequisiteNotMetError("Source filestore is missing or unavailable.")
    # Only a re-baseline can replace this source's lower layer. Publishing
    # under another name must leave both its upper and its pin intact.
    source_is_overlay = (
        mount_state == env_ops.MOUNT_ALIVE and source_template == template_name
    )
    source_was_running = sc.status == "running"
    with contextlib.ExitStack() as cleanup:
        if source_is_overlay and source_was_running:
            sc.stop(timeout=30)

            def restart_source() -> None:
                env_ops.ensure_overlay_mounted(
                    client, settings, team, env_name, sc.labels, source_image
                )
                sc.start()

            cleanup.callback(restart_source)
        dump_path = cleanup.enter_context(
            _publishing_template(
                client, settings, team, template_name, env_db, role=dump_role
            )
        )

        # Snapshot the source env's merged filestore while it is still mounted.
        # Link against the baseline the env is currently mounted on (where
        # nearly every file matches) and against the template being published
        # into, which differ when an env from one template is published under a
        # new name. An env created without a template carries the literal
        # "none" label (env_ops._env_labels), which is a sentinel, not a
        # template to link against.
        candidates = (
            source_template if source_template != "none" else "",
            template_name,
        )
        link_dests = [
            team.get_template_filestore_path(name)
            for name in dict.fromkeys(filter(None, candidates))
        ]
        snapshot_dir: str | None = None
        transferred: list[str] | None = None
        if os.path.isdir(branch_merged):
            snapshot_dir = branch_merged + "_snapshot"
            transferred = _snapshot_filestore(
                branch_merged, snapshot_dir, link_dests=link_dests
            )
            logger.info("Snapshot of filestore created for env %s", env_name)
        else:
            raise PrerequisiteNotMetError("Source filestore became unavailable.")

        # Resolved before the remount block: a cache miss runs (and may pull) the
        # image, which must not extend the time dependent envs are unmounted.
        uid, gid = _odoo_uid_gid(client, source_image)

        try:
            with env_ops.remount_template_overlays(
                client,
                settings,
                team,
                template_name,
                reset_upper=reset_env_changes,
                exclude_envs=(env_name,),
            ) as remount:
                if remount.failures:
                    raise ConflictError(
                        f"Could not unmount all overlays for template {template_name!r}."
                    )
                # Unmount the source overlay (after snapshot) so its lower can
                # change.
                if source_is_overlay:
                    env_ops._unmount_filestore(env_name, team)
                    env_ops._require_unmounted(branch_merged)

                if snapshot_dir and os.path.isdir(snapshot_dir):
                    _install_filestore_snapshot(
                        client,
                        snapshot_dir,
                        template_filestore_path,
                        transferred=transferred,
                        link_dests=link_dests,
                        uid=uid,
                        gid=gid,
                        image=source_image,
                        source_label=f"env {env_name}",
                    )

                # Remount the source overlay against the new lower (always
                # reset) + restart.
                if source_is_overlay:
                    # Its merged view is now the template's filestore, so a
                    # retained generation a sync pinned it to no longer applies.
                    template_generations.unpin(team, env_name)
                    for key in ("upper", "work"):
                        d = env_paths[key]
                        if os.path.isdir(d):
                            shutil.rmtree(d)
                            os.makedirs(d, mode=0o777, exist_ok=True)
                    env_ops._mount_filestore(
                        client,
                        settings,
                        team,
                        env_name,
                        get_db_name(env_name, team.team_id),
                        source_image,
                        {},
                        template_name=template_name,
                        force_overlay=True,
                    )

        finally:
            # A snapshot that never made it into place is a full-size orphan
            # next to the environment's filestore.
            if snapshot_dir and os.path.isdir(snapshot_dir):
                shutil.rmtree(snapshot_dir, ignore_errors=True)
        if source_is_overlay:
            # The generation the source was pinned to may be unreferenced now.
            template_generations.collect_best_effort(team)

        # Save template metadata from source environment. `source_container` is
        # the team-scoped container name computed above — a hand-built
        # pre-migration name here used to miss the container and silently drop
        # the metadata (env_vars, repo_url, odoo_image, ...) from every
        # published template.
        metadata: dict[str, Any] = {}
        try:
            pc = client.containers.get(source_container)
            metadata = _source_env_metadata(settings, pc.labels)
            metadata.update(_code_provenance(team, env_name, pc.labels))
        except docker.errors.NotFound:
            metadata = {"snapshot_at": _utc_now_iso()}
        _finalize_template_metadata(settings, team, template_name, metadata)

    return {
        "status": "promoted",
        "env_name": env_name,
        "dump": dump_path,
        "filestore": template_filestore_path,
        "template_db": tpl_db,
        "affected_envs": remount.affected,
        "remount_failures": remount.failures,
        "pinned_envs": remount.pinned,
        "reset_env_changes": reset_env_changes,
    }


def publish_production_as_template(
    settings: Settings,
    team: TeamSettings,
    prod_name: str,
    template_name: str,
    *,
    reset_env_changes: bool = False,
    overwrite: bool = False,
) -> dict[str, object]:
    """Publish a production's database and filestore as a dev template.

    The reverse of seeding a production from a template: the production DB is
    dumped out of the dedicated production cluster and restored into the dev
    cluster as the template database, and the production's plain filestore
    directory becomes the template's lower layer.

    The production keeps running throughout — ``pg_dump`` takes a consistent
    snapshot without stopping it, the same tradeoff ``backup_ops`` already makes
    for scheduled production snapshots.

    This layer deliberately does NOT consult the production's
    ``allow_copy_to_dev_mcp`` flag: that flag gates agent-initiated copies at
    the MCP tool layer only, and the dashboard calls straight in here.
    """
    # production_ops imports this module at import time, so importing it (and
    # the registry, which it owns) back at module level would be a cycle.
    from oduflow import production_registry
    from oduflow.docker_ops import env_ops, production_ops
    from oduflow.naming import get_repo_path, prod_env_name

    client = get_client()
    record = production_registry.get_production(team, prod_name)
    tpl_db = get_template_db_name(template_name, team.team_id)
    prod_db = production_ops.prod_db_name(team, prod_name)

    try:
        client.containers.get(settings.prod_db_container)
    except docker.errors.NotFound:
        raise PrerequisiteNotMetError(
            f"Production PostgreSQL container '{settings.prod_db_container}' "
            "not found. Production hosting is not initialized on this host."
        ) from None
    if not _db_exists(
        client, settings, prod_db, container_name=settings.prod_db_container
    ):
        raise NotFoundError(
            f"Database '{prod_db}' for production '{prod_name}' not found in "
            f"the production cluster."
        )
    # create_production always makes this directory; its absence means the
    # production is broken, not that it has no attachments — a template without
    # (or with a stale) filestore must not be reported as a successful copy.
    prod_filestore = production_ops.prod_filestore_dir(team, prod_name)
    if not os.path.isdir(prod_filestore):
        raise PrerequisiteNotMetError(
            f"Filestore directory of production '{prod_name}' not found at "
            f"{prod_filestore}."
        )
    _check_template_publish_allowed(
        client, settings, team, template_name, tpl_db, overwrite=overwrite
    )
    _wait_pg_ready(client, settings)
    _wait_pg_ready(client, settings, container_name=settings.prod_db_container)
    # The production's own role dumps it, never the production cluster's
    # superuser.
    dump_role = scoped_dump_role(
        client,
        settings,
        team,
        prod_env_name(prod_name),
        container_name=settings.prod_db_container,
    )

    with _publishing_template(
        client,
        settings,
        team,
        template_name,
        prod_db,
        role=dump_role,
        container_name=settings.prod_db_container,
    ) as dump_path:
        # A production filestore is a plain directory (never an overlay), so
        # there is no source overlay to unmount and remount here — only the
        # template's own consumers need the swap protection.
        template_filestore_path = team.get_template_filestore_path(template_name)
        link_dests = [template_filestore_path]
        snapshot_dir = prod_filestore.rstrip("/") + "_snapshot"
        transferred = _snapshot_filestore(
            prod_filestore, snapshot_dir, link_dests=link_dests
        )
        logger.info("Snapshot of filestore created for production %s", prod_name)

        odoo_image = record.get("odoo_image", "")
        source_image = odoo_image or "odoo:19.0"
        uid, gid = _odoo_uid_gid(client, source_image)

        try:
            with env_ops.remount_template_overlays(
                client,
                settings,
                team,
                template_name,
                reset_upper=reset_env_changes,
            ) as remount:
                if remount.failures:
                    raise ConflictError(
                        f"Could not unmount all overlays for template {template_name!r}."
                    )
                if snapshot_dir and os.path.isdir(snapshot_dir):
                    _install_filestore_snapshot(
                        client,
                        snapshot_dir,
                        template_filestore_path,
                        transferred=transferred,
                        link_dests=link_dests,
                        uid=uid,
                        gid=gid,
                        image=source_image,
                        source_label=f"production {prod_name}",
                    )
        finally:
            if snapshot_dir and os.path.isdir(snapshot_dir):
                shutil.rmtree(snapshot_dir, ignore_errors=True)

        # A production carries no oduflow.* code labels: repo, image, git user
        # and extra addons come from the registry record, the commit from the
        # production checkout. source_production marks the template as
        # production-derived for everything downstream.
        metadata: dict[str, Any] = {
            "odoo_image": odoo_image,
            "repo_url": record.get("repo_url", ""),
            "git_user": record.get("git_user", ""),
            "source_production": prod_name,
        }
        extras = _normalize_extra_addons(record.get("extra_addons") or {})
        if extras:
            metadata["extra_addons"] = extras
        metadata.update(
            _commit_provenance(
                record.get("branch", ""),
                get_repo_path(prod_env_name(prod_name), team.workspaces_dir),
            )
        )
        _finalize_template_metadata(settings, team, template_name, metadata)

    return {
        "status": "promoted",
        "prod_name": prod_name,
        "dump": dump_path,
        "filestore": template_filestore_path,
        "template_db": tpl_db,
        "affected_envs": remount.affected,
        "remount_failures": remount.failures,
        "pinned_envs": remount.pinned,
        "reset_env_changes": reset_env_changes,
    }


def refresh_template(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    *,
    reset_env_changes: bool = False,
) -> dict[str, object]:
    """Re-apply a template's current on-disk filestore to live overlay envs.

    Non-destructive by default: each affected environment is unmounted and
    remounted against the template's current lower layer while keeping its
    ``upper`` deltas. Pass ``reset_env_changes=True`` to discard those deltas
    and reset every affected environment to the template baseline.

    Useful after the template filestore was changed on disk, or to re-sync an
    environment that was busy/skipped during an import or save.
    """
    from oduflow.docker_ops import env_ops

    client = get_client()
    tpl_db = get_template_db_name(template_name, team.team_id)

    with env_ops.remount_template_overlays(
        client,
        settings,
        team,
        template_name,
        reset_upper=reset_env_changes,
    ) as remount:
        # The unmount→remount cycle performed by the context manager is itself
        # the operation; nothing to mutate here.
        pass

    return {
        "status": "refreshed",
        "template_name": template_name,
        "template_db": tpl_db,
        "affected_envs": remount.affected,
        "remount_failures": remount.failures,
        "pinned_envs": remount.pinned,
        "reset_env_changes": reset_env_changes,
    }


def attach_filestore(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    source: str,
    *,
    reset_env_changes: bool = False,
    strip_prefix: str = "auto",
    lock: Callable[[], contextlib.AbstractContextManager[Any]] | None = None,
) -> dict[str, object]:
    """Attach or replace a template filestore from a directory, rsync source, or archive.

    ``lock``, when given, is entered only around the remount-and-swap window —
    never around staging. Staging pulls the source into place (an rsync of a
    multi-gigabyte filestore, or unpacking an archive) and touches nothing but
    a private staging directory, so the caller's team lock has no reason to
    cover it; only replacing the lower layer under live overlays does. The
    caller keeps a template-scoped lock for the whole call, which is what stops
    a second attach or an import from racing on this same template.
    """
    from oduflow.docker_ops import env_ops

    validate_template_name(template_name)
    team.check_template_identity(template_name)
    client = get_client()
    tpl_dir = team.get_template_dir(template_name)
    tpl_db = get_template_db_name(template_name, team.team_id)
    if not os.path.isdir(tpl_dir) and not _db_exists(client, settings, tpl_db):
        raise NotFoundError(f"Template '{template_name}' not found.")
    os.makedirs(tpl_dir, exist_ok=True)

    staging_root = os.path.join(
        team.data_dir,
        ".attach_filestore",
        template_name.replace("/", "-"),
        str(time.time_ns()),
    )
    raw_dir = os.path.join(staging_root, "raw")
    prepared_dir = os.path.join(staging_root, "prepared")
    os.makedirs(raw_dir, exist_ok=True)
    os.makedirs(prepared_dir, exist_ok=True)

    try:
        try:
            file_count, detected_prefix, source_kind = _stage_filestore_source(
                source, raw_dir, prepared_dir, strip_prefix
            )
        except subprocess.CalledProcessError as exc:
            stderr = exc.stderr.decode("utf-8", errors="replace") if exc.stderr else ""
            stdout = exc.stdout.decode("utf-8", errors="replace") if exc.stdout else ""
            raise ExternalCommandError("rsync", exc.returncode, stderr or stdout)

        metadata_path = team.get_template_metadata_path(template_name)
        metadata: dict[str, object] = {}
        if os.path.isfile(metadata_path):
            try:
                with open(metadata_path) as f:
                    metadata = json.load(f)
            except (OSError, json.JSONDecodeError):
                metadata = {}

        target_filestore = team.get_template_filestore_path(template_name)
        previous_filestore = os.path.join(staging_root, "previous")
        # Staging is done; from here the template's lower layer changes under
        # live environments, which is exactly what the team lock exists for.
        swap_lock = lock() if lock is not None else contextlib.nullcontext()
        with (
            swap_lock,
            env_ops.remount_template_overlays(
                client,
                settings,
                team,
                template_name,
                reset_upper=reset_env_changes,
            ) as remount,
        ):
            if remount.failures:
                raise ConflictError(
                    f"Could not unmount all overlays for template {template_name!r}."
                )
            had_previous = os.path.exists(target_filestore)
            os.makedirs(os.path.dirname(target_filestore), exist_ok=True)
            if had_previous:
                # Keep the old lower layer until the prepared replacement is
                # installed. Removing it first turns an otherwise recoverable
                # rename error into a template with no filestore at all.
                os.replace(target_filestore, previous_filestore)
            if os.path.exists(target_filestore):
                shutil.rmtree(target_filestore, ignore_errors=True)
            try:
                os.replace(prepared_dir, target_filestore)
            except BaseException:
                if had_previous and os.path.exists(previous_filestore):
                    os.replace(previous_filestore, target_filestore)
                raise

            odoo_image = str(metadata.get("odoo_image") or "")
            if odoo_image:
                try:
                    uid_gid = get_odoo_uid_gid(client, odoo_image)
                    uid_str, gid_str = uid_gid.split(":")
                    chown_recursive(
                        target_filestore,
                        int(uid_str),
                        int(gid_str),
                        client,
                        odoo_image,
                    )
                    logger.info("Template filestore chowned to %s", uid_gid)
                except Exception as exc:  # noqa: BLE001 - chown is best-effort
                    logger.warning("Could not chown template filestore: %s", exc)

            if os.path.exists(previous_filestore):
                shutil.rmtree(previous_filestore, ignore_errors=True)

        metadata["includes_filestore"] = True
        metadata["use_overlay"] = None
        metadata = _update_template_sizes(team, settings, template_name, metadata)

        return {
            "status": "attached",
            "template_name": template_name,
            "source": source,
            "source_kind": source_kind,
            "strip_prefix": detected_prefix,
            "filestore": target_filestore,
            "filestore_files": file_count,
            "filestore_size_mb": metadata.get("filestore_size_mb", 0.0),
            "use_overlay": metadata.get("use_overlay"),
            "affected_envs": remount.affected,
            "remount_failures": remount.failures,
            "pinned_envs": remount.pinned,
            "reset_env_changes": reset_env_changes,
        }
    finally:
        shutil.rmtree(staging_root, ignore_errors=True)


def destroy_system(settings: Settings) -> dict[str, str]:
    client = get_client()
    logger.info("Destroying system")

    filters = {"label": [f"{settings.managed_label}=true"]}
    containers = client.containers.list(all=True, filters=filters)
    system_names = {settings.shared_db_container, settings.traefik_container}
    env_containers = [
        c
        for c in containers
        if c.name.startswith(settings.prefix)
        and c.labels.get(settings.branch_label)
        and c.name not in system_names
    ]
    svc_containers = [
        c
        for c in containers
        if c.name.startswith(settings.prefix)
        and c.labels.get("oduflow.service")
        and c.name not in system_names
    ]
    blocking = env_containers + svc_containers
    if blocking:
        names = [c.name for c in blocking]
        from oduflow.errors import ConflictError

        if svc_containers and not env_containers:
            raise ConflictError(
                f"Active environments/services exist: {', '.join(names)}. Delete them first."
            )
        elif env_containers and not svc_containers:
            raise ConflictError(
                f"Active environments exist: {', '.join(names)}. Delete them first."
            )
        else:
            raise ConflictError(
                f"Active environments/services exist: {', '.join(names)}. Delete them first."
            )

    # Productions carry neither a branch label nor oduflow.service, so they are
    # not among the containers enumerated above. Their data is precious, so
    # refuse to destroy while any exist — deletion must be explicit.
    from oduflow import production_registry

    active_prods = [
        f"{team.team_id}:{name}"
        for team in settings.teams.values()
        for name in production_registry.list_productions(team)
    ]
    # The registry is not authoritative for survivors: a failed
    # delete_production removes the record even when the container could not
    # be stopped/removed, so a live production may have no registry entry.
    # Its container name is still in the reserved prod- namespace
    # ({prefix}{team_id}-prod-{name}-...), which dev environments cannot
    # enter, so scan the managed containers independently.
    prod_prefixes = tuple(
        f"{settings.prefix}{team.team_id}-prod-" for team in settings.teams.values()
    )
    stray_prods = [
        c.name for c in containers if prod_prefixes and c.name.startswith(prod_prefixes)
    ]
    from oduflow.docker_ops.production_ops import TOMBSTONE_FILENAME

    for team in settings.teams.values():
        if service_database_credentials.list_names(team) or any(
            pathlib.Path(team.workspaces_dir).glob(f"prod-*/{TOMBSTONE_FILENAME}")
        ):
            from oduflow.errors import ConflictError

            raise ConflictError(
                "Retained production or service databases exist. Purge them explicitly before destroying the system."
            )
    if active_prods or stray_prods:
        from oduflow.errors import ConflictError

        raise ConflictError(
            "Active productions exist: "
            f"{', '.join(active_prods + stray_prods)}. "
            "Delete them first (delete_production)."
        )

    removed: list[str] = []

    # Per-team agent containers and their volumes. They must go before the
    # team networks (a running agent container keeps its network busy); destroy
    # is full teardown, so the home/workspace volumes go too.
    from oduflow.naming import (
        get_agent_container_name,
        get_agent_home_volume_name,
        get_agent_workspace_volume_name,
    )

    for team in settings.teams.values():
        agent_name = get_agent_container_name(team.team_id, settings.prefix)
        try:
            client.containers.get(agent_name).remove(force=True)
            removed.append(agent_name)
        except docker.errors.NotFound:
            pass
        for volume_name in (
            get_agent_home_volume_name(team.team_id, settings.prefix),
            get_agent_workspace_volume_name(team.team_id, settings.prefix),
        ):
            try:
                client.volumes.get(volume_name).remove()
                removed.append(volume_name)
            except docker.errors.NotFound:
                pass
            except docker.errors.APIError:
                logger.warning("Could not remove volume %s", volume_name)

    _destroy_traefik(client, settings, removed)

    # After the refusal checks and proxy removal, while the local bridge still
    # exists. Also clear stale rules if routing mode changed before teardown.
    from oduflow.self_update import in_container

    if not in_container():
        local_bridge = _local_bridge_gateway(client, settings.shared_network)
        if local_bridge is not None:
            bridge, gateway = local_bridge
            _ensure_iptables_accept(bridge, gateway, set(), settings.shared_network)

    try:
        db = client.containers.get(settings.shared_db_container)
        db.stop()
        db.remove(v=True)
        removed.append(settings.shared_db_container)
    except docker.errors.NotFound:
        pass

    try:
        vol = client.volumes.get(settings.shared_db_volume)
        vol.remove()
        removed.append(settings.shared_db_volume)
    except docker.errors.NotFound:
        pass

    # The catalog is gone, but its tablespaces live on a host bind mount.
    # Preserve them by rename on that filesystem; the next cluster needs
    # fresh team directories. A repeated destroy must leave old archives alone.
    tablespaces = pathlib.Path(_pg_tablespaces_host_dir(settings))
    archive = None
    for team in settings.teams.values():
        directory = tablespaces / f"team_{team.team_id}"
        if directory.is_dir():
            if archive is None:
                archive = tablespaces / f"destroyed-{uuid.uuid4().hex}"
                archive.mkdir(mode=0o700)
            directory.rename(archive / directory.name)

    # Production PostgreSQL container + volume. The prod tier persists even after
    # the last production is deleted (_prod_infra_required), and it is attached
    # to the shared network, so it must be removed here — both to free its data
    # volume and to release the network endpoint that would otherwise make the
    # shared-network removal below fail with an APIError.
    try:
        pdb = client.containers.get(settings.prod_db_container)
        pdb.stop()
        pdb.remove(v=True)
        removed.append(settings.prod_db_container)
    except docker.errors.NotFound:
        pass

    try:
        pvol = client.volumes.get(settings.prod_db_volume)
        pvol.remove()
        removed.append(settings.prod_db_volume)
    except docker.errors.NotFound:
        pass

    try:
        for extra_net in client.networks.list(
            filters={"label": f"{settings.managed_label}=true"}
        ):
            if extra_net.name == settings.shared_network:
                continue
            try:
                extra_net.remove()
                removed.append(extra_net.name)
            except docker.errors.APIError:
                logger.warning("Could not remove network %s", extra_net.name)
        try:
            if _traefik_endpoint_record_path(settings).exists():
                # Docker refuses to remove a network with endpoints. Release
                # only the endpoint Oduflow itself created, under the startup
                # lock.
                with _traefik_lock(pathlib.Path(settings.etc_dir) / "traefik-dynamic"):
                    _release_traefik_endpoint(client, settings)
        except OSError as exc:
            logger.warning("Could not use the Traefik endpoint record: %s", exc)
        net = client.networks.get(settings.shared_network)
        net.remove()
        removed.append(settings.shared_network)
    except docker.errors.NotFound:
        pass
    except docker.errors.APIError:
        # An endpoint still holds the network (e.g. an aux container we do not
        # manage). Log and finish rather than aborting a half-done teardown.
        logger.warning(
            "Could not remove shared network %s (active endpoints remain)",
            settings.shared_network,
        )

    logger.info("System destroyed, removed=%s", removed)
    result = {"status": "destroyed", "removed": ", ".join(removed)}
    if archive is not None:
        result["preserved_tablespaces"] = str(archive)
    return result


def import_template(
    settings: Settings,
    team: TeamSettings,
    source: str = "",
    master_pwd: str = "",
    db_name: str = "",
    template_name: str = "",
    without_filestore: bool = False,
    overwrite: bool = False,
    refresh: bool = False,
    s3_endpoint: str = "",
    s3_access_key: str = "",
    s3_secret_key: str = "",
    s3_region: str = "",
    lock: Callable[[], contextlib.AbstractContextManager[Any]] = contextlib.nullcontext,
    *,
    local_snapshot: str = "",
) -> dict[str, object]:
    """Import a template — the single door for external data, dispatched on
    the shape of ``source``:

    - ``http(s)://`` — a running Odoo's database manager API (``master_pwd``
      required): full ZIP backup or DB-only custom dump.
    - ``s3://bucket/prefix`` — raw ``dump.*`` + ``filestore/`` layout synced
      file-by-file (no master password); ``s3_*`` credential parameters
      apply only here. See :mod:`oduflow.template_import`.
    - a local directory with the same raw layout, or a single dump file
      (database-only import).
    - no source with ``refresh=True`` — the files already sit in the
      template directory (an external rsync/scp drop): reload the template
      DB from them and refresh metadata.

    ``overwrite`` (s3/local) incrementally re-syncs an existing template.
    """
    import urllib.request

    from oduflow import template_import
    from oduflow.url_safety import assert_allowed_url, safe_urlopen

    is_http = source.startswith(("http://", "https://"))
    if not is_http and master_pwd:
        raise PrerequisiteNotMetError(
            "master_pwd is only used for http(s) Odoo sources; leave it empty."
        )
    if refresh:
        if source:
            raise PrerequisiteNotMetError(
                "refresh=true reloads the template from its own files; "
                "do not pass a source."
            )
        with lock():
            return template_import.refresh_from_own_files(
                settings, team, template_name=template_name
            )
    if not source:
        raise PrerequisiteNotMetError(
            "source is required (http(s):// Odoo URL, s3://bucket/prefix, "
            "or a local path) unless refresh=true."
        )
    # The caller holds the template key throughout. Recovery can remount
    # existing environments even when this invocation requests a fresh import.
    if template_publication_pending(team, template_name):
        with lock():
            recover_template_publication(settings, team, template_name)
    if not overwrite:
        lock = contextlib.nullcontext
    if source.startswith("s3://"):
        # A key naming an archive is one object to unpack; anything else is a
        # prefix holding the raw layout.
        s3_import = (
            template_import.import_from_s3_archive
            if template_import.is_archive_key(source)
            else template_import.import_from_s3_prefix
        )
        return s3_import(
            settings,
            team,
            url=source,
            template_name=template_name,
            overwrite=overwrite,
            lock=lock,
            without_filestore=without_filestore,
            endpoint=s3_endpoint,
            access_key=s3_access_key,
            secret_key=s3_secret_key,
            region=s3_region,
        )
    if s3_endpoint or s3_access_key or s3_secret_key or s3_region:
        raise PrerequisiteNotMetError(
            "The s3_* parameters are only valid for s3:// sources."
        )
    if not is_http:
        if settings_module.TRANSPORT == "http":
            raise PrerequisiteNotMetError(
                "Local template paths require the local CLI or stdio MCP."
            )
        return template_import.import_from_local_path(
            settings,
            team,
            path=source,
            local_snapshot=local_snapshot,
            template_name=template_name,
            overwrite=overwrite,
            lock=lock,
            without_filestore=without_filestore,
        )
    if not master_pwd:
        raise PrerequisiteNotMetError(
            "master_pwd is required for http(s) Odoo sources."
        )
    if overwrite:
        raise PrerequisiteNotMetError(
            "overwrite is only valid for s3:// and local-path sources."
        )

    base = source.rstrip("/")
    team.check_template_identity(template_name)
    template_dir = team.get_template_dir(template_name)
    tpl_db = get_template_db_name(template_name, team.team_id)

    # SSRF guard: block loopback and the cloud metadata endpoint. Internal
    # RFC1918 hosts stay allowed (allow_private=True) because operator-managed
    # Odoo instances commonly live on a private LAN.
    # HTTP is allowed for operator-managed Odoo instances, although it sends the
    # master password without transport encryption.
    assert_allowed_url(base, require_https=False, allow_private=True)

    if not template_publication_pending(team, template_name) and os.path.exists(
        template_dir
    ):
        raise ConflictError(f"Template directory already exists: {template_dir}")
    client = get_client()
    prepare_template_import(client, settings, team, template_name)
    if os.path.exists(template_dir):
        raise ConflictError(f"Template directory already exists: {template_dir}")

    if _db_exists(client, settings, tpl_db):
        raise ConflictError(f"Template database already exists: {tpl_db}")

    # Gate on the DB quota before downloading a potentially huge backup.
    check_db_quota(client, settings, team)

    # 1. Resolve database name
    if not db_name:
        req = urllib.request.Request(
            f"{base}/web/database/list",
            data=json.dumps(
                {"jsonrpc": "2.0", "method": "call", "params": {}}
            ).encode(),
            headers={"Content-Type": "application/json"},
        )
        with safe_urlopen(req, timeout=30) as resp:
            listing = resp.read(1024 * 1024 + 1)
            if len(listing) > 1024 * 1024:
                raise PrerequisiteNotMetError("Database listing exceeds 1 MiB.")
            body = json.loads(listing)
        databases = body.get("result", [])
        if not databases:
            raise NotFoundError(f"No databases found on {base}")
        if len(databases) > 1:
            raise PrerequisiteNotMetError(
                f"Multiple databases found: {', '.join(databases)}. "
                f"Specify db_name explicitly."
            )
        db_name = databases[0]
        logger.info("Auto-detected database: %s", db_name)

    # 2. Download backup
    logger.info("Downloading backup from %s (db=%s)...", base, db_name)
    boundary = "----OduflowBoundary"
    backup_format = "dump" if without_filestore else "zip"
    parts = []
    for field_name, field_value in [
        ("master_pwd", master_pwd),
        ("name", db_name),
        ("backup_format", backup_format),
    ]:
        parts.append(
            f"--{boundary}\r\n"
            f'Content-Disposition: form-data; name="{field_name}"\r\n\r\n'
            f"{field_value}\r\n"
        )
    parts.append(f"--{boundary}--\r\n")
    multipart_body = "".join(parts).encode("utf-8")

    req = urllib.request.Request(
        f"{base}/web/database/backup",
        data=multipart_body,
        headers={"Content-Type": f"multipart/form-data; boundary={boundary}"},
        method="POST",
    )

    download_start = time.monotonic()
    os.makedirs(team.data_dir, exist_ok=True)
    # The per-template lock serializes pulls. Reclaim its own files from an
    # interrupted download after any pending publication has been recovered.
    key = _template_publication_dir(team, template_name).name
    staging = os.path.join(team.data_dir, f".http-template-{key}")
    shutil.rmtree(staging, ignore_errors=True)
    os.mkdir(staging, 0o700)
    tmp_backup = os.path.join(staging, f"backup.{backup_format}")
    manifest: dict[str, Any] = {}
    try:
        try:
            with safe_urlopen(req, timeout=600) as resp:
                content_type = resp.headers.get("Content-Type", "")
                if "zip" not in content_type and "octet" not in content_type:
                    raise ExternalCommandError(
                        "odoo backup",
                        -1,
                        "Unexpected response from Odoo. Check the URL and master password.",
                    )
                with open(tmp_backup, "wb") as f:
                    while True:
                        chunk = resp.read(1024 * 1024)
                        if not chunk:
                            break
                        f.write(chunk)
        except urllib.error.HTTPError as e:
            e.close()
            raise ExternalCommandError("odoo backup", e.code, f"HTTP {e.code}") from e

        download_elapsed = time.monotonic() - download_start
        backup_size_mb = os.path.getsize(tmp_backup) / (1024 * 1024)
        logger.info(
            "Backup downloaded in %.1fs (%.1f MB)", download_elapsed, backup_size_mb
        )

        staged_dump = os.path.join(
            staging, "dump.pgdump" if without_filestore else "dump.sql"
        )
        staged_fs = None
        if without_filestore:
            os.replace(tmp_backup, staged_dump)
        else:
            staged_fs = os.path.join(staging, "filestore")
            manifest = template_import.extract_odoo_backup_zip(
                tmp_backup, staged_dump, staged_fs
            )
            os.remove(tmp_backup)

        result = restore_import_database(
            settings, team, template_name, staged_dump, read_manifest=not manifest
        )
        if not manifest:
            manifest = result["manifest"]
        major = manifest.get("major_version", "")
        odoo_image = f"odoo:{major}" if major else ""
        live_fs = team.get_template_filestore_path(template_name)
        with publish_imported_template(
            client,
            settings,
            team,
            template_name,
            reload_db=True,
            dump=staged_dump,
            filestore=staged_fs,
        ) as remount:
            if odoo_image and staged_fs:
                template_import._chown_filestore(client, odoo_image, live_fs)
            includes_filestore = _filestore_present(live_fs)
            _update_template_sizes(
                team,
                settings,
                template_name,
                {
                    "odoo_image": odoo_image,
                    "repo_url": "",
                    "source_url": base,
                    "source_db": db_name,
                    "odoo_version": manifest.get("version", ""),
                    "pg_version": manifest.get("pg_version", ""),
                    "modules": manifest.get("modules", {}),
                    "includes_filestore": includes_filestore,
                    "snapshot_at": _utc_now_iso(),
                },
            )
    finally:
        if not template_publication_pending(team, template_name):
            shutil.rmtree(staging, ignore_errors=True)

    return {
        "status": "imported",
        "template_name": template_name,
        "source_url": base,
        "source_db": db_name,
        "odoo_image": odoo_image,
        "odoo_version": manifest.get("version", ""),
        "template_db": result["template_db"],
        "restore_seconds": result.get("restore_seconds", 0),
        "zip_size_mb": round(backup_size_mb, 1),
        "includes_filestore": includes_filestore,
        "affected_envs": remount.affected,
        "remount_failures": remount.failures,
        "pinned_envs": remount.pinned,
    }


def extract_filestore_tar(tar_path: str, dest_dir: str) -> int:
    """Extract a tar stream into ``dest_dir``.

    Members that would escape the destination (zip-slip) or are not regular
    files/dirs are skipped. Returns the number of files written.
    """
    os.makedirs(dest_dir, exist_ok=True)
    written = 0
    with tarfile.open(tar_path, "r:*") as tf:
        for member in tf:
            target = os.path.join(dest_dir, member.name)
            if not _is_within_directory(dest_dir, target):
                logger.warning(
                    "Skipping unsafe tar member outside filestore: %s", member.name
                )
                continue
            if member.isdir():
                os.makedirs(target, exist_ok=True)
            elif member.isfile():
                os.makedirs(os.path.dirname(target), exist_ok=True)
                src = tf.extractfile(member)
                if src is None:
                    continue
                with src, open(target, "wb") as dst:
                    shutil.copyfileobj(src, dst)
                written += 1
            # symlinks/devices/etc. are intentionally ignored — Odoo filestores
            # contain only regular files and directories.
    return written


def extract_filestore_chunk(tar_path: str, filestore_dir: str, chunk: str) -> int:
    """Atomically extract one filestore hash-dir tar (``<chunk>/...``) into
    ``filestore_dir``.

    The tar is unpacked into a temporary sibling directory first and the chunk
    is moved into place with a rename only once extraction completed, so a
    truncated/corrupt upload never leaves a half-extracted ``<chunk>/`` behind —
    resume (which treats a present chunk dir as complete) stays truthful.
    Returns the number of files written.
    """
    os.makedirs(filestore_dir, exist_ok=True)
    tmp_root = os.path.join(filestore_dir, f".incoming_{chunk}")
    if os.path.exists(tmp_root):
        shutil.rmtree(tmp_root)
    try:
        written = extract_filestore_tar(tar_path, tmp_root)
        extracted = os.path.join(tmp_root, chunk)
        if not os.path.isdir(extracted):
            raise ExternalCommandError(
                "import filestore",
                1,
                f"Archive does not contain the expected '{chunk}/' directory",
            )
        final = os.path.join(filestore_dir, chunk)
        if os.path.exists(final):
            shutil.rmtree(final)
        os.rename(extracted, final)
    finally:
        if os.path.exists(tmp_root):
            shutil.rmtree(tmp_root)
    return written


def extract_addon_dir(tar_path: str, addons_dir: str, name: str) -> int:
    """Atomically extract one addon-repo tar (``<name>/...``) into ``addons_dir``.

    Mirrors :func:`extract_filestore_chunk`: unpack into a temporary sibling,
    verify the expected top-level ``<name>/`` directory is present, then rename
    into place, so a truncated upload never leaves a half-extracted addon behind
    (resume treats a present addon dir as complete). Returns files written.
    """
    os.makedirs(addons_dir, exist_ok=True)
    tmp_root = os.path.join(addons_dir, f".incoming_{name}")
    if os.path.exists(tmp_root):
        shutil.rmtree(tmp_root)
    cleanup: str | None = tmp_root
    try:
        written = extract_filestore_tar(tar_path, tmp_root)
        entries = [e for e in os.listdir(tmp_root) if not e.startswith(".")]
        dirs = [e for e in entries if os.path.isdir(os.path.join(tmp_root, e))]
        # The client tars the repo directory (top-level "<repodir>/..."), so a
        # single top-level dir is the addon root; otherwise (a tar of the repo's
        # bare contents) tmp_root itself is the root. Either way it lands as
        # addons/<name>.
        if len(entries) == 1 and len(dirs) == 1:
            src = os.path.join(tmp_root, dirs[0])
        else:
            src = tmp_root
        final = os.path.join(addons_dir, name)
        if os.path.exists(final):
            shutil.rmtree(final)
        os.rename(src, final)
        if src == tmp_root:
            cleanup = None  # renamed away, nothing to clean
    finally:
        if cleanup and os.path.exists(cleanup):
            shutil.rmtree(cleanup)
    return written


def _wire_imported_addons(
    team: TeamSettings,
    staging_dir: str,
    major_version: str,
    *,
    addon_error_policy: str = "strict",
    addon_warnings: list[dict[str, str]] | None = None,
) -> dict[str, str]:
    """Turn staged Odoo.sh addons into Oduflow extra-addons repos.

    Reads ``addons.json`` (a list of ``{name, kind, branch, origin_url}``) from
    the staging dir. For each entry: ``kind == "remote"`` is cloned from its
    origin (updatable via update_extra_repo); everything else is seeded as a
    local (remote-less) repo from ``addons/<name>/``. A repo that already exists
    is reused only when the requested branch exists. Every declared addon must
    be usable in ``strict`` mode. ``best_effort`` uses a staged local fallback
    when possible and otherwise skips only the failing addon, recording every
    fallback or skip in ``addon_warnings``.
    """
    from oduflow import extra_addons

    if addon_error_policy not in {"strict", "best_effort"}:
        raise ValueError("addon_error_policy must be 'strict' or 'best_effort'.")
    best_effort = addon_error_policy == "best_effort"
    warnings = addon_warnings if addon_warnings is not None else []

    def record_warning(name: str, action: str, reason: str) -> None:
        warnings.append({"name": name, "action": action, "reason": reason})
        logger.warning(
            "Imported addon '%s': %s (%s)",
            name,
            action.replace("_", " "),
            reason,
        )

    manifest = os.path.join(staging_dir, "addons.json")
    if not os.path.isfile(manifest):
        return {}
    try:
        with open(manifest) as f:
            entries = json.load(f)
        if not isinstance(entries, list):
            raise PrerequisiteNotMetError(
                "The staged addons manifest must contain a JSON list."
            )
    except (OSError, ValueError):
        raise PrerequisiteNotMetError(
            "Could not read the staged addons manifest."
        ) from None

    addons_src = os.path.join(staging_dir, "addons")
    wired: dict[str, str] = {}
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        kind = str(entry.get("kind") or "local").strip()
        branch = str(entry.get("branch") or "").strip()
        if branch in ("", "HEAD"):
            branch = major_version or "import"
        origin_url = str(entry.get("origin_url") or "").strip()
        repo_path = os.path.join(team.shared_repos_dir, name)

        # Already registered (e.g. a re-run, or the user added it manually):
        # reference it only if the requested branch is genuinely available.
        # A registered repo downloads branches on demand, so fetch it if absent.
        if os.path.isdir(repo_path):
            try:
                extra_addons.ensure_branch_revision(team, name, branch)
            except Exception as exc:
                if not best_effort:
                    raise
                record_warning(name, "skipped", str(exc))
                continue
            wired[name] = branch
            logger.info("Extra repo '%s' already exists; referencing it", name)
            continue

        src_dir = os.path.join(addons_src, name)
        local_fallback_reason = ""
        if kind == "remote" and origin_url:
            try:
                # Download only the branch this template needs, not every
                # version branch of the remote.
                extra_addons.register_extra_repo(
                    team, name, origin_url, branches=[branch]
                )
                extra_addons._resolve_branch_revision(repo_path, name, branch)
            except NotFoundError as exc:
                # The remote is reachable but lacks the branch, so the repo can
                # never serve it. Strict mode rejects this instead of settling
                # for uploaded files that cannot receive remote updates.
                shutil.rmtree(repo_path, ignore_errors=True)
                if not best_effort:
                    raise
                if not os.path.isdir(src_dir):
                    record_warning(name, "skipped", str(exc))
                    continue
                local_fallback_reason = str(exc)
            except Exception as exc:
                # The download itself failed (network, auth, timeout). The bare
                # repo belongs to this import attempt, so remove it before a
                # retry or fallback.
                shutil.rmtree(repo_path, ignore_errors=True)
                if not os.path.isdir(src_dir):
                    if best_effort:
                        record_warning(name, "skipped", str(exc))
                        continue
                    raise
                local_fallback_reason = str(exc)
                logger.warning(
                    "Download of extra repo '%s' failed; using uploaded files",
                    name,
                )
            else:
                wired[name] = branch
                continue
        if not os.path.isdir(src_dir):
            error = PrerequisiteNotMetError(
                f"Addon '{name}' has no uploaded files and no usable origin."
            )
            if best_effort:
                record_warning(name, "skipped", str(error))
                continue
            raise error
        try:
            extra_addons.create_local_repo(team, name, src_dir, branch)
            extra_addons._resolve_branch_revision(repo_path, name, branch)
        except Exception as exc:
            if not best_effort:
                raise
            # No repo existed before this entry, so any partial target belongs
            # to this import attempt and must not poison a later retry.
            shutil.rmtree(repo_path, ignore_errors=True)
            record_warning(name, "skipped", str(exc))
            continue
        wired[name] = branch
        if local_fallback_reason:
            record_warning(name, "used_local_copy", local_fallback_reason)

    return wired


def finalize_imported_template(
    settings: Settings,
    team: TeamSettings,
    template_name: str,
    staging_dir: str,
    *,
    addon_error_policy: str = "strict",
    without_filestore: bool = False,
    expected_chunks: set[str] | None = None,
    token: str = "",
) -> dict[str, object]:
    """Publish a staged Odoo.sh import, keeping the upload available on rollback."""
    if template_publication_pending(team, template_name):
        # Recovery can return files to staging or complete the receipt.
        recover_template_publication(settings, team, template_name)
    receipt = import_publication_receipt(staging_dir, token)
    if os.path.isfile(receipt):
        with open(receipt) as f:
            completed: dict[str, object] = json.load(f)
        return completed

    staged_meta = os.path.join(staging_dir, "metadata.json")
    staged_dump = os.path.join(staging_dir, "dump.sql.gz")
    staged_fs = os.path.join(staging_dir, "filestore")
    # Older versions could move part of the upload before being interrupted.
    legacy = os.path.isfile(os.path.join(staging_dir, ".promoted"))
    metadata_source = staged_meta
    dump_source = staged_dump
    if legacy:
        if not os.path.isfile(staged_meta):
            metadata_source = team.get_template_metadata_path(template_name)
        if not os.path.isfile(staged_dump):
            dump_source = os.path.join(
                team.get_template_dir(template_name), "dump.sql.gz"
            )
    if not os.path.isfile(metadata_source) or not os.path.isfile(dump_source):
        raise PrerequisiteNotMetError(
            "Manifest and SQL dump must be uploaded before finalize."
        )
    with open(metadata_source) as f:
        metadata = json.load(f)
    major_version = str(metadata.get("odoo_version") or "")
    live_filestore = team.get_template_filestore_path(template_name)
    incoming_fs = (
        staged_fs if not without_filestore and os.path.isdir(staged_fs) else None
    )
    legacy_filestore = (
        legacy
        and not without_filestore
        and os.path.isfile(os.path.join(staging_dir, ".filestore-promoted"))
    )

    if not without_filestore and expected_chunks is not None:
        source = live_filestore if legacy_filestore and not incoming_fs else staged_fs
        try:
            with os.scandir(source) as entries:
                actual = {
                    entry.name
                    for entry in entries
                    if entry.is_dir(follow_symlinks=False)
                }
        except FileNotFoundError:
            actual = set()
        # A crash after the chunk rename can leave its extraction directory
        # beside it. Only discard these leftovers once every chunk is complete.
        leftovers = actual.intersection(
            f".incoming_{chunk}" for chunk in expected_chunks
        )
        actual -= leftovers
        if actual != expected_chunks:
            raise PrerequisiteNotMetError(
                f"Filestore chunks do not match the backup. Missing: {sorted(expected_chunks - actual)}. "
                f"Unexpected: {sorted(actual - expected_chunks)}. Check the staged import before retrying."
            )
        if incoming_fs:
            for name in leftovers:
                with contextlib.suppress(FileNotFoundError):
                    shutil.rmtree(os.path.join(incoming_fs, name))
        elif not expected_chunks:
            # No uploads created a directory. Publish an empty one through
            # the normal swap so a failed import can restore old attachments.
            os.makedirs(staged_fs, exist_ok=True)
            incoming_fs = staged_fs

    client = get_client()
    prepare_template_import(client, settings, team, template_name)
    restored = restore_import_database(
        settings, team, template_name, dump_path=dump_source
    )
    addon_warnings: list[dict[str, str]] = []
    wired = _wire_imported_addons(
        team,
        staging_dir,
        major_version,
        addon_error_policy=addon_error_policy,
        addon_warnings=addon_warnings,
    )
    if wired:
        existing = _normalize_extra_addons(metadata.get("extra_addons", {}))
        metadata["extra_addons"] = {**existing, **wired}

    result: dict[str, object] = {}
    with publish_imported_template(
        client,
        settings,
        team,
        template_name,
        reload_db=True,
        dump=staged_dump if dump_source == staged_dump else None,
        filestore=incoming_fs,
        receipt=receipt,
        result=result,
    ) as remount:
        filestore_created = not os.path.isdir(live_filestore)
        os.makedirs(live_filestore, exist_ok=True)
        if major_version and (incoming_fs or filestore_created):
            try:
                image = f"odoo:{major_version}"
                uid, gid = get_odoo_uid_gid(client, image).split(":")
                chown_recursive(live_filestore, int(uid), int(gid), client, image)
            except Exception as exc:  # noqa: BLE001 - chown is best-effort
                logger.warning("Could not chown template filestore: %s", exc)
        includes_filestore = _filestore_present(live_filestore)
        metadata["includes_filestore"] = includes_filestore
        _update_template_sizes(team, settings, template_name, metadata)
        result.update(
            status="imported",
            template_name=template_name,
            template_db=restored["template_db"],
            backup_datetime_utc=metadata.get("backup_datetime_utc", ""),
            restore_seconds=restored.get("restore_seconds", 0),
            includes_filestore=includes_filestore,
            filestore=(
                "imported"
                if incoming_fs or legacy_filestore
                else "kept"
                if includes_filestore
                else "none"
            ),
            affected_envs=remount.affected,
            remount_failures=remount.failures,
            pinned_envs=remount.pinned,
            extra_addons=wired,
            addon_warnings=addon_warnings,
        )

    if not token:
        shutil.rmtree(staging_dir, ignore_errors=True)
    return result


# Deletion must check the actual database, even on deployments predating
# team ID validation and per-team tablespaces.
ENV_DATABASE_OWNERS_SQL = (
    "SELECT d.datname, t.spcname, pg_get_userbyid(d.datdba) "
    "FROM pg_database d JOIN pg_tablespace t ON t.oid = d.dattablespace "
)


def owns_dev_pg_name(
    settings: Settings, team: TeamSettings, name: str, *, role: bool = False
) -> bool:
    """Accept only a dev name that exactly one configured team can generate."""
    from oduflow.env_credentials import generate_pg_username

    if not re.fullmatch(r"[a-z0-9_-]+", name):
        return False
    if not role and name.startswith(("oduflow_template_", "oduflow_service_")):
        return False
    render = generate_pg_username if role else get_db_name

    def matches(team_id: str) -> bool:
        prefix = render("", team_id)
        suffix = name.removeprefix(prefix)
        return (
            bool(suffix) and name.startswith(prefix) and render(suffix, team_id) == name
        )

    return (
        matches(team.team_id)
        and not name.startswith(render(PROD_ENV_PREFIX, team.team_id))
        and not any(matches(other) for other in settings.teams if other != team.team_id)
    )


def owns_dev_database(
    settings: Settings, team: TeamSettings, name: str, placement: str, owner: str
) -> bool:
    # Old installations used pg_default and the shared cluster role. An
    # explicit foreign tablespace or scoped role always vetoes a drop.
    return (
        owns_dev_pg_name(settings, team, name)
        and placement in {"pg_default", get_tablespace_name(team.team_id)}
        and (
            owner == settings.db_user
            or owns_dev_pg_name(settings, team, owner, role=True)
        )
    )


def owns_env_refresh_database(
    settings: Settings, team: TeamSettings, name: str, placement: str, owner: str
) -> bool:
    """:func:`owns_dev_database` for an environment refresh's scratch database.

    Its name carries a "." that :func:`owns_dev_pg_name` rejects, so the name
    test is the refresh namespace's own: the name must designate this team
    and no other configured one. A legacy, team-less name
    (``oduflow_sync_*``/``oduflow_previous_*``) designates none, not even a
    team called ``sync`` or ``previous`` whose prefix it shares. The
    tablespace and owner vetoes are the same as for an environment database.
    """
    return (
        is_team_env_refresh_db_name(name, team.team_id)
        and not any(
            is_team_env_refresh_db_name(name, other)
            for other in settings.teams
            if other != team.team_id
        )
        and placement in {"pg_default", get_tablespace_name(team.team_id)}
        and (
            owner == settings.db_user
            or owns_dev_pg_name(settings, team, owner, role=True)
        )
    )


def cleanup_orphans(
    settings: Settings,
    team: TeamSettings,
    dry_run: bool = True,
    only: dict[str, list[str]] | None = None,
) -> dict[str, Any]:
    """Find and remove orphaned databases, workspaces, and port registry entries.

    An orphan is a resource whose branch has no corresponding Docker container.
    Template databases (oduflow_template_*) are always excluded.

    Productions are excluded unconditionally: their containers deliberately carry
    no branch label (production_ops), so they never appear in ``live_branches``
    and would otherwise be misclassified as orphans and destroyed. Every
    production resource lives in the reserved ``prod-`` namespace
    (``prod_env_name``), which dev environments can never enter, so skipping that
    namespace protects live productions even when productions.json is stale or
    unreadable.

    An environment refresh leaves two scratch databases (``naming``'s
    ``.sync``/``.previous`` stages). One a journal names is never an orphan:
    the journal is written before the staged database is created, and after
    the swap the ``previous`` one holds the environment's own data. One
    without a journal is reported and removed like any other orphan database.
    Databases in the legacy, team-less refresh namespace
    (``oduflow_sync_*``/``oduflow_previous_*``) are left alone even by a team
    called ``sync`` or ``previous``, whose environment prefix they share.

    Stale image build jobs are reported as ``orphan_build_jobs``: job
    directories of builds that failed, were cancelled or interrupted — or
    abandoned by a process that died, which removal declares interrupted
    first — or whose staging image has left the daemon (see
    ``BuildJobStore.stale_job_ids``). Running builds and builds whose image
    can still be run or published stay.

    Returns a dict with keys: orphan_databases, orphan_workspaces, orphan_ports,
    orphan_roles, orphan_extra_checkouts (unused shared extra-addons
    checkouts, named ``<repo>/<revision>``) and orphan_build_jobs (stale image
    build job directories), each a list of removed (or would-be-removed)
    names. Dry runs add ``orphan_extra_checkout_sizes`` (bytes per checkout);
    removals add ``extra_checkouts_freed_bytes``. ``errors`` lists what could
    not be removed and, in both modes, extra repos whose checkouts could not
    be examined (those are kept).

    ``only`` maps those keys to names the caller reviewed: when given, only
    reviewed names that are still orphaned are removed.
    """
    from oduflow.port_registry import _load_registry, _save_registry

    client = get_client()

    # 1. Collect branches that have live containers
    filters = {
        "label": [
            f"{settings.managed_label}=true",
            f"{settings.team_label}={team.team_id}",
        ]
    }
    live_branches: set[str] = set()
    for c in client.containers.list(all=True, filters=filters):
        if not c.name.startswith(settings.prefix):
            continue
        branch = c.labels.get(settings.branch_label)
        if branch:
            live_branches.add(branch)

    # A missing container is not consent to remove protected data or
    # credentials. The workspace may use a folded branch spelling.
    if os.path.isdir(team.workspaces_dir):
        live_branches.update(
            entry.name
            for entry in os.scandir(team.workspaces_dir)
            if entry.is_dir(follow_symlinks=False)
            and os.path.exists(os.path.join(entry.path, ".protected"))
        )

    # 2. Orphan databases. Never infer ownership from a team prefix alone.
    rows = _exec_sql(
        client,
        settings,
        ENV_DATABASE_OWNERS_SQL
        + "WHERE d.datistemplate=false AND d.datname NOT IN ('postgres','template0','template1');",
    )
    # Databases of an environment refresh that has not finished (its journal
    # is written before the staged database is created) or that crashed after
    # the swap: one of them then holds the environment's own data. Either way
    # a journal names them, and a named one is never an orphan.
    from oduflow import template_generations

    journal_dbs, unreadable_journals = template_generations.refresh_journal_databases(
        team
    )
    journal_errors = [
        f"Refresh journal {path}: unreadable, so the environment refresh "
        "databases it names cannot be told apart from leftovers. None were "
        "removed; inspect it."
        for path in unreadable_journals
    ]

    live_dbs = {get_db_name(branch, team.team_id) for branch in live_branches}
    orphan_dbs: list[str] = []
    role_databases: dict[str, set[str]] = {}
    for row in rows.splitlines():
        db_name, _, rest = row.partition("|")
        placement, _, owner = rest.partition("|")
        if owner:
            role_databases.setdefault(owner, set()).add(db_name)
        if is_env_refresh_db_name(db_name):
            # An unreadable journal names databases nobody can enumerate, so
            # none of these may be touched until it is dealt with.
            if (
                db_name not in journal_dbs
                and not unreadable_journals
                and owns_env_refresh_database(settings, team, db_name, placement, owner)
            ):
                orphan_dbs.append(db_name)
            continue
        if db_name not in live_dbs and owns_dev_database(
            settings, team, db_name, placement, owner
        ):
            orphan_dbs.append(db_name)

    # 3. Orphan workspace directories
    orphan_workspaces: list[str] = []
    if os.path.isdir(team.workspaces_dir):
        for entry in os.listdir(team.workspaces_dir):
            entry_path = os.path.join(team.workspaces_dir, entry)
            if not os.path.isdir(entry_path):
                continue
            # Protected workspaces are never cleaned up
            if os.path.exists(os.path.join(entry_path, ".protected")):
                continue
            # The production namespace is out of scope: production containers
            # carry no branch label, so a live production's workspace would
            # always look orphaned here. Deleted-production leftovers are
            # purged by their own tombstone-gated path instead
            # (production_ops.purge_deleted_productions).
            if entry.startswith(PROD_ENV_PREFIX):
                continue
            matched = any(entry == b.replace("/", "-") for b in live_branches)
            if not matched:
                orphan_workspaces.append(entry)

    # 4. Orphan port registry entries
    orphan_ports: list[str] = []
    registry = _load_registry(team.port_registry_path)
    for branch in list(registry.keys()):
        if branch.startswith(PROD_ENV_PREFIX):
            continue  # production port reservation — never an orphan
        if not any(
            branch.replace("/", "-") == b.replace("/", "-") for b in live_branches
        ):
            orphan_ports.append(branch)

    # 5. Orphan PG roles
    from oduflow.env_credentials import generate_pg_username, load_credentials

    roles_raw = _exec_sql(
        client, settings, "SELECT rolname FROM pg_roles WHERE rolcanlogin=true;"
    )
    all_roles = roles_raw.splitlines()
    live_roles = {
        generate_pg_username(branch, team.team_id) for branch in live_branches
    }
    for branch in live_branches:
        credentials = load_credentials(
            branch,
            team.workspaces_dir,
            settings.db_user,
        )
        live_roles.add(credentials["pg_user"])
    orphan_roles = [
        role
        for role in all_roles
        if role != settings.db_user
        and role not in live_roles
        and owns_dev_pg_name(settings, team, role, role=True)
    ]

    # 6. Unused shared extra-addons checkouts (per-SHA directories a moving
    # branch left behind; see extra_addons.list_unused_checkouts for the rules).
    # Only a dry run scans (and sizes) them: a removal recomputes the unused
    # set itself, under each repo's lock.
    from oduflow import extra_addons

    # 7. Stale image build jobs
    orphan_build_jobs = image_builds.store.stale_job_ids(
        team, build_ops.staging_image_exists
    )

    if only is not None:
        orphan_dbs = [n for n in orphan_dbs if n in only.get("orphan_databases", [])]
        orphan_workspaces = [
            n for n in orphan_workspaces if n in only.get("orphan_workspaces", [])
        ]
        orphan_ports = [n for n in orphan_ports if n in only.get("orphan_ports", [])]
        orphan_roles = [n for n in orphan_roles if n in only.get("orphan_roles", [])]
        orphan_build_jobs = [
            n for n in orphan_build_jobs if n in only.get("orphan_build_jobs", [])
        ]

    # A renamed environment may have kept a differently named role. A
    # retained database always protects its owner, including a partial
    # cleanup where the caller only reviewed the role.
    selected_dbs = set(orphan_dbs)
    orphan_roles = [
        role for role in orphan_roles if role_databases.get(role, set()) <= selected_dbs
    ]

    if dry_run:
        # Contains its own failures (reported in "errors"), so a repo that
        # cannot be examined never takes the rest of the report down.
        checkout_scan = extra_addons.list_unused_checkouts(settings, team)
        orphan_checkouts: list[str] = checkout_scan["checkouts"]
        if only is not None:
            reviewed = only.get("orphan_extra_checkouts", [])
            orphan_checkouts = [n for n in orphan_checkouts if n in reviewed]
        logger.info(
            "Cleanup dry-run: %d orphan DBs, %d orphan workspaces, %d orphan ports, "
            "%d orphan roles, %d unused extra checkouts, "
            "%d stale image build jobs",
            len(orphan_dbs),
            len(orphan_workspaces),
            len(orphan_ports),
            len(orphan_roles),
            len(orphan_checkouts),
            len(orphan_build_jobs),
        )
        return {
            "dry_run": True,
            "orphan_databases": orphan_dbs,
            "orphan_workspaces": orphan_workspaces,
            "orphan_ports": orphan_ports,
            "orphan_roles": orphan_roles,
            "orphan_extra_checkouts": orphan_checkouts,
            "orphan_extra_checkout_sizes": checkout_scan["sizes"],
            "orphan_build_jobs": orphan_build_jobs,
            "errors": checkout_scan["errors"] + journal_errors,
        }

    # --- Actually remove ---
    errors: list[str] = list(journal_errors)
    removed_dbs: list[str] = []
    for db_name in orphan_dbs:
        try:
            _exec_sql(
                client, settings, f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);'
            )
            removed_dbs.append(db_name)
            logger.info("Dropped orphan database %s", db_name)
        except Exception as exc:
            logger.warning("Failed to drop orphan database %s: %s", db_name, exc)
            errors.append(f"Database {db_name}: removal failed. Check server logs.")

    removed_workspaces: list[str] = []
    for entry in orphan_workspaces:
        entry_path = os.path.join(team.workspaces_dir, entry)
        try:
            # Unmount any overlay before removing. _unmount_filestore needs the
            # TeamSettings (it reads team.workspaces_dir); passing the global
            # Settings here raised AttributeError on every orphan, so cleanup
            # silently removed nothing.
            from oduflow.docker_ops.env_ops import _unmount_filestore

            _unmount_filestore(entry, team)
            shutil.rmtree(entry_path)
            removed_workspaces.append(entry)
            logger.info("Removed orphan workspace %s", entry_path)
        except Exception as exc:
            logger.warning("Failed to remove orphan workspace %s: %s", entry_path, exc)
            errors.append(f"Workspace {entry}: removal failed. Check server logs.")

    removed_ports: list[str] = []
    for branch in orphan_ports:
        registry.pop(branch, None)
        removed_ports.append(branch)
        logger.info("Released orphan port for branch '%s'", branch)
    if removed_ports:
        _save_registry(team.port_registry_path, registry)

    removed_roles: list[str] = []
    dropped_dbs = set(removed_dbs)
    for role in orphan_roles:
        if not role_databases.get(role, set()) <= dropped_dbs:
            continue
        try:
            _drop_pg_role(client, settings, role)
            removed_roles.append(role)
        except Exception as exc:
            logger.warning("Failed to drop orphan PG role %s: %s", role, exc)
            errors.append(f"PostgreSQL role {role}: removal failed. Check server logs.")

    checkout_result = extra_addons.remove_unused_checkouts(
        settings,
        team,
        only=None if only is None else only.get("orphan_extra_checkouts", []),
    )
    errors.extend(checkout_result["errors"])

    # Each job is judged again right before its directory goes: a build that
    # an owner holds or that became usable since the listing is left alone.
    removed_build_jobs, failed_build_jobs = image_builds.store.remove_stale_jobs(
        team, orphan_build_jobs, build_ops.staging_image_exists
    )
    errors.extend(
        f"Image build job {build_id}: removal failed. Check server logs."
        for build_id in failed_build_jobs
    )

    return {
        "dry_run": False,
        "orphan_databases": removed_dbs,
        "orphan_workspaces": removed_workspaces,
        "orphan_ports": removed_ports,
        "orphan_roles": removed_roles,
        "orphan_extra_checkouts": checkout_result["removed"],
        "extra_checkouts_freed_bytes": checkout_result["freed_bytes"],
        "orphan_build_jobs": removed_build_jobs,
        "errors": errors,
    }


def _remove_empty_template_groups(
    client: DockerClient, settings: Settings, team: TeamSettings, name: str
) -> None:
    """A vacated group must not reappear in listings as an empty template."""
    while "/" in name:
        name = name.rsplit("/", 1)[0]
        group_dir = team.get_template_dir(name)
        try:
            if os.listdir(group_dir):
                # Siblings or the parent's own template files still live here.
                break
            # An empty directory is also how a database-only template looks.
            # Removing it would orphan that database.
            if _db_exists(client, settings, get_template_db_name(name, team.team_id)):
                break
            os.rmdir(group_dir)
        except OSError:
            break
        except Exception:
            # The caller's change is already done. Keep the directory rather
            # than fail it, and let the remaining cleanup run.
            logger.warning(
                "Could not check template database for %s. Kept its directory.",
                name,
                exc_info=True,
            )
            break


def delete_template(
    settings: Settings, team: TeamSettings, template_name: str
) -> dict[str, str]:
    from oduflow import template_generations
    from oduflow.template_sync import remove_job, require_unconfigured

    team.check_template_identity(template_name, moving=True)
    require_unconfigured(team, template_name)

    client = get_client()

    # Refuse if any environment was created from this template: its filestore is
    # the overlay lower layer for those envs (see env_ops._mount_filestore), so
    # deleting it would yank the base out from under a live overlay and break it.
    # Mirrors the same guard in rename_template.
    #
    # This scan is a check-then-act, and the window is real: create_environment
    # clones the template database before its container exists, so an in-flight
    # create is invisible here. Closing it is why the MCP tool holds the *team*
    # lock — team↔environment mutual exclusion is the only thing that keeps a
    # concurrent create out — even though this function remounts nothing. Call
    # it from anywhere else and you inherit that race.
    filters = {
        "label": [
            f"{settings.managed_label}=true",
            f"{settings.team_label}={team.team_id}",
        ]
    }
    dependent: list[str] = []
    for c in client.containers.list(all=True, filters=filters):
        if c.labels.get("oduflow.template", "none") == template_name:
            dependent.append(c.labels.get(settings.branch_label, c.name))
    if dependent:
        raise ConflictError(
            f"Cannot delete template '{template_name}': used by environments: "
            f"{', '.join(dependent)}. Delete those environments first."
        )

    with template_snapshot_lock(team, template_name, publishing=True):
        _recover_template_publication(client, settings, team, template_name)
        for scratch in _template_scratch_databases(team, template_name):
            if _db_exists(client, settings, scratch):
                _discard_import_database(client, settings, team, scratch)

    tpl_db = get_template_db_name(template_name, team.team_id)
    db_exists = _db_exists(client, settings, tpl_db)
    template_dir_path = team.get_template_dir(template_name)
    dir_exists = os.path.isdir(template_dir_path)

    if not db_exists and not dir_exists:
        raise NotFoundError(f"Template '{template_name}' not found.")

    if db_exists:
        _wait_pg_ready(client, settings)
        _exec_sql(
            client,
            settings,
            f"UPDATE pg_database SET datistemplate=false WHERE datname='{tpl_db}';",
        )
        _exec_sql(client, settings, f'DROP DATABASE IF EXISTS "{tpl_db}" WITH (FORCE);')
        logger.info("Dropped template DB %s", tpl_db)

    if dir_exists:
        # Read before the directory goes: the S3 secret Oduflow stored for this
        # template is referenced from its metadata and goes with it.
        from oduflow import template_import

        carried = template_import._load_carried_metadata(team, template_name)
        shutil.rmtree(template_dir_path)
        _remove_empty_template_groups(client, settings, team, template_name)
        logger.info("Removed template directory %s", template_dir_path)
        template_import.delete_managed_secret(team, carried)

    # Its sync inbox (a full copy once the template is gone) and logs, and any
    # retained generation nothing references any more.
    remove_job(team, template_name)
    template_generations.collect_best_effort(team)

    return {"status": "dropped", "template_name": template_name, "template_db": tpl_db}


def rename_template(
    settings: Settings, team: TeamSettings, template_name: str, new_name: str
) -> dict[str, str]:
    """Rename a template's directory and (if loaded) its PostgreSQL template DB.

    Blocked when any environment was created from the template: the
    ``oduflow.template`` label is immutable on a running container and
    :func:`env_ops.remount_template_overlays` matches environments by it, so
    renaming out from under them would orphan them (mirrors how
    ``delete_extra_repo`` refuses in-use repos).

    The DB is renamed first (reversible with a second ``ALTER``), then the
    directory; if the directory rename fails, the DB name is rolled back so the
    two never diverge.
    """
    validate_template_name(template_name)
    validate_template_name(new_name)
    if new_name == template_name:
        raise ConflictError("New template name is the same as the current one.")
    if new_name.startswith(template_name + "/"):
        raise ConflictError("Cannot move a template inside its own directory.")

    team.check_template_identity(template_name, moving=True)
    team.check_template_identity(new_name, moving=True)
    old_dir = team.get_template_dir(template_name)
    new_dir = team.get_template_dir(new_name)
    if not os.path.isdir(old_dir):
        raise NotFoundError(f"Template '{template_name}' not found.")
    if os.path.isdir(new_dir):
        raise ConflictError(f"Template '{new_name}' already exists.")

    from oduflow.template_sync import require_unconfigured

    require_unconfigured(team, template_name)

    client = get_client()
    old_db = get_template_db_name(template_name, team.team_id)
    new_db = get_template_db_name(new_name, team.team_id)

    # Refuse if any environment references this template (immutable label).
    # Same check-then-act window as delete_template above, closed by the same
    # team lock on the caller's side.
    filters = {
        "label": [
            f"{settings.managed_label}=true",
            f"{settings.team_label}={team.team_id}",
        ]
    }
    dependent: list[str] = []
    for c in client.containers.list(all=True, filters=filters):
        if c.labels.get("oduflow.template", "none") == template_name:
            dependent.append(c.labels.get(settings.branch_label, c.name))
    if dependent:
        raise ConflictError(
            f"Cannot rename template '{template_name}': used by environments: "
            f"{', '.join(dependent)}. Delete those environments first."
        )

    db_renamed = False
    if _db_exists(client, settings, new_db):
        raise ConflictError(f"A template database named '{new_db}' already exists.")
    if _db_exists(client, settings, old_db):
        _wait_pg_ready(client, settings)
        _exec_sql(
            client,
            settings,
            f"UPDATE pg_database SET datistemplate=false WHERE datname='{old_db}';",
        )
        # ALTER DATABASE ... RENAME fails if the database has open sessions.
        _exec_sql(
            client,
            settings,
            "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
            f"WHERE datname='{old_db}' AND pid<>pg_backend_pid();",
        )
        try:
            _exec_sql(
                client, settings, f'ALTER DATABASE "{old_db}" RENAME TO "{new_db}";'
            )
            db_renamed = True
        finally:
            # Re-mark whichever name is live as a template.
            live_db = new_db if db_renamed else old_db
            _exec_sql(
                client,
                settings,
                f"UPDATE pg_database SET datistemplate=true WHERE datname='{live_db}';",
            )
        logger.info("Renamed template DB %s -> %s", old_db, new_db)

    try:
        os.makedirs(os.path.dirname(new_dir), exist_ok=True)
        os.rename(old_dir, new_dir)
    except OSError as exc:
        if db_renamed:
            try:
                _exec_sql(
                    client,
                    settings,
                    f"UPDATE pg_database SET datistemplate=false "
                    f"WHERE datname='{new_db}';",
                )
                _exec_sql(
                    client, settings, f'ALTER DATABASE "{new_db}" RENAME TO "{old_db}";'
                )
                _exec_sql(
                    client,
                    settings,
                    f"UPDATE pg_database SET datistemplate=true "
                    f"WHERE datname='{old_db}';",
                )
                logger.warning("Rolled back template DB rename after directory failure")
            except Exception:  # noqa: BLE001 - rollback is best-effort
                logger.error(
                    "Template DB renamed to %s but directory rename failed and the "
                    "DB rollback also failed; manual reconciliation needed.",
                    new_db,
                )
        raise ExternalCommandError("rename template directory", 1, str(exc))

    _remove_empty_template_groups(client, settings, team, template_name)
    logger.info("Renamed template '%s' -> '%s'", template_name, new_name)
    return {
        "status": "renamed",
        "template_name": new_name,
        "old_name": template_name,
        "template_db": new_db,
    }


def get_template_metadata(team: TeamSettings, template_name: str) -> dict[str, str]:
    """Return a template's raw metadata file and its optimistic revision.

    Invalid JSON is deliberately returned unchanged so the dashboard editor can
    be used to repair a file that was broken by an earlier filesystem edit.
    """
    validate_template_name(template_name)
    template_dir = team.get_template_dir(template_name)
    if not os.path.isdir(template_dir):
        raise NotFoundError(f"Template '{template_name}' not found.")

    metadata_path = team.get_template_metadata_path(template_name)
    try:
        with open(metadata_path, "rb") as f:
            raw = f.read()
    except FileNotFoundError:
        raw = b""

    return {
        "content": raw.decode("utf-8") if raw else "{}\n",
        "revision": hashlib.sha256(raw).hexdigest(),
    }


def update_template_metadata(
    team: TeamSettings,
    template_name: str,
    content: str,
    expected_revision: str,
) -> dict[str, str]:
    """Validate and atomically replace a template's ``metadata.json`` file."""
    validate_template_name(template_name)
    team.check_template_identity(template_name)
    template_dir = team.get_template_dir(template_name)
    if not os.path.isdir(template_dir):
        raise NotFoundError(f"Template '{template_name}' not found.")

    metadata_path = team.get_template_metadata_path(template_name)
    try:
        with open(metadata_path, "rb") as f:
            current_raw = f.read()
    except FileNotFoundError:
        current_raw = b""

    current_revision = hashlib.sha256(current_raw).hexdigest()
    if expected_revision != current_revision:
        raise ConflictError(
            f"Template '{template_name}' metadata changed after it was opened. "
            "Reload the settings and apply your changes again."
        )

    try:
        metadata = json.loads(content)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON at line {exc.lineno}, column {exc.colno}: {exc.msg}"
        ) from exc
    if not isinstance(metadata, dict):
        raise TypeError("Template metadata must be a JSON object.")
    if metadata.get("env_vars") is not None:
        # Rejected here rather than at environment creation: a name Docker
        # cannot export is worth surfacing while the editor is still open.
        metadata["env_vars"] = normalize_env_vars(metadata["env_vars"])

    normalized = json.dumps(metadata, indent=2, ensure_ascii=False) + "\n"
    # Always owner-only, even for files that predate migration 0007: the
    # editor is exactly where env vars (possibly plaintext values) get added.
    atomic_write_private_text(metadata_path, normalized)

    logger.info("Updated metadata for template %s", template_name)
    return {
        "content": normalized,
        "revision": hashlib.sha256(normalized.encode("utf-8")).hexdigest(),
    }


def _template_env_vars(metadata: dict[str, Any], template_name: str) -> dict[str, str]:
    """Env vars recorded on a template, or {} if the entry is unusable.

    Never raises: a template whose metadata was hand-edited into an invalid
    env_vars block must still list and still provision — the variables are
    dropped with a warning instead of taking the environment down with them.
    """
    raw = metadata.get("env_vars")
    if not raw:
        return {}
    try:
        return normalize_env_vars(raw)
    except (TypeError, ValueError) as exc:
        logger.warning(
            "Ignoring invalid env_vars in template %s metadata: %s",
            template_name,
            exc,
        )
        return {}


def list_templates(settings: Settings, team: TeamSettings) -> list[dict[str, Any]]:
    from oduflow import template_import

    client = get_client()
    templates = team.list_templates()
    result = []
    for template_name in templates:
        tpl_db = get_template_db_name(template_name, team.team_id)
        has_sql = os.path.isfile(team.get_template_sql_path(template_name))
        has_filestore = os.path.isdir(team.get_template_filestore_path(template_name))
        db_loaded = _db_exists(client, settings, tpl_db)
        metadata: dict[str, Any] = {}
        metadata_valid = True
        metadata_path = team.get_template_metadata_path(template_name)
        if os.path.isfile(metadata_path):
            try:
                with open(metadata_path) as f:
                    loaded_metadata = json.load(f)
                if not isinstance(loaded_metadata, dict):
                    raise TypeError("metadata must be a JSON object")
                metadata = loaded_metadata
            except (OSError, TypeError, UnicodeError, ValueError) as exc:
                metadata_valid = False
                logger.warning(
                    "Could not read metadata for template %s: %s",
                    template_name,
                    exc,
                )
        if metadata_valid and (
            "filestore_size_mb" not in metadata or "dump_size_mb" not in metadata
        ):
            metadata = _update_template_sizes(
                team, settings, template_name, metadata, persist=False
            )
        result.append(
            {
                "template_name": template_name,
                "template_db": tpl_db,
                "has_sql": has_sql,
                "has_filestore": has_filestore,
                "db_loaded": db_loaded,
                "metadata_valid": metadata_valid,
                "odoo_image": metadata.get("odoo_image", ""),
                "repo_url": metadata.get("repo_url", ""),
                "git_user": metadata.get("git_user", ""),
                "extra_addons": _normalize_extra_addons(
                    metadata.get("extra_addons", {}),
                ),
                "use_overlay": metadata.get("use_overlay"),
                "filestore_size_mb": metadata.get("filestore_size_mb"),
                "dump_size_mb": metadata.get("dump_size_mb"),
                "auto_install_modules": metadata.get("auto_install_modules", ""),
                "env_vars": _template_env_vars(metadata, template_name),
                # Code the snapshot was taken from — the anchor for the lineage
                # check run at environment creation.
                "source_branch": metadata.get("source_branch", ""),
                "source_commit": metadata.get("source_commit", ""),
                "snapshot_at": metadata.get("snapshot_at", ""),
                # Set only for a template imported from a bucket: the
                # connection to re-sync it, without the secret key.
                "s3_source": template_import.public_source_view(metadata),
            }
        )
    return result

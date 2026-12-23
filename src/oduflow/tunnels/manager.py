"""Publication lifecycle shared by HTTP/CLI actions and the reconciliation loop."""

from __future__ import annotations

import asyncio
import fcntl
import json
import logging
import os
import threading
import time
import uuid
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import asynccontextmanager, contextmanager, nullcontext, suppress
from dataclasses import asdict, replace
from typing import Any
from urllib.parse import urlsplit

from oduflow.docker_ops.client import get_client
from oduflow.domains import (
    NameIndex,
    assert_public_hostname_free,
    build_name_index,
    find_owner,
)
from oduflow.errors import BusyError, ConflictError, FlowError, NotFoundError
from oduflow.locking import LockManager, keyed_mutex
from oduflow.naming import (
    PROD_ENV_PREFIX,
    get_resource_name,
    get_team_network_name,
    validate_domain,
)
from oduflow.settings import (
    Settings,
    TeamSettings,
    load_toml_dict,
)
from oduflow.tunnels import cloudflare, containers, ngrok, store

logger = logging.getLogger("oduflow")
# HTTP and stdio request threads share the worker's shutdown signal. A
# standalone CLI invocation has no worker.
_server_stop: threading.Event | None = None

# Only a network publication is granted. The Odoo database/user permissions
# and the dashboard's independent Share UI credentials are never touched.
_PREPARE_ODOO = """
import configparser, json
path = '/etc/odoo/odoo.conf'
config = configparser.RawConfigParser()
config.optionxform = str
if not config.read(path) or not config.has_section('options'):
    raise RuntimeError('Missing Odoo configuration')
if config.getint('options', 'workers', fallback=0) != 0:
    print(json.dumps({'workers': True}))
else:
    changed = not config.getboolean('options', 'proxy_mode', fallback=False)
    if changed:
        config.set('options', 'proxy_mode', 'True')
        with open(path, 'w') as stream:
            config.write(stream)
    print(json.dumps({'changed': changed}))
"""


def _disk_settings(path: str) -> Settings:
    # Parse only the sections that determine publication and hostname
    # ownership. Polling should not repeat unrelated startup warnings.
    try:
        raw = load_toml_dict(path)
        keys = ("tunnel", "team", "route", "storage")
        return Settings.from_raw({k: raw[k] for k in keys if k in raw}, path)
    except (OSError, ValueError, TypeError, AttributeError) as exc:
        raise FlowError("Cannot load current tunnel settings.") from exc


def _live_settings(settings: Settings, current: Settings | None = None) -> Settings:
    """A sibling HTTP process may have changed providers or team membership."""
    if not settings.toml_path:
        return settings
    current = current or _disk_settings(settings.toml_path)
    return replace(
        settings,
        tunnel=current.tunnel,
        # Keep running teams until restart and protect any new sibling's teams.
        teams=current.teams | settings.teams,
        extra_routes=settings.extra_routes + current.extra_routes,
    )


@contextmanager
def _registry(
    settings: Settings, team_id: str, env_name: str, stop: threading.Event | None = None
) -> Iterator[store.Registry]:
    # Only ngrok shares a connector between different environments.
    old = store.read(settings)["publications"].get(store.key(team_id, env_name), {})
    shared = "ngrok" in (old.get("provider"), settings.tunnel.provider)
    lock = (
        keyed_mutex("ngrok:" + team_id, settings.base_data_dir)
        if shared
        else nullcontext()
    )
    with lock, store.Registry(settings, stop) as registry:
        yield registry


def _config(settings: Settings) -> dict[str, Any]:
    config = asdict(settings.tunnel)
    provider = config["provider"]
    keys = {
        "none": (),
        "cloudflare_quick": ("cloudflared_image",),
        "cloudflare": (
            "cloudflared_image",
            "cloudflare_api_token",
            "cloudflare_account_id",
            "cloudflare_zone_id",
            "cloudflare_domain",
        ),
        "ngrok": ("ngrok_image", "ngrok_authtoken", "ngrok_domain"),
    }[provider]
    return {"provider": provider, **{key: config[key] for key in keys}}


def _payload(settings: Settings, record: dict[str, Any] | None) -> dict[str, Any]:
    record = record or {}
    current = not record or record.get("config") == _config(settings)
    state = record.get("status", "disabled")
    if (
        record.get("connector")
        and (not current or not record.get("desired"))
        and state != "error"
    ):
        state = "stopping"
    elif not current and state != "error":
        state = "disabled" if settings.tunnel.provider == "none" else "starting"
    return {
        "provider": settings.tunnel.provider,
        "enabled": bool(record.get("desired")),
        "status": state,
        "url": record.get("url") if current and state == "published" else None,
        "hostname": record.get("hostname", ""),
        "error": record.get("error", ""),
    }


def status(settings: Settings, team: TeamSettings, env_name: str) -> dict[str, Any]:
    if not store.exists(settings):
        with suppress(FlowError):
            settings = _live_settings(settings)
        return _payload(settings, None)
    settings = _live_settings(settings)
    record = store.read(settings)["publications"].get(store.key(team.team_id, env_name))
    return _payload(settings, record)


def summaries(
    settings: Settings, team: TeamSettings, env_names: list[str]
) -> dict[str, dict[str, Any]]:
    """Card indicators from one registry read, with no URLs or credentials."""
    try:
        records = store.read(settings)["publications"] if store.exists(settings) else {}
        if records:
            settings = _live_settings(settings)
    except FlowError:
        # An unreadable publication registry must not hide the environment list
        # or turn an unknown publication into an apparently disabled one.
        return {name: {"enabled": None, "status": "unknown"} for name in env_names}
    result = {}
    for name in env_names:
        payload = _payload(settings, records.get(store.key(team.team_id, name)))
        result[name] = {"enabled": payload["enabled"], "status": payload["status"]}
    return result


def proxy_overrides(
    settings: Settings, team: TeamSettings, env_name: str
) -> dict[str, str]:
    """Keep HTTPS proxy support when a published environment is recreated."""
    if not store.exists(settings):
        return {}
    record = store.read(settings)["publications"].get(
        store.key(team.team_id, env_name), {}
    )
    return {"proxy_mode": "True"} if record.get("desired") else {}


def _odoo(client: Any, settings: Settings, team: TeamSettings, env_name: str) -> Any:
    if env_name.startswith(PROD_ENV_PREFIX):
        raise FlowError(
            "Public Odoo links are available for development environments only."
        )
    container = containers.get(
        client, get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    )
    if (
        container is None
        or container.labels.get(settings.team_label) != team.team_id
        or container.labels.get(settings.branch_label) != env_name
    ):
        raise NotFoundError(f"Environment '{env_name}' does not exist.")
    return container


def _run_id(container: Any) -> list[str]:
    return [container.id, container.attrs["State"]["StartedAt"]]


def _prepare(container: Any, record: dict[str, Any]) -> None:
    run = _run_id(container)
    if record.get("prepared_container") == run:
        return
    result = container.exec_run(["python3", "-c", _PREPARE_ODOO], user="0:0")
    if result.exit_code:
        raise FlowError("Cannot enable HTTPS proxy support in this Odoo container.")
    try:
        result_data = json.loads(result.output)
    except (ValueError, TypeError) as exc:
        raise FlowError("Cannot read the Odoo proxy configuration.") from exc
    if result_data.get("workers"):
        raise FlowError(
            "Public Odoo links require development worker mode (workers = 0). Update the environment configuration first."
        )
    if result_data.get("changed"):
        container.restart(timeout=10)
        container.reload()
    record["prepared_container"] = _run_id(container)


def _stop(
    client: Any,
    record: dict[str, Any],
    registry: store.Registry,
    *,
    delete: bool = False,
) -> None:
    record["url"] = None
    record.pop("starting_attempts", None)
    record["status"] = "stopped" if record.get("desired") else "disabled"
    if record["provider"] == "ngrok":
        ngrok.stop(client, record, registry)
    else:
        cloudflare.stop(client, record, registry, delete=delete)
        if record["id"] in registry.data.get("cleanup", {}):
            # A new allocation must not reuse a remote name awaiting deletion.
            record["id"] = uuid.uuid4().hex


def _check_hostname(
    settings: Settings, registry: store.Registry, key: str, hostname: str
) -> None:
    if (
        settings.tunnel.provider == "cloudflare"
        and hostname
        and not hostname.endswith("." + settings.tunnel.cloudflare_domain)
    ):
        raise FlowError("The hostname must be below the configured Cloudflare domain.")
    requested_domain = hostname or (
        settings.tunnel.ngrok_domain if settings.tunnel.provider == "ngrok" else ""
    )
    if requested_domain:
        for other_key, other in registry.publications.items():
            other_domain = other.get("reserved_host")
            if (
                other_key != key
                and other.get("desired")
                and requested_domain == other_domain
            ):
                raise ConflictError(
                    "This hostname is already assigned to another environment. Unpublish it or choose another hostname."
                )


def _reserve_host(
    client: Any,
    settings: Settings,
    team: TeamSettings,
    record: dict[str, Any],
    registry: store.Registry,
    host: str,
) -> None:
    """Commit a reservation under the same hostname lock as Traefik routes."""
    host = validate_domain(host)
    with keyed_mutex("public-route:" + host, settings.base_data_dir):
        index = build_name_index(settings, client=client)
        if index.live.get(host) == (team.team_id, "tunnel", record["env_name"]):
            del index.live[host]
        assert_public_hostname_free(settings, host, own_team=team.team_id, index=index)
        # Another process may already be serving new zones for the same
        # team IDs, while this one's restart is still pending.
        if settings.toml_path:
            current = _disk_settings(settings.toml_path)
            assert_public_hostname_free(
                current, host, own_team=team.team_id, index=index
            )
        record.update(reserved_host=host, reserved_provider=settings.tunnel.provider)
        registry.save()


def _reconcile(
    client: Any,
    settings: Settings,
    team: TeamSettings,
    record: dict[str, Any],
    registry: store.Registry,
) -> None:
    record["error"] = ""
    active = _config(settings)
    # A token/image rotation in the same account can reuse the owned tunnel.
    # In particular, a revoked previous API token must not prevent recovery.
    if record["provider"] == active["provider"] == "cloudflare" and all(
        record["config"].get(key) == active.get(key)
        for key in ("cloudflare_account_id", "cloudflare_zone_id", "cloudflare_domain")
    ):
        record["config"] = active
    changed = record["config"] != active
    if changed or not record.get("desired") or settings.tunnel.provider == "none":
        _stop(client, record, registry, delete=True)
        if not record.get("desired"):
            registry.publications.pop(store.key(team.team_id, record["env_name"]), None)
            return
        if settings.tunnel.provider == "none":
            record.update(provider="none", config=active, status="disabled", url=None)
            return
        if record.get("hostname_provider", record["provider"]) != active["provider"]:
            record["hostname"] = ""
        fixed_host = record.get("hostname") or settings.tunnel.ngrok_domain
        if record.get("reserved_provider") != active["provider"] or (
            active["provider"] == "ngrok"
            and fixed_host != record.get("reserved_host")
            and (fixed_host or not record.get("discovery_token_hash"))
        ):
            record.pop("reserved_host", None)
        # Reserve the hostname before adopting the new config. Otherwise two
        # publications switching to the same fixed domain could both claim it.
        record["status"] = "starting"
        _check_hostname(
            settings,
            registry,
            store.key(team.team_id, record["env_name"]),
            record.get("hostname", ""),
        )
        record.update(provider=active["provider"], config=active, url=None)
    # Close all old providers before opening any connector for the new one.
    if any(
        other.get("connector") and other["provider"] != active["provider"]
        for other in registry.publications.values()
    ):
        record["status"] = "starting"
        return
    try:
        container = _odoo(client, settings, team, record["env_name"])
    except NotFoundError:
        # Recreates hold the environment lock. A missing container observed
        # here is an abandoned/deleted environment, not an in-flight rebuild.
        record["desired"] = False
        registry.save()
        _stop(client, record, registry, delete=True)
        registry.publications.pop(store.key(team.team_id, record["env_name"]), None)
        return
    if container.status != "running":
        _stop(client, record, registry)
        return
    try:
        _prepare(container, record)
    except Exception:
        if record.get("connector"):
            _stop(client, record, registry)
        raise
    host = container.name
    if len(host) > 63:
        # Docker registers the short container ID on user-defined networks.
        network = get_team_network_name(team.team_id, settings.prefix)
        endpoint = container.attrs["NetworkSettings"]["Networks"][network]
        host = container.id[:12]
        if host not in (endpoint.get("DNSNames") or endpoint.get("Aliases") or []):
            raise FlowError(
                "Odoo has no short Docker DNS alias. Use a shorter environment name."
            )
    upstream = f"http://{host}:8069"
    url: str | None
    try:
        if settings.tunnel.provider == "ngrok":
            configured = record.get("hostname") or settings.tunnel.ngrok_domain
            # A rotated token may still own the same domain. Keep its
            # reservation until a successful probe can replace it atomically.
            token_hash = containers.fingerprint(settings.tunnel.ngrok_authtoken)
            host = configured
            if not host and record.get("discovery_token_hash") == token_hash:
                host = record.get("reserved_host", "")
            if not host:
                # Learn the account-assigned URL without forwarding any traffic
                # to Odoo. The next call replaces this loopback-only upstream
                # with the real one under the explicitly reserved hostname.
                probe = ngrok.publish(
                    client, settings, team, record, registry, "http://127.0.0.1:1", ""
                )
                host = validate_domain(urlsplit(probe).hostname or "")
            _reserve_host(client, settings, team, record, registry, host)
            record["discovery_token_hash"] = None if configured else token_hash
            url = ngrok.publish(
                client, settings, team, record, registry, upstream, host
            )
            if validate_domain(urlsplit(url).hostname or "") != host:
                raise ConflictError(
                    "ngrok returned a different hostname than requested."
                )
        else:
            if settings.tunnel.provider == "cloudflare":
                _reserve_host(
                    client,
                    settings,
                    team,
                    record,
                    registry,
                    cloudflare.managed_hostname(record),
                )
            url = cloudflare.publish(client, settings, team, record, registry, upstream)
    except ngrok.AgentStarting:
        # Give a cold agent two more sweeps to connect. A stuck session
        # then follows the normal error and retry path.
        record["starting_attempts"] = record.get("starting_attempts", 0) + 1
        if record["starting_attempts"] >= 3:
            _stop(client, record, registry)
            raise FlowError(
                "ngrok did not become ready. Check the authtoken and outbound connection."
            ) from None
        record.update(url=None, status="starting", retry_at=0)
        return
    except Exception:
        if record.get("connector"):
            _stop(client, record, registry)
        raise
    record.pop("starting_attempts", None)
    record.update(
        url=url, status="published" if url else "starting", failures=0, retry_at=0
    )


def _attempt(
    client: Any,
    settings: Settings,
    team: TeamSettings,
    record: dict[str, Any],
    registry: store.Registry,
) -> None:
    try:
        _reconcile(client, settings, team, record, registry)
    except Exception as exc:
        # Provider messages are deliberately bounded/scrubbed. Docker errors
        # can contain a complete create request, including credentials.
        message = (
            str(exc)
            if isinstance(exc, FlowError)
            else "Tunnel operation failed. Check Docker and the provider settings, then retry."
        )
        for config in (record.get("config", {}), asdict(settings.tunnel)):
            for key, value in config.items():
                if "token" in key and value:
                    message = message.replace(value, "[redacted]")
        failures = record.get("failures", 0) + 1
        record.update(
            status="error",
            error=message,
            url=None,
            failures=failures,
            retry_config=containers.fingerprint(_config(settings)),
            retry_at=time.time() + min(60, 2 ** min(failures, 6)),
        )
        logger.warning(
            "Public Odoo link for team %s environment %s: %s",
            team.team_id,
            record["env_name"],
            message,
        )


def publish(
    settings: Settings, team: TeamSettings, env_name: str, hostname: str = ""
) -> dict[str, Any]:
    settings = _live_settings(settings)
    settings.tunnel.validate()
    if team.team_id not in settings.teams:
        raise FlowError("This team is no longer configured.")
    if settings.tunnel.provider == "none":
        raise FlowError("Select a tunnel provider in Server settings → Tunnels first.")
    hostname = hostname.strip().lower()
    if hostname:
        try:
            hostname = validate_domain(hostname)
        except ValueError as exc:
            raise FlowError("Enter a hostname without a scheme, path or port.") from exc
        if settings.tunnel.provider == "cloudflare_quick":
            raise FlowError("Quick Tunnel assigns its own temporary hostname.")
    client = get_client()
    container = _odoo(client, settings, team, env_name)
    if container.status != "running":
        raise FlowError("Start the Odoo environment before publishing it.")
    with _registry(settings, team.team_id, env_name, _server_stop) as registry:
        key = store.key(team.team_id, env_name)
        _check_hostname(settings, registry, key, hostname)
        record = registry.publications.get(key)
        if record and not record.get("desired"):
            # A previous environment under this name may still own remote DNS.
            _stop(client, record, registry, delete=True)
            record = None
        if record is None:
            record = {
                "id": uuid.uuid4().hex,
                "team_id": team.team_id,
                "env_name": env_name,
                "provider": settings.tunnel.provider,
                "config": _config(settings),
            }
            registry.publications[key] = record
        elif record.get("hostname", "") != hostname:
            _stop(client, record, registry, delete=True)
            record.pop("reserved_host", None)
        record.update(
            desired=True,
            hostname=hostname,
            hostname_provider=settings.tunnel.provider,
            status="starting",
            error="",
            retry_at=0,
        )
        registry.save()
        _attempt(client, settings, team, record, registry)
        return _payload(settings, record)


def unpublish(settings: Settings, team: TeamSettings, env_name: str) -> dict[str, Any]:
    # Revocation must still work when the current config file is unreadable.
    with suppress(FlowError):
        settings = _live_settings(settings)
    if not store.exists(settings):
        _odoo(get_client(), settings, team, env_name)
        return _payload(settings, None)
    with _registry(settings, team.team_id, env_name) as registry:
        record = registry.publications.get(store.key(team.team_id, env_name))
        if record is None:
            _odoo(get_client(), settings, team, env_name)
        else:
            record["desired"] = False
            registry.save()
            _attempt(get_client(), settings, team, record, registry)
            if record.get("status") == "error":
                return _payload(settings, record)
    return _payload(settings, None)


def pause_environment(
    settings: Settings, team: TeamSettings, env_name: str, *, delete: bool = False
) -> None:
    """Called under the environment lock, before removing/stopping Odoo.

    A true deletion revokes the desired publication before any local teardown:
    a later unrelated environment with the same name must never inherit it.
    A recreate keeps the desired state and the named Cloudflare resources.
    """
    # Callers hold this environment's lock. An unpublished environment need
    # not wait for another team's in-flight provider request.
    key = store.key(team.team_id, env_name)
    if not store.exists(settings) or key not in store.read(settings)["publications"]:
        return
    with _registry(settings, team.team_id, env_name) as registry:
        record = registry.publications.get(key)
        if record is None:
            return
        if delete:
            record["desired"] = False
            registry.save()
        # Local teardown depends on closing the connector, never on a remote
        # DNS/API request. Queue the remote resources for background cleanup.
        _stop(get_client(), record, registry, delete=delete)
        if delete:
            registry.publications.pop(key, None)


def _backing_off(settings: Settings, item: dict[str, Any]) -> bool:
    return bool(
        item.get("retry_at", 0) > time.time()
        and item.get("retry_config") == containers.fingerprint(_config(settings))
    )


def _needs_work(
    settings: Settings, team: TeamSettings, item: dict[str, Any], current: Settings
) -> bool:
    """Avoid taking the operator's environment lock for a healthy publication."""
    if _backing_off(settings, item):
        return False
    if item["config"] != _config(settings):
        return True
    if not item.get("desired"):
        return True
    if settings.tunnel.provider == "none":
        return False
    client = get_client()
    try:
        odoo = _odoo(client, settings, team, item["env_name"])
    except NotFoundError:
        return True
    if odoo.status != "running":
        return item.get("status") != "stopped" or bool(item.get("connector"))
    if item.get("status") != "published" or item.get("prepared_container") != _run_id(
        odoo
    ):
        return True
    if not item.get("connector"):
        return True
    # A sibling may have restarted with new team zones or static routes.
    # Check configuration only here. The guarded claim checks live routes.
    if host := item.get("reserved_host"):
        if any(
            find_owner(cfg, host, own_team=team.team_id, index=NameIndex())
            for cfg in (settings, current)
        ):
            return True
    connector = containers.get(client, item["connector"])
    if connector is None or connector.status != "running":
        return True
    if item["provider"] == "ngrok":
        status, data = containers.ngrok_request(
            connector, "GET", "/api/endpoints/" + item["id"]
        )
        return status != 200 or data.get("url") != item.get("url")
    return item.get("connector_run") != ":".join(_run_id(connector))


def _cleanup(settings: Settings, stop: threading.Event | None) -> None:
    """Retry detached Cloudflare resources without blocking the old env name."""
    for key, pending in store.read(settings).get("cleanup", {}).items():
        if stop is not None and stop.is_set():
            return
        if pending.get("retry_at", 0) > time.time():
            continue
        with store.Registry(settings) as registry:
            item = registry.data["cleanup"][key]
            config = item["config"]
            if (
                settings.tunnel.cloudflare_api_token
                and config["cloudflare_account_id"]
                == settings.tunnel.cloudflare_account_id
                and config["cloudflare_zone_id"] == settings.tunnel.cloudflare_zone_id
            ):
                config["cloudflare_api_token"] = settings.tunnel.cloudflare_api_token
            try:
                cloudflare.cleanup(item, registry)
            except Exception:
                item["retry_at"] = time.time() + 60
                logger.warning(
                    "Cloudflare cleanup pending for tunnel %s. Check the original account and zone permissions.",
                    key,
                )
            else:
                del registry.data["cleanup"][key]


def sweep(
    get_settings: Callable[[], Settings],
    locks: LockManager,
    stop: threading.Event | None = None,
) -> None:
    settings = get_settings()
    if not store.exists(settings):
        return
    current = _disk_settings(settings.toml_path) if settings.toml_path else settings
    settings = _live_settings(settings, current)
    snapshot = store.read(settings)
    for key, item in snapshot["publications"].items():
        if stop is not None and stop.is_set():
            return
        team_id = item["team_id"]
        team = settings.teams.get(team_id)
        try:
            if team and not _needs_work(settings, team, item, current):
                continue
        except Exception:
            pass  # Report the failure through the guarded path.
        try:
            locks.acquire_env(item["env_name"], team_id, operation="tunnel")
        except BusyError:
            continue
        try:
            settings = _live_settings(get_settings())
            with _registry(settings, team_id, item["env_name"], stop) as registry:
                record = registry.publications.get(key)
                if record is None or _backing_off(settings, record):
                    continue
                team = settings.teams.get(team_id)
                if team is None:
                    record["desired"] = False
                    registry.save()
                    team = TeamSettings(team_id=team_id)
                _attempt(get_client(), settings, team, record, registry)
        except Exception:
            logger.warning("Could not reconcile a public Odoo link.")
        finally:
            locks.release_env(item["env_name"], team_id)
    _cleanup(settings, stop)


class Worker:
    def __init__(self, get_settings: Callable[[], Settings], locks: LockManager):
        self.get_settings = get_settings
        self.locks = locks
        self.stop_event = threading.Event()
        self.presence: int | None = None

    def start(self) -> None:
        global _server_stop
        settings = self.get_settings()
        if not settings.base_data_dir:
            return
        self.presence = store.open_lock(settings, ".servers.lock")
        fcntl.flock(self.presence, fcntl.LOCK_SH)
        _server_stop = self.stop_event
        self.thread = threading.Thread(
            target=self._lead,
            args=(settings,),
            name="oduflow-tunnels",
            daemon=True,
        )
        self.thread.start()

    def install(self, app: Any) -> None:
        lifespan = app.router.lifespan_context

        @asynccontextmanager
        async def with_tunnels(application: Any) -> AsyncIterator[Any]:
            async with lifespan(application) as state:
                self.start()
                try:
                    yield state
                finally:
                    await asyncio.to_thread(self.stop)

        app.router.lifespan_context = with_tunnels

    def stop(self) -> None:
        self.stop_event.set()
        presence, self.presence = self.presence, None
        if presence is None:
            return
        try:
            # The MCP client can terminate stdio after just two seconds.
            # Do not wait for a remote API or an in-flight image pull.
            self.thread.join(timeout=0.25)
            try:
                fcntl.flock(presence, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return  # A sibling server can take over.
            settings = self.get_settings()
            if not store.exists(settings):
                return
            snapshot = store.read(settings)
            names = {
                item["connector"]
                for item in snapshot["publications"].values()
                if item.get("connector")
            }
            closed = set()
            for name in names:
                try:
                    containers.remove(
                        get_client(), name, snapshot["instance"], immediate=True
                    )
                    closed.add(name)
                except Exception:
                    logger.warning("Could not stop a tunnel connector during shutdown.")
            # Docker removal can race a final checkpoint. Mark only connectors
            # we actually closed, against the latest registry contents.
            with (
                keyed_mutex("tunnel-registry", settings.base_data_dir),
                store.Registry(settings) as registry,
            ):
                for record in registry.publications.values():
                    if record.get("connector") in closed:
                        record.pop("connector")
                        record.update(url=None, status="stopped")
        finally:
            os.close(presence)

    def _lead(self, settings: Settings) -> None:
        fd = store.open_lock(settings, ".worker.lock")
        try:
            while not self.stop_event.is_set():
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    self.stop_event.wait(5)
            else:
                return
            while not self.stop_event.is_set():
                try:
                    sweep(self.get_settings, self.locks, self.stop_event)
                except Exception:
                    # Never log an external exception containing credentials.
                    logger.warning("Could not reconcile public Odoo links; will retry.")
                self.stop_event.wait(5)
        finally:
            os.close(fd)

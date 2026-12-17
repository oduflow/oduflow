"""Per-environment MCP access tokens.

Each environment gets a personal Bearer token authorizing the scoped MCP
endpoint ``/mcp/<env>`` (single-environment access). That endpoint is
Bearer-only — the OAuth flow (client_id/secret) is wired only for the
team-wide ``/mcp`` endpoint.

The token lives in a per-team registry next to ``shares.json``:

    {"<env>": {"token": "...", "created_at": iso}}

the same model as the dashboard share secret (``oduflow.env_share``), and for
the same reason: state keyed by the environment *name* survives container
recreation, while a Docker label is frozen at container creation. Tokens
originally shipped as the ``oduflow.mcp_token`` container label, which rotated
on every recreate and broke configured MCP clients; startup migration
``0012-env-mcp-token-registry`` copies the labels here, after which the label
is inert.

Lifecycle: minted at environment create, carried across recreate and rename,
revoked on delete. So an MCP client configured once keeps working for as long
as an environment of that name exists. Records are keyed by the spelling the
environment was created under, but ``feature/x`` and ``feature-x`` address
the same environment (``naming.env_key``): revoke and rename act on every
spelling, so deleting through one spelling cannot leave a token minted under
another to authenticate against the next environment of that name.

The file holds credentials, so it is written 0600, with the same concurrency
discipline as the sibling registries (per-path thread mutex + flock, unique
temp file per write).

Reading is deliberately asymmetric. Token resolution treats an unreadable
registry as "no tokens", so a request fails closed; the read-modify-write
behind a mutation refuses to proceed instead, because rebuilding the file from
an empty dict would silently wipe every other environment's token.

``resolve_token`` maps an incoming token to a ``(team_id, env_name)`` pair:

- a team ``auth_token`` from settings -> ``(team_id, None)``  [full access]
- a registry token -> ``(team_id, env_name)``  [scoped]

Resolution must stay cheap on the hot path: token verification runs on *every*
HTTP request. Lookups are served from an in-memory reverse map per registry
file, revalidated with one ``os.stat`` per team and rebuilt only when a file
actually changed, so an unauthenticated token flood costs stats, not reads.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator

from oduflow.naming import same_env_names
from oduflow.settings import Settings, TeamSettings, secret_matches

logger = logging.getLogger("oduflow")

# Read only by startup migration 0012.
MCP_TOKEN_LABEL = "oduflow.mcp_token"

_FILENAME = "mcp_tokens.json"

_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}

_cache_lock = threading.Lock()
# path -> ((st_ino, st_mtime_ns, st_size), {token: env_name})
_cache: dict[str, tuple[tuple[int, int, int], dict[str, str]]] = {}
# Registries whose last read failed. A read error is deliberately not cached
# as an empty map (see _reverse_map), and token lookups run on every HTTP
# request, so this keeps the warning to one per outage instead of one per
# request. Guarded by _cache_lock.
_read_errors: set[str] = set()


def tokens_path(team: TeamSettings) -> str:
    return os.path.join(team.data_dir, _FILENAME)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generate_token() -> str:
    """Generate a fresh access token."""
    return secrets.token_urlsafe(32)


def _thread_lock(path: str) -> threading.Lock:
    with _locks_guard:
        lock = _path_locks.get(path)
        if lock is None:
            lock = threading.Lock()
            _path_locks[path] = lock
        return lock


@contextmanager
def _file_lock(path: str) -> Iterator[None]:
    with _thread_lock(path):
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd = os.open(path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _read(path: str, *, strict: bool = False) -> dict[str, dict[str, Any]]:
    """The stored records. Only a missing file is an empty registry; an
    unreadable one raises OSError (never checked with os.path.isfile, which
    also answers False when the file cannot be reached)."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        if strict:
            raise
        # Unparseable (a truncated write, a hand-edit). Treat as "no tokens"
        # and let a mutation write over it.
        logger.warning("Ignoring malformed MCP token registry %s: %s", path, e)
        return {}
    if strict and (
        not isinstance(data, dict)
        or not all(isinstance(v, dict) for v in data.values())
    ):
        raise ValueError("Malformed access registry")
    if not isinstance(data, dict):
        # Valid JSON of the wrong shape, e.g. `null`. Same treatment.
        logger.warning("Ignoring malformed MCP token registry %s", path)
        return {}
    return {k: dict(v) for k, v in data.items() if isinstance(v, dict)}


def _load(path: str) -> dict[str, dict[str, Any]]:
    """``_read`` for a lookup: a registry that cannot be read means "no
    tokens", so the request fails closed rather than erroring."""
    try:
        return _read(path)
    except OSError as e:
        logger.warning("Could not load MCP token registry %s: %s", path, e)
        return {}


def _save(path: str, records: dict[str, dict[str, Any]]) -> None:
    dir_name = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="mcp_tokens.", suffix=".tmp", dir=dir_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(records, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def _mutate(
    team: TeamSettings,
    fn: Callable[[dict[str, dict[str, Any]]], bool],
    *,
    strict: bool = False,
) -> None:
    """Run ``fn(records)`` under the lock; save when it returns True.

    Not best-effort: a lost write here means a credential the caller is about
    to hand out would never authenticate — and a lost *read* would drop every
    other environment's token — so OSError propagates and nothing is written.
    """
    if not team.data_dir:
        raise ValueError("Team data_dir is required for environment MCP tokens.")
    path = tokens_path(team)
    with _file_lock(path):
        records = _read(path, strict=strict)
        if fn(records):
            _save(path, records)


def get(team: TeamSettings, env_name: str) -> str | None:
    """The environment's MCP token, or None when it has none."""
    if not team.data_dir:
        return None
    record = _load(tokens_path(team)).get(env_name)
    if not record or not isinstance(record.get("token"), str):
        return None
    token: str = record["token"]
    return token


def create_or_get(team: TeamSettings, env_name: str) -> str:
    """Return the environment's MCP token, minting one on first use."""
    token = ""

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        # Decide under the lock: two concurrent creates must end up with the
        # same token, and the value returned must be the one stored.
        nonlocal token
        record = records.get(env_name)
        if record and isinstance(record.get("token"), str):
            token = record["token"]
            return False
        token = generate_token()
        records[env_name] = {"token": token, "created_at": _now_iso()}
        return True

    _mutate(team, fn)
    return token


def adopt(team: TeamSettings, env_name: str, token: str) -> None:
    """Record an existing (legacy label) token, unless one is already stored."""

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        record = records.get(env_name)
        if record and isinstance(record.get("token"), str):
            return False
        records[env_name] = {"token": token, "created_at": _now_iso()}
        return True

    _mutate(team, fn)


def revoke(team: TeamSettings, env_name: str) -> bool:
    """Drop the token record under any spelling of the name. Returns whether
    the environment had one."""
    removed = False

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        nonlocal removed
        names = same_env_names(records, env_name)
        for name in names:
            del records[name]
        removed = bool(names)
        return removed

    _mutate(team, fn, strict=True)
    return removed


def remove(team: TeamSettings, env_name: str) -> str | None:
    """Revoke idempotently and return a sanitized error for the caller to surface."""
    if not team.data_dir:
        # The team keeps no registry, so there is nothing to drop and nothing
        # to warn about (same answer as get()).
        return None
    try:
        revoke(team, env_name)
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not revoke the MCP token of '%s': %s",
            env_name,
            e,
            extra={"env_name": env_name},
        )
        # The message reaches MCP clients and the dashboard; the registry path
        # inside the OSError stays in the log.
        reason = getattr(e, "strerror", None) or "the registry is not accessible"
        return f"Failed to revoke the MCP token of '{env_name}': {reason}"
    return None


def rename(team: TeamSettings, old_name: str, new_name: str) -> None:
    """Carry the token over to a renamed environment: the ``/mcp/<env>`` path
    changes with the name, but the Bearer credential stays valid."""

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        # Callers pass the environment's recorded name (update_environment
        # refuses any other spelling), so a record under another spelling of
        # either name is a deleted environment's: drop it, never carry it over.
        record = records.pop(old_name, None)
        stale = set(same_env_names(records, old_name))
        stale |= set(same_env_names(records, new_name))
        for name in stale:
            del records[name]
        if record is not None:
            records[new_name] = record
        return record is not None or bool(stale)

    try:
        _mutate(team, fn)
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not move MCP token record '%s' -> '%s': %s", old_name, new_name, e
        )


def _reverse_map(team: TeamSettings) -> dict[str, str]:
    """``{token: env_name}`` for one team, cached until its file changes."""
    path = tokens_path(team)
    try:
        st = os.stat(path)
    except OSError:
        with _cache_lock:
            _cache.pop(path, None)
            _read_errors.discard(path)
        return {}
    # os.replace swaps in a fresh inode, so this key changes on every write
    # even within one mtime granule.
    key = (st.st_ino, st.st_mtime_ns, st.st_size)
    with _cache_lock:
        cached = _cache.get(path)
        if cached is not None and cached[0] == key:
            return cached[1]
    try:
        records = _read(path)
    except OSError as e:
        # Fail closed, but do not cache it: chmod leaves ino/mtime/size alone,
        # so a cached empty map would keep every token dead long after the
        # operator fixed the permissions. Logged once per outage instead,
        # because this runs on every request.
        with _cache_lock:
            _cache.pop(path, None)
            first = path not in _read_errors
            _read_errors.add(path)
        if first:
            logger.warning("Could not load MCP token registry %s: %s", path, e)
        return {}
    with _cache_lock:
        _read_errors.discard(path)
    reverse = {
        record["token"]: env_name
        for env_name, record in records.items()
        if isinstance(record.get("token"), str)
    }
    with _cache_lock:
        _cache[path] = (key, reverse)
    return reverse


def resolve_token(settings: Settings, token: str) -> tuple[str, str | None] | None:
    """Resolve a presented token to ``(team_id, env_name)``.

    Returns ``(team_id, None)`` for a team ``auth_token`` (full access),
    ``(team_id, env_name)`` for a per-environment token (scoped access), or
    ``None`` if the token is unknown.

    Async callers should offload registry I/O with resolve_token_async.
    """
    if not token:
        return None
    # 1. Team tokens (static, from settings) — never touches disk.
    for team_id, team in settings.teams.items():
        if team.auth_token and secret_matches(team.auth_token, token):
            return (team_id, None)
    # 2. Env tokens from the per-team registries (stat-validated cache).
    for team_id, team in settings.teams.items():
        if not team.data_dir:
            continue
        env_name = _reverse_map(team).get(token)
        if env_name is not None:
            return (team_id, env_name)
    return None


async def resolve_token_async(
    settings: Settings, token: str
) -> tuple[str, str | None] | None:
    """Async wrapper that offloads :func:`resolve_token` to a worker thread."""
    import anyio

    return await anyio.to_thread.run_sync(resolve_token, settings, token)


def invalidate_cache() -> None:
    """Drop the cached reverse maps; the next lookup re-reads the registries."""
    with _cache_lock:
        _cache.clear()
        _read_errors.clear()

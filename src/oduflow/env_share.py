"""Per-environment dashboard share secrets.

An operator can hand a client a link to *one* environment's dashboard —
``https://<team-host>/env/<name>?key=<secret>`` — which opens the scoped UI
described in ``oduflow.ui_scope``. This module owns the secret behind that
link.

The secret is deliberately NOT a Docker label (the model used by
``env_tokens`` for the scoped MCP endpoint): labels cannot be added to a live
container, so environments created before this feature would never be
shareable. It lives instead in a per-team registry next to ``ports.json`` and
``activity.json``:

    {"<env>": {"secret": "...", "created_at": iso}}

That keeps sharing available for existing environments, survives container
recreation, and gives the operator per-environment revoke and rotate. The file
holds credentials, so it is written 0600 (the sibling registries are 0644).

Writes follow the same concurrency discipline as those registries: a per-path
mutex for threads plus an flock for sibling processes, and a unique temp file
per write.

Reading is deliberately asymmetric. An access check treats an unreadable
registry as "no shares", so a link fails closed; the read-modify-write behind
a mutation refuses to proceed instead, because rebuilding the file from an
empty dict would silently wipe every other environment's secret.
"""

from __future__ import annotations

import fcntl
import json
import logging
import os
import secrets
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from typing import Any, Callable, Iterator
from urllib.parse import quote

from starlette.requests import Request

from oduflow import ui_scope
from oduflow.naming import same_env_names
from oduflow.request_origin import request_origin
from oduflow.settings import Settings, TeamSettings, secret_matches

logger = logging.getLogger("oduflow")

_FILENAME = "shares.json"

_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}


def dashboard_base_url(settings: Settings, team: TeamSettings, request: Request) -> str:
    """Traefik serves the dashboard on the team host, port mode on the request origin."""
    if settings.routing_mode == "traefik":
        return f"{settings.public_scheme_for(team)}://{team.hostname}"
    return request_origin(request)


def share_url(base: str, env_name: str, secret: str) -> str:
    page = ui_scope.PAGE_PREFIX + quote(env_name, safe="/")
    return f"{base}{page}?key={quote(secret, safe='')}"


def shares_path(team: TeamSettings) -> str:
    return os.path.join(team.data_dir, _FILENAME)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def generate_secret() -> str:
    """Generate a fresh share secret (the ``key`` in a share link)."""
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


def _read(path: str) -> dict[str, dict[str, Any]]:
    """The stored records. Only a missing file is an empty registry; an
    unreadable one raises OSError (never checked with os.path.isfile, which
    also answers False when the file cannot be reached)."""
    try:
        with open(path) as f:
            data = json.load(f)
    except FileNotFoundError:
        return {}
    except ValueError as e:
        # Unparseable (a truncated write, a hand-edit). Treat as "no shares"
        # and let a mutation write over it.
        logger.warning("Ignoring malformed share registry %s: %s", path, e)
        return {}
    if not isinstance(data, dict):
        # Valid JSON of the wrong shape, e.g. `null`. Same treatment.
        logger.warning("Ignoring malformed share registry %s", path)
        return {}
    return {k: dict(v) for k, v in data.items() if isinstance(v, dict)}


def _load(path: str) -> dict[str, dict[str, Any]]:
    """``_read`` for an access check: a registry that cannot be read means
    "no shares", so the link fails closed rather than erroring."""
    try:
        return _read(path)
    except OSError as e:
        logger.warning("Could not load share registry %s: %s", path, e)
        return {}


def _save(path: str, records: dict[str, dict[str, Any]]) -> None:
    dir_name = os.path.dirname(path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="shares.", suffix=".tmp", dir=dir_name)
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
    team: TeamSettings, fn: Callable[[dict[str, dict[str, Any]]], bool]
) -> None:
    """Run ``fn(records)`` under the lock; save when it returns True.

    Unlike activity tracking this is not best-effort: a failed read or write
    means the operator would be shown a link that does not work (or, worse,
    that the records this replaces are lost), so OSError propagates and
    nothing is written.
    """
    if not team.data_dir:
        raise ValueError("Team data_dir is required for environment sharing.")
    path = shares_path(team)
    with _file_lock(path):
        records = _read(path)
        if fn(records):
            _save(path, records)


def get(team: TeamSettings, env_name: str) -> dict[str, Any] | None:
    """The share record for an environment, or None when it is not shared."""
    if not team.data_dir:
        return None
    record = _load(shares_path(team)).get(env_name)
    if not record or not isinstance(record.get("secret"), str):
        return None
    return record


def create_or_get(team: TeamSettings, env_name: str) -> str:
    """Return the environment's share secret, minting one on first use."""
    existing = get(team, env_name)
    if existing:
        secret: str = existing["secret"]
        return secret
    fresh = generate_secret()

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        # Re-check under the lock: two operators opening the Share modal at
        # once must end up with the same link, not overwrite each other.
        record = records.get(env_name)
        if record and isinstance(record.get("secret"), str):
            return False
        records[env_name] = {"secret": fresh, "created_at": _now_iso()}
        return True

    _mutate(team, fn)
    current = get(team, env_name)
    return current["secret"] if current else fresh


def rotate(team: TeamSettings, env_name: str) -> str:
    """Replace the share secret, invalidating the old link and live sessions."""
    fresh = generate_secret()

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        records[env_name] = {"secret": fresh, "created_at": _now_iso()}
        return True

    _mutate(team, fn)
    return fresh


def revoke(team: TeamSettings, env_name: str) -> bool:
    """Drop the share record under any spelling of the name (``feature/x`` and
    ``feature-x`` address one environment, see ``naming.env_key``). Returns
    whether the environment was shared."""
    removed = False

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        nonlocal removed
        names = same_env_names(records, env_name)
        for name in names:
            del records[name]
        removed = bool(names)
        return removed

    _mutate(team, fn)
    return removed


def logout_session(
    team: TeamSettings, env_name: str, cookie_digest: str, expires_at: float
) -> None:
    """Invalidate one browser cookie, including on other server processes.

    Store only its hash, never the cookie. Expired entries are pruned on the
    next logout; rotating/revoking the link discards the entire record.
    """

    def fn(records: dict[str, dict[str, Any]]) -> bool:
        record = records.get(env_name)
        if record is None:
            return False
        now = time.time()
        previous = record.get("logged_out_sessions", {})
        record["logged_out_sessions"] = {
            digest: expiry for digest, expiry in previous.items() if expiry > now
        }
        record["logged_out_sessions"][cookie_digest] = expires_at
        return True

    _mutate(team, fn)


def verify(team: TeamSettings, env_name: str, key: str) -> bool:
    """Whether ``key`` is the environment's current share secret."""
    if not key:
        return False
    record = get(team, env_name)
    if not record:
        return False
    return secret_matches(str(record["secret"]), key)


def remove(team: TeamSettings, env_name: str) -> str | None:
    """Drop the record of a deleted environment.

    Non-fatal: by the time this runs the environment is already gone, so a
    failure must not abort the teardown. It is not invisible either — the
    returned message is surfaced to the operator, because a surviving record
    would make a future environment of this name reachable with the old link.
    """
    if not team.data_dir:
        # The team keeps no registry, so there is nothing to drop and nothing
        # to warn about (same answer as get()).
        return None
    try:
        revoke(team, env_name)
    except (OSError, ValueError) as e:
        logger.warning(
            "Could not revoke the share link of '%s': %s",
            env_name,
            e,
            extra={"env_name": env_name},
        )
        # The message reaches MCP clients and the dashboard; the registry path
        # inside the OSError stays in the log.
        reason = getattr(e, "strerror", None) or "the registry is not accessible"
        return f"Failed to revoke the share link of '{env_name}': {reason}"
    return None


def rename(team: TeamSettings, old_name: str, new_name: str) -> None:
    """Carry a share over to a renamed environment: the link's path changes
    with the name, but the secret the operator already handed out stays
    valid."""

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
            "Could not move share record '%s' -> '%s': %s", old_name, new_name, e
        )

"""File-backed tokens for pushing an Odoo.sh backup into a template.

The dashboard mints a token bound to a target template name; the
`import-odoo.sh` client running in the Odoo.sh shell presents that token on every
ingest call. A token expires after 15 minutes without use, so a copy left in the
terminal scrollback is useless afterwards. Every accepted ingest request moves
that deadline forward, so an upload that keeps sending data may run longer than
15 minutes, up to an absolute limit of 24 hours after the token was minted.

Each token is one JSON file under ``<team.data_dir>/import_tokens/<token>.json``.
The token carries auth, the target template, the selected addon error policy
and whether the import is database-only; it deliberately does NOT store upload
progress. Resume is instead derived from what is actually staged on disk in the
template directory (see ``web_ui``), so a re-run — even with a freshly minted
token after the previous one expired mid-upload — continues where it left off
instead of restarting.

An expired token's file stays until its absolute limit has passed, so a client
retrying with it keeps hearing "expired" rather than "unknown token".
"""

from __future__ import annotations

import json
import os
import re
import secrets
import threading
import time

from oduflow import fsutil
from oduflow.errors import NotFoundError, PrerequisiteNotMetError
from oduflow.settings import Settings, TeamSettings

# token_urlsafe(24) yields 32 url-safe chars; accept that shape only so a token
# taken from the URL/header can never be a path-traversal segment.
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{16,64}$")
# A token unused for this long expires.
IDLE_TTL_SECONDS = 15 * 60
# No amount of activity keeps a token valid past this age.
MAX_LIFETIME_SECONDS = 24 * 60 * 60
_lock = threading.Lock()

ADDON_ERROR_POLICY_STRICT = "strict"
ADDON_ERROR_POLICY_BEST_EFFORT = "best_effort"
ADDON_ERROR_POLICIES = frozenset(
    {ADDON_ERROR_POLICY_STRICT, ADDON_ERROR_POLICY_BEST_EFFORT}
)

EXPIRED_MESSAGE = (
    "Import token has expired: it was not used for 15 minutes or is more than "
    "24 hours old. Generate a new one from the dashboard; the import resumes "
    "from the parts already uploaded."
)


class InvalidImportTokenError(NotFoundError):
    """The token is malformed, was never minted, or was used up by finalize."""


class ExpiredImportTokenError(PrerequisiteNotMetError):
    """The token exists but has expired."""


def _tokens_dir(team: TeamSettings) -> str:
    return os.path.join(team.data_dir, "import_tokens")


def _token_path(team: TeamSettings, token: str) -> str:
    return os.path.join(_tokens_dir(team), f"{token}.json")


def _number(record: dict[str, object], key: str) -> float | None:
    try:
        return float(record[key])  # type: ignore[arg-type]
    except (KeyError, TypeError, ValueError):
        return None


def _expires_at(record: dict[str, object]) -> float:
    # Default 0: a record without an expiry is treated as expired.
    return _number(record, "expires_at") or 0.0


def _max_expires_at(record: dict[str, object]) -> float:
    """The absolute deadline. A token minted before deadlines could move has
    none stored; it gets the same limit counted from its creation."""
    cap = _number(record, "max_expires_at")
    if cap is not None:
        return cap
    created = _number(record, "created_at")
    if created is not None:
        return created + MAX_LIFETIME_SECONDS
    return _expires_at(record)


def _idle_ttl(record: dict[str, object]) -> float:
    ttl = _number(record, "idle_ttl")
    return IDLE_TTL_SECONDS if ttl is None else ttl


def _is_expired(record: dict[str, object], now: float) -> bool:
    return min(_expires_at(record), _max_expires_at(record)) < now


def _write_locked(team: TeamSettings, record: dict[str, object]) -> None:
    path = _token_path(team, str(record["token"]))
    directory = _tokens_dir(team)
    os.makedirs(directory, mode=0o700, exist_ok=True)
    # Tighten pre-existing directories too. Filenames contain bearer tokens.
    os.chmod(directory, 0o700)
    fsutil.atomic_write_private_json(path, record)


def _read(path: str) -> dict[str, object] | None:
    try:
        with open(path) as f:
            record = json.load(f)
    except (OSError, ValueError):
        return None
    return record if isinstance(record, dict) else None


def _remove(team: TeamSettings, token: str) -> None:
    with _lock:
        try:
            os.remove(_token_path(team, token))
        except OSError:
            pass


def _cleanup_expired(team: TeamSettings, *, now: float) -> None:
    """Drop tokens past their absolute deadline, and unreadable token files.

    A token that only went idle is kept until then, so the client still gets
    "expired" for it rather than "unknown token"; it can no longer be used.
    """
    directory = _tokens_dir(team)
    if not os.path.isdir(directory):
        return
    for name in os.listdir(directory):
        if not name.endswith(".json"):
            continue
        path = os.path.join(directory, name)
        with _lock:
            record = _read(path)
            # Unreadable/garbage token file — drop it.
            if record is None or _max_expires_at(record) < now:
                try:
                    os.remove(path)
                except OSError:
                    pass


def create_token(
    team: TeamSettings,
    template_name: str,
    *,
    addon_error_policy: str = ADDON_ERROR_POLICY_STRICT,
    without_filestore: bool = False,
    ttl_seconds: int = IDLE_TTL_SECONDS,
    max_lifetime_seconds: int = MAX_LIFETIME_SECONDS,
    now: float | None = None,
) -> dict[str, object]:
    """Mint a token bound to ``template_name`` and persist it. Also reaps
    tokens past their absolute deadline so the directory does not grow
    unbounded.

    ``ttl_seconds`` is how long the token may go unused; ``max_lifetime_seconds``
    is how long activity can keep it valid.
    """
    from oduflow.naming import validate_template_name

    validate_template_name(template_name)
    if addon_error_policy not in ADDON_ERROR_POLICIES:
        raise ValueError("addon_error_policy must be 'strict' or 'best_effort'.")
    now = time.time() if now is None else now
    _cleanup_expired(team, now=now)
    max_expires_at = now + max_lifetime_seconds
    record: dict[str, object] = {
        "token": secrets.token_urlsafe(24),
        "team_id": team.team_id,
        "template_name": template_name,
        "addon_error_policy": addon_error_policy,
        "without_filestore": without_filestore,
        "created_at": now,
        "idle_ttl": ttl_seconds,
        "expires_at": min(now + ttl_seconds, max_expires_at),
        "max_expires_at": max_expires_at,
    }
    with _lock:
        _write_locked(team, record)
    return record


def _extend(
    team: TeamSettings, token: str, *, now: float, revive: bool
) -> dict[str, object] | None:
    """Move the idle deadline of a stored token to ``now`` + its idle TTL,
    never past its absolute deadline.

    Returns the stored record, or None when the token file is gone. Never
    recreates a removed token: finalize may invalidate it concurrently.
    ``revive`` also extends a token whose idle deadline has already passed.
    """
    path = _token_path(team, token)
    with _lock:
        record = _read(path)
        if record is None:
            return None
        cap = _max_expires_at(record)
        if cap < now or (not revive and _is_expired(record, now)):
            return record
        new_expiry = min(now + _idle_ttl(record), cap)
        if new_expiry > _expires_at(record) or "max_expires_at" not in record:
            record["expires_at"] = max(new_expiry, _expires_at(record))
            record["max_expires_at"] = cap
            _write_locked(team, record)
        return record


def load_token(
    settings: Settings, token: str, *, now: float | None = None
) -> tuple[TeamSettings, dict[str, object]]:
    """Resolve a token to ``(team, record)``, searching across all teams, and
    count this call as use: a valid token's idle deadline moves forward.

    Raises InvalidImportTokenError (a NotFoundError) for an unknown or
    malformed token and ExpiredImportTokenError (a PrerequisiteNotMetError)
    for an expired one.
    """
    if not token or not _TOKEN_RE.match(token):
        raise InvalidImportTokenError("Invalid or unknown import token.")
    now = time.time() if now is None else now
    for team in settings.teams.values():
        path = _token_path(team, token)
        if not os.path.isfile(path):
            continue
        record = _read(path)
        if record is None:
            raise InvalidImportTokenError("Invalid or unknown import token.")
        if _is_expired(record, now):
            raise ExpiredImportTokenError(EXPIRED_MESSAGE)
        extended = _extend(team, token, now=now, revive=False)
        if extended is None:  # finalized in the meantime
            raise InvalidImportTokenError("Invalid or unknown import token.")
        if _is_expired(extended, now):
            raise ExpiredImportTokenError(EXPIRED_MESSAGE)
        return team, extended
    raise InvalidImportTokenError("Invalid or unknown import token.")


def touch(team: TeamSettings, token: str, *, now: float | None = None) -> None:
    """Count a request that just finished as use of its token.

    The request was authenticated by ``load_token`` when it started. Receiving
    its body was activity, so the token is extended even if its idle deadline
    passed while a large body was streaming; the absolute deadline still holds.
    A token removed meanwhile (finalized) stays removed.
    """
    now = time.time() if now is None else now
    _extend(team, token, now=now, revive=True)


def invalidate(team: TeamSettings, token: str) -> None:
    """Delete a token (used once the import is finalized)."""
    _remove(team, token)

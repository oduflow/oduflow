"""In-memory tokens for the cross-subdomain Connect As landing.

Under traefik routing an environment lives on its own host
(``<slug>.<team-host>``), so the dashboard cannot set the env's ``session_id``
cookie directly: a parent-domain cookie would *not* override a stale host-only
``session_id`` Odoo may have left on the env host (they are distinct cookies per
RFC 6265, and the older one is sent first). Instead the browser is sent to
``https://<env-host>/oduflow-connect?token=...``. Traefik routes that path to
Oduflow (not Odoo), which redeems the token and sets ``session_id`` HOST-ONLY on
the env host — overriding any stale cookie.

A token stands for one of two things:

- **A minted session** (:func:`issue` / :func:`consume`) — the dashboard's
  "Open" button. The browser follows a redirect straight to the landing, so the
  session is minted up front and the first GET consumes the token.
- **A deferred grant** (:func:`issue_link` / :func:`peek_link` /
  :func:`discard`) — the ``connect_link`` MCP tool. The link travels through
  another application to a human and may never be opened, or be fetched first by
  a link scanner. So the token carries only *who to sign in as*; the Odoo session
  is minted when a browser redeems the link. Each successful mint spends one use.

The store is in-process (the server is single-process, like ``agent_sessions``);
entries are bound to the env host they were issued for.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass, field

from oduflow.env_tokens import generate_token
from oduflow.naming import slugify_branch

# Long enough to survive a couple of redirects and a slow tab open, short enough
# that a leaked link is useless almost immediately.
_TTL_SECONDS = 120.0

# A connect_link URL is relayed by an MCP client to a person, who has to notice
# and click it, so it gets a little longer than the dashboard's own redirect.
LINK_TTL_SECONDS = 300


@dataclass(frozen=True)
class LinkGrant:
    """What a ``connect_link`` token entitles its holder to.

    ``user`` is the selector exactly as :func:`odoo_ops.connect_as_user` takes it
    (a login, a numeric id, or ``""`` for the database's admin), so redemption
    resolves the user by the same rule that validated it when the link was
    issued. ``uid`` and ``login`` are what that resolved to then: redemption
    requires the same ``uid``; ``login`` is for display only.

    ``env_token`` identifies the environment itself: its scoped MCP token, which
    is revoked on delete and moves with a rename. :func:`discard_env_links` only
    reaches this process's store; comparing the token at redemption also catches
    an environment replaced by another process (``oduflow call``). Grants require a stored token.
    """

    team_id: str
    env_name: str
    user: str
    login: str
    uid: int
    env_token: str = field(repr=False)


@dataclass
class _Entry:
    host: str
    payload: str | LinkGrant
    expires_at: float
    remaining_uses: int


_lock = threading.Lock()
_store: dict[str, _Entry] = {}


def _now(now: float | None) -> float:
    return time.monotonic() if now is None else now


def _prune(now: float) -> None:
    for token in [t for t, entry in _store.items() if entry.expires_at <= now]:
        _store.pop(token, None)


def _put(
    env_host: str,
    payload: str | LinkGrant,
    ttl: float,
    now: float | None,
    max_uses: int = 1,
) -> str:
    ts = _now(now)
    token = generate_token()
    with _lock:
        _prune(ts)
        _store[token] = _Entry(
            env_host.lower(), payload, ts + ttl if ttl else float("inf"), max_uses
        )
    return token


def issue(env_host: str, session_id: str, *, now: float | None = None) -> str:
    """Store ``session_id`` bound to ``env_host`` and return a one-time token."""
    return _put(env_host, session_id, _TTL_SECONDS, now)


def consume(token: str, env_host: str, *, now: float | None = None) -> str | None:
    """Return the ``session_id`` for a valid session token, once.

    Returns ``None`` if the token is unknown, already used, expired, or was
    issued for a different host than the one now presenting it. A deferred
    ``connect_link`` token is not a session: it also yields ``None`` here and is
    left in place for :func:`peek_link`.
    """
    ts = _now(now)
    with _lock:
        _prune(ts)
        entry = _store.get(token)
        if entry is None or isinstance(entry.payload, LinkGrant):
            return None
        del _store[token]
    if entry.host != env_host.lower():
        return None
    return entry.payload


def issue_link(
    env_host: str,
    grant: LinkGrant,
    *,
    expires_in: int = LINK_TTL_SECONDS,
    max_uses: int = 1,
    now: float | None = None,
) -> str:
    """Issue a deferred grant. Zero disables the corresponding limit."""
    if not grant.env_token:
        raise ValueError("A sign-in link requires an environment token")
    if expires_in < 0 or max_uses < 0:
        raise ValueError("expires_in and max_uses must be non-negative")
    return _put(env_host, grant, expires_in, now, max_uses)


def peek_link(
    token: str, env_host: str, *, now: float | None = None
) -> LinkGrant | None:
    """Return the grant behind a valid ``connect_link`` token without using it up.

    Reading is deliberately free of side effects: showing the landing page (or a
    link scanner fetching it) must not spend the link. ``None`` if the token is
    unknown, exhausted, expired, presented on another host, or is a
    session token.
    """
    ts = _now(now)
    with _lock:
        _prune(ts)
        entry = _store.get(token)
    if entry is None or entry.host != env_host.lower():
        return None
    return entry.payload if isinstance(entry.payload, LinkGrant) else None


def record_link_use(token: str) -> None:
    """Spend one use after minting, while the caller holds the environment lock."""
    with _lock:
        entry = _store.get(token)
        if entry is not None and entry.remaining_uses:
            entry.remaining_uses -= 1
            if entry.remaining_uses == 0:
                del _store[token]


def discard_env_links(team_id: str, env_name: str) -> None:
    """Retire grants before a replacement environment can inherit its name."""
    env_key = slugify_branch(env_name)
    with _lock:
        for token, entry in list(_store.items()):
            grant = entry.payload
            if (
                isinstance(grant, LinkGrant)
                and grant.team_id == team_id
                and slugify_branch(grant.env_name) == env_key
            ):
                del _store[token]


def discard(token: str) -> None:
    """Remove a token whose link can never be redeemed."""
    with _lock:
        _store.pop(token, None)

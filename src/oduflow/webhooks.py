"""GitHub push webhooks → automatic production deploys.

``POST /api/webhooks/github`` (public path, no UI session): the request is
authenticated by its ``X-Hub-Signature-256`` HMAC instead. Each team's
secret is auto-generated with its first production and doubles as the team
resolver — the signature is verified against every team's secret and the
first match wins (team counts are single digits; the cost is nil).

On a ``push`` event the matching team's productions with the same
(normalized) repo URL + branch AND ``auto_update`` enabled are deployed in
background threads via :func:`production_ops.update_production` — with its
automatic code rollback. Dev environments are NEVER touched by webhooks.

Coalescing: pushes arriving while a deploy runs queue behind the
production's lock (blocking acquire with a timeout), and at most ONE
queued run is kept — the queued deploy pulls the latest state anyway, so
N rapid pushes collapse into at most one running + one pending deploy.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import threading
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from oduflow import production_registry
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger("oduflow")

# How long a webhook-triggered deploy waits for the production's lock
# before giving up (a snapshot or manual deploy may be running).
_LOCK_TIMEOUT_SECONDS = 30 * 60


@dataclass(frozen=True)
class _Target:
    repo: str
    branch: str
    created_at: str


# Only the latest matching target waits for the lock. Never retain entire
# webhook bodies (including commit messages) for the duration of a deploy.
_pending: dict[str, _Target] = {}
_guard = threading.Lock()


def normalize_repo_url(url: str) -> str:
    """Canonical form for repo matching: lowercase host, no scheme, no
    credentials, no trailing .git, no trailing slash.

    Handles https URLs and scp-like ssh syntax (git@host:owner/repo.git) —
    GitHub payloads carry both forms.
    """
    url = (url or "").strip()
    if not url:
        return ""
    if "://" not in url and ":" in url and "@" in url.split(":", 1)[0]:
        # scp-like: git@github.com:owner/repo.git
        userhost, _, path = url.partition(":")
        host = userhost.rpartition("@")[2]
        url = f"https://{host}/{path}"
    parsed = urlparse(url if "://" in url else f"https://{url}")
    host = (parsed.hostname or "").lower()
    path = parsed.path.rstrip("/")
    if host == "github.com":
        path = path.lower()
    if path.endswith(".git"):
        path = path[: -len(".git")]
    return f"{host}{path}"


def verify_signature(secret: str, body: bytes, signature_header: str) -> bool:
    """Validate GitHub's ``X-Hub-Signature-256: sha256=<hex>`` header."""
    if not secret or not signature_header:
        return False
    scheme, _, digest = signature_header.partition("=")
    if scheme.lower() != "sha256" or not digest:
        return False
    expected = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, digest.strip().lower())


def resolve_team(
    settings: Settings, body: bytes, signature_header: str
) -> TeamSettings | None:
    """The team whose webhook secret signed this request (None = no match)."""
    for team in settings.teams.values():
        try:
            secret = production_registry.get_webhook_secret(team)
        except Exception:
            continue
        if secret and verify_signature(secret, body, signature_header):
            return team
    return None


def match_productions(team: TeamSettings, payload: dict[str, Any]) -> list[str]:
    """Production names to auto-deploy for a push payload.

    Match rule: same branch (payload ref ``refs/heads/{branch}``), same
    normalized repo URL (any of clone_url / html_url / ssh_url / url), and
    ``auto_update`` enabled.
    """
    return sorted(_matching_targets(team, payload))


def _target(record: dict[str, Any]) -> _Target | None:
    if not record.get("auto_update"):
        return None
    return _Target(
        normalize_repo_url(str(record.get("repo_url", ""))),
        str(record.get("branch", "")),
        str(record.get("created_at", "")),
    )


def _current_target(team: TeamSettings, name: str) -> _Target | None:
    record = production_registry.list_productions(team).get(name)
    return _target(record) if record else None


def _matching_targets(
    team: TeamSettings, payload: dict[str, Any]
) -> dict[str, _Target]:
    if payload.get("deleted"):
        return {}
    ref = str(payload.get("ref", ""))
    if not ref.startswith("refs/heads/"):
        return {}
    branch = ref[len("refs/heads/") :]
    repo = payload.get("repository") or {}
    push_urls = {
        normalize_repo_url(str(repo.get(key, "")))
        for key in ("clone_url", "html_url", "ssh_url", "url", "git_url")
    }
    push_urls.discard("")
    if not push_urls:
        return {}

    targets = {}
    for name, record in production_registry.list_productions(team).items():
        target = _target(record)
        if target and target.branch == branch and target.repo in push_urls:
            targets[name] = target
    return targets


def _deploy_in_background(
    settings: Settings, team: TeamSettings, locks: LockManager, name: str
) -> None:
    from oduflow.docker_ops import production_ops
    from oduflow.locking import prod_lock_key

    key = prod_lock_key(team.team_id, name)
    pending_key = f"{team.team_id}/{name}"
    owns_slot = True
    queued_at = time.time()
    try:
        if not locks.acquire_env_blocking(
            key, _LOCK_TIMEOUT_SECONDS, operation="webhook deploy"
        ):
            holder = locks.describe_env_holder(key)
            logger.warning(
                "Webhook deploy of production '%s' gave up waiting for its "
                "lock (%.0f min)%s",
                name,
                _LOCK_TIMEOUT_SECONDS / 60,
                holder,
            )
            production_ops.record_skipped_deploy(
                team,
                name,
                trigger="webhook",
                queued_at=queued_at,
                reason=(
                    "Not started: the production stayed busy for "
                    f"{_LOCK_TIMEOUT_SECONDS // 60} min{holder}. The next "
                    "push (or a manual deploy) picks these commits up."
                ),
            )
            return
        # Holding the lock: this run is no longer "pending" — a new push
        # arriving from here on may queue the next one.
        with _guard:
            expected = _pending.pop(pending_key, None)
            owns_slot = False
        try:
            if expected is None or _current_target(team, name) != expected:
                logger.info("Skipping stale webhook deploy of production '%s'", name)
                return
            result = production_ops.update_production(
                settings, team, name, trigger="webhook"
            )
            logger.info(
                "Webhook deploy of production '%s': %s",
                name,
                result.get("action"),
            )
        finally:
            locks.release_env(key)
    except Exception:
        logger.exception("Webhook deploy of production '%s' failed", name)
    finally:
        # Only a timeout or exception before taking the lock leaves our
        # slot pending. A later push may already own the same key.
        if owns_slot:
            with _guard:
                _pending.pop(pending_key, None)


def dispatch_push(
    settings: Settings,
    team: TeamSettings,
    locks: LockManager,
    payload: dict[str, Any],
) -> list[str]:
    """Start background deploys for a verified push; returns queued names."""
    queued = []
    for name, target in sorted(_matching_targets(team, payload).items()):
        pending_key = f"{team.team_id}/{name}"
        with _guard:
            pending = _pending.get(pending_key)
            if pending is not None:
                # Matching preceded the guard. On a conflict, verify which
                # push still matches before replacing another request's work.
                if pending != target and _current_target(team, name) == target:
                    _pending[pending_key] = target
                continue
            thread = threading.Thread(
                target=_deploy_in_background,
                args=(settings, team, locks, name),
                name=f"oduflow-webhook-{team.team_id}-{name}",
                daemon=True,
            )
            # Other pushes can only coalesce onto a successfully started worker.
            _pending[pending_key] = target
            try:
                thread.start()
            except Exception:
                _pending.pop(pending_key, None)
                raise
        queued.append(name)
    return queued


def handle_github_event(
    settings: Settings,
    locks: LockManager,
    *,
    event: str,
    body: bytes,
    signature_header: str,
) -> tuple[int, dict[str, Any]]:
    """Process a GitHub webhook request; returns (http_status, json_body)."""
    if not settings.prod_enabled:
        return 404, {"ok": False, "error": "production hosting disabled"}
    team = resolve_team(settings, body, signature_header)
    if team is None:
        return 401, {"ok": False, "error": "invalid signature"}

    if event == "ping":
        return 200, {"ok": True, "pong": True}
    if event != "push":
        return 200, {"ok": True, "ignored": event}

    try:
        payload = json.loads(body.decode("utf-8"))
    except (json.JSONDecodeError, UnicodeDecodeError):
        return 400, {"ok": False, "error": "malformed payload"}

    queued = dispatch_push(settings, team, locks, payload)
    return 202, {"ok": True, "queued": queued}

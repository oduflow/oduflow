from __future__ import annotations

import asyncio
import atexit
import codecs
import concurrent.futures
import contextlib
import dataclasses
import functools
import hashlib
import hmac
import html
import inspect
import json
import logging
import os
import pathlib
import re
import secrets
import shutil
import socket
import tempfile
import threading
import time
from collections.abc import Callable, Iterator
from typing import Any
from urllib.parse import quote, urlsplit

from itsdangerous import BadData, URLSafeTimedSerializer
from starlette.applications import Starlette
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import Headers, MutableHeaders
from starlette.exceptions import HTTPException
from starlette.requests import ClientDisconnect, HTTPConnection, Request
from starlette.responses import (
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    Response,
)
from starlette.routing import BaseRoute, Route, WebSocketRoute
from starlette.types import ASGIApp, Message, Receive, Scope, Send
from starlette.websockets import WebSocket

from oduflow import (
    activity,
    admin_ui,
    agent_config,
    agent_uploads,
    artifact_tokens,
    branding,
    connect_tokens,
    env_share,
    env_tokens,
    feedback,
    fsutil,
    git_ops,
    import_tokens,
    production_registry,
    secret_store,
    template_import,
    ui_scope,
    ui_totp,
    updates,
)
from oduflow.config_store import ConfigRuntime
from oduflow.docker_ops import (
    env_ops,
    image_cleanup,
    odoo_ops,
    production_ops,
    service_database_ops,
    service_ops,
    service_presets,
    system_ops,
    volume_ops,
)
from oduflow.docker_ops.odoo_ops import get_environment_logs
from oduflow.docker_ops.stats import (
    get_container_stats,
    get_system_stats,
    read_storage_cache,
    refresh_env_storage,
    refresh_prod_storage,
    refresh_team_storage,
)
from oduflow.errors import (
    BusyError,
    ConflictError,
    ExternalCommandError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
    TemplateRestoreError,
)
from oduflow.licensing import (
    get_license_checkout_url,
    get_license_info,
    install_license_from_text,
    refresh_license,
)
from oduflow.locking import (
    LockManager,
    credentials_lock_key,
    current_waiters,
    image_cleanup_lock_key,
    needs_rename_lock,
    prod_backups_lock_key,
    prod_lock_key,
    service_database_lock_key,
    service_lock_key,
    service_preset_lock_key,
    template_lock_key,
    volume_lock_key,
)
from oduflow.naming import (
    is_prod_env_name,
    parse_env_vars,
    parse_service_command,
    validate_env_hostname,
    validate_env_name,
    validate_template_name,
)
from oduflow.request_origin import is_secure_request, request_origin
from oduflow.settings import OpenCodeProviderSettings, Settings, TeamSettings
from oduflow.tunnels import manager as tunnel_manager

logger = logging.getLogger("oduflow")

_AUTH_COOKIE = "oduflow_ui_auth"
# Reachable without authentication: the login flow and static brand assets
# (so the login page can render its logo/favicon/fonts). /static/ serves only
# vetted extensions from the packaged assets dir (fonts, icons, xterm).
# /import-odoo.sh (the Odoo.sh client script) and the five import ingest
# endpoints authenticate with a short-lived import token, not the UI password,
# so they bypass UI session authentication. They are EXACT paths (not prefixes):
# a prefix like "/api/templates/import/" would also expose sibling routes such
# as /api/templates/{name}/delete with name="import" to unauthenticated calls.
# NOTE: /api/templates/import-token (which mints the token) is deliberately NOT
# public — it stays behind the UI login.
_PUBLIC_PATHS = frozenset(
    {
        "/login",
        "/logout",
        "/favicon.ico",
        "/logo.png",
        "/import-odoo.sh",
        "/api/templates/import/status",
        "/api/templates/import/manifest",
        "/api/templates/import/dump",
        "/api/templates/import/filestore",
        "/api/templates/import/addon",
        "/api/templates/import/addon-remote",
        "/api/templates/import/finalize",
        # Uptime-monitor endpoint: no auth, no secrets in the response.
        "/healthz",
        # GitHub can't carry a UI session; the handler verifies its own
        # X-Hub-Signature-256 HMAC against per-team webhook secrets.
        "/api/webhooks/github",
        # Cross-subdomain Connect As landing: reached on an ENV host (no
        # dashboard session there), authenticated by its own one-time token.
        "/oduflow-connect",
        # Generated-artifact download: fetched by an agent with curl, which has
        # no dashboard session. Its one-time token is the sole credential.
        "/oduflow-artifact",
    }
)
# /env/<name> is the scoped single-environment dashboard reached from a share
# link. It bypasses the team login because it authenticates itself: the link's
# ?key= (verified against the team's share registry) or the scoped cookie it
# exchanges that key for. Only the page lives under this prefix — every API
# call it makes goes to the normal /api/... routes, where the middleware
# resolves the scoped cookie and applies the ui_scope allowlist.
_PUBLIC_PREFIXES = ("/static/", ui_scope.PAGE_PREFIX)
_SESSION_SALT = "oduflow.ui-auth.v1"
_SHARE_SALT = "oduflow.env-share.v1"
_SESSION_MAX_AGE = 7 * 24 * 3600  # 7 days
# How long a dashboard deploy queues behind another operation on the
# production before it gives up (and says so in the deploy history).
_UI_DEPLOY_WAIT_SECONDS = 300
# The connect_link landing (/oduflow-connect). A person's browser continues from
# the landing page by itself after a beat; a page that found the environment
# busy retries on this interval; and a redemption that had to start a stopped
# environment waits this long for Odoo to answer before redirecting into it.
_CONNECT_AUTO_MS = 300
_CONNECT_RETRY_MS = 5000
_CONNECT_READY_WAIT_SECONDS = 60
# Upper bound on a form body read by an unauthenticated endpoint.
_MAX_PUBLIC_FORM_BYTES = 8192
_SECRET_FILENAME = ".ui_session_secret"

# Cached per data dir (process-wide; the server runs against a single one).
_secrets_cache: dict[str, str] = {}
_signers: dict[str, URLSafeTimedSerializer] = {}
_share_signers: dict[str, URLSafeTimedSerializer] = {}


def _load_or_create_secret(data_dir: str) -> str:
    """Load the persistent UI-session signing secret from the data dir, creating
    it on first use. Persisting it means a server restart does not invalidate
    live sessions."""
    path = os.path.join(data_dir, _SECRET_FILENAME)
    try:
        existing = pathlib.Path(path).read_text(encoding="utf-8").strip()
        if existing:
            return existing
    except FileNotFoundError:
        pass
    os.makedirs(data_dir, exist_ok=True)
    secret = secrets.token_hex(32)
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        # Another worker created it between our read and write; use theirs.
        return pathlib.Path(path).read_text(encoding="utf-8").strip()
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(secret)
    return secret


def _get_secret(settings: Settings) -> str:
    """Return the cached persistent server-side signing secret for this server."""
    key = settings.base_data_dir or ""
    secret = _secrets_cache.get(key)
    if secret is None:
        secret = _load_or_create_secret(key) if key else secrets.token_hex(32)
        _secrets_cache[key] = secret
    return secret


def _get_signer(settings: Settings) -> URLSafeTimedSerializer:
    """Return the cached itsdangerous signer for this server's session cookies.

    The signing key is a persistent server-side secret (NOT the team password),
    so a leaked cookie reveals nothing about the password and cannot be
    brute-forced offline.
    """
    key = settings.base_data_dir or ""
    signer = _signers.get(key)
    if signer is None:
        signer = URLSafeTimedSerializer(_get_secret(settings), salt=_SESSION_SALT)
        _signers[key] = signer
    return signer


def _password_fingerprint(secret: str, ui_password: str) -> str:
    """A fingerprint of the team password, keyed by the server secret. Embedded
    in the token so that changing ui_password invalidates outstanding cookies
    immediately, while a leaked cookie still cannot be used to brute-force the
    password offline (the key is the server secret, not public)."""
    return hmac.new(
        secret.encode("utf-8"), ui_password.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _make_ui_token(
    team: "TeamSettings", settings: Settings, *, mfa_version: str | None = None
) -> str:
    """Signed, timestamped session token for a team, stored as a cookie so
    WebSocket handshakes (which cannot send an Authorization header) can
    authenticate. Expires after `_SESSION_MAX_AGE`; carries a password
    fingerprint so a password change revokes it at once."""
    fingerprint = _password_fingerprint(_get_secret(settings), team.ui_password)
    if mfa_version is None:
        # Convenience for password-only callers. MFA sessions may only be minted
        # with the generation returned by a successful TOTP verification.
        mfa_version = ui_totp.version(settings, team, password_only=True)
    return _get_signer(settings).dumps([team.team_id, fingerprint, mfa_version])


def _check_cookie_token(token: str, settings: Settings) -> "TeamSettings | None":
    """Validate a cookie token from `_make_ui_token`: verify its signature, that
    it is within `_SESSION_MAX_AGE`, and that the embedded password fingerprint
    still matches the team's current ui_password, then return its team."""
    if not token:
        return None
    try:
        data = _get_signer(settings).loads(token, max_age=_SESSION_MAX_AGE)
    except BadData:
        return None
    if not (isinstance(data, list) and len(data) == 3):
        return None
    team_id, fingerprint, mfa_version = data
    if not isinstance(team_id, str) or not isinstance(fingerprint, str):
        return None
    team = settings.teams.get(team_id)
    if not team or not team.ui_password:
        return None
    try:
        if mfa_version != ui_totp.version(settings, team):
            return None
    except ui_totp.TOTPStateError:
        return None
    expected = _password_fingerprint(_get_secret(settings), team.ui_password)
    if not hmac.compare_digest(fingerprint, expected):
        return None
    return team


def _get_share_signer(settings: Settings) -> URLSafeTimedSerializer:
    """Signer for scoped-environment share cookies.

    Same server secret as the operator session signer but a different salt, so
    a scoped cookie can never be replayed as a full team session (or the other
    way round) even if the payload shapes ever converge.
    """
    key = settings.base_data_dir or ""
    signer = _share_signers.get(key)
    if signer is None:
        signer = URLSafeTimedSerializer(_get_secret(settings), salt=_SHARE_SALT)
        _share_signers[key] = signer
    return signer


def _share_fingerprint(secret: str, share_secret: str) -> str:
    """A fingerprint of an environment's share secret, keyed by the server
    secret. Embedded in the scoped cookie so that rotating or revoking the
    share link invalidates every session opened with the old link."""
    return hmac.new(
        secret.encode("utf-8"), share_secret.encode("utf-8"), hashlib.sha256
    ).hexdigest()


def _make_share_token(
    settings: Settings, team: "TeamSettings", env_name: str, share_secret: str
) -> str:
    """Signed, timestamped scoped session token for one environment."""
    fingerprint = _share_fingerprint(_get_secret(settings), share_secret)
    return _get_share_signer(settings).dumps([team.team_id, env_name, fingerprint])


def _check_share_token(
    token: str, settings: Settings
) -> "tuple[TeamSettings, str] | None":
    """Validate a scoped cookie from `_make_share_token` and return its
    ``(team, env_name)``, or None when it is invalid, expired, or its share
    link has since been rotated or revoked."""
    if not token:
        return None
    try:
        data = _get_share_signer(settings).loads(token, max_age=_SESSION_MAX_AGE)
    except BadData:
        return None
    if not (isinstance(data, list) and len(data) == 3):
        return None
    team_id, env_name, fingerprint = data
    if not all(isinstance(v, str) for v in (team_id, env_name, fingerprint)):
        return None
    team = settings.teams.get(team_id)
    if not team:
        return None
    record = env_share.get(team, env_name)
    if not record:
        return None
    expected = _share_fingerprint(_get_secret(settings), str(record["secret"]))
    if not hmac.compare_digest(fingerprint, expected):
        return None
    return (team, env_name)


def _is_cross_origin(headers: Headers) -> bool:
    """Whether Origin/Referer mark this as a cross-site request (CSRF).

    Compares the Origin (or, absent that, Referer) host:port against the
    request's own Host header. Returns False when neither header is present —
    non-browser clients (curl, the import shell script) carry no ambient cookie
    and cannot be driven cross-site by a victim's browser, so there is nothing
    to forge."""
    host = headers.get("host", "")
    source = headers.get("origin", "") or headers.get("referer", "")
    if not source:
        return False
    try:
        netloc = urlsplit(source).netloc
    except Exception:
        return True
    return netloc != host


def _session_proof(settings: Settings, token: str) -> str:
    """Cookies ignore ports. A sibling server can see the cookie, but cannot
    derive the second credential delivered only to the dashboard origin."""
    return hmac.new(
        _get_secret(settings).encode(),
        b"port-proof-v1\0" + token.encode(),
        hashlib.sha256,
    ).hexdigest()


def _has_session_proof(conn: HTTPConnection, settings: Settings, token: str) -> bool:
    if settings.routing_mode != "port":
        return True
    expected = _session_proof(settings, token)
    values = conn.headers.get("x-oduflow-session", "").split()
    if conn.scope["type"] == "websocket":
        values.extend(
            s[6:] for s in conn.scope.get("subprotocols", []) if s.startswith("proof.")
        )
    return any(
        value.isascii() and hmac.compare_digest(expected, value) for value in values
    )


def _login_success(
    request: Request, settings: Settings, token: str, target: str, kind: str
) -> Response:
    response: Response = RedirectResponse(target, status_code=303)
    if settings.routing_mode == "port":
        proof = _session_proof(settings, token)
        if request.query_params.get("browser") == "1":
            # Never include credentials in a redirect URL, log or referrer.
            response = HTMLResponse(
                '<!doctype html><meta charset="utf-8"><title>Signing in</title>'
                f'<script>localStorage.setItem("oduflow-{kind}", "{proof}");'
                f'location.replace("{target}");</script>'
            )
        response.headers["X-Oduflow-Session"] = proof
        response.headers["Cache-Control"] = "no-store"
    return response


class UIAuthMiddleware:
    def __init__(self, app: ASGIApp, get_settings: Callable[[], Settings]) -> None:
        self._app = app
        self._get_settings = get_settings

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] not in ("http", "websocket"):
            await self._app(scope, receive, send)
            return

        path = scope.get("path", "")
        if scope["type"] == "http" and (
            path in _PUBLIC_PATHS
            or path.startswith(_PUBLIC_PREFIXES)
            # The Server settings console is not a team surface: its routes
            # authenticate the console credential themselves (admin_ui).
            or admin_ui.is_admin_path(path)
        ):
            await self._app(scope, receive, send)
            return

        conn = HTTPConnection(scope)
        # A valid share cookie deliberately wins over full credentials. This
        # keeps a share link scoped even when an operator previews it in a
        # browser that already has a team session.
        share = _check_share_token(
            conn.cookies.get(ui_scope.SHARE_COOKIE, ""), self._get_settings()
        )
        team: TeamSettings | None = None
        scoped_env: str | None = None
        if share:
            token = conn.cookies[ui_scope.SHARE_COOKIE]
            team = share[0]
            scoped_env = share[1]
        if not team:
            token = conn.cookies.get(_AUTH_COOKIE, "")
            if token:
                team = _check_cookie_token(token, self._get_settings())
        if team:
            # CSRF: browsers authenticate with an ambient cookie, so reject
            # cross-site state-changing requests (unsafe HTTP methods and every
            # WebSocket handshake — cross-site WS hijacking targets the shell/SQL
            # terminals). SameSite=Strict is the first line; this is the
            # server-side backstop. Non-browser clients send no Origin/Referer
            # and are unaffected.
            method = scope.get("method", "")
            is_unsafe = scope["type"] == "websocket" or method in (
                "POST",
                "PUT",
                "PATCH",
                "DELETE",
            )
            if is_unsafe and _is_cross_origin(conn.headers):
                if scope["type"] == "websocket":
                    await WebSocket(scope, receive, send).close(code=1008)
                else:
                    forbidden: Response = JSONResponse(
                        {"ok": False, "error": "Cross-origin request blocked"},
                        status_code=403,
                    )
                    await forbidden(scope, receive, send)
                return
            # Page loads fetch the HTML shell. Every data request and socket
            # also needs the origin-private proof, including read-only APIs.
            if (
                path.startswith("/api/") or scope["type"] == "websocket"
            ) and not _has_session_proof(conn, self._get_settings(), token or ""):
                if scope["type"] == "websocket":
                    await WebSocket(scope, receive, send).close(code=1008)
                else:
                    await JSONResponse(
                        {"ok": False, "error": "Sign in again."}, status_code=401
                    )(scope, receive, send)
                return
            # Scoped sessions are default-deny: only the single-environment
            # surface of ui_scope, and only for their own environment.
            if scoped_env is not None and not ui_scope.is_allowed(
                "WEBSOCKET" if scope["type"] == "websocket" else method,
                path,
                scoped_env,
            ):
                if scope["type"] == "websocket":
                    await WebSocket(scope, receive, send).close(code=1008)
                elif method in ("GET", "HEAD") and not path.startswith("/api/"):
                    # Recover browser navigation using the saved session; the
                    # shared dashboard includes the control to leave this mode.
                    target = ui_scope.PAGE_PREFIX + quote(scoped_env, safe="/")
                    redirect = RedirectResponse(target, status_code=303)
                    await redirect(scope, receive, send)
                else:
                    denied: Response = JSONResponse(
                        {"ok": False, "error": "Not available for a shared link."},
                        status_code=403,
                    )
                    await denied(scope, receive, send)
                return
            if scope["type"] == "websocket" and "oduflow" in scope.get(
                "subprotocols", []
            ):
                original_send = send

                async def accept_protocol(message: Message) -> None:
                    if message["type"] == "websocket.accept":
                        message["subprotocol"] = "oduflow"
                    await original_send(message)

                send = accept_protocol
            scope.setdefault("state", {})["team"] = team
            scope["state"]["scoped_env"] = scoped_env
            await self._app(scope, receive, send)
            return

        # Unauthenticated. Browsers get a login page (no Basic dialog); API
        # clients and WebSocket handshakes get a machine-readable rejection.
        if scope["type"] == "websocket":
            ws = WebSocket(scope, receive, send)
            await ws.close(code=1008)
        elif path.startswith("/api/"):
            response: Response = JSONResponse(
                {"ok": False, "error": "Unauthorized"}, status_code=401
            )
            await response(scope, receive, send)
        else:
            response = RedirectResponse("/login", status_code=302)
            await response(scope, receive, send)


_TEMPLATE_DIR = pathlib.Path(__file__).resolve().parent / "templates"


_apply_branding = branding.render_page


def _render_login(error: str = "") -> str:
    """Render the login page, optionally with a server-controlled error banner."""
    page = (_TEMPLATE_DIR / "login.html").read_text(encoding="utf-8")
    # Escape the message so the banner stays safe even if a future caller passes
    # user-influenced text (today's callers pass static literals).
    banner = f'<div class="error">{html.escape(error)}</div>' if error else ""
    return _apply_branding(page.replace("<!--ERROR-->", banner))


def _render_connect_page(
    heading: str,
    paragraphs: list[str],
    *,
    fine_print: str = "",
    token: str = "",
    button: str = "",
    auto_ms: int | None = None,
) -> str:
    """Render the ``/oduflow-connect`` landing page.

    *paragraphs* and *fine_print* are HTML fragments: callers escape whatever
    they interpolate. With *token*, the page carries a form that POSTs it back
    (the redemption step) behind a *button*; *auto_ms* makes a person's browser
    press it by itself after that many milliseconds.

    The template is self-contained by necessity. The page is served on an
    ENVIRONMENT host, where Traefik routes only ``/oduflow-connect`` to this
    server: every other path (``/static/…``, ``/logo.png``, ``/favicon.ico``)
    reaches the environment's Odoo. So it loads no font, logo or script file,
    and its theme follows the OS rather than the dashboard's stored choice
    (``localStorage`` is per origin).
    """
    # Brand the template before the dynamic parts go in, so a login that
    # happens to contain a placeholder is never substituted.
    page = _apply_branding((_TEMPLATE_DIR / "connect.html").read_text(encoding="utf-8"))
    body = [f"<p>{text}</p>" for text in paragraphs]
    if token:
        auto = f' data-auto-ms="{int(auto_ms)}"' if auto_ms is not None else ""
        body.append(
            '<form id="connect-form" method="post" action="/oduflow-connect" '
            f'data-busy-label="Signing in…"{auto}>'
            '<input type="hidden" name="token" '
            f'value="{html.escape(token, quote=True)}">'
            f'<button type="submit">{html.escape(button)}</button></form>'
        )
    if fine_print:
        body.append(f'<p class="dim">{fine_print}</p>')
    return page.replace("__HEADING__", html.escape(heading)).replace(
        "<!--CONTENT-->", "\n    ".join(body)
    )


async def _read_form_field(request: Request, name: str) -> str:
    """One field of a small urlencoded form body, without a multipart dependency.

    For public endpoints: the body is read only up to a few kilobytes, so an
    unauthenticated client cannot make the server buffer an arbitrary upload.
    An oversized body reads as an empty field.
    """
    import urllib.parse

    body = b""
    async for chunk in request.stream():
        body += chunk
        if len(body) > _MAX_PUBLIC_FORM_BYTES:
            return ""
    parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
    return (parsed.get(name, [""])[0]).strip()


async def _bounded_body(request: Request, limit: int) -> bytes | None:
    length = request.headers.get("content-length")
    if length is not None:
        try:
            if not 0 <= int(length) <= limit:
                return None
        except ValueError:
            return None
    body = bytearray()
    async for chunk in request.stream():
        if len(chunk) > limit - len(body):
            return None
        body.extend(chunk)
    return bytes(body)


async def _read_login_credentials(request: Request) -> tuple[str, str]:
    """Read form/JSON credentials without a multipart dependency."""
    import urllib.parse

    body = await _bounded_body(request, _MAX_PUBLIC_FORM_BYTES)
    if body is None:
        return "", ""
    if "application/json" in request.headers.get("content-type", ""):
        try:
            data = json.loads(body or b"{}")
        except (ValueError, TypeError):
            return "", ""
        if not isinstance(data, dict):
            return "", ""
        return str(data.get("password") or "").strip(), str(
            data.get("otp") or ""
        ).strip()
    parsed = urllib.parse.parse_qs(body.decode("utf-8", "replace"))
    return (parsed.get("password", [""])[0]).strip(), (
        parsed.get("otp", [""])[0]
    ).strip()


_EXTERNAL_COMMAND_UI_ERROR = "Operation failed. Check server logs for details."

# Result groups of system_ops.cleanup_orphans that Confirm may name.
_CLEANUP_ORPHAN_KEYS = frozenset(
    {
        "orphan_databases",
        "orphan_workspaces",
        "orphan_ports",
        "orphan_roles",
        "orphan_extra_checkouts",
        "orphan_build_jobs",
    }
)


def _flow_error_status(e: FlowError) -> int:
    if isinstance(
        e,
        (import_tokens.InvalidImportTokenError, import_tokens.ExpiredImportTokenError),
    ):
        # 401, not 404/400: the Odoo.sh client must tell a rejected token
        # (generate a new one) from a routing or transfer problem (retry).
        return 401
    if isinstance(e, NotFoundError):
        return 404
    if isinstance(e, BusyError):
        return 409
    if isinstance(e, ExternalCommandError):
        return 500
    return 400


def _public_flow_error(e: FlowError, *, context: str = "Dashboard operation") -> str:
    """The message a browser may see for a failed dashboard operation.

    Rebranded here because this is the one place every REST and WebSocket error
    message passes through - the same role handle_errors plays for the MCP
    surface. Messages stay written as "Oduflow" wherever they are raised.
    """
    if isinstance(e, ExternalCommandError):
        # Command output can contain tracebacks, filesystem paths, or connection
        # details. Keep it in the server log instead of returning it to browsers.
        logger.error("%s failed: %s", context, e)
        if isinstance(e, TemplateRestoreError):
            return branding.rebrand(e.public_message)
        return branding.rebrand(_EXTERNAL_COMMAND_UI_ERROR)
    return _public_error_text(e)


def _public_error_text(e: BaseException) -> str:
    """A validation message (ValueError and the like) as the browser sees it.

    The raw exception text is still the message; only the product name follows
    the brand, as in _public_flow_error.
    """
    return branding.rebrand(str(e))


def _error_text_response(e: BaseException, status_code: int = 400) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": _public_error_text(e)}, status_code=status_code
    )


def _error_response(e: FlowError) -> JSONResponse:
    return JSONResponse(
        {"ok": False, "error": _public_flow_error(e)},
        status_code=_flow_error_status(e),
    )


def _term_error(exc: Exception) -> str:
    """A red error line for the WebSocket terminals, under the brand."""
    return f"\x1b[31mError: {branding.rebrand(str(exc))}\x1b[0m\r\n"


def _pid_reporting_argv(argv: list[str]) -> list[str]:
    """Wrap *argv* so the process first prints its own PID on a line.

    ``exec`` keeps that PID for the real command, so ``_run_exec_pty`` can end
    it once its terminal is gone.
    """
    return ["sh", "-c", 'echo $$; exec "$@"', "sh", *argv]


def _end_lingering_exec(
    client: Any, container: Any, exec_id: str, pid: int, user: str = ""
) -> None:
    """End a TTY exec that outlived its terminal.

    Docker does not stop a TTY exec when its client disconnects (moby#9098):
    the process gets neither EOF nor a hangup, so every closed terminal would
    leave its shell, ``odoo shell``, ``psql`` or coding agent — and whatever
    it was running — behind in the container. The process is the session
    leader of its PTY, so when it goes the kernel hangs up its foreground job
    too; jobs it put in the background are not signalled. It gets a hangup
    first and a moment to exit; one that ignores it (``odoo shell`` turns
    SIGHUP into a KeyboardInterrupt at the prompt) is killed.

    *user* is the exec's own ``user`` option: an unprivileged default user
    cannot signal a process that was started under another uid.

    ``Running`` guards against the PID having been reused after a process
    that already exited on its own.
    """

    def running() -> bool:
        return bool(client.api.exec_inspect(exec_id).get("Running"))

    try:
        if not running():
            return
        container.exec_run(["sh", "-c", f"kill -HUP {pid}"], user=user)
        for _ in range(10):
            time.sleep(0.2)
            if not running():
                return
        container.exec_run(["sh", "-c", f"kill -KILL {pid}"], user=user)
    except Exception:
        logger.debug("Could not end lingering exec %s", exec_id, exc_info=True)


# PTY relays get threads of their own. Every open terminal keeps one blocked
# in recv() for as long as it lives, so on the event loop's default executor
# (min(32, CPUs + 4) threads) a dozen terminals would starve each other's
# keystrokes — and everything else that offloads work there.
_RELAY_IO = concurrent.futures.ThreadPoolExecutor(
    max_workers=32, thread_name_prefix="oduflow-relay-io"
)
_ACP_READERS = concurrent.futures.ThreadPoolExecutor(
    max_workers=64, thread_name_prefix="oduflow-acp"
)
_PTY_EXECUTOR = concurrent.futures.ThreadPoolExecutor(
    max_workers=128, thread_name_prefix="oduflow-pty"
)

# How long a closed terminal waits for its exec to report the PID.
_PID_LINE_WAIT = 10.0
# How long interpreter exit waits for the cleanups still under way.
_CLEANUP_EXIT_GRACE = 5.0

_cleanup_threads: set[threading.Thread] = set()
_cleanup_threads_lock = threading.Lock()


def _start_cleanup(target: Callable[[], None]) -> None:
    """Run *target* on a thread that interpreter exit waits for, briefly.

    Detached from the event loop, so a cancelled handler cannot skip the
    cleanup or cut it short. A daemon thread, so a Docker daemon that stopped
    answering cannot hold a shutdown up: :func:`_finish_cleanups` grants the
    threads a bounded grace instead.
    """

    def run() -> None:
        try:
            target()
        finally:
            with _cleanup_threads_lock:
                _cleanup_threads.discard(threading.current_thread())

    thread = threading.Thread(target=run, name="oduflow-shell-cleanup", daemon=True)
    with _cleanup_threads_lock:
        _cleanup_threads.add(thread)
    thread.start()


@atexit.register
def _finish_cleanups() -> None:
    """Let terminals closed by a shutdown still end their processes."""
    deadline = time.monotonic() + _CLEANUP_EXIT_GRACE
    with _cleanup_threads_lock:
        threads = list(_cleanup_threads)
    for thread in threads:
        thread.join(max(0.0, deadline - time.monotonic()))


class _ExecSession:
    """A started TTY exec, the socket attached to it, and its PID once read.

    The methods block; call them off the event loop.
    """

    def __init__(
        self, client: Any, container: Any, exec_id: str, sock: Any, user: str
    ) -> None:
        self.client = client
        self.container = container
        self.exec_id = exec_id
        self.sock = sock
        self.raw_sock = sock._sock
        self.user = user
        self.pid: int | None = None
        self._pid_lock = threading.Lock()
        self._pid_read_started = False
        self._pid_read_done = threading.Event()

    def read_pid_line(self) -> bytes:
        """Consume the PID line; return whatever else arrived with it."""
        with self._pid_lock:
            if self._pid_read_started:
                return b""
            self._pid_read_started = True
        buf = b""
        try:
            while b"\n" not in buf and len(buf) < 32:
                data = self.raw_sock.recv(4096)
                if not data:
                    break
                buf += data
            line, newline, rest = buf.partition(b"\n")
            if newline and line.strip().isdigit():
                self.pid = int(line.strip())
                return rest
            # Not a PID (an image without `sh` answers with the exec error):
            # show it as is.
            return buf
        finally:
            self._pid_read_done.set()

    def close_socket(self) -> None:
        # shutdown() reliably wakes a thread blocked in recv (a bare close()
        # need not).
        for close in (
            lambda: self.raw_sock.shutdown(socket.SHUT_RDWR),
            self.raw_sock.close,
            self.sock.close,
        ):
            try:
                close()
            except Exception:
                pass

    def end(self) -> None:
        """Close the socket and end the process, whatever state it is in.

        A terminal closed right after it was opened — or a handler cancelled
        while the exec was starting — has not seen the PID line yet, although
        the process is about to run. The line is waited for here, so that
        process is ended like any other.
        """
        with self._pid_lock:
            unread = not self._pid_read_started
        if unread:
            threading.Thread(
                target=self._read_pid_line_quietly,
                name="oduflow-shell-pid",
                daemon=True,
            ).start()
        self._pid_read_done.wait(_PID_LINE_WAIT)
        self.close_socket()
        # A reader that got the line just as the wait ran out.
        self._pid_read_done.wait(1.0)
        if self.pid is not None:
            _end_lingering_exec(
                self.client, self.container, self.exec_id, self.pid, self.user
            )

    def _read_pid_line_quietly(self) -> None:
        try:
            self.read_pid_line()
        except Exception:
            pass


def _end_abandoned_exec(starting: concurrent.futures.Future[_ExecSession]) -> None:
    """Done-callback for an exec start whose handler was cancelled meanwhile."""
    if starting.cancelled() or starting.exception() is not None:
        return
    _start_cleanup(starting.result().end)


async def _run_exec_pty(
    websocket: WebSocket,
    client: Any,
    container: Any,
    argv: list[str],
    **exec_options: Any,
) -> None:
    """Run *argv* in *container* on a PTY bridged to a browser terminal.

    Returns when either side ends. The browser sends JSON frames:
    ``{"type": "input", "data": ...}`` for keystrokes and
    ``{"type": "resize", "cols": ..., "rows": ...}`` when the terminal is
    refitted; the exec's output goes back as text frames. *exec_options*
    (``user``, ``workdir``, ``environment``) go to ``exec_create``.

    The command is started through :func:`_pid_reporting_argv`: its leading
    PID line is consumed here instead of reaching the terminal, and the
    process is ended once the session is over (see
    :func:`_end_lingering_exec`). Docker calls run off the event loop, so a
    slow daemon stalls this terminal only.
    """
    loop = asyncio.get_running_loop()

    def offload(func: Callable[..., Any], *args: Any) -> asyncio.Future[Any]:
        return loop.run_in_executor(_RELAY_IO, func, *args)

    def start() -> _ExecSession:
        exec_id = client.api.exec_create(
            container.id,
            _pid_reporting_argv(argv),
            stdin=True,
            tty=True,
            stdout=True,
            stderr=True,
            **exec_options,
        )["Id"]
        sock = client.api.exec_start(exec_id, detach=False, tty=True, socket=True)
        return _ExecSession(
            client, container, exec_id, sock, exec_options.get("user") or ""
        )

    # Submitted directly rather than through run_in_executor: a cancellation
    # of this handler must not lose track of an exec that is already starting.
    starting = _RELAY_IO.submit(start)
    started = asyncio.wrap_future(starting)
    try:
        session: _ExecSession = await asyncio.shield(started)
    except asyncio.CancelledError:
        starting.add_done_callback(_end_abandoned_exec)
        # Nobody awaits it any more: mark a failed start as seen.
        started.add_done_callback(lambda f: f.cancelled() or f.exception())
        raise
    exec_id, raw_sock = session.exec_id, session.raw_sock

    closed = asyncio.Event()
    # A character cut in two by the 4096-byte reads must survive the cut.
    decoder = codecs.getincrementaldecoder("utf-8")(errors="replace")
    # The PTY echoes input at once, so keystrokes that reached it before the
    # PID line would be echoed ahead of that line and hide the PID. They are
    # held here until the line has been read.
    held_input: list[bytes] | None = []
    input_lock = asyncio.Lock()

    async def send_input(data: bytes) -> None:
        async with input_lock:
            if held_input is not None:
                held_input.append(data)
            else:
                await offload(raw_sock.sendall, data)

    async def release_input() -> None:
        nonlocal held_input
        async with input_lock:
            held, held_input = held_input or [], None
            for data in held:
                await offload(raw_sock.sendall, data)

    async def docker_to_browser() -> None:
        try:
            data = await loop.run_in_executor(_PTY_EXECUTOR, session.read_pid_line)
            await release_input()
            while True:
                text = decoder.decode(data)
                if text:
                    await websocket.send_text(text)
                if closed.is_set():
                    break
                data = await loop.run_in_executor(_PTY_EXECUTOR, raw_sock.recv, 4096)
                if not data:
                    # A character the stream ended in the middle of.
                    text = decoder.decode(b"", final=True)
                    if text:
                        await websocket.send_text(text)
                    break
        except Exception:
            pass
        finally:
            closed.set()

    async def browser_to_docker() -> None:
        try:
            while not closed.is_set():
                msg = json.loads(await websocket.receive_text())
                if msg.get("type") == "input":
                    await send_input(msg["data"].encode("utf-8"))
                elif msg.get("type") == "resize":
                    rows, cols = msg.get("rows", 24), msg.get("cols", 80)
                    try:
                        await offload(
                            lambda: client.api.exec_resize(
                                exec_id, height=rows, width=cols
                            )
                        )
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            closed.set()

    tasks = [
        asyncio.ensure_future(docker_to_browser()),
        asyncio.ensure_future(browser_to_docker()),
    ]
    try:
        # Return as soon as EITHER side ends so a browser-closed/idle terminal
        # never parks docker_to_browser in recv() forever, leaking the executor
        # thread that blocks interpreter shutdown.
        await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
    finally:
        closed.set()
        if session.pid is not None:
            # Nothing left to wait for: wake the relay's recv() right away.
            session.close_socket()
        # Started before the awaits below, which a cancellation would skip.
        _start_cleanup(session.end)
        try:
            await websocket.close()
        except Exception:
            pass
        for t in tasks:
            t.cancel()
        # wait(), not gather(): if this handler is itself being cancelled,
        # gather() re-raises a child's bare CancelledError in place of the
        # caller's, which an anyio cancel scope then fails to recognize.
        await asyncio.wait(tasks)


def _validate_dev_env_name(env_name: str) -> str:
    """Validate a dev environment name without entering production namespace."""
    validate_env_name(env_name)
    if is_prod_env_name(env_name):
        raise ValueError(
            f"'{env_name}' is a production environment. Use the production "
            "deployment workflow. This name is reserved for production. "
            "Ask an operator to migrate any legacy development environment."
        )
    return env_name


async def _offload(func: Callable[..., Any], /, *args: Any, **kwargs: Any) -> Any:
    """Run blocking dashboard work without stalling the ASGI event loop."""
    return await run_in_threadpool(func, *args, **kwargs)


def _normalize_extra_addons(raw_addons: object) -> dict[str, str]:
    if isinstance(raw_addons, dict):
        return raw_addons
    if isinstance(raw_addons, list):
        logger.warning(
            "Legacy list format for extra_addons (no branch info), skipping: %s",
            raw_addons,
        )
        return {}
    return {}


def _checked_extra_addons(raw: object) -> dict[str, str]:
    """A ``{repo_name: branch}`` mapping, validated as it enters.

    The request body and a template's metadata both supply the mapping
    directly, skipping ``_parse_extra_addons``, so both need the same boundary
    check: an entry naming a path instead of a repo would be checked out and
    mounted from outside this team's repositories.
    """
    from oduflow.extra_addons import validate_extra_addons

    return validate_extra_addons(
        {str(k): str(v) for k, v in _normalize_extra_addons(raw).items()}
    )


def _normalize_domain_list(raw: object) -> list[str]:
    """Read an extra-domains field as a JSON list or a comma/whitespace
    separated string (the dashboard sends a plain text input)."""
    if isinstance(raw, list):
        return [str(item).strip() for item in raw if str(item).strip()]
    if isinstance(raw, str):
        return [part for part in re.split(r"[,\s]+", raw) if part]
    return []


def _env_vars_from_body(raw: object) -> dict[str, str]:
    """Read an "env_vars" request field in either supported shape.

    A mapping is taken verbatim: the dashboard sends one so that a value
    holding commas ("OPTIONS=a,b", routine for stack-managed environments)
    cannot be re-split on its way back in. The KEY=VALUE string form is kept
    for existing REST clients and parsed with parse_env_vars.
    """
    if isinstance(raw, dict):
        return {str(k).strip(): str(v) for k, v in raw.items() if str(k).strip()}
    return parse_env_vars(str(raw or "").strip())


def _command_from_body(raw: object) -> list[str]:
    """Read a "command" request field in either supported shape.

    A list is taken verbatim as argv (no re-splitting, so an argument may hold
    spaces); the shell-quoted string form is parsed like the MCP tool does.
    """
    if raw is None:
        return []
    if isinstance(raw, str):
        return parse_service_command(raw)
    if isinstance(raw, list) and all(isinstance(item, str) for item in raw):
        return list(raw)
    raise ValueError("command must be a shell-quoted string or an array of strings")


def _parse_extra_addons(raw: str) -> dict[str, str]:
    result = {}
    for item in raw.split(","):
        item = item.strip()
        if not item:
            continue
        if ":" in item:
            name, branch = item.split(":", 1)
            result[name.strip()] = branch.strip()
        else:
            raise ValueError(
                f"Extra addon '{item}' must include a branch (e.g. '{item}:19.0')."
            )
    from oduflow.extra_addons import validate_extra_addons

    return validate_extra_addons(result)


def _guide_title(filepath: str) -> str:
    """A guide's first heading under the brand, as get_agent_instructions shows it.

    A guide without a heading falls back to its file name, which is rebranded
    too (after title-casing, so the brand's own capitalization survives): a
    team guide saved as ``oduflow_tips.md`` would otherwise list the product
    name in the Agent Guides tab.
    """
    try:
        with open(filepath, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if line.startswith("# "):
                    return branding.rebrand(line[2:].strip())
    except Exception:
        pass
    name = os.path.basename(filepath).replace("_", " ").replace(".md", "").title()
    return branding.rebrand(name)


def _acp_adapter_cmd(agent_type: str) -> list[str]:
    """Command that starts the ACP (Agent Client Protocol) adapter for the given
    agent inside the coder container. These speak JSON-RPC over stdio (unlike the
    interactive CLIs the terminal console runs), which the ``ws_agent_acp`` relay
    bridges to the browser chat. Bin names come from the packages installed in
    ``docker/agent/Dockerfile``."""
    if agent_type == "codex":
        return ["codex-acp"]
    if agent_type == "opencode":
        return ["opencode", "acp"]
    return ["claude-agent-acp"]


_CLAUDE_AUTH_GUIDANCE_MARKER = "Oduflow authentication guidance:"
_OPENCODE_AUTH_GUIDANCE_MARKER = "Oduflow OpenCode authentication guidance:"
_CODEX_AUTH_GUIDANCE_MARKER = "Oduflow Codex authentication guidance:"
# ACP's ``auth_required`` error code. codex-acp answers session/new with it
# when Codex has no sign-in, and session/prompt when the provider rejects the
# credential (HTTP 401); quota and rate-limit failures use other codes.
_ACP_AUTH_REQUIRED_CODE = -32000


def _annotate_acp_auth_error(
    frame: str, agent_type: str, auth_mode: str, team_id: str
) -> str:
    """Add mode-specific recovery to recognized ACP authentication errors.

    Adapters return provider failures as JSON-RPC response frames. Keep the
    provider's original code/data/message intact and append guidance only for
    recognizable authentication failures. In particular, quota/spend-limit
    failures must remain untouched: silently trying a different credential
    could switch accounts or billing modes.

    ``auth_mode`` is the agent's effective credential mode
    (``env_ops._claude_auth_mode`` or ``env_ops._codex_auth_mode``).

    The guidance and the marker that makes this idempotent are rebranded
    together: the marker is what the next frame is checked against, so a brand
    in one but not the other would append the guidance again on every frame.
    """
    if agent_type not in {"claude", "codex", "opencode"}:
        return frame
    try:
        message = json.loads(frame)
    except (TypeError, ValueError):
        return frame
    if not isinstance(message, dict) or not isinstance(message.get("error"), dict):
        return frame
    error = message["error"]
    error_message = error.get("message")
    if not isinstance(error_message, str):
        return frame

    brand = branding.current()
    lowered = error_message.lower()
    if agent_type == "opencode":
        if "provider authentication required" not in lowered:
            return frame
        guidance_marker = brand.rebrand(_OPENCODE_AUTH_GUIDANCE_MARKER)
        if guidance_marker in error_message:
            return frame
        guidance = brand.rebrand(
            "Open Agent CLI and run `opencode auth login`, or configure the "
            "selected provider's credential in "
            f"[team.{team_id}.agent_env] (or the single-team server environment), "
            "then restart Oduflow."
        )
        error["message"] = f"{error_message}\n\n{guidance_marker} {guidance}"
        return json.dumps(message, separators=(",", ":"), ensure_ascii=False)

    if agent_type == "codex":
        if error.get("code") != _ACP_AUTH_REQUIRED_CODE or not lowered.startswith(
            "authentication required"
        ):
            return frame
        guidance_marker = brand.rebrand(_CODEX_AUTH_GUIDANCE_MARKER)
        if guidance_marker in error_message:
            return frame
        if auth_mode == "api_key":
            guidance = (
                "Codex is using OPENAI_API_KEY: the agent container signs in "
                "with it on every start, replacing any ChatGPT sign-in. Update "
                "or remove that key in "
                f"[team.{team_id}.agent_env] (or the single-team server "
                "environment), then restart Oduflow. If the key is valid, the "
                "agent container's log shows whether that start-up sign-in "
                "failed."
            )
        else:
            guidance = (
                "Codex is not signed in, or its sign-in has expired. Open Agent "
                'CLI for this environment, choose "Sign in with Device Code" '
                '(the "Sign in with ChatGPT" browser callback cannot reach the '
                "container), then reopen Agent Chat. If Codex opens without "
                "offering a sign-in (for example, still signed in with a removed "
                "OPENAI_API_KEY), run /logout there and reopen Agent CLI. "
                f"Alternatively set OPENAI_API_KEY in [team.{team_id}.agent_env] "
                "(or the single-team server environment) and restart Oduflow."
            )
        error["message"] = (
            f"{error_message}\n\n{guidance_marker} {brand.rebrand(guidance)}"
        )
        return json.dumps(message, separators=(",", ":"), ensure_ascii=False)

    specific_markers = (
        "invalid bearer token",
        "invalid api key",
        "oauth token has expired",
        "oauth token expired",
        "oauth token revoked",
    )
    generic_401 = "401" in lowered and (
        "failed to authenticate" in lowered or "authentication_error" in lowered
    )
    if not generic_401 and not any(marker in lowered for marker in specific_markers):
        return frame
    guidance_marker = brand.rebrand(_CLAUDE_AUTH_GUIDANCE_MARKER)
    if guidance_marker in error_message:
        return frame

    if auth_mode == "setup_token":
        guidance = (
            "Claude is using CLAUDE_CODE_OAUTH_TOKEN, which overrides interactive "
            "/login. Run `claude setup-token` while signed in to the intended "
            "account, replace the token in "
            f"[team.{team_id}.agent_env] (or the single-team server environment), "
            "then restart Oduflow."
        )
    elif auth_mode == "api_key":
        guidance = (
            "Claude is using ANTHROPIC_API_KEY (Console API billing). Update or "
            "remove that key in "
            f"[team.{team_id}.agent_env] (or the single-team server environment), "
            "then restart Oduflow."
        )
    else:
        guidance = (
            "No Claude environment credential is configured. Open Agent CLI for "
            "this team, run `/login`, complete the interactive sign-in, then "
            "reopen Agent Chat."
        )

    error["message"] = f"{error_message}\n\n{guidance_marker} {brand.rebrand(guidance)}"
    return json.dumps(message, separators=(",", ":"), ensure_ascii=False)


def _codex_cli_cmd(mcp_url: str, model: str = "") -> list[str]:
    """Build the hosted Codex CLI command.

    Docker is the security boundary for hosted agents: the container is
    per-team and each session runs as its environment's own unprivileged uid.
    Disabling Codex's nested Linux sandbox avoids requiring user namespaces
    (bubblewrap), which Docker's default seccomp profile intentionally blocks.

    The startup update check is off, like OpenCode's self-update: an
    in-container ``npm install -g`` would not survive container recreation, and
    the immutable coder image pins the agent versions. Only the TUI checks;
    the ACP adapter (Agent Chat) has no update prompt.
    """
    cmd = [
        "codex",
        "--dangerously-bypass-approvals-and-sandbox",
        "-c",
        "check_for_update_on_startup=false",
        "-c",
        f'mcp_servers.{env_ops.AGENT_MCP_SERVER}.url="{mcp_url}"',
        "-c",
        f'mcp_servers.{env_ops.AGENT_MCP_SERVER}.bearer_token_env_var="ODUFLOW_MCP_TOKEN"',
    ]
    if model:
        cmd += ["--model", model]
    return cmd


def _opencode_cli_cmd(model: str = "") -> list[str]:
    """Build the hosted OpenCode TUI command.

    Docker and the environment's unprivileged uid are the security boundary,
    so permission requests are auto-approved inside the container.
    """
    cmd = ["opencode", "--auto"]
    if model:
        cmd += ["--model", model]
    return cmd


def _opencode_config(
    mcp_url: str = "",
    *,
    include_browser: bool = True,
    include_oduflow: bool = False,
    model: str = "",
    provider: OpenCodeProviderSettings | None = None,
) -> str:
    """Return session-local OpenCode config with no embedded credential.

    ``OPENCODE_CONFIG_CONTENT`` has high precedence, so Oduflow's approval-free
    trust model and scoped MCP wiring cannot be silently shadowed by a checkout
    config. The bearer remains an environment placeholder resolved only inside
    this docker-exec process. A configured custom provider is declared the
    same way: its base URL and key are ``{env:...}`` placeholders resolved
    from the agent container's environment.
    """
    config: dict[str, Any] = {
        "autoupdate": False,
        "permission": "allow",
    }
    if provider is not None:
        # @ai-sdk/openai-compatible is bundled with OpenCode and talks Chat
        # Completions (POST <baseURL>/chat/completions). OpenCode merges a
        # provider whose id is in its models.dev catalog with the built-in
        # entry; the empty env list and the whitelist keep only the declared
        # models and variables.
        config["provider"] = {
            provider.id: {
                "npm": "@ai-sdk/openai-compatible",
                "name": provider.display_name,
                "env": [],
                "whitelist": list(provider.models),
                "options": {
                    "baseURL": f"{{env:{provider.base_url_env}}}",
                    "apiKey": f"{{env:{provider.api_key_env}}}",
                },
                "models": {m: {"name": m} for m in provider.models},
            },
        }
    if include_browser:
        config["mcp"] = {
            "agent_browser": {
                "type": "local",
                "command": ["agent-browser", "mcp", "--tools", "all"],
                "environment": {
                    "AGENT_BROWSER_SESSION": "{env:AGENT_BROWSER_SESSION}",
                    "AGENT_BROWSER_EXECUTABLE_PATH": "/usr/bin/chromium",
                },
            },
        }
    if model:
        config["model"] = model
    if include_oduflow:
        config.setdefault("mcp", {})[env_ops.AGENT_MCP_SERVER] = {
            "type": "remote",
            "url": mcp_url,
            "enabled": True,
            "oauth": False,
            "headers": {
                "Authorization": "Bearer {env:ODUFLOW_MCP_TOKEN}",
            },
        }
    return json.dumps(config, separators=(",", ":"))


def _opencode_provider_env_warning(settings: Settings, team: TeamSettings) -> str:
    """Explain a custom OpenCode provider whose variables the team lacks.

    OpenCode substitutes an unset ``{env:...}`` with an empty string, which
    surfaces only as an opaque connection or 401 error from the gateway.
    Only a provider that ``opencode_model`` selects is checked: a team that
    does not use it must not be told its requests will fail. Returns an empty
    string when there is nothing to warn about.
    """
    provider = settings.agent_opencode_provider
    if provider is None or not settings.agent_opencode_model.startswith(
        f"{provider.id}/"
    ):
        return ""
    env = env_ops._agent_env_vars(settings, team)
    missing = [
        name
        for name in (provider.base_url_env, provider.api_key_env)
        if not env.get(name, "").strip()
    ]
    if not missing:
        return ""
    return branding.rebrand(
        f"the OpenCode model {settings.agent_opencode_model} reads "
        f"{', '.join(missing)}, which this team's agent environment does not "
        "set, so its requests will fail. Set the variables in "
        f"[team.{team.team_id}.agent_env] and restart Oduflow; the server "
        "environment is forwarded only for the known provider keys of a "
        "single-team server."
    )


def _confirm_before_start(cmd: list[str], warning: str) -> list[str]:
    """Wrap a TUI command so a warning stays on screen until Enter is pressed.

    Full-screen TUIs switch to the alternate screen at once and would wipe a
    warning written just before them. The warning is passed as an argument,
    never interpolated into the script.
    """
    script = (
        'printf "\\033[33mWarning: %s\\033[0m\\r\\n\\r\\n'
        'Press Enter to start anyway, or close the console. " "$1"; '
        'read -r _; shift; exec "$@"'
    )
    return ["sh", "-c", script, "sh", warning, *cmd]


def _wire_client_acp_mcp(
    frame: str,
    mcp_url: str,
    mcp_token: str,
    browser_session: str | None,
) -> str:
    """Inject built-in MCP servers into client-configurable ACP sessions.

    The browser intentionally knows neither URL nor token. The WebSocket relay
    augments only ``session/new``/``session/load``/``session/resume`` frames on
    their way to Codex/OpenCode, using ACP's client-provided MCP contract.
    Client-supplied entries under the built-in names are always dropped. Oduflow
    is added only when a scoped token exists; that credential lives only in this
    exec's environment and stdio and is never returned to the browser or disk.

    Agent Browser, a local credentialless stdio server, is added only when a
    ``browser_session`` profile name is given (OpenCode). Codex passes None and
    must not receive it: the coder image's Codex config already defines
    ``agent_browser`` (forwarding ``AGENT_BROWSER_SESSION`` from the exec
    environment), and codex-acp reports a same-named client server as a failed
    startup in every new chat.
    """
    try:
        message = json.loads(frame)
    except json.JSONDecodeError:
        return frame
    if not isinstance(message, dict) or message.get("method") not in {
        "session/new",
        "session/load",
        "session/resume",
    }:
        return frame
    params = message.get("params")
    if not isinstance(params, dict):
        return frame
    existing = params.get("mcpServers")
    servers = existing if isinstance(existing, list) else []
    servers = [
        server
        for server in servers
        if not isinstance(server, dict)
        or server.get("name")
        not in {
            "agent_browser",
            env_ops.AGENT_MCP_SERVER,
            env_ops.LEGACY_AGENT_MCP_SERVER,
        }
    ]
    if browser_session is not None:
        servers.append(
            {
                "name": "agent_browser",
                "command": "agent-browser",
                "args": ["mcp", "--tools", "all"],
                "env": [
                    {"name": "AGENT_BROWSER_SESSION", "value": browser_session},
                    {
                        "name": "AGENT_BROWSER_EXECUTABLE_PATH",
                        "value": "/usr/bin/chromium",
                    },
                ],
            }
        )
    if mcp_token:
        servers.append(
            {
                "type": "http",
                "name": env_ops.AGENT_MCP_SERVER,
                "url": mcp_url,
                "headers": [{"name": "Authorization", "value": f"Bearer {mcp_token}"}],
            }
        )
    params["mcpServers"] = servers
    return json.dumps(message, separators=(",", ":"))


class _LoginRateLimiter:
    """Best-effort in-memory throttle for failed logins (issue #56).

    Tracks failed attempts per client IP in a sliding window; once the threshold
    is reached the IP is locked out for the rest of the window. A successful
    login clears the IP. The dashboard runs in a single uvicorn process, so an
    in-memory store is sufficient.
    """

    def __init__(self, max_attempts: int = 10, window_seconds: int = 300) -> None:
        self.max_attempts = max_attempts
        self.window = window_seconds
        self._failures: dict[str, list[float]] = {}
        self._lock = threading.Lock()

    def _prune(self, key: str, now: float) -> None:
        cutoff = now - self.window
        kept = [t for t in self._failures.get(key, []) if t > cutoff]
        if kept:
            self._failures[key] = kept
        else:
            self._failures.pop(key, None)

    def is_limited(self, key: str) -> bool:
        with self._lock:
            now = time.monotonic()
            self._prune(key, now)
            return len(self._failures.get(key, [])) >= self.max_attempts

    def record_failure(self, key: str) -> None:
        with self._lock:
            now = time.monotonic()
            self._failures.setdefault(key, []).append(now)
            self._prune(key, now)

    def clear(self, key: str) -> None:
        with self._lock:
            self._failures.pop(key, None)


class _ImportStagingLocks:
    """Serialize finalizers that mutate one template import staging tree."""

    def __init__(self) -> None:
        self._locks: dict[str, threading.Lock] = {}
        self._map_lock = threading.Lock()

    def for_path(self, staging: str) -> threading.Lock:
        with self._map_lock:
            if staging not in self._locks:
                self._locks[staging] = threading.Lock()
            return self._locks[staging]


def _build_routes(
    get_settings: Callable[[], Settings],
    locks: LockManager,
) -> list[BaseRoute]:
    # Per-app so test apps and real deployments don't share failure counters.
    login_limiter = _LoginRateLimiter()
    import_staging_locks = _ImportStagingLocks()

    def _set_session_cookie(response: Response, request: Request, token: str) -> None:
        response.set_cookie(
            _AUTH_COOKIE,
            token,
            max_age=_SESSION_MAX_AGE,
            httponly=True,
            samesite="strict",
            secure=is_secure_request(request),
            path="/",
        )

    def _render_dashboard(
        settings: Settings,
        scoped_env: str = "",
        team: TeamSettings | None = None,
        admin: bool = False,
        share_session: bool = False,
    ) -> str:
        """Render the dashboard page. With ``scoped_env`` set it renders in
        shared single-environment mode (see oduflow.ui_scope): the client-side
        surface collapses to that one environment's card. The server-side
        allowlist, not this rendering, is the boundary."""
        html_path = _TEMPLATE_DIR / "dashboard.html"
        return (
            _apply_branding(html_path.read_text(encoding="utf-8"))
            .replace(
                "__PORT_AUTH__",
                "true"
                if settings.routing_mode == "port"
                and any(t.ui_password for t in settings.teams.values())
                else "false",
            )
            .replace("__SHARE_SESSION__", "true" if share_session else "false")
            .replace(
                "__PRODUCTION_TAB_HIDDEN__",
                "" if settings.prod_enabled and not scoped_env else "hidden",
            )
            .replace("__ODUFLOW_VERSION__", html.escape(feedback.oduflow_version()))
            .replace(
                "__ODUFLOW_DIAGNOSTICS__",
                html.escape(
                    feedback.format_diagnostics(feedback.diagnostics(settings))
                ),
            )
            # Read back from a body data attribute, never inlined into a script
            # literal: environment names are git branch names and may carry
            # quotes. Attribute escaping is exactly the right encoding there.
            .replace("__SCOPED_ENV__", html.escape(scoped_env, quote=True))
            .replace(
                "__COPY_TEAM__", html.escape(team.team_id if team else "", quote=True)
            )
            # The create-production modal needs the team zone whichever tab it
            # is opened from, so it ships with the page instead of arriving as
            # a side effect of loading the productions list.
            .replace(
                "__TEAM_BASE_DOMAIN__",
                html.escape(team.base_domain if team else "", quote=True),
            )
            # Production creation refuses without the team's production_token;
            # say so before the form is filled. Ships with the page because the
            # create-production modal also opens from environment cards.
            .replace(
                "__PROD_TOKEN_NOTICE_HIDDEN__",
                ""
                if settings.prod_enabled
                and not scoped_env
                and team is not None
                and not team.production_token
                else "hidden",
            )
            # Only a browser already signed in to the Server settings console
            # gets the link; team members never learn the console exists.
            .replace(
                "__ADMIN_LINK_HIDDEN__", "" if admin and not scoped_env else "hidden"
            )
        )

    def dashboard(request: Request) -> HTMLResponse:
        settings = get_settings()
        # Same resolution as the API: the open (auth-disabled) server sets no
        # request.state.team, and the team-scoped page data (base domain,
        # production-token notice) must not silently fall away there.
        team = _get_ui_team(request)
        page = _render_dashboard(
            settings, team=team, admin=admin_ui.has_admin_session(request, settings)
        )
        return HTMLResponse(page)

    def _team_for_share(
        settings: Settings, env_name: str, key: str, host: str
    ) -> TeamSettings | None:
        """The team whose environment ``env_name`` is shared under ``key``.

        The share secret is the only credential a link carries, so the team is
        resolved from it. In traefik mode the request host names the team, so
        try that one first; the scan is the fallback for port mode (one host,
        many teams)."""
        by_host = settings.get_team_by_hostname(host) if host else None
        candidates = [by_host] if by_host else []
        candidates += [t for t in settings.teams.values() if t is not by_host]
        for team in candidates:
            if team is not None and env_share.verify(team, env_name, key):
                return team
        return None

    def _share_landing_page(target: str, proof: str) -> str:
        url = html.escape(target, quote=True)
        return (
            '<!doctype html><html><head><meta charset="utf-8">'
            f'<meta http-equiv="refresh" content="0;url={url}">'
            "<title>Opening environment</title></head>"
            f'<body><p><a href="{url}">Open the environment</a></p>'
            f'<script>localStorage.setItem("oduflow-share", "{proof}");location.replace({json.dumps(target)});</script>'
            "</body></html>"
        )

    def _share_link_error(message: str, status_code: int) -> Response:
        return Response(message, status_code=status_code, media_type="text/plain")

    def scoped_env_page(request: Request) -> Response:
        """The shared single-environment dashboard at ``/env/<name>``.

        This route authenticates itself (it is outside the team login): either
        the share link's ``?key=``, which is exchanged for a scoped cookie and
        dropped from the URL, or that cookie on later visits. An operator with
        a full session can also open it to preview what the client sees.
        """
        env_name = request.path_params["name"]
        settings = get_settings()
        key = request.query_params.get("key") or ""
        if key:
            client_ip = request.client.host if request.client else "unknown"
            if login_limiter.is_limited(client_ip):
                return _share_link_error(
                    "Too many failed attempts. Try again later.", 429
                )
            team = _team_for_share(settings, env_name, key, request.url.hostname or "")
            if team is None:
                login_limiter.record_failure(client_ip)
                return _share_link_error(
                    "This share link is invalid or has been revoked. "
                    "Ask for a new one.",
                    403,
                )
            # Land on the clean URL so the key leaves the address bar, browser
            # history, and any Referer sent by the page's own requests.
            target = ui_scope.PAGE_PREFIX + quote(env_name, safe="/")
            # Not an HTTP redirect: a link opened from another site (a webmail
            # button) keeps that site as the initiator across redirects, so the
            # browser withholds the SameSite=Strict cookie on the landing
            # request. A navigation started by this page is same-site.
            token = _make_share_token(settings, team, env_name, key)
            proof = (
                _session_proof(settings, token)
                if settings.routing_mode == "port"
                else ""
            )
            response: Response = HTMLResponse(
                _share_landing_page(target, proof),
                headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
            )
            if proof:
                response.headers["X-Oduflow-Session"] = proof
            response.set_cookie(
                ui_scope.SHARE_COOKIE,
                token,
                max_age=_SESSION_MAX_AGE,
                httponly=True,
                samesite="strict",
                secure=is_secure_request(request),
                path="/",
            )
            return response

        share = _check_share_token(
            request.cookies.get(ui_scope.SHARE_COOKIE, ""), settings
        )
        if share and share[1] == env_name:
            if "again" in request.query_params:
                return _share_link_error(
                    "Reopen the original share link to sign in again.", 401
                )
            return HTMLResponse(
                _render_dashboard(settings, scoped_env=env_name, share_session=True)
            )

        auth_enabled = any(t.ui_password for t in settings.teams.values())
        session = request.cookies.get(_AUTH_COOKIE, "")
        operator = _check_cookie_token(session, settings) if session else None
        if operator is not None or not auth_enabled:
            return HTMLResponse(_render_dashboard(settings, scoped_env=env_name))
        return _share_link_error(
            "This link is missing its key. Open the full share link you were "
            "sent (it ends with ?key=...) to get back to this environment. "
            "If you have a team password, sign in at /login instead.",
            401,
        )

    async def login(request: Request) -> Response:
        settings = get_settings()
        # Auth disabled entirely -> the dashboard is open, no login needed.
        if not any(t.ui_password for t in settings.teams.values()):
            return RedirectResponse("/", status_code=302)
        # Already signed in (valid session cookie) -> go straight to the app.
        token = request.cookies.get(_AUTH_COOKIE)
        if (
            token
            and _check_cookie_token(token, settings) is not None
            and "again" not in request.query_params
        ):
            return RedirectResponse("/", status_code=302)
        if request.method == "POST":
            client_ip = request.client.host if request.client else "unknown"
            if login_limiter.is_limited(client_ip):
                return HTMLResponse(
                    _render_login("Too many failed attempts. Try again later."),
                    status_code=429,
                )
            if _is_cross_origin(request.headers):
                return HTMLResponse(
                    _render_login("Cross-origin request blocked."), status_code=403
                )
            password, code = await _read_login_credentials(request)
            team = settings.get_team_by_ui_password(password) if password else None
            if team is not None:
                try:
                    mfa_version = await run_in_threadpool(
                        ui_totp.verify, settings, team, code
                    )
                except ui_totp.TOTPThrottled:
                    return HTMLResponse(
                        _render_login("Too many failed attempts. Try again later."),
                        status_code=429,
                    )
                except (ui_totp.TOTPStateError, OSError):
                    # Fail-closed: log the cause, or the operator sees a 503
                    # with nothing in the log explaining what to restore/reset.
                    logger.exception(
                        "UI 2FA state unavailable for team %s", team.team_id
                    )
                    return HTMLResponse(
                        _render_login(
                            "Sign-in unavailable. Contact the server administrator."
                        ),
                        status_code=503,
                    )
                if mfa_version is not None:
                    token = _make_ui_token(team, settings, mfa_version=mfa_version)
                    response = _login_success(request, settings, token, "/", "team")
                    _set_session_cookie(response, request, token)
                    return response
            login_limiter.record_failure(client_ip)
            return HTMLResponse(
                _render_login("Invalid password or authenticator code."),
                status_code=401,
            )
        return HTMLResponse(_render_login())

    def logout(request: Request) -> RedirectResponse:
        # /logout is public, so the scoped session is read from its cookie
        # rather than request.state. When an operator opened a share link in an
        # already authenticated browser, leaving scoped mode restores that
        # operator session instead of signing it out too.
        settings = get_settings()
        share = _check_share_token(
            request.cookies.get(ui_scope.SHARE_COOKIE, ""), settings
        )
        session = request.cookies.get(_AUTH_COOKIE, "")
        operator = _check_cookie_token(session, settings) if session else None
        if share and operator is not None:
            response = RedirectResponse("/", status_code=303)
            response.delete_cookie(ui_scope.SHARE_COOKIE, path="/", samesite="strict")
            return response
        if share:
            # A visitor with no team credentials: land back on the scoped page,
            # which now explains both ways back in (reopen the link, or sign in).
            target = ui_scope.PAGE_PREFIX + quote(share[1], safe="/")
            response = RedirectResponse(target, status_code=303)
            response.delete_cookie(ui_scope.SHARE_COOKIE, path="/", samesite="strict")
            return response

        # A normal operator logout clears the full session. Also remove any
        # stale scoped cookie that failed validation.
        response = RedirectResponse("/login", status_code=303)
        response.delete_cookie(_AUTH_COOKIE, path="/", samesite="strict")
        response.delete_cookie(ui_scope.SHARE_COOKIE, path="/", samesite="strict")
        return response

    def _brand_image(path: str) -> Response | None:
        """A white-label image from the config dir, if one is installed."""
        if not path:
            return None
        try:
            data = pathlib.Path(path).read_bytes()
        except OSError:
            return None
        return Response(data, media_type="image/png")

    def favicon(request: Request) -> Response:
        custom = _brand_image(branding.current().icon_path)
        if custom:
            return custom
        ico_path = _TEMPLATE_DIR / "favicon.ico"
        return Response(ico_path.read_bytes(), media_type="image/x-icon")

    def logo(request: Request) -> Response:
        custom = _brand_image(branding.current().logo_path)
        if custom:
            return custom
        logo_path = _TEMPLATE_DIR / "logo.png"
        return Response(logo_path.read_bytes(), media_type="image/png")

    _STATIC_MEDIA_TYPES = {
        ".css": "text/css",
        ".js": "application/javascript",
        ".woff2": "font/woff2",
        ".png": "image/png",
        ".md": "text/markdown; charset=utf-8",
    }

    def static_file(request: Request) -> Response:
        filename = request.path_params["filename"]
        if filename in ("icon.png", "apple-icon.png"):
            custom = _brand_image(branding.current().icon_path)
            if custom:
                custom.headers["Cache-Control"] = "public, max-age=86400"
                return custom
        static_dir = (_TEMPLATE_DIR / "static").resolve()
        file_path = (static_dir / filename).resolve()
        media_type = _STATIC_MEDIA_TYPES.get(file_path.suffix)
        if (
            not file_path.is_relative_to(static_dir)
            or media_type is None
            or not file_path.is_file()
        ):
            return Response("Not found", status_code=404)
        return Response(
            file_path.read_bytes(),
            media_type=media_type,
            headers={"Cache-Control": "public, max-age=86400"},
        )

    def _get_ui_team(request: HTTPConnection) -> TeamSettings:
        """Get the team from request state (set by auth middleware) or fallback.

        Accepts any Starlette connection (HTTP ``Request`` or ``WebSocket``);
        both carry the ``state`` populated by the auth middleware.
        """
        if hasattr(request.state, "team"):
            team: TeamSettings = request.state.team
            return team
        settings = get_settings()
        # When auth is enforced (any team has a ui_password), the middleware
        # always populates request.state.team for non-public paths. Reaching
        # here means the request bypassed auth — default-deny instead of silently
        # acting as team "1" (tenant-isolation hazard). The single-team fallback
        # is only for the open (auth-disabled) server.
        if any(t.ui_password for t in settings.teams.values()):
            raise HTTPException(status_code=401, detail="Unauthorized")
        if len(settings.teams) == 1:
            return next(iter(settings.teams.values()))
        return settings.get_team("1")

    def api_list(request: Request) -> JSONResponse:
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            envs = env_ops.list_environments(settings, team)
            # A share link sees exactly its own environment: the scoped
            # dashboard polls this route for its single card.
            scoped_env = getattr(request.state, "scoped_env", None)
            if scoped_env:
                envs = [e for e in envs if e.get("env_name") == scoped_env]
            else:
                publications = tunnel_manager.summaries(
                    settings, team, [e["env_name"] for e in envs]
                )
                shared = env_share.shared_environments(team)
                envs = [
                    {
                        **env,
                        "public_odoo": publications[env["env_name"]],
                        "ui_shared": env["env_name"] in shared,
                    }
                    for env in envs
                ]
            return JSONResponse(
                {"ok": True, "environments": envs},
                headers={"Cache-Control": "no-store"},
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_list")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_start(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            result = env_ops.start_environment(get_settings(), branch, team)
            activity.mark_started(team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_start")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    def api_stop(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            settings = get_settings()
            result = env_ops.stop_environment(settings, team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_stop")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    def api_restart(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            result = env_ops.restart_environment(get_settings(), branch, team)
            activity.mark_started(team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_restart")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    def api_sync(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            settings = get_settings()
            activity.touch(team, branch)
            result = env_ops.pull_environment(settings, team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_sync")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    def api_modules(request: Request) -> JSONResponse:
        """Installed modules, for the dashboard's Upgrade modules picker."""
        try:
            branch = _validate_dev_env_name(request.path_params["branch"])
            team = _get_ui_team(request)
            modules = odoo_ops.list_installed_module_records(
                get_settings(), team, branch
            )
            return JSONResponse({"ok": True, "modules": modules})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_modules")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_modules_apply(request: Request) -> JSONResponse:
        try:
            branch = _validate_dev_env_name(request.path_params["branch"])
        except ValueError as e:
            return _error_text_response(e)
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(
                {"ok": False, "error": "Request body must be a JSON object."},
                status_code=400,
            )
        raw_action = body.get("action")
        action = raw_action.strip() if isinstance(raw_action, str) else ""
        if action not in {"install", "upgrade"}:
            return JSONResponse(
                {"ok": False, "error": "Action must be 'install' or 'upgrade'."},
                status_code=400,
            )
        raw_modules = body.get("modules", "")
        if not isinstance(raw_modules, str):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Modules must be a comma-separated string.",
                },
                status_code=400,
            )
        modules = [m.strip() for m in raw_modules.split(",")]
        modules = [m for m in modules if m]
        if not modules:
            return JSONResponse(
                {"ok": False, "error": "At least one module name is required."},
                status_code=400,
            )
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            settings = get_settings()
            activity.touch(team, branch)
            operation = (
                odoo_ops.install_odoo_modules
                if action == "install"
                else odoo_ops.upgrade_odoo_modules
            )
            result = await _offload(operation, settings, team, branch, *modules)
            exit_code = result["exit_code"]
            applied = result.get("modules", modules)
            # "all" is Odoo's keyword for every installed module, not a module
            # name, so the result reads as a phrase instead of a one-item list.
            applied_label = (
                "all installed modules"
                if action == "upgrade" and applied == [odoo_ops.ALL_MODULES]
                else ", ".join(applied)
            )
            restart_warning = ""
            container_restarted: bool | None = None
            # A failed run is still a completed request: the Odoo log is the
            # answer the developer came for, so it goes to the result modal
            # instead of a one-line toast.
            if exit_code == 0:
                completed_verb = "Installed" if action == "install" else "Upgraded"
                try:
                    await _offload(env_ops.restart_environment, settings, branch, team)
                    container_restarted = True
                    message = (
                        f"{completed_verb}: {applied_label}. Odoo container restarted."
                    )
                except FlowError as e:
                    container_restarted = False
                    restart_error = _public_flow_error(
                        e, context=f"Restart after module {action} in {branch}"
                    )
                    restart_warning = (
                        f"Modules were {action}d, but the Odoo container could not "
                        f"be restarted. {restart_error}"
                    )
                    message = f"{completed_verb}: {applied_label}. Restart failed."
                except Exception:
                    container_restarted = False
                    logger.exception(
                        "Unexpected restart error after module %s in %s",
                        action,
                        branch,
                    )
                    restart_warning = (
                        f"Modules were {action}d, but the Odoo container could not "
                        "be restarted. Check server logs for details."
                    )
                    message = f"{completed_verb}: {applied_label}. Restart failed."
            else:
                verb = "Install" if action == "install" else "Upgrade"
                message = f"{verb} failed: {applied_label}."
            payload: dict[str, Any] = {
                "action": action,
                "message": message,
                "exit_code": exit_code,
                "output": result.get("output", ""),
                "modules_attempted": applied,
            }
            if exit_code == 0:
                success_key = (
                    "modules_installed" if action == "install" else "modules_upgraded"
                )
                payload[success_key] = applied
                payload["container_restarted"] = container_restarted
                if restart_warning:
                    payload["warnings"] = [restart_warning]
            return JSONResponse({"ok": True, "result": payload})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_modules_apply")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    async def api_switch_branch(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        target = ((body or {}).get("branch") or "").strip()
        if not target:
            return JSONResponse(
                {"ok": False, "error": "A target branch is required."}, status_code=400
            )
        new_name = ((body or {}).get("new_name") or "").strip()
        if new_name == branch:
            new_name = ""
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        # The rename target is locked too, so a concurrent create cannot claim
        # the name while the environment is moving onto it.
        lock_target = False
        if new_name:
            try:
                _validate_dev_env_name(new_name)
                lock_target = needs_rename_lock(branch, new_name, team.team_id)
                if lock_target:
                    locks.acquire_env(new_name, team.team_id)
            except ValueError as exc:
                locks.release_env(branch, team.team_id)
                return _error_text_response(exc)
            except BusyError as e:
                locks.release_env(branch, team.team_id)
                return _error_response(e)
        try:
            settings = get_settings()
            activity.touch(team, branch)
            result = await _offload(
                env_ops.switch_environment_branch,
                settings,
                team,
                branch,
                target,
                new_name=new_name or None,
            )
            # A failed module apply after a completed switch is still a
            # completed request (the switch persisted): report it via the
            # result's exit_code/message, exactly like /sync and
            # /modules/apply do.
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_switch_branch")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            if lock_target:
                locks.release_env(new_name, team.team_id)
            locks.release_env(branch, team.team_id)

    async def api_delete(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        # The body is optional (the pre-delete_branch dashboard and API
        # clients POST with no body at all); when present it must be a JSON
        # object, and delete_branch a real boolean — a string would silently
        # mean "true-ish".
        try:
            body = await request.json()
        except Exception:
            body = None
        if body is None:
            body = {}
        if not isinstance(body, dict):
            return JSONResponse(
                {"ok": False, "error": "Request body must be a JSON object."},
                status_code=400,
            )
        delete_branch = body.get("delete_branch", False)
        if not isinstance(delete_branch, bool):
            return JSONResponse(
                {"ok": False, "error": "delete_branch must be a boolean."},
                status_code=400,
            )
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            settings = get_settings()
            warnings = await _offload(
                env_ops.delete_environment,
                settings,
                team,
                branch,
                delete_branch=delete_branch,
            )
            return JSONResponse(
                {"ok": True, "result": {"deleted": branch, "warnings": warnings}}
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    async def api_update(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        odoo_image = (body.get("odoo_image") or "").strip() if body else ""
        new_name = (body.get("new_name") or "").strip() if body else ""
        if new_name == branch:
            new_name = ""
        # "env_vars" present in the body is a full replacement (an empty value
        # clears every user-supplied var); an absent key keeps the current ones.
        env_override = None
        if body and "env_vars" in body:
            env_override = _env_vars_from_body(body.get("env_vars"))
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        # The rename target is locked too, so a concurrent create cannot claim
        # the name while the environment is moving onto it.
        lock_target = False
        if new_name:
            try:
                _validate_dev_env_name(new_name)
                lock_target = needs_rename_lock(branch, new_name, team.team_id)
                if lock_target:
                    locks.acquire_env(new_name, team.team_id)
            except ValueError as exc:
                locks.release_env(branch, team.team_id)
                return _error_text_response(exc)
            except BusyError as e:
                locks.release_env(branch, team.team_id)
                return _error_response(e)
        try:
            settings = get_settings()
            activity.touch(team, branch)
            result = await _offload(
                env_ops.update_environment,
                settings,
                team,
                branch,
                env_override=env_override,
                image_override=odoo_image or None,
                rename_to=new_name or None,
                allow_host_paths=False,
                hostname_override=(body.get("hostname") or "").strip() or None
                if body
                else None,
            )
            if result.get("exit_code"):
                return JSONResponse(
                    {"ok": False, "error": result["message"], "result": result},
                    status_code=500,
                )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            # A rejected new_name (validate_env_name); the message is written
            # for the operator reading it.
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_update")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            if lock_target:
                locks.release_env(new_name, team.team_id)
            locks.release_env(branch, team.team_id)

    def api_env_vars(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            import docker as _docker
            from oduflow.docker_ops.client import get_client as _get_client
            from oduflow.naming import get_resource_name

            settings = get_settings()
            client = _get_client()
            odoo_container_name = get_resource_name(
                branch, "odoo", settings.prefix, team.team_id
            )
            try:
                container = client.containers.get(odoo_container_name)
            except _docker.errors.NotFound:
                return _error_response(
                    NotFoundError(f"Environment '{branch}' not found.")
                )
            env_vars = json.loads(container.labels.get("oduflow.env_vars", "{}"))
            return JSONResponse({"ok": True, "env_vars": env_vars})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_env_vars")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_recreate(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            settings = get_settings()
            result = env_ops.recreate_environment(
                settings, team, branch, allow_host_paths=False
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_recreate")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    @contextlib.contextmanager
    def _template_locks(
        team: TeamSettings, *names: str, operation: str, team_wide: bool
    ) -> Iterator[None]:
        """Take the same locks a template mutation takes on the MCP side.

        Every mutation holds each touched template's own key, so the dashboard
        and the MCP tools exclude each other on the template itself. Only
        ``team_wide=True`` adds the team lock, and only two kinds of operation
        need it: those that remount live environments' overlay filestores
        (publish, refresh, attach, finalize) and delete/rename, whose
        dependent-environment scan is a check-then-act against a concurrent
        create_environment. Importing a brand-new template and editing
        metadata.json are neither, and take the key alone.
        """
        with contextlib.ExitStack() as stack:
            if team_wide:
                stack.enter_context(locks.team_lock(team.team_id, operation=operation))
            # Different spellings can resolve to the same database. Enter
            # its key once so the caller can report the actual conflict.
            keys = (template_lock_key(team.team_id, name) for name in names)
            for key in dict.fromkeys(keys):
                stack.enter_context(locks.env_lock(key, operation=operation))
            yield

    async def api_save_as_template(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        template_name = str((body or {}).get("template_name") or "").strip()
        if not template_name:
            return JSONResponse(
                {"ok": False, "error": "template_name is required"}, status_code=400
            )
        try:
            validate_template_name(template_name)
        except ValueError as e:
            return _error_text_response(e)
        # Team lock (not just the env): publishing can remount other envs' overlay
        # filestores, so it must serialize against the whole team like the MCP tool.
        try:
            with _template_locks(
                team, template_name, operation="save_as_template", team_wide=True
            ):
                activity.touch(team, branch)
                # No overwrite from the UI: publishing over an existing template
                # is a deliberate re-baseline reserved for the MCP tool, so a
                # duplicate name here raises ConflictError (surfaced to the
                # client by _error_response).
                result = await _offload(
                    system_ops.publish_env_as_template,
                    get_settings(),
                    team,
                    branch,
                    template_name=template_name,
                )
            return JSONResponse(
                {
                    "ok": True,
                    "result": {
                        "status": result.get("status"),
                        "env_name": result.get("env_name"),
                        "template_db": result.get("template_db"),
                        "affected_envs": result.get("affected_envs", []),
                        "remount_failures": result.get("remount_failures", []),
                        "pinned_envs": result.get("pinned_envs", []),
                    },
                }
            )
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_save_as_template")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def _template_from_production(team: TeamSettings, prod_name: str) -> str:
        """Resolve ``from_production`` to its managed ``prod-<name>`` template.

        The dashboard counterpart of the MCP resolver, minus its
        ``allow_copy_to_dev_mcp`` gate: that flag only governs agent-initiated
        copies, and the dashboard administrator can always copy a production
        into dev.
        """
        from oduflow.server import (
            _PRODUCTION_DISABLED_MESSAGE,
            ensure_production_template,
        )

        settings = get_settings()
        if not settings.prod_enabled:
            raise PrerequisiteNotMetError(_PRODUCTION_DISABLED_MESSAGE)
        # Raises NotFoundError for an unknown production.
        production_registry.get_production(team, prod_name)
        managed, _published = await _offload(
            ensure_production_template,
            settings,
            team,
            prod_name,
            locks=locks,
            operation="create_environment",
        )
        return str(managed)

    # Accessed only on this dashboard's event loop, never by the Docker workers.
    copies: dict[tuple[str, str], dict[str, Any]] = {}
    copy_tasks: set[asyncio.Task[None]] = set()

    def copy_status(team: TeamSettings, operation: str) -> dict[str, Any] | None:
        cutoff = time.time() - 3600
        for key, record in list(copies.items()):
            if record.get("finished", float("inf")) < cutoff:
                del copies[key]
        return copies.get((team.team_id, operation))

    async def api_copy_status(request: Request) -> JSONResponse:
        job = copy_status(_get_ui_team(request), request.path_params["operation"])
        if job is None:
            return JSONResponse(
                {"ok": False, "error": "Copy not tracked."}, status_code=404
            )
        return JSONResponse({"ok": True, **job}, headers={"Cache-Control": "no-store"})

    async def api_create(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )

        env_name = (body.get("env_name") or "").strip()
        # Older dashboards (and cached ones) send only env_name and mean the
        # branch by it; new ones send both so one branch can back several
        # environments.
        branch = (body.get("branch") or "").strip() or env_name
        env_name = env_name or branch
        template_name_raw = (body.get("template_name") or "").strip()
        hostname = (body.get("hostname") or "").strip()
        from_production = (body.get("from_production") or "").strip()
        # Where the branch starts when origin does not have it yet; it is then
        # created and pushed. Empty keeps the old rule: the branch must exist.
        base_branch = (body.get("base_branch") or "").strip()
        env_vars = _env_vars_from_body(body.get("env_vars"))
        if from_production and template_name_raw:
            return JSONResponse(
                {
                    "ok": False,
                    "error": (
                        "from_production cannot be combined with a template: it "
                        "supplies the database, filestore and code origin itself."
                    ),
                },
                status_code=400,
            )
        if not env_name:
            return JSONResponse(
                {"ok": False, "error": "branch is required."},
                status_code=400,
            )
        try:
            # _validate_dev_env_name, not validate_env_name: this route is the
            # dashboard's dev create path, so it must refuse the production
            # namespace the same way the MCP tool does — a name such as
            # "prod/erp" derives the production's own container, workspace and
            # database.
            env_name = _validate_dev_env_name(env_name)
            # Validated here as well as in create_environment: rejecting a bad
            # DNS label before the lock is taken keeps the message immediate
            # and starts no work that has to be unwound.
            if hostname:
                hostname = validate_env_hostname(hostname)
            if base_branch:
                from oduflow.extra_addons import validate_branch_name

                # Both names reach git (checkout -b, push), so both must be
                # names git accepts as branches.
                validate_branch_name(base_branch)
                validate_branch_name(branch)
        except ValueError as e:
            return _error_text_response(e)

        team = _get_ui_team(request)
        operation = request.headers.get("X-Copy-Operation")
        if operation is not None:
            if not from_production or not re.fullmatch(r"[0-9a-f]{32}", operation):
                return JSONResponse(
                    {"ok": False, "error": "Invalid copy operation."}, status_code=400
                )
            previous = copy_status(team, operation)
            if previous is not None:
                if (
                    previous["env_name"] != env_name
                    or previous["source"] != from_production
                ):
                    return JSONResponse(
                        {"ok": False, "error": "Copy ID already in use."},
                        status_code=409,
                    )
                return JSONResponse({"ok": True, **previous}, status_code=202)
        # Acquire the env lock in its own try so a BusyError returns WITHOUT
        # entering the try/finally below — otherwise the finally would release a
        # lock that another in-flight request holds (issue #42).
        try:
            locks.acquire_env(env_name, team.team_id)
        except BusyError as e:
            return _error_response(e)

        job: dict[str, Any] = {
            "env_name": env_name,
            "source": from_production,
            "state": "running",
            "phase": "Preparing production template",
            "started": time.time(),
        }
        work = _create_locked(
            team,
            body,
            env_name,
            branch,
            from_production,
            template_name_raw,
            hostname,
            base_branch,
            env_vars,
            job,
        )
        if operation is None:
            return await work
        copies[team.team_id, operation] = job

        async def run_copy() -> None:
            try:
                response = await work
                if response.status_code == 200:
                    job["state"] = "succeeded"
                else:
                    job.update(
                        state="failed", error=json.loads(bytes(response.body))["error"]
                    )
            except Exception:
                logger.exception("Background copy failed for %s", env_name)
                job.update(state="failed", error="Internal server error.")
            finally:
                job["finished"] = time.time()

        task = asyncio.create_task(run_copy())
        copy_tasks.add(task)
        task.add_done_callback(copy_tasks.discard)
        return JSONResponse({"ok": True, **job}, status_code=202)

    async def _create_locked(
        team: TeamSettings,
        body: dict[str, Any],
        env_name: str,
        branch: str,
        from_production: str,
        template_name_raw: str,
        hostname: str,
        base_branch: str,
        env_vars: dict[str, str],
        job: dict[str, Any],
    ) -> JSONResponse:
        try:
            repo_url = (body.get("repo_url") or "").strip()
            odoo_image = (body.get("odoo_image") or "").strip()
            git_user = (body.get("git_user") or "").strip()
            extra_addons_raw = body.get("extra_addons")
            auto_install_raw = (body.get("auto_install_modules") or "").strip()
            # Publishing dumps a live production database, so it happens only
            # once the request is past validation and holds the env lock.
            if from_production:
                template_name_raw = await _template_from_production(
                    team, from_production
                )
                job["phase"] = "Creating environment"

            resolved_template: str | None
            if not template_name_raw or template_name_raw.lower() == "none":
                resolved_template = None
            else:
                resolved_template = template_name_raw

            # Load metadata from template
            settings = get_settings()
            extra_dict = None
            # Each extra addon runs git check-ref-format, including template defaults.
            if isinstance(extra_addons_raw, dict):
                extra_dict = (
                    await _offload(_checked_extra_addons, extra_addons_raw) or None
                )
            elif isinstance(extra_addons_raw, str) and extra_addons_raw.strip():
                extra_dict = (
                    await _offload(_parse_extra_addons, extra_addons_raw.strip())
                    or None
                )
            template_env_vars: dict[str, str] = {}
            if resolved_template:
                metadata_path = team.get_template_metadata_path(resolved_template)
                if os.path.isfile(metadata_path):
                    with open(metadata_path) as f:
                        metadata = json.load(f)
                    if not repo_url:
                        repo_url = metadata.get("repo_url", "")
                    if not odoo_image:
                        odoo_image = metadata.get("odoo_image", "")
                    if not git_user:
                        git_user = metadata.get("git_user", "")
                    if extra_dict is None:
                        raw = metadata.get("extra_addons")
                        if raw:
                            # Validated like the request's own mapping: the MCP
                            # create path checks the template's extras too (it
                            # re-parses them), so this one must not be the gap.
                            extra_dict = (
                                await _offload(_checked_extra_addons, raw) or None
                            )
                    if not auto_install_raw:
                        auto_install_raw = metadata.get("auto_install_modules", "")
                    template_env_vars = system_ops._template_env_vars(
                        metadata, resolved_template
                    )
                    if not repo_url and metadata.get("local_path"):
                        return JSONResponse(
                            {
                                "ok": False,
                                "error": (
                                    f"Template '{resolved_template}' was saved from a "
                                    "live-mounted environment. Provide a Git repo_url "
                                    "or use the local CLI or stdio MCP."
                                ),
                            },
                            status_code=400,
                        )

            if not repo_url:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "repo_url is required (not found in template metadata either).",
                    },
                    status_code=400,
                )
            if not odoo_image:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "odoo_image is required (not found in template metadata either).",
                    },
                    status_code=400,
                )
            auto_install_list = (
                [m.strip() for m in auto_install_raw.split(",") if m.strip()]
                if auto_install_raw
                else []
            )
            result = await _offload(
                env_ops.create_environment,
                settings,
                team,
                branch,
                repo_url,
                odoo_image,
                env_name=env_name,
                template_name=resolved_template,
                extra_addons=extra_dict,
                git_user=git_user,
                auto_install_modules=auto_install_list or None,
                # Template env vars are the baseline; the request overrides
                # only the keys it names (same merge as the MCP tool).
                env_vars={**template_env_vars, **env_vars} or None,
                hostname=hostname,
                base_branch=base_branch,
            )
            payload: dict[str, Any] = {"ok": True, "result": result}
            if from_production:
                # Which managed template the copy went through, so the dashboard
                # can name it (and the refresh path) in its confirmation.
                payload["from_production"] = from_production
                payload["template_name"] = resolved_template
            return JSONResponse(payload)
        except FlowError as e:
            # FlowError is an "expected" business error, but for create it is the
            # only record of WHY the environment failed to build (overlay mount,
            # disk/quota, git auth, …): the response often never reaches the
            # browser on multi-minute creates, so log it here to keep the reason
            # in the server journal.
            logger.warning("create_environment failed for %s: %s", env_name, e)
            return _error_response(e)
        except ValueError as e:
            # Deliberate input validation raised deeper in the create path
            # (unsupported hostname for the routing mode, malformed team
            # hostname, …). Same policy as the MCP tools' handle_errors: these
            # messages are authored for the user, so surface them as 400
            # instead of masking them behind a 500.
            logger.warning("create_environment rejected %s: %s", env_name, e)
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_create")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(env_name, team.team_id)

    def _log_lines(request: Request, parameter: str = "n") -> int:
        try:
            return max(1, min(int(request.query_params.get(parameter, "200")), 2000))
        except (ValueError, TypeError):
            return 200

    def api_logs(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        n = _log_lines(request)
        container = (
            ""
            if getattr(request.state, "scoped_env", None)
            else request.query_params.get("container", "")
        )
        try:
            logs = get_environment_logs(
                get_settings(),
                branch,
                n_lines=n,
                container_name=container,
                team=_get_ui_team(request),
            )
            return JSONResponse({"ok": True, "logs": logs})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_logs")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_cleanup(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )
        if not isinstance(body, dict) or type(body.get("force", False)) is not bool:
            return JSONResponse(
                {"ok": False, "error": "force must be a boolean."}, status_code=400
            )
        force = body.get("force", False)
        image_ids = body.get("image_ids", [])
        if not isinstance(image_ids, list) or any(
            not isinstance(image_id, str)
            or not re.fullmatch(r"sha256:[0-9a-f]{64}", image_id)
            for image_id in image_ids
        ):
            return JSONResponse(
                {"ok": False, "error": "image_ids must contain full image IDs."},
                status_code=400,
            )
        # Confirm removes only the orphans the user reviewed in the preview.
        orphans = body.get("orphans", {})
        if not isinstance(orphans, dict) or any(
            key not in _CLEANUP_ORPHAN_KEYS
            or not isinstance(names, list)
            or not all(isinstance(name, str) for name in names)
            for key, names in orphans.items()
        ):
            return JSONResponse(
                {"ok": False, "error": "orphans must list reviewed names by group."},
                status_code=400,
            )
        # Opt-in like the images, and independent of them. A preview never
        # prunes, so the flag without force is refused, not ignored.
        build_cache = body.get("build_cache", False)
        if type(build_cache) is not bool:
            return JSONResponse(
                {"ok": False, "error": "build_cache must be a boolean."},
                status_code=400,
            )
        if build_cache and not force:
            return JSONResponse(
                {"ok": False, "error": "build_cache requires force."},
                status_code=400,
            )

        def run() -> dict[str, Any]:
            settings = get_settings()
            team = _get_ui_team(request)
            if not force:
                # Read-only, like the CLI dry run: no lock, so a scan neither
                # fails on nor blocks the team's environment operations.
                result = system_ops.cleanup_orphans(settings, team, dry_run=True)
                result["images"] = image_cleanup.list_unused_images()
                result["build_cache"] = image_cleanup.build_cache_usage()
                return result
            # Hold locks in the worker so disconnects cannot unlock live work.
            with contextlib.ExitStack() as stack:
                if image_ids or build_cache:
                    # One image or build cache cleanup at a time across all
                    # dashboard teams.
                    stack.enter_context(
                        locks.env_lock(image_cleanup_lock_key(), operation="cleanup")
                    )
                result = {"dry_run": False}
                if any(orphans.values()):
                    # A create may have resources but no container yet. Only
                    # sweep orphans while no environment operation can race us.
                    with contextlib.ExitStack() as orphan_stack:
                        try:
                            orphan_stack.enter_context(
                                locks.team_lock(team.team_id, operation="cleanup")
                            )
                        except BusyError as exc:
                            if not (image_ids or build_cache):
                                raise
                            result["errors"] = [
                                f"Orphan cleanup skipped: {exc} Scan again when the team is idle."
                            ]
                        else:
                            result = system_ops.cleanup_orphans(
                                settings, team, dry_run=False, only=orphans
                            )
                result["images"] = (
                    image_cleanup.remove_unused_images(image_ids)
                    if image_ids
                    else {"removed": [], "skipped": [], "errors": []}
                )
                # After the images, under the same server-wide lock: the cache
                # belongs to the daemon, not to this team.
                result["build_cache"] = (
                    image_cleanup.prune_build_cache() if build_cache else None
                )
            return result

        try:
            return JSONResponse({"ok": True, "result": await _offload(run)})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_cleanup")
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Cleanup failed. Check server logs and scan again to see remaining resources.",
                },
                status_code=500,
            )

    def api_stats(request: Request) -> JSONResponse:
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            containers = get_container_stats(settings, team)
            system = get_system_stats()
            # Cached only — one small JSON read; recomputing storage is an
            # explicit action (the refresh button / the refresh endpoints).
            storage = read_storage_cache(team)
            return JSONResponse(
                {
                    "ok": True,
                    "containers": containers,
                    "system": system,
                    "storage": storage,
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_stats")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_storage_refresh(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            entry = refresh_env_storage(get_settings(), _get_ui_team(request), branch)
            return JSONResponse({"ok": True, "storage": entry})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_storage_refresh")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_usage(request: Request) -> JSONResponse:
        """Cached per-team usage + quotas — the read side for external
        billing/quota tooling (see api_usage_refresh for recomputation)."""
        try:
            team = _get_ui_team(request)
            return JSONResponse(
                {
                    "ok": True,
                    "team_id": team.team_id,
                    "quotas": {
                        "db_quota_gb": team.db_quota_gb,
                        "disk_quota_gb": team.disk_quota_gb,
                    },
                    "usage": read_storage_cache(team),
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_usage")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_usage_refresh(request: Request) -> JSONResponse:
        """Recompute storage for every environment plus team totals. Heavy
        (walks every workspace); meant for operator tooling on a schedule."""
        try:
            team = _get_ui_team(request)
            usage = refresh_team_storage(get_settings(), team)
            return JSONResponse(
                {
                    "ok": True,
                    "team_id": team.team_id,
                    "quotas": {
                        "db_quota_gb": team.db_quota_gb,
                        "disk_quota_gb": team.disk_quota_gb,
                    },
                    "usage": usage,
                }
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_usage_refresh")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_templates(request: Request) -> JSONResponse:
        # Read-only: no lock, so listing templates never bounces off (or delays)
        # a publish. Mirrors the list_templates MCP tool.
        team = _get_ui_team(request)
        try:
            templates = system_ops.list_templates(get_settings(), team)
            return JSONResponse({"ok": True, "templates": templates})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_templates")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_template_sync(request: Request) -> JSONResponse:
        from oduflow import template_sync

        team = _get_ui_team(request)
        settings = get_settings()
        name = request.path_params["name"]
        try:
            validate_template_name(name)
            if not os.path.isdir(team.get_template_dir(name)):
                raise NotFoundError(f"Template '{name}' not found")
            if request.method in {"GET", "HEAD"}:
                return JSONResponse(
                    {"ok": True, **template_sync.inspect_job(settings, team, name)}
                )
            with locks.env_lock(
                template_lock_key(team.team_id, name),
                operation="configure_template_sync",
            ):
                if request.method == "DELETE":
                    template_sync.remove_config(settings, team, name)
                elif request.url.path.endswith("/sync-now"):
                    template_sync.request_run(settings, team, name)
                else:
                    body = await request.json()
                    if not isinstance(body, dict):
                        raise ValueError("JSON body must be an object")
                    template_sync.save_config(settings, team, name, body)
            return JSONResponse({"ok": True})
        except (ValueError, OSError) as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except FlowError as exc:
            return _error_response(exc)

    async def api_env_template_sync(request: Request) -> JSONResponse:
        from oduflow import template_sync

        team = _get_ui_team(request)
        name = request.path_params["branch"]
        try:
            _validate_dev_env_name(name)
            body = await request.json()
            if not isinstance(body, dict) or type(body.get("auto_refresh")) is not bool:
                raise ValueError("auto_refresh must be a boolean")
            with locks.env_lock(
                name, team.team_id, operation="set_template_auto_refresh"
            ):
                env_ops.require_environment(get_settings(), team, name)
                env = next(
                    (
                        e
                        for e in env_ops.list_environments(get_settings(), team)
                        if e["env_name"] == name
                    ),
                    {},
                )
                if env.get("template_name") in (None, "", "none"):
                    raise PrerequisiteNotMetError("Environment has no source template")
                template_sync.set_env_policy(team, name, body["auto_refresh"])
            return JSONResponse({"ok": True})
        except ValueError as exc:
            return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)
        except FlowError as exc:
            return _error_response(exc)

    async def api_import_template_from_odoo(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"ok": False, "error": "JSON body must be an object"},
                status_code=400,
            )

        # "odoo_url" is the legacy field name the dashboard form still posts.
        source = str(body.get("source") or body.get("odoo_url") or "").strip()
        master_pwd = str(body.get("master_pwd") or "")
        db_name = str(body.get("db_name") or "").strip()
        template_name = str(body.get("template_name") or "").strip()
        without_filestore = body.get("without_filestore", False)
        overwrite = body.get("overwrite", False)
        refresh = body.get("refresh", False)
        s3_endpoint = str(body.get("s3_endpoint") or "").strip()
        s3_access_key = str(body.get("s3_access_key") or "")
        s3_secret_key = str(body.get("s3_secret_key") or "")
        s3_region = str(body.get("s3_region") or "").strip()
        for flag_name, flag in (
            ("without_filestore", without_filestore),
            ("overwrite", overwrite),
            ("refresh", refresh),
        ):
            if not isinstance(flag, bool):
                return JSONResponse(
                    {"ok": False, "error": f"{flag_name} must be a boolean"},
                    status_code=400,
                )
        if not source and not refresh:
            return JSONResponse(
                {"ok": False, "error": "source is required"}, status_code=400
            )
        # Only the Odoo database-manager path needs the master password.
        if not master_pwd and source.startswith(("http://", "https://")):
            return JSONResponse(
                {"ok": False, "error": "master_pwd is required"}, status_code=400
            )
        if not template_name:
            return JSONResponse(
                {"ok": False, "error": "template_name is required"}, status_code=400
            )
        try:
            validate_template_name(template_name)
        except ValueError as e:
            return _error_text_response(e)

        # New templates need only their own key; replacements also protect
        # environments while changing their overlay lower layer.
        try:
            with _template_locks(
                team,
                template_name,
                operation="import_template",
                team_wide=False,
            ):
                result = await _offload(
                    system_ops.import_template,
                    get_settings(),
                    team,
                    lock=lambda: locks.team_lock_blocking(
                        team.team_id, 300, operation="import_template"
                    ),
                    source=source,
                    master_pwd=master_pwd,
                    db_name=db_name,
                    template_name=template_name,
                    without_filestore=without_filestore,
                    overwrite=overwrite,
                    refresh=refresh,
                    s3_endpoint=s3_endpoint,
                    s3_access_key=s3_access_key,
                    s3_secret_key=s3_secret_key,
                    s3_region=s3_region,
                )
            payload = {
                "template_name": result.get("template_name"),
                "source_url": result.get("source_url"),
                "source_db": result.get("source_db"),
                "odoo_version": result.get("odoo_version"),
                "odoo_image": result.get("odoo_image"),
                "template_db": result.get("template_db"),
                "includes_filestore": result.get("includes_filestore"),
                "zip_size_mb": result.get("zip_size_mb"),
                "restore_seconds": result.get("restore_seconds"),
                "affected_envs": result.get("affected_envs", []),
                "remount_failures": result.get("remount_failures", []),
                "pinned_envs": result.get("pinned_envs", []),
            }
            if "dump_reloaded" in result:  # s3 / local-path / refresh engine
                payload.update(
                    {
                        "status": result.get("status"),
                        "dump_reloaded": result.get("dump_reloaded"),
                        "downloaded_files": result.get("downloaded_files"),
                        "downloaded_mb": result.get("downloaded_mb"),
                        "reused_files": result.get("reused_files"),
                        "removed_files": result.get("removed_files"),
                    }
                )
            return JSONResponse({"ok": True, "result": payload})
        except FlowError as e:
            logger.warning(
                "import_template failed for template %s: %s", template_name, e
            )
            return _error_response(e)
        except Exception:
            logger.exception(
                "Unexpected error in api_import_template_from_odoo for template %s",
                template_name,
            )
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_template_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            with _template_locks(
                team, name, operation="delete_template", team_wide=True
            ):
                result = system_ops.delete_template(get_settings(), team, name)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_template_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_template_rename(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        new_name = str((body or {}).get("new_name") or "").strip()
        if not new_name:
            return JSONResponse(
                {"ok": False, "error": "new_name is required"}, status_code=400
            )
        # Both names: the destination needs a key too, or an import into
        # `new_name` could create that template between rename_template's
        # "does the target exist?" check and its os.rename.
        try:
            with _template_locks(
                team, name, new_name, operation="rename_template", team_wide=True
            ):
                result = await _offload(
                    system_ops.rename_template, get_settings(), team, name, new_name
                )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_template_rename")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_s3_browse(request: Request) -> JSONResponse:
        """One level of an S3 bucket for the import dialog's object browser.

        Read-only and not template-locked: it creates nothing and an operator
        typically browses while an unrelated import runs. ``template`` signs
        with that template's stored secret, so re-pointing an existing S3
        template never sends its secret back to the browser.
        """
        team = _get_ui_team(request)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        if not isinstance(body, dict):
            return JSONResponse(
                {"ok": False, "error": "JSON body must be an object"}, status_code=400
            )
        try:
            result = await _offload(
                template_import.browse_source,
                get_settings(),
                team,
                bucket=str(body.get("bucket") or "").strip(),
                prefix=str(body.get("prefix") or ""),
                continuation_token=str(body.get("continuation_token") or ""),
                endpoint=str(body.get("endpoint") or "").strip(),
                region=str(body.get("region") or "").strip(),
                access_key=str(body.get("access_key") or ""),
                secret_key=str(body.get("secret_key") or ""),
                template_name=str(body.get("template") or "").strip(),
            )
            return JSONResponse({"ok": True, **result})
        except ValueError as e:  # invalid bucket, endpoint or template name
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_s3_browse")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_template_metadata(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            result = system_ops.get_template_metadata(team, name)
            return JSONResponse({"ok": True, **result})
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except UnicodeDecodeError:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Template metadata is not valid UTF-8.",
                },
                status_code=400,
            )
        except Exception:
            logger.exception("Unexpected error in api_template_metadata")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_template_metadata_update(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            validate_template_name(name)
            body = await request.json()
        except (TypeError, ValueError) as e:
            message = _public_error_text(e) or "Invalid JSON body"
            return JSONResponse({"ok": False, "error": message}, status_code=400)

        if not isinstance(body, dict):
            return JSONResponse(
                {"ok": False, "error": "JSON body must be an object"},
                status_code=400,
            )

        content = body.get("content")
        revision = body.get("revision")
        if not isinstance(content, str):
            return JSONResponse(
                {"ok": False, "error": "content must be a string"}, status_code=400
            )
        if not isinstance(revision, str):
            return JSONResponse(
                {"ok": False, "error": "revision must be a string"}, status_code=400
            )

        # Template key, not the team lock: this rewrites one metadata.json and
        # remounts nothing. Concurrent editors are already rejected by the
        # revision check inside update_template_metadata; the key is what keeps
        # a publish or an import into this template from interleaving.
        try:
            with _template_locks(
                team, name, operation="update_template_metadata", team_wide=False
            ):
                result = system_ops.update_template_metadata(
                    team, name, content, revision
                )
            return JSONResponse({"ok": True, **result})
        except ConflictError as e:
            return _error_text_response(e, 409)
        except (TypeError, ValueError) as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_template_metadata_update")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    # --- Import from Odoo.sh (push-based template ingest) ------------------

    def _import_token_value(request: Request) -> str:
        """Read the import token from the Authorization: Bearer header only.

        A ``?token=`` query param is deliberately NOT accepted: these endpoints
        bypass UI session authentication, so the token is the sole credential.
        Tokens in URLs leak into proxy/CDN access logs and Referer headers. The
        official ``import-odoo.sh`` client always sends the Bearer header."""
        auth = request.headers.get("authorization", "")
        if auth.startswith("Bearer "):
            return auth[len("Bearer ") :].strip()
        return ""

    def _resolve_import_token(
        request: Request,
    ) -> tuple[TeamSettings, dict[str, object]]:
        """Authenticate an ingest request; accepting it extends the token."""
        team, record = import_tokens.load_token(
            get_settings(), _import_token_value(request)
        )
        request.state.import_token = (team, str(record["token"]))
        return team, record

    def _import_token_activity(handler: Any) -> Any:
        """Also count an ingest request as use of its token when it finishes.

        The token was checked when the request started. A large body (a
        filestore chunk, a dump part) or a long restore can take longer than
        the idle timeout, and the client's next request must still be
        accepted. Requests whose token was rejected extend nothing."""

        def _done(request: Request) -> None:
            accepted = getattr(request.state, "import_token", None)
            if accepted is None:
                return
            try:
                import_tokens.touch(*accepted)
            except OSError:
                # The request's own answer stands; at worst the token expires
                # 15 minutes after this request started.
                logger.warning(
                    "Could not extend an Odoo.sh import token", exc_info=True
                )

        if inspect.iscoroutinefunction(handler):

            @functools.wraps(handler)
            async def _async_wrapper(request: Request) -> Any:
                try:
                    return await handler(request)
                finally:
                    _done(request)

            return _async_wrapper

        # Sync handlers stay sync, so Starlette keeps running them (finalize's
        # restore in particular) in its thread pool, off the event loop.
        @functools.wraps(handler)
        def _sync_wrapper(request: Request) -> Any:
            try:
                return handler(request)
            finally:
                _done(request)

        return _sync_wrapper

    def _backup_timestamp(path: str) -> str:
        # Informational only: a missing/legacy timestamp cannot confirm a
        # successful overwrite.
        try:
            with open(path) as f:
                data = json.load(f)
        except (OSError, ValueError):
            return ""
        return (
            str(data.get("backup_datetime_utc") or "") if isinstance(data, dict) else ""
        )

    def _import_progress(
        team: TeamSettings, template_name: str, token: str
    ) -> dict[str, object]:
        """Derive resumable upload progress from the import staging directory.

        Before promotion, live template files are deliberately ignored so an
        overwrite cannot fake progress from old data. A ``.promoted`` marker
        explicitly switches missing artifacts to the live copy, allowing a
        failed final restore to retry without re-uploading moved files. The
        live filestore counts only under ``.filestore-promoted``: a
        database-only finalize promotes the dump but keeps an older filestore.
        """
        staging = team.get_import_staging_dir(template_name)  # validates name
        promoted = os.path.isfile(os.path.join(staging, ".promoted"))
        filestore_promoted = os.path.isfile(
            os.path.join(staging, ".filestore-promoted")
        )
        receipt = system_ops.import_publication_receipt(staging, token)
        if os.path.isfile(receipt):
            with open(receipt) as f:
                published = json.load(f)
            promoted = True
            filestore_promoted = published.get("filestore") == "imported"
        live_dir = team.get_template_dir(template_name)
        staged_meta = os.path.join(staging, "metadata.json")
        staged_dump = os.path.join(staging, "dump.sql.gz")
        live_meta = team.get_template_metadata_path(template_name)
        live_dump = os.path.join(live_dir, "dump.sql.gz")
        manifest = os.path.isfile(staged_meta) or (
            promoted and os.path.isfile(live_meta)
        )
        dump = os.path.isfile(staged_dump) or (promoted and os.path.isfile(live_dump))
        # dump_bytes lets a chunked upload resume mid-file: bytes already on the
        # server, whether the dump is complete (final file) or partial (.part).
        if dump:
            dump_path = staged_dump if os.path.isfile(staged_dump) else live_dump
            dump_bytes = os.path.getsize(dump_path)
        else:
            dpart = os.path.join(staging, "dump.sql.gz.part")
            dump_bytes = os.path.getsize(dpart) if os.path.isfile(dpart) else 0
        staged_fs_dir = os.path.join(staging, "filestore")
        fs_dir = (
            staged_fs_dir
            if os.path.isdir(staged_fs_dir)
            else team.get_template_filestore_path(template_name)
            if filestore_promoted
            else staged_fs_dir
        )
        chunks: list[str] = []
        if os.path.isdir(fs_dir):
            # A chunk directory appears only after its tar was extracted in
            # full and atomically renamed into place (extract_filestore_chunk),
            # so its presence means that chunk is complete.
            for entry in os.listdir(fs_dir):
                if (
                    re.fullmatch(r"[0-9a-f]{2}", entry) or entry == "checklist"
                ) and os.path.isdir(os.path.join(fs_dir, entry)):
                    chunks.append(entry)
        # File-backed addons (Enterprise/Themes/private extras): a dir under
        # addons/ appears only after its tar fully extracted (extract_addon_dir).
        addons_dir = os.path.join(staging, "addons")
        addons: list[str] = []
        if os.path.isdir(addons_dir):
            for entry in os.listdir(addons_dir):
                if not entry.startswith(".") and os.path.isdir(
                    os.path.join(addons_dir, entry)
                ):
                    addons.append(entry)
        # A local directory alone doesn't identify the category that uploaded it.
        addon_categories: dict[str, str] = {}
        # Remote addons (cloned server-side) are announced in addons.json only.
        remote_addons: list[str] = []
        addons_manifest = os.path.join(staging, "addons.json")
        if os.path.isfile(addons_manifest):
            try:
                with open(addons_manifest) as f:
                    for e in json.load(f):
                        if not isinstance(e, dict) or not e.get("name"):
                            continue
                        name = str(e["name"])
                        if e.get("kind") == "remote":
                            remote_addons.append(name)
                        elif e.get("kind") == "local" and name in addons:
                            addon_categories[name] = str(e.get("category") or "")
            except (OSError, ValueError):
                pass
        # Partial addon tars (chunked upload in progress): received bytes per
        # addon, so a resumed run can restart an incomplete one.
        addon_bytes: dict[str, int] = {}
        if os.path.isdir(staging):
            for entry in os.listdir(staging):
                if entry.startswith(".addon_") and entry.endswith(".tar.part"):
                    nm = entry[len(".addon_") : -len(".tar.part")]
                    addon_bytes[nm] = os.path.getsize(os.path.join(staging, entry))
        return {
            "manifest": manifest,
            "backup_datetime_utc": _backup_timestamp(
                staged_meta if os.path.isfile(staged_meta) else live_meta
            )
            if manifest
            else "",
            "dump": dump,
            "dump_bytes": dump_bytes,
            "filestore_chunks": sorted(chunks),
            "addons": sorted(addons),
            "addon_categories": addon_categories,
            "addon_bytes": addon_bytes,
            "remote_addons": sorted(set(remote_addons)),
        }

    def import_odoo_script(request: Request) -> Response:
        script = (_TEMPLATE_DIR / "import-odoo.sh").read_text(encoding="utf-8")
        brand = branding.current()
        # The script quotes its messages for bash and for an inline Python
        # program, so only characters that are inert in both reach it.
        name = re.sub(r"[^\w .&+-]", "", brand.name).strip() or brand.slug
        script = dataclasses.replace(brand, name=name).rebrand(script)
        return Response(
            script,
            media_type="text/x-shellscript; charset=utf-8",
            headers={"Cache-Control": "no-store"},
        )

    async def api_import_token(request: Request) -> JSONResponse:
        """Mint a short-lived import token for a target template (UI-authed).

        Optional booleans ``with_enterprise`` / ``with_themes`` /
        ``with_extra_addons`` append the matching ``--with-*`` flags to the
        returned command so the checkboxes in the import dialog drive what the
        Odoo.sh client downloads; ``without_filestore`` appends
        ``--without-filestore`` for a database-only import.
        ``addon_error_policy`` and ``without_filestore`` are stored with the
        token: the first controls strict versus best-effort addon wiring at
        finalize, the second keeps finalize database-only whatever the client
        sends.
        """
        team = _get_ui_team(request)
        with_flags: list[str] = []
        try:
            body = await request.body()
            data = json.loads(body or b"{}") or {}
            template_name = str(data.get("template_name") or "").strip()
            if not template_name:
                return JSONResponse(
                    {"ok": False, "error": "template_name is required"},
                    status_code=400,
                )
            from oduflow.naming import validate_template_name

            validate_template_name(template_name)
            if data.get("with_enterprise"):
                with_flags.append("--with-enterprise")
            if data.get("with_themes"):
                with_flags.append("--with-themes")
            if data.get("with_extra_addons"):
                with_flags.append("--with-extra-addons")
            without_filestore = bool(data.get("without_filestore"))
            if without_filestore:
                with_flags.append("--without-filestore")
            addon_error_policy = str(
                data.get("addon_error_policy")
                or import_tokens.ADDON_ERROR_POLICY_STRICT
            )
            record = import_tokens.create_token(
                team,
                template_name,
                addon_error_policy=addon_error_policy,
                without_filestore=without_filestore,
            )
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_import_token")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

        # https:// behind a TLS-terminating proxy, so the pasted command never
        # sends the Bearer token over plaintext (and -L follows any residual
        # http->https redirect).
        base = request_origin(request)
        command = (
            f"curl -sSfL {base}/import-odoo.sh | bash -s -- "
            f"--server {base} --token {record['token']}"
        )
        if with_flags:
            command += " " + " ".join(with_flags)
        return JSONResponse(
            {
                "ok": True,
                "token": record["token"],
                "template_name": template_name,
                "expires_at": record["expires_at"],
                "max_expires_at": record["max_expires_at"],
                "command": command,
            }
        )

    def api_import_status(request: Request) -> JSONResponse:
        try:
            team, record = _resolve_import_token(request)
            name = str(record["template_name"])
            if system_ops.template_publication_pending(team, name):
                with _template_locks(
                    team, name, operation="recover_import", team_wide=True
                ):
                    system_ops.recover_template_publication(get_settings(), team, name)
            progress = _import_progress(team, name, str(record["token"]))
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        return JSONResponse(
            {
                "ok": True,
                "template_name": record["template_name"],
                "published_backup_datetime_utc": _backup_timestamp(
                    team.get_template_metadata_path(name)
                ),
                "progress": progress,
                "expires_at": record["expires_at"],
                "max_expires_at": record["max_expires_at"],
            }
        )

    async def api_import_manifest(request: Request) -> JSONResponse:
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        body = await request.body()
        try:
            manifest = json.loads(body or b"{}")
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid manifest JSON"}, status_code=400
            )

        template_name = str(record["template_name"])
        branch = str(manifest.get("odoo_branch") or "").strip()  # e.g. "18.0"
        metadata = {
            "odoo_image": f"odoo:{branch}" if branch else "",
            "repo_url": "",
            "source": "odoo.sh",
            "source_db": manifest.get("name", ""),
            "source_revision": manifest.get("revision", ""),
            "source_repository": manifest.get("repository", ""),
            "odoo_version": branch,
            "modules": manifest.get("installed_modules", {}),
            "backup_datetime_utc": manifest.get("backup_datetime_utc", ""),
        }
        try:
            staging = team.get_import_staging_dir(template_name)
            os.makedirs(staging, exist_ok=True)
            # 0600 from birth: the staged file is promoted into the live
            # template dir with its mode, and template metadata is owner-only.
            fsutil.atomic_write_private_json(
                os.path.join(staging, "metadata.json"), metadata, sort_keys=False
            )
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        return JSONResponse({"ok": True})

    async def _receive_offset_chunk(
        request: Request, part_path: str, offset: int, total: int
    ) -> tuple[str, int]:
        """Resume a range, even if a disconnected request wrote only its prefix."""
        cur = os.path.getsize(part_path) if os.path.exists(part_path) else 0
        if offset < 0 or offset > cur or offset >= total or (offset and cur > total):
            async for _ in request.stream():
                pass
            return "gap", cur
        # A fresh upload starts at zero. For retries, verify the overlap
        # without truncating later parts that have already arrived.
        with open(part_path, "w+b" if offset == 0 else "r+b") as f:
            f.seek(offset)
            overlap = cur - offset if offset else 0
            async for data in request.stream():
                if f.tell() + len(data) > total:
                    return "gap", os.fstat(f.fileno()).st_size
                n = min(overlap, len(data))
                if n and f.read(n) != data[:n]:
                    return "gap", cur
                overlap -= n
                if len(data) > n:
                    f.write(data[n:])
        return "written", os.path.getsize(part_path)

    @_import_token_activity
    async def api_import_dump(request: Request) -> JSONResponse:
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        template_name = str(record["template_name"])
        try:
            staging = team.get_import_staging_dir(template_name)
        except ValueError as e:
            return _error_text_response(e)
        os.makedirs(staging, exist_ok=True)
        dest = os.path.join(staging, "dump.sql.gz")
        part = f"{dest}.part"

        offset_raw = request.query_params.get("offset")
        if offset_raw is None:
            # Legacy single-shot upload (no chunking): stream straight through.
            try:
                with open(part, "wb") as f:
                    async for chunk in request.stream():
                        f.write(chunk)
                os.replace(part, dest)
            except Exception:
                if os.path.exists(part):
                    os.remove(part)
                logger.exception("Failed to receive dump for %s", template_name)
                return JSONResponse(
                    {"ok": False, "error": "Internal server error."}, status_code=500
                )
            return JSONResponse({"ok": True})

        # Chunked upload: append at `offset`, complete when the part hits `total`.
        if os.path.isfile(dest):  # already assembled — retry after completion
            return JSONResponse(
                {"ok": True, "received": os.path.getsize(dest), "complete": True}
            )
        try:
            offset = int(offset_raw)
            total = int(request.query_params.get("total", "0"))
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "offset and total must be integers"},
                status_code=400,
            )
        try:
            state, size = await _receive_offset_chunk(request, part, offset, total)
        except Exception:
            logger.exception("Failed to receive dump chunk for %s", template_name)
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        if state == "gap":
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"unexpected offset {offset}, expected {size}",
                    "expected": size,
                },
                status_code=409,
            )
        complete = total > 0 and size >= total
        if complete:
            os.replace(part, dest)
        return JSONResponse({"ok": True, "received": size, "complete": complete})

    @_import_token_activity
    async def api_import_filestore(request: Request) -> JSONResponse:
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        chunk = request.query_params.get("chunk", "").strip()
        if not re.fullmatch(r"[0-9a-f]{2}|checklist", chunk):
            return JSONResponse(
                {"ok": False, "error": f"Invalid filestore chunk '{chunk}'"},
                status_code=400,
            )
        template_name = str(record["template_name"])
        try:
            staging = team.get_import_staging_dir(template_name)
        except ValueError as e:
            return _error_text_response(e)
        fs_dir = os.path.join(staging, "filestore")
        os.makedirs(staging, exist_ok=True)
        fd, tmp_tar = tempfile.mkstemp(
            dir=staging, prefix=f".chunk_{chunk}_", suffix=".tar"
        )
        try:
            with os.fdopen(fd, "w+b") as f:
                async for data in request.stream():
                    f.write(data)
                # The streaming client appends this only after tar exits
                # successfully. A valid archive alone can omit unreadable
                # files. Older versions sent unframed tars.
                if request.query_params.get("trailer") == "1":
                    marker = b"ODUFLOW-TAR-OK\n"
                    size = max(0, f.tell() - len(marker))
                    f.seek(size)
                    if f.read(len(marker)) != marker:
                        return JSONResponse(
                            {"ok": False, "error": "Incomplete filestore chunk."},
                            status_code=400,
                        )
                    f.truncate(size)

            # Atomic: the chunk dir appears in staging only after the whole tar
            # extracted, so a truncated upload is never mistaken for a complete
            # chunk on resume.
            def _finish_filestore_chunk() -> None:
                with import_staging_locks.for_path(staging):
                    if os.path.isdir(os.path.join(fs_dir, chunk)):
                        return
                    system_ops.extract_filestore_chunk(tmp_tar, fs_dir, chunk)

            await _offload(_finish_filestore_chunk)
        except Exception:
            logger.exception(
                "Failed to receive filestore chunk %s for %s", chunk, template_name
            )
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            if os.path.exists(tmp_tar):
                os.remove(tmp_tar)
        return JSONResponse({"ok": True})

    _ADDON_NAME_RE = re.compile(r"^[a-zA-Z0-9_-]{1,63}$")

    def _record_import_addon(
        team: TeamSettings, template_name: str, entry: dict[str, object]
    ) -> None:
        """Append/replace an addon descriptor in the staging addons.json.

        Keyed by name so a resumed upload updates rather than duplicates.
        """
        staging = team.get_import_staging_dir(template_name)  # validates name
        os.makedirs(staging, exist_ok=True)
        path = os.path.join(staging, "addons.json")
        entries: list[Any] = []
        if os.path.isfile(path):
            try:
                with open(path) as f:
                    loaded = json.load(f)
                if isinstance(loaded, list):
                    entries = [
                        e
                        for e in loaded
                        if isinstance(e, dict) and e.get("name") != entry["name"]
                    ]
            except (OSError, ValueError):
                entries = []
        entries.append(entry)
        fd, staged_path = tempfile.mkstemp(
            dir=staging, prefix=".addons_", suffix=".json"
        )
        try:
            with os.fdopen(fd, "w") as f:
                json.dump(entries, f, indent=2)
            os.replace(staged_path, path)
        finally:
            if os.path.exists(staged_path):
                os.remove(staged_path)

    @_import_token_activity
    async def api_import_addon(request: Request) -> JSONResponse:
        """Receive one addon directory (tar stream) that becomes a local
        (remote-less) extra-addons repo — Enterprise, Themes or a private extra
        repo that cannot be cloned."""
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        name = request.query_params.get("name", "").strip()
        if not _ADDON_NAME_RE.match(name):
            return JSONResponse(
                {"ok": False, "error": f"Invalid addon name '{name}'"},
                status_code=400,
            )
        branch = request.query_params.get("branch", "").strip()
        category = request.query_params.get("category", "").strip()
        template_name = str(record["template_name"])
        try:
            staging = team.get_import_staging_dir(template_name)
        except ValueError as e:
            return _error_text_response(e)
        addons_dir = os.path.join(staging, "addons")
        os.makedirs(staging, exist_ok=True)
        part = os.path.join(staging, f".addon_{name}.tar.part")

        def _finish(final_tar: str) -> None:
            """Extract the assembled tar and record the addon; clean up."""
            try:
                archive_bytes = os.path.getsize(final_tar)
                with import_staging_locks.for_path(staging):
                    if not os.path.isdir(os.path.join(addons_dir, name)):
                        system_ops.extract_addon_dir(final_tar, addons_dir, name)
                    _record_import_addon(
                        team,
                        template_name,
                        {
                            "name": name,
                            "kind": "local",
                            "branch": branch,
                            "origin_url": "",
                            "category": category,
                            "archive_bytes": archive_bytes,
                        },
                    )
            finally:
                if os.path.exists(final_tar):
                    os.remove(final_tar)

        offset_raw = request.query_params.get("offset")
        if offset_raw is None:
            # Legacy single-shot upload (no chunking).
            fd, final_tar = tempfile.mkstemp(
                dir=staging, prefix=f".addon_{name}_", suffix=".tar"
            )
            try:
                with os.fdopen(fd, "wb") as f:
                    async for data in request.stream():
                        f.write(data)
                await _offload(_finish, final_tar)
            except Exception:
                logger.exception(
                    "Failed to receive addon %s for %s", name, template_name
                )
                return JSONResponse(
                    {"ok": False, "error": "Internal server error."}, status_code=500
                )
            finally:
                if os.path.exists(final_tar):
                    os.remove(final_tar)
            return JSONResponse({"ok": True})

        # Chunked upload: append at `offset`, extract when the part hits `total`.
        try:
            offset = int(offset_raw)
            total = int(request.query_params.get("total", "0"))
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "offset and total must be integers"},
                status_code=400,
            )
        if os.path.isdir(os.path.join(addons_dir, name)):  # already extracted
            # The final reply may have been lost. Only acknowledge the size
            # of the archive we actually extracted, never a new claimed total.
            try:
                with open(os.path.join(staging, "addons.json")) as descriptor:
                    entries = json.load(descriptor)
                received = next(
                    (
                        entry.get("archive_bytes")
                        for entry in entries
                        if isinstance(entry, dict)
                        and entry.get("name") == name
                        and entry.get("kind") == "local"
                    ),
                    None,
                )
            except (OSError, ValueError, TypeError):
                received = None
            if received != total or not 0 <= offset < total:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "Cannot confirm staged addon size. Check import status before retrying.",
                    },
                    status_code=409,
                )
            return JSONResponse({"ok": True, "received": received, "complete": True})
        try:
            state, size = await _receive_offset_chunk(request, part, offset, total)
        except Exception:
            logger.exception(
                "Failed to receive addon chunk %s for %s", name, template_name
            )
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        if state == "gap":
            return JSONResponse(
                {
                    "ok": False,
                    "error": f"unexpected offset {offset}, expected {size}",
                    "expected": size,
                },
                status_code=409,
            )
        complete = total > 0 and size >= total
        if complete:
            fd, final_tar = tempfile.mkstemp(
                dir=staging, prefix=f".addon_{name}_", suffix=".tar"
            )
            os.close(fd)
            try:
                os.replace(part, final_tar)
                await _offload(_finish, final_tar)
            except Exception:
                logger.exception(
                    "Failed to finalize addon %s for %s", name, template_name
                )
                return JSONResponse(
                    {"ok": False, "error": "Internal server error."}, status_code=500
                )
            finally:
                if os.path.exists(final_tar):
                    os.remove(final_tar)
        return JSONResponse({"ok": True, "received": size, "complete": complete})

    async def api_import_addon_remote(request: Request) -> JSONResponse:
        """Announce a reachable extra repo (no files uploaded) — it is cloned
        from its origin at finalize so it stays updatable via Oduflow."""
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        try:
            body = await request.json()
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        name = str((body or {}).get("name") or "").strip()
        if not _ADDON_NAME_RE.match(name):
            return JSONResponse(
                {"ok": False, "error": f"Invalid addon name '{name}'"},
                status_code=400,
            )
        origin_url = str((body or {}).get("origin_url") or "").strip()
        if not origin_url:
            return JSONResponse(
                {"ok": False, "error": "origin_url is required"}, status_code=400
            )
        try:
            from oduflow.url_safety import assert_allowed_url

            assert_allowed_url(origin_url, require_https=True, allow_private=True)
        except FlowError as e:
            return _error_response(e)
        branch = str((body or {}).get("branch") or "").strip()
        template_name = str(record["template_name"])
        try:
            staging = team.get_import_staging_dir(template_name)

            def _record_remote_addon() -> None:
                with import_staging_locks.for_path(staging):
                    _record_import_addon(
                        team,
                        template_name,
                        {
                            "name": name,
                            "kind": "remote",
                            "branch": branch,
                            "origin_url": origin_url,
                            "category": "extra",
                        },
                    )

            await _offload(_record_remote_addon)
        except ValueError as e:  # invalid template name
            return _error_text_response(e)
        return JSONResponse({"ok": True})

    @_import_token_activity
    def api_import_finalize(request: Request) -> JSONResponse:
        try:
            team, record = _resolve_import_token(request)
        except FlowError as e:
            return _error_response(e)
        template_name = str(record["template_name"])
        # Database-only when the token was minted so or the client ran with
        # --without-filestore: either way staged chunks are not promoted, so a
        # disagreement can only leave the live filestore in place, never
        # replace it with a partial one.
        flag = request.query_params.get("without_filestore", "0").strip().lower()
        if flag in {"1", "true", "yes", "on"}:
            without_filestore = True
        elif flag in {"0", "false", "no", "off", ""}:
            without_filestore = bool(record.get("without_filestore"))
        else:
            return JSONResponse(
                {"ok": False, "error": "without_filestore must be 1 or 0."},
                status_code=400,
            )
        # Older import scripts sent no inventory. An explicitly empty list
        # means there must be no staged hash directories either.
        raw_chunks = request.query_params.get("expected_chunks")
        expected_chunks = None
        if raw_chunks is not None:
            expected_chunks = set(raw_chunks.split(",")) if raw_chunks else set()
            if any(
                not re.fullmatch(r"[0-9a-f]{2}|checklist", c) for c in expected_chunks
            ):
                return JSONResponse(
                    {"ok": False, "error": "Invalid expected chunks."}, status_code=400
                )
        # Team lock: unlike the pull-based import, finalize can promote into an
        # existing template and so remounts live environments' overlays. The
        # uploads that precede it stay lock-free — only this swap is team-wide.
        try:
            with _template_locks(
                team,
                template_name,
                operation="finalize_imported_template",
                team_wide=True,
            ):
                result = system_ops.finalize_imported_template(
                    get_settings(),
                    team,
                    template_name,
                    staging_dir=team.get_import_staging_dir(template_name),
                    addon_error_policy=str(
                        record.get("addon_error_policy")
                        or import_tokens.ADDON_ERROR_POLICY_STRICT
                    ),
                    without_filestore=without_filestore,
                    expected_chunks=expected_chunks,
                    token=str(record["token"]),
                )
                import_tokens.invalidate(team, str(record["token"]))
                shutil.rmtree(
                    team.get_import_staging_dir(template_name), ignore_errors=True
                )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_import_finalize")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_service_databases(request: Request) -> JSONResponse:
        try:
            databases = service_database_ops.list_databases(
                get_settings(), _get_ui_team(request)
            )
            return JSONResponse({"ok": True, "databases": databases})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_databases")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_service_database_create(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        try:
            body = await request.json()
            name = (body.get("name") or "").strip()
            cluster = (body.get("cluster") or "dev").strip()
            if not name:
                return JSONResponse(
                    {"ok": False, "error": "name is required."}, status_code=400
                )
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "A JSON body is required."}, status_code=400
            )
        if cluster not in service_database_ops.CLUSTERS:
            return JSONResponse(
                {"ok": False, "error": "cluster must be 'dev' or 'prod'."},
                status_code=400,
            )
        key = service_database_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="create_service_database")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                service_database_ops.create_database,
                get_settings(),
                team,
                name,
                cluster=cluster,
            )
            return JSONResponse(
                {"ok": True, "result": result},
                headers={"Cache-Control": "no-store"},
            )
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_database_create")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_service_database_credentials(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_database_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="get_service_database")
        except BusyError as e:
            return _error_response(e)
        try:
            result = service_database_ops.get_database(
                get_settings(),
                team,
                name,
                reveal_password=True,
            )
            return JSONResponse(
                {"ok": True, "result": result},
                headers={"Cache-Control": "no-store"},
            )
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_database_credentials")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    async def api_service_database_rotate(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_database_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="rotate_service_database_password")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                service_database_ops.rotate_password, get_settings(), team, name
            )
            return JSONResponse(
                {"ok": True, "result": result},
                headers={"Cache-Control": "no-store"},
            )
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_database_rotate")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    async def api_service_database_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_database_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="delete_service_database")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                service_database_ops.delete_database, get_settings(), team, name
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_database_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def _set_service_database_protection(
        request: Request, protected: bool
    ) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_database_lock_key(team.team_id, name)
        try:
            locks.acquire_env(
                key,
                operation=(
                    "protect_service_database"
                    if protected
                    else "unprotect_service_database"
                ),
            )
        except BusyError as e:
            return _error_response(e)
        try:
            result = service_database_ops.set_protected(team, name, protected)
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error while setting database protection")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_service_database_protect(request: Request) -> JSONResponse:
        return _set_service_database_protection(request, True)

    def api_service_database_unprotect(request: Request) -> JSONResponse:
        return _set_service_database_protection(request, False)

    def api_services(request: Request) -> JSONResponse:
        try:
            services = service_ops.list_services(get_settings(), _get_ui_team(request))
            return JSONResponse({"ok": True, "services": services})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_services")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_service_create(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        # The body carries the service name, and the lock key is per service —
        # so it is read before the lock is taken (the MCP tool gets the name as
        # an argument and locks in its decorator).
        try:
            body = await request.json()
            name = (body.get("name") or "").strip()
            image = (body.get("image") or "").strip()
            port = body.get("port")
            routes = body.get("routes")
            hostname = (body.get("hostname") or "").strip() or None
            host_mode = bool(body.get("host_mode", False))
            if not name or not image or (not port and not routes):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "name, image and either port or routes are required.",
                    },
                    status_code=400,
                )
            env_vars = _env_vars_from_body(body.get("env_vars")) or None
            volumes_raw = (body.get("volumes") or "").strip()
            parsed_volumes = (
                volume_ops.parse_volume_mounts(volumes_raw) if volumes_raw else None
            )
            privileged = bool(body.get("privileged", False))
            net_admin = bool(body.get("net_admin", False))
            cap_add = ["NET_ADMIN"] if net_admin else None
            command = _command_from_body(body.get("command")) or None
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_create")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="create_service")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                service_ops.create_service,
                get_settings(),
                team,
                name,
                image,
                int(port) if port else None,
                hostname=hostname,
                env_vars=env_vars,
                host_mode=host_mode,
                volumes=parsed_volumes,
                cap_add=cap_add,
                privileged=privileged,
                routes=routes,
                command=command,
                runtime=body.get("runtime"),
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_create")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    async def api_service_update(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="update_service")
        except BusyError as e:
            return _error_response(e)
        try:
            # Body is optional; if missing or not JSON, treat as no overrides
            try:
                body = await request.json()
            except Exception:
                body = {}

            # "env_vars" present in the body is a full replacement (an empty
            # value clears every variable); an absent key keeps the current
            # ones — see api_update.
            env_override = (
                _env_vars_from_body(body.get("env_vars"))
                if body and "env_vars" in body
                else None
            )

            # "volumes" follows the same rule as "env_vars": present in the
            # body means a full replacement, and an empty value unmounts every
            # volume — that is the only way the edit form can remove one.
            volume_override = None
            if body and "volumes" in body:
                volume_override = volume_ops.parse_volume_mounts(
                    (body.get("volumes") or "").strip()
                )

            image_override = (body.get("image") or "").strip() or None if body else None
            hostname_override = (
                (body.get("hostname") or "").strip() or None if body else None
            )
            port_raw = body.get("port") if body else None
            port_override = int(port_raw) if port_raw else None
            routes_override = body.get("routes") if body and "routes" in body else None
            host_mode_override = (
                bool(body["host_mode"])
                if body and "host_mode" in body and body["host_mode"] is not None
                else None
            )
            privileged_override = (
                bool(body["privileged"])
                if body and "privileged" in body and body["privileged"] is not None
                else None
            )
            cap_add_override = None
            if body and "net_admin" in body and body["net_admin"] is not None:
                cap_add_override = ["NET_ADMIN"] if bool(body["net_admin"]) else []

            command_override = None
            if body and "command" in body and body["command"] is not None:
                command_override = _command_from_body(body["command"])

            result = await _offload(
                service_ops.update_service,
                get_settings(),
                team,
                name,
                env_override=env_override,
                image_override=image_override,
                port_override=port_override,
                hostname_override=hostname_override,
                host_mode_override=host_mode_override,
                volume_override=volume_override,
                cap_add_override=cap_add_override,
                privileged_override=privileged_override,
                routes_override=routes_override,
                command_override=command_override,
                runtime_override=body.get("runtime") if body else None,
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_update")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_service_config(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            config = service_ops.get_service_config(get_settings(), team, name)
            return JSONResponse({"ok": True, "config": config})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_config")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_service_restart(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="restart_service")
        except BusyError as e:
            return _error_response(e)
        try:
            result = service_ops.restart_service(get_settings(), team, name)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_restart")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    async def api_service_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        # The body is optional, and an absent "save_preset" keeps the preset —
        # what deleting a service has always done.
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        # An explicit null counts as absent: only a real false drops the preset.
        save_preset_raw = body.get("save_preset")
        save_preset = True if save_preset_raw is None else bool(save_preset_raw)
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="delete_service")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                service_ops.delete_service,
                get_settings(),
                team,
                name,
                save_preset=save_preset,
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def _set_service_protection(request: Request, protected: bool) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(
                key,
                operation="protect_service" if protected else "unprotect_service",
            )
        except BusyError as e:
            return _error_response(e)
        try:
            result = service_ops.set_service_protected(
                get_settings(), team, name, protected
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error while setting service protection")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_service_protect(request: Request) -> JSONResponse:
        return _set_service_protection(request, True)

    def api_service_unprotect(request: Request) -> JSONResponse:
        return _set_service_protection(request, False)

    def api_service_logs(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        n = _log_lines(request)
        try:
            logs = service_ops.get_service_logs(
                get_settings(), _get_ui_team(request), name, n
            )
            return JSONResponse({"ok": True, "logs": logs})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_logs")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_service_presets(request: Request) -> JSONResponse:
        try:
            presets = service_presets.list_presets(_get_ui_team(request))
            return JSONResponse({"ok": True, "presets": presets})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_presets")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_service_restore(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        # Body first, then the per-service lock — see api_service_create.
        try:
            body = await request.json()
            name = (body.get("name") or "").strip()
            image = (body.get("image") or "").strip()
            port = body.get("port")
            routes = body.get("routes")
            hostname = (body.get("hostname") or "").strip() or None
            host_mode = bool(body.get("host_mode", False))
            if not name or not image or (not port and not routes):
                return JSONResponse(
                    {
                        "ok": False,
                        "error": "name, image and either port or routes are required.",
                    },
                    status_code=400,
                )
            env_vars = _env_vars_from_body(body.get("env_vars")) or None
            volumes_raw = (body.get("volumes") or "").strip()
            parsed_volumes = (
                volume_ops.parse_volume_mounts(volumes_raw) if volumes_raw else None
            )
            privileged = bool(body.get("privileged", False))
            net_admin = bool(body.get("net_admin", False))
            cap_add = ["NET_ADMIN"] if net_admin else None
            command = _command_from_body(body.get("command")) or None
            runtime = body.get("runtime")
            if runtime is None:
                try:
                    runtime = service_presets.get_preset(team, name).get("runtime")
                except NotFoundError:
                    pass
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_restore")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        key = service_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="restore_service")
        except BusyError as e:
            return _error_response(e)
        try:
            service_ops.assert_service_not_protected(team, name, "restoring")
            result = await _offload(
                service_ops.create_service,
                get_settings(),
                team,
                name,
                image,
                int(port) if port else None,
                hostname=hostname,
                env_vars=env_vars,
                host_mode=host_mode,
                volumes=parsed_volumes,
                cap_add=cap_add,
                privileged=privileged,
                routes=routes,
                command=command,
                runtime=runtime,
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_restore")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_service_preset_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = service_preset_lock_key(team.team_id)
        try:
            locks.acquire_env(key, operation="delete_service_preset")
        except BusyError as e:
            return _error_response(e)
        try:
            service_presets.delete_preset(team, name)
            return JSONResponse({"ok": True, "result": {"deleted": name}})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_service_preset_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_volumes(request: Request) -> JSONResponse:
        try:
            vols = volume_ops.list_volumes(get_settings(), _get_ui_team(request))
            return JSONResponse({"ok": True, "volumes": vols})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_volumes")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_volume_create(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        # Body first, then the per-volume lock — see api_service_create.
        try:
            body = await request.json()
            name = (body.get("name") or "").strip()
            description = (body.get("description") or "").strip()
            if not name:
                return JSONResponse(
                    {"ok": False, "error": "Volume name is required."},
                    status_code=400,
                )
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )
        key = volume_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="create_volume")
        except BusyError as e:
            return _error_response(e)
        try:
            result = await _offload(
                volume_ops.create_volume,
                get_settings(),
                team,
                name,
                description=description,
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_volume_create")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_volume_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        key = volume_lock_key(team.team_id, name)
        try:
            locks.acquire_env(key, operation="delete_volume")
        except BusyError as e:
            return _error_response(e)
        try:
            result = volume_ops.delete_volume(get_settings(), team, name)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_volume_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_agent_guides_list(request: Request) -> JSONResponse:
        try:
            guides = []
            guides_dir = os.path.join(_get_ui_team(request).data_dir, "agent_guides")
            bundled_dir = _TEMPLATE_DIR / "agent_guides"
            seen = set()
            if os.path.isdir(guides_dir):
                for fname in sorted(os.listdir(guides_dir)):
                    if fname.endswith(".md"):
                        seen.add(fname)
                        guides.append(
                            {
                                "filename": fname,
                                "title": _guide_title(os.path.join(guides_dir, fname)),
                            }
                        )
            if bundled_dir.is_dir():
                for fpath in sorted(bundled_dir.iterdir()):
                    if fpath.suffix == ".md" and fpath.name not in seen:
                        guides.append(
                            {"filename": fpath.name, "title": _guide_title(str(fpath))}
                        )
            return JSONResponse({"ok": True, "guides": guides})
        except Exception:
            logger.exception("Unexpected error in api_agent_guides_list")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_agent_guide_get(request: Request) -> JSONResponse:
        try:
            filename = request.path_params["filename"]
            if not filename.endswith(".md") or "/" in filename or "\\" in filename:
                return JSONResponse(
                    {"ok": False, "error": "Invalid filename"}, status_code=400
                )
            guides_dir = os.path.join(_get_ui_team(request).data_dir, "agent_guides")
            guide_path = os.path.join(guides_dir, filename)
            content = ""
            if os.path.isfile(guide_path):
                with open(guide_path, "r", encoding="utf-8") as f:
                    content = f.read()
            elif (_TEMPLATE_DIR / "agent_guides" / filename).is_file():
                content = (_TEMPLATE_DIR / "agent_guides" / filename).read_text(
                    encoding="utf-8"
                )
            else:
                return JSONResponse(
                    {"ok": False, "error": "Guide not found"}, status_code=404
                )
            # Rebranded for display only, like the MCP tools serving the same
            # files; the copies on disk keep the product name.
            return JSONResponse(
                {
                    "ok": True,
                    "content": branding.rebrand(content),
                    "filename": filename,
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_agent_guide_get")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_agent_info(request: Request) -> JSONResponse:
        """Whether the coding agent is enabled for this team, and its default
        type. The dashboard fetches this at boot to decide if the Agent Chat /
        Agent CLI actions are shown at all. Configuration lives in oduflow.toml
        ([team.X] agent_* keys); there is no runtime editing."""
        try:
            team = _get_ui_team(request)
            return JSONResponse(
                {
                    "ok": True,
                    "enabled": team.agent_enabled,
                    "default": agent_config.effective_agent_default(team),
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_agent_info")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_agent_acp_info(request: Request) -> JSONResponse:
        """Info the browser chat needs before connecting: the in-container
        working dir (used as ACP ``cwd``) and the stored session id to resume
        (or null to start fresh). See specs/0029-agent-console-and-chat.md."""
        try:
            from oduflow import agent_sessions
            from oduflow.naming import get_agent_checkout_dir

            branch = request.path_params["branch"]
            team = _get_ui_team(request)
            agent_type = agent_config.resolve_agent_type(
                request.query_params.get("type"), team
            )
            return JSONResponse(
                {
                    "ok": True,
                    "cwd": get_agent_checkout_dir(branch),
                    "type": agent_type,
                    "session_id": agent_sessions.get_session(team, branch, agent_type),
                    "history": agent_sessions.get_history(team, branch, agent_type),
                    "attachment_limits": {
                        "max_file_bytes": agent_uploads.MAX_FILE_BYTES,
                        "max_files": agent_uploads.MAX_FILES_PER_PROMPT,
                    },
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_agent_acp_info")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_agent_acp_session(request: Request) -> JSONResponse:
        """Persist or select a chat session for this environment and agent.

        An empty session id clears only the current selection, preserving the
        recent history for later recovery (including degenerate Codex
        ``session/new`` responses).
        """
        try:
            from oduflow import agent_sessions

            branch = request.path_params["branch"]
            team = _get_ui_team(request)
            body = await request.json()
            agent_type = agent_config.resolve_agent_type(body.get("type"), team)
            session_id = body.get("session_id")
            if session_id:
                title = str(body.get("title") or "").strip() or None
                agent_sessions.set_session(
                    team, branch, agent_type, str(session_id), title=title
                )
            else:
                agent_sessions.clear_current(team, branch, agent_type)
            return JSONResponse(
                {
                    "ok": True,
                    "session_id": agent_sessions.get_session(team, branch, agent_type),
                    "history": agent_sessions.get_history(team, branch, agent_type),
                }
            )
        except Exception:
            logger.exception("Unexpected error in api_agent_acp_session")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_agent_acp_attachment_upload(request: Request) -> JSONResponse:
        """Stream one chat attachment, then copy it into the agent workspace."""
        branch = request.path_params["branch"]
        team = _get_ui_team(request)
        filename = request.query_params.get("name", "")
        try:
            agent_uploads.normalize_filename(filename)
        except agent_uploads.AttachmentError as e:
            return _error_text_response(e, e.status_code)

        content_length = request.headers.get("content-length")
        if content_length:
            try:
                if int(content_length) > agent_uploads.MAX_FILE_BYTES:
                    return JSONResponse(
                        {
                            "ok": False,
                            "error": (
                                "Files must be no larger than "
                                f"{agent_uploads.MAX_FILE_BYTES // (1024 * 1024)} MiB."
                            ),
                        },
                        status_code=413,
                    )
            except ValueError:
                return JSONResponse(
                    {"ok": False, "error": "Invalid Content-Length header."},
                    status_code=400,
                )

        size = 0
        too_large = False
        with tempfile.TemporaryFile() as source:
            try:
                async for chunk in request.stream():
                    size += len(chunk)
                    if size > agent_uploads.MAX_FILE_BYTES:
                        too_large = True
                        continue
                    source.write(chunk)
            except ClientDisconnect:
                # Normal outcome, not an error: the browser aborts the XHR when
                # the user removes an in-flight attachment or closes the tab.
                return JSONResponse(
                    {"ok": False, "error": "Upload cancelled."}, status_code=400
                )
            if too_large:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": (
                            "Files must be no larger than "
                            f"{agent_uploads.MAX_FILE_BYTES // (1024 * 1024)} MiB."
                        ),
                    },
                    status_code=413,
                )

            try:
                locks.acquire_env(branch, team.team_id)
            except BusyError as e:
                return _error_response(e)
            try:
                source.seek(0)
                attachment = await _offload(
                    lambda: agent_uploads.store_attachment(
                        get_settings(),
                        team,
                        branch,
                        filename,
                        request.headers.get("content-type"),
                        source,
                        size,
                    ),
                )
                return JSONResponse({"ok": True, "attachment": attachment})
            except agent_uploads.AttachmentError as e:
                return _error_text_response(
                    e,
                    e.status_code,
                )
            except FlowError as e:
                return _error_response(e)
            except Exception:
                logger.exception("Unexpected Agent Chat attachment upload error")
                return JSONResponse(
                    {"ok": False, "error": "Internal server error."},
                    status_code=500,
                )
            finally:
                locks.release_env(branch, team.team_id)

    async def api_agent_acp_attachment_delete(request: Request) -> JSONResponse:
        """Remove one attachment that has not been sent in a prompt."""
        branch = request.path_params["branch"]
        upload_id = request.path_params["upload_id"]
        team = _get_ui_team(request)
        try:
            locks.acquire_env(branch, team.team_id)
        except BusyError as e:
            return _error_response(e)
        try:
            await _offload(
                lambda: agent_uploads.delete_attachment(
                    get_settings(), team, branch, upload_id
                ),
            )
            return JSONResponse({"ok": True})
        except agent_uploads.AttachmentError as e:
            return _error_text_response(e, e.status_code)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected Agent Chat attachment delete error")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(branch, team.team_id)

    def _white_label_hidden() -> JSONResponse | None:
        # Under white label the operator's clients use this dashboard; the
        # operator manages the license with `oduflow license` on the server,
        # and the vendor's update check and issue tracker are not theirs.
        if branding.is_white_label():
            return JSONResponse({"ok": False, "error": "Not found"}, status_code=404)
        return None

    def api_license(request: Request) -> JSONResponse:
        if hidden := _white_label_hidden():
            return hidden
        settings = get_settings()
        info = get_license_info(settings.etc_dir)
        if getattr(request.state, "scoped_env", None):
            # A share-link visitor sees the banner, not the holder's email,
            # plan or dates: those are the operator's.
            return JSONResponse(
                {
                    "ok": True,
                    "license": {
                        "type": info.type,
                        "label": info.label,
                        "status": info.status,
                    },
                }
            )
        return JSONResponse({"ok": True, "license": info.to_dict()})

    async def api_license_refresh(request: Request) -> JSONResponse:
        if hidden := _white_label_hidden():
            return hidden
        try:
            result = await _offload(refresh_license, get_settings().etc_dir)
            return JSONResponse(
                {
                    "ok": True,
                    "license": result.info.to_dict(),
                    "renewed": result.renewed,
                    "subscription_required": result.subscription_required,
                }
            )
        except (ValueError, OSError):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Unable to update the license. Check your payment and retry, or contact support.",
                },
                status_code=400,
            )

    async def api_license_checkout(request: Request) -> JSONResponse:
        if hidden := _white_label_hidden():
            return hidden
        try:
            url = await _offload(get_license_checkout_url, get_settings().etc_dir)
            return JSONResponse({"ok": True, "checkout_url": url})
        except (ValueError, OSError):
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Unable to open checkout. Update license status or contact support.",
                },
                status_code=400,
            )

    async def api_version(request: Request) -> JSONResponse:
        """Compare the running version with the latest GitHub release.

        Called only when a user clicks the version in the header, so the
        outbound request to github.com is always something a person asked
        for. Failures are reported in the payload, never as a 5xx: "could
        not reach GitHub" is an answer the dialog shows, not a server error.
        """
        if hidden := _white_label_hidden():
            return hidden
        result = await _offload(updates.check_for_update)
        return JSONResponse({"ok": True, "version": result.to_dict()})

    async def api_license_activate(request: Request) -> JSONResponse:
        if hidden := _white_label_hidden():
            return hidden
        try:
            body = await request.json()
            key_text = (body.get("key") or "").strip()
            if not key_text:
                return JSONResponse(
                    {"ok": False, "error": "License key is required."}, status_code=400
                )
            settings = get_settings()
            info = install_license_from_text(key_text, settings.etc_dir)
            return JSONResponse({"ok": True, "license": info.to_dict()})
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_license_activate")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_feedback_link(request: Request) -> JSONResponse:
        """Build the prefilled GitHub issue URL the dashboard opens in a tab.

        Built server-side so the issue forms, the diagnostics block, and the URL
        length budget have one owner (oduflow.feedback) shared with the
        report_issue MCP tool.
        """
        if hidden := _white_label_hidden():
            return hidden
        try:
            try:
                body = await request.json()
            except (UnicodeDecodeError, ValueError):
                return JSONResponse(
                    {"ok": False, "error": "Request body must be valid JSON."},
                    status_code=400,
                )

            if not isinstance(body, dict):
                return JSONResponse(
                    {"ok": False, "error": "Request body must be a JSON object."},
                    status_code=400,
                )

            for field in ("details", "kind", "title"):
                if field in body and not isinstance(body[field], str):
                    return JSONResponse(
                        {"ok": False, "error": f"{field} must be a string."},
                        status_code=400,
                    )

            details = body.get("details", "").strip()
            if not details:
                return JSONResponse(
                    {"ok": False, "error": "Details are required."}, status_code=400
                )
            url = feedback.build_issue_url(
                kind=(body.get("kind") or feedback.DEFAULT_KIND).strip(),
                title=body.get("title", "").strip(),
                details=details,
                settings=get_settings(),
            )
            return JSONResponse({"ok": True, "url": url})
        except Exception:
            logger.exception("Unexpected error in api_feedback_link")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_extra_repos(request: Request) -> JSONResponse:
        from oduflow.extra_addons import list_extra_repos

        try:
            repos = list_extra_repos(_get_ui_team(request))
            return JSONResponse({"ok": True, "repos": repos})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repos")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_oca_catalog(request: Request) -> JSONResponse:
        from oduflow import oca_import
        from oduflow.extra_addons import list_extra_repos
        from oduflow.oca_catalog import annotate_existing, list_oca_repositories

        team = _get_ui_team(request)
        # Snapshot the job first: a clone finishing during this request then
        # either is still "running" here (the page keeps polling) or is already
        # visible in the repository list read below.
        job = oca_import.get_job(team)
        try:
            catalogue, existing = await asyncio.gather(
                _offload(list_oca_repositories), _offload(list_extra_repos, team)
            )
            return JSONResponse(
                {
                    "ok": True,
                    "repos": annotate_existing(catalogue["repos"], existing),
                    "stale": catalogue["stale"],
                    "job": job,
                }
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_oca_catalog")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_oca_import_status(request: Request) -> JSONResponse:
        from oduflow import oca_import

        return JSONResponse(
            {"ok": True, "job": oca_import.get_job(_get_ui_team(request))}
        )

    async def api_oca_import_start(request: Request) -> JSONResponse:
        """Start a server-side batch clone; the dashboard polls its status."""
        from oduflow import oca_import

        team = _get_ui_team(request)
        try:
            body = await request.json()
            job = await _offload(
                oca_import.start_import,
                team,
                body.get("repos") if isinstance(body, dict) else None,
                lambda e: (
                    _public_flow_error(e, context="OCA import")
                    if isinstance(e, FlowError)
                    else _public_error_text(e)
                ),
            )
            return JSONResponse({"ok": True, "job": job}, status_code=202)
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_oca_import_start")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_add(request: Request) -> JSONResponse:
        # No lock: extra_addons serialises every mutator per repo (see the MCP
        # extra-repo tools).
        team = _get_ui_team(request)
        try:
            body = await request.json()
            name = (body.get("name") or "").strip()
            repo_url = (body.get("repo_url") or "").strip()
            git_user = (body.get("git_user") or "").strip()
            branches = body.get("branches") or []
            if not name or not repo_url:
                return JSONResponse(
                    {"ok": False, "error": "name and repo_url are required."},
                    status_code=400,
                )
            if not isinstance(branches, list) or any(
                not isinstance(b, str) for b in branches
            ):
                return JSONResponse(
                    {"ok": False, "error": "branches must be a list of names."},
                    status_code=400,
                )
            # Same URL validation + SSRF guard as the MCP add_extra_repo path.
            from oduflow.git_ops import validate_repo_url

            validate_repo_url(repo_url)

            from oduflow.extra_addons import register_extra_repo

            result = await _offload(
                register_extra_repo,
                team,
                name,
                repo_url,
                git_user=git_user,
                branches=branches,
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_add")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_ls_remote(request: Request) -> JSONResponse:
        """List remote branches before adding (add-repo wizard branch picker)."""
        team = _get_ui_team(request)
        try:
            body = await request.json()
            repo_url = (body.get("repo_url") or "").strip()
            git_user = (body.get("git_user") or "").strip()
            if not repo_url:
                return JSONResponse(
                    {"ok": False, "error": "repo_url is required."}, status_code=400
                )
            # SSRF guard: ls-remote runs server-side with team credentials, so
            # apply the same URL validation as the MCP add_extra_repo path.
            from oduflow.git_ops import validate_repo_url

            validate_repo_url(repo_url)

            from oduflow.extra_addons import list_remote_branches

            branches = await _offload(
                list_remote_branches, team, repo_url, git_user=git_user
            )
            return JSONResponse({"ok": True, "branches": branches})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_ls_remote")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_pull(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            from oduflow.extra_addons import fetch_extra_repo

            summary = await _offload(fetch_extra_repo, team, name)
            return JSONResponse({"ok": True, "result": summary})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            # An unusable repo name (not a path component) is refused by
            # extra_addons itself: deliberate input validation, so answer 400
            # like the sibling repo routes instead of masking it as a 500.
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_pull")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_branches(request: Request) -> JSONResponse:
        """Downloaded and remote branches plus who uses each (Branches dialog)."""
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            from oduflow.extra_addons import branch_usage, get_extra_repo

            repo = await _offload(get_extra_repo, team, name)
            usage = await _offload(branch_usage, get_settings(), team, name)
            return JSONResponse(
                {
                    "ok": True,
                    "name": repo["name"],
                    "local": repo["local"],
                    "downloaded": repo["branches"],
                    "available": repo["available_branches"],
                    "available_known": repo["available_known"],
                    "protected": repo["protected"],
                    "usage": usage,
                }
            )
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_branches")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_remote_branches(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            from oduflow.extra_addons import refresh_remote_branches

            branches = await _offload(refresh_remote_branches, team, name)
            return JSONResponse({"ok": True, "available": branches})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_remote_branches")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_add_branches(request: Request) -> JSONResponse:
        # No lock: extra_addons serialises every mutator per repo.
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
            branches = body.get("branches") if isinstance(body, dict) else None
            if (
                not isinstance(branches, list)
                or not branches
                or any(not isinstance(b, str) for b in branches)
            ):
                return JSONResponse(
                    {"ok": False, "error": "branches must be a non-empty list."},
                    status_code=400,
                )
            from oduflow.extra_addons import track_branches

            result = await _offload(track_branches, team, name, branches)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_add_branches")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_extra_repo_remove_branch(request: Request) -> JSONResponse:
        # Branch names may contain "/", so the branch travels in the body.
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
            branch = body.get("branch") if isinstance(body, dict) else None
            if not isinstance(branch, str) or not branch.strip():
                return JSONResponse(
                    {"ok": False, "error": "branch is required."}, status_code=400
                )
            from oduflow.extra_addons import untrack_branch

            result = await _offload(
                untrack_branch, get_settings(), team, name, branch.strip()
            )
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_remove_branch")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_extra_repo_protect(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            from oduflow.extra_addons import protect_extra_repo

            team = _get_ui_team(request)
            result = protect_extra_repo(team, name)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_protect")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_extra_repo_unprotect(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            from oduflow.extra_addons import unprotect_extra_repo

            team = _get_ui_team(request)
            result = unprotect_extra_repo(team, name)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_unprotect")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_extra_repo_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            from oduflow.extra_addons import delete_extra_repo

            delete_extra_repo(get_settings(), team, name)
            return JSONResponse({"ok": True, "result": {"deleted": name}})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("Unexpected error in api_extra_repo_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_credentials(request: Request) -> JSONResponse:
        from oduflow.git_ops import list_credentials

        try:
            team = _get_ui_team(request)
            creds = list_credentials(cred_file=team.git_credentials_file())
            return JSONResponse({"ok": True, "credentials": creds})
        except Exception:
            logger.exception("Unexpected error in api_credentials")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_credential_add(request: Request) -> JSONResponse:
        """Store a git credential.

        Two body shapes are accepted:

        * token-first (dashboard form): ``token`` plus ``host`` (default
          ``github.com``), optional ``username`` and optional ``repo_url`` to
          verify against with ``git ls-remote``;
        * legacy: ``repo_url`` carrying ``user:PAT@`` inline credentials.
        """
        team = _get_ui_team(request)
        try:
            body = await request.json()
            repo_url = (body.get("repo_url") or "").strip()
            token = (body.get("token") or "").strip()
            if not repo_url and not token:
                return JSONResponse(
                    {"ok": False, "error": "token (or repo_url) is required."},
                    status_code=400,
                )
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )
        from oduflow import git_ops

        # Same key as the setup_repo_auth MCP tool: one writer at a time on the
        # team's credential store.
        key = credentials_lock_key(team.team_id)
        try:
            locks.acquire_env(key, operation="setup_repo_auth")
        except BusyError as e:
            return _error_response(e)
        try:
            if token:
                result = await _offload(
                    git_ops.store_credential,
                    host=(body.get("host") or "").strip() or "github.com",
                    token=token,
                    username=(body.get("username") or "").strip(),
                    verify_repo_url=repo_url,
                    cred_file=team.git_credentials_file(),
                )
            else:
                result = await _offload(
                    git_ops.setup_repo_auth,
                    repo_url,
                    cred_file=team.git_credentials_file(),
                )
            await _offload(env_ops.refresh_agent_credentials, get_settings(), team)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_credential_add")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    async def api_credential_delete(request: Request) -> JSONResponse:
        team = _get_ui_team(request)
        key = credentials_lock_key(team.team_id)
        try:
            body = await request.json()
            host = (body.get("host") or "").strip()
            username = (body.get("username") or "").strip()
            if not host or not username:
                return JSONResponse(
                    {"ok": False, "error": "host and username are required."},
                    status_code=400,
                )
            from oduflow.git_ops import delete_credential

            # Rewrites the same store setup_repo_auth appends to.
            try:
                locks.acquire_env(key, operation="delete_credential")
            except BusyError as e:
                return _error_response(e)
            try:
                removed = delete_credential(
                    host, username, cred_file=team.git_credentials_file()
                )
                if removed:
                    await _offload(
                        env_ops.refresh_agent_credentials, get_settings(), team
                    )
            finally:
                locks.release_env(key)
            if not removed:
                return JSONResponse(
                    {
                        "ok": False,
                        "error": f"Credential not found for {host}/{username}.",
                    },
                    status_code=404,
                )
            return JSONResponse(
                {"ok": True, "result": {"host": host, "username": username}}
            )
        except Exception:
            logger.exception("Unexpected error in api_credential_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_credential_validate(request: Request) -> JSONResponse:
        try:
            body = await request.json()
            host = (body.get("host") or "").strip()
            username = (body.get("username") or "").strip()
            if not host or not username:
                return JSONResponse(
                    {"ok": False, "error": "host and username are required."},
                    status_code=400,
                )
            from oduflow.git_ops import validate_credential

            team = _get_ui_team(request)
            status = await _offload(
                validate_credential,
                host,
                username,
                cred_file=team.git_credentials_file(),
            )
            return JSONResponse({"ok": True, "status": status})
        except Exception:
            logger.exception("Unexpected error in api_credential_validate")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_ssh_key(request: Request) -> JSONResponse:
        """The team's SSH public key (the response carries no private material)."""
        from oduflow import git_ops

        try:
            team = _get_ui_team(request)
            public_key, fingerprint = git_ops.ssh_key_info(team.ssh_dir())
            return JSONResponse(
                {"ok": True, "public_key": public_key, "fingerprint": fingerprint}
            )
        except Exception:
            logger.exception("Unexpected error in api_ssh_key")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_ssh_key_generate(request: Request) -> JSONResponse:
        """Create the team SSH key if absent; ``{"force": true}`` regenerates.

        Regeneration invalidates the old key on every host where it was
        registered — the dashboard confirms before sending force.
        """
        from oduflow import git_ops

        team = _get_ui_team(request)
        try:
            body = await request.json()
        except Exception:
            body = {}
        force = bool(body.get("force"))
        key = credentials_lock_key(team.team_id)
        try:
            locks.acquire_env(key, operation="generate_ssh_key")
        except BusyError as e:
            return _error_response(e)
        try:
            # One offloaded unit: keygen is a blocking subprocess, and reading
            # the result inside it keeps the ASGI event loop untouched.
            def _generate() -> tuple[str, str]:
                comment = git_ops.ssh_key_comment(team.team_id)
                git_ops.ensure_ssh_key(team.ssh_dir(), comment=comment, force=force)
                return git_ops.ssh_key_info(team.ssh_dir())

            public_key, fingerprint = await _offload(_generate)
            return JSONResponse(
                {"ok": True, "public_key": public_key, "fingerprint": fingerprint}
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_ssh_key_generate")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(key)

    def api_secrets(request: Request) -> JSONResponse:
        """Names, types and timestamps only — never secret values."""
        try:
            team = _get_ui_team(request)
            return JSONResponse(
                {"ok": True, "secrets": secret_store.list_secrets(team)}
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_secrets")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_secret_set(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            body = await request.json()
            value = body.get("value")
            if not isinstance(value, str) or not value:
                return JSONResponse(
                    {"ok": False, "error": "A non-empty value is required."},
                    status_code=400,
                )
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )
        try:
            result = await _offload(
                secret_store.set_secret, team, name, value, body.get("value_type")
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_secret_set")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_secret_update_json(request: Request) -> JSONResponse:
        try:
            body = await request.json()
        except Exception:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body."}, status_code=400
            )
        if not isinstance(body, dict) or "path" not in body or "value" not in body:
            return JSONResponse(
                {"ok": False, "error": "An object with path and value is required."},
                status_code=400,
            )
        try:
            team = _get_ui_team(request)
            result = await _offload(
                secret_store.update_secret_json,
                team,
                request.path_params["name"],
                body["path"],
                body["value"],
            )
            return JSONResponse({"ok": True, "result": result})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_secret_update_json")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_secret_delete(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            secret_store.delete_secret(team, name)
            return JSONResponse({"ok": True, "result": {"deleted": name}})
        except ValueError as e:
            return _error_text_response(e)
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_secret_delete")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_protect(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            team = _get_ui_team(request)
            result = env_ops.protect_environment(get_settings(), team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_protect")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_unprotect(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            team = _get_ui_team(request)
            result = env_ops.unprotect_environment(get_settings(), team, branch)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_unprotect")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_set_note(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            team = _get_ui_team(request)
            body = await request.json()
            note = body.get("note", "")
            result = env_ops.set_note(get_settings(), team, branch, note)
            return JSONResponse({"ok": True, "result": result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_set_note")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_mcp_access(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            token = env_ops.get_env_token(settings, team, branch)
            # The MCP endpoint is advertised on the same public origin as share
            # links: the team's own hostname in traefik mode, and the actual
            # request origin (including an upstream tunnel) in port mode.
            base = env_share.dashboard_base_url(settings, team, request)
            url = f"{base}/mcp/{quote(branch, safe='/')}"
            return JSONResponse(
                {"ok": True, "result": {"url": url, "token": token}},
                headers={"Cache-Control": "no-store"},
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_mcp_access")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def _share_payload(
        request: Request,
        settings: Settings,
        team: TeamSettings,
        branch: str,
        record: dict[str, Any] | None,
    ) -> dict[str, Any]:
        if not record:
            return {"shared": False, "url": None, "created_at": None}
        base = env_share.dashboard_base_url(settings, team, request)
        return {
            "shared": True,
            "url": env_share.share_url(base, branch, str(record["secret"])),
            "created_at": record.get("created_at"),
        }

    def _share_endpoint(
        request: Request, action: Callable[[TeamSettings, str], dict[str, Any] | None]
    ) -> JSONResponse:
        """Shared plumbing for the four share routes. Sharing is an operator
        action: a scoped session must not be able to read, mint or revoke the
        link it came in on (the ui_scope allowlist denies these paths too)."""
        branch = request.path_params["branch"]
        try:
            if getattr(request.state, "scoped_env", None):
                return JSONResponse(
                    {"ok": False, "error": "Not available for a shared link."},
                    status_code=403,
                )
            settings = get_settings()
            team = _get_ui_team(request)
            record = action(team, branch)
            return JSONResponse(
                {
                    "ok": True,
                    "result": _share_payload(request, settings, team, branch, record),
                },
                headers={"Cache-Control": "no-store"},
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in share endpoint")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_public_odoo(request: Request) -> JSONResponse:
        """Operator-only publication of the Odoo HTTP service."""
        if getattr(request.state, "scoped_env", None):
            return JSONResponse(
                {"ok": False, "error": "Not available for a shared link."},
                status_code=403,
            )
        branch = request.path_params["branch"]
        acquired = False
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            if request.method in ("GET", "HEAD"):
                result = await _offload(tunnel_manager.status, settings, team, branch)
            else:
                hostname = ""
                if request.method == "POST":
                    body = await request.json()
                    if (
                        not isinstance(body, dict)
                        or set(body) - {"hostname"}
                        or not isinstance(body.get("hostname", ""), str)
                    ):
                        return JSONResponse(
                            {
                                "ok": False,
                                "error": "Expected an optional hostname string.",
                            },
                            status_code=400,
                        )
                    hostname = body.get("hostname", "")
                locks.acquire_env(branch, team.team_id, operation="public_odoo")
                acquired = True
                if request.method == "POST":
                    await _offload(activity.touch, team, branch)
                    result = await _offload(
                        tunnel_manager.publish, settings, team, branch, hostname
                    )
                else:
                    result = await _offload(
                        tunnel_manager.unpublish, settings, team, branch
                    )
            return JSONResponse(
                {"ok": True, "result": result}, headers={"Cache-Control": "no-store"}
            )
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON request."}, status_code=400
            )
        except FlowError as exc:
            return _error_response(exc)
        except Exception:
            logger.warning("Public Odoo link request failed")
            return JSONResponse(
                {"ok": False, "error": "Cannot manage the public Odoo link."},
                status_code=500,
            )
        finally:
            if acquired:
                locks.release_env(branch, team.team_id)

    def api_share_get(request: Request) -> JSONResponse:
        return _share_endpoint(
            request, lambda team, branch: env_share.get(team, branch)
        )

    def api_share_create(request: Request) -> JSONResponse:
        def action(team: TeamSettings, branch: str) -> dict[str, Any] | None:
            with locks.env_lock(branch, team.team_id, operation="share_environment"):
                env_ops.require_environment(get_settings(), team, branch)
                env_share.create_or_get(team, branch)
                return env_share.get(team, branch)

        return _share_endpoint(request, action)

    def api_share_rotate(request: Request) -> JSONResponse:
        def action(team: TeamSettings, branch: str) -> dict[str, Any] | None:
            with locks.env_lock(branch, team.team_id, operation="share_environment"):
                env_ops.require_environment(get_settings(), team, branch)
                env_share.rotate(team, branch)
                return env_share.get(team, branch)

        return _share_endpoint(request, action)

    def api_share_revoke(request: Request) -> JSONResponse:
        def action(team: TeamSettings, branch: str) -> dict[str, Any] | None:
            env_share.revoke(team, branch)
            return None

        return _share_endpoint(request, action)

    def api_env_users(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            users = odoo_ops.list_env_users(settings, team, branch)
            return JSONResponse({"ok": True, "result": {"users": users}})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_env_users")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_connect_as(request: Request) -> JSONResponse:
        branch = request.path_params["branch"]
        lock_acquired = False
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            # Read the body before taking the env lock (same order as
            # api_update): a client that stalls mid-body would otherwise hold
            # the branch lock for as long as it likes, 409-ing every other
            # operation on the branch and blocking team-level ones.
            body = await request.json()
            user = (body.get("user") or "admin").strip() or "admin"
            locks.acquire_env(branch, team.team_id, operation="connect_as_user")
            lock_acquired = True
            activity.touch(team, branch)
            result = await _offload(
                odoo_ops.connect_as_user, settings, team, branch, user
            )
            return JSONResponse(
                {
                    "ok": True,
                    "result": {
                        "url": result["url"],
                        "login": result["login"],
                        "uid": result["uid"],
                        "expires_at": result["expires_at"],
                        "cookie": {
                            "name": "session_id",
                            "value": result["sid"],
                            "domain": result["cookie_domain"],
                            "path": "/",
                        },
                    },
                }
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_connect_as")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            if lock_acquired:
                locks.release_env(branch, team.team_id)

    async def api_connect_open(request: Request) -> Response:
        """ "Open": mint a session and land the browser in the env already
        logged in.

        The dashboard's Open button can't set the session_id cookie from
        JavaScript: Odoo issues session_id as HttpOnly and cookies are shared
        across localhost ports, so a ``document.cookie`` write is silently
        dropped and the env keeps the browser's stale session.

        Port / same-host mode: the dashboard and env share a host, so an HTTP
        Set-Cookie here (which overrides the HttpOnly cookie) reaches the env and
        the redirect lands authenticated.

        Traefik mode: the env lives on its own host, so a cookie set here would
        not reach it (and a parent-domain cookie would not override a stale
        host-only session_id on the env host). Instead mint the session, stash it
        behind a one-time token, and 303 the browser to the env's own
        ``/oduflow-connect`` (routed to Oduflow by Traefik), which sets the cookie
        host-only there.
        """
        branch = request.path_params["branch"]
        lock_acquired = False
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            locks.acquire_env(branch, team.team_id, operation="connect_as_user")
            lock_acquired = True
            user = (request.query_params.get("user") or "admin").strip() or "admin"
            activity.touch(team, branch)
            result = await _offload(
                odoo_ops.connect_as_user, settings, team, branch, user
            )
            if settings.routing_mode == "traefik":
                env_host = result["cookie_domain"]
                token = connect_tokens.issue(env_host, result["sid"])
                landing = (
                    f"{settings.public_scheme_for(team)}://{env_host}"
                    f"/oduflow-connect?token={token}"
                )
                return RedirectResponse(landing, status_code=303)
            response: Response
            if request.headers.get("x-oduflow-session"):
                response = JSONResponse({"ok": True, "url": result["url"]})
            else:
                response = RedirectResponse(result["url"], status_code=303)
            # Host-only cookie (no domain): scoped to the dashboard's host and,
            # since cookies ignore ports, sent to the env on the same host.
            # HttpOnly mirrors Odoo's own session_id so it overrides it cleanly.
            response.set_cookie(
                "session_id",
                result["sid"],
                path="/",
                httponly=True,
                samesite="lax",
            )
            return response
        except FlowError as e:
            return Response(
                f"Connect failed: {_public_flow_error(e, context='Connect As')}",
                status_code=_flow_error_status(e),
                media_type="text/plain",
            )
        except Exception:
            logger.exception("Unexpected error in api_connect_open")
            return Response(
                "Connect failed: Internal server error.",
                status_code=500,
                media_type="text/plain",
            )
        finally:
            if lock_acquired:
                locks.release_env(branch, team.team_id)

    def _connect_page(
        status_code: int, heading: str, paragraphs: list[str], **form: Any
    ) -> Response:
        return HTMLResponse(
            _render_connect_page(heading, paragraphs, **form),
            status_code=status_code,
            # The URL (and, on a retry page, the body) holds a bearer token.
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    def _connect_invalid() -> Response:
        # Read by people who were handed the link by another application, not
        # only by dashboard users: say what happened and what to do without
        # assuming they know where the link came from.
        return _connect_page(
            400,
            "This sign-in link is no longer valid",
            [
                "This link may have already been used the allowed number of times, "
                "expired, or been invalidated by a server restart. Check that "
                "you opened it on the original environment address.",
                "To sign in, go back to where you got the link and ask for a new one.",
            ],
        )

    def _connect_signed_in(request: Request, sid: str) -> Response:
        # Same-host redirect: a relative Location keeps whatever scheme and
        # host the browser really reached us on, with no header interpretation
        # — the token may already be spent, so a wrong absolute scheme
        # (e.g. a terminator that doesn't send X-Forwarded-Proto) would leave
        # the user with a dead link.
        response: Response = RedirectResponse("/web", status_code=303)
        # HOST-ONLY (no Domain → scoped to this env host), so it overrides any
        # stale host-only cookie Odoo left here.
        response.set_cookie(
            "session_id",
            sid,
            path="/",
            httponly=True,
            samesite="lax",
            secure=is_secure_request(request),
        )
        return response

    def _mint_for_link(
        settings: Settings,
        team: TeamSettings,
        grant: connect_tokens.LinkGrant,
        token: str,
        env_host: str,
    ) -> str:
        """Blocking half of a link redemption: wake, mint, wait. Returns the sid."""
        env_name = grant.env_name
        if not grant.env_token or env_tokens.get(team, env_name) != grant.env_token:
            # Deleted or renamed by another process (`oduflow call`), which
            # cannot reach this process's token store.
            raise NotFoundError("The original environment no longer exists")
        with contextlib.suppress(Exception):  # activity tracking is best-effort
            activity.touch(team, env_name)
        # Stopped is a routine state under auto-stop, and the link may be opened
        # minutes after it was issued: start the environment instead of failing.
        woke = env_ops.ensure_running(settings, env_name, team)
        if woke:
            activity.mark_started(team, env_name)
        result = odoo_ops.connect_as_user(
            settings, team, env_name, grant.user, expected_uid=grant.uid
        )
        if str(result["uid"]) != str(grant.uid):
            raise NotFoundError("The original user no longer matches this link")
        if result["cookie_domain"].lower() != env_host.lower():
            # The environment moved to another hostname. Its session must not
            # reach whatever answers on the old one now.
            raise NotFoundError("The environment no longer answers on this host")
        connect_tokens.record_link_use(token)
        if woke:
            # The container is up but Odoo's HTTP server is still booting;
            # redirecting now would land the person on a gateway error. Past the
            # bound, send them anyway — a reload fixes it and they are signed in.
            # A wait that fails outright is no different: the use is spent, so an
            # error page promising a retry would be wrong.
            with contextlib.suppress(Exception):
                env_ops.wait_for_odoo_ready(
                    settings, team, env_name, timeout=_CONNECT_READY_WAIT_SECONDS
                )
        return str(result["sid"])

    async def _connect_redeem(request: Request, env_host: str) -> Response:
        """POST: turn a ``connect_link`` token into a signed-in browser.

        The token is spent only when the sign-in succeeds. A busy environment or
        a failed start leaves it valid and offers a retry, so a transient
        condition does not cost the person their link.
        """
        token = await _read_form_field(request, "token")
        settings = get_settings()
        grant = connect_tokens.peek_link(token, env_host)
        team = settings.teams.get(grant.team_id) if grant else None
        if grant is None or team is None:
            return _connect_invalid()

        def redeem() -> str | None:
            # Keep the lock in the minting thread even if the request is cancelled.
            locks.acquire_env(grant.env_name, team.team_id, operation="connect_link")
            try:
                if connect_tokens.peek_link(token, env_host) is None:
                    return None
                return _mint_for_link(settings, team, grant, token, env_host)
            except NotFoundError:
                connect_tokens.discard(token)
                raise
            finally:
                locks.release_env(grant.env_name, team.team_id)

        try:
            sid = await _offload(redeem)
            if sid is None:
                return _connect_invalid()
            return _connect_signed_in(request, sid)
        except BusyError:
            return _connect_page(
                409,
                "The environment is busy",
                [
                    "Another operation is running on this environment right "
                    "now, so you cannot be signed in yet.",
                    "Your link has not been used up. This page tries again "
                    "every few seconds while the link is valid; you can also try "
                    "now.",
                ],
                token=token,
                button="Try again",
                auto_ms=_CONNECT_RETRY_MS,
            )
        except NotFoundError:
            return _connect_page(
                404,
                "This sign-in link can no longer be used",
                [
                    "The environment or the user this link was created for no "
                    "longer exists.",
                    "Go back to where you got the link and ask for a new one.",
                ],
            )
        except FlowError as e:
            # Whoever holds the link reads this page, with no dashboard login
            # behind them. A failed start or mint explains itself in operator
            # terms — host paths, container names, the text of the underlying
            # exception — so the message goes to the log and the page says only
            # what its reader can act on.
            logger.error("Connect link for '%s' failed: %s", grant.env_name, e)
            return _connect_page(
                _flow_error_status(e),
                "You could not be signed in",
                [
                    "The environment could not sign you in right now.",
                    "Your link has not been used up — you can try again. If it "
                    "keeps failing, tell whoever gave you the link.",
                ],
                token=token,
                button="Try again",
            )
        except Exception:
            logger.exception("Unexpected error redeeming a connect link")
            return _connect_page(
                500,
                "You could not be signed in",
                [
                    "The server ran into an unexpected problem.",
                    "Your link has not been used up — you can try again.",
                ],
                token=token,
                button="Try again",
            )

    async def api_connect_land(request: Request) -> Response:
        """Connect As landing, served ON the env host (Traefik routes it here).

        No dashboard session is required or present on this host; the host-bound
        token is the sole credential. It is one of two kinds (see
        :mod:`oduflow.connect_tokens`):

        - A **session token** from :func:`api_connect_open` (the dashboard's
          Open button). The session is already minted; this GET consumes the
          token, sets the cookie and 303-redirects to ``/web``.
        - A **link token** from the ``connect_link`` MCP tool. A GET only shows
          a page — it changes nothing, so a link preview or scanner that fetches
          the URL does not spend the link and no session exists yet. The page
          POSTs the token back, and :func:`_connect_redeem` mints the session
          then.
        """
        env_host = request.url.hostname or ""
        if request.method == "POST":
            return await _connect_redeem(request, env_host)
        token = request.query_params.get("token") or ""
        grant = connect_tokens.peek_link(token, env_host)
        if grant is not None:
            return _connect_page(
                200,
                "Signing you in",
                [
                    f"You are being signed in to <code>{html.escape(env_host)}</code> "
                    f"as <code>{html.escape(grant.login)}</code>.",
                ],
                fine_print="If nothing happens, press Continue.",
                token=token,
                button="Continue",
                auto_ms=_CONNECT_AUTO_MS,
            )
        sid = connect_tokens.consume(token, env_host)
        if not sid:
            return _connect_invalid()
        return _connect_signed_in(request, sid)

    async def api_artifact_download(request: Request) -> Response:
        """Serve a file an MCP tool generated inside an environment, once.

        This is the way an artifact reaches an agent without passing through its
        context window: the tool stashes the bytes and hands back a URL, the
        agent pipes it straight to disk. There is no dashboard session on the
        agent side, so the one-time token in the query string is the credential.
        """
        artifact = artifact_tokens.consume(request.query_params.get("token") or "")
        if artifact is None:
            return Response(
                "Download link is invalid, expired, or already used.",
                status_code=404,
                media_type="text/plain",
            )
        filename, content = artifact
        return Response(
            content,
            media_type="application/octet-stream",
            headers={"Content-Disposition": f'attachment; filename="{filename}"'},
        )

    async def ws_terminal(websocket: WebSocket) -> None:
        branch = websocket.path_params["branch"]
        await websocket.accept()
        try:
            import docker as _docker
            from oduflow.docker_ops.client import get_client as _get_client
            from oduflow.naming import get_db_name, get_resource_name, validate_env_name

            try:
                validate_env_name(branch)
            except ValueError as e:
                await websocket.send_text(_term_error(e))
                await websocket.close(code=1008)
                return

            settings = get_settings()
            team = _get_ui_team(websocket)
            client = await _offload(_get_client)
            container_name = get_resource_name(
                branch, "odoo", settings.prefix, team.team_id
            )
            db_name = get_db_name(branch, team.team_id)

            try:
                container = await run_in_threadpool(
                    client.containers.get, container_name
                )
            except _docker.errors.NotFound:
                await websocket.send_text(
                    "\x1b[31mError: environment not found\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            if container.status != "running":
                await websocket.send_text(
                    "\x1b[31mError: container is not running\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            await _run_exec_pty(
                websocket,
                client,
                container,
                [
                    "/entrypoint.sh",
                    "odoo",
                    "shell",
                    "-d",
                    db_name,
                    "--no-http",
                    "-c",
                    "/etc/odoo/odoo.conf",
                ],
            )

        except Exception:
            logger.exception("WebSocket terminal error for branch %s", branch)
            try:
                await websocket.send_text("Internal error. Check server logs.\r\n")
                await websocket.close(code=1011)
            except Exception:
                pass

    async def ws_sql_terminal(websocket: WebSocket) -> None:
        """Interactive ``psql`` on the environment's database.

        ``psql`` runs in the environment's own Odoo container, never in the
        shared PostgreSQL one: there its ``\\!`` would be a root shell beside
        every team's data and its ``\\c`` a trust-authenticated way into the
        cluster superuser (see ``odoo_ops.ScopedPsql``).
        """
        branch = websocket.path_params["branch"]
        await websocket.accept()
        try:
            from oduflow.docker_ops.client import get_client as _get_client

            settings = get_settings()
            team = _get_ui_team(websocket)
            client = await _offload(_get_client)

            def resolve() -> odoo_ops.ScopedPsql:
                target = odoo_ops.scoped_psql(client, settings, team, branch)
                odoo_ops.require_psql_client(target, branch)
                return target

            try:
                target = await run_in_threadpool(resolve)
            except ValueError as e:
                # An invalid name (it would otherwise reach the credential
                # path lookup) or a production: rejected before any lookup.
                await websocket.send_text(_term_error(e))
                await websocket.close(code=1008)
                return
            except FlowError as e:
                # No such environment, not running, no scoped role (the
                # cluster superuser is never used here) or no psql client.
                await websocket.send_text(_term_error(e))
                await websocket.close(code=1011)
                return

            await _run_exec_pty(
                websocket,
                client,
                target.container,
                list(target.argv),
                user=target.user,
                environment=target.environment,
            )

        except Exception:
            logger.exception("WebSocket SQL terminal error for branch %s", branch)
            try:
                await websocket.send_text("Internal error. Check server logs.\r\n")
                await websocket.close(code=1011)
            except Exception:
                pass

    async def ws_service_shell(websocket: WebSocket) -> None:
        """Interactive ``sh`` inside a service container.

        The dashboard counterpart of ``docker exec -it <container> sh``: the
        shell runs as the image's default user, exactly like a bare
        ``docker exec``.
        """
        name = websocket.path_params["name"]
        await websocket.accept()
        try:
            from oduflow.docker_ops.client import get_client as _get_client

            settings = get_settings()
            team = _get_ui_team(websocket)
            client = await _offload(_get_client)
            try:
                container = await run_in_threadpool(
                    service_ops.find_service_container, client, settings, team, name
                )
            except ValueError as e:  # an invalid name
                await websocket.send_text(_term_error(e))
                await websocket.close(code=1008)
                return
            except NotFoundError:
                # Covers another team's service and a container that is not a
                # service at all; see find_service_container.
                await websocket.send_text("\x1b[31mError: service not found\x1b[0m\r\n")
                await websocket.close(code=1011)
                return

            if container.status != "running":
                await websocket.send_text(
                    "\x1b[31mError: service is not running\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            await _run_exec_pty(websocket, client, container, ["sh"])

        except Exception as exc:
            logger.exception("WebSocket shell error for service %s", name)
            # A distroless image has no shell. Report this actionable case
            # without forwarding Docker's diagnostics or host paths.
            message = (
                "Cannot open sh: executable file not found in the service image."
                if "executable file not found" in str(exc)
                else "Internal error. Check server logs."
            )
            try:
                await websocket.send_text(message + "\r\n")
                await websocket.close(code=1011)
            except Exception:
                pass

    async def ws_agent_console(websocket: WebSocket) -> None:
        branch = websocket.path_params["branch"]
        await websocket.accept()
        try:
            import docker as _docker
            from oduflow.docker_ops.client import get_client as _get_client
            from oduflow.naming import (
                get_agent_checkout_dir,
                get_agent_container_name,
                validate_env_name,
            )

            try:
                validate_env_name(branch)
            except ValueError as e:
                await websocket.send_text(_term_error(e))
                await websocket.close(code=1008)
                return

            settings = get_settings()
            team = _get_ui_team(websocket)
            client = await _offload(_get_client)

            if not team.agent_enabled:
                await websocket.send_text(
                    "\x1b[31mError: the coding agent is disabled for this team. "
                    "Set agent_enabled = true in the [team."
                    + team.team_id
                    + "] section of oduflow.toml and restart the server.\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            # Which agent to run (claude | codex | opencode); default from config.
            agent_type = agent_config.resolve_agent_type(
                websocket.query_params.get("type"), team
            )

            container_name = get_agent_container_name(team.team_id, settings.prefix)
            try:
                container = await run_in_threadpool(
                    client.containers.get, container_name
                )
            except _docker.errors.NotFound:
                await websocket.send_text(
                    "\x1b[31mError: agent container not found "
                    "(it is created on server start; check the logs).\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            if container.status != "running":
                await websocket.send_text(
                    "\x1b[31mError: agent container is not running\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            # The console attaches at the environment's checkout, as the
            # environment's own uid. If either is missing (an installation
            # upgraded to the agent feature or to per-environment identities,
            # or a setup that failed at creation) heal it on demand from the
            # Odoo container labels.
            checkout = get_agent_checkout_dir(branch)

            def _ready_uid() -> int | None:
                return env_ops.agent_env_uid(container, team, branch)

            uid = await _offload(_ready_uid)
            if uid is None:
                await _offload(
                    lambda: env_ops.ensure_agent_env_checkout(settings, team, branch),
                )
                uid = await _offload(_ready_uid)
            if uid is None:
                await websocket.send_text(
                    "\x1b[31mError: no checkout at "
                    + checkout
                    + " — could not build it automatically (live-mount "
                    "environments have no repo to clone); recreate the "
                    "environment or check the server logs.\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
                return

            env_uid = uid
            # Persistent checkouts may carry an MCP URL generated by an older
            # Oduflow version. Refresh only that generated entry before Claude
            # reads .mcp.json; no git fetch/reset and no token is written.
            await _offload(
                lambda: env_ops.refresh_agent_mcp_config(
                    container, settings, team, branch, env_uid
                ),
            )

            # SCOPED per-env MCP credentials, injected into THIS session's exec
            # env only (never the container env): the token grants the ADR-0028
            # allowlist for this one environment, so a console user/agent can
            # only ever see a credential for the environment they already hold.
            mcp_url = env_ops.get_agent_mcp_url(settings, team, branch)
            try:
                mcp_token = await _offload(
                    lambda: env_ops.get_env_token(settings, team, branch)
                )
            except Exception:
                mcp_token = None
            if not mcp_token:
                await websocket.send_text(
                    "\x1b[33mWarning: this environment has no scoped MCP token "
                    "(created before MCP Access?) — the agent cannot drive it "
                    "over MCP. Update or recreate the environment.\x1b[0m\r\n"
                )
            # The environment's own uid and HOME: no other environment's
            # session can read this exec's env (the token) or its files.
            exec_user, exec_env = env_ops.agent_exec_identity(env_uid)
            exec_env.update(
                {
                    "ODUFLOW_MCP_URL": mcp_url,
                    "ODUFLOW_MCP_TOKEN": mcp_token or "",
                    "AGENT_BROWSER_SESSION": os.path.basename(checkout),
                }
            )

            if agent_type == "codex":
                # Codex has no project-scoped config; wire the Oduflow MCP
                # server via CLI overrides. Docker is the outer sandbox, so
                # Codex does not attempt a nested bubblewrap sandbox.
                cmd = _codex_cli_cmd(mcp_url, settings.agent_codex_model)
            elif agent_type == "opencode":
                # OpenCode's high-precedence inline config carries only
                # placeholders, never the scoped bearer itself. It also locks
                # the hosted trust model and disables runtime self-updates.
                exec_env["OPENCODE_CONFIG_CONTENT"] = _opencode_config(
                    mcp_url,
                    include_oduflow=bool(mcp_token),
                    model=settings.agent_opencode_model,
                    provider=settings.agent_opencode_provider,
                )
                cmd = _opencode_cli_cmd(settings.agent_opencode_model)
                provider_warning = _opencode_provider_env_warning(settings, team)
                if provider_warning:
                    cmd = _confirm_before_start(cmd, provider_warning)
            else:
                # Approval-free like Codex: Docker + the environment's
                # unprivileged uid are the security boundary, so the console
                # skips per-tool prompts. Safe under a non-root uid (the CLI's
                # own root guard on this flag does not trip). Agent Chat gets
                # the same via the seeded user-tier settings.json
                # (permissions.defaultMode).
                cmd = ["claude", "--dangerously-skip-permissions"]
                if settings.agent_claude_model:
                    cmd += ["--model", settings.agent_claude_model]

            # Ended when the console closes: the agent container is long-lived,
            # and a session left behind would keep this environment's scoped
            # MCP token in its env.
            await _run_exec_pty(
                websocket,
                client,
                container,
                env_ops.agent_session_command(cmd),
                workdir=checkout,
                environment=exec_env,
                user=exec_user,
            )

        except Exception:
            logger.exception("WebSocket agent console error for branch %s", branch)
            # Reachable by scoped share-link visitors, so never echo str(exc)
            # (host paths, container names) into an untrusted terminal; the
            # detail is in the server log, like ws_agent_acp's 1011 close.
            try:
                await websocket.send_text(
                    "\x1b[31mError: internal error — check the server logs.\x1b[0m\r\n"
                )
                await websocket.close(code=1011)
            except Exception:
                pass

    async def ws_agent_acp(websocket: WebSocket) -> None:
        """Bridge the browser ACP chat to an ACP adapter in the coder container.

        Unlike ``ws_agent_console`` (an interactive PTY terminal), this is a dumb
        line-framed relay: the adapter speaks JSON-RPC over stdio. We exec it
        WITHOUT a TTY, demux docker's multiplexed stdout/stderr, forward one
        complete stdout line (= one JSON-RPC frame) per WebSocket message, and
        write inbound frames to stdin. See specs/0029-agent-console-and-chat.md."""
        branch = websocket.path_params["branch"]
        await websocket.accept()

        async def _err(msg: str, close_code: int = 1011) -> None:
            try:
                await websocket.send_text(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "_chat/error",
                            "params": {"message": msg},
                        }
                    )
                )
            except Exception:
                pass
            try:
                await websocket.close(code=close_code)
            except Exception:
                pass

        async def _notice(msg: str) -> None:
            """Non-fatal system line in the chat (unlike _err, keeps going)."""
            try:
                await websocket.send_text(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "method": "_chat/notice",
                            "params": {"message": msg},
                        }
                    )
                )
            except Exception:
                pass

        from oduflow.naming import validate_env_name

        try:
            validate_env_name(branch)
        except ValueError as e:
            await _err(_public_error_text(e), close_code=1008)
            return

        try:
            from docker.utils.socket import (
                STDERR,
                next_frame_header,
                read_exactly,
            )

            import docker as _docker
            from oduflow.docker_ops.client import get_client as _get_client
            from oduflow.naming import (
                get_agent_checkout_dir,
                get_agent_container_name,
            )

            settings = get_settings()
            team = _get_ui_team(websocket)
            client = await _offload(_get_client)

            if not team.agent_enabled:
                await _err(
                    "the coding agent is disabled for this team. Set "
                    f"agent_enabled = true in the [team.{team.team_id}] section "
                    "of oduflow.toml and restart the server."
                )
                return

            agent_type = agent_config.resolve_agent_type(
                websocket.query_params.get("type"), team
            )
            # Only Claude and Codex guidance depends on the credential mode.
            auth_mode_of = {
                "claude": env_ops._claude_auth_mode,
                "codex": env_ops._codex_auth_mode,
            }.get(agent_type)
            auth_mode = auth_mode_of(settings, team) if auth_mode_of else ""

            container_name = get_agent_container_name(team.team_id, settings.prefix)
            try:
                container = await _offload(client.containers.get, container_name)
            except _docker.errors.NotFound:
                await _err(
                    "agent container not found "
                    "(it is created on server start; check the logs)."
                )
                return
            if container.status != "running":
                await _err("agent container is not running")
                return

            checkout = get_agent_checkout_dir(branch)

            def _ready_uid() -> int | None:
                return env_ops.agent_env_uid(container, team, branch)

            uid = await _offload(_ready_uid)
            if uid is None:
                await _offload(
                    lambda: env_ops.ensure_agent_env_checkout(settings, team, branch),
                )
                uid = await _offload(_ready_uid)
            if uid is None:
                await _err(
                    f"no checkout at {checkout} — could not build it "
                    "automatically (live-mount environments have no repo to "
                    "clone); recreate the environment or check the logs."
                )
                return

            env_uid = uid
            # Keep Claude ACP's project-scoped .mcp.json current for persistent
            # checkouts. Codex/OpenCode receive the same URL through session
            # wiring.
            await _offload(
                lambda: env_ops.refresh_agent_mcp_config(
                    container, settings, team, branch, env_uid
                ),
            )

            # SCOPED per-env MCP credentials for THIS session only (see the
            # matching block in ws_agent_console). Claude's adapter picks them
            # up via the ${VAR} placeholders in the checkout's .mcp.json;
            # Codex/OpenCode ACP receive the same server through their native
            # session request contract in browser_to_docker below.
            try:
                mcp_token = await _offload(
                    lambda: env_ops.get_env_token(settings, team, branch)
                )
            except Exception:
                mcp_token = None
            if not mcp_token:
                await _notice(
                    "This environment has no scoped MCP token (created before "
                    "MCP Access existed) — the agent cannot drive it over MCP. "
                    "Update or recreate the environment."
                )
            mcp_url = env_ops.get_agent_mcp_url(settings, team, branch)
            exec_user, exec_env = env_ops.agent_exec_identity(env_uid)
            exec_env.update(
                {
                    "ODUFLOW_MCP_URL": mcp_url,
                    "ODUFLOW_MCP_TOKEN": mcp_token or "",
                    "AGENT_BROWSER_SESSION": os.path.basename(checkout),
                }
            )
            if agent_type == "codex":
                # codex-acp maps this official mode to approval_policy=never
                # and dangerFullAccess. Docker + the environment's unprivileged
                # uid remain the outer security boundary for browser chat.
                exec_env["INITIAL_AGENT_MODE"] = "agent-full-access"
            elif agent_type == "opencode":
                # MCP servers arrive through the ACP session-open frame below,
                # avoiding duplicate registrations. Runtime policy and the
                # optional default model still come from inline config.
                exec_env["OPENCODE_CONFIG_CONTENT"] = _opencode_config(
                    include_browser=False,
                    model=settings.agent_opencode_model,
                    provider=settings.agent_opencode_provider,
                )
                provider_warning = _opencode_provider_env_warning(settings, team)
                if provider_warning:
                    await _notice(provider_warning)

            exec_id = (
                await _offload(
                    client.api.exec_create,
                    container.id,
                    env_ops.agent_session_command(_acp_adapter_cmd(agent_type)),
                    stdin=True,
                    tty=False,
                    stdout=True,
                    stderr=True,
                    workdir=checkout,
                    environment=exec_env,
                    user=exec_user,
                )
            )["Id"]
            sock = await _offload(
                client.api.exec_start, exec_id, detach=False, tty=False, socket=True
            )
            raw_sock = sock._sock

            loop = asyncio.get_event_loop()
            closed = asyncio.Event()

            async def docker_to_browser() -> None:
                buf = b""
                try:
                    while not closed.is_set():
                        stream, length = await loop.run_in_executor(
                            _ACP_READERS, next_frame_header, raw_sock
                        )
                        if stream == -1 or length < 0:
                            break
                        if length == 0:
                            continue
                        if length > 16 * 1024 * 1024:
                            raise ValueError("ACP frame too large")
                        payload = await loop.run_in_executor(
                            _ACP_READERS, read_exactly, raw_sock, length
                        )
                        if stream == STDERR:
                            logger.info(
                                "acp[%s/%s] stderr: %s",
                                branch,
                                agent_type,
                                payload.decode("utf-8", "replace").rstrip(),
                            )
                            continue
                        # stdout carries NDJSON JSON-RPC. Frame boundaries do NOT
                        # align with lines, so buffer and emit one complete line
                        # (one JSON-RPC frame) per WebSocket message.
                        if len(buf) + len(payload) > 16 * 1024 * 1024:
                            raise ValueError("ACP message too large")
                        buf += payload
                        while b"\n" in buf:
                            line, buf = buf.split(b"\n", 1)
                            text = line.strip()
                            if text:
                                frame = text.decode("utf-8", "replace")
                                frame = _annotate_acp_auth_error(
                                    frame,
                                    agent_type,
                                    auth_mode,
                                    team.team_id,
                                )
                                await websocket.send_text(frame)
                except Exception:
                    pass
                finally:
                    closed.set()

            async def browser_to_docker() -> None:
                try:
                    while not closed.is_set():
                        text = await websocket.receive_text()
                        if not text:
                            continue
                        if agent_type in {"codex", "opencode"}:
                            # Codex gets Agent Browser from its config.toml;
                            # a second copy here is reported as a failure.
                            text = _wire_client_acp_mcp(
                                text,
                                mcp_url,
                                mcp_token or "",
                                os.path.basename(checkout)
                                if agent_type == "opencode"
                                else None,
                            )
                        frame = text if text.endswith("\n") else text + "\n"
                        await loop.run_in_executor(
                            _RELAY_IO, raw_sock.sendall, frame.encode("utf-8")
                        )
                except Exception:
                    pass
                finally:
                    closed.set()

            tasks = [
                asyncio.ensure_future(docker_to_browser()),
                asyncio.ensure_future(browser_to_docker()),
            ]
            try:
                # Return as soon as EITHER side ends — the browser closed the
                # chat, or the adapter exited.
                await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
            finally:
                closed.set()
                # Tear the exec down so it never outlives the chat. A thread
                # parked in next_frame_header/recv is only reliably woken by
                # shutdown() (a bare close() need not interrupt a blocked recv);
                # dropping the socket also gives the adapter EOF on stdin so the
                # `docker exec` process exits instead of leaking. Then cancel the
                # still-parked coroutine (receive_text is cancellable) and reap.
                try:
                    raw_sock.shutdown(socket.SHUT_RDWR)
                except Exception:
                    pass
                try:
                    raw_sock.close()
                except Exception:
                    pass
                try:
                    sock.close()
                except Exception:
                    pass
                try:
                    await websocket.close()
                except Exception:
                    pass
                for t in tasks:
                    t.cancel()
                await asyncio.gather(*tasks, return_exceptions=True)

        except Exception:
            logger.exception("WebSocket ACP chat error for branch %s", branch)
            try:
                await websocket.close(code=1011)
            except Exception:
                pass

    # ------------------------------------------------------------------
    # Production hosting
    # ------------------------------------------------------------------

    def _prod_lock_key(team: TeamSettings, name: str) -> str:
        return prod_lock_key(team.team_id, name)

    def api_productions(request: Request) -> JSONResponse:
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            prods = production_ops.list_productions(settings, team)
            for prod in prods:
                # Who holds the lock a queued deploy waits for — named even
                # when the holder reports no progress of its own.
                holder = locks.describe_env_holder(_prod_lock_key(team, prod["name"]))
                prod["busy"] = holder.strip().removeprefix("(").removesuffix(")")
            webhook_secret = production_registry.get_webhook_secret(team)
            return JSONResponse(
                {
                    "ok": True,
                    "productions": prods,
                    "base_domain": team.base_domain,
                    "production_token_set": bool(team.production_token),
                    "backup_configured": settings.backup is not None,
                    "webhook": {
                        "path": "/api/webhooks/github",
                        "secret": webhook_secret,
                    },
                }
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_productions failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def _production_body(request: Request) -> dict[str, Any]:
        data = await request.json()
        if not isinstance(data, dict):
            raise ValueError("Body must be a JSON object.")
        for field in (
            "auto_update",
            "enabled",
            "restart",
            "replace",
            "recreate",
            "overwrite",
            "drop_database",
        ):
            if field in data and not isinstance(data[field], bool):
                raise ValueError(f"{field} must be a boolean.")
        return data

    async def api_production_create(request: Request) -> JSONResponse:
        settings = get_settings()
        team = _get_ui_team(request)
        try:
            data = await _production_body(request)
            name = str(data.get("name", "")).strip()
            repo_url = str(data.get("repo_url", "")).strip()
            from_environment = str(data.get("from_environment", "")).strip()
            if repo_url:
                git_ops.validate_repo_url(repo_url)
        except FlowError as e:
            return _error_response(e)
        except Exception as e:
            return _error_text_response(e)
        raw_extra = data.get("extra_addons")
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        # The source env's lock is scoped inside create_production to the
        # brief stop/copy/restart slice (not the whole provisioning).
        env_lock = (
            (
                lambda: locks.env_lock(
                    from_environment, team.team_id, operation="create_production"
                )
            )
            if from_environment
            else None
        )
        try:
            result = await _offload(
                production_ops.create_production,
                settings,
                team,
                name,
                repo_url,
                str(data.get("branch", "")).strip(),
                str(data.get("domain", "")).strip(),
                str(data.get("odoo_image", "")).strip(),
                extra_domains=_normalize_domain_list(data.get("extra_domains")),
                git_user=str(data.get("git_user", "")).strip(),
                extra_addons=(
                    _normalize_extra_addons(raw_extra)
                    if raw_extra is not None
                    else None
                ),
                auto_update=bool(data.get("auto_update")),
                template_name=str(data.get("template_name", "")).strip() or None,
                from_environment=from_environment or None,
                env_vars=(
                    _env_vars_from_body(data["env_vars"])
                    if "env_vars" in data
                    else None
                ),
                env_lock=env_lock,
                server_mode=production_ops.resolve_server_mode(
                    data.get("server_mode"), production_ops.DEFAULT_SERVER_MODE
                ),
            )
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("api_production_create failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(_prod_lock_key(team, name))

    def _production_action(
        request: Request,
        action: Callable[[Settings, TeamSettings, str], dict[str, Any]],
        *,
        with_backup_store: bool = False,
    ) -> JSONResponse:
        """Shared lock/error wrapper for simple per-production POST actions.

        with_backup_store additionally takes the team's backup-store lock in
        the same order as the MCP tools (production first, then the store), so
        a prune cannot run mid-snapshot/restore.
        """
        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        if with_backup_store:
            try:
                locks.acquire_env(prod_backups_lock_key(team.team_id))
            except FlowError as e:
                locks.release_env(_prod_lock_key(team, name))
                return _error_response(e)
        try:
            result = action(settings, team, name)
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("production action failed for '%s'", name)
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            if with_backup_store:
                locks.release_env(prod_backups_lock_key(team.team_id))
            locks.release_env(_prod_lock_key(team, name))

    async def _production_body_action(
        request: Request,
        action: Callable[..., dict[str, Any]],
    ) -> JSONResponse:
        """Async sibling of _production_action for POST handlers with a JSON
        body: same lock/error contract, action(settings, team, name, data)
        runs off the event loop via _offload."""
        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        try:
            data = await _production_body(request)
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        if not isinstance(data, dict):
            return JSONResponse(
                {"ok": False, "error": "Body must be a JSON object."},
                status_code=400,
            )
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        try:
            result = await _offload(action, settings, team, name, data)
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except ValueError as e:
            return _error_text_response(e)
        except Exception:
            logger.exception("production action failed for '%s'", name)
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(_prod_lock_key(team, name))

    def api_production_start(request: Request) -> JSONResponse:
        return _production_action(request, production_ops.start_production)

    def api_production_stop(request: Request) -> JSONResponse:
        return _production_action(request, production_ops.stop_production)

    def api_production_restart(request: Request) -> JSONResponse:
        return _production_action(request, production_ops.restart_production)

    def api_production_info(request: Request) -> JSONResponse:
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            name = request.path_params["name"]
            info = production_ops.get_production_info(settings, team, name)
            return JSONResponse({"ok": True, **info})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_info failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_storage_refresh(request: Request) -> JSONResponse:
        name = request.path_params["name"]
        try:
            team = _get_ui_team(request)
            production_registry.get_production(team, name)
            entry = refresh_prod_storage(get_settings(), team, name)
            return JSONResponse({"ok": True, "storage": entry})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("Unexpected error in api_production_storage_refresh")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_update(request: Request) -> JSONResponse:
        """Deploy in a background thread: deploys can run for minutes and
        would time browsers out; the dashboard polls status instead."""
        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        try:
            production_registry.get_production(team, name)
        except FlowError as e:
            return _error_response(e)

        key = _prod_lock_key(team, name)
        operation = "dashboard deploy"
        if any(w["operation"] == operation for w in current_waiters(key)):
            # The queued one pulls the branch tip when it runs anyway.
            return _error_response(
                BusyError(
                    f"A dashboard deploy of '{name}' is already queued; it "
                    "starts as soon as the production is free."
                )
            )
        # Non-empty while another operation holds the lock: this deploy queues.
        busy = locks.describe_env_holder(key)
        queued_at = time.time()

        def _run() -> None:
            if not locks.acquire_env_blocking(
                key, _UI_DEPLOY_WAIT_SECONDS, operation=operation
            ):
                holder = locks.describe_env_holder(key)
                logger.warning("UI deploy of '%s' timed out on lock%s", name, holder)
                production_ops.record_skipped_deploy(
                    team,
                    name,
                    trigger="ui",
                    queued_at=queued_at,
                    reason=(
                        "Not started: the production stayed busy for "
                        f"{_UI_DEPLOY_WAIT_SECONDS // 60} min{holder}. "
                        "Deploy again once it is free."
                    ),
                )
                return
            try:
                production_ops.update_production(settings, team, name, trigger="ui")
            except Exception:
                logger.exception("UI deploy of production '%s' failed", name)
            finally:
                locks.release_env(key)

        threading.Thread(
            target=_run, name=f"oduflow-ui-deploy-{name}", daemon=True
        ).start()
        return JSONResponse(
            {"ok": True, "started": True, "queued": bool(busy), "busy": busy.strip()},
            status_code=202,
        )

    def api_production_rollback(request: Request) -> JSONResponse:
        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        to_commit = request.query_params.get("to_commit", "")
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        try:
            result = production_ops.rollback_production(
                settings, team, name, to_commit, trigger="ui"
            )
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_rollback failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(_prod_lock_key(team, name))

    async def api_production_auto_update(request: Request) -> JSONResponse:
        try:
            team = _get_ui_team(request)
            name = request.path_params["name"]
            data = await _production_body(request)
            if "enabled" not in data:
                raise ValueError("enabled is required")
            production_registry.get_production(team, name)
            production_registry.update_production(
                team, name, {"auto_update": bool(data.get("enabled"))}
            )
            return JSONResponse({"ok": True})
        except FlowError as e:
            return _error_response(e)
        except ValueError as exc:
            return _error_text_response(exc)
        except Exception:
            logger.exception("api_production_auto_update failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_production_copy_to_dev_mcp(request: Request) -> JSONResponse:
        """Flip ``allow_copy_to_dev_mcp`` — the MCP-only gate on prod→dev copies.

        Deliberately dashboard-only: no MCP tool can change this flag, so an
        agent cannot lift its own restriction.
        """
        try:
            team = _get_ui_team(request)
            name = request.path_params["name"]
            try:
                data = await _production_body(request)
            except ValueError:
                data = None
            enabled = data.get("enabled") if isinstance(data, dict) else None
            if not isinstance(enabled, bool):
                return JSONResponse(
                    {"ok": False, "error": 'Body must be {"enabled": true|false}.'},
                    status_code=400,
                )
            production_registry.update_production(
                team, name, {"allow_copy_to_dev_mcp": enabled}
            )
            return JSONResponse({"ok": True})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_copy_to_dev_mcp failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def _reconfigure_action(
        settings: Settings, team: TeamSettings, name: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        repo_url = str(data.get("repo_url", "")).strip()
        if repo_url:
            git_ops.validate_repo_url(repo_url)
        raw_extra = data.get("extra_addons")
        return production_ops.reconfigure_production(
            settings,
            team,
            name,
            domain=str(data.get("domain", "")).strip() or None,
            # Present-but-empty means "remove all extras"; absent = unchanged.
            extra_domains=(
                _normalize_domain_list(data["extra_domains"])
                if "extra_domains" in data
                else None
            ),
            odoo_image=str(data.get("odoo_image", "")).strip() or None,
            branch=str(data.get("branch", "")).strip() or None,
            repo_url=repo_url or None,
            # Present-but-empty means "clear" (the dashboard always submits
            # the field); only an absent key means "leave unchanged".
            git_user=(str(data["git_user"]).strip() if "git_user" in data else None),
            env_vars=(
                _env_vars_from_body(data["env_vars"]) if "env_vars" in data else None
            ),
            extra_addons=(
                _normalize_extra_addons(raw_extra) if raw_extra is not None else None
            ),
            server_mode=production_ops.resolve_server_mode(
                data.get("server_mode"), None
            ),
            force_recreate=data.get("recreate") is True,
        )

    async def api_production_reconfigure(request: Request) -> JSONResponse:
        """Change infra settings (domain/image/branch/repo/extra addons/server
        mode) and recreate the production container to match; DB/filestore
        preserved."""
        return await _production_body_action(request, _reconfigure_action)

    def _odoo_conf_action(
        settings: Settings, team: TeamSettings, name: str, data: dict[str, Any]
    ) -> dict[str, Any]:
        options = data.get("options") or {}
        unset = data.get("unset") or []
        if not isinstance(options, dict) or not isinstance(unset, list):
            raise ValueError('Body must be {"options": {...}, "unset": [...]}.')
        return production_ops.set_production_odoo_conf(
            settings,
            team,
            name,
            set_options={str(k): str(v) for k, v in options.items()},
            unset_options=[str(k) for k in unset],
            restart=bool(data.get("restart", True)),
            replace=bool(data.get("replace", False)),
        )

    async def api_production_odoo_conf(request: Request) -> JSONResponse:
        """Set/remove per-production odoo.conf [options] overrides. With
        "replace": true the passed options become the complete override set."""
        return await _production_body_action(request, _odoo_conf_action)

    async def api_production_save_as_template(request: Request) -> JSONResponse:
        """Publish a production's database and filestore as a dev template.

        Never consults ``allow_copy_to_dev_mcp``: that flag gates agents, and
        the dashboard is the administrator's own console.
        """
        name = request.path_params["name"]
        team = _get_ui_team(request)
        try:
            body = await _production_body(request)
        except ValueError:
            return JSONResponse(
                {"ok": False, "error": "Invalid JSON body"}, status_code=400
            )
        template_name = str((body or {}).get("template_name") or "").strip()
        # Unlike the environment publish, overwrite is offered here: refreshing
        # the managed prod-<name> template from the live production is the
        # normal case, and it stays an explicit choice.
        overwrite = bool((body or {}).get("overwrite"))
        if not template_name:
            return JSONResponse(
                {"ok": False, "error": "template_name is required"}, status_code=400
            )
        try:
            validate_template_name(template_name)
        except ValueError as e:
            return _error_text_response(e)
        # Fail fast on an unknown production before taking a team-wide lock.
        try:
            production_registry.get_production(team, name)
        except FlowError as e:
            return _error_response(e)
        # Team lock: publishing can remount other envs' overlay filestores, so it
        # serializes against the whole team like the save_production_as_template
        # MCP tool. The production's own key on top keeps deploys, restores and
        # deletes of this production out of the dump.
        prod_key = _prod_lock_key(team, name)
        try:
            with (
                _template_locks(
                    team,
                    template_name,
                    operation="save_production_as_template",
                    team_wide=True,
                ),
                locks.env_lock(prod_key, operation="save_production_as_template"),
            ):
                result = await _offload(
                    system_ops.publish_production_as_template,
                    get_settings(),
                    team,
                    name,
                    template_name=template_name,
                    overwrite=overwrite,
                )
            return JSONResponse(
                {
                    "ok": True,
                    "result": {
                        "status": result.get("status"),
                        "prod_name": result.get("prod_name"),
                        "template_name": template_name,
                        "template_db": result.get("template_db"),
                        "affected_envs": result.get("affected_envs", []),
                        "remount_failures": result.get("remount_failures", []),
                        "pinned_envs": result.get("pinned_envs", []),
                    },
                }
            )
        except ValueError as e:
            return _error_text_response(e)
        except ConflictError as e:
            # The dashboard offers a re-baseline instead of a dead end, so it
            # has to tell "that name is taken" apart from every other 400.
            return JSONResponse(
                {"ok": False, "error": _public_flow_error(e), "conflict": True},
                status_code=_flow_error_status(e),
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_save_as_template failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_logs(request: Request) -> JSONResponse:
        try:
            settings = get_settings()
            team = _get_ui_team(request)
            name = request.path_params["name"]
            n_lines = _log_lines(request, "lines")
            logs = production_ops.production_logs(settings, team, name, n_lines=n_lines)
            return JSONResponse({"ok": True, "logs": logs})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_logs failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_deploys(request: Request) -> JSONResponse:
        try:
            team = _get_ui_team(request)
            name = request.path_params["name"]
            production_registry.get_production(team, name)
            deploys = production_ops.read_deploys(team, name, limit=20)
            # The dashboard renders only the summary fields; keep the bulky
            # diagnostics (16 KB output_tail + 8 KB failure_excerpt per failed
            # deploy) out of every poll of this panel.
            deploys = [
                {
                    key: value
                    for key, value in deploy.items()
                    if key not in ("output_tail", "failure_excerpt")
                }
                for deploy in deploys
            ]
            return JSONResponse({"ok": True, "deploys": deploys})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_deploys failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    async def api_production_delete(request: Request) -> JSONResponse:
        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        try:
            data = await _production_body(request)
        except ValueError as exc:
            return _error_text_response(exc)
        if str(data.get("confirm", "")) != name:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Confirmation failed: type the production name.",
                },
                status_code=400,
            )
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        try:
            result = await _offload(
                production_ops.delete_production,
                settings,
                team,
                name,
                drop_database=bool(data.get("drop_database")),
            )
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_delete failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(_prod_lock_key(team, name))

    def api_production_snapshots(request: Request) -> JSONResponse:
        try:
            from oduflow import backup_ops

            settings = get_settings()
            team = _get_ui_team(request)
            name = request.path_params["name"]
            refresh = request.query_params.get("refresh") == "true"
            skipped: list[str] = []
            manifests = backup_ops.list_snapshots(
                settings, team, name, refresh=refresh, skipped=skipped
            )
            return JSONResponse(
                {"ok": True, "snapshots": manifests, "skipped": skipped}
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_snapshots failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_snapshot_now(request: Request) -> JSONResponse:
        from oduflow import backup_ops

        def _snapshot(
            settings: Settings, team: TeamSettings, name: str
        ) -> dict[str, Any]:
            return backup_ops.snapshot_production(settings, team, name, trigger="ui")

        return _production_action(request, _snapshot, with_backup_store=True)

    async def api_production_restore(request: Request) -> JSONResponse:
        from oduflow import backup_ops

        settings = get_settings()
        team = _get_ui_team(request)
        name = request.path_params["name"]
        try:
            data = await _production_body(request)
        except ValueError as exc:
            return _error_text_response(exc)
        snapshot_id = str(data.get("snapshot_id", "")).strip()
        if str(data.get("confirm", "")) != name:
            return JSONResponse(
                {
                    "ok": False,
                    "error": "Confirmation failed: type the production name.",
                },
                status_code=400,
            )
        if not snapshot_id:
            return JSONResponse(
                {"ok": False, "error": "snapshot_id is required"}, status_code=400
            )
        try:
            locks.acquire_env(_prod_lock_key(team, name))
        except FlowError as e:
            return _error_response(e)
        # Same order as the MCP tool: the production first, then the team's
        # backup store, so a prune cannot delete artifacts mid-restore.
        try:
            locks.acquire_env(prod_backups_lock_key(team.team_id))
        except FlowError as e:
            locks.release_env(_prod_lock_key(team, name))
            return _error_response(e)
        try:
            result = await _offload(
                backup_ops.restore_production, settings, team, name, snapshot_id
            )
            return JSONResponse({"ok": True, **result})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_restore failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )
        finally:
            locks.release_env(prod_backups_lock_key(team.team_id))
            locks.release_env(_prod_lock_key(team, name))

    async def api_production_backup_schedule(request: Request) -> JSONResponse:
        try:
            team = _get_ui_team(request)
            name = request.path_params["name"]
            data = await _production_body(request)
            schedule = str(data.get("schedule", "")).strip().lower()
            if schedule != "off" and not re.match(
                r"^([01]\d|2[0-3]):[0-5]\d$", schedule
            ):
                return JSONResponse(
                    {"ok": False, "error": 'schedule must be "HH:MM" or "off"'},
                    status_code=400,
                )
            production_registry.get_production(team, name)
            production_registry.set_nested(team, name, "backup", {"schedule": schedule})
            return JSONResponse({"ok": True})
        except FlowError as e:
            return _error_response(e)
        except ValueError as exc:
            return _error_text_response(exc)
        except Exception:
            logger.exception("api_production_backup_schedule failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def api_production_backup_status(request: Request) -> JSONResponse:
        try:
            from oduflow import backup_ops

            settings = get_settings()
            team = _get_ui_team(request)
            return JSONResponse(
                {"ok": True, **backup_ops.backup_status(settings, team)}
            )
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_backup_status failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    # ------------------------------------------------------------------
    # Health + GitHub webhook (both PUBLIC paths with their own auth)
    # ------------------------------------------------------------------

    def api_production_wal_status(request: Request) -> JSONResponse:
        try:
            from oduflow import wal_monitor

            _get_ui_team(request)
            return JSONResponse({"ok": True, **wal_monitor.status(get_settings())})
        except FlowError as e:
            return _error_response(e)
        except Exception:
            logger.exception("api_production_wal_status failed")
            return JSONResponse(
                {"ok": False, "error": "Internal server error."}, status_code=500
            )

    def healthz(request: Request) -> JSONResponse:
        from oduflow.health import collect_health

        result = collect_health(get_settings())
        return JSONResponse(result, status_code=200 if result["ok"] else 503)

    async def webhook_github(request: Request) -> JSONResponse:
        from oduflow import webhooks

        signature = request.headers.get("x-hub-signature-256", "")
        if not re.fullmatch(r"sha256=[a-f0-9]{64}", signature, re.IGNORECASE):
            return JSONResponse(
                {"ok": False, "error": "invalid signature"}, status_code=401
            )
        body = await _bounded_body(request, 25 * 1024 * 1024)
        if body is None:
            return JSONResponse(
                {"ok": False, "error": "Payload too large"}, status_code=413
            )
        status, payload = await _offload(
            webhooks.handle_github_event,
            get_settings(),
            locks,
            event=request.headers.get("x-github-event", ""),
            body=body,
            signature_header=signature,
        )
        return JSONResponse(payload, status_code=status)

    production_routes: list[BaseRoute] = []
    if get_settings().prod_enabled:
        production_routes = [
            Route("/api/productions", api_productions, methods=["GET"]),
            Route("/api/productions/create", api_production_create, methods=["POST"]),
            Route(
                "/api/productions/wal-status",
                api_production_wal_status,
                methods=["GET"],
            ),
            Route(
                "/api/productions/backup-status",
                api_production_backup_status,
                methods=["GET"],
            ),
            Route("/api/productions/{name}", api_production_info, methods=["GET"]),
            Route(
                "/api/productions/{name}/storage/refresh",
                api_production_storage_refresh,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/start",
                api_production_start,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/stop",
                api_production_stop,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/restart",
                api_production_restart,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/update",
                api_production_update,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/rollback",
                api_production_rollback,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/auto-update",
                api_production_auto_update,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/copy-to-dev-mcp",
                api_production_copy_to_dev_mcp,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/reconfigure",
                api_production_reconfigure,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/odoo-conf",
                api_production_odoo_conf,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/save-as-template",
                api_production_save_as_template,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/logs",
                api_production_logs,
                methods=["GET"],
            ),
            Route(
                "/api/productions/{name}/deploys",
                api_production_deploys,
                methods=["GET"],
            ),
            Route(
                "/api/productions/{name}/delete",
                api_production_delete,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/snapshots",
                api_production_snapshots,
                methods=["GET"],
            ),
            Route(
                "/api/productions/{name}/snapshot",
                api_production_snapshot_now,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/restore",
                api_production_restore,
                methods=["POST"],
            ),
            Route(
                "/api/productions/{name}/backup-schedule",
                api_production_backup_schedule,
                methods=["POST"],
            ),
            Route("/api/webhooks/github", webhook_github, methods=["POST"]),
        ]

    routes: list[BaseRoute] = [
        Route("/", dashboard, methods=["GET"]),
        # Shared single-environment dashboard; authenticates itself with the
        # share link's ?key= or the scoped cookie (see oduflow.ui_scope).
        Route(ui_scope.PAGE_PREFIX + "{name:path}", scoped_env_page, methods=["GET"]),
        Route("/login", login, methods=["GET", "POST"]),
        Route("/logout", logout, methods=["POST"]),
        Route("/favicon.ico", favicon, methods=["GET"]),
        Route("/logo.png", logo, methods=["GET"]),
        Route("/static/{filename}", static_file, methods=["GET"]),
        Route("/api/version", api_version, methods=["GET"]),
        Route("/api/license", api_license, methods=["GET"]),
        Route("/api/license/activate", api_license_activate, methods=["POST"]),
        Route("/api/license/refresh", api_license_refresh, methods=["POST"]),
        Route("/api/license/checkout", api_license_checkout, methods=["POST"]),
        Route("/api/feedback/link", api_feedback_link, methods=["POST"]),
        Route("/api/templates", api_templates, methods=["GET"]),
        Route(
            "/api/templates/{name}/sync",
            api_template_sync,
            methods=["GET", "POST", "DELETE"],
        ),
        Route("/api/templates/{name}/sync-now", api_template_sync, methods=["POST"]),
        Route(
            "/api/environments/{branch:path}/template-sync",
            api_env_template_sync,
            methods=["POST"],
        ),
        Route("/import-odoo.sh", import_odoo_script, methods=["GET"]),
        Route("/api/templates/import-token", api_import_token, methods=["POST"]),
        Route(
            "/api/templates/import-from-odoo",
            api_import_template_from_odoo,
            methods=["POST"],
        ),
        Route("/api/templates/import/status", api_import_status, methods=["GET"]),
        Route("/api/templates/import/manifest", api_import_manifest, methods=["POST"]),
        Route("/api/templates/import/dump", api_import_dump, methods=["POST"]),
        Route(
            "/api/templates/import/filestore", api_import_filestore, methods=["POST"]
        ),
        Route("/api/templates/import/addon", api_import_addon, methods=["POST"]),
        Route(
            "/api/templates/import/addon-remote",
            api_import_addon_remote,
            methods=["POST"],
        ),
        Route("/api/templates/import/finalize", api_import_finalize, methods=["POST"]),
        Route(
            "/api/templates/{name:path}/metadata",
            api_template_metadata,
            methods=["GET"],
        ),
        Route(
            "/api/templates/{name:path}/metadata",
            api_template_metadata_update,
            methods=["PUT"],
        ),
        Route("/api/templates/{name}/delete", api_template_delete, methods=["POST"]),
        Route("/api/templates/{name}/rename", api_template_rename, methods=["POST"]),
        Route("/api/s3/browse", api_s3_browse, methods=["POST"]),
        Route("/api/environments", api_list, methods=["GET"]),
        Route("/api/environments/create", api_create, methods=["POST"]),
        Route("/api/production-copies/{operation}", api_copy_status, methods=["GET"]),
        *production_routes,
        Route("/healthz", healthz, methods=["GET"]),
        Route("/api/stats", api_stats, methods=["GET"]),
        Route("/api/cleanup", api_cleanup, methods=["POST"]),
        Route("/api/usage", api_usage, methods=["GET"]),
        Route("/api/usage/refresh", api_usage_refresh, methods=["POST"]),
        Route(
            "/api/environments/{branch:path}/storage/refresh",
            api_storage_refresh,
            methods=["POST"],
        ),
        Route("/api/agent-guides", api_agent_guides_list, methods=["GET"]),
        Route("/api/agent-guides/{filename}", api_agent_guide_get, methods=["GET"]),
        Route("/api/agent", api_agent_info, methods=["GET"]),
        Route(
            "/api/environments/{branch:path}/agent-acp/info",
            api_agent_acp_info,
            methods=["GET"],
        ),
        Route(
            "/api/environments/{branch:path}/agent-acp/session",
            api_agent_acp_session,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/agent-acp/attachments",
            api_agent_acp_attachment_upload,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/agent-acp/attachments/{upload_id}",
            api_agent_acp_attachment_delete,
            methods=["DELETE"],
        ),
        Route("/api/environments/{branch:path}/start", api_start, methods=["POST"]),
        Route("/api/environments/{branch:path}/stop", api_stop, methods=["POST"]),
        Route("/api/environments/{branch:path}/restart", api_restart, methods=["POST"]),
        Route("/api/environments/{branch:path}/sync", api_sync, methods=["POST"]),
        Route("/api/environments/{branch:path}/modules", api_modules, methods=["GET"]),
        Route(
            "/api/environments/{branch:path}/modules",
            api_modules_apply,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/switch-branch",
            api_switch_branch,
            methods=["POST"],
        ),
        Route("/api/environments/{branch:path}/protect", api_protect, methods=["POST"]),
        Route(
            "/api/environments/{branch:path}/unprotect", api_unprotect, methods=["POST"]
        ),
        Route("/api/environments/{branch:path}/note", api_set_note, methods=["POST"]),
        Route(
            "/api/environments/{branch:path}/public-odoo",
            api_public_odoo,
            methods=["GET", "POST", "DELETE"],
        ),
        Route(
            "/api/environments/{branch:path}/mcp-access",
            api_mcp_access,
            methods=["GET"],
        ),
        Route(
            "/api/environments/{branch:path}/share",
            api_share_get,
            methods=["GET"],
        ),
        Route(
            "/api/environments/{branch:path}/share",
            api_share_create,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/share/rotate",
            api_share_rotate,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/share/revoke",
            api_share_revoke,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/users",
            api_env_users,
            methods=["GET"],
        ),
        Route(
            "/api/environments/{branch:path}/connect-as",
            api_connect_as,
            methods=["POST"],
        ),
        Route(
            "/api/environments/{branch:path}/connect-open",
            api_connect_open,
            methods=["GET"],
        ),
        # Served on an env host (routed here by Traefik's PathPrefix router);
        # public + token-authenticated. See api_connect_land. POST redeems a
        # connect_link token (the GET only shows its page).
        Route("/oduflow-connect", api_connect_land, methods=["GET", "POST"]),
        Route("/oduflow-artifact", api_artifact_download, methods=["GET"]),
        Route("/api/environments/{branch:path}/update", api_update, methods=["POST"]),
        Route(
            "/api/environments/{branch:path}/env-vars", api_env_vars, methods=["GET"]
        ),
        Route(
            "/api/environments/{branch:path}/recreate", api_recreate, methods=["POST"]
        ),
        Route(
            "/api/environments/{branch:path}/save-as-template",
            api_save_as_template,
            methods=["POST"],
        ),
        Route("/api/environments/{branch:path}/delete", api_delete, methods=["POST"]),
        Route("/api/service-databases", api_service_databases, methods=["GET"]),
        Route(
            "/api/service-databases/create",
            api_service_database_create,
            methods=["POST"],
        ),
        Route(
            # POST, not GET: this is the only endpoint that returns an
            # unmasked secret, and the CSRF backstop in UIAuthMiddleware
            # only guards unsafe methods.
            "/api/service-databases/{name}/credentials",
            api_service_database_credentials,
            methods=["POST"],
        ),
        Route(
            "/api/service-databases/{name}/rotate",
            api_service_database_rotate,
            methods=["POST"],
        ),
        Route(
            "/api/service-databases/{name}/protect",
            api_service_database_protect,
            methods=["POST"],
        ),
        Route(
            "/api/service-databases/{name}/unprotect",
            api_service_database_unprotect,
            methods=["POST"],
        ),
        Route(
            "/api/service-databases/{name}/delete",
            api_service_database_delete,
            methods=["POST"],
        ),
        Route("/api/services", api_services, methods=["GET"]),
        Route("/api/services/create", api_service_create, methods=["POST"]),
        Route("/api/services/{name}/update", api_service_update, methods=["POST"]),
        Route("/api/services/{name}/config", api_service_config, methods=["GET"]),
        Route("/api/services/{name}/restart", api_service_restart, methods=["POST"]),
        Route("/api/services/{name}/delete", api_service_delete, methods=["POST"]),
        Route("/api/services/{name}/protect", api_service_protect, methods=["POST"]),
        Route(
            "/api/services/{name}/unprotect", api_service_unprotect, methods=["POST"]
        ),
        Route("/api/services/{name}/logs", api_service_logs, methods=["GET"]),
        WebSocketRoute("/api/services/{name}/shell", ws_service_shell),
        Route("/api/service-presets", api_service_presets, methods=["GET"]),
        Route("/api/service-presets/restore", api_service_restore, methods=["POST"]),
        Route(
            "/api/service-presets/{name}/delete",
            api_service_preset_delete,
            methods=["POST"],
        ),
        Route("/api/volumes", api_volumes, methods=["GET"]),
        Route("/api/volumes/create", api_volume_create, methods=["POST"]),
        Route("/api/volumes/{name}/delete", api_volume_delete, methods=["POST"]),
        Route("/api/extra-repos", api_extra_repos, methods=["GET"]),
        Route("/api/extra-repos/oca", api_oca_catalog, methods=["GET"]),
        Route("/api/extra-repos/oca/import", api_oca_import_status, methods=["GET"]),
        Route("/api/extra-repos/oca/import", api_oca_import_start, methods=["POST"]),
        Route("/api/extra-repos/add", api_extra_repo_add, methods=["POST"]),
        Route("/api/extra-repos/ls-remote", api_extra_repo_ls_remote, methods=["POST"]),
        Route("/api/extra-repos/{name}/pull", api_extra_repo_pull, methods=["POST"]),
        Route(
            "/api/extra-repos/{name}/branches",
            api_extra_repo_branches,
            methods=["GET"],
        ),
        Route(
            "/api/extra-repos/{name}/branches",
            api_extra_repo_add_branches,
            methods=["POST"],
        ),
        Route(
            "/api/extra-repos/{name}/branches/remove",
            api_extra_repo_remove_branch,
            methods=["POST"],
        ),
        Route(
            "/api/extra-repos/{name}/remote-branches",
            api_extra_repo_remote_branches,
            methods=["POST"],
        ),
        Route(
            "/api/extra-repos/{name}/protect", api_extra_repo_protect, methods=["POST"]
        ),
        Route(
            "/api/extra-repos/{name}/unprotect",
            api_extra_repo_unprotect,
            methods=["POST"],
        ),
        Route(
            "/api/extra-repos/{name}/delete", api_extra_repo_delete, methods=["POST"]
        ),
        Route("/api/credentials", api_credentials, methods=["GET"]),
        Route("/api/credentials/add", api_credential_add, methods=["POST"]),
        Route("/api/credentials/delete", api_credential_delete, methods=["POST"]),
        Route("/api/credentials/validate", api_credential_validate, methods=["POST"]),
        Route("/api/ssh-key", api_ssh_key, methods=["GET"]),
        Route("/api/ssh-key/generate", api_ssh_key_generate, methods=["POST"]),
        # Secrets are write-only: the list returns names + timestamps, and no
        # endpoint anywhere returns a stored value. Deliberately absent from
        # the ui_scope allowlist, so scoped share sessions cannot touch them.
        Route("/api/secrets", api_secrets, methods=["GET"]),
        Route("/api/secrets/{name}/set", api_secret_set, methods=["POST"]),
        Route(
            "/api/secrets/{name}/update-json", api_secret_update_json, methods=["POST"]
        ),
        Route("/api/secrets/{name}/delete", api_secret_delete, methods=["POST"]),
        Route("/api/environments/{branch:path}/logs", api_logs, methods=["GET"]),
        WebSocketRoute("/api/environments/{branch:path}/terminal", ws_terminal),
        WebSocketRoute("/api/environments/{branch:path}/sql", ws_sql_terminal),
        WebSocketRoute("/api/environments/{branch:path}/agent", ws_agent_console),
        WebSocketRoute("/api/environments/{branch:path}/agent-acp", ws_agent_acp),
    ]

    # Wrap the matched routes so path parameters are decoded exactly once and
    # every dev handler (including new routes) checks the same namespace.
    relay_users: dict[tuple[str, ...], int] = {}
    relay_lock = threading.Lock()

    def guard_route(app: ASGIApp) -> ASGIApp:
        async def guarded(scope: Scope, receive: Receive, send: Send) -> None:
            branch = scope.get("path_params", {}).get("branch")
            if branch is not None:
                try:
                    _validate_dev_env_name(branch)
                except ValueError as exc:
                    if scope["type"] == "websocket":
                        ws = WebSocket(scope, receive, send)
                        await ws.accept()
                        await ws.send_text(_term_error(exc))
                        await ws.close(code=1008)
                    else:
                        await _error_text_response(exc)(scope, receive, send)
                    return
            if scope["type"] != "websocket":
                await app(scope, receive, send)
                return
            ws = WebSocket(scope, receive, send)
            team_id = _get_ui_team(ws).team_id
            kind = "chat" if scope["path"].endswith("/agent-acp") else "terminal"
            # Limit scoped visitors by environment too. Exchanging a share
            # link repeatedly must not grant an unbounded pool of readers.
            limits = {(kind,): 64 if kind == "chat" else 128, (kind, team_id): 16}
            shared = getattr(ws.state, "scoped_env", None)
            if shared:
                limits[(kind, team_id, shared)] = 4
            with relay_lock:
                full = any(relay_users.get(k, 0) >= n for k, n in limits.items())
                if not full:
                    for k in limits:
                        relay_users[k] = relay_users.get(k, 0) + 1
            if full:
                await ws.close(code=1013)
                return
            try:
                await app(scope, receive, send)
            finally:
                with relay_lock:
                    for k in limits:
                        relay_users[k] -= 1
                        if not relay_users[k]:
                            del relay_users[k]

        return guarded

    for route in routes:
        if isinstance(route, WebSocketRoute) or (
            isinstance(route, Route) and "{branch:" in route.path
        ):
            route.app = guard_route(route.app)
    return routes


class _FrameGuard:
    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        async def guarded_send(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["Content-Security-Policy"] = "frame-ancestors 'none'"
                headers["X-Frame-Options"] = "DENY"
            await send(message)

        await self.app(scope, receive, guarded_send)


def mount_web_ui(
    app: Starlette,
    get_settings: Callable[[], Settings],
    locks: LockManager,
    config_runtime: ConfigRuntime | None = None,
) -> None:
    from starlette.routing import Router

    branding.configure(get_settings)
    routes = admin_ui.build_admin_routes(get_settings, config_runtime, locks)
    routes += _build_routes(get_settings, locks)
    sub_app: ASGIApp = Router(routes=routes)

    settings = get_settings()
    if settings.base_data_dir:
        locks.lock_dir = os.path.join(settings.base_data_dir, ".locks")
    has_ui_passwords = any(t.ui_password for t in settings.teams.values())
    if has_ui_passwords:
        sub_app = UIAuthMiddleware(sub_app, get_settings)
        logger.info("Web UI session authentication ENABLED")
    else:
        logger.warning("Web UI auth DISABLED (no ui_password set in any team)")

    from starlette.routing import Mount

    app.routes.append(Mount("/", app=_FrameGuard(sub_app)))

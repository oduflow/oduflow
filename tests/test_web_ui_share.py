"""Sharing one environment's dashboard: /env/<name> and the scoped session.

The operator mints a link from the environment card; whoever opens it trades
its ``?key=`` for a scoped cookie and gets the dashboard reduced to that one
environment. The server-side allowlist (``oduflow.ui_scope``), not the page
rendering, is the boundary — these tests exercise it through the real app.
"""

from __future__ import annotations

import tempfile

import pytest
from starlette.applications import Starlette
from starlette.websockets import WebSocketDisconnect
from ui_client import SessionClient as TestClient

from oduflow import env_share, ui_scope, web_ui
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings

_PW = "s3cret"
_ENV = "feature/x"
_DATA_DIR = tempfile.mkdtemp(prefix="oduflow-share-test-")


@pytest.fixture
def settings(tmp_path) -> Settings:
    return Settings(
        routing_mode="port",
        base_data_dir=_DATA_DIR,
        teams={
            "1": TeamSettings(
                team_id="1", ui_password=_PW, data_dir=str(tmp_path / "team1")
            )
        },
    )


@pytest.fixture
def app(settings, monkeypatch) -> Starlette:
    # Every route under test is either pure web plumbing or stubbed here; no
    # Docker daemon is involved.
    monkeypatch.setattr(
        web_ui.env_ops,
        "list_environments",
        lambda s, team: [
            {"env_name": _ENV, "branch": _ENV, "containers": []},
            {"env_name": "other", "branch": "other", "containers": []},
        ],
    )
    monkeypatch.setattr(
        web_ui.env_ops, "require_environment", lambda s, team, env_name: None
    )
    application = Starlette()
    web_ui.mount_web_ui(application, lambda: settings, LockManager())
    return application


def _operator(app) -> TestClient:
    client = TestClient(app)
    resp = client.post("/login", data={"password": _PW}, follow_redirects=False)
    assert resp.status_code == 303
    return client


def _share_url(app) -> str:
    client = _operator(app)
    resp = client.post(f"/api/environments/{_ENV}/share")
    assert resp.status_code == 200, resp.text
    result = resp.json()["result"]
    assert result["shared"] is True
    return str(result["url"])


def _visitor(app, url: str) -> TestClient:
    """A browser that follows a share link and keeps its cookie."""
    client = TestClient(app)
    path = url.split("/", 3)[3]
    resp = client.get("/" + path, follow_redirects=False)
    assert resp.status_code == 200, resp.text
    assert ui_scope.SHARE_COOKIE in client.cookies
    return client


# --- minting the link ----------------------------------------------------


def test_share_link_points_at_the_scoped_page(app, settings):
    url = _share_url(app)
    assert f"/env/{_ENV}?key=" in url
    key = url.split("key=", 1)[1]
    assert env_share.verify(settings.teams["1"], _ENV, key)


@pytest.mark.parametrize(
    ("proto", "origin"),
    [
        ("", "http://testserver"),
        ("http", "http://testserver"),
        ("https", "https://testserver"),
        ("https, http", "https://testserver"),
    ],
)
def test_share_link_keeps_the_scheme_the_client_used(app, proto, origin):
    client = _operator(app)
    headers = {"X-Forwarded-Proto": proto}
    resp = client.post(f"/api/environments/{_ENV}/share", headers=headers)
    assert resp.json()["result"]["url"].startswith(f"{origin}/env/{_ENV}?key=")


def test_share_status_round_trip(app):
    client = _operator(app)
    assert client.get(f"/api/environments/{_ENV}/share").json()["result"] == {
        "shared": False,
        "url": None,
        "created_at": None,
    }
    client.post(f"/api/environments/{_ENV}/share")
    result = client.get(f"/api/environments/{_ENV}/share").json()["result"]
    assert result["shared"] is True and result["created_at"]
    client.post(f"/api/environments/{_ENV}/share/revoke")
    assert client.get(f"/api/environments/{_ENV}/share").json()["result"]["shared"] is (
        False
    )


def test_sharing_requires_the_operator_session(app):
    client = TestClient(app)
    assert client.post(f"/api/environments/{_ENV}/share").status_code == 401


# --- opening the link ----------------------------------------------------


def test_key_is_exchanged_for_a_cookie_and_dropped_from_the_url(app):
    url = _share_url(app)
    client = TestClient(app)
    resp = client.get("/" + url.split("/", 3)[3], follow_redirects=False)
    # A page, not an HTTP redirect: a link opened from another site keeps that
    # site as initiator across redirects, and the browser would then withhold
    # the SameSite=Strict cookie from the landing request.
    assert resp.status_code == 200
    assert "location" not in resp.headers
    assert f'<meta http-equiv="refresh" content="0;url=/env/{_ENV}">' in resp.text
    assert f'location.replace("/env/{_ENV}")' in resp.text
    # Landing URL carries no key: it must not sit in history or a Referer.
    assert "key=" not in resp.text
    assert resp.headers["referrer-policy"] == "no-referrer"
    assert resp.headers["cache-control"] == "no-store"
    cookie = resp.headers["set-cookie"]
    assert cookie.startswith(f"{ui_scope.SHARE_COOKIE}=")
    assert "HttpOnly" in cookie and "strict" in cookie.lower()


def test_scoped_page_renders_for_the_cookie_holder(app):
    client = _visitor(app, _share_url(app))
    resp = client.get(f"/env/{_ENV}")
    assert resp.status_code == 200
    assert f'data-scoped-env="{_ENV}"' in resp.text


def test_page_without_a_key_or_cookie_is_refused(app):
    client = TestClient(app)
    assert client.get(f"/env/{_ENV}").status_code == 401


def test_wrong_and_revoked_keys_are_refused(app):
    url = _share_url(app)
    assert TestClient(app).get(f"/env/{_ENV}?key=nope").status_code == 403
    _operator(app).post(f"/api/environments/{_ENV}/share/revoke")
    assert TestClient(app).get("/" + url.split("/", 3)[3]).status_code == 403


def test_operator_can_preview_the_shared_view(app):
    client = _operator(app)
    resp = client.get(f"/env/{_ENV}")
    assert resp.status_code == 200
    assert f'data-scoped-env="{_ENV}"' in resp.text
    assert "environments.filter(function (env)" in resp.text


def test_share_cookie_scopes_an_existing_operator_session(app):
    client = _operator(app)
    result = client.post(f"/api/environments/{_ENV}/share").json()["result"]
    path = str(result["url"]).split("/", 3)[3]

    assert client.get("/" + path, follow_redirects=False).status_code == 200
    envs = client.get("/api/environments").json()["environments"]
    assert [e["env_name"] for e in envs] == [_ENV]


# --- what the scoped session may do --------------------------------------


def test_environment_list_is_filtered_to_the_shared_environment(app):
    client = _visitor(app, _share_url(app))
    envs = client.get("/api/environments").json()["environments"]
    assert [e["env_name"] for e in envs] == [_ENV]


@pytest.mark.parametrize("path", ["/", "/bookmarked-page"])
@pytest.mark.parametrize("method", ["GET", "HEAD"])
def test_page_navigation_returns_to_the_shared_workspace(app, path, method):
    client = _visitor(app, _share_url(app))
    resp = client.request(method, path, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == f"/env/{_ENV}"
    page = client.get(resp.headers["location"])
    assert page.status_code == 200
    assert f'data-scoped-env="{_ENV}"' in page.text
    assert 'onclick="logout()"' in page.text


def test_team_surfaces_are_denied(app):
    client = _visitor(app, _share_url(app))
    for path in ("/api/templates", "/api/services", "/api/volumes", "/api/stats"):
        resp = client.get(path, headers={"accept": "text/html"})
        assert resp.status_code == 403, path
        assert resp.json()["error"] == "Not available for a shared link."
    assert client.post("/api/environments/create", json={}).status_code == 403
    assert client.post("/", follow_redirects=False).status_code == 403


def test_destructive_actions_on_the_shared_environment_are_denied(app):
    client = _visitor(app, _share_url(app))
    assert client.post("/api/cleanup", json={"force": True}).status_code == 403
    for action in ("delete", "recreate", "update", "protect", "save-as-template"):
        resp = client.post(f"/api/environments/{_ENV}/{action}")
        assert resp.status_code == 403, action


def test_license_banner_is_shown_without_the_holders_details(app, monkeypatch):
    from oduflow.licensing import TYPE_BUSINESS, LicenseInfo

    info = LicenseInfo(
        type=TYPE_BUSINESS,
        name="Acme Corp",
        email="billing@acme.example",
        plan="annual",
        expires="2999-01-01T00:00:00+00:00",
    )
    monkeypatch.setattr(web_ui, "get_license_info", lambda etc_dir: info)

    visitor = _visitor(app, _share_url(app))
    # The banner itself: the same label and state the operator sees.
    assert visitor.get("/api/license").json() == {
        "ok": True,
        "license": {"type": TYPE_BUSINESS, "label": info.label, "status": "active"},
    }
    # The operator still gets the full record behind the license dialog.
    assert _operator(app).get("/api/license").json()["license"] == info.to_dict()


def test_a_share_link_cannot_manage_the_license(app):
    client = _visitor(app, _share_url(app))
    for action in ("activate", "refresh", "checkout"):
        resp = client.post(f"/api/license/{action}", json={"key": "x"})
        assert resp.status_code == 403, action


def test_other_environments_are_denied(app):
    client = _visitor(app, _share_url(app))
    assert client.get("/api/environments/other/logs").status_code == 403
    assert client.post("/api/environments/other/restart").status_code == 403


def test_a_share_link_cannot_manage_its_own_sharing(app):
    client = _visitor(app, _share_url(app))
    assert client.get(f"/api/environments/{_ENV}/share").status_code == 403
    assert client.post(f"/api/environments/{_ENV}/share/rotate").status_code == 403
    assert client.post(f"/api/environments/{_ENV}/share/revoke").status_code == 403


def test_agent_cli_websocket_reaches_the_handler_for_a_share_link(
    app, settings, monkeypatch
):
    # The handler must bail at its agent_enabled check before ever touching
    # the stub client below; make that precondition of the fixture explicit.
    assert settings.teams["1"].agent_enabled is False
    monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: object())
    client = _visitor(app, _share_url(app))
    with client.websocket_connect(f"/api/environments/{_ENV}/agent") as websocket:
        message = websocket.receive_text()
        close = websocket.receive()
    # Past the scope middleware: the handler itself answers, here because the
    # test team has no coding agent enabled.
    assert "coding agent is disabled" in message
    assert close["code"] == 1011


class _FakeExecSocket:
    """The raw socket behind `docker exec`: one banner, then EOF."""

    def __init__(self) -> None:
        self._chunks = [b"agent ready\r\n"]

    def recv(self, _size: int) -> bytes:
        return self._chunks.pop(0) if self._chunks else b""

    def sendall(self, _data: bytes) -> None:
        pass

    def shutdown(self, _how: int) -> None:
        pass

    def close(self) -> None:
        pass


def test_agent_cli_exec_runs_as_the_environments_uid_with_its_scoped_token(
    app, settings, monkeypatch
):
    """The core invariant of opening Agent CLI to share links: the PTY is
    exec'd as the environment's own uid with only that environment's scoped
    MCP token, never as a shared identity (ADR 0079)."""
    import dataclasses

    from oduflow.docker_ops import env_ops
    from oduflow.naming import get_agent_checkout_dir

    settings.teams["1"] = dataclasses.replace(settings.teams["1"], agent_enabled=True)

    uid = 4242
    token = "scoped-token-for-feature-x"
    execs: list[dict] = []

    class _FakeApi:
        def exec_create(self, container_id, cmd, **kwargs):
            execs.append({"container": container_id, "cmd": cmd, **kwargs})
            return {"Id": "exec-1"}

        def exec_start(self, exec_id, **kwargs):
            sock = _FakeExecSocket()
            outer = type("S", (), {"_sock": sock, "close": lambda self: None})()
            return outer

        def exec_resize(self, exec_id, **kwargs):
            pass

    class _FakeContainers:
        def get(self, name):
            return type("C", (), {"id": "agent-ctr", "status": "running"})()

    class _FakeClient:
        api = _FakeApi()
        containers = _FakeContainers()

    monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: _FakeClient())
    monkeypatch.setattr(env_ops, "agent_env_uid", lambda container, team, env_name: uid)
    monkeypatch.setattr(
        env_ops, "refresh_agent_mcp_config", lambda *args, **kwargs: None
    )
    monkeypatch.setattr(env_ops, "get_env_token", lambda s, t, e: token)

    client = _visitor(app, _share_url(app))
    with client.websocket_connect(f"/api/environments/{_ENV}/agent") as websocket:
        assert "agent ready" in websocket.receive_text()

    assert len(execs) == 1
    exec_call = execs[0]
    expected_user, expected_env = env_ops.agent_exec_identity(uid)
    # The environment's own uid, not root and not a team-shared account.
    assert exec_call["user"] == expected_user == f"{uid}:{uid}"
    # Its private HOME/TMPDIR and ONLY its scoped token; the team auth token
    # never enters the exec environment.
    environment = exec_call["environment"]
    assert environment["HOME"] == expected_env["HOME"]
    assert environment["ODUFLOW_MCP_TOKEN"] == token
    assert environment["ODUFLOW_MCP_URL"].endswith(f"/mcp/{_ENV}")
    assert exec_call["workdir"] == get_agent_checkout_dir(_ENV)
    # Wrapped by agent_session_command (private umask), running the agent CLI.
    assert exec_call["cmd"][:2] == ["sh", "-c"]
    assert "claude" in exec_call["cmd"]


def test_agent_cli_websocket_of_another_environment_is_refused(app):
    client = _visitor(app, _share_url(app))
    with pytest.raises(WebSocketDisconnect) as excinfo:
        with client.websocket_connect("/api/environments/other/agent"):
            pass
    # 1008 (policy violation) is the middleware's refusal, not a handler error:
    # the request never reaches the agent container.
    assert excinfo.value.code == 1008


def test_feedback_is_available_from_a_shared_view(app):
    client = _visitor(app, _share_url(app))
    resp = client.post(
        "/api/feedback/link",
        json={"kind": "feedback", "details": "Feedback from a shared view"},
    )

    assert resp.status_code == 200
    assert resp.json()["ok"] is True
    assert resp.json()["url"].startswith("https://github.com/")


# --- ending access -------------------------------------------------------


def test_rotating_the_link_invalidates_live_sessions(app):
    client = _visitor(app, _share_url(app))
    assert client.get("/api/environments").status_code == 200
    _operator(app).post(f"/api/environments/{_ENV}/share/rotate")
    # The cookie carries a fingerprint of the secret it was minted from.
    assert client.get("/api/environments").status_code == 401


def test_revoking_the_link_invalidates_live_sessions(app):
    client = _visitor(app, _share_url(app))
    _operator(app).post(f"/api/environments/{_ENV}/share/revoke")
    assert client.get("/api/environments").status_code == 401


def test_scoped_logout_explains_both_ways_back_in(app):
    client = _visitor(app, _share_url(app))
    resp = client.post("/logout", follow_redirects=False)
    assert resp.status_code == 303
    # Back to their own page, which tells them how to return.
    assert resp.headers["location"] == f"/env/{_ENV}"
    assert ui_scope.SHARE_COOKIE not in client.cookies
    assert client.get("/api/environments").status_code == 401

    page = client.get(resp.headers["location"])
    assert page.status_code == 401
    assert "?key=" in page.text
    assert "/login" in page.text

    # And an operator who previewed the link can still sign in from there.
    resp = client.post("/login", data={"password": _PW})
    assert resp.status_code == 200
    assert resp.url.path == "/"
    envs = client.get("/api/environments").json()["environments"]
    assert [e["env_name"] for e in envs] == [_ENV, "other"]


def test_scoped_logout_restores_an_existing_operator_session(app):
    client = _operator(app)
    result = client.post(f"/api/environments/{_ENV}/share").json()["result"]
    path = str(result["url"]).split("/", 3)[3]
    assert client.get("/" + path, follow_redirects=False).status_code == 200
    assert len(client.get("/api/environments").json()["environments"]) == 1
    page = client.get("/")
    assert page.url.path == f"/env/{_ENV}"
    assert page.status_code == 200

    resp = client.post("/logout", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/"
    assert ui_scope.SHARE_COOKIE not in client.cookies
    assert client.get("/").status_code == 200
    envs = client.get("/api/environments").json()["environments"]
    assert [e["env_name"] for e in envs] == [_ENV, "other"]


def test_logout_signs_out_an_operator_holding_a_revoked_share_cookie(app):
    client = _operator(app)
    result = client.post(f"/api/environments/{_ENV}/share").json()["result"]
    path = str(result["url"]).split("/", 3)[3]
    assert client.get("/" + path, follow_redirects=False).status_code == 200
    _operator(app).post(f"/api/environments/{_ENV}/share/revoke")
    # The dead cookie no longer scopes anything: they are back on the full
    # dashboard, so Logout has to mean a real sign-out.
    envs = client.get("/api/environments").json()["environments"]
    assert [e["env_name"] for e in envs] == [_ENV, "other"]

    resp = client.post("/logout", follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"] == "/login"
    assert web_ui._AUTH_COOKIE not in client.cookies
    assert ui_scope.SHARE_COOKIE not in client.cookies
    assert client.get("/api/environments").status_code == 401


def test_deleting_the_environment_drops_its_share(app, settings, monkeypatch):
    team = settings.teams["1"]
    secret = env_share.create_or_get(team, _ENV)
    assert env_share.verify(team, _ENV, secret)
    env_share.remove(team, _ENV)
    assert env_share.get(team, _ENV) is None


def test_shared_links_remain_scoped_without_otp_after_enrollment_and_reset(
    app, settings
):
    import pyotp

    from oduflow import ui_totp

    url = _share_url(app)
    existing = _visitor(app, url)
    team = settings.teams["1"]
    secret = pyotp.random_base32()
    ui_totp.enroll(settings, team, secret, pyotp.TOTP(secret).now())
    # Both an existing guest session and a newly opened link stay usable.
    for visitor in (existing, _visitor(app, url)):
        assert visitor.get(f"/env/{_ENV}").status_code == 200
        assert visitor.get("/api/stats").status_code == 403
        assert visitor.get(f"/api/environments/{_ENV}/share").status_code == 403
        assert web_ui._AUTH_COOKIE not in visitor.cookies
    ui_totp.reset(settings, team)
    assert existing.get(f"/env/{_ENV}").status_code == 200
    assert existing.get("/api/stats").status_code == 403


def test_share_session_ignores_container_selector_and_bounds_logs(app, monkeypatch):
    calls = []

    def logs(settings, branch, *, n_lines, container_name, team):
        calls.append((n_lines, container_name))
        return "from environment"

    monkeypatch.setattr(web_ui, "get_environment_logs", logs)
    visitor = _visitor(app, _share_url(app))
    for n in ("-10", "200000", "invalid"):
        response = visitor.get(f"/api/environments/{_ENV}/logs?container=sibling&n={n}")
        assert response.status_code == 200
    assert calls == [(1, ""), (2000, ""), (200, "")]


def test_share_exchange_does_not_clear_failed_login_counter(app):
    url = _share_url(app)
    for _ in range(9):
        assert (
            TestClient(app).post("/login", data={"password": "bad"}).status_code == 401
        )
    _visitor(app, url)
    assert TestClient(app).post("/login", data={"password": "bad"}).status_code == 401
    assert TestClient(app).post("/login", data={"password": _PW}).status_code == 429


def test_terminal_capacity_is_shared_by_visitors_and_released_on_close(
    app, monkeypatch
):
    from contextlib import ExitStack
    from unittest.mock import MagicMock

    docker_client = MagicMock()
    docker_client.containers.get.return_value.status = "running"
    monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: docker_client)

    async def hold(ws, *_):
        await ws.send_text("ready")
        await ws.receive()

    monkeypatch.setattr(web_ui, "_run_exec_pty", hold)
    url = _share_url(app)
    visitor, other = _visitor(app, url), _visitor(app, url)
    endpoint = f"/api/environments/{_ENV}/terminal"
    with ExitStack() as stack:
        for _ in range(4):
            ws = stack.enter_context(visitor.websocket_connect(endpoint))
            assert ws.receive_text() == "ready"
        with pytest.raises(WebSocketDisconnect) as error:
            with other.websocket_connect(endpoint):
                pytest.fail("a shared visitor cannot reserve a fifth terminal")
        assert error.value.code == 1013
        with _operator(app).websocket_connect(endpoint) as ws:
            assert ws.receive_text() == "ready"
    with other.websocket_connect(endpoint) as ws:
        assert ws.receive_text() == "ready"


@pytest.fixture
def live_execs(settings, monkeypatch):
    """Real socket relays and handlers, without touching a Docker daemon."""
    import dataclasses
    import socket
    import struct
    import threading
    from unittest.mock import MagicMock

    settings.teams["1"] = dataclasses.replace(settings.teams["1"], agent_enabled=True)
    monkeypatch.setattr(web_ui.ui_sessions, "RECHECK_SECONDS", 0.01)
    docker = MagicMock()
    container = docker.containers.get.return_value
    container.id, container.status, container.labels = "coder", "running", {}
    container.exec_run.return_value = (0, b"/usr/bin/psql\n")
    monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: docker)
    monkeypatch.setattr(web_ui.env_ops, "agent_env_uid", lambda *a: 20001)
    monkeypatch.setattr(web_ui.env_ops, "refresh_agent_mcp_config", lambda *a: None)
    monkeypatch.setattr(web_ui.env_ops, "get_env_token", lambda *a: "env-token")
    monkeypatch.setattr(
        "oduflow.docker_ops.odoo_ops.load_credentials",
        lambda *a, **kw: {"pg_user": "env_role", "pg_password": "env-password"},
    )
    lock = threading.Lock()
    records = {}

    def create(_container, argv, **options):
        with lock:
            identity = str(len(records) + 1)
            peer, relay = socket.socketpair()
            records[identity] = {
                "peer": peer,
                "relay": relay,
                "argv": argv,
                "options": options,
                "ended": threading.Event(),
                "pid": 40 + int(identity),
            }
        return {"Id": identity}

    def frame(data, stream=1):
        return struct.pack(">BxxxI", stream, len(data)) + data

    def start(identity, **options):
        record = records[identity]
        pid = str(record["pid"]).encode()
        if options["tty"]:
            data = pid + b"\r\nready"
        else:
            # PID split across Docker frames, stderr in between, and an ACP
            # message in the same stdout frame as the rest of the PID line.
            data = frame(pid[:1]) + frame(b"diagnostic\n", 2)
            data += frame(pid[1:] + b'\n{"jsonrpc":"2.0","method":"ready"}\n')
        record["peer"].sendall(data)
        return MagicMock(_sock=record["relay"])

    def end(_client, _container, identity, pid, user):
        record = records[identity]
        assert pid == record["pid"]
        assert user == record["options"].get("user", "")
        record["ended"].set()

    docker.api.exec_create.side_effect = create
    docker.api.exec_start.side_effect = start
    monkeypatch.setattr(web_ui, "_end_lingering_exec", end)
    yield docker, records
    web_ui._finish_cleanups()
    for record in records.values():
        record["peer"].close()
        record["relay"].close()


def _ready(websocket, endpoint):
    if endpoint == "agent-acp":
        assert websocket.receive_json()["method"] == "ready"
    else:
        assert websocket.receive_text() == "ready"


@pytest.mark.parametrize("endpoint", ["terminal", "sql", "agent", "agent-acp"])
@pytest.mark.parametrize("action", ["revoke", "rotate", "expiry", "logout"])
def test_idle_scoped_websocket_closes_and_ends_exec(
    app, settings, monkeypatch, live_execs, endpoint, action
):
    client = _visitor(app, _share_url(app))
    with client.websocket_connect(f"/api/environments/{_ENV}/{endpoint}") as ws:
        _ready(ws, endpoint)
        if action == "expiry":
            monkeypatch.setattr(web_ui, "_SESSION_MAX_AGE", -1)
        elif action == "logout":
            assert client.post("/logout", follow_redirects=False).status_code == 303
        else:
            operator = _operator(app)
            assert (
                operator.post(f"/api/environments/{_ENV}/share/{action}").status_code
                == 200
            )
        assert ws.receive() == {"type": "websocket.close", "code": 1008}
        record = live_execs[1]["1"]
        assert record["ended"].wait(5)
        if endpoint in {"agent", "agent-acp"}:
            options = record["options"]
            assert options["user"] == "20001:20001"
            assert options["environment"]["HOME"] == "/home/agent/envs/20001"
            assert options["environment"]["ODUFLOW_MCP_TOKEN"] == "env-token"
            assert options["environment"]["ODUFLOW_MCP_URL"].endswith(f"/mcp/{_ENV}")


def test_logout_only_closes_its_browser_sessions_and_blocks_cookie_replay(
    app, settings, live_execs
):
    url = _share_url(app)
    first, second = _visitor(app, url), _visitor(app, url)
    old_cookie = first.cookies[ui_scope.SHARE_COOKIE]
    assert second.cookies[ui_scope.SHARE_COOKIE] != old_cookie
    endpoint = f"/api/environments/{_ENV}/agent"
    with (
        first.websocket_connect(endpoint) as one,
        first.websocket_connect(endpoint) as another_tab,
        second.websocket_connect(endpoint) as two,
        _operator(app).websocket_connect(endpoint) as operator,
    ):
        for ws in (one, another_tab, two, operator):
            _ready(ws, "agent")
        first.post("/logout", follow_redirects=False)
        assert one.receive()["code"] == another_tab.receive()["code"] == 1008
        assert web_ui._check_share_token(old_cookie, settings) is None
        for ws, identity in ((two, "3"), (operator, "4")):
            live_execs[1][identity]["peer"].sendall(b"still open")
            assert ws.receive_text() == "still open"
            assert not live_execs[1][identity]["ended"].is_set()
        # The link is still valid; reopening it creates a new session.
        renewed = _visitor(app, url)
        assert web_ui._check_share_token(
            renewed.cookies[ui_scope.SHARE_COOKIE], settings
        )


def test_rotate_preserves_operator_other_environment_and_new_link_sessions(
    app, settings, live_execs
):
    import urllib.parse

    url = _share_url(app)
    first, second = _visitor(app, url), _visitor(app, url)
    other_secret = env_share.create_or_get(settings.teams["1"], "other")
    other = _visitor(app, "http://testserver/env/other?key=" + other_secret)
    operator = _operator(app)
    endpoint = f"/api/environments/{_ENV}/agent"
    with (
        first.websocket_connect(endpoint) as one,
        second.websocket_connect(endpoint) as two,
        operator.websocket_connect(endpoint) as owner,
        other.websocket_connect("/api/environments/other/agent") as neighbour,
    ):
        for ws in (one, two, owner, neighbour):
            _ready(ws, "agent")
        response = operator.post(f"/api/environments/{_ENV}/share/rotate")
        assert response.status_code == 200
        assert one.receive()["code"] == two.receive()["code"] == 1008
        for ws, identity in ((owner, "3"), (neighbour, "4")):
            live_execs[1][identity]["peer"].sendall(b"still open")
            assert ws.receive_text() == "still open"
        assert not env_share.verify(
            settings.teams["1"],
            _ENV,
            urllib.parse.parse_qs(urllib.parse.urlsplit(url).query)["key"][0],
        )
        renewed = _visitor(app, response.json()["result"]["url"])
        with renewed.websocket_connect(endpoint) as ws:
            _ready(ws, "agent")


@pytest.mark.parametrize("endpoint", ["agent", "agent-acp"])
def test_revoked_while_exec_is_starting_still_cleans_up(app, live_execs, endpoint):
    import threading

    docker, records = live_execs
    starting, release = threading.Event(), threading.Event()
    start = docker.api.exec_start.side_effect

    def delayed_start(*args, **kwargs):
        starting.set()
        assert release.wait(5)
        return start(*args, **kwargs)

    docker.api.exec_start.side_effect = delayed_start
    client = _visitor(app, _share_url(app))
    try:
        with client.websocket_connect(f"/api/environments/{_ENV}/{endpoint}") as ws:
            assert starting.wait(5)
            _operator(app).post(f"/api/environments/{_ENV}/share/revoke")
            assert ws.receive()["code"] == 1008
            release.set()
            assert records["1"]["ended"].wait(5)
    finally:
        release.set()


def test_logout_rejects_cross_origin_without_revoking_session(app, settings):
    client = _visitor(app, _share_url(app))
    cookie = client.cookies[ui_scope.SHARE_COOKIE]
    assert (
        client.post(
            "/logout", headers={"Origin": "https://elsewhere.invalid"}
        ).status_code
        == 403
    )
    assert web_ui._check_share_token(cookie, settings)


def test_registry_change_without_local_notification_closes_idle_socket(
    app, settings, live_execs
):
    client = _visitor(app, _share_url(app))
    with client.websocket_connect(f"/api/environments/{_ENV}/agent") as ws:
        _ready(ws, "agent")
        # A different worker / administrative path modifies the persistent file.
        env_share.revoke(settings.teams["1"], _ENV)
        assert ws.receive()["code"] == 1008
        assert live_execs[1]["1"]["ended"].wait(5)


def test_legacy_cookie_requires_reopening_existing_link(app, settings):
    url = _share_url(app)
    team = settings.teams["1"]
    secret = env_share.get(team, _ENV)["secret"]
    legacy = web_ui._get_share_signer(settings).dumps(
        [
            team.team_id,
            _ENV,
            web_ui._share_fingerprint(web_ui._get_secret(settings), secret),
        ]
    )
    assert web_ui._check_share_token(legacy, settings) is None
    visitor = _visitor(app, url)
    assert web_ui._check_share_token(visitor.cookies[ui_scope.SHARE_COOKIE], settings)

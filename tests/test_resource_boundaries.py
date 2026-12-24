"""Regression coverage for team-scoped resources and bounded tool calls."""

import asyncio
import http.client
import socket
import threading
import time
import urllib.error
from unittest.mock import MagicMock, patch

import pytest
from docker.models.containers import Container
from docker.types import CancellableStream
from fastmcp.exceptions import ToolError
from requests import Response
from requests.exceptions import ConnectionError as RequestConnectionError
from urllib3.response import HTTPResponse

from oduflow import activity, health, migrations, server
from oduflow.docker_ops import bounded, odoo_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.domains import NameIndex, find_owner
from oduflow.errors import BusyError, FlowError, NotFoundError
from oduflow.locking import LockManager
from oduflow.naming import get_tablespace_name
from oduflow.output_cache import OutputCache
from oduflow.settings import Settings, TeamSettings, validate_team_ids


@pytest.mark.parametrize(
    "names",
    [
        ("acme", "acme-dev"),
        ("acme", "acme_dev"),
        ("x", "team_x"),
        ("template",),
        ("service",),
        ("x:y",),
    ],
)
def test_ambiguous_team_names_rejected(names):
    with pytest.raises(ValueError):
        validate_team_ids({name: TeamSettings(team_id=name) for name in names})


def test_legacy_zone_reserved():
    other = TeamSettings(team_id="b", hostname="team.example.com")
    settings = Settings(teams={"b": other})
    assert find_owner(settings, "app.team.example.com", own_team="a", index=NameIndex())
    assert not find_owner(
        settings, "app.team.example.com", own_team="b", index=NameIndex()
    )


def test_independent_locks_and_aliases(tmp_path):
    locks = LockManager(str(tmp_path))
    with locks.env_lock("feature/x", "a"), locks.env_lock("feature-x", "b"):
        with pytest.raises(BusyError):
            LockManager(str(tmp_path)).acquire_env("feature-x", "a")
        with pytest.raises(ValueError):
            locks.acquire_env("svc:b:cache", "a")
    assert not locks.active_operations()


def test_alias_activity_kept(tmp_path):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    activity.touch(team, "feature/x")
    activity.touch(team, "feature-x")
    activity.prune(team, {"feature/x"})
    assert list(activity.get_all(team)) == ["feature-x"]
    activity.remove(team, "feature/x")
    assert not activity.get_all(team)


def test_migration_recovers_connection_gate(tmp_path):
    settings = Settings(
        base_data_dir=str(tmp_path), teams={"1": TeamSettings(team_id="1")}
    )
    client = MagicMock()
    client.containers.get.return_value.attrs = {
        "Mounts": [{"Destination": system_ops._PG_TABLESPACES_MOUNT}]
    }
    with (
        patch("oduflow.docker_ops.client.get_client", return_value=client),
        patch.object(system_ops, "_wait_pg_ready"),
        patch.object(system_ops, "ensure_team_tablespace"),
        patch.object(
            system_ops,
            "_exec_sql",
            return_value=f"oduflow_1_main|{get_tablespace_name('1')}|f",
        ) as sql,
    ):
        migrations._migrate_team_pg_tablespaces(settings)
    assert "ALLOW_CONNECTIONS true" in sql.call_args.args[2]
    assert sql.call_count == 2


def test_output_cache_team_budget(monkeypatch):
    monkeypatch.setattr("oduflow.output_cache._MAX_ENTRIES", 1)
    cache = OutputCache()
    a = cache.store("a", "logs", "", team_id="a")
    b = cache.store("b", "logs", "", team_id="b")
    cache.store("c", "logs", "", team_id="b")
    assert len(a.output_id) == 32
    assert cache.get(a.output_id) is a
    assert cache.get(b.output_id) is None


def test_cached_output_checks_scope_before_info(monkeypatch):
    cache = OutputCache()
    monkeypatch.setattr(server, "_output_cache", cache)
    team = TeamSettings(team_id="a")
    monkeypatch.setattr(server, "_resolve_team", lambda _: team)
    read = server.mcp._tool_manager._tools["read_output"].fn
    with patch("oduflow.scoped_access.env_from_access_token", return_value="one"):
        for owner, env in (("b", "one"), ("a", "two"), ("a", "")):
            item = cache.store("text", "logs", "secret", team_id=owner, env_name=env)
            with pytest.raises(ToolError, match="scope"):
                asyncio.run(read(item.output_id, mode="info"))
        item = cache.store("ok", "logs", "", team_id="a", env_name="one")
        assert "ok" in asyncio.run(read(item.output_id))


def test_unmapped_bearer_never_uses_host(monkeypatch):
    settings = Settings(
        teams={"1": TeamSettings(team_id="1", hostname="a.example.com")}
    )
    monkeypatch.setattr(server, "_settings", settings)
    with (
        patch.object(
            server, "get_access_token", return_value=MagicMock(client_id="gone")
        ),
        patch.object(server, "get_http_request") as request,
    ):
        with pytest.raises(NotFoundError):
            server._resolve_team(None)
        request.assert_not_called()


def test_deadline_releases_caller():
    event = threading.Event()
    try:
        with pytest.raises(FlowError, match="exceeded"):
            bounded.with_deadline(event.wait, 0.01)
    finally:
        event.set()


def test_sdk_stream_limit_and_demux():
    client = MagicMock()
    container = Container(attrs={"Id": "id"}, client=client)
    api = client.api
    api.exec_create.return_value = {"Id": "e"}
    api.exec_start.return_value = iter([(b"ab", None), (None, b"cd")])
    api.exec_inspect.return_value = {"ExitCode": 9}
    assert bounded.execute(container, ["test"], limit=4, demux=True) == (
        9,
        (b"ab", b"cd"),
    )
    api.exec_start.assert_called_with("e", stream=True, demux=True)
    stream = MagicMock()
    stream.__iter__.return_value = iter([b"abc", b"de"])
    api.exec_start.return_value = stream
    with pytest.raises(FlowError, match="exceeds"):
        bounded.execute(container, ["test"], limit=4)
    stream.close.assert_called_once()
    # Long Odoo runs keep their final lines and real exit status.
    marker = b"[earlier output truncated]\n"
    api.exec_start.return_value = iter([b"x" * len(marker), b"abc", b"de", b"fgh"])
    assert bounded.execute(
        container, ["test"], limit=len(marker) + 4, keep_tail=True
    ) == (
        9,
        marker + b"efgh",
    )


@pytest.mark.parametrize("limit", [1, 2])
def test_collect_closes_docker_http_response(limit):
    sock, peer = socket.socketpair()
    with sock, peer, http.client.HTTPResponse(sock) as body, Response() as response:
        peer.sendall(b"HTTP/1.1 101 Switching Protocols\r\n\r\n")
        body.begin()
        response.raw = HTTPResponse(body=body, preload_content=False)
        stream = CancellableStream(iter([b"ab"]), response)
        if limit == 1:
            with pytest.raises(FlowError, match="exceeds"):
                bounded.collect(stream, limit=limit)
        else:
            assert bounded.collect(stream, limit=limit) == b"ab"
        assert body.isclosed()


def test_log_tail_fits_output_cache_without_a_second_truncation():
    output = bounded.collect([b"x" * bounded.MAX_BYTES, b"end"], keep_tail=True)
    assert len(output) == bounded.MAX_BYTES
    assert output.startswith(b"[earlier output truncated]\n") and output.endswith(
        b"end"
    )
    text = output.decode()
    assert OutputCache().store(text, "run_odoo_tests", "").lines.text == text


def test_log_tail_preserves_exact_fit_and_tiny_limits():
    assert bounded.collect([b"abcd"], limit=4, keep_tail=True) == b"abcd"
    assert bounded.collect([b"abc", b"def"], limit=4, keep_tail=True) == b"cdef"
    assert bounded.collect([b"abc"], limit=0, keep_tail=True) == b""


def test_exec_deadline_holds_environment_until_docker_confirms_exit(
    tmp_path, monkeypatch
):
    # Simulate a daemon that never ends the stream.
    monkeypatch.setattr(bounded, "_GRACE", 0)
    client = MagicMock()
    container = Container(attrs={"Id": "id"}, client=client)
    api = client.api
    api.exec_create.return_value = {"Id": "e"}
    reading = threading.Event()
    finish = threading.Event()
    locks = LockManager(str(tmp_path))
    other = LockManager(str(tmp_path))

    def stream():
        reading.set()
        assert finish.wait(5)
        yield b""

    def inspect(ident):
        assert ident == "e"
        assert reading.is_set()
        with pytest.raises(BusyError):
            other.acquire_env("app", "team")
        if api.exec_inspect.call_count == 1:
            raise RequestConnectionError("temporary outage")
        if api.exec_inspect.call_count == 2:
            return {"Running": True, "ExitCode": None}
        finish.set()
        return {"Running": False, "ExitCode": 137}

    api.exec_start.return_value = stream()
    api.exec_inspect.side_effect = inspect
    try:
        with pytest.raises(FlowError, match="exceeded"):
            with locks.env_lock("app", "team"):
                bounded.execute(container, "printf 'a b'", seconds=0.1)
        assert finish.is_set()
        assert api.exec_inspect.call_count == 3
        argv = api.exec_create.call_args.args[1]
        assert argv[:4] == ["timeout", "-k", "5", "0.1"]
        assert argv[-2:] == ["printf", "a b"]
        with other.env_lock("app", "team"):
            pass
    finally:
        finish.set()


def test_exec_create_finishing_after_deadline_never_starts_command(monkeypatch):
    # Simulate a daemon that never ends the stream.
    monkeypatch.setattr(bounded, "_GRACE", 0)
    client = MagicMock()
    container = Container(attrs={"Id": "id"}, client=client)
    api = client.api
    blocked = threading.Event()
    release = threading.Event()
    slot = threading.BoundedSemaphore(1)

    def create(*args):
        blocked.set()
        assert release.wait(5)
        return {"Id": "late"}

    api.exec_create.side_effect = create
    token = bounded.team_io.set(slot)
    try:
        with pytest.raises(FlowError, match="exceeded"):
            bounded.execute(container, ["test"], seconds=0.1)
        assert blocked.is_set()
    finally:
        bounded.team_io.reset(token)
        release.set()
    assert slot.acquire(timeout=3)
    api.exec_start.assert_not_called()
    api.exec_inspect.assert_not_called()


def test_unstarted_exec_is_not_mistaken_for_a_finished_one(monkeypatch):
    # Simulate a daemon that never ends the stream.
    monkeypatch.setattr(bounded, "_GRACE", 0)
    client = MagicMock()
    container = Container(attrs={"Id": "id"}, client=client)
    api = client.api
    api.exec_create.return_value = {"Id": "pending"}
    release = threading.Event()
    reading = threading.Event()

    def start(*args, **kwargs):
        assert release.wait(5)

        def stream():
            reading.set()
            yield b""

        return stream()

    def inspect(ident):
        if not release.is_set():
            # Docker took the snapshot before launching the command, but
            # the response arrives after the stream opens.
            release.set()
            assert reading.wait(5)
            return {"Running": False, "ExitCode": None}
        return {"Running": False, "ExitCode": 137}

    api.exec_start.side_effect = start
    api.exec_inspect.side_effect = inspect
    try:
        with pytest.raises(FlowError, match="exceeded"):
            bounded.execute(container, ["test"], seconds=0.1)
        assert api.exec_inspect.call_count == 2
    finally:
        release.set()


@pytest.mark.parametrize("overflow", [True, False])
def test_exec_stream_failure_also_waits_for_exit(overflow):
    client = MagicMock()
    container = Container(attrs={"Id": "id"}, client=client)
    api = client.api
    api.exec_create.return_value = {"Id": "e"}

    def stream():
        if overflow:
            yield b"too much"
        raise OSError("disconnected")

    api.exec_start.return_value = stream()
    api.exec_inspect.side_effect = [
        {"Running": True, "ExitCode": None},
        {"Running": False, "ExitCode": 1},
    ]
    with pytest.raises(
        FlowError if overflow else OSError, match="exceeds|disconnected"
    ):
        bounded.execute(container, ["test"], limit=4)
    assert api.exec_inspect.call_count == 2


@pytest.mark.integration
@pytest.mark.parametrize("image", ["debian:bookworm-slim", "alpine:3.22"])
def test_exec_timeout_stops_writers_before_unlock(image, tmp_path):
    """Exercise both GNU and BusyBox timeout, including a TERM-resistant child."""
    client = get_client()
    container = client.containers.run(
        image, ["sleep", "60"], detach=True, network_disabled=True
    )
    try:
        command = (
            "touch /tmp/started; "
            """sh -c 'trap "" TERM; sleep 2; touch /tmp/child' & """
            "sleep 2; touch /tmp/parent; wait"
        )
        with LockManager(str(tmp_path)).env_lock("app", "team"):
            code, _ = bounded.execute(container, ["sh", "-c", command], seconds=1)
        assert code in (124, 137, 143)
        with LockManager(str(tmp_path)).env_lock("app", "team"):
            container.reload()
            assert not container.attrs["ExecIDs"]
            time.sleep(2)
            assert container.exec_run(["ls", "/tmp"]).output == b"started\n"
    finally:
        container.remove(force=True, v=True)


def test_http_status_is_returned_without_following_redirects():
    error = urllib.error.HTTPError(
        "http://localhost/", 302, "Found", {"Location": "/other"}, MagicMock()
    )
    error.fp.closed = False
    error.fp.read.return_value = b"redirect"
    with (
        patch(
            "oduflow.docker_ops.env_ops.get_env_base_url",
            return_value=("http://localhost", "localhost"),
        ),
        patch("oduflow.url_safety.safe_urlopen", side_effect=error) as opener,
    ):
        result = odoo_ops.http_request_to_odoo(
            Settings(), TeamSettings(team_id="a"), "app", "/"
        )
        assert result["status_code"] == 302
        opener.assert_called_once()
        error.fp.read.assert_called_once_with(400000)


def test_health_one_refresh_and_ttl_from_finish(monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    clock = [100]

    def collect(settings):
        entered.set()
        release.wait(5)
        return {"ok": True, "checks": {}}

    monkeypatch.setattr(health, "_cache", {"at": 0, "result": {"ok": False}})
    monkeypatch.setattr(health.time, "monotonic", lambda: clock[0])
    with patch.object(health, "_collect", side_effect=collect) as probe:
        worker = threading.Thread(target=health.collect_health, args=(Settings(),))
        worker.start()
        try:
            assert entered.wait(3)
            clock[0] += 30
            assert not health.collect_health(Settings())["ok"]
        finally:
            release.set()
            worker.join(5)
        assert health.collect_health(Settings())["ok"]
        probe.assert_called_once()


def test_expired_io_keeps_its_team_reservation_until_completion():
    stopped = threading.Event()
    slots = threading.BoundedSemaphore(1)
    token = bounded.team_io.set(slots)
    try:
        with pytest.raises(FlowError, match="exceeded"):
            bounded.with_deadline(stopped.wait, 0.01)
        with pytest.raises(BusyError, match="team"):
            bounded.with_deadline(lambda: None, 1)
    finally:
        bounded.team_io.reset(token)
        stopped.set()
    assert slots.acquire(timeout=3)
    slots.release()


def test_lock_map_releases_unused_names():
    import gc

    locks = LockManager()
    with locks.env_lock("keep", "x"):
        for i in range(50):
            with locks.env_lock(f"temp{i}", "x"):
                pass
        gc.collect()
        assert len(locks._env_locks) == 1
        with pytest.raises(BusyError):
            locks.acquire_env("keep", "x")
    gc.collect()
    assert not locks._env_locks


def test_rejects_output_larger_than_entire_budget(monkeypatch):
    monkeypatch.setattr("oduflow.output_cache._TEAM_BYTES", 128)
    cache = OutputCache()
    with pytest.raises(FlowError, match="team cache limit"):
        cache.store("x" * 250, "logs", "", team_id="a")
    assert not cache._store

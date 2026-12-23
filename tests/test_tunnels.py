"""Public Odoo links: durable lifecycle, provider isolation and safe cleanup."""

from __future__ import annotations

import io
import json
import tarfile
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import httpx
import pytest
import yaml

import docker
from oduflow import config_store
from oduflow.docker_ops.env_ops import get_env_base_url
from oduflow.errors import ConflictError, FlowError, NotFoundError
from oduflow.locking import LockManager
from oduflow.naming import get_resource_name, get_team_network_name
from oduflow.settings import Settings, TeamSettings, TunnelSettings
from oduflow.tunnels import cloudflare, containers, manager, ngrok, store

_cloudflare_publish = cloudflare.publish
_cloudflare_stop = cloudflare.stop
_ngrok_publish = ngrok.publish


@pytest.fixture
def settings(tmp_path, monkeypatch):
    monkeypatch.setattr(manager, "_server_stop", None)
    team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team"))
    return Settings(
        base_data_dir=str(tmp_path),
        teams={"1": team},
        tunnel=TunnelSettings(provider="cloudflare_quick"),
    )


@pytest.fixture
def runtime(settings, monkeypatch):
    team = settings.teams["1"]
    odoo = Mock(
        id="odoo-container-1",
        status="running",
        labels={settings.team_label: "1", settings.branch_label: "feature/x"},
    )
    odoo.name = get_resource_name("feature/x", "odoo", settings.prefix, "1")
    odoo.attrs = {
        "State": {"StartedAt": "first"},
        "NetworkSettings": {"Ports": {"8069/tcp": [{"HostPort": "50001"}]}},
    }
    odoo.exec_run.return_value = SimpleNamespace(
        exit_code=0, output=b'{"changed":true}'
    )
    client = Mock()
    second = Mock(
        id="second",
        status="running",
        labels={settings.team_label: "1", settings.branch_label: "second"},
    )
    second.attrs = {"State": {"StartedAt": "second"}}
    second.name = get_resource_name("second", "odoo", settings.prefix, "1")
    second.exec_run.return_value = odoo.exec_run.return_value
    client.containers.get.side_effect = lambda name: (
        second if name == second.name else odoo
    )
    monkeypatch.setattr(manager, "get_client", lambda: client)
    events = []
    monkeypatch.setattr(
        containers, "remove", lambda *args, **kwargs: events.append(("stop",))
    )

    def publish(client, settings, team, record, registry, upstream, domain=""):
        events.append(("publish", record["provider"], upstream))
        record["connector"] = "connector-" + record["id"]
        if record["provider"] == "ngrok":
            return "https://" + (domain or record["id"] + ".ngrok.app")
        return "https://demo.example.com"

    def stop(client, record, registry, **kwargs):
        events.append(("stop", record["provider"], kwargs))
        record.pop("connector", None)

    monkeypatch.setattr(cloudflare, "publish", publish)
    monkeypatch.setattr(cloudflare, "stop", stop)
    monkeypatch.setattr(ngrok, "publish", publish)
    monkeypatch.setattr(ngrok, "stop", stop)
    return SimpleNamespace(client=client, odoo=odoo, team=team, events=events)


def test_publish_targets_odoo_and_prepares_proxy_once(settings, runtime):
    local = get_env_base_url(settings, runtime.team, "feature/x", runtime.odoo)
    result = manager.publish(settings, runtime.team, "feature/x")
    assert result["status"] == "published"
    assert runtime.events == [
        ("publish", "cloudflare_quick", f"http://{runtime.odoo.name}:8069")
    ]
    assert get_env_base_url(settings, runtime.team, "feature/x", runtime.odoo) == local
    runtime.odoo.restart.assert_called_once_with(timeout=10)
    manager.sweep(lambda: settings, LockManager())
    runtime.odoo.exec_run.assert_called_once()
    assert "config" not in manager.status(settings, runtime.team, "feature/x")
    assert (store.root(settings) / "registry.json").stat().st_mode & 0o777 == 0o600


def test_pause_recreate_preserves_identity_but_delete_revokes(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    identity = next(iter(store.read(settings)["publications"].values()))["id"]
    manager.pause_environment(settings, runtime.team, "feature/x")
    assert manager.status(settings, runtime.team, "feature/x")["url"] is None
    assert manager.proxy_overrides(settings, runtime.team, "feature/x") == {
        "proxy_mode": "True"
    }
    runtime.odoo.id = "recreated-odoo"
    manager.sweep(lambda: settings, LockManager())
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "published"
    assert next(iter(store.read(settings)["publications"].values()))["id"] == identity
    assert runtime.odoo.restart.call_count == 2
    manager.pause_environment(settings, runtime.team, "feature/x", delete=True)
    assert store.read(settings)["publications"] == {}
    assert manager.proxy_overrides(settings, runtime.team, "feature/x") == {}
    runtime.events.clear()
    manager.sweep(lambda: settings, LockManager())
    assert runtime.events == []


def test_stopped_odoo_does_not_get_restarted_by_publication(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    runtime.odoo.status = "exited"
    runtime.odoo.restart.reset_mock()
    manager.sweep(lambda: settings, LockManager())
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "stopped"
    runtime.odoo.restart.assert_not_called()
    with pytest.raises(FlowError, match="Start the Odoo"):
        manager.publish(settings, runtime.team, "feature/x")


def test_switch_closes_all_old_connectors_before_any_new_one(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    manager.publish(settings, runtime.team, "second")
    switched = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="secret")
    )
    assert manager.status(switched, runtime.team, "feature/x")["url"] is None
    runtime.events.clear()
    manager.sweep(lambda: switched, LockManager())
    manager.sweep(lambda: switched, LockManager())
    assert [e[:2] for e in runtime.events[:3]] == [
        ("stop", "cloudflare_quick"),
        ("stop", "cloudflare_quick"),
        ("publish", "ngrok"),
    ]
    disabled = replace(switched, tunnel=TunnelSettings())
    manager.sweep(lambda: disabled, LockManager())
    assert all(
        not r.get("connector") for r in store.read(settings)["publications"].values()
    )
    assert manager.status(disabled, runtime.team, "second")["status"] == "disabled"


def test_busy_environment_is_not_reconciled(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    runtime.events.clear()
    locks = LockManager()
    locks.acquire_env("feature/x", "1", operation="recreate")
    try:
        manager.sweep(lambda: settings, locks)
    finally:
        locks.release_env("feature/x", "1")
    assert runtime.events == []


def test_secret_errors_are_redacted_and_delete_is_durable(
    settings, runtime, monkeypatch
):
    settings = replace(
        settings,
        tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="secret-token"),
    )
    manager.publish(settings, runtime.team, "feature/x")
    monkeypatch.setattr(
        ngrok, "stop", Mock(side_effect=FlowError("Rejected secret-token"))
    )
    result = manager.unpublish(settings, runtime.team, "feature/x")
    assert result["status"] == "error"
    assert "secret-token" not in json.dumps(result)
    record = next(iter(store.read(settings)["publications"].values()))
    assert record["desired"] is False
    assert record["retry_at"] > 0


def test_worker_mode_refused_before_opening_public_route(settings, runtime):
    runtime.odoo.exec_run.return_value.output = b'{"workers":true}'
    result = manager.publish(settings, runtime.team, "feature/x")
    assert result["status"] == "error" and "workers = 0" in result["error"]
    assert runtime.events == []
    runtime.odoo.restart.assert_not_called()


def test_slug_alias_cannot_publish_another_environment(settings, runtime):
    with pytest.raises(NotFoundError):
        manager.publish(settings, runtime.team, "feature-x")
    assert runtime.events == []


def test_container_team_is_checked(settings, runtime):
    runtime.odoo.labels = {settings.team_label: "another-team"}
    with pytest.raises(NotFoundError):
        manager.publish(settings, runtime.team, "feature/x")


def test_reusing_default_ngrok_domain_is_refused(settings, runtime):
    settings = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok", ngrok_authtoken="secret", ngrok_domain="demo.ngrok.app"
        ),
    )
    manager.publish(settings, runtime.team, "feature/x")
    with pytest.raises(ConflictError, match="already assigned"):
        manager.publish(settings, runtime.team, "second")
    assert (
        manager.publish(settings, runtime.team, "second", "second.ngrok.app")["status"]
        == "published"
    )


@pytest.mark.parametrize(
    "hostname",
    [
        "http://evil.example",
        "demo.example/a",
        "*.example.com",
        "a.example:443",
        "a.example\r\nInjected: x",
    ],
)
def test_publication_rejects_non_hostnames(settings, runtime, hostname):
    with pytest.raises(FlowError):
        manager.publish(settings, runtime.team, "feature/x", hostname)
    assert runtime.events == []


@pytest.mark.parametrize(
    "section,match",
    [
        ({"provider": "invalid"}, "provider"),
        ({"provider": "ngrok"}, "ngrok_authtoken"),
        ({"provider": "cloudflare"}, "cloudflare_api_token"),
        ({"ngrok_domain": "https://foo.example"}, "domain"),
        ({"provider": 42}, "string"),
        ([], "table"),
    ],
)
def test_invalid_settings(section, match):
    with pytest.raises(ValueError, match=match):
        Settings.from_raw({"tunnel": section, "team": {"1": {}}}, "oduflow.toml")


def test_quick_settings_need_no_credentials():
    settings = Settings.from_raw(
        {"tunnel": {"provider": "cloudflare_quick"}, "team": {"1": {}}}, "oduflow.toml"
    )
    assert settings.tunnel.provider == "cloudflare_quick"
    assert "secret-value" not in repr(
        TunnelSettings(
            ngrok_authtoken="secret-value", cloudflare_api_token="secret-value"
        )
    )


def test_provider_and_credentials_apply_live_but_are_masked(settings):
    raw = {
        "tunnel": {
            "provider": "ngrok",
            "ngrok_authtoken": "private-ngrok",
            "cloudflare_api_token": "private-cloudflare",
        }
    }
    masked = json.dumps(config_store.mask_raw(raw))
    assert "private-ngrok" not in masked and "private-cloudflare" not in masked
    overlaid, changes = config_store.live_overlay({}, raw, settings)
    assert changes
    live = Settings.from_raw({**overlaid, "team": {"1": {}}}, "oduflow.toml")
    assert live.tunnel.provider == "ngrok"
    assert live.tunnel.ngrok_authtoken == "private-ngrok"


def test_corrupt_registry_is_not_overwritten(settings):
    path = store.root(settings) / "registry.json"
    path.parent.mkdir()
    path.write_text("broken")
    with pytest.raises(FlowError):
        with store.Registry(settings):
            pass
    assert path.read_text() == "broken"


def _record(settings, registry, **overrides):
    record = {
        "id": "a" * 32,
        "team_id": "1",
        "env_name": "feature_under/score",
        "provider": settings.tunnel.provider,
        "config": manager._config(settings),
        "desired": True,
        **overrides,
    }
    registry.publications[store.key("1", record["env_name"])] = record
    return record


def test_ngrok_loopback_transport_parses_chunked_and_avoids_shell_injection():
    container = Mock()
    container.exec_run.return_value = SimpleNamespace(
        exit_code=0,
        output=b"HTTP/1.1 200 OK\r\nTransfer-Encoding: chunked\r\n\r\n2\r\n{}\r\n0\r\n\r\n",
    )
    malicious = "$(touch /tmp/never); `id`"
    assert containers.ngrok_request(
        container, "POST", "/api/endpoints", {"name": malicious}
    ) == (200, {})
    args = container.exec_run.call_args.args[0]
    assert malicious not in args[2]
    assert malicious in args[-1]
    assert "127.0.0.1 4040" in args[2]


def test_connector_has_no_host_ports_or_host_mounts(settings, monkeypatch):
    client = Mock()
    client.containers.get.side_effect = docker.errors.NotFound("missing")
    containers.ensure(
        client,
        settings,
        settings.teams["1"],
        "instance",
        "connector",
        "ngrok/image",
        ["start"],
        "private-token",
    )
    kwargs = client.containers.create.call_args.kwargs
    assert "ports" not in kwargs and "network_mode" not in kwargs
    assert kwargs["network"] == get_team_network_name("1", settings.prefix)
    assert "volumes" not in kwargs
    archive = client.containers.create.return_value.put_archive.call_args.args[1]
    with tarfile.open(fileobj=io.BytesIO(archive)) as tar:
        entry = tar.getmember("run/oduflow/config")
        assert entry.mode == 0o600
        assert tar.extractfile(entry).read() == b"private-token"
    assert "private-token" not in str(kwargs)


def test_ngrok_multiple_endpoints_use_one_agent_without_exposing_its_api(
    settings, monkeypatch
):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    ensure = Mock(return_value=Mock())
    monkeypatch.setattr(containers, "ensure", ensure)
    api = Mock(
        side_effect=[
            FlowError("not listening yet"),
            (404, {}),
            (201, {"url": "https://one.ngrok.app"}),
            (404, {}),
            (201, {"url": "https://two.ngrok.app"}),
        ]
    )
    monkeypatch.setattr(containers, "ngrok_request", api)
    with store.Registry(settings) as registry:
        for name in ("one", "two"):
            record = _record(
                settings, registry, id=name, env_name=name, hostname=f"{name}.ngrok.app"
            )
            assert (
                ngrok.publish(
                    Mock(),
                    settings,
                    settings.teams["1"],
                    record,
                    registry,
                    f"http://odoo-{name}:8069",
                    f"{name}.ngrok.app",
                )
                == f"https://{name}.ngrok.app"
            )
        assert ensure.call_args_list[0].args[4] == ensure.call_args_list[1].args[4]
        config = yaml.safe_load(ensure.call_args.args[-1])
        assert config["agent"]["web_addr"] == "127.0.0.1:4040"
        posts = [call.args[3] for call in api.call_args_list if call.args[1] == "POST"]
        assert [p["upstream"]["url"] for p in posts] == [
            "http://odoo-one:8069",
            "http://odoo-two:8069",
        ]


def test_ngrok_revoke_removes_agent_when_api_fails(settings, monkeypatch):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    with store.Registry(settings) as registry:
        first = _record(settings, registry, connector="agent", env_name="one")
        second = _record(settings, registry, connector="agent", env_name="two")
        agent = Mock(
            status="running", labels={containers.INSTANCE: registry.data["instance"]}
        )
        monkeypatch.setattr(containers, "get", lambda *args: agent)
        monkeypatch.setattr(
            containers, "ngrok_request", Mock(side_effect=FlowError("API unavailable"))
        )
        remove = Mock()
        monkeypatch.setattr(containers, "remove", remove)
        ngrok.stop(Mock(), first, registry)
        assert remove.called
        assert not first.get("connector") and not second.get("connector")
        assert second["desired"] and second["status"] == "starting"


def _managed(settings):
    return replace(
        settings,
        tunnel=TunnelSettings(
            provider="cloudflare",
            cloudflare_api_token="token",
            cloudflare_account_id="a" * 32,
            cloudflare_zone_id="b" * 32,
            cloudflare_domain="demo.example.com",
        ),
    )


def test_managed_cloudflare_creates_specific_odoo_route_and_owned_dns(
    settings, monkeypatch
):
    settings = _managed(settings)
    requests = Mock(
        side_effect=[
            [],
            {"id": "tunnel-id"},
            {},
            [],
            {"id": "dns-id"},
            "connector-token",
        ]
    )
    monkeypatch.setattr(cloudflare, "request", requests)
    connector = Mock(
        id="connector-id",
        status="running",
        attrs={"State": {"StartedAt": "2026-10-19T12:00:00Z"}},
    )
    connector.logs.return_value = b"Registered tunnel connection"
    ensure = Mock(return_value=connector)
    monkeypatch.setattr(containers, "ensure", ensure)
    with store.Registry(settings) as registry:
        record = _record(settings, registry)
        url = cloudflare.publish(
            Mock(), settings, settings.teams["1"], record, registry, "http://odoo:8069"
        )
        assert url == "https://feature-under-score-aaaaaaaa.demo.example.com"
        route = requests.call_args_list[2].kwargs["json"]["config"]["ingress"]
        assert route == [
            {
                "hostname": url[8:],
                "service": "http://odoo:8069",
                "originRequest": {"httpHostHeader": url[8:]},
            },
            {"service": "http_status:404"},
        ]
        dns = requests.call_args_list[4].kwargs["json"]
        assert dns["comment"] == f"oduflow:{registry.data['instance']}:{record['id']}"
        assert dns["content"] == "tunnel-id.cfargotunnel.com"
        assert "connector-token" not in str(ensure.call_args.args[6])
        assert ensure.call_args.args[-1] == "connector-token"


def test_cloudflare_revoke_recovers_lost_create_response_and_preserves_foreign_dns(
    settings, monkeypatch
):
    settings = _managed(settings)
    events = []
    monkeypatch.setattr(
        containers, "remove", lambda *args: events.append("connector-removed")
    )
    with store.Registry(settings) as registry:
        record = _record(
            settings,
            registry,
            connector="cf-agent",
            remote={"tunnel_name": "owned-name", "hostname": "demo.example.com"},
        )
        comment = f"oduflow:{registry.data['instance']}:{record['id']}"

        def request(config, method, path, **kwargs):
            events.append((method, path))
            if method == "DELETE" and path.endswith("/tunnel-id"):
                assert kwargs["params"] == {"cascade": "true"}
            if method == "GET" and path.endswith("cfd_tunnel"):
                return [{"id": "tunnel-id", "name": "owned-name"}]
            if method == "GET":
                return [
                    {
                        "id": "ours",
                        "comment": comment,
                        "content": "tunnel-id.cfargotunnel.com",
                    },
                    {
                        "id": "foreign",
                        "comment": "operator",
                        "content": "other.example.com",
                    },
                ]
            return None

        monkeypatch.setattr(cloudflare, "request", request)
        cloudflare.stop(Mock(), record, registry, delete=True)
        assert events == ["connector-removed"]
        cloudflare.cleanup(registry.data["cleanup"][record["id"]], registry)
        assert events[0] == "connector-removed"
        deletes = [e[1] for e in events[1:] if e[0] == "DELETE"]
        assert len(deletes) == 2
        assert deletes[0].endswith("/ours") and deletes[1].endswith("/tunnel-id")
        assert "remote" not in record


def test_cloudflare_error_does_not_echo_token_or_remote_body(monkeypatch):
    monkeypatch.setattr(
        httpx,
        "request",
        lambda *a, **k: httpx.Response(
            403, json={"success": False, "errors": [{"message": "private-token"}]}
        ),
    )
    with pytest.raises(FlowError) as exc:
        cloudflare.request(
            {"cloudflare_api_token": "private-token"}, "GET", "/accounts/test"
        )
    assert "private-token" not in str(exc.value)


def test_quick_url_read_is_limited_to_current_container_start(settings, monkeypatch):
    connector = Mock(
        id="connector-id",
        status="running",
        attrs={"State": {"StartedAt": "2026-10-19T12:00:00.123456789Z"}},
    )
    connector.logs.return_value = (
        b"https://new-url.trycloudflare.com\nRegistered tunnel connection"
    )
    ensure = Mock(return_value=connector)
    monkeypatch.setattr(containers, "ensure", ensure)
    with store.Registry(settings) as registry:
        record = _record(settings, registry)
        assert (
            cloudflare.publish(
                Mock(),
                settings,
                settings.teams["1"],
                record,
                registry,
                "http://odoo:8069",
            )
            == "https://new-url.trycloudflare.com"
        )
        assert "--http-host-header" in ensure.call_args.args[6]
        assert connector.logs.call_args.kwargs["since"] > 0
        connector.logs.return_value = b""
        assert cloudflare._connection(connector, record) == (
            True,
            "https://new-url.trycloudflare.com",
        )
        connector.attrs["State"]["StartedAt"] = "2026-10-19T12:05:00Z"
        assert cloudflare._connection(connector, record) == (False, "")


def test_ngrok_entrypoint_materializes_symlinks_without_changing_account_contents(
    tmp_path,
):
    """Regression for Docker 29 refusing exec on the official Nix-built image."""
    import subprocess

    etc = tmp_path / "etc"
    etc.mkdir()
    for name in ("passwd", "group"):
        source = tmp_path / name
        source.write_text("original-" + name)
        (etc / name).symlink_to(source)
    script = (
        ngrok.ENTRYPOINT[2]
        .replace("/etc/", str(etc) + "/")
        .replace('exec ngrok "$@"', "true")
    )
    subprocess.run(["sh", "-ec", script], check=True)
    for name in ("passwd", "group"):
        assert not (etc / name).is_symlink()
        assert (etc / name).read_text() == "original-" + name


def test_switch_to_fixed_ngrok_domain_keeps_one_owner(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    manager.publish(settings, runtime.team, "second")
    switched = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok", ngrok_authtoken="secret", ngrok_domain="test.ngrok.app"
        ),
    )
    runtime.events.clear()
    locks = LockManager()
    for _ in range(3):
        manager.sweep(lambda: switched, locks)
    owners = {e[2] for e in runtime.events if e[0] == "publish"}
    assert len(owners) == 1
    records = store.read(switched)["publications"].values()
    owner = next(r for r in records if r["status"] == "published")
    assert any(r["status"] == "error" for r in records)
    runtime.client.containers.get(
        get_resource_name(owner["env_name"], "odoo", settings.prefix, "1")
    ).status = "exited"
    runtime.events.clear()
    with store.Registry(switched) as registry:
        for record in registry.publications.values():
            record["retry_at"] = 0
    manager.sweep(lambda: switched, locks)
    assert not any(e[0] == "publish" for e in runtime.events)


def test_managed_domain_change_rejects_out_of_scope_hostname(settings, runtime):
    settings = _managed(settings)
    manager.publish(settings, runtime.team, "feature/x", "app.demo.example.com")
    narrowed = replace(
        settings,
        tunnel=replace(settings.tunnel, cloudflare_domain="test.demo.example.com"),
    )
    runtime.events.clear()
    manager.sweep(lambda: narrowed, LockManager())
    assert [event[0] for event in runtime.events] == ["stop"]
    result = manager.status(narrowed, runtime.team, "feature/x")
    assert result["status"] == "error" and "domain" in result["error"]
    assert not result["url"]


def test_disable_is_pending_while_busy_and_preserves_hostname(settings, runtime):
    settings = _managed(settings)
    hostname = "app.demo.example.com"
    manager.publish(settings, runtime.team, "feature/x", hostname)
    disabled = replace(settings, tunnel=TunnelSettings())
    locks = LockManager()
    with locks.env_lock("feature/x", "1"):
        manager.sweep(lambda: disabled, locks)
        assert (
            manager.status(disabled, runtime.team, "feature/x")["status"] == "stopping"
        )
    manager.sweep(lambda: disabled, locks)
    assert manager.status(disabled, runtime.team, "feature/x")["status"] == "disabled"
    manager.sweep(lambda: settings, locks)
    result = manager.status(settings, runtime.team, "feature/x")
    assert result["status"] == "published" and result["hostname"] == hostname


def test_in_place_worker_change_closes_public_route(settings, runtime):
    runtime.odoo.attrs["State"] = {"StartedAt": "first"}
    manager.publish(settings, runtime.team, "feature/x")
    runtime.odoo.attrs["State"]["StartedAt"] = "second"
    runtime.odoo.exec_run.return_value.output = b'{"workers":true}'
    runtime.events.clear()
    manager.sweep(lambda: settings, LockManager())
    assert [event[0] for event in runtime.events] == ["stop"]
    result = manager.status(settings, runtime.team, "feature/x")
    assert result["status"] == "error" and result["url"] is None


def test_stop_environment_suspends_publication_before_stopping_odoo(
    settings, runtime, monkeypatch
):
    from oduflow.docker_ops import env_ops

    monkeypatch.setattr(env_ops, "get_client", lambda: runtime.client)
    monkeypatch.setattr(env_ops, "is_protected", lambda *args: False)
    manager.publish(settings, runtime.team, "feature/x")
    runtime.odoo.stop.side_effect = lambda: runtime.events.append(("stop-odoo",))
    env_ops.stop_environment(settings, runtime.team, "feature/x")
    assert [event[0] for event in runtime.events] == ["publish", "stop", "stop-odoo"]
    assert manager.status(settings, runtime.team, "feature/x")["enabled"]


def test_shutdown_skips_remaining_work_and_removes_connectors(
    settings, runtime, monkeypatch
):
    from threading import Event

    manager.publish(settings, runtime.team, "feature/x")
    manager.publish(settings, runtime.team, "second")
    runtime.events.clear()
    started = Event()
    release = Event()

    def blocking_publish(*args):
        runtime.events.append(("publish",))
        started.set()
        assert release.wait(5)
        return "https://demo.example.com"

    monkeypatch.setattr(cloudflare, "publish", blocking_publish)
    worker = manager.Worker(lambda: settings, LockManager())
    worker.start()
    try:
        assert started.wait(5)
    finally:
        try:
            worker.stop()
            assert not release.is_set()
            assert [event[0] for event in runtime.events] == ["publish", "stop", "stop"]
        finally:
            release.set()
            worker.thread.join(2)
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "stopped"


def test_root_writes_use_data_directory_owner(settings, runtime, monkeypatch, tmp_path):
    import os

    owner = tmp_path.stat()
    changed = set()
    original_fstat = os.fstat

    def chown(fd, uid, gid):
        assert (uid, gid) == (owner.st_uid, owner.st_gid)
        changed.add(original_fstat(fd).st_ino)

    monkeypatch.setattr(os, "geteuid", lambda: 0)
    monkeypatch.setattr(
        os, "fstat", lambda fd: SimpleNamespace(st_uid=owner.st_uid + 1)
    )
    monkeypatch.setattr(os, "fchown", chown)
    manager.publish(settings, runtime.team, "feature/x")
    assert store.root(settings).stat().st_ino in changed
    assert (store.root(settings) / "registry.json").stat().st_ino in changed
    path = store.root(settings) / "registry.json"
    before = path.stat().st_ino
    manager.pause_environment(settings, runtime.team, "unrelated")
    assert path.stat().st_ino == before


def test_delete_closes_local_connector_before_offline_dns_cleanup(
    settings, runtime, monkeypatch
):
    settings = _managed(settings)
    manager.publish(settings, runtime.team, "feature/x")
    key = store.key("1", "feature/x")
    with store.Registry(settings) as registry:
        registry.publications[key]["remote"] = {"tunnel_id": "managed"}

    monkeypatch.setattr(cloudflare, "stop", _cloudflare_stop)
    monkeypatch.setattr(containers, "remove", Mock())
    offline = Mock(side_effect=FlowError("offline"))
    monkeypatch.setattr(cloudflare, "request", offline)
    manager.pause_environment(settings, runtime.team, "feature/x", delete=True)
    assert not store.read(settings)["publications"]
    assert store.read(settings)["cleanup"]
    manager.sweep(lambda: settings, LockManager())
    manager.sweep(lambda: settings, LockManager())
    offline.assert_called_once()
    manager.pause_environment(settings, runtime.team, "feature/x", delete=True)
    assert not manager.proxy_overrides(settings, runtime.team, "feature/x")


def test_long_names_use_the_docker_dns_alias(settings, runtime):
    env = "a" * 70
    runtime.odoo.labels[settings.branch_label] = env
    runtime.odoo.name = get_resource_name(env, "odoo", settings.prefix, "1")
    runtime.odoo.id = "abcd" * 16
    network = get_team_network_name("1", settings.prefix)
    runtime.odoo.attrs["NetworkSettings"]["Networks"] = {
        network: {"DNSNames": [runtime.odoo.name, runtime.odoo.id[:12]]}
    }
    manager.publish(settings, runtime.team, env)
    assert runtime.events[-1][-1] == "http://abcdabcdabcd:8069"


def test_healthy_sweep_leaves_operator_lock_free(settings, runtime):
    manager.publish(settings, runtime.team, "feature/x")
    with store.Registry(settings) as registry:
        record = registry.publications[store.key("1", "feature/x")]
        record["connector_run"] = "connector:now"
    connector = Mock(
        id="connector", status="running", attrs={"State": {"StartedAt": "now"}}
    )
    runtime.client.containers.get.side_effect = lambda name: (
        runtime.odoo if name == runtime.odoo.name else connector
    )
    locks = Mock()
    manager.sweep(lambda: settings, locks)
    locks.acquire_env.assert_not_called()


def test_lifespan_preserves_app_state_and_stops_before_exit(settings, monkeypatch):
    import asyncio
    from contextlib import asynccontextmanager

    from starlette.applications import Starlette

    events = []

    @asynccontextmanager
    async def lifespan(app):
        yield {"session": "active"}
        events.append("exit")

    app = Starlette(lifespan=lifespan)
    worker = manager.Worker(lambda: settings, LockManager())
    monkeypatch.setattr(worker, "start", lambda: events.append("start"))
    monkeypatch.setattr(worker, "stop", lambda: events.append("stop"))
    worker.install(app)

    async def run():
        async with app.router.lifespan_context(app) as state:
            assert state == {"session": "active"}

    asyncio.run(run())
    assert events == ["start", "stop", "exit"]


def test_only_last_server_closes_public_links(settings, runtime, monkeypatch):
    from threading import Event

    manager.publish(settings, runtime.team, "feature/x")
    first, second = [manager.Worker(lambda: settings, LockManager()) for _ in range(2)]
    ready = Event()

    def wait(worker, settings):
        ready.set()
        worker.stop_event.wait(5)

    monkeypatch.setattr(manager.Worker, "_lead", wait)
    for worker in (first, second):
        ready.clear()
        worker.start()
        assert ready.wait(2)
    try:
        first.stop()
        assert (
            manager.status(settings, runtime.team, "feature/x")["status"] == "published"
        )
    finally:
        second.stop()
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "stopped"


def test_sibling_worker_uses_live_team_and_provider(settings, runtime, tmp_path):
    path = tmp_path / "oduflow.toml"
    path.write_text('[team.1]\n[tunnel]\nprovider = "cloudflare_quick"\n')
    manager.publish(settings, runtime.team, "feature/x")
    stale = replace(settings, toml_path=str(path), teams={})
    manager.sweep(lambda: stale, LockManager())
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "published"
    path.write_text('[team.1]\n[tunnel]\nprovider = "none"\n')
    manager.sweep(lambda: stale, LockManager())
    runtime.events.clear()
    manager.sweep(lambda: stale, LockManager())
    assert runtime.events == []
    with pytest.raises(FlowError, match="Select a tunnel provider"):
        manager.publish(stale, runtime.team, "feature/x")
    assert not store.read(stale)["publications"][store.key("1", "feature/x")].get(
        "connector"
    )


def test_tunnel_domains_are_canonical():
    settings = Settings.from_raw(
        {
            "team": {"1": {}},
            "tunnel": {
                "cloudflare_domain": "Example.COM.",
                "ngrok_domain": "Foo.NGROK.app.",
            },
        },
        "",
    )
    assert settings.tunnel.cloudflare_domain == "example.com"
    assert settings.tunnel.ngrok_domain == "foo.ngrok.app"


def test_tunnel_and_route_hostname_ownership_is_reciprocal(settings, runtime):
    from oduflow.domains import assert_public_hostname_free

    settings = _managed(settings)
    settings.teams["2"] = TeamSettings(
        team_id="2",
        hostname="dash.demo.example.com",
        base_domain="other.demo.example.com",
    )
    for host in ("dash.demo.example.com", "x.other.demo.example.com"):
        result = manager.publish(settings, runtime.team, "feature/x", host)
        assert result["status"] == "error" and "team '2'" in result["error"]
    assert not any(e[0] == "publish" for e in runtime.events)
    hostname = "approved.demo.example.com"
    assert (
        manager.publish(settings, runtime.team, "feature/x", hostname)["status"]
        == "published"
    )
    with pytest.raises(ConflictError, match="tunnel"):
        assert_public_hostname_free(
            settings, hostname, own_team="1", exclude_env="feature/x"
        )


def test_paused_ngrok_retains_assigned_domain(settings, runtime, monkeypatch):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    result = manager.publish(settings, runtime.team, "feature/x")
    host = result["url"].removeprefix("https://")
    manager.pause_environment(settings, runtime.team, "feature/x")
    with pytest.raises(ConflictError, match="already assigned"):
        manager.publish(settings, runtime.team, "second", host)

    def assigned(client, settings, team, record, registry, upstream, domain=""):
        record["connector"] = "unexpected"
        return result["url"]

    monkeypatch.setattr(ngrok, "publish", assigned)
    assert manager.publish(settings, runtime.team, "second")["status"] == "error"
    assert runtime.events[-1][:2] == ("stop", "ngrok")


def test_cleanup_failure_does_not_block_quick_tunnel(settings, runtime, monkeypatch):
    managed = _managed(settings)
    manager.publish(managed, runtime.team, "feature/x")
    key = store.key("1", "feature/x")
    with store.Registry(settings) as registry:
        record = registry.publications[key]
        old_id = record["id"]
        record["remote"] = {"tunnel_id": "managed", "hostname": record["reserved_host"]}
    monkeypatch.setattr(cloudflare, "stop", _cloudflare_stop)
    offline = Mock(side_effect=FlowError("unauthorized"))
    monkeypatch.setattr(cloudflare, "request", offline)
    for _ in range(2):
        manager.sweep(lambda: settings, LockManager())
    offline.assert_called_once()
    data = store.read(settings)
    assert data["publications"][key]["id"] != old_id
    assert old_id in data["cleanup"]
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "published"
    manager.pause_environment(settings, runtime.team, "feature/x", delete=True)
    assert manager.publish(settings, runtime.team, "feature/x")["status"] == "published"


def test_slow_provider_does_not_block_other_link(settings, runtime, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    manager.publish(settings, runtime.team, "second")
    started, release = Event(), Event()
    publish = cloudflare.publish

    def slow(*args):
        started.set()
        assert release.wait(5)
        return publish(*args)

    monkeypatch.setattr(cloudflare, "publish", slow)
    with ThreadPoolExecutor(2) as pool:
        future = pool.submit(manager.publish, settings, runtime.team, "feature/x")
        try:
            assert started.wait(3)
            revoked = pool.submit(manager.unpublish, settings, runtime.team, "second")
            assert revoked.result(timeout=2)["status"] == "disabled"
        finally:
            release.set()
        assert future.result()["status"] == "published"
    assert set(store.read(settings)["publications"]) == {store.key("1", "feature/x")}


def test_recreate_interrupted_config_upload(settings):
    client = Mock()
    interrupted = client.containers.get.return_value
    interrupted.status = "created"
    interrupted.labels = {
        containers.INSTANCE: "instance",
        containers.FINGERPRINT: containers.fingerprint(
            ["image", ["run"], "token", None]
        ),
    }
    result = containers.ensure(
        client,
        settings,
        settings.teams["1"],
        "instance",
        "connector",
        "image",
        ["run"],
        "token",
    )
    interrupted.remove.assert_called_once_with(force=True)
    interrupted.start.assert_not_called()
    result.put_archive.assert_called_once()
    result.start.assert_called_once()


def test_ngrok_retries_session_startup(settings, monkeypatch):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    monkeypatch.setattr(containers, "ensure", Mock())
    api = Mock(
        side_effect=[(404, {}), (503, {}), (201, {"url": "https://demo.ngrok.app"})]
    )
    monkeypatch.setattr(containers, "ngrok_request", api)
    with store.Registry(settings) as registry:
        record = _record(settings, registry)
        assert (
            ngrok.publish(
                Mock(),
                settings,
                settings.teams["1"],
                record,
                registry,
                "http://odoo:8069",
                "demo.ngrok.app",
            )
            == "https://demo.ngrok.app"
        )
    assert [c.args[1] for c in api.call_args_list] == ["GET", "POST", "POST"]


@pytest.mark.parametrize("during_eof", [False, True])
def test_stdio_sigterm_runs_teardown(settings, runtime, during_eof):
    import os
    import select
    import subprocess
    import sys
    from pathlib import Path

    manager.publish(settings, runtime.team, "feature/x")
    manager.publish(settings, runtime.team, "second")
    # Keep real FastMCP and its stdin reader. Only fake unrelated background
    # services and Docker, using the test registry as proof of teardown.
    script = """
import sys
from unittest.mock import Mock
from oduflow import backup_scheduler, server, wal_monitor
from oduflow.tunnels import manager
from oduflow.settings import Settings

server._no_telemetry = True
server._get_settings = lambda: Settings(base_data_dir=sys.argv[1])
server._warn_local_path_security = Mock()
server.reaper.start_reaper = server.branding.start_grace_renewal = Mock()
backup_scheduler.start_backup_scheduler = wal_monitor.start_monitor = Mock()
manager.sweep = manager.get_client = Mock()
manager.containers.remove = Mock()
if sys.argv[2] == "eof":
    import signal
    manager.containers.remove.side_effect = lambda *a, **kw: signal.raise_signal(signal.SIGTERM)
server._start_stdio()
"""
    init = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "initialize",
        "params": {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        },
    }
    with subprocess.Popen(
        [
            sys.executable,
            "-c",
            script,
            settings.base_data_dir,
            "eof" if during_eof else "open",
            "--no-telemetry",
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        env={
            **os.environ,
            "PYTHONPATH": str(Path(manager.__file__).resolve().parents[2]),
        },
    ) as child:
        try:
            child.stdin.write((json.dumps(init) + "\n").encode())
            child.stdin.flush()
            assert select.select([child.stdout], [], [], 30)[0]
            assert "result" in json.loads(child.stdout.readline())
            if during_eof:
                child.stdin.close()
                assert child.wait(timeout=5) == 0
            else:
                child.terminate()
                assert child.wait(timeout=4) == 143
        finally:
            if child.poll() is None:
                child.kill()
    assert manager.status(settings, runtime.team, "second")["status"] == "stopped"
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "stopped"


def test_ngrok_discovery_never_connects_odoo_before_reservation(
    settings, runtime, monkeypatch
):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    monkeypatch.setattr(
        manager, "build_name_index", Mock(side_effect=OSError("unavailable"))
    )
    result = manager.publish(settings, runtime.team, "feature/x")
    assert result["status"] == "error"
    assert [event[:2] for event in runtime.events] == [
        ("publish", "ngrok"),
        ("stop", "ngrok"),
    ]
    assert runtime.events[0][2] == "http://127.0.0.1:1"
    assert not store.read(settings)["publications"][store.key("1", "feature/x")].get(
        "connector"
    )


def test_removing_ngrok_default_rediscovers_address(settings, runtime):
    fixed = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok",
            ngrok_authtoken="token",
            ngrok_domain="previous.example.com",
        ),
    )
    manager.publish(fixed, runtime.team, "feature/x")
    dynamic = replace(fixed, tunnel=replace(fixed.tunnel, ngrok_domain=""))
    manager.sweep(lambda: dynamic, LockManager())
    assert runtime.events[-2][2] == "http://127.0.0.1:1"
    assert (
        manager.status(dynamic, runtime.team, "feature/x")["url"]
        != "https://previous.example.com"
    )


def test_rejected_cross_team_name_cannot_block_true_owner(settings, runtime):
    settings = _managed(settings)
    owner = TeamSettings(
        team_id="2",
        hostname="dash.demo.example.com",
        base_domain="other.demo.example.com",
    )
    settings.teams["2"] = owner
    hostname = "x.other.demo.example.com"
    assert (
        manager.publish(settings, runtime.team, "feature/x", hostname)["status"]
        == "error"
    )
    runtime.odoo.labels[settings.team_label] = "2"
    assert (
        manager.publish(settings, owner, "feature/x", hostname)["status"] == "published"
    )


def test_pending_team_removal_keeps_running_publication(settings, runtime, tmp_path):
    path = tmp_path / "oduflow.toml"
    path.write_text('[team.2]\n[tunnel]\nprovider = "cloudflare_quick"\n')
    manager.publish(settings, runtime.team, "feature/x")
    running = replace(settings, toml_path=str(path), tunnel=TunnelSettings())
    manager.sweep(lambda: running, LockManager())
    result = manager.status(running, runtime.team, "feature/x")
    assert result["provider"] == "cloudflare_quick"
    assert result["url"] and result["status"] == "published"


def test_ngrok_real_endpoint_is_created_only_under_reserved_name(
    settings, runtime, monkeypatch
):
    settings = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="token")
    )
    monkeypatch.setattr(ngrok, "publish", _ngrok_publish)
    monkeypatch.setattr(containers, "ensure", Mock())
    posts = []
    url = "https://assigned.ngrok.app"

    def request(container, method, path, body=None):
        if method == "GET":
            if not posts:
                return 404, {}
            return 200, posts[-1]
        if method == "DELETE":
            return 204, {}
        posts.append(body)
        if len(posts) == 1:
            assert body["upstream"]["url"] == "http://127.0.0.1:1"
            assert "url" not in body
        else:
            assert body["url"] == url
            record = store.read(settings)["publications"][store.key("1", "feature/x")]
            assert record["reserved_host"] == "assigned.ngrok.app"
            assert body["upstream"]["url"] == f"http://{runtime.odoo.name}:8069"
        return 201, {"url": url}

    monkeypatch.setattr(containers, "ngrok_request", request)
    assert manager.publish(settings, runtime.team, "feature/x")["url"] == url
    assert len(posts) == 2


def test_ngrok_rediscovery_on_account_change(settings, runtime):
    first = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="a")
    )
    manager.publish(first, runtime.team, "feature/x")
    second = replace(first, tunnel=replace(first.tunnel, ngrok_authtoken="b"))
    runtime.events.clear()
    manager.sweep(lambda: second, LockManager())
    assert runtime.events[1][2] == "http://127.0.0.1:1"


def test_shutdown_during_request_pull_cannot_start_connector(
    settings, runtime, monkeypatch
):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    started, release = Event(), Event()

    def pull(image):
        started.set()
        assert release.wait(5)

    runtime.client.images.get.side_effect = docker.errors.ImageNotFound("missing")
    runtime.client.images.pull.side_effect = pull
    runtime.client.containers.get.side_effect = lambda name: (
        runtime.odoo if name == runtime.odoo.name else None
    )
    monkeypatch.setattr(cloudflare, "publish", _cloudflare_publish)
    monkeypatch.setattr(manager, "sweep", Mock())
    worker = manager.Worker(lambda: settings, LockManager())
    worker.start()
    with ThreadPoolExecutor(1) as pool:
        future = pool.submit(manager.publish, settings, runtime.team, "feature/x")
        try:
            assert started.wait(3)
            worker.stop()
        finally:
            release.set()
        try:
            future.result()
        except FlowError as exc:
            assert "changed during reconciliation" in str(exc)
    runtime.client.containers.create.return_value.start.assert_not_called()
    assert not manager.status(settings, runtime.team, "feature/x")["url"]


def test_shutdown_uses_fresh_record_after_docker_removal(
    settings, runtime, monkeypatch
):
    manager.publish(settings, runtime.team, "feature/x")

    def remove(*args, **kwargs):
        with store.Registry(settings) as registry:
            registry.publications[store.key("1", "feature/x")]["failures"] = 1

    monkeypatch.setattr(containers, "remove", remove)
    monkeypatch.setattr(manager, "sweep", Mock())
    worker = manager.Worker(lambda: settings, LockManager())
    worker.start()
    worker.stop()
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "stopped"


@pytest.mark.parametrize("delete", [False, True])
def test_alias_revokes_even_legacy_publications(settings, runtime, delete):
    result = manager.publish(settings, runtime.team, "feature/x")
    path = store.root(settings) / "registry.json"
    old = json.loads(path.read_text())
    old["publications"]['["1","feature/x"]'] = old["publications"].pop(
        store.key("1", "feature/x")
    )
    path.write_text(json.dumps(old))
    assert manager.status(settings, runtime.team, "feature-x")["url"] == result["url"]
    runtime.events.clear()
    if delete:
        manager.pause_environment(settings, runtime.team, "feature-x", delete=True)
    else:
        manager.unpublish(settings, runtime.team, "feature-x")
    assert [event[0] for event in runtime.events] == ["stop"]
    assert store.read(settings)["publications"] == {}


@pytest.mark.parametrize("explicit", [True, False])
def test_ngrok_image_rotation_preserves_paused_hostname(settings, runtime, explicit):
    host = "client.ngrok.app"
    settings = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok",
            ngrok_authtoken="token",
            ngrok_domain="" if explicit else host,
        ),
    )
    manager.publish(settings, runtime.team, "feature/x", host if explicit else "")
    manager.pause_environment(settings, runtime.team, "feature/x")
    runtime.odoo.status = "exited"
    rotated = replace(
        settings, tunnel=replace(settings.tunnel, ngrok_image="ngrok:new")
    )
    manager.sweep(lambda: rotated, LockManager())
    with pytest.raises(ConflictError, match="already assigned"):
        manager.publish(rotated, runtime.team, "second", host)


def _two_team_settings(settings, tmp_path):
    settings = _managed(settings)
    path = tmp_path / "oduflow.toml"
    path.write_text("""[team.1]
[team.2]
base_domain = "old.demo.example.com"
[tunnel]
provider = "cloudflare"
cloudflare_domain = "demo.example.com"
cloudflare_account_id = "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
cloudflare_zone_id = "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb"
cloudflare_api_token = "token"
""")
    settings.teams["2"] = TeamSettings(team_id="2", base_domain="old.demo.example.com")
    return replace(settings, toml_path=str(path)), path


def test_same_team_id_protects_both_zone_snapshots(settings, runtime, tmp_path):
    settings, path = _two_team_settings(settings, tmp_path)
    path.write_text(path.read_text().replace("old.demo", "new.demo"))
    for zone in ("old", "new"):
        result = manager.publish(
            settings, runtime.team, "feature/x", f"x.{zone}.demo.example.com"
        )
        assert "zone" in result["error"]
    assert not any(e[0] == "publish" for e in runtime.events)


def test_unpublish_reports_live_settings_and_works_offline(settings, runtime, tmp_path):
    path = tmp_path / "oduflow.toml"
    path.write_text('[team.1]\n[tunnel]\nprovider = "cloudflare_quick"\n')
    stale = replace(settings, toml_path=str(path), tunnel=TunnelSettings())
    manager.publish(settings, runtime.team, "feature/x")
    assert (
        manager.unpublish(stale, runtime.team, "feature/x")["provider"]
        == "cloudflare_quick"
    )
    manager.publish(settings, runtime.team, "feature/x")
    path.unlink()
    assert not manager.unpublish(stale, runtime.team, "feature/x")["enabled"]
    assert not store.read(settings)["publications"]


@pytest.mark.parametrize("slow", ["GET", "POST"])
def test_ngrok_slow_session_survives_until_next_sweep(
    settings, runtime, monkeypatch, slow
):
    settings = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok", ngrok_authtoken="token", ngrok_domain="x.ngrok.app"
        ),
    )
    monkeypatch.setattr(ngrok, "publish", _ngrok_publish)
    monkeypatch.setattr(containers, "ensure", Mock())
    monkeypatch.setattr(ngrok.time, "sleep", Mock())
    startup = (
        [FlowError("not listening")] * 5
        if slow == "GET"
        else [(404, {})] + [(503, {})] * 5
    )
    api = Mock(side_effect=startup + [(404, {}), (201, {"url": "https://x.ngrok.app"})])
    monkeypatch.setattr(containers, "ngrok_request", api)
    assert manager.publish(settings, runtime.team, "feature/x")["status"] == "starting"
    assert not runtime.events
    manager.sweep(lambda: settings, LockManager())
    assert (
        manager.status(settings, runtime.team, "feature/x")["url"]
        == "https://x.ngrok.app"
    )
    assert not runtime.events


def test_unpublish_unknown_name_is_not_success(settings, runtime):
    with pytest.raises(NotFoundError):
        manager.unpublish(settings, runtime.team, "typo")
    manager.publish(settings, runtime.team, "feature/x")
    with pytest.raises(NotFoundError):
        manager.unpublish(settings, runtime.team, "typo")
    runtime.client.containers.get.side_effect = docker.errors.NotFound("gone")
    manager.unpublish(settings, runtime.team, "feature/x")
    assert not store.read(settings)["publications"]


def test_slot_allocator_skips_tunnel_and_cleanup_names(settings, runtime):
    from oduflow.docker_ops import env_ops

    team = replace(runtime.team, hostname="demo.example.com")
    runtime.client.containers.list.return_value = []
    with store.Registry(settings) as registry:
        _record(settings, registry, reserved_host="demo1.example.com")
        registry.data["cleanup"] = {
            "old": {"remote": {"hostname": "demo2.example.com"}}
        }
    _, used = env_ops._environment_hostname_usage(runtime.client, settings, team)
    assert {"demo1", "demo2"} <= used


def test_unreadable_config_does_not_break_unused_tunnels(settings, runtime, tmp_path):
    settings = replace(settings, toml_path=str(tmp_path / "missing.toml"))
    assert manager.status(settings, runtime.team, "feature/x")["status"] == "disabled"
    assert (
        manager.summaries(settings, runtime.team, ["feature/x"])["feature/x"]["status"]
        == "disabled"
    )


def test_paused_address_stays_reserved_through_ngrok_token_rotation(
    settings, runtime, monkeypatch
):
    first = replace(
        settings, tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="a")
    )
    result = manager.publish(first, runtime.team, "feature/x")
    hostname = result["url"].removeprefix("https://")
    manager.pause_environment(first, runtime.team, "feature/x")
    runtime.odoo.status = "exited"
    rotated = replace(first, tunnel=replace(first.tunnel, ngrok_authtoken="b"))
    manager.sweep(lambda: rotated, LockManager())
    with pytest.raises(ConflictError):
        manager.publish(rotated, runtime.team, "second", hostname)
    runtime.odoo.status = "running"
    calls = []

    def endpoint(client, settings, team, record, registry, upstream, domain):
        calls.append(domain)
        assert set(store.reserved_hosts(settings)) == {domain or hostname}
        return "https://replacement.ngrok.app"

    monkeypatch.setattr(ngrok, "publish", endpoint)
    manager.sweep(lambda: rotated, LockManager())
    assert calls == ["", "replacement.ngrok.app"]
    assert set(store.reserved_hosts(settings)) == {"replacement.ngrok.app"}


def test_status_reads_current_provider_before_first_publication(
    settings, runtime, tmp_path
):
    path = tmp_path / "oduflow.toml"
    path.write_text(
        '[team.1]\n[tunnel]\nprovider = "ngrok"\nngrok_authtoken = "token"\n'
    )
    stale = replace(settings, toml_path=str(path), tunnel=TunnelSettings())
    assert manager.status(stale, runtime.team, "feature/x")["provider"] == "ngrok"
    assert not store.exists(settings)


def test_stuck_ngrok_agent_is_stopped_and_retried_with_backoff(
    settings, runtime, monkeypatch
):
    settings = replace(
        settings,
        tunnel=TunnelSettings(provider="ngrok", ngrok_authtoken="test-ngrok-secret"),
    )

    def stuck(client, settings, team, record, registry, upstream, domain):
        record["connector"] = "slow-agent"
        raise ngrok.AgentStarting

    monkeypatch.setattr(ngrok, "publish", stuck)
    assert manager.publish(settings, runtime.team, "feature/x")["status"] == "starting"
    for _ in range(2):
        manager.sweep(lambda: settings, LockManager())
    result = manager.status(settings, runtime.team, "feature/x")
    assert result["status"] == "error" and "authtoken" in result["error"]
    assert [event[0] for event in runtime.events] == ["stop"]
    manager.sweep(lambda: settings, LockManager())
    assert manager.status(settings, runtime.team, "feature/x") == result


def test_healthy_publication_closes_after_sibling_changes_zone(
    settings, runtime, tmp_path
):
    settings, path = _two_team_settings(settings, tmp_path)
    manager.publish(settings, runtime.team, "feature/x", "x.new.demo.example.com")
    with store.Registry(settings) as registry:
        record = registry.publications[store.key("1", "feature/x")]
        record["connector_run"] = "connector:now"
    connector = Mock(
        id="connector", status="running", attrs={"State": {"StartedAt": "now"}}
    )
    runtime.client.containers.get.side_effect = lambda name: (
        runtime.odoo if name == runtime.odoo.name else connector
    )
    runtime.events.clear()
    manager.sweep(lambda: settings, LockManager())
    assert not runtime.events
    path.write_text(path.read_text().replace("old.demo", "new.demo"))
    manager.sweep(lambda: settings, LockManager())
    assert [event[0] for event in runtime.events] == ["stop"]
    result = manager.status(settings, runtime.team, "feature/x")
    assert result["status"] == "error" and "zone" in result["error"]
    assert not result["url"]


@pytest.mark.parametrize("new_default", ["new.ngrok.app", ""])
def test_ngrok_new_default_releases_previous_fixed_address_while_stopped(
    settings, runtime, new_default
):
    first = replace(
        settings,
        tunnel=TunnelSettings(
            provider="ngrok", ngrok_authtoken="token", ngrok_domain="previous.ngrok.app"
        ),
    )
    manager.publish(first, runtime.team, "feature/x")
    runtime.odoo.status = "exited"
    current = replace(first, tunnel=replace(first.tunnel, ngrok_domain=new_default))
    manager.sweep(lambda: current, LockManager())
    assert (
        manager.publish(current, runtime.team, "second", "previous.ngrok.app")["status"]
        == "published"
    )


def test_exited_ngrok_agent_reports_connection_hint():
    agent = Mock()
    agent.exec_run.side_effect = docker.errors.APIError("stopped")
    with pytest.raises(FlowError, match="authtoken and connection"):
        containers.ngrok_request(agent, "GET", "/api/endpoints/test")

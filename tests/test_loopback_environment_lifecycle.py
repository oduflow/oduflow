"""Loopback allocation and rollback through the environment lifecycle."""

from unittest.mock import MagicMock, Mock

import pytest

import docker
from oduflow import port_registry
from oduflow.docker_ops import client as docker_client
from oduflow.docker_ops import env_ops, system_ops
from oduflow.errors import ConflictError, FlowError
from oduflow.settings import Settings, TeamSettings

FIRST = 50000
SECOND = 50001
PREVIOUS = 50100


@pytest.fixture
def lifecycle(tmp_path, monkeypatch):
    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path),
        hostname="dev.example.com",
        port_registry_path=str(tmp_path / "ports.json"),
        port_range_start=FIRST,
        port_range_end=SECOND + 1,
    )
    settings = Settings(routing_mode="traefik", teams={"1": team})
    old = MagicMock()
    old.status = "running"
    old.labels = {settings.branch_label: "main", settings.image_label: "odoo:19.0"}
    old.attrs = {"HostConfig": {}, "Config": {}, "Image": "sha256:old"}
    old.image.tags = ["odoo:19.0"]
    old.image.id = "sha256:old"
    client = MagicMock()
    client.version.return_value = {"Version": "28.0.0"}
    client.containers.get.return_value = old
    client.containers.list.return_value = []
    monkeypatch.setattr(docker_client, "get_client", lambda: client)
    monkeypatch.setattr(env_ops, "get_client", lambda: client)
    for module, name in (
        (system_ops, "estimate_new_db_bytes"),
        (system_ops, "check_disk_space"),
        (system_ops, "check_db_quota"),
        (env_ops, "_ensure_system_ready"),
        (env_ops, "_create_pg_role"),
        (env_ops, "_reapply_odoo_conf"),
        (env_ops, "_set_canonical_web_url"),
    ):
        monkeypatch.setattr(module, name, Mock(return_value=False))
    monkeypatch.setattr(
        env_ops,
        "load_credentials",
        lambda *a: {"pg_user": "scope", "pg_password": "pw"},
    )
    # Let recreate execute its real preflight and handoff without Docker data
    # deletion or provisioning. Assert what it sends to the create path.
    monkeypatch.setattr(env_ops, "delete_environment", Mock())
    monkeypatch.setattr(
        env_ops,
        "create_environment",
        Mock(
            side_effect=lambda *a, _preflight_port, **k: {"port": _preflight_port.port}
        ),
    )
    return settings, team, old, client


def run_lifecycle(lifecycle, operation, **kwargs):
    settings, team, _, _ = lifecycle
    if operation == "recreate":
        return env_ops.recreate_environment(settings, team, "main")
    return env_ops.update_environment(
        settings, team, "main", pull_image=False, install_dependencies=False, **kwargs
    )


def assert_untouched(old):
    old.stop.assert_not_called()
    old.remove.assert_not_called()
    env_ops.delete_environment.assert_not_called()


def test_switch_to_port_routing_refreshes_only_managed_links(lifecycle):
    from dataclasses import replace

    settings, team, old, client = lifecycle
    old.labels.update(env_ops.build_env_traefik_labels(settings, team, "main"))
    old.attrs["HostConfig"]["PortBindings"] = {
        "8069/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(FIRST)}]
    }
    settings = replace(settings, routing_mode="port")
    result = run_lifecycle((settings, team, old, client), "update")
    assert result["url"] == f"http://dev.example.com:{FIRST}"
    env_ops._set_canonical_web_url.assert_called_once_with(
        client, settings, "oduflow_1_main", "scope", result["url"], managed_only=True
    )


@pytest.mark.parametrize("operation", ["update", "recreate"])
@pytest.mark.parametrize("engine", ["27.5.1", None, "28.0.0-rc.1", "28.0.0+vendor"])
def test_engine_gate(lifecycle, operation, engine):
    _, team, _, client = lifecycle
    client.version.return_value = {"Version": engine, "ApiVersion": "99.0"}
    result = run_lifecycle(lifecycle, operation)
    supported = engine == "28.0.0+vendor"
    assert port_registry.get_port(team.port_registry_path, "main") == (
        FIRST if supported else None
    )
    if operation == "recreate":
        assert result["port"] == (FIRST if supported else None)
    else:
        assert result["url"] == "https://main.dev.example.com"
        assert result.get("local_port") == (FIRST if supported else None)
        if not supported:
            assert "local_url" not in result
            assert "ports" not in client.containers.run.call_args.kwargs
            client.containers.create.assert_not_called()
            env_ops._set_canonical_web_url.assert_not_called()


@pytest.mark.parametrize("operation", ["update", "recreate"])
@pytest.mark.parametrize("exhausted", [False, True])
def test_occupied_host_port_is_probed_before_teardown(lifecycle, operation, exhausted):
    _, team, old, client = lifecycle
    probes = []

    def create(**kwargs):
        container = Mock()
        if kwargs.get("entrypoint") == ["/bin/sleep"]:
            assert_untouched(old)
            host, port = kwargs["ports"]["8069/tcp"]
            assert host == "127.0.0.1"
            if port == FIRST or exhausted:
                container.start.side_effect = docker.errors.APIError(
                    "listen tcp: bind: address already in use"
                )
            probes.append((port, container))
        return container

    client.containers.create.side_effect = create
    if exhausted:
        with pytest.raises(FlowError, match="No free ports"):
            run_lifecycle(lifecycle, operation)
        assert_untouched(old)
        assert port_registry.get_port(team.port_registry_path, "main") is None
    else:
        result = run_lifecycle(lifecycle, operation)
        assert result.get("local_port", result.get("port")) == SECOND
        assert port_registry.get_port(team.port_registry_path, "main") == SECOND
    assert [port for port, _ in probes] == [FIRST, SECOND]
    for _, probe in probes:
        probe.remove.assert_called_once_with(force=True, v=True)


@pytest.mark.parametrize("operation", ["update", "recreate"])
@pytest.mark.parametrize("running", [False, True])
def test_fixed_binding_checks_conflict_and_recognizes_own_publication(
    lifecycle, operation, running
):
    _, team, old, client = lifecycle
    port_registry.allocate_port(team.port_registry_path, "main", FIRST, SECOND)
    binding = {"8069/tcp": [{"HostIp": "127.0.0.1", "HostPort": str(FIRST)}]}
    old.attrs["HostConfig"]["PortBindings"] = binding
    if running:
        old.attrs["NetworkSettings"] = {"Ports": binding}
        result = run_lifecycle(lifecycle, operation)
        assert result.get("local_port", result.get("port")) == FIRST
        assert all(
            "entrypoint" not in call.kwargs
            for call in client.containers.create.call_args_list
        )
    else:
        old.status = "exited"
        client.containers.create.return_value.start.side_effect = (
            docker.errors.APIError("port is already allocated")
        )
        with pytest.raises(ConflictError, match=f"Loopback port {FIRST}"):
            run_lifecycle(lifecycle, operation)
        assert_untouched(old)
    assert port_registry.get_port(team.port_registry_path, "main") == FIRST


@pytest.mark.parametrize(
    ("operation", "rename"), [("update", None), ("update", "next"), ("recreate", None)]
)
def test_known_route_conflict_preserves_environment(
    lifecycle, monkeypatch, operation, rename
):
    _, team, old, client = lifecycle
    monkeypatch.setattr(env_ops, "check_rename_target", Mock())
    conflict = Mock(side_effect=ConflictError("route already claimed"))
    monkeypatch.setattr(env_ops, "_assert_env_hostname_available", conflict)
    with pytest.raises(ConflictError, match="route already claimed"):
        run_lifecycle(lifecycle, operation, rename_to=rename)
    if operation == "update":
        assert conflict.call_args.kwargs["exclude_env"] == "main"
        assert conflict.call_args.args[2] == (rename or "main")
    assert_untouched(old)
    client.containers.create.assert_not_called()
    assert port_registry.get_port(team.port_registry_path, "main") is None


@pytest.mark.parametrize("previous", [None, FIRST, PREVIOUS])
@pytest.mark.parametrize("failure", ["alter", "route", "route_after_rename"])
def test_update_rolls_back_port_at_actual_key(
    lifecycle, monkeypatch, previous, failure
):
    _, team, _, _ = lifecycle
    path = team.port_registry_path
    if previous is not None:
        port_registry.allocate_port(path, "main", previous, previous + 1)
    monkeypatch.setattr(env_ops, "check_rename_target", Mock())
    monkeypatch.setattr(env_ops, "_db_exists", Mock(return_value=True))
    rename = "next" if failure != "route" else None
    if failure == "alter":
        sql = Mock(side_effect=[None, FlowError("ALTER DATABASE failed")])
    else:
        sql = Mock()
        route = Mock(side_effect=[None, ConflictError("route conflict")])
        monkeypatch.setattr(env_ops, "_assert_env_hostname_available", route)
    monkeypatch.setattr(env_ops, "_exec_sql", sql)

    with pytest.raises(FlowError, match="ALTER DATABASE failed|route conflict"):
        run_lifecycle(lifecycle, "update", rename_to=rename, sync_agent_checkout=False)

    assigned_name = "next" if failure == "route_after_rename" else "main"
    other_name = "main" if assigned_name == "next" else "next"
    assert port_registry.get_port(path, assigned_name) == previous
    assert port_registry.get_port(path, other_name) is None
    if previous != FIRST:
        assert port_registry.allocate_port(path, "another", FIRST, SECOND) == FIRST


@pytest.mark.parametrize("failure_step", ["delete_environment", "create_environment"])
@pytest.mark.parametrize("previous", [None, FIRST, PREVIOUS])
def test_recreate_rolls_back_port_on_failure(lifecycle, previous, failure_step):
    _, team, _, _ = lifecycle
    path = team.port_registry_path
    if previous is not None:
        port_registry.allocate_port(path, "main", previous, previous + 1)
    getattr(env_ops, failure_step).side_effect = FlowError("recreate failed")

    with pytest.raises(FlowError, match="recreate failed"):
        run_lifecycle(lifecycle, "recreate")
    assert port_registry.get_port(path, "main") == previous


def test_failed_remount_after_rename_creates_stopped_container(lifecycle, monkeypatch):
    _, team, _, client = lifecycle
    monkeypatch.setattr(env_ops, "check_rename_target", Mock())
    monkeypatch.setattr(env_ops, "_db_exists", Mock(return_value=True))
    monkeypatch.setattr(env_ops, "_exec_sql", Mock())
    monkeypatch.setattr(
        env_ops,
        "ensure_overlay_mounted",
        Mock(side_effect=[False, FlowError("mount failed")]),
    )
    probe, stopped = Mock(), Mock()
    client.containers.create.side_effect = [probe, stopped]
    with pytest.raises(FlowError, match="remains stopped"):
        run_lifecycle(lifecycle, "update", rename_to="next", sync_agent_checkout=False)
    stopped.start.assert_not_called()
    client.containers.run.assert_not_called()
    assert (
        client.containers.create.call_args.kwargs["labels"]["oduflow.branch"] == "next"
    )
    assert port_registry.get_port(team.port_registry_path, "next") == FIRST


def test_startup_bind_race_restores_public_route_and_rolls_back_reservation(lifecycle):
    _, team, old, client = lifecycle
    probe = Mock()
    failed = Mock()
    failed.start.side_effect = docker.errors.APIError("port is already allocated")
    client.containers.create.side_effect = [probe, failed]

    result = run_lifecycle(lifecycle, "update")

    old.remove.assert_called_once()
    failed.remove.assert_called_once_with(force=True, v=True)
    assert "ports" not in client.containers.run.call_args.kwargs
    assert result["url"] == "https://main.dev.example.com"
    assert "local_url" not in result
    assert "became unavailable during startup" in result["output"]
    assert port_registry.get_port(team.port_registry_path, "main") is None


def test_failed_removal_prevents_rename(lifecycle, monkeypatch):
    _, team, old, client = lifecycle
    monkeypatch.setattr(env_ops, "check_rename_target", Mock())
    move = Mock()
    monkeypatch.setattr(env_ops, "_relocate_environment_state", move)
    old.remove.side_effect = docker.errors.APIError("busy")
    with pytest.raises(FlowError, match="Could not remove the old container"):
        run_lifecycle(lifecycle, "update", rename_to="next")
    assert old.remove.call_count == 2
    move.assert_not_called()
    client.containers.run.assert_not_called()
    assert port_registry.get_port(team.port_registry_path, "main") is None


@pytest.mark.parametrize(
    ("source", "target", "removal_fails"),
    [
        ("main", "next", False),
        ("main", "next", True),
        ("feature/x", "feature-x", True),
    ],
)
def test_rename_retires_stale_tunnel_at_destination(
    lifecycle, tmp_path, monkeypatch, source, target, removal_fails
):
    from dataclasses import replace

    from oduflow.tunnels import manager, store

    settings, team, old, client = lifecycle
    settings = replace(settings, base_data_dir=str(tmp_path))
    old.labels[settings.branch_label] = source
    monkeypatch.setattr(manager, "get_client", lambda: client)
    monkeypatch.setattr(env_ops, "check_rename_target", Mock())
    monkeypatch.setattr(env_ops, "_db_exists", Mock(return_value=True))
    monkeypatch.setattr(env_ops, "_exec_sql", Mock())
    with store.Registry(settings) as registry:
        for name in (target, source):
            registry.publications[store.key(team.team_id, name)] = {
                "id": name,
                "team_id": team.team_id,
                "env_name": name,
                "desired": True,
                "provider": "cloudflare_quick",
                "status": "stopped",
            }
    if removal_fails:
        old.remove.side_effect = docker.errors.APIError("busy")
        with pytest.raises(FlowError, match="Could not remove"):
            env_ops.update_environment(
                settings,
                team,
                source,
                pull_image=False,
                install_dependencies=False,
                rename_to=target,
            )
        record = store.read(settings)["publications"][store.key(team.team_id, source)]
        assert record["desired"] and record["env_name"] == source
        return
    run_lifecycle(
        (settings, team, old, client),
        "update",
        rename_to=target,
        sync_agent_checkout=False,
    )
    assert not store.read(settings)["publications"]

import json
import logging
import sys
from unittest.mock import MagicMock, patch

import pytest

from oduflow.settings import Settings, TeamSettings
from oduflow.stack_loader import StackValidationError
from oduflow.stack_ops import StackPlan

_MANIFEST = """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  environment:
    name: demo
    branch: main
    repoUrl: https://github.com/acme/demo.git
    odooImage: odoo:18.0
"""


def test_stack_validate_cli(tmp_path, capsys):
    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(
        """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  environment:
    name: demo
    branch: main
    repoUrl: https://github.com/acme/demo.git
    odooImage: odoo:18.0
""",
        encoding="utf-8",
    )
    from oduflow import server

    with patch.object(sys, "argv", ["oduflow", "stack", "validate", str(manifest)]):
        server._run_cli()

    assert "Stack 'demo' is valid" in capsys.readouterr().out


def test_stack_validate_cli_checks_referenced_files(tmp_path):
    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(
        """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  environment:
    name: demo
    branch: main
    repoUrl: https://github.com/acme/demo.git
    odooImage: odoo:18.0
  volumes:
    config: {}
  files:
    - source: missing.conf
      volume: config
      path: app.conf
""",
        encoding="utf-8",
    )
    from oduflow import server

    with (
        patch.object(sys, "argv", ["oduflow", "stack", "validate", str(manifest)]),
        pytest.raises(StackValidationError, match="cannot read file source"),
    ):
        server._run_cli()


def test_stack_plan_cli_overlays_adjacent_env_file(tmp_path, capsys):
    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(
        """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  environment:
    name: demo
    branch: main
    repoUrl: https://github.com/acme/demo.git
    odooImage: odoo:18.0
""",
        encoding="utf-8",
    )
    (tmp_path / ".env").write_text("FROM_DOTENV=s3cret\n", encoding="utf-8")

    from oduflow import server

    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path / "team"),
        port_registry_path=str(tmp_path / "ports.json"),
    )
    settings = Settings(
        base_data_dir=str(tmp_path),
        db_password="password",
        teams={"1": team},
    )
    captured = {}

    def fake_build_plan(*args, **kwargs):
        captured["environ"] = kwargs["environ"]
        return StackPlan("demo", ())

    with (
        patch.object(sys, "argv", ["oduflow", "stack", "plan", str(manifest)]),
        patch.object(server, "find_toml"),
        patch.object(server, "_get_settings", return_value=settings),
        patch("oduflow.stack_ops.build_plan", side_effect=fake_build_plan),
    ):
        server._run_cli()

    assert captured["environ"]["FROM_DOTENV"] == "s3cret"
    # The live process environment is overlaid on top of the file values.
    assert "PATH" in captured["environ"]


def test_log_level_flag_quiets_stack_commands(tmp_path):
    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(_MANIFEST, encoding="utf-8")
    from oduflow import server

    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path / "team"),
        port_registry_path=str(tmp_path / "ports.json"),
    )
    settings = Settings(
        base_data_dir=str(tmp_path), db_password="password", teams={"1": team}
    )

    argv = ["oduflow", "--log-level", "warning", "stack", "plan", str(manifest)]
    with (
        patch.object(sys, "argv", argv),
        patch.object(server, "find_toml"),
        patch.object(server, "_get_settings", return_value=settings),
        patch("oduflow.stack_ops.build_plan", return_value=StackPlan("demo", ())),
        patch.object(logging, "basicConfig") as basic_config,
    ):
        server._run_cli()

    assert basic_config.call_args.kwargs["level"] == logging.WARNING


def test_cli_input_error_is_one_line_without_traceback(tmp_path, capsys):
    # A plain ValueError under a stack command (here: an invalid environment
    # hostname reached through the manifest) is manifest input validation,
    # reported like a FlowError. Outside the stack commands a bare ValueError
    # is just as likely a programming bug and keeps its traceback.
    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(_MANIFEST, encoding="utf-8")
    from oduflow import server

    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path / "team"),
        port_registry_path=str(tmp_path / "ports.json"),
    )
    settings = Settings(
        base_data_dir=str(tmp_path), db_password="password", teams={"1": team}
    )

    with (
        patch.object(sys, "argv", ["oduflow", "stack", "plan", str(manifest)]),
        patch.object(server, "find_toml"),
        patch.object(server, "_get_settings", return_value=settings),
        patch(
            "oduflow.stack_ops.build_plan",
            side_effect=ValueError("Invalid environment hostname 'Bad_Name'"),
        ),
        pytest.raises(SystemExit) as exc,
    ):
        server.main()

    assert exc.value.code == 1
    err = capsys.readouterr().err
    assert "Traceback" not in err
    assert [line for line in err.splitlines() if line.strip()] == [
        "❌ Invalid environment hostname 'Bad_Name'"
    ]


def test_standalone_stack_apply_does_not_claim_http_upstream(tmp_path):
    from oduflow import server

    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(_MANIFEST, encoding="utf-8")
    settings = Settings(
        base_data_dir=str(tmp_path), teams={"1": TeamSettings(team_id="1")}
    )
    with (
        patch.object(
            sys, "argv", ["oduflow", "--no-telemetry", "stack", "apply", str(manifest)]
        ),
        patch.object(server, "find_toml"),
        patch.object(server, "_get_settings", return_value=settings),
        patch("oduflow.postgres_migration.validate_configuration"),
        patch("oduflow.postgres_migration.refuse_pending"),
        patch.object(server.migrations, "run_pending"),
        patch.object(server, "_ensure_initialized") as initialize,
        patch.object(server.quotas, "apply_all"),
        patch("oduflow.stack_ops.apply_stack", return_value=StackPlan("demo", ())),
    ):
        server._run_cli()

    initialize.assert_called_once_with(settings, serving_http=False)


def test_startup_stack_is_applied_before_server(tmp_path):
    from oduflow import server

    team = TeamSettings(
        team_id="1",
        data_dir=str(tmp_path / "team"),
        port_registry_path=str(tmp_path / "ports.json"),
    )
    settings = Settings(
        base_data_dir=str(tmp_path),
        db_password="password",
        teams={"1": team},
    )
    manifest = object()
    events = []

    with (
        patch.object(server.settings_module, "TRANSPORT", "stdio"),
        patch.object(
            sys,
            "argv",
            [
                "oduflow",
                "--no-telemetry",
                "--stack",
                "/stack/oduflow.yaml",
                "--transport",
                "http",
            ],
        ),
        patch.object(server, "find_toml"),
        patch.object(server, "_get_settings", return_value=settings),
        patch("oduflow.postgres_migration.validate_configuration"),
        patch.object(server.migrations, "run_pending"),
        patch("oduflow.postgres_migration.upgrade"),
        patch.object(server, "_ensure_initialized") as initialize,
        patch.object(server.quotas, "apply_all"),
        patch(
            "oduflow.docker_ops.client.wait_for_docker",
            side_effect=lambda: events.append("docker"),
        ),
        patch("oduflow.stack_loader.load_stack", return_value=manifest),
        patch(
            "oduflow.stack_ops.apply_stack",
            side_effect=lambda *a, **k: events.append("stack") or StackPlan("demo", ()),
        ),
        patch.object(
            server, "_start_http", side_effect=lambda: events.append("server")
        ),
    ):
        server._run_cli()

    assert events == ["docker", "stack", "server"]
    initialize.assert_called_once_with(settings, serving_http=True)


# --- Stack prerequisites on a preserved Traefik proxy (through the CLI) ---

_ROUTED_MANIFEST = """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  volumes:
    fs-data:
      description: Data written before the environment
  environment:
    name: demo
    branch: main
    repoUrl: https://github.com/acme/demo.git
    odooImage: odoo:18.0
  services:
    fs:
      image: example/fs:1
      port: 8080
      volumes:
        - source: fs-data
          target: /data
"""

_VOLUME_ONLY_MANIFEST = """\
apiVersion: oduflow.dev/v1alpha1
kind: Stack
metadata: {name: demo}
spec:
  volumes:
    fs-data:
      description: Nothing here is routed
"""


class _BuildReached(Exception):
    """The guard let the Stack through to its first build step."""


def _routing_case(tmp_path, case):
    from dataclasses import replace

    from oduflow.docker_ops import system_ops
    from tests.test_traefik_tls import ProxyDocker, _mode_settings, _traefik_settings

    base = replace(
        _traefik_settings(tmp_path / "etc", True),
        base_data_dir=str(tmp_path / "data"),
    )
    proxy_mode, settings_mode, status, preserved = {
        "http_to_tls_acme": ("http", "acme", "running", True),
        "http_to_tls_without_acme": ("http", "manual_noacme", "running", True),
        "tls_to_http": ("acme", "http", "running", True),
        "missing_proxy": (None, "http", "running", True),
        "compatible_running": ("http", "http", "running", True),
        "compatible_stopped": ("acme", "acme", "exited", True),
        "legacy_migration": ("http", "acme", "running", False),
    }[case]
    settings = _mode_settings(base, settings_mode)
    fake = ProxyDocker(settings, proxy_mode=proxy_mode, status=status)
    routes = tmp_path / "etc" / "traefik-dynamic" / "oduflow.yml"
    if preserved:
        system_ops._write_traefik_dynamic_config(
            _mode_settings(base, proxy_mode or "http"),
            str(routes),
            upstream_host="oduflow",
        )
    else:
        # The operator moved the HTTP server's file out once, as documented.
        routes.parent.mkdir(parents=True)
    return settings, fake, routes


def _run_stack(tmp_path, settings, fake, entry, manifest_text, calls):
    from contextlib import ExitStack

    from oduflow import server, stack_ops
    from oduflow.docker_ops import system_ops

    manifest = tmp_path / "oduflow.yaml"
    manifest.write_text(manifest_text, encoding="utf-8")
    argv = {
        "stack_apply": ["oduflow", "--no-telemetry", "stack", "apply", str(manifest)],
        "stdio_startup": [
            "oduflow",
            "--no-telemetry",
            "--stack",
            str(manifest),
            "--transport",
            "stdio",
        ],
        "plain_stdio": ["oduflow", "--no-telemetry", "--transport", "stdio"],
    }[entry]

    def initialize(s, *, serving_http=True):
        calls.initialize(serving_http=serving_http)
        system_ops._ensure_traefik(fake.client, s, serving_http=serving_http)

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch.object(sys, "argv", argv))
        enter(patch.object(server.settings_module, "TRANSPORT", "stdio"))
        enter(patch.object(server, "find_toml"))
        enter(patch.object(server, "_get_settings", return_value=settings))
        enter(patch("oduflow.instance_lock.hold_shared"))
        enter(patch("oduflow.docker_ops.client.wait_for_docker"))
        enter(patch("oduflow.postgres_migration.validate_configuration"))
        enter(patch("oduflow.postgres_migration.refuse_pending"))
        enter(patch("oduflow.postgres_migration.upgrade"))
        enter(patch.object(server.migrations, "run_pending"))
        enter(patch.object(server, "_ensure_initialized", side_effect=initialize))
        enter(patch.object(server.system_ops, "sweep_pg_exchange"))
        enter(patch.object(server.system_ops, "sweep_dump_conversions"))
        enter(patch.object(server.quotas, "apply_all"))
        enter(patch.object(server, "_start_stdio", side_effect=calls.server))
        enter(patch.object(system_ops, "get_client", return_value=fake.client))
        enter(patch("oduflow.self_update.in_container", return_value=False))
        enter(
            patch.object(
                stack_ops, "_prebuild_service_images", side_effect=_BuildReached
            )
        )
        for target in (
            "build_plan",
            "image_builds",
            "volume_ops",
            "env_ops",
            "service_ops",
            "service_database_ops",
            "volume_file_ops",
            "stack_production",
        ):
            setattr(calls, target, enter(patch.object(stack_ops, target)))
        # Planning would schedule an update of the existing environment; the
        # guard must refuse before it is even computed.
        calls.build_plan.return_value = stack_ops.StackPlan(
            "demo", (stack_ops.PlanAction("update", "environment"),)
        )
        server._run_cli()


def _assert_untouched(fake, routes, before, calls):
    stack_ops_calls = (
        calls.build_plan,
        calls.image_builds,
        calls.volume_ops,
        calls.env_ops,
        calls.service_ops,
        calls.service_database_ops,
        calls.volume_file_ops,
        calls.stack_production,
    )
    for mock in stack_ops_calls:
        assert mock.mock_calls == []
    assert routes.read_bytes() == before
    fake.client.containers.run.assert_not_called()
    fake.client.volumes.create.assert_not_called()
    for proxy in fake.containers.values():
        proxy.stop.assert_not_called()
        proxy.remove.assert_not_called()


@pytest.mark.parametrize("entry", ["stack_apply", "stdio_startup"])
@pytest.mark.parametrize(
    "case",
    ["http_to_tls_acme", "http_to_tls_without_acme", "tls_to_http", "missing_proxy"],
)
def test_incompatible_preserved_traefik_refuses_stack_before_any_change(
    tmp_path, entry, case
):
    from oduflow.errors import PrerequisiteNotMetError

    settings, fake, routes = _routing_case(tmp_path, case)
    before = routes.read_bytes()
    calls = MagicMock()

    with pytest.raises(PrerequisiteNotMetError, match="was not applied") as err:
        _run_stack(tmp_path, settings, fake, entry, _ROUTED_MANIFEST, calls)

    assert "Start Oduflow in HTTP mode" in str(err.value)
    calls.initialize.assert_called_once_with(serving_http=False)
    calls.server.assert_not_called()
    _assert_untouched(fake, routes, before, calls)


@pytest.mark.parametrize("entry", ["stack_apply", "stdio_startup"])
@pytest.mark.parametrize(
    "case", ["compatible_running", "compatible_stopped", "legacy_migration"]
)
def test_compatible_traefik_lets_the_stack_reach_its_builds(tmp_path, entry, case):
    settings, fake, routes = _routing_case(tmp_path, case)
    preserved = routes.exists()
    before = routes.read_bytes() if preserved else None

    with pytest.raises(_BuildReached):
        _run_stack(tmp_path, settings, fake, entry, _ROUTED_MANIFEST, MagicMock())

    proxy = fake.containers[settings.traefik_container]
    assert proxy.status == "running"
    if case == "legacy_migration":
        # The standalone run owns a fresh file: it writes static routes only
        # and recreates Traefik for the new TLS settings.
        config = json.loads(routes.read_text())
        assert "oduflow" not in config["http"]["services"]
        fake.client.containers.run.assert_called_once()
        fake.client.volumes.create.assert_called_once()
    else:
        assert routes.read_bytes() == before
        fake.client.containers.run.assert_not_called()


@pytest.mark.parametrize("entry", ["stack_apply", "stdio_startup", "plain_stdio"])
def test_unrouted_manifest_and_plain_stdio_are_not_refused(tmp_path, entry):
    settings, fake, routes = _routing_case(tmp_path, "http_to_tls_acme")
    before = routes.read_bytes()
    calls = MagicMock()

    if entry == "plain_stdio":
        _run_stack(tmp_path, settings, fake, entry, _VOLUME_ONLY_MANIFEST, calls)
        calls.server.assert_called_once_with()
    else:
        with pytest.raises(_BuildReached):
            _run_stack(tmp_path, settings, fake, entry, _VOLUME_ONLY_MANIFEST, calls)
        calls.server.assert_not_called()

    calls.initialize.assert_called_once_with(serving_http=False)
    assert routes.read_bytes() == before
    fake.client.containers.run.assert_not_called()
    fake.client.volumes.create.assert_not_called()


# -- MCP tools served over plain stdio ---------------------------------------


class _ToolReached(Exception):
    """The guard let the MCP tool through to the operation it wraps."""


# The mode the settings use in each _routing_case, for repairing the proxy.
_CASE_SETTINGS_MODE = {
    "http_to_tls_acme": "acme",
    "http_to_tls_without_acme": "manual_noacme",
    "tls_to_http": "http",
    "missing_proxy": "http",
    "compatible_running": "http",
    "compatible_stopped": "acme",
}

_REPO = "https://github.com/acme/shop.git"

# tool -> (module attribute patched with _ToolReached, tool arguments)
_ROUTED_TOOLS = {
    "create_environment": (
        "env_ops.create_environment",
        {"branch": "feature-x", "repo_url": _REPO, "odoo_image": "odoo:18.0"},
    ),
    "recreate_environment": ("env_ops.recreate_environment", {"env_name": "feat"}),
    "update_environment": (
        "env_ops.update_environment",
        {"env_name": "feat", "odoo_image": "odoo:18.0"},
    ),
    "create_service": (
        "service_ops.create_service",
        {"name": "redis", "image": "redis:7", "port": 6379},
    ),
    "update_service": ("service_ops.update_service", {"name": "redis", "image": "r"}),
    "restore_service": ("service_ops.create_service", {"name": "redis"}),
    "create_production": (
        "production_ops.create_production",
        {
            "name": "shop",
            "repo_url": _REPO,
            "branch": "main",
            "domain": "shop.example.com",
            "odoo_image": "odoo:18.0",
        },
    ),
    "reconfigure_production": (
        "production_ops.reconfigure_production",
        {"name": "shop", "recreate": True},
    ),
}


def _tool_mocks(stack, tool):
    """Patch what *tool* reaches past the guard; return the operation mock."""
    from oduflow import server

    target, _kwargs = _ROUTED_TOOLS[tool]
    module_name, function = target.split(".")
    operation = stack.enter_context(
        patch.object(getattr(server, module_name), function, side_effect=_ToolReached)
    )
    stack.enter_context(
        patch.object(server.env_ops, "adopt_existing_environment", return_value=None)
    )
    stack.enter_context(
        patch.object(server.service_ops, "assert_service_not_protected")
    )
    stack.enter_context(
        patch.object(
            server.service_presets,
            "get_preset",
            return_value={"name": "redis", "image": "redis:7", "port": 6379},
        )
    )
    return operation


async def _call_tool(tool, **kwargs):
    from oduflow import server

    return await server.mcp._tool_manager._tools[tool].fn(**kwargs)


def _serve_stdio(settings, fake, session, monkeypatch):
    """Start plain ``--transport stdio`` and run *session* as its MCP client."""
    from contextlib import ExitStack

    from oduflow import server
    from oduflow.docker_ops import system_ops

    async def run_stdio_async():
        await session()

    def initialize(s, *, serving_http=True):
        system_ops._ensure_traefik(fake.client, s, serving_http=serving_http)

    monkeypatch.setattr(server, "_serving_stdio_mcp", False)
    with ExitStack() as stack:
        enter = stack.enter_context
        enter(
            patch.object(
                sys, "argv", ["oduflow", "--no-telemetry", "--transport", "stdio"]
            )
        )
        enter(patch.object(server.settings_module, "TRANSPORT", "stdio"))
        enter(patch.object(server, "find_toml"))
        enter(patch.object(server, "_get_settings", return_value=settings))
        enter(patch("oduflow.instance_lock.hold_shared"))
        enter(patch("oduflow.docker_ops.client.wait_for_docker"))
        enter(patch("oduflow.postgres_migration.validate_configuration"))
        enter(patch("oduflow.postgres_migration.upgrade"))
        enter(patch.object(server.migrations, "run_pending"))
        enter(patch.object(server, "_ensure_initialized", side_effect=initialize))
        enter(patch.object(server.system_ops, "sweep_pg_exchange"))
        enter(patch.object(server.system_ops, "sweep_dump_conversions"))
        enter(patch.object(server.quotas, "apply_all"))
        enter(patch.object(server.reaper, "start_reaper"))
        enter(patch("oduflow.backup_scheduler.start_backup_scheduler"))
        enter(patch.object(server.branding, "start_grace_renewal"))
        enter(patch("oduflow.wal_monitor.start_monitor"))
        enter(patch.object(server.mcp, "run_stdio_async", run_stdio_async))
        enter(patch.object(system_ops, "get_client", return_value=fake.client))
        enter(patch("oduflow.self_update.in_container", return_value=False))
        server._run_cli()


def _repair_proxy(fake, settings, case):
    """Give *fake* the proxy that HTTP startup would leave for *settings*."""
    from dataclasses import replace

    from tests.test_traefik_tls import ProxyDocker, _mode_settings

    good = ProxyDocker(
        replace(settings), proxy_mode=_CASE_SETTINGS_MODE[case], status="running"
    )
    assert _mode_settings(settings, _CASE_SETTINGS_MODE[case]) == settings
    fake.containers.clear()
    fake.containers.update(good.containers)
    fake.volumes.update(good.volumes)


def _assert_proxy_and_routes_untouched(fake, routes, before):
    assert routes.read_bytes() == before
    fake.client.containers.run.assert_not_called()
    fake.client.volumes.create.assert_not_called()
    for proxy in fake.containers.values():
        proxy.stop.assert_not_called()
        proxy.remove.assert_not_called()
        proxy.restart.assert_not_called()


def _prod_settings(settings):
    from dataclasses import replace

    return replace(settings, prod_enabled=True)


@pytest.mark.parametrize("tool", sorted(_ROUTED_TOOLS))
@pytest.mark.parametrize(
    "case",
    ["http_to_tls_acme", "http_to_tls_without_acme", "tls_to_http", "missing_proxy"],
)
def test_stdio_mcp_refuses_routed_tools_until_traefik_is_repaired(
    tmp_path, monkeypatch, tool, case
):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    settings, fake, routes = _routing_case(tmp_path, case)
    settings = _prod_settings(settings)
    before = routes.read_bytes()
    _target, kwargs = _ROUTED_TOOLS[tool]
    outcome = {}

    with ExitStack() as stack:
        operation = _tool_mocks(stack, tool)
        list_services = stack.enter_context(
            patch.object(server_module().service_ops, "list_services", return_value=[])
        )

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool(tool, **kwargs)
            outcome["refused"] = str(refused.value)
            outcome["calls_after_refusal"] = operation.call_count
            _assert_proxy_and_routes_untouched(fake, routes, before)
            # Reads stay available while routed work is refused.
            outcome["read"] = await _call_tool("list_services")
            # Repairing Traefik lets the same session retry.
            _repair_proxy(fake, settings, case)
            with pytest.raises(_ToolReached):
                await _call_tool(tool, **kwargs)

        _serve_stdio(settings, fake, session, monkeypatch)

    assert outcome["calls_after_refusal"] == 0
    assert outcome["refused"].startswith(
        "Traefik does not match the current [routing] settings, "
        f"so {tool} was refused before it changed anything: "
    )
    assert "Start Oduflow in HTTP mode" in outcome["refused"]
    assert "then retry" in outcome["refused"]
    assert outcome["read"] == "No active services found."
    list_services.assert_called_once()
    operation.assert_called_once()
    assert routes.read_bytes() == before


def server_module():
    from oduflow import server

    return server


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("http_to_tls_acme", "no websecure entrypoint on :443"),
        ("http_to_tls_without_acme", "does not redirect web to websecure"),
        ("tls_to_http", "redirects web traffic although TLS is off"),
        ("missing_proxy", "is missing"),
    ],
)
def test_stdio_refusal_names_the_mismatch(tmp_path, monkeypatch, case, expected):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    settings, fake, _routes = _routing_case(tmp_path, case)
    if case == "missing_proxy":
        # Standalone startup kept the HTTP server's file and started no proxy.
        assert settings.traefik_container not in fake.containers
    messages = []

    with ExitStack() as stack:
        _tool_mocks(stack, "create_service")

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("create_service", **_ROUTED_TOOLS["create_service"][1])
            messages.append(str(refused.value))

        _serve_stdio(settings, fake, session, monkeypatch)

    assert expected in messages[0]


def test_stdio_refuses_when_traefik_stops_after_startup(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    settings, fake, routes = _routing_case(tmp_path, "compatible_running")
    before = routes.read_bytes()
    outcome = {}

    with ExitStack() as stack:
        operation = _tool_mocks(stack, "create_service")

        async def session():
            with pytest.raises(_ToolReached):
                await _call_tool("create_service", **_ROUTED_TOOLS["create_service"][1])
            fake.containers[settings.traefik_container].status = "exited"
            with pytest.raises(ToolError) as refused:
                await _call_tool("create_service", **_ROUTED_TOOLS["create_service"][1])
            outcome["refused"] = str(refused.value)

        _serve_stdio(settings, fake, session, monkeypatch)

    assert "is exited, not running" in outcome["refused"]
    operation.assert_called_once()
    assert routes.read_bytes() == before


@pytest.mark.parametrize("case", ["compatible_running", "compatible_stopped"])
@pytest.mark.parametrize("tool", sorted(_ROUTED_TOOLS))
def test_stdio_mcp_lets_routed_tools_through_a_compatible_proxy(
    tmp_path, monkeypatch, tool, case
):
    from contextlib import ExitStack

    settings, fake, routes = _routing_case(tmp_path, case)
    settings = _prod_settings(settings)
    before = routes.read_bytes()

    with ExitStack() as stack:
        operation = _tool_mocks(stack, tool)

        async def session():
            with pytest.raises(_ToolReached):
                await _call_tool(tool, **_ROUTED_TOOLS[tool][1])

        _serve_stdio(settings, fake, session, monkeypatch)

    operation.assert_called_once()
    assert routes.read_bytes() == before


def test_port_mode_stdio_is_not_checked(tmp_path, monkeypatch):
    from contextlib import ExitStack
    from dataclasses import replace

    settings, fake, _routes = _routing_case(tmp_path, "missing_proxy")
    settings = replace(settings, routing_mode="port")

    with ExitStack() as stack:
        operation = _tool_mocks(stack, "create_service")

        async def session():
            with pytest.raises(_ToolReached):
                await _call_tool("create_service", **_ROUTED_TOOLS["create_service"][1])

        _serve_stdio(settings, fake, session, monkeypatch)

    operation.assert_called_once()


@pytest.mark.parametrize("entry", ["http_request", "one_shot_cli"])
def test_requests_outside_a_stdio_server_are_not_checked(
    tmp_path, monkeypatch, capsys, entry
):
    import asyncio
    from contextlib import ExitStack
    from dataclasses import replace

    from oduflow import server
    from oduflow.docker_ops import system_ops

    settings, fake, _routes = _routing_case(tmp_path, "http_to_tls_without_acme")
    # An unauthenticated HTTP request resolves the single team.
    settings = replace(settings, allow_insecure_http=True)
    monkeypatch.setattr(server, "_serving_stdio_mcp", False)

    with ExitStack() as stack:
        operation = _tool_mocks(stack, "create_service")
        stack.enter_context(
            patch.object(server, "_get_settings", return_value=settings)
        )
        stack.enter_context(
            patch.object(system_ops, "get_client", return_value=fake.client)
        )
        kwargs = _ROUTED_TOOLS["create_service"][1]
        if entry == "http_request":
            stack.enter_context(
                patch.object(server.settings_module, "TRANSPORT", "http")
            )
            with pytest.raises(_ToolReached):
                asyncio.run(_call_tool("create_service", **kwargs))
        else:
            with pytest.raises(SystemExit):
                server._run_call(["create_service", json.dumps(kwargs)])
            assert "ERROR" in capsys.readouterr().err

    operation.assert_called_once()
    fake.client.containers.get.assert_not_called()


def _service_docker(image_digest):
    """A running service whose image moved on: update_service would replace it."""
    client = MagicMock()
    service = MagicMock()
    service.name = "oduflow-1-svc-redis"
    service.status = "running"
    service.labels = {"oduflow.service": "redis", "oduflow.team": "1"}
    service.attrs = {"Image": "sha256:old", "Config": {"Image": "redis:7"}}
    client.containers.get.return_value = service
    client.images.pull.return_value = MagicMock(id=image_digest)
    return client, service


def test_stdio_refuses_an_image_changing_service_update_before_the_pull(
    tmp_path, monkeypatch
):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    from oduflow.docker_ops import service_ops

    case = "http_to_tls_without_acme"
    settings, fake, routes = _routing_case(tmp_path, case)
    before = routes.read_bytes()
    svc_client, service = _service_docker("sha256:new")
    outcome = {}

    with ExitStack() as stack:
        get_client = stack.enter_context(
            patch.object(service_ops, "get_client", return_value=svc_client)
        )
        kwargs = {"name": "redis", "image": "redis:8"}

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("update_service", **kwargs)
            outcome["refused"] = str(refused.value)
            outcome["docker_calls"] = get_client.call_count
            _assert_proxy_and_routes_untouched(fake, routes, before)
            # The real update_service runs once Traefik matches again.
            _repair_proxy(fake, settings, case)
            get_client.side_effect = _ToolReached
            with pytest.raises(_ToolReached):
                await _call_tool("update_service", **kwargs)

        _serve_stdio(settings, fake, session, monkeypatch)

    assert "so update_service was refused" in outcome["refused"]
    assert outcome["docker_calls"] == 0
    svc_client.images.pull.assert_not_called()
    service.stop.assert_not_called()
    service.rename.assert_not_called()
    service.remove.assert_not_called()
    assert routes.read_bytes() == before


def test_stdio_refuses_an_environment_recreate_before_the_delete(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    from oduflow.docker_ops import client as docker_client
    from oduflow.docker_ops import env_ops

    case = "http_to_tls_acme"
    settings, fake, routes = _routing_case(tmp_path, case)
    before = routes.read_bytes()
    outcome = {}

    with ExitStack() as stack:
        env_client = stack.enter_context(
            patch.object(docker_client, "get_client", side_effect=_ToolReached)
        )
        delete = stack.enter_context(patch.object(env_ops, "delete_environment"))
        create = stack.enter_context(patch.object(env_ops, "create_environment"))

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("recreate_environment", env_name="feat")
            outcome["refused"] = str(refused.value)
            outcome["docker_calls"] = env_client.call_count
            _assert_proxy_and_routes_untouched(fake, routes, before)
            _repair_proxy(fake, settings, case)
            with pytest.raises(_ToolReached):
                await _call_tool("recreate_environment", env_name="feat")

        _serve_stdio(settings, fake, session, monkeypatch)

    assert "so recreate_environment was refused" in outcome["refused"]
    assert outcome["docker_calls"] == 0
    env_client.assert_called_once_with()
    delete.assert_not_called()
    create.assert_not_called()


@pytest.mark.parametrize(
    ("settings_mode", "expected", "absent"),
    [
        (
            "acme",
            [
                "it does not declare the letsencrypt resolver",
                "it does not mount the certificate store",
                "volume oduflow-traefik-acme is missing",
            ],
            [],
        ),
        (
            # Manual TLS declares the store without the resolver.
            "manual",
            [
                "it does not mount the certificate store",
                "volume oduflow-traefik-acme is missing",
            ],
            ["letsencrypt resolver"],
        ),
    ],
)
def test_stdio_refuses_a_proxy_without_the_resolver_or_store(
    tmp_path, monkeypatch, settings_mode, expected, absent
):
    """Entrypoints and redirect match; only the certificate setup differs."""
    from contextlib import ExitStack
    from dataclasses import replace

    from fastmcp.exceptions import ToolError

    from oduflow.docker_ops import system_ops
    from tests.test_traefik_tls import ProxyDocker, _mode_settings, _traefik_settings

    base = replace(
        _traefik_settings(tmp_path / "etc", True),
        base_data_dir=str(tmp_path / "data"),
    )
    settings = _mode_settings(base, settings_mode)
    fake = ProxyDocker(settings, proxy_mode="manual_noacme")
    routes = tmp_path / "etc" / "traefik-dynamic" / "oduflow.yml"
    system_ops._write_traefik_dynamic_config(
        _mode_settings(base, "manual_noacme"), str(routes), upstream_host="oduflow"
    )
    before = routes.read_bytes()
    messages = []

    with ExitStack() as stack:
        operation = _tool_mocks(stack, "create_service")

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("create_service", **_ROUTED_TOOLS["create_service"][1])
            messages.append(str(refused.value))

        _serve_stdio(settings, fake, session, monkeypatch)

    problems = messages[0].split(": ", 1)[1]
    for text in expected:
        assert text in problems
    for text in absent:
        assert text not in problems
    assert "websecure" not in problems
    operation.assert_not_called()
    _assert_proxy_and_routes_untouched(fake, routes, before)


def _prod_team_settings(settings):
    from dataclasses import replace

    team = replace(
        settings.teams["1"],
        data_dir=str(settings.base_data_dir),
        production_token="p" * 40,
    )
    return replace(settings, prod_enabled=True, teams={"1": team})


def test_stdio_restart_production_with_routing_drift_is_refused(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    from oduflow.docker_ops import production_ops

    settings, fake, routes = _routing_case(tmp_path, "http_to_tls_without_acme")
    settings = _prod_team_settings(settings)
    before = routes.read_bytes()
    container = MagicMock(status="running")
    container.labels = {
        settings.managed_label: "true",
        settings.team_label: "1",
        "oduflow.prod": "true",
        "oduflow.prod_name": "shop",
    }
    outcome = {}

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch("oduflow.production_registry.get_production", return_value={}))
        enter(patch.object(production_ops, "get_client"))
        enter(
            patch.object(production_ops, "_require_container", return_value=container)
        )
        enter(patch.object(production_ops, "_check_production_storage"))
        enter(patch.object(production_ops, "_has_routing_drift", return_value=True))
        reconfigure = enter(patch.object(production_ops, "reconfigure_production"))

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("restart_production", name="shop")
            outcome["refused"] = str(refused.value)

        _serve_stdio(settings, fake, session, monkeypatch)

    assert "so restart_production was refused" in outcome["refused"]
    reconfigure.assert_not_called()
    container.restart.assert_not_called()
    _assert_proxy_and_routes_untouched(fake, routes, before)


def test_stdio_switch_branch_is_refused_before_the_fetch(tmp_path, monkeypatch):
    from contextlib import ExitStack

    from fastmcp.exceptions import ToolError

    from oduflow import git_ops
    from oduflow.docker_ops import env_ops

    settings, fake, routes = _routing_case(tmp_path, "tls_to_http")
    before = routes.read_bytes()
    env = MagicMock(status="running", id="e" * 64)
    env.labels = {"oduflow.git_branch": "feat"}
    env_client = MagicMock()
    env_client.containers.get.return_value = env
    outcome = {}

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch.object(env_ops, "get_client", return_value=env_client))
        enter(patch.object(env_ops, "_assert_team_owns"))
        enter(patch.object(git_ops, "is_git_repository", return_value=True))
        fetch = enter(patch.object(git_ops, "fetch_branch"))
        update = enter(patch.object(env_ops, "update_environment"))
        enter(patch("oduflow.server._wake_for_work", return_value=""))

        async def session():
            with pytest.raises(ToolError) as refused:
                await _call_tool("switch_branch", env_name="feat", branch="next")
            outcome["refused"] = str(refused.value)

        _serve_stdio(settings, fake, session, monkeypatch)

    assert "so switch_branch was refused" in outcome["refused"]
    fetch.assert_not_called()
    update.assert_not_called()
    env_client.containers.run.assert_not_called()
    _assert_proxy_and_routes_untouched(fake, routes, before)


def test_stdio_sync_production_mcp_reports_the_refusal(tmp_path, monkeypatch):
    """The tool reports per production, so the refusal arrives as its JSON."""
    from contextlib import ExitStack

    from oduflow import production_mcp

    settings, fake, routes = _routing_case(tmp_path, "http_to_tls_acme")
    settings = _prod_team_settings(settings)
    before = routes.read_bytes()
    container = MagicMock(status="running")
    container.labels = {
        settings.managed_label: "true",
        settings.team_label: "1",
        "oduflow.prod": "true",
        "oduflow.prod_name": "shop",
    }
    container.attrs = {"Mounts": [{"Destination": production_mcp.MOUNT + "/odumcp"}]}
    outcome = {}

    with ExitStack() as stack:
        enter = stack.enter_context
        enter(patch("oduflow.production_registry.get_production", return_value={}))
        enter(patch("oduflow.docker_ops.client.get_client"))
        enter(
            patch(
                "oduflow.docker_ops.production_ops._get_container",
                return_value=container,
            )
        )
        enter(
            patch.object(production_mcp, "repository_provides_addon", return_value=True)
        )
        prepare = enter(patch.object(production_mcp, "prepare_addon"))
        reconfigure = enter(
            patch("oduflow.docker_ops.production_ops.reconfigure_production")
        )

        async def session():
            outcome["result"] = json.loads(
                await _call_tool("sync_production_mcp", name="shop")
            )

        _serve_stdio(settings, fake, session, monkeypatch)

    [entry] = outcome["result"]["productions"]
    assert entry["status"] == "failed"
    assert "so sync_production_mcp was refused" in entry["error"]
    prepare.assert_not_called()
    reconfigure.assert_not_called()
    _assert_proxy_and_routes_untouched(fake, routes, before)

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

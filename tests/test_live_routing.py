"""End-to-end routing on the enrolled Docker host."""

import re
import socket
import time
from contextlib import ExitStack, closing
from dataclasses import replace
from pathlib import Path

import httpx
import pytest

from oduflow.docker_ops import env_ops, odoo_ops, service_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.env_credentials import load_credentials
from oduflow.errors import FlowError
from oduflow.naming import get_filestore_paths, get_team_network_name

pytestmark = pytest.mark.integration


def _traefik_on_supported_engine(live_environment):
    isolated, original = live_environment
    with closing(get_client()) as client:
        if not env_ops._supports_loopback_publication(client):
            pytest.skip("Loopback publication needs Docker Engine 28.0.0 or later")
    team = replace(original, hostname="dev.qa.test")
    settings = replace(
        isolated,
        teams={team.team_id: team},
        routing_mode="traefik",
        routing_tls=False,
        public_scheme_setting="http",
        allow_local_path=True,
    )
    system_ops.init_system(settings)
    return settings, team


def test_each_environment_serves_its_database_on_both_addresses(
    live_environment, tmp_path
):
    settings, team = _traefik_on_supported_engine(live_environment)
    ports = set()
    with (
        closing(get_client()) as client,
        httpx.Client(trust_env=False, timeout=10) as web,
    ):
        for name in ("first", "second"):
            checkout = tmp_path / name
            checkout.mkdir()
            result = env_ops.create_environment(
                settings,
                team,
                "main",
                "",
                "odoo:19.0",
                env_name=name,
                local_path=str(checkout),
            )
            port = result["local_port"]
            assert port not in ports
            ports.add(port)
            assert result["local_url"] == f"http://127.0.0.1:{port}"
            host = f"{name}.{team.hostname}"
            assert result["url"] == f"http://{host}"
            container = client.containers.get(result["odoo_container"])
            assert container.ports["8069/tcp"] == [
                {"HostIp": "127.0.0.1", "HostPort": str(port)}
            ]
            session = odoo_ops.connect_as_user(settings, team, name, "admin")
            for origin, headers in (
                (result["local_url"], {}),
                ("http://127.0.0.1:80", {"Host": host}),
            ):
                response = web.post(
                    origin + "/web/session/get_session_info",
                    headers={**headers, "Cookie": f"session_id={session['sid']}"},
                    json={"jsonrpc": "2.0", "method": "call", "params": {}, "id": 1},
                )
                response.raise_for_status()
                assert response.json()["result"]["db"] == result["database"]


def _odoo_shell(settings, team, code):
    result = odoo_ops.run_odoo_shell(settings, team, "main", code)
    assert result["exit_code"] == 0, result["output"]
    return result["output"]


def _assert_local_admin_login_uses_public_links(settings, team, result, expected_url):
    with closing(get_client()) as client:
        container = client.containers.get(result["odoo_container"])
        readiness = env_ops._wait_for_container_odoo_ready(
            container, result["database"]
        )
    assert readiness.ready, readiness
    local_login = result["local_url"] + "/web/login"
    with httpx.Client(trust_env=False, timeout=10) as web:
        login = web.get(
            local_login, params={"db": result["database"]}, follow_redirects=True
        )
        login.raise_for_status()
        csrf = re.search(r'name="csrf_token"\s+value="([^"]+)"', login.text)
        assert csrf, login.text
        response = web.post(
            local_login,
            data={
                "csrf_token": csrf[1],
                "login": "admin",
                "password": "loopback-test-password",
            },
        )
        assert response.is_redirect, (response.status_code, response.text)
        session = web.post(
            result["local_url"] + "/web/session/get_session_info",
            json={"jsonrpc": "2.0", "method": "call", "params": {}, "id": 1},
        )
        assert session.json()["result"]["username"] == "admin"

    proof = _odoo_shell(
        settings,
        team,
        "ICP = env['ir.config_parameter'].sudo()\n"
        "print('canonical=' + ICP.get_param('web.base.url'))\n"
        "print('freeze=' + ICP.get_param('web.base.url.freeze'))\n"
        "partner = env.ref('base.user_admin').partner_id\n"
        "print('link=' + partner.with_context(signup_force_type_in_url='reset')"
        "._get_signup_url())",
    )
    assert f"canonical={expected_url}\n" in proof
    assert "freeze=True\n" in proof
    assert f"link={expected_url}/web/reset_password?" in proof


@pytest.mark.parametrize("legacy", [False, True])
def test_regular_local_admin_login_preserves_canonical_url(
    live_environment, tmp_path, monkeypatch, legacy
):
    settings, team = _traefik_on_supported_engine(live_environment)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    with monkeypatch.context() as setup:
        if legacy:
            setup.setattr(
                env_ops, "_supports_loopback_publication", lambda client: False
            )
        result = env_ops.create_environment(
            settings,
            team,
            "main",
            "",
            "odoo:19.0",
            local_path=str(checkout),
            auto_install_modules=["auth_signup"],
        )
    _odoo_shell(
        settings,
        team,
        "env.ref('base.user_admin').write({'password': 'loopback-test-password'})",
    )
    if legacy:
        assert "local_url" not in result
        result = env_ops.update_environment(settings, team, "main", pull_image=False)
    _assert_local_admin_login_uses_public_links(settings, team, result, result["url"])

    result = env_ops.update_environment(
        settings, team, "main", pull_image=False, hostname_override="renamed"
    )
    assert result["url"] == "http://renamed.qa.test"
    _assert_local_admin_login_uses_public_links(settings, team, result, result["url"])

    pinned = "https://pinned.qa.test"
    _odoo_shell(
        settings,
        team,
        f"env['ir.config_parameter'].sudo().set_param('web.base.url', {pinned!r})",
    )
    result = env_ops.update_environment(
        settings, team, "main", pull_image=False, hostname_override="after-pin"
    )
    _assert_local_admin_login_uses_public_links(settings, team, result, pinned)


@pytest.mark.parametrize(
    "operation", [env_ops.update_environment, env_ops.recreate_environment]
)
def test_host_listener_preflight_preserves_container_database_and_filestore(
    live_environment, tmp_path, monkeypatch, operation
):
    settings, team = _traefik_on_supported_engine(live_environment)
    checkout = tmp_path / "checkout"
    checkout.mkdir()
    with monkeypatch.context() as setup:
        setup.setattr(env_ops, "_supports_loopback_publication", lambda client: False)
        initial = env_ops.create_environment(
            settings, team, "main", "", "odoo:19.0", local_path=str(checkout)
        )
    _odoo_shell(
        settings,
        team,
        "env['ir.config_parameter'].sudo().set_param('test.port_preflight', 'retained')",
    )
    filestore = Path(get_filestore_paths("main", team.workspaces_dir)["merged"])
    marker = filestore / "preflight-marker"
    marker.write_text("retained")
    with closing(get_client()) as client, socket.socket() as listener:
        original = client.containers.get(initial["odoo_container"])
        listener.bind(("127.0.0.1", 0))
        listener.listen()
        busy = listener.getsockname()[1]
        scope = replace(team, port_range_start=busy, port_range_end=busy + 1)
        with pytest.raises(FlowError, match="No free ports"):
            operation(settings, scope, "main")
        unchanged = client.containers.get(initial["odoo_container"])
        assert unchanged.id == original.id
        assert unchanged.status == "running"
        assert env_ops.get_env_base_url(settings, team, "main")[0] == initial["url"]
        creds = load_credentials("main", team.workspaces_dir, settings.db_user)
        assert (
            system_ops._exec_sql(
                client,
                settings,
                "SELECT value FROM ir_config_parameter WHERE key = 'test.port_preflight'",
                db=initial["database"],
                user=creds["pg_user"],
            )
            == "retained"
        )
        assert marker.read_text() == "retained"

        scope = replace(scope, port_range_end=busy + 10)
        result = operation(settings, scope, "main")
        assert busy < result["local_port"] < busy + 10


def test_same_name_in_two_teams_routes_to_the_right_network(live_environment, tmp_path):
    isolated, original = live_environment
    teams = {}
    for uid in ("1", "2"):
        root = tmp_path / ("team_" + uid)
        root.mkdir()
        teams[uid] = replace(
            original,
            team_id=uid,
            data_dir=str(root),
            hostname=f"t{uid}.qa.test",
            port_registry_path=str(root / "ports.json"),
            hostname_registry_path=str(root / "hostnames.json"),
        )
    settings = replace(
        isolated,
        teams=teams,
        routing_mode="traefik",
        routing_tls=True,
        routing_tls_auto=False,
    )
    system_ops.init_system(settings)
    client = get_client()
    # tls={} deliberately uses Traefik's generated certificate; do not request
    # a public certificate for the private fixture domains.
    with (
        ExitStack() as cleanup,
        httpx.Client(verify=False, trust_env=False, timeout=2) as web,
    ):
        for uid, team in teams.items():
            service = service_ops.create_service(
                settings,
                team,
                "files",
                "busybox:1.36.1",
                8123,
                env_vars={"TENANT": uid},
                command=[
                    "sh",
                    "-ec",
                    'mkdir /www; echo "$TENANT" >/www/proof; exec httpd -f -p 8123 -h /www',
                ],
            )
            cleanup.callback(
                service_ops.delete_service, settings, team, "files", save_preset=False
            )
            network = get_team_network_name(uid, settings.prefix)
            assert set(
                client.containers.get(service["container_name"]).attrs[
                    "NetworkSettings"
                ]["Networks"]
            ) == {network}
            assert (
                network
                in client.containers.get(settings.traefik_container).attrs[
                    "NetworkSettings"
                ]["Networks"]
            )
            assert service["url"] == f"https://files.{team.hostname}"
        for uid, team in teams.items():
            headers = {"Host": "files." + team.hostname}
            deadline = time.monotonic() + 30
            while True:
                try:
                    response = web.get("https://127.0.0.1/proof", headers=headers)
                except (httpx.ConnectError, httpx.TimeoutException):
                    if time.monotonic() >= deadline:
                        raise
                else:
                    if response.status_code == 200:
                        assert response.text == uid + "\n"
                        break
                    assert time.monotonic() < deadline, response.status_code
                time.sleep(0.25)
            redirect = web.get("http://127.0.0.1/proof", headers=headers)
            assert (
                redirect.is_redirect
                and redirect.headers["location"]
                == f"https://files.{team.hostname}/proof"
            )

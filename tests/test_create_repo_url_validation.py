"""A create's repository URL is validated in the ops layer, not per caller.

``git_ops.validate_repo_url`` checks the scheme and applies the SSRF guard
(loopback, link-local, unspecified), and every repo-URL entry point called it
— except the dashboard's ``POST /api/environments/create``, which handed the
body's value straight to ``env_ops.create_environment`` and on to
``git clone``. Two consequences:

* the host cloned anything the server process could read — another team's
  checkout under the predictable workspaces path, a ``file://`` URL, the
  cloud metadata endpoint — and mounted the result into the caller's own
  environment;
* with a value that is a git *option* rather than a URL
  (``--upload-pack=<cmd> #``) and an env_name holding a ``:``, the
  destination path became the only positional git saw, so it was taken as the
  repository and the transport ran the supplied program.

The validation now lives in ``env_ops.create_environment``, which every
caller shares, and ``_clone_repo`` passes ``--`` so neither positional can be
read as an option.
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from oduflow.docker_ops import env_ops
from oduflow.errors import FlowError
from oduflow.settings import Settings, TeamSettings

_SCHEME = "Unsupported repository URL"
_SSRF = "refusing the request to prevent SSRF"

# Each of these reached `git clone` unchecked. The expected message is part of
# the case: a 400 alone proves nothing, since an unreachable Docker daemon
# answers 400 too.
REFUSED_URLS = [
    # Another team's checkout: the path is predictable from the data dir.
    ("/srv/oduflow/team_2/workspaces/feature-x/repo", _SCHEME),
    ("file:///srv/oduflow/team_2/workspaces/feature-x/repo", _SCHEME),
    # SSRF, including the cloud metadata endpoint.
    ("http://127.0.0.1:8000/internal", _SSRF),
    ("https://localhost/x.git", _SSRF),
    ("http://169.254.169.254/latest/meta-data/", _SSRF),
    ("http://[::1]/x.git", _SSRF),
    # Not a URL at all but a git option: the transport runs the program.
    ("--upload-pack=touch /tmp/pwned #", _SCHEME),
    ("--config=core.sshCommand=touch /tmp/pwned", _SCHEME),
    ("-u", _SCHEME),
]

ACCEPTED_URLS = [
    "https://github.com/acme/odoo.git",
    "https://example.com:8443/acme/odoo.git",
    "git@github.com:acme/odoo.git",
    "ssh://git@github.com/acme/odoo.git",
    # A private git server stays allowed (allow_private=True); see
    # tests/test_url_safety.py for the guard itself.
    "http://10.1.2.3/acme/odoo.git",
]


def _team(tmp_path) -> TeamSettings:
    return TeamSettings(
        team_id="1",
        hostname="example.com",
        data_dir=str(tmp_path),
        port_registry_path=str(tmp_path / "ports.json"),
        port_range_start=50000,
        port_range_end=50100,
    )


def _settings(team: TeamSettings) -> Settings:
    return Settings(
        base_data_dir=team.data_dir,
        db_user="odoo",
        db_password="odoo",
        teams={team.team_id: team},
    )


class TestTheOpsLayerValidates:
    @pytest.mark.parametrize(("url", "message"), REFUSED_URLS)
    def test_refuses_before_any_work_is_started(self, tmp_path, url, message):
        team = _team(tmp_path)
        with (
            patch.object(env_ops, "_create_environment_impl") as provision,
            patch.object(env_ops, "reserve_environment_slot") as reserve,
            patch.object(env_ops, "get_client") as client,
            pytest.raises(FlowError, match=re.escape(message)),
        ):
            env_ops.create_environment(
                _settings(team), team, "feature-a", url, "odoo:19.0"
            )
        # Nothing provisioned, no slot taken, Docker never consulted.
        provision.assert_not_called()
        reserve.assert_not_called()
        client.assert_not_called()

    @pytest.mark.parametrize("url", ACCEPTED_URLS)
    def test_accepts_the_real_forms(self, tmp_path, url):
        team = _team(tmp_path)
        with (
            # The host guard resolves the name, so an accepted form would make
            # this unit test depend on working DNS. Patched out here as
            # tests/test_ssh_keys.py does; the guard itself is exercised by
            # REFUSED_URLS (literal addresses only) and tests/test_url_safety.py.
            patch("oduflow.url_safety.assert_allowed_host"),
            patch.object(
                env_ops, "_create_environment_impl", return_value={"url": "http://x"}
            ) as provision,
            patch.object(env_ops, "get_client") as client,
        ):
            client.return_value.containers.get.side_effect = _not_found()
            env_ops.create_environment(
                _settings(team), team, "feature-a", url, "odoo:19.0"
            )
        provision.assert_called_once()

    def test_a_live_mount_has_no_url_to_validate(self, tmp_path):
        """local_path never clones, so an empty repo_url must still be fine."""
        team = _team(tmp_path)
        with (
            patch.object(
                env_ops, "_create_environment_impl", return_value={"url": "http://x"}
            ) as provision,
            patch.object(env_ops, "get_client") as client,
        ):
            client.return_value.containers.get.side_effect = _not_found()
            env_ops.create_environment(
                _settings(team),
                team,
                "feature-a",
                "",
                "odoo:19.0",
                local_path=str(tmp_path / "checkout"),
            )
        provision.assert_called_once()


def _not_found():
    import docker

    return docker.errors.NotFound("missing")


class TestRecreateChecksBeforeItDestroys:
    """recreate_environment replays the *recorded* URL, and the records written
    before this gate existed can hold a value it now refuses. The check has to
    run before delete_environment: after it, the working environment is already
    gone and the recreate has nothing left to rebuild from."""

    @staticmethod
    def _stub_prechecks(monkeypatch, labels):
        import oduflow.docker_ops.client as docker_client
        from oduflow.docker_ops import system_ops

        container = SimpleNamespace(labels=labels, attrs={})
        containers = SimpleNamespace(
            get=lambda name: container, list=lambda *, sparse: []
        )
        client = SimpleNamespace(containers=containers)
        monkeypatch.setattr(docker_client, "get_client", lambda: client)
        monkeypatch.setattr(
            env_ops, "_reconcile_environment_hostname_for_update", lambda *a, **k: None
        )
        monkeypatch.setattr(system_ops, "estimate_new_db_bytes", lambda *a, **k: 0)
        monkeypatch.setattr(system_ops, "check_disk_space", lambda *a, **k: None)
        monkeypatch.setattr(system_ops, "check_db_quota", lambda *a, **k: None)
        monkeypatch.setattr(
            env_ops.secret_store, "resolve_env_secrets", lambda *a, **k: {}
        )
        monkeypatch.setattr(env_ops, "_ensure_system_ready", lambda *a, **k: None)

    def test_a_refused_recorded_url_leaves_the_environment_standing(
        self, tmp_path, monkeypatch
    ):
        team = _team(tmp_path)
        self._stub_prechecks(
            monkeypatch,
            {"oduflow.repo": "file:///srv/oduflow/team_2/workspaces/x/repo"},
        )
        with (
            patch.object(env_ops, "delete_environment") as delete,
            patch.object(env_ops, "create_environment") as create,
            pytest.raises(FlowError, match=re.escape(_SCHEME)),
        ):
            env_ops.recreate_environment(_settings(team), team, "feature-a")
        delete.assert_not_called()
        create.assert_not_called()

    def test_a_live_mounted_environment_still_recreates(self, tmp_path, monkeypatch):
        """Its recorded repo value is the host path, which never gets cloned."""
        (tmp_path / "checkout").mkdir()
        team = _team(tmp_path)
        self._stub_prechecks(
            monkeypatch,
            {
                "oduflow.repo": str(tmp_path / "checkout"),
                "oduflow.local_path": str(tmp_path / "checkout"),
            },
        )
        with (
            patch.object(env_ops, "delete_environment"),
            patch.object(
                env_ops, "create_environment", return_value={"env_name": "feature-a"}
            ) as create,
        ):
            env_ops.recreate_environment(_settings(team), team, "feature-a")
        create.assert_called_once()


class TestCloneArgv:
    def test_the_positionals_are_separated_by_a_double_dash(self, tmp_path):
        """The destination is the only positional git sees if the URL ever
        parses as an option, and a path holding ":" passes clone's existence
        pre-check as though it were a URL."""
        team = _team(tmp_path)
        with patch.object(env_ops.subprocess, "run") as run:
            env_ops._clone_repo(
                "https://github.com/acme/odoo.git",
                "19.0",
                str(tmp_path / "a:b" / "repo"),
                team,
            )
        argv = run.call_args.args[0]
        assert "--" in argv
        assert argv.index("--") == len(argv) - 3
        assert argv[-2:] == [
            "https://github.com/acme/odoo.git",
            str(tmp_path / "a:b" / "repo"),
        ]


class TestDashboardCreateRoute:
    @staticmethod
    def _client(tmp_path):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        from oduflow.locking import LockManager
        from oduflow.web_ui import mount_web_ui

        team = TeamSettings(team_id="1", hostname="example.com", data_dir=str(tmp_path))
        settings = Settings(
            routing_mode="traefik",
            routing_tls=False,
            base_data_dir=str(tmp_path),
            teams={"1": team},
        )
        app = Starlette()
        mount_web_ui(app, lambda: settings, LockManager())
        return TestClient(app)

    @pytest.mark.parametrize(("url", "message"), REFUSED_URLS)
    def test_refuses_the_body_value(self, tmp_path, url, message):
        client = self._client(tmp_path)

        with patch.object(env_ops, "_create_environment_impl") as provision:
            response = client.post(
                "/api/environments/create",
                json={
                    "branch": "feature-a",
                    "repo_url": url,
                    "odoo_image": "odoo:19.0",
                },
            )

        assert response.status_code == 400, response.json()
        # The reason, not just the status: Docker being unreachable in this
        # environment would otherwise make the assertion pass by accident.
        assert message in response.json()["error"]
        provision.assert_not_called()

    def test_refuses_a_url_coming_from_template_metadata(self, tmp_path):
        """The route fills repo_url from the template when the body omits it,
        so that value needs the same check."""
        import json
        import os

        client = self._client(tmp_path)
        team = TeamSettings(team_id="1", hostname="example.com", data_dir=str(tmp_path))
        metadata_path = team.get_template_metadata_path("base")
        os.makedirs(os.path.dirname(metadata_path), exist_ok=True)
        with open(metadata_path, "w") as f:
            json.dump(
                {
                    "repo_url": "file:///srv/oduflow/team_2/workspaces/x/repo",
                    "odoo_image": "odoo:19.0",
                },
                f,
            )

        with patch.object(env_ops, "_create_environment_impl") as provision:
            response = client.post(
                "/api/environments/create",
                json={"branch": "feature-a", "template_name": "base"},
            )

        assert response.status_code == 400, response.json()
        assert _SCHEME in response.json()["error"]
        provision.assert_not_called()


def test_the_mcp_tool_still_validates_too(tmp_path):
    """The tool-level check stays: it reports the error before the lock."""
    from fastmcp.exceptions import ToolError
    from tool_helpers import call_tool

    import oduflow.server as server

    team = _team(tmp_path)
    with (
        patch.object(server, "_settings", _settings(team)),
        patch.object(server, "_resolve_team", return_value=team),
        patch.object(server.env_ops, "adopt_existing_environment", return_value=None),
        patch.object(server.env_ops, "create_environment") as create,
        pytest.raises(ToolError),
    ):
        call_tool(
            "create_environment",
            branch="feature-a",
            repo_url="http://169.254.169.254/latest/meta-data/",
            odoo_image="odoo:19.0",
        )
    create.assert_not_called()

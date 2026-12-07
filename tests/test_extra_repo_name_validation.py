"""An extra-repo name is a path component, so every entry point validates it.

``validate_extra_repo_name`` allows only ``[a-zA-Z0-9_-]{1,63}``, but it used
to be called in four places while some twenty-five others joined the name into
a path verbatim. A team-level MCP user could therefore call
``delete_extra_repo(name="/srv/oduflow/team_2")`` — an absolute name replaces
the base directory in ``os.path.join`` outright — and the two ``shutil.rmtree``
calls on the delete path removed another team's whole data directory, or any
directory the server user (root by default) can remove. The same unchecked
name let ``ensure_shared_checkout`` run ``git worktree add`` inside another
team's repository and bind-mount the result into this team's container, and
let the fetch path run ``git -C <arbitrary dir>``.

These tests pin the guard at each entry point, and — the part that matters —
that the directory a hostile name points at is still there afterwards.
"""

from __future__ import annotations

import json
import os
from unittest.mock import patch

import pytest

from oduflow import extra_addons
from oduflow.settings import Settings, TeamSettings

# Absolute names replace the base in os.path.join; "../" walks out of it;
# everything else here is simply not a legal path component for this namespace.
BAD_NAMES = [
    "../../team_2",
    "/srv/oduflow/team_2",
    "a/b",
    "..",
    ".",
    "x.y",
    "",
    "a" * 64,
]


def _team(tmp_path, team_id="1") -> TeamSettings:
    return TeamSettings(
        team_id=team_id,
        data_dir=str(tmp_path / f"team_{team_id}"),
        port_registry_path=str(tmp_path / f"team_{team_id}" / "ports.json"),
        port_range_start=50000,
        port_range_end=50100,
    )


def _ui_team(tmp_path) -> TeamSettings:
    return TeamSettings(team_id="1", hostname="example.com", data_dir=str(tmp_path))


def _dashboard_client(tmp_path):
    """The dashboard REST API, with no environment work actually reachable."""
    from starlette.applications import Starlette
    from starlette.testclient import TestClient

    from oduflow.locking import LockManager
    from oduflow.web_ui import mount_web_ui

    team = _ui_team(tmp_path)
    settings = Settings(
        routing_mode="traefik",
        routing_tls=False,
        base_data_dir=str(tmp_path),
        teams={"1": team},
    )
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    return TestClient(app)


def _settings(team: TeamSettings) -> Settings:
    return Settings(
        base_data_dir=team.data_dir,
        db_user="odoo",
        db_password="odoo",
        teams={team.team_id: team},
    )


class TestEveryEntryPointValidates:
    """One case per public function that joins the name into a path."""

    @pytest.mark.parametrize("name", BAD_NAMES)
    @pytest.mark.parametrize(
        "call",
        [
            pytest.param(
                lambda t, s, n: extra_addons.delete_extra_repo(s, t, n), id="delete"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.fetch_extra_repo(t, n), id="fetch"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.is_local_repo(t, n), id="is_local"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.is_extra_repo_protected(t, n),
                id="is_protected",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.protect_extra_repo(t, n), id="protect"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.unprotect_extra_repo(t, n), id="unprotect"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.branch_usage(s, t, n), id="branch_usage"
            ),
            pytest.param(
                lambda t, s, n: extra_addons.ensure_shared_checkout(t, n, "19.0"),
                id="ensure_shared_checkout",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.ensure_branch_revision(t, n, "19.0"),
                id="ensure_branch_revision",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.track_branches(t, n, ["19.0"]),
                id="track_branches",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.track_branch(t, n, "19.0"),
                id="track_branch",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.refresh_remote_branches(t, n),
                id="refresh_remote_branches",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.untrack_branch(s, t, n, "19.0"),
                id="untrack_branch",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.create_worktree(t, n, "19.0", "/tmp/wt"),
                id="create_worktree",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.remove_worktree(t, n, "/tmp/wt"),
                id="remove_worktree",
            ),
            pytest.param(
                lambda t, s, n: extra_addons.pull_extra_worktree(
                    t, n, "19.0", "/tmp/wt"
                ),
                id="pull_extra_worktree",
            ),
        ],
    )
    def test_refuses_a_name_that_is_not_a_path_component(self, tmp_path, call, name):
        team = _team(tmp_path)
        with pytest.raises(ValueError, match="Invalid repo name"):
            call(team, _settings(team), name)


class TestTheDirectorySurvives:
    """The point of the guard: nothing outside the team's repositories is
    touched, and the caller gets a clear refusal rather than a masked error
    after the damage."""

    @pytest.mark.parametrize("spelling", ["absolute", "traversal"])
    def test_delete_leaves_another_teams_data_dir_in_place(self, tmp_path, spelling):
        victim = _team(tmp_path, "2")
        os.makedirs(os.path.join(victim.workspaces_dir, "feature-x", "filestore"))
        os.makedirs(victim.shared_repos_dir)

        attacker = _team(tmp_path, "1")
        os.makedirs(attacker.shared_repos_dir)
        name = (
            victim.data_dir
            if spelling == "absolute"
            else os.path.relpath(victim.data_dir, attacker.shared_repos_dir)
        )
        # The name really does resolve onto the victim, so the test would fail
        # loudly if the join semantics ever changed under it.
        assert os.path.realpath(
            os.path.join(attacker.shared_repos_dir, name)
        ) == os.path.realpath(victim.data_dir)

        with pytest.raises(ValueError, match="Invalid repo name"):
            extra_addons.delete_extra_repo(_settings(attacker), attacker, name)

        assert os.path.isdir(
            os.path.join(victim.workspaces_dir, "feature-x", "filestore")
        )

    def test_the_repo_lock_key_cannot_leave_the_teams_repositories(self, tmp_path):
        """The key is a resolved path, so an escaping name used to serialise
        against a lock outside the team — no mutual exclusion at all."""
        team = _team(tmp_path)
        with pytest.raises(ValueError, match="Invalid repo name"):
            with extra_addons._repo_operation_lock(team, "../../team_2"):
                pass


class TestValidNamesStillWork:
    def test_the_markers_round_trip(self, tmp_path):
        team = _team(tmp_path)
        os.makedirs(os.path.join(team.shared_repos_dir, "enterprise"))

        assert extra_addons.is_extra_repo_protected(team, "enterprise") is False
        extra_addons.protect_extra_repo(team, "enterprise")
        assert extra_addons.is_extra_repo_protected(team, "enterprise") is True
        extra_addons.unprotect_extra_repo(team, "enterprise")
        assert extra_addons.is_extra_repo_protected(team, "enterprise") is False

    @pytest.mark.parametrize("name", ["enterprise", "custom-themes", "oca_web", "a"])
    def test_ordinary_names_are_accepted(self, tmp_path, name):
        team = _team(tmp_path)
        # No directory on disk: a legal name must get past validation and fail
        # (or answer) on the filesystem state instead.
        assert extra_addons.is_local_repo(team, name) is False


class TestBoundaryValidator:
    def test_rejects_a_bad_repo_name(self):
        with pytest.raises(ValueError, match="Invalid repo name"):
            extra_addons.validate_extra_addons({"../../team_2": "19.0"})

    @pytest.mark.parametrize("branch", ["--upload-pack=x", "", "a..b", "x~1"])
    def test_rejects_a_bad_branch(self, branch):
        with pytest.raises(ValueError, match="Invalid branch name"):
            extra_addons.validate_extra_addons({"enterprise": branch})

    def test_returns_a_valid_mapping_unchanged(self):
        mapping = {"enterprise": "19.0", "custom-themes": "feature/x"}
        assert extra_addons.validate_extra_addons(mapping) == mapping


class TestInputBoundaries:
    @pytest.mark.parametrize("module", ["server", "web_ui"])
    def test_the_string_form_is_validated(self, module):
        import importlib

        parse = getattr(
            importlib.import_module(f"oduflow.{module}"), "_parse_extra_addons"
        )
        assert parse("enterprise:19.0") == {"enterprise": "19.0"}
        with pytest.raises(ValueError, match="Invalid repo name"):
            parse("/srv/oduflow/team_2:19.0")

    def test_the_dashboard_mapping_form_is_validated(self, tmp_path):
        """api_create takes extra_addons as a mapping too, which skips
        _parse_extra_addons entirely."""
        client = _dashboard_client(tmp_path)

        with patch("oduflow.web_ui.env_ops.create_environment") as create:
            response = client.post(
                "/api/environments/create",
                json={
                    "branch": "feature-x",
                    "repo_url": "https://example.com/x.git",
                    "odoo_image": "odoo:19.0",
                    "extra_addons": {"/srv/oduflow/team_2": "19.0"},
                },
            )

        assert response.status_code == 400
        assert "Invalid repo name" in response.json()["error"]
        create.assert_not_called()

    def test_a_templates_metadata_mapping_is_validated(self, tmp_path):
        """The template's own extras are used when the request names none, so
        that mapping reaches the same mounts and needs the same check."""
        client = _dashboard_client(tmp_path)
        team = _ui_team(tmp_path)
        metadata_path = team.get_template_metadata_path("base")
        os.makedirs(os.path.dirname(metadata_path), exist_ok=True)
        with open(metadata_path, "w") as f:
            json.dump(
                {
                    "repo_url": "https://example.com/x.git",
                    "odoo_image": "odoo:19.0",
                    "extra_addons": {"../../team_2": "19.0"},
                },
                f,
            )

        with patch("oduflow.web_ui.env_ops.create_environment") as create:
            response = client.post(
                "/api/environments/create",
                json={"branch": "feature-x", "template_name": "base"},
            )

        assert response.status_code == 400
        assert "Invalid repo name" in response.json()["error"]
        create.assert_not_called()

    @pytest.mark.parametrize("action", ["pull", "protect", "unprotect", "delete"])
    def test_a_rejected_name_is_a_bad_request_not_a_server_error(
        self, tmp_path, action
    ):
        """The refusal is deliberate input validation, so the repo routes must
        surface it as 400 instead of masking it behind "Internal server
        error." (which is what an unhandled ValueError would produce)."""
        client = _dashboard_client(tmp_path)
        response = client.post(f"/api/extra-repos/x.y/{action}")
        assert response.status_code == 400
        assert "Invalid repo name" in response.json()["error"]


class TestTheMountChokepoint:
    def test_refuses_before_touching_git(self, tmp_path):
        """ensure_shared_checkout is where a dev mount is materialised, so the
        refusal has to land before any git subprocess runs."""
        team = _team(tmp_path)
        with (
            patch.object(extra_addons.subprocess, "run") as run,
            pytest.raises(ValueError, match="Invalid repo name"),
        ):
            extra_addons.ensure_shared_checkout(team, "/srv/oduflow/team_2", "19.0")
        run.assert_not_called()

    def test_a_valid_name_still_reaches_the_filesystem_check(self, tmp_path):
        from oduflow.errors import NotFoundError

        team = _team(tmp_path)
        os.makedirs(team.shared_repos_dir)
        with pytest.raises(NotFoundError, match="not found"):
            extra_addons.ensure_shared_checkout(team, "enterprise", "19.0")

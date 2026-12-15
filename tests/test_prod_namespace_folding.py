"""The production namespace is tested on the folded name, not the raw one.

Every name-derived resource folds ``/`` to ``-`` (``get_workspace_path``,
``get_resource_name``) and the database name additionally strips and
lowercases through ``slugify_branch``. So ``prod/erp`` shares a workspace
directory and container name with production ``erp``, and ``Prod/erp`` shares
its database and PG role. A raw ``startswith("prod-")`` guard sees neither,
and the dev create path then runs ``shutil.rmtree`` over the production's
workspace — before the clone, so the branch does not even have to exist.

These tests pin both halves of the fix: the name predicate every guard now
shares, and the refusal that reads the resources themselves so an
unanticipated folding still cannot reach a production's data.
"""

from __future__ import annotations

import json
import os
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow.docker_ops import env_ops
from oduflow.errors import ConflictError
from oduflow.naming import (
    get_db_name,
    get_resource_name,
    get_workspace_path,
    is_prod_env_name,
    prod_env_name,
)
from oduflow.settings import Settings, TeamSettings


def _team(tmp_path) -> TeamSettings:
    return TeamSettings(
        team_id="1",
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


class TestIsProdEnvName:
    @pytest.mark.parametrize(
        "name",
        [
            "prod-erp",  # the canonical internal name
            "prod/erp",  # folds to the same workspace dir and container
            "Prod/erp",  # folds to the same database and PG role
            "PROD-ERP",
            "prod!-erp",  # slugify strips the punctuation
        ],
    )
    def test_accepts_every_spelling_that_folds_into_the_namespace(self, name):
        assert is_prod_env_name(name) is True

    @pytest.mark.parametrize(
        "name",
        [
            "prod",  # no separator: a legitimate branch name
            "proderp",
            "production-erp",  # "produ..." never matches the "prod-" prefix
            "erp-prod",
            "feature/prod-erp",
            "",
        ],
    )
    def test_leaves_ordinary_names_alone(self, name):
        assert is_prod_env_name(name) is False

    @pytest.mark.parametrize("alias", ["prod/erp", "Prod/erp"])
    def test_the_aliases_really_do_collide(self, alias, tmp_path):
        """Why the slug is the right thing to test: at least one resource of
        each alias *is* the production's."""
        team = _team(tmp_path)
        internal = prod_env_name("erp")
        collides = (
            get_workspace_path(alias, team.workspaces_dir)
            == get_workspace_path(internal, team.workspaces_dir)
            or get_resource_name(alias, "odoo", "oduflow-", team.team_id)
            == get_resource_name(internal, "odoo", "oduflow-", team.team_id)
            or get_db_name(alias, team.team_id) == get_db_name(internal, team.team_id)
        )
        assert collides, f"{alias} was expected to collide with {internal}"


class TestDevMcpToolsRefuseFoldedNames:
    def test_a_lock_free_dev_tool_refuses(self):
        from fastmcp.exceptions import ToolError
        from tool_helpers import call_tool

        import oduflow.server as server

        team = TeamSettings(
            team_id="1",
            data_dir="/tmp/flow-test",
            port_registry_path="/tmp/flow-test/ports.json",
            port_range_start=50000,
            port_range_end=50100,
        )
        with (
            patch.object(server, "_settings", _settings(team)),
            patch.object(server, "_resolve_team", return_value=team),
            patch("oduflow.docker_ops.env_ops.get_client") as client,
            pytest.raises(ToolError, match="is a production environment"),
        ):
            call_tool("get_environment_info", env_name="prod/shop")
        client.assert_not_called()

    def test_create_environment_refuses_before_the_lock_and_before_adopting(self):
        from fastmcp.exceptions import ToolError
        from tool_helpers import call_tool

        import oduflow.server as server

        team = TeamSettings(
            team_id="1",
            data_dir="/tmp/flow-test",
            port_registry_path="/tmp/flow-test/ports.json",
            port_range_start=50000,
            port_range_end=50100,
        )
        with (
            patch.object(server, "_settings", _settings(team)),
            patch.object(server, "_resolve_team", return_value=team),
            patch.object(server.env_ops, "adopt_existing_environment") as adopt,
            patch.object(server.env_ops, "create_environment") as create,
            patch.object(server._locks, "acquire_env") as acquire,
            pytest.raises(ToolError, match="is a production environment"),
        ):
            # env_name omitted: the branch name alone is what resolves, and it
            # is the variant that passes the HTTP production-access middleware.
            call_tool(
                "create_environment",
                branch="prod/erp",
                repo_url="https://example.com/x.git",
                odoo_image="odoo:19.0",
            )
        # Adopting would have STARTED a production that stop_production took
        # offline; the dev lock would not have protected it either (it keys on
        # the slug, production operations on prod:<team>:<name>).
        adopt.assert_not_called()
        create.assert_not_called()
        acquire.assert_not_called()

    @pytest.mark.parametrize("name", ["prod-erp", "prod/erp", "Prod/erp"])
    def test_save_as_template_refuses_without_publishing(self, name):
        """It takes the team lock, not with_env_lock, so it needs its own check.

        Without it only the HTTP access middleware stood in the way, and over
        stdio or ``oduflow call`` the production's database and filestore were
        published as a dev template.
        """
        from fastmcp.exceptions import ToolError
        from tool_helpers import call_tool

        import oduflow.server as server

        team = TeamSettings(team_id="1", data_dir="/tmp/flow-test")
        with (
            patch.object(server, "_settings", _settings(team)),
            patch.object(server, "_resolve_team", return_value=team),
            patch.object(server.system_ops, "publish_env_as_template") as publish,
            pytest.raises(ToolError, match="is a production environment"),
        ):
            call_tool("save_as_template", env_name=name, template_name="copy")
        publish.assert_not_called()


class TestOpsLayerRefusesFoldedNames:
    """The REST dashboard routes reach these functions without the MCP tool's
    namespace check, so the ops layer carries its own guard."""

    def test_create_environment_refuses_before_reserving_a_slot(self, tmp_path):
        team = replace(_team(tmp_path), environment_slots=3)
        with (
            patch.object(env_ops, "reserve_environment_slot") as reserve,
            patch.object(env_ops, "get_client") as client,
            pytest.raises(ConflictError, match="production namespace"),
        ):
            env_ops.create_environment(
                _settings(team),
                team,
                branch="prod/erp",
                repo_url="https://example.com/x.git",
                odoo_image="odoo:19.0",
            )
        reserve.assert_not_called()
        client.assert_not_called()

    def test_switch_branch_refuses(self, tmp_path):
        team = _team(tmp_path)
        with (
            patch.object(env_ops, "get_client") as client,
            pytest.raises(ConflictError, match="production environment"),
        ):
            env_ops.switch_environment_branch(
                _settings(team), team, env_name="prod/erp", branch="main"
            )
        client.assert_not_called()

    @pytest.mark.parametrize("field", ["env_name", "new_name"])
    def test_rename_refuses_on_either_side(self, tmp_path, field):
        team = _team(tmp_path)
        names = {"env_name": "feature-x", "new_name": "demo"}
        names[field] = "prod/erp"
        with pytest.raises(ConflictError, match="production"):
            env_ops.check_rename_target(
                MagicMock(),
                _settings(team),
                team,
                env_name=names["env_name"],
                new_name=names["new_name"],
            )


class TestProductionOwningWorkspace:
    def test_finds_a_registered_production(self, tmp_path):
        from oduflow import production_registry
        from oduflow.docker_ops.production_ops import production_owning_workspace

        team = _team(tmp_path)
        production_registry.create_production(team, "erp", {})
        os.makedirs(get_workspace_path("prod-erp", team.workspaces_dir))

        assert production_owning_workspace(team, "prod/erp") == "erp"
        assert production_owning_workspace(team, "feature-x") is None

    def test_finds_a_deleted_production_by_its_tombstone(self, tmp_path):
        """delete_production(drop_database=False) leaves the workspace and the
        tombstone that keeps the retained database discoverable, and no
        registry record at all."""
        from oduflow.docker_ops.production_ops import production_owning_workspace

        team = _team(tmp_path)
        workspace = get_workspace_path("prod-erp", team.workspaces_dir)
        os.makedirs(workspace)
        with open(os.path.join(workspace, "deleted.json"), "w") as f:
            json.dump({"name": "erp", "db_name": "oduflow_1_prod-erp"}, f)

        assert production_owning_workspace(team, "prod/erp") == "erp"

    def test_a_stray_deleted_json_does_not_claim_a_dev_workspace(self, tmp_path):
        """Only a tombstone whose recorded name maps back to this very
        directory counts — otherwise a file a user happened to drop in a dev
        workspace would make that environment undeletable."""
        from oduflow.docker_ops.production_ops import production_owning_workspace

        team = _team(tmp_path)
        workspace = get_workspace_path("feature-x", team.workspaces_dir)
        os.makedirs(workspace)
        with open(os.path.join(workspace, "deleted.json"), "w") as f:
            json.dump({"name": "erp"}, f)

        assert production_owning_workspace(team, "feature-x") is None

    def test_follows_a_symlinked_workspace(self, tmp_path):
        """The comparison is on resolved paths, which is what makes the check
        independent of how the name folded."""
        from oduflow import production_registry
        from oduflow.docker_ops.production_ops import production_owning_workspace

        team = _team(tmp_path)
        production_registry.create_production(team, "erp", {})
        real = get_workspace_path("prod-erp", team.workspaces_dir)
        os.makedirs(real)
        os.symlink(real, get_workspace_path("feature-x", team.workspaces_dir))

        assert production_owning_workspace(team, "feature-x") == "erp"


class TestResourceLevelRefusal:
    """The name-independent half: these refuse from the state on disk and in
    Docker, so a folding the prefix test does not see still costs nothing."""

    def test_the_create_path_cleanup_spares_a_production_workspace(self, tmp_path):
        from oduflow import production_registry

        team = _team(tmp_path)
        settings = _settings(team)
        production_registry.create_production(team, "erp", {})
        real = get_workspace_path("prod-erp", team.workspaces_dir)
        os.makedirs(os.path.join(real, "filestore"))
        # A name the prefix test cannot catch, pointing at the same directory.
        os.symlink(real, get_workspace_path("feature-x", team.workspaces_dir))

        with pytest.raises(ConflictError, match="production 'erp'"):
            env_ops._cleanup_old_environment(MagicMock(), settings, team, "feature-x")
        assert os.path.isdir(os.path.join(real, "filestore"))

    def test_delete_environment_spares_a_production_workspace(self, tmp_path):
        from oduflow import production_registry

        team = _team(tmp_path)
        settings = _settings(team)
        production_registry.create_production(team, "erp", {})
        real = get_workspace_path("prod-erp", team.workspaces_dir)
        os.makedirs(os.path.join(real, "filestore"))
        os.symlink(real, get_workspace_path("feature-x", team.workspaces_dir))

        client = MagicMock()
        client.containers.get.side_effect = docker.errors.NotFound("absent")
        with (
            patch.object(env_ops, "get_client", return_value=client),
            pytest.raises(ConflictError, match="production 'erp'"),
        ):
            env_ops.delete_environment(settings, team, "feature-x")
        assert os.path.isdir(os.path.join(real, "filestore"))

    @pytest.mark.parametrize("operation", ["replace", "delete"])
    @pytest.mark.parametrize("inspection", ["error", "production"])
    def test_cleanup_refuses_unverified_or_production_container(
        self, tmp_path, operation, inspection
    ):
        team = _team(tmp_path)
        settings = _settings(team)
        env_name = "feature-x"
        workspace = get_workspace_path(env_name, team.workspaces_dir)
        os.makedirs(workspace)
        client = MagicMock()
        container = client.containers.get.return_value
        container.labels = {"oduflow.prod": "true", "oduflow.prod_name": "erp"}
        if inspection == "error":
            client.containers.get.side_effect = docker.errors.APIError("inspect failed")
            failure = pytest.raises(docker.errors.APIError, match="inspect failed")
        else:
            failure = pytest.raises(ConflictError, match="production 'erp'")

        with (
            patch.object(env_ops, "get_client", return_value=client),
            patch.object(env_ops, "_agent_remove_env") as remove_agent,
            patch.object(env_ops, "_db_exists", return_value=True),
            patch.object(env_ops, "_exec_sql") as sql,
            patch.object(env_ops, "_drop_pg_role") as drop_role,
            patch.object(env_ops, "_unmount_filestore") as unmount,
            failure,
        ):
            if operation == "replace":
                env_ops._cleanup_old_environment(client, settings, team, env_name)
            else:
                env_ops.delete_environment(settings, team, env_name)

        client.containers.get.assert_called_once()
        container.stop.assert_not_called()
        container.remove.assert_not_called()
        remove_agent.assert_not_called()
        sql.assert_not_called()
        drop_role.assert_not_called()
        unmount.assert_not_called()
        assert os.path.isdir(workspace)

    @pytest.mark.parametrize("operation", ["replace", "delete"])
    @pytest.mark.parametrize("container_present", [True, False])
    def test_cleanup_uses_verified_dev_container_or_cleans_leftovers(
        self, tmp_path, operation, container_present
    ):
        team = _team(tmp_path)
        settings = _settings(team)
        env_name = "feature-x"
        workspace = get_workspace_path(env_name, team.workspaces_dir)
        os.makedirs(workspace)
        client = MagicMock()
        container = client.containers.get.return_value
        container.labels = {
            settings.team_label: team.team_id,
            settings.branch_label: env_name,
        }
        if not container_present:
            client.containers.get.side_effect = docker.errors.NotFound("absent")

        with (
            patch.object(env_ops, "get_client", return_value=client),
            patch.object(env_ops, "_agent_remove_env"),
            patch.object(env_ops, "_db_exists", return_value=True),
            patch.object(env_ops, "_exec_sql") as sql,
            patch.object(env_ops, "_drop_pg_role") as drop_role,
            patch.object(env_ops, "_unmount_filestore") as unmount,
        ):
            if operation == "replace":
                env_ops._cleanup_old_environment(client, settings, team, env_name)
            else:
                assert env_ops.delete_environment(settings, team, env_name) == []

        client.containers.get.assert_called_once()
        if container_present:
            container.stop.assert_called_once_with()
            container.remove.assert_called_once_with(v=True)
        else:
            container.stop.assert_not_called()
            container.remove.assert_not_called()
        db_name = get_db_name(env_name, team.team_id)
        sql.assert_called_with(
            client, settings, f'DROP DATABASE IF EXISTS "{db_name}" WITH (FORCE);'
        )
        if operation == "delete":
            assert "pg_tablespace" in sql.call_args_list[0].args[2]
        drop_role.assert_not_called()  # No scoped role on record.
        unmount.assert_called_once_with(env_name, team)
        assert not os.path.exists(workspace)

    def test_adopting_never_starts_a_production_container(self, tmp_path):
        team = _team(tmp_path)
        settings = _settings(team)
        container = MagicMock()
        container.labels = {
            settings.team_label: team.team_id,
            "oduflow.prod": "true",
            "oduflow.prod_name": "erp",
        }
        container.status = "exited"
        client = MagicMock()
        client.containers.get.return_value = container

        with (
            patch.object(env_ops, "get_client", return_value=client),
            patch.object(env_ops, "start_environment") as start,
            pytest.raises(ConflictError, match="production 'erp'"),
        ):
            env_ops.adopt_existing_environment(settings, team, "feature-x")
        start.assert_not_called()


class TestDashboardCreateRoute:
    """The dashboard create route called plain validate_env_name, which knows
    nothing about the production namespace, so the MCP tool's guard did not
    cover it."""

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

    @pytest.mark.parametrize("name", ["prod/erp", "prod-erp", "Prod/erp"])
    def test_refuses_a_production_name_without_provisioning(self, tmp_path, name):
        client = self._client(tmp_path)

        with patch("oduflow.web_ui.env_ops.create_environment") as create:
            response = client.post(
                "/api/environments/create",
                json={
                    "branch": name,
                    "repo_url": "https://example.com/x.git",
                    "odoo_image": "odoo:19.0",
                },
            )

        assert response.status_code == 400
        assert "production" in response.json()["error"]
        create.assert_not_called()

    def test_still_accepts_an_ordinary_branch_name(self, tmp_path):
        client = self._client(tmp_path)

        with patch(
            "oduflow.web_ui.env_ops.create_environment",
            return_value={"env_name": "feature/x", "url": "http://x"},
        ) as create:
            response = client.post(
                "/api/environments/create",
                json={
                    "branch": "feature/x",
                    "repo_url": "https://example.com/x.git",
                    "odoo_image": "odoo:19.0",
                },
            )

        assert response.status_code == 200, response.json()
        create.assert_called_once()

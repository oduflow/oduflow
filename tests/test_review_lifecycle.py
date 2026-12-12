"""Regression tests at lifecycle boundaries, no daemon or network required."""

from pathlib import Path
from unittest.mock import MagicMock, patch
from urllib.parse import urlparse

import pytest

from oduflow import git_ops
from oduflow.docker_ops import env_ops, image_policy, odoo_ops, service_ops, volume_ops
from oduflow.env_credentials import generate_pg_username
from oduflow.errors import (
    ConflictError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.naming import get_repo_path, get_workspace_path
from oduflow.settings import Settings, TeamSettings


@pytest.fixture()
def team(tmp_path):
    return TeamSettings(
        team_id="1",
        data_dir=str(tmp_path),
        port_registry_path=str(tmp_path / "ports.json"),
        port_range_start=50000,
        port_range_end=50100,
    )


@pytest.fixture()
def settings(team):
    return Settings(
        teams={"1": team, "2": TeamSettings(team_id="2")}, routing_mode="port"
    )


@pytest.mark.parametrize("key", ["Traefik.Enable", "oduflow.service"])
def test_image_reserves_manager_labels(team, key):
    client = MagicMock()
    image = client.images.pull.return_value
    image.attrs = {"Config": {"Labels": {key: "x"}}}
    with pytest.raises(PrerequisiteNotMetError):
        image_policy.resolve_image(client, "example:latest", team)
    image.attrs = {"Config": {"Labels": {"version": "1"}}}
    image.id = "sha256:example"
    assert image_policy.resolve_image(client, "example:latest", team) == image.id
    client.images.get.assert_not_called()


@pytest.mark.parametrize(
    "host,privileged,capabilities",
    [(True, False, None), (False, True, None), (False, False, ["NET_ADMIN"])],
)
def test_service_permissions_default_to_off(
    settings, team, host, privileged, capabilities
):
    with pytest.raises(PrerequisiteNotMetError):
        service_ops._check_service_permissions(
            settings, team, 50000, host, privileged, capabilities
        )


def test_service_ports_stay_inside_team_range(settings, team):
    for port in (49999, 50100):
        with pytest.raises(ConflictError):
            service_ops._check_service_permissions(
                settings, team, port, False, False, None
            )
    service_ops._check_service_permissions(settings, team, 50099, False, False, None)


@pytest.mark.parametrize("team_id,logical_name", [("2", "docs"), ("1", "other")])
def test_managed_volume_requires_matching_identity(team, team_id, logical_name):
    volume = MagicMock()
    volume.attrs = {
        "Labels": {
            "oduflow.team": team_id,
            "oduflow.managed": "true",
            "oduflow.volume": logical_name,
        }
    }
    with pytest.raises(NotFoundError):
        volume_ops.assert_volume_owner(volume, team, "docs")


def test_create_refuses_retained_storage_or_a_role_owned_elsewhere(team, settings):
    client = MagicMock()
    retained = Path(get_workspace_path("main", team.workspaces_dir))
    retained.mkdir(parents=True)
    with pytest.raises(ConflictError, match="retained"):
        env_ops.assert_environment_storage_free(client, settings, team, "main")
    assert retained.exists()
    with (
        patch.object(env_ops, "_db_exists", return_value=False),
        patch(
            "oduflow.env_credentials.recorded_roles",
            return_value={"renamed": generate_pg_username("old", team.team_id)},
        ),
        pytest.raises(ConflictError, match="renamed"),
    ):
        env_ops.assert_environment_storage_free(client, settings, team, "old")


@pytest.mark.parametrize(
    ("role", "catalog"),
    [
        ("u_2_main", ""),
        ("u_1_old", "oduflow_1_main|oduflow_team_2|u_1_old"),
        ("u_1_old", "oduflow_1_main|oduflow_team_1|u_2_main"),
        ("u_1_old", "oduflow_1_elsewhere|oduflow_team_1|u_1_old"),
    ],
)
def test_teardown_checks_database_and_role_before_stopping(
    team, settings, role, catalog
):
    client = MagicMock()
    container = client.containers.get.return_value
    container.labels = {
        settings.team_label: team.team_id,
        settings.branch_label: "main",
    }
    with (
        patch.object(env_ops, "get_client", return_value=client),
        patch.object(env_ops, "load_credentials", return_value={"pg_user": role}),
        patch.object(env_ops, "_exec_sql", return_value=catalog) as sql,
        patch.object(env_ops, "_drop_pg_role") as drop,
        pytest.raises(ConflictError, match="ownership"),
    ):
        env_ops.delete_environment(settings, team, "main")
    container.stop.assert_not_called()
    drop.assert_not_called()
    assert all(c.args[2].startswith("SELECT") for c in sql.call_args_list)


def test_failed_drop_preserves_workspace_and_allows_retry(team, settings):
    import docker

    workspace = Path(get_workspace_path("main", team.workspaces_dir))
    workspace.mkdir(parents=True)
    (workspace / "filestore").mkdir()
    client = MagicMock()
    container = client.containers.get.return_value
    container.labels = {settings.team_label: "1", settings.branch_label: "main"}
    with (
        patch.object(env_ops, "get_client", return_value=client),
        patch.object(env_ops, "_forget_agent_environment"),
        patch.object(env_ops, "_maybe_delete_env_branch") as branch,
        patch.object(env_ops, "load_credentials", return_value={"pg_user": "u_1_main"}),
        patch.object(
            env_ops, "_exec_sql", side_effect=["", RuntimeError("offline"), "", ""]
        ),
        patch.object(env_ops, "_drop_pg_role") as drop,
        patch.object(env_ops, "_unmount_filestore") as unmount,
    ):
        with pytest.raises(FlowError, match="workspace was retained"):
            env_ops.delete_environment(settings, team, "main", delete_branch=True)
        container.remove.assert_called_once()
        assert (workspace / "filestore").exists()
        branch.assert_not_called()
        drop.assert_not_called()
        unmount.assert_not_called()

        client.containers.get.side_effect = docker.errors.NotFound("already gone")
        assert env_ops.delete_environment(settings, team, "main") == []
        drop.assert_called_once_with(client, settings, "u_1_main")
        assert not workspace.exists()


def test_alias_delete_leaves_canonical_environment_alone(team, settings):
    client = MagicMock()
    container = client.containers.get.return_value
    container.labels = {
        settings.team_label: team.team_id,
        settings.branch_label: "feature/test",
    }
    with (
        patch.object(env_ops, "get_client", return_value=client),
        pytest.raises(ConflictError, match="feature/test"),
    ):
        env_ops.delete_environment(settings, team, "feature-test")
    container.stop.assert_not_called()


def test_pull_remembers_unapplied_diff_across_failed_extra_checkout(settings, team):
    repo = Path(get_repo_path("main", team.workspaces_dir))
    repo.mkdir(parents=True)
    client = MagicMock()
    container = client.containers.get.return_value
    container.labels = {"oduflow.extra_addons": '{"common":"main"}'}
    container.attrs = {}
    marker = env_ops._apply_marker(team, "main")
    with (
        patch.object(env_ops, "get_client", return_value=client),
        patch.object(
            git_ops, "pull_repo", side_effect=[("before", ["README.md"]), ("after", [])]
        ),
        patch.object(git_ops, "diff_names", return_value=["README.md"]) as diff,
        patch(
            "oduflow.extra_addons.ensure_shared_checkout",
            side_effect=RuntimeError("checkout failed"),
        ),
        patch.object(
            env_ops, "_apply_actions", return_value={"action": "none", "exit_code": 0}
        ) as apply,
    ):
        with pytest.raises(RuntimeError, match="checkout failed"):
            env_ops.pull_environment(settings, team, "main")
        assert env_ops._pending_apply(team, "main")["head"] == "before"
        container.labels = {}
        env_ops.pull_environment(settings, team, "main")
        diff.assert_called_once_with(str(repo), "before")
        assert apply.call_args.kwargs["changed_files"] == ["README.md"]
    assert not marker.exists()


def test_git_username_preserves_host_and_port():
    parsed = urlparse(
        git_ops.inject_credential_user(
            "https://example.test:8443/repo", "dev@example.test"
        )
    )
    assert parsed.hostname == "example.test"
    assert parsed.port == 8443
    assert parsed.username == "dev%40example.test"


def test_git_credentials_are_decoded_and_protocol_is_preserved(tmp_path):
    cred_file = str(tmp_path / "credentials")
    with (
        patch("oduflow.url_safety.assert_allowed_host"),
        patch.object(git_ops, "_store_git_credentials") as save,
        patch.object(git_ops, "_verify_repo_access"),
    ):
        git_ops.setup_repo_auth("http://dev%40org:p%2Bss@example.test/repo", cred_file)
    save.assert_called_once_with(
        "example.test", "dev@org", "p+ss", cred_file, protocol="http"
    )


def test_log_levels_are_case_insensitive(team, settings):
    client = MagicMock()
    client.containers.get.return_value.labels = {settings.team_label: team.team_id}
    with (
        patch.object(odoo_ops, "get_client", return_value=client),
        patch.object(
            odoo_ops, "bounded_logs", return_value=b"odoo INFO ok\nodoo ERROR failed"
        ),
    ):
        result = odoo_ops.get_environment_logs(
            settings, "dev", level="error", team=team
        )
        assert "ERROR failed" in result
        assert "INFO ok" not in result


def test_search_uses_literal_pattern_after_end_of_options(team, settings):
    with (
        patch.object(odoo_ops, "get_client"),
        patch.object(odoo_ops, "execute", return_value=(0, b"")) as execute,
    ):
        odoo_ops.search_in_environment(settings, team, "dev", "-example")
    argv = execute.call_args.args[1]
    assert argv[-3:-1] == ["--", "-example"]

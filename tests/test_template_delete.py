"""Guard-path tests for system_ops.delete_template.

Deleting a template `rmtree`s its filestore, which is the overlay lower layer
for every environment created from it (see env_ops._mount_filestore). So
delete_template must refuse while any such environment exists — mirroring the
guard in rename_template — or it would break those envs' overlays.
"""

import os
from unittest.mock import MagicMock, patch

import pytest

from oduflow.docker_ops import system_ops
from oduflow.errors import ConflictError, NotFoundError
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def settings():
    return Settings()


@pytest.fixture
def team(tmp_path):
    return TeamSettings(team_id="1", data_dir=str(tmp_path))


def _env_container(settings, template, branch="main"):
    c = MagicMock()
    c.labels = {"oduflow.template": template, settings.branch_label: branch}
    c.name = f"oduflow-1-{branch}-odoo"
    return c


def _client(container_list):
    client = MagicMock()
    client.containers.list.return_value = container_list
    return client


def test_blocks_when_env_uses_template(settings, team):
    tpl_dir = team.get_template_dir("prod")
    os.makedirs(tpl_dir, exist_ok=True)
    client = _client([_env_container(settings, "prod", branch="feature-x")])

    with patch("oduflow.docker_ops.system_ops.get_client", return_value=client):
        with pytest.raises(ConflictError, match="used by environments: feature-x"):
            system_ops.delete_template(settings, team, "prod")

    # Nothing was deleted — the template dir (overlay lower layer) survives.
    assert os.path.isdir(tpl_dir)


def test_allows_when_no_dependents(settings, team):
    tpl_dir = team.get_template_dir("prod")
    os.makedirs(tpl_dir, exist_ok=True)
    client = _client([])

    with (
        patch("oduflow.docker_ops.system_ops.get_client", return_value=client),
        patch("oduflow.docker_ops.system_ops._db_exists", return_value=False),
    ):
        result = system_ops.delete_template(settings, team, "prod")

    assert result["status"] == "dropped"
    assert not os.path.isdir(tpl_dir)


def test_ignores_envs_of_other_templates(settings, team):
    tpl_dir = team.get_template_dir("prod")
    os.makedirs(tpl_dir, exist_ok=True)
    # A live env exists, but it was built from a *different* template.
    client = _client([_env_container(settings, "staging")])

    with (
        patch("oduflow.docker_ops.system_ops.get_client", return_value=client),
        patch("oduflow.docker_ops.system_ops._db_exists", return_value=False),
    ):
        result = system_ops.delete_template(settings, team, "prod")

    assert result["status"] == "dropped"
    assert not os.path.isdir(tpl_dir)


def test_missing_template_raises_not_found(settings, team):
    client = _client([])

    with (
        patch("oduflow.docker_ops.system_ops.get_client", return_value=client),
        patch("oduflow.docker_ops.system_ops._db_exists", return_value=False),
    ):
        with pytest.raises(NotFoundError, match="Template 'prod' not found"):
            system_ops.delete_template(settings, team, "prod")


def test_delete_forgets_sync_state_and_unused_generations(settings, team):
    from oduflow import template_generations as gen
    from oduflow import template_sync

    os.makedirs(team.get_template_dir("prod"), exist_ok=True)
    inbox = template_sync.job_dir(team, "prod") / "inbox"
    inbox.mkdir(parents=True)
    orphan = gen._generation_dir(team, "b" * 32)
    orphan.mkdir(parents=True)

    with (
        patch("oduflow.docker_ops.system_ops.get_client", return_value=_client([])),
        patch("oduflow.docker_ops.system_ops._db_exists", return_value=False),
    ):
        system_ops.delete_template(settings, team, "prod")

    # The inbox is a full copy of the backup once the template is gone.
    assert not template_sync.job_dir(team, "prod").exists()
    assert not orphan.exists()


@pytest.mark.parametrize("action", ["delete", "rename"])
def test_nested_templates_are_not_parent_templates(settings, team, tmp_path, action):
    folder = tmp_path / "templates" / "customer" / "base"
    (folder / "filestore" / "ab").mkdir(parents=True)
    (folder / "metadata.json").write_text("{}")
    (tmp_path / "templates" / "customer" / "test").mkdir()
    assert team.list_templates() == ["customer/base", "customer/test"]
    with (
        patch.object(system_ops, "get_client", return_value=_client([])),
        patch.object(system_ops, "_db_exists", return_value=False),
        pytest.raises(ConflictError, match="nested"),
    ):
        if action == "delete":
            system_ops.delete_template(settings, team, "customer")
        else:
            system_ops.rename_template(settings, team, "customer", "moved")
    assert folder.is_dir()


@pytest.mark.parametrize(
    "first,alias",
    [
        ("customer/base", "customer-base"),
        ("prod-erp", "prod/erp"),
        ("a" * 44 + "one", "a" * 44 + "two"),
    ],
)
def test_template_alias_cannot_destroy_or_replace_another_database(
    settings, team, tmp_path, first, alias
):
    folder = tmp_path / "templates" / first
    folder.mkdir(parents=True)
    (folder / "metadata.json").write_text("{}")
    other = tmp_path / "templates" / "other"
    other.mkdir()
    client = _client([])
    with (
        patch.object(system_ops, "get_client", return_value=client),
        patch.object(system_ops, "_db_exists", return_value=False),
        patch.object(system_ops, "_exec_sql") as sql,
    ):
        for attempt in (
            lambda: system_ops.prepare_template_import(client, settings, team, alias),
            lambda: system_ops.delete_template(settings, team, alias),
            lambda: system_ops.rename_template(settings, team, "other", alias),
            lambda: system_ops.init_template(settings, team, alias),
        ):
            with pytest.raises(ConflictError, match="database"):
                attempt()
        sql.assert_not_called()
    assert folder.is_dir() and other.is_dir()


@pytest.mark.parametrize("operation", ["rename", "delete"])
def test_empty_template_groups_do_not_turn_into_templates(
    settings, team, tmp_path, operation
):
    (tmp_path / "templates" / "org" / "region" / "base").mkdir(parents=True)
    with (
        patch.object(system_ops, "get_client", return_value=_client([])),
        patch.object(system_ops, "_db_exists", return_value=False),
    ):
        if operation == "rename":
            system_ops.rename_template(settings, team, "org/region/base", "new/base")
            assert team.list_templates() == ["new/base"]
        else:
            system_ops.delete_template(settings, team, "org/region/base")
            assert team.list_templates() == []


def test_nested_filestore_is_not_a_template(settings, team, tmp_path):
    fs = tmp_path / "templates" / "base" / "filestore" / "ab"
    fs.mkdir(parents=True)
    with (
        patch.object(system_ops, "get_client", return_value=_client([])),
        patch.object(system_ops, "_db_exists", return_value=False),
        pytest.raises(ConflictError, match="filestore"),
    ):
        system_ops.delete_template(settings, team, "base/filestore")
    assert fs.is_dir()

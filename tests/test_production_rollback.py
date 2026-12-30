"""Update engine tests: auto code rollback on failed production deploys."""

import asyncio
import inspect
import json
import os
import subprocess
from dataclasses import replace
from unittest.mock import MagicMock, patch

import pytest

from oduflow import production_registry
from oduflow.docker_ops import production_ops
from oduflow.git_ops import rev_parse
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def team(tmp_path):
    data_dir = tmp_path / "team_1"
    data_dir.mkdir()
    return TeamSettings(team_id="1", data_dir=str(data_dir))


@pytest.fixture
def settings(team, tmp_path):
    return Settings(
        routing_mode="traefik",
        acme_email="a@b.co",
        base_data_dir=str(tmp_path),
        teams={"1": team},
    )


def _git(cwd, *args):
    subprocess.run(
        ["git", "-C", cwd, *args],
        check=True,
        capture_output=True,
        env={
            **os.environ,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@t",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@t",
        },
    )


@pytest.fixture
def prod_repo(team, tmp_path):
    """A production 'erp' with a two-commit git checkout in its workspace."""
    production_registry.create_production(
        team, "erp", {"domain": "erp.example.com", "branch": "main"}
    )
    repo_path = os.path.join(team.workspaces_dir, "prod-erp", "repo")
    os.makedirs(repo_path)
    subprocess.run(
        ["git", "init", "-q", "-b", "main", repo_path], check=True, capture_output=True
    )
    with open(os.path.join(repo_path, "a.py"), "w") as f:
        f.write("v1\n")
    _git(repo_path, "add", ".")
    _git(repo_path, "commit", "-qm", "c1")
    old_head = rev_parse(repo_path)
    with open(os.path.join(repo_path, "a.py"), "w") as f:
        f.write("v2\n")
    _git(repo_path, "add", ".")
    _git(repo_path, "commit", "-qm", "c2")
    new_head = rev_parse(repo_path)
    return repo_path, old_head, new_head


def _container():
    container = MagicMock()
    container.labels = {
        "oduflow.team": "1",
        "oduflow.prod": "true",
        "oduflow.managed": "true",
        "oduflow.prod_name": "erp",
    }
    container.status = "running"
    return container


def _run_update(settings, team, pull_result, healthy_sequence, container):
    """Run update_production with pull/health mocked; return (result, health_mock)."""
    client = MagicMock()
    health = MagicMock(side_effect=healthy_sequence)

    def container_logs(*args, n_lines=0, **kwargs):
        # Stand in for production_logs: serve the mocked container's log.
        raw = container.logs(tail=n_lines)
        return raw.decode() if isinstance(raw, bytes) else str(raw)

    with (
        patch.object(production_ops, "get_client", return_value=client),
        patch.object(production_ops, "_require_container", return_value=container),
        patch("oduflow.docker_ops.env_ops.pull_environment", return_value=pull_result),
        patch.object(production_ops, "wait_production_healthy", health),
        patch.object(production_ops, "_apply_checked_conf", return_value=True),
        patch.object(production_ops, "production_logs", side_effect=container_logs),
    ):
        result = production_ops.update_production(settings, team, "erp", trigger="test")
    return result, health


def test_extra_checkout_prefers_branch_to_tag_and_keeps_non_ascii_names(
    team, prod_repo, tmp_path
):
    from pathlib import Path

    from oduflow import extra_addons, git_ops

    repo, old_head, new_head = prod_repo
    _git(repo, "tag", "main", old_head)
    bare = Path(team.shared_repos_dir, "common")
    bare.parent.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "clone", "--bare", repo, str(bare)], check=True, capture_output=True
    )
    worktree = str(tmp_path / "worktree")
    with patch.object(extra_addons, "fetch_extra_repo"):
        extra_addons.create_worktree(team, "common", "main", worktree)
        assert rev_parse(worktree) == new_head
        path = "документы\nреестр.csv"
        Path(repo, path).write_text("v3")
        _git(repo, "add", ".")
        _git(repo, "commit", "-qm", "c3")
        _git(str(bare), "fetch", "origin", "refs/heads/main:refs/heads/main")
        base, names = extra_addons.pull_extra_worktree(team, "common", "main", worktree)
    assert base == new_head
    assert names == [path]
    assert git_ops.diff_names(repo, new_head) == [path]
    moved = str(tmp_path / "moved")
    extra_addons.move_worktree(team, "common", worktree, moved)
    assert rev_parse(moved) == rev_parse(repo)


def test_stopped_production_does_not_deploy(settings, team, prod_repo):
    container = _container()
    container.status = "exited"
    result, health = _run_update(settings, team, {}, [], container)
    assert result["action"] == "none"
    health.assert_not_called()
    container.restart.assert_not_called()
    container.start.assert_not_called()


def test_fetch_failure_keeps_running_production(settings, team, prod_repo):
    container = _container()
    with (
        patch.object(production_ops, "get_client"),
        patch.object(production_ops, "_require_container", return_value=container),
        patch(
            "oduflow.docker_ops.env_ops.pull_environment",
            side_effect=RuntimeError("fetch failed"),
        ),
        patch.object(production_ops, "wait_production_healthy", return_value=True),
        pytest.raises(RuntimeError, match="fetch failed"),
    ):
        production_ops.update_production(settings, team, "erp")
    container.restart.assert_not_called()
    container.stop.assert_not_called()
    assert production_ops.read_deploys(team, "erp")[-1]["status"] == "error"
    assert not production_registry.get_production(team, "erp")["unhealthy"]


class TestUpdateSuccess:
    def test_successful_deploy_recorded(self, settings, team, prod_repo):
        repo_path, old_head, new_head = prod_repo
        container = _container()
        result, _ = _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 0,
                "changed_files": ["a.py"],
                "modules_upgraded": ["m"],
                "message": "ok",
            },
            [True],
            container,
        )
        assert result["action"] == "upgrade"
        assert result["commit"] == new_head
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["status"] == "success"
        record = production_registry.get_production(team, "erp")
        assert record["deploy_in_progress"] is False
        assert record["unhealthy"] is False

    def test_refresh_promoted_to_restart(self, settings, team, prod_repo):
        container = _container()
        result, _ = _run_update(
            settings,
            team,
            {
                "action": "refresh",
                "exit_code": 0,
                "changed_files": ["v.xml"],
                "message": "refresh",
            },
            [True],
            container,
        )
        assert result["action"] == "restart"
        container.restart.assert_called_once()

    def test_no_changes_is_not_a_deploy(self, settings, team, prod_repo):
        container = _container()
        before = len(production_ops.read_deploys(team, "erp", limit=0))
        result, health = _run_update(
            settings,
            team,
            {"action": "none", "message": "up to date"},
            [True],
            container,
        )
        assert result["action"] == "none"
        assert len(production_ops.read_deploys(team, "erp", limit=0)) == before
        health.assert_not_called()


class TestUpdateRollback:
    def test_failed_upgrade_rolls_code_back(self, settings, team, prod_repo):
        repo_path, old_head, new_head = prod_repo
        # Simulate: pull moved HEAD to new_head (it already is), upgrade failed.
        container = _container()
        result, _ = _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 1,
                "changed_files": ["a.py"],
                "output": "Traceback ...",
                "message": "failed",
            },
            [True],  # rollback health check succeeds
            container,
        )
        assert result["action"] == "rolled_back"
        # Code is back at... wait: from_commit was HEAD before pull. In this
        # test HEAD never moved (pull is mocked), so rollback resets to the
        # recorded old head == current head == new_head.
        assert rev_parse(repo_path) == new_head
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["status"] == "rolled_back"
        assert "NOT rolled back" in result["message"]  # DB warning present
        record = production_registry.get_production(team, "erp")
        assert record["unhealthy"] is False
        assert record["deploy_in_progress"] is False

    def test_health_failure_triggers_rollback(self, settings, team, prod_repo):
        container = _container()
        result, health = _run_update(
            settings,
            team,
            {
                "action": "restart",
                "exit_code": 0,
                "changed_files": ["a.py"],
                "message": "restarted",
            },
            [False, True],  # deploy verify fails, rollback verify succeeds
            container,
        )
        assert result["action"] == "rolled_back"
        assert health.call_count == 2

    def test_rollback_failure_marks_unhealthy(self, settings, team, prod_repo):
        container = _container()
        result, _ = _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 1,
                "changed_files": ["a.py"],
                "message": "failed",
            },
            [False, False],
            container,
        )
        assert result["action"] == "rollback_failed"
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["status"] == "rollback_failed"
        assert production_registry.get_production(team, "erp")["unhealthy"] is True

    def test_real_code_reset(self, settings, team, prod_repo):
        """End-to-end git behaviour: HEAD actually moves back on rollback."""
        repo_path, old_head, new_head = prod_repo
        container = _container()

        # Reset the checkout to old_head, then a fake pull that moves it to
        # new_head and fails — rollback must land back on old_head.
        from oduflow.git_ops import reset_hard

        reset_hard(repo_path, old_head)

        def fake_pull(settings_, team_, env_name, **kw):
            reset_hard(repo_path, new_head)
            return {
                "action": "upgrade",
                "exit_code": 1,
                "changed_files": ["a.py"],
                "message": "failed",
            }

        client = MagicMock()
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_require_container", return_value=container),
            patch("oduflow.docker_ops.env_ops.pull_environment", fake_pull),
            patch.object(production_ops, "wait_production_healthy", side_effect=[True]),
            patch.object(production_ops, "_apply_checked_conf", return_value=True),
        ):
            result = production_ops.update_production(settings, team, "erp")

        assert result["action"] == "rolled_back"
        assert rev_parse(repo_path) == old_head
        assert result["failed_commit"] == new_head


# What a failed `odoo -u` prints: Odoo resets the module states, logs the
# CRITICAL record with the traceback, and exits with 255.
_ODOO_UPGRADE_FAILURE = """\
2026-10-18 13:57:01,100 42 INFO erp odoo.modules.loading: loading 412 modules...
2026-10-18 13:57:30,200 42 ERROR erp odoo.addons.base.models.ir_ui_view: non-fatal view error
2026-10-18 13:57:40,300 42 WARNING erp odoo.modules.registry: Transient module states were reset
2026-10-18 13:57:40,301 42 CRITICAL erp odoo.service.server: Failed to initialize database `erp`.
Traceback (most recent call last):
  File "/usr/lib/python3/dist-packages/odoo/service/server.py", line 1340, in preload_registries
    registry = Registry.new(dbname, update_module=update_module)
psycopg2.errors.SerializationFailure: could not serialize access due to concurrent update
2026-10-18 13:57:40,500 42 INFO erp odoo.service.server: Stopping gracefully"""


class TestFailureDiagnostics:
    """A failed deploy explains itself in deploys.json: its caller (an MCP
    client that timed out, a webhook) may never see the response."""

    def test_failed_upgrade_records_step_excerpt_and_cause(
        self, settings, team, prod_repo
    ):
        result, _ = _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 255,
                "changed_files": ["a.py"],
                "output": "[PIP] noise\n" + _ODOO_UPGRADE_FAILURE,
                "failed_step": "upgrade",
                "failed_step_output": _ODOO_UPGRADE_FAILURE,
                "message": "failed",
            },
            [True],
            _container(),
        )
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["status"] == "rolled_back"
        assert deploy["failed_step"] == "upgrade"
        assert deploy["exit_code"] == 255
        excerpt = deploy["failure_excerpt"]
        # The CRITICAL record wins over the earlier ERROR one, traceback included.
        assert excerpt.startswith("2026-10-18 13:57:40,301 42 CRITICAL")
        assert "SerializationFailure" in excerpt
        assert "non-fatal view error" not in excerpt
        assert "Stopping gracefully" not in excerpt
        assert deploy["output_tail"] == _ODOO_UPGRADE_FAILURE
        assert deploy["error"].startswith(
            "Deploy failed at step 'upgrade' (exit_code=255); code reverted to"
        )
        assert deploy["error"].endswith(
            "Cause: psycopg2.errors.SerializationFailure: could not serialize "
            "access due to concurrent update"
        )
        assert "SerializationFailure" in result["message"]

    def test_health_failure_records_the_server_log(self, settings, team, prod_repo):
        container = _container()
        container.logs.return_value = (
            b"2026-10-18 13:57:01,100 1 ERROR ? odoo.modules.loading: boom\n"
            b"Traceback (most recent call last):\n"
            b"ModuleNotFoundError: No module named 'boto3'\n"
        )
        _run_update(
            settings,
            team,
            {
                "action": "restart",
                "exit_code": 0,
                "changed_files": ["a.py"],
                "output": "",
                "message": "restarted",
            },
            [False, True],
            container,
        )
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["failed_step"] == "health"
        assert "No module named 'boto3'" in deploy["output_tail"]
        assert deploy["error"].endswith(
            "Cause: ModuleNotFoundError: No module named 'boto3'"
        )

    def test_exception_during_apply_is_its_own_cause(self, settings, team, prod_repo):
        client = MagicMock()
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(
                production_ops, "_require_container", return_value=_container()
            ),
            patch(
                "oduflow.docker_ops.env_ops.pull_environment",
                side_effect=RuntimeError("preflight query failed"),
            ),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch.object(production_ops, "_apply_checked_conf", return_value=True),
        ):
            with pytest.raises(RuntimeError, match="preflight query failed"):
                production_ops.update_production(settings, team, "erp")
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["failed_step"] == "exception"
        assert deploy["status"] == "error"
        assert deploy["error"] == "preflight query failed"

    def test_unexpected_exception_records_diagnostics(self, settings, team, prod_repo):
        # The outer BaseException handler: the record is the only evidence
        # when the client timed out, so it too carries the server log — and
        # an exception with an empty str() still names itself.
        container = _container()
        container.logs.return_value = (
            b"2026-10-18 13:57:01,100 1 CRITICAL erp odoo.service.server: "
            b"Failed to initialize database `erp`.\n"
            b"Traceback (most recent call last):\n"
            b"KeyError: 'x'\n"
        )
        with pytest.raises(RuntimeError):
            _run_update(
                settings,
                team,
                {
                    "action": "restart",
                    "exit_code": 0,
                    "changed_files": ["a.py"],
                    "message": "restarted",
                },
                [RuntimeError(""), RuntimeError("")],  # verify + handler's probe
                container,
            )
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["status"] == "error"
        assert deploy["failed_step"] == "exception"
        assert deploy["error"].startswith("RuntimeError")
        assert deploy["error"].endswith("Cause: KeyError: 'x'")
        assert "Failed to initialize database" in deploy["failure_excerpt"]
        assert "KeyError: 'x'" in deploy["output_tail"]
        assert production_registry.get_production(team, "erp")["unhealthy"] is True

    def test_dependency_code_is_recorded(self, settings, team, prod_repo):
        _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 255,
                "changed_files": ["requirements.txt"],
                "dependencies_exit_code": 1,
                "failed_step": "upgrade",
                "failed_step_output": _ODOO_UPGRADE_FAILURE,
                "message": "failed",
            },
            [True],
            _container(),
        )
        assert (
            production_ops.read_deploys(team, "erp")[-1]["dependencies_exit_code"] == 1
        )

    def test_failed_rollback_keeps_the_original_failure(
        self, settings, team, prod_repo
    ):
        _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 255,
                "changed_files": ["a.py"],
                "failed_step": "upgrade",
                "failed_step_output": _ODOO_UPGRADE_FAILURE,
                "message": "failed",
            },
            [False],
            _container(),
        )
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["status"] == "rollback_failed"
        assert deploy["error"].startswith(
            "Deploy failed at step 'upgrade' (exit_code=255); the rollback did "
            "not recover: the restart did not become healthy within "
            f"{settings.prod_health_timeout}s (configurable as [production] "
            "health_timeout); a later healthy start or restart clears the flag. "
            "Cause: psycopg2.errors.SerializationFailure"
        )
        assert "SerializationFailure" in deploy["failure_excerpt"]

    def test_success_carries_no_diagnostics(self, settings, team, prod_repo):
        _run_update(
            settings,
            team,
            {
                "action": "upgrade",
                "exit_code": 0,
                "changed_files": ["a.py"],
                "output": _ODOO_UPGRADE_FAILURE,
                "message": "ok",
            },
            [True],
            _container(),
        )
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["status"] == "success"
        for key in ("failed_step", "failure_excerpt", "output_tail"):
            assert key not in deploy


class TestFailureExcerpt:
    def test_last_critical_record_wins(self):
        output = (
            "2026-10-18 13:00:00,000 1 CRITICAL db x: first\nold\n"
            + _ODOO_UPGRADE_FAILURE
        )
        excerpt = production_ops._failure_excerpt(output)
        assert excerpt.startswith("2026-10-18 13:57:40,301 42 CRITICAL")

    def test_error_record_when_there_is_no_critical(self):
        output = (
            "2026-10-18 13:00:00,000 1 INFO db x: ok\n"
            "2026-10-18 13:00:01,000 1 ERROR db x: broken\n"
            "Traceback (most recent call last):\n"
            "ValueError: nope\n"
            "2026-10-18 13:00:02,000 1 INFO db x: after"
        )
        assert production_ops._failure_excerpt(output) == (
            "2026-10-18 13:00:01,000 1 ERROR db x: broken\n"
            "Traceback (most recent call last):\n"
            "ValueError: nope"
        )

    def test_bare_critical_yields_to_the_error_with_the_traceback(self):
        # Some Odoo versions log the CRITICAL summary without exc_info: the
        # earlier ERROR record then holds the actual exception.
        output = (
            "2026-10-18 13:00:01,000 1 ERROR db x: broken\n"
            "Traceback (most recent call last):\n"
            "ValueError: nope\n"
            "2026-10-18 13:00:02,000 1 CRITICAL db x: "
            "Failed to initialize database `db`."
        )
        excerpt = production_ops._failure_excerpt(output)
        assert excerpt.startswith("2026-10-18 13:00:01,000 1 ERROR")
        assert "ValueError: nope" in excerpt

    def test_bare_critical_without_a_traceback_anywhere_still_wins(self):
        output = (
            "2026-10-18 13:00:01,000 1 ERROR db x: broken\n"
            "2026-10-18 13:00:02,000 1 CRITICAL db x: dead"
        )
        assert (
            production_ops._failure_excerpt(output)
            == "2026-10-18 13:00:02,000 1 CRITICAL db x: dead"
        )

    def test_bare_traceback_without_log_records(self):
        # A crash before Odoo set up logging (e.g. at `import odoo`).
        output = (
            "Traceback (most recent call last):\n"
            '  File "odoo-bin", line 5\n'
            "AttributeError: module 'typing' has no attribute '_ClassVar'"
        )
        assert production_ops._failure_excerpt(output) == output

    def test_nothing_to_excerpt(self):
        assert production_ops._failure_excerpt("") == ""
        assert production_ops._failure_excerpt("ERROR: pip failed") == ""

    def test_a_long_traceback_keeps_its_header_and_end(self):
        frames = [f"  frame {i}" for i in range(500)]
        output = "\n".join(
            ["2026-10-18 13:00:01,000 1 CRITICAL db x: dead", *frames, "KeyError: 'x'"]
        )
        excerpt = production_ops._failure_excerpt(output).splitlines()
        assert len(excerpt) == production_ops._EXCERPT_LINES
        assert excerpt[0].endswith("CRITICAL db x: dead")
        assert excerpt[1] == "..."
        assert excerpt[-1] == "KeyError: 'x'"

    def test_a_huge_excerpt_is_bounded_in_chars(self):
        output = "2026-10-18 13:00:01,000 1 CRITICAL db x: dead\n" + "y" * 50_000
        excerpt = production_ops._failure_excerpt(output)
        assert len(excerpt) == production_ops._EXCERPT_CHARS
        assert excerpt.startswith("2026-10-18 13:00:01,000 1 CRITICAL")


class TestOutputTail:
    def test_keeps_the_last_lines(self):
        output = "\n".join(str(i) for i in range(1000))
        tail = production_ops._output_tail(output).splitlines()
        assert len(tail) == production_ops._OUTPUT_TAIL_LINES
        assert tail[-1] == "999"

    def test_is_bounded_in_chars_on_a_line_boundary(self):
        output = "\n".join(f"{i:04d}" + "z" * 200 for i in range(150))
        tail = production_ops._output_tail(output)
        assert len(tail) <= production_ops._OUTPUT_TAIL_CHARS
        assert tail.splitlines()[0][:4].isdigit()
        assert tail.endswith("0149" + "z" * 200)


class TestManualRollback:
    @pytest.mark.parametrize("automatic", [True, False])
    def test_legacy_rollback_restarts_with_installed_conf(
        self, settings, team, prod_repo, automatic
    ):
        from tests.test_production_ops import _conf_archive, _production_container

        repo_path, old_head, new_head = prod_repo
        container = _production_container(settings, team)
        container.status = "running"
        container.get_archive.return_value = _conf_archive(
            "[options]\ndata_dir = /var/lib/odoo"
        )
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=container),
            patch.object(
                production_ops,
                "wait_production_healthy",
                side_effect=[False, True] if automatic else [True],
            ),
            patch(
                "oduflow.docker_ops.env_ops.pull_environment",
                return_value={
                    "action": "restart",
                    "exit_code": 0,
                    "changed_files": ["a.py"],
                },
            ),
        ):
            if automatic:
                result = production_ops.update_production(settings, team, "erp")
                assert result["action"] == "rolled_back"
                assert rev_parse(repo_path) == new_head
            else:
                result = production_ops.rollback_production(
                    settings, team, "erp", old_head
                )
                assert result["healthy"]
                assert rev_parse(repo_path) == old_head
        assert production_ops.read_deploys(team, "erp")[-1]["status"] == (
            "rolled_back" if automatic else "success"
        )
        container.restart.assert_called_once()
        container.put_archive.assert_not_called()

    def test_foreign_container_blocks_reset(self, settings, team, prod_repo):
        repo_path, old_head, new_head = prod_repo
        container = _container()
        container.labels.pop("oduflow.managed")
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=container),
            pytest.raises(production_ops.ConflictError),
        ):
            production_ops.rollback_production(settings, team, "erp", old_head)
        assert rev_parse(repo_path) == new_head
        container.restart.assert_not_called()

    def test_rollback_to_explicit_commit(self, settings, team, prod_repo):
        from tests.test_production_ops import _production_container

        repo_path, old_head, new_head = prod_repo
        container = _production_container(settings, team)
        client = MagicMock()
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_require_container", return_value=container),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch.object(
                production_ops, "_apply_checked_conf", return_value=True
            ) as apply,
        ):
            result = production_ops.rollback_production(settings, team, "erp", old_head)
        apply.assert_called_once()
        assert result["healthy"] is True
        assert rev_parse(repo_path) == old_head
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["action"] == "rollback"

    def test_rollback_unknown_commit_raises(self, settings, team, prod_repo):
        from oduflow.errors import NotFoundError

        container = _container()
        client = MagicMock()
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_require_container", return_value=container),
        ):
            with pytest.raises(NotFoundError, match="not found"):
                production_ops.rollback_production(settings, team, "erp", "0" * 40)


class TestProductionDatabaseRouting:
    def test_upgrade_preflight_uses_production_cluster(self, settings, team, prod_repo):
        from oduflow.docker_ops import odoo_ops

        client = MagicMock()
        database = MagicMock()
        database.exec_run.return_value = (0, b"name,state\noduflow,installed\n")
        client.containers.get.return_value = database
        container = _container()

        def fake_pull(scoped, selected_team, env_name, **kwargs):
            assert scoped is not settings
            assert scoped.shared_db_container == settings.prod_db_container
            assert selected_team is team
            assert env_name == "prod-erp"
            assert kwargs["upgrade"] == ["oduflow"]
            odoo_ops._require_upgradeable_modules(
                scoped, selected_team, env_name, ("oduflow",)
            )
            return {
                "action": "upgrade",
                "exit_code": 0,
                "modules_upgraded": ["oduflow"],
            }

        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_require_container", return_value=container),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch.object(production_ops, "_has_routing_drift", return_value=False),
            patch("oduflow.docker_ops.env_ops.pull_environment", side_effect=fake_pull),
            patch.object(odoo_ops, "get_client", return_value=client),
            patch.object(
                odoo_ops, "load_credentials", return_value={"pg_user": "u_1_prod-erp"}
            ),
        ):
            result = production_ops.update_production(
                settings, team, "erp", upgrade=["oduflow"]
            )

        assert result["action"] == "upgrade"
        client.containers.get.assert_called_once_with(settings.prod_db_container)
        command = database.exec_run.call_args.args[0]
        assert command[command.index("-U") + 1] == "u_1_prod-erp"
        assert command[command.index("-d") + 1] == "oduflow_1_prod-erp"
        assert settings.shared_db_container == "oduflow-db"

    @pytest.mark.parametrize("healthy", [True, False])
    def test_exception_after_pull_rolls_back_code(
        self, settings, team, prod_repo, healthy
    ):
        from oduflow.errors import ExternalCommandError
        from oduflow.git_ops import reset_hard

        repo_path, old_head, new_head = prod_repo
        reset_hard(repo_path, old_head)
        container = _container()

        def fake_pull(*args, **kwargs):
            reset_hard(repo_path, new_head)
            raise ExternalCommandError("psql", 2, "fixture preflight failure")

        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(production_ops, "_require_container", return_value=container),
            patch("oduflow.docker_ops.env_ops.pull_environment", side_effect=fake_pull),
            patch.object(
                production_ops, "wait_production_healthy", return_value=healthy
            ),
            patch.object(production_ops, "_apply_checked_conf", return_value=True),
        ):
            result = production_ops.update_production(
                settings, team, "erp", upgrade=["oduflow"]
            )

        assert result["action"] == ("rolled_back" if healthy else "rollback_failed")
        assert rev_parse(repo_path) == old_head
        assert result["failed_commit"] == new_head
        assert result["exit_code"] == 1
        assert "fixture preflight failure" in result["output"]
        record = production_registry.get_production(team, "erp")
        assert record["deploy_in_progress"] is False
        assert record["unhealthy"] is not healthy
        deploy = production_ops.read_deploys(team, "erp")[-1]
        assert deploy["from_commit"] == old_head
        assert deploy["to_commit"] == new_head
        container.restart.assert_called_once()


def _deploy(settings, team, fake_pull, hook, **kwargs):
    """Run update_production with *fake_pull* standing in for the pull engine."""
    with (
        patch.object(production_ops, "pre_update_hooks", [hook]),
        patch.object(production_ops, "get_client", return_value=MagicMock()),
        patch.object(production_ops, "_require_container", return_value=_container()),
        patch("oduflow.docker_ops.env_ops.pull_environment", side_effect=fake_pull),
        patch.object(production_ops, "wait_production_healthy", return_value=True),
        patch.object(production_ops, "_has_routing_drift", return_value=False),
    ):
        return production_ops.update_production(settings, team, "erp", **kwargs)


class TestPreUpdateHooks:
    """Issue #309: the pre-update snapshot (minutes on a large filestore) runs
    only when the deploy has something to apply, against the pre-deploy code."""

    def test_nothing_to_apply_skips_hooks_and_clears_stale_flag(
        self, settings, team, prod_repo
    ):
        _repo, _old, new_head = prod_repo
        # A deploy thread that died without cleanup left the flag behind; a
        # no-op deploy is what clears it.
        production_registry.update_production(team, "erp", {"deploy_in_progress": True})
        hook = MagicMock()

        def fake_pull(*args, before_apply=None, **kw):
            return {"action": "none", "message": "Already up to date."}

        result = _deploy(settings, team, fake_pull, hook)

        hook.assert_not_called()
        assert result["action"] == "none"
        assert result["commit"] == new_head
        assert production_ops.read_deploys(team, "erp", limit=0) == []
        assert not production_registry.get_production(team, "erp").get(
            "deploy_in_progress"
        )

    def test_hooks_see_the_pre_deploy_commit(self, settings, team, prod_repo):
        from oduflow.git_ops import reset_hard

        repo_path, old_head, new_head = prod_repo
        reset_hard(repo_path, old_head)
        seen: list[str] = []

        def hook(*args):
            seen.append(rev_parse(repo_path))

        def fake_pull(*args, before_apply=None, **kw):
            reset_hard(repo_path, new_head)  # the pull moved the checkout
            before_apply()
            # The apply step must find the pulled code back in place.
            assert rev_parse(repo_path) == new_head
            return {"action": "upgrade", "exit_code": 0, "changed_files": ["a.py"]}

        result = _deploy(settings, team, fake_pull, hook)

        # The snapshot records the commit its database ran against, and the
        # running server never sees the new code while it is taken.
        assert seen == [old_head]
        assert result["commit"] == new_head
        assert result["deploy"]["to_commit"] == new_head

    def test_failing_hook_still_restores_the_pulled_code(
        self, settings, team, prod_repo
    ):
        from oduflow.git_ops import reset_hard

        repo_path, old_head, new_head = prod_repo
        reset_hard(repo_path, old_head)

        def fake_pull(*args, before_apply=None, **kw):
            reset_hard(repo_path, new_head)
            before_apply()
            return {"action": "restart", "exit_code": 0, "changed_files": ["a.py"]}

        result = _deploy(
            settings, team, fake_pull, MagicMock(side_effect=RuntimeError("s3 down"))
        )

        assert result["commit"] == new_head
        assert rev_parse(repo_path) == new_head

    def test_progress_is_reported_and_cleared(self, settings, team, prod_repo):
        from oduflow.locking import current_progress, prod_lock_key

        key = prod_lock_key(team.team_id, "erp")
        phases: list[str] = []

        def hook(*args):
            phases.append(str(current_progress(key)["phase"]))

        def fake_pull(*args, before_apply=None, **kw):
            phases.append(str(current_progress(key)["phase"]))
            before_apply()
            phases.append(str(current_progress(key)["phase"]))
            return {"action": "restart", "exit_code": 0, "changed_files": ["a.py"]}

        _deploy(settings, team, fake_pull, hook)

        assert phases == ["fetching code", "fetching code", "applying changes"]
        assert current_progress(key) is None


class TestDeployHistoryTool:
    """production_deploys returns the failure excerpt; the bulkier output tail
    only on request."""

    @pytest.fixture
    def deploys_tool(self, settings, team):
        import oduflow.server
        from oduflow.server import mcp as mcp_server

        oduflow.server._settings = replace(settings, prod_enabled=True)
        production_registry.create_production(team, "erp", {"domain": "e.example"})
        production_ops.append_deploy(
            team,
            "erp",
            {
                "status": "rolled_back",
                "failed_step": "upgrade",
                "failure_excerpt": "CRITICAL ... SerializationFailure",
                "output_tail": "the whole tail",
            },
        )
        fn = mcp_server._tool_manager._tools["production_deploys"].fn

        def call(**kwargs):
            result = fn(**kwargs)
            return asyncio.run(result) if inspect.isawaitable(result) else result

        with patch("oduflow.server._resolve_team", return_value=team):
            yield call
        oduflow.server._settings = None

    def test_output_tail_is_hidden_by_default(self, deploys_tool):
        deploys = json.loads(deploys_tool(name="erp"))
        assert deploys[-1]["failure_excerpt"] == "CRITICAL ... SerializationFailure"
        assert "output_tail" not in deploys[-1]

    def test_output_tail_on_request(self, deploys_tool):
        deploys = json.loads(deploys_tool(name="erp", include_output=True))
        assert deploys[-1]["output_tail"] == "the whole tail"


class TestDeployHistoryWebAPI:
    """The dashboard renders only the summary fields of a deploy record, so
    the endpoint never ships the bulky diagnostics."""

    def test_bulky_diagnostics_are_stripped(self, settings, team):
        from starlette.applications import Starlette
        from starlette.testclient import TestClient

        from oduflow.locking import LockManager
        from oduflow.web_ui import mount_web_ui

        production_registry.create_production(team, "erp", {"domain": "e.example"})
        production_ops.append_deploy(
            team,
            "erp",
            {
                "status": "rolled_back",
                "error": "Deploy failed at step 'upgrade'",
                "failed_step": "upgrade",
                "failure_excerpt": "CRITICAL ... SerializationFailure",
                "output_tail": "the whole tail",
            },
        )
        app = Starlette()
        web_settings = replace(settings, prod_enabled=True)
        mount_web_ui(app, lambda: web_settings, LockManager())
        response = TestClient(app).get("/api/productions/erp/deploys")
        assert response.status_code == 200, response.text
        record = response.json()["deploys"][-1]
        assert record["error"] == "Deploy failed at step 'upgrade'"
        assert record["failed_step"] == "upgrade"
        assert "output_tail" not in record
        assert "failure_excerpt" not in record


def test_refresh_restart_failure_rolls_back(settings, team, prod_repo):
    container = _container()
    container.restart.side_effect = [RuntimeError("restart failed"), None]
    with patch.object(production_ops, "_reset_code") as reset:
        result, _ = _run_update(
            settings, team, {"action": "refresh", "exit_code": 0}, [True], container
        )
    reset.assert_called_once_with(prod_repo[0], prod_repo[2], {})
    assert result["action"] == "rolled_back"
    assert "restart failed" in result["deploy"]["error"]


def test_partial_checkout_reset_cannot_report_rolled_back(settings, team, prod_repo):
    with (
        patch.object(
            production_ops,
            "_worktree_heads",
            return_value={"extra/one": "a", "extra/two": "b"},
        ),
        patch(
            "oduflow.git_ops.reset_hard",
            side_effect=[None, RuntimeError("denied"), None],
        ) as reset,
    ):
        result, _ = _run_update(
            settings, team, {"action": "upgrade", "exit_code": 1}, [True], _container()
        )
    assert reset.call_count == 3
    assert result["action"] == result["deploy"]["status"] == "rollback_failed"
    assert "extra/one" in result["deploy"]["error"]
    assert production_registry.get_production(team, "erp")["unhealthy"]


def test_manual_rollback_records_incomplete_checkout(settings, team, prod_repo):
    from oduflow.errors import FlowError

    container = _container()
    with (
        patch.object(production_ops, "get_client"),
        patch.object(production_ops, "_require_container", return_value=container),
        patch.object(
            production_ops, "_worktrees_for_commit", return_value={"extra/one": "a"}
        ),
        patch("oduflow.git_ops.reset_hard", side_effect=[None, RuntimeError("denied")]),
        patch.object(production_ops, "reapply_prod_odoo_conf"),
        patch.object(production_ops, "wait_production_healthy", return_value=True),
        pytest.raises(FlowError, match="extra/one"),
    ):
        production_ops.rollback_production(settings, team, "erp", prod_repo[1])
    container.restart.assert_not_called()
    assert production_registry.get_production(team, "erp")["unhealthy"]
    assert production_ops.read_deploys(team, "erp")[-1]["status"] == "rollback_failed"

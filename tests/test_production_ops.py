import configparser
import datetime
import fcntl
import io
import json
import os
import sqlite3
import tarfile
import tempfile
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow import production_registry
from oduflow.docker_ops import production_ops, system_ops
from oduflow.errors import ConflictError, NotFoundError, PrerequisiteNotMetError
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def team(tmp_path):
    data_dir = tmp_path / "team_1"
    data_dir.mkdir()
    return TeamSettings(
        team_id="1",
        hostname="dev.example.com",
        data_dir=str(data_dir),
        production_token="p" * 40,
    )


@pytest.fixture
def settings(team, tmp_path):
    return Settings(
        routing_mode="traefik",
        acme_email="a@b.co",
        base_data_dir=str(tmp_path),
        etc_dir=str(tmp_path / "etc"),
        teams={"1": team},
    )


class TestProdUrl:
    def test_defaults_to_https(self, settings, team):
        assert (
            production_ops.prod_url(settings, team, {"domain": "erp.example.com"})
            == "https://erp.example.com"
        )

    def test_follows_public_scheme(self, team, tmp_path):
        # tls = false with no upstream terminator: the link must be reachable.
        settings = Settings(
            routing_mode="traefik",
            routing_tls=False,
            base_data_dir=str(tmp_path),
            etc_dir=str(tmp_path / "etc"),
            public_scheme_setting="http",
            teams={"1": team},
        )
        assert (
            production_ops.prod_url(settings, team, {"domain": "erp.example.com"})
            == "http://erp.example.com"
        )

    def test_follows_team_public_scheme(self, tmp_path):
        # Per-team override: this team sits behind a TLS-terminating upstream
        # while the deployment default is plain http.
        team = TeamSettings(
            team_id="1",
            hostname="dev.example.com",
            data_dir=str(tmp_path / "team_1"),
            public_scheme_setting="https",
        )
        settings = Settings(
            routing_mode="traefik",
            routing_tls=False,
            base_data_dir=str(tmp_path),
            etc_dir=str(tmp_path / "etc"),
            public_scheme_setting="http",
            teams={"1": team},
        )
        assert (
            production_ops.prod_url(settings, team, {"domain": "erp.example.com"})
            == "https://erp.example.com"
        )


def _mock_client():
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("nf")
    return client


def _patch_create_stack(client, **overrides):
    """Patch everything create_production touches beyond the logic under test."""

    def fake_clone(repo_url, branch, repo_path, team, **kw):
        import os

        os.makedirs(repo_path, exist_ok=True)

    patches = {
        "database_uses_vector": patch.object(
            production_ops, "database_uses_vector", return_value=False
        ),
        "enable_vector": patch.object(
            production_ops, "enable_vector_in_empty_database"
        ),
        "prepare_odumcp": patch("oduflow.production_mcp.prepare_addon"),
        "provision_odumcp": patch("oduflow.production_mcp.provision"),
        "get_client": patch.object(production_ops, "get_client", return_value=client),
        "ensure_prod_infra": patch.object(production_ops, "ensure_prod_infra"),
        "ensure_team_network": patch.object(production_ops, "ensure_team_network"),
        "_db_exists": patch.object(
            production_ops, "_db_exists", return_value=overrides.get("db_exists", False)
        ),
        "_exec_sql": patch.object(production_ops, "_exec_sql"),
        "_create_pg_role": patch.object(production_ops, "_create_pg_role"),
        "_own_public_schema": patch.object(production_ops, "_own_public_schema"),
        "restrict_database_access": patch.object(
            production_ops, "restrict_database_access"
        ),
        "create_credentials": patch.object(
            production_ops,
            "create_credentials",
            return_value={"pg_user": "u_1_prod-erp", "pg_password": "pw"},
        ),
        "_clone_repo": patch(
            "oduflow.docker_ops.env_ops._clone_repo", side_effect=fake_clone
        ),
        "_init_empty_database": patch(
            "oduflow.docker_ops.env_ops._init_empty_database",
            return_value="[INIT] ok",
        ),
        "_install_apt_packages": patch(
            "oduflow.docker_ops.env_ops._install_apt_packages", return_value=""
        ),
        "_install_pip_requirements": patch(
            "oduflow.docker_ops.env_ops._install_pip_requirements",
            return_value=(False, ""),
        ),
        "get_odoo_uid_gid": patch.object(
            production_ops, "get_odoo_uid_gid", return_value="100:101"
        ),
        "chown_recursive": patch.object(production_ops, "chown_recursive"),
        "_copy_file_to_container": patch.object(
            production_ops, "_copy_file_to_container"
        ),
        "_build_prod_odoo_conf": patch.object(
            production_ops, "_build_prod_odoo_conf", return_value="/tmp/odoo.conf"
        ),
        "rev_parse": patch("oduflow.git_ops.rev_parse", return_value="deadbeef" * 5),
    }
    return patches


class _PatchAll:
    def __init__(self, patches):
        self.patches = patches
        self.mocks = {}

    def __enter__(self):
        for key, p in self.patches.items():
            self.mocks[key] = p.start()
        return self.mocks

    def __exit__(self, *exc):
        for p in self.patches.values():
            p.stop()
        return False


class TestCreateProduction:
    @pytest.mark.parametrize("stage", ["prepare_odumcp", "provision_odumcp"])
    def test_odumcp_failure_preserves_production(self, settings, team, stage, caplog):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            mocks[stage].side_effect = RuntimeError("internal-secret-error")
            with patch.object(production_ops, "_cleanup_partial_production") as cleanup:
                result = production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "main",
                    "erp.example.com",
                    "odoo:19.0",
                )
            cleanup.assert_not_called()
            if stage == "prepare_odumcp":
                mocks["provision_odumcp"].assert_not_called()
        assert result["name"] == "erp"
        assert result["odoo_container"]
        assert "sync_production_mcp" in result["notes"][0]
        assert "internal-secret-error" not in str(result)
        # The user-facing text stays generic; the cause reaches the server log.
        assert "internal-secret-error" in caplog.text
        assert "Traceback" in caplog.text
        record = production_registry.get_production(team, "erp")
        assert record["mcp"]["status"] == "sync_failed"
        assert client.containers.run.called

    def test_provisioning_prerequisite_is_reported_with_its_cause(
        self, settings, team, caplog
    ):
        """A missing production_token must not hide behind the generic warning."""
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            mocks["provision_odumcp"].side_effect = PrerequisiteNotMetError(
                "Set this team's production_token before provisioning OduMCP."
            )
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:19.0",
            )
        note = result["notes"][0]
        assert "Set this team's production_token" in note
        assert "sync_production_mcp" in note
        assert "Set this team's production_token" in caplog.text
        assert team.production_token not in str(result)
        record = production_registry.get_production(team, "erp")
        assert record["mcp"]["status"] == "sync_failed"

    def test_unsupported_odoo_version_explains_missing_odumcp(self, settings, team):
        from oduflow.production_mcp import UnsupportedOdooVersion

        client = _mock_client()
        order: list[str] = []
        client.images.pull.side_effect = lambda *a, **k: (
            order.append("pull") or MagicMock(id="sha256:example")
        )
        with _PatchAll(_patch_create_stack(client)) as mocks:

            def unsupported(*args, **kwargs):
                order.append("prepare")
                raise UnsupportedOdooVersion(
                    "Automatic OduMCP provisioning supports Odoo 16 and later; "
                    "this production runs Odoo 15."
                )

            mocks["prepare_odumcp"].side_effect = unsupported
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:15.0",
            )
            mocks["provision_odumcp"].assert_not_called()
            assert mocks["prepare_odumcp"].call_args.args[4] == "odoo:15.0"
        assert "supports Odoo 16 and later" in result["notes"][0]
        # Retrying cannot help, so the card must not suggest it.
        record = production_registry.get_production(team, "erp")
        assert record["mcp"]["status"] == "unsupported"
        # The addon series is chosen from the freshly pulled image.
        assert order == ["pull", "prepare"]

    def test_greenfield_init_reads_production_conf(self, settings, team):
        # Without it the image's stock conf decides demo data for a new
        # production database, whatever odoo.prod.conf says.
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:19.0",
            )
        init = mocks["_init_empty_database"]
        init.assert_called_once()
        assert init.call_args.args[-1] == "/tmp/odoo.conf"

    @pytest.mark.parametrize(
        "initial,expected",
        [
            ("http://localhost:8069", "http://erp.example.com"),
            ("https://custom.example.com/erp", "https://custom.example.com/erp"),
        ],
    )
    def test_fresh_production_base_url(self, settings, team, initial, expected):
        team = replace(team, public_scheme_setting="http")
        client = _mock_client()
        params = sqlite3.connect(":memory:")

        def init(*args):
            params.execute("CREATE TABLE ir_config_parameter (key TEXT, value TEXT)")
            params.execute(
                "INSERT INTO ir_config_parameter VALUES ('web.base.url', ?)", (initial,)
            )
            return "[INIT] ok"

        def sql(client, settings, statement, db="postgres", **kwargs):
            if db != "postgres":
                assert (db, kwargs) == (
                    production_ops.prod_db_name(team, "erp"),
                    {
                        "container_name": settings.prod_db_container,
                        "user": "u_1_prod-erp",
                    },
                )
                params.execute(statement)

        try:
            with _PatchAll(_patch_create_stack(client)) as mocks:
                mocks["_init_empty_database"].side_effect = init
                mocks["_exec_sql"].side_effect = sql
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "main",
                    "erp.example.com",
                    "odoo:19.0",
                )
            assert params.execute(
                "SELECT value FROM ir_config_parameter"
            ).fetchone() == (expected,)
        finally:
            params.close()

    def test_requires_traefik_mode(self, settings, team):
        port_settings = Settings(
            routing_mode="port",
            base_data_dir=settings.base_data_dir,
            teams={"1": team},
        )
        with pytest.raises(PrerequisiteNotMetError, match="traefik"):
            production_ops.create_production(
                port_settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
            )

    def test_domain_conflict_rejected(self, settings, team):
        production_registry.create_production(
            team, "other", {"domain": "erp.example.com"}
        )
        with pytest.raises(ConflictError, match="already used"):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
            )

    def test_invalid_domain_rejected(self, settings, team):
        with pytest.raises(ValueError, match="Invalid domain"):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "https://erp.example.com",
                "odoo:18.0",
            )

    def _create(self, settings, team, **kwargs):
        return production_ops.create_production(
            settings,
            team,
            "erp",
            "https://github.com/o/r.git",
            "main",
            "erp.example.com",
            "odoo:18.0",
            **kwargs,
        )

    def test_orphan_db_refused_with_manual_drop(self, settings, team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client, db_exists=True)):
            with pytest.raises(ConflictError) as excinfo:
                self._create(settings, team)
        message = str(excinfo.value)
        assert "No production 'erp' is registered" in message
        assert (
            f"docker exec {settings.prod_db_container} psql -U {settings.db_user} "
            "-d postgres -c 'DROP DATABASE \"oduflow_1_prod-erp\" WITH (FORCE);'"
        ) in message
        # delete_production needs a registry record: never the advice here.
        assert "delete_production" not in message
        # No registry record or workspace left behind.
        assert "erp" not in production_registry.list_productions(team)
        assert not os.path.isdir(production_ops._workspace(team, "erp"))

    def test_unmarked_workspace_refused(self, settings, team):
        workspace = production_ops._workspace(team, "erp")
        os.makedirs(os.path.join(workspace, "repo"))
        sentinel = os.path.join(workspace, "filestore-sentinel")
        with open(sentinel, "w") as fh:
            fh.write("precious")
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            with pytest.raises(ConflictError) as excinfo:
                self._create(settings, team)
            mocks["_clone_repo"].assert_not_called()
        message = str(excinfo.value)
        assert "nothing marks these leftovers as deleted" in message
        assert f"workspace '{workspace}'" in message
        # The database is gone: no DROP DATABASE advice.
        assert "DROP DATABASE" not in message
        assert os.path.exists(sentinel)
        assert "erp" not in production_registry.list_productions(team)

    def test_tombstoned_db_refused_with_purge_advice(self, settings, team):
        production_ops._write_tombstone(team, "erp", "oduflow_1_prod-erp")
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client, db_exists=True)):
            with pytest.raises(ConflictError) as excinfo:
                self._create(settings, team)
        message = str(excinfo.value)
        assert "database 'oduflow_1_prod-erp' and workspace" in message
        assert "--purge-deleted-productions" in message
        assert "--team 1" in message
        assert "delete_production" not in message
        # The refusal leaves the soft-deleted leftovers as they were.
        assert os.path.isfile(production_ops._tombstone_path(team, "erp"))

    def test_kept_workspace_refused_after_its_db_was_dropped(self, settings, team):
        """Re-creating a soft-deleted name over its kept workspace would hit
        the old repo at git clone and mix the old filestore and deploy
        history into the new production: refused up front, untouched."""
        production_ops._write_tombstone(team, "erp", "oduflow_1_prod-erp")
        tombstone = production_ops._tombstone_path(team, "erp")
        with open(tombstone) as f:
            marker = f.read()
        workspace = production_ops._workspace(team, "erp")
        os.makedirs(os.path.join(workspace, "repo"))
        sentinel = os.path.join(workspace, "filestore-sentinel")
        with open(sentinel, "w") as fh:
            fh.write("precious")
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            with pytest.raises(ConflictError) as excinfo:
                self._create(settings, team)
            mocks["_clone_repo"].assert_not_called()
        message = str(excinfo.value)
        assert f"are still kept: workspace '{workspace}'" in message
        assert "--purge-deleted-productions" in message
        # The purge clock keeps running from the original deletion.
        with open(tombstone) as f:
            assert f.read() == marker
        assert os.path.exists(sentinel)
        assert "erp" not in production_registry.list_productions(team)

    def test_registered_name_refused_before_db_check(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client, db_exists=True)) as mocks:
            with pytest.raises(ConflictError, match="Production 'erp' already exists"):
                self._create(settings, team)
            mocks["_db_exists"].assert_not_called()
            mocks["ensure_prod_infra"].assert_not_called()
        # The live production's record is untouched.
        assert production_registry.get_production(team, "erp")["domain"] == "e.x.com"

    def test_name_registered_meanwhile_is_not_called_a_leftover(self, settings, team):
        """A concurrent create that registers the name after the early check
        owns its database: never advise dropping it."""

        def concurrent_create(*args, **kwargs):
            production_registry.create_production(team, "erp", {})
            return True

        client = _mock_client()
        patches = _patch_create_stack(client)
        patches["_db_exists"] = patch.object(
            production_ops, "_db_exists", side_effect=concurrent_create
        )
        with _PatchAll(patches):
            with pytest.raises(ConflictError) as excinfo:
                self._create(settings, team)
        assert "Production 'erp' already exists" in str(excinfo.value)
        assert "DROP DATABASE" not in str(excinfo.value)

    @staticmethod
    def _failing_drop(client, settings, sql, **kw):
        if sql.startswith("DROP DATABASE"):
            raise RuntimeError("pg down")
        return ""

    def test_undroppable_db_tombstoned_for_purge(self, settings, team):
        client = _mock_client()
        client.containers.run.side_effect = RuntimeError("boom")
        patches = _patch_create_stack(client)
        patches["_exec_sql"] = patch.object(
            production_ops, "_exec_sql", side_effect=self._failing_drop
        )
        with _PatchAll(patches):
            with pytest.raises(RuntimeError, match="boom"):
                self._create(settings, team)

        assert "erp" not in production_registry.list_productions(team)
        with open(production_ops._tombstone_path(team, "erp")) as f:
            assert json.load(f)["db_name"] == "oduflow_1_prod-erp"

        # The purge sweep now reclaims what the rollback could not.
        issued = []
        with (
            patch.object(production_ops, "get_client", return_value=_mock_client()),
            patch.object(
                production_ops,
                "_exec_sql",
                side_effect=lambda c, s, sql, **kw: issued.append(sql) or "",
            ),
            patch.object(production_ops, "_drop_pg_role"),
        ):
            result = production_ops.purge_deleted_productions(settings, team)
        assert result["purged"] == ["erp"]
        assert any('DROP DATABASE IF EXISTS "oduflow_1_prod-erp"' in s for s in issued)
        assert not os.path.isdir(production_ops._workspace(team, "erp"))

    def test_rollback_tombstones_only_once_the_record_is_gone(self, settings, team):
        """The purge sweep clears a tombstone it finds on a registered
        production as stale, so one written before the registry delete could
        be lost to a sweep in between."""
        registered_at_write = []
        real_write = production_ops._write_tombstone

        def spy_write(team_, name, env_db):
            registered_at_write.append(
                name in production_registry.list_productions(team_)
            )
            real_write(team_, name, env_db)

        client = _mock_client()
        client.containers.run.side_effect = RuntimeError("boom")
        patches = _patch_create_stack(client)
        patches["_exec_sql"] = patch.object(
            production_ops, "_exec_sql", side_effect=self._failing_drop
        )
        patches["_write_tombstone"] = patch.object(
            production_ops, "_write_tombstone", side_effect=spy_write
        )
        with _PatchAll(patches):
            with pytest.raises(RuntimeError, match="boom"):
                self._create(settings, team)
        assert registered_at_write == [False]

    def test_failure_before_create_database_never_touches_the_cluster(
        self, settings, team
    ):
        """With PG unreachable, a create that failed before CREATE DATABASE
        has nothing to drop: the workspace goes, nothing is tombstoned."""
        issued = []

        def pg_down(client, settings, sql, **kw):
            issued.append(sql)
            raise RuntimeError("pg down")

        client = _mock_client()
        patches = _patch_create_stack(client)
        patches["_clone_repo"] = patch(
            "oduflow.docker_ops.env_ops._clone_repo",
            side_effect=RuntimeError("clone failed"),
        )
        patches["_exec_sql"] = patch.object(
            production_ops, "_exec_sql", side_effect=pg_down
        )
        # Reachable for the leftover check, gone by the rollback.
        patches["_db_exists"] = patch.object(
            production_ops,
            "_db_exists",
            side_effect=[False, RuntimeError("pg down")],
        )
        with _PatchAll(patches):
            with pytest.raises(RuntimeError, match="clone failed"):
                self._create(settings, team)

        assert issued == []
        assert not os.path.isdir(production_ops._workspace(team, "erp"))
        assert "erp" not in production_registry.list_productions(team)

    def test_failed_create_removes_fresh_workspace(self, settings, team):
        """The rollback removes the workspace this attempt created."""
        client = _mock_client()
        workspace = production_ops._workspace(team, "erp")
        assert not os.path.isdir(workspace)

        patches = _patch_create_stack(client)
        patches["_clone_repo"] = patch(
            "oduflow.docker_ops.env_ops._clone_repo",
            side_effect=RuntimeError("clone failed"),
        )
        with _PatchAll(patches):
            with pytest.raises(RuntimeError, match="clone failed"):
                self._create(settings, team)

        assert not os.path.isdir(workspace)
        assert "erp" not in production_registry.list_productions(team)

    def test_failed_create_unregisters_extra_worktrees(self, settings, team):
        workspace = production_ops._workspace(team, "erp")
        wt_path = os.path.join(workspace, "extra", "acme")

        def fake_worktree(team_, repo_name, branch, target_path):
            os.makedirs(target_path)
            return target_path

        client = _mock_client()
        client.containers.run.side_effect = RuntimeError("boom")
        patches = _patch_create_stack(client)
        patches["create_worktree"] = patch(
            "oduflow.extra_addons.create_worktree", side_effect=fake_worktree
        )
        patches["resolve_extra_addons_path"] = patch(
            "oduflow.extra_addons.resolve_extra_addons_path",
            side_effect=lambda path, repo_name: path,
        )
        patches["remove_worktree"] = patch("oduflow.extra_addons.remove_worktree")
        with _PatchAll(patches) as mocks:
            with pytest.raises(RuntimeError, match="boom"):
                self._create(settings, team, extra_addons={"acme": "main"})
            mocks["remove_worktree"].assert_called_once_with(team, "acme", wt_path)

        assert not os.path.isdir(workspace)
        assert "erp" not in production_registry.list_productions(team)

    def test_create_self_signed_tls(self, settings, team):
        # tls = {} with an acme_email: the resolver is declared but managed
        # routes must not reference it.
        settings = replace(settings, routing_tls_auto=False)
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "production",
                "erp.example.com",
                "odoo:18.0",
            )
        labels = client.containers.run.call_args.kwargs["labels"]
        prefix = "traefik.http.routers.oduflow-1-prod-erp"
        assert labels[f"{prefix}.entrypoints"] == "websecure"
        assert labels[f"{prefix}.tls"] == "true"
        assert f"{prefix}.tls.certresolver" not in labels

    def test_create_labels_and_registry(self, settings, team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "production",
                "erp.example.com",
                "odoo:18.0",
                auto_update=True,
            )

        kwargs = client.containers.run.call_args[1]
        labels = kwargs["labels"]
        # Production namespace markers, no dev branch label, no scoped token.
        assert labels["oduflow.prod"] == "true"
        assert labels["oduflow.prod_name"] == "erp"
        assert labels["oduflow.domain"] == "erp.example.com"
        assert settings.branch_label not in labels
        assert not any(k.startswith("oduflow.mcp_token") for k in labels)
        # Custom domain routed via Traefik with TLS.
        assert (
            labels["traefik.http.routers.oduflow-1-prod-erp.rule"]
            == "Host(`erp.example.com`)"
        )
        assert (
            labels["traefik.http.routers.oduflow-1-prod-erp.tls.certresolver"]
            == "letsencrypt"
        )
        # Serving command has no --dev=xml.
        assert kwargs["command"] == "odoo -d oduflow_1_prod-erp"
        assert kwargs["environment"]["HOST"] == settings.prod_db_container
        assert kwargs["extra_hosts"] == {"host.docker.internal": "host-gateway"}

        record = production_registry.get_production(team, "erp")
        assert record["auto_update"] is True
        assert record["branch"] == "production"
        assert result["database"] == "oduflow_1_prod-erp"
        # Deploy history recorded the creation.
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["action"] == "create"
        assert deploys[-1]["status"] == "success"

    def test_failure_rolls_back_registry(self, settings, team):
        client = _mock_client()
        client.containers.run.side_effect = RuntimeError("boom")
        with _PatchAll(_patch_create_stack(client)):
            with pytest.raises(RuntimeError, match="boom"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "main",
                    "erp.example.com",
                    "odoo:18.0",
                )
        assert "erp" not in production_registry.list_productions(team)


class TestBaseDomainProductions:
    @pytest.fixture
    def zone_team(self, tmp_path):
        data_dir = tmp_path / "team_z"
        data_dir.mkdir()
        return TeamSettings(
            team_id="1",
            hostname="oduflow.demo.example.com",
            base_domain="demo.example.com",
            production_token="p" * 40,
            data_dir=str(data_dir),
        )

    @pytest.fixture
    def zone_settings(self, zone_team, tmp_path):
        return Settings(
            routing_mode="traefik",
            acme_email="a@b.co",
            base_data_dir=str(tmp_path),
            etc_dir=str(tmp_path / "etc"),
            teams={"1": zone_team},
        )

    def test_prod_host_rule_joins_all_domains(self):
        assert (
            production_ops.prod_host_rule(
                {"domain": "demo.example.com", "extra_domains": ["myodoo.pl"]}
            )
            == "Host(`demo.example.com`) || Host(`myodoo.pl`)"
        )
        assert (
            production_ops.prod_host_rule({"domain": "erp.example.com"})
            == "Host(`erp.example.com`)"
        )

    def test_out_of_zone_primary_rejected(self, zone_settings, zone_team):
        with pytest.raises(ValueError, match="outside the team zone"):
            production_ops.create_production(
                zone_settings,
                zone_team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.customer.com",
                "odoo:18.0",
            )

    def test_first_production_defaults_to_apex(self, zone_settings, zone_team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            result = production_ops.create_production(
                zone_settings,
                zone_team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "",
                "odoo:18.0",
            )

        assert result["domain"] == "demo.example.com"
        record = production_registry.get_production(zone_team, "erp")
        assert record["domain"] == "demo.example.com"

    def test_second_production_defaults_to_subdomain(self, zone_settings, zone_team):
        production_registry.create_production(
            zone_team, "erp", {"domain": "demo.example.com"}
        )
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            result = production_ops.create_production(
                zone_settings,
                zone_team,
                "crm",
                "https://github.com/o/r.git",
                "main",
                "",
                "odoo:18.0",
            )

        assert result["domain"] == "crm.demo.example.com"

    def test_extra_domains_stored_and_routed(self, zone_settings, zone_team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            production_ops.create_production(
                zone_settings,
                zone_team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "demo.example.com",
                "odoo:18.0",
                extra_domains=["myodoo.pl", "MYODOO.pl", "demo.example.com"],
            )

        record = production_registry.get_production(zone_team, "erp")
        # Deduplicated, lowercased, primary overlap dropped.
        assert record["extra_domains"] == ["myodoo.pl"]
        labels = client.containers.run.call_args[1]["labels"]
        assert (
            labels["traefik.http.routers.oduflow-1-prod-erp.rule"]
            == "Host(`demo.example.com`) || Host(`myodoo.pl`)"
        )

    def test_extra_domain_conflict_rejected(self, zone_settings, zone_team):
        production_registry.create_production(
            zone_team, "other", {"domain": "x.demo.example.com"}
        )
        with pytest.raises(ConflictError, match="already used"):
            production_ops.create_production(
                zone_settings,
                zone_team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "demo.example.com",
                "odoo:18.0",
                extra_domains=["x.demo.example.com"],
            )


class TestDeleteProduction:
    def test_missing_raises(self, settings, team):
        with pytest.raises(NotFoundError):
            production_ops.delete_production(settings, team, "nope")

    def test_default_keeps_database(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            result = production_ops.delete_production(settings, team, "erp")
        assert result["database_dropped"] is False
        assert any("oduflow_1_prod-erp" in k for k in result["kept"])
        assert "erp" not in production_registry.list_productions(team)

    def test_failed_drop_preserves_tombstone_and_workspace(self, settings, team):
        _seed_prod_record(team)
        repo = Path(production_ops._workspace(team, "erp"), "repo")
        with (
            patch.object(production_ops, "get_client", return_value=_mock_client()),
            patch.object(
                production_ops, "_exec_sql", side_effect=RuntimeError("offline")
            ),
            patch.object(production_ops, "_drop_pg_role") as drop_role,
        ):
            result = production_ops.delete_production(
                settings, team, "erp", drop_database=True
            )
        assert not result["database_dropped"]
        assert result["kept"]
        assert repo.is_dir()
        assert Path(production_ops._tombstone_path(team, "erp")).is_file()
        assert "erp" not in production_registry.list_productions(team)
        drop_role.assert_not_called()

    def test_drop_database(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        client = _mock_client()
        issued = []
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(
                production_ops,
                "_exec_sql",
                side_effect=lambda c, s, sql, **kw: issued.append(sql) or "",
            ),
            patch.object(production_ops, "_drop_pg_role"),
        ):
            result = production_ops.delete_production(
                settings, team, "erp", drop_database=True
            )
        assert result["database_dropped"] is True
        assert any("DROP DATABASE" in s for s in issued)


class TestRuntimeStatus:
    def test_status_priorities(self):
        running = MagicMock()
        running.status = "running"
        assert production_ops._runtime_status(running, {}) == "running"
        assert (
            production_ops._runtime_status(running, {"deploy_in_progress": True})
            == "deploying"
        )
        assert (
            production_ops._runtime_status(running, {"unhealthy": True}) == "unhealthy"
        )
        assert production_ops._runtime_status(None, {}) == "broken"
        stopped = MagicMock()
        stopped.status = "exited"
        assert production_ops._runtime_status(stopped, {}) == "stopped"


class TestProdConfChain:
    def test_bundled_fallback(self, settings, team, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        path = production_ops._prod_base_conf_path(settings, team, str(repo))
        assert path.endswith("odoo-prod.conf")

    def test_repo_conf_is_ignored(self, settings, team, tmp_path, caplog):
        # Whoever can push to the branch must not tune the production server.
        repo = tmp_path / "repo"
        (repo / ".oduflow").mkdir(parents=True)
        (repo / ".oduflow" / "odoo.prod.conf").write_text("[options]\n")
        path = production_ops._prod_base_conf_path(settings, team, str(repo))
        assert path.endswith("odoo-prod.conf")
        assert "Ignoring" in caplog.text
        team_conf = tmp_path / "team_1" / "odoo.prod.conf"
        team_conf.write_text("[options]\n")
        assert production_ops._prod_base_conf_path(settings, team, str(repo)) == str(
            team_conf
        )

    def test_team_conf_beats_bundled(self, settings, team, tmp_path):
        repo = tmp_path / "repo"
        repo.mkdir()
        team_conf = tmp_path / "team_1" / "odoo.prod.conf"
        team_conf.write_text("[options]\n")
        assert production_ops._prod_base_conf_path(settings, team, str(repo)) == str(
            team_conf
        )


class TestTombstone:
    def test_soft_delete_writes_tombstone(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            production_ops.delete_production(settings, team, "erp")
        ts = production_ops._tombstone_path(team, "erp")
        assert os.path.isfile(ts)
        with open(ts) as f:
            payload = json.load(f)
        assert payload["name"] == "erp"
        assert payload["db_name"] == "oduflow_1_prod-erp"
        assert payload["deleted_at"]

    def test_drop_database_leaves_no_tombstone(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        client = _mock_client()
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_exec_sql", return_value=""),
            patch.object(production_ops, "_drop_pg_role"),
        ):
            production_ops.delete_production(settings, team, "erp", drop_database=True)
        assert not os.path.isdir(production_ops._workspace(team, "erp"))


class TestPurgeDeletedProductions:
    def _soft_delete(self, settings, team, name="erp"):
        production_registry.create_production(team, name, {"domain": "e.x.com"})
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            production_ops.delete_production(settings, team, name)

    def _age_tombstone(self, team, name, hours):
        ts = production_ops._tombstone_path(team, name)
        with open(ts) as f:
            payload = json.load(f)
        moment = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(
            hours=hours
        )
        payload["deleted_at"] = moment.isoformat()
        with open(ts, "w") as f:
            json.dump(payload, f)

    def test_purges_tombstoned_leftovers(self, settings, team):
        self._soft_delete(settings, team)
        issued = []
        with (
            patch.object(production_ops, "get_client", return_value=_mock_client()),
            patch.object(
                production_ops,
                "_exec_sql",
                side_effect=lambda c, s, sql, **kw: issued.append(sql) or "",
            ),
            patch.object(production_ops, "_drop_pg_role"),
        ):
            result = production_ops.purge_deleted_productions(settings, team)
        assert result["purged"] == ["erp"]
        assert any("DROP DATABASE" in s for s in issued)
        assert not os.path.isdir(production_ops._workspace(team, "erp"))

    def test_purge_rechecks_the_registry_inside_the_lock(self, settings, team):
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        production_ops._write_tombstone(team, "erp", "oduflow_1_prod-erp")
        locks = MagicMock()
        locks.acquire_env.side_effect = lambda *a, **kw: (
            production_registry.delete_production(team, "erp")
        )
        result = production_ops.purge_deleted_productions(
            settings, team, older_than_hours=72, locks=locks
        )
        assert result["pending"] == ["erp"]
        assert Path(production_ops._tombstone_path(team, "erp")).is_file()
        locks.release_env.assert_called_once()

    def test_respects_age_cutoff(self, settings, team):
        self._soft_delete(settings, team)
        result = production_ops.purge_deleted_productions(
            settings, team, older_than_hours=72
        )
        assert result["purged"] == []
        assert result["pending"] == ["erp"]
        assert os.path.isfile(production_ops._tombstone_path(team, "erp"))

    def test_purges_after_cutoff(self, settings, team):
        self._soft_delete(settings, team)
        self._age_tombstone(team, "erp", hours=73)
        with (
            patch.object(production_ops, "get_client", return_value=_mock_client()),
            patch.object(production_ops, "_exec_sql", return_value=""),
            patch.object(production_ops, "_drop_pg_role"),
        ):
            result = production_ops.purge_deleted_productions(
                settings, team, older_than_hours=72
            )
        assert result["purged"] == ["erp"]

    def test_dry_run_touches_nothing(self, settings, team):
        self._soft_delete(settings, team)
        result = production_ops.purge_deleted_productions(settings, team, dry_run=True)
        assert result["dry_run"] is True
        assert result["purged"] == ["erp"]
        assert os.path.isdir(production_ops._workspace(team, "erp"))

    def test_registered_production_never_purged(self, settings, team):
        # A stale tombstone inside a live production's workspace: cleared,
        # bytes untouched.
        production_registry.create_production(team, "erp", {"domain": "e.x.com"})
        production_ops._write_tombstone(team, "erp", "oduflow_1_prod-erp")
        result = production_ops.purge_deleted_productions(settings, team)
        assert result["purged"] == []
        assert not os.path.isfile(production_ops._tombstone_path(team, "erp"))
        assert os.path.isdir(production_ops._workspace(team, "erp"))
        assert "erp" in production_registry.list_productions(team)

    def test_workspace_without_tombstone_ignored(self, settings, team):
        os.makedirs(production_ops._workspace(team, "erp"))
        result = production_ops.purge_deleted_productions(settings, team)
        assert result["purged"] == []
        assert os.path.isdir(production_ops._workspace(team, "erp"))

    def test_db_drop_failure_keeps_workspace_for_retry(self, settings, team):
        self._soft_delete(settings, team)
        with (
            patch.object(production_ops, "get_client", return_value=_mock_client()),
            patch.object(
                production_ops, "_exec_sql", side_effect=RuntimeError("pg down")
            ),
        ):
            result = production_ops.purge_deleted_productions(settings, team)
        assert result["purged"] == []
        assert result["pending"] == ["erp"]
        assert result["warnings"]
        assert os.path.isfile(production_ops._tombstone_path(team, "erp"))

    def test_unreadable_tombstone_restarts_clock(self, settings, team):
        self._soft_delete(settings, team)
        with open(production_ops._tombstone_path(team, "erp"), "w") as f:
            f.write("not json")
        result = production_ops.purge_deleted_productions(
            settings, team, older_than_hours=72
        )
        assert result["purged"] == []
        assert result["warnings"]
        with open(production_ops._tombstone_path(team, "erp")) as f:
            assert json.load(f)["name"] == "erp"


class TestProdOdooConfOverrides:
    def test_user_overrides_win_and_reserved_keys_are_dropped(
        self, settings, team, tmp_path
    ):
        production_registry.create_production(
            team,
            "erp",
            {
                "odoo_conf": {
                    "workers": "2",
                    "limit_time_real": "300",
                    "addons_path": "/evil",
                    "db_host": "evil",
                }
            },
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "generated.conf"
        with (
            patch(
                "oduflow.pg_tune.detect_resources",
                return_value={"total_ram_mb": 8192, "cpu_count": 4},
            ),
            patch(
                "oduflow.prod_tune.compute_odoo_worker_settings",
                return_value={"workers": "7"},
            ),
        ):
            production_ops._build_prod_odoo_conf(
                settings, team, "erp", str(repo), [], output_path=str(out)
            )
        import configparser

        cp = configparser.RawConfigParser()
        cp.optionxform = str
        cp.read(out)
        # The user's explicit value beats the auto-tuned one.
        assert cp.get("options", "workers") == "2"
        assert cp.get("options", "limit_time_real") == "300"
        # Managed keys from a hand-edited record are ignored/stripped.
        assert "/evil" not in cp.get("options", "addons_path")
        assert not cp.has_option("options", "db_host")


class TestSetProductionOdooConf:
    def test_reserved_key_rejected(self, settings, team):
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="addons_path"):
            production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"addons_path": "/x"}
            )

    def test_invalid_key_rejected(self, settings, team):
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="Invalid odoo.conf option"):
            production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"bad key": "1"}
            )

    def test_set_and_unset_merge_into_registry(self, settings, team):
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"workers": "2", "limit_time_real": "300"}}
        )
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            result = production_ops.set_production_odoo_conf(
                settings,
                team,
                "erp",
                set_options={"max_cron_threads": "1"},
                unset_options=["limit_time_real"],
            )
        assert result["odoo_conf"] == {"workers": "2", "max_cron_threads": "1"}
        record = production_registry.get_production(team, "erp")
        assert record["odoo_conf"] == {"workers": "2", "max_cron_threads": "1"}
        # No container to converge: recorded only.
        assert result["applied"] is False
        assert result["restarted"] is False

    def test_running_container_gets_conf_and_restart(self, settings, team):
        production_registry.create_production(team, "erp", {})
        container = _production_container(settings, team)
        container.status = "running"
        client = MagicMock()
        client.containers.get.return_value = container
        with (
            patch.object(production_ops, "get_client", return_value=client),
            patch.object(production_ops, "_apply_checked_conf") as reapply,
        ):
            result = production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"workers": "3"}
            )
        reapply.assert_called_once()
        container.restart.assert_called_once()
        assert result["applied"] is True
        assert result["restarted"] is True

    def test_reserved_key_rejected_case_insensitively(self, settings, team):
        # Odoo lowercases option names on read: DB_HOST would become db_host.
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="db_host"):
            production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"DB_HOST": "evil"}
            )

    def test_unchanged_overrides_skip_container_restart(self, settings, team):
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"workers": "2"}}
        )
        container = MagicMock()
        container.status = "running"
        container.labels = {settings.team_label: "1"}
        client = MagicMock()
        client.containers.get.return_value = container
        with patch.object(production_ops, "get_client", return_value=client):
            result = production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"workers": "2"}
            )
        container.restart.assert_not_called()
        assert result["restarted"] is False
        assert "unchanged" in result["message"]

    def test_replace_makes_options_the_full_set(self, settings, team):
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"workers": "2", "limit_time_real": "300"}}
        )
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            result = production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"workers": "3"}, replace=True
            )
        assert result["odoo_conf"] == {"workers": "3"}
        record = production_registry.get_production(team, "erp")
        assert record["odoo_conf"] == {"workers": "3"}


class TestDatabaseManagerOverrides:
    """list_db unlocks /web/database/*; the master password is the only lock."""

    STRONG = "correct-horse-battery"

    def _conf(self, settings, team, **kwargs):
        client = _mock_client()
        with patch.object(production_ops, "get_client", return_value=client):
            return production_ops.set_production_odoo_conf(
                settings, team, "erp", **kwargs
            )

    def test_enabling_without_a_password_is_refused(self, settings, team):
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="admin_passwd"):
            self._conf(settings, team, set_options={"list_db": "True"})
        # Nothing stored: the refusal happens before the registry write.
        assert production_registry.get_production(team, "erp")["odoo_conf"] == {}

    @pytest.mark.parametrize("weak", ["admin", "Admin", "short", " padded-password "])
    def test_weak_password_is_refused(self, settings, team, weak):
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="admin_passwd"):
            self._conf(
                settings, team, set_options={"list_db": "True", "admin_passwd": weak}
            )

    def test_enabling_with_a_password_is_accepted(self, settings, team):
        production_registry.create_production(team, "erp", {})
        result = self._conf(
            settings,
            team,
            set_options={"list_db": "True", "admin_passwd": self.STRONG},
        )
        assert result["odoo_conf"] == {
            "list_db": "True",
            "admin_passwd": self.STRONG,
        }

    @pytest.mark.parametrize("value", ["0", "no", "off", "FALSE", "none"])
    def test_non_boolean_list_db_is_refused(self, settings, team, value):
        # Odoo converts only True/true/False/false; everything else stays a
        # truthy string, so `list_db = 0` would *enable* the manager.
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match="exactly True or False"):
            self._conf(settings, team, set_options={"list_db": value})

    def test_disabling_needs_no_password(self, settings, team):
        production_registry.create_production(team, "erp", {})
        result = self._conf(settings, team, set_options={"list_db": "False"})
        assert result["odoo_conf"] == {"list_db": "False"}

    def test_dropping_the_password_while_enabled_is_refused(self, settings, team):
        production_registry.create_production(
            team,
            "erp",
            {"odoo_conf": {"list_db": "True", "admin_passwd": self.STRONG}},
        )
        with pytest.raises(ValueError, match="admin_passwd"):
            self._conf(settings, team, unset_options=["admin_passwd"])
        # Turning both off in one call is fine.
        result = self._conf(settings, team, unset_options=["admin_passwd", "list_db"])
        assert result["odoo_conf"] == {}

    def test_password_from_the_team_conf_satisfies_the_rule(
        self, settings, team, tmp_path
    ):
        production_registry.create_production(team, "erp", {})
        (tmp_path / "team_1" / "odoo.prod.conf").write_text(
            f"[options]\nadmin_passwd = {self.STRONG}\n"
        )
        result = self._conf(settings, team, set_options={"list_db": "True"})
        assert result["odoo_conf"] == {"list_db": "True"}

    def test_hand_edited_record_cannot_open_the_manager(self, settings, team, tmp_path):
        # productions.json is operator-writable; a conf rebuild must fail
        # closed rather than serve the manager behind Odoo's default password.
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"list_db": "True"}}
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "generated.conf"
        with patch(
            "oduflow.pg_tune.detect_resources",
            return_value={"total_ram_mb": 8192, "cpu_count": 4},
        ):
            production_ops._build_prod_odoo_conf(
                settings, team, "erp", str(repo), [], output_path=str(out)
            )
        cp = configparser.RawConfigParser()
        cp.read(out)
        assert cp.get("options", "list_db") == "False"

    def test_generated_conf_is_owner_only(self, settings, team, tmp_path):
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"admin_passwd": self.STRONG}}
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "generated.conf"
        with patch(
            "oduflow.pg_tune.detect_resources",
            return_value={"total_ram_mb": 8192, "cpu_count": 4},
        ):
            production_ops._build_prod_odoo_conf(
                settings, team, "erp", str(repo), [], output_path=str(out)
            )
        assert out.stat().st_mode & 0o777 == 0o600
        assert self.STRONG in out.read_text()

    def test_masking_hides_credentials_only(self):
        masked = production_ops.mask_odoo_conf(
            {
                "admin_passwd": self.STRONG,
                "smtp_password": "mail-secret",
                "smtp_user": "mailer",
                "workers": "4",
            }
        )
        assert masked == {
            "admin_passwd": production_ops.MASKED_VALUE,
            "smtp_password": production_ops.MASKED_VALUE,
            "smtp_user": "mailer",
            "workers": "4",
        }


def _seed_prod_record(team, **overrides):
    record = {
        "domain": "erp.example.com",
        "repo_url": "https://github.com/o/r.git",
        "branch": "production",
        "odoo_image": "odoo:18.0",
        "git_user": "",
        "extra_addons": {},
        "created_at": "2026-01-01T00:00:00+00:00",
    }
    record.update(overrides)
    # A checkout on disk matches the record (reconfigure treats a missing
    # checkout as drift to repair, not as a no-op).
    from oduflow.naming import get_repo_path, prod_env_name

    os.makedirs(get_repo_path(prod_env_name("erp"), team.workspaces_dir), exist_ok=True)
    return production_registry.create_production(team, "erp", record)


def _patch_reconfigure_stack(client):
    def fake_clone(repo_url, branch, repo_path, team, **kw):
        os.makedirs(repo_path, exist_ok=True)

    patches = {
        "get_client": patch.object(production_ops, "get_client", return_value=client),
        "load_credentials": patch.object(
            production_ops,
            "load_credentials",
            return_value={"pg_user": "u_1_prod-erp", "pg_password": "pw"},
        ),
        "_build_prod_odoo_conf": patch.object(
            production_ops, "_build_prod_odoo_conf", return_value="/tmp/odoo.conf"
        ),
        "_copy_file_to_container": patch.object(
            production_ops, "_copy_file_to_container"
        ),
        "_install_apt_packages": patch(
            "oduflow.docker_ops.env_ops._install_apt_packages", return_value=""
        ),
        "_install_pip_requirements": patch(
            "oduflow.docker_ops.env_ops._install_pip_requirements",
            return_value=(False, ""),
        ),
        "wait_production_healthy": patch.object(
            production_ops, "wait_production_healthy", return_value=True
        ),
        "fetch_branch": patch("oduflow.git_ops.fetch_branch", return_value="abc123"),
        "checkout_branch": patch(
            "oduflow.git_ops.checkout_branch", return_value=("a", "b", [])
        ),
        "rev_parse": patch("oduflow.git_ops.rev_parse", return_value="cafebabe" * 5),
        # The empty directory _seed_prod_record creates stands in for a
        # healthy checkout.
        "is_git_repository": patch(
            "oduflow.git_ops.is_git_repository", return_value=True
        ),
        # "" = unknown (what a real empty test checkout reports): never drift.
        "current_branch": patch("oduflow.git_ops.current_branch", return_value=""),
        "_clone_repo": patch(
            "oduflow.docker_ops.env_ops._clone_repo", side_effect=fake_clone
        ),
    }
    return patches


def _conf_archive(text):
    data = text.encode()
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as archive:
        member = tarfile.TarInfo("odoo.conf")
        member.size = len(data)
        archive.addfile(member, io.BytesIO(data))
    return [buf.getvalue()], {}


def _production_container(settings, team):
    container = MagicMock()
    container.labels = {
        settings.managed_label: "true",
        settings.team_label: team.team_id,
        "oduflow.prod": "true",
        "oduflow.prod_name": "erp",
    }
    db = production_ops.prod_db_name(team, "erp")
    workspace = production_ops._workspace(team, "erp")
    container.attrs = {
        "Config": {
            "Env": ["ODOO_RC=/etc/odoo/odoo.conf", "HOME=/var/lib/odoo"],
            "Cmd": ["odoo", "-d", db],
        },
        "Mounts": [
            {"Type": "volume", "Name": "anonymous", "Destination": "/var/lib/odoo"},
            *[
                {
                    "Type": "bind",
                    "RW": True,
                    "Destination": f"/var/lib/odoo/.local/share/Odoo/{dest}",
                    "Source": os.path.join(workspace, source),
                }
                for source, dest in (
                    ("filestore", f"filestore/{db}"),
                    ("sessions", "sessions"),
                )
            ],
        ],
    }
    container.attrs["Image"] = "sha256:123"
    container.diff.return_value = []
    container.client.containers.create.return_value.wait.return_value = {
        "StatusCode": 0
    }
    container.client.containers.create.return_value.logs.return_value = b"empty"
    container.get_archive.return_value = _conf_archive("[options]\n")
    return container


class TestReconfigureProduction:
    def _client_with_container(self, settings, team):
        # A present, team-owned container routed as the record dictates: no
        # drift to repair. Call after _seed_prod_record.
        record = production_registry.get_production(team, "erp")
        container = _production_container(settings, team)
        container.labels.update(
            {
                "oduflow.server_mode": production_ops.server_mode_of(record),
                **production_ops.prod_routing_labels(settings, team, "erp", record),
            }
        )
        client = MagicMock()
        client.containers.get.return_value = container
        return client

    @pytest.mark.parametrize(
        "labels",
        [
            {},
            {"oduflow.managed": "false"},
            {"oduflow.team": "other"},
            {"oduflow.prod": "false"},
            {"oduflow.prod_name": "other"},
        ],
    )
    def test_foreign_container_is_untouched(self, settings, team, labels):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        old = client.containers.get.return_value
        old.labels = {**old.labels, **labels} if labels else {}
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            pytest.raises(ConflictError, match="ownership"),
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", force_recreate=True
            )
        old.get_archive.assert_not_called()
        old.stop.assert_not_called()
        old.remove.assert_not_called()
        client.containers.run.assert_not_called()

    @pytest.mark.parametrize(
        "problem",
        [
            "data_dir",
            "HOME",
            "unknown home",
            "missing config",
            "invalid config",
            "other config",
            "command",
            "missing bind",
            "anonymous",
            "wrong source",
            "nested mount",
            "sessions",
        ],
    )
    def test_unverified_storage_blocks_before_stop(self, settings, team, problem):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        old = client.containers.get.return_value
        config = old.attrs["Config"]
        mounts = old.attrs["Mounts"]
        if problem == "data_dir":
            old.get_archive.return_value = _conf_archive(
                "[options]\ndata_dir = /var/lib/odoo"
            )
        elif problem == "HOME":
            config["Env"][1] = "HOME=/srv/odoo"
        elif problem == "unknown home":
            config["Env"].pop()
            old.exec_run.return_value = (1, b"")
        elif problem == "missing config":
            old.get_archive.side_effect = docker.errors.NotFound("missing")
        elif problem == "invalid config":
            old.get_archive.return_value = _conf_archive("admin_passwd = private-value")
        elif problem == "other config":
            config["Env"][0] = "ODOO_RC=/other"
        elif problem == "command":
            config["Cmd"].append("--data-dir=/tmp")
        elif problem == "missing bind":
            mounts.pop(1)
        elif problem == "anonymous":
            mounts[1]["Type"] = "volume"
        elif problem == "wrong source":
            mounts[1]["Source"] = "/another/production"
        elif problem == "nested mount":
            mounts.append(
                {"Type": "volume", "Destination": mounts[1]["Destination"] + "/ab"}
            )
        elif problem == "sessions":
            mounts.pop()
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            pytest.raises(PrerequisiteNotMetError, match="persistent storage") as exc,
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", domain="new.example.com"
            )
        assert "private-value" not in str(exc.value)
        assert (
            production_registry.get_production(team, "erp")["domain"]
            == "erp.example.com"
        )
        old.stop.assert_not_called()
        old.rename.assert_not_called()
        old.remove.assert_not_called()
        client.containers.run.assert_not_called()

    def test_reapply_cannot_hide_legacy_data_root(self, settings, team):
        old = _production_container(settings, team)
        old.get_archive.return_value = _conf_archive(
            "[options]\ndata_dir = /var/lib/odoo"
        )
        with pytest.raises(PrerequisiteNotMetError, match="data_dir"):
            production_ops.reapply_prod_odoo_conf(settings, team, "erp", old)
        old.put_archive.assert_not_called()

    def test_pinned_data_dir_takes_precedence_over_legacy_home(self, settings, team):
        old = _production_container(settings, team)
        old.attrs["Config"]["Env"][1] = "HOME=/other"
        old.get_archive.return_value = _conf_archive(
            "[options]\ndata_dir = /var/lib/odoo/.local/share/Odoo\n"
        )
        production_ops._check_production_storage(old, team, "erp")
        old.exec_run.assert_not_called()

    @pytest.mark.parametrize("user", ["odoo", "101:102"])
    def test_stopped_container_home_and_normalized_binds(self, settings, team, user):
        old = _production_container(settings, team)
        old.status = "exited"
        old.attrs["Config"]["Env"].pop()
        old.attrs["Config"]["User"] = user
        old.attrs["Mounts"][1]["Source"] += "//."
        files = {
            "/etc/odoo/odoo.conf": "[options]\n",
            "/etc/passwd": "odoo:x:101:102::/var/lib//odoo:/bin/sh\n",
        }
        old.get_archive.side_effect = lambda path: _conf_archive(files[path])
        production_ops._check_production_storage(old, team, "erp")
        old.exec_run.assert_not_called()

    @pytest.mark.parametrize(
        "problem", ["volume", "inspection failed", "missing output", "layer"]
    )
    def test_staged_config_cannot_hide_previous_filestore(
        self, settings, team, problem
    ):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        old = client.containers.get.return_value
        helper = old.client.containers.create.return_value
        if problem == "layer":
            old.diff.return_value = [{"Path": "/srv/filestore/db/aa/file", "Kind": 1}]
        elif problem == "volume":
            helper.logs.return_value = b"data"
        elif problem == "missing output":
            helper.logs.return_value = b""
        else:
            helper.wait.return_value = {"StatusCode": 1}
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            pytest.raises(PrerequisiteNotMetError, match="filestore"),
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", force_recreate=True
            )
        old.stop.assert_not_called()
        old.remove.assert_not_called()
        if problem != "layer":
            mount = old.client.containers.create.call_args.kwargs["mounts"][0]
            assert mount["ReadOnly"] and mount["Source"] == "anonymous"

    def test_late_write_restores_old_container(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        old = client.containers.get.return_value
        old.status = "running"
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            patch.object(
                production_ops, "_has_unbound_data", side_effect=[False, True]
            ),
            pytest.raises(PrerequisiteNotMetError, match="filestore"),
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", force_recreate=True
            )
        old.start.assert_called_once()
        old.remove.assert_not_called()
        client.containers.run.assert_not_called()

    def test_unsafe_conf_keeps_registry_retryable(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        old = client.containers.get.return_value
        old.get_archive.return_value = _conf_archive(
            "[options]\ndata_dir = /var/lib/odoo"
        )
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            with pytest.raises(PrerequisiteNotMetError, match="data_dir"):
                production_ops.set_production_odoo_conf(
                    settings, team, "erp", set_options={"workers": "2"}
                )
            assert not production_registry.get_production(team, "erp").get("odoo_conf")
            old.get_archive.return_value = _conf_archive("[options]\n")
            assert production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options={"workers": "2"}
            )["applied"]
            mocks["_copy_file_to_container"].assert_called_once()

    def test_image_error_keeps_record_and_running_container(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        client.images.pull.side_effect = docker.errors.ImageNotFound("missing")
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            patch.object(production_ops, "require_postgres_for_odoo"),
            pytest.raises(NotFoundError),
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", odoo_image="odoo:18.0-test"
            )
        client.containers.get.return_value.stop.assert_not_called()
        assert (
            production_registry.get_production(team, "erp")["odoo_image"] == "odoo:18.0"
        )

    def test_clone_failure_does_not_commit_new_repository(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with (
            _PatchAll(_patch_reconfigure_stack(client)) as mocks,
            patch("oduflow.url_safety.assert_allowed_host"),
            pytest.raises(RuntimeError, match="clone failed"),
        ):
            mocks["_clone_repo"].side_effect = RuntimeError("clone failed")
            production_ops.reconfigure_production(
                settings, team, "erp", repo_url="https://example.test/erp.git"
            )
        client.containers.get.return_value.stop.assert_not_called()
        assert (
            production_registry.get_production(team, "erp")["repo_url"]
            == "https://github.com/o/r.git"
        )

    @pytest.mark.parametrize("fail_during_start", [True, False])
    def test_failed_candidate_restores_previous_container(
        self, settings, team, fail_during_start
    ):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        previous = client.containers.get.return_value
        previous.status = "running"
        conf = Path(production_ops._workspace(team, "erp"), "odoo.conf")
        conf.write_text("original")
        if fail_during_start:
            client.containers.run.side_effect = RuntimeError("run failed")
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            mocks["wait_production_healthy"].return_value = False
            with pytest.raises(
                (RuntimeError, PrerequisiteNotMetError),
                match="run failed|did not become healthy",
            ):
                production_ops.reconfigure_production(
                    settings, team, "erp", force_recreate=True
                )
        previous.stop.assert_called_once()
        previous.start.assert_called_once()
        previous.remove.assert_not_called()
        assert conf.read_text() == "original"

    def test_noop_leaves_container_alone(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        client.containers.run.assert_not_called()

    def test_same_values_are_a_noop(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", domain="erp.example.com", branch="production"
            )
        assert result["changed"] == []
        client.containers.run.assert_not_called()

    def test_missing_container_is_repaired_not_reported_as_noop(self, settings, team):
        # A previous convergence failed after the registry update: the same
        # call must recreate the container from the record, not early-return.
        _seed_prod_record(team)
        client = _mock_client()  # containers.get raises NotFound
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        assert any("drifted" in note for note in result["notes"])
        client.containers.run.assert_called_once()

    def test_stack_can_repair_runtime_when_registry_already_matches(
        self, settings, team
    ):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(
                settings, team, "erp", force_recreate=True
            )
        assert result["healthy"] is True
        client.containers.run.assert_called_once()
        mocks["fetch_branch"].assert_not_called()
        client.images.pull.assert_not_called()

    def _client_running_env(self, settings, team, env):
        # A container created from the current record: its oduflow.env_vars
        # label holds the record's reference-form variables, Env the values.
        client = self._client_with_container(settings, team)
        container = client.containers.get.return_value
        record_env = production_registry.get_production(team, "erp").get("env_vars")
        if record_env:
            container.labels["oduflow.env_vars"] = json.dumps(
                record_env, sort_keys=True
            )
        container.attrs["Config"]["Env"].extend(
            f"{key}={value}" for key, value in env.items()
        )
        return client

    def test_new_or_repointed_secret_reference_is_not_a_rotation(self, settings, team):
        from oduflow import secret_store

        secret_store.set_secret(team, "api-key", "current-value")
        secret_store.set_secret(team, "other", "other-value")
        secret_store.set_secret(team, "added", "added-value")
        _seed_prod_record(team, env_vars={"API_KEY": "secret:api-key"})
        client = self._client_running_env(settings, team, {"API_KEY": "current-value"})
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings,
                team,
                "erp",
                env_vars={"API_KEY": "secret:other", "NEW": "secret:added"},
            )
        client.containers.run.assert_called_once()
        assert result["changed"] == ["env_vars"]
        assert result["rotated_secrets"] == []
        assert not any("rotated" in note for note in result["notes"])

    def test_reference_missing_from_container_is_repaired_not_rotated(
        self, settings, team
    ):
        # Registry intent ahead of the container (an interrupted apply): the
        # container lacks the variable, so it is recreated as drift.
        from oduflow import secret_store

        secret_store.set_secret(team, "api-key", "current-value")
        _seed_prod_record(team, env_vars={"API_KEY": "secret:api-key"})
        client = self._client_running_env(settings, team, {"MODE": "live"})
        client.containers.get.return_value.labels.pop("oduflow.env_vars")
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        client.containers.run.assert_called_once()
        assert result["rotated_secrets"] == []
        assert any("drifted state was repaired" in note for note in result["notes"])

    def test_rotated_secret_recreates_with_the_new_value(self, settings, team):
        from oduflow import secret_store

        user_env = {"API_KEY": "secret:api-key", "MODE": "live"}
        secret_store.set_secret(team, "api-key", "rotated-sensitive-value")
        _seed_prod_record(team, env_vars=user_env)
        client = self._client_running_env(
            settings, team, {"API_KEY": "old-sensitive-value", "MODE": "live"}
        )
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        client.containers.run.assert_called_once()
        spec = client.containers.run.call_args.kwargs
        assert spec["environment"]["API_KEY"] == "rotated-sensitive-value"
        assert result["changed"] == []
        assert result["rotated_secrets"] == ["API_KEY"]
        assert any("API_KEY" in note for note in result["notes"])
        assert not any("drifted" in note for note in result["notes"])
        # Key names only: neither value reaches the result or the registry.
        dumped = json.dumps(result) + json.dumps(
            production_registry.get_production(team, "erp")
        )
        assert "sensitive-value" not in dumped

    def test_unrotated_secret_stays_a_noop(self, settings, team):
        from oduflow import secret_store

        secret_store.set_secret(team, "api-key", "current-sensitive-value")
        _seed_prod_record(team, env_vars={"API_KEY": "secret:api-key"})
        client = self._client_running_env(
            settings, team, {"API_KEY": "current-sensitive-value"}
        )
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        assert "No settings changed" in result["message"]
        client.containers.run.assert_not_called()

    def test_dangling_secret_on_a_running_container_is_not_drift(self, settings, team):
        # Deleting a secret must not make a no-op call stop the running
        # container; a real recreate still reports the missing secret.
        _seed_prod_record(team, env_vars={"TOKEN": "secret:missing"})
        client = self._client_running_env(settings, team, {"TOKEN": "running"})
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert "No settings changed" in result["message"]
        client.containers.run.assert_not_called()

    def test_stale_branch_label_is_drift_and_repaired(self, settings, team):
        # An earlier reconfigure(branch=...) updated the registry, then died
        # before converging: the container still runs (and deploys would still
        # pull) the old branch. A retry that changes nothing must re-checkout
        # the record's branch and recreate the container, not early-return.
        _seed_prod_record(team, branch="hotfix")
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        assert any("drifted" in note for note in result["notes"])
        client.containers.run.assert_called_once()
        assert (
            client.containers.run.call_args.kwargs["labels"]["oduflow.git_branch"]
            == "hotfix"
        )
        mocks["fetch_branch"].assert_called_once()
        assert mocks["fetch_branch"].call_args.args[1] == "hotfix"
        mocks["checkout_branch"].assert_called_once()
        assert mocks["checkout_branch"].call_args.args[1] == "hotfix"

    def test_matching_branch_label_stays_a_noop(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert "No settings changed" in result["message"]
        client.containers.run.assert_not_called()
        mocks["fetch_branch"].assert_not_called()

    def test_checkout_on_wrong_branch_is_drift_and_repaired(self, settings, team):
        # The label can be right while the checkout is not (the container was
        # already recreated, the checkout switch was not reached): the checkout
        # itself is the second drift signal.
        _seed_prod_record(team, branch="hotfix")
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "hotfix"
        patches = _patch_reconfigure_stack(client)
        patches["current_branch"] = patch(
            "oduflow.git_ops.current_branch", return_value="production"
        )
        with _PatchAll(patches) as mocks:
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert any("drifted" in note for note in result["notes"])
        client.containers.run.assert_called_once()
        mocks["checkout_branch"].assert_called_once()
        assert mocks["checkout_branch"].call_args.args[1] == "hotfix"

    def test_branch_drift_repair_lands_in_the_deploy_ledger(self, settings, team):
        # The repair moves the checkout (and thus the running code) exactly
        # like an explicit branch change: without a ledger entry there is no
        # rollback target and no module-upgrade warning.
        _seed_prod_record(team, branch="hotfix")
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        patches = _patch_reconfigure_stack(client)
        heads = iter(["a1" * 20, "b2" * 20])
        patches["rev_parse"] = patch(
            "oduflow.git_ops.rev_parse", side_effect=lambda *a, **kw: next(heads)
        )
        with _PatchAll(patches):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        deploys = production_ops.read_deploys(team, "erp")
        assert len(deploys) == 1
        assert deploys[0]["trigger"] == "reconfigure"
        assert deploys[0]["from_commit"] == "a1" * 20
        assert deploys[0]["to_commit"] == "b2" * 20
        assert any("update_production" in note for note in result["notes"])

    def test_label_only_drift_does_not_move_the_checkout(self, settings, team):
        # The checkout already sits on the record's branch; only the container
        # label is stale. The repair must recreate the container without
        # fetching — a fetch+checkout would silently deploy the origin tip.
        _seed_prod_record(team, branch="hotfix")
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        patches = _patch_reconfigure_stack(client)
        patches["current_branch"] = patch(
            "oduflow.git_ops.current_branch", return_value="hotfix"
        )
        with _PatchAll(patches) as mocks:
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert any("drifted" in note for note in result["notes"])
        client.containers.run.assert_called_once()
        mocks["fetch_branch"].assert_not_called()
        mocks["checkout_branch"].assert_not_called()
        assert production_ops.read_deploys(team, "erp") == []

    def test_corrupt_checkout_is_drift_and_recloned(self, settings, team):
        # The directory exists but is not a Git working tree (a lost .git):
        # fetching into it would crash with a raw git error, so the repair
        # must take the staged re-clone path instead.
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        patches = _patch_reconfigure_stack(client)
        patches["is_git_repository"] = patch(
            "oduflow.git_ops.is_git_repository", return_value=False
        )
        with _PatchAll(patches) as mocks:
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert any("drifted" in note for note in result["notes"])
        client.containers.run.assert_called_once()
        mocks["_clone_repo"].assert_called_once()
        assert mocks["_clone_repo"].call_args[0][2].endswith("repo.new")
        mocks["fetch_branch"].assert_not_called()

    def test_explicit_branch_change_needs_no_drift_signal(self, settings, team):
        # The explicit path must not double-trigger via branch_drift (the
        # label still shows the old branch): "branch" in updates wins.
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        client.containers.get.return_value.labels["oduflow.git_branch"] = "production"
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(
                settings, team, "erp", branch="hotfix"
            )
        assert result["changed"] == ["branch"]
        mocks["checkout_branch"].assert_called_once()
        assert mocks["checkout_branch"].call_args.args[1] == "hotfix"
        assert not any("drifted" in note for note in result["notes"])

    def test_requested_recreate_is_reported(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", force_recreate=True
            )
        client.containers.run.assert_called_once()
        client.containers.get.return_value.remove.assert_called_once_with(
            force=True, v=True
        )
        assert client.containers.run.call_args.kwargs["log_config"] == {
            "type": "json-file",
            "config": {"max-size": "100m", "max-file": "5"},
        }
        assert result["rotated_secrets"] == []
        assert any("recreated on request" in note for note in result["notes"])

    def test_domain_conflict_rejected(self, settings, team):
        _seed_prod_record(team)
        production_registry.create_production(
            team, "other", {"domain": "new.example.com"}
        )
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ConflictError, match="already used"):
                production_ops.reconfigure_production(
                    settings, team, "erp", domain="new.example.com"
                )
        # Intent unchanged on rejection.
        record = production_registry.get_production(team, "erp")
        assert record["domain"] == "erp.example.com"

    def test_domain_change_recreates_container_with_new_host_rule(self, settings, team):
        _seed_prod_record(team)
        old_container = _production_container(settings, team)
        client = MagicMock()
        client.containers.get.return_value = old_container
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", domain="new.example.com"
            )
        assert result["changed"] == ["domain"]
        old_container.stop.assert_called_once()
        old_container.remove.assert_called_once()
        labels = client.containers.run.call_args[1]["labels"]
        assert (
            labels["traefik.http.routers.oduflow-1-prod-erp.rule"]
            == "Host(`new.example.com`)"
        )
        assert production_registry.get_production(team, "erp")["domain"] == (
            "new.example.com"
        )
        # Pure infra change: no deploy history entry.
        assert production_ops.read_deploys(team, "erp") == []

    def test_promoting_an_extra_domain_drops_it_from_extras(self, settings, team):
        """The record's own extras are excluded from the free-name check, so
        without this the FQDN stays in both fields and prod_host_rule emits
        Host(`x`) || Host(`x`)."""
        _seed_prod_record(team, extra_domains=["myodoo.pl"])
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", domain="myodoo.pl"
            )

        assert set(result["changed"]) == {"domain", "extra_domains"}
        record = production_registry.get_production(team, "erp")
        assert record["domain"] == "myodoo.pl"
        assert record["extra_domains"] == []
        labels = client.containers.run.call_args[1]["labels"]
        assert (
            labels["traefik.http.routers.oduflow-1-prod-erp.rule"]
            == "Host(`myodoo.pl`)"
        )

    def test_unrelated_domain_change_keeps_extras(self, settings, team):
        _seed_prod_record(team, extra_domains=["myodoo.pl"])
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            production_ops.reconfigure_production(
                settings, team, "erp", domain="new.example.com"
            )

        assert production_registry.get_production(team, "erp")["extra_domains"] == [
            "myodoo.pl"
        ]

    def test_branch_change_switches_checkout_and_records_deploy(self, settings, team):
        _seed_prod_record(team)
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(
                settings, team, "erp", branch="hotfix"
            )
        mocks["fetch_branch"].assert_called_once()
        mocks["checkout_branch"].assert_called_once()
        assert result["changed"] == ["branch"]
        assert any("update_production" in note for note in result["notes"])
        deploys = production_ops.read_deploys(team, "erp")
        assert deploys[-1]["action"] == "reconfigure"
        assert deploys[-1]["trigger"] == "reconfigure"
        assert production_registry.get_production(team, "erp")["branch"] == "hotfix"

    def test_image_change_warns_about_migration(self, settings, team):
        _seed_prod_record(team)
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", odoo_image="odoo:19.0"
            )
        assert result["changed"] == ["odoo_image"]
        assert any("migrated" in note for note in result["notes"])
        assert client.containers.run.call_args[1]["image"] == str(
            client.images.pull.return_value.id
        )

    def test_repo_url_change_reclones(self, settings, team):
        _seed_prod_record(team)
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)) as mocks:
            result = production_ops.reconfigure_production(
                settings, team, "erp", repo_url="https://github.com/o/r2.git"
            )
        mocks["_clone_repo"].assert_called_once()
        # The clone is staged beside the live checkout and swapped in during
        # the container-stop window, never leaving the bind-mounted path empty.
        assert mocks["_clone_repo"].call_args[0][2].endswith("repo.new")
        assert result["changed"] == ["repo_url"]

    def test_traversal_extra_addons_key_rejected(self, settings, team):
        # Keys become path components; ".." must never reach the rmtree.
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ValueError, match="Invalid repo name"):
                production_ops.reconfigure_production(
                    settings, team, "erp", extra_addons={"..": "main"}
                )
        # Rejected before the registry intent changed.
        assert production_registry.get_production(team, "erp")["extra_addons"] == {}

    def test_traversal_extra_addons_key_rejected_on_create(self, settings, team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            with pytest.raises(ValueError, match="Invalid repo name"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "main",
                    "erp.example.com",
                    "odoo:18.0",
                    extra_addons={"../../etc": "main"},
                )

    def test_unchanged_worktrees_survive_extra_addons_update(self, settings, team):
        _seed_prod_record(team, extra_addons={"acme": "main"})
        workspace = production_ops._workspace(team, "erp")
        os.makedirs(os.path.join(workspace, "extra", "acme"), exist_ok=True)
        client = self._client_with_container(settings, team)
        patches = _patch_reconfigure_stack(client)
        patches["create_worktree"] = patch(
            "oduflow.extra_addons.create_worktree",
            side_effect=lambda team, repo, branch, path: os.makedirs(
                path, exist_ok=True
            ),
        )
        patches["remove_worktree"] = patch("oduflow.extra_addons.remove_worktree")
        with _PatchAll(patches) as mocks:
            result = production_ops.reconfigure_production(
                settings,
                team,
                "erp",
                extra_addons={"acme": "main", "billing": "dev"},
            )
        assert result["changed"] == ["extra_addons"]
        # acme's branch did not change: its worktree is left alone.
        mocks["remove_worktree"].assert_not_called()
        created = [c.args[1] for c in mocks["create_worktree"].call_args_list]
        assert created == ["billing"]

    def test_domain_only_change_does_not_pull_image(self, settings, team):
        _seed_prod_record(team)
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            production_ops.reconfigure_production(
                settings, team, "erp", domain="new.example.com"
            )
        client.images.pull.assert_not_called()

    def test_image_change_rechowns_data_dirs(self, settings, team):
        _seed_prod_record(team)
        workspace = production_ops._workspace(team, "erp")
        os.makedirs(os.path.join(workspace, "filestore"), exist_ok=True)
        os.makedirs(os.path.join(workspace, "sessions"), exist_ok=True)
        client = self._client_with_container(settings, team)
        patches = _patch_reconfigure_stack(client)
        patches["get_odoo_uid_gid"] = patch.object(
            production_ops, "get_odoo_uid_gid", return_value="1000:1000"
        )
        patches["chown_recursive"] = patch.object(production_ops, "chown_recursive")
        with _PatchAll(patches) as mocks:
            production_ops.reconfigure_production(
                settings, team, "erp", odoo_image="custom/odoo:18"
            )
        chowned = [c.args[0] for c in mocks["chown_recursive"].call_args_list]
        assert os.path.join(workspace, "filestore") in chowned
        assert os.path.join(workspace, "sessions") in chowned

    def test_git_user_empty_string_clears(self, settings, team):
        _seed_prod_record(team, git_user="bob")
        client = self._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", git_user=""
            )
        assert result["changed"] == ["git_user"]
        assert production_registry.get_production(team, "erp")["git_user"] == ""


class TestReconfigureGivesAProductionItsRole:
    """A production's container never gets the cluster superuser's login.

    Without a role on record (its credentials file is gone) the container
    used to be recreated as the superuser. Recreating it now provisions the
    role instead, in the production cluster and with Odoo stopped; where
    that fails, the old container stays.
    """

    SECRET = "cluster-superuser-secret"
    ROLE = "u_1_prod-erp"
    DB = "oduflow_1_prod-erp"

    def _stack(self, settings, team, env, *, failures=None, running=True):
        from pg_helpers import PgContainer

        settings = replace(settings, db_password=self.SECRET)
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")
        events: list[str] = []
        pg = PgContainer(
            settings.db_user,
            name="prod",
            events=events,
            answers={"FROM pg_database": "1"},
            failures=failures,
        )
        container = _production_container(settings, team)
        container.status = "running" if running else "exited"
        container.labels = {
            **container.labels,
            "oduflow.server_mode": production_ops.server_mode_of(record),
            **production_ops.prod_routing_labels(settings, team, "erp", record),
        }
        container.attrs["Config"]["Env"].extend(f"{k}={v}" for k, v in env.items())
        for step in ("stop", "start", "remove"):
            getattr(container, step).side_effect = lambda *a, _step=step, **kw: (
                events.append(_step)
            )
        known = {
            settings.prod_db_container: pg.container,
            production_ops._odoo_container_name(settings, team, "erp"): container,
        }

        def get(name):
            if name in known:
                return known[name]
            raise docker.errors.NotFound(name)

        client = MagicMock(name="docker")
        client.containers.get.side_effect = get
        client.containers.run.side_effect = lambda **kw: (
            events.append("run") or MagicMock(name="new-container")
        )
        patches = _patch_reconfigure_stack(client)
        del patches["load_credentials"]  # the real one: no file, no role
        return settings, client, pg, events, patches

    def _on_record(self, team):
        path = os.path.join(team.workspaces_dir, "prod-erp", "env_credentials.json")
        if not os.path.exists(path):
            return None
        with open(path) as fh:
            return json.load(fh)

    def test_a_lost_credentials_file_is_restored_from_the_running_role(
        self, settings, team
    ):
        # The container still connects as the production's role. Its password
        # is kept, so a failure halfway cannot lock that container out.
        in_use = {"HOST": "db", "USER": self.ROLE, "PASSWORD": "in-use-pw"}
        settings, client, pg, events, patches = self._stack(settings, team, in_use)

        with _PatchAll(patches):
            result = production_ops.reconfigure_production(settings, team, "erp")

        assert self._on_record(team) == {
            "pg_user": self.ROLE,
            "pg_password": "in-use-pw",
        }
        environment = client.containers.run.call_args.kwargs["environment"]
        assert (environment["USER"], environment["PASSWORD"]) == (
            self.ROLE,
            "in-use-pw",
        )
        # In the production cluster: closed to PUBLIC, owned by the role,
        # objects handed over by the pinned block.
        maintenance, tenant = pg.sql("postgres"), pg.sql(self.DB)
        assert f'REVOKE ALL ON DATABASE "{self.DB}" FROM PUBLIC;' in maintenance
        assert f'ALTER DATABASE "{self.DB}" OWNER TO "{self.ROLE}";' in maintenance
        assert any("PASSWORD 'in-use-pw'" in sql for sql in maintenance)
        assert tenant[0] == f'ALTER SCHEMA public OWNER TO "{self.ROLE}";'
        assert "SET LOCAL search_path = pg_catalog;" in tenant[1]
        # With Odoo stopped and the old container still there to fall back to.
        statements = [i for i, event in enumerate(events) if event == "sql:prod"]
        assert events.index("stop") < statements[0]
        assert statements[-1] < events.index("run") < events.index("remove")
        assert "start" not in events
        assert result["db_role_provisioned"] is True
        assert any(self.ROLE in note for note in result["notes"])
        assert not any("drifted" in note for note in result["notes"])

    def test_a_container_recreated_as_the_superuser_gets_a_role(self, settings, team):
        # What an older version did to a production without its file.
        held = {"HOST": "db", "USER": "odoo", "PASSWORD": self.SECRET}
        settings, client, pg, events, patches = self._stack(settings, team, held)

        with _PatchAll(patches):
            result = production_ops.reconfigure_production(settings, team, "erp")

        on_record = self._on_record(team)
        assert on_record["pg_user"] == self.ROLE
        assert on_record["pg_password"] not in ("", self.SECRET)
        environment = client.containers.run.call_args.kwargs["environment"]
        assert (environment["USER"], environment["PASSWORD"]) == (
            self.ROLE,
            on_record["pg_password"],
        )
        assert self.SECRET not in repr(client.containers.run.call_args)
        assert any(
            f"PASSWORD '{on_record['pg_password']}'" in sql
            for sql in pg.sql("postgres")
        )
        assert result["changed"] == []
        assert result["db_role_provisioned"] is True

    def test_a_recorded_role_is_reused_when_the_container_ran_as_the_superuser(
        self, settings, team
    ):
        # The file came back after an older version had recreated the
        # container: what Odoo created meanwhile belongs to the superuser.
        held = {"HOST": "db", "USER": "odoo", "PASSWORD": self.SECRET}
        settings, client, pg, _events, patches = self._stack(settings, team, held)
        os.makedirs(os.path.join(team.workspaces_dir, "prod-erp"), exist_ok=True)
        recorded = {"pg_user": self.ROLE, "pg_password": "recorded-pw"}
        with open(
            os.path.join(team.workspaces_dir, "prod-erp", "env_credentials.json"), "w"
        ) as fh:
            json.dump(recorded, fh)

        with _PatchAll(patches):
            production_ops.reconfigure_production(settings, team, "erp")

        assert self._on_record(team) == recorded
        environment = client.containers.run.call_args.kwargs["environment"]
        assert environment["PASSWORD"] == "recorded-pw"
        assert len(pg.sql(self.DB)) == 2  # ownership is handed over again

    @pytest.mark.parametrize("running", [True, False])
    def test_a_failed_provisioning_puts_the_production_back(
        self, settings, team, running
    ):
        held = {"HOST": "db", "USER": "odoo", "PASSWORD": self.SECRET}
        settings, client, _pg, events, patches = self._stack(
            settings,
            team,
            held,
            failures={"DECLARE r RECORD": "ERROR: deadlock detected"},
            running=running,
        )

        with _PatchAll(patches), pytest.raises(PrerequisiteNotMetError) as excinfo:
            production_ops.reconfigure_production(settings, team, "erp")

        message = str(excinfo.value)
        assert "could not be provisioned" in message
        assert "deadlock detected" in message
        client.containers.run.assert_not_called()
        assert "remove" not in events
        # No record of a role that does not own everything in its database.
        assert self._on_record(team) is None
        assert ("start" in events) is running

    def test_the_wal_guard_is_checked_before_the_production_goes_down(
        self, settings, team
    ):
        held = {"HOST": "db", "USER": "odoo", "PASSWORD": self.SECRET}
        settings, client, pg, events, patches = self._stack(settings, team, held)
        latched = PrerequisiteNotMetError("Production disk protection is active.")

        with (
            _PatchAll(patches),
            # Free when the call starts, held by the time the swap is due.
            patch("oduflow.wal_monitor.assert_writable", side_effect=[None, latched]),
            pytest.raises(PrerequisiteNotMetError, match="disk protection"),
        ):
            production_ops.reconfigure_production(settings, team, "erp")

        assert events == []
        assert not any("ALTER" in sql or "REVOKE" in sql for sql in pg.sql())
        client.containers.run.assert_not_called()

    def test_no_container_is_specified_with_the_superusers_login(self, settings, team):
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")

        with pytest.raises(PrerequisiteNotMetError, match="superuser"):
            production_ops._container_spec(
                settings,
                team,
                "erp",
                record,
                {"pg_user": settings.db_user, "pg_password": settings.db_password},
                [],
            )

    def test_restores_point_at_the_tool_that_brings_the_role_back(self, settings, team):
        with pytest.raises(PrerequisiteNotMetError, match="reconfigure_production"):
            production_ops.production_db_credentials(settings, team, "erp")


class TestHealthWaitCrashLoop:
    """A container whose main process keeps dying fails the health wait early
    instead of holding the production's lock for the whole timeout."""

    def _wait(self, settings, team, restart_counts, statuses=None, probes=None):
        container = MagicMock()
        counts = iter(restart_counts)
        status_iter = iter(statuses or ["restarting"] * len(restart_counts))

        def reload():
            container.attrs = {"RestartCount": next(counts)}
            container.status = next(status_iter)

        container.reload.side_effect = reload
        probe = MagicMock(side_effect=probes or [False] * len(restart_counts))
        with (
            patch.object(production_ops, "_get_container", return_value=container),
            patch.object(production_ops, "_probe_odoo_health", probe),
            patch.object(production_ops.time, "sleep"),
        ):
            healthy = production_ops.wait_production_healthy(
                MagicMock(), settings, team, "erp", timeout=3600
            )
        return healthy, container, probe

    def test_restarts_during_the_wait_give_up_early(self, settings, team):
        healthy, container, _ = self._wait(settings, team, [0, 1, 2, 3, 4])
        assert healthy is False
        assert container.reload.call_count == 3

    def test_restarts_before_the_wait_are_not_a_crash_loop(self, settings, team):
        # A long-lived container with restarts in its past, healthy now.
        healthy, _, probe = self._wait(
            settings,
            team,
            [7, 7, 7],
            statuses=["running"] * 3,
            probes=[False, False, True],
        )
        assert healthy is True
        assert probe.call_count == 3

    def test_a_recovered_container_beats_the_crash_loop_verdict(self, settings, team):
        # Two transient restarts during the wait, but the server answers the
        # probe on the same poll: healthy, not a crash loop.
        healthy, _, probe = self._wait(
            settings,
            team,
            [0, 2],
            statuses=["restarting", "running"],
            probes=[True],
        )
        assert healthy is True
        assert probe.call_count == 1

    def test_a_manual_restart_rebaselines(self, settings, team):
        # docker restart resets RestartCount to 0: that is not a crash.
        container = MagicMock()
        counts = iter([5, 0, 1, 1])

        def reload():
            container.attrs = {"RestartCount": next(counts)}
            container.status = "running"

        container.reload.side_effect = reload
        probe = MagicMock(side_effect=[False, False, False, True])
        with (
            patch.object(production_ops, "_get_container", return_value=container),
            patch.object(production_ops, "_probe_odoo_health", probe),
            patch.object(production_ops.time, "sleep"),
        ):
            assert production_ops.wait_production_healthy(
                MagicMock(), settings, team, "erp", timeout=3600
            )


class TestLayoutEnvVars:
    """Variables that hide the pip --user packages or move Odoo's data out of
    the mounts are refused when set, but never block a stored record."""

    @pytest.mark.parametrize(
        "env",
        [
            {"PYTHONUSERBASE": "/tmp/empty"},
            {"HOME": "/root"},
            {"ODOO_RC": "/other"},
            {"ODOO_DATA_DIR": "/other"},
            {"PYTHONNOUSERSITE": "1"},
            {"PYTHONHOME": "/opt/py"},
            {"PYTHONPATH": "/var/lib/odoo/.local/lib/python3.12/site-packages"},
            {"PYTHONPATH": "/opt/lib:/usr/lib/python3/dist-packages/"},
        ],
    )
    def test_refused(self, env):
        with pytest.raises(ValueError):
            production_ops._check_new_production_env_vars(env)

    def test_an_ordinary_python_path_is_allowed(self):
        production_ops._check_new_production_env_vars(
            {"PYTHONPATH": "/mnt/extra-addons/lib", "MODE": "live"}
        )

    def test_reconfigure_refuses_a_new_layout_variable(self, settings, team):
        _seed_prod_record(team)
        client = TestReconfigureProduction()._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ValueError, match="PYTHONUSERBASE"):
                production_ops.reconfigure_production(
                    settings, team, "erp", env_vars={"PYTHONUSERBASE": "/tmp/x"}
                )
        client.containers.run.assert_not_called()
        assert not production_registry.get_production(team, "erp").get("env_vars")

    @pytest.mark.parametrize("key", ["HOME", "ODOO_RC", "ODOO_DATA_DIR"])
    @pytest.mark.parametrize("missing", [True, False])
    def test_candidate_checks_stored_layout_before_repair(
        self, settings, team, key, missing
    ):
        _seed_prod_record(team, env_vars={key: "/var/lib/odoo"})
        client = TestReconfigureProduction()._client_with_container(settings, team)
        if missing:
            client.containers.get.side_effect = docker.errors.NotFound("missing")
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ValueError, match=key):
                production_ops.reconfigure_production(
                    settings, team, "erp", force_recreate=True
                )
            client.containers.run.assert_not_called()
            client.containers.get.return_value.stop.assert_not_called()
            production_ops.reconfigure_production(
                settings, team, "erp", env_vars={"MODE": "new"}
            )
        env = client.containers.run.call_args.kwargs["environment"]
        assert env["ODOO_RC"] == "/etc/odoo/odoo.conf"
        assert "HOME" not in env and "ODOO_DATA_DIR" not in env

    def test_restore_refuses_image_data_override(self, settings, team):
        _seed_prod_record(team)
        client = MagicMock()
        client.containers.get.side_effect = docker.errors.NotFound("missing")
        client.images.get.return_value.attrs = {
            "Config": {"Env": ["ODOO_DATA_DIR=/tmp"]}
        }
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            pytest.raises(PrerequisiteNotMetError, match="ODOO_DATA_DIR"),
        ):
            production_ops.reconfigure_production(settings, team, "erp")
        client.containers.run.assert_not_called()

    def test_resolved_pythonpath_checked_before_stop(self, settings, team):
        _seed_prod_record(team)
        client = TestReconfigureProduction()._client_with_container(settings, team)
        with (
            _PatchAll(_patch_reconfigure_stack(client)),
            patch.object(
                production_ops.secret_store,
                "resolve_env_secrets",
                return_value={"PYTHONPATH": "/private/site-packages"},
            ),
            pytest.raises(ValueError, match="PYTHONPATH") as exc,
        ):
            production_ops.reconfigure_production(
                settings, team, "erp", env_vars={"PYTHONPATH": "secret:path"}
            )
        assert "private" not in str(exc.value)
        client.containers.get.return_value.stop.assert_not_called()

    def test_changing_a_stored_layout_variable_is_refused(self, settings, team):
        _seed_prod_record(team, env_vars={"HOME": "/srv/odoo"})
        client = TestReconfigureProduction()._client_with_container(settings, team)
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ValueError, match="HOME"):
                production_ops.reconfigure_production(
                    settings, team, "erp", env_vars={"HOME": "/elsewhere"}
                )


class TestServerMode:
    ROUTER = "traefik.http.routers.oduflow-1-prod-erp"
    BUS = "traefik.http.routers.oduflow-1-prod-erp_bus"
    SERVICE = "traefik.http.services.oduflow-1-prod-erp"
    BUS_SERVICE = "traefik.http.services.oduflow-1-prod-erp_bus"

    def _labels(self, settings, team, **record):
        record = {"domain": "erp.example.com", **record}
        return production_ops.prod_routing_labels(settings, team, "erp", record)

    def test_workers_mode_routes_pages_to_8069_and_bus_to_8072(self, settings, team):
        labels = self._labels(settings, team, extra_domains=["myodoo.pl"])
        host = "Host(`erp.example.com`) || Host(`myodoo.pl`)"
        assert labels[f"{self.ROUTER}.rule"] == host
        assert labels[f"{self.ROUTER}.service"] == "oduflow-1-prod-erp"
        assert labels[f"{self.SERVICE}.loadbalancer.server.port"] == "8069"
        assert labels[f"{self.BUS}.rule"] == (
            f"({host}) && (PathPrefix(`/websocket`) || PathPrefix(`/longpolling`))"
        )
        assert labels[f"{self.BUS}.service"] == "oduflow-1-prod-erp_bus"
        assert labels[f"{self.BUS_SERVICE}.loadbalancer.server.port"] == "8072"
        # Both routers serve the same TLS-terminated hosts.
        for router in (self.ROUTER, self.BUS):
            assert labels[f"{router}.entrypoints"] == "websecure"
            assert labels[f"{router}.tls"] == "true"
            assert labels[f"{router}.tls.certresolver"] == "letsencrypt"

    def test_gevent_mode_routes_everything_to_8072(self, settings, team):
        labels = self._labels(settings, team, server_mode="gevent")
        assert labels[f"{self.ROUTER}.rule"] == "Host(`erp.example.com`)"
        assert labels[f"{self.SERVICE}.loadbalancer.server.port"] == "8072"
        assert not any("_bus" in key for key in labels)

    def test_plain_http_routes_use_web_entrypoint(self, settings, team):
        settings = replace(settings, routing_tls=False)
        labels = self._labels(settings, team)
        for router in (self.ROUTER, self.BUS):
            assert labels[f"{router}.entrypoints"] == "web"
            assert f"{router}.tls" not in labels

    def test_record_without_mode_reads_as_workers(self):
        assert production_ops.server_mode_of({}) == "workers"
        assert production_ops.server_mode_of({"server_mode": "gevent"}) == "gevent"

    def test_invalid_mode_rejected(self):
        with pytest.raises(ValueError, match="server_mode"):
            production_ops.validate_server_mode("threaded")
        assert production_ops.validate_server_mode(" Gevent ") == "gevent"

    def test_blank_mode_resolves_to_default(self):
        assert production_ops.resolve_server_mode("", "workers") == "workers"
        assert production_ops.resolve_server_mode(None, None) is None
        assert production_ops.resolve_server_mode(" Gevent ", None) == "gevent"
        with pytest.raises(ValueError, match="server_mode"):
            production_ops.resolve_server_mode("threaded", "workers")

    @pytest.mark.parametrize("mode", ["workers", "gevent", None])
    def test_health_probe_requires_both_odoo_ports(self, mode):
        # The gevent process carries the bus in workers mode and every page
        # in gevent mode: either port down means unhealthy.
        container = MagicMock()
        container.labels = {"oduflow.server_mode": mode} if mode else {}
        container.exec_run.return_value = (0, b"")
        assert production_ops._probe_odoo_health(container) is True
        script = container.exec_run.call_args[0][0][2]
        assert "ports=['8069', '8072']" in script
        assert "all(" in script
        container.exec_run.return_value = (1, b"")
        assert production_ops._probe_odoo_health(container) is False

    def test_create_stores_mode_and_labels_container(self, settings, team):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)):
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "production",
                "erp.example.com",
                "odoo:18.0",
                server_mode="gevent",
            )
        labels = client.containers.run.call_args.kwargs["labels"]
        assert labels["oduflow.server_mode"] == "gevent"
        assert labels[f"{self.SERVICE}.loadbalancer.server.port"] == "8072"
        assert result["server_mode"] == "gevent"
        record = production_registry.get_production(team, "erp")
        assert record["server_mode"] == "gevent"

    def test_create_rejects_unknown_mode_before_any_work(self, settings, team):
        with patch.object(production_ops, "get_client") as get_client:
            with pytest.raises(ValueError, match="server_mode"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "production",
                    "erp.example.com",
                    "odoo:18.0",
                    server_mode="threaded",
                )
        get_client.assert_not_called()
        assert "erp" not in production_registry.list_productions(team)

    def test_reconfigure_switches_mode_and_recreates(self, settings, team):
        _seed_prod_record(team)
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(
                settings, team, "erp", server_mode="gevent"
            )
        assert result["changed"] == ["server_mode"]
        assert result["server_mode"] == "gevent"
        assert any("8072" in note for note in result["notes"])
        labels = client.containers.run.call_args.kwargs["labels"]
        assert labels["oduflow.server_mode"] == "gevent"
        assert labels[f"{self.SERVICE}.loadbalancer.server.port"] == "8072"
        assert not any("_bus" in key for key in labels)
        record = production_registry.get_production(team, "erp")
        assert record["server_mode"] == "gevent"

    def test_reconfigure_rejects_unknown_mode_without_touching_intent(
        self, settings, team
    ):
        _seed_prod_record(team)
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(ValueError, match="server_mode"):
                production_ops.reconfigure_production(
                    settings, team, "erp", server_mode="threaded"
                )
        client.containers.run.assert_not_called()
        record = production_registry.get_production(team, "erp")
        assert production_ops.server_mode_of(record) == "workers"

    def test_legacy_container_without_bus_route_is_repaired(self, settings, team):
        # A container created before the bus route existed: same record, but
        # its traefik labels lack the _bus router. A plain reconfigure
        # recreates it instead of reporting a no-op.
        _seed_prod_record(team)
        old = _production_container(settings, team)
        old.labels = {
            **old.labels,
            f"{self.ROUTER}.rule": "Host(`erp.example.com`)",
            f"{self.SERVICE}.loadbalancer.server.port": "8069",
        }
        client = MagicMock()
        client.containers.get.return_value = old
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert result["changed"] == []
        assert any("drifted" in note for note in result["notes"])
        old.remove.assert_called_once()
        labels = client.containers.run.call_args.kwargs["labels"]
        assert labels[f"{self.BUS_SERVICE}.loadbalancer.server.port"] == "8072"

    def test_gevent_conf_keeps_one_worker_and_full_db_pool(
        self, settings, team, tmp_path
    ):
        production_registry.create_production(team, "erp", {"server_mode": "gevent"})
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "generated.conf"
        with patch(
            "oduflow.pg_tune.detect_resources",
            return_value={"total_ram_mb": 32768, "cpu_count": 4},
        ):
            production_ops._build_prod_odoo_conf(
                settings, team, "erp", str(repo), [], output_path=str(out)
            )
        import configparser

        cp = configparser.RawConfigParser()
        cp.read(out)
        assert cp.get("options", "workers") == "1"
        # Sized from the workers-mode budget (7 workers), not from 1.
        assert cp.get("options", "db_maxconn") == "17"

    def test_hand_edited_zero_workers_override_is_ignored(
        self, settings, team, tmp_path
    ):
        production_registry.create_production(
            team, "erp", {"odoo_conf": {"workers": "0", "gevent_port": "9000"}}
        )
        repo = tmp_path / "repo"
        repo.mkdir()
        out = tmp_path / "generated.conf"
        with patch(
            "oduflow.prod_tune.compute_odoo_worker_settings",
            return_value={"workers": "7"},
        ):
            production_ops._build_prod_odoo_conf(
                settings,
                team,
                "erp",
                str(repo),
                [],
                plan=MagicMock(),
                output_path=str(out),
            )
        import configparser

        cp = configparser.RawConfigParser()
        cp.read(out)
        assert cp.get("options", "workers") == "7"
        assert cp.get("options", "gevent_port") == "8072"

    def test_base_conf_cannot_move_the_listeners(self, settings, team, tmp_path):
        # The team odoo.prod.conf is merged into the managed conf; its listen
        # settings must not move Odoo off the ports Traefik targets.
        production_registry.create_production(team, "erp", {})
        repo = tmp_path / "repo"
        repo.mkdir()
        (tmp_path / "team_1" / "odoo.prod.conf").write_text(
            "[options]\n"
            "data_dir = /var/lib/odoo\n"
            "gevent_port = 8073\n"
            "Longpolling_Port = 8090\n"
            "http_port = 8069\n"
            "http_interface = 0.0.0.0\n"
            "xmlrpc_interface = 127.0.0.1\n"
            "xmlrpc_port = 9069\n"
            "xmlrpc = False\n"
            "http_enable = False\n"
            "limit_time_real = 300\n"
        )
        out = tmp_path / "generated.conf"
        with patch(
            "oduflow.prod_tune.compute_odoo_worker_settings",
            return_value={"workers": "7"},
        ):
            production_ops._build_prod_odoo_conf(
                settings,
                team,
                "erp",
                str(repo),
                [],
                plan=MagicMock(),
                output_path=str(out),
            )
        import configparser

        cp = configparser.RawConfigParser()
        cp.optionxform = str  # type: ignore[assignment,method-assign]
        cp.read(out)
        options = dict(cp.items("options"))
        assert options["data_dir"] == "/var/lib/odoo/.local/share/Odoo"
        assert options["gevent_port"] == "8072"
        assert options["longpolling_port"] == "8072"
        assert "Longpolling_Port" not in options
        assert options["http_port"] == "8069"
        assert options["http_enable"] == "True"
        assert options["http_interface"] == "0.0.0.0"
        assert "xmlrpc_interface" not in options
        assert "xmlrpc_port" not in options
        assert "xmlrpc" not in options
        assert options["limit_time_real"] == "300"

    def test_set_odoo_conf_purges_legacy_reserved_overrides(self, settings, team):
        # Stored before listen ports became reserved; the dashboard echoes
        # the full set back, which must not be refused for those keys.
        production_registry.create_production(
            team,
            "erp",
            {"odoo_conf": {"longpolling_port": "8090", "limit_time_real": "300"}},
        )
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_get_container", return_value=None),
        ):
            result = production_ops.set_production_odoo_conf(
                settings,
                team,
                "erp",
                set_options={"longpolling_port": "8090", "limit_time_real": "600"},
                replace=True,
            )
        assert result["odoo_conf"] == {"limit_time_real": "600"}
        assert any("longpolling_port" in note for note in result["notes"])
        record = production_registry.get_production(team, "erp")
        assert record["odoo_conf"] == {"limit_time_real": "600"}

    def test_reconfigure_purges_legacy_reserved_overrides(self, settings, team):
        _seed_prod_record(team)
        production_registry.update_production(
            team, "erp", {"odoo_conf": {"gevent_port": "9000", "workers": "3"}}
        )
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            result = production_ops.reconfigure_production(settings, team, "erp")
        assert "odoo_conf" in result["changed"]
        assert any("gevent_port" in note for note in result["notes"])
        record = production_registry.get_production(team, "erp")
        assert record["odoo_conf"] == {"workers": "3"}

    def test_restart_recreates_container_with_outdated_routing(self, settings, team):
        _seed_prod_record(team)
        old = _production_container(settings, team)
        old.labels[f"{self.ROUTER}.rule"] = "Host(`erp.example.com`)"
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=old),
            patch.object(
                production_ops, "reconfigure_production", return_value={"healthy": True}
            ) as reconfigure,
        ):
            result = production_ops.restart_production(settings, team, "erp")
        reconfigure.assert_called_once_with(settings, team, "erp")
        old.restart.assert_not_called()
        assert result["recreated"] is True

    def test_legacy_restart_keeps_config_and_warns_about_drift(self, settings, team):
        _seed_prod_record(team)
        old = _production_container(settings, team)
        old.get_archive.return_value = _conf_archive(
            "[options]\ndata_dir = /var/lib/odoo"
        )
        with (
            patch.object(production_ops, "get_client") as client,
            patch.object(production_ops, "reconfigure_production") as recreate,
        ):
            client.return_value.containers.get.return_value = old
            result = production_ops.restart_production(settings, team, "erp")
            assert "Routing remains outdated" in result["warning"]
            old.labels.pop(settings.managed_label)
            with pytest.raises(production_ops.ConflictError):
                production_ops.restart_production(settings, team, "erp")
        recreate.assert_not_called()
        old.restart.assert_called_once()
        old.put_archive.assert_not_called()

    def test_restart_keeps_restarting_current_container(self, settings, team):
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")
        current = _production_container(settings, team)
        current.labels = {
            **current.labels,
            "oduflow.server_mode": "workers",
            **production_ops.prod_routing_labels(settings, team, "erp", record),
        }
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=current),
            patch.object(production_ops, "reconfigure_production") as reconfigure,
            patch.object(production_ops, "wait_production_healthy") as health,
        ):
            result = production_ops.restart_production(settings, team, "erp")
        reconfigure.assert_not_called()
        current.restart.assert_called_once()
        assert "recreated" not in result
        # A healthy production restarts instantly: no health wait, no flag.
        health.assert_not_called()

    def test_restart_clears_stale_unhealthy_flag(self, settings, team):
        # A rollback whose restart outlived the health wait leaves
        # unhealthy=True; a plain restart that comes up healthy must clear it.
        _seed_prod_record(team)
        production_registry.update_production(team, "erp", {"unhealthy": True})
        record = production_registry.get_production(team, "erp")
        current = _production_container(settings, team)
        current.labels = {
            **current.labels,
            "oduflow.server_mode": "workers",
            **production_ops.prod_routing_labels(settings, team, "erp", record),
        }
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=current),
            patch.object(
                production_ops, "wait_production_healthy", return_value=True
            ) as health,
        ):
            result = production_ops.restart_production(settings, team, "erp")
        current.restart.assert_called_once()
        health.assert_called_once()
        assert result["healthy"] is True
        assert production_registry.get_production(team, "erp")["unhealthy"] is False

    def test_start_clears_stale_unhealthy_flag(self, settings, team):
        # Stop + Start is a recovery path too: it must not depend on the
        # operator picking Restart for the flag to clear.
        _seed_prod_record(team)
        production_registry.update_production(team, "erp", {"unhealthy": True})
        container = MagicMock()
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "ensure_prod_infra"),
            patch.object(production_ops, "_require_container", return_value=container),
            patch.object(
                production_ops, "wait_production_healthy", return_value=True
            ) as health,
        ):
            result = production_ops.start_production(settings, team, "erp")
        container.start.assert_called_once()
        health.assert_called_once()
        assert result["healthy"] is True
        assert production_registry.get_production(team, "erp")["unhealthy"] is False

    def test_start_of_healthy_production_does_not_wait(self, settings, team):
        _seed_prod_record(team)
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "ensure_prod_infra"),
            patch.object(production_ops, "_require_container"),
            patch.object(production_ops, "wait_production_healthy") as health,
        ):
            result = production_ops.start_production(settings, team, "erp")
        health.assert_not_called()
        assert "healthy" not in result

    def test_health_wait_defaults_to_configured_timeout(self, settings, team):
        settings = replace(settings, prod_health_timeout=5)
        with (
            # Start at 100: one probe at 104 (< 105), deadline passed at 106.
            # The old hard-coded 180s would keep polling and exhaust the clock.
            patch.object(production_ops.time, "monotonic", side_effect=[100, 104, 106]),
            patch.object(production_ops.time, "sleep"),
            patch.object(production_ops, "_get_container", return_value=None) as get,
        ):
            assert not production_ops.wait_production_healthy(
                MagicMock(), settings, team, "erp"
            )
        get.assert_called_once()

    def test_info_deploys_omit_failed_step_output(self, settings, team):
        _seed_prod_record(team)
        production_ops.append_deploy(
            team, "erp", {"status": "rolled_back", "output_tail": "x" * 8000}
        )
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_get_container", return_value=None),
        ):
            info = production_ops.get_production_info(settings, team, "erp")
        assert info["deploys"][-1]["status"] == "rolled_back"
        assert "output_tail" not in info["deploys"][-1]
        # The record itself keeps it for production_deploys(include_output=True).
        assert production_ops.read_deploys(team, "erp")[-1]["output_tail"] == "x" * 8000

    def test_restart_keeps_unhealthy_when_still_not_serving(self, settings, team):
        _seed_prod_record(team)
        production_registry.update_production(team, "erp", {"unhealthy": True})
        record = production_registry.get_production(team, "erp")
        current = _production_container(settings, team)
        current.labels = {
            **current.labels,
            "oduflow.server_mode": "workers",
            **production_ops.prod_routing_labels(settings, team, "erp", record),
        }
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=current),
            patch.object(production_ops, "wait_production_healthy", return_value=False),
        ):
            result = production_ops.restart_production(settings, team, "erp")
        assert result["healthy"] is False
        assert production_registry.get_production(team, "erp")["unhealthy"] is True

    @pytest.mark.parametrize(
        "outcome,expected",
        [
            ({"healthy": True}, "recreated to apply"),
            ({"healthy": False}, "NOT healthy"),
            (RuntimeError("boom"), "failed (boom)"),
        ],
    )
    def test_deploy_repairs_outdated_routing(self, settings, team, outcome, expected):
        _seed_prod_record(team)
        old = MagicMock()
        old.labels = {f"{self.ROUTER}.rule": "Host(`erp.example.com`)"}
        kwargs = (
            {"side_effect": outcome}
            if isinstance(outcome, Exception)
            else {"return_value": outcome}
        )
        with patch.object(production_ops, "reconfigure_production", **kwargs):
            note = production_ops._repair_routing_after_deploy(
                settings, team, "erp", old
            )
        assert expected in note

    def test_deploy_leaves_current_routing_alone(self, settings, team):
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")
        current = _production_container(settings, team)
        current.labels = {
            **current.labels,
            "oduflow.server_mode": "workers",
            **production_ops.prod_routing_labels(settings, team, "erp", record),
        }
        with patch.object(production_ops, "reconfigure_production") as reconfigure:
            note = production_ops._repair_routing_after_deploy(
                settings, team, "erp", current
            )
        assert note == ""
        reconfigure.assert_not_called()

    @pytest.mark.parametrize(
        "options,match",
        [
            ({"workers": "0"}, "positive integer"),
            ({"workers": "many"}, "positive integer"),
            ({"gevent_port": "9000"}, "gevent_port"),
            ({"http_port": "8080"}, "http_port"),
            ({"http_interface": "127.0.0.1"}, r"http_interface\..*listen settings"),
            # Legacy aliases and http_enable are pinned or dropped too: refused,
            # not stored and then silently replaced.
            ({"xmlrpc_interface": "127.0.0.1"}, "xmlrpc_interface"),
            ({"xmlrpc": "False"}, "xmlrpc"),
            ({"http_enable": "False"}, "http_enable"),
        ],
    )
    def test_set_odoo_conf_refuses_values_that_break_routing(
        self, settings, team, options, match
    ):
        production_registry.create_production(team, "erp", {})
        with pytest.raises(ValueError, match=match):
            production_ops.set_production_odoo_conf(
                settings, team, "erp", set_options=options
            )
        assert production_registry.get_production(team, "erp")["odoo_conf"] == {}


class TestSeedRunsAsTheProductionsRole:
    """A seed is a tenant's database content: the production's own role
    restores it, so that role exists and owns the database before any of it
    is loaded — the superuser used to restore it and create the role after."""

    CREDS = {"pg_user": "u_1_prod-erp", "pg_password": "pw"}

    def _stack(self, client, order):
        def log(step):
            return lambda *args, **kwargs: order.append(step)

        patches = _patch_create_stack(client)
        patches["_exec_sql"] = patch.object(
            production_ops,
            "_exec_sql",
            side_effect=lambda client, settings, sql, *a, **k: order.append(sql),
        )
        for name in (
            "restrict_database_access",
            "_create_pg_role",
            "_own_public_schema",
            "reassign_db_ownership",
            "drop_signaling_sequences",
            "_seed_db_from_template",
            "_seed_db_from_environment",
        ):
            patches[name] = patch.object(production_ops, name, side_effect=log(name))
        patches["get_filestore_paths"] = patch.object(
            production_ops,
            "get_filestore_paths",
            return_value={"merged": tempfile.mkdtemp(prefix="env-filestore-")},
        )
        patches["create_worktree"] = patch(
            "oduflow.extra_addons.create_worktree",
            side_effect=lambda team, repo, branch, path: os.makedirs(
                path, exist_ok=True
            ),
        )
        return patches

    def test_template_seed_follows_the_role_and_gets_its_credentials(
        self, settings, team
    ):
        client = _mock_client()
        order = []
        with _PatchAll(self._stack(client, order)) as mocks:
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
                template_name="tpl",
            )

        db = production_ops.prod_db_name(team, "erp")
        assert order[:7] == [
            f'CREATE DATABASE "{db}" TEMPLATE template0;',
            "restrict_database_access",
            "_create_pg_role",
            "_own_public_schema",
            "_seed_db_from_template",
            "reassign_db_ownership",
            "drop_signaling_sequences",
        ]
        # PUBLIC loses the database in the production cluster before any role
        # owns it or anything is loaded into it.
        assert mocks["restrict_database_access"].call_args.args[2:] == (db,)
        assert mocks["restrict_database_access"].call_args.kwargs == {
            "container_name": settings.prod_db_container
        }
        mocks["_seed_db_from_template"].assert_called_once_with(
            client, settings, team, "tpl", db, self.CREDS
        )
        # The role owns the database, and its public schema, in the
        # production cluster before the seed arrives.
        assert mocks["_create_pg_role"].call_args.args[2:] == ("u_1_prod-erp", "pw", db)
        assert mocks["_create_pg_role"].call_args.kwargs == {
            "container_name": settings.prod_db_container
        }
        assert mocks["_own_public_schema"].call_args.args[2:] == (db, "u_1_prod-erp")
        assert mocks["_own_public_schema"].call_args.kwargs == {
            "container_name": settings.prod_db_container
        }
        mocks["_init_empty_database"].assert_not_called()

    def test_environment_seed_follows_the_role_and_gets_its_credentials(
        self, settings, team
    ):
        helper = TestCreateFromEnvironment()
        env_container = helper._env_container(settings)
        client = helper._client_with_env(settings, env_container)
        order = []
        with _PatchAll(self._stack(client, order)) as mocks:
            production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "",
                "erp.example.com",
                "",
                from_environment="feature-x",
            )

        db = production_ops.prod_db_name(team, "erp")
        assert order[:7] == [
            f'CREATE DATABASE "{db}" TEMPLATE template0;',
            "restrict_database_access",
            "_create_pg_role",
            "_own_public_schema",
            "_seed_db_from_environment",
            "reassign_db_ownership",
            "drop_signaling_sequences",
        ]
        mocks["_seed_db_from_environment"].assert_called_once_with(
            client, settings, team, "feature-x", db, self.CREDS
        )

    def test_template_cannot_be_replaced_between_its_check_and_its_copy(
        self, settings, team
    ):
        """What the template needs decides how the database is prepared."""
        client = _mock_client()
        template_fs = Path(team.get_template_filestore_path("tpl"))
        template_fs.mkdir(parents=True)
        publisher_waits = {}

        def probe(step):
            def run(*_args, **_kwargs):
                directory = system_ops._template_publication_dir(team, "tpl")
                path = directory.parent / (directory.name + ".lock")
                with path.open("a") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                        publisher_waits[step] = False
                    except BlockingIOError:
                        publisher_waits[step] = True
                return True

            return run

        patches = self._stack(client, [])
        for key, target in (
            ("database_uses_vector", "database_uses_vector"),
            ("enable_vector", "enable_vector_in_empty_database"),
            ("_create_pg_role", "_create_pg_role"),
            ("_seed_db_from_template", "_seed_db_from_template"),
            ("copy_tenant_tree", "copy_tenant_tree"),
            # The copy is over: the build must not hold up an import.
            ("reassign_db_ownership", "reassign_db_ownership"),
        ):
            patches[key] = patch.object(
                production_ops, target, side_effect=probe(target)
            )
        with _PatchAll(patches):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
                template_name="tpl",
            )

        assert publisher_waits == {
            "database_uses_vector": True,
            "enable_vector_in_empty_database": True,
            "_create_pg_role": True,
            "_seed_db_from_template": True,
            "copy_tenant_tree": True,
            "reassign_db_ownership": False,
        }

    def test_environment_is_locked_from_its_check_to_its_copy(self, settings, team):
        helper = TestCreateFromEnvironment()
        client = helper._client_with_env(settings, helper._env_container(settings))
        order = []

        @contextmanager
        def env_lock():
            order.append("lock")
            yield
            order.append("unlock")

        patches = self._stack(client, order)
        patches["database_uses_vector"] = patch.object(
            production_ops,
            "database_uses_vector",
            side_effect=lambda *a, **k: order.append("database_uses_vector"),
        )
        with _PatchAll(patches):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "",
                "erp.example.com",
                "",
                from_environment="feature-x",
                env_lock=env_lock,
            )

        steps = order[order.index("lock") : order.index("unlock")]
        assert "database_uses_vector" in steps
        assert "_seed_db_from_environment" in steps
        assert "reassign_db_ownership" not in steps

    def test_an_empty_production_needs_no_schema_handover(self, settings, team):
        client = _mock_client()
        order = []
        with _PatchAll(self._stack(client, order)) as mocks:
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
            )

        db = production_ops.prod_db_name(team, "erp")
        assert order[:3] == [
            f'CREATE DATABASE "{db}" TEMPLATE template0;',
            "restrict_database_access",
            "_create_pg_role",
        ]
        mocks["_own_public_schema"].assert_not_called()
        mocks["_seed_db_from_template"].assert_not_called()
        mocks["reassign_db_ownership"].assert_not_called()
        mocks["_init_empty_database"].assert_called_once()


class TestCreateFromEnvironment:
    def _env_container(self, settings, template="tpl"):
        container = MagicMock()
        container.status = "running"
        container.labels = {
            settings.team_label: "1",
            settings.repo_label: "https://github.com/o/r.git",
            settings.image_label: "odoo:18.0",
            "oduflow.git_branch": "feature-x",
            "oduflow.git_user": "bob",
            "oduflow.extra_addons": json.dumps({"acme": "main"}),
            "oduflow.template": template,
        }
        return container

    def _client_with_env(self, settings, env_container):
        from oduflow.naming import get_resource_name

        env_container_name = get_resource_name(
            "feature-x", "odoo", settings.prefix, "1"
        )

        def containers_get(cname):
            if cname == env_container_name:
                return env_container
            raise docker.errors.NotFound("nf")

        client = MagicMock()
        client.containers.get.side_effect = containers_get
        return client

    def _stack(self, client):
        patches = _patch_create_stack(client)
        patches["_seed_db_from_environment"] = patch.object(
            production_ops, "_seed_db_from_environment"
        )
        # The copy refuses a missing/dead source filestore; give it a real dir.
        patches["get_filestore_paths"] = patch.object(
            production_ops,
            "get_filestore_paths",
            return_value={"merged": tempfile.mkdtemp(prefix="env-filestore-")},
        )
        patches["create_worktree"] = patch(
            "oduflow.extra_addons.create_worktree",
            side_effect=lambda team, repo, branch, path: os.makedirs(
                path, exist_ok=True
            ),
        )
        patches["reassign_db_ownership"] = patch.object(
            production_ops, "reassign_db_ownership"
        )
        patches["drop_signaling_sequences"] = patch.object(
            production_ops, "drop_signaling_sequences"
        )
        return patches

    def test_template_and_environment_are_mutually_exclusive(self, settings, team):
        with pytest.raises(ConflictError, match="not both"):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "https://github.com/o/r.git",
                "main",
                "erp.example.com",
                "odoo:18.0",
                template_name="tpl",
                from_environment="feature-x",
            )

    def test_repo_branch_image_required_without_source(self, settings, team):
        with pytest.raises(ValueError, match="required"):
            production_ops.create_production(
                settings, team, "erp", "", "", "erp.example.com", ""
            )

    def test_prod_namespace_source_rejected(self, settings, team):
        client = _mock_client()
        with _PatchAll(self._stack(client)):
            with pytest.raises(ValueError, match="production namespace"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "",
                    "",
                    "erp.example.com",
                    "",
                    from_environment="prod-other",
                )

    def test_missing_environment_raises(self, settings, team):
        client = _mock_client()
        with _PatchAll(self._stack(client)):
            with pytest.raises(NotFoundError, match="feature-x"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "",
                    "",
                    "erp.example.com",
                    "",
                    from_environment="feature-x",
                )

    def test_promote_inherits_settings_and_copies_data(self, settings, team):
        env_container = self._env_container(settings, template="prod-legacy")
        client = self._client_with_env(settings, env_container)
        with _PatchAll(self._stack(client)) as mocks:
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "",
                "erp.example.com",
                "",
                from_environment="feature-x",
            )

        record = production_registry.get_production(team, "erp")
        assert record["repo_url"] == "https://github.com/o/r.git"
        assert record["branch"] == "feature-x"
        assert record["odoo_image"] == "odoo:18.0"
        assert record["git_user"] == "bob"
        assert record["extra_addons"] == {"acme": "main"}

        # Data copied from the env, no fresh -i base init.
        mocks["_seed_db_from_environment"].assert_called_once()
        mocks["_init_empty_database"].assert_not_called()
        # The source env was stopped for a consistent copy, then restarted.
        env_container.stop.assert_called_once()
        env_container.start.assert_called_once()
        # Sanitized-provenance warning: the env came from production data.
        assert any("sanitized" in note for note in result["notes"])

    def test_promote_explicit_args_win_over_env(self, settings, team):
        env_container = self._env_container(settings)
        client = self._client_with_env(settings, env_container)
        with _PatchAll(self._stack(client)):
            result = production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "production",
                "erp.example.com",
                "odoo:19.0",
                from_environment="feature-x",
            )
        record = production_registry.get_production(team, "erp")
        assert record["branch"] == "production"
        assert record["odoo_image"] == "odoo:19.0"
        assert record["repo_url"] == "https://github.com/o/r.git"
        # Env not from production data: no sanitized note.
        assert result["notes"] == []


class TestProductionEnvironmentVariables(TestCreateFromEnvironment):
    def test_promotion_keeps_references_and_injects_values(self, settings, team):
        from oduflow import secret_store

        secret_store.set_secret(team, "api-key", "test-sensitive-value")
        source = self._env_container(settings)
        user_env = {"API_KEY": "secret:api-key", "MODE": "live"}
        source.labels["oduflow.env_vars"] = json.dumps(user_env)
        client = self._client_with_env(settings, source)
        with _PatchAll(self._stack(client)):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "",
                "erp.example.com",
                "",
                from_environment="feature-x",
            )
        record = production_registry.get_production(team, "erp")
        assert record["env_vars"] == user_env
        spec = client.containers.run.call_args.kwargs
        assert spec["environment"]["API_KEY"] == "test-sensitive-value"
        assert spec["environment"]["MODE"] == "live"
        assert json.loads(spec["labels"]["oduflow.env_vars"]) == user_env
        assert "test-sensitive-value" not in json.dumps(record)
        assert "test-sensitive-value" not in json.dumps(spec["labels"])
        # Domain recreation resolves the stored reference again, including rotation.
        secret_store.set_secret(team, "api-key", "rotated-sensitive-value")
        with _PatchAll(_patch_reconfigure_stack(client)):
            production_ops.reconfigure_production(
                settings, team, "erp", domain="new.example.com"
            )
        spec = client.containers.run.call_args.kwargs
        assert spec["environment"]["API_KEY"] == "rotated-sensitive-value"
        assert json.loads(spec["labels"]["oduflow.env_vars"]) == user_env
        assert production_registry.get_production(team, "erp")["env_vars"] == user_env

    def test_missing_secret_does_not_interrupt_source(self, settings, team):
        source = self._env_container(settings)
        source.labels["oduflow.env_vars"] = json.dumps({"TOKEN": "secret:missing"})
        client = self._client_with_env(settings, source)
        with _PatchAll(self._stack(client)) as mocks:
            with pytest.raises(PrerequisiteNotMetError, match="Undefined secret"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "",
                    "",
                    "erp.example.com",
                    "",
                    from_environment="feature-x",
                )
        source.stop.assert_not_called()
        mocks["ensure_prod_infra"].assert_not_called()
        client.containers.run.assert_not_called()
        with pytest.raises(NotFoundError):
            production_registry.get_production(team, "erp")

    def test_inherited_layout_variable_is_refused_before_the_source_stops(
        self, settings, team
    ):
        source = self._env_container(settings)
        source.labels["oduflow.env_vars"] = json.dumps({"HOME": "/srv/odoo"})
        client = self._client_with_env(settings, source)
        with _PatchAll(self._stack(client)) as mocks:
            with pytest.raises(ValueError, match="HOME"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "",
                    "",
                    "erp.example.com",
                    "",
                    from_environment="feature-x",
                )
        source.stop.assert_not_called()
        mocks["ensure_prod_infra"].assert_not_called()
        client.containers.run.assert_not_called()

    def test_explicit_empty_set_does_not_inherit(self, settings, team):
        source = self._env_container(settings)
        source.labels["oduflow.env_vars"] = json.dumps({"TOKEN": "secret:missing"})
        client = self._client_with_env(settings, source)
        with _PatchAll(self._stack(client)):
            production_ops.create_production(
                settings,
                team,
                "erp",
                "",
                "",
                "erp.example.com",
                "",
                from_environment="feature-x",
                env_vars={},
            )
        assert production_registry.get_production(team, "erp")["env_vars"] == {}
        assert "TOKEN" not in client.containers.run.call_args.kwargs["environment"]

    @pytest.mark.parametrize("raw", ["broken json", "[]", '"token"'])
    def test_malformed_source_metadata_fails_closed(self, settings, team, raw):
        source = self._env_container(settings)
        source.labels["oduflow.env_vars"] = raw
        client = self._client_with_env(settings, source)
        with _PatchAll(self._stack(client)):
            with pytest.raises(PrerequisiteNotMetError, match="metadata is invalid"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "",
                    "",
                    "erp.example.com",
                    "",
                    from_environment="feature-x",
                )
        source.stop.assert_not_called()

    @pytest.mark.parametrize("key", ["HOST", "PORT", "USER", "PASSWORD"])
    def test_managed_database_variables_rejected(self, settings, team, key):
        client = _mock_client()
        with _PatchAll(_patch_create_stack(client)) as mocks:
            with pytest.raises(ValueError, match="Managed production"):
                production_ops.create_production(
                    settings,
                    team,
                    "erp",
                    "https://github.com/o/r.git",
                    "main",
                    "erp.example.com",
                    "odoo:19.0",
                    env_vars={key: "override"},
                )
        mocks["ensure_prod_infra"].assert_not_called()

    def test_reconfigure_missing_secret_preserves_intent_and_container(
        self, settings, team
    ):
        original = _seed_prod_record(team, env_vars={"MODE": "live"})
        old_container = _production_container(settings, team)
        client = MagicMock()
        client.containers.get.return_value = old_container
        with _PatchAll(_patch_reconfigure_stack(client)):
            with pytest.raises(PrerequisiteNotMetError, match="Undefined secret"):
                production_ops.reconfigure_production(
                    settings,
                    team,
                    "erp",
                    env_vars={"TOKEN": "secret:missing"},
                )
        assert production_registry.get_production(team, "erp") == original
        old_container.stop.assert_not_called()
        old_container.remove.assert_not_called()

    def test_reconfigure_can_clear_user_variables(self, settings, team):
        _seed_prod_record(team, env_vars={"MODE": "live"})
        client = _mock_client()
        with _PatchAll(_patch_reconfigure_stack(client)):
            production_ops.reconfigure_production(settings, team, "erp", env_vars={})
        assert production_registry.get_production(team, "erp")["env_vars"] == {}
        assert "MODE" not in client.containers.run.call_args.kwargs["environment"]


@pytest.mark.parametrize(
    "env_vars", [None, {}, {"TOKEN": "secret:api", "OPTIONS": "a,b"}]
)
def test_production_info_returns_persisted_env_references(settings, team, env_vars):
    record = {"domain": "erp.example.com"}
    if env_vars is not None:
        record["env_vars"] = env_vars
    production_registry.create_production(team, "erp", record)
    with (
        patch(
            "oduflow.docker_ops.production_ops.get_client", return_value=_mock_client()
        ),
        patch("oduflow.secret_store.resolve_env_secrets") as resolve,
    ):
        info = production_ops.get_production_info(settings, team, "erp")
    assert info["env_vars"] == (env_vars or {})
    resolve.assert_not_called()


class TestRefreshOdumcpForImage:
    """reconfigure_production moves the managed addon with the Odoo series."""

    def _checkout(self, team):
        from oduflow.production_mcp import addon_checkout

        addon_checkout(team, "erp").mkdir(parents=True)

    def test_production_without_managed_checkout_is_left_alone(self, settings, team):
        with patch("oduflow.production_mcp.prepare_addon") as prepare:
            production_ops._refresh_odumcp_for_image(
                settings, team, "erp", [], "odoo:19.0"
            )
        prepare.assert_not_called()

    def test_changed_image_refreshes_the_checkout(self, settings, team):
        self._checkout(team)
        with patch("oduflow.production_mcp.prepare_addon") as prepare:
            production_ops._refresh_odumcp_for_image(
                settings, team, "erp", [("/x", "/mnt/x")], "odoo:20.0"
            )
        prepare.assert_called_once_with(
            settings, team, "erp", [("/x", "/mnt/x")], "odoo:20.0"
        )

    def test_checkout_taken_over_by_the_repository_is_removed(self, settings, team):
        """The image changed and the client repository now ships odumcp: the
        managed copy goes before the caller recreates the container."""
        from oduflow.naming import get_repo_path, prod_env_name
        from oduflow.production_mcp import addon_checkout, managed_module

        module = managed_module(team, "erp")
        module.mkdir(parents=True)
        (module / "__manifest__.py").write_text("{}")
        repo_module = os.path.join(
            get_repo_path(prod_env_name("erp"), team.workspaces_dir),
            "addons",
            "odumcp",
        )
        os.makedirs(repo_module)
        with open(os.path.join(repo_module, "__manifest__.py"), "w") as f:
            f.write("{}")
        with patch("oduflow.docker_ops.env_ops._clone_repo") as clone:
            production_ops._refresh_odumcp_for_image(
                settings, team, "erp", [], "odoo:20.0"
            )
        clone.assert_not_called()
        assert not addon_checkout(team, "erp").exists()

    @pytest.mark.parametrize(
        ("error", "status"),
        [
            ("unsupported", "unsupported"),
            ("download", "sync_failed"),
        ],
    )
    def test_failure_is_recorded_not_raised(self, settings, team, error, status):
        from oduflow.production_mcp import UnsupportedOdooVersion

        production_registry.create_production(
            team, "erp", {"domain": "erp.example.com"}
        )
        self._checkout(team)
        exc = (
            UnsupportedOdooVersion("Odoo 15")
            if error == "unsupported"
            else RuntimeError("clone failed")
        )
        with patch("oduflow.production_mcp.prepare_addon", side_effect=exc):
            production_ops._refresh_odumcp_for_image(
                settings, team, "erp", [], "odoo:15.0"
            )
        assert (
            production_registry.get_production(team, "erp")["mcp"]["status"] == status
        )


class TestDeployCompletesOdumcpTakeover:
    """A deploy that brings odumcp into the repository retires the managed copy."""

    OLD, NEW = "a" * 40, "b" * 40

    def _managed_checkout(self, team):
        from oduflow.production_mcp import managed_module

        module = managed_module(team, "erp")
        module.mkdir(parents=True, exist_ok=True)
        with open(module / "__manifest__.py", "w") as f:
            f.write("{}")

    def _repository_module(self, team):
        from oduflow.naming import get_repo_path, prod_env_name

        module = os.path.join(
            get_repo_path(prod_env_name("erp"), team.workspaces_dir), "addons", "odumcp"
        )
        os.makedirs(module, exist_ok=True)
        with open(os.path.join(module, "__manifest__.py"), "w") as f:
            f.write("{}")

    def _container(self, mounted=True):
        from oduflow.production_mcp import MOUNT

        container = MagicMock(status="running")
        container.labels = {
            "oduflow.team": "1",
            "oduflow.prod": "true",
            "oduflow.managed": "true",
            "oduflow.prod_name": "erp",
        }
        container.attrs = {
            "Mounts": [{"Destination": MOUNT + "/odumcp"}] if mounted else []
        }
        return container

    def _deploy(
        self,
        settings,
        team,
        container,
        pull_result,
        healthy=(True,),
        recreate_healthy=True,
    ):
        reconfigure = MagicMock(return_value={"healthy": recreate_healthy})
        routing = MagicMock(return_value="")
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(production_ops, "_require_container", return_value=container),
            patch(
                "oduflow.docker_ops.env_ops.pull_environment", return_value=pull_result
            ),
            patch.object(
                production_ops, "wait_production_healthy", side_effect=list(healthy)
            ),
            patch("oduflow.git_ops.rev_parse", side_effect=[self.OLD, self.NEW]),
            patch.object(production_ops, "reconfigure_production", reconfigure),
            patch.object(production_ops, "_repair_routing_after_deploy", routing),
            patch.object(production_ops, "_reset_code"),
            patch.object(production_ops, "reapply_prod_odoo_conf", return_value=True),
            patch.object(production_ops, "_container_log_tail", return_value=""),
        ):
            result = production_ops.update_production(
                settings, team, "erp", trigger="webhook"
            )
        return result, reconfigure, routing

    @pytest.mark.parametrize("action", ["restart", "none"])
    def test_takeover_deploy_recreates_and_retires_the_checkout(
        self, settings, team, action
    ):
        """Keyed on the repository after the pull: a deploy whose changed
        files classify as nothing to apply (action none) still counts."""
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)
        container = self._container()

        result, reconfigure, routing = self._deploy(
            settings,
            team,
            container,
            {"action": action, "exit_code": 0, "changed_files": ["x"]},
        )

        reconfigure.assert_called_once_with(settings, team, "erp", force_recreate=True)
        assert not addon_checkout(team, "erp").exists()
        assert not list(addon_checkout(team, "erp").parent.glob(".odumcp-retired-*"))
        assert result["deploy"]["status"] == "success"
        assert result["deploy"]["odumcp_takeover"] == "completed"
        assert "odumcp now comes from the repository" in result["message"]
        assert "managed copy was removed" in result["message"]
        assert production_ops.read_deploys(team, "erp")[-1]["odumcp_takeover"] == (
            "completed"
        )
        # The recreate converged routing from the record; no second recreate.
        routing.assert_not_called()

    def test_unhealthy_recreate_is_reported_not_hidden(self, settings, team):
        """reconfigure_production records an unhealthy recreate instead of
        raising: the takeover still completes (the repository copy was the one
        Odoo loaded), but the note must not claim a clean recreate."""
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)

        result, reconfigure, _ = self._deploy(
            settings,
            team,
            self._container(),
            {"action": "restart", "exit_code": 0, "changed_files": ["x"]},
            recreate_healthy=False,
        )

        reconfigure.assert_called_once()
        assert not addon_checkout(team, "erp").exists()
        assert result["deploy"]["odumcp_takeover"] == "completed"
        assert "did not become healthy" in result["message"]
        assert "production_logs" in result["message"]

    def test_failed_deploy_leaves_the_managed_copy_alone(self, settings, team):
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)

        result, reconfigure, _ = self._deploy(
            settings,
            team,
            self._container(),
            {"action": "upgrade", "exit_code": 1, "output": "boom"},
            healthy=(True,),
        )

        assert result["action"] == "rolled_back"
        reconfigure.assert_not_called()
        assert addon_checkout(team, "erp").exists()
        assert "odumcp_takeover" not in result["deploy"]

    def test_deploy_without_a_managed_mount_does_nothing(self, settings, team):
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)

        result, reconfigure, routing = self._deploy(
            settings,
            team,
            self._container(mounted=False),
            {"action": "restart", "exit_code": 0, "changed_files": ["x"]},
        )

        reconfigure.assert_not_called()
        assert addon_checkout(team, "erp").exists()
        assert "odumcp_takeover" not in result["deploy"]
        routing.assert_called_once()

    def test_deploy_without_a_repository_module_does_nothing(self, settings, team):
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)

        result, reconfigure, _ = self._deploy(
            settings,
            team,
            self._container(),
            {"action": "restart", "exit_code": 0, "changed_files": ["x"]},
        )

        reconfigure.assert_not_called()
        assert addon_checkout(team, "erp").exists()
        assert "odumcp_takeover" not in result["deploy"]

    def test_checkout_survives_a_failed_recreate(self, settings, team, caplog):
        """The container may still mount the copy: retiring it would hollow
        out the module Odoo runs. The deploy itself stays successful."""
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)
        reconfigure = MagicMock(side_effect=RuntimeError("docker is away"))
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(
                production_ops, "_require_container", return_value=self._container()
            ),
            patch(
                "oduflow.docker_ops.env_ops.pull_environment",
                return_value={"action": "restart", "exit_code": 0},
            ),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch("oduflow.git_ops.rev_parse", side_effect=[self.OLD, self.NEW]),
            patch.object(production_ops, "reconfigure_production", reconfigure),
            patch.object(
                production_ops, "_repair_routing_after_deploy", return_value=""
            ),
        ):
            result = production_ops.update_production(settings, team, "erp")

        assert addon_checkout(team, "erp").exists()
        assert result["deploy"]["status"] == "success"
        assert result["deploy"]["odumcp_takeover"] == "failed"
        assert "sync_production_mcp" in result["message"]
        assert "docker is away" in caplog.text


_TRAEFIK_PROBLEMS = ["it has no websecure entrypoint on :443"]


@pytest.fixture
def traefik_mismatch(monkeypatch):
    """A stdio MCP request whose live Traefik proxy lacks the TLS entrypoint.

    Clearing the returned list repairs the proxy for the next check.
    """
    problems = list(_TRAEFIK_PROBLEMS)
    token = system_ops.MCP_ROUTING_GUARD.set(True)
    monkeypatch.setattr(
        system_ops, "_traefik_stack_mismatches", lambda client, s: list(problems)
    )
    monkeypatch.setattr(system_ops, "get_client", MagicMock)
    try:
        yield problems
    finally:
        system_ops.MCP_ROUTING_GUARD.reset(token)


@pytest.fixture
def traefik_settings(settings):
    return replace(settings, routing_mode="traefik")


class TestStdioRoutingGuard:
    """Indirect production recreates refuse before they replace a container."""

    ROUTER = TestServerMode.ROUTER
    OLD, NEW = (
        TestDeployCompletesOdumcpTakeover.OLD,
        TestDeployCompletesOdumcpTakeover.NEW,
    )
    _managed_checkout = TestDeployCompletesOdumcpTakeover._managed_checkout
    _repository_module = TestDeployCompletesOdumcpTakeover._repository_module
    _container = TestDeployCompletesOdumcpTakeover._container

    def _drifted(self, settings, team):
        old = _production_container(settings, team)
        old.status = "running"
        old.labels[f"{self.ROUTER}.rule"] = "Host(`erp.example.com`)"
        return old

    def test_restart_with_routing_drift_refuses_before_the_recreate(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        old = self._drifted(traefik_settings, team)
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=old),
            patch.object(
                production_ops, "reconfigure_production", return_value={"healthy": True}
            ) as reconfigure,
        ):
            with pytest.raises(PrerequisiteNotMetError, match="restart_production"):
                production_ops.restart_production(traefik_settings, team, "erp")
            reconfigure.assert_not_called()
            old.restart.assert_not_called()
            old.stop.assert_not_called()

            traefik_mismatch.clear()
            result = production_ops.restart_production(traefik_settings, team, "erp")
        reconfigure.assert_called_once_with(traefik_settings, team, "erp")
        assert result["recreated"] is True

    def test_restart_without_drift_stays_available(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")
        current = _production_container(traefik_settings, team)
        current.labels = {
            **current.labels,
            "oduflow.server_mode": "workers",
            **production_ops.prod_routing_labels(traefik_settings, team, "erp", record),
        }
        with (
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=current),
            patch.object(production_ops, "reconfigure_production") as reconfigure,
        ):
            production_ops.restart_production(traefik_settings, team, "erp")
        reconfigure.assert_not_called()
        current.restart.assert_called_once()

    def test_deploy_with_known_drift_refuses_before_the_pull(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(
                production_ops,
                "_require_container",
                return_value=self._drifted(traefik_settings, team),
            ),
            patch("oduflow.docker_ops.env_ops.pull_environment") as pull,
            patch.object(production_ops, "reconfigure_production") as reconfigure,
        ):
            with pytest.raises(PrerequisiteNotMetError, match="update_production"):
                production_ops.update_production(traefik_settings, team, "erp")
        pull.assert_not_called()
        reconfigure.assert_not_called()
        record = production_registry.get_production(team, "erp")
        assert not record.get("deploy_in_progress")
        assert production_ops.read_deploys(team, "erp") == []

    def test_deploy_with_a_pending_takeover_refuses_before_the_pull(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        self._managed_checkout(team)
        self._repository_module(team)
        record = production_registry.get_production(team, "erp")
        container = self._container()
        container.labels.update(
            {
                "oduflow.server_mode": "workers",
                **production_ops.prod_routing_labels(
                    traefik_settings, team, "erp", record
                ),
            }
        )
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(production_ops, "_require_container", return_value=container),
            patch("oduflow.docker_ops.env_ops.pull_environment") as pull,
        ):
            with pytest.raises(PrerequisiteNotMetError, match="update_production"):
                production_ops.update_production(traefik_settings, team, "erp")
        pull.assert_not_called()

    def test_takeover_found_by_the_pull_is_deferred_not_forced(
        self, traefik_settings, team, traefik_mismatch
    ):
        """The pull brought odumcp in: the in-place deploy stands, the
        container is not recreated and the message says so."""
        from oduflow.production_mcp import addon_checkout

        _seed_prod_record(team)
        self._managed_checkout(team)
        record = production_registry.get_production(team, "erp")
        container = self._container()
        container.labels.update(
            {
                "oduflow.server_mode": "workers",
                **production_ops.prod_routing_labels(
                    traefik_settings, team, "erp", record
                ),
            }
        )

        def pull(*args, **kwargs):
            self._repository_module(team)
            return {"action": "restart", "exit_code": 0, "changed_files": ["x"]}

        reconfigure = MagicMock()
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(production_ops, "_require_container", return_value=container),
            patch("oduflow.docker_ops.env_ops.pull_environment", side_effect=pull),
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch("oduflow.git_ops.rev_parse", side_effect=[self.OLD, self.NEW]),
            patch.object(production_ops, "reconfigure_production", reconfigure),
        ):
            result = production_ops.update_production(traefik_settings, team, "erp")

        reconfigure.assert_not_called()
        assert addon_checkout(team, "erp").exists()
        assert result["deploy"]["status"] == "success"
        assert result["deploy"]["odumcp_takeover"] == "deferred"
        assert "was not recreated" in result["message"]
        assert "recreating the container was refused" in result["message"]

    def test_post_deploy_routing_repair_is_skipped_with_a_named_note(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        with patch.object(production_ops, "reconfigure_production") as reconfigure:
            note = production_ops._repair_routing_after_deploy(
                traefik_settings, team, "erp", self._drifted(traefik_settings, team)
            )
        reconfigure.assert_not_called()
        assert note.startswith(
            "The container's Traefik routing is outdated, and it was not recreated"
        )
        assert _TRAEFIK_PROBLEMS[0] in note

    def test_drift_free_deploy_stays_available(
        self, traefik_settings, team, traefik_mismatch
    ):
        _seed_prod_record(team)
        record = production_registry.get_production(team, "erp")
        container = self._container(mounted=False)
        container.labels.update(
            {
                "oduflow.server_mode": "workers",
                **production_ops.prod_routing_labels(
                    traefik_settings, team, "erp", record
                ),
            }
        )
        with (
            patch.object(production_ops, "get_client", return_value=MagicMock()),
            patch.object(production_ops, "_require_container", return_value=container),
            patch(
                "oduflow.docker_ops.env_ops.pull_environment",
                return_value={"action": "restart", "exit_code": 0},
            ) as pull,
            patch.object(production_ops, "wait_production_healthy", return_value=True),
            patch("oduflow.git_ops.rev_parse", side_effect=[self.OLD, self.NEW]),
            patch.object(production_ops, "reconfigure_production") as reconfigure,
        ):
            result = production_ops.update_production(traefik_settings, team, "erp")
        pull.assert_called_once()
        reconfigure.assert_not_called()
        assert result["deploy"]["status"] == "success"

    def test_guard_is_inert_outside_a_stdio_request(self, traefik_settings, team):
        _seed_prod_record(team)
        old = self._drifted(traefik_settings, team)
        with (
            patch.object(
                system_ops, "_traefik_stack_mismatches", return_value=_TRAEFIK_PROBLEMS
            ) as mismatches,
            patch.object(production_ops, "get_client"),
            patch.object(production_ops, "_require_container", return_value=old),
            patch.object(
                production_ops, "reconfigure_production", return_value={"healthy": True}
            ) as reconfigure,
        ):
            production_ops.restart_production(traefik_settings, team, "erp")
        reconfigure.assert_called_once()
        mismatches.assert_not_called()

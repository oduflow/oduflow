import json
import os
from unittest.mock import MagicMock

import pytest

from oduflow.errors import PrerequisiteNotMetError
from oduflow.migrations import MIGRATIONS, Migration, run_pending
from oduflow.settings import Settings


def _settings(tmp_path) -> Settings:
    return Settings(base_data_dir=str(tmp_path))


def _mig(mig_id: str, calls: list[str], fail: bool = False) -> Migration:
    def apply(settings: Settings) -> None:
        if fail:
            raise RuntimeError("boom")
        calls.append(mig_id)

    return Migration(id=mig_id, description=f"test step {mig_id}", apply=apply)


def _state(tmp_path) -> list[str]:
    with open(os.path.join(str(tmp_path), "migrations.json")) as f:
        return json.load(f)["applied"]


def test_fresh_install_stamps_without_running(tmp_path):
    calls: list[str] = []
    registry = [_mig("0001-a", calls), _mig("0002-b", calls)]

    ran = run_pending(_settings(tmp_path), registry)

    assert ran == []
    assert calls == []
    assert _state(tmp_path) == ["0001-a", "0002-b"]

    # Second start: still a no-op.
    assert run_pending(_settings(tmp_path), registry) == []
    assert calls == []


def test_legacy_install_runs_all_in_order(tmp_path):
    # A pre-migrations-era install is recognized by existing team data.
    os.makedirs(tmp_path / "team_1")
    calls: list[str] = []
    registry = [_mig("0001-a", calls), _mig("0002-b", calls)]

    ran = run_pending(_settings(tmp_path), registry)

    assert ran == ["0001-a", "0002-b"]
    assert calls == ["0001-a", "0002-b"]
    assert _state(tmp_path) == ["0001-a", "0002-b"]


def test_only_pending_steps_run(tmp_path):
    os.makedirs(tmp_path / "team_1")
    calls: list[str] = []
    registry = [_mig("0001-a", calls)]
    run_pending(_settings(tmp_path), registry)
    calls.clear()

    # A new release appends a step: only it runs.
    registry.append(_mig("0002-b", calls))
    ran = run_pending(_settings(tmp_path), registry)

    assert ran == ["0002-b"]
    assert calls == ["0002-b"]
    assert _state(tmp_path) == ["0001-a", "0002-b"]


def test_failure_aborts_and_resumes_at_failed_step(tmp_path):
    os.makedirs(tmp_path / "team_1")
    calls: list[str] = []
    registry = [
        _mig("0001-a", calls),
        _mig("0002-b", calls, fail=True),
        _mig("0003-c", calls),
    ]

    with pytest.raises(PrerequisiteNotMetError, match="0002-b"):
        run_pending(_settings(tmp_path), registry)

    # The successful step is recorded; the failed one and its successor are not.
    assert calls == ["0001-a"]
    assert _state(tmp_path) == ["0001-a"]

    # Next start (cause fixed): resumes at the failed step, skips 0001-a.
    fixed = [_mig("0001-a", calls), _mig("0002-b", calls), _mig("0003-c", calls)]
    ran = run_pending(_settings(tmp_path), fixed)

    assert ran == ["0002-b", "0003-c"]
    assert calls == ["0001-a", "0002-b", "0003-c"]
    assert _state(tmp_path) == ["0001-a", "0002-b", "0003-c"]


def test_duplicate_ids_rejected(tmp_path):
    calls: list[str] = []
    registry = [_mig("0001-a", calls), _mig("0001-a", calls)]

    with pytest.raises(ValueError, match="Duplicate migration ids"):
        run_pending(_settings(tmp_path), registry)


def test_default_registry_ids_unique_and_sorted():
    # Registry order is execution order; keeping ids sorted keeps the file
    # readable and reviewable as it grows.
    ids = [mig.id for mig in MIGRATIONS]
    assert ids == sorted(ids)
    assert len(set(ids)) == len(ids)


class _FakeContainer:
    def __init__(self, name: str, labels: dict[str, str]):
        self.name = name
        self.labels = labels
        self.renamed_to: str | None = None

    def rename(self, new_name: str) -> None:
        self.renamed_to = new_name
        self.name = new_name


class _FakeClient:
    def __init__(self, containers: list[_FakeContainer]):
        self._containers = containers

        class _Containers:
            def __init__(self, outer):
                self._outer = outer

            def list(self, all=True, filters=None):
                wanted = filters["label"] if filters else []
                result = []
                for c in self._outer._containers:
                    ok = True
                    for cond in wanted:
                        key, _, value = cond.partition("=")
                        if c.labels.get(key) != value:
                            ok = False
                            break
                    if ok:
                        result.append(c)
                return result

        self.containers = _Containers(self)


class TestTeamScopedNamesMigration:
    def _run(self, monkeypatch, containers, teams=("1",)):
        from oduflow.migrations import _migrate_team_scoped_names
        from oduflow.settings import TeamSettings

        client = _FakeClient(containers)
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        settings = Settings(teams={t: TeamSettings(team_id=t) for t in teams})
        _migrate_team_scoped_names(settings)

    def test_renames_env_and_service_containers(self, monkeypatch):
        env = _FakeContainer(
            "oduflow-feature-x-odoo",
            {
                "oduflow.managed": "true",
                "oduflow.team": "1",
                "oduflow.branch": "feature/x",
            },
        )
        svc = _FakeContainer(
            "oduflow-svc-redis",
            {
                "oduflow.managed": "true",
                "oduflow.team": "1",
                "oduflow.service": "redis",
            },
        )
        self._run(monkeypatch, [env, svc])

        assert env.name == "oduflow-1-feature-x-odoo"
        assert svc.name == "oduflow-1-svc-redis"

    def test_idempotent_when_branch_equals_team(self, monkeypatch):
        env = _FakeContainer(
            "oduflow-main-main-odoo",
            {
                "oduflow.managed": "true",
                "oduflow.team": "main",
                "oduflow.branch": "main",
            },
        )
        self._run(monkeypatch, [env], teams=("main",))
        assert env.renamed_to is None

    def test_idempotent_on_rerun(self, monkeypatch):
        env = _FakeContainer(
            "oduflow-1-main-odoo",
            {"oduflow.managed": "true", "oduflow.team": "1", "oduflow.branch": "main"},
        )
        svc = _FakeContainer(
            "oduflow-1-svc-redis",
            {
                "oduflow.managed": "true",
                "oduflow.team": "1",
                "oduflow.service": "redis",
            },
        )
        self._run(monkeypatch, [env, svc])

        assert env.renamed_to is None
        assert svc.renamed_to is None

    def test_unmanaged_and_foreign_containers_untouched(self, monkeypatch):
        foreign = _FakeContainer("someone-elses-app", {})
        other_team = _FakeContainer(
            "oduflow-main-odoo",
            {"oduflow.managed": "true", "oduflow.team": "2", "oduflow.branch": "main"},
        )
        self._run(monkeypatch, [foreign, other_team], teams=("1",))

        assert foreign.renamed_to is None
        assert other_team.renamed_to is None


class TestResourceLimitsMigration:
    @pytest.mark.parametrize(
        ("swap", "expected_memory", "expected_swap"),
        [
            (0, 2**31, 2**32),
            (None, 2**31, 2**32),
            (-1, 2**31, -1),
            (3 * 2**30, 2**31, 3 * 2**30),
            (2**30, 2**30, 2**30),
        ],
    )
    def test_service_memory_and_swap_updated_together(
        self, monkeypatch, swap, expected_memory, expected_swap
    ):
        from oduflow.migrations import _migrate_service_limits
        from oduflow.settings import TeamSettings

        service = MagicMock()
        service.attrs = {
            "HostConfig": {"Memory": 0, "MemorySwap": swap, "PidsLimit": None}
        }
        client = MagicMock()
        client.containers.list.return_value = [service]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        monkeypatch.setattr(
            "oduflow.docker_ops.stats.default_env_limits",
            lambda: {"mem_limit": 2**31, "pids_limit": 4096},
        )

        _migrate_service_limits(Settings(teams={"1": TeamSettings(team_id="1")}))

        assert client.containers.list.call_args.kwargs["all"] is True
        client.api._post_json.assert_called_once_with(
            client.api._url.return_value,
            data={
                "Memory": expected_memory,
                "MemorySwap": expected_swap,
                "PidsLimit": 4096,
            },
        )

    def test_partial_service_failure_retries_only_missing_limits(
        self, tmp_path, monkeypatch, caplog
    ):
        from oduflow.settings import TeamSettings

        settings = Settings(
            base_data_dir=str(tmp_path), teams={"1": TeamSettings(team_id="1")}
        )
        migration = next(m for m in MIGRATIONS if m.id == "0013-service-limits")
        previous = ["0012-env-mcp-token-registry"]
        (tmp_path / "migrations.json").write_text(json.dumps({"applied": previous}))
        failed, updated = MagicMock(), MagicMock()
        failed.name = "service-a"
        failed.attrs = {"HostConfig": {"PidsLimit": 123}}
        updated.attrs = {"HostConfig": {"Memory": 2**30}}
        client = MagicMock()
        client.containers.list.return_value = [failed, updated]
        client.api._raise_for_status.side_effect = [RuntimeError("409"), None, None]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)

        assert run_pending(settings, [migration]) == []
        assert _state(tmp_path) == previous
        assert "service-a" in caplog.text
        assert client.api._post_json.call_count == 2
        updated.attrs["HostConfig"]["PidsLimit"] = 4096

        assert run_pending(settings, [migration]) == [migration.id]
        assert _state(tmp_path) == [*previous, migration.id]
        assert client.api._post_json.call_count == 3
        assert set(client.api._post_json.call_args.kwargs["data"]) == {
            "Memory",
            "MemorySwap",
        }
        assert run_pending(settings, [migration]) == []
        assert client.containers.list.call_count == 2

    def test_limits_existing_services_without_overwriting_custom_memory(
        self, monkeypatch
    ):
        from unittest.mock import MagicMock

        from oduflow.migrations import _migrate_service_limits
        from oduflow.settings import TeamSettings

        service = MagicMock()
        service.attrs = {"HostConfig": {"Memory": 1000000000, "PidsLimit": -1}}
        client = MagicMock()
        client.containers.list.return_value = [service]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        _migrate_service_limits(Settings(teams={"1": TeamSettings(team_id="1")}))
        assert (
            "oduflow.service"
            in client.containers.list.call_args.kwargs["filters"]["label"]
        )
        assert client.api._post_json.call_args.kwargs["data"] == {"PidsLimit": 4096}
        client.api._raise_for_status.assert_called_once()

    def test_updates_env_containers_only(self, monkeypatch):
        from unittest.mock import MagicMock

        from oduflow.migrations import _migrate_env_resource_limits
        from oduflow.settings import TeamSettings

        env = MagicMock()
        env.labels = {
            "oduflow.managed": "true",
            "oduflow.team": "1",
            "oduflow.branch": "main",
        }
        svc = MagicMock()
        svc.labels = {
            "oduflow.managed": "true",
            "oduflow.team": "1",
            "oduflow.service": "redis",
        }
        client = MagicMock()
        client.containers.list.return_value = [env, svc]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        monkeypatch.setattr(
            "oduflow.docker_ops.stats.default_env_limits",
            lambda: {"mem_limit": 2**31, "pids_limit": 4096},
        )

        settings = Settings(teams={"1": TeamSettings(team_id="1")})
        _migrate_env_resource_limits(settings)

        client.api._url.assert_called_once_with("/containers/{0}/update", env.id)
        client.api._post_json.assert_called_once_with(
            client.api._url.return_value, data={"Memory": 2**31, "PidsLimit": 4096}
        )
        svc.update.assert_not_called()

    def test_update_failure_is_logged_not_fatal(self, monkeypatch):
        from unittest.mock import MagicMock

        from oduflow.migrations import _migrate_env_resource_limits
        from oduflow.settings import TeamSettings

        env = MagicMock()
        env.labels = {
            "oduflow.managed": "true",
            "oduflow.team": "1",
            "oduflow.branch": "main",
        }
        client = MagicMock()
        client.api._post_json.side_effect = RuntimeError("kernel says no")
        client.containers.list.return_value = [env]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)

        _migrate_env_resource_limits(Settings(teams={"1": TeamSettings(team_id="1")}))


class TestTraefikYmlConfigMigration:
    """Recreate Traefik when it still mounts the rejected ``.json`` config.

    ``_ensure_traefik`` never rewrites an existing container's args, so a
    stale container would keep serving with a dynamic config Traefik refuses
    to load. The migration removes it; system init recreates it.
    """

    _OLD = "--providers.file.filename=/etc/traefik/dynamic/oduflow.json"
    _NEW = "--providers.file.filename=/etc/traefik/dynamic/oduflow.yml"

    def _run(self, monkeypatch, container, routing_mode="traefik"):
        import docker as _docker
        from oduflow.migrations import _migrate_traefik_yml_config

        client = MagicMock()
        if container is None:
            client.containers.get.side_effect = _docker.errors.NotFound("nope")
        else:
            client.containers.get.return_value = container
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        settings = Settings(routing_mode=routing_mode)
        _migrate_traefik_yml_config(settings)
        return client

    def _container(self, cmd):
        container = MagicMock()
        container.attrs = {"Config": {"Cmd": cmd}}
        return container

    def test_stale_json_container_is_removed(self, monkeypatch):
        container = self._container(["traefik", self._OLD])

        self._run(monkeypatch, container)

        container.stop.assert_called_once()
        container.remove.assert_called_once()

    def test_already_migrated_container_is_left_alone(self, monkeypatch):
        container = self._container(["traefik", self._NEW])

        self._run(monkeypatch, container)

        container.stop.assert_not_called()
        container.remove.assert_not_called()

    def test_container_without_a_cmd_is_left_alone(self, monkeypatch):
        container = MagicMock()
        container.attrs = {}

        self._run(monkeypatch, container)

        container.remove.assert_not_called()

    def test_null_cmd_is_left_alone(self, monkeypatch):
        # Docker reports Cmd as null, not [], for some images.
        container = self._container(None)

        self._run(monkeypatch, container)

        container.remove.assert_not_called()

    def test_port_mode_skips_docker_entirely(self, monkeypatch):
        container = self._container(["traefik", self._OLD])

        client = self._run(monkeypatch, container, routing_mode="port")

        client.containers.get.assert_not_called()
        container.remove.assert_not_called()

    def test_absent_traefik_is_not_an_error(self, monkeypatch):
        self._run(monkeypatch, None)  # must not raise


class TestServicePresetsPermissions:
    def _settings(self, tmp_path):
        from oduflow.settings import TeamSettings

        team_dir = tmp_path / "team_1"
        os.makedirs(team_dir, exist_ok=True)
        team = TeamSettings(team_id="1", data_dir=str(team_dir))
        return Settings(base_data_dir=str(tmp_path), teams={"1": team}), team_dir

    def test_restricts_existing_presets_file(self, tmp_path):
        from oduflow.migrations import _migrate_service_presets_permissions

        settings, team_dir = self._settings(tmp_path)
        presets = team_dir / "service_presets.json"
        presets.write_text("{}")
        os.chmod(presets, 0o644)

        _migrate_service_presets_permissions(settings)
        assert oct(os.stat(presets).st_mode & 0o777) == "0o600"

        # Idempotent on rerun and with no file at all.
        _migrate_service_presets_permissions(settings)
        os.remove(presets)
        _migrate_service_presets_permissions(settings)

    def test_unchmodable_file_is_logged_not_fatal(self, tmp_path):
        """Permission hardening must not block startup: a file the server user
        cannot chmod (e.g. root-owned after a backup restore) is only warned
        about — this migration re-runs on every failed start otherwise."""
        from unittest.mock import patch

        from oduflow.migrations import _migrate_service_presets_permissions

        settings, team_dir = self._settings(tmp_path)
        presets = team_dir / "service_presets.json"
        presets.write_text("{}")

        with patch("os.chmod", side_effect=PermissionError("not the owner")):
            _migrate_service_presets_permissions(settings)


class TestTemplateMetadataPermissions:
    def test_restricts_metadata_including_nested_templates(self, tmp_path):
        from oduflow.migrations import _migrate_template_metadata_permissions
        from oduflow.settings import TeamSettings

        team_dir = tmp_path / "team_1"
        team = TeamSettings(team_id="1", data_dir=str(team_dir))
        settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
        for name in ("base", "customer/prod"):
            tpl_dir = team_dir / "templates" / name
            os.makedirs(tpl_dir, exist_ok=True)
            meta = tpl_dir / "metadata.json"
            meta.write_text("{}")
            os.chmod(meta, 0o644)

        _migrate_template_metadata_permissions(settings)

        for name in ("base", "customer/prod"):
            meta = team_dir / "templates" / name / "metadata.json"
            assert oct(os.stat(meta).st_mode & 0o777) == "0o600"

        # Idempotent on rerun and with no templates dir at all.
        _migrate_template_metadata_permissions(settings)
        empty = Settings(
            base_data_dir=str(tmp_path),
            teams={"2": TeamSettings(team_id="2", data_dir=str(tmp_path / "team_2"))},
        )
        _migrate_template_metadata_permissions(empty)


class TestBackfillServicePresetsMigration:
    def test_backfills_each_labelled_service(self, monkeypatch):
        from unittest.mock import patch

        from oduflow.migrations import _migrate_backfill_service_presets
        from oduflow.settings import TeamSettings

        svc = MagicMock()
        svc.labels = {
            "oduflow.managed": "true",
            "oduflow.team": "1",
            "oduflow.service": "redis",
        }
        unlabeled = MagicMock()
        unlabeled.labels = {}
        client = MagicMock()
        client.containers.list.return_value = [svc, unlabeled]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        team = TeamSettings(team_id="1")
        settings = Settings(teams={"1": team})

        with patch(
            "oduflow.docker_ops.service_ops.backfill_service_preset"
        ) as backfill:
            _migrate_backfill_service_presets(settings)

        # One call per service-labelled container; the unlabeled one is skipped.
        backfill.assert_called_once_with(settings, team, "redis", svc)
        filters = client.containers.list.call_args.kwargs["filters"]
        assert "oduflow.service" in filters["label"]


class TestSecretValueTypesMigration:
    def test_types_legacy_secrets_per_team_best_effort(self, tmp_path):
        from oduflow.migrations import _migrate_secret_value_types
        from oduflow.settings import TeamSettings

        teams = {}
        for team_id in ("1", "2", "3", "4"):
            team_dir = tmp_path / f"team_{team_id}"
            os.makedirs(team_dir)
            teams[team_id] = TeamSettings(team_id=team_id, data_dir=str(team_dir))
        settings = Settings(base_data_dir=str(tmp_path), teams=teams)
        legacy = {"version": 1, "secrets": {"cfg": {"value": '{"a": 1}'}}}
        (tmp_path / "team_1" / "secrets.json").write_text(json.dumps(legacy))
        # Unreadable stores are logged, not fatal; team 3 has no store at all.
        (tmp_path / "team_2" / "secrets.json").write_text("{broken")
        (tmp_path / "team_4" / "secrets.json").write_bytes(b"\xff\xfe{}")

        _migrate_secret_value_types(settings)

        data = json.loads((tmp_path / "team_1" / "secrets.json").read_text())
        assert data["secrets"]["cfg"] == {"value": '{"a": 1}', "value_type": "json"}
        assert (tmp_path / "team_2" / "secrets.json").read_text() == "{broken"
        assert not (tmp_path / "team_3" / "secrets.json").exists()
        assert (tmp_path / "team_4" / "secrets.json").read_bytes() == b"\xff\xfe{}"

    def test_run_pending_applies_it_to_an_upgraded_install(self, tmp_path):
        from oduflow.settings import TeamSettings

        team_dir = tmp_path / "team_1"
        os.makedirs(team_dir)
        settings = Settings(
            base_data_dir=str(tmp_path),
            teams={"1": TeamSettings(team_id="1", data_dir=str(team_dir))},
        )
        legacy = {"version": 1, "secrets": {"cfg": {"value": '{"a": 1}'}}}
        (team_dir / "secrets.json").write_text(json.dumps(legacy))
        previous = [mig.id for mig in MIGRATIONS if mig.id != "0010-secret-value-types"]
        (tmp_path / "migrations.json").write_text(json.dumps({"applied": previous}))

        assert run_pending(settings) == ["0010-secret-value-types"]
        data = json.loads((team_dir / "secrets.json").read_text())
        assert data["secrets"]["cfg"]["value_type"] == "json"
        assert set(_state(tmp_path)) == {mig.id for mig in MIGRATIONS}


class TestRegenerateOdooConfsMigration:
    @staticmethod
    def _container(name, **labels):
        container = MagicMock()
        container.name = name
        container.labels = {"oduflow.managed": "true", "oduflow.team": "1", **labels}
        return container

    def _run(self, monkeypatch, containers, reapply):
        from oduflow.migrations import _migrate_regenerate_odoo_confs
        from oduflow.settings import TeamSettings

        settings = Settings(teams={"1": TeamSettings(team_id="1")})
        client = MagicMock()
        client.containers.list.return_value = containers
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
        monkeypatch.setattr("oduflow.docker_ops.env_ops._reapply_odoo_conf", reapply)
        _migrate_regenerate_odoo_confs(settings)
        return settings

    def test_rewrites_env_and_production_confs_without_restarting(self, monkeypatch):
        from unittest.mock import call

        from oduflow.naming import get_resource_name

        prefix = Settings().prefix
        env = self._container(
            get_resource_name("feature/x", "odoo", prefix, "1"),
            **{"oduflow.branch": "feature/x"},
        )
        prod = self._container(
            "prod-erp", **{"oduflow.prod": "true", "oduflow.prod_name": "erp"}
        )
        service = self._container("svc-redis", **{"oduflow.service": "redis"})
        # Same branch label, but not the env's Odoo container.
        sidecar = self._container(
            get_resource_name("feature/x", "agent", prefix, "1"),
            **{"oduflow.branch": "feature/x"},
        )
        reapply = MagicMock(return_value=True)

        settings = self._run(monkeypatch, [env, prod, service, sidecar], reapply)

        team = settings.teams["1"]
        assert reapply.call_args_list == [
            call(settings, team, "feature/x", env),
            call(settings, team, "", prod),
        ]
        env.restart.assert_not_called()
        prod.restart.assert_not_called()

    def test_failure_is_logged_not_fatal(self, monkeypatch, caplog):
        first = self._container(
            "prod-a", **{"oduflow.prod": "true", "oduflow.prod_name": "a"}
        )
        second = self._container(
            "prod-b", **{"oduflow.prod": "true", "oduflow.prod_name": "b"}
        )
        reapply = MagicMock(side_effect=[RuntimeError("repo gone"), True])

        self._run(monkeypatch, [first, second], reapply)

        assert reapply.call_count == 2
        assert "Could not regenerate odoo.conf in prod-a" in caplog.text


class TestEnvMcpTokenRegistryMigration:
    def test_adopts_labelled_tokens_per_team(self, tmp_path, monkeypatch):
        from oduflow import env_tokens
        from oduflow.migrations import _migrate_env_mcp_token_registry
        from oduflow.settings import TeamSettings

        team = TeamSettings(team_id="1", data_dir=str(tmp_path / "team_1"))
        settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})

        env = MagicMock()
        env.labels = {
            "oduflow.branch": "feature/x",
            "oduflow.mcp_token": "label-token",
        }
        # Pre-token-feature environment: no label to adopt.
        legacy = MagicMock()
        legacy.labels = {"oduflow.branch": "old-env"}
        # Infra/service containers carry no branch label.
        infra = MagicMock()
        infra.labels = {"oduflow.service": "redis"}
        client = MagicMock()
        client.containers.list.return_value = [env, legacy, infra]
        monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)

        _migrate_env_mcp_token_registry(settings)

        assert env_tokens.get(team, "feature/x") == "label-token"
        assert env_tokens.get(team, "old-env") is None
        assert env_tokens.resolve_token(settings, "label-token") == ("1", "feature/x")

        # Idempotent: a rerun (or a later re-adoption attempt) never replaces
        # a token the registry already holds.
        env.labels["oduflow.mcp_token"] = "rotated-label"
        _migrate_env_mcp_token_registry(settings)
        assert env_tokens.get(team, "feature/x") == "label-token"

"""Production Stack contracts, using real registry writes and isolated runtime calls."""

from contextlib import ExitStack
from dataclasses import replace
from unittest.mock import patch

import pytest
from pydantic import ValidationError

from oduflow import production_registry, stack_production
from oduflow.docker_ops import production_ops
from oduflow.errors import BusyError, ConflictError
from oduflow.locking import LockManager, prod_lock_key
from oduflow.settings import Settings, TeamSettings
from oduflow.stack_loader import resolve_env_values
from oduflow.stack_models import Environment, Service, StackManifest, ValueFrom
from oduflow.stack_ops import _resource_hash, apply_stack, build_plan, stack_status
from oduflow.stack_production import runtime_drift as inspect_runtime


@pytest.fixture
def setup(tmp_path):
    team = TeamSettings(
        team_id="1", data_dir=str(tmp_path / "team"), hostname="ops.example.org"
    )
    settings = Settings(
        base_data_dir=str(tmp_path),
        teams={"1": team},
        routing_mode="traefik",
        prod_enabled=True,
    )
    manifest = StackManifest.model_validate(
        {
            "metadata": {"name": "control"},
            "spec": {
                "production": {
                    "name": "control",
                    "domain": "example.org",
                    "repoUrl": "https://github.com/acme/app.git",
                    "branch": "production",
                    "odooImage": "odoo:19.0",
                    "env": {"MODE": "production"},
                }
            },
        }
    )
    with ExitStack() as patches:
        patches.enter_context(patch("oduflow.stack_ops.git_ops.validate_repo_url"))
        patches.enter_context(
            patch("oduflow.extra_addons.list_extra_repos", return_value=[])
        )
        patches.enter_context(
            patch("oduflow.stack_ops.volume_ops.list_volumes", return_value=[])
        )
        patches.enter_context(
            patch("oduflow.stack_ops.service_ops.list_services", return_value=[])
        )
        patches.enter_context(
            patch("oduflow.stack_production.production_ops._assert_domain_free")
        )
        patches.enter_context(
            patch("oduflow.stack_production.runtime_drift", return_value=[])
        )
        yield settings, team, manifest, str(tmp_path / "stack.json")


def register(setup, *, owned=False, **changes):
    settings, team, manifest, _ = setup
    record = stack_production.desired_record(settings, team, manifest, None)
    if owned:
        record["meta"] = {
            "unrelated": "retained",
            "stack": {
                "name": manifest.metadata.name,
                "resource": "production",
                "template": None,
                "appliedHash": stack_production.spec_hash(manifest),
            },
        }
    record.update(changes)
    return production_registry.create_production(team, "control", record)


def test_production_schema_allows_at_most_one_target(setup):
    _, _, manifest, _ = setup
    raw = manifest.model_dump()
    raw["spec"]["production"] = None
    with pytest.raises(ValidationError, match="at least one resource"):
        StackManifest.model_validate(raw)
    raw["spec"]["volumes"] = {"data": {}}
    assert StackManifest.model_validate(raw).spec.production is None
    raw["spec"]["production"] = manifest.spec.production.model_dump()
    raw["spec"]["environment"] = {
        "name": "dev",
        "repo_url": "https://github.com/acme/app",
        "branch": "main",
        "odoo_image": "odoo:19",
    }
    with pytest.raises(ValidationError, match="at most one"):
        StackManifest.model_validate(raw)


@pytest.mark.parametrize(
    "field,value",
    [
        ("domain", "https://example.org"),
        ("name", "../../other"),
        ("odooConf", {"db_password": "secret"}),
        ("odooConf", {"workers": "2\ndb_host = evil"}),
        ("odooConf", {"workers": "0"}),
        ("odooConf", {"gevent_port": "9000"}),
        ("odooConf", {"admin_passwd": "admin"}),
        ("odooConf", {"admin_passwd": "short"}),
        # Odoo reads anything but True/true/False/false as a truthy string.
        ("odooConf", {"list_db": "0"}),
        ("serverMode", "threaded"),
        ("env", {"SELF": {"productionField": "url"}}),
        ("env", {"DB": {"database": "x", "databaseField": "url"}}),
    ],
)
def test_invalid_production_fields_are_rejected(setup, field, value):
    raw = setup[2].model_dump(by_alias=True)
    raw["spec"]["production"][field] = value
    with pytest.raises(ValidationError):
        StackManifest.model_validate(raw)


def test_production_cannot_use_development_token_reference(setup):
    raw = setup[2].model_dump(by_alias=True)
    raw["spec"]["services"] = {
        "consumer": {
            "image": "app:1",
            "port": 8080,
            "env": {"TOKEN": {"environmentField": "token"}},
        }
    }
    with pytest.raises(ValidationError, match="environmentField requires"):
        StackManifest.model_validate(raw)


def test_production_disabled_refuses_all_mutation(setup):
    settings, team, manifest, path = setup
    settings = replace(settings, prod_enabled=False)
    with patch("oduflow.stack_production.production_ops.create_production") as create:
        with pytest.raises(ConflictError, match="production.enabled"):
            apply_stack(settings, team, manifest, path)
        create.assert_not_called()


def test_unowned_production_requires_explicit_adoption(setup):
    register(setup)
    assert build_plan(*setup).has_conflicts


def test_adopt_existing_does_not_create_when_registry_missing(setup):
    setup[2].spec.production.adopt_existing = True
    assert build_plan(*setup).has_conflicts


@pytest.mark.parametrize(
    "changes",
    [
        {"domain": "other.example.org"},
        {"env_vars": {"MODE": "wrong"}},
        {"auto_update": True},
        {"odoo_conf": {"workers": "3"}},
        {"meta": {"stack": {"name": "another", "resource": "production"}}},
        {"deploy_in_progress": True},
        {"unhealthy": True},
    ],
)
def test_adoption_refuses_drift_and_foreign_ownership(setup, changes):
    register(setup, **changes)
    setup[2].spec.production.adopt_existing = True
    with pytest.raises(ConflictError):
        apply_stack(*setup)
    assert (
        not production_registry.get_production(setup[1], "control")
        .get("meta", {})
        .get("stack", {})
        .get("appliedHash")
    )


@pytest.mark.parametrize(
    "drift",
    [
        ["container missing"],
        ["container stopped"],
        ["container ownership"],
        ["container env"],
    ],
)
def test_adoption_checks_runtime_not_just_registry(setup, drift):
    register(setup)
    setup[2].spec.production.adopt_existing = True
    with patch("oduflow.stack_production.runtime_drift", return_value=drift):
        assert build_plan(*setup).has_conflicts


def test_adoption_and_reapply_preserve_runtime_and_metadata(setup):
    register(setup, meta={"unrelated": "kept"})
    settings, team, manifest, path = setup
    manifest.spec.production.adopt_existing = True
    with (
        patch(
            "oduflow.stack_production.production_ops.reconfigure_production"
        ) as update,
        patch("oduflow.stack_ops.env_ops.create_environment") as dev,
    ):
        assert apply_stack(*setup).actions[0].operation == "adopt"
        assert not apply_stack(*setup).actions
        manifest.spec.production.adopt_existing = False
        assert not build_plan(*setup).actions
        update.assert_not_called()
        dev.assert_not_called()
    assert (
        production_registry.get_production(team, "control")["meta"]["unrelated"]
        == "kept"
    )
    status = stack_status(*setup)
    assert status["inSync"]
    assert status["state"]["resources"]["production"] == "control"
    assert "environment" not in status["state"]["resources"]


def test_creation_uses_production_lifecycle_and_reapply_is_noop(setup):
    settings, team, manifest, _ = setup

    def create(_settings, _team, name, **kwargs):
        metadata = kwargs.pop("stack_metadata")
        kwargs.pop("template_name")
        return production_registry.create_production(
            team, name, {**kwargs, "meta": {"stack": metadata}}
        )

    with (
        patch(
            "oduflow.stack_production.production_ops.create_production",
            side_effect=create,
        ) as production,
        patch("oduflow.stack_ops.env_ops.create_environment") as dev,
        patch("oduflow.stack_production.get_client"),
        patch(
            "oduflow.stack_production.production_ops.wait_production_healthy",
            return_value=True,
        ),
    ):
        assert apply_stack(*setup).actions[0].operation == "create"
        assert not apply_stack(*setup).actions
        assert production.call_count == 1
        dev.assert_not_called()


def test_failed_reconfiguration_leaves_pending_state_and_retries(setup):
    register(setup, owned=True)
    settings, team, manifest, _ = setup
    manifest.spec.production.env = {"MODE": "updated"}

    def fail(_settings, _team, name, **kwargs):
        kwargs.pop("force_recreate")
        production_registry.update_production(team, name, kwargs)
        raise RuntimeError("container create failed")

    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production",
        side_effect=fail,
    ):
        with pytest.raises(RuntimeError, match="container create failed"):
            apply_stack(*setup)
    record = production_registry.get_production(team, "control")
    assert record["env_vars"] == {"MODE": "updated"}
    assert record["meta"]["stack"]["appliedHash"] == ""
    assert build_plan(*setup).has_changes
    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production",
        return_value={"healthy": True},
    ) as retry:
        apply_stack(*setup)
        retry.assert_called_once()
    assert not build_plan(*setup).actions


def test_server_mode_change_reconfigures_production(setup):
    register(setup, owned=True)
    setup[2].spec.production.server_mode = "gevent"
    plan = build_plan(*setup)
    assert "server_mode" in plan.actions[0].detail
    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production",
        return_value={"healthy": True},
    ) as reconfigure:
        apply_stack(*setup)
    assert reconfigure.call_args.kwargs["server_mode"] == "gevent"
    assert reconfigure.call_args.kwargs["force_recreate"] is True


def test_record_without_server_mode_is_not_drift(setup):
    # Records created before server_mode existed carry no key and read as
    # "workers"; a default manifest must not plan a perpetual update.
    import json

    register(setup, owned=True)
    path = production_registry.registry_path(setup[1])
    with open(path) as f:
        state = json.load(f)
    del state["productions"]["control"]["server_mode"]
    with open(path, "w") as f:
        json.dump(state, f)
    assert "server_mode" not in production_registry.get_production(setup[1], "control")
    assert not build_plan(*setup).actions


def test_auto_update_toggle_does_not_restart_production(setup):
    register(setup, owned=True)
    setup[2].spec.production.auto_update = True
    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production"
    ) as reconfigure:
        apply_stack(*setup)
        reconfigure.assert_not_called()
    assert (
        production_registry.get_production(setup[1], "control")["auto_update"] is True
    )
    assert not build_plan(*setup).actions


def test_failed_health_does_not_mark_success(setup):
    register(setup, owned=True)
    setup[2].spec.production.odoo_image = "odoo:19.1"
    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production",
        return_value={"healthy": False},
    ):
        with pytest.raises(ConflictError, match="healthy"):
            apply_stack(*setup)
    assert (
        production_registry.get_production(setup[1], "control")["meta"]["stack"][
            "appliedHash"
        ]
        == ""
    )


def test_source_change_requires_explicit_deploy_workflow(setup):
    register(setup, owned=True)
    setup[2].spec.production.branch = "another"
    assert build_plan(*setup).has_conflicts


def test_production_lock_conflict_releases_team_lock(setup):
    settings, team, manifest, _ = setup
    locks = LockManager()
    key = prod_lock_key(team.team_id, "control")
    locks.acquire_env(key, operation="deploy")
    with pytest.raises(BusyError):
        apply_stack(*setup, lock_manager=locks)
    locks.acquire_team(team.team_id)
    locks.release_team(team.team_id)
    locks.release_env(key)


def test_production_references_use_registry_identity(setup):
    register(setup)
    settings, team, _, _ = setup
    values = {
        key: ValueFrom(productionField=key)
        for key in ["url", "containerName", "database"]
    }
    assert resolve_env_values(
        values,
        settings=settings,
        team=team,
        production_name="control",
        production_domain="example.org",
    ) == {
        "url": "https://example.org",
        "containerName": "oduflow-1-prod-control-odoo",
        "database": "oduflow_1_prod-control",
    }


def test_configuration_replacement_removes_omitted_overrides(setup):
    register(setup, owned=True, odoo_conf={"workers": "4", "limit_time_real": "90"})
    setup[2].spec.production.odoo_conf = {"workers": "2"}
    with (
        patch(
            "oduflow.stack_production.production_ops.set_production_odoo_conf"
        ) as conf,
        patch(
            "oduflow.stack_production.production_ops.reconfigure_production",
            return_value={"healthy": True},
        ),
        patch("oduflow.stack_production.get_client"),
        patch(
            "oduflow.stack_production.production_ops.wait_production_healthy",
            return_value=True,
        ),
    ):
        apply_stack(*setup)
    assert conf.call_args.kwargs == {
        "set_options": {"workers": "2"},
        "replace": True,
        "restart": False,
    }


def test_missing_secret_fails_before_production_creation(setup):
    setup[2].spec.production.env = {"API_TOKEN": "secret:does-not-exist"}
    with patch("oduflow.stack_production.production_ops.create_production") as create:
        with pytest.raises(Exception, match="does-not-exist"):
            apply_stack(*setup)
        create.assert_not_called()


def test_production_field_is_deferred_until_creation(setup):
    settings, team, manifest, _ = setup
    manifest.spec.services["consumer"] = Service(
        image="app:1", port=8080, env={"ORIGIN": ValueFrom(productionField="url")}
    )
    actions = build_plan(*setup).actions
    assert [(a.operation, a.resource) for a in actions] == [
        ("create", "production"),
        ("create", "services.consumer"),
    ]


def test_service_references_order_production_stack_services(setup):
    from oduflow.stack_models import Service

    settings, team, manifest, _ = setup
    manifest.spec.services["gateway"] = Service(
        image="gateway:1",
        port=8080,
        env={
            "ODOO_HOST": ValueFrom(productionField="containerName"),
            "CACHE_URL": ValueFrom(
                service="cache",
                serviceField="containerName",
                format="redis://{value}:6379",
            ),
        },
    )
    manifest.spec.services["cache"] = Service(image="redis:7", port=6379)

    def create(_settings, _team, name, **kwargs):
        metadata = kwargs.pop("stack_metadata")
        kwargs.pop("template_name")
        return production_registry.create_production(
            team, name, {**kwargs, "meta": {"stack": metadata}}
        )

    created = []
    with (
        patch(
            "oduflow.stack_production.production_ops.create_production",
            side_effect=create,
        ),
        patch("oduflow.stack_production.get_client"),
        patch(
            "oduflow.stack_production.production_ops.wait_production_healthy",
            return_value=True,
        ),
        patch(
            "oduflow.stack_ops.service_ops.create_service",
            side_effect=lambda _s, _t, name, **kwargs: created.append(
                (name, kwargs["env_vars"])
            ),
        ),
    ):
        actions = apply_stack(*setup).actions

    assert [(a.operation, a.resource) for a in actions] == [
        ("create", "production"),
        ("create", "services.cache"),
        ("create", "services.gateway"),
    ]
    assert created == [
        ("cache", None),
        (
            "gateway",
            {
                "ODOO_HOST": "oduflow-1-prod-control-odoo",
                "CACHE_URL": "redis://oduflow-1-svc-cache:6379",
            },
        ),
    ]


def test_runtime_inspection_detects_effective_drift(setup):
    # Exercise the actual inspector, rather than the orchestration fixture's stub.
    from unittest.mock import Mock

    settings, team, _, _ = setup
    record = register(setup)
    labels = {
        settings.managed_label: "true",
        settings.team_label: "1",
        "oduflow.prod": "true",
        "oduflow.prod_name": "control",
        settings.repo_label: record["repo_url"],
        "oduflow.domain": "example.org",
        "oduflow.git_branch": "production",
        "oduflow.env_vars": '{"MODE":"production"}',
        "oduflow.server_mode": "workers",
        **production_ops.prod_routing_labels(settings, team, "control", record),
    }
    container = Mock(
        status="running",
        attrs={
            "Config": {
                "Image": "odoo:19.0",
                "Labels": labels,
                "Env": ["MODE=production", "HOST=oduflow-prod-db"],
            }
        },
    )
    with (
        patch("oduflow.stack_production.get_client"),
        patch(
            "oduflow.stack_production.production_ops._get_container",
            return_value=container,
        ),
    ):
        assert inspect_runtime(settings, team, record) == []
        # A container created before the bus route existed must be recreated.
        bus_rule = "traefik.http.routers.oduflow-1-prod-control_bus.rule"
        saved_bus_rule = labels.pop(bus_rule)
        assert inspect_runtime(settings, team, record) == ["container route"]
        labels[bus_rule] = saved_bus_rule
        container.attrs["Config"]["Env"] = ["MODE=wrong", "HOST=oduflow-db"]
        assert inspect_runtime(settings, team, record) == [
            "container database host",
            "container env",
        ]
        labels[settings.team_label] = "another"
        assert inspect_runtime(settings, team, record) == ["container ownership"]


def test_odoo_conf_keys_follow_odoo_case_normalization(setup):
    raw = setup[2].model_dump(by_alias=True)
    raw["spec"]["production"]["odooConf"] = {"Workers": "2"}
    assert StackManifest.model_validate(raw).spec.production.odoo_conf == {
        "workers": "2"
    }
    raw["spec"]["production"]["odooConf"] = {"DB_HOST": "wrong"}
    with pytest.raises(ValidationError, match="reserved"):
        StackManifest.model_validate(raw)
    raw["spec"]["production"]["odooConf"] = {"workers": "2", "Workers": "3"}
    with pytest.raises(ValidationError, match="Duplicate"):
        StackManifest.model_validate(raw)


def test_enabling_the_database_manager_needs_a_master_password(setup, tmp_path):
    # The pair rule lands at plan time, where the team's base conf chain is
    # readable: the password may legitimately live there instead.
    setup[2].spec.production.odoo_conf = {"list_db": "True"}
    plan = build_plan(*setup)
    assert plan.has_conflicts
    assert any("admin_passwd" in str(action) for action in plan.actions)

    setup[2].spec.production.odoo_conf = {
        "list_db": "True",
        "admin_passwd": "correct-horse-battery",
    }
    assert not build_plan(*setup).has_conflicts


def test_default_server_mode_keeps_pre_existing_spec_hash(setup):
    # Manifests applied before serverMode existed must keep their
    # appliedHash, or every Stack production would be recreated on upgrade.
    import hashlib
    import json

    manifest = setup[2]
    legacy = manifest.spec.production.model_dump(
        mode="json", by_alias=True, exclude={"adopt_existing", "server_mode"}
    )
    legacy["extraRepositories"] = {}
    expected = hashlib.sha256(json.dumps(legacy, sort_keys=True).encode()).hexdigest()
    assert stack_production.spec_hash(manifest) == expected
    manifest.spec.production.server_mode = "gevent"
    assert stack_production.spec_hash(manifest) != expected


def test_adoption_recreates_container_with_outdated_routing(setup):
    register(setup)
    setup[2].spec.production.adopt_existing = True
    with patch(
        "oduflow.stack_production.runtime_drift", return_value=["container route"]
    ):
        plan = build_plan(*setup)
        assert not plan.has_conflicts
        assert plan.actions[0].operation == "adopt"
        assert "container route" in plan.actions[0].detail
        with patch(
            "oduflow.stack_production.production_ops.reconfigure_production",
            return_value={"healthy": True},
        ) as reconfigure:
            apply_stack(*setup)
    settings, team = setup[0], setup[1]
    reconfigure.assert_called_once_with(settings, team, "control")
    stack = production_registry.get_production(team, "control")["meta"]["stack"]
    assert stack["appliedHash"] == stack_production.spec_hash(setup[2])


def test_legacy_record_without_server_mode_is_not_reconfigured(setup):
    # apply must judge server_mode like plan does: a missing key is "workers".
    import json

    register(setup, owned=True)
    path = production_registry.registry_path(setup[1])
    with open(path) as f:
        state = json.load(f)
    del state["productions"]["control"]["server_mode"]
    with open(path, "w") as f:
        json.dump(state, f)
    setup[2].spec.production.auto_update = True
    with patch(
        "oduflow.stack_production.production_ops.reconfigure_production"
    ) as reconfigure:
        apply_stack(*setup)
    reconfigure.assert_not_called()


class _ReachedContainer(Exception):
    """The real reconfigure got past its env_vars check to the container."""


def test_layout_env_var_refuses_stack_creation(setup):
    settings, team, manifest, path = setup
    team = replace(team, production_token="p" * 40)
    settings = replace(settings, teams={"1": team})
    manifest.spec.production.env = {"PYTHONUSERBASE": "/tmp/empty"}
    with (
        patch("oduflow.stack_production.production_ops.get_client"),
        patch("oduflow.stack_production.production_ops.ensure_prod_infra") as provision,
    ):
        with pytest.raises(ValueError, match="Cannot set PYTHONUSERBASE"):
            apply_stack(settings, team, manifest, path)
    provision.assert_not_called()
    assert production_registry.list_productions(team) == {}


def test_changed_env_with_layout_var_refuses_stack_update(setup):
    register(setup, owned=True)
    settings, team, manifest, _ = setup
    manifest.spec.production.env = {"MODE": "production", "HOME": "/srv/odoo"}
    with (
        patch("oduflow.stack_production.production_ops.get_client"),
        patch(
            "oduflow.stack_production.production_ops._get_container",
            side_effect=_ReachedContainer,
        ),
    ):
        with pytest.raises(ValueError, match="Cannot set HOME"):
            apply_stack(*setup)
    record = production_registry.get_production(team, "control")
    assert record["env_vars"] == {"MODE": "production"}


def test_stored_layout_var_does_not_block_stack_update(setup):
    # Recorded before the check existed: re-applying the same env with another
    # change reaches the container instead of being refused.
    settings, team, manifest, _ = setup
    manifest.spec.production.env = {"PYTHONUSERBASE": "/opt/pyuser"}
    register(setup, owned=True)
    manifest.spec.production.server_mode = "gevent"
    with (
        patch("oduflow.stack_production.production_ops.get_client"),
        patch(
            "oduflow.stack_production.production_ops._get_container",
            side_effect=_ReachedContainer,
        ),
    ):
        with pytest.raises(_ReachedContainer):
            apply_stack(*setup)


@pytest.mark.parametrize("target_kind", ["production", "environment"])
def test_add_odoo_to_service_stack(setup, tmp_path, target_kind):
    settings, team, original, path = setup
    manifest = StackManifest.model_validate(
        {
            "metadata": {"name": "multica"},
            "spec": {
                "services": {
                    "web": {"image": "example/web:1", "port": 3000},
                    "api": {
                        "image": "example/api:1",
                        "port": 8080,
                        "volumes": [{"source": "attachments", "target": "/data"}],
                        "env": {
                            "DATABASE_URL": {"database": "app", "databaseField": "url"}
                        },
                    },
                },
                "volumes": {"attachments": {}},
                "databases": {"app": {"cluster": "prod"}},
                "files": [
                    {"volume": "attachments", "path": "config", "source": "config"}
                ],
            },
        }
    )
    (tmp_path / "config").write_text("enabled", encoding="utf-8")
    args = settings, team, manifest, path
    with (
        patch("oduflow.stack_ops.service_database_ops.list_databases", return_value=[]),
        patch("oduflow.stack_ops.service_database_ops.create_database") as create_db,
        patch(
            "oduflow.stack_ops.service_database_ops.get_database",
            return_value={"url": "pg-url", "status": "ready"},
        ),
        patch("oduflow.stack_ops.volume_ops.create_volume"),
        patch("oduflow.stack_ops.volume_file_ops.write_file_in_volume"),
        patch("oduflow.stack_ops.service_ops.create_service") as create_service,
        patch("oduflow.stack_production.plan_production") as plan_prod,
        patch("oduflow.stack_ops.env_ops.list_environments") as list_envs,
    ):
        plan = apply_stack(*args)
        assert [item.resource for item in plan.actions] == [
            "volumes.attachments",
            "databases.app",
            "files.attachments:config",
            "services.web",
            "services.api",
        ]
        plan_prod.assert_not_called()
        list_envs.assert_not_called()
        assert create_db.call_args.kwargs["cluster"] == "prod"
        assert create_service.call_args.kwargs["env_vars"] == {"DATABASE_URL": "pg-url"}

    def owned(name, resource, spec, **fields):
        return {
            "name": name,
            "stack": "multica",
            "stack_resource": resource,
            "stack_spec_hash": _resource_hash(spec),
            **fields,
        }

    volume = owned(
        "attachments", "volumes.attachments", manifest.spec.volumes["attachments"]
    )
    database = owned(
        "app",
        "databases.app",
        manifest.spec.databases["app"],
        status="ready",
        cluster="prod",
        url="pg-url",
    )
    services = [
        owned(
            name,
            f"services.{name}",
            svc,
            status="running",
            port=svc.port,
            hostname=f"{name}.{team.hostname}",
            image=svc.image,
        )
        for name, svc in manifest.spec.services.items()
    ]
    services[1].update(
        env_vars={"DATABASE_URL": "pg-url"},
        volumes=[{"volume": "attachments", "mount_path": "/data", "mode": "rw"}],
    )
    with (
        patch("oduflow.stack_ops.volume_ops.list_volumes", return_value=[volume]),
        patch(
            "oduflow.stack_ops.service_database_ops.list_databases",
            return_value=[database],
        ),
        patch(
            "oduflow.stack_ops.service_database_ops.get_database",
            return_value={"url": "pg-url", "status": "ready"},
        ),
        patch(
            "oduflow.stack_ops.volume_file_ops.read_file_in_volume",
            return_value={"output": "enabled"},
        ),
        patch("oduflow.stack_ops.service_ops.list_services", return_value=services),
        patch("oduflow.stack_ops.env_ops.list_environments", return_value=[]),
        patch("oduflow.stack_ops.env_ops.create_environment") as create_env,
        patch("oduflow.stack_ops.get_client"),
        patch("oduflow.stack_ops.env_ops.assert_environment_storage_free"),
        patch("oduflow.stack_production.apply_production") as apply_prod,
        patch("oduflow.stack_ops.service_ops.restart_service") as restart,
    ):
        assert apply_stack(*args).actions == ()
        status = stack_status(*args)
        assert status["inSync"]
        assert {"production", "environment"}.isdisjoint(status["state"]["resources"])
        # A service stopped by hand is drift the plan carries and apply fixes.
        services[1]["status"] = "exited"
        status = stack_status(*args)
        assert not status["inSync"]
        assert status["plan"] == [
            {"operation": "start", "resource": "services.api", "detail": "exited"}
        ]
        apply_stack(*args)
        restart.assert_called_once_with(settings, team, "api")
        services[1]["status"] = "running"

        if target_kind == "production":
            manifest.spec.production = original.spec.production
        else:
            manifest.spec.environment = Environment(
                name="dev",
                branch="main",
                repo_url="https://github.com/acme/app",
                odoo_image="odoo:19",
            )
        plan = apply_stack(*args)
        assert [(item.operation, item.resource) for item in plan.actions] == [
            ("create", target_kind)
        ]
        assert create_env.call_count == int(target_kind == "environment")
        assert apply_prod.call_count == int(target_kind == "production")


def test_domain_change_updates_url_consumer_in_same_apply(setup):

    settings, team, manifest, _ = setup
    register(setup, owned=True)
    service = Service(
        image="example/api",
        port=8080,
        env={"ODOO_URL": ValueFrom(productionField="url")},
    )
    manifest.spec.services["api"] = service
    old_url = resolve_env_values(
        service.env,
        settings=settings,
        team=team,
        production_name="control",
        production_domain=manifest.spec.production.domain,
    )
    manifest.spec.production.domain = "new.example.org"
    actual = {
        "name": "api",
        "image": service.image,
        "port": 8080,
        "hostname": f"api.{team.hostname}",
        "status": "running",
        "stack": "control",
        "stack_resource": "services.api",
        "stack_spec_hash": _resource_hash(service),
        "env_vars": old_url,
    }

    def reconfigure(settings, team, name, *, domain, **kwargs):
        production_registry.update_production(team, name, {"domain": domain})
        return {"healthy": True}

    with (
        patch("oduflow.stack_ops.service_ops.list_services", return_value=[actual]),
        patch(
            "oduflow.stack_production.production_ops.reconfigure_production",
            side_effect=reconfigure,
        ),
        patch("oduflow.stack_ops.service_ops.update_service") as update,
    ):
        plan = apply_stack(*setup)
        assert [item.resource for item in plan.actions] == [
            "production",
            "services.api",
        ]
        actual["env_vars"] = update.call_args.kwargs["env_override"]
        assert actual["env_vars"]["ODOO_URL"].endswith("://new.example.org")
        assert not build_plan(*setup).actions

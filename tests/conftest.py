"""Shared fixtures for integration tests."""

from __future__ import annotations

import atexit
import hashlib
import os
import time
from contextlib import closing

import pytest

from oduflow import service_database_credentials
from oduflow.docker_ops import env_ops, service_database_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import ExternalCommandError
from oduflow.naming import get_resource_name
from oduflow.settings import Settings, TeamSettings

_TEST_PREFIX = "oduflowtest-"
_TEST_NETWORK = "oduflowtest-net"
_TEST_DB_CONTAINER = "oduflowtest-db"
_TEST_DB_VOLUME = "oduflowtest-db-data"
_TEST_TRAEFIK_CONTAINER = "oduflowtest-traefik"
_TEST_TRAEFIK_ACME_VOLUME = "oduflowtest-traefik-acme"
_TEST_PROD_DB_CONTAINER = "oduflowtest-prod-db"
_TEST_PROD_DB_VOLUME = "oduflowtest-prod-db-data"


@pytest.fixture(autouse=True)
def _no_new_live_volumes(request):
    """An image VOLUME gets no Oduflow labels. Check the serial test's delta."""
    if not any(
        request.node.get_closest_marker(m) for m in ("integration", "heavyweight")
    ):
        yield
        return
    with closing(get_client()) as client:

        def names():
            return {v["Name"] for v in client.api.volumes()["Volumes"] or []}

        before = names()
        yield
        assert not (remaining := names() - before), (
            f"Docker volumes survived teardown: {sorted(remaining)}"
        )


@pytest.fixture(autouse=True)
def _no_env_secret_overrides(monkeypatch):
    """Secrets set in the shell running pytest (a Docker deployment sets
    ODUFLOW_TEAM_1_UI_PASSWORD, ...) must not replace the files tests write."""
    for name in list(os.environ):
        if name.startswith("ODUFLOW_TEAM_") or name in (
            "ODUFLOW_ADMIN_PASSWORD",
            "ODUFLOW_BACKUP_ACCESS_KEY",
            "ODUFLOW_BACKUP_SECRET_KEY",
        ):
            monkeypatch.delenv(name)


@pytest.fixture(autouse=True)
def _server_lock_per_test(monkeypatch):
    """A test that starts the server must not leave its lock to the next one."""
    from oduflow import instance_lock, server

    monkeypatch.setattr(server._locks, "lock_dir", None)

    monkeypatch.setattr(instance_lock, "_fd", None)
    yield
    if instance_lock._fd is not None:
        os.close(instance_lock._fd)


# The release fake PostgreSQL clusters answer to: the default image's.
FAKE_SERVER_VERSION_NUM = 160004
# The real questions, for the tests that are about them. Taken here, where no
# fixture has replaced them yet.
_REAL_SERVER_VERSION_NUM = system_ops._server_version_num
_REAL_ENABLED_EVENT_TRIGGERS = system_ops.enabled_event_triggers


@pytest.fixture(autouse=True)
def _fake_clusters_are_plain_postgres_16(monkeypatch, request):
    """Two questions the superuser asks a cluster before it acts inside a
    tenant's database, answered here for every fake cluster at once:

    - its release (``SHOW server_version_num``, once per container), to learn
      whether event triggers can be switched off for the session: PostgreSQL
      16;
    - the database's enabled event triggers, before DDL: none.

    So tests about something else see only the statements they are about,
    and their fakes need not know either question. The tests of the
    questions themselves ask for ``real_cluster_questions``. Tests against
    live Docker ask the real cluster.
    """
    system_ops._SERVER_VERSIONS.clear()
    if any(
        request.node.get_closest_marker(name) for name in ("integration", "heavyweight")
    ):
        return
    monkeypatch.setattr(
        system_ops,
        "_server_version_num",
        lambda settings, container: FAKE_SERVER_VERSION_NUM,
    )
    monkeypatch.setattr(
        system_ops, "enabled_event_triggers", lambda *args, **kwargs: []
    )


@pytest.fixture
def real_cluster_questions(monkeypatch):
    """Both questions are put to the test's own fake cluster again."""
    system_ops._SERVER_VERSIONS.clear()
    monkeypatch.setattr(system_ops, "_server_version_num", _REAL_SERVER_VERSION_NUM)
    monkeypatch.setattr(
        system_ops, "enabled_event_triggers", _REAL_ENABLED_EVENT_TRIGGERS
    )


def _test_settings(tmp_dir: str) -> tuple[Settings, TeamSettings]:
    """Settings whose Docker resources cannot reach a developer's own server.

    init_system/destroy_system act on every name below and sweep containers
    and networks by ``managed_label`` (destroy removes the Traefik and
    production PostgreSQL containers and volumes; init stops every running
    production container while production hosting is disabled). Each one
    carries the per-run suffix; test_conftest_isolation.py fails when a new
    resource-name setting is added without one.
    """
    suffix = hashlib.sha1(tmp_dir.encode("utf-8")).hexdigest()[:10]
    team = TeamSettings(
        team_id="1",
        data_dir=tmp_dir,
        port_registry_path=os.path.join(tmp_dir, "ports.json"),
        port_range_start=51000,
        port_range_end=51100,
    )
    settings = Settings(
        routing_mode="port",
        disable_telemetry=True,
        etc_dir=tmp_dir,
        db_user="odoo",
        db_password="odoo",
        prefix=f"{_TEST_PREFIX}{suffix}-",
        shared_network=f"{_TEST_NETWORK}-{suffix}",
        shared_db_container=f"{_TEST_DB_CONTAINER}-{suffix}",
        shared_db_volume=f"{_TEST_DB_VOLUME}-{suffix}",
        traefik_container=f"{_TEST_TRAEFIK_CONTAINER}-{suffix}",
        traefik_acme_volume=f"{_TEST_TRAEFIK_ACME_VOLUME}-{suffix}",
        prod_db_container=f"{_TEST_PROD_DB_CONTAINER}-{suffix}",
        prod_db_volume=f"{_TEST_PROD_DB_VOLUME}-{suffix}",
        managed_label=f"{_TEST_PREFIX}{suffix}.managed",
        # Generated sync cron jobs `docker exec` into this container: never the
        # developer's own Oduflow.
        template_cron_container=f"{_TEST_PREFIX}{suffix}-cron",
        base_data_dir=tmp_dir,
        teams={"1": team},
    )
    return settings, team


def _cleanup_test_resources(settings: Settings, team: TeamSettings) -> None:
    """Remove all test containers and system resources."""
    for env in env_ops.list_environments(settings, team):
        env_ops.delete_environment(settings, team, env["env_name"])
    system_ops.destroy_system(settings)
    client = get_client()
    filters = {"label": f"{settings.managed_label}=true"}
    remaining = [
        resource.name
        for group in (
            client.containers.list(all=True, filters=filters),
            client.volumes.list(filters=filters),
            client.networks.list(filters=filters),
        )
        for resource in group
    ]
    assert not remaining, f"Docker resources survived teardown: {remaining}"


def _create_main_environment(settings: Settings, team: TeamSettings) -> None:
    for attempt in range(3):
        system_ops.init_system(settings)
        try:
            env_ops.create_environment(
                settings,
                team,
                branch="main",
                repo_url="https://github.com/oduist/oduflow_test.git",
                odoo_image="odoo:19.0",
                env_name="19.0",
            )
            return
        except ExternalCommandError as exc:
            if "database system is shutting down" not in str(exc) or attempt == 2:
                raise
            _cleanup_test_resources(settings, team)
            time.sleep(2)


def _wait_for_odoo_container_running(
    settings: Settings, team: TeamSettings, env_name: str, timeout: int = 60
) -> None:
    client = get_client()
    container_name = get_resource_name(env_name, "odoo", settings.prefix, team.team_id)
    deadline = time.monotonic() + timeout
    last_status = "unknown"
    while time.monotonic() < deadline:
        container = client.containers.get(container_name)
        container.reload()
        last_status = container.status
        if last_status == "running":
            return
        time.sleep(1)
    raise TimeoutError(f"{container_name} did not become running: {last_status}")


def _scenario(request: pytest.FixtureRequest) -> dict:
    callspec = getattr(request.node, "callspec", None)
    if callspec is None:
        return {}
    return callspec.params.get("scenario", {})


def _needs_system(scenario: dict) -> bool:
    return (
        scenario.get("needs_env", False)
        or scenario.get("tool")
        in {"create_environment", "delete_environment", "create_service_database"}
        or scenario.get("cli") == "destroy"
    )


def _needs_main_environment(scenario: dict) -> bool:
    return (
        scenario.get("needs_env", False) or scenario.get("tool") == "delete_environment"
    )


@pytest.fixture
def live_environment(request, tmp_path):
    """Prepare only the Docker resources required by the current scenario."""
    tmp_dir = str(tmp_path)
    settings, team = _test_settings(tmp_dir)
    scenario = _scenario(request)

    _cleanup_test_resources(settings, team)

    # Register atexit cleanup in case pytest is killed or crashes before
    # the yield finalizer runs.
    atexit.register(_cleanup_test_resources, settings, team)

    try:
        if _needs_main_environment(scenario):
            _create_main_environment(settings, team)
            _wait_for_odoo_container_running(settings, team, "19.0")
        elif _needs_system(scenario):
            system_ops.init_system(settings)

        if scenario.get("tool") == "start_environment":
            env_ops.stop_environment(settings, team, "19.0")

        yield settings, team
    finally:
        # destroy_system deliberately refuses to discard retained databases.
        if scenario.get("tool") == "create_service_database":
            name = scenario["args"]["name"]
            if service_database_credentials.exists(team, name):
                service_database_ops.delete_database(settings, team, name)
        _cleanup_test_resources(settings, team)
        atexit.unregister(_cleanup_test_resources)

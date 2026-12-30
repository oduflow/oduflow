import json
import logging
import ssl
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow.docker_ops import client as docker_client
from oduflow.docker_ops import env_ops, odoo_ops, system_ops
from oduflow.docker_ops.env_ops import build_env_traefik_labels
from oduflow.errors import ConflictError, PrerequisiteNotMetError
from oduflow.settings import ExtraRoute, Settings, TeamSettings


def _traefik_settings(
    tmp_path, tls, extra_routes=(), public_scheme="", team_public_scheme=""
):
    team = TeamSettings(
        team_id="1",
        hostname="dev.example.com",
        public_scheme_setting=team_public_scheme,
    )
    return Settings(
        routing_mode="traefik",
        routing_tls=tls,
        acme_email="admin@example.com",
        etc_dir=str(tmp_path),
        teams={"1": team},
        extra_routes=tuple(extra_routes),
        public_scheme_setting=public_scheme,
    )


class TestWriteDynamicConfig:
    def test_tls_router_uses_websecure(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, True), str(cfg)
        )
        router = json.loads(cfg.read_text())["http"]["routers"]["oduflow-team-1"]
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"] == {"certResolver": "letsencrypt"}

    def test_no_tls_router_uses_web(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, False), str(cfg)
        )
        router = json.loads(cfg.read_text())["http"]["routers"]["oduflow-team-1"]
        assert router["entryPoints"] == ["web"]
        assert "tls" not in router

    def test_connect_landing_router_high_priority(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, False), str(cfg)
        )
        router = json.loads(cfg.read_text())["http"]["routers"]["oduflow-connect"]
        assert router["rule"] == "PathPrefix(`/oduflow-connect`)"
        assert router["service"] == "oduflow"
        # Must outrank the env's docker Host(...) router for this path.
        assert router["priority"] == 100000
        assert router["entryPoints"] == ["web"]

    def test_connect_landing_router_tls_entrypoint(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, True), str(cfg)
        )
        router = json.loads(cfg.read_text())["http"]["routers"]["oduflow-connect"]
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"] == {"certResolver": "letsencrypt"}

    def test_extra_route_generates_router_and_service(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        route = ExtraRoute(
            name="legacy-api", host="api.example.com", url="https://10.0.0.5:8443"
        )
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, True, [route]), str(cfg)
        )
        http = json.loads(cfg.read_text())["http"]
        router = http["routers"]["oduflow-route-legacy-api"]
        assert router["rule"] == "Host(`api.example.com`)"
        assert router["service"] == "oduflow-route-legacy-api"
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"] == {"certResolver": "letsencrypt"}
        service = http["services"]["oduflow-route-legacy-api"]
        assert service["loadBalancer"]["servers"] == [{"url": "https://10.0.0.5:8443"}]

    def test_extra_route_loopback_rewritten_to_host(self, tmp_path):
        cfg = tmp_path / "traefik.yml"
        route = ExtraRoute(
            name="local", host="api.example.com", url="http://127.0.0.1:3000"
        )
        system_ops._write_traefik_dynamic_config(
            _traefik_settings(tmp_path, False, [route]), str(cfg)
        )
        http = json.loads(cfg.read_text())["http"]
        service = http["services"]["oduflow-route-local"]
        assert service["loadBalancer"]["servers"] == [
            {"url": "http://host.docker.internal:3000"}
        ]
        # A non-loopback host is left untouched.
        assert (
            system_ops._resolve_upstream_url("http://192.168.1.9:3000")
            == "http://192.168.1.9:3000"
        )
        # localhost is rewritten too, but a hostname that merely starts with
        # "localhost" (e.g. localhost.example.com) is not.
        assert (
            system_ops._resolve_upstream_url("http://localhost:5000")
            == "http://host.docker.internal:5000"
        )
        assert (
            system_ops._resolve_upstream_url("http://localhost.example.com:5000")
            == "http://localhost.example.com:5000"
        )
        # https:// loopbacks are NOT rewritten: swapping the host would break
        # backend TLS cert verification (cert is for localhost/127.0.0.1).
        assert (
            system_ops._resolve_upstream_url("https://localhost:5000")
            == "https://localhost:5000"
        )
        assert (
            system_ops._resolve_upstream_url("https://127.0.0.1:5000")
            == "https://127.0.0.1:5000"
        )


def test_native_traefik_uses_the_local_bridge_gateway(tmp_path):
    settings = _traefik_settings(
        tmp_path,
        False,
        [
            ExtraRoute("local", "api.example.com", "http://localhost:3000"),
            ExtraRoute(
                "docker0", "legacy.example.com", "http://host.docker.internal:9000"
            ),
        ],
    )
    client = MagicMock()
    bridge = client.networks.get.return_value
    bridge.attrs = {
        "Driver": "bridge",
        "Options": {"com.docker.network.bridge.name": "oduflow-br"},
        "IPAM": {"Config": [{"Gateway": "fd00::1"}, {"Gateway": "172.20.0.1"}]},
    }

    def local_interface(path):
        return str(path) == "/sys/class/net/oduflow-br"

    with (
        patch("oduflow.self_update.in_container", return_value=False),
        patch.object(system_ops.sys, "platform", "linux"),
        patch.object(system_ops.pathlib.Path, "is_dir", local_interface),
        patch.object(system_ops, "_ensure_iptables_accept") as firewall,
    ):
        system_ops._ensure_traefik(client, settings)

    firewall.assert_called_once_with(
        "oduflow-br", "172.20.0.1", {8000, 3000}, "oduflow-net"
    )
    config = json.loads((tmp_path / "traefik-dynamic" / "oduflow.yml").read_text())
    services = config["http"]["services"]
    assert services["oduflow"]["loadBalancer"]["servers"] == [
        {"url": "http://172.20.0.1:8000"}
    ]
    assert services["oduflow-route-local"]["loadBalancer"]["servers"] == [
        {"url": "http://172.20.0.1:3000"}
    ]
    assert services["oduflow-route-docker0"]["loadBalancer"]["servers"] == [
        {"url": "http://host.docker.internal:9000"}
    ]


@pytest.mark.parametrize("network_mode", ["host", "container:sidecar-id"])
def test_traefik_uses_host_gateway_for_shared_network_namespaces(
    tmp_path, network_mode
):
    settings = _traefik_settings(tmp_path, False)
    client = MagicMock()
    own = MagicMock()
    own.name = "project-oduflow-1"
    own.attrs = {"HostConfig": {"NetworkMode": network_mode}}
    with patch.object(system_ops, "find_own_container_for_routing", return_value=own):
        assert (
            system_ops._own_traefik_upstream(client, settings) == "host.docker.internal"
        )
    client.networks.get.assert_not_called()


@pytest.mark.parametrize("connected", [False, True])
def test_container_traefik_uses_docker_dns(tmp_path, connected, caplog):
    settings = _traefik_settings(tmp_path, False)
    client = MagicMock()
    network = MagicMock(id="d" * 64)
    team_network = MagicMock()
    client.networks.get.side_effect = {
        "oduflow-net": network,
        "oduflow-1-net": team_network,
    }.__getitem__
    own = MagicMock(name="oduflow_container", id="a" * 64)
    own.name = "custom-project-oduflow-1"
    attached = {"oduflow-net": {"NetworkID": "d" * 64, "EndpointID": "e" * 64}}
    own.attrs = {
        "HostConfig": {
            "NetworkMode": "custom-project_default",
            "PortBindings": {"8000/tcp": [{"HostIp": "", "HostPort": "8000"}]},
        },
        "NetworkSettings": {"Networks": dict(attached) if connected else {}},
    }
    network.connect.side_effect = lambda container: container.attrs["NetworkSettings"][
        "Networks"
    ].update(attached)
    with (
        patch("oduflow.self_update.in_container", return_value=True),
        patch.object(system_ops, "find_own_container_for_routing", return_value=own),
        patch.object(system_ops, "_ensure_iptables_accept") as firewall,
    ):
        system_ops._ensure_traefik(client, settings)

    if connected:
        network.connect.assert_not_called()
    else:
        network.connect.assert_called_once_with(own)
    firewall.assert_not_called()
    assert "publishes TCP port 8000 on the host" in caplog.text
    config = json.loads((tmp_path / "traefik-dynamic" / "oduflow.yml").read_text())
    assert config["http"]["services"]["oduflow"]["loadBalancer"]["servers"] == [
        {"url": "http://custom-project-oduflow-1:8000"}
    ]


# --- Own-container identification for Traefik (real resolver, Docker mocked) ---

OWN_ID = "a" * 64
MEMBER_ID = "b" * 64
FOREIGN_ID = "c" * 64
NETWORK_ID = "d" * 64
ENDPOINT_ID = "e" * 64
SHARED = "oduflow-net"
SYSTEM_NETWORK_LABELS = {"oduflow.managed": "true", "oduflow.system": "true"}


def _bind(path):
    return {"Type": "bind", "Source": path, "Destination": path}


def docker_container(
    cid, name, *, mounts=(), network_mode="bridge", networks=None, hostname=None
):
    container = MagicMock(id=cid, short_id=cid[:12], status="running")
    container.name = name
    container.attrs = {
        # Docker's default hostname is the short container ID.
        "Config": {"Hostname": cid[:12] if hostname is None else hostname},
        "Mounts": [_bind(path) for path in mounts],
        "HostConfig": {"NetworkMode": network_mode},
        "NetworkSettings": {"Networks": dict(networks or {})},
    }
    return container


def endpoint(network_id=NETWORK_ID, endpoint_id=ENDPOINT_ID):
    return {SHARED: {"NetworkID": network_id, "EndpointID": endpoint_id}}


class FakeDocker:
    """A Docker client mock: inspect by full ID or name, live network endpoints."""

    def __init__(
        self,
        containers,
        *,
        aliases=None,
        network_id=NETWORK_ID,
        network_labels=SYSTEM_NETWORK_LABELS,
        endpoint_id=ENDPOINT_ID,
    ):
        self.events = []
        self.client = MagicMock()
        self.network = MagicMock(id=network_id)
        self.network.name = SHARED
        self.network.attrs = {"Labels": dict(network_labels)}
        lookup = {}
        for container in containers:
            lookup[container.id] = container
            lookup[container.name] = container
        lookup.update(aliases or {})

        def get_container(name):
            try:
                return lookup[name]
            except KeyError:
                raise docker.errors.NotFound(name) from None

        def get_network(name):
            if name == SHARED:
                return self.network
            raise docker.errors.NotFound(name)

        def connect(container):
            self.events.append("connect")
            container.attrs["NetworkSettings"]["Networks"].update(
                endpoint(network_id, endpoint_id)
            )

        def disconnect(container):
            self.events.append("disconnect")
            container.attrs["NetworkSettings"]["Networks"].pop(SHARED)

        def remove():
            self.events.append("remove")
            if any(
                SHARED in c.attrs["NetworkSettings"]["Networks"] for c in containers
            ):
                raise docker.errors.APIError("network has active endpoints")

        self.client.containers.get.side_effect = get_container
        self.client.containers.list.return_value = list(containers)
        self.client.networks.get.side_effect = get_network
        self.client.networks.list.return_value = []
        self.client.volumes.get.side_effect = docker.errors.NotFound("missing")
        self.network.connect.side_effect = connect
        self.network.disconnect.side_effect = disconnect
        self.network.remove.side_effect = remove


def identify(monkeypatch, *, own_id="", hostname="", node="", conflict=False):
    """Set what this process sees: the /proc ID and both hostname sources.

    ``conflict`` makes /proc name more than one container, as runtime mounts
    of two containers would.
    """

    def proc_id():
        if conflict:
            raise docker_client.ConflictingContainerIdError("two containers")
        return own_id

    monkeypatch.setattr(docker_client, "_own_container_id", proc_id)
    if hostname:
        monkeypatch.setenv("HOSTNAME", hostname)
    else:
        monkeypatch.delenv("HOSTNAME", raising=False)
    monkeypatch.setattr(docker_client.socket, "gethostname", lambda: node)


def _mount_paths(settings):
    return (settings.base_data_dir, settings.etc_dir)


def _record_path(settings):
    return system_ops._traefik_endpoint_record_path(settings)


def _routing_settings(tmp_path):
    # Data and configuration in separate trees, as in the Docker docs.
    return replace(
        _traefik_settings(tmp_path, False), base_data_dir="/srv/oduflow-test-data"
    )


class TestOwnContainerForRouting:
    @pytest.mark.parametrize("proc", ["empty", "not_found"])
    @pytest.mark.parametrize("source", ["HOSTNAME", "gethostname"])
    @pytest.mark.parametrize("mounted", ["none", "data_only", "etc_only"])
    @pytest.mark.parametrize("connected", [False, True])
    def test_hostname_alone_never_selects_a_foreign_container(
        self, tmp_path, monkeypatch, caplog, proc, source, mounted, connected
    ):
        settings = _routing_settings(tmp_path)
        data, etc = _mount_paths(settings)
        mounts = {"none": (), "data_only": (data,), "etc_only": (etc,)}[mounted]
        foreign = docker_container(
            FOREIGN_ID,
            "oduflow",
            mounts=mounts,
            networks=endpoint() if connected else None,
        )
        fake = FakeDocker([foreign])
        identify(
            monkeypatch,
            own_id="" if proc == "empty" else "9" * 64,
            hostname="oduflow" if source == "HOSTNAME" else "",
            node="oduflow" if source == "gethostname" else "",
        )

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        assert "Cannot identify the Oduflow container" in caplog.text
        fake.network.connect.assert_not_called()
        assert not _record_path(settings).exists()

    def test_foreign_container_on_the_network_stays_out_of_the_route_file(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        foreign = docker_container(FOREIGN_ID, "oduflow", networks=endpoint())
        proxy = docker_container("f" * 64, settings.traefik_container)
        proxy.status = "running"
        proxy.attrs["Config"] = {
            "Cmd": ["--providers.file.directory=/etc/traefik/dynamic"]
        }
        fake = FakeDocker([foreign, proxy])
        identify(monkeypatch, hostname="oduflow", node="oduflow")
        with patch("oduflow.self_update.in_container", return_value=True):
            system_ops._ensure_traefik(fake.client, settings)

        config = json.loads((tmp_path / "traefik-dynamic" / "oduflow.yml").read_text())
        assert config["http"]["services"]["oduflow"]["loadBalancer"]["servers"] == [
            {"url": "http://host.docker.internal:8000"}
        ]
        assert "oduflow:8000" not in json.dumps(config)
        fake.network.connect.assert_not_called()

    @pytest.mark.parametrize("env_hostname", ["", "oduflow"])
    def test_unique_hostname_match_with_same_path_binds_is_confirmed(
        self, tmp_path, monkeypatch, env_hostname
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(
            OWN_ID, "oduflow", mounts=_mount_paths(settings), hostname="oduflow"
        )
        unrelated = docker_container(FOREIGN_ID, "unrelated-app")
        fake = FakeDocker([own, unrelated])
        identify(monkeypatch, hostname=env_hostname, node="oduflow")

        assert system_ops._own_traefik_upstream(fake.client, settings) == "oduflow"
        fake.network.connect.assert_called_once_with(own)
        assert json.loads(_record_path(settings).read_text())["container_id"] == OWN_ID

    def test_hostname_from_the_environment_alone_is_not_evidence(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(
            OWN_ID, "oduflow", mounts=_mount_paths(settings), hostname="oduflow"
        )
        fake = FakeDocker([own])
        identify(monkeypatch, hostname="oduflow", node="")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()

    @pytest.mark.parametrize("proc", ["empty", "not_found"])
    @pytest.mark.parametrize("kind", ["other_source", "named_volume", "same_source"])
    @pytest.mark.parametrize("foreign_connected", [False, True])
    def test_hostname_collision_never_selects_either_container(
        self, tmp_path, monkeypatch, caplog, proc, kind, foreign_connected
    ):
        # The Oduflow container sets hostname "oduflow"; another container is
        # named "oduflow" and reports the same hostname. A name lookup finds
        # the foreign one. Neither may be connected, recorded or routed to,
        # and the better-mounted real container is not chosen instead.
        settings = _routing_settings(tmp_path)
        paths = _mount_paths(settings)
        own = docker_container(
            OWN_ID, "project-oduflow-1", mounts=paths, hostname="oduflow"
        )
        foreign = docker_container(
            FOREIGN_ID,
            "oduflow",
            hostname="oduflow",
            networks=endpoint(endpoint_id="4" * 64) if foreign_connected else None,
        )
        if kind == "other_source":
            foreign.attrs["Mounts"] = [
                {"Type": "bind", "Source": "/other" + path, "Destination": path}
                for path in paths
            ]
        elif kind == "named_volume":
            foreign.attrs["Mounts"] = [
                {
                    "Type": "volume",
                    "Name": "data",
                    "Source": "/var/lib/docker/volumes/data/_data",
                    "Destination": path,
                }
                for path in paths
            ]
        else:
            foreign.attrs["Mounts"] = [_bind(path) for path in paths]
        before = json.dumps(foreign.attrs["NetworkSettings"], sort_keys=True)
        fake = FakeDocker([own, foreign])
        identify(
            monkeypatch,
            own_id="" if proc == "empty" else "9" * 64,
            hostname="oduflow",
            node="oduflow",
        )
        dynamic = tmp_path / "traefik-dynamic" / "oduflow.yml"

        with patch("oduflow.self_update.in_container", return_value=True):
            system_ops._ensure_traefik(fake.client, settings)

        servers = json.loads(dynamic.read_text())["http"]["services"]["oduflow"]
        assert servers["loadBalancer"]["servers"] == [
            {"url": "http://host.docker.internal:8000"}
        ]
        assert "Cannot identify the Oduflow container" in caplog.text
        assert "reachable at Docker's host-gateway address" in caplog.text
        fake.network.connect.assert_not_called()
        fake.network.disconnect.assert_not_called()
        assert not _record_path(settings).exists()
        assert json.dumps(foreign.attrs["NetworkSettings"], sort_keys=True) == before
        assert own.attrs["NetworkSettings"]["Networks"] == {}

    @pytest.mark.parametrize("shadow", ["volume", "other_bind"])
    def test_more_specific_mount_shadowing_a_same_path_bind_is_rejected(
        self, tmp_path, monkeypatch, shadow
    ):
        settings = _routing_settings(tmp_path)
        data, etc = _mount_paths(settings)
        parent = "/srv"
        shadowing = (
            {
                "Type": "volume",
                "Name": "data",
                "Source": "/var/lib/x",
                "Destination": data,
            }
            if shadow == "volume"
            else {"Type": "bind", "Source": "/elsewhere", "Destination": data}
        )
        own = docker_container(OWN_ID, "oduflow", mounts=(etc,), hostname="oduflow")
        own.attrs["Mounts"] += [_bind(parent), shadowing]
        fake = FakeDocker([own])
        identify(monkeypatch, node="oduflow")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()
        # The ancestor bind alone would be enough without the shadow.
        own.attrs["Mounts"].remove(shadowing)
        assert system_ops._own_traefik_upstream(fake.client, settings) == "oduflow"

    def test_stopped_container_with_the_hostname_is_rejected(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        stopped = docker_container(
            OWN_ID, "oduflow", mounts=_mount_paths(settings), hostname="oduflow"
        )
        stopped.status = "exited"
        fake = FakeDocker([stopped])
        identify(monkeypatch, node="oduflow")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()

    def test_container_reporting_another_hostname_is_rejected(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        # Named after the process hostname, with matching mounts, but its own
        # hostname is Docker's default: it is not the container we run in.
        named = docker_container(OWN_ID, "oduflow", mounts=_mount_paths(settings))
        fake = FakeDocker([named])
        identify(monkeypatch, hostname="oduflow", node="oduflow")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()

    @pytest.mark.parametrize("other_mounts", ["same_path", "volume"])
    def test_another_running_container_with_the_directories_is_ambiguous(
        self, tmp_path, monkeypatch, other_mounts
    ):
        # Independently networked, so namespace checks never see it.
        settings = _routing_settings(tmp_path)
        paths = _mount_paths(settings)
        own = docker_container(OWN_ID, "oduflow", mounts=paths, hostname="oduflow")
        other = docker_container(
            FOREIGN_ID, "copy", mounts=paths, network_mode="other_default"
        )
        if other_mounts == "volume":
            for mount in other.attrs["Mounts"]:
                mount.update(Type="volume", Source="/var/lib/docker/volumes/x")
        fake = FakeDocker([own, other])
        identify(monkeypatch, hostname="oduflow", node="oduflow")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()
        fake.client.containers.list.assert_any_call(sparse=True)

    def test_full_proc_id_is_trusted_despite_other_candidates(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        paths = _mount_paths(settings)
        own = docker_container(OWN_ID, "project-oduflow-1", mounts=paths)
        foreign = docker_container(
            FOREIGN_ID, "oduflow", mounts=paths, hostname="oduflow"
        )
        fake = FakeDocker([own, foreign])
        identify(monkeypatch, own_id=OWN_ID, hostname="oduflow", node="oduflow")

        assert (
            system_ops._own_traefik_upstream(fake.client, settings)
            == "project-oduflow-1"
        )
        fake.network.connect.assert_called_once_with(own)

    def test_hostname_sources_naming_different_containers_are_rejected(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        paths = _mount_paths(settings)
        first = docker_container(OWN_ID, "oduflow", mounts=paths, hostname="oduflow")
        second = docker_container(FOREIGN_ID, "other", mounts=paths, hostname="other")
        fake = FakeDocker([first, second])
        identify(monkeypatch, hostname="oduflow", node="other")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()

    def test_proc_id_is_trusted_without_mounts(self, tmp_path, monkeypatch):
        settings = _routing_settings(tmp_path)
        own = docker_container(OWN_ID, "project-oduflow-1")
        fake = FakeDocker([own])
        identify(monkeypatch, own_id=OWN_ID, hostname="oduflow", node="oduflow")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "project-oduflow-1"
        fake.network.connect.assert_called_once_with(own)

    def test_proc_id_resolving_to_another_container_is_rejected(
        self, tmp_path, monkeypatch
    ):
        settings = _routing_settings(tmp_path)
        foreign = docker_container(FOREIGN_ID, "foreign", mounts=_mount_paths(settings))
        fake = FakeDocker([foreign], aliases={OWN_ID: foreign})
        identify(monkeypatch, own_id=OWN_ID, hostname="foreign", node="foreign")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "host.docker.internal"
        fake.network.connect.assert_not_called()

    @pytest.mark.parametrize(
        ("layout", "via", "expected"),
        [
            # The user-verified shared-namespace Compose layout.
            ("member_mounts", "proc", "host.docker.internal"),
            ("member_mounts", "hostname", "host.docker.internal"),
            ("owner_mounts_sidecar", "proc", "sidecar-owner"),
            ("owner_mounts_sidecar", "hostname", "sidecar-owner"),
            ("both_mount", "proc", None),
            ("two_members_mount", "proc", None),
            ("nobody_mounts", "proc", None),
            ("nobody_mounts", "hostname", None),
        ],
    )
    def test_shared_namespace_is_resolved_only_when_unambiguous(
        self, tmp_path, monkeypatch, caplog, layout, via, expected
    ):
        settings = _routing_settings(tmp_path)
        paths = _mount_paths(settings)
        owner_paths = paths if layout in ("owner_mounts_sidecar", "both_mount") else ()
        owner = docker_container(
            OWN_ID, "sidecar-owner", mounts=owner_paths, hostname="sidecar-owner"
        )
        mode = f"container:{OWN_ID}"
        member_paths = paths if layout != "owner_mounts_sidecar" else ()
        if layout == "nobody_mounts":
            member_paths = ()
        members = [
            docker_container(
                MEMBER_ID, "project-oduflow-1", mounts=member_paths, network_mode=mode
            )
        ]
        if layout == "two_members_mount":
            members.append(
                docker_container(
                    FOREIGN_ID, "project-copy-1", mounts=paths, network_mode=mode
                )
            )
        fake = FakeDocker([owner, *members])
        if via == "proc":
            identify(monkeypatch, own_id=OWN_ID, hostname=OWN_ID[:12])
        else:
            identify(monkeypatch, hostname="sidecar-owner", node="sidecar-owner")

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == (expected or "host.docker.internal")
        identified = "Cannot identify the Oduflow container" not in caplog.text
        assert identified == (expected is not None)
        if expected == "sidecar-owner":
            fake.network.connect.assert_called_once_with(owner)
        else:
            fake.network.connect.assert_not_called()

    @pytest.mark.parametrize("previous", [None, b'{"http": {"previous": true}}'])
    def test_denied_connect_fails_startup_without_writing_routes(
        self, tmp_path, monkeypatch, previous
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(OWN_ID, "project-oduflow-1")
        fake = FakeDocker([own])
        fake.network.connect.side_effect = docker.errors.APIError("permission denied")
        identify(monkeypatch, own_id=OWN_ID)
        routes = tmp_path / "traefik-dynamic" / "oduflow.yml"
        if previous is not None:
            routes.parent.mkdir()
            routes.write_bytes(previous)

        with (
            patch("oduflow.self_update.in_container", return_value=True),
            pytest.raises(docker.errors.APIError, match="permission denied"),
        ):
            system_ops._ensure_traefik(fake.client, settings)

        if previous is None:
            assert not routes.exists()
        else:
            assert routes.read_bytes() == previous
        assert not _record_path(settings).exists()
        fake.client.containers.run.assert_not_called()


@pytest.mark.parametrize("hostname", ["", "project-oduflow-1"])
def test_conflicting_proc_ids_route_through_the_host_gateway(
    tmp_path, monkeypatch, caplog, hostname
):
    """Conflicting runtime mounts: neither container is connected, recorded
    or named in a route, whatever the hostname says."""
    settings = _routing_settings(tmp_path)
    own = docker_container(
        OWN_ID,
        "project-oduflow-1",
        mounts=_mount_paths(settings),
        hostname=hostname or None,
    )
    foreign = docker_container(FOREIGN_ID, "foreign-app")
    fake = FakeDocker([foreign, own])
    identify(
        monkeypatch, own_id=OWN_ID, hostname=hostname, node=hostname, conflict=True
    )

    with caplog.at_level(logging.WARNING, logger="oduflow"):
        upstream = system_ops._own_traefik_upstream(fake.client, settings)

    assert upstream == system_ops._DOCKER_HOST_GATEWAY
    fake.network.connect.assert_not_called()
    assert fake.events == []
    assert not _record_path(settings).exists()
    assert "names more than one container" in caplog.text


class TestTraefikEndpointRecord:
    @pytest.mark.parametrize(
        ("case", "recorded"),
        [
            ("fresh", True),
            ("preconnected", False),
            ("compose_preattached", False),
            ("compose", False),
            ("verified_conflict", False),
        ],
    )
    def test_only_a_new_connect_to_the_system_network_is_recorded(
        self, tmp_path, monkeypatch, case, recorded
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(
            OWN_ID,
            "project-oduflow-1",
            networks=endpoint()
            if case in ("preconnected", "compose_preattached")
            else None,
        )
        labels = (
            {"com.docker.compose.network": "oduflow-net"}
            if case in ("compose", "compose_preattached")
            else SYSTEM_NETWORK_LABELS
        )
        fake = FakeDocker([own], network_labels=labels)
        if case == "verified_conflict":
            # A concurrent start attached it between inspect and connect: the
            # reload shows a complete endpoint, which is used but not owned.
            def attached_elsewhere(container):
                container.attrs["NetworkSettings"]["Networks"].update(endpoint())
                raise docker.errors.APIError(
                    "endpoint with name project-oduflow-1 already exists in network"
                )

            fake.network.connect.side_effect = attached_elsewhere
        identify(monkeypatch, own_id=OWN_ID)

        upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "project-oduflow-1"
        assert _record_path(settings).exists() == recorded
        if case in ("fresh", "compose", "verified_conflict"):
            fake.network.connect.assert_called_once_with(own)
            own.reload.assert_called_once_with()
        else:
            fake.network.connect.assert_not_called()
        if recorded:
            assert json.loads(_record_path(settings).read_text()) == {
                "network_id": NETWORK_ID,
                "container_id": OWN_ID,
                "endpoint_id": ENDPOINT_ID,
            }
            assert _record_path(settings).parent == tmp_path
            assert not list(tmp_path.glob("*.tmp"))

    def test_repeated_init_keeps_the_record(self, tmp_path, monkeypatch):
        settings = _routing_settings(tmp_path)
        own = docker_container(OWN_ID, "project-oduflow-1")
        identify(monkeypatch, own_id=OWN_ID)
        fake = FakeDocker([own])
        system_ops._own_traefik_upstream(fake.client, settings)
        original = _record_path(settings).read_bytes()

        again = FakeDocker([own])
        system_ops._own_traefik_upstream(again.client, settings)

        again.network.connect.assert_not_called()
        assert _record_path(settings).read_bytes() == original

    def test_repeated_init_after_an_endpoint_change_does_not_adopt_it(
        self, tmp_path, monkeypatch
    ):
        # A container restart or a manual disconnect and reconnect gives the
        # same container a new endpoint ID on the same network. Both look the
        # same here, so the attachment is used for routing but never recorded.
        settings = _routing_settings(tmp_path)
        own = docker_container(OWN_ID, "project-oduflow-1")
        identify(monkeypatch, own_id=OWN_ID)
        system_ops._own_traefik_upstream(FakeDocker([own]).client, settings)
        original = _record_path(settings).read_bytes()

        own.attrs["NetworkSettings"]["Networks"] = endpoint(endpoint_id="7" * 64)
        again = FakeDocker([own])
        upstream = system_ops._own_traefik_upstream(again.client, settings)

        assert upstream == "project-oduflow-1"
        assert again.events == []
        assert _record_path(settings).read_bytes() == original
        assert json.loads(original)["endpoint_id"] == ENDPOINT_ID

    def test_record_write_failure_warns_when_membership_is_proven(
        self, tmp_path, monkeypatch, caplog
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(OWN_ID, "project-oduflow-1")
        fake = FakeDocker([own])
        identify(monkeypatch, own_id=OWN_ID)
        unwritable = tmp_path / "missing-dir" / "record.json"

        with patch.object(
            system_ops, "_traefik_endpoint_record_path", return_value=unwritable
        ):
            upstream = system_ops._own_traefik_upstream(fake.client, settings)

        assert upstream == "project-oduflow-1"
        assert not unwritable.exists()
        assert "destroy will leave it connected" in caplog.text


class TestSharedNetworkMembership:
    """Docker DNS is published only for a verified attachment."""

    @pytest.mark.parametrize(
        "case",
        [
            "conflict_without_entry",
            "conflict_with_incomplete_entry",
            "preconnected_incomplete",
            "preconnected_empty_ids",
            "preconnected_wrong_network",
            "connected_invalid_endpoint",
            "connected_wrong_network",
            "reload_failure",
        ],
    )
    @pytest.mark.parametrize("previous", [None, b'{"http": {"previous": true}}'])
    def test_unverified_attachment_fails_before_route_publication(
        self, tmp_path, monkeypatch, case, previous
    ):
        settings = _routing_settings(tmp_path)
        preconnected = {
            "preconnected_incomplete": {SHARED: {}},
            "preconnected_empty_ids": {SHARED: {"NetworkID": "", "EndpointID": ""}},
            "preconnected_wrong_network": endpoint(network_id="1" * 64),
        }.get(case)
        own = docker_container(OWN_ID, "project-oduflow-1", networks=preconnected)
        endpoint_id = (
            "not-a-docker-id" if case == "connected_invalid_endpoint" else (ENDPOINT_ID)
        )
        network_id = "1" * 64 if case == "connected_wrong_network" else NETWORK_ID
        fake = FakeDocker([own], endpoint_id=endpoint_id)
        if case == "connected_wrong_network":

            def connect(container):
                container.attrs["NetworkSettings"]["Networks"].update(
                    endpoint(network_id, ENDPOINT_ID)
                )

            fake.network.connect.side_effect = connect
        if case.startswith("conflict"):

            def conflict(container):
                if case == "conflict_with_incomplete_entry":
                    container.attrs["NetworkSettings"]["Networks"].update(
                        {SHARED: {"NetworkID": NETWORK_ID, "EndpointID": ""}}
                    )
                raise docker.errors.APIError(
                    "endpoint with name project-oduflow-1 already exists in network"
                )

            fake.network.connect.side_effect = conflict
        if case == "reload_failure":
            own.reload.side_effect = docker.errors.APIError("container gone")
        identify(monkeypatch, own_id=OWN_ID)
        routes = tmp_path / "traefik-dynamic" / "oduflow.yml"
        if previous is not None:
            routes.parent.mkdir()
            routes.write_bytes(previous)

        with (
            patch("oduflow.self_update.in_container", return_value=True),
            pytest.raises(ConflictError, match="Traefik routes were not updated"),
        ):
            system_ops._ensure_traefik(fake.client, settings)

        if previous is None:
            assert not routes.exists()
        else:
            assert routes.read_bytes() == previous
        assert not _record_path(settings).exists()
        fake.client.containers.run.assert_not_called()
        fake.network.disconnect.assert_not_called()
        assert fake.network.connect.called == (preconnected is None)

    @pytest.mark.parametrize("path", ["automatic", "compose"])
    def test_verified_attachment_publishes_the_container_name(
        self, tmp_path, monkeypatch, path
    ):
        settings = _routing_settings(tmp_path)
        own = docker_container(
            OWN_ID,
            "project-oduflow-1",
            networks=endpoint() if path == "compose" else None,
        )
        proxy = docker_container("f" * 64, settings.traefik_container)
        proxy.status = "running"
        proxy.attrs["Config"] = {
            "Cmd": ["--providers.file.directory=/etc/traefik/dynamic"]
        }
        labels = (
            {"com.docker.compose.network": "oduflow-net"}
            if path == "compose"
            else SYSTEM_NETWORK_LABELS
        )
        fake = FakeDocker([own, proxy], network_labels=labels)
        identify(monkeypatch, own_id=OWN_ID)

        with patch("oduflow.self_update.in_container", return_value=True):
            system_ops._ensure_traefik(fake.client, settings)

        config = json.loads((tmp_path / "traefik-dynamic" / "oduflow.yml").read_text())
        assert config["http"]["services"]["oduflow"]["loadBalancer"]["servers"] == [
            {"url": "http://project-oduflow-1:8000"}
        ]
        assert _record_path(settings).exists() == (path == "automatic")
        assert fake.events == (["connect"] if path == "automatic" else [])


@pytest.mark.parametrize("quote", ["", '"'])
def test_firewall_reconciles_only_tagged_traefik_rules(caplog, quote):
    def rule(port, network="oduflow-net", quote=""):
        return (
            f"-d 172.20.0.1/32 -i br-shared -p tcp -m tcp --dport {port} "
            f"-m comment --comment {quote}oduflow-traefik:{network}{quote} -j ACCEPT"
        )

    # iptables -S may print the comment with or without quotes.
    with patch.object(system_ops.subprocess, "run") as iptables:
        iptables.return_value.stdout = (
            "-P INPUT DROP\n"
            "-A INPUT -i br-tenant -j ACCEPT\n"
            "-A INPUT -i br-shared -j ACCEPT\n"
            f"-A INPUT {rule(9000, 'oduflow-net-old', quote)}\n"
            f"-A INPUT {rule(8000, quote=quote)}\n"
            f"-A INPUT {rule(8000, quote=quote)}\n"
            f"-A INPUT {rule(9000, quote=quote)}\n"
            f"-A INPUT {rule(9000, quote=quote)}\n"
        )
        system_ops._ensure_iptables_accept(
            "br-shared", "172.20.0.1", {8000, 3000}, "oduflow-net"
        )

    assert [call.args[0][3:] for call in iptables.call_args_list] == [
        ["-S", "INPUT"],
        ["-I", "INPUT", *rule(3000).split()],
        ["-D", "INPUT", *rule(8000).split()],
        ["-D", "INPUT", *rule(9000).split()],
        ["-D", "INPUT", *rule(9000).split()],
    ]
    assert "Unrestricted INPUT rule on br-shared" in caplog.text


@pytest.mark.parametrize("serving_http", [True, False])
def test_only_http_server_clears_traefik_rules_in_port_mode(tmp_path, serving_http):
    settings = replace(_traefik_settings(tmp_path, False), routing_mode="port")
    client = MagicMock()
    with (
        patch("oduflow.self_update.in_container", return_value=False),
        patch.object(
            system_ops,
            "_local_bridge_gateway",
            return_value=("br-shared", "172.20.0.1"),
        ),
        patch.object(system_ops, "_ensure_iptables_accept") as firewall,
    ):
        system_ops._ensure_traefik(client, settings, serving_http=serving_http)
    if serving_http:
        firewall.assert_called_once_with(
            "br-shared", "172.20.0.1", set(), "oduflow-net"
        )
    else:
        firewall.assert_not_called()
    client.containers.run.assert_not_called()


class TestEnsureTraefik:
    def _client_no_container(self):
        client = MagicMock()
        client.containers.get.side_effect = docker.errors.NotFound("nf")
        client.volumes.get.side_effect = docker.errors.NotFound("nf")
        return client

    @pytest.mark.parametrize("proxy_status", ["running", "exited", "missing"])
    def test_non_http_init_preserves_http_routes_and_proxy_on_tls_drift(
        self, tmp_path, proxy_status, caplog
    ):
        settings = _traefik_settings(
            tmp_path,
            False,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        system_ops._write_traefik_dynamic_config(
            settings, str(path), upstream_host="project-oduflow-1"
        )
        original = path.read_bytes()
        client = self._client_no_container()
        proxy = MagicMock(status=proxy_status)
        if proxy_status != "missing":
            proxy.attrs = {
                "Config": {"Cmd": ["--providers.file.directory=/etc/traefik/dynamic"]}
            }
            client.containers.get.side_effect = None
            client.containers.get.return_value = proxy
        with patch.object(system_ops, "_traefik_upstream_hosts") as hosts:
            system_ops._ensure_traefik(
                client, replace(settings, routing_tls=True), serving_http=False
            )

        hosts.assert_not_called()
        assert path.read_bytes() == original
        client.containers.run.assert_not_called()
        proxy.stop.assert_not_called()
        proxy.remove.assert_not_called()
        if proxy_status == "exited":
            proxy.start.assert_called_once_with()
        else:
            proxy.start.assert_not_called()
        if proxy_status == "missing":
            assert "Start Oduflow in HTTP mode to recreate Traefik" in caplog.text

    @pytest.mark.parametrize("form", ["team_routes", "service_only"])
    @pytest.mark.parametrize("change", ["url", "remove_last_route"])
    @pytest.mark.parametrize("proxy_status", ["running", "exited", "missing"])
    def test_standalone_run_reports_the_http_file_and_moves_on_after_transition(
        self, tmp_path, caplog, form, change, proxy_status
    ):
        settings = _traefik_settings(
            tmp_path,
            False,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        if form == "service_only":
            settings = replace(
                settings, teams={"1": TeamSettings(team_id="1", hostname="")}
            )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        # The file every earlier start wrote, whatever its transport.
        system_ops._write_traefik_dynamic_config(settings, str(path))
        written = json.loads(path.read_text())["http"]
        assert "oduflow" in written["services"]
        assert ("oduflow-team-1" in written["routers"]) == (form == "team_routes")
        original = path.read_bytes()
        changed = replace(
            settings,
            extra_routes=(
                (ExtraRoute("api", "api.example.com", "http://localhost:4000"),)
                if change == "url"
                else ()
            ),
        )
        client = self._client_no_container()
        proxy = MagicMock(status=proxy_status)
        # A proxy that matches the settings: only a route file change is pending.
        proxy.attrs = {
            "Config": {
                "Cmd": [
                    "--providers.file.directory=/etc/traefik/dynamic",
                    "--entrypoints.web.forwardedHeaders.insecure=true",
                ]
            }
        }
        assert system_ops._trusts_upstream_headers(settings)
        if proxy_status != "missing":
            client.containers.get.side_effect = None
            client.containers.get.return_value = proxy

        with (
            patch.object(system_ops, "_traefik_upstream_hosts") as hosts,
            patch.object(system_ops, "_ensure_iptables_accept") as firewall,
        ):
            system_ops._ensure_traefik(client, changed, serving_http=False)

            assert path.read_bytes() == original
            assert "Traefik routes were not updated" in caplog.text
            assert str(path) in caplog.text
            assert "Start Oduflow in HTTP mode" in caplog.text
            assert "move that file out of" in caplog.text
            client.containers.run.assert_not_called()
            proxy.stop.assert_not_called()
            proxy.remove.assert_not_called()
            if proxy_status == "exited":
                proxy.start.assert_called_once_with()
            else:
                proxy.start.assert_not_called()

            # The documented one-time transition: move only the generated file.
            path.replace(tmp_path / "oduflow.yml.http-backup")
            caplog.clear()
            system_ops._ensure_traefik(client, changed, serving_http=False)
            assert "Traefik routes were not updated" not in caplog.text
            static = json.loads(path.read_text())["http"]
            if change == "url":
                assert list(static["routers"]) == ["oduflow-route-api"]
                assert static["services"]["oduflow-route-api"]["loadBalancer"][
                    "servers"
                ] == [{"url": "http://host.docker.internal:4000"}]
            else:
                assert static == {"routers": {}, "services": {}}
            assert client.containers.run.call_count == (proxy_status == "missing")

            # Later standalone runs keep refreshing the static-only file.
            system_ops._ensure_traefik(
                client,
                replace(
                    changed,
                    extra_routes=(
                        ExtraRoute("web", "web.example.com", "http://localhost:5000"),
                    ),
                ),
                serving_http=False,
            )
            static = json.loads(path.read_text())["http"]
            assert list(static["routers"]) == ["oduflow-route-web"]

        hosts.assert_not_called()
        firewall.assert_not_called()

    def test_fresh_non_http_init_seeds_static_routes_then_http_takes_over(
        self, tmp_path
    ):
        settings = _traefik_settings(
            tmp_path,
            True,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        client = self._client_no_container()
        with patch.object(system_ops, "_traefik_upstream_hosts") as hosts:
            system_ops._ensure_traefik(client, settings, serving_http=False)

        hosts.assert_not_called()
        client.volumes.create.assert_called_once()
        client.containers.run.assert_called_once()
        static = json.loads(path.read_text())["http"]
        assert list(static["routers"]) == ["oduflow-route-api"]
        assert list(static["services"]) == ["oduflow-route-api"]
        assert static["services"]["oduflow-route-api"]["loadBalancer"]["servers"] == [
            {"url": "http://host.docker.internal:3000"}
        ]
        with patch.object(
            system_ops,
            "_traefik_upstream_hosts",
            return_value=("server", "host.docker.internal"),
        ):
            system_ops._ensure_traefik(client, settings)
        http = json.loads(path.read_text())["http"]
        assert set(http["routers"]) == {
            "oduflow-route-api",
            "oduflow-team-1",
            "oduflow-connect",
        }
        assert http["services"]["oduflow"]["loadBalancer"]["servers"] == [
            {"url": "http://server:8000"}
        ]

    def test_non_http_refreshes_static_routes_and_proxy_on_tls_drift(self, tmp_path):
        settings = _traefik_settings(
            tmp_path,
            False,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        client = self._client_no_container()
        with patch.object(system_ops.os, "link", side_effect=PermissionError) as link:
            system_ops._ensure_traefik(client, settings, serving_http=False)
        link.assert_not_called()

        proxy = MagicMock(status="running")
        proxy.attrs = {
            "Config": {"Cmd": ["--providers.file.directory=/etc/traefik/dynamic"]}
        }
        client.containers.get.side_effect = None
        client.containers.get.return_value = proxy
        client.containers.run.reset_mock()
        changed = replace(
            settings,
            routing_tls=True,
            extra_routes=(
                ExtraRoute("api", "api.example.com", "http://localhost:4000"),
            ),
        )
        system_ops._ensure_traefik(client, changed, serving_http=False)
        static = json.loads(path.read_text())["http"]
        assert static["routers"]["oduflow-route-api"]["entryPoints"] == ["websecure"]
        assert static["services"]["oduflow-route-api"]["loadBalancer"]["servers"] == [
            {"url": "http://host.docker.internal:4000"}
        ]
        proxy.remove.assert_called_once()
        assert (
            "--entrypoints.websecure.address=:443"
            in client.containers.run.call_args.kwargs["command"]
        )

        system_ops._ensure_traefik(
            client, replace(changed, extra_routes=()), serving_http=False
        )
        assert json.loads(path.read_text()) == {"http": {"routers": {}, "services": {}}}

    def test_failed_static_write_leaves_previous_config_intact(self, tmp_path):
        settings = _traefik_settings(
            tmp_path,
            False,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        client = self._client_no_container()
        system_ops._ensure_traefik(client, settings, serving_http=False)
        original = path.read_bytes()

        def partial_write(data, handle, **kwargs):
            handle.write('{"http": ')
            raise OSError("test write error")

        with (
            patch.object(system_ops.json, "dump", side_effect=partial_write),
            pytest.raises(OSError, match="test write error"),
        ):
            system_ops._ensure_traefik(client, settings, serving_http=False)
        assert path.read_bytes() == original
        assert not list(path.parent.glob("*.tmp"))

    def test_racing_http_start_wins_over_static_refresh(self, tmp_path):
        settings = _traefik_settings(
            tmp_path,
            False,
            [ExtraRoute("api", "api.example.com", "http://localhost:3000")],
        )
        path = tmp_path / "traefik-dynamic" / "oduflow.yml"
        static_writing = Event()
        finish_static = Event()
        write_config = system_ops._write_traefik_dynamic_config

        def pause_static_write(*args, **kwargs):
            if kwargs["upstream_host"] is None:
                static_writing.set()
                assert finish_static.wait(timeout=5)
            write_config(*args, **kwargs)

        with (
            patch.object(
                system_ops, "_write_traefik_dynamic_config", pause_static_write
            ),
            patch.object(
                system_ops,
                "_traefik_upstream_hosts",
                return_value=("server", "host.docker.internal"),
            ),
            ThreadPoolExecutor(max_workers=2) as pool,
        ):
            static = pool.submit(
                system_ops._ensure_traefik,
                self._client_no_container(),
                settings,
                serving_http=False,
            )
            try:
                assert static_writing.wait(timeout=5)
                with (path.parent / ".oduflow.lock").open("a") as probe:
                    with pytest.raises(BlockingIOError):
                        system_ops.fcntl.flock(
                            probe, system_ops.fcntl.LOCK_EX | system_ops.fcntl.LOCK_NB
                        )
                http_start = pool.submit(
                    system_ops._ensure_traefik, self._client_no_container(), settings
                )
            finally:
                finish_static.set()
            static.result(timeout=5)
            http_start.result(timeout=5)

        http = json.loads(path.read_text())["http"]
        assert http["services"]["oduflow"]["loadBalancer"]["servers"] == [
            {"url": "http://server:8000"}
        ]
        assert not list(path.parent.glob("*.tmp"))

    def test_tls_mode_publishes_443_and_acme(self, tmp_path):
        client = self._client_no_container()
        settings = _traefik_settings(tmp_path, True)
        system_ops._ensure_traefik(client, settings)
        kwargs = client.containers.run.call_args[1]
        assert kwargs["log_config"] == docker_client.container_log_config(settings)
        assert kwargs["ports"] == {"80/tcp": 80, "443/tcp": 443}
        cmd = kwargs["command"]
        assert "--entrypoints.websecure.address=:443" in cmd
        assert any("redirections" in a for a in cmd)
        assert any("certificatesresolvers" in a for a in cmd)
        assert "oduflow-traefik-acme" in kwargs["volumes"]
        # Traefik terminates TLS itself, so no upstream forwarded-header trust.
        assert not any("forwardedHeaders" in a for a in cmd)

    def test_mounts_dynamic_directory_with_file_provider(self, tmp_path):
        client = self._client_no_container()
        system_ops._ensure_traefik(client, _traefik_settings(tmp_path, True))
        kwargs = client.containers.run.call_args[1]
        cmd = kwargs["command"]
        # Directory provider (not single-file) so operators can drop in *.yml.
        assert "--providers.file.directory=/etc/traefik/dynamic" in cmd
        assert not any(a.startswith("--providers.file.filename=") for a in cmd)
        dyn = str(tmp_path / "traefik-dynamic")
        assert kwargs["volumes"][dyn] == {"bind": "/etc/traefik/dynamic", "mode": "ro"}
        # Oduflow's generated config lands inside that directory.
        assert (tmp_path / "traefik-dynamic" / "oduflow.yml").is_file()

    def test_no_tls_mode_port_80_only(self, tmp_path):
        client = self._client_no_container()
        system_ops._ensure_traefik(client, _traefik_settings(tmp_path, False))
        kwargs = client.containers.run.call_args[1]
        assert kwargs["ports"] == {"80/tcp": 80}
        cmd = kwargs["command"]
        assert "--entrypoints.web.address=:80" in cmd
        assert "--entrypoints.websecure.address=:443" not in cmd
        assert not any("redirections" in a for a in cmd)
        assert not any("certificatesresolvers" in a for a in cmd)
        assert "oduflow-traefik-acme" not in kwargs["volumes"]
        # Trust the upstream tunnel's X-Forwarded-* headers so X-Forwarded-Proto:
        # https survives to Oduflow (cookie Secure flag, https:// links).
        assert "--entrypoints.web.forwardedHeaders.insecure=true" in cmd
        # ACME volume is not created when TLS is off.
        client.volumes.create.assert_not_called()

    def test_drift_recreates_on_tls_change(self, tmp_path):
        # Existing container was built in TLS mode, but config now wants
        # tls=false: the stale container is removed and a new one created.
        existing = MagicMock()
        existing.attrs = {
            "Config": {
                "Cmd": [
                    "--providers.file.directory=/etc/traefik/dynamic",
                    "--entrypoints.web.http.redirections.entryPoint.to=websecure",
                ]
            }
        }
        client = MagicMock()
        client.containers.get.return_value = existing
        system_ops._ensure_traefik(client, _traefik_settings(tmp_path, False))
        existing.stop.assert_called_once()
        existing.remove.assert_called_once()
        client.containers.run.assert_called_once()
        assert client.containers.run.call_args[1]["ports"] == {"80/tcp": 80}

    def test_drift_recreates_on_old_single_file_provider(self, tmp_path):
        # Existing container watches a single file (older layout); TLS matches
        # but it must be recreated onto the directory provider so operator
        # drop-in *.yml files are honoured.
        existing = MagicMock()
        existing.attrs = {
            "Config": {
                "Cmd": [
                    "--entrypoints.web.address=:80",
                    "--providers.file.filename=/etc/traefik/dynamic/oduflow.yml",
                ]
            }
        }
        existing.status = "running"
        client = MagicMock()
        client.containers.get.return_value = existing
        system_ops._ensure_traefik(client, _traefik_settings(tmp_path, False))
        existing.stop.assert_called_once()
        existing.remove.assert_called_once()
        client.containers.run.assert_called_once()

    def test_no_drift_when_mode_matches(self, tmp_path):
        # Existing container already in the desired (no-TLS, upstream-trusting,
        # directory) mode: reuse it.
        existing = MagicMock()
        existing.attrs = {
            "Config": {
                "Cmd": [
                    "--entrypoints.web.address=:80",
                    "--entrypoints.web.forwardedHeaders.insecure=true",
                    "--providers.file.directory=/etc/traefik/dynamic",
                ]
            }
        }
        existing.status = "running"
        client = MagicMock()
        client.containers.get.return_value = existing
        system_ops._ensure_traefik(client, _traefik_settings(tmp_path, False))
        existing.remove.assert_not_called()
        client.containers.run.assert_not_called()

    def test_plain_http_mode_does_not_trust_forwarded_headers(self, tmp_path):
        # public_scheme = "http": nothing terminates TLS in front, so the :80
        # entrypoint is directly exposed and must not believe a client-supplied
        # X-Forwarded-Proto (which would forge a "secure" request).
        client = self._client_no_container()
        system_ops._ensure_traefik(
            client, _traefik_settings(tmp_path, False, public_scheme="http")
        )
        cmd = client.containers.run.call_args[1]["command"]
        assert client.containers.run.call_args[1]["ports"] == {"80/tcp": 80}
        assert not any("forwardedHeaders" in a for a in cmd)

    def test_team_https_override_trusts_forwarded_headers(self, tmp_path):
        # Mixed deployment: global public_scheme = "http" (LAN team) but one
        # team sits behind a TLS-terminating upstream (Cloudflare tunnel). The
        # shared web entrypoint must trust X-Forwarded-* so the tunnel's
        # X-Forwarded-Proto: https survives for that team.
        client = self._client_no_container()
        system_ops._ensure_traefik(
            client,
            _traefik_settings(
                tmp_path, False, public_scheme="http", team_public_scheme="https"
            ),
        )
        cmd = client.containers.run.call_args[1]["command"]
        assert "--entrypoints.web.forwardedHeaders.insecure=true" in cmd

    def test_drift_recreates_when_public_scheme_drops_tls(self, tmp_path):
        # Container was built for an upstream terminator (forwarded headers
        # trusted); the operator has since set public_scheme = "http".
        existing = MagicMock()
        existing.attrs = {
            "Config": {
                "Cmd": [
                    "--entrypoints.web.address=:80",
                    "--entrypoints.web.forwardedHeaders.insecure=true",
                    "--providers.file.directory=/etc/traefik/dynamic",
                ]
            }
        }
        existing.status = "running"
        client = MagicMock()
        client.containers.get.return_value = existing
        system_ops._ensure_traefik(
            client, _traefik_settings(tmp_path, False, public_scheme="http")
        )
        existing.stop.assert_called_once()
        existing.remove.assert_called_once()
        cmd = client.containers.run.call_args[1]["command"]
        assert not any("forwardedHeaders" in a for a in cmd)


def _env_settings(routing_mode, tls):
    team = TeamSettings(team_id="1", hostname="dev.example.com")
    return Settings(
        routing_mode=routing_mode,
        routing_tls=tls,
        teams={"1": team},
    )


class TestBuildEnvTraefikLabels:
    """A3: single source of an environment's Traefik routing labels."""

    ENV = "18.0"  # slug "180"
    ROUTER = "oduflow-1-180"

    def _labels(self, routing_mode, tls):
        settings = _env_settings(routing_mode, tls)
        return build_env_traefik_labels(settings, settings.teams["1"], self.ENV)

    def test_port_mode_has_no_traefik_labels(self):
        assert self._labels("port", False) == {}
        assert self._labels("port", True) == {}

    def test_no_tls_uses_web_entrypoint(self):
        labels = self._labels("traefik", False)
        assert labels["traefik.enable"] == "true"
        assert (
            labels[f"traefik.http.routers.{self.ROUTER}.rule"]
            == "Host(`180.dev.example.com`)"
        )
        assert (
            labels[f"traefik.http.services.{self.ROUTER}.loadbalancer.server.port"]
            == "8069"
        )
        assert labels["traefik.docker.network"] == "oduflow-1-net"
        assert labels[f"traefik.http.routers.{self.ROUTER}.entrypoints"] == "web"
        assert f"traefik.http.routers.{self.ROUTER}.tls" not in labels

    def test_tls_uses_websecure_and_certresolver(self):
        labels = self._labels("traefik", True)
        assert labels[f"traefik.http.routers.{self.ROUTER}.entrypoints"] == "websecure"
        assert labels[f"traefik.http.routers.{self.ROUTER}.tls"] == "true"
        assert (
            labels[f"traefik.http.routers.{self.ROUTER}.tls.certresolver"]
            == "letsencrypt"
        )

    def test_reusable_short_hostname_replaces_branch_slug(self):
        settings = _env_settings("traefik", True)
        labels = build_env_traefik_labels(
            settings, settings.teams["1"], self.ENV, "dev3"
        )

        assert (
            labels[f"traefik.http.routers.{self.ROUTER}.rule"]
            == "Host(`dev3.example.com`)"
        )


def test_self_signed_dynamic_and_environment_routes(tmp_path):
    settings = _traefik_settings(
        tmp_path,
        True,
        [ExtraRoute(name="extra", host="extra.example.com", url="http://10.0.0.1:80")],
    )
    settings = replace(settings, routing_tls_auto=False)
    cfg = tmp_path / "traefik.yml"
    system_ops._write_traefik_dynamic_config(settings, str(cfg))
    for router in json.loads(cfg.read_text())["http"]["routers"].values():
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"] == {}
    labels = build_env_traefik_labels(settings, settings.teams["1"], "main")
    assert labels["traefik.http.routers.oduflow-1-main.tls"] == "true"
    assert not any("certresolver" in key for key in labels)


# Modes: "acme" = tls = true (auto resolver), "manual" = tls = {} with an
# acme_email (resolver declared, assigned only explicitly), "manual_noacme" =
# tls = {} without acme_email (HTTPS, no ACME at all), "http" = tls = false.
_TLS_MODES = ["acme", "manual", "manual_noacme", "http"]


def _mode_settings(settings, mode):
    return replace(
        settings,
        routing_tls=mode != "http",
        routing_tls_auto=mode == "acme",
        acme_email="" if mode == "manual_noacme" else "admin@example.com",
    )


def _resolver_declared(mode):
    return mode in ("acme", "manual")


@pytest.mark.parametrize("old_mode", _TLS_MODES)
@pytest.mark.parametrize("new_mode", _TLS_MODES)
def test_tls_mode_transition(tmp_path, old_mode, new_mode):
    settings = _mode_settings(_traefik_settings(tmp_path, True), old_mode)
    client = TestEnsureTraefik()._client_no_container()
    system_ops._ensure_traefik(client, settings)
    old_kwargs = client.containers.run.call_args.kwargs
    existing = MagicMock()
    existing.status = "running"
    existing.attrs = {"Config": {"Cmd": old_kwargs["command"]}}
    client.containers.get.side_effect = None
    client.containers.get.return_value = existing
    client.containers.run.reset_mock()
    client.volumes.reset_mock()
    client.volumes.get.side_effect = None
    acme_volume = MagicMock()
    client.volumes.get.return_value = acme_volume
    settings = _mode_settings(settings, new_mode)
    system_ops._ensure_traefik(client, settings)
    # The container is recreated only on command drift: the HTTP->HTTPS
    # redirect (tls on/off) or the declared resolver changed. acme <-> manual
    # share the same command, so the container survives that switch.
    recreate = (old_mode == "http") != (new_mode == "http") or _resolver_declared(
        old_mode
    ) != _resolver_declared(new_mode)
    if recreate:
        existing.remove.assert_called_once()
        kwargs = client.containers.run.call_args.kwargs
    else:
        existing.remove.assert_not_called()
        client.containers.run.assert_not_called()
        kwargs = old_kwargs
    assert ("443/tcp" in kwargs["ports"]) == (new_mode != "http")
    assert any("redirections" in arg for arg in kwargs["command"]) == (
        new_mode != "http"
    )
    assert any("certificatesresolvers" in arg for arg in kwargs["command"]) == (
        _resolver_declared(new_mode)
    )
    assert (settings.traefik_acme_volume in kwargs["volumes"]) == _resolver_declared(
        new_mode
    )
    if not _resolver_declared(new_mode):
        # Disabling ACME stops mounting the store but never deletes it: the
        # issued certificates and the account key survive a later re-enable.
        client.volumes.get.assert_not_called()
        client.volumes.create.assert_not_called()
    acme_volume.remove.assert_not_called()
    client.volumes.remove.assert_not_called()
    # Managed routes reference the resolver only in auto mode: in manual mode
    # it is declared but left to explicitly configured (drop-in) routes.
    dynamic = json.loads((tmp_path / "traefik-dynamic" / "oduflow.yml").read_text())
    router = dynamic["http"]["routers"]["oduflow-team-1"]
    if new_mode == "http":
        assert router["entryPoints"] == ["web"]
    else:
        assert router["entryPoints"] == ["websecure"]
        assert router["tls"] == (
            {"certResolver": "letsencrypt"} if new_mode == "acme" else {}
        )
    env_labels = build_env_traefik_labels(settings, settings.teams["1"], "main")
    assert any("certresolver" in key for key in env_labels) == (new_mode == "acme")


@pytest.mark.parametrize(
    "mode,expected",
    [("acme", True), ("manual", True), ("manual_noacme", False), ("http", False)],
)
def test_acme_enabled_property(tmp_path, mode, expected):
    settings = _mode_settings(_traefik_settings(tmp_path, True), mode)
    assert settings.acme_enabled is expected
    # Port mode never declares a resolver, whatever the email says.
    assert replace(settings, routing_mode="port").acme_enabled is False


# ---------------------------------------------------------------------------
# Internal probes of Oduflow's own public URLs
# ---------------------------------------------------------------------------


def _probe_settings(tmp_path, mode):
    """Settings for each routing/TLS combination the probes must cope with."""
    if mode == "port":
        return replace(_traefik_settings(tmp_path, True), routing_mode="port")
    settings = _traefik_settings(tmp_path, mode != "http")
    return replace(settings, routing_tls_auto=mode == "acme")


@pytest.mark.parametrize(
    "mode,expected",
    [("acme", False), ("self_signed", True), ("http", False), ("port", False)],
)
def test_uses_default_tls_cert(tmp_path, mode, expected):
    assert _probe_settings(tmp_path, mode).uses_default_tls_cert is expected


@pytest.mark.parametrize("mode", ["acme", "http", "port"])
def test_probe_context_verifies_by_default(tmp_path, mode):
    """Anything with a real trust anchor keeps full certificate verification."""
    assert env_ops.public_url_ssl_context(_probe_settings(tmp_path, mode)) is None


def test_probe_context_skips_verification_for_default_cert(tmp_path):
    """`tls = {}` serves a self-signed certificate: nothing to verify against,
    so a verifying probe would fail the handshake on every call."""
    context = env_ops.public_url_ssl_context(_probe_settings(tmp_path, "self_signed"))
    assert context is not None
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


def _https_response():
    response = MagicMock()
    response.status = 200
    response.headers = {}
    response.read.return_value = b"{}"
    response.__enter__ = lambda self: self
    response.__exit__ = lambda self, *exc: False
    return response


@pytest.mark.parametrize("mode,verifies", [("self_signed", False), ("acme", True)])
def test_http_request_to_odoo_probe_context(tmp_path, mode, verifies):
    settings = _probe_settings(tmp_path, mode)
    team = settings.teams["1"]
    with (
        patch(
            "oduflow.docker_ops.env_ops.get_env_base_url",
            return_value=("https://main.dev.example.com", "main.dev.example.com"),
        ),
        patch(
            "oduflow.url_safety.safe_urlopen", return_value=_https_response()
        ) as mock_open,
    ):
        result = odoo_ops.http_request_to_odoo(settings, team, "main", "/web/health")

    assert result["status_code"] == 200
    context = mock_open.call_args.kwargs["context"]
    assert (context is None) is verifies


@pytest.mark.parametrize("mode,verifies", [("self_signed", False), ("acme", True)])
def test_wait_for_odoo_ready_probe_context(tmp_path, mode, verifies):
    settings = _probe_settings(tmp_path, mode)
    team = settings.teams["1"]
    with (
        patch(
            "oduflow.docker_ops.env_ops.get_env_base_url",
            return_value=("https://main.dev.example.com", "main.dev.example.com"),
        ),
        patch("urllib.request.urlopen", return_value=_https_response()) as mock_open,
    ):
        assert env_ops.wait_for_odoo_ready(settings, team, "main") is True

    context = mock_open.call_args.kwargs["context"]
    assert (context is None) is verifies


# ---------------------------------------------------------------------------
# Stack prerequisites on a preserved Traefik proxy
# ---------------------------------------------------------------------------


class ProxyDocker:
    """Stateful Traefik container and certificate store, created like Docker."""

    def __init__(self, settings, *, proxy_mode=None, status="running"):
        self.settings = settings
        self.client = MagicMock()
        self.containers = {}
        self.volumes = set()
        self.client.containers.get.side_effect = self._get
        self.client.containers.run.side_effect = self._run
        self.client.volumes.get.side_effect = self._get_volume
        self.client.volumes.create.side_effect = lambda name, **_: self.volumes.add(
            name
        )
        self.client.networks.get.side_effect = docker.errors.NotFound("none")
        if proxy_mode is not None:
            self.proxy = self._create(**_fresh_proxy_kwargs(settings, proxy_mode))
            self.proxy.status = status
            if _resolver_declared(proxy_mode):
                self.volumes.add(settings.traefik_acme_volume)
        self.client.reset_mock()

    def _get(self, name):
        try:
            return self.containers[name]
        except KeyError:
            raise docker.errors.NotFound(name) from None

    def _get_volume(self, name):
        if name not in self.volumes:
            raise docker.errors.NotFound(name)
        return MagicMock(name=name)

    def _create(self, *, name, command, volumes, **_):
        proxy = MagicMock()
        proxy.name = name
        proxy.status = "running"
        proxy.attrs = {
            "Config": {"Cmd": list(command)},
            "Mounts": [
                {"Type": "bind", "Source": source, "Destination": spec["bind"]}
                if source.startswith("/")
                else {"Type": "volume", "Name": source, "Destination": spec["bind"]}
                for source, spec in volumes.items()
            ],
        }

        def start():
            proxy.status = "running"

        def remove(**_):
            self.containers.pop(name, None)

        proxy.start.side_effect = start
        proxy.remove.side_effect = remove
        self.containers[name] = proxy
        return proxy

    def _run(self, image, **kwargs):
        return self._create(**kwargs)


def _fresh_proxy_kwargs(settings, mode):
    """The ``containers.run`` arguments Oduflow uses for a proxy in *mode*."""
    import tempfile

    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("none")
    client.volumes.get.side_effect = docker.errors.NotFound("none")
    client.networks.get.side_effect = docker.errors.NotFound("none")
    with tempfile.TemporaryDirectory() as seed:
        system_ops._ensure_traefik(
            client,
            replace(_mode_settings(settings, mode), etc_dir=seed),
            serving_http=False,
        )
    return client.containers.run.call_args.kwargs


def _check(fake, settings):
    with patch.object(system_ops, "get_client", return_value=fake.client):
        system_ops.check_traefik_for_stack(settings)


class TestStackTraefikGuard:
    @pytest.mark.parametrize("proxy_mode", _TLS_MODES)
    @pytest.mark.parametrize("settings_mode", _TLS_MODES)
    def test_proxy_must_serve_the_current_routing_settings(
        self, tmp_path, proxy_mode, settings_mode
    ):
        base = _traefik_settings(tmp_path, True)
        fake = ProxyDocker(base, proxy_mode=proxy_mode)
        settings = _mode_settings(base, settings_mode)
        compatible = (proxy_mode == "http") == (settings_mode == "http") and (
            not _resolver_declared(settings_mode) or _resolver_declared(proxy_mode)
        )

        if compatible:
            _check(fake, settings)
        else:
            with pytest.raises(PrerequisiteNotMetError, match="was not applied"):
                _check(fake, settings)
        fake.client.containers.run.assert_not_called()
        fake.client.volumes.create.assert_not_called()
        fake.proxy.start.assert_not_called()
        fake.proxy.stop.assert_not_called()
        fake.proxy.remove.assert_not_called()

    @pytest.mark.parametrize(
        ("case", "message"),
        [
            ("missing_proxy", "is missing"),
            ("stopped_proxy", "not running"),
            ("redirect_substring_only", "does not redirect web to websecure"),
            ("missing_resolver", "does not declare the letsencrypt resolver"),
            ("store_not_mounted", "does not mount the certificate store"),
            ("missing_store_volume", "store volume oduflow-traefik-acme is missing"),
            ("missing_websecure", "no websecure entrypoint"),
        ],
    )
    def test_missing_prerequisites_are_named(self, tmp_path, case, message):
        settings = _mode_settings(_traefik_settings(tmp_path, True), "acme")
        fake = ProxyDocker(settings, proxy_mode="acme")
        cmd = fake.proxy.attrs["Config"]["Cmd"]
        if case == "missing_proxy":
            fake.containers.clear()
        elif case == "stopped_proxy":
            fake.proxy.status = "exited"
        elif case == "redirect_substring_only":
            cmd[:] = [arg for arg in cmd if "redirections" not in arg]
            cmd.append("--entrypoints.web.http.redirections.entryPoint.permanent=true")
        elif case == "missing_resolver":
            cmd[:] = [arg for arg in cmd if "certificatesresolvers" not in arg]
        elif case == "store_not_mounted":
            fake.proxy.attrs["Mounts"] = [
                m for m in fake.proxy.attrs["Mounts"] if m["Destination"] != "/acme"
            ]
        elif case == "missing_store_volume":
            fake.volumes.clear()
        elif case == "missing_websecure":
            cmd[:] = [arg for arg in cmd if "websecure.address" not in arg]

        with pytest.raises(PrerequisiteNotMetError, match=message) as err:
            _check(fake, settings)
        assert "Start Oduflow in HTTP mode" in str(err.value)
        assert "Static routes without the HTTP server" in str(err.value)

    def test_redirect_arguments_are_matched_case_insensitively(self, tmp_path):
        settings = _mode_settings(_traefik_settings(tmp_path, True), "acme")
        fake = ProxyDocker(settings, proxy_mode="acme")
        cmd = fake.proxy.attrs["Config"]["Cmd"]
        cmd[:] = [arg.replace("entryPoint", "entrypoint") for arg in cmd]
        _check(fake, settings)

    @pytest.mark.parametrize("store", ["mounted", "volume_only"])
    def test_manual_certificates_need_the_store_but_not_the_resolver(
        self, tmp_path, store
    ):
        # tls = {} with acme_email declares the resolver and its store, but
        # no managed route references the resolver. Services still mount the
        # store, so the proxy must have it mounted.
        settings = _mode_settings(_traefik_settings(tmp_path, True), "manual")
        fake = ProxyDocker(
            settings, proxy_mode="manual" if store == "mounted" else "manual_noacme"
        )
        fake.volumes.add(settings.traefik_acme_volume)
        cmd = fake.proxy.attrs["Config"]["Cmd"]
        cmd[:] = [arg for arg in cmd if "certificatesresolvers" not in arg]
        if store == "mounted":
            _check(fake, settings)
        else:
            with pytest.raises(
                PrerequisiteNotMetError, match="does not mount the certificate store"
            ) as err:
                _check(fake, settings)
            assert "resolver" not in str(err.value)

    @pytest.mark.parametrize("difference", ["forwarded_headers", "static_routes"])
    def test_forwarded_headers_and_static_routes_alone_do_not_refuse(
        self, tmp_path, difference
    ):
        settings = _mode_settings(_traefik_settings(tmp_path, False), "http")
        fake = ProxyDocker(settings, proxy_mode="http")
        if difference == "forwarded_headers":
            fake.proxy.attrs["Config"]["Cmd"].append(
                "--entrypoints.web.forwardedHeaders.insecure=true"
            )
        else:
            settings = replace(
                settings,
                extra_routes=(ExtraRoute("api", "api.example.com", "http://10.0.0.5"),),
            )
        _check(fake, settings)

    def test_port_mode_needs_no_docker(self, tmp_path):
        settings = replace(_traefik_settings(tmp_path, True), routing_mode="port")
        with patch.object(system_ops, "get_client") as get_client:
            system_ops.check_traefik_for_stack(settings)
        get_client.assert_not_called()

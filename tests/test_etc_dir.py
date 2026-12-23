"""The configurable config directory (``[storage].etc_dir``, specs/0083).

The config dir holds files that containers bind-mount — ``postgresql.conf``,
``postgresql-prod.conf``, ``traefik-dynamic/`` — and the Docker daemon resolves
a bind source on the *host*. When Oduflow itself runs in a container the dir
therefore has to be a path the daemon sees too, exactly like ``data_dir``.
These tests pin how the dir is resolved (explicit > loaded TOML's directory >
first-run probe), that it is a locked key, that startup refuses an unusable
dir, that every container mount follows the Settings value, and the
Docker-out-of-Docker self-mount diagnostic.
"""

import os
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import docker
from oduflow import config_schema, health
from oduflow import settings as settings_mod
from oduflow.docker_ops import client as docker_client
from oduflow.docker_ops import system_ops
from oduflow.errors import ConfigError
from oduflow.settings import Settings, TeamSettings

MINIMAL_TOML = '[team.1]\nhostname = "a.example.com"\n'


@pytest.fixture(autouse=True)
def _reset_default_probe_cache():
    settings_mod._cached_etc_dir = None
    yield
    settings_mod._cached_etc_dir = None


@pytest.fixture
def settings(tmp_path):
    etc = tmp_path / "etc"
    etc.mkdir()
    data = tmp_path / "data"
    data.mkdir()
    team_dir = data / "team_1"
    team_dir.mkdir()
    return Settings(
        base_data_dir=str(data),
        etc_dir=str(etc),
        routing_mode="traefik",
        routing_tls=False,
        teams={"1": TeamSettings(team_id="1", data_dir=str(team_dir))},
    )


# ---------------------------------------------------------------------------
# resolution
# ---------------------------------------------------------------------------


class TestResolveEtcDir:
    @pytest.mark.parametrize(
        ("toml_path", "expected"),
        [
            # The two find_toml() locations: byte-for-byte the old probe result,
            # so existing installations see no change.
            ("/etc/oduflow/oduflow.toml", "/etc/oduflow"),
            ("/home/me/.oduflow/conf/oduflow.toml", "/home/me/.oduflow/conf"),
            # ODUFLOW_TOML pointing anywhere relocates the config dir on its own.
            ("/srv/oduflow/etc/oduflow.toml", "/srv/oduflow/etc"),
        ],
    )
    def test_defaults_to_the_loaded_tomls_directory(self, toml_path, expected):
        assert settings_mod.resolve_etc_dir("", toml_path) == expected

    def test_explicit_override_wins(self):
        assert (
            settings_mod.resolve_etc_dir("/host/conf", "/etc/oduflow/oduflow.toml")
            == "/host/conf"
        )

    def test_default_never_consults_the_first_run_probe(self, monkeypatch):
        # The probe answers for a *missing* config; once one exists, where it
        # lives is the only thing that matters.
        monkeypatch.setattr(settings_mod.os, "access", lambda *a: False)
        monkeypatch.setattr(settings_mod.os.path, "expanduser", lambda p: "/home/me")
        assert (
            settings_mod.resolve_etc_dir("", "/etc/oduflow/oduflow.toml")
            == "/etc/oduflow"
        )
        assert settings_mod._cached_etc_dir is None

    def test_without_a_toml_path_falls_back_to_the_first_run_probe(self, monkeypatch):
        monkeypatch.setattr(settings_mod, "_resolve_etc_dir", lambda: "/probe")
        assert settings_mod.resolve_etc_dir("", "") == "/probe"

    def test_from_raw_plumbs_the_storage_key(self, tmp_path):
        raw = {
            "team": {"1": {"hostname": "a.example.com"}},
            "storage": {"etc_dir": str(tmp_path / "conf")},
        }
        s = Settings.from_raw(raw, "/etc/oduflow/oduflow.toml")
        assert s.etc_dir == str(tmp_path / "conf")

    def test_from_raw_defaults_to_the_toml_directory(self, tmp_path):
        raw = {"team": {"1": {"hostname": "a.example.com"}}}
        cfg = tmp_path / "somewhere" / "oduflow.toml"
        s = Settings.from_raw(raw, str(cfg))
        assert s.etc_dir == str(cfg.parent)


class TestFirstRunBootstrap:
    def test_bootstrap_uses_the_probe_and_the_loaded_config_agrees(
        self, tmp_path, monkeypatch
    ):
        """First run: nothing is loaded yet, so the config goes where the
        writability probe says (``/etc/oduflow`` else ``~/.oduflow/conf``) —
        and once it is there, resolving from the loaded file gives the same
        directory. Bootstrap behaviour is unchanged by the new default."""
        import oduflow.server as server

        probe_dir = tmp_path / "probe"
        monkeypatch.setattr("oduflow.settings._resolve_etc_dir", lambda: str(probe_dir))

        dest = server._bootstrap_config()

        assert Path(dest) == probe_dir / "oduflow.toml"
        loaded = Settings.from_toml(dest)
        assert loaded.etc_dir == str(probe_dir)


# ---------------------------------------------------------------------------
# schema + startup validation
# ---------------------------------------------------------------------------


class TestSchemaAndValidation:
    def test_registered_as_locked_like_data_dir(self):
        found = config_schema.find_field(("storage", "etc_dir"))
        assert found is not None
        group, field = found
        assert group.id == "storage"
        assert field.apply == config_schema.LOCKED
        data_dir = config_schema.find_field(("storage", "data_dir"))
        assert data_dir is not None and data_dir[1].apply == field.apply

    def _server_with_config(self, monkeypatch, tmp_path, text):
        import oduflow.server as server

        cfg = tmp_path / "oduflow.toml"
        cfg.write_text(text, encoding="utf-8")
        monkeypatch.setattr(server, "find_toml", lambda: str(cfg))
        monkeypatch.setattr(server, "_settings", None)
        monkeypatch.setattr(settings_mod, "_cached_data_dir", str(tmp_path))
        monkeypatch.setattr(server._locks, "lock_dir", str(tmp_path / ".locks"))
        return server

    def test_missing_dir_is_one_clear_line(self, monkeypatch, tmp_path):
        missing = tmp_path / "nope"
        server = self._server_with_config(
            monkeypatch,
            tmp_path,
            MINIMAL_TOML + f'[storage]\netc_dir = "{missing}"\n',
        )
        with pytest.raises(ConfigError) as exc:
            server._get_settings()
        message = str(exc.value)
        assert str(missing) in message
        assert "does not exist" in message
        assert "[storage].etc_dir" in message

    @pytest.mark.skipif(os.geteuid() == 0, reason="root ignores mode bits")
    def test_read_only_dir_is_one_clear_line(self, monkeypatch, tmp_path):
        ro = tmp_path / "ro"
        ro.mkdir()
        ro.chmod(0o500)
        try:
            server = self._server_with_config(
                monkeypatch,
                tmp_path,
                MINIMAL_TOML + f'[storage]\netc_dir = "{ro}"\n',
            )
            with pytest.raises(ConfigError, match="not writable"):
                server._get_settings()
        finally:
            ro.chmod(0o700)

    def test_server_config_does_not_leak_lock_directory(self, monkeypatch, tmp_path):
        import oduflow.server as server

        original = server._locks.lock_dir
        with monkeypatch.context() as scoped:
            self._server_with_config(scoped, tmp_path, MINIMAL_TOML)
            server._get_settings()
            assert server._locks.lock_dir == str(tmp_path / ".locks")
        assert server._locks.lock_dir == original

    def test_default_dir_passes(self, monkeypatch, tmp_path):
        server = self._server_with_config(monkeypatch, tmp_path, MINIMAL_TOML)
        assert server._get_settings().etc_dir == str(tmp_path)

    def test_console_refuses_a_dir_that_would_brick_startup(self, tmp_path):
        """The console dry-runs the boot parser, so it must refuse what boot
        refuses — otherwise Raw TOML can save a config the next start rejects."""
        from oduflow import config_store

        missing = tmp_path / "nope"
        with pytest.raises(ConfigError, match="does not exist"):
            config_store.validate_text(
                MINIMAL_TOML + f'[storage]\netc_dir = "{missing}"\n',
                str(tmp_path / "oduflow.toml"),
                http=False,
            )
        missing.mkdir()
        config_store.validate_text(
            MINIMAL_TOML + f'[storage]\netc_dir = "{missing}"\n',
            str(tmp_path / "oduflow.toml"),
            http=False,
        )


class TestLegacyConfigDirWarning:
    """The config dir used to be the probe's answer regardless of where the
    TOML lived, so an ODUFLOW_TOML outside the two standard locations moves it
    on upgrade — and would silently orphan license.key, branding and tuning."""

    def test_names_the_files_left_behind(self, tmp_path, monkeypatch, caplog):
        legacy = tmp_path / "legacy"
        legacy.mkdir()
        (legacy / "license.key").write_text("x")
        (legacy / "traefik-dynamic").mkdir()
        new = tmp_path / "new"
        new.mkdir()
        monkeypatch.setattr(settings_mod, "_cached_etc_dir", str(legacy))
        with caplog.at_level("WARNING", logger="oduflow"):
            orphaned = settings_mod.warn_if_legacy_etc_dir(str(new))
        assert orphaned == ["license.key", "traefik-dynamic"]
        assert str(legacy) in caplog.text
        assert "[storage].etc_dir" in caplog.text

    def test_silent_when_the_dir_did_not_move(self, tmp_path, monkeypatch, caplog):
        (tmp_path / "license.key").write_text("x")
        monkeypatch.setattr(settings_mod, "_cached_etc_dir", str(tmp_path))
        with caplog.at_level("WARNING", logger="oduflow"):
            assert settings_mod.warn_if_legacy_etc_dir(str(tmp_path)) == []
        assert not caplog.records

    def test_silent_when_the_new_dir_already_has_the_file(
        self, tmp_path, monkeypatch, caplog
    ):
        legacy = tmp_path / "legacy"
        legacy.mkdir()
        (legacy / "license.key").write_text("old")
        new = tmp_path / "new"
        new.mkdir()
        (new / "license.key").write_text("moved")
        monkeypatch.setattr(settings_mod, "_cached_etc_dir", str(legacy))
        with caplog.at_level("WARNING", logger="oduflow"):
            assert settings_mod.warn_if_legacy_etc_dir(str(new)) == []
        assert not caplog.records


# ---------------------------------------------------------------------------
# every container mount follows settings.etc_dir
# ---------------------------------------------------------------------------


def _absent_client():
    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("absent")
    client.volumes.get.side_effect = docker.errors.NotFound("absent")
    return client


class TestContainerMounts:
    @pytest.fixture(autouse=True)
    def _skip_collation_io(self, monkeypatch):
        monkeypatch.setattr(system_ops, "_admit_pg_container", MagicMock())

    @pytest.fixture(autouse=True)
    def _poison_module_global(self):
        # If any consumer still asked the module-level probe instead of the
        # Settings value, this is the path it would get.
        settings_mod._cached_etc_dir = "/definitely/not/this"
        yield

    def test_dev_pg_mounts_postgresql_conf_from_etc_dir(self, settings):
        conf = Path(settings.etc_dir) / "postgresql.conf"
        conf.write_text("# KEEP\n")
        client = _absent_client()
        system_ops._ensure_pg_container(client, settings, {})
        volumes = client.containers.run.call_args.kwargs["volumes"]
        assert volumes[str(conf)] == {
            "bind": "/etc/postgresql/postgresql.conf",
            "mode": "ro",
        }
        assert not any(h.startswith("/definitely") for h in volumes)

    def test_dev_pg_falls_back_to_the_bundled_conf_when_etc_has_none(self, settings):
        client = _absent_client()
        system_ops._ensure_pg_container(client, settings, {})
        volumes = client.containers.run.call_args.kwargs["volumes"]
        (source,) = [
            h for h, v in volumes.items() if v["bind"].endswith("postgresql.conf")
        ]
        assert source == str(system_ops._BUNDLED_PG_CONF)

    def test_prod_pg_mounts_postgresql_prod_conf_from_etc_dir(self, settings):
        client = _absent_client()
        with patch("oduflow.wal_monitor.assert_writable"):
            system_ops._ensure_prod_pg_container(client, settings, {})
        volumes = client.containers.run.call_args.kwargs["volumes"]
        expected = str(Path(settings.etc_dir) / "postgresql-prod.conf")
        assert volumes[expected]["bind"] == "/etc/postgresql/postgresql.conf"
        assert Path(expected).is_file()

    def test_traefik_mounts_the_dynamic_dir_from_etc_dir(self, settings):
        client = _absent_client()
        system_ops._ensure_traefik(client, settings)
        volumes = client.containers.run.call_args.kwargs["volumes"]
        dyn = str(Path(settings.etc_dir) / "traefik-dynamic")
        assert volumes[dyn] == {"bind": "/etc/traefik/dynamic", "mode": "ro"}
        assert (Path(dyn) / "oduflow.yml").is_file()

    def test_resolve_conf_has_no_module_level_fallback(self):
        assert not hasattr(system_ops, "_get_etc_dir")


# ---------------------------------------------------------------------------
# Docker-out-of-Docker reachability diagnostic
# ---------------------------------------------------------------------------


def _self_client(mounts, hostname="abc123"):
    me = MagicMock()
    me.attrs = {"Mounts": mounts}
    client = MagicMock()

    def _get(name):
        if name == hostname:
            return me
        raise docker.errors.NotFound("nf")

    client.containers.get.side_effect = _get
    return client


def _same_path_bind(path):
    return {"Type": "bind", "Source": path, "Destination": path}


class TestSelfMountCheck:
    @pytest.fixture(autouse=True)
    def _in_container(self, monkeypatch):
        monkeypatch.setenv("HOSTNAME", "abc123")
        with (
            patch("oduflow.self_update.in_container", return_value=True),
            patch.object(docker_client, "_own_container_id", return_value=""),
        ):
            yield

    def test_off_on_a_plain_host(self, settings):
        with patch("oduflow.self_update.in_container", return_value=False):
            result = health._check_self_mounts(MagicMock(), settings)
        assert result["status"] == "off"

    def test_ok_when_both_dirs_are_bound_from_the_same_host_path(self, settings):
        client = _self_client(
            [_same_path_bind(settings.base_data_dir), _same_path_bind(settings.etc_dir)]
        )
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "ok"
        assert "etc_dir" in result["detail"]

    def test_ok_when_both_dirs_are_inside_one_same_path_bind(self, settings):
        parent = os.path.dirname(settings.base_data_dir)
        client = _self_client([_same_path_bind(parent)])
        assert health._check_self_mounts(client, settings)["status"] == "ok"

    def test_warns_on_a_named_volume_for_data_dir(self, settings):
        # The docs' old compose example: `oduflow_data:/srv/oduflow`. The
        # daemon resolves /srv/oduflow/... on the host, where it does not exist.
        client = _self_client(
            [
                {
                    "Type": "volume",
                    "Name": "oduflow_data",
                    "Source": "/var/lib/docker/volumes/oduflow_data/_data",
                    "Destination": settings.base_data_dir,
                },
                _same_path_bind(settings.etc_dir),
            ]
        )
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert "data_dir is on a Docker volume" in result["detail"]
        assert "etc_dir" not in result["detail"]
        # /healthz is public: no host paths in the public detail.
        assert settings.base_data_dir not in result["detail"]

    def test_warns_on_a_named_volume_for_etc_dir(self, settings):
        # The docs' old compose example: `oduflow_etc:/etc/oduflow` — exactly
        # the trap that made oduflow-db parse a directory as postgresql.conf.
        client = _self_client(
            [
                _same_path_bind(settings.base_data_dir),
                {
                    "Type": "volume",
                    "Name": "oduflow_etc",
                    "Source": "/var/lib/docker/volumes/oduflow_etc/_data",
                    "Destination": settings.etc_dir,
                },
            ]
        )
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert "etc_dir is on a Docker volume" in result["detail"]
        assert "data_dir" not in result["detail"]
        assert settings.etc_dir not in result["detail"]

    def test_warns_when_etc_dir_host_path_differs(self, settings):
        client = _self_client(
            [
                _same_path_bind(settings.base_data_dir),
                {
                    "Type": "bind",
                    "Source": "/Users/me/oduflow-conf",
                    "Destination": settings.etc_dir,
                },
            ]
        )
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert "etc_dir is bound from a different host path" in result["detail"]
        assert "/Users/me" not in result["detail"]

    def test_warns_when_etc_dir_is_in_the_writable_layer(self, settings):
        # The docs' old minimal example mounted the data dir only: oduflow.toml
        # and the generated postgresql.conf lived in the container's own layer.
        client = _self_client([_same_path_bind(settings.base_data_dir)])
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert (
            "etc_dir is inside the Oduflow container's writable layer"
            in (result["detail"])
        )

    def test_reports_both_dirs_when_both_are_wrong(self, settings):
        client = _self_client([])
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert "data_dir" in result["detail"] and "etc_dir" in result["detail"]

    @pytest.mark.parametrize("mounted", ["none", "data_only"])
    def test_diagnostics_still_warn_where_routing_refuses_the_hostname(
        self, settings, mounted
    ):
        # The hostname-only match is too weak to route traffic to, but the
        # mount check must still name the container's missing mounts.
        mounts = [] if mounted == "none" else [_same_path_bind(settings.base_data_dir)]
        client = _self_client(mounts)
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "warn"
        assert "etc_dir" in result["detail"]
        assert ("data_dir" in result["detail"]) == (mounted == "none")
        assert (
            docker_client.find_own_container_for_routing(
                client, mount_paths=(settings.base_data_dir, settings.etc_dir)
            )
            is None
        )

    @pytest.mark.parametrize("weakness", ["other_hostname", "twin_mounts"])
    def test_diagnostics_accept_a_hostname_match_that_routing_refuses(
        self, settings, monkeypatch, weakness
    ):
        # Diagnostic discovery stays permissive. Routing refuses the same
        # container when its reported hostname differs or when another running
        # container mounts the same directories.
        monkeypatch.setattr(docker_client.socket, "gethostname", lambda: "abc123")
        mounts = [
            _same_path_bind(settings.base_data_dir),
            _same_path_bind(settings.etc_dir),
        ]
        client = _self_client(mounts)
        me = client.containers.get("abc123")
        me.id = "a" * 64
        me.status = "running"
        me.attrs["Config"] = {
            "Hostname": "other" if weakness == "other_hostname" else "abc123"
        }
        twin = MagicMock(id="c" * 64)
        twin.attrs = {"Mounts": mounts if weakness == "twin_mounts" else []}
        client.containers.list.return_value = [me, twin]
        routing = (settings.base_data_dir, settings.etc_dir)

        assert health._check_self_mounts(client, settings)["status"] == "ok"
        assert (
            docker_client.find_own_container_for_routing(client, mount_paths=routing)
            is None
        )
        # Control: without the weakness, routing accepts the same container.
        me.attrs["Config"]["Hostname"] = "abc123"
        twin.attrs["Mounts"] = []
        assert (
            docker_client.find_own_container_for_routing(client, mount_paths=routing)
            is me
        )

    def test_identifies_itself_by_container_id_when_the_hostname_does_not(
        self, settings, monkeypatch
    ):
        # Compose sets the hostname to the *service* name and names the
        # container <project>-oduflow-1, so neither resolves to a container.
        # The ID read from /proc does, which is what keeps the check from
        # silently going "off" on the deployment the docs recommend.
        cid = "a" * 64
        monkeypatch.setenv("HOSTNAME", "oduflow")
        client = _self_client(
            [
                _same_path_bind(settings.base_data_dir),
                _same_path_bind(settings.etc_dir),
            ],
            hostname=cid,
        )
        with patch.object(docker_client, "_own_container_id", return_value=cid):
            assert health._check_self_mounts(client, settings)["status"] == "ok"

    def test_off_when_own_container_is_not_found(self, settings):
        client = _self_client([], hostname="someone-else")
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "off"
        assert "not verified" in result["detail"]

    @pytest.mark.parametrize("both_mount_paths", [False, True])
    def test_identifies_member_when_mountinfo_names_the_namespace_owner(
        self, settings, both_mount_paths
    ):
        owner_id = "a" * 64
        member_id = "b" * 64
        owner = MagicMock(id=owner_id, short_id=owner_id[:12])
        owner.name = "project-sidecar-1"
        owner.attrs = {"Mounts": None}
        member = MagicMock(id=member_id)
        member.attrs = {
            "HostConfig": {"NetworkMode": f"container:{owner_id}"},
            "Mounts": [
                _same_path_bind(settings.base_data_dir),
                _same_path_bind(settings.etc_dir),
            ],
        }
        if both_mount_paths:
            owner.attrs["Mounts"] = member.attrs["Mounts"]
        unrelated = MagicMock(id="c" * 64)
        unrelated.attrs = {
            "HostConfig": member.attrs["HostConfig"],
            "Mounts": [_same_path_bind(settings.etc_dir)],
        }
        client = MagicMock()
        client.containers.get.side_effect = {
            owner_id: owner,
            member_id: member,
        }.__getitem__
        client.containers.list.return_value = [owner, unrelated, member]
        with patch.object(docker_client, "_own_container_id", return_value=owner_id):
            result = health._check_self_mounts(client, settings)
        if both_mount_paths:
            assert result["status"] == "off"
            client.containers.get.assert_called_once_with(owner_id)
        else:
            assert result["status"] == "ok"
            client.containers.get.assert_called_with(member_id)

    def test_off_when_inspecting_own_container_raises(self, settings):
        client = MagicMock()
        client.containers.get.side_effect = RuntimeError("daemon gone")
        result = health._check_self_mounts(client, settings)
        assert result["status"] == "off"

    def test_startup_warning_names_host_paths_and_both_fixes(self, settings, caplog):
        client = _self_client(
            [
                {
                    "Type": "bind",
                    "Source": "/Users/me/oduflow",
                    "Destination": settings.base_data_dir,
                },
                {
                    "Type": "volume",
                    "Name": "oduflow_etc",
                    "Source": "/var/lib/docker/volumes/oduflow_etc/_data",
                    "Destination": settings.etc_dir,
                },
            ]
        )
        with (
            patch("oduflow.docker_ops.client.get_client", return_value=client),
            caplog.at_level("WARNING", logger="oduflow"),
        ):
            assert health.warn_if_dirs_unreachable(settings) == "warn"
        message = "\n".join(r.getMessage() for r in caplog.records)
        assert "Docker-out-of-Docker mount check" in message
        assert "/Users/me/oduflow" in message
        assert f"-v {settings.base_data_dir}:{settings.base_data_dir}" in message
        assert f"-v {settings.etc_dir}:{settings.etc_dir}" in message
        assert "[storage].etc_dir" in message

    def test_startup_check_is_silent_when_ok(self, settings, caplog):
        client = _self_client(
            [_same_path_bind(settings.base_data_dir), _same_path_bind(settings.etc_dir)]
        )
        with (
            patch("oduflow.docker_ops.client.get_client", return_value=client),
            caplog.at_level("WARNING", logger="oduflow"),
        ):
            assert health.warn_if_dirs_unreachable(settings) == "ok"
        assert not caplog.records

    def test_startup_check_never_raises(self, settings):
        with patch(
            "oduflow.docker_ops.client.get_client",
            side_effect=RuntimeError("no docker"),
        ):
            assert health.warn_if_dirs_unreachable(settings) is None

    def test_startup_check_runs_before_infrastructure_is_created(self, settings):
        import oduflow.server as server

        order = []
        with (
            patch.object(server, "_apply_agent_feedback"),
            patch.object(server, "_apply_branding"),
            patch.object(server, "_copy_bundled_configs"),
            patch("oduflow.prereqs.ensure_fuse_overlayfs"),
            patch("oduflow.prereqs.ensure_rsync"),
            patch.object(
                health,
                "warn_if_dirs_unreachable",
                side_effect=lambda s: order.append("check"),
            ),
            patch.object(
                server.system_ops,
                "init_system",
                side_effect=lambda s, **kwargs: order.append("init"),
            ) as init,
            patch("oduflow.backup_ops.register_pre_update_hook"),
            patch.object(server.git_ops, "ensure_ssh_key", return_value=False),
            patch.object(server, "_managed_bundled_files", return_value=[]),
            patch.object(server.env_ops, "reconcile_overlay_mounts", return_value=[]),
            patch("oduflow.telemetry.record_startup", return_value="id"),
        ):
            server._ensure_initialized(settings, serving_http=False)
        init.assert_called_once_with(settings, serving_http=False)
        assert order == ["check", "init"]

    def test_collect_health_reports_but_does_not_degrade(self, settings):
        health._cache["result"] = None
        client = _self_client(
            [
                {
                    "Type": "volume",
                    "Name": "oduflow_etc",
                    "Source": "/var/lib/docker/volumes/oduflow_etc/_data",
                    "Destination": settings.etc_dir,
                },
                _same_path_bind(settings.base_data_dir),
            ]
        )
        running = MagicMock()
        running.status = "running"
        running.exec_run.return_value = (0, b"")
        get = client.containers.get.side_effect

        def _get(name):
            if name in (settings.shared_db_container, settings.traefik_container):
                return running
            return get(name)

        client.containers.get.side_effect = _get
        client.containers.list.return_value = []
        with (
            patch("oduflow.docker_ops.client.get_client", return_value=client),
            patch.object(health, "_check_overlays", return_value={"status": "ok"}),
        ):
            result = health.collect_health(settings, force=True)
        health._cache["result"] = None
        assert result["checks"]["self_mounts"]["status"] == "warn"
        assert result["ok"] is True


def test_container_id_is_read_from_mountinfo(tmp_path, monkeypatch):
    cid = "b" * 64
    mountinfo = tmp_path / "mountinfo"
    mountinfo.write_text(
        "1 2 0:1 / / rw - overlay overlay rw\n"
        f"3 1 8:1 /var/lib/docker/containers/{cid}/resolv.conf /etc/resolv.conf "
        "rw - ext4 /dev/sda1 rw\n"
    )
    real_open = open

    def _open(path, *a, **kw):
        if path == "/proc/self/mountinfo":
            return real_open(mountinfo, *a, **kw)
        raise OSError("no such file")

    monkeypatch.setattr("builtins.open", _open)
    assert docker_client._own_container_id() == cid


OWN = "b" * 64
FOREIGN = "f" * 64


def _row(root, mount_point, mount_id=7, source="/dev/sda1"):
    return f"{mount_id} 1 8:1 {root} {mount_point} rw,relatime - ext4 {source} rw"


def _runtime_rows(cid, prefix="/var/lib/docker"):
    return [
        _row(f"{prefix}/containers/{cid}/{name}", f"/etc/{name}", mount_id=10 + i)
        for i, name in enumerate(("resolv.conf", "hostname", "hosts"))
    ]


@pytest.fixture
def procfs(monkeypatch):
    """Serve /proc/self/{mountinfo,cgroup} from the given texts; None = absent."""
    files: dict[str, str | None] = {"mountinfo": None, "cgroup": None}
    real_open = open

    def _open(path, *a, **kw):
        for name, text in files.items():
            if path == f"/proc/self/{name}":
                if text is None:
                    raise OSError("no such file")
                import io

                return io.StringIO(text)
        return real_open(path, *a, **kw)

    monkeypatch.setattr("builtins.open", _open)
    return files


class TestMountinfoEvidence:
    """Only the runtime's own /etc bind mounts name this container."""

    @pytest.mark.parametrize("foreign_first", [True, False])
    def test_foreign_binds_are_ignored_in_either_order(self, procfs, foreign_first):
        foreign = [
            # Another container's log and config directories bound in.
            _row(f"/var/lib/docker/containers/{FOREIGN}", "/var/log/foreign"),
            _row(
                f"/var/lib/docker/containers/{FOREIGN}/{FOREIGN}-json.log",
                "/logs/app.log",
            ),
            _row(f"/var/lib/docker/containers/{FOREIGN}/hosts", "/data/hosts"),
        ]
        own = _runtime_rows(OWN)
        rows = foreign + own if foreign_first else own + foreign
        procfs["mountinfo"] = "\n".join(rows) + "\n"
        assert docker_client._own_container_id() == OWN

    def test_data_root_on_its_own_filesystem(self, procfs):
        procfs["mountinfo"] = "\n".join(_runtime_rows(OWN, prefix="")) + "\n"
        assert docker_client._own_container_id() == OWN

    @pytest.mark.parametrize(
        "row",
        [
            # Mount point of another file.
            _row(f"/var/lib/docker/containers/{FOREIGN}/hosts", "/etc/hostname"),
            # Not directly under /etc.
            _row(f"/var/lib/docker/containers/{FOREIGN}/hosts", "/srv/etc/hosts"),
            # Another file of the container directory.
            _row(f"/var/lib/docker/containers/{FOREIGN}/config.v2.json", "/etc/hosts"),
            # Short or upper-case IDs are not Docker container directories.
            _row(f"/var/lib/docker/containers/{'f' * 12}/hosts", "/etc/hosts"),
            _row(f"/var/lib/docker/containers/{'F' * 64}/hosts", "/etc/hosts"),
            # The ID only in the mount source or in the mount point.
            _row("/", "/etc/hosts", source=f"/containers/{FOREIGN}/hosts"),
            _row("/hosts", f"/containers/{FOREIGN}/hosts"),
            # A path that merely continues past the file name.
            _row(f"/var/lib/docker/containers/{FOREIGN}/hosts/x", "/etc/hosts"),
        ],
    )
    def test_misleading_rows_are_not_evidence(self, procfs, row):
        procfs["mountinfo"] = "\n".join([row, *_runtime_rows(OWN)]) + "\n"
        assert docker_client._own_container_id() == OWN
        procfs["mountinfo"] = row + "\n"
        assert docker_client._own_container_id() == ""

    def test_conflicting_runtime_mounts_raise_instead_of_falling_back(self, procfs):
        procfs["mountinfo"] = (
            "\n".join(
                [
                    *_runtime_rows(OWN),
                    _row(f"/var/lib/docker/containers/{FOREIGN}/hosts", "/etc/hosts"),
                ]
            )
            + "\n"
        )
        procfs["cgroup"] = f"12:pids:/docker/{OWN}\n"
        with pytest.raises(docker_client.ConflictingContainerIdError):
            docker_client._own_container_id()

    def test_missing_procfs_is_absent_evidence(self, procfs):
        assert docker_client._own_container_id() == ""

    @pytest.mark.parametrize("mountinfo", [None, _row("/", "/") + "\n"])
    def test_cgroup_v1_fallback_when_mountinfo_names_nobody(self, procfs, mountinfo):
        procfs["mountinfo"] = mountinfo
        procfs["cgroup"] = f"12:pids:/docker/{OWN}\n"
        assert docker_client._own_container_id() == OWN


class TestRoutingOnConflictingMountinfo:
    """Conflicting /proc evidence selects no container, however plausible."""

    def _two_containers(self, settings, monkeypatch):
        mounts = [
            _same_path_bind(settings.base_data_dir),
            _same_path_bind(settings.etc_dir),
        ]
        own = MagicMock(id=OWN, status="running")
        own.name = "oduflow"
        own.attrs = {"Mounts": mounts, "Config": {"Hostname": "oduflow"}}
        foreign = MagicMock(id=FOREIGN, status="running")
        foreign.name = "foreign"
        foreign.attrs = {"Mounts": [], "Config": {"Hostname": "foreign"}}
        by_name = {OWN: own, FOREIGN: foreign, "oduflow": own}
        client = MagicMock()

        def _get(name):
            try:
                return by_name[name]
            except KeyError:
                raise docker.errors.NotFound(name) from None

        client.containers.get.side_effect = _get
        client.containers.list.return_value = [own, foreign]
        # A hostname that would pass the strict fallback on its own.
        monkeypatch.setenv("HOSTNAME", "oduflow")
        monkeypatch.setattr(docker_client.socket, "gethostname", lambda: "oduflow")
        return client, own

    @pytest.mark.parametrize("foreign_first", [True, False])
    def test_conflicting_pairs_route_nowhere_even_with_a_plausible_hostname(
        self, settings, procfs, monkeypatch, foreign_first
    ):
        client, own = self._two_containers(settings, monkeypatch)
        rows = [*_runtime_rows(OWN), *_runtime_rows(FOREIGN)]
        procfs["mountinfo"] = "\n".join(rows[::-1] if foreign_first else rows)
        paths = (settings.base_data_dir, settings.etc_dir)

        assert (
            docker_client.find_own_container_for_routing(client, mount_paths=paths)
            is None
        )
        client.containers.get.assert_not_called()
        # Diagnostics treat the conflict as absent and still find the mounts.
        assert docker_client.find_own_container(client, mount_paths=paths) is own

    def test_consistent_metadata_selects_the_container(
        self, settings, procfs, monkeypatch
    ):
        client, own = self._two_containers(settings, monkeypatch)
        procfs["mountinfo"] = "\n".join(
            [
                _row(f"/var/lib/docker/containers/{FOREIGN}", "/var/log/foreign"),
                *_runtime_rows(OWN),
            ]
        )
        assert (
            docker_client.find_own_container_for_routing(
                client, mount_paths=(settings.base_data_dir, settings.etc_dir)
            )
            is own
        )


def test_dashboard_renders_the_mounts_chip():
    root = Path(__file__).resolve().parents[1]
    html = (root / "src/oduflow/templates/dashboard.html").read_text(encoding="utf-8")
    assert "self_mounts: 'MOUNTS'" in html


@pytest.mark.skipif(sys.platform != "linux", reason="shape of /proc is Linux-only")
def test_own_container_id_does_not_raise_outside_a_container():
    # Either "" or a real ID; the point is it never raises.
    assert isinstance(docker_client._own_container_id(), str)

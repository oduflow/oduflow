import json
import os

import pytest

from oduflow.docker_ops import service_presets
from oduflow.errors import NotFoundError
from oduflow.settings import TeamSettings


@pytest.fixture
def tmp_team(tmp_path):
    return TeamSettings(
        team_id="1",
        data_dir=str(tmp_path),
        port_registry_path=str(tmp_path / "ports.json"),
    )


# -- TestSavePreset ----------------------------------------------------------


class TestSavePreset:
    def test_save_preset_basic(self, tmp_team):
        service_presets.save_preset(tmp_team, "redis", "redis:7", 6379)
        path = service_presets._presets_path(tmp_team)
        assert os.path.isfile(path)
        with open(path) as fh:
            data = json.load(fh)
        assert "redis" in data
        assert data["redis"]["image"] == "redis:7"
        assert data["redis"]["port"] == 6379
        assert data["redis"]["hostname"] == ""
        assert data["redis"]["env_vars"] == {}

    def test_save_preset_with_env_vars(self, tmp_team):
        env = {"MEILI_MASTER_KEY": "abc", "MEILI_ENV": "production"}
        service_presets.save_preset(
            tmp_team, "meili", "getmeili/meilisearch:v1.6", 7700, env_vars=env
        )
        preset = service_presets.get_preset(tmp_team, "meili")
        assert preset["env_vars"] == env

    def test_save_preset_with_hostname(self, tmp_team):
        service_presets.save_preset(
            tmp_team, "redis", "redis:7", 6379, hostname="redis.local"
        )
        preset = service_presets.get_preset(tmp_team, "redis")
        assert preset["hostname"] == "redis.local"

    def test_save_preset_with_http_routes(self, tmp_team):
        routes = [{"path": "/RPC2", "port": 8080, "strip_prefix": False}]
        service_presets.save_preset(
            tmp_team, "fs", "oduist/freeswitch:latest", None, routes=routes
        )
        preset = service_presets.get_preset(tmp_team, "fs")
        assert preset["port"] == 0
        assert preset["routes"] == routes

    def test_save_preset_overwrites(self, tmp_team):
        service_presets.save_preset(tmp_team, "redis", "redis:6", 6379)
        service_presets.save_preset(tmp_team, "redis", "redis:7", 6380)
        preset = service_presets.get_preset(tmp_team, "redis")
        assert preset["image"] == "redis:7"
        assert preset["port"] == 6380

    def test_save_preset_creates_dir(self, tmp_path):
        nested = tmp_path / "deep" / "nested"
        team = TeamSettings(
            team_id="1",
            data_dir=str(nested),
            port_registry_path=str(nested / "ports.json"),
        )
        assert not nested.exists()
        service_presets.save_preset(team, "redis", "redis:7", 6379)
        assert os.path.isfile(service_presets._presets_path(team))

    def test_save_preset_multiple(self, tmp_team):
        service_presets.save_preset(tmp_team, "redis", "redis:7", 6379)
        service_presets.save_preset(
            tmp_team, "meili", "getmeili/meilisearch:v1.6", 7700
        )
        with open(service_presets._presets_path(tmp_team)) as fh:
            data = json.load(fh)
        assert "redis" in data
        assert "meili" in data


# -- TestListPresets ---------------------------------------------------------


class TestListPresets:
    def test_list_empty(self, tmp_team):
        assert service_presets.list_presets(tmp_team) == []

    def test_list_presets(self, tmp_team):
        service_presets.save_preset(tmp_team, "zz-last", "img:1", 1111)
        service_presets.save_preset(tmp_team, "aa-first", "img:2", 2222)
        result = service_presets.list_presets(tmp_team)
        assert len(result) == 2
        assert result[0]["name"] == "aa-first"
        assert result[1]["name"] == "zz-last"

    def test_list_preset_format(self, tmp_team):
        service_presets.save_preset(
            tmp_team,
            "redis",
            "redis:7",
            6379,
            hostname="r.local",
            env_vars={"K": "V"},
        )
        items = service_presets.list_presets(tmp_team)
        assert len(items) == 1
        item = items[0]
        for key in ("name", "image", "port", "hostname", "env_vars"):
            assert key in item, f"Missing key: {key}"


# -- TestGetPreset -----------------------------------------------------------


class TestGetPreset:
    def test_get_preset(self, tmp_team):
        service_presets.save_preset(
            tmp_team,
            "redis",
            "redis:7",
            6379,
            hostname="r.local",
            env_vars={"A": "B"},
        )
        preset = service_presets.get_preset(tmp_team, "redis")
        assert preset["name"] == "redis"
        assert preset["image"] == "redis:7"
        assert preset["port"] == 6379
        assert preset["hostname"] == "r.local"
        assert preset["env_vars"] == {"A": "B"}

    def test_get_preset_not_found(self, tmp_team):
        with pytest.raises(NotFoundError):
            service_presets.get_preset(tmp_team, "nonexistent")


# -- TestDeletePreset --------------------------------------------------------


class TestDeletePreset:
    def test_delete_preset(self, tmp_team):
        service_presets.save_preset(tmp_team, "redis", "redis:7", 6379)
        result = service_presets.delete_preset(tmp_team, "redis")
        assert result == {"name": "redis"}
        with open(service_presets._presets_path(tmp_team)) as fh:
            data = json.load(fh)
        assert "redis" not in data

    def test_delete_preset_not_found(self, tmp_team):
        with pytest.raises(NotFoundError):
            service_presets.delete_preset(tmp_team, "nonexistent")

    def test_delete_preserves_others(self, tmp_team):
        service_presets.save_preset(tmp_team, "redis", "redis:7", 6379)
        service_presets.save_preset(tmp_team, "meili", "meili:1", 7700)
        service_presets.delete_preset(tmp_team, "redis")
        remaining = service_presets.list_presets(tmp_team)
        assert len(remaining) == 1
        assert remaining[0]["name"] == "meili"


# -- TestLoadPresetsCorruptFile ----------------------------------------------


class TestLoadPresetsCorruptFile:
    def test_corrupt_json(self, tmp_team):
        path = service_presets._presets_path(tmp_team)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as fh:
            fh.write("NOT VALID JSON {{{")
        result = service_presets._load_presets(tmp_team)
        assert result == {}


def test_save_preserves_nested_fqdn(tmp_team):
    service_presets.save_preset(
        tmp_team,
        "app",
        "app:1",
        80,
        hostname="app.eu.example.org",
        base_hostname="example.org",
    )
    assert (
        service_presets.get_preset(tmp_team, "app")["hostname"] == "app.eu.example.org"
    )


def test_private_writers_use_distinct_temporary_files(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Barrier

    from oduflow.fsutil import atomic_write_private_text

    path = tmp_path / "secret"
    barrier = Barrier(2)
    replace = os.replace

    def together(source, dest):
        barrier.wait(timeout=5)
        replace(source, dest)

    monkeypatch.setattr(os, "replace", together)
    with ThreadPoolExecutor(2) as pool:
        list(
            pool.map(
                lambda value: atomic_write_private_text(str(path), value), ["a", "b"]
            )
        )
    assert path.read_text() in {"a", "b"}
    assert path.stat().st_mode & 0o777 == 0o600
    assert list(tmp_path.iterdir()) == [path]


@pytest.mark.parametrize("delete", [False, True])
def test_presets_serialize_mutations(tmp_team, monkeypatch, delete):
    from concurrent.futures import ThreadPoolExecutor, TimeoutError
    from threading import Event

    service_presets.save_preset(tmp_team, "db", "postgres", 5432)
    entered, release = Event(), Event()
    save = service_presets._save_presets

    def paused_save(team, data):
        if "app" in data and not entered.is_set():
            entered.set()
            assert release.wait(5)
        save(team, data)

    monkeypatch.setattr(service_presets, "_save_presets", paused_save)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(service_presets.save_preset, tmp_team, "app", "app", 80)
        assert entered.wait(5)
        if delete:
            second = pool.submit(service_presets.delete_preset, tmp_team, "db")
        else:
            second = pool.submit(
                service_presets.save_preset, tmp_team, "redis", "redis", 6379
            )
        try:
            second.result(timeout=0.15)
        except TimeoutError:
            pass
        finally:
            release.set()
        first.result()
        second.result()
    assert {p["name"] for p in service_presets.list_presets(tmp_team)} == (
        {"app"} if delete else {"app", "db", "redis"}
    )

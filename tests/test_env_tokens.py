"""Unit tests for the per-environment MCP token registry and resolution."""

from __future__ import annotations

import builtins
import contextlib
import logging
import os
import pathlib
import stat
import threading
from unittest.mock import patch

import pytest

from oduflow import env_tokens
from oduflow.settings import Settings, TeamSettings


def _settings(tmp_path) -> Settings:
    return Settings(
        teams={
            "1": TeamSettings(
                team_id="1",
                auth_token="team-tok-1",
                data_dir=str(tmp_path / "team_1"),
                port_range_start=50000,
                port_range_end=50100,
            ),
            "2": TeamSettings(
                team_id="2",
                auth_token="team-tok-2",
                data_dir=str(tmp_path / "team_2"),
                port_range_start=50100,
                port_range_end=50200,
            ),
        }
    )


@contextlib.contextmanager
def _unreadable(path: str):
    """Make one path fail to open, as a lost permission or a disk error would.

    Done by patching ``open`` rather than with chmod: the suite can run as
    root, which ignores the permission bits.
    """
    real_open = builtins.open

    def fake_open(file, *args, **kwargs):
        if str(file) == path:
            raise PermissionError(13, "Permission denied", path)
        return real_open(file, *args, **kwargs)

    with patch("builtins.open", fake_open):
        yield


@pytest.fixture(autouse=True)
def _clear_cache():
    env_tokens.invalidate_cache()
    yield
    env_tokens.invalidate_cache()


def test_generate_token_unique():
    a = env_tokens.generate_token()
    b = env_tokens.generate_token()
    assert a != b
    assert len(a) >= 20


def test_resolve_team_token(tmp_path):
    s = _settings(tmp_path)
    assert env_tokens.resolve_token(s, "team-tok-1") == ("1", None)
    assert env_tokens.resolve_token(s, "team-tok-2") == ("2", None)


def test_create_or_get_mints_once(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["2"]
    token = env_tokens.create_or_get(team, "feature/x")
    assert env_tokens.create_or_get(team, "feature/x") == token
    assert env_tokens.get(team, "feature/x") == token


def test_registry_file_is_owner_only(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    env_tokens.create_or_get(team, "main")
    mode = stat.S_IMODE(os.stat(env_tokens.tokens_path(team)).st_mode)
    assert mode == 0o600


def test_resolve_env_token(tmp_path):
    s = _settings(tmp_path)
    token = env_tokens.create_or_get(s.teams["2"], "feature/x")
    assert env_tokens.resolve_token(s, token) == ("2", "feature/x")


def test_resolve_unknown(tmp_path):
    s = _settings(tmp_path)
    assert env_tokens.resolve_token(s, "nope") is None
    assert env_tokens.resolve_token(s, "") is None


def test_revoke_stops_resolution(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "main")
    assert env_tokens.resolve_token(s, token) == ("1", "main")
    assert env_tokens.revoke(team, "main") is True
    assert env_tokens.resolve_token(s, token) is None
    assert env_tokens.get(team, "main") is None
    assert env_tokens.revoke(team, "main") is False


def test_rename_carries_token(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "old-name")
    env_tokens.rename(team, "old-name", "new-name")
    assert env_tokens.get(team, "old-name") is None
    assert env_tokens.get(team, "new-name") == token
    assert env_tokens.resolve_token(s, token) == ("1", "new-name")


def test_revoke_covers_every_spelling_of_the_name(tmp_path):
    """'feature-x' addresses the environment created as 'feature/x' (same
    container and workspace), so revoking through it drops that token: the
    next 'feature/x' must not inherit the deleted environment's credential."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "feature/x")
    assert env_tokens.revoke(team, "feature-x") is True
    assert env_tokens.resolve_token(s, token) is None
    assert env_tokens.create_or_get(team, "feature/x") != token


def test_revoke_leaves_other_environments_alone(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    other = env_tokens.create_or_get(team, "Feature/X")
    env_tokens.create_or_get(team, "feature/x")
    env_tokens.revoke(team, "feature-x")
    assert env_tokens.resolve_token(s, other) == ("1", "Feature/X")


def test_rename_never_carries_over_another_spellings_token(tmp_path):
    """rename receives the environment's recorded name, so a record under
    another spelling was left by a deleted environment: the renamed one must
    not inherit it."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    stale = env_tokens.create_or_get(team, "feature/x")
    env_tokens.rename(team, "feature-x", "demo")
    assert env_tokens.get(team, "demo") is None
    assert env_tokens.resolve_token(s, stale) is None


def test_rename_drops_a_stale_token_under_the_target_name(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    stale = env_tokens.create_or_get(team, "feature/x")
    token = env_tokens.create_or_get(team, "tmp")
    env_tokens.rename(team, "tmp", "feature-x")
    assert env_tokens.resolve_token(s, stale) is None
    assert env_tokens.resolve_token(s, token) == ("1", "feature-x")


def test_delete_environment_under_another_spelling_revokes_credentials(tmp_path):
    """End to end: with its container already gone there is no recorded name
    to insist on, so 'feature-x' deletes the workspace and database of
    'feature/x' and must revoke its MCP token and share secret too."""
    import dataclasses
    from unittest.mock import MagicMock, patch

    import docker
    from oduflow import env_share
    from oduflow.docker_ops import env_ops
    from oduflow.naming import get_workspace_path

    s = _settings(tmp_path)
    # Without a port registry path release_port would lock "" + ".lock" in
    # the working directory.
    team = dataclasses.replace(
        s.teams["1"], port_registry_path=str(tmp_path / "team_1" / "ports.json")
    )
    token = env_tokens.create_or_get(team, "feature/x")
    secret = env_share.create_or_get(team, "feature/x")
    os.makedirs(get_workspace_path("feature/x", team.workspaces_dir))

    client = MagicMock()
    client.containers.get.side_effect = docker.errors.NotFound("nf")
    client.containers.list.return_value = []

    with (
        patch.object(env_ops, "get_client", return_value=client),
        patch.object(env_ops, "_agent_remove_env"),
        patch.object(env_ops, "_exec_sql"),
        patch.object(env_ops, "_drop_pg_role"),
    ):
        env_ops.delete_environment(s, team, "feature-x")

    assert not os.path.exists(get_workspace_path("feature/x", team.workspaces_dir))
    assert env_tokens.resolve_token(s, token) is None
    assert not env_share.verify(team, "feature/x", secret)


def test_recreate_keeps_token(tmp_path):
    """create_or_get after a preserved delete returns the original token."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "main")
    # delete_environment(preserve_access=True) does not touch the registry,
    # so the next create finds and returns the same credential.
    assert env_tokens.create_or_get(team, "main") == token
    assert env_tokens.resolve_token(s, token) == ("1", "main")


def test_create_or_get_concurrent_returns_one_stored_token(tmp_path):
    """Racing creates agree on a single token, and it is the persisted one."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    results: list[str] = []

    def worker() -> None:
        results.append(env_tokens.create_or_get(team, "main"))

    threads = [threading.Thread(target=worker) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(set(results)) == 1
    assert env_tokens.get(team, "main") == results[0]


def test_revoked_token_stays_revoked_after_name_reuse(tmp_path, monkeypatch):
    from unittest.mock import Mock

    settings = _settings(tmp_path)
    team = settings.teams["1"]
    old = env_tokens.create_or_get(team, "main")
    container = Mock(
        labels={
            settings.team_label: team.team_id,
            settings.branch_label: "main",
            env_tokens.MCP_TOKEN_LABEL: old,
        }
    )
    client = Mock()
    client.containers.list.return_value = [container]
    monkeypatch.setattr("oduflow.docker_ops.client.get_client", lambda: client)
    env_tokens.revoke(team, "main")
    assert env_tokens.resolve_token(settings, old) is None
    assert env_tokens.get(team, "main") is None
    assert env_tokens.create_or_get(team, "main") != old


def test_adopt_keeps_existing_record(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    env_tokens.adopt(team, "main", "label-token")
    assert env_tokens.get(team, "main") == "label-token"
    env_tokens.adopt(team, "main", "other-token")
    assert env_tokens.get(team, "main") == "label-token"


def test_cache_picks_up_external_file_change(tmp_path):
    """A registry written by a sibling process resolves without invalidation."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    first = env_tokens.create_or_get(team, "main")
    assert env_tokens.resolve_token(s, first) == ("1", "main")
    # Simulate another process replacing the file (new inode via _save).
    env_tokens._save(
        env_tokens.tokens_path(team),
        {"other": {"token": "ext-token", "created_at": "2026-01-01T00:00:00+00:00"}},
    )
    assert env_tokens.resolve_token(s, "ext-token") == ("1", "other")
    assert env_tokens.resolve_token(s, first) is None


def test_team_token_wins_over_registry(tmp_path):
    s = _settings(tmp_path)
    env_tokens.adopt(s.teams["2"], "evil-env", "team-tok-1")
    assert env_tokens.resolve_token(s, "team-tok-1") == ("1", None)


@pytest.mark.parametrize("malformed", ["null", '{"interrupted":'])
def test_malformed_registry_fails_closed(tmp_path, malformed):
    s = _settings(tmp_path)
    team = s.teams["1"]
    os.makedirs(team.data_dir, exist_ok=True)
    with open(env_tokens.tokens_path(team), "w") as f:
        f.write(malformed)
    assert env_tokens.get(team, "main") is None
    assert env_tokens.resolve_token(s, "anything") is None
    assert env_tokens.remove(team, "main")


def test_no_data_dir_is_tokenless(tmp_path):
    team = TeamSettings(team_id="9")
    assert env_tokens.get(team, "main") is None
    with pytest.raises(ValueError):
        env_tokens.create_or_get(team, "main")


def test_writes_refuse_an_unreadable_registry(tmp_path):
    """A read error must not be mistaken for an empty registry: rebuilding the
    file from one would drop every other environment's token."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    a = env_tokens.create_or_get(team, "a")
    b = env_tokens.create_or_get(team, "b")
    path = env_tokens.tokens_path(team)
    before = pathlib.Path(path).read_bytes()

    with _unreadable(path):
        with pytest.raises(OSError):
            env_tokens.create_or_get(team, "c")
        with pytest.raises(OSError):
            env_tokens.adopt(team, "c", "legacy-token")
        with pytest.raises(OSError):
            env_tokens.revoke(team, "a")

    assert pathlib.Path(path).read_bytes() == before
    # Nothing was lost, and the refused token was never recorded.
    assert env_tokens.get(team, "a") == a
    assert env_tokens.get(team, "b") == b
    assert env_tokens.get(team, "c") is None
    assert env_tokens.resolve_token(s, a) == ("1", "a")


def test_lookups_fail_closed_on_an_unreadable_registry(tmp_path):
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "a")
    with _unreadable(env_tokens.tokens_path(team)):
        assert env_tokens.get(team, "a") is None
        assert env_tokens.resolve_token(s, token) is None
        # Team tokens come from settings, so full access still resolves.
        assert env_tokens.resolve_token(s, "team-tok-1") == ("1", None)
    # Recovery takes no cache invalidation: a chmod leaves the file's
    # inode/mtime/size — the reverse map's cache key — untouched, so a cached
    # empty map would keep the token dead.
    assert env_tokens.resolve_token(s, token) == ("1", "a")


def test_remove_reports_an_unreadable_registry(tmp_path):
    """The caller must be able to stop teardown when revocation fails."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "a")
    with _unreadable(env_tokens.tokens_path(team)):
        msg = env_tokens.remove(team, "a")
        assert msg and "'a'" in msg
        env_tokens.rename(team, "a", "b")
    assert env_tokens.get(team, "a") == token
    assert env_tokens.get(team, "b") is None


def test_missing_registry_is_empty_not_an_error(tmp_path):
    # A data dir that does not exist yet: the file is absent, not unreachable.
    s = _settings(tmp_path)
    team = s.teams["1"]
    assert not os.path.exists(team.data_dir)
    assert env_tokens.get(team, "a") is None
    assert env_tokens.resolve_token(s, "anything") is None
    token = env_tokens.create_or_get(team, "a")
    assert env_tokens.resolve_token(s, token) == ("1", "a")


def test_an_unreadable_registry_is_logged_once_not_per_request(tmp_path, caplog):
    """Token lookups run on every HTTP request and a read error is not cached,
    so the warning has to be throttled by hand."""
    s = _settings(tmp_path)
    team = s.teams["1"]
    token = env_tokens.create_or_get(team, "a")
    path = env_tokens.tokens_path(team)

    with _unreadable(path):
        with caplog.at_level(logging.WARNING, logger="oduflow"):
            for _ in range(20):
                assert env_tokens.resolve_token(s, token) is None

    complaints = [
        r for r in caplog.records if "Could not load MCP token registry" in r.message
    ]
    assert len(complaints) == 1
    # And the outage is forgotten once a read succeeds, so the next one is
    # reported rather than silently swallowed.
    assert env_tokens.resolve_token(s, token) == ("1", "a")
    assert path not in env_tokens._read_errors


def test_remove_says_nothing_about_a_team_without_a_registry():
    # No data_dir means no tokens to drop: a teardown must not warn about a
    # credential that cannot exist.
    assert env_tokens.remove(TeamSettings(team_id="9"), "a") is None

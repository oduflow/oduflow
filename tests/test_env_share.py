"""Per-environment share secrets (the credential inside a /env/<name> link)."""

from __future__ import annotations

import builtins
import contextlib
import json
import os
import pathlib
import stat
from unittest.mock import patch

import pytest

from oduflow import env_share
from oduflow.settings import TeamSettings


def _team(tmp_path) -> TeamSettings:
    return TeamSettings(team_id="1", data_dir=str(tmp_path))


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


def test_not_shared_by_default(tmp_path):
    team = _team(tmp_path)
    assert env_share.get(team, "feature/x") is None
    assert not env_share.verify(team, "feature/x", "anything")


def test_create_is_idempotent_and_verifies(tmp_path):
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "feature/x")
    assert secret
    assert env_share.create_or_get(team, "feature/x") == secret
    assert env_share.verify(team, "feature/x", secret)
    assert not env_share.verify(team, "feature/x", secret + "x")
    assert not env_share.verify(team, "feature/x", "")
    # Sharing one environment shares only that one.
    assert not env_share.verify(team, "other", secret)


def test_rotate_replaces_the_secret(tmp_path):
    team = _team(tmp_path)
    old = env_share.create_or_get(team, "feature/x")
    new = env_share.rotate(team, "feature/x")
    assert new != old
    assert env_share.verify(team, "feature/x", new)
    assert not env_share.verify(team, "feature/x", old)


def test_revoke_removes_the_share(tmp_path):
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "feature/x")
    assert env_share.revoke(team, "feature/x") is True
    assert env_share.get(team, "feature/x") is None
    assert not env_share.verify(team, "feature/x", secret)
    # Revoking again is a no-op, not an error.
    assert env_share.revoke(team, "feature/x") is False


def test_rename_carries_the_share_over(tmp_path):
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "old")
    env_share.rename(team, "old", "new")
    assert env_share.verify(team, "new", secret)
    assert env_share.get(team, "old") is None


def test_revoke_covers_every_spelling_of_the_name(tmp_path):
    """'feature-x' addresses the environment shared as 'feature/x', so a
    delete through it must not leave the link valid for the next 'feature/x'."""
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "feature/x")
    assert env_share.revoke(team, "feature-x") is True
    assert not env_share.verify(team, "feature/x", secret)


def test_rename_never_carries_over_another_spellings_share(tmp_path):
    """rename receives the environment's recorded name, so a share under
    another spelling was left by a deleted environment: the renamed one must
    not become reachable with its link."""
    team = _team(tmp_path)
    stale = env_share.create_or_get(team, "feature/x")
    env_share.rename(team, "feature-x", "demo")
    assert not env_share.verify(team, "demo", stale)
    assert env_share.get(team, "feature/x") is None


def test_rename_drops_a_stale_share_under_the_target_name(tmp_path):
    team = _team(tmp_path)
    stale = env_share.create_or_get(team, "feature/x")
    env_share.rename(team, "tmp", "feature/x")
    assert not env_share.verify(team, "feature/x", stale)


def test_shares_of_different_environments_are_independent(tmp_path):
    team = _team(tmp_path)
    a = env_share.create_or_get(team, "a")
    b = env_share.create_or_get(team, "b")
    assert a != b
    env_share.revoke(team, "a")
    assert env_share.verify(team, "b", b)


def test_registry_file_is_not_world_readable(tmp_path):
    team = _team(tmp_path)
    env_share.create_or_get(team, "feature/x")
    mode = stat.S_IMODE(os.stat(env_share.shares_path(team)).st_mode)
    assert mode == 0o600
    with open(env_share.shares_path(team)) as f:
        assert "feature/x" in json.load(f)


def test_malformed_registry_fails_closed(tmp_path):
    team = _team(tmp_path)
    with open(env_share.shares_path(team), "w") as f:
        f.write("null")
    assert env_share.get(team, "feature/x") is None
    assert not env_share.verify(team, "feature/x", "anything")
    # And can still be written over.
    secret = env_share.create_or_get(team, "feature/x")
    assert env_share.verify(team, "feature/x", secret)


def test_sharing_requires_a_data_dir():
    team = TeamSettings(team_id="1", data_dir="")
    with pytest.raises(ValueError):
        env_share.create_or_get(team, "feature/x")
    assert env_share.get(team, "feature/x") is None


def test_writes_refuse_an_unreadable_registry(tmp_path):
    """A read error must not be mistaken for an empty registry: rebuilding the
    file from one would drop every other environment's secret."""
    team = _team(tmp_path)
    a = env_share.create_or_get(team, "a")
    b = env_share.create_or_get(team, "b")
    path = env_share.shares_path(team)
    before = pathlib.Path(path).read_bytes()

    with _unreadable(path):
        with pytest.raises(OSError):
            env_share.create_or_get(team, "c")
        with pytest.raises(OSError):
            env_share.rotate(team, "a")
        with pytest.raises(OSError):
            env_share.revoke(team, "a")

    assert pathlib.Path(path).read_bytes() == before
    # Nothing was lost, and the refused share was never minted.
    assert env_share.verify(team, "a", a)
    assert env_share.verify(team, "b", b)
    assert env_share.get(team, "c") is None


def test_reads_fail_closed_on_an_unreadable_registry(tmp_path):
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "a")
    with _unreadable(env_share.shares_path(team)):
        # An access check never errors; it just does not let anyone in.
        assert env_share.get(team, "a") is None
        assert not env_share.verify(team, "a", secret)
    assert env_share.verify(team, "a", secret)


def test_cleanup_stays_non_fatal_on_an_unreadable_registry(tmp_path):
    """Deleting or renaming an environment must not fail on the registry, but
    a failed revoke has to be reported back."""
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "a")
    with _unreadable(env_share.shares_path(team)):
        msg = env_share.remove(team, "a")
        assert msg and "'a'" in msg
        env_share.rename(team, "a", "b")
    assert env_share.verify(team, "a", secret)
    assert env_share.get(team, "b") is None


def test_missing_registry_is_empty_not_an_error(tmp_path):
    # A data dir that does not exist yet: the file is absent, not unreachable.
    team = _team(tmp_path / "fresh")
    assert env_share.get(team, "a") is None
    assert not env_share.verify(team, "a", "anything")
    secret = env_share.create_or_get(team, "a")
    assert env_share.verify(team, "a", secret)


def test_remove_says_nothing_about_a_team_without_a_registry():
    # No data_dir means no share to drop: a teardown must not warn about a
    # credential that cannot exist.
    assert env_share.remove(TeamSettings(team_id="1", data_dir=""), "a") is None


def test_logout_records_survive_reload_and_prune_expired_entries(tmp_path, monkeypatch):
    team = _team(tmp_path)
    secret = env_share.create_or_get(team, "feature/x")
    monkeypatch.setattr(env_share.time, "time", lambda: 100)
    env_share.logout_session(team, "feature/x", "old-cookie-hash", 110)
    env_share.logout_session(team, "feature/x", "live-cookie-hash", 150)
    assert env_share.get(team, "feature/x")["logged_out_sessions"] == {
        "old-cookie-hash": 110,
        "live-cookie-hash": 150,
    }
    assert env_share.verify(team, "feature/x", secret)
    monkeypatch.setattr(env_share.time, "time", lambda: 120)
    env_share.logout_session(team, "feature/x", "new-cookie-hash", 170)
    assert env_share.get(team, "feature/x")["logged_out_sessions"] == {
        "live-cookie-hash": 150,
        "new-cookie-hash": 170,
    }
    env_share.rotate(team, "feature/x")
    assert "logged_out_sessions" not in env_share.get(team, "feature/x")
    env_share.revoke(team, "feature/x")
    env_share.logout_session(team, "feature/x", "late-logout", 180)
    assert env_share.get(team, "feature/x") is None

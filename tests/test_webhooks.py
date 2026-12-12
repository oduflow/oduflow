import hashlib
import hmac
import json
import logging
from unittest.mock import MagicMock, patch

import pytest

from oduflow import production_registry, webhooks
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def team(tmp_path):
    data_dir = tmp_path / "team_1"
    data_dir.mkdir()
    return TeamSettings(team_id="1", data_dir=str(data_dir))


@pytest.fixture
def settings(team, tmp_path):
    return Settings(base_data_dir=str(tmp_path), prod_enabled=True, teams={"1": team})


def _sign(secret: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


def _push_body(repo_url: str, branch: str) -> bytes:
    return json.dumps(
        {
            "ref": f"refs/heads/{branch}",
            "repository": {"clone_url": repo_url, "html_url": repo_url[:-4]},
        }
    ).encode()


class TestNormalizeRepoUrl:
    @pytest.mark.parametrize(
        "url",
        [
            "https://github.com/Org/Repo.git",
            "https://github.com/Org/Repo",
            "https://user:token@github.com/Org/Repo.git",
            "git@github.com:Org/Repo.git",
            "HTTPS://GITHUB.COM/Org/Repo.git",
        ],
    )
    def test_equivalent_forms(self, url):
        assert webhooks.normalize_repo_url(url) == "github.com/org/repo"

    def test_empty(self):
        assert webhooks.normalize_repo_url("") == ""


class TestSignature:
    def test_valid(self):
        body = b"payload"
        assert webhooks.verify_signature("s3cret", body, _sign("s3cret", body))

    def test_invalid_secret(self):
        body = b"payload"
        assert not webhooks.verify_signature("other", body, _sign("s3cret", body))

    def test_missing_or_malformed_header(self):
        assert not webhooks.verify_signature("s", b"x", "")
        assert not webhooks.verify_signature("s", b"x", "sha1=abc")
        assert not webhooks.verify_signature("s", b"x", "garbage")

    def test_no_secret_rejects(self):
        assert not webhooks.verify_signature("", b"x", _sign("", b"x"))


def _prod(team, name, **overrides):
    record = {
        "domain": f"{name}.x.com",
        "repo_url": "https://github.com/org/erp.git",
        "branch": "production",
        "auto_update": True,
    }
    record.update(overrides)
    production_registry.create_production(team, name, record)


class TestMatchProductions:
    def test_matches_auto_update_repo_and_branch(self, team):
        _prod(team, "erp")
        payload = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        assert webhooks.match_productions(team, payload) == ["erp"]

    def test_mixed_case_github_repo_matches_but_branch_case_matters(self, team):
        _prod(team, "erp")
        payload = json.loads(_push_body("https://github.com/Org/ERP.git", "production"))
        assert webhooks.match_productions(team, payload) == ["erp"]
        payload["ref"] = "refs/heads/Production"
        assert not webhooks.match_productions(team, payload)
        assert (
            webhooks.normalize_repo_url("git@other.host:Org/Repo.git")
            == "other.host/Org/Repo"
        )

    def test_branch_deletion_is_ignored(self, team):
        _prod(team, "erp")
        payload = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        payload["deleted"] = True
        assert not webhooks.match_productions(team, payload)

    def test_auto_update_disabled_not_matched(self, team):
        _prod(team, "erp", auto_update=False)
        payload = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        assert webhooks.match_productions(team, payload) == []

    def test_other_branch_not_matched(self, team):
        _prod(team, "erp")
        payload = json.loads(_push_body("https://github.com/org/erp.git", "dev"))
        assert webhooks.match_productions(team, payload) == []

    def test_other_repo_not_matched(self, team):
        _prod(team, "erp")
        payload = json.loads(
            _push_body("https://github.com/org/other.git", "production")
        )
        assert webhooks.match_productions(team, payload) == []

    def test_ssh_url_in_payload_matches(self, team):
        _prod(team, "erp")
        payload = {
            "ref": "refs/heads/production",
            "repository": {"ssh_url": "git@github.com:org/erp.git"},
        }
        assert webhooks.match_productions(team, payload) == ["erp"]

    def test_tag_push_ignored(self, team):
        _prod(team, "erp")
        payload = {"ref": "refs/tags/v1.0", "repository": {"clone_url": "x"}}
        assert webhooks.match_productions(team, payload) == []


class TestHandleGithubEvent:
    def test_disabled_production_returns_404(self, team, tmp_path):
        settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
        with patch.object(webhooks, "resolve_team") as resolve:
            status, body = webhooks.handle_github_event(
                settings,
                LockManager(),
                event="push",
                body=b"{}",
                signature_header="sha256=deadbeef",
            )
        assert status == 404
        assert body == {"ok": False, "error": "production hosting disabled"}
        resolve.assert_not_called()

    def test_bad_signature_401(self, settings, team):
        production_registry.create_production(team, "erp", {})
        status, body = webhooks.handle_github_event(
            settings,
            LockManager(),
            event="push",
            body=b"{}",
            signature_header="sha256=deadbeef",
        )
        assert status == 401

    def test_ping_pongs(self, settings, team):
        production_registry.create_production(team, "erp", {})
        secret = production_registry.get_webhook_secret(team)
        status, body = webhooks.handle_github_event(
            settings,
            LockManager(),
            event="ping",
            body=b"{}",
            signature_header=_sign(secret, b"{}"),
        )
        assert status == 200
        assert body["pong"] is True

    def test_push_queues_matching_production(self, settings, team):
        production_registry.create_production(
            team,
            "erp",
            {
                "repo_url": "https://github.com/org/erp.git",
                "branch": "production",
                "auto_update": True,
            },
        )
        secret = production_registry.get_webhook_secret(team)
        push = _push_body("https://github.com/org/erp.git", "production")
        with patch.object(webhooks, "_deploy_in_background"):
            status, body = webhooks.handle_github_event(
                settings,
                LockManager(),
                event="push",
                body=push,
                signature_header=_sign(secret, push),
            )
            # The background thread may not have run yet; queued is enough.
        assert status == 202
        assert body["queued"] == ["erp"]
        # Coalescing state cleanup for other tests.
        webhooks._pending.clear()

    def test_push_coalesces_rapid_events(self, settings, team):
        production_registry.create_production(
            team,
            "erp",
            {
                "repo_url": "https://github.com/org/erp.git",
                "branch": "production",
                "auto_update": True,
            },
        )
        secret = production_registry.get_webhook_secret(team)
        push = _push_body("https://github.com/org/erp.git", "production")
        locks = LockManager()
        with patch.object(webhooks, "_deploy_in_background"):
            _status, body1 = webhooks.handle_github_event(
                settings,
                locks,
                event="push",
                body=push,
                signature_header=_sign(secret, push),
            )
            _status, body2 = webhooks.handle_github_event(
                settings,
                locks,
                event="push",
                body=push,
                signature_header=_sign(secret, push),
            )
        webhooks._pending.clear()
        assert body1["queued"] == ["erp"]
        assert body2["queued"] == []  # coalesced

    def test_non_push_event_ignored(self, settings, team):
        production_registry.create_production(team, "erp", {})
        secret = production_registry.get_webhook_secret(team)
        status, body = webhooks.handle_github_event(
            settings,
            LockManager(),
            event="issues",
            body=b"{}",
            signature_header=_sign(secret, b"{}"),
        )
        assert status == 200
        assert body["ignored"] == "issues"


class TestDeployInBackground:
    """The worker every other webhook test patches out.

    It owns three invariants that only show up under failure: the production
    lock is always released, the coalescing slot is always freed, and a failed
    deploy never propagates out of the thread.
    """

    @pytest.fixture(autouse=True)
    def _clean_pending(self):
        webhooks._pending.clear()
        yield
        webhooks._pending.clear()

    def _run(self, settings, team, locks, name="erp"):
        _prod(team, name)
        webhooks._pending[f"{team.team_id}/{name}"] = webhooks._Target(
            "github.com/org/erp", "production", ""
        )
        webhooks._deploy_in_background(settings, team, locks, name)

    def test_completion_cannot_drop_next_workers_pending_slot(self, settings, team):
        key = f"{team.team_id}/erp"

        def enqueue(*args, **kwargs):
            assert key not in webhooks._pending
            webhooks._pending[key] = webhooks._Target(
                "github.com/org/erp", "production", ""
            )
            return {"action": "none"}

        with patch(
            "oduflow.docker_ops.production_ops.update_production", side_effect=enqueue
        ):
            self._run(settings, team, LockManager())
        assert set(webhooks._pending) == {key}

    def test_deploys_under_the_production_lock_and_releases_it(self, settings, team):
        locks = LockManager()
        from oduflow.server import prod_lock_key

        key = prod_lock_key(team.team_id, "erp")

        with patch("oduflow.docker_ops.production_ops.update_production") as update:
            update.return_value = {"action": "upgrade"}
            self._run(settings, team, locks)

        update.assert_called_once_with(settings, team, "erp", trigger="webhook")
        # Released: a fresh acquire must succeed immediately.
        assert locks.acquire_env_blocking(key, 0.1) is True
        locks.release_env(key)

    def test_the_coalescing_slot_is_freed_before_the_deploy_runs(self, settings, team):
        # A push arriving while the deploy is already running must be able to
        # queue the next one, so the slot is dropped once the lock is held.
        locks = LockManager()
        seen = {}

        def _update(*args, **kwargs):
            seen["pending"] = set(webhooks._pending)
            return {"action": "none"}

        with patch(
            "oduflow.docker_ops.production_ops.update_production", side_effect=_update
        ):
            self._run(settings, team, locks)

        assert seen["pending"] == set()
        assert not webhooks._pending

    def test_a_failing_deploy_does_not_escape_the_thread(self, settings, team):
        locks = LockManager()
        from oduflow.server import prod_lock_key

        with patch(
            "oduflow.docker_ops.production_ops.update_production",
            side_effect=RuntimeError("deploy exploded"),
        ):
            self._run(settings, team, locks)  # must not raise

        assert not webhooks._pending
        key = prod_lock_key(team.team_id, "erp")
        assert locks.acquire_env_blocking(key, 0.1) is True
        locks.release_env(key)

    def test_lock_timeout_skips_the_deploy_and_frees_the_slot(
        self, settings, team, caplog
    ):
        # A stuck slot would make dispatch_push drop every later push for this
        # production until the server restarts.
        locks = MagicMock()
        locks.acquire_env_blocking.return_value = False

        with (
            caplog.at_level(logging.WARNING, logger="oduflow"),
            patch("oduflow.docker_ops.production_ops.update_production") as update,
        ):
            self._run(settings, team, locks)

        update.assert_not_called()
        locks.release_env.assert_not_called()
        assert not webhooks._pending
        assert "gave up waiting" in caplog.text
        # The dropped deploy leaves a trace in the deploy history.
        from oduflow.docker_ops import production_ops

        [entry] = production_ops.read_deploys(team, "erp")
        assert entry["status"] == "skipped"
        assert entry["trigger"] == "webhook"

    def test_the_lock_key_is_team_scoped(self, settings, team):
        locks = MagicMock()
        locks.acquire_env_blocking.return_value = False

        self._run(settings, team, locks)

        assert locks.acquire_env_blocking.call_args.args[0] == "prod:1:erp"

    def test_the_lock_wait_is_bounded(self, settings, team):
        locks = MagicMock()
        locks.acquire_env_blocking.return_value = False

        self._run(settings, team, locks)

        assert (
            locks.acquire_env_blocking.call_args.args[1]
            == webhooks._LOCK_TIMEOUT_SECONDS
        )


class TestDispatchPush:
    @pytest.fixture(autouse=True)
    def _clean_pending(self):
        webhooks._pending.clear()
        yield
        webhooks._pending.clear()

    @pytest.mark.parametrize(
        "change",
        [
            {"auto_update": False},
            {"branch": "dev"},
            {"repo_url": "https://github.com/org/new.git"},
            {"created_at": "later"},
        ],
    )
    def test_waiter_rechecks_current_configuration(self, settings, team, change):
        locks = LockManager()
        _prod(team, "erp")
        push = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        with patch.object(webhooks.threading, "Thread"):
            assert webhooks.dispatch_push(settings, team, locks, push) == ["erp"]
        production_registry.update_production(team, "erp", change)
        with patch("oduflow.docker_ops.production_ops.update_production") as update:
            webhooks._deploy_in_background(settings, team, locks, "erp")
        update.assert_not_called()
        assert not webhooks._pending
        assert not locks.active_operations()

    def test_coalesced_push_on_new_branch_replaces_pending_target(self, settings, team):
        locks = LockManager()
        _prod(team, "erp")
        push = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        with patch.object(webhooks.threading, "Thread") as thread:
            assert webhooks.dispatch_push(settings, team, locks, push) == ["erp"]
            production_registry.update_production(team, "erp", {"branch": "new"})
            push["ref"] = "refs/heads/new"
            assert webhooks.dispatch_push(settings, team, locks, push) == []
            thread.assert_called_once()
        with patch("oduflow.docker_ops.production_ops.update_production") as update:
            webhooks._deploy_in_background(settings, team, locks, "erp")
        update.assert_called_once_with(settings, team, "erp", trigger="webhook")
        assert not webhooks._pending

    def test_delayed_match_cannot_overwrite_newer_target(self, settings, team):
        locks = LockManager()
        _prod(team, "erp")
        old = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        old_targets = webhooks._matching_targets(team, old)
        production_registry.update_production(team, "erp", {"branch": "new"})
        new = json.loads(_push_body("https://github.com/org/erp.git", "new"))
        with patch.object(webhooks.threading, "Thread") as thread:
            assert webhooks.dispatch_push(settings, team, locks, new) == ["erp"]
            # The older request resumes after matching but before enqueueing.
            with patch.object(webhooks, "_matching_targets", return_value=old_targets):
                assert webhooks.dispatch_push(settings, team, locks, old) == []
            thread.assert_called_once()
        with patch("oduflow.docker_ops.production_ops.update_production") as update:
            webhooks._deploy_in_background(settings, team, locks, "erp")
        update.assert_called_once_with(settings, team, "erp", trigger="webhook")
        assert not webhooks._pending

    def test_failed_worker_start_releases_slot_for_retry(self, settings, team):
        locks = LockManager()
        _prod(team, "erp")
        push = json.loads(_push_body("https://github.com/org/erp.git", "production"))
        with patch.object(webhooks.threading, "Thread") as thread:
            thread.return_value.start.side_effect = [RuntimeError("busy"), None]
            with pytest.raises(RuntimeError, match="busy"):
                webhooks.dispatch_push(settings, team, locks, push)
            assert not webhooks._pending
            assert webhooks.dispatch_push(settings, team, locks, push) == ["erp"]

    def test_nothing_matching_queues_nothing(self, settings, team):
        with patch.object(webhooks, "_deploy_in_background") as worker:
            queued = webhooks.dispatch_push(
                settings, team, LockManager(), {"ref": "refs/tags/v1"}
            )

        assert queued == []
        worker.assert_not_called()
        assert not webhooks._pending


class TestSignatureScheme:
    def test_a_correct_digest_under_the_wrong_scheme_is_rejected(self):
        # The scheme is not decoration: accepting any prefix would let a
        # caller present a valid sha256 digest labelled as something else.
        body = b'{"ref":"refs/heads/main"}'
        digest = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

        assert webhooks.verify_signature("s3cret", body, f"md5={digest}") is False
        assert webhooks.verify_signature("s3cret", body, f"sha1={digest}") is False
        assert webhooks.verify_signature("s3cret", body, digest) is False

    def test_the_scheme_is_matched_case_insensitively(self):
        body = b"x"
        digest = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

        assert webhooks.verify_signature("s3cret", body, f"SHA256={digest}") is True

    def test_an_empty_digest_is_rejected(self):
        assert webhooks.verify_signature("s3cret", b"x", "sha256=") is False

    def test_an_uppercase_digest_still_matches(self):
        body = b"x"
        digest = hmac.new(b"s3cret", body, hashlib.sha256).hexdigest()

        assert (
            webhooks.verify_signature("s3cret", body, f"sha256={digest.upper()}")
            is True
        )

    def test_a_different_body_does_not_match(self):
        digest = hmac.new(b"s3cret", b"one", hashlib.sha256).hexdigest()

        assert webhooks.verify_signature("s3cret", b"two", f"sha256={digest}") is False


class TestMalformedPayload:
    @pytest.fixture
    def secret(self, team):
        # The team's webhook secret is generated with its first production.
        production_registry.create_production(
            team, "erp", {"repo_url": "https://github.com/org/erp.git"}
        )
        return production_registry.get_webhook_secret(team)

    def test_unparsable_json_is_a_400_not_a_401(self, settings, team, secret):
        # 401 would tell the caller their signature was wrong when it was
        # actually fine — the request is authenticated, the body is not JSON.
        body = b"{not json"

        status, payload = webhooks.handle_github_event(
            settings,
            LockManager(),
            event="push",
            body=body,
            signature_header=_sign(secret, body),
        )

        assert status == 400
        assert payload["error"] == "malformed payload"

    def test_undecodable_bytes_are_also_a_400(self, settings, team, secret):
        body = b"\xff\xfe not utf-8"

        status, _payload = webhooks.handle_github_event(
            settings,
            LockManager(),
            event="push",
            body=body,
            signature_header=_sign(secret, body),
        )

        assert status == 400

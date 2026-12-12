"""Token-first git credential storage (``store_credential``) and its surfaces."""

import os
import shlex
import subprocess
from pathlib import Path
from unittest.mock import patch
from urllib.parse import unquote

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from oduflow import git_ops
from oduflow.errors import ExternalCommandError
from oduflow.git_ops import (
    DEFAULT_TOKEN_USERNAME,
    InvalidRepoURLError,
    normalize_credential_host,
    store_credential,
)
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui


def _stored_lines(cred_file):
    if not os.path.exists(cred_file):
        return []
    with open(cred_file) as f:
        return [line.strip() for line in f if line.strip()]


class TestNormalizeCredentialHost:
    @pytest.mark.parametrize(
        "raw, expected",
        [
            ("github.com", "github.com"),
            ("  GitHub.com  ", "github.com"),
            ("git.example.com:8443", "git.example.com:8443"),
            ("https://github.com/owner/repo.git", "github.com"),
            ("https://git.example.com:8443/owner/repo.git", "git.example.com:8443"),
            ("github.com/", "github.com"),
        ],
    )
    def test_accepts_host_port_and_url(self, raw, expected):
        assert normalize_credential_host(raw) == expected

    @pytest.mark.parametrize(
        "raw",
        [
            "",
            "   ",
            "github.com/owner/repo",
            "ssh://git@github.com",
            "host:notaport",
            "user:pat@github.com",
        ],
    )
    def test_rejects_garbage(self, raw):
        with pytest.raises(InvalidRepoURLError):
            normalize_credential_host(raw)


@pytest.fixture
def allow_any_host():
    """Skip DNS-based SSRF resolution so tests run offline with made-up hosts."""
    with patch("oduflow.url_safety.assert_allowed_host"):
        yield


def test_team_store_resets_inherited_helpers_for_read_and_approve(tmp_path):
    team = str(tmp_path / "team's store")
    host = "git.example.com"
    git_ops._store_git_credentials(host, "deploy", "team", team)
    inherited = tmp_path / "ambient"
    old = f"https://deploy:ambient@{host}\n"
    inherited.write_text(old)
    config = tmp_path / "global"
    config.write_text(
        f"[credential]\n\thelper = store --file {shlex.quote(str(inherited))}\n"
    )
    env = git_ops.git_env_for_team(team)
    env["GIT_CONFIG_GLOBAL"] = str(config)
    fields = f"protocol=https\nhost={host}\nusername=deploy\n"
    filled = subprocess.run(
        ["git", "credential", "fill"],
        input=fields + "\n",
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )
    assert "password=team" in filled.stdout
    subprocess.run(
        ["git", "credential", "approve"],
        input=fields + "password=new\n\n",
        text=True,
        capture_output=True,
        check=True,
        env=env,
    )
    assert inherited.read_text() == old
    assert _stored_lines(team) == [f"https://deploy:new@{host}"]


@pytest.mark.usefixtures("allow_any_host")
class TestStoreCredential:
    def test_stores_token_with_default_username_and_checks_provider(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with patch.object(
            git_ops, "_check_token_with_provider", return_value="valid"
        ) as check:
            result = store_credential("github.com", "ghp_secret", cred_file)

        assert result == {
            "host": "github.com",
            "username": DEFAULT_TOKEN_USERNAME,
            "status": "authenticated",
        }
        check.assert_called_once_with(
            "github.com", DEFAULT_TOKEN_USERNAME, "ghp_secret"
        )
        assert _stored_lines(cred_file) == [
            f"https://{DEFAULT_TOKEN_USERNAME}:ghp_secret@github.com"
        ]
        assert oct(os.stat(cred_file).st_mode & 0o777) == "0o600"

    def test_unknown_host_is_saved_unverified_without_network(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with patch("urllib.request.urlopen") as urlopen:
            result = store_credential(
                "git.example.com:8443", "tok", cred_file, username="deploy"
            )
        urlopen.assert_not_called()
        assert result["status"] == "unverified"
        # git's store helper percent-encodes the port separator in the host.
        assert [unquote(line) for line in _stored_lines(cred_file)] == [
            "https://deploy:tok@git.example.com:8443"
        ]

    def test_provider_rejection_removes_the_token(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with (
            patch.object(git_ops, "_check_token_with_provider", return_value="invalid"),
            pytest.raises(ExternalCommandError, match="rejected the token"),
        ):
            store_credential("github.com", "bad", cred_file)
        assert _stored_lines(cred_file) == []

    def test_rejected_rotation_keeps_working_credentials(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        git_ops._store_git_credentials(
            "github.com", DEFAULT_TOKEN_USERNAME, "old", cred_file
        )
        git_ops._store_git_credentials("github.com", "other", "other-token", cred_file)
        before = Path(cred_file).read_bytes()
        with (
            patch.object(git_ops, "_check_token_with_provider", return_value="invalid"),
            pytest.raises(ExternalCommandError, match="rejected the token"),
        ):
            store_credential("github.com", "bad", cred_file)
        assert Path(cred_file).read_bytes() == before

    def test_verifies_with_ls_remote_when_repo_url_given(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with (
            patch.object(git_ops, "_verify_repo_access") as verify,
            patch.object(git_ops, "_check_token_with_provider") as check,
        ):
            result = store_credential(
                "github.com",
                "ghp_secret",
                cred_file,
                verify_repo_url="https://github.com/owner/repo.git",
            )
        verify.assert_called_once_with(
            "https://github.com/owner/repo.git",
            "github.com",
            DEFAULT_TOKEN_USERNAME,
            "ghp_secret",
        )
        check.assert_not_called()
        assert result["status"] == "unverified"
        assert len(_stored_lines(cred_file)) == 1

    @pytest.mark.parametrize("legacy", [False, True])
    @pytest.mark.parametrize("succeeds", [False, True])
    def test_repo_check_uses_only_candidate_and_never_proves_auth(
        self, tmp_path, legacy, succeeds
    ):
        cred_file = str(tmp_path / "team store" / "creds")
        host = "git.example.com:8443"
        git_ops._store_git_credentials(host, "deploy", "old", cred_file)
        git_ops._store_git_credentials(host, "other", "other-token", cred_file)
        before = Path(cred_file).read_bytes()
        run = subprocess.run
        candidates = []

        def fake_remote(argv, **kwargs):
            if argv[1] != "ls-remote":
                return run(argv, **kwargs)
            assert argv[-1] == "https://git.example.com:8443/org/repo"
            env = kwargs["env"]
            helpers = [
                env[f"GIT_CONFIG_VALUE_{i}"]
                for i in range(int(env["GIT_CONFIG_COUNT"]))
                if env[f"GIT_CONFIG_KEY_{i}"] == "credential.helper"
            ]
            assert helpers[0] == ""
            candidate = Path(shlex.split(helpers[1])[-1])
            candidates.append(candidate)
            assert (
                unquote(candidate.read_text().strip()) == f"https://deploy:new@{host}"
            )
            assert Path(cred_file).read_bytes() == before
            if not succeeds:
                # Git erases rejected credentials from the configured store.
                candidate.unlink()
                raise subprocess.CalledProcessError(128, argv, stderr=b"denied")
            return subprocess.CompletedProcess(argv, 0)

        def save():
            if legacy:
                return git_ops.setup_repo_auth(
                    f"https://deploy:new@{host}/org/repo", cred_file
                )
            return store_credential(
                host,
                "new",
                cred_file,
                username="deploy",
                verify_repo_url=f"https://{host}/org/repo",
            )

        with (
            patch("oduflow.url_safety.assert_allowed_host") as allowed,
            patch("subprocess.run", side_effect=fake_remote),
            patch.object(git_ops, "_check_token_with_provider") as check,
        ):
            if succeeds:
                result = save()
                assert result["status"] == "unverified"
                assert result["host"] == host
                assert {unquote(line) for line in _stored_lines(cred_file)} == {
                    f"https://deploy:new@{host}",
                    f"https://other:other-token@{host}",
                }
            else:
                with pytest.raises(ExternalCommandError, match="denied"):
                    save()
                assert Path(cred_file).read_bytes() == before
            assert allowed.call_args_list
            assert all(
                call.args == ("git.example.com",) for call in allowed.call_args_list
            )
            check.assert_not_called()
        assert len(candidates) == 1
        assert not candidates[0].parent.exists()

    def test_token_first_access_check_requires_https(self, tmp_path):
        with pytest.raises(InvalidRepoURLError, match="HTTPS"):
            store_credential(
                "git.example.com",
                "tok",
                str(tmp_path / "creds"),
                verify_repo_url="http://git.example.com/org/repo",
            )

    def test_repo_url_on_another_host_is_rejected_before_storing(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with pytest.raises(InvalidRepoURLError, match="does not match"):
            store_credential(
                "github.com",
                "ghp_secret",
                cred_file,
                verify_repo_url="https://gitlab.com/owner/repo.git",
            )
        assert not os.path.exists(cred_file)

    @pytest.mark.parametrize("token", ["", "  ", "a\nb"])
    def test_rejects_empty_or_multiline_token(self, tmp_path, token):
        with pytest.raises(InvalidRepoURLError):
            store_credential("github.com", token, str(tmp_path / "creds"))

    def test_rejects_username_with_url_delimiters(self, tmp_path):
        with pytest.raises(InvalidRepoURLError):
            store_credential(
                "github.com", "tok", str(tmp_path / "creds"), username="a:b"
            )

    def test_same_username_replaces_token_different_keeps_both(self, tmp_path):
        cred_file = str(tmp_path / "creds")
        with patch.object(git_ops, "_check_token_with_provider", return_value="valid"):
            store_credential("github.com", "one", cred_file)
            store_credential("github.com", "two", cred_file)
            store_credential("github.com", "three", cred_file, username="other")
        lines = _stored_lines(cred_file)
        assert f"https://{DEFAULT_TOKEN_USERNAME}:one@github.com" not in lines
        assert f"https://{DEFAULT_TOKEN_USERNAME}:two@github.com" in lines
        assert "https://other:three@github.com" in lines


def test_store_credential_blocks_loopback_before_storing(tmp_path):
    from oduflow.url_safety import BlockedURLError

    cred_file = str(tmp_path / "creds")
    with pytest.raises(BlockedURLError):
        store_credential("127.0.0.1", "pat", cred_file)
    assert not os.path.exists(cred_file)


def _client(tmp_path):
    team = TeamSettings(team_id="1", hostname="example.com", data_dir=str(tmp_path))
    settings = Settings(base_data_dir=str(tmp_path), teams={"1": team})
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    return TestClient(app), team


class TestCredentialAddRoute:
    def test_token_only_username_never_reaches_dashboard(self, tmp_path):
        client, team = _client(tmp_path)
        cred_file = team.git_credentials_file()
        git_ops.extract_and_store_inline_credentials(
            "https://secret%2Btoken@github.com/org/repo", cred_file
        )
        git_ops.extract_and_store_inline_credentials(
            "https://dev%40org:p%2Bss@git.example.com:8443/org/repo", cred_file
        )
        response = client.get("/api/credentials")
        assert response.status_code == 200
        assert "secret" not in response.text
        assert response.json()["credentials"] == [
            {
                "host": "git.example.com:8443",
                "username": "dev@org",
                "token_masked": "****",
            }
        ]
        assert git_ops.delete_credential("git.example.com:8443", "dev@org", cred_file)
        assert "secret+token" in unquote(Path(cred_file).read_text())

    def test_token_body_uses_store_credential(self, tmp_path):
        client, team = _client(tmp_path)
        with patch(
            "oduflow.git_ops.store_credential",
            return_value={
                "host": "github.com",
                "username": "x",
                "status": "authenticated",
            },
        ) as store:
            r = client.post(
                "/api/credentials/add",
                json={"token": "ghp_secret", "username": "x", "repo_url": ""},
            )
        assert r.status_code == 200, r.text
        assert r.json()["result"]["status"] == "authenticated"
        store.assert_called_once_with(
            host="github.com",
            token="ghp_secret",
            username="x",
            verify_repo_url="",
            cred_file=team.git_credentials_file(),
        )

    def test_legacy_repo_url_body_still_works(self, tmp_path):
        client, team = _client(tmp_path)
        with patch(
            "oduflow.git_ops.setup_repo_auth",
            return_value={
                "repo_url": "https://github.com/o/r.git",
                "host": "github.com",
                "status": "unverified",
            },
        ) as setup:
            r = client.post(
                "/api/credentials/add",
                json={"repo_url": "https://user:pat@github.com/o/r.git"},
            )
        assert r.status_code == 200, r.text
        setup.assert_called_once_with(
            "https://user:pat@github.com/o/r.git", cred_file=team.git_credentials_file()
        )
        assert r.json()["result"]["status"] == "unverified"
        assert "user:pat" not in r.text

    def test_missing_token_and_url_is_400(self, tmp_path):
        client, _ = _client(tmp_path)
        r = client.post("/api/credentials/add", json={"host": "github.com"})
        assert r.status_code == 400
        assert "token" in r.json()["error"]

    def test_flow_error_is_400_with_message(self, tmp_path):
        client, _ = _client(tmp_path)
        r = client.post(
            "/api/credentials/add",
            json={"token": "tok", "host": "github.com/owner/repo"},
        )
        assert r.status_code == 400
        assert "hostname" in r.json()["error"]

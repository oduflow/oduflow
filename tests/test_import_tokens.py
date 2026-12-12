"""Unit tests for the Odoo.sh import tokens and their sliding expiry."""

import json
import os

import pytest

from oduflow import import_tokens
from oduflow.errors import NotFoundError, PrerequisiteNotMetError
from oduflow.settings import Settings, TeamSettings


def _team(tmp_path):
    return TeamSettings(team_id="1", data_dir=str(tmp_path))


def _settings(team):
    return Settings(teams={team.team_id: team})


def test_create_and_load_roundtrip(tmp_path):
    team = _team(tmp_path)
    settings = _settings(team)
    rec = import_tokens.create_token(team, "zipfit")
    assert rec["template_name"] == "zipfit"
    assert rec["addon_error_policy"] == "strict"
    team2, rec2 = import_tokens.load_token(settings, rec["token"])
    assert team2.team_id == "1"
    assert rec2["token"] == rec["token"]
    assert rec2["template_name"] == "zipfit"
    assert rec2["addon_error_policy"] == "strict"


def test_best_effort_addon_policy_roundtrip(tmp_path):
    team = _team(tmp_path)
    settings = _settings(team)
    rec = import_tokens.create_token(
        team,
        "zipfit",
        addon_error_policy="best_effort",
    )

    _team2, loaded = import_tokens.load_token(settings, rec["token"])

    assert loaded["addon_error_policy"] == "best_effort"


def test_invalid_addon_policy_rejected(tmp_path):
    with pytest.raises(ValueError, match="addon_error_policy"):
        import_tokens.create_token(
            _team(tmp_path),
            "zipfit",
            addon_error_policy="ignore_everything",
        )


def test_malformed_and_unknown_tokens_raise_not_found(tmp_path):
    settings = _settings(_team(tmp_path))
    with pytest.raises(NotFoundError):
        import_tokens.load_token(settings, "")
    with pytest.raises(NotFoundError):
        import_tokens.load_token(settings, "has spaces!")
    # Well-formed shape but never issued.
    with pytest.raises(NotFoundError):
        import_tokens.load_token(settings, "a" * 24)


def test_only_an_expired_token_is_reported_as_expired(tmp_path):
    # import-odoo.sh tells the two 401s apart by the word "expired": an expired
    # token resumes with a new one, while an unknown one may have been used up
    # by a finalize that already published the template.
    team = _team(tmp_path)
    settings = _settings(team)
    with pytest.raises(import_tokens.InvalidImportTokenError) as unknown:
        import_tokens.load_token(settings, "a" * 24)
    assert "expired" not in str(unknown.value).lower()
    rec = import_tokens.create_token(team, "tpl")
    import_tokens.invalidate(team, rec["token"])
    with pytest.raises(import_tokens.InvalidImportTokenError) as used_up:
        import_tokens.load_token(settings, rec["token"])
    assert "expired" not in str(used_up.value).lower()
    assert "expired" in import_tokens.EXPIRED_MESSAGE


def test_expired_token_keeps_answering_expired(tmp_path):
    # Regression (#412): the first expired request deleted the token, so the
    # client's retries got "unknown token" (404), which reads like a routing
    # problem. Every retry must hear "expired" again.
    team = _team(tmp_path)
    settings = _settings(team)
    rec = import_tokens.create_token(team, "tpl", ttl_seconds=1, now=1000.0)
    for _ in range(3):
        with pytest.raises(import_tokens.ExpiredImportTokenError, match="expired"):
            import_tokens.load_token(settings, rec["token"], now=1002.0)
    assert os.path.isfile(import_tokens._token_path(team, rec["token"]))


def test_invalidate_deletes_token(tmp_path):
    team = _team(tmp_path)
    settings = _settings(team)
    rec = import_tokens.create_token(team, "tpl")
    import_tokens.invalidate(team, rec["token"])
    with pytest.raises(NotFoundError):
        import_tokens.load_token(settings, rec["token"])


def test_create_reaps_tokens_past_their_absolute_deadline(tmp_path):
    team = _team(tmp_path)
    old = import_tokens.create_token(
        team, "old", ttl_seconds=1, max_lifetime_seconds=100, now=1000.0
    )
    idle = import_tokens.create_token(team, "idle", ttl_seconds=1, now=1000.0)
    # A later mint triggers cleanup of the token past its absolute deadline;
    # the one that only went idle stays to keep answering "expired".
    import_tokens.create_token(team, "new", now=5000.0)
    assert not os.path.exists(import_tokens._token_path(team, old["token"]))
    assert os.path.exists(import_tokens._token_path(team, idle["token"]))


def test_invalid_template_name_rejected(tmp_path):
    team = _team(tmp_path)
    with pytest.raises(ValueError):
        import_tokens.create_token(team, "../escape")


class TestTokenShape:
    def test_a_minted_token_is_32_url_safe_chars(self, tmp_path):
        # The regex below is what keeps a token out of a path-traversal
        # position, so the minted shape has to stay inside it.
        rec = import_tokens.create_token(_team(tmp_path), "zipfit")

        token = str(rec["token"])
        assert len(token) == 32
        assert import_tokens._TOKEN_RE.match(token)

    @pytest.mark.parametrize(
        "bad",
        [
            "../../etc/passwd",
            "a/b",
            "short",
            "with space",
            "with.dot",
            "x" * 65,
        ],
    )
    def test_malformed_tokens_are_rejected_before_touching_the_disk(
        self, tmp_path, bad
    ):
        # A non-empty but malformed token must still be refused; only checking
        # for emptiness would let a traversal segment reach _token_path.
        settings = _settings(_team(tmp_path))

        with pytest.raises(NotFoundError):
            import_tokens.load_token(settings, bad)

    def test_an_empty_token_is_rejected(self, tmp_path):
        with pytest.raises(NotFoundError):
            import_tokens.load_token(_settings(_team(tmp_path)), "")


class TestExpiryBoundary:
    def test_a_token_is_valid_up_to_its_expiry_instant(self, tmp_path):
        # The check is `expires_at < now`, so the token survives the exact
        # second it expires.
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit", ttl_seconds=100, now=1000.0)

        _, loaded = import_tokens.load_token(
            _settings(team), str(rec["token"]), now=1100.0
        )

        assert loaded["token"] == rec["token"]

    def test_a_token_is_dead_one_second_later(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit", ttl_seconds=100, now=1000.0)

        with pytest.raises(PrerequisiteNotMetError):
            import_tokens.load_token(_settings(team), str(rec["token"]), now=1101.0)

    def test_a_record_without_an_expiry_is_treated_as_expired(self, tmp_path):
        # Default 0, not 1: a hand-written record missing expires_at must not
        # be honoured indefinitely.
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit")
        path = import_tokens._token_path(team, str(rec["token"]))
        with open(path, "w") as f:
            json.dump({"token": rec["token"], "template_name": "zipfit"}, f)

        with pytest.raises(PrerequisiteNotMetError):
            import_tokens.load_token(_settings(team), str(rec["token"]))


class TestCleanupExpired:
    def test_a_token_at_its_absolute_deadline_survives_the_reap(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(
            team, "zipfit", ttl_seconds=10, max_lifetime_seconds=100, now=1000.0
        )

        import_tokens._cleanup_expired(team, now=1100.0)

        assert os.path.isfile(import_tokens._token_path(team, str(rec["token"])))

    def test_a_token_past_its_absolute_deadline_is_reaped(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(
            team, "zipfit", ttl_seconds=10, max_lifetime_seconds=100, now=1000.0
        )

        import_tokens._cleanup_expired(team, now=1101.0)

        assert not os.path.isfile(import_tokens._token_path(team, str(rec["token"])))

    def test_an_idle_token_is_kept_until_its_absolute_deadline(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(
            team, "zipfit", ttl_seconds=10, max_lifetime_seconds=100, now=1000.0
        )

        import_tokens._cleanup_expired(team, now=1050.0)

        assert os.path.isfile(import_tokens._token_path(team, str(rec["token"])))
        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(_settings(team), str(rec["token"]), now=1050.0)

    def test_an_unreadable_token_file_is_dropped(self, tmp_path):
        team = _team(tmp_path)
        import_tokens.create_token(team, "zipfit")
        junk = os.path.join(import_tokens._tokens_dir(team), "garbage.json")
        with open(junk, "w") as f:
            f.write("{not json")

        import_tokens._cleanup_expired(team, now=0.0)

        assert not os.path.isfile(junk)

    def test_non_json_files_are_left_alone(self, tmp_path):
        team = _team(tmp_path)
        import_tokens.create_token(team, "zipfit")
        other = os.path.join(import_tokens._tokens_dir(team), "README.txt")
        with open(other, "w") as f:
            f.write("keep me")

        import_tokens._cleanup_expired(team, now=10**9)

        assert os.path.isfile(other)

    def test_a_missing_directory_is_not_an_error(self, tmp_path):
        import_tokens._cleanup_expired(_team(tmp_path), now=0.0)  # must not raise


class TestCrossTeamLookup:
    def test_a_token_is_found_in_the_team_that_minted_it(self, tmp_path):
        first = TeamSettings(team_id="1", data_dir=str(tmp_path / "t1"))
        second = TeamSettings(
            team_id="2",
            data_dir=str(tmp_path / "t2"),
            port_range_start=50100,
            port_range_end=50200,
        )
        settings = Settings(teams={"1": first, "2": second})
        rec = import_tokens.create_token(second, "zipfit")

        team, loaded = import_tokens.load_token(settings, str(rec["token"]))

        assert team.team_id == "2"
        assert loaded["template_name"] == "zipfit"


class TestSlidingExpiry:
    """#412: the 15 minutes bound idle time, not the length of an upload."""

    def test_an_unused_token_expires_after_the_idle_ttl(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit", now=1000.0)
        idle = import_tokens.IDLE_TTL_SECONDS

        assert rec["expires_at"] == 1000.0 + idle
        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(
                _settings(team), str(rec["token"]), now=1000.0 + idle + 1
            )

    def test_each_use_moves_the_idle_deadline(self, tmp_path):
        team = _team(tmp_path)
        settings = _settings(team)
        rec = import_tokens.create_token(team, "zipfit", ttl_seconds=100, now=1000.0)
        token = str(rec["token"])

        # Requests 90 s apart for far longer than the 100 s TTL.
        for now in range(1090, 2000, 90):
            _, loaded = import_tokens.load_token(settings, token, now=float(now))
            assert loaded["expires_at"] == now + 100

        # Then it goes idle and expires 100 s after the last use.
        last = 1990.0
        import_tokens.load_token(settings, token, now=last + 100)
        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(settings, token, now=last + 100 + 100 + 1)

    def test_use_never_extends_past_the_absolute_deadline(self, tmp_path):
        team = _team(tmp_path)
        settings = _settings(team)
        rec = import_tokens.create_token(
            team, "zipfit", ttl_seconds=100, max_lifetime_seconds=250, now=1000.0
        )
        token = str(rec["token"])

        import_tokens.load_token(settings, token, now=1090.0)
        _, loaded = import_tokens.load_token(settings, token, now=1180.0)
        assert loaded["expires_at"] == 1250.0  # not 1280
        import_tokens.load_token(settings, token, now=1250.0)
        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(settings, token, now=1251.0)

    def test_the_default_absolute_deadline_is_24_hours(self, tmp_path):
        rec = import_tokens.create_token(_team(tmp_path), "zipfit", now=1000.0)

        assert rec["max_expires_at"] == 1000.0 + 24 * 60 * 60

    def test_an_expired_token_is_not_revived_by_a_late_request(self, tmp_path):
        team = _team(tmp_path)
        settings = _settings(team)
        rec = import_tokens.create_token(team, "zipfit", ttl_seconds=100, now=1000.0)

        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(settings, str(rec["token"]), now=1101.0)
        with open(import_tokens._token_path(team, str(rec["token"]))) as f:
            assert json.load(f)["expires_at"] == 1100.0

    def test_a_finished_request_extends_even_after_a_long_body(self, tmp_path):
        # A request accepted at 1050 streams its body until 1300, past the
        # 100 s idle deadline it started with. Its end counts as use.
        team = _team(tmp_path)
        settings = _settings(team)
        rec = import_tokens.create_token(team, "zipfit", ttl_seconds=100, now=1000.0)
        token = str(rec["token"])
        import_tokens.load_token(settings, token, now=1050.0)

        import_tokens.touch(team, token, now=1300.0)

        _, loaded = import_tokens.load_token(settings, token, now=1390.0)
        assert loaded["token"] == token

    def test_a_finished_request_respects_the_absolute_deadline(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(
            team, "zipfit", ttl_seconds=100, max_lifetime_seconds=250, now=1000.0
        )
        token = str(rec["token"])

        import_tokens.touch(team, token, now=1300.0)

        with pytest.raises(import_tokens.ExpiredImportTokenError):
            import_tokens.load_token(_settings(team), token, now=1300.0)

    def test_a_finished_request_does_not_bring_back_a_finalized_token(self, tmp_path):
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit")
        token = str(rec["token"])
        import_tokens.invalidate(team, token)

        import_tokens.touch(team, token)

        assert not os.path.exists(import_tokens._token_path(team, token))
        with pytest.raises(import_tokens.InvalidImportTokenError):
            import_tokens.load_token(_settings(team), token)

    def test_a_token_minted_before_sliding_expiry_still_slides(self, tmp_path):
        # Token files written by an older Oduflow carry neither idle_ttl nor
        # max_expires_at; an upload already running across the upgrade keeps
        # its token alive with the defaults.
        team = _team(tmp_path)
        rec = import_tokens.create_token(team, "zipfit", now=1000.0)
        token = str(rec["token"])
        legacy = {
            k: v for k, v in rec.items() if k not in {"idle_ttl", "max_expires_at"}
        }
        with open(import_tokens._token_path(team, token), "w") as f:
            json.dump(legacy, f)
        settings = _settings(team)

        _, loaded = import_tokens.load_token(settings, token, now=1800.0)

        assert loaded["expires_at"] == 1800.0 + import_tokens.IDLE_TTL_SECONDS
        assert loaded["max_expires_at"] == 1000.0 + 24 * 60 * 60

    def test_errors_keep_their_flow_error_types(self, tmp_path):
        # Callers that catch the broader types keep working.
        assert issubclass(import_tokens.InvalidImportTokenError, NotFoundError)
        assert issubclass(
            import_tokens.ExpiredImportTokenError, PrerequisiteNotMetError
        )


def test_private_token_store_tightens_existing_directory(tmp_path):
    directory = tmp_path / "import_tokens"
    directory.mkdir()
    directory.chmod(0o755)
    token = import_tokens.create_token(_team(tmp_path), "demo")["token"]
    assert directory.stat().st_mode & 0o777 == 0o700
    assert (directory / (token + ".json")).stat().st_mode & 0o777 == 0o600

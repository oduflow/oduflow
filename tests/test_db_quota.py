from unittest.mock import patch

import pytest

from oduflow.docker_ops.system_ops import check_db_quota, get_team_db_usage_bytes
from oduflow.errors import PrerequisiteNotMetError
from oduflow.naming import get_env_refresh_db_name
from oduflow.settings import Settings, TeamSettings

GB = 1024**3

# pg_database rows as psql -tAc returns them: "datname|size" per line.
_ROWS = "\n".join(
    [
        f"postgres|{10 * 1024}",
        f"oduflow_1_main|{2 * GB}",
        f"oduflow_1_feature-x|{1 * GB}",
        f"oduflow_template_1_prod|{4 * GB}",
        f"oduflow_service_1_events|{1 * GB}",
        f"oduflow_2_main|{30 * GB}",  # another team: not counted
        f"oduflow_template_2_prod|{30 * GB}",
    ]
)


def _team(quota_gb: int = 0) -> TeamSettings:
    return TeamSettings(team_id="1", db_quota_gb=quota_gb)


def test_usage_sums_only_the_teams_databases():
    with (
        patch(
            "oduflow.docker_ops.system_ops._exec_sql", return_value=_ROWS
        ) as exec_sql,
        patch(
            "oduflow.service_database_credentials.list_names", return_value=["events"]
        ),
    ):
        used = get_team_db_usage_bytes(None, Settings(), _team())
    assert used == 8 * GB  # envs + template + service DB; team 2/postgres excluded
    assert exec_sql.call_count == 1  # one catalog query, no per-DB roundtrips


def test_service_databases_are_matched_by_exact_name_not_by_prefix():
    """Team ids are unvalidated, so ``oduflow_service_1_`` as a *prefix* would
    also swallow the environment databases of a team literally named
    ``service_1`` and bill them to team 1."""
    rows = "\n".join(
        [
            f"oduflow_service_1_events|{1 * GB}",  # team 1 owns this one
            f"oduflow_service_1_main|{30 * GB}",  # env DB of team "service_1"
        ]
    )
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=rows),
        patch(
            "oduflow.service_database_credentials.list_names", return_value=["events"]
        ),
    ):
        used = get_team_db_usage_bytes(None, Settings(), _team())

    assert used == 1 * GB


def test_refresh_scratch_databases_count_for_their_own_team_only():
    """A refresh stages a clone of the whole template, so it has to count. The
    legacy names belong to no team and merely collide with the environment
    prefix of a team called ``sync``."""
    staged = get_env_refresh_db_name("1", "sync", "0123456789abcdef")
    rows = "\n".join(
        [
            f"{staged}|{3 * GB}",
            f"oduflow_sync_{'a' * 32}|{30 * GB}",
            f"oduflow_previous_{'b' * 32}|{30 * GB}",
        ]
    )
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=rows),
        patch("oduflow.service_database_credentials.list_names", return_value=[]),
    ):
        assert get_team_db_usage_bytes(None, Settings(), _team()) == 3 * GB
        # Team "sync" shares its environment prefix with the legacy names.
        sync_team = TeamSettings(team_id="sync")
        assert get_team_db_usage_bytes(None, Settings(), sync_team) == 0


def test_a_refresh_database_is_not_billed_to_a_team_sharing_its_prefix():
    """Team "a"'s environment prefix also covers team "a_b"'s refresh names."""
    theirs = get_env_refresh_db_name("a_b", "previous", "0123456789abcdef")
    mine = get_env_refresh_db_name("a", "sync", "0123456789abcdef")
    rows = f"{theirs}|{5 * GB}\n{mine}|{2 * GB}"
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=rows),
        patch("oduflow.service_database_credentials.list_names", return_value=[]),
    ):
        assert get_team_db_usage_bytes(None, Settings(), TeamSettings(team_id="a")) == (
            2 * GB
        )
        assert get_team_db_usage_bytes(
            None, Settings(), TeamSettings(team_id="a_b")
        ) == (5 * GB)


def test_under_quota_passes():
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=_ROWS),
        patch(
            "oduflow.service_database_credentials.list_names", return_value=["events"]
        ),
    ):
        check_db_quota(None, Settings(), _team(quota_gb=9))


def test_over_quota_raises():
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=_ROWS),
        patch(
            "oduflow.service_database_credentials.list_names", return_value=["events"]
        ),
    ):
        with pytest.raises(PrerequisiteNotMetError, match="database quota exceeded"):
            check_db_quota(None, Settings(), _team(quota_gb=8))


def test_zero_disables_without_querying():
    with patch("oduflow.docker_ops.system_ops._exec_sql") as exec_sql:
        check_db_quota(None, Settings(), _team(quota_gb=0))
    exec_sql.assert_not_called()


def test_recreate_subtracts_only_the_db_being_replaced():
    # 8 GiB used, of which 2 GiB belong to main. Replacing it with 2 fits
    # a 9 GiB quota, but a 3 GiB replacement hits the same limit as create.
    with (
        patch("oduflow.docker_ops.system_ops._exec_sql", return_value=_ROWS),
        patch(
            "oduflow.service_database_credentials.list_names", return_value=["events"]
        ),
    ):
        check_db_quota(
            None, Settings(), _team(9), 2 * GB, replacing_database="oduflow_1_main"
        )
        with pytest.raises(PrerequisiteNotMetError, match="database quota exceeded"):
            check_db_quota(
                None, Settings(), _team(9), 3 * GB, replacing_database="oduflow_1_main"
            )

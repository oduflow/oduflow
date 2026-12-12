"""Regression test for issue #40: env DB roles must not be superuser members."""

from unittest.mock import MagicMock, patch

from oduflow.docker_ops import system_ops
from oduflow.settings import Settings, TeamSettings


def test_create_pg_role_revokes_superuser_membership():
    settings = Settings(teams={"1": TeamSettings(team_id="1")})
    client = MagicMock()

    issued: list[str] = []

    def _fake_exec(_client, _settings, sql, db=None, container_name=None):
        issued.append(sql)
        return ""

    with patch.object(system_ops, "_exec_sql", side_effect=_fake_exec):
        system_ops._create_pg_role(
            client, settings, "u_1_main", "secretpw", "oduflow_1_main"
        )

    # Must REVOKE superuser-role membership and must NOT grant it.
    assert any(
        s.strip().startswith("REVOKE") and settings.db_user in s for s in issued
    ), issued
    assert [s for s in issued if "GRANT" in s] == [
        'GRANT CONNECT ON DATABASE postgres TO "u_1_main";'
    ]


def test_prod_login_releases_maintenance_grant_before_drop():
    settings = Settings(teams={"1": TeamSettings(team_id="1")})
    client = MagicMock()
    with patch.object(system_ops, "_exec_sql") as sql:
        system_ops._create_pg_role(
            client,
            settings,
            "u_1_prod-shop",
            "secretpw",
            "oduflow_1_prod-shop",
            container_name=settings.prod_db_container,
        )
        system_ops._drop_pg_role(
            client, settings, "u_1_prod-shop", container_name=settings.prod_db_container
        )
    calls = sql.call_args_list
    assert all(c.kwargs["container_name"] == settings.prod_db_container for c in calls)
    queries = [c.args[2] for c in calls]
    assert (
        queries.index('GRANT CONNECT ON DATABASE postgres TO "u_1_prod-shop";')
        < queries.index('DROP OWNED BY "u_1_prod-shop";')
        < queries.index('DROP ROLE IF EXISTS "u_1_prod-shop";')
    )

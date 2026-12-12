from __future__ import annotations

from oduflow import upgrade_neutralize


class _Cursor:
    """Answers the information_schema probe from a set of (table, column)."""

    def __init__(self, columns: set[tuple[str, str]]):
        self.columns = columns
        self.updates: list[tuple[str, tuple]] = []
        self.rowcount = 0
        self._row = None

    def execute(self, sql: str, params: tuple = ()) -> None:
        if sql.startswith("SELECT 1 FROM information_schema.columns"):
            self._row = (1,) if params in self.columns else None
        else:
            self.updates.append((sql, params))
            self.rowcount = 2

    def fetchone(self):
        return self._row


def test_odoo_19_schema_disables_providers_through_state():
    cr = _Cursor(
        {
            ("ir_mail_server", "active"),
            ("fetchmail_server", "active"),
            ("payment_provider", "state"),
            ("payment_provider", "is_published"),
        }
    )
    changed = upgrade_neutralize.neutralize(cr)
    assert changed == {
        "ir_mail_server.active": 2,
        "fetchmail_server.active": 2,
        "payment_provider.state": 2,
        "payment_provider.is_published": 2,
    }
    assert cr.updates[0] == (
        "UPDATE ir_mail_server SET active = %s WHERE active IS DISTINCT FROM %s",
        (False, False),
    )
    assert cr.updates[2][1] == ("disabled", "disabled")


def test_odoo_20_schema_deactivates_providers():
    cr = _Cursor({("ir_mail_server", "active"), ("payment_provider", "active")})
    assert upgrade_neutralize.neutralize(cr) == {
        "ir_mail_server.active": 2,
        "payment_provider.active": 2,
    }


def test_odoo_15_acquirer_and_missing_modules():
    cr = _Cursor({("ir_mail_server", "active"), ("payment_acquirer", "state")})
    assert set(upgrade_neutralize.neutralize(cr)) == {
        "ir_mail_server.active",
        "payment_acquirer.state",
    }


def test_runner_neutralizes_before_checks_and_before_verify():
    from oduflow.upgrade_runs import SUPERVISOR

    order = [
        SUPERVISOR.index("code = neutralize()"),
        SUPERVISOR.index('data_check("before")\n'),
        SUPERVISOR.index("code = subprocess.run(args)"),
        SUPERVISOR.index('data_check("after")'),
        SUPERVISOR.rindex("code = neutralize()"),
        SUPERVISOR.index('"checks" / "verify.py"'),
    ]
    assert order == sorted(order)


class _Exec:
    def __init__(self, exit_code: int, output: bytes = b""):
        self.exit_code = exit_code
        self.output = output


def test_prepare_copies_and_runs_the_script(monkeypatch):
    from unittest.mock import MagicMock

    from oduflow.docker_ops import env_ops

    copied = []
    monkeypatch.setattr(
        env_ops,
        "_copy_file_to_container",
        lambda container, src, dest, **kw: copied.append((src, dest, kw)),
    )
    container = MagicMock()
    container.exec_run.return_value = _Exec(0)
    env_ops._neutralize_upgrade_copy(container, "oduflow_1_upg")
    assert copied == [
        (
            upgrade_neutralize.__file__,
            "/tmp/oduflow-upgrade",
            {"archive_name": "oduflow_neutralize.py", "mode": 0o644},
        )
    ]
    commands = [call.args[0] for call in container.exec_run.call_args_list]
    assert commands == [
        ["mkdir", "-p", "/tmp/oduflow-upgrade"],
        ["python3", "/tmp/oduflow-upgrade/oduflow_neutralize.py", "oduflow_1_upg"],
    ]


def test_prepare_fails_when_neutralization_fails(monkeypatch):
    from unittest.mock import MagicMock

    import pytest

    from oduflow.docker_ops import env_ops
    from oduflow.errors import ExternalCommandError

    monkeypatch.setattr(env_ops, "_copy_file_to_container", lambda *a, **k: None)
    container = MagicMock()
    container.exec_run.side_effect = [_Exec(0), _Exec(1, b"connection refused")]
    with pytest.raises(ExternalCommandError, match="neutralize upgrade copy"):
        env_ops._neutralize_upgrade_copy(container, "db")

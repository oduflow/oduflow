"""Use real Odoo 18 data and its restored archive in the Odoo 19 release runner."""

import json
import subprocess
import time
from dataclasses import replace
from pathlib import Path

import pytest

from oduflow import (
    production_registry,
    upgrade_acceptance,
    upgrade_assessment,
    upgrade_runs,
    upgrades,
)
from oduflow.docker_ops import env_ops, odoo_ops, production_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import ConflictError
from oduflow.naming import get_db_name, get_filestore_paths

pytestmark = pytest.mark.integration


def test_full_release_remains_unverified_until_restore_and_review(prepared_release):
    settings, team, path, run, container, source = prepared_release
    verify = """env.cr.execute("SELECT id, customer FROM upgrade_orders")
orders = env.cr.fetchall()
assert len(orders) == 1 and orders[0][0] == 42
partner = env['res.partner'].browse(orders[0][1])
assert partner.exists() and partner.name == 'Upgrade fixture'
attachment = env['ir.attachment'].search([('name', '=', 'fixture.bin')])
assert len(attachment) == 1 and (attachment.res_model, attachment.res_id) == ('res.partner', partner.id)
assert attachment.raw == b'original bytes'
assert env['ir.module.module'].search([('name','=','html_editor')]).state == 'installed'
"""
    upgrades.artifact(path, "pre.py", STOCK_BRIDGE)
    upgrades.artifact(path, "checks/verify.py", verify)
    upgrade_runs.start(path, run["id"], "all")
    deadline = time.monotonic() + 360
    result = upgrade_runs.inspect(path, run["id"])
    while result["state"] == "running" and time.monotonic() < deadline:
        time.sleep(2)
        result = upgrade_runs.inspect(path, run["id"])
    assert result["state"] == "succeeded", result["log"][-3500:]
    args = settings, team, path, run["id"], "candidate19"
    first = upgrade_acceptance.accept(*args)
    assert first["status"] == "needs_review"
    assert not (
        first["pending"] or first["missing_modules"] or first["unreadable_attachments"]
    )
    report = upgrade_acceptance.read_report(path, run["id"], 0, 200)
    for offset in range(200, report["total"], 200):
        report["changes"].update(
            upgrade_acceptance.read_report(path, run["id"], offset, 200)["changes"]
        )
    assert report["total"] == len(report["changes"])
    assert upgrade_acceptance.current(path) is None
    # This database has only one synthetic business workflow. Restrict its test
    # approvals to stock data and verify the actual order, owner and attachment on restore.
    framework_tables = {
        "@schema",
        "@sequence",
        "@filestore",
        "modules",
        "iap_service",
        "report_layout",
        "res_country_state",
        "res_groups",
        "res_lang",
        "res_partner",
        "res_users",
    }
    reviews = {}
    for key, group in report["changes"].items():
        assert "upgrade_orders" not in key, key
        table = key.split("/")[0]
        assert table.startswith("ir_") or table in framework_tables, key
        line = (
            8
            if table in {"ir_attachment", "@filestore"}
            else 9
            if table == "modules"
            else 5
        )
        reviews[key] = {
            "sha256": group["sha256"],
            "assertion_line": line,
            "reason": "Stock 18→19 fixture change, checked against the seeded order, its owner, bytes and editor receiver.",
        }
    upgrades.artifact(path, upgrade_acceptance.APPROVALS, json.dumps(reviews))
    accepted = upgrade_acceptance.accept(*args)
    assert accepted["status"] == "verified"
    assert accepted["migrated_inventory"] == accepted["restored_inventory"]
    assert (
        upgrade_acceptance.require_candidate(team, "candidate19")["attempt"]
        == run["id"]
    )
    team = replace(team, production_token="fixture-token", hostname="dev.example.test")
    settings = replace(
        settings,
        teams={team.team_id: team},
        routing_mode="traefik",
        routing_tls=False,
        public_scheme_setting="http",
        prod_enabled=True,
        prod_workers_cap=2,
    )
    name = "upgrade-result"
    try:
        production_ops.create_production(
            settings,
            team,
            name,
            "https://github.com/example/upgrade-fixture.git",
            "19.0",
            "upgrade.example.test",
            "odoo:19.0",
            template_name="candidate19",
        )
        role = production_ops.production_db_credentials(settings, team, name)["pg_user"]
        rows = system_ops._exec_sql(
            get_client(),
            settings,
            "SELECT o.id, p.name, a.store_fname FROM upgrade_orders o JOIN res_partner p ON p.id=o.customer "
            "JOIN ir_attachment a ON a.res_model='res.partner' AND a.res_id=p.id WHERE a.name='fixture.bin'",
            db=production_ops.prod_db_name(team, name),
            container_name=settings.prod_db_container,
            user=role,
        )
        order_id, partner_name, filename = rows.strip().split("|")
        assert (order_id, partner_name) == ("42", "Upgrade fixture")
        assert (
            Path(production_ops.prod_filestore_dir(team, name)) / filename
        ).read_bytes() == b"original bytes"
        assert not (
            Path(team.get_template_filestore_path("candidate19")) / filename
        ).samefile(Path(team.get_template_filestore_path("source18")) / filename)
        production_ops.stop_production(settings, team, name)
        frozen = upgrade_acceptance.stopped_source(get_client(), settings, team, name)
        assert (
            frozen
            and upgrade_acceptance.stopped_source(get_client(), settings, team, name)
            == frozen
        )
        # DDL can change the source after cutover planning without touching any business row.
        system_ops._exec_sql(
            get_client(),
            settings,
            "CREATE TABLE after_freeze (id integer primary key)",
            db=production_ops.prod_db_name(team, name),
            container_name=settings.prod_db_container,
            user=role,
        )
        changed = upgrade_acceptance.stopped_source(get_client(), settings, team, name)
        assert changed and changed["database"] != frozen["database"]
    finally:
        if name in production_registry.list_productions(team):
            assert not production_ops.delete_production(settings, team, name)[
                "warnings"
            ]


@pytest.fixture
def prepared_release(live_environment, tmp_path, monkeypatch):
    settings, team = live_environment
    system_ops.init_system(settings)
    repo = tmp_path / "source-repo"
    subprocess.run(["git", "init", "-qb", "18.0", str(repo)], check=True)
    subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Test",
            "-c",
            "user.email=test@example.test",
            "commit",
            "--allow-empty",
            "-qm",
            "Fixture",
        ],
        check=True,
    )
    subprocess.run(["git", "-C", str(repo), "branch", "19.0"], check=True)

    def clone(url, branch, path, team, **kwargs):
        subprocess.run(["git", "clone", "-qb", branch, str(repo), path], check=True)

    monkeypatch.setattr(env_ops, "_clone_repo", clone)
    monkeypatch.setattr(upgrades, "_bd", lambda *args, **kwargs: "[]")
    remote = "https://github.com/example/upgrade-fixture.git"
    env_ops.create_environment(
        settings, team, "18.0", remote, "odoo:18.0", env_name="source"
    )
    seeded = odoo_ops.run_odoo_shell(
        settings,
        team,
        "source",
        """
partner = env['res.partner'].create({'name': 'Upgrade fixture'})
att = env['ir.attachment'].create({'name':'fixture.bin','res_model':'res.partner',
                                   'res_id':partner.id,'raw':b'original bytes'})
assert att.store_fname
env.cr.execute("CREATE TABLE upgrade_orders (id integer primary key, customer integer)")
env.cr.execute("INSERT INTO upgrade_orders VALUES (42,%s)", (partner.id,))
""",
    )
    assert seeded["exit_code"] == 0, seeded
    env_ops.stop_environment(settings, team, "source")
    system_ops.publish_env_as_template(settings, team, "source", "source18")
    project = upgrades.create(team, "source18", 19)
    path = upgrades.directory(team, project["id"])
    branch, url, extras = upgrades.target_code(path, "19.0", remote)
    assessment = upgrade_assessment.assessment(
        settings, team, path, branch, url, extras, False
    )
    assert not assessment["issues"], assessment
    preflight = json.loads((path / "work" / upgrades.PREFLIGHT).read_text())
    upgrades.artifact(
        path,
        "checks/module-plan.json",
        json.dumps(
            {
                "source_freeze": {
                    "generation": preflight["source_generation"],
                    "reason": "Fixture server stopped before publishing source18",
                }
            }
        ),
    )
    run = upgrade_runs.prepare(settings, team, path, branch, url, "", {}, release=True)
    container = get_client().containers.get(run["container"])
    assert list(container.attrs["NetworkSettings"]["Networks"]) == [
        upgrade_acceptance.isolated_network(get_client(), settings, team)
    ]
    source = path / "runs" / run["id"] / "source.jsonl.gz"
    assert upgrade_acceptance.header(source)["installed"]["base"].startswith("18.0")
    return settings, team, path, run, container, source


def test_source_archive_roundtrip_and_lost_attachment(prepared_release, tmp_path):
    settings, team, path, run, container, source = prepared_release
    pristine = tmp_path / "pristine.gz"
    db = get_db_name(run["env_name"], team.team_id)
    upgrade_acceptance.capture(container, db, pristine)
    assert upgrade_acceptance.differences(source, pristine) == {
        "changes": {},
        "unreadable_attachments": {},
    }
    # Equal counts and equal-sized files can conceal a deleted order and damaged bytes.
    changed = odoo_ops.run_db_query(
        settings, team, run["env_name"], "UPDATE upgrade_orders SET id=43 WHERE id=42"
    )
    assert changed["exit_code"] == 0, changed
    relative = odoo_ops.run_db_query(
        settings,
        team,
        run["env_name"],
        "SELECT store_fname FROM ir_attachment WHERE name='fixture.bin'",
    )["output"].splitlines()[-1]
    merged = Path(get_filestore_paths(run["env_name"], team.workspaces_dir)["merged"])
    (merged / relative).write_bytes(b"altered bytes!")
    upgrade_acceptance.capture(container, db, pristine)
    report = upgrade_acceptance.differences(source, pristine, business=True)
    assert report["changes"]["upgrade_orders/@row"]["examples"] == ["42"]
    orders = report["business_tables"]["upgrade_orders"]
    assert orders["row_delta"] == 0
    assert orders["examples"] == {"removed": ["42"], "added": ["43"], "changed": []}
    assert (
        report["business_tables"]["ir_attachment"]["columns"]["@bytes"]["changed_rows"]
        == 1
    )
    assert report["unreadable_attachments"]
    assert not upgrades.detail(path)["accepted"]
    with pytest.raises(ConflictError):
        upgrade_acceptance.accept(settings, team, path, run["id"], "broken")
    assert not Path(team.get_template_dir("broken")).exists()


# Fixture-specific bridge for the stock XML IDs, generated groups view and editor merger.
STOCK_BRIDGE = '''def migrate(cr, version):
    import csv
    from pathlib import Path

    import odoo.addons.base

    # Odoo 19 introduces additional XML IDs for states that already exist in 18.
    states = Path(odoo.addons.base.__file__).parent / "data/res.country.state.csv"
    with states.open() as stream:
        for row in csv.DictReader(stream):
            cr.execute(
                """INSERT INTO ir_model_data (module, name, model, res_id, noupdate)
                   SELECT 'base', %s, 'res.country.state', state.id, true
                   FROM res_country_state state
                   JOIN ir_model_data country ON country.res_id = state.country_id
                   WHERE country.model = 'res.country' AND country.module = 'base'
                     AND country.name = %s AND state.code = %s
                   ON CONFLICT (module, name) DO NOTHING""",
                (row["id"], row["country_id:id"], row["code"]),
            )
    # The generated groups view uses the old security-group fields.
    cr.execute("""UPDATE ir_ui_view SET active = false WHERE id IN (
        SELECT res_id FROM ir_model_data WHERE module = 'base'
        AND name = 'user_groups_view' AND model = 'ir.ui.view')""")
    # html_editor is installed by the target, as verified in the restored ORM.
    cr.execute("UPDATE ir_module_module SET state = 'uninstalled' WHERE name = 'web_editor'")
'''

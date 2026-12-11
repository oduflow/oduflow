import gzip
import hashlib
import json
import shutil
from pathlib import Path
from unittest.mock import Mock

import pytest

from oduflow import upgrade_acceptance as acceptance
from oduflow import upgrade_inventory, upgrade_runs, upgrades
from oduflow import upgrade_oasis as oasis
from oduflow import upgrade_preservation as preservation
from oduflow.docker_ops import production_ops
from oduflow.errors import ConflictError
from oduflow.settings import Settings, TeamSettings


@pytest.mark.parametrize(
    ("stored", "inline_size", "digest"),
    [
        (None, None, None),
        (None, 0, hashlib.sha256(b"").hexdigest()),
        ("aa/" + "a" * 40, 4, "hash"),
    ],
)
def test_cloud_payload_remains_unverified_with_or_without_a_local_copy(
    tmp_path, stored, inline_size, digest
):
    row = (
        "1",
        [],
        stored,
        None,
        "cloud_storage",
        inline_size or 0,
        inline_size,
        "cloud-object",
    )
    marker = upgrade_inventory.attachment_content(None, tmp_path, row, digest)
    assert marker == "!unverified cloud storage"
    before, after = tmp_path / "before.gz", tmp_path / "after.gz"
    for file in (before, after):
        inventory(file, 19, [], [("1", "same", marker)])
    assert acceptance.differences(before, after)["unreadable_attachments"] == {
        "source: unverified cloud storage": 1,
        "restored: unverified cloud storage": 1,
    }


def test_odoo_sh_generation_binds_manifest_provenance(tmp_path):
    file = tmp_path / "metadata.json"
    base = {
        "source": "odoo.sh",
        "source_revision": "a" * 40,
        "odoo_version": "19.0",
        "source_repository": "repo",
        "backup_datetime_utc": "2026-12-02",
    }
    file.write_text(json.dumps(base))
    expected = acceptance.generation(tmp_path)
    for key in base:
        file.write_text(json.dumps({**base, key: "changed"}))
        assert acceptance.generation(tmp_path) != expected
    file.write_text(json.dumps({**base, "filestore_size_mb": 999}))
    assert acceptance.generation(tmp_path) == expected


def inventory(file, major, orders, attachments=(), pending=None):
    with gzip.open(file, "wt") as stream:

        def emit(obj):
            stream.write(json.dumps(obj) + "\n")

        emit(
            {
                "version": 1,
                "installed": {"base": f"{major}.0.1"},
                "settings": {},
                "pending": pending or {},
                "foreign_tables": [],
            }
        )
        for table, fields, records in (
            ("ir_attachment", ["res_id", "@bytes"], attachments),
            ("sale_order", ["customer", "amount"], orders),
        ):
            emit(["table", table, fields])
            for record in records:
                emit(["row", str(record[0]), record[1:]])
        emit(["end"])


def test_comparison_checks_identity_links_values_and_bytes(tmp_path):
    before, after = tmp_path / "source", tmp_path / "restore"
    inventory(
        before,
        18,
        [(1, "cust", "ten"), (2, None, "two")],
        [(5, "1", "sha"), (6, "2", "sha")],
    )
    inventory(
        after,
        19,
        [(2, "c", "one"), (3, "cust", "ten")],
        [(5, "2", "sha"), (6, "2", "!missing bytes")],
    )
    report = acceptance.differences(before, after)
    assert set(report["changes"]) == {
        "sale_order/@row",
        "sale_order/amount",
        "sale_order/customer",
        "ir_attachment/res_id",
        "ir_attachment/@bytes",
    }
    assert report["changes"]["sale_order/@row"]["examples"] == ["1"]
    assert report["unreadable_attachments"] == {"restored: missing bytes": 1}
    previous = report["changes"]["sale_order/@row"]["sha256"]
    inventory(before, 18, [(1, "other", "ten"), (2, None, "two")])
    assert (
        acceptance.differences(before, after)["changes"]["sale_order/@row"]["sha256"]
        != previous
    )
    with gzip.open(before, "wt") as stream:
        stream.write('{"version":1}\n')
    with pytest.raises(ConflictError, match="Truncated"):
        acceptance.differences(before, after)


def test_unreadable_or_substituted_attachment_never_counts_as_preserved(tmp_path):
    payload = b"attachment"
    checksum = hashlib.sha1(payload).hexdigest()
    relative = checksum[:2] + "/" + checksum
    file = tmp_path / relative
    file.parent.mkdir()
    file.write_bytes(payload)
    assert (
        upgrade_inventory.attachment(tmp_path, relative, checksum, len(payload))
        == hashlib.sha256(payload).hexdigest()
    )
    file.write_bytes(b"X" * len(payload))
    assert upgrade_inventory.attachment(
        tmp_path, relative, checksum, len(payload)
    ).startswith("!content")
    file.unlink()
    file.symlink_to(tmp_path / "other")
    assert upgrade_inventory.attachment(tmp_path, relative, checksum, None).startswith(
        "!missing"
    )
    assert upgrade_inventory.attachment(
        tmp_path, "s3://store/object", checksum, None
    ).startswith("!external")


def test_schema_loss_is_reported_even_for_empty_tables(tmp_path):
    source, restored = tmp_path / "source", tmp_path / "restored"
    for file, schema in [
        (source, {"a": ["id", "amount"], "b": ["x"]}),
        (restored, {"a": ["id"]}),
    ]:
        with gzip.open(file, "wt") as stream:
            stream.write('{"version":1}\n')
            for name, fields in schema.items():
                stream.write(json.dumps(["table", name, fields]) + "\n")
            stream.write('["end"]\n')
    changes = acceptance.differences(source, restored)["changes"]
    assert changes["@schema/a"]["examples"] == ["amount"]
    assert changes["@schema/b"]["examples"] == ["b"]


def test_business_tables_count_both_sides_and_page_changed_columns(tmp_path):
    source, restored = tmp_path / "source", tmp_path / "restored"
    inventory(source, 19, [(1, "same", None), (2, "c", "one")], [(7, "order", "pdf")])
    inventory(restored, 20, [(2, None, "two"), (3, "new", "one")])
    report = acceptance.differences(source, restored, business=True)
    orders = report["business_tables"]["sale_order"]
    assert (orders["source_rows"], orders["restored_rows"]) == (2, 2)
    assert (orders["added_rows"], orders["removed_rows"], orders["changed_rows"]) == (
        1,
        1,
        1,
    )
    assert orders["examples"] == {"removed": ["1"], "added": ["3"], "changed": ["2"]}
    assert orders["columns"]["customer"] == {
        "source_filled": 2,
        "restored_filled": 1,
        "changed_rows": 1,
        "schema": "retained",
    }
    attachment = report["business_tables"]["ir_attachment"]
    assert attachment["removed_rows"] == 1 and attachment["examples"]["removed"] == [
        "7"
    ]
    assert attachment["restored_present"] and attachment["restored_rows"] == 0
    run = tmp_path / "runs" / ("a" * 16)
    run.mkdir(parents=True)
    report["unexplained"] = list(report["changes"])
    (run / "acceptance-report.json").write_text(json.dumps(report))
    page = acceptance.read_report(tmp_path, run.name, 1, 1, "business_tables")
    assert (
        page["available"] and page["total"] == 2 and len(page["business_tables"]) == 1
    )
    assert "columns" not in next(iter(page["business_tables"].values()))
    assert "changes" not in page
    page = acceptance.read_report(tmp_path, run.name, 1, 1, "columns", "sale_order")
    assert page["columns"] == {"customer": orders["columns"]["customer"]}
    assert page["total"] == 2
    assert not acceptance.read_report(tmp_path, run.name, 0, 10, "oasis_checks")[
        "available"
    ]
    with pytest.raises(ValueError, match="business table"):
        acceptance.read_report(tmp_path, run.name, 0, 1, "columns")


def write_table_inventory(file, tables, **registry):
    with gzip.open(file, "wt") as stream:
        stream.write(json.dumps({"version": 1, **registry}) + "\n")
        for name, records in sorted(tables.items()):
            stream.write(json.dumps(["table", name, ["value"]]) + "\n")
            for rid in records:
                stream.write(json.dumps(["row", rid, ["hash"]]) + "\n")
        stream.write('["end"]\n')


def test_business_tables_keep_relations_history_custom_and_empty_tables(tmp_path):
    before, after = tmp_path / "before", tmp_path / "after"
    registry = {"transient_tables": ["demo_wizard"]}
    shared = {
        "@sequence/foo": ["sequence"],
        "demo_wizard": ["1"],
        "ir_model": ["1"],
        "res_partner_tag_rel": ["link", "link"],
        "spreadsheet_revision": ["1"],
    }
    write_table_inventory(before, {**shared, "x_history": []}, **registry)
    write_table_inventory(
        after,
        {
            **shared,
            "res_partner_tag_rel": ["link"],
            "spreadsheet_revision": [],
            "x_new": [],
            "zz_extra": ["1", "2"],
        },
        **registry,
    )
    report = acceptance.differences(before, after, business=True)
    tables = report["business_tables"]
    assert set(tables) == {
        "res_partner_tag_rel",
        "spreadsheet_revision",
        "x_history",
        "x_new",
        "zz_extra",
    }
    assert tables["res_partner_tag_rel"]["removed_rows"] == 1
    assert (
        tables["zz_extra"]["added_rows"] == 2 and tables["zz_extra"]["source_rows"] == 0
    )
    assert (
        tables["x_history"]["source_present"]
        and not tables["x_history"]["restored_present"]
    )
    assert not tables["x_new"]["source_present"] and tables["x_new"]["restored_present"]
    assert "@schema/x_history" in report["changes"]


def test_frozen_evidence_declarations_account_for_rows_without_waiving_loss(tmp_path):
    source, restored, damaged = (
        tmp_path / name for name in ("source", "restored", "damaged")
    )
    plan = tmp_path / "checks/module-plan.json"
    plan.parent.mkdir()
    (tmp_path / "pre.py").write_text("# Creates the declared archive and mapping.")
    declared = {
        name: "pre.py"
        for name in ("audit.lines", "stage_map", "empty_on_source", "active_model")
    }
    plan.write_text(json.dumps({"evidence_tables": declared}))
    hooks = acceptance.read_module_plan(plan)["evidence_tables"]
    before = {"empty_on_source": [], "orders": ["1", "2"]}
    after = {
        "audit.lines": ["1", "2"],
        "stage_map": ["1"],
        "empty_on_source": ["1"],
        "active_model": ["1"],
        "orders": ["1"],
        "unregistered_rel": ["link"],
    }
    registry = {"persistent_tables": ["active_model", "orders"]}
    write_table_inventory(source, before, **registry)
    write_table_inventory(restored, after, **registry)
    report = acceptance.differences(
        source, restored, business=True, evidence_hooks=hooks
    )
    assert set(report["evidence_tables"]) == {"audit.lines", "stage_map"}
    assert report["evidence_tables"]["stage_map"]["migration_hook"] == "pre.py"
    assert report["evidence_summary"]["added_rows"] == 3
    assert report["business_summary"]["added_rows"] == 3
    assert report["business_summary"]["removed_rows"] == 1
    assert report["changes"] == acceptance.differences(source, restored)["changes"]
    run = tmp_path / "runs" / ("a" * 16)
    run.mkdir(parents=True)
    (run / "acceptance-report.json").write_text(
        json.dumps(dict(report, unexplained=list(report["changes"])))
    )
    page = acceptance.read_report(tmp_path, run.name, 0, 1, "evidence_tables")
    assert page["total"] == 2 and len(page["evidence_tables"]) == 1
    assert (
        acceptance.read_report(tmp_path, run.name, 0, 1, "columns", "audit.lines")[
            "columns"
        ]["value"]["restored_filled"]
        == 2
    )
    write_table_inventory(damaged, {**after, "audit.lines": ["1"]}, **registry)
    assert "audit.lines/@row" in acceptance.differences(restored, damaged)["changes"]
    write_table_inventory(restored, after)  # Legacy inventory without model ownership.
    assert not acceptance.differences(
        source, restored, business=True, evidence_hooks=hooks
    )["evidence_tables"]
    for bad in (
        {"archive": "checks/verify.py"},
        {"archive": "../pre.py"},
        {"archive": "migrations/base/20.0/post-absent.py"},
        {"archive": 42},
    ):
        plan.write_text(json.dumps({"evidence_tables": bad}))
        with pytest.raises(ValueError, match="migration hook"):
            acceptance.read_module_plan(plan)


def test_business_summary_keeps_persistent_replacements_and_unknown_source_tables(
    tmp_path,
):
    before, after = tmp_path / "before", tmp_path / "after"
    names = {
        "former_wizard",
        "became_persistent",
        "persistent_to_transient",
        "unregistered_to_transient",
        "custom_table",
    }
    write_table_inventory(
        before,
        {name: ["1"] for name in names},
        transient_tables=["former_wizard", "became_persistent"],
        persistent_tables=["persistent_to_transient"],
    )
    write_table_inventory(
        after,
        {name: [] for name in names},
        transient_tables=["persistent_to_transient", "unregistered_to_transient"],
        persistent_tables=["became_persistent"],
    )
    report = acceptance.differences(before, after, business=True)
    assert set(report["business_tables"]) == names - {"former_wizard"}
    assert report["changes"] == acceptance.differences(before, after)["changes"]
    assert report["changes"]["former_wizard/@row"]["count"] == 1


@pytest.mark.parametrize("legacy", ["source", "restored", "both"])
def test_incomplete_registry_keeps_ambiguous_former_wizard(tmp_path, legacy):
    before, after = tmp_path / "before", tmp_path / "after"
    tables = {"former_wizard": ["1"]}
    old = {"transient_tables": ["former_wizard"]}
    new = {"transient_tables": []}
    if legacy == "restored":
        old["persistent_tables"] = []
    if legacy == "source":
        new["persistent_tables"] = []
    write_table_inventory(before, tables, **old)
    write_table_inventory(after, tables, **new)
    assert (
        "former_wizard"
        in acceptance.differences(before, after, business=True)["business_tables"]
    )


def test_missing_upgrade_provenance_blocks_reuse_while_old_metadata_can_be_repaired(
    tmp_path,
):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    template = Path(team.get_template_dir("sample"))
    template.mkdir(parents=True)
    meta = template / "metadata.json"
    meta.write_text("{")
    assert acceptance.template_origin(team, "sample") == {}
    marker = {"candidate": True, "project": "p", "attempt": "r"}
    (template / acceptance.ORIGIN_FILE).write_text(json.dumps(marker))
    with pytest.raises(ConflictError):
        acceptance.template_origin(team, "sample")
    meta.write_text(json.dumps({acceptance.ORIGIN: marker}))
    assert acceptance.template_origin(team, "sample") == marker
    (template / acceptance.ORIGIN_FILE).unlink()
    with pytest.raises(ConflictError):
        acceptance.template_origin(team, "sample")


def test_release_preserves_enabled_test_disabled_and_mail_states():
    before = {
        "ir_mail_server": {"1": {"active": True}},
        "payment_provider": {
            "1": {"state": "enabled"},
            "2": {"state": "test"},
            "3": {"state": "disabled"},
        },
    }
    after = {
        "ir_mail_server": {"1": {"active": True}},
        "payment_provider": {
            "1": {"active": True, "is_live": True},
            "2": {"active": True, "is_live": False},
            "3": {"active": False, "is_live": False},
        },
    }
    assert not acceptance.integration_mismatches(before, after, (19, 20))
    after["ir_mail_server"]["1"]["active"] = False
    after["payment_provider"]["1"]["active"] = False
    assert set(acceptance.integration_mismatches(before, after, (19, 20))) == {
        "ir_mail_server/1/active",
        "payment_provider/1/active",
    }


@pytest.fixture
def candidate(tmp_path, monkeypatch):
    project_id, rid = "1" * 16, "2" * 16
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    path = tmp_path / "upgrades" / project_id
    run = path / "runs" / rid
    run.mkdir(parents=True)
    code = {"branch": "19.0", "repo_url": "", "extra_addons": {}}
    (path / "project.json").write_text(
        json.dumps({"template": "source", "source": 18, "target": 19, "code": code})
    )
    src, dest = (Path(team.get_template_dir(n)) for n in ("source", "candidate"))
    for folder in (src, dest):
        (folder / "filestore").mkdir(parents=True)
        (folder / "dump.pgdump").write_bytes(b"PGDMP")
    marker = {"candidate": True, "project": project_id, "attempt": rid}
    (dest / acceptance.ORIGIN_FILE).write_text(json.dumps(marker))
    (dest / "metadata.json").write_text(
        json.dumps({acceptance.ORIGIN: marker, "repo_url": "url"})
    )
    work = path / "work"
    (work / "checks").mkdir(parents=True)
    (work / upgrades.PREFLIGHT).write_text(
        json.dumps({"installed": {"base": {"target": "base"}}})
    )
    (work / "checks/verify.py").write_text(
        "assert env['sale.order'].browse(1).amount_total == 10"
    )
    shutil.copytree(work, run / "inputs")
    source = run / "source.jsonl.gz"
    inventory(source, 18, [(1, "partner", "ten")])
    migrated = run / "migrated.jsonl.gz"
    inventory(migrated, 19, [(1, "partner", "TEN")])
    info = {
        "id": rid,
        "state": "succeeded",
        "release": True,
        "modules": ["all"],
        "pair_checks": False,
        "code": code,
        "image": "odoo:19.0",
        "image_id": "image-id",
        "extra_addon_revisions": {},
        "commit": "commit",
        "env_name": "upg-" + rid,
        "source_generation": acceptance.generation(src),
        "inputs": acceptance.script_inputs(run / "inputs"),
        "baseline": acceptance.digest(source),
        "migrated_inventory": acceptance.inventory_digest(migrated),
        "source_seal": acceptance.source_seal(team, "source"),
    }
    (run / "attempt.json").write_text(json.dumps(info))
    monkeypatch.setattr(upgrade_runs, "inspect", lambda *args: info)
    monkeypatch.setattr(upgrade_runs, "_container", Mock())
    monkeypatch.setattr(acceptance, "verify_runner_code", Mock())
    monkeypatch.setattr(
        acceptance,
        "capture",
        lambda _, db, target: inventory(target, 19, [(1, "partner", "TEN")]),
    )
    monkeypatch.setattr(acceptance.git_ops, "rev_parse", lambda p: "commit")

    def restore(*args, upgrade_copy, **kwargs):
        assert upgrade_copy.release and upgrade_copy.restore_dump
        inventory(upgrade_copy.inventory, 19, [(1, "partner", "TEN")])
        return {
            "workspace": str(tmp_path),
            "image_id": "image-id",
            "extra_addon_revisions": {},
            "container_id": "check",
            "database": "restored",
        }

    monkeypatch.setattr(acceptance.env_ops, "create_environment", restore)
    delete = Mock()
    monkeypatch.setattr(acceptance.env_ops, "delete_environment", delete)
    monkeypatch.setattr(acceptance, "get_client", Mock())
    return team, path, run, delete


def test_receipt_requires_review_and_restore_and_invalidates_on_edits(
    candidate, monkeypatch
):
    team, path, run, delete = candidate
    args = Settings(), team, path, run.name, "candidate"
    business = Mock(side_effect=ConflictError("business mismatch"))
    monkeypatch.setattr(acceptance, "verify_business", business)
    assert acceptance.accept(*args)["status"] == "needs_review"
    report = acceptance.read_report(path, run.name, 0, 1)
    assert report["total"] == report["unexplained"] == 1
    change = report["changes"]["sale_order/amount"]
    reviews = {
        "sale_order/amount": {
            "sha256": change["sha256"],
            "reason": "The receiver stores normalized units.",
            "assertion_line": 1,
        }
    }
    (path / "work" / acceptance.APPROVALS).write_text(json.dumps(reviews))
    with pytest.raises(ConflictError, match="business mismatch"):
        acceptance.accept(*args)
    assert acceptance.current(path) is None
    business.side_effect = None
    assert acceptance.accept(*args)["status"] == "verified"
    evidence = (run / "upgrade-report.html").read_text()
    assert (
        change["sha256"] in evidence
        and reviews["sale_order/amount"]["reason"] in evidence
    )
    assert "checks/verify.py:1" in evidence
    assert delete.call_count == 3
    assert acceptance.require_candidate(team, "candidate")["attempt"] == run.name
    (Path(team.get_template_dir("candidate")) / "dump.pgdump").write_bytes(b"altered")
    with pytest.raises(ConflictError):
        acceptance.require_candidate(team, "candidate")
    (path / "work/checks/verify.py").write_text("print('ok')")
    assert acceptance.current(path) is None
    assert not acceptance.assertion_lines(path / "work/checks/verify.py")


def test_archived_evidence_and_unfinished_runs_block_publication(
    candidate, monkeypatch
):
    team, path, run, delete = candidate
    (run / "inputs/checks/verify.py").write_text("assert True")
    with pytest.raises(ConflictError):
        acceptance.accept(Settings(), team, path, run.name, "candidate")
    monkeypatch.setattr(upgrade_runs, "inspect", lambda *_: {"state": "running"})
    src = Mock(
        labels={
            acceptance.LABEL: json.dumps(
                {"project": path.name, "attempt": run.name, "candidate": True}
            ),
            "oduflow.upgrade_attempt": run.name,
        }
    )
    with pytest.raises(ConflictError, match="finish"):
        acceptance.publication_origin(team, "upg-" + run.name, src)
    delete.assert_not_called()


def test_restore_mismatch_cannot_be_approved(candidate, monkeypatch):
    team, path, run, delete = candidate
    restore = acceptance.env_ops.create_environment

    def incomplete(*args, **kwargs):
        result = restore(*args, **kwargs)
        inventory(kwargs["upgrade_copy"].inventory, 19, [])
        return result

    monkeypatch.setattr(acceptance.env_ops, "create_environment", incomplete)
    with pytest.raises(ConflictError, match="restored archive differs"):
        acceptance.accept(Settings(), team, path, run.name, "candidate")
    report = acceptance.read_report(path, run.name, 0, 10)
    assert report["status"] == "restore_mismatch"
    assert report["changes"]["sale_order/@row"]["examples"] == ["1"]
    assert acceptance.current(path) is None


def test_19_to_20_needs_frozen_oasis_evidence_and_all_active_receivers(
    candidate, monkeypatch
):
    team, path, run, _ = candidate
    args = Settings(), team, path, run.name, "candidate"
    info = upgrade_runs.inspect(path, run.name)
    project = json.loads((path / "project.json").read_text())
    project.update(source=19, target=20)
    (path / "project.json").write_text(json.dumps(project))
    info.update(image="odoo:20.0", pair_checks=True)
    with pytest.raises(ConflictError, match="OASIS source evidence"):
        acceptance.accept(*args)

    def snapshot(file, major):
        source = major == 19
        with gzip.open(file, "wt") as stream:
            rows = [
                {
                    "version": 1,
                    "installed": {"base": f"{major}.0.1"},
                    "pending": {},
                    "foreign_tables": [],
                    "settings": {},
                },
                ["table", "hr_job", ["id", "user_id"] if source else ["id"]],
                ["row", "4", ["id4", "user"] if source else ["id4"]],
                ["end"],
            ]
            for row in rows:
                stream.write(json.dumps(row) + "\n")

    snapshot(run / "source.jsonl.gz", 19)
    snapshot(run / "migrated.jsonl.gz", 20)
    info["baseline"] = acceptance.digest(run / "source.jsonl.gz")
    info["migrated_inventory"] = acceptance.inventory_digest(run / "migrated.jsonl.gz")
    (run / oasis.BASELINE).write_bytes(b"synthetic-evidence")
    info["oasis_baseline"] = acceptance.digest(run / oasis.BASELINE)
    (run / "inputs" / oasis.SCRIPT).write_text("# frozen test rule")
    info["oasis_reader"] = info["inputs"][oasis.SCRIPT] = acceptance.digest(
        run / "inputs" / oasis.SCRIPT
    )
    with pytest.raises(ConflictError, match="preservation evidence"):
        acceptance.accept(*args)
    (run / preservation.BASELINE).write_bytes(b"synthetic-preservation")
    (run / "inputs" / preservation.SCRIPT).write_text("# frozen preservation rule")
    info["preservation_baseline"] = acceptance.digest(run / preservation.BASELINE)
    info["preservation_reader"] = info["inputs"][preservation.SCRIPT] = (
        acceptance.digest(run / "inputs" / preservation.SCRIPT)
    )
    independent_checks = Mock(return_value={})
    monkeypatch.setattr(acceptance, "verify_preservation", independent_checks)
    (run / "source-data.json").write_text("{}")
    info["pair_baseline"] = acceptance.digest(run / "source-data.json")
    restore = acceptance.env_ops.create_environment

    def independent(*args, **kwargs):
        result = restore(*args, **kwargs)
        snapshot(kwargs["upgrade_copy"].inventory, 20)
        return result

    monkeypatch.setattr(acceptance.env_ops, "create_environment", independent)
    checked = {"status": "needs_review", "checked": 1, "matched": 0}
    rule = Mock(return_value={"hr.job/user_id": checked})
    monkeypatch.setattr(acceptance, "verify_oasis", rule)
    with pytest.MonkeyPatch.context() as m:
        m.setattr(acceptance.system_ops, "_copy_file_to_container", Mock())
        m.setattr(acceptance, "_checked", Mock())
        business = Mock()
        m.setattr(acceptance, "verify_business", business)
        first = acceptance.accept(*args)
        assert first["oasis_failures"] == ["hr.job/user_id"]
        report = acceptance.read_report(path, run.name, 0, 100)
        reviews = {
            k: {"reason": "Checked archive", "sha256": v["sha256"], "assertion_line": 1}
            for k, v in report["changes"].items()
        }
        review_file = path / "work" / acceptance.APPROVALS
        review_file.write_text(json.dumps(reviews))
        second = acceptance.accept(*args)
        assert second["status"] == "needs_review" and second["unexplained"] == 0
        assert acceptance.current(path) is None
        rule.return_value = {
            "hr.job/user_id": {"status": "no_data", "checked": 0, "matched": 0}
        }
        assert acceptance.accept(*args)["oasis_failures"] == ["hr.job/user_id"]
        page = acceptance.read_report(path, run.name, 0, 10, "oasis_checks")
        incomplete = page["oasis_checks"]["hr.job/user_id"]
        assert (
            incomplete["source_coverage_mismatch"] and incomplete["source_filled"] == 1
        )
        rule.return_value = {"hr.job/user_id": checked}
        review_file.unlink()
        checked.update(matched=1, status="passed")
        assert acceptance.accept(*args)["status"] == "verified"
        assert business.call_count == 1
        report = acceptance.read_report(path, run.name, 0, 100)
        assert report["status"] == "verified" and report["unexplained"] == 0
        assert report["changes"]["@schema/hr_job"]["verified_by"] == ["hr.job/user_id"]
        assert rule.call_args.args[2] == "restored"
        rule.side_effect = ConflictError("Odoo shell failed")
        with pytest.raises(ConflictError, match="Odoo shell failed"):
            acceptance.accept(*args)
        assert acceptance.current(path) is None
        assert (
            acceptance.read_report(path, run.name, 0, 1)["status"]
            == "oasis_check_failed"
        )
        (run / oasis.BASELINE).write_bytes(b"changed")
        with pytest.raises(ConflictError, match="OASIS source evidence"):
            acceptance.accept(*args)


def test_pending_operations_require_the_recorded_outcomes():
    source = {
        "installed": {"old": "18.0.2"},
        "pending": {"old": "to remove", "new": "to install"},
    }
    checks = {"installed": {"old": {"target": "receiver"}}}
    plan = {
        "pending": {"old": {"outcome": "uninstalled"}, "new": {"outcome": "installed"}}
    }
    changes = {}
    receivers, missing = acceptance.module_outcomes(
        source, {"installed": {"receiver": "19.0.1"}}, checks, plan, 19, changes
    )
    assert missing == ["new"] and receivers["old"] == "receiver"
    assert set(changes) == {"modules/old", "modules/new"}
    assert not acceptance.module_outcomes(
        source,
        {"installed": {"receiver": "19.0.1", "new": "19.0.2"}},
        checks,
        plan,
        19,
        {},
    )[1]


@pytest.mark.parametrize(
    "labels",
    [{"oduflow.upgrade_attempt": "old"}, {acceptance.LABEL: '{"candidate":false}'}],
)
def test_direct_production_copy_requires_a_verified_template(tmp_path, labels):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    settings = Settings()
    client = Mock()
    client.containers.get.return_value.labels = {settings.team_label: "1", **labels}
    with pytest.raises(ConflictError, match="accept_upgrade"):
        production_ops._source_env_info(client, settings, team, "draft")

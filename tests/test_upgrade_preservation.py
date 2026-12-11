import gzip
import json
from io import StringIO
from unittest.mock import MagicMock, Mock

import pytest

from oduflow import upgrade_acceptance as acceptance
from oduflow import upgrade_preservation as preservation
from oduflow.errors import ConflictError


def stream(*items):
    return StringIO("".join(json.dumps(item) + "\n" for item in items))


def test_source_stream_requires_the_complete_named_population():
    rows = [{"id": 4}, {"id": 9}]
    assert (
        list(
            preservation.source_rows(
                stream(*rows, {"end": "leave", "count": 2}), "leave"
            )
        )
        == rows
    )
    for trailer in (
        [],
        [{"end": "leave", "count": 1}],
        [{"end": "payroll", "count": 2}],
        [{"id": True}],
    ):
        with pytest.raises(ValueError):
            list(preservation.source_rows(stream(*rows, *trailer), "leave"))


def test_source_and_restore_reject_missing_bytes_and_unsafe_filestore_keys(tmp_path):
    import hashlib

    content = b"signed working document"
    sha = hashlib.sha1(content).hexdigest()
    directory = tmp_path / sha[:2]
    directory.mkdir()
    path = directory / sha
    path.write_bytes(content)
    row = {"size": len(content), "store_fname": sha[:2] + "/" + sha, "checksum": sha}
    assert preservation.signed_payload(row, tmp_path) == content
    assert (
        preservation.mirror_digest(
            MagicMock(), tmp_path, {"file_size": len(content), "checksum": sha}
        )
        == hashlib.sha256(content).hexdigest()
    )
    assert (
        preservation.signed_payload({**row, "size": len(content) + 1}, tmp_path) is None
    )
    assert preservation.local_payload(tmp_path, "../" + sha) is None
    path.unlink()
    path.symlink_to(tmp_path / "outside")
    assert preservation.signed_payload(row, tmp_path) is None


def test_carryover_is_idempotent_and_preserves_a_conflicting_cap():
    level = Mock(
        added_value_type="day",
        action_with_unused_accruals="all",
        carryover_options="limited",
        max_carriedover_duration=0,
        id=5,
    )
    level.accrual_plan_id.id = 9
    level.write.side_effect = lambda values: setattr(
        level, "max_carriedover_duration", values["max_carriedover_duration"]
    )
    env = MagicMock()
    env.__getitem__.return_value.browse.return_value.exists.return_value = level
    row = {
        "id": 5,
        "added_value_type": "day",
        "accrual_plan_id": 9,
        "cap": 7,
        "mode": "limited",
        "action": "all",
    }

    def check(apply):
        result = preservation.Check()
        preservation.leave_carryover(env, [row], apply, result)
        return result.report()

    assert check(False)["status"] == "needs_review"
    assert check(True)["repaired"] == 1
    assert check(True)["repaired"] == 0 and check(False)["matched"] == 1
    level.max_carriedover_duration = 11
    assert check(True)["failures"] == {"carryover_cap_differs": 1}
    level.write.assert_called_once_with({"max_carriedover_duration": 7})


def test_large_inline_mirror_is_hashed_in_bounded_blocks(tmp_path):
    import hashlib

    raw = b"xy" * 800_000
    sha = hashlib.sha1(raw).hexdigest()
    cr = Mock()
    cr.fetchall.return_value = [(14, None, len(raw))]
    cr.fetchone.side_effect = [(raw[: 1024 * 1024],), (raw[1024 * 1024 :],)]
    row = {"file_size": len(raw), "checksum": sha}
    assert (
        preservation.mirror_digest(cr, tmp_path, row) == hashlib.sha256(raw).hexdigest()
    )
    assert [c.args[1] for c in cr.execute.call_args_list[1:]] == [
        (1, 1024 * 1024, 14),
        (1024 * 1024 + 1, 1024 * 1024, 14),
    ]


def test_native_column_proof_requires_complete_independent_coverage():
    column = {"schema": "removed", "source_filled": 10}
    table = {
        "restored_present": True,
        "source_rows": 11,
        "columns": {"timesheet_invoice_type": column},
    }
    check = {"status": "passed", "matched": 10, "checked": 10}
    report = {
        "oasis_checks": {},
        "preservation_checks": {"timesheet_billing": check},
        "business_tables": {"account_analytic_line": table},
    }
    field = "account_analytic_line/timesheet_invoice_type"
    assert acceptance.verified_removals(report) == {field: ["timesheet_billing"]}
    table["source_rows"] = 10
    assert acceptance.verified_removals(report)["@schema/account_analytic_line"] == [
        "timesheet_billing"
    ]
    check["matched"] = 9
    assert acceptance.verified_removals(report) == {}


def test_independent_results_match_frozen_groups_and_counts(tmp_path, monkeypatch):
    folder = tmp_path / "inputs"
    folder.mkdir()
    (folder / preservation.SCRIPT).write_text("# frozen")
    (folder / "options.json").write_text("{}")
    with gzip.open(tmp_path / preservation.BASELINE, "wt") as f:
        f.write(json.dumps({"version": 1, "groups": ["signed_documents"]}) + "\n")
    monkeypatch.setattr(acceptance.system_ops, "_copy_file_to_container", Mock())
    checked = Mock()
    monkeypatch.setattr(acceptance, "_checked", checked)
    for result in (
        {},
        {
            "signed_documents": {
                "checked": 2,
                "matched": 1,
                "status": "passed",
                "failures": {},
            }
        },
    ):
        checked.return_value = (preservation.MARKER + json.dumps(result)).encode()
        with pytest.raises(ConflictError):
            acceptance.verify_preservation(None, tmp_path, "restored")


def test_only_policy_decisions_can_use_a_fingerprinted_executable_review():
    check = preservation.Check()
    check.record(12, "receivable_invalid_account")
    file = preservation.Check()
    file.record(123, "working_file_bytes_differ")
    report = {
        "preservation_checks": {
            "tax_closing": check.report(),
            "signed_documents": file.report(),
        },
        "changes": {},
    }
    assert acceptance.preservation_decisions(report, "source19", "restore20") == [
        "signed_documents"
    ]
    key = "@preservation/tax_closing/receivable_invalid_account"
    first = report["changes"][key]
    assert first["count"] == 1 and first["examples"] == [12]
    acceptance.preservation_decisions(report, "source19", "different restore")
    assert report["changes"][key]["sha256"] != first["sha256"]

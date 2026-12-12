import io
import json
from decimal import Decimal
from unittest.mock import Mock

import pytest

from oduflow import upgrade_oasis as oasis
from oduflow.upgrade_acceptance import verified_removals


@pytest.mark.parametrize(
    ("kind", "old", "new", "outcome"),
    [
        ("percent", Decimal("12.50"), [Decimal(".125")], "matched"),
        ("percent", 0, [], "missing_receiver"),
        ("percent", 0, [0.0], "matched"),
        ("percent", 12, [12], "different"),
        (
            "percent",
            Decimal("12.3456789012345678901234567890123"),
            [Decimal(".123456789012345678901234567890123")],
            "matched",
        ),
        ("percent", 0, [Decimal("NaN")], "invalid_percentage"),
        ("hours", False, ["am"], "matched"),
        ("half_day", False, ["am"], "different"),
        ("hours", False, [], "missing_receiver"),
        ("half_day", False, ["unspecified"], "unknown_target_duration"),
        ("schedule", "fully_fixed", ["fixed"], "matched"),
        ("schedule", "rotating", ["fixed"], "unknown_source_selection"),
        ("bank_link", 3, [3, 5], "conflicting_links"),
        ("bank_link", 5, [5, 5], "matched"),
        ("equal", "Synthetic Ltd", ["Synthetic Ltd", "Contact"], "matched"),
    ],
)
def test_source_and_target_meaning(kind, old, new, outcome):
    assert oasis.compare(kind, oasis.fingerprint(old), new, {}, None) == outcome


def test_project_crosswalk_must_cover_the_actual_type():
    maps = oasis.crosswalks(
        {
            "leave_type": {"2": 14},
            "employee_type": {"employee": 7, "employee@3": 9},
            "contract_type": {"3": 9},
        }
    )

    def outcome(kind, old, new, context=None):
        return oasis.compare(kind, oasis.fingerprint(old), [new], maps, context)

    assert outcome("leave_type", 2, 14) == "matched"
    assert outcome("leave_type", 2, 2) == "different"
    assert outcome("leave_type", 14, 14) == "missing_crosswalk"
    assert outcome("employee_type", "employee", 9, 3) == "matched"
    assert outcome("employee_type", "employee", 9) == "different"
    assert outcome("contract_type", 3, 9) == "matched"
    schedule = oasis.crosswalks({"schedule_type": {"rotating": "variable"}})
    assert (
        oasis.compare(
            "schedule", oasis.fingerprint("rotating"), ["variable"], schedule, None
        )
        == "matched"
    )
    for bad in ({"leave_type": {"2": True}}, {"leave_type": {"02": 2}}, {"typo": {}}):
        with pytest.raises(ValueError):
            oasis.crosswalks(bad)


def test_partial_recruiter_transfer_and_original_calendar_owner(monkeypatch):
    models = Mock()
    models.__contains__ = lambda self, key: True
    models.__getitem__ = lambda self, key: self
    models.with_context.return_value = models
    models.browse.side_effect = lambda ids: Mock(exists=lambda: ids)

    def projection(ids, path):
        targets = {
            "recruiter_id.user_id": {1: 10, 2: 222},
            "primary_calendar_id.calendar_default_privacy": {
                1: "public",
                20: "private",
            },
            "company_id.tz": {3: "UTC"},
        }
        return {key: value for key, value in targets[path].items() if key in ids}

    monkeypatch.setattr(oasis, "read_path", projection)
    fields = {model: [] for model in oasis.RULES}
    fields.update(
        {
            "hr.job": ["user_id"],
            "resource.calendar": ["tz"],
            "res.users.settings": ["calendar_default_privacy"],
            "hr.leave": ["request_unit_half"],
        }
    )
    items = [
        {"version": 1, "fields": fields},
        *[
            ["hr.job", rid, None, {"user_id": oasis.fingerprint(rid * 10)}]
            for rid in range(1, 11)
        ],
        [
            "res.users.settings",
            1,
            20,
            {"calendar_default_privacy": oasis.fingerprint("private")},
        ],
        ["resource.calendar", 3, None, {"tz": oasis.fingerprint("UTC")}],
    ]
    stream = "\n".join(map(json.dumps, items))
    with pytest.raises(ValueError, match="Truncated"):
        oasis.verify(models, io.StringIO(stream), {})
    report = oasis.verify(models, io.StringIO(stream + '\n["end"]\n'), {})
    jobs = report["hr.job/user_id"]
    assert (jobs["checked"], jobs["matched"], jobs["status"]) == (10, 1, "needs_review")
    assert jobs["failures"] == {"different": 1, "missing_receiver": 8}
    assert jobs["examples"] == {"different": [2], "missing_receiver": [3, 4, 5, 6, 7]}
    assert report["res.users.settings/calendar_default_privacy"]["status"] == "passed"
    assert report["resource.calendar/tz"]["status"] == "diagnostic"
    assert report["hr.leave/request_unit_half"]["status"] == "no_data"
    assert report["hr.applicant/user_id"]["status"] == "not_applicable"


def test_only_complete_live_evidence_can_explain_a_dropped_column():
    tables = {
        "hr_job": {
            "restored_present": True,
            "source_rows": 3,
            "columns": {
                "user_id": {"schema": "removed", "source_filled": 3},
            },
        }
    }
    check = {"checked": 3, "matched": 3, "status": "passed"}
    report = {"business_tables": tables, "oasis_checks": {"hr.job/user_id": check}}
    assert set(verified_removals(report)) == {"@schema/hr_job", "hr_job/user_id"}
    tables["hr_job"]["source_rows"] = 4
    assert set(verified_removals(report)) == {"hr_job/user_id"}
    tables["hr_job"]["source_rows"] = 3
    tables["hr_job"]["columns"]["legacy"] = {"schema": "removed", "source_filled": 1}
    assert set(verified_removals(report)) == {"hr_job/user_id"}
    for status, matched in [
        ("passed", 2),
        ("needs_review", 2),
        ("diagnostic", 3),
        ("no_data", 0),
    ]:
        check.update(status=status, matched=matched)
        assert not verified_removals(report)

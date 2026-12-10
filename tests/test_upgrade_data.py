"""Version-pair data checks for field moves between Odoo 19 and 20.

Each query constant is answered from a dict, like the other data-check tests.
Digests stand in for the md5 values PostgreSQL computes; the PostgreSQL
fixture in test_upgrade_data_postgres.py runs the same SQL for real.
"""

from __future__ import annotations

import json

from oduflow import upgrade_data as data

SOURCE_COLUMNS = {
    "account_move": ["checked", "id"],
    "res_bank": ["bic", "id", "name"],
    "res_partner": ["id", "peppol_eas", "peppol_endpoint"],
    "res_partner_bank": ["bank_id", "id"],
}
TARGET_COLUMNS = {
    "account_move": ["id", "review_state"],
    "res_partner": ["id", "routing_endpoint", "routing_scheme"],
    "res_partner_bank": ["bank_bic", "bank_name", "id"],
}
BASE = {"states": [], "new": None}


def _verify(before, answers):
    details: dict = {}
    result = data.verify({data.ODISHA: BASE, **answers}.__getitem__, before, details)
    return result, details


# Snapshot ------------------------------------------------------------------


def test_snapshot_reads_field_moves_present_in_the_source():
    answers = {
        data.ODISHA: BASE,
        data.COLUMNS: SOURCE_COLUMNS,
        data.REVIEW_SOURCE: {"checked": [1], "unchecked": [2]},
        data.BANK_SOURCE: {"5": ["name", "bic"]},
        data.ROUTING_SOURCE: {"9": ["0208", "endpoint"]},
    }
    values = data.snapshot(answers.__getitem__, {"base": "19.0.1.3"})
    assert values["account_review"] == {
        "checked": [1],
        "unchecked": [2],
        "supervised": [],
    }
    assert values["partner_bank"] == {"5": ["name", "bic"]}
    assert values["peppol_routing"] == {"9": ["0208", "endpoint"]}


def test_snapshot_skips_moves_without_source_columns():
    asked = []

    def query(sql):
        asked.append(sql)
        return {data.ODISHA: BASE, data.COLUMNS: {"res_partner": ["id"]}}[sql]

    values = data.snapshot(query, {"base": "19.0.1.3", "account": "19.0.1.4"})
    assert set(values) == {"base"}
    assert asked == [data.ODISHA, data.COLUMNS]


def test_snapshot_keeps_a_supervised_state_already_in_the_source():
    answers = {
        data.ODISHA: BASE,
        data.COLUMNS: {"account_move": ["checked", "id", "review_state"]},
        data.REVIEW_SOURCE: {"checked": [1, 2], "unchecked": []},
        data.SUPERVISED: [2],
    }
    values = data.snapshot(answers.__getitem__, {})
    assert values["account_review"]["supervised"] == [2]


# Journal-entry review state -------------------------------------------------


def _review(checked, unchecked, supervised=()):
    return {
        "base": BASE,
        "account_review": {
            "checked": list(checked),
            "unchecked": list(unchecked),
            "supervised": list(supervised),
        },
    }


def test_checked_entries_become_reviewed_and_unchecked_do_not():
    result, details = _verify(
        _review([1, 2], [3, 4]),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.REVIEW_TARGET: {"reviewed": [1, 2], "no_review": [3], "todo": [4]},
        },
    )
    assert result["account_review"] is True
    assert details == {}


def test_a_target_supervised_state_is_accepted_for_a_checked_entry():
    result, _ = _verify(
        _review([1, 2], [3]),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.REVIEW_TARGET: {"reviewed": [1], "supervised": [2, 3]},
        },
    )
    assert result["account_review"] is True


def test_overwriting_a_source_supervised_state_fails():
    result, details = _verify(
        _review([1, 2], [3], supervised=[2]),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.REVIEW_TARGET: {"reviewed": [1, 2], "no_review": [3]},
        },
    )
    assert result["account_review"] is False
    assert details["account_review"] == {"supervised_lost": [2]}


def test_review_state_mismatches_are_reported_by_entry_id():
    result, details = _verify(
        _review([1, 2, 5], [3, 4, 6]),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.REVIEW_TARGET: {
                "reviewed": [1, 3],
                "todo": [2],
                "anomaly": [5],
                "no_review": [4],
            },
        },
    )
    assert result["account_review"] is False
    assert details["account_review"] == {
        "missing": [6],
        "checked_not_reviewed": [2, 5],
        "unchecked_reviewed": [3],
    }


def test_a_target_without_review_state_loses_every_entry():
    columns = {**TARGET_COLUMNS, "account_move": ["id"]}
    result, details = _verify(_review([1], [2]), {data.COLUMNS: columns})
    assert result["account_review"] is False
    assert details["account_review"] == {"missing": [1, 2]}


def test_a_source_without_entries_passes_without_target_queries():
    result, _ = _verify(_review([], []), {data.COLUMNS: {}})
    assert result["account_review"] is True


# Bank names and BICs --------------------------------------------------------


def _bank(rows):
    return {"base": BASE, "partner_bank": rows}


def test_bank_name_and_bic_arrive_on_each_account():
    rows = {"1": ["one", "bic-one"], "2": ["two", None]}
    result, details = _verify(
        _bank(rows),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.BANK_TARGET: {**rows, "3": [None, None]},
        },
    )
    assert result["partner_bank"] is True
    assert details == {}


def test_empty_and_conflicting_bank_fields_are_reported():
    rows = {
        "1": ["one", "bic-one"],
        "2": ["two", None],
        "3": ["three", "bic-three"],
        "4": ["four", "bic-four"],
    }
    target = {
        "1": ["one", None],  # BIC lost
        "2": ["two", "bic-other"],  # BIC the bank never had
        "3": ["other", "bic-three"],  # conflicting name kept
    }
    result, details = _verify(
        _bank(rows), {data.COLUMNS: TARGET_COLUMNS, data.BANK_TARGET: target}
    )
    assert result["partner_bank"] is False
    assert details["partner_bank"] == {
        "missing": [4],
        "empty": [1],
        "conflict": [2, 3],
    }


def test_a_target_without_bank_fields_loses_every_account():
    columns = {**TARGET_COLUMNS, "res_partner_bank": ["id"]}
    result, details = _verify(_bank({"7": ["n", "b"]}), {data.COLUMNS: columns})
    assert result["partner_bank"] is False
    assert details["partner_bank"] == {"missing": [7]}


# Peppol routing pairs -------------------------------------------------------


def _routing(rows):
    return {"base": BASE, "peppol_routing": rows}


def test_valid_routing_pairs_arrive_unchanged():
    rows = {"1": ["0208", "e1"], "2": ["9925", "e2"]}
    result, details = _verify(
        _routing(rows),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.SCHEMES: ["0208", "9925"],
            data.ROUTING_TARGET: {**rows, "3": ["9925", "computed"]},
        },
    )
    assert result["peppol_routing"] is True
    assert details == {}


def test_unsupported_schemes_and_target_identifiers_stay_visible():
    rows = {
        "1": ["0208", "e1"],
        "2": ["0088", "e2"],
        "3": ["ZZZZ", "e3"],
        "4": ["9925", "e4"],
    }
    result, details = _verify(
        _routing(rows),
        {
            data.COLUMNS: TARGET_COLUMNS,
            data.SCHEMES: ["0088", "0208", "9925"],
            data.ROUTING_TARGET: {
                "2": ["9925", "computed"],  # pre-existing target identifier
                "3": ["ZZZZ", "e3"],  # stored, but outside the selection
                "4": ["9925", None],  # half a pair
            },
        },
    )
    assert result["peppol_routing"] is False
    assert details["peppol_routing"] == {
        "unsupported": [3],
        "empty": [1],
        "conflict": [2, 4],
        "unsupported_schemes": ["ZZZZ"],
    }


def test_a_target_without_routing_fields_loses_every_pair():
    columns = {**TARGET_COLUMNS, "res_partner": ["id"]}
    result, details = _verify(_routing({"1": ["0208", "e1"]}), {data.COLUMNS: columns})
    assert result["peppol_routing"] is False
    assert details["peppol_routing"] == {"missing": [1]}


# Logs and preflight ---------------------------------------------------------


def test_summary_keeps_counts_and_no_digests():
    values = {
        "base": BASE,
        "account_review": {"checked": [1, 2], "unchecked": [3], "supervised": []},
        "partner_bank": {"1": ["name-digest", None], "2": ["n2", "bic-digest"]},
        "peppol_routing": {"1": ["0208", "end-digest"], "2": ["0208", "e2"]},
    }
    result = data.summary(values)
    assert result["account_review"] == {"checked": 2, "unchecked": 1, "supervised": 0}
    assert result["partner_bank"] == {"accounts": 2, "without_bic": 1}
    assert result["peppol_routing"] == {"partners": 2, "schemes": {"0208": 2}}
    assert result["base"] is BASE
    text = json.dumps(result)
    assert "digest" not in text and "e2" not in text


def test_compact_limits_the_ids_in_the_log():
    details = {
        "account_review": {"missing": list(range(50))},
        "peppol_routing": {"unsupported": [3], "unsupported_schemes": ["ZZZZ"]},
    }
    assert data.compact(details, limit=3) == {
        "account_review": {"missing": {"count": 50, "ids": [0, 1, 2]}},
        "peppol_routing": {
            "unsupported": {"count": 1, "ids": [3]},
            "unsupported_schemes": ["ZZZZ"],
        },
    }


def test_existing_checks_do_not_probe_columns():
    before = {"base": {"states": [3]}, "payment": [1]}
    answers = {
        data.ODISHA: {"states": [3], "new": 3},
        data.OFFLINE: [1],
    }
    assert data.verify(answers.__getitem__, before) == {"base": True, "payment": True}

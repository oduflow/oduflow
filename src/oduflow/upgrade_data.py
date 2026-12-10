"""Read-only invariants learned from the 19 to 20 rehearsal.

The detached runner copies this file into the upgrade copy as a standalone
script, so it must stay self-contained (standard library plus psycopg2).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable
from typing import Any

# Values are stable database IDs or aggregates, suitable for a project journal.
MODULES = """SELECT coalesce(json_object_agg(name, latest_version), '{}')
             FROM ir_module_module WHERE state='installed'"""
ODISHA = """SELECT json_build_object(
    'states', coalesce(json_agg(s.id ORDER BY s.id), '[]'),
    'old', (SELECT res_id FROM ir_model_data WHERE module='base' AND
            name='state_in_or' AND model='res.country.state'),
    'new', (SELECT res_id FROM ir_model_data WHERE module='base' AND
            name='state_in_od' AND model='res.country.state'))
    FROM res_country_state s JOIN res_country c ON s.country_id=c.id
    WHERE c.code='IN' AND s.code='OD'"""
WORK = """SELECT json_build_object(
    'paid', md5(coalesce(jsonb_agg(jsonb_build_array(id,calendar_id,dayofweek,
        hour_from,hour_to,duration_hours) ORDER BY id)
        FILTER (WHERE duration_hours > 0)::text,'[]')),
    'invalid', count(*) FILTER (WHERE duration_hours <= 0 OR duration_hours > 24))
    FROM resource_calendar_attendance"""
CONSTRAINT = """SELECT EXISTS(SELECT FROM pg_constraint WHERE
    conrelid='resource_calendar_attendance'::regclass
    AND conname='resource_calendar_attendance_check_duration_hours'
    AND convalidated)"""
DISABLED = """SELECT coalesce(json_agg(id ORDER BY id),'[]')
    FROM payment_provider WHERE state='disabled'"""
OFFLINE = """SELECT coalesce(json_agg(id ORDER BY id),'[]')
    FROM payment_provider WHERE active IS FALSE AND is_published IS NOT TRUE AND is_live IS NOT TRUE"""

# The columns present decide which field moves apply: a module that is not
# installed, or a source that already has the target layout, lacks them.
COLUMNS = """SELECT coalesce(json_object_agg(t.name, t.columns), '{}') FROM (
    SELECT table_name::text AS name,
           json_agg(column_name::text ORDER BY column_name) AS columns
    FROM information_schema.columns WHERE table_schema=current_schema()
    AND table_name IN ('account_move','res_bank','res_partner','res_partner_bank')
    GROUP BY table_name) t"""

# account.move.checked (19) becomes review_state (20). A checked entry must
# arrive reviewed or keep a supervised state; an unchecked one is never
# reviewed. Entries already supervised in the source stay supervised.
REVIEW_SOURCE = """SELECT json_build_object(
    'checked', coalesce(json_agg(id ORDER BY id) FILTER (WHERE checked), '[]'),
    'unchecked', coalesce(json_agg(id ORDER BY id)
        FILTER (WHERE checked IS NOT TRUE), '[]'))
    FROM account_move"""
SUPERVISED = """SELECT coalesce(json_agg(id ORDER BY id), '[]')
    FROM account_move WHERE review_state='supervised'"""
REVIEW_TARGET = """SELECT coalesce(json_object_agg(t.state, t.ids), '{}') FROM (
    SELECT coalesce(review_state, '') AS state, json_agg(id ORDER BY id) AS ids
    FROM account_move GROUP BY 1) t"""

# Bank names, BICs and Peppol endpoints are business values. They are compared
# through md5 digests so that logs and the preflight report hold none of them.
# md5 of an empty value is NULL, which keeps an empty field recognizable.
# res.bank (19) merges into res.partner.bank (20): the name and BIC of the
# related bank become the account's own bank_name and bank_bic.
BANK_SOURCE = """SELECT coalesce(json_object_agg(a.id, json_build_array(
    md5(nullif(b.name, '')), md5(upper(nullif(b.bic, ''))))), '{}')
    FROM res_partner_bank a JOIN res_bank b ON b.id=a.bank_id"""
BANK_TARGET = """SELECT coalesce(json_object_agg(id, json_build_array(
    md5(nullif(bank_name, '')), md5(upper(nullif(bank_bic, ''))))), '{}')
    FROM res_partner_bank"""

# res.partner peppol_eas/peppol_endpoint (19) become routing_scheme/
# routing_endpoint (20). The target computes the pair, so a stored source pair
# must arrive unchanged, with a scheme the target selection still offers.
ROUTING_SOURCE = """SELECT coalesce(json_object_agg(id, json_build_array(
    peppol_eas, md5(peppol_endpoint))), '{}') FROM res_partner
    WHERE nullif(peppol_eas, '') IS NOT NULL
    AND nullif(peppol_endpoint, '') IS NOT NULL"""
ROUTING_TARGET = """SELECT coalesce(json_object_agg(id, json_build_array(
    nullif(routing_scheme, ''), md5(nullif(routing_endpoint, '')))), '{}')
    FROM res_partner WHERE nullif(routing_scheme, '') IS NOT NULL
    OR nullif(routing_endpoint, '') IS NOT NULL"""
SCHEMES = """SELECT coalesce(json_agg(s.value ORDER BY s.value), '[]')
    FROM ir_model_fields_selection s JOIN ir_model_fields f ON f.id=s.field_id
    WHERE f.model='res.partner' AND f.name='routing_scheme'"""


def snapshot(query: Callable[[str], Any], modules: dict[str, Any]) -> dict[str, Any]:
    values = {"base": query(ODISHA)}
    if "resource" in modules:
        values["resource"] = query(WORK)
    if "payment" in modules:
        values["payment"] = query(DISABLED)
    columns = {table: set(names) for table, names in query(COLUMNS).items()}
    move = columns.get("account_move", set())
    if "checked" in move:
        review = query(REVIEW_SOURCE)
        review["supervised"] = query(SUPERVISED) if "review_state" in move else []
        values["account_review"] = review
    if "bank_id" in columns.get("res_partner_bank", set()) and {
        "name",
        "bic",
    } <= columns.get("res_bank", set()):
        values["partner_bank"] = query(BANK_SOURCE)
    if {"peppol_eas", "peppol_endpoint"} <= columns.get("res_partner", set()):
        values["peppol_routing"] = query(ROUTING_SOURCE)
    return values


def summary(values: dict[str, Any]) -> dict[str, Any]:
    """Counts in place of per-record baselines, for logs and the preflight."""
    result = dict(values)
    if "account_review" in values:
        result["account_review"] = {
            key: len(ids) for key, ids in values["account_review"].items()
        }
    if "partner_bank" in values:
        banks = values["partner_bank"].values()
        result["partner_bank"] = {
            "accounts": len(banks),
            "without_bic": sum(1 for _name, bic in banks if bic is None),
        }
    if "peppol_routing" in values:
        pairs = values["peppol_routing"].values()
        result["peppol_routing"] = {
            "partners": len(pairs),
            "schemes": dict(sorted(Counter(scheme for scheme, _ in pairs).items())),
        }
    return result


def _review(
    query: Callable[[str], Any], columns: dict[str, Any], before: dict[str, Any]
) -> dict[str, list[Any]]:
    ids = sorted(before["checked"] + before["unchecked"])
    if not ids:
        return {}
    if "review_state" not in columns.get("account_move", ()):
        return {"missing": ids}
    target = {i: state for state, group in query(REVIEW_TARGET).items() for i in group}
    problems = {
        "missing": [i for i in ids if i not in target],
        "checked_not_reviewed": [
            i
            for i in before["checked"]
            if target.get(i, "reviewed") not in ("reviewed", "supervised")
        ],
        "unchecked_reviewed": [
            i for i in before["unchecked"] if target.get(i) == "reviewed"
        ],
        "supervised_lost": [
            i
            for i in before["supervised"]
            if target.get(i, "supervised") != "supervised"
        ],
    }
    return {key: value for key, value in problems.items() if value}


def _bank(
    query: Callable[[str], Any], columns: dict[str, Any], before: dict[str, Any]
) -> dict[str, list[Any]]:
    if not before:
        return {}
    ids = sorted(int(key) for key in before)
    if not {"bank_name", "bank_bic"} <= set(columns.get("res_partner_bank", ())):
        return {"missing": ids}
    target = query(BANK_TARGET)
    problems: dict[str, list[Any]] = {"missing": [], "empty": [], "conflict": []}
    for i in ids:
        source, moved = before[str(i)], target.get(str(i))
        if moved is None:
            problems["missing"].append(i)
        elif moved != source:
            # A value the source had and the target lacks is lost; any other
            # difference is a target value that the mapping did not overwrite.
            lost = any(old and not new for old, new in zip(source, moved))
            problems["empty" if lost else "conflict"].append(i)
    return {key: value for key, value in problems.items() if value}


def _routing(
    query: Callable[[str], Any], columns: dict[str, Any], before: dict[str, Any]
) -> dict[str, list[Any]]:
    if not before:
        return {}
    ids = sorted(int(key) for key in before)
    if not {"routing_scheme", "routing_endpoint"} <= set(
        columns.get("res_partner", ())
    ):
        return {"missing": ids}
    schemes = set(query(SCHEMES))
    target = query(ROUTING_TARGET)
    problems: dict[str, list[Any]] = {"unsupported": [], "empty": [], "conflict": []}
    for i in ids:
        source, moved = before[str(i)], target.get(str(i), [None, None])
        if source[0] not in schemes:
            problems["unsupported"].append(i)
        elif moved == [None, None]:
            problems["empty"].append(i)
        elif moved != source:
            problems["conflict"].append(i)
    if problems["unsupported"]:
        problems["unsupported_schemes"] = sorted(
            {before[str(i)][0] for i in problems["unsupported"]}
        )
    return {key: value for key, value in problems.items() if value}


MOVES = {
    "account_review": _review,
    "partner_bank": _bank,
    "peppol_routing": _routing,
}


def verify(
    query: Callable[[str], Any],
    before: dict[str, Any],
    details: dict[str, Any] | None = None,
) -> dict[str, bool]:
    """True per check that holds; *details* receives the IDs of each mismatch."""
    state = query(ODISHA)
    source_ids = before["base"]["states"]
    result = {
        "base": not source_ids
        or (state["states"] == source_ids and [state["new"]] == source_ids)
    }
    if "resource" in before:
        work = query(WORK)
        result["resource"] = (
            work["paid"] == before["resource"]["paid"]
            and work["invalid"] == 0
            and query(CONSTRAINT) is True
        )
    if "payment" in before:
        result["payment"] = set(before["payment"]).issubset(query(OFFLINE))
    if before.keys() & MOVES.keys():
        columns = query(COLUMNS)
        for key, check in MOVES.items():
            if key in before:
                problems = check(query, columns, before[key])
                result[key] = not problems
                if problems and details is not None:
                    details[key] = problems
    return result


def compact(details: dict[str, Any], limit: int = 20) -> dict[str, Any]:
    """Count and first IDs of each mismatch, small enough for the run log."""
    return {
        key: {
            kind: (
                values
                if kind == "unsupported_schemes"
                else {"count": len(values), "ids": values[:limit]}
            )
            for kind, values in problems.items()
        }
        for key, problems in details.items()
    }


def run_in_copy(phase: str, db: str) -> None:
    """Invoked by the detached runner inside the Odoo image."""
    import json
    import os
    from pathlib import Path

    import psycopg2

    baseline = Path("/tmp/oduflow-upgrade/source-data.json")
    with psycopg2.connect(
        dbname=db,
        host=os.environ["HOST"],
        user=os.environ["USER"],
        password=os.environ["PASSWORD"],
    ) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with conn.cursor() as cr:

            def query(sql: str) -> Any:
                cr.execute(sql)
                return cr.fetchone()[0]

            if phase == "before":
                values = snapshot(query, query(MODULES))
                baseline.write_text(json.dumps(values))
                print("Source data checks:", json.dumps(summary(values)), flush=True)
            else:
                details: dict[str, Any] = {}
                checks = verify(query, json.loads(baseline.read_text()), details)
                print("Target data checks:", json.dumps(checks), flush=True)
                if details:
                    print(
                        "Target data mismatches:",
                        json.dumps(compact(details)),
                        flush=True,
                    )
                if not all(checks.values()):
                    raise ValueError("Upgrade data check failed")


if __name__ == "__main__":
    import sys

    run_in_copy(sys.argv[1], sys.argv[2])

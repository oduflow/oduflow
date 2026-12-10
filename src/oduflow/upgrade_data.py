"""Read-only invariants learned from the 19 to 20 rehearsal."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

# Values are stable database IDs or aggregates, suitable for a project journal.
MODULES = """SELECT coalesce(json_object_agg(name, latest_version), '{}')
             FROM ir_module_module WHERE state IN ('installed','to upgrade','to remove')"""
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


def snapshot(query: Callable[[str], Any], modules: dict[str, Any]) -> dict[str, Any]:
    values = {"base": query(ODISHA)}
    if "resource" in modules:
        values["resource"] = query(WORK)
    if "payment" in modules:
        values["payment"] = query(DISABLED)
    return values


def verify(query: Callable[[str], Any], before: dict[str, Any]) -> dict[str, bool]:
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
    return result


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
                print("Source data checks:", json.dumps(values), flush=True)
            else:
                checks = verify(query, json.loads(baseline.read_text()))
                print("Target data checks:", json.dumps(checks), flush=True)
                if not all(checks.values()):
                    raise ValueError("Upgrade data check failed")


if __name__ == "__main__":
    import sys

    run_in_copy(sys.argv[1], sys.argv[2])

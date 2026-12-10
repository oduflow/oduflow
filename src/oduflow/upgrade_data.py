"""Read-only invariants learned from the 19 to 20 rehearsal."""

from __future__ import annotations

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


def stale_views(
    query: Callable[[str], Any],
    target_data: Any,
    inventory: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Views of the migrated copy that keep a parent the target no longer gives.

    The loader writes neither inherit_id nor mode for a view whose target
    declaration has no parent, so an Odoo 19 extension that became a root
    template keeps extending its old parent (website_sale's suggested
    products recursed into the cart and returned HTTP 500). *target_data* is
    the upgrade_target_data module; the runner copies it next to this file.
    """
    if inventory is None:
        inventory = target_data.image_inventory(query(MODULES))
    found: list[dict[str, Any]] = target_data.stale_parents(
        query(target_data.INHERITED_VIEWS), target_data.root_views(inventory)
    )
    return found


def after_checks(
    query: Callable[[str], Any], before: dict[str, Any], target_data: Any
) -> dict[str, bool]:
    """Checks of the updated copy; all must hold for the attempt to succeed."""
    import json

    checks = verify(query, before)
    if target_data is None:
        return checks
    try:
        stale = stale_views(query, target_data)
    except Exception as exc:  # a fault of the checker must not fail the update
        print("View check unavailable:", repr(exc), flush=True)
        return checks
    checks["views"] = not stale
    if stale:
        print("Views that keep a parent the target removed:", json.dumps(stale))
    return checks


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
                try:
                    import oduflow_target_data as target_data  # noqa: PLC0415
                except ImportError:  # launched before the runner copied it
                    target_data = None
                checks = after_checks(
                    query, json.loads(baseline.read_text()), target_data
                )
                print("Target data checks:", json.dumps(checks), flush=True)
                if not all(checks.values()):
                    raise ValueError("Upgrade data check failed")


if __name__ == "__main__":
    import sys

    run_in_copy(sys.argv[1], sys.argv[2])

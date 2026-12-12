"""Neutralize mail and payments in disposable upgrade rehearsals.

Regular environments are neutralized by ``odoo neutralize`` when they are
created. An upgrade copy skips that step: the target version's neutralize SQL
does not fit the source schema. This script works on both schemas instead and
deactivates every outgoing and incoming mail server and every payment
provider. The detached runner applies it before the migration and again after
it, before ``checks/verify.py``. Prepare captures the pristine baseline first.
Release copies preserve the flags and run on an internal network.

The script runs with the Odoo image's own Python, so it must stay
self-contained (standard library plus psycopg2).
"""

from __future__ import annotations

from typing import Any

# (table, column, value). The column decides whether a statement applies:
# payment_acquirer (<= 15) and payment_provider (16-19) disable a provider
# through ``state``; Odoo 20 replaced it with ``active``. Disabling in the UI
# also unpublishes a provider (_onchange_state_switch_is_published), and the
# 19 to 20 data check expects disabled providers to be unpublished, so SQL
# does the same.
STATEMENTS = (
    ("ir_mail_server", "active", False),
    ("fetchmail_server", "active", False),
    ("payment_acquirer", "state", "disabled"),
    ("payment_acquirer", "is_published", False),
    ("payment_provider", "state", "disabled"),
    ("payment_provider", "active", False),
    ("payment_provider", "is_published", False),
)


def neutralize(cr: Any) -> dict[str, int]:
    """Apply every statement whose column exists; return rows changed."""
    changed: dict[str, int] = {}
    for table, column, value in STATEMENTS:
        cr.execute(
            "SELECT 1 FROM information_schema.columns "
            "WHERE table_schema = current_schema() "
            "AND table_name = %s AND column_name = %s",
            (table, column),
        )
        if cr.fetchone() is None:
            continue
        # Identifiers come from the constant above, never from input.
        cr.execute(
            f"UPDATE {table} SET {column} = %s WHERE {column} IS DISTINCT FROM %s",
            (value, value),
        )
        changed[f"{table}.{column}"] = cr.rowcount
    return changed


def run_in_copy(db: str) -> None:
    """Invoked inside the Odoo image with the copy's database credentials."""
    import json
    import os

    import psycopg2

    with psycopg2.connect(
        dbname=db,
        host=os.environ["HOST"],
        user=os.environ["USER"],
        password=os.environ["PASSWORD"],
    ) as conn:
        with conn.cursor() as cr:
            changed = neutralize(cr)
    print("Upgrade neutralization:", json.dumps(changed, sort_keys=True), flush=True)


if __name__ == "__main__":
    import sys

    run_in_copy(sys.argv[1])

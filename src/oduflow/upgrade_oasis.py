"""19→20 preservation checks. The same standalone file runs on both isolated copies."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
from datetime import date
from decimal import Decimal, localcontext
from itertools import groupby, islice
from pathlib import Path
from typing import Any, NamedTuple


class Rule(NamedTuple):
    paths: tuple[str, ...]
    comparison: str = "equal"


# Source ORM model and stored column -> paths through the restored registry.
LEAVE_VALUES = {
    f: Rule((f,)) for f in ("date_from", "date_to", "number_of_days", "number_of_hours")
}
RULES = {
    "account.move.line": {
        "deductible_amount": Rule(("deductible_percentage",), "percent")
    },
    "account.bank.statement.line": {
        "online_link_id": Rule(
            (
                "online_account_id.account_online_link_id",
                "account_online_account_id.account_online_link_id",
                "journal_id.account_online_link_id",
                "journal_id.account_online_account_id.account_online_link_id",
            ),
            "bank_link",
        ),
    },
    "res.partner": {"company_name": Rule(("parent_id.name", "name"))},
    "res.partner.bank": {"currency_id": Rule(("journal_id.currency_id",), "candidate")},
    "res.users.settings": {
        "calendar_default_privacy": Rule(
            ("primary_calendar_id.calendar_default_privacy",)
        ),
    },
    "hr.version": {
        "contract_type_id": Rule(("employee_type_id",), "contract_type"),
        "employee_type": Rule(("employee_type_id",), "employee_type"),
        "is_flexible": Rule(("resource_calendar_id.calendar_type",), "fixed_schedule"),
        "is_fully_flexible": Rule(
            ("resource_calendar_id.calendar_type",), "fixed_schedule"
        ),
    },
    "resource.calendar": {
        "schedule_type": Rule(("calendar_type",), "schedule"),
        "flexible_hours": Rule(("calendar_type",), "fixed_schedule"),
        "tz": Rule(("company_id.tz",), "candidate"),
    },
    "hr.leave": {
        "holiday_status_id": Rule(("work_entry_type_id",), "leave_type"),
        "request_unit_half": Rule(("request_duration",), "half_day"),
        "request_unit_hours": Rule(("request_duration",), "hours"),
        **LEAVE_VALUES,
    },
    "hr.leave.allocation": {
        "holiday_status_id": Rule(("work_entry_type_id",), "leave_type"),
        **LEAVE_VALUES,
    },
    "hr.applicant": {"user_id": Rule(("recruiter_id.user_id",))},
    "hr.job": {"user_id": Rule(("recruiter_id.user_id",))},
    "account.return.check.template": {"cycle": Rule(("cycle_id.code",))},
    "hr.payslip.run": {
        "schedule_pay": Rule(("structure_id.type_id.default_schedule_pay",))
    },
    "hr.work.entry.type": {"is_leave": Rule(("count_as",), "leave_class")},
    "website": {
        f"social_{network}": Rule((f"company_id.social_{network}",))
        for network in (
            "facebook",
            "github",
            "discord",
            "tiktok",
            "youtube",
            "twitter",
            "linkedin",
            "instagram",
        )
    },
}
RELATIONS = {
    "online_account_id": "account.online.account",
    "account_online_account_id": "account.online.account",
    "account_online_link_id": "account.online.link",
    "journal_id": "account.journal",
    "parent_id": "res.partner",
    "primary_calendar_id": "calendar.calendar",
    "employee_type_id": "hr.employee.type",
    "work_entry_type_id": "hr.work.entry.type",
    "recruiter_id": "hr.employee",
    "user_id": "res.users",
    "company_id": "res.company",
    "currency_id": "res.currency",
    "resource_calendar_id": "resource.calendar",
    "cycle_id": "account.return.audit.cycle",
    "structure_id": "hr.payroll.structure",
    "type_id": "hr.payroll.structure.type",
}
CROSSWALKS = {"contract_type", "employee_type", "leave_type"}
BASELINE = "source-oasis.jsonl.gz"
SCRIPT = "oduflow_oasis.py"
MARKER = "ODUFLOW_OASIS_RESULT "


def fingerprint(value: Any) -> str:
    if isinstance(value, bool):
        canonical = ["bool", value]
    elif isinstance(value, (int, float, Decimal)):
        number = Decimal(str(value))
        numeric = format(number, "f")
        if "." in numeric:
            numeric = numeric.rstrip("0").rstrip(".")
        canonical = ["number", numeric if number else "0"]
    elif isinstance(value, date):
        canonical = ["date", value.isoformat()]
    else:
        canonical = ["text", value]
    return hashlib.sha256(json.dumps(canonical, sort_keys=True).encode()).hexdigest()


def crosswalks(raw: Any) -> dict[str, dict[str, int | str]]:
    if not isinstance(raw, dict) or raw.keys() - (CROSSWALKS | {"schedule_type"}):
        raise ValueError(
            "oasis_crosswalks accepts contract_type, employee_type, leave_type and schedule_type maps."
        )
    result: dict[str, dict[str, int | str]] = {}
    for kind, entries in raw.items():
        if not isinstance(entries, dict):
            raise ValueError(f"Expected an object for oasis_crosswalks.{kind}.")
        result[kind] = {}
        for key, target in entries.items():
            if not isinstance(key, str) or not key:
                raise ValueError(f"Expected a nonempty source key in {kind}.")
            if kind == "schedule_type":
                if (
                    not isinstance(target, str)
                    or not target
                    or (key == "fully_fixed" and target != "fixed")
                ):
                    raise ValueError(
                        "Map schedule_type selections to target selections. fully_fixed maps to fixed."
                    )
                result[kind][fingerprint(key)] = target
                continue
            if type(target) is not int or target < 1:
                raise ValueError(
                    f"Expected a source key and a positive target ID in {kind}."
                )
            if kind != "employee_type":
                if not re.fullmatch(r"[1-9][0-9]*", key):
                    raise ValueError(f"Expected a positive source ID in {kind}.")
                token = fingerprint(int(key))
            else:
                # More specific contracts can refine the same source selection.
                entry = re.fullmatch(r"([^@]+)(@[1-9][0-9]*)?", key)
                if not entry:
                    raise ValueError(
                        "Use selection or selection@sourceContractID in employee_type."
                    )
                token = fingerprint(entry[1]) + (entry[2] or "")
            result[kind][token] = target
    return result


def capture_source(conn: Any, stream: Any) -> None:
    from psycopg2 import sql

    def emit(value: Any) -> None:
        stream.write((json.dumps(value, separators=(",", ":")) + "\n").encode())

    tables = [model.replace(".", "_") for model in RULES]
    columns: dict[str, set[str]] = {}
    with conn.cursor() as cr:
        cr.execute("SET LOCAL row_security=off")
        cr.execute("SET LOCAL timezone='UTC'")
        cr.execute(
            "SELECT c.relname,a.attname FROM pg_class c JOIN pg_namespace n ON n.oid=c.relnamespace "
            "JOIN pg_attribute a ON a.attrelid=c.oid WHERE n.nspname='public' AND c.relname=ANY(%s) "
            "AND c.relkind IN ('r','p') AND a.attnum>0 AND NOT a.attisdropped",
            (tables,),
        )
        for table, field in cr:
            columns.setdefault(table, set()).add(field)
    present = {
        model: sorted(rules.keys() & columns.get(model.replace(".", "_"), set()))
        for model, rules in RULES.items()
    }
    emit({"version": 1, "fields": present})
    for model, fields in present.items():
        if not fields:
            continue
        table = model.replace(".", "_")
        context = {
            "res.users.settings": "user_id",
            "hr.version": "contract_type_id",
        }.get(model)
        context_sql = (
            sql.Identifier(context) if context in columns[table] else sql.SQL("NULL")
        )
        query = sql.SQL("SELECT id,{},{} FROM {} WHERE {} ORDER BY id").format(
            context_sql,
            sql.SQL(",").join(map(sql.Identifier, fields)),
            sql.Identifier("public", table),
            sql.SQL(" OR ").join(
                sql.SQL("{} IS NOT NULL").format(sql.Identifier(f)) for f in fields
            ),
        )
        with conn.cursor(name="oduflow_oasis") as cr:
            cr.itersize = 256
            cr.execute(query)
            for rid, context_id, *values in cr:
                emit(
                    [
                        model,
                        rid,
                        context_id,
                        {
                            field: fingerprint(value)
                            for field, value in zip(fields, values)
                            if value is not None
                        },
                    ]
                )
    emit(["end"])


def read_path(records: Any, path: str) -> dict[int, Any]:
    """Resolve each hop on actual, including inactive, records in the live target model."""
    roots = {record.id: record for record in records}
    for name in path.split("."):
        field = records._fields.get(name)
        if not field or not roots:
            return {}
        if name in RELATIONS:
            expected_type = (
                "one2many"
                if (records._name, name) == ("res.partner.bank", "journal_id")
                else "many2one"
            )
            if field.type != expected_type or field.comodel_name != RELATIONS[name]:
                return {}
            related = records.mapped(name).exists()
            ids = set(related.ids)
            roots = {
                key: rec[name]
                for key, rec in roots.items()
                if len(rec[name]) == 1 and rec[name].id in ids
            }
            records = related
        else:
            if field.type not in {
                "float",
                "integer",
                "monetary",
                "date",
                "datetime",
                "selection",
                "char",
                "text",
            }:
                return {}
            if name.startswith("social_") and field.type == "char":
                return {key: rec[name] or "" for key, rec in roots.items()}
            if (
                field.type in {"float", "monetary", "integer"}
                and field.store
                and not field.inherited
                and not field.company_dependent
            ):
                # ORM numeric fields can expose SQL NULL as zero. Keep the distinction.
                from psycopg2 import sql

                records.env.cr.execute(
                    sql.SQL("SELECT id,{} FROM {} WHERE id=ANY(%s)").format(
                        sql.Identifier(name), sql.Identifier(records._table)
                    ),
                    (records.ids,),
                )
                values = dict(records.env.cr.fetchall())
                return {
                    key: values[rec.id]
                    for key, rec in roots.items()
                    if values.get(rec.id) is not None
                }
            return {
                key: rec[name]
                for key, rec in roots.items()
                if rec[name] is not False and rec[name] is not None
            }
    return {key: rec.id for key, rec in roots.items()}


def compare(
    kind: str,
    expected: str,
    values: list[Any],
    maps: dict[str, dict[str, int | str]],
    context: int | None,
) -> str:
    if kind in CROSSWALKS:
        targets = maps.get(kind, {})
        target = targets.get(expected)
        if kind == "employee_type" and context:
            target = targets.get(f"{expected}@{context}", target)
        if target is None:
            return "missing_crosswalk"
        expected = fingerprint(target)
    if kind == "schedule":
        schedule = (
            "fixed"
            if expected == fingerprint("fully_fixed")
            else maps.get("schedule_type", {}).get(expected)
        )
        if schedule is None:
            return "unknown_source_selection"
        expected = fingerprint(schedule)
    if not values:
        return "missing_receiver"
    if kind == "fixed_schedule":
        if expected != fingerprint(False) or values[0] != "fixed":
            return "schedule_requires_verification"
        return "matched"
    if kind == "leave_class":
        if values[0] not in {"absence", "working_time"}:
            return "unknown_target_class"
        values = [values[0] == "absence"]
    if kind == "percent":
        value = values[0]
        if not isinstance(value, (int, float, Decimal)) or isinstance(value, bool):
            return "invalid_percentage"
        fraction = Decimal(str(value))
        if not fraction.is_finite():
            return "invalid_percentage"
        with localcontext() as precision:
            precision.prec = max(precision.prec, len(fraction.as_tuple().digits))
            values = [fraction.scaleb(2)]
    if kind in {"half_day", "hours"}:
        if values[0] not in {"full", "am", "pm", "specific"}:
            return "unknown_target_duration"
        values = [
            values[0] in {"am", "pm"} if kind == "half_day" else values[0] == "specific"
        ]
    if kind == "bank_link" and len(set(values)) != 1:
        return "conflicting_links"
    return "matched" if any(fingerprint(v) == expected for v in values) else "different"


def verify(
    env: Any, stream: Any, maps: dict[str, dict[str, int | str]]
) -> dict[str, Any]:
    header = json.loads(stream.readline())
    if header["version"] != 1 or set(header["fields"]) != set(RULES):
        raise ValueError("Invalid OASIS source baseline.")
    report: dict[str, Any] = {}
    for model, rules in RULES.items():
        for field, rule in rules.items():
            report[f"{model}/{field}"] = {
                "status": "no_data"
                if field in header["fields"][model]
                else "not_applicable",
                "target_model": "res.users" if model == "res.users.settings" else model,
                "target_paths": rule.paths,
                "checked": 0,
                "matched": 0,
                "failures": {},
                "examples": {},
            }

    def source_rows() -> Any:
        for line in stream:
            item = json.loads(line)
            if item == ["end"] and not stream.read(1):
                return
            yield item
        raise ValueError("Truncated OASIS source baseline.")

    for model, rows in groupby(source_rows(), key=lambda row: row[0]):
        target = "res.users" if model == "res.users.settings" else model
        key_index = 2 if model == "res.users.settings" else 1
        while batch := list(islice(rows, 256)):
            paths = {
                path for row in batch for f in row[3] for path in RULES[model][f].paths
            }
            projections = {}
            if target in env:
                ids = {row[key_index] for row in batch} - {None}
                records = (
                    env[target]
                    .with_context(active_test=False, lang=None)
                    .browse(list(ids))
                    .exists()
                )
                projections = {path: read_path(records, path) for path in paths}
            for row in batch:
                _, rid, context, evidence = row
                key = row[key_index]
                for field, expected in evidence.items():
                    rule = RULES[model][field]
                    values = [
                        projections[p][key]
                        for p in rule.paths
                        if key in projections.get(p, {})
                    ]
                    outcome = compare(rule.comparison, expected, values, maps, context)
                    result = report[f"{model}/{field}"]
                    result["checked"] += 1
                    if outcome == "matched":
                        result["matched"] += 1
                    else:
                        failures = result["failures"]
                        failures[outcome] = failures.get(outcome, 0) + 1
                        examples = result["examples"].setdefault(outcome, [])
                        if len(examples) < 5:
                            examples.append(rid)
                    result["status"] = (
                        "needs_review" if result["failures"] else "passed"
                    )
                    if rule.comparison == "candidate":
                        result["status"] = "diagnostic"
            env.invalidate_all(flush=False)
    return report


def main(db: str) -> None:
    import psycopg2

    with psycopg2.connect(
        dbname=db,
        host=os.environ["HOST"],
        user=os.environ["USER"],
        password=os.environ["PASSWORD"],
    ) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with gzip.GzipFile(
            fileobj=sys.stdout.buffer, mode="wb", compresslevel=1, mtime=0
        ) as out:
            capture_source(conn, out)


def run_restored(env: Any, folder: Path, plan: Path | None = None) -> None:
    plan = plan or folder / "module-plan.json"
    raw = (
        json.loads(plan.read_text()).get("oasis_crosswalks", {})
        if plan.exists()
        else {}
    )
    with env.registry.cursor() as cr, gzip.open(folder / BASELINE, "rt") as source:
        cr.execute("SET TRANSACTION READ ONLY")
        cr.execute("SET LOCAL row_security=off")
        result = verify(env(cr=cr), source, crosswalks(raw))
    temp = folder / "oasis-result.tmp"
    temp.write_text(json.dumps(result))
    temp.replace(folder / "oasis-result.json")
    print(MARKER + json.dumps(result))


if __name__ == "__main__":
    main(sys.argv[1])

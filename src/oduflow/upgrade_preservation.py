"""Frozen 19→20 source observations, conservative repairs and read-only restore checks.

This file also runs standalone inside the Odoo image. Its evidence belongs to a
single private attempt. A check only passes on the live target representation.
"""

from __future__ import annotations

import gzip
import hashlib
import itertools
import json
import os
import re
import sys
import threading
import time
from configparser import ConfigParser
from pathlib import Path
from typing import Any, Iterator

SCRIPT = "oduflow_preservation.py"
BASELINE = "source-preservation.jsonl.gz"
MARKER = "ODUFLOW_PRESERVATION_RESULT "
PROGRESS_FILE = "preservation-progress.json"
PROGRESS_MARKER = "ODUFLOW_PRESERVATION_PROGRESS "
RESTORE_FOLDER = "/tmp/oduflow-preservation"
PROGRESS_INTERVAL = 15
FORMAT = 1

SOCIAL = tuple(
    "social_" + name
    for name in (
        "facebook",
        "instagram",
        "linkedin",
        "twitter",
        "github",
        "youtube",
        "tiktok",
        "discord",
    )
)
ASSET_FIELDS = (
    "method",
    "method_number",
    "method_period",
    "method_progress_factor",
    "prorata_computation_type",
)
ASSET_PARAMS = ", ".join(ASSET_FIELDS)
# The outer query orders by the original identity. Only installed source modules participate.
SOURCES = {
    "leave_carryover": (
        "hr_holidays",
        """SELECT id, accrual_plan_id, added_value_type, postpone_max_days AS cap,
        action_with_unused_accruals AS action,carryover_options AS mode FROM hr_leave_accrual_level
        WHERE postpone_max_days IS NOT NULL OR (action_with_unused_accruals='all' AND carryover_options='limited')""",
    ),
    "timesheet_billing": (
        "sale_timesheet",
        """SELECT id, project_id, so_line, employee_id, timesheet_invoice_type AS kind
        FROM account_analytic_line WHERE timesheet_invoice_type IS NOT NULL""",
    ),
    "contract_timezone": (
        "hr",
        """SELECT v.id, v.employee_id, v.company_id, v.resource_calendar_id AS calendar, c.tz
        FROM hr_version v JOIN resource_calendar c ON c.id=v.resource_calendar_id WHERE c.tz IS NOT NULL""",
    ),
    "tax_closing": (
        "account_reports",
        """SELECT split_part(c.parent_path,'/',1)::int AS id,
        array_agg(g.id ORDER BY g.id) AS groups, array_agg(DISTINCT g.tax_payable_account_id) AS payable,
        array_agg(DISTINCT g.tax_receivable_account_id) AS receivable
        FROM account_tax_group g JOIN res_company c ON c.id=g.company_id GROUP BY 1
        HAVING count(g.tax_payable_account_id)>0 OR count(g.tax_receivable_account_id)>0""",
    ),
    "website_links": (
        "website",
        """SELECT company_id AS id, jsonb_agg(jsonb_build_object('id',id,'links',
        (SELECT coalesce(jsonb_object_agg(k,v),'{}') FROM jsonb_each(to_jsonb(w)) p(k,v)
         WHERE k IN ('social_facebook','social_instagram','social_linkedin','social_twitter','social_github',
                     'social_youtube','social_tiktok','social_discord'))) ORDER BY id) AS sites
        FROM website w GROUP BY company_id""",
    ),
    "mailing_favourites": (
        "mass_mailing",
        """SELECT m.id, m.subject, m.body_arch, m.preview, m.mailing_model_id, m.user_id,
        ARRAY(SELECT r.attachment_id FROM mass_mailing_ir_attachments_rel r
              WHERE r.mass_mailing_id=m.id ORDER BY r.attachment_id) AS attachments
        FROM mailing_mailing m WHERE m.favorite""",
    ),
    "signed_documents": (
        "sign",
        """SELECT d.id,d.sign_request_id AS request,d.document_id AS document,
        r.template_id AS template,r.state,ARRAY(SELECT i.id FROM sign_request_item i WHERE i.sign_request_id=r.id
        AND i.state='completed' ORDER BY i.id) AS signers,a.id AS attachment,a.checksum,a.file_size AS size,a.store_fname,
        encode(a.db_datas,'base64') AS inline FROM sign_completed_document d
        JOIN sign_request r ON r.id=d.sign_request_id LEFT JOIN ir_attachment a ON
        (a.res_model,a.res_field,a.res_id)=('sign.completed.document','file',d.id)""",
    ),
    "asset_models": (
        "account_asset",
        f"""SELECT id,name,company_id,journal_id,active,account_asset_id,account_depreciation_id,
        account_depreciation_expense_id,{ASSET_PARAMS},salvage_value_pct FROM account_asset WHERE state='model'""",
    ),
    "asset_accounts": (
        "account_asset",
        """SELECT a.id,a.create_asset AS mode,a.account_type,a.multiple_assets_per_line,
        ARRAY(SELECT r.account_asset_id FROM account_account_account_asset_rel r
              WHERE r.account_account_id=a.id ORDER BY r.account_asset_id) AS models,
        m.account_asset_id AS model_asset_account,m.account_depreciation_id AS dep,m.account_depreciation_expense_id AS expense
        FROM account_account a LEFT JOIN account_asset m ON m.id=(SELECT min(r.account_asset_id)
            FROM account_account_account_asset_rel r WHERE r.account_account_id=a.id) AND m.state='model'
        WHERE a.create_asset IN ('draft','validate') OR a.account_type='asset_fixed'""",
    ),
    "asset_variants": (
        "account_asset",
        f"""SELECT a.id,a.name,a.company_id,a.account_asset_id,a.account_depreciation_id,
        a.account_depreciation_expense_id,a.model_id,a.state,a.journal_id,a.parent_id,a.original_value,
        a.book_value,a.salvage_value,a.already_depreciated_amount_import,a.asset_paused_days,a.net_gain_on_sale,
        a.disposal_date,a.prorata_date,a.acquisition_date,a.salvage_value_pct,{ASSET_PARAMS},
        ARRAY(SELECT m.id FROM account_move m WHERE m.asset_id=a.id ORDER BY m.id) AS moves
        FROM account_asset a WHERE a.state<>'model'""",
    ),
    "attendance_hours": (
        "hr_attendance",
        """SELECT employee_id AS id,jsonb_agg(to_jsonb(a) ORDER BY id) AS items
        FROM (SELECT id,employee_id,check_in,check_out,worked_hours,expected_hours,overtime_hours,validated_overtime_hours
              FROM hr_attendance WHERE check_out IS NOT NULL) a GROUP BY employee_id""",
    ),
    "indian_payroll_tds": (
        "l10n_in_hr_payroll",
        """SELECT v.id,v.employee_id,v.l10n_in_tds AS amount,
        ARRAY(SELECT s.id FROM hr_payslip s WHERE s.version_id=v.id ORDER BY s.id) AS slips
        FROM hr_version v WHERE v.l10n_in_tds<>0""",
    ),
    "cloud_mirrors": (
        "base",
        """SELECT id,res_model,res_id,res_field,checksum,file_size,
        encode(sha256(convert_to(url,'UTF8')),'hex') AS object_key FROM ir_attachment WHERE type='cloud_storage'""",
    ),
}
# Hash on the database side to retain decimal precision and keep financial data out of logs.
HISTORY = {
    "posted_items": (
        "account",
        "account_move_line",
        "parent_state='posted'",
        "move_id,company_id,account_id,partner_id,date,currency_id,debit,credit,balance,amount_currency",
    ),
    "payslip_lines": (
        "hr_payroll",
        "hr_payslip_line",
        "TRUE",
        "slip_id,code,quantity,rate,amount,total",
    ),
    "work_entries": (
        "hr_work_entry",
        "hr_work_entry",
        "TRUE",
        "employee_id,date,duration",
    ),
}
for _name, (_module, _table, _where, _fields) in HISTORY.items():
    _digest = (
        f"encode(sha256(convert_to(jsonb_build_array({_fields})::text,'UTF8')),'hex')"
    )
    SOURCES[_name] = (
        _module,
        f"SELECT id,{_digest} AS digest FROM {_table} WHERE {_where}",
    )


def local_file(root: Path, key: Any) -> Path | None:
    if not isinstance(key, str) or not re.fullmatch(r"[a-f0-9]{2}/[a-f0-9]{40}", key):
        return None
    path = root / key
    if path.is_symlink() or path.parent.is_symlink() or not path.is_file():
        return None
    return path


def local_payload(root: Path, key: Any) -> bytes | None:
    path = local_file(root, key)
    return path.read_bytes() if path else None


def filestore(db: str) -> Path:
    config = ConfigParser(interpolation=None)
    config.read(os.environ.get("ODOO_RC") or "/etc/odoo/odoo.conf")
    data = Path(config.get("options", "data_dir", fallback="/var/lib/odoo"))
    for directory in (data, Path("/var/lib/odoo/.local/share/Odoo")):
        path = directory / "filestore" / db
        if path.is_dir():
            return path
    return data / "filestore" / db


def signed_payload(row: dict[str, Any], root: Path) -> bytes | None:
    import base64

    inline = row.get("inline")
    raw = (
        base64.b64decode(inline)
        if inline
        else local_payload(root, row.get("store_fname"))
    )
    if (
        raw
        and len(raw) == row["size"]
        and hashlib.sha1(raw).hexdigest() == row["checksum"]
    ):
        return raw
    return None


def mirror_digest(cr: Any, root: Path, row: dict[str, Any]) -> str | None:
    sha, size = row["checksum"], row["file_size"]
    if not sha or not re.fullmatch(r"[a-f0-9]{40}", sha) or size is None or size < 0:
        return None
    block_size = 1024 * 1024

    def digest(blocks: Iterator[bytes]) -> str | None:
        legacy = hashlib.sha1()
        strong = hashlib.sha256()
        total = 0
        for block in blocks:
            legacy.update(block)
            strong.update(block)
            total += len(block)
        return (
            strong.hexdigest() if total == size and legacy.hexdigest() == sha else None
        )

    def file_digest(key: Any) -> str | None:
        path = local_file(root, key)
        if path and path.stat().st_size == size:
            with path.open("rb") as handle:
                return digest(iter(lambda: handle.read(block_size), b""))
        return None

    def db_blocks(aid: int) -> Iterator[bytes]:
        for offset in range(0, size, block_size):
            cr.execute(
                "SELECT substring(db_datas FROM %s FOR %s) FROM ir_attachment WHERE id=%s",
                (offset + 1, block_size, aid),
            )
            yield bytes(cr.fetchone()[0])

    canonical = f"{sha[:2]}/{sha}"
    if found := file_digest(canonical):
        return found
    cr.execute(
        """SELECT id,store_fname,octet_length(db_datas) FROM ir_attachment
        WHERE type='binary' AND checksum=%s AND file_size=%s""",
        (sha, size),
    )
    for aid, key, inline_size in cr.fetchall():
        if inline_size == size and (found := digest(db_blocks(aid))):
            return found
        if key and key != canonical and (found := file_digest(key)):
            return found
    return None


def capture_source(conn: Any, stream: Any, root: Path) -> None:
    def emit(obj: Any) -> None:
        stream.write(
            (json.dumps(obj, separators=(",", ":"), allow_nan=False) + "\n").encode()
        )

    with conn.cursor() as cr:
        cr.execute("SET LOCAL row_security=off")
        cr.execute("SET LOCAL timezone='UTC'")
        cr.execute(
            "SELECT name,latest_version FROM ir_module_module WHERE state IN ('installed','to upgrade','to remove')"
        )
        versions = dict(cr)
        if not (versions.get("base") or "").startswith("19."):
            raise ValueError("Preservation requires an Odoo 19 source.")
    groups = [name for name, (module, _) in SOURCES.items() if module in versions]
    emit({"version": 1, "preservation": FORMAT, "groups": groups})
    for name in groups:
        count = 0
        with conn.cursor(name="oduflow_preservation_source") as cr:
            cr.itersize = 256
            cr.execute(
                f"SELECT row_to_json(s) FROM ({SOURCES[name][1]}) s ORDER BY s.id"
            )
            last = None
            for (row,) in cr:
                if row["id"] is None or row["id"] == last:
                    raise ValueError(f"Ambiguous source identity for {name}.")
                last = row["id"]
                if name == "signed_documents":
                    raw = signed_payload(row, root)
                    row["sha256"] = hashlib.sha256(raw).hexdigest() if raw else None
                    # Linked copies normally retain the bytes. Keep inline data for databases
                    # that stored the original inline and removed the source attachment.
                if name == "cloud_mirrors":
                    with conn.cursor() as files:
                        row["mirror"] = mirror_digest(files, root, row)
                emit(row)
                count += 1
        emit({"end": name, "count": count})
    emit({"complete": True})


class Check:
    def __init__(self) -> None:
        self.checked = 0
        self.matched = 0
        self.repaired = 0
        self.failures: dict[str, int] = {}
        self.examples: dict[str, list[int]] = {}

    def record(self, rid: int, reason: str = "", repaired: bool = False) -> None:
        self.checked += 1
        if reason:
            self.failures[reason] = self.failures.get(reason, 0) + 1
            examples = self.examples.setdefault(reason, [])
            if len(examples) < 8:
                examples.append(rid)
        else:
            self.matched += 1
            self.repaired += int(repaired)

    def report(self) -> dict[str, Any]:
        return {
            **vars(self),
            "status": "needs_review"
            if self.failures
            else "passed"
            if self.checked
            else "no_data",
        }

    def extend(self, other: Check) -> None:
        self.checked += other.checked
        self.matched += other.matched
        self.repaired += other.repaired
        for reason, count in other.failures.items():
            self.failures[reason] = self.failures.get(reason, 0) + count
            examples = self.examples.setdefault(reason, [])
            examples.extend(other.examples[reason][: 8 - len(examples)])


def current_values(record: Any, names: Any) -> dict[str, Any]:
    result = {}
    for name in names:
        value = record[name]
        result[name] = value.id if record._fields[name].type == "many2one" else value
    return result


def selection(record: Any, name: str) -> set[str]:
    return set(record._fields[name].get_values(record.env))


def owned(env: Any, name: str, rid: int, model: str) -> Any:
    rec = env.ref(f"__oduflow_upgrade__.{name}_{rid}", raise_if_not_found=False)
    if rec and rec._name != model:
        raise ValueError("Preservation external ID belongs to another model.")
    return rec.exists() if rec else env[model].browse()


def identify(env: Any, name: str, rid: int, rec: Any) -> None:
    env["ir.model.data"].create(
        {
            "module": "__oduflow_upgrade__",
            "name": f"{name}_{rid}",
            "model": rec._name,
            "res_id": rec.id,
            "noupdate": True,
        }
    )


def leave_carryover(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    model = env["hr.leave.accrual.level"]
    for row in rows:
        rec = model.browse(row["id"]).exists()
        cap = row["cap"]
        if (row["action"], row["mode"]) != ("all", "limited"):
            compatible = (
                rec
                and rec.accrual_plan_id.id == row["accrual_plan_id"]
                and rec.action_with_unused_accruals == row["action"]
                and rec.added_value_type == row["added_value_type"]
                and (row["action"] != "all" or rec.carryover_options == row["mode"])
                and not cap
            )
            result.record(row["id"], "" if compatible else "carryover_policy_differs")
            continue
        if (
            not rec
            or (
                rec.accrual_plan_id.id,
                rec.added_value_type,
                rec.action_with_unused_accruals,
                rec.carryover_options,
            )
            != (row["accrual_plan_id"], row["added_value_type"], "all", "limited")
            or not cap
            or cap < 0
        ):
            result.record(row["id"], "policy_or_unit_changed")
            continue
        changed = False
        if apply and not rec.max_carriedover_duration:
            rec.write({"max_carriedover_duration": cap})
            changed = True
        result.record(
            rec.id,
            "" if rec.max_carriedover_duration == cap else "carryover_cap_differs",
            changed,
        )


def timesheet_billing(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    model = env["account.analytic.line"]
    records = {r.id: r for r in model.browse([r["id"] for r in rows]).exists()}
    mapping = {
        "non_billable": "09_non_billable",
        "billable_time": "04_billable_time",
        "billable_fixed": "02_billable_fixed",
    }
    ready = []
    for row in rows:
        rec = records.get(row["id"])
        target = mapping.get(row["kind"])
        if (
            not rec
            or not target
            or not rec.project_id
            or (rec.project_id.id, rec.so_line.id or None, rec.employee_id.id or None)
            != (row["project_id"], row["so_line"], row["employee_id"])
        ):
            result.record(row["id"], "unmapped_billing_context")
        else:
            ready.append((rec, target))
    virtual = model.browse([model.new(origin=rec).id for rec, _ in ready])
    virtual._compute_project_billable_type()
    update = []
    for (rec, target), probe in zip(ready, virtual):
        if probe.billable_type != target:
            result.record(rec.id, "computed_billing_differs")
        elif rec.billable_type == target:
            result.record(rec.id)
        elif apply and rec.billable_type in (
            False,
            "11_other_revenues",
            "30_other_costs",
        ):
            update.append((rec, target))
        else:
            result.record(rec.id, "stored_billing_differs")
    if update:
        model.browse([rec.id for rec, _ in update])._compute_project_billable_type()
        for rec, target in update:
            result.record(
                rec.id,
                "" if rec.billable_type == target else "stored_billing_differs",
                True,
            )


def contract_timezone(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    model = env["hr.version"]
    allowed = selection(model, "tz")
    records = {r.id: r for r in model.browse([r["id"] for r in rows]).exists()}
    for row in rows:
        rec = records.get(row["id"])
        if (
            not rec
            or (
                rec.employee_id.id or None,
                rec.company_id.id,
                rec.resource_calendar_id.id,
            )
            != (row["employee_id"], row["company_id"], row["calendar"])
            or row["tz"] not in allowed
        ):
            result.record(row["id"], "schedule_or_timezone_changed")
            continue
        changed = apply and rec.tz != row["tz"] and rec.tz in (False, "UTC")
        if changed:
            rec.write({"tz": row["tz"]})
        result.record(
            rec.id, "" if rec.tz == row["tz"] else "effective_timezone_differs", changed
        )


def tax_closing(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    returns = env["account.return.type"].search([]).filtered("is_tax_return_type")
    for row in rows:
        root = env["res.company"].browse(row["id"]).exists()
        groups = env["account.tax.group"].browse(row["groups"]).exists()
        consistent = (
            root
            and root.root_id == root
            and len(groups) == len(row["groups"])
            and groups.company_id.mapped("root_id") == root
        )
        forms = returns.filtered(
            lambda r: consistent and r.country_id == root.account_fiscal_country_id
        )
        for purpose, kind in (
            ("payable", "liability_payable"),
            ("receivable", "asset_receivable"),
        ):
            old = row[purpose]
            if old == [None]:
                continue
            if len(old) != 1 or not old[0] or len(forms) != 1:
                result.record(row["id"], purpose + "_ambiguous_return_or_accounts")
                continue
            account = env["account.account"].browse(old[0]).exists()
            if (
                not account
                or account.account_type != kind
                or not account.non_trade
                or root not in account.company_ids.mapped("root_id")
            ):
                result.record(root.id, purpose + "_invalid_account")
                continue
            form = forms.with_company(root)
            field = f"tax_{purpose}_account_id"
            changed = apply and not form[field]
            if changed:
                form.write({field: account.id})
            result.record(
                root.id,
                "" if form[field] == account else purpose + "_account_differs",
                changed,
            )


def website_links(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for row in rows:
        sites = row["sites"]
        company = env["res.company"].browse(row["id"]).exists()
        current = env["website"].search([("company_id", "=", row["id"])])
        for field in SOCIAL:
            values = {site["links"].get(field) or "" for site in sites}
            if values == {""}:
                continue
            if (
                len(values) != 1
                or not company
                or set(current.ids) != {site["id"] for site in sites}
                or field not in company._fields
            ):
                result.record(row["id"], field + "_website_scope_changed")
                continue
            value = values.pop()
            changed = apply and not company[field]
            if changed:
                company.write({field: value})
            result.record(
                company.id,
                "" if company[field] == value else field + "_url_differs",
                changed,
            )


def mailing_favourites(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    fields = ("subject", "body_arch", "preview", "mailing_model_id", "user_id")
    model = env["mailing.mailing"]
    for row in rows:
        rec = model.browse(row["id"]).exists()
        if not rec or row["attachments"] or not row["body_arch"]:
            result.record(row["id"], "mailing_design_or_attachments_need_review")
            continue
        env.cr.execute(
            "SELECT subject,body_arch,preview,mailing_model_id,user_id FROM mailing_mailing WHERE id=%s",
            (rec.id,),
        )
        if list(env.cr.fetchone()) != [row[k] for k in fields]:
            result.record(rec.id, "mailing_design_changed")
            continue
        # Compare all stored translations, the model and the owner. Never turn sent history into a template.
        env.cr.execute(
            """SELECT t.id FROM mailing_mailing t JOIN mailing_mailing m ON m.id=%s
            WHERE t.is_template AND (t.subject,t.body_arch,t.preview,t.mailing_model_id,t.user_id)
            IS NOT DISTINCT FROM (m.subject,m.body_arch,m.preview,m.mailing_model_id,m.user_id)
            AND NOT EXISTS (SELECT FROM mass_mailing_ir_attachments_rel r WHERE r.mass_mailing_id=t.id)""",
            (rec.id,),
        )
        ids = [r[0] for r in env.cr.fetchall()]
        changed = False
        if apply and not ids:
            # The stock action copies the current language. Preserve each stored translation too.
            template = rec.action_save_as_template()
            for field in fields[:3]:
                if isinstance(row[field], dict) and template._fields[field].translate:
                    template.update_field_translations(field, row[field])
            env.flush_all()
            changed = True
            nested = Check()
            mailing_favourites(env, [row], False, nested)
            if nested.failures:
                raise ValueError(
                    "The created mailing template does not reproduce the source design."
                )
        result.record(
            rec.id, "" if changed or ids else "mailing_template_missing", changed
        )


def signed_documents(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    from odoo.tools import BinaryBytes

    model = env["sign.request.document"]
    for row in rows:
        rid = row["id"]
        request = env["sign.request"].browse(row["request"]).exists()
        document = env["sign.document"].browse(row["document"]).exists()
        if not (
            row["sha256"]
            and request
            and document
            and row["state"] == request.state == "signed"
            and request.template_id == document.template_id
            and request.template_id.id == row["template"]
        ):
            result.record(rid, "signed_source_bytes_or_identity_unverified")
            continue
        working = model.search(
            [("sign_request_id", "=", request.id), ("document_id", "=", document.id)]
        )
        signers = request.request_item_ids.filtered(
            lambda item: item.state == "completed"
        )
        if set(signers.ids) != set(row["signers"]):
            result.record(rid, "completed_signers_changed")
            continue
        changed = False
        if not working and apply:
            # Only a final file from this same request can corroborate the working binary.
            env.cr.execute(
                """SELECT a.id FROM sign_request_completed_document_rel r JOIN ir_attachment a ON a.id=r.ir_attachment_id
                WHERE r.sign_request_id=%s AND a.checksum=%s AND a.file_size=%s AND a.type='binary'""",
                (request.id, row["checksum"], row["size"]),
            )
            raw = signed_payload(row, filestore(env.cr.dbname))
            for (aid,) in env.cr.fetchall():
                candidate = bytes(env["ir.attachment"].browse(aid).raw or b"")
                if candidate and hashlib.sha256(candidate).hexdigest() == row["sha256"]:
                    raw = candidate
                    break
            if raw and hashlib.sha256(raw).hexdigest() == row["sha256"]:
                working = model.create(
                    {
                        "sign_request_id": request.id,
                        "document_id": document.id,
                        "state": "completed",
                        "file": BinaryBytes(raw),
                        "applied_item_ids": [(6, 0, signers.ids)],
                    }
                )
                changed = True
        if (
            not working
            or working.state != "completed"
            or working.frozen_file
            or set(working.applied_item_ids.ids) != set(signers.ids)
        ):
            result.record(rid, "working_document_or_signers_differ")
        elif hashlib.sha256(bytes(working.file or b"")).hexdigest() != row["sha256"]:
            result.record(rid, "working_file_bytes_differ")
        else:
            result.record(rid, repaired=changed)


def asset_model_values(row: dict[str, Any]) -> dict[str, Any]:
    return {
        **{
            k: row[k] or 0
            if k in ("method_number", "method_progress_factor")
            else row[k]
            for k in ASSET_FIELDS
        },
        "company_id": row["company_id"],
        "journal_id": row["journal_id"],
        "method_mode": "duration",
        "salvage_value_percent": row["salvage_value_pct"] or 0,
        "active": row["active"],
    }


def asset_models(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for row in rows:
        rid = row["id"]
        company = env["res.company"].browse(row["company_id"]).exists()
        journal = env["account.journal"].browse(row["journal_id"]).exists()
        if (
            not company
            or not journal
            or journal.company_id != company
            or journal.type != "general"
            or journal.journal_group_id
        ):
            result.record(rid, "model_company_or_journal_changed")
            continue
        model = env["account.depreciation.model"].with_company(company)
        values = asset_model_values(row)
        if any(
            values[k] not in selection(model, k)
            for k in ("method", "method_period", "prorata_computation_type")
        ):
            result.record(rid, "depreciation_method_unavailable")
            continue
        rec = owned(model.env, "asset_model", rid, model._name)
        changed = False
        if not rec and apply:
            candidates = model.search(
                [("company_id", "=", company.id), ("name", "=", row["name"])]
            )
            if candidates:
                # Another original may have the same name and terms. Keep its
                # receiver reserved and try only records without a source ID.
                assigned = (
                    env["ir.model.data"]
                    .search(
                        [
                            ("module", "=", "__oduflow_upgrade__"),
                            ("model", "=", model._name),
                            ("res_id", "in", candidates.ids),
                        ]
                    )
                    .mapped("res_id")
                )
                available = candidates - model.browse(assigned)
                matching = available.filtered(
                    lambda candidate: current_values(candidate, values) == values
                )
                if available and len(matching) != 1:
                    result.record(rid, "existing_depreciation_models_conflict")
                    continue
                rec = matching
            if not rec:
                rec = model.create({**values, "name": row["name"]})
            identify(env, "asset_model", rid, rec)
            changed = True
        if not rec or current_values(rec, values) != values or rec.name != row["name"]:
            result.record(rid, "depreciation_model_differs")
        else:
            result.record(rid, repaired=changed)


def asset_accounts(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for row in rows:
        rid = row["id"]
        account = env["account.account"].browse(rid).exists()
        if not account or account.account_type != row["account_type"]:
            result.record(rid, "fixed_asset_account_changed")
            continue
        if row["mode"] == "no":
            result.record(
                rid, "creation_cannot_be_disabled" if account.can_create_asset else ""
            )
            continue
        if (
            len(row["models"]) != 1
            or row["multiple_assets_per_line"]
            or not account.can_create_asset
        ):
            result.record(rid, "ambiguous_asset_policy")
            continue
        src_id = row["models"][0]
        model = owned(env, "asset_model", src_id, "account.depreciation.model")
        if (
            not model
            or model.company_id not in account.company_ids
            or len(account.company_ids) != 1
        ):
            result.record(rid, "model_scope_differs")
            continue
        # The source model's accounts are in the sealed source, not a leftover column on the target.
        expected = {
            "depreciation_model_id": model.id,
            "asset_depreciation_account_id": row["dep"],
            "asset_expense_account_id": row["expense"],
        }
        deps = (
            env["account.account"]
            .browse([v for v in (row["dep"], row["expense"]) if v])
            .exists()
        )
        if (
            row["model_asset_account"] != rid
            or not all(expected.values())
            or set(deps.ids) != {row["dep"], row["expense"]}
            or any(model.company_id not in d.company_ids for d in deps)
        ):
            result.record(rid, "asset_accounts_or_company_differ")
            continue
        current = current_values(account, expected)
        if any(current[k] and current[k] != v for k, v in expected.items()):
            result.record(rid, "existing_asset_configuration_conflicts")
            continue
        changed = apply and current != expected
        if changed:
            account.write(expected)
        result.record(
            rid,
            ""
            if current_values(account, expected) == expected
            else "asset_configuration_missing",
            changed,
        )
        # Odoo 20 may validate a configured purchase automatically, independently of the model link.
        if current_values(account, expected) == expected:
            from odoo.addons.account_asset.models.account_asset import (
                MANUAL_VALIDATION_COUNTRY_CODES,
            )

            manual = model.company_id.country_code in MANUAL_VALIDATION_COUNTRY_CODES
            if (row["mode"] == "draft") != manual:
                result.record(rid, "purchase_validation_policy_changed")


class Mismatch(Exception):
    """Rollback one speculative ORM change that failed its postcondition."""


def asset_variants(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for row in rows:
        rid = row["id"]
        asset = env["account.asset"].browse(rid).exists()
        model = (
            owned(env, "asset_model", row["model_id"], "account.depreciation.model")
            if row["model_id"]
            else None
        )
        if (
            not asset
            or not model
            or asset.company_id != model.company_id
            or asset.company_id.id != row["company_id"]
            or asset.account_asset_id.id != row["account_asset_id"]
        ):
            result.record(rid, "asset_or_template_identity_differs")
            continue
        asset = asset.with_company(model.company_id)
        model = model.with_company(asset.company_id)
        if (
            row["parent_id"]
            or row["moves"]
            or not model.active
            or not asset.active
            or row["state"] not in ("open", "draft")
            or asset.variant_ids - asset.main_variant_id
        ):
            # Posting, rebuilding a historical board, or guessing a parent would change accounting history.
            result.record(rid, "asset_history_requires_reconciliation")
            continue
        if asset.currency_id.compare_amounts(
            asset.original_value, row["original_value"] or 0
        ):
            result.record(rid, "source_asset_value_changed")
            continue
        values = {
            "model_id": model.id,
            "state": row["state"],
            "prorata_computation_type": row["prorata_computation_type"],
            "prorata_date": row["prorata_date"],
            "account_depreciation_id": row["account_depreciation_id"],
            "account_depreciation_expense_id": row["account_depreciation_expense_id"],
            "salvage_value": row["salvage_value"] or 0,
            "already_depreciated_amount_import": row[
                "already_depreciated_amount_import"
            ]
            or 0,
            "asset_paused_days": row["asset_paused_days"] or 0,
            "net_gain_on_sale": row["net_gain_on_sale"] or 0,
        }
        changed = False
        try:
            with env.cr.savepoint():
                # Odoo 19 allowed an individual asset to override its template. Give those
                # terms a separate model without overwriting the account's default model.
                base_model = model
                terms = asset_model_values({**row, "active": True})
                if current_values(model, terms) != terms:
                    model = owned(
                        asset.env, "asset_terms", rid, "account.depreciation.model"
                    )
                    if not model and apply:
                        journal = (
                            env["account.journal"].browse(row["journal_id"]).exists()
                        )
                        if (
                            not journal
                            or journal.company_id != asset.company_id
                            or journal.type != "general"
                            or journal.journal_group_id
                        ):
                            raise Mismatch("model_company_or_journal_changed")
                        model = asset.env["account.depreciation.model"].create(
                            {**terms, "name": row["name"]}
                        )
                        identify(env, "asset_terms", rid, model)
                    if not model or current_values(model, terms) != terms:
                        raise Mismatch("asset_terms_differ_from_template")
                    values["model_id"] = model.id
                variant = asset.main_variant_id
                if not variant and apply:
                    # Only use the inverse on a compatible fixed asset account; it may populate missing account defaults.
                    expected = {
                        "depreciation_model_id": base_model.id,
                        "asset_depreciation_account_id": row["account_depreciation_id"],
                        "asset_expense_account_id": row[
                            "account_depreciation_expense_id"
                        ],
                    }
                    account_before = current_values(asset.account_asset_id, expected)
                    if (
                        all(account_before[k] == v for k, v in expected.items())
                        and model == base_model
                    ):
                        variant = (
                            env["account.asset.variant"]
                            .with_company(asset.company_id)
                            .create({"asset_id": asset.id, **values})
                        )
                    else:
                        # The ORM inverse writes historical per-asset exceptions into the account's
                        # defaults for future purchases. Insert the historical variant directly;
                        # make Odoo recompute its parent selection and book value, then read both back.
                        from psycopg2 import sql

                        payload = {
                            **values,
                            "asset_id": rid,
                            "journal_id": row["journal_id"],
                        }
                        env.flush_all()
                        env.cr.execute(
                            sql.SQL(
                                "INSERT INTO account_asset_variant ({}) VALUES ({}) RETURNING id"
                            ).format(
                                sql.SQL(",").join(map(sql.Identifier, payload)),
                                sql.SQL(",").join(sql.Placeholder() for _ in payload),
                            ),
                            tuple(payload.values()),
                        )
                        variant = asset.env["account.asset.variant"].browse(
                            env.cr.fetchone()[0]
                        )
                        asset.invalidate_recordset(["variant_ids"])
                        asset.modified(["variant_ids"])
                        variant._compute_book_value()
                        # Selecting the main variant computes the account defaults. These
                        # two stored overrides belonged to this historical asset only.
                        env.flush_all()
                        dep_fields = (
                            "account_depreciation_id",
                            "account_depreciation_expense_id",
                        )
                        accounts = (
                            asset.env["account.account"]
                            .browse([row[k] for k in dep_fields if row[k]])
                            .exists()
                        )
                        if set(accounts.ids) != {
                            row[k] for k in dep_fields if row[k]
                        } or any(
                            asset.company_id not in a.company_ids for a in accounts
                        ):
                            raise Mismatch("historical_accounts_changed")
                        env.cr.execute(
                            "UPDATE account_asset_variant SET account_depreciation_id=%s, account_depreciation_expense_id=%s WHERE id=%s AND asset_id=%s",
                            (row[dep_fields[0]], row[dep_fields[1]], variant.id, rid),
                        )
                        variant.invalidate_recordset(list(dep_fields))
                    env.flush_all()
                    if (
                        current_values(asset.account_asset_id, expected)
                        != account_before
                    ):
                        raise Mismatch("variant_would_change_account_defaults")
                    changed = True
                if (
                    not variant
                    or variant != asset.main_variant_id
                    or variant.depreciation_move_ids
                    or variant.journal_id.id != row["journal_id"]
                ):
                    raise Mismatch("main_variant_or_moves_differ")
                actual = current_values(variant, values)
                if actual["prorata_date"]:
                    actual["prorata_date"] = actual["prorata_date"].isoformat()
                else:
                    actual["prorata_date"] = None
                if actual != values or asset.currency_id.compare_amounts(
                    variant.book_value, row["book_value"] or 0
                ):
                    raise Mismatch("asset_terms_or_book_value_differ")
        except Mismatch:
            result.record(rid, "historical_asset_variant_differs")
        else:
            result.record(rid, repaired=changed)


def attendance_projection(
    env: Any, employee: int, items: list[dict[str, Any]]
) -> dict[int, str]:
    """The target can split worked time, retype the original, or add time deficits."""
    by_id = {row["id"]: row for row in items}
    env.flush_all()
    env.cr.execute(
        """SELECT a.id,a.source_attendance_id,a.check_in,a.check_out,a.worked_hours,a.state,
            r.threshold_operator,a.source_stale
        FROM hr_attendance a LEFT JOIN hr_time_rule r ON r.id=a.time_rule_id
        WHERE a.employee_id=%s AND (a.id=ANY(%s) OR a.source_attendance_id=ANY(%s))
        ORDER BY a.check_in,a.id""",
        (employee, list(by_id), list(by_id)),
    )
    parts: dict[int, list[tuple[Any, ...]]] = {}
    for rid, parent, start, stop, hours, state, operator, stale in env.cr.fetchall():
        parts.setdefault(parent or rid, []).append(
            (rid, start, stop, hours, state, operator, stale)
        )
    errors = {}
    from datetime import datetime

    for rid, old in by_id.items():
        rows = parts.get(rid, [])
        actual = [p for p in rows if p[5] != "less_than"]
        if (
            not actual
            or not any(p[0] == rid for p in actual)
            or any(p[2] is None or p[3] is None or p[6] for p in rows)
            or min(p[1] for p in actual) != datetime.fromisoformat(old["check_in"])
            or max(p[2] for p in actual) != datetime.fromisoformat(old["check_out"])
            or any(a[2] > b[1] for a, b in itertools.pairwise(actual))
        ):
            errors[rid] = "attendance_identity_or_intervals_differ"
            continue
        worked = sum(p[3] for p in actual)
        ot = sum((1 if p[5] == "exceed" else -1) * p[3] for p in rows if p[5])
        approved = sum(
            (1 if p[5] == "exceed" else -1) * p[3]
            for p in rows
            if p[5] and p[4] == "validated"
        )
        if any(
            old[k] is None or abs(float(old[k]) - v) > 0.00001
            for k, v in (
                ("worked_hours", worked),
                ("overtime_hours", ot),
                ("expected_hours", worked - ot),
                ("validated_overtime_hours", approved),
            )
        ):
            errors[rid] = "overtime_or_approval_differs"
    return errors


def attendance_hours(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for group in rows:
        eid, items = group["id"], group["items"]
        errors = attendance_projection(env, eid, items)
        changed = set()
        if errors and apply:
            model = env["hr.attendance"]
            original = model.browse([r["id"] for r in items]).exists()
            # Do not rerun rules over later attendances, existing payroll outputs or compensatory leave.
            company = env["hr.employee"].browse(eid).company_id
            context = model.with_company(company).with_context(
                allowed_company_ids=[company.id]
            )
            eligible = set(original.ids) == set(
                context.search([("employee_id", "=", eid)]).ids
            ) and all(a.state == "validated" and not a.time_rule_id for a in original)
            if eligible:
                try:
                    with env.cr.savepoint():
                        before = employee_payroll_history(env, eid)
                        context.browse(original.ids)._trigger_time_rules()
                        if (
                            attendance_projection(env, eid, items)
                            or employee_payroll_history(env, eid) != before
                        ):
                            raise Mismatch("overtime_replay_differs")
                    changed = set(errors)
                    errors = {}
                except Mismatch:
                    pass
        for row in items:
            rid = row["id"]
            result.record(rid, errors.get(rid, ""), rid in changed)


def employee_payroll_history(env: Any, employee: int) -> list[tuple[Any, ...]]:
    history = []
    for model in ("hr.work.entry", "hr.leave.allocation", "hr.payslip", "hr.leave"):
        if model in env:
            table = env[model]._table
            env.cr.execute(
                f"SELECT count(*), md5(coalesce(string_agg(md5(to_jsonb(t)::text),'' ORDER BY id),'')) FROM {table} t WHERE employee_id=%s",
                (employee,),
            )
            history.append(env.cr.fetchone())
    return history


def verify_history(
    env: Any, name: str, rows: list[dict[str, Any]], result: Check
) -> None:
    old = {r["id"]: r["digest"] for r in rows}
    env.cr.execute(
        f"SELECT id,digest FROM ({SOURCES[name][1]}) s WHERE id=ANY(%s)", (list(old),)
    )
    actual = dict(env.cr.fetchall())
    for rid, value in old.items():
        result.record(
            rid, "" if actual.get(rid) == value else "historical_values_differ"
        )


def indian_payroll_tds(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    for row in rows:
        version = env["hr.version"].browse(row["id"]).exists()
        slips = env["hr.payslip"].browse(row["slips"]).exists()
        verified = False
        if (
            version
            and version.employee_id.id == row["employee_id"]
            and set(slips.ids) == set(row["slips"])
        ):
            for slip in slips:
                if (
                    slip.version_id != version
                    or slip.employee_id != version.employee_id
                ):
                    verified = False
                    break
                payroll = slip.with_company(slip.company_id)
                if not payroll._l10n_in_is_tds_deduction_month():
                    continue
                if not env["hr.salary.rule"].search_count(
                    [("code", "=", "TDS"), ("struct_ids", "in", slip.struct_id.ids)]
                ):
                    verified = False
                    break
                projected = payroll.employee_id.l10n_in_compute_tax_declaration(
                    version, [slip.id], slip.date_from
                )["expected_tds"]
                if slip.company_id.currency_id.compare_amounts(
                    projected, row["amount"]
                ):
                    verified = False
                    break
                verified = True
        result.record(
            row["id"], "" if verified else "withholding_calculation_needs_approval"
        )


def cloud_mirrors(
    env: Any, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    env.cr.execute(
        f"SELECT row_to_json(s) FROM ({SOURCES['cloud_mirrors'][1]}) s WHERE id=ANY(%s)",
        ([r["id"] for r in rows],),
    )
    current = {r["id"]: r for (r,) in env.cr.fetchall()}
    root = filestore(env.cr.dbname)
    for row in rows:
        rec = current.get(row["id"])
        if rec != {k: v for k, v in row.items() if k != "mirror"}:
            result.record(row["id"], "cloud_attachment_metadata_changed")
        elif not row["mirror"] or mirror_digest(env.cr, root, rec) != row["mirror"]:
            result.record(row["id"], "cloud_content_requires_retrieval")
        else:
            result.record(row["id"])


HANDLERS = {
    "leave_carryover": leave_carryover,
    "timesheet_billing": timesheet_billing,
    "contract_timezone": contract_timezone,
    "tax_closing": tax_closing,
    "website_links": website_links,
    "mailing_favourites": mailing_favourites,
    "signed_documents": signed_documents,
    "asset_models": asset_models,
    "asset_accounts": asset_accounts,
    "asset_variants": asset_variants,
    "attendance_hours": attendance_hours,
    "indian_payroll_tds": indian_payroll_tds,
    "cloud_mirrors": cloud_mirrors,
}


def source_rows(stream: Any, name: str) -> Iterator[dict[str, Any]]:
    count = 0
    for line in stream:
        row = json.loads(line)
        if "end" in row:
            if row != {"end": name, "count": count}:
                raise ValueError(f"Incomplete source population for {name}.")
            return
        if type(row.get("id")) is not int:
            raise ValueError(f"Invalid source identity for {name}.")
        count += 1
        yield row
    raise ValueError(f"Truncated preservation source for {name}.")


def unavailable(
    name: str, rows: list[dict[str, Any]], result: Check, reason: str
) -> None:
    for row in rows:
        for item in row["items"] if name == "attendance_hours" else [row]:
            result.record(item["id"], reason)


def reconcile_batch(
    env: Any, name: str, rows: list[dict[str, Any]], apply: bool, result: Check
) -> None:
    from odoo.exceptions import UserError
    from psycopg2 import IntegrityError

    measured = Check()
    try:
        with env.cr.savepoint(flush=apply):
            if name in HISTORY:
                verify_history(env, name, rows, measured)
            else:
                HANDLERS[name](env, rows, apply, measured)
    except (UserError, IntegrityError):
        # A customization may reject one record. Keep the others and measure
        # each rejected original ID after rolling back all writes in the batch.
        if len(rows) == 1:
            unavailable(name, rows, result, "target_business_constraint")
        else:
            for row in rows:
                reconcile_batch(env, name, [row], apply, result)
    else:
        result.extend(measured)


class RuleProgress:
    """Observe completed source batches without using the Odoo cursor from another thread."""

    def __init__(self, folder: Path, apply: bool):
        self.folder = folder
        self.mode = "repair" if apply else "verify"
        self.rule = ""
        self.processed = 0
        self.started = time.monotonic()
        self.active = False
        self.lock = threading.Lock()
        self.stop = threading.Event()
        self.thread = threading.Thread(target=self._heartbeat, daemon=True)
        self.thread.start()

    def _emit(self, state: str) -> None:
        message = json.dumps(
            {
                "mode": self.mode,
                "rule": self.rule,
                "state": state,
                "processed": self.processed,
                "elapsed_seconds": int(time.monotonic() - self.started),
            }
        )
        # A diagnostic write must never decide whether the repair transaction commits.
        try:
            temp = self.folder / (PROGRESS_FILE + ".tmp")
            temp.write_text(message)
            temp.replace(self.folder / PROGRESS_FILE)
        except OSError:
            pass
        try:
            print(PROGRESS_MARKER + message, flush=True)
        except OSError:
            pass

    def _heartbeat(self) -> None:
        while not self.stop.wait(PROGRESS_INTERVAL):
            with self.lock:
                if self.active:
                    self._emit("in_progress")

    def begin(self, name: str) -> None:
        with self.lock:
            self.rule, self.processed, self.started = name, 0, time.monotonic()
            self.active = True
            self._emit("in_progress")

    def advance(self, count: int) -> None:
        with self.lock:
            self.processed += count

    def end_rule(self) -> None:
        with self.lock:
            self.active = False
            self._emit("rule_complete")

    def finish(self, state: str) -> None:
        self.stop.set()
        self.thread.join()
        self._emit(state)


def reconcile(
    env: Any, stream: Any, apply: bool = False, *, progress: RuleProgress | None = None
) -> dict[str, Any]:
    header = json.loads(stream.readline())
    groups = header.get("groups", [])
    if (
        header.get("preservation") != FORMAT
        or header.get("version") != 1
        or not isinstance(groups, list)
        or groups != [name for name in SOURCES if name in groups]
    ):
        raise ValueError("Invalid source preservation evidence.")
    env.cr.execute(
        "SELECT name,latest_version FROM ir_module_module WHERE state='installed'"
    )
    installed = dict(env.cr.fetchall())
    if not (installed.get("base") or "").startswith("20."):
        raise ValueError("Preservation requires an Odoo 20 target.")
    env = env(
        context={
            **env.context,
            "active_test": False,
            "tracking_disable": True,
            "mail_notrack": True,
            "mail_create_nosubscribe": True,
            "lang": "en_US",
        }
    )
    results = {}
    for name in groups:
        result = Check()
        if progress:
            progress.begin(name)
        rows = source_rows(stream, name)
        # Creating company-scoped depreciation models can take seconds per source row.
        batch_size = 16 if name == "asset_models" else 256
        while chunk := list(itertools.islice(rows, batch_size)):
            if SOURCES[name][0] not in installed:
                unavailable(name, chunk, result, "target_module_unavailable")
            else:
                reconcile_batch(env, name, chunk, apply, result)
            env.invalidate_all(flush=apply)
            if progress:
                progress.advance(len(chunk))
        results[name] = result.report()
        if progress:
            progress.end_rule()
    if json.loads(stream.readline()) != {"complete": True} or stream.read(1):
        raise ValueError("Incomplete preservation source.")
    return results


def run_target(env: Any, folder: Path, apply: bool = False) -> dict[str, Any]:
    progress = RuleProgress(folder, apply)
    try:
        with env.registry.cursor() as cr, gzip.open(folder / BASELINE, "rt") as source:
            if not apply:
                cr.execute("SET TRANSACTION READ ONLY")
            cr.execute("SET LOCAL row_security=off")
            result = reconcile(env(cr=cr), source, apply, progress=progress)
            if apply:
                cr.commit()
    except BaseException:
        progress.finish("failed")
        raise
    progress.finish("committed" if apply else "checked")
    # Project assertions can consume the measurements. Acceptance always repeats
    # them on the independent restore using the sealed source baseline.
    temp = folder / "preservation-result.tmp"
    temp.write_text(json.dumps(result))
    temp.replace(folder / "preservation-result.json")
    print(MARKER + json.dumps(result), flush=True)
    return result


if __name__ == "__main__":
    import psycopg2

    db = sys.argv[1]
    with psycopg2.connect(
        dbname=db,
        host=os.environ["HOST"],
        user=os.environ["USER"],
        password=os.environ["PASSWORD"],
    ) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with gzip.GzipFile(
            fileobj=sys.stdout.buffer, mode="wb", mtime=0, compresslevel=1
        ) as stream:
            capture_source(conn, stream, filestore(db))

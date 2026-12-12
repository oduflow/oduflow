"""Private, offline handoff reports derived from the evidence of one upgrade attempt."""

from __future__ import annotations

import hashlib
import json
import logging
import re
import threading
import time
from collections import Counter
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
from pathlib import Path
from typing import Any

from oduflow import upgrades
from oduflow.errors import ConflictError, NotFoundError
from oduflow.fsutil import atomic_write_private_json, atomic_write_private_text
from oduflow.settings import Settings

ASSETS = Path(__file__).parent / "templates/upgrade_report"
LOCALE = "report-locale.json"
FILENAME = "upgrade-report.html"
TERMINAL = {"prepare_failed", "failed", "interrupted", "succeeded"}
BUILTINS = ("en", "ru")
logger = logging.getLogger(__name__)


def _json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}


def language_spec() -> dict[str, Any]:
    """The chat agent can translate these stable keys before any run is detached."""
    return {"built_in": BUILTINS, "messages": _json(ASSETS / "en.json")}


def locale(language: str, messages: dict[str, str] | None = None) -> dict[str, Any]:
    if (
        not isinstance(language, str)
        or not re.fullmatch(r"[a-zA-Z]{2,8}(?:-[a-zA-Z0-9]{1,8})*", language)
        or len(language) > 63
    ):
        raise ValueError("Provide a BCP 47 report language such as ru or pt-BR.")
    if messages is None:
        if language.split("-")[0].lower() not in BUILTINS:
            raise ValueError(
                "Supply the translated messages from configure_upgrade_report for this language."
            )
        return {"language": language}
    keys = language_spec()["messages"]
    if (
        not isinstance(messages, dict)
        or messages.keys() != keys.keys()
        or not all(
            isinstance(value, str) and value.strip() and len(value) <= 4000
            for value in messages.values()
        )
    ):
        raise ValueError(
            "Supply a complete translation with exactly the report message keys and nonempty text."
        )
    return {"language": language, "messages": messages}


def configure(
    path: Path, language: str, messages: dict[str, str] | None = None
) -> dict[str, str]:
    selected = locale(language, messages)
    with upgrades.locked(path):
        atomic_write_private_json(str(path / LOCALE), selected)
    return {"upgrade_id": path.name, "report_language": language}


def project_locale(path: Path) -> dict[str, Any]:
    return _json(path / LOCALE) or {"language": "en"}


def freeze(path: Path, run: Path) -> str:
    selected = project_locale(path)
    atomic_write_private_json(str(run / LOCALE), selected)
    return str(selected["language"])


@dataclass
class Finding:
    key: str
    subject: str
    category: str
    owner: str
    action: str
    proof: str
    count: Any = None
    ids: str = ""
    count_label: str = "total"


def _examples(values: Any) -> str:
    if isinstance(values, dict):
        return " · ".join(
            f"{key} ({_examples(group)})" for key, group in values.items() if group
        )
    if isinstance(values, list):
        return ", ".join(str(item) for item in values if isinstance(item, (str, int)))
    return ""


def _responsibility(subject: str) -> str:
    name = subject.lower().replace(".", "_").lstrip("@")
    if name.startswith(("ir_attachment", "filestore", "documents_", "cloud_")):
        return "files"
    if name.startswith(("hr_", "resource_calendar")):
        return "hr"
    if name.startswith(("account_", "payment_", "res_partner_bank")):
        return "finance"
    if name.startswith(("sale_", "website_", "crm_")):
        return "sales"
    return "owner"


def _logs(file: Path) -> Iterator[tuple[str, dict[str, Any]]]:
    if not file.is_file():
        return
    with file.open(encoding="utf-8", errors="replace") as stream:
        for line in stream:
            marker, _, payload = line.strip().partition(" ")
            if re.fullmatch(r"[a-zA-Z_][\w.]*(?:Error|Exception):", marker):
                yield "error", {"type": marker[:-1]}
                if marker == "AssertionError:" and re.fullmatch(
                    r"OASIS46 preservation review required for \d+ findings before publishing",
                    payload,
                ):
                    yield "phase", {"phase": "business"}
            if marker == "ODUFLOW_UPGRADE_PHASE":
                yield "phase", {"phase": payload}
            if marker in {
                "OASIS46_PRESERVATION_REVIEW",
                "ODUFLOW_UPGRADE_FINDING",
                "ODUFLOW_PRESERVATION_RESULT",
            }:
                try:
                    record = json.loads(payload)
                except ValueError:
                    continue
                if isinstance(record, dict):
                    yield marker, record


def _findings(
    info: dict[str, Any],
    report: dict[str, Any],
    preflight: dict[str, Any],
    log: Path,
    language: str,
    t: dict[str, str],
    runtime_checks: dict[str, Any],
) -> tuple[list[Finding], str, str]:
    findings: list[Finding] = []
    occurrences: Counter[str] = Counter()
    phase = "prepare" if info["state"] == "prepare_failed" else ""
    error = ""

    def add(
        source: str,
        subject: str,
        category: str,
        owner: str,
        action: str,
        proof: str,
        count: Any = None,
        ids: Any = None,
        guidance: dict[str, Any] | None = None,
    ) -> None:
        guidance = guidance or {}
        key = hashlib.sha256(
            json.dumps([source, category, subject], ensure_ascii=False).encode()
        ).hexdigest()[:24]
        occurrences[key] += 1
        if occurrences[key] > 1:
            key = f"{key}-{occurrences[key]}"

        def phrase(key: str, fallback: str) -> str:
            value = guidance.get(key)
            return value if isinstance(value, str) and value.strip() else t[fallback]

        findings.append(
            Finding(
                key,
                subject,
                t[category],
                phrase("owner", "role_" + owner),
                phrase("action", action),
                phrase("proof", proof),
                count,
                _examples(ids),
                {
                    "field": "source_values",
                    "missing_ids": "absent_ids",
                    "lower": "row_difference",
                }.get(category, "total"),
            )
        )

    for marker, item in _logs(log):
        if marker == "ODUFLOW_PRESERVATION_RESULT":
            runtime_checks.update(
                {
                    name: check
                    for name, check in item.items()
                    if isinstance(check, dict)
                    and isinstance(check.get("failures"), dict)
                    and isinstance(check.get("examples", {}), dict)
                    and all(
                        type(n) is int and n > 0 for n in check["failures"].values()
                    )
                }
            )
            continue
        if marker == "error":
            error = item["type"]
            continue
        if marker == "phase":
            if "phase_" + item["phase"] in t:
                phase = item["phase"]
            continue
        subject = item.get("subject") or item.get("field") or item.get("table")
        if not isinstance(subject, str) or not subject:
            continue
        kind = str(item.get("kind", ""))
        category = {
            "archived_field_needs_active_mapping": "field",
            "unresolved_source_ids": "missing_ids",
            "lower_row_count": "lower",
        }.get(kind, "business")
        owner = _responsibility(subject)
        action = {
            "files": "verify_file",
            "finance": "verify_finance",
            "hr": "verify_hr",
        }.get(owner, "verify_mapping")
        if category in {"missing_ids", "lower"}:
            action = "verify_rows"
        guidance = item if item.get("language", "") == language else {}
        translations = item.get("instructions")
        if isinstance(translations, dict):
            translated = translations.get(language) or translations.get(
                language.split("-")[0].lower()
            )
            if isinstance(translated, dict):
                guidance = translated
        add(
            marker + kind,
            subject,
            category,
            owner,
            action,
            "proof_file" if owner == "files" else "proof_mapping",
            item.get("count", item.get("source_nonnull", item.get("rows"))),
            item.get("ids"),
            guidance,
        )
    if info["state"] != "succeeded":
        add(
            "execution",
            info["id"],
            "migration",
            "tech",
            "verify_failure",
            "proof_failure",
        )
    cloud = preflight.get("cloud_attachments", {})
    if cloud.get("count") and report.get("status") != "verified":
        add(
            "preflight",
            "cloud_storage",
            "risk_cloud",
            "files",
            "verify_cloud",
            "proof_cloud",
            cloud["count"],
        )
    for name in report.get("unexplained", ()):
        group = report.get("changes", {}).get(name, {})
        owner = _responsibility(name)
        add(
            "inventory",
            name,
            "group",
            owner,
            "verify_file"
            if owner == "files"
            else "verify_rows"
            if name.endswith("/@row")
            else "verify_mapping",
            "proof_file" if owner == "files" else "proof_mapping",
            group.get("count"),
            group.get("examples"),
        )
    for name in report.get("unexpected_additions", ()):
        add(
            "restore",
            name,
            "restore_mismatch",
            "tech",
            "verify_restore",
            "proof_restore",
        )
    for name, count in report.get("unreadable_attachments", {}).items():
        add("inventory", name, "file", "files", "verify_file", "proof_file", count)
    for section, category, owner, action, proof in (
        ("missing_modules", "module", "tech", "verify_module", "proof_module"),
        ("pending", "pending", "tech", "verify_module", "proof_module"),
        ("foreign_tables", "foreign", "tech", "verify_rows", "proof_mapping"),
        (
            "integration_mismatches",
            "integration",
            "ops",
            "verify_integration",
            "proof_integration",
        ),
    ):
        for name in report.get(section, ()):
            add("acceptance", name, category, owner, action, proof)
    for name, check in report.get("oasis_checks", {}).items():
        if check["status"] in {"needs_review", "diagnostic"}:
            add(
                "rules",
                name,
                "business",
                _responsibility(name),
                "verify_mapping",
                "proof_mapping",
                sum(check.get("failures", {}).values()) or None,
                check.get("examples"),
            )
    for name, check in report.get("preservation_checks", runtime_checks).items():
        owner = {
            "cloud_mirrors": "files",
            "signed_documents": "files",
            "timesheet_billing": "hr",
            "contract_timezone": "hr",
            "leave_carryover": "hr",
            "attendance_hours": "hr",
            "indian_payroll_tds": "hr",
            "work_entries": "hr",
            "payslip_lines": "hr",
            "website_links": "sales",
            "mailing_favourites": "sales",
        }.get(name, "finance")
        for reason, count in check.get("failures", {}).items():
            action = "preserve_" + name
            add(
                "preservation",
                name + " / " + reason,
                "business",
                owner,
                action if action in t else "verify_mapping",
                "proof_file" if owner == "files" else "proof_mapping",
                count,
                check.get("examples", {}).get(reason),
            )
    if report.get("status") == "restore_mismatch":
        add(
            "receipt",
            info["id"],
            "restore_mismatch",
            "tech",
            "verify_restore",
            "proof_restore",
        )
    return findings, phase, error


def _str(value: Any) -> str:
    return escape(str(value), quote=True)


def _finished_at(info: dict[str, Any]) -> str | None:
    timestamp = info.get("finished")
    if not timestamp:
        return None
    try:
        parsed = datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
        if parsed.tzinfo:
            return parsed.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")
    except ValueError:
        pass
    return str(timestamp)


def _table(headers: list[str], rows: Iterator[list[str]] | list[list[str]]) -> str:
    # Headers and cells have already been escaped by the caller.
    head = "".join(f'<th scope="col">{label}</th>' for label in headers)
    body = "".join(
        "<tr>" + "".join(f"<td>{cell}</td>" for cell in row) + "</tr>" for row in rows
    )
    return f'<div class="scroll"><table><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _change_register(report: dict[str, Any], t: dict[str, str]) -> str:
    changes = report.get("changes", {})
    if not changes:
        return ""
    open_groups = set(report.get("unexplained", ()))

    def rows() -> Iterator[list[str]]:
        for name, group in sorted(
            changes.items(), key=lambda pair: (pair[0] not in open_groups, pair[0])
        ):
            review = group.get("review", {})
            evidence = t["needs_fix"] if name in open_groups else t["unknown"]
            if group.get("verified_by"):
                evidence = t["passed"] + " · " + ", ".join(group["verified_by"])
            elif review:
                evidence = (
                    f"{review['reason']} · checks/verify.py:{review['assertion_line']}"
                )
            yield [
                f"<code>{_str(name)}</code>",
                _str(group.get("count", t["unknown"])),
                _str(_examples(group.get("examples"))) or "—",
                _str(evidence),
                f"<code>{_str(group.get('sha256', t['unknown']))}</code>",
            ]

    return (
        f"<details><summary>{_str(t['change_register'])} ({len(changes)})</summary>"
        + _table(
            [
                _str(t[key])
                for key in ("subject", "total", "ids", "evidence", "fingerprint")
            ],
            rows(),
        )
        + "</details>"
    )


def _render(
    path: Path,
    run: Path,
    info: dict[str, Any],
    preflight_file: Path,
    selected: dict[str, Any],
) -> str:
    project = _json(path / "project.json")
    report = _json(run / "acceptance-report.json")
    if report.get("attempt") != run.name:
        report = {}
    receipt = _json(run / "accepted.json")
    accepted = bool(
        info["state"] == "succeeded"
        and info.get("release")
        and report.get("status") == "verified"
        and receipt.get("attempt") == run.name
        and receipt.get("candidate")
        and receipt.get("candidate") == report.get("candidate")
    )
    verified = accepted and receipt == _json(path / "accepted.json")
    status = report.get("status", "")
    status_key = {
        "verified": "verified"
        if verified
        else "recorded_acceptance"
        if accepted
        else "awaiting",
        "needs_review": "needs_review",
        "needs_business_verification": "business_pending",
        "restore_mismatch": "restore_mismatch",
        "oasis_check_failed": "oasis_check_failed",
    }.get(status, "awaiting")
    language = selected["language"]
    t = selected.get("messages") or _json(
        ASSETS / (language.split("-")[0].lower() + ".json")
    )

    def label(key: str) -> str:
        return _str(t[key])

    def value(number: Any) -> str:
        if number is None:
            return label("missing")
        if type(number) is int:
            number = (
                f"{number:,}".replace(
                    ",", " " if language.lower().startswith("ru") else ","
                )
                if language.split("-")[0].lower() in BUILTINS
                else number
            )
        return _str(number)

    preflight = _json(preflight_file)
    runtime_checks: dict[str, Any] = {}
    findings, phase, error = _findings(
        info, report, preflight, run / "execution.log", language, t, runtime_checks
    )
    if not verified:
        findings.append(
            Finding(
                "acceptance",
                report.get("candidate") or info["id"],
                t["acceptance"],
                t["role_tech"],
                t["verify_accept"],
                t["proof_accept"],
            )
        )

    def facts(items: list[tuple[str, str]]) -> str:
        return "".join(f"<div><dt>{label(k)}</dt><dd>{v}</dd></div>" for k, v in items)

    cloud = preflight.get("cloud_attachments", {})
    summary = report.get("business_summary", {})
    compared = report.get("compared")
    comparison_key = {
        ("source", "restored"): "source_restored",
        ("migrated", "restored"): "migrated_restored",
    }.get(tuple(compared or ()), "no_comparison")

    def columns(table: dict[str, Any]) -> str:
        fields = table.get("columns", {})
        if not fields:
            return ""

        def field_cells() -> Iterator[list[str]]:
            for name, change in fields.items():
                schema = change.get("schema")
                suffix = (
                    f" <small>{label('column_' + schema)}</small>"
                    if schema in {"added", "removed"}
                    else ""
                )
                yield [
                    "<code>" + _str(name) + "</code>" + suffix,
                    value(change.get("source_filled")),
                    value(change.get("restored_filled")),
                    value(change.get("changed_rows")),
                ]

        return (
            f"<details><summary>{label('columns')} ({len(fields)})</summary>"
            + _table(
                [
                    label(k)
                    for k in ("column", "filled_before", "filled_after", "changed")
                ],
                field_cells(),
            )
            + "</details>"
        )

    def table_cells(tables: dict[str, Any]) -> Iterator[list[str]]:
        for name, table in sorted(
            tables.items(),
            key=lambda item: (
                not bool(
                    item[1].get("columns")
                    or item[1].get("added_rows")
                    or item[1].get("removed_rows")
                    or item[1].get("changed_rows")
                ),
                item[0],
            ),
        ):
            presence = ""
            if table.get("source_present") is False:
                presence = f" <small>{label('column_added')}</small>"
            elif table.get("restored_present") is False:
                presence = f" <small>{label('column_removed')}</small>"
            yield [
                "<code>"
                + _str(name)
                + "</code>"
                + presence
                + (
                    " <small><code>" + _str(table["migration_hook"]) + "</code></small>"
                    if table.get("migration_hook")
                    else ""
                )
                + columns(table),
                *[
                    value(table.get(k))
                    for k in (
                        "source_rows",
                        "restored_rows",
                        "removed_rows",
                        "added_rows",
                        "changed_rows",
                    )
                ],
            ]

    def render_tables(tables: dict[str, Any]) -> str:
        return _table(
            [
                label(k)
                for k in (
                    "table",
                    "rows_before",
                    "rows_after",
                    "removed",
                    "added",
                    "changed",
                )
            ],
            table_cells(tables),
        )

    tables_html = (
        render_tables(report["business_tables"]) if "business_tables" in report else ""
    )
    if report.get("evidence_tables"):
        evidence = report["evidence_summary"]
        title = _str(t.get("evidence_tables", t["evidence"]))
        tables_html += (
            f"<details><summary>{title} ({value(evidence['tables'])}) · "
            f"{label('added')} {value(evidence['added_rows'])}</summary>"
            + render_tables(report["evidence_tables"])
            + "</details>"
        )
    checks = report.get("oasis_checks")

    def check_cells() -> Iterator[list[str]]:
        for name, check in (checks or {}).items():
            state = check.get("status")
            yield [
                "<code>" + _str(name) + "</code>",
                label(
                    state
                    if state
                    in {
                        "passed",
                        "needs_review",
                        "diagnostic",
                        "no_data",
                        "not_applicable",
                    }
                    else "unknown"
                ),
                _str(
                    check.get("target_model", "")
                    + " · "
                    + ", ".join(check.get("target_paths", ()))
                ),
                value(check.get("source_filled")),
                value(check.get("checked")),
                value(check.get("matched")),
                _str(
                    ", ".join(
                        f"{key} ({n})" for key, n in check.get("failures", {}).items()
                    )
                )
                or "—",
                _str(_examples(check.get("examples"))) or "—",
            ]

    rules = (
        _table(
            [
                label(k)
                for k in (
                    "subject",
                    "results",
                    "target_paths",
                    "source_values",
                    "checked",
                    "matched",
                    "reasons",
                    "ids",
                )
            ],
            check_cells(),
        )
        if checks is not None
        else f"<p>{label('missing')}</p>"
    )
    preservation = report.get("preservation_checks", runtime_checks)
    if preservation:
        title = (
            "preservation_restore"
            if "preservation_checks" in report
            else "preservation_copy"
        )
        records = (
            [
                "<code>" + _str(name) + "</code>",
                value(check.get("checked")),
                value(check.get("matched")),
                value(runtime_checks.get(name, {}).get("repaired")),
                _str(_examples(check.get("examples", {}))) or "—",
            ]
            for name, check in preservation.items()
        )
        rules += (
            "<h3>"
            + _str(t.get(title, t["checks"]))
            + "</h3>"
            + _table(
                [
                    label("subject"),
                    label("checked"),
                    label("matched"),
                    _str(t.get("repaired", t["changed"])),
                    label("ids"),
                ],
                records,
            )
        )

    def card(f: Finding) -> str:
        details = []
        if f.count is not None:
            details.append((f.count_label, value(f.count)))
        if f.ids:
            details.append(("ids", _str(f.ids)))
        return (
            f'<article class="finding" data-key="{f.key}" data-owner="{_str(f.owner)}"><div class="finding-head"><div>'
            f'<span class="category">{_str(f.category)}</span><h3><bdi>{_str(f.subject)}</bdi></h3></div>'
            f'<span class="owner">{_str(f.owner)}</span></div><dl class="facts">{facts(details)}</dl>'
            f'<details class="instructions"><summary>{label("action")}</summary><p>{_str(f.action)}</p>'
            f"<p><strong>{label('proof')}</strong> · {_str(f.proof)}</p></details>"
            f'<button type="button" class="edit">{label("edit")}</button><div class="annotation"></div></article>'
        )

    meta = [
        ("project", _str(project.get("template") or path.name)),
        ("attempt", _str(run.name)),
        ("mode", label("release" if info.get("release") else "rehearsal")),
        ("finished", value(_finished_at(info))),
    ]
    if info.get("commit"):
        meta.append(("commit", _str(info["commit"])))
    if info.get("image"):
        meta.append(("image", _str(info["image"])))
    metrics = [
        ("business_count", value(summary.get("tables"))),
        ("rows_before", value(summary.get("source_rows"))),
        ("rows_after", value(summary.get("restored_rows"))),
        (
            "open_count",
            value(len(report["unexplained"]) if "unexplained" in report else None),
        ),
    ]
    coverage = preflight.get("coverage")
    has_phase = phase and "phase_" + phase in t
    run_facts = [
        ("phase", label("phase_" + phase) if has_phase else label("unknown")),
        ("exit", value(info.get("exit_code"))),
        (
            "assessment",
            label(coverage if coverage in {"complete", "incomplete"} else "unknown"),
        ),
        (
            "count_issues",
            value(len(preflight["issues"]) if "issues" in preflight else None),
        ),
        ("cloud", value(cloud.get("count"))),
        ("bytes", value(cloud.get("declared_bytes"))),
    ]
    if info["state"] in {"failed", "prepare_failed"} and (
        error or info.get("error_type")
    ):
        run_facts.append(("error_type", _str(error or info["error_type"])))
    version = (
        f"Odoo {_str(project.get('source', '?'))} → {_str(project.get('target', '?'))}"
    )
    data = {
        "language": _str(language),
        "direction": "rtl"
        if re.search(r"^(ar|he|fa|ur|yi|ps)(-|$)|-(arab|hebr)(-|$)", language, re.I)
        else "ltr",
        "version": version,
        "meta": facts(meta),
        "metrics": facts(metrics),
        "run_facts": facts(run_facts),
        "gate": label("verified" if verified else "not_accepted"),
        "tone": "pass" if verified else "hold",
        "state": label("state_" + info["state"]),
        "status": label(status_key),
        "comparison": label(comparison_key),
        "receipt": f"<p>{_str(receipt['candidate'])} · {label('current_candidate')}</p>"
        if verified
        else "",
        "rules": rules,
        "tables_html": tables_html,
        "change_register": _change_register(report, t),
        "cards": "".join(map(card, findings)) or f"<p>{label('no_findings')}</p>",
        "options": "".join(
            f"<option>{_str(owner)}</option>"
            for owner in sorted({f.owner for f in findings})
        ),
        "steps": "".join(
            f"<li><h3>{label(f'step{i}')}</h3><p>{label(f'do{i}')}</p></li>"
            for i in range(1, 7)
        ),
        "identity": _str(path.name + "-" + run.name),
        "count": str(len(findings)),
        "breakdown": "".join(
            f"<li><span>{_str(category)}</span> <b>{value(count)}</b></li>"
            for category, count in Counter(
                item.category for item in findings
            ).most_common()
        ),
    }
    template = (ASSETS / "report.html").read_text(encoding="utf-8")
    return re.sub(
        r"\{\{(t:)?(\w+)\}\}", lambda m: label(m[2]) if m[1] else data[m[2]], template
    )


def _stamp(file: Path) -> tuple[int, int, int] | None:
    try:
        stat = file.stat()
        return stat.st_ino, stat.st_mtime_ns, stat.st_size
    except FileNotFoundError:
        return None


def ensure(path: Path, rid: str) -> Path:
    run = path / "runs" / upgrades.identifier(rid)
    meta = run / "attempt.json"
    if not meta.is_file():
        raise NotFoundError(f"Unknown attempt {rid}")
    out = run / FILENAME
    with upgrades.locked(run):
        info = _json(meta)
        if info.get("state") not in TERMINAL:
            raise ConflictError(
                "The HTML report is available after this attempt finishes."
            )
        preflight = run / "inputs" / upgrades.PREFLIGHT
        revision = info.get("assessment", "")
        if not preflight.is_file() and re.fullmatch(r"[a-f0-9]{64}", revision or ""):
            preflight = path / "revisions" / revision
        loc = run / LOCALE if (run / LOCALE).is_file() else path / LOCALE
        inputs = [
            meta,
            path / "project.json",
            loc,
            preflight,
            run / "execution.log",
            run / "acceptance-report.json",
            run / "accepted.json",
            path / "accepted.json",
            Path(__file__),
            ASSETS / "report.html",
            *(ASSETS / (lang + ".json") for lang in BUILTINS),
        ]
        fingerprint = hashlib.sha256(
            repr([_stamp(file) for file in inputs]).encode()
        ).hexdigest()
        header = f"<!doctype html><!-- {fingerprint} -->\n"
        if out.is_file():
            with out.open("rb") as stream:
                if stream.readline(100) == header.encode():
                    return out
        result = _render(path, run, info, preflight, _json(loc) or {"language": "en"})
        atomic_write_private_text(str(out), header + result)
    return out


def refresh(path: Path, rid: str) -> None:
    # Reporting is retryable; it must never replace a migration or acceptance outcome.
    try:
        ensure(path, rid)
    except Exception:
        logger.exception("Could not write upgrade report %s/%s", path.name, rid)


def sweep(settings: Settings) -> None:
    from oduflow import upgrade_runs

    for team in settings.teams.values():
        for meta in Path(team.data_dir, "upgrades").glob("*/runs/*/attempt.json"):
            run, project = meta.parent, meta.parents[2]
            try:
                state = _json(meta).get("state")
                if state in {"preparing", "running", "launching"}:
                    state = upgrade_runs.inspect(project, run.name)["state"]
                if state in TERMINAL:
                    ensure(project, run.name)
            except Exception:
                logger.exception(
                    "Could not reconcile upgrade report %s/%s", project.name, run.name
                )


def start_monitor(settings: Callable[[], Settings]) -> None:
    def watch() -> None:
        while True:
            try:
                sweep(settings())
            except Exception:
                logger.exception("Upgrade report scan failed")
            time.sleep(30)

    threading.Thread(target=watch, name="upgrade-reports", daemon=True).start()

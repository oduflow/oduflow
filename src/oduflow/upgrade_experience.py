"""Validate project-local evidence and deliver a frozen upgrade report revision."""

from __future__ import annotations

import hashlib
import json
import re
import time
import uuid
from pathlib import Path
from typing import Any

from oduflow import public_issue, upgrades
from oduflow.agent_feedback import scrub
from oduflow.fsutil import atomic_write_private_json, atomic_write_private_text

REPORT = "decisions/upgrade-experience.json"
_ENDPOINT = "https://oduflow.dev/upgrade-experience"
_OUTCOMES = ("succeeded", "failed", "interrupted")
_ACCEPTANCE = (
    "needs_review",
    "needs_business_verification",
    "restore_mismatch",
    "oasis_check_failed",
    "verified",
)
_PHASES = ("preflight", "pre", "load", "post", "end", "verification", "restore")
_KINDS = ("guide", "mapping", "preflight_rule", "regression_test")
_TEXT = ("known_before", "finding", "applies_when", "limits")


def _fields(value: Any, *keys: str) -> dict[str, Any]:
    if not isinstance(value, dict) or set(value) != set(keys):
        raise ValueError(f"Expected exactly these fields: {', '.join(keys)}.")
    return value


def _attempt(path: Path, attempt_id: Any) -> dict[str, Any]:
    if not isinstance(attempt_id, str):
        raise ValueError("Expected an attempt ID.")
    meta = path / "runs" / upgrades.identifier(attempt_id) / "attempt.json"
    if not meta.is_file():
        raise ValueError("Evidence must reference an attempt in this project.")
    info: dict[str, Any] = json.loads(meta.read_text())
    if info["state"] not in _OUTCOMES:
        raise ValueError("Evidence must reference a finished attempt.")
    return info


def _check_refs(
    path: Path, refs: Any, level: str, primary: str, acceptance_sha: str
) -> None:
    if not isinstance(refs, list) or not 1 <= len(refs) <= 20:
        raise ValueError("Evidence needs between one and twenty local references.")
    attempts = set()
    for ref in refs:
        _fields(ref, "attempt_id", "artifact")
        rid, name = ref["attempt_id"], ref["artifact"]
        info = _attempt(path, rid)
        run = path / "runs" / rid
        if (
            not isinstance(name, str)
            or not name
            or Path(name).is_absolute()
            or ".." in Path(name).parts
        ):
            raise ValueError("Invalid evidence artifact path.")
        if name == "acceptance-report.json":
            # The primary snapshot's checksum is checked once before reading observations.
            if rid != primary or not acceptance_sha:
                raise ValueError(
                    "An acceptance reference needs a frozen comparison for the primary attempt."
                )
        elif name == "execution.log":
            file = run / name
            if file.resolve() != file or not file.is_file() or not file.stat().st_size:
                raise ValueError("The archived execution log is missing or empty.")
        else:
            file = run / "inputs" / name
            digest = info.get("inputs", {}).get(name)
            if (
                not digest
                or file.resolve() != file
                or not file.is_file()
                or hashlib.sha256(file.read_bytes()).hexdigest() != digest
            ):
                raise ValueError("Frozen evidence is missing or its checksum differs.")
        attempts.add(rid)
    if primary not in attempts:
        raise ValueError("Each observation must cite its primary attempt.")
    if level == "replayed" and len(attempts) < 2:
        raise ValueError("Replayed evidence must cite two distinct attempts.")


def _text(value: Any, names: tuple[str, ...]) -> str:
    if not isinstance(value, str) or not value.strip() or len(value) > 1200:
        raise ValueError("Observation text must contain 1 to 1200 characters.")
    cleaned = scrub(value, names)
    if len(cleaned) > 1200:
        raise ValueError("Redacted observation text exceeds 1200 characters.")
    return cleaned


def _document(content: str) -> dict[str, Any]:
    doc = json.loads(content)
    if (
        not isinstance(doc, dict)
        or type(doc.get("schema_version")) is not int
        or doc["schema_version"] not in (1, 2)
    ):
        raise ValueError("Expected local upgrade experience schema version 1 or 2.")
    keys = ("outcomes",) if doc["schema_version"] == 2 else ()
    return _fields(doc, "schema_version", "attempt_id", "observations", *keys)


def _comparison(raw: bytes, rid: str) -> dict[str, Any]:
    report = json.loads(raw)
    if (
        not isinstance(report, dict)
        or report.get("attempt") != rid
        or report.get("status") not in _ACCEPTANCE
    ):
        raise ValueError(
            "The acceptance comparison must identify this attempt and a recognized verdict."
        )
    return report


def _freeze_outcomes(path: Path, rid: str) -> dict[str, str]:
    attempt = _attempt(path, rid)
    run = path / "runs" / rid
    with upgrades.locked(path):
        try:
            raw = (run / "acceptance-report.json").read_bytes()
        except FileNotFoundError:
            return {
                "migration": attempt["state"],
                "acceptance": "not_recorded",
                "acceptance_sha256": "",
            }
        comparison = _comparison(raw, rid)
        status = comparison["status"]
        if status == "verified":
            receipt = run / "accepted.json"
            proof = json.loads(receipt.read_text()) if receipt.is_file() else {}
            candidate = comparison.get("candidate")
            if (
                attempt["state"] != "succeeded"
                or not attempt.get("release")
                or not candidate
                or proof.get("attempt") != rid
                or proof.get("candidate") != candidate
            ):
                raise ValueError(
                    "Verified acceptance requires a matching archived receipt."
                )
        digest = hashlib.sha256(raw).hexdigest()
        evidence = run / "experience-evidence" / digest
        evidence.parent.mkdir(mode=0o700, exist_ok=True)
        if not evidence.exists():
            atomic_write_private_text(str(evidence), raw.decode("utf-8"))
    return {
        "migration": attempt["state"],
        "acceptance": status,
        "acceptance_sha256": digest,
    }


def build(
    path: Path, content: str, version: str, names: tuple[str, ...]
) -> dict[str, Any]:
    """Project evidence is checked locally. Only explicitly selected fields go on the wire."""
    report = _document(content)
    path = path.resolve()
    rid = report["attempt_id"]
    attempt = _attempt(path, rid)
    acceptance_sha = ""
    if report["schema_version"] == 2:
        outcomes = _fields(
            report["outcomes"], "migration", "acceptance", "acceptance_sha256"
        )
        acceptance_sha = outcomes["acceptance_sha256"]
        if (
            not isinstance(acceptance_sha, str)
            or outcomes["migration"] != attempt["state"]
        ):
            raise ValueError("Invalid frozen upgrade outcomes.")
        status = "not_recorded"
        if acceptance_sha:
            if not re.fullmatch(r"[a-f0-9]{64}", acceptance_sha):
                raise ValueError("Invalid acceptance evidence checksum.")
            raw = (
                path / "runs" / rid / "experience-evidence" / acceptance_sha
            ).read_bytes()
            if hashlib.sha256(raw).hexdigest() != acceptance_sha:
                raise ValueError("Acceptance evidence checksum differs.")
            status = _comparison(raw, rid)["status"]
        if outcomes["acceptance"] != status:
            raise ValueError("The saved acceptance verdict differs from its evidence.")
    project = json.loads((path / "project.json").read_text())
    src, dst = project["source"], project["target"]
    if (
        type(src) is not int
        or type(dst) is not int
        or not 1 <= src < dst <= 99
        or not 1 <= len(version) <= 40
    ):
        raise ValueError("Invalid report version metadata.")
    observations = report["observations"]
    if not isinstance(observations, list) or len(observations) > 20:
        raise ValueError("Expected up to twenty observations.")
    names += (project["id"], project["template"])
    # Both sides of the preflight checkout scan cover team repositories.
    preflight = path / "work/checks/preflight.json"
    public_modules: set[str] = set()
    private_modules: set[str] = set()
    if observations and preflight.is_file():
        try:
            inventory = json.loads(preflight.read_text())
            scans = inventory["checkouts"]
            for scan in scans.values():
                private_modules.update(scan["modules"])
            # An installed module available under its original name outside
            # the scanned repositories came from the stock Odoo image.
            for name, item in inventory["installed"].items():
                if (
                    item["available"]
                    and item["target"] == name
                    and name not in private_modules
                ):
                    public_modules.add(name)
                else:
                    private_modules.add(name)
        except (ValueError, KeyError, TypeError, AttributeError):
            raise ValueError(
                "Cannot determine private module names from the preflight report."
            ) from None
    private_modules.update(
        item["module"]
        for item in observations
        if isinstance(item, dict)
        and isinstance(item.get("module"), str)
        and item["module"] != "custom"
        and item["module"] not in public_modules
    )
    names += tuple(private_modules)
    for folder in (path / "runs").iterdir():
        names += (folder.name, "upg-" + folder.name)
    public = []
    for obs in observations:
        _fields(obs, "module", "phase", *_TEXT, "evidence", "proposal")
        module = obs["module"]
        if not isinstance(module, str) or not re.fullmatch(
            r"[a-z][a-z0-9_]{0,79}", module
        ):
            raise ValueError("Use a public module name or custom.")
        if obs["phase"] not in _PHASES:
            raise ValueError("Invalid observation phase.")
        ev = _fields(obs["evidence"], "level", "check", "refs")
        if ev["level"] not in ("observed", "verified", "replayed"):
            raise ValueError("Invalid evidence level.")
        _check_refs(path, ev["refs"], ev["level"], rid, acceptance_sha)
        proposal = _fields(obs["proposal"], "kind", "change")
        if proposal["kind"] not in _KINDS:
            raise ValueError("Invalid proposal kind.")
        public.append(
            {
                "module": module
                if module in public_modules and module not in names
                else "custom",
                "phase": obs["phase"],
                **{key: _text(obs[key], names) for key in _TEXT},
                "evidence": {"level": ev["level"], "check": _text(ev["check"], names)},
                "proposal": {
                    "kind": proposal["kind"],
                    "change": _text(proposal["change"], names),
                },
            }
        )
    payload = dict(
        schema_version=1,
        oduflow_version=version,
        source_major=src,
        target_major=dst,
        outcome=attempt["state"],
        observations=public,
    )
    _body(payload)
    return payload


def _body(payload: dict[str, Any]) -> str:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":"))
    if len(body.encode()) > 65536:
        raise ValueError("The public report exceeds 64 KiB.")
    return body


def save(
    path: Path, content: str, revision: str, version: str, names: tuple[str, ...]
) -> dict[str, Any]:
    if len(content.encode()) > 1_000_000:
        raise ValueError("Upgrade artifact exceeds 1 MB.")
    doc = _document(content)
    # Re-saving a previously read revision takes fresh measurements as well.
    outcomes = _freeze_outcomes(path, doc["attempt_id"])
    doc.update(schema_version=2, outcomes=outcomes)
    content = json.dumps(doc, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    payload = build(path, content, version, names)
    upgrades.artifact(path, REPORT, content=content, revision=revision)
    return {
        "artifact": REPORT,
        "revision": hashlib.sha256(content.encode()).hexdigest(),
        "observations": len(payload["observations"]),
        "outcome": payload["outcome"],
        "acceptance_status": outcomes["acceptance"],
    }


def _post(body: str, key: str) -> dict[str, Any]:
    version = json.loads(body)["oduflow_version"]
    return public_issue.post(_ENDPOINT, body, key, version)


def submit(
    path: Path, revision: str, version: str, names: tuple[str, ...]
) -> dict[str, Any]:
    if not re.fullmatch(r"[a-f0-9]{64}", revision):
        raise ValueError("Supply the saved report SHA-256.")
    # Verify both the name binding in the journal and the immutable bytes.
    content = upgrades.artifact(path, REPORT, revision=revision)
    if hashlib.sha256(content.encode()).hexdigest() != revision:
        raise ValueError("Report revision checksum differs.")
    delivery = path / "delivery" / revision
    delivery.mkdir(parents=True, mode=0o700, exist_ok=True)
    state = delivery / "submission.json"
    # Separate revisions and ordinary project operations can proceed during I/O.
    with upgrades.locked(delivery):
        if state.is_file():
            frozen = json.loads(state.read_text())
            result = frozen.get("result", {})
            # "queued" is not final: the same bytes and key fetch the link.
            # "received" is the receipt of clients older than issue links.
            # A 403 (edge block, rotated transport token) is not about the
            # report itself, so the same revision may be sent again.
            final = result.get("status") in ("published", "received") or (
                result.get("status") == "rejected" and result.get("http_status") != 403
            )
            if final or result.get("retry_at", 0) > time.time():
                return {"revision": revision, **result}
        else:
            payload = build(path, content, version, names)
            if not payload["observations"]:
                return {"revision": revision, "status": "no_observations"}
            frozen = {"body": _body(payload), "key": str(uuid.uuid4())}
            atomic_write_private_json(str(state), frozen)
        result = _post(frozen["body"], frozen["key"])
        upgrades.record(path, "experience_delivery", revision=revision, **result)
        frozen["result"] = result
        atomic_write_private_json(str(state), frozen)
        return {"revision": revision, **result}

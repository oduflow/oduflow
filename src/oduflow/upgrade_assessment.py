"""Assess a template and compare source and target addon revisions without allocating a slot."""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
import tempfile
from collections import Counter
from pathlib import Path
from typing import Any

import docker
from oduflow import (
    extra_addons,
    git_ops,
    upgrade_data,
    upgrade_scan,
    upgrade_target_data,
    upgrades,
)
from oduflow.docker_ops import env_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import FlowError
from oduflow.locking import LockManager, template_lock_key
from oduflow.naming import get_template_db_name, get_template_owner_role
from oduflow.settings import Settings, TeamSettings


def checkout_scan(
    team: TeamSettings,
    metadata: dict[str, Any],
    remote: str,
    branch: str,
    extras: dict[str, str],
    target: int,
    commit: str = "",
) -> dict[str, Any]:
    extra_addons.validate_branch_name(branch)
    git_ops.validate_repo_url(remote)
    with tempfile.TemporaryDirectory(dir=team.data_dir) as temporary:
        root = Path(temporary) / "repo"
        env_ops._clone_repo(
            remote,
            branch,
            str(root),
            team,
            git_user=metadata.get("git_user", ""),
            depth=0 if commit else 1,
        )
        if commit:
            if not re.fullmatch(r"[a-fA-F0-9]{40,64}", commit):
                raise ValueError("Invalid source revision in template")
            subprocess.run(
                ["git", "-C", str(root), "checkout", "--detach", commit],
                check=True,
                capture_output=True,
                timeout=60,
            )
        roots = {"main": root}
        revisions = {"main": git_ops.rev_parse(str(root))}
        for name, ref in extras.items():
            extra_addons.validate_extra_repo_name(name)
            extra_addons.validate_branch_name(ref)
            checkout = extra_addons.ensure_shared_checkout(team, name, ref)
            roots["extra/" + name] = Path(checkout["path"])
            revisions["extra/" + name] = checkout["revision"]
        return {
            **upgrade_scan.scan(roots, target),
            "branch": branch,
            "revisions": revisions,
        }


def template_query(
    settings: Settings, team: TeamSettings, template: str, sql: str
) -> Any:
    # Only fixed application SQL reaches this template-owner session.
    query = "BEGIN READ ONLY; SELECT to_json(r.v) FROM (" + sql + ") r(v); ROLLBACK"
    output = system_ops._exec_sql(
        get_client(),
        settings,
        query,
        db=get_template_db_name(template, team.team_id),
        user=get_template_owner_role(team.team_id),
    )
    # psql 15+ prints every statement's result (BEGIN, the row, ROLLBACK);
    # older psql prints only the last one, so the row may be missing. Raise
    # ValueError then, which callers report as incomplete coverage.
    rows = [
        line
        for line in output.splitlines()
        if line.strip() and line.strip() not in ("BEGIN", "ROLLBACK")
    ]
    if not rows:
        raise ValueError(
            "The template query returned no result row (psql 15+ required)"
        )
    return json.loads(rows[-1])


def assessment(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    branch: str,
    repo_url: str,
    extras: dict[str, str],
    create_tasks: bool,
) -> dict[str, Any]:
    project = json.loads((path / "project.json").read_text())
    target = project["target"]
    metadata = json.loads(
        Path(team.get_template_metadata_path(project["template"])).read_text()
    )

    def query(sql: str) -> Any:
        return template_query(settings, team, project["template"], sql)

    installed = query(upgrade_data.MODULES)
    if not installed.get("base", "").startswith(str(project["source"]) + "."):
        raise ValueError("The template source version has changed")
    before = (
        upgrade_data.snapshot(query, installed)
        if (project["source"], target) == (19, 20)
        else {}
    )
    issues: list[str] = []
    scans: dict[str, Any] = {}
    raw_extras = metadata.get("extra_addons") or {}
    source_extras = system_ops._normalize_extra_addons(raw_extras)
    if raw_extras and not source_extras:
        issues.append("Template has extra addons without source branch provenance")
    for side, ref, side_extras in (
        ("source", metadata.get("source_branch", ""), source_extras),
        ("target", branch, extras),
    ):
        empty: dict[str, Any] = {
            "branch": ref,
            "modules": {},
            "issues": [],
            "revisions": {},
        }
        try:
            if not ref:
                raise ValueError("missing branch")
            scans[side] = checkout_scan(
                team,
                metadata,
                (repo_url if side == "target" else "") or metadata.get("repo_url", ""),
                ref,
                side_extras,
                target,
                metadata.get("source_commit", "") if side == "source" else "",
            )
        except (ValueError, FlowError, subprocess.SubprocessError, OSError) as exc:
            scans[side] = empty
            issues.append(f"{side}: checkout unavailable ({type(exc).__name__})")
        issues.extend(f"{side}: {issue}" for issue in scans[side]["issues"])
    if missing_repos := source_extras.keys() - extras.keys():
        issues.append(
            "Missing target extra addon branches: " + ", ".join(sorted(missing_repos))
        )
    # Enumerate stock manifests in the actual target image without starting the ORM.
    image = f"odoo:{target}.0"
    client = get_client()
    image_id = ""
    stock: set[str] = set()
    try:
        try:
            image_id = client.images.get(image).id
        except docker.errors.ImageNotFound:
            image_id = client.images.pull(image).id
        names = client.containers.run(
            image_id,
            [
                "-c",
                "import odoo.addons,json,pathlib;print(json.dumps(sorted({p.parent.name "
                "for root in odoo.addons.__path__ for p in pathlib.Path(root).glob('*/__manifest__.py')})))",
            ],
            entrypoint="python3",
            network_disabled=True,
            read_only=True,
            remove=True,
        )
        stock = set(json.loads(names))
    except docker.errors.DockerException as exc:
        issues.append(f"Target image inventory unavailable ({type(exc).__name__})")
    if "base" not in stock:
        issues.append("Target image has no verified base manifest")
    catalog = upgrades.GUIDES / "mappings" / f"{project['source']}-to-{target}.json"
    mappings = json.loads(catalog.read_text()) if catalog.exists() else {}
    receivers = {
        **mappings.get("renamed_modules", {}),
        **mappings.get("merged_modules", {}),
    }
    target_code = scans["target"]["modules"]

    def available(name: str) -> bool:
        if name in target_code:
            return bool(target_code[name]["installable"])
        return name in stock

    inventory = {
        name: {
            "version": version,
            "target": name if available(name) else receivers.get(name, name),
            "available": available(name) or available(receivers.get(name, name)),
        }
        for name, version in sorted(installed.items())
    }
    topics = set()
    for name, item in inventory.items():
        if not item["available"]:
            issues.append(f"{name}: installed module missing from target")
            topics.add(f"Locate target code or receiver for {name}")
    conflicts: dict[str, Any] = {}
    if image_id:
        try:
            conflicts = data_conflicts(
                client,
                image_id,
                {i["target"] for i in inventory.values()} & stock,
                query,
                mappings,
            )
        except (
            docker.errors.DockerException,
            FlowError,
            ValueError,
            KeyError,
            TypeError,
        ) as exc:
            issues.append(f"Target data comparison unavailable ({type(exc).__name__})")
        else:
            issues.extend(conflicts.pop("issues"))
            topics |= upgrade_target_data.task_topics(conflicts)
    catalog_rules = {r["id"]: r for r in upgrade_scan.CATALOG["rules"]}
    # For modules still awaiting a target checkout, use the source findings to plan the port.
    pending = {
        name: mod
        for name, mod in scans["source"]["modules"].items()
        if name not in target_code and not inventory.get(name, {}).get("available")
    }
    for name, module in (pending | target_code).items():
        for finding in module["findings"]:
            if finding["severity"] == "cleanup":
                continue
            rule = finding["rule"]
            topic = "V20-IR-ACCESS" if rule == "V20-IR-ACCESS-CSV" else rule
            topics.add(f"Port {name} ({topic})")
    if issues:
        topics.add("Resolve incomplete upgrade scan coverage")
    if before:
        if (
            before["base"]["states"]
            and before["base"]["new"] not in before["base"]["states"]
        ):
            topics.add("Map Odisha external ID and preserve its state ID")
        if before.get("resource", {}).get("invalid"):
            topics.add("Reconcile work intervals and validate the duration constraint")
        if before.get("payment"):
            topics.add("Verify disabled payment providers after migration")
    rule_ids = {
        f["rule"]
        for s in scans.values()
        for m in s["modules"].values()
        for f in m["findings"]
    }
    counts = {
        side: Counter(
            (name, f["rule"])
            for name, m in value["modules"].items()
            for f in m["findings"]
        )
        for side, value in scans.items()
    }
    comparison = [
        {
            "module": name,
            "rule": rule,
            "source": counts["source"][name, rule],
            "target": counts["target"][name, rule],
        }
        for name, rule in sorted(counts["source"].keys() | counts["target"].keys())
    ]
    checkouts, details = _split_findings(scans)
    report = dict(
        comparison=comparison,
        source=project["source"],
        target=target,
        template=project["template"],
        image_id=image_id,
        catalog_revision=upgrade_scan.CATALOG["revision"],
        rules={k: catalog_rules[k] for k in sorted(rule_ids)},
        coverage="incomplete" if issues else "complete",
        issues=issues,
        installed=inventory,
        checkouts=checkouts,
        source_data=before,
        data_conflicts=conflicts,
        task_topics=sorted(topics),
    )
    filename = upgrades.PREFLIGHT
    digest = upgrades.save_preflight(path, report, details)
    ids = upgrades.assessment_tasks(path, sorted(topics)) if create_tasks else {}
    return {
        "artifact": filename,
        "revision": digest,
        "coverage": report["coverage"],
        "issues": issues,
        "installed": len(inventory),
        "data_conflicts": {kind: len(items) for kind, items in conflicts.items()},
        "findings": {
            side: sum(len(m["findings"]) for m in scan["modules"].values())
            for side, scan in scans.items()
        },
        "task_topics": sorted(topics),
        "tasks": ids,
    }


def data_conflicts(
    client: Any,
    image_id: str,
    modules: set[str],
    query: Any,
    mappings: dict[str, Any],
) -> dict[str, Any]:
    """Compare the stock data of the target image with the source template.

    The inventory runs in the target image like the manifest listing: no
    network, read-only, nothing imported from an addon. Only the stock modules
    that the installed set will load are read.
    """
    output = client.containers.run(
        image_id,
        ["-c", TARGET_DATA_SCRIPT, *sorted(modules)],
        entrypoint="python3",
        network_disabled=True,
        read_only=True,
        remove=True,
    )
    target = json.loads(output)
    result = upgrade_target_data.compare(
        target, upgrade_target_data.source_data(query), mappings
    )
    result["issues"] = [f"target data: {issue}" for issue in target["issues"]]
    return result


TARGET_DATA_SCRIPT = Path(upgrade_target_data.__file__).read_text()


def _detail_name(side: str, module: str) -> str:
    """File for one module's findings; odd directory names get a stable hash."""
    stem = module
    if not re.fullmatch(r"[A-Za-z0-9_][\w.-]{0,99}", module):
        stem = "_" + hashlib.sha256(module.encode()).hexdigest()[:16]
    return f"{upgrades.PREFLIGHT_DETAILS}/{side}/{stem}.json"


def _split_findings(
    scans: dict[str, Any],
) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
    """Keep per-module counts in the summary and move findings to detail files.

    The summary stays small enough for an agent to read whole whatever the
    codebase size; the agent opens the detail file of a module it works on.
    """
    checkouts: dict[str, Any] = {}
    details: dict[str, list[dict[str, Any]]] = {}
    for side, scan in scans.items():
        modules: dict[str, Any] = {}
        for name, module in scan["modules"].items():
            findings = module["findings"]
            entry = {k: v for k, v in module.items() if k != "findings"}
            entry["findings"] = len(findings)
            entry["rules"] = dict(sorted(Counter(f["rule"] for f in findings).items()))
            if findings:
                detail = _detail_name(side, name)
                details[detail] = findings
                entry["detail"] = detail
                entry["detail_sha256"] = hashlib.sha256(
                    upgrades.preflight_json(findings).encode()
                ).hexdigest()
            modules[name] = entry
        checkouts[side] = {
            **{k: v for k, v in scan.items() if k != "modules"},
            "modules": modules,
        }
    return checkouts, details


def run_assessment(
    settings: Settings,
    team: TeamSettings,
    locks: LockManager,
    path: Path,
    branch: str,
    repo_url: str,
    extras: dict[str, str],
    create_tasks: bool,
) -> dict[str, Any]:
    from oduflow.server import _check_unsanitized_production_copy

    project = json.loads((path / "project.json").read_text())
    template = project["template"]
    branch, repo_url, extras = upgrades.target_code(path, branch, repo_url, extras)
    with locks.env_lock(
        template_lock_key(team.team_id, template),
        team.team_id,
        operation="assess_upgrade",
    ):
        metadata = json.loads(
            Path(team.get_template_metadata_path(template)).read_text()
        )
        if metadata.get("source_production"):
            _check_unsanitized_production_copy(
                team, metadata["source_production"], template
            )
        return assessment(settings, team, path, branch, repo_url, extras, create_tasks)


def create_project(
    settings: Settings,
    team: TeamSettings,
    locks: LockManager,
    template: str,
    target: int,
    branch: str = "",
    repo_url: str = "",
    extras: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Reject a bad branch or repository before a project exists for it.
    if branch:
        extra_addons.validate_branch_name(branch)
    if repo_url:
        git_ops.validate_repo_url(repo_url)
    project = upgrades.create(team, template, target)
    path = upgrades.directory(team, project["id"])
    branch, repo_url, extras = upgrades.target_code(path, branch, repo_url, extras)
    project["code"] = {"branch": branch, "repo_url": repo_url, "extra_addons": extras}
    try:
        project["assessment"] = run_assessment(
            settings,
            team,
            locks,
            path,
            branch,
            repo_url,
            extras or {},
            True,
        )
    except (
        FlowError,
        ValueError,
        OSError,
        docker.errors.DockerException,
        subprocess.SubprocessError,
    ) as exc:
        # The project already exists. Return its ID so the agent can resume the same project.
        project["assessment"] = {"coverage": "incomplete", "error": type(exc).__name__}
        upgrades.record(path, "assessment_incomplete", reason=type(exc).__name__)
    return project

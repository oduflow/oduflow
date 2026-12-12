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
    upgrade_acceptance,
    upgrade_data,
    upgrade_inventory,
    upgrade_scan,
    upgrades,
)
from oduflow.docker_ops import env_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import FlowError, NotFoundError
from oduflow.fsutil import atomic_write_private_json
from oduflow.locking import LockManager, template_lock_key
from oduflow.naming import get_template_db_name, get_template_owner_role
from oduflow.settings import Settings, TeamSettings


def _validate_commit(sha: str) -> None:
    if not isinstance(sha, str) or not re.fullmatch(
        r"[a-fA-F0-9]{40}|[a-fA-F0-9]{64}", sha
    ):
        raise ValueError("Invalid source revision in template")


def checkout_scan(
    team: TeamSettings,
    metadata: dict[str, Any],
    remote: str,
    branch: str,
    extras: dict[str, str],
    target: int,
    commit: str = "",
) -> dict[str, Any]:
    if branch:
        extra_addons.validate_branch_name(branch)
    elif not commit:
        raise ValueError("A branch or captured commit is required")
    if commit:
        _validate_commit(commit)
    git_ops.validate_repo_url(remote)

    def detach(checkout: Path, sha: str) -> None:
        subprocess.run(
            ["git", "-C", str(checkout), "checkout", "--detach", sha],
            check=True,
            capture_output=True,
            timeout=60,
            env=git_ops.base_git_env(),
        )
        if git_ops.rev_parse(str(checkout)) != sha.lower():
            raise ValueError("Checkout does not match the captured commit")

    with tempfile.TemporaryDirectory(dir=team.data_dir) as temporary:
        root = Path(temporary) / "repo"
        env_ops._clone_repo(
            remote,
            branch or None,
            str(root),
            team,
            git_user=metadata.get("git_user", ""),
            depth=0 if commit else 1,
        )
        if commit:
            detach(root, commit)
        roots = {"main": root}
        revisions = {"main": git_ops.rev_parse(str(root))}
        for name, ref in extras.items():
            extra_addons.validate_extra_repo_name(name)
            extra_addons.validate_branch_name(ref)
            checkout = extra_addons.ensure_shared_checkout(team, name, ref)
            extra = Path(checkout["path"])
            captured = (
                (metadata.get("extra_addon_revisions") or {}).get(name)
                if commit
                else None
            )
            if captured and checkout["revision"] != captured:
                # The shared checkout always follows the current branch tip.
                # Read the saved revision without changing anyone else's checkout.
                _validate_commit(captured)
                extra = Path(temporary) / "extra" / name
                extra.parent.mkdir(exist_ok=True)
                subprocess.run(
                    [
                        "git",
                        "clone",
                        "--shared",
                        "--no-checkout",
                        "--",
                        str(Path(team.shared_repos_dir) / name),
                        str(extra),
                    ],
                    check=True,
                    capture_output=True,
                    timeout=60,
                    env=git_ops.base_git_env(),
                )
                detach(extra, captured)
            roots["extra/" + name] = extra
            revisions["extra/" + name] = git_ops.rev_parse(str(extra))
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

    pending = query(upgrade_inventory.PENDING)
    installed = query(upgrade_data.MODULES)
    if not installed.get("base", "").startswith(str(project["source"]) + "."):
        raise ValueError("The template source version has changed")
    before = (
        upgrade_data.snapshot(query, installed)
        if (project["source"], target) == (19, 20)
        else {}
    )
    issues: list[str] = []
    cloud_attachments = query(upgrade_inventory.CLOUD_ATTACHMENTS)
    if cloud_attachments["count"]:
        issues.append(
            f"{cloud_attachments['count']} cloud_storage attachments require external content verification"
        )
    imported = metadata.get("source") == "odoo.sh"
    source_commit = (
        metadata.get("source_commit")
        or (metadata.get("source_revision") if imported else "")
        or ""
    )
    if not source_commit:
        issues.append("Template has no captured source repository commit")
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
            commit = source_commit if side == "source" else ""
            remote = metadata.get("repo_url", "")
            if side == "target":
                remote = repo_url or remote
            elif imported and commit:
                # Odoo.sh records the Odoo series, not the customer's Git branch.
                # The configured mirror can prove the SHA even if branch names differ.
                remote = remote or repo_url
            scans[side] = checkout_scan(
                team,
                metadata,
                remote,
                ref,
                side_extras,
                target,
                commit,
            )
        except (ValueError, FlowError, subprocess.SubprocessError, OSError) as exc:
            scans[side] = empty
            if side == "source" and imported and source_commit:
                issues.append(
                    f"source: Odoo.sh source checkout could not be verified ({type(exc).__name__})"
                )
            else:
                issues.append(f"{side}: checkout unavailable ({type(exc).__name__})")
        issues.extend(f"{side}: {issue}" for issue in scans[side]["issues"])
    for name in source_extras:
        expected = (metadata.get("extra_addon_revisions") or {}).get(name)
        if (
            not expected
            or scans["source"]["revisions"].get("extra/" + name) != expected
        ):
            issues.append(
                f"Source extra addon {name} has no matching captured revision"
            )
    if missing_repos := source_extras.keys() - extras.keys():
        issues.append(
            "Missing target extra addon branches: " + ", ".join(sorted(missing_repos))
        )
    # Enumerate stock manifests in the actual target image without starting the ORM.
    image = project.get("target_image") or f"odoo:{target}.0"
    client = get_client()
    image_id = ""
    stock: set[str] = set()
    try:
        try:
            image_id = client.images.get(image).id
        except docker.errors.ImageNotFound:
            image_id = client.images.pull(image).id
        scanner = client.containers.create(
            image_id,
            [
                "-c",
                "import ast, json, pathlib, odoo.addons, odoo.release\n"
                f"assert odoo.release.version_info[0] == {int(target)}\n"
                "paths = (p for root in odoo.addons.__path__ for p in pathlib.Path(root).glob('*/__manifest__.py'))\n"
                "print(json.dumps(sorted({p.parent.name for p in paths if ast.literal_eval(p.read_text()).get('installable', True)})))",
            ],
            entrypoint="python3",
            network_disabled=True,
            read_only=True,
        )
        try:
            scanner.start()
            if scanner.wait()["StatusCode"] == 0:
                stock = set(json.loads(scanner.logs(stderr=False)))
        finally:
            scanner.remove(force=True, v=True)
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
    topics = {
        f"Review pending module {name} ({state})" for name, state in pending.items()
    }
    for name, item in inventory.items():
        if item["target"] != name:
            topics.add(
                f"Verify migrated records and links for {name} in {item['target']}"
            )
        if not item["available"]:
            issues.append(f"{name}: installed module missing from target")
            topics.add(f"Locate target code or receiver for {name}")
    catalog_rules = {r["id"]: r for r in upgrade_scan.CATALOG["rules"]}
    # For modules still awaiting a target checkout, use the source findings to plan the port.
    unported = {
        name: mod
        for name, mod in scans["source"]["modules"].items()
        if name not in target_code and not inventory.get(name, {}).get("available")
    }
    for name, module in (unported | target_code).items():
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
        image=image,
        image_id=image_id,
        catalog_revision=upgrade_scan.CATALOG["revision"],
        rules={k: catalog_rules[k] for k in sorted(rule_ids)},
        coverage="incomplete" if issues else "complete",
        issues=issues,
        installed=inventory,
        pending=pending,
        cloud_attachments=cloud_attachments,
        source_generation=upgrade_acceptance.generation(
            Path(team.get_template_dir(project["template"]))
        ),
        code={"branch": branch, "repo_url": repo_url, "extra_addons": extras},
        checkouts=checkouts,
        source_data=before,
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
        "cloud_attachments": cloud_attachments,
        "findings": {
            side: sum(len(m["findings"]) for m in scan["modules"].values())
            for side, scan in scans.items()
        },
        "task_topics": sorted(topics),
        "tasks": ids,
    }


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
    target_image: str = "",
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
        if target_image:
            if not re.fullmatch(r"[a-zA-Z0-9][\w.:/@-]{0,254}", target_image):
                raise ValueError("Invalid target Docker image.")
            with upgrades.locked(path):
                file = path / "project.json"
                project = json.loads(file.read_text())
                project["target_image"] = target_image
                atomic_write_private_json(str(file), project)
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
    report_language: str = "en",
    report_messages: dict[str, str] | None = None,
) -> dict[str, Any]:
    # Reject a bad branch or repository before a project exists for it.
    if branch:
        extra_addons.validate_branch_name(branch)
    if repo_url:
        git_ops.validate_repo_url(repo_url)
    from oduflow.server import _check_unsanitized_production_copy

    with locks.env_lock(
        template_lock_key(team.team_id, template),
        team.team_id,
        operation="create_upgrade",
    ):
        meta_file = Path(team.get_template_metadata_path(template))
        if not meta_file.is_file():
            raise NotFoundError(f"Unknown template {template}")
        meta = json.loads(meta_file.read_text())
        if meta.get("source_production"):
            _check_unsanitized_production_copy(
                team, meta["source_production"], template
            )
        installed = template_query(settings, team, template, upgrade_data.MODULES)
        match = re.match(r"^(\d+)\.", installed.get("base") or "")
        if not match:
            raise ValueError(
                "The template database has no installed base module with a recognizable major."
            )
        project = upgrades.create(
            team,
            template,
            target,
            source=int(match.group(1)),
            report_language=report_language,
            report_messages=report_messages,
        )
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

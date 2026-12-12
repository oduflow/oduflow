"""A prepared clone accepts SQL before Odoo boots and one detached migration."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import os
import re
import shutil
import tarfile
import uuid
from pathlib import Path
from typing import Any

import docker
from oduflow import (
    git_ops,
    production_registry,
    upgrade_acceptance,
    upgrade_inventory,
    upgrade_oasis,
    upgrade_preservation,
    upgrade_report,
    upgrades,
)
from oduflow.docker_ops import env_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.env_credentials import generate_pg_username
from oduflow.errors import (
    BusyError,
    ConflictError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.fsutil import atomic_write_private_json, copy_tenant_tree
from oduflow.locking import LockManager
from oduflow.naming import (
    get_db_name,
    get_resource_name,
    get_template_db_name,
    normalize_env_vars,
)
from oduflow.settings import Settings, TeamSettings

logger = logging.getLogger(__name__)

# Runs inside the team's Odoo image. The started marker survives a stop/start.
# An interrupted upgrade can be inspected with psql but cannot launch twice.
# Prepare places oduflow_neutralize.py in the root (env_ops); it runs before
# the data checks and the migration, and again before checks/verify.py.
SUPERVISOR = """
import json, os, pathlib, subprocess, sys, time
root = pathlib.Path("/tmp/oduflow-upgrade")
root.mkdir(exist_ok=True)
trigger = root / "start"
started = root / "started"
if not started.exists():
    while not trigger.exists():
        time.sleep(0.5)
    started.touch(exist_ok=False)
    options = json.loads((root / "options.json").read_text())
    db = sys.argv[1]
    args = ["/entrypoint.sh", "odoo", "-d", db, "-u", options["modules"],
            "--no-http", "--stop-after-init", "--max-cron-threads=0"]
    if (root / "pre.py").is_file():
        args.append("--pre-upgrade-scripts=" + str(root / "pre.py"))
    if (root / "migrations").is_dir():
        args.append("--upgrade-path=" + str(root / "migrations"))
    check_data = root / "oduflow_data_check.py"
    neutral = root / "oduflow_neutralize.py"
    def data_check(phase):
        return subprocess.run([sys.executable, str(check_data), phase, db]).returncode
    def neutralize():
        if options.get("release") or not neutral.is_file():
            return 0
        return subprocess.run([sys.executable, str(neutral), db]).returncode
    def phase(name):
        print("ODUFLOW_UPGRADE_PHASE " + name, flush=True)
    phase("before")
    code = neutralize()
    if code == 0 and check_data.is_file() and not (root / "source-data.json").exists():
        code = data_check("before")
    if code == 0:
        phase("update")
        code = subprocess.run(args).returncode
    if code == 0 and check_data.is_file():
        phase("after")
        code = data_check("after")
    # Migration may create or re-enable records; verify.py runs ORM code.
    if code == 0:
        code = neutralize()
    if code == 0 and options.get("preservation"):
        phase("after")
        command = ("from pathlib import Path; import runpy; "
                   "p=Path('/tmp/oduflow-upgrade'); "
                   "runpy.run_path(str(p/'oduflow_preservation.py'))['run_target'](env,p,apply=True)")
        if options.get("release"):
            command += ("; runpy.run_path(str(p/'oduflow_oasis.py'))['run_restored']"
                        "(env,p,p/'checks'/'module-plan.json')")
        code = subprocess.run(["/entrypoint.sh", "odoo", "shell", "-d", db,
                               "--no-http", "--max-cron-threads=0"], input=command, text=True).returncode
        if not (root / "preservation-result.json").is_file() or (options.get("release") and not (root / "oasis-result.json").is_file()):
            code = code or 1
    check = root / "checks" / "verify.py"
    if code == 0 and check.is_file():
        phase("business")
        with check.open() as script:
            code = subprocess.run(["/entrypoint.sh", "odoo", "shell", "-d", db,
                                   "--no-http"], stdin=script).returncode
    if code == 0 and options.get("release"):
        phase("inventory")
        snapshot = root / "migrated.jsonl.gz.tmp"
        with snapshot.open("wb") as stream:
            code = subprocess.run([sys.executable, str(root / "oduflow_inventory.py"), db], stdout=stream).returncode
        if code == 0:
            snapshot.replace(root / "migrated.jsonl.gz")
    temp = root / "exit.tmp"
    temp.write_text(str(code))
    temp.replace(root / "exit")
while True:
    time.sleep(3600)
"""


def prepare(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    branch: str,
    repo_url: str,
    task_id: str,
    extra_addons: dict[str, str],
    release: bool = False,
) -> dict[str, Any]:
    project = json.loads((path / "project.json").read_text())
    template = project["template"]
    metadata = json.loads(Path(team.get_template_metadata_path(template)).read_text())
    branch, repo_url, extra_addons = upgrades.target_code(
        path, branch, repo_url, extra_addons
    )
    plan_file = path / "work/checks/module-plan.json"
    plan = upgrade_acceptance.read_module_plan(plan_file)
    missing = (
        system_ops._normalize_extra_addons(metadata.get("extra_addons") or {}).keys()
        - extra_addons.keys()
    )
    for name in sorted(missing):
        if not plan.get("omit_extra_addons", {}).get(name):
            raise ValueError(
                f"Supply target extra_addons for {name} or document its replacement in checks/module-plan.json."
            )
    from oduflow import upgrade_assessment, upgrade_data

    installed = upgrade_assessment.template_query(
        settings, team, template, upgrade_data.MODULES
    )
    if not installed.get("base", "").startswith(str(project["source"]) + "."):
        raise ConflictError(
            "Template base version changed. Create a project for its actual source major."
        )
    pending = upgrade_assessment.template_query(
        settings, team, template, upgrade_inventory.PENDING
    )
    for name, state in pending.items():
        review = plan.get("pending", {}).get(name, {})
        if (
            review.get("state") != state
            or not isinstance(review.get("reason"), str)
            or not review["reason"].strip()
            or (release and review.get("outcome") not in {"installed", "uninstalled"})
        ):
            raise ConflictError(
                f"Review pending module {name} ({state}) in checks/module-plan.json."
            )
    report_file = path / "work" / upgrades.PREFLIGHT
    report = json.loads(report_file.read_text()) if report_file.is_file() else {}
    identity = upgrade_acceptance.generation(Path(team.get_template_dir(template)))
    if report.get("source_generation", identity) != identity:
        raise ConflictError("Template generation changed. Run assess_upgrade again.")
    if release:
        upgrade_acceptance.require_candidate(team, template)
        code = {"branch": branch, "repo_url": repo_url, "extra_addons": extra_addons}
        if (
            report.get("code") != code
            or report.get("source_generation") != identity
            or report.get("image")
            != (project.get("target_image") or f"odoo:{project['target']}.0")
            or not report.get("image_id")
            or "Target image has no verified base manifest" in report["issues"]
        ):
            raise ConflictError(
                "Assess this exact source and target code before preparing a release."
            )
        if any(not plan.get("coverage", {}).get(issue) for issue in report["issues"]):
            raise ConflictError(
                "Resolve preflight issues or record specific coverage decisions in checks/module-plan.json."
            )
    if not branch or branch.startswith("-") or not re.fullmatch(r"[\w./-]+", branch):
        raise ValueError("Provide the target git branch.")
    remote = repo_url or metadata.get("repo_url", "")
    git_ops.validate_repo_url(remote)
    if task_id:
        upgrades.task(path, "show", "oduflow", task_id)
    run_id = uuid.uuid4().hex[:16]
    run = path / "runs" / run_id
    run.mkdir()
    # Held for the whole preparation so inspect can tell a live prepare from
    # one whose server process died (see _preparation_alive).
    with (run / ".preparing").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        return _prepare_locked(
            settings,
            team,
            path,
            project,
            metadata,
            run,
            run_id,
            branch,
            remote,
            task_id,
            extra_addons,
            release,
            report,
            identity,
            repo_url,
        )


def _prepare_locked(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    project: dict[str, Any],
    metadata: dict[str, Any],
    run: Path,
    run_id: str,
    branch: str,
    remote: str,
    task_id: str,
    extra_addons: dict[str, str],
    release: bool,
    report: dict[str, Any],
    identity: str,
    configured_url: str,
) -> dict[str, Any]:
    template = project["template"]
    env_name = f"upg-{run_id}"
    code = {"repo_url": configured_url, "branch": branch, "extra_addons": extra_addons}
    pair = (project["source"], project["target"]) == (19, 20)
    info: dict[str, Any] = {
        "id": run_id,
        "report_language": upgrade_report.freeze(path, run),
        "release": release,
        "source_generation": identity,
        "code": code,
        "pair_checks": pair,
        "production": {
            "name": metadata["source_production"],
            "stopped": metadata.get("stopped_source"),
        }
        if metadata.get("source_production")
        else {},
        "env_name": env_name,
        "branch": branch,
        "task": task_id,
        "state": "preparing",
        "supports_data_checks": True,
        "created": upgrades.now(),
        "image": project.get("target_image") or f"odoo:{project['target']}.0",
    }
    atomic_write_private_json(str(run / "attempt.json"), info)
    upgrades.record(path, "preparing", attempt=run_id, env_name=env_name)
    created = False
    try:
        info["assessment"] = (
            upgrade_acceptance.digest(path / "work" / upgrades.PREFLIGHT)
            if report
            else ""
        )
        info["module_plan"] = upgrade_acceptance.module_plan_revision(path)
        info["source_seal"] = (
            upgrade_acceptance.source_seal(team, template) if release else None
        )
        atomic_write_private_json(str(run / "attempt.json"), info)
        reader = run / "inventory.py"
        shutil.copyfile(upgrade_inventory.__file__, reader)
        oasis = run / upgrade_oasis.SCRIPT if release and pair else None
        if oasis:
            shutil.copyfile(upgrade_oasis.__file__, oasis)
        preservation = run / upgrade_preservation.SCRIPT if pair else None
        if preservation:
            shutil.copyfile(upgrade_preservation.__file__, preservation)
        if release:
            # Only the isolated release copy inherits a managed production's
            # recorded references. A normal development template can be sanitized.
            origin = metadata.get("source_production")
            source = (
                production_registry.get_production(team, origin) if origin else metadata
            )
            env_vars = normalize_env_vars(source.get("env_vars") or {})
        else:
            env_vars = system_ops._template_env_vars(metadata, template)
        result = env_ops.create_environment(
            settings,
            team,
            branch,
            remote,
            str(info["image"]),
            env_name=env_name,
            template_name=template,
            git_user=metadata.get("git_user", ""),
            extra_addons=extra_addons,
            env_vars=env_vars or None,
            upgrade_attempt=run_id,
            upgrade_copy=upgrade_acceptance.Copy(
                path.name,
                run / "source.jsonl.gz",
                release,
                check_pair=pair,
                reader=reader,
                oasis_reader=oasis,
                preservation_reader=preservation,
            ),
        )
        created = True
        if oasis:
            info["oasis_baseline"] = upgrade_acceptance.digest(
                run / upgrade_oasis.BASELINE
            )
            info["oasis_reader"] = upgrade_acceptance.digest(oasis)
        if preservation:
            info["preservation_reader"] = upgrade_acceptance.digest(preservation)
            info["preservation_baseline"] = upgrade_acceptance.digest(
                run / upgrade_preservation.BASELINE
            )
        commit = git_ops.rev_parse(str(Path(result["workspace"], "repo")))
        before = upgrade_acceptance.header(run / "source.jsonl.gz")
        if (
            not before["installed"]
            .get("base", "")
            .startswith(str(project["source"]) + ".")
        ):
            raise ConflictError("Cloned database has the wrong source major.")
        if release:
            revisions = {
                "main": commit,
                **{"extra/" + k: v for k, v in result["extra_addon_revisions"].items()},
            }
            if (
                report["checkouts"]["target"]["revisions"] != revisions
                or result["image_id"] != report["image_id"]
                or before["pending"] != report["pending"]
                or before["installed"]
                != {k: v["version"] for k, v in report["installed"].items()}
            ):
                raise ConflictError(
                    "Preflight and actual clone differ. Reassess the template and target revisions."
                )
        info.update(
            state="prepared",
            container=result["container_id"],
            commit=commit,
            image_id=result["image_id"],
            extra_addon_revisions=result["extra_addon_revisions"],
            baseline=upgrade_acceptance.digest(run / "source.jsonl.gz"),
            pair_baseline=upgrade_acceptance.digest(run / "source-data.json")
            if pair
            else "",
            # Mail servers and payment providers are deactivated (env_ops).
            neutralized=not release,
        )
    except Exception as exc:
        if created:
            # prepare_failed attempts are never finalized and the reaper skips
            # upgrade copies, so release the environment here.
            try:
                env_ops.delete_environment(
                    settings, team, env_name, upgrade_cleanup=True
                )
            except Exception:
                logger.exception("Could not release upgrade copy %s", env_name)
        reason = (
            str(exc)
            if type(exc) is FlowError
            or isinstance(exc, (ConflictError, PrerequisiteNotMetError, BusyError))
            else type(exc).__name__
        )
        info.update(
            state="prepare_failed",
            finished=upgrades.now(),
            reason=reason,
            error_type=type(exc).__name__,
        )
        atomic_write_private_json(str(run / "attempt.json"), info)
        upgrades.record(
            path,
            "prepare_failed",
            attempt=run_id,
            error=type(exc).__name__,
            reason=reason,
        )
        upgrade_report.refresh(path, run_id)
        raise
    atomic_write_private_json(str(run / "attempt.json"), info)
    upgrades.record(
        path, "prepared", attempt=run_id, commit=commit, neutralized=not release
    )
    return info


def _preparation_alive(run: Path) -> bool:
    """True while some process still holds the prepare guard of *run*."""
    with (run / ".preparing").open("a") as guard:
        try:
            fcntl.flock(guard, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return True
        fcntl.flock(guard, fcntl.LOCK_UN)
        return False


def _metadata(path: Path, run_id: str) -> tuple[Path, dict[str, Any]]:
    run = path / "runs" / upgrades.identifier(run_id)
    if not (run / "attempt.json").is_file():
        raise NotFoundError(f"Unknown attempt {run_id}")
    return run, json.loads((run / "attempt.json").read_text())


def _container(info: dict[str, Any]) -> Any:
    if not info.get("container"):
        raise PrerequisiteNotMetError(f"Attempt is {info['state']}")
    try:
        container = get_client().containers.get(info["container"])
    except docker.errors.NotFound as exc:
        raise NotFoundError(
            "Attempt container was removed. Prepare a fresh copy."
        ) from exc
    if container.labels.get("oduflow.upgrade_attempt") != info["id"]:
        raise ConflictError("Attempt container identity has changed.")
    return container


def start(path: Path, run_id: str, modules: str) -> dict[str, Any]:
    names = [name.strip() for name in modules.split(",")]
    if not all(re.fullmatch(r"[a-zA-Z0-9_]+", n) for n in names):
        raise ValueError("Expected comma-separated Odoo module names.")
    with upgrades.locked(path):
        run, info = _metadata(path, run_id)
        if "modules" in info and names != info["modules"]:
            raise ConflictError(
                "Attempt has already been launched with different modules."
            )
        if info["state"] not in {"prepared", "launching"}:
            return info
        container = _container(info)
        if container.status != "running":
            raise ConflictError("Prepared environment is stopped.")
        if info["state"] == "prepared":
            if info.get("release"):
                upgrade_acceptance.verify_runner_code(container, info)
                if names != ["all"]:
                    raise ConflictError("Release attempts must run all modules.")
                if not upgrade_acceptance.assertion_lines(
                    path / "work/checks/verify.py"
                ):
                    raise ConflictError(
                        "Save executable business assertions in checks/verify.py before launch."
                    )
                if (
                    upgrade_acceptance.digest(path / "work" / upgrades.PREFLIGHT)
                    != info["assessment"]
                    or upgrade_acceptance.module_plan_revision(path)
                    != info["module_plan"]
                    or not upgrade_acceptance.matches_project(
                        json.loads((path / "project.json").read_text()), info
                    )
                ):
                    raise ConflictError(
                        "Inputs changed after prepare. Prepare a fresh release attempt."
                    )
            bundle = run / "inputs"
            if bundle.exists():
                shutil.rmtree(bundle)
            copy_tenant_tree(str(path / "work"), str(bundle))
            if any(p.is_symlink() for p in bundle.rglob("*")):
                raise ConflictError("Upgrade inputs must be regular files.")
            preservation = bool(info.get("preservation_reader") and "all" in names)
            if preservation:
                frozen = run / upgrade_preservation.SCRIPT
                if upgrade_acceptance.digest(frozen) != info["preservation_reader"]:
                    raise ConflictError(
                        "The frozen preservation rules changed. Prepare a fresh attempt."
                    )
                shutil.copyfile(frozen, bundle / upgrade_preservation.SCRIPT)
            if info.get("release"):
                shutil.copyfile(run / "inventory.py", bundle / "oduflow_inventory.py")
                if info.get("oasis_reader"):
                    frozen = run / upgrade_oasis.SCRIPT
                    if upgrade_acceptance.digest(frozen) != info["oasis_reader"]:
                        raise ConflictError(
                            "OASIS checks changed after prepare. Prepare a fresh release."
                        )
                    shutil.copyfile(frozen, bundle / upgrade_oasis.SCRIPT)
            if (bundle / "pre.py").is_file():
                # Odoo 15 has no --pre-upgrade-scripts; refuse before launch
                # instead of failing the attempt on an unknown option.
                # Bare "odoo --help" lists commands only on 19+; ask the server.
                usage = container.exec_run(["odoo", "server", "--help"], user="odoo")
                if b"--pre-upgrade-scripts" not in (usage.output or b""):
                    raise ConflictError(
                        "The target Odoo does not support pre.py "
                        "(--pre-upgrade-scripts). Move these steps into "
                        "migrations/<module>/<version>/pre-<name>.py."
                    )
            project_file = path / "project.json"
            project = json.loads(project_file.read_text())
            if (
                info.get("supports_data_checks")
                and (project["source"], project["target"]) == (19, 20)
                and "all" in names
            ):
                shutil.copyfile(
                    Path(__file__).with_name("upgrade_data.py"),
                    bundle / "oduflow_data_check.py",
                )
            atomic_write_private_json(
                str(bundle / "options.json"),
                {
                    "modules": ",".join(names),
                    "release": info.get("release", False),
                    "preservation": preservation,
                    "source_dump": (info.get("source_seal") or {}).get("dump"),
                    "target_commit": info.get("commit"),
                    "target_addons": info.get("extra_addon_revisions"),
                    "target_image_id": info.get("image_id"),
                },
            )
            info.update(
                state="launching",
                modules=names,
                boot=container.attrs["State"]["StartedAt"],
                inputs={
                    str(p.relative_to(bundle)): hashlib.sha256(
                        p.read_bytes()
                    ).hexdigest()
                    for p in bundle.rglob("*")
                    if p.is_file()
                },
            )
            atomic_write_private_json(str(run / "attempt.json"), info)
        # Reconcile a lost response after delivery. A marker is never cleared.
        root = "/tmp/oduflow-upgrade"
        if info["boot"] != container.attrs["State"]["StartedAt"]:
            raise ConflictError(
                "Attempt container restarted. Inspect the attempt and prepare a fresh copy."
            )
        probe = container.exec_run(["test", "-e", root + "/start"])
        if probe.exit_code not in (0, 1):
            raise ConflictError("Could not inspect migration start marker.")
        already = probe.exit_code == 0
        if not already:
            if upgrade_preservation.SCRIPT in info["inputs"]:
                source = run / upgrade_preservation.BASELINE
                if upgrade_acceptance.digest(source) != info["preservation_baseline"]:
                    raise ConflictError(
                        "Source preservation evidence changed. Prepare a fresh attempt."
                    )
                system_ops._copy_file_to_container(
                    container, str(source), root, mode=0o644
                )
                if info.get("release"):
                    baseline = run / upgrade_oasis.BASELINE
                    if upgrade_acceptance.digest(baseline) != info["oasis_baseline"]:
                        raise ConflictError(
                            "OASIS evidence changed. Prepare a fresh release."
                        )
                    system_ops._copy_file_to_container(
                        container, str(baseline), root, mode=0o644
                    )
            data = io.BytesIO()
            with tarfile.open(fileobj=data, mode="w") as archive:
                for p in sorted((run / "inputs").rglob("*")):
                    item = archive.gettarinfo(
                        str(p), str(p.relative_to(run / "inputs"))
                    )
                    item.mode = 0o755 if p.is_dir() else 0o644
                    if p.is_dir():
                        archive.addfile(item)
                    else:
                        with p.open("rb") as stream:
                            archive.addfile(item, stream)
            container.put_archive(root, data.getvalue())
            if container.exec_run(["touch", root + "/start"], user="odoo").exit_code:
                raise ConflictError("Could not signal the migration process.")
        info.update(
            state="running",
            started=upgrades.now(),
        )
        atomic_write_private_json(str(run / "attempt.json"), info)
        upgrades.record_locked(path, "started", attempt=run_id, modules=info["modules"])
    return info


def _stopped_exit_code(container: Any) -> int | None:
    """Read the exit marker from a stopped container; None when absent."""
    try:
        stream, _ = container.get_archive("/tmp/oduflow-upgrade/exit")
        with tarfile.open(fileobj=io.BytesIO(b"".join(stream))) as archive:
            member = archive.extractfile("exit")
            return int(member.read().strip()) if member else None
    except (docker.errors.APIError, tarfile.TarError, KeyError, ValueError):
        return None


def _archived_output(
    run: Path, info: dict[str, Any], offset: int | None
) -> dict[str, Any]:
    archive = run / "execution.log"
    size = archive.stat().st_size if archive.is_file() else 0
    start = max(0, size - 20000) if offset is None else min(offset, size)
    data = b""
    if size:
        with archive.open("rb") as stream:
            stream.seek(start)
            data = stream.read(65536)
    return {
        **info,
        "log": data.decode(errors="replace"),
        "log_size": size,
        "next_offset": start + len(data),
    }


def _rule_progress(container: Any, folder: str, mode: str) -> dict[str, Any]:
    try:
        result = container.exec_run(
            ["head", "-c", "1024", folder + "/" + upgrade_preservation.PROGRESS_FILE],
            user="odoo",
        )
        if result.exit_code == 0:
            item = json.loads(result.output)
            if (
                isinstance(item, dict)
                and item.get("mode") == mode
                and isinstance(item.get("rule"), str)
                and item["rule"] in ("", *upgrade_preservation.SOURCES)
                and item.get("state")
                in (
                    "in_progress",
                    "rule_complete",
                    "failed",
                    "committed" if mode == "repair" else "checked",
                )
                and all(
                    type(item.get(k)) is int and item[k] >= 0
                    for k in ("elapsed_seconds", "processed")
                )
            ):
                return {
                    "preservation_progress": {
                        k: item[k]
                        for k in (
                            "mode",
                            "rule",
                            "state",
                            "processed",
                            "elapsed_seconds",
                        )
                    }
                }
    except (ValueError, docker.errors.DockerException):
        pass
    return {}


def _restore_progress(run: Path) -> dict[str, Any]:
    try:
        with (run / ".checking-preservation").open() as marker:
            try:
                fcntl.flock(marker, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                cid = marker.read(65)
                if re.fullmatch(r"[a-f0-9]{64}", cid):
                    return {
                        "checking_preservation": True,
                        **_rule_progress(
                            get_client().containers.get(cid),
                            upgrade_preservation.RESTORE_FOLDER,
                            "verify",
                        ),
                    }
    except (FileNotFoundError, PrerequisiteNotMetError, docker.errors.DockerException):
        pass
    return {}


def inspect(
    path: Path, run_id: str, log_offset: int | None = None, *, status_only: bool = False
) -> dict[str, Any]:
    if log_offset is not None and log_offset < 0:
        raise ValueError("Log offset must be a nonnegative byte position.")
    with upgrades.locked(path):
        run, info = _metadata(path, run_id)
        metadata = run / "attempt.json"
        if info["state"] == "preparing" and not _preparation_alive(run):
            # The server stopped mid-prepare; without this the project would
            # stay in_progress and finalize_upgrade would refuse forever.
            info.update(
                state="prepare_failed",
                finished=upgrades.now(),
                reason="Preparation was interrupted. Delete "
                f"{info['env_name']} if it still exists and prepare a fresh copy.",
            )
            atomic_write_private_json(str(metadata), info)
            upgrades.record_locked(
                path, "prepare_failed", attempt=run_id, reason=info["reason"]
            )
            upgrade_report.refresh(path, run_id)
        if info["state"] in {
            "failed",
            "succeeded",
            "interrupted",
            "prepare_failed",
            "preparing",
        }:
            if info["state"] == "succeeded":
                verification = _restore_progress(run)
                if verification:
                    info.pop("preservation_progress", None)
                    info.update(verification)
            return info if status_only else _archived_output(run, info, log_offset)
        try:
            container = _container(info)
        except NotFoundError:
            info.update(
                state="interrupted",
                finished=upgrades.now(),
                reason="Attempt container removed",
            )
            atomic_write_private_json(str(metadata), info)
            upgrades.record_locked(
                path, "interrupted", attempt=run_id, reason=info["reason"]
            )
            upgrade_report.refresh(path, run_id)
            return {**info, "log": ""}
        tail = (
            ""
            if status_only
            else container.logs(tail=80).decode(errors="replace")[-20000:]
        )
        state = info["state"]
        if state in {"running", "launching"}:
            exit_code: int | None = None
            if container.status == "running":
                result = container.exec_run(
                    ["cat", "/tmp/oduflow-upgrade/exit"], user="odoo"
                )
                if result.exit_code == 0:
                    exit_code = int(result.output.strip())
            else:
                # A finished run whose container was stopped later (host reboot,
                # manual stop) still holds its marker in the writable layer.
                exit_code = _stopped_exit_code(container)
            if exit_code is not None:
                info["exit_code"] = exit_code
                state = "succeeded" if exit_code == 0 else "failed"
            if state in {"running", "launching"} and (
                container.status != "running"
                or container.attrs["State"]["StartedAt"] != info["boot"]
            ):
                state = "interrupted"
            if (
                container.status == "running"
                and info.get("preservation_reader")
                and state != "interrupted"
                and "all" in info.get("modules", ())
            ):
                info.update(_rule_progress(container, env_ops._UPGRADE_ROOT, "repair"))
        if state != info["state"]:
            if state == "succeeded" and info.get("release"):
                try:
                    upgrade_acceptance.verify_runner_code(container, info)
                except ConflictError as exc:
                    state = "failed"
                    info["reason"] = str(exc)
                else:
                    partial = run / "migrated.jsonl.gz.tmp"
                    try:
                        system_ops._copy_file_from_container(
                            container,
                            "/tmp/oduflow-upgrade/migrated.jsonl.gz",
                            str(partial),
                        )
                        info["migrated_inventory"] = (
                            upgrade_acceptance.inventory_digest(partial)
                        )
                        partial.replace(run / "migrated.jsonl.gz")
                    finally:
                        partial.unlink(missing_ok=True)
            with (run / "execution.log").open("wb") as stream:
                for block in container.logs(stream=True, follow=False):
                    stream.write(block)
            info.update(state=state, finished=upgrades.now())
            atomic_write_private_json(str(run / "attempt.json"), info)
            upgrades.record_locked(
                path, state, attempt=run_id, exit_code=info.get("exit_code")
            )
            upgrade_report.refresh(path, run_id)
            return info if status_only else _archived_output(run, info, log_offset)
    return info if status_only else {**info, "log": tail}


def finalize(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    locks: LockManager,
    preview: bool,
) -> dict[str, Any]:
    """Release archived project attempts after acceptance, retaining the newest two live copies."""
    project = upgrades.detail(path)
    accepted = project.get("accepted")
    if (
        project["state"] != "verified"
        or not accepted
        or upgrade_acceptance.require_candidate(team, accepted["candidate"]) != accepted
    ):
        raise ConflictError(
            "Finalize after the integrated migration and verification succeed."
        )
    live = {env["env_name"]: env for env in env_ops.list_environments(settings, team)}
    owned = [
        r
        for r in project["runs"]
        if r["env_name"] in live
        and live[r["env_name"]].get("upgrade_attempt") == r["id"]
    ]
    keep = {r["id"] for r in owned[-2:]} | {accepted["attempt"]}
    result: dict[str, Any] = {
        "retained": [r["env_name"] for r in owned if r["id"] in keep],
        "eligible": [],
        "released": [],
        "skipped": {},
    }
    for run in owned:
        name, rid = run["env_name"], upgrades.identifier(run["id"])
        if rid in keep:
            continue
        if (
            name != "upg-" + rid
            or run["state"] not in {"failed", "succeeded", "interrupted"}
            or live[name]["protected"]
        ):
            result["skipped"][name] = "active, protected or unrecognized"
            continue
        with (
            locks.env_lock(name, team.team_id, operation="finalize_upgrade"),
            upgrades.locked(path),
        ):
            if upgrade_acceptance.current(path) != accepted:
                raise ConflictError("Acceptance changed during cleanup.")
            folder, info = _metadata(path, rid)
            archive = folder / "execution.log"
            if (
                not archive.is_file()
                or not archive.stat().st_size
                or not info.get("inputs")
            ):
                result["skipped"][name] = "incomplete archive"
                continue
            if not all(
                (folder / "inputs" / key).is_file()
                and hashlib.sha256((folder / "inputs" / key).read_bytes()).hexdigest()
                == digest
                for key, digest in info["inputs"].items()
            ):
                result["skipped"][name] = "input hash mismatch"
                continue
            try:
                container = get_client().containers.get(
                    get_resource_name(name, "odoo", settings.prefix, team.team_id)
                )
            except docker.errors.NotFound:
                continue
            if (
                container.id != info.get("container")
                or container.labels.get("oduflow.upgrade_attempt") != rid
                or container.labels.get(settings.team_label) != team.team_id
            ):
                result["skipped"][name] = "environment identity changed"
                continue
            result["eligible"].append(name)
            if not preview:
                warnings = env_ops.delete_environment(
                    settings, team, name, delete_branch=False
                )
                if warnings:
                    result["skipped"][name] = "partial cleanup: " + ", ".join(warnings)
                else:
                    result["released"].append(name)
                upgrades.record_locked(
                    path,
                    "copy_cleanup_incomplete" if warnings else "copy_released",
                    attempt=rid,
                    env_name=name,
                    warnings=warnings,
                )
    if not preview:
        upgrades.record(path, "final_cleanup", **result)
    return result


def _cleanup_templates(team: TeamSettings, path: Path, source: str) -> list[str]:
    """Visit template namespaces, without descending into database filestores."""
    from oduflow.template_sync import require_unconfigured

    root = Path(team.data_dir, "templates")
    owned: list[str] = []
    names = {source}
    for directory, children, files in os.walk(root):
        folder = Path(directory)
        if "metadata.json" not in files and upgrade_acceptance.ORIGIN_FILE not in files:
            continue
        children[:] = [name for name in children if name != "filestore"]
        name = str(folder.relative_to(root))
        names.add(name)
        if name == source:
            continue
        metadata = folder / "metadata.json"
        marker = folder / upgrade_acceptance.ORIGIN_FILE
        stored = json.loads(metadata.read_text()) if metadata.is_file() else {}
        origin = stored.get(upgrade_acceptance.ORIGIN, {})
        if origin.get("project") != path.name:
            if (
                not marker.is_file()
                or marker.is_symlink()
                or json.loads(marker.read_text()).get("project") != path.name
            ):
                continue
        origin = upgrade_acceptance.template_origin(team, name)
        if not origin.get("candidate"):
            raise ConflictError(
                f"Template {name} is a separate copy derived from this upgrade. Remove it first."
            )
        rid = upgrades.identifier(origin["attempt"])
        if not (path / "runs" / rid / "attempt.json").is_file():
            raise ConflictError(
                f"Cannot verify the original attempt for template {name}."
            )
        require_unconfigured(team, name)
        owned.append(name)
    for name in owned:
        for other in names:
            if other != name and (
                other.startswith(name + "/")
                or get_template_db_name(other, team.team_id)[:63]
                == get_template_db_name(name, team.team_id)[:63]
            ):
                raise ConflictError(f"Template {name} overlaps with template {other}.")
    return sorted(owned)


def _cleanup_plan(settings: Settings, team: TeamSettings, path: Path) -> dict[str, Any]:
    from oduflow.template_generations import require_no_recovery

    project = json.loads((path / "project.json").read_text())
    templates = _cleanup_templates(team, path, project["template"])
    for other in upgrades.projects(team):
        if other["template"] in templates:
            raise ConflictError(
                f"Upgrade {other['id']} uses template {other['template']}."
            )
    for name, prod in production_registry.list_productions(team).items():
        if (
            prod.get("upgrade_project") == path.name
            or prod.get("upgrade_candidate") in templates
        ):
            raise ConflictError(f"Production {name} uses the result of this upgrade.")

    expected: dict[str, str] = {}
    containers = {}
    for file in (path / "runs").glob("*/attempt.json"):
        info = json.loads(file.read_text())
        rid = upgrades.identifier(file.parent.name)
        name = "upg-" + rid
        if info["id"] != rid or info["env_name"] != name:
            raise ConflictError(f"Attempt {rid} has inconsistent environment metadata.")
        if info["state"] in {"preparing", "running", "launching"}:
            raise ConflictError(f"Attempt {rid} is {info['state']}.")
        expected[name] = rid
        containers[name] = info.get("container")
    journal = path / "events.jsonl"
    for line in journal.read_text().splitlines() if journal.exists() else []:
        event = json.loads(line)
        if event["event"] in {"restore_planned", "accepted"} and event.get("restored"):
            name = event["restored"]
            rid = upgrades.identifier(name.removeprefix("upg-check-"))
            if name == "upg-check-" + rid:
                expected[name] = rid

    if not expected and not templates:
        return {"project": path.name, "environments": [], "templates": []}

    live = {}
    client = get_client()
    for c in client.containers.list(
        all=True,
        filters={
            "label": [
                f"{settings.managed_label}=true",
                f"{settings.team_label}={team.team_id}",
            ]
        },
    ):
        labels = c.labels
        name = labels.get(settings.branch_label, "")
        if not name:
            continue
        if c.name == get_resource_name(name, "odoo", settings.prefix, team.team_id):
            live[name] = c
            origin = json.loads(labels.get(upgrade_acceptance.LABEL, "{}"))
            rid = labels.get("oduflow.upgrade_attempt")
            if (
                rid
                and name == "upg-check-" + rid
                and origin.get("project") == path.name
                and origin.get("attempt") == rid
            ):
                expected[name] = upgrades.identifier(rid)
        if labels.get("oduflow.template") in templates and name not in expected:
            raise ConflictError(
                f"Environment {name} uses template {labels['oduflow.template']}."
            )

    environments = []
    for name, rid in sorted(expected.items()):
        workspace = Path(team.workspaces_dir, name)
        container = live.get(name)
        if container is None and workspace.exists():
            # A same-name foreign or unlabelled container is absent from the team listing.
            try:
                client.containers.get(
                    get_resource_name(name, "odoo", settings.prefix, team.team_id)
                )
            except docker.errors.NotFound:
                pass
            else:
                raise ConflictError(f"Environment {name} has changed ownership.")
        if workspace.is_symlink():
            raise ConflictError(f"Workspace for {name} is a symbolic link.")
        if container is None and not workspace.exists():
            # Old teardowns could remove the workspace despite a failed PostgreSQL
            # cleanup. Names alone cannot establish ownership of a remaining DB.
            database = get_db_name(name, team.team_id)
            role = generate_pg_username(name, team.team_id)
            if (
                system_ops._db_exists(client, settings, database)
                or system_ops._exec_sql(
                    client, settings, f"SELECT 1 FROM pg_roles WHERE rolname='{role}';"
                )
                == "1"
            ):
                raise ConflictError(
                    f"Verify leftover PostgreSQL resources for {name} before deleting this upgrade."
                )
            continue
        if container is not None:
            labels = container.labels
            origin = json.loads(labels.get(upgrade_acceptance.LABEL, "{}"))
            if (
                labels.get("oduflow.upgrade_attempt") != rid
                or (origin and origin.get("project") != path.name)
                or (containers.get(name) and containers[name] != container.id)
            ):
                raise ConflictError(f"Environment {name} has changed ownership.")
        else:
            marker = workspace / upgrade_acceptance.WORKSPACE_OWNER
            if (
                not marker.is_file()
                or marker.is_symlink()
                or json.loads(marker.read_text())
                != {"project": path.name, "attempt": rid}
            ):
                raise ConflictError(
                    f"Cannot verify ownership of leftover workspace {name}."
                )
        if any(
            other != name
            and get_db_name(other, team.team_id) == get_db_name(name, team.team_id)
            for other in live
        ):
            raise ConflictError(f"Another environment uses the database for {name}.")
        if env_ops.is_protected(settings, team, name):
            raise ConflictError(f"Environment {name} is protected.")
        require_no_recovery(team, name)
        environments.append(name)
    return {"project": path.name, "environments": environments, "templates": templates}


def delete_project(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    locks: LockManager,
    confirmed: str | None = None,
) -> dict[str, Any]:
    """Preview or execute exactly the confirmed set under the team's lifecycle lock."""
    with locks.team_lock(team.team_id, operation="delete upgrade"):
        if path.is_symlink() or not (path / "project.json").is_file():
            raise NotFoundError("Upgrade no longer exists.")
        for file in (path / "runs").glob("*/attempt.json"):
            if json.loads(file.read_text())["state"] in {
                "preparing",
                "launching",
                "running",
            }:
                inspect(path, file.parent.name)
        with upgrades.locked(path):
            plan = _cleanup_plan(settings, team, path)
            revision = hashlib.sha256(
                json.dumps(plan, sort_keys=True).encode()
            ).hexdigest()
            if confirmed is None:
                return {**plan, "revision": revision}
            if confirmed != revision:
                raise ConflictError(
                    "Upgrade resources changed. Review the deletion again."
                )
            for name in plan["environments"]:
                workspace = Path(team.workspaces_dir, name)
                workspace.mkdir(exist_ok=True)
                # Legacy workspaces need proof after their container is removed.
                upgrade_acceptance.record_workspace_owner(
                    workspace, path.name, name.rsplit("-", 1)[1]
                )
                env_ops.delete_environment(settings, team, name, upgrade_cleanup=True)
            for template in plan["templates"]:
                system_ops.delete_template(settings, team, template)
            # Keep the project discoverable if removing a report, archive or
            # checkout fails. The UI can retry even if Beads is already gone.
            for entry in path.iterdir():
                if entry.name in {"project.json", ".lock"}:
                    continue
                if entry.is_dir() and not entry.is_symlink():
                    shutil.rmtree(entry)
                else:
                    entry.unlink()
            (path / "project.json").unlink()
            (path / ".lock").unlink()
            path.rmdir()
            return plan

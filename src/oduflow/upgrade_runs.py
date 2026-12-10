"""A prepared clone accepts SQL before Odoo boots and one detached migration."""

from __future__ import annotations

import fcntl
import hashlib
import io
import json
import logging
import re
import shutil
import tarfile
import uuid
from pathlib import Path
from typing import Any

import docker
from oduflow import git_ops, upgrades
from oduflow.docker_ops import env_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import (
    BusyError,
    ConflictError,
    FlowError,
    NotFoundError,
    PrerequisiteNotMetError,
)
from oduflow.fsutil import atomic_write_private_json, copy_tenant_tree
from oduflow.locking import LockManager
from oduflow.naming import get_resource_name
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
        if not neutral.is_file():
            return 0
        return subprocess.run([sys.executable, str(neutral), db]).returncode
    code = neutralize()
    if code == 0 and check_data.is_file():
        code = data_check("before")
    if code == 0:
        code = subprocess.run(args).returncode
    if code == 0 and check_data.is_file():
        code = data_check("after")
    # Migration may create or re-enable records; verify.py runs ORM code.
    if code == 0:
        code = neutralize()
    check = root / "checks" / "verify.py"
    if code == 0 and check.is_file():
        with check.open() as script:
            code = subprocess.run(["/entrypoint.sh", "odoo", "shell", "-d", db,
                                   "--no-http"], stdin=script).returncode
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
) -> dict[str, Any]:
    project = json.loads((path / "project.json").read_text())
    template = project["template"]
    metadata = json.loads(Path(team.get_template_metadata_path(template)).read_text())
    branch, repo_url, extra_addons = upgrades.target_code(
        path, branch, repo_url, extra_addons
    )
    if metadata.get("extra_addons") and not extra_addons:
        raise ValueError("Supply the required target-version extra_addons branches.")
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
) -> dict[str, Any]:
    template = project["template"]
    env_name = f"upg-{run_id}"
    info = {
        "id": run_id,
        "env_name": env_name,
        "branch": branch,
        "task": task_id,
        "state": "preparing",
        "supports_data_checks": True,
        "created": upgrades.now(),
        "image": f"odoo:{project['target']}.0",
    }
    atomic_write_private_json(str(run / "attempt.json"), info)
    upgrades.record(path, "preparing", attempt=run_id, env_name=env_name)
    created = False
    try:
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
            env_vars=system_ops._template_env_vars(metadata, template) or None,
            upgrade_attempt=run_id,
        )
        created = True
        commit = git_ops.rev_parse(str(Path(result["workspace"], "repo")))
        info.update(
            state="prepared",
            container=result["container_id"],
            commit=commit,
            image_id=result["image_id"],
            extra_addon_revisions=result["extra_addon_revisions"],
            # Mail servers and payment providers are deactivated (env_ops).
            neutralized=True,
        )
    except Exception as exc:
        if created:
            # prepare_failed attempts are never finalized and the reaper skips
            # upgrade copies, so release the environment here.
            try:
                env_ops.delete_environment(settings, team, env_name)
            except Exception:
                logger.exception("Could not release upgrade copy %s", env_name)
        reason = (
            str(exc)
            if type(exc) is FlowError
            or isinstance(exc, (ConflictError, PrerequisiteNotMetError, BusyError))
            else type(exc).__name__
        )
        info.update(state="prepare_failed", finished=upgrades.now(), reason=reason)
        atomic_write_private_json(str(run / "attempt.json"), info)
        upgrades.record(
            path,
            "prepare_failed",
            attempt=run_id,
            error=type(exc).__name__,
            reason=reason,
        )
        raise
    atomic_write_private_json(str(run / "attempt.json"), info)
    upgrades.record(path, "prepared", attempt=run_id, commit=commit, neutralized=True)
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
            bundle = run / "inputs"
            if bundle.exists():
                shutil.rmtree(bundle)
            copy_tenant_tree(str(path / "work"), str(bundle))
            if any(p.is_symlink() for p in bundle.rglob("*")):
                raise ConflictError("Upgrade inputs must be regular files.")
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
                # The data check imports it to find stock views that kept an
                # old parent after the target declared them root templates.
                shutil.copyfile(
                    Path(__file__).with_name("upgrade_target_data.py"),
                    bundle / "oduflow_target_data.py",
                )
            atomic_write_private_json(
                str(bundle / "options.json"), {"modules": ",".join(names)}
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


def inspect(path: Path, run_id: str, log_offset: int | None = None) -> dict[str, Any]:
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
        if info["state"] in {
            "failed",
            "succeeded",
            "interrupted",
            "prepare_failed",
            "preparing",
        }:
            return _archived_output(run, info, log_offset)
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
            return {**info, "log": ""}
        tail = container.logs(tail=80).decode(errors="replace")[-20000:]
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
        if state != info["state"]:
            with (run / "execution.log").open("wb") as stream:
                for block in container.logs(stream=True, follow=False):
                    stream.write(block)
            info.update(state=state, finished=upgrades.now())
            atomic_write_private_json(str(run / "attempt.json"), info)
            upgrades.record_locked(
                path, state, attempt=run_id, exit_code=info.get("exit_code")
            )
            return _archived_output(run, info, log_offset)
    return {**info, "log": tail}


def finalize(
    settings: Settings,
    team: TeamSettings,
    path: Path,
    locks: LockManager,
    preview: bool,
) -> dict[str, Any]:
    """Release archived project attempts after acceptance, retaining the newest two live copies."""
    project = upgrades.detail(path)
    if project["state"] != "verified":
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
    result: dict[str, Any] = {
        "retained": [r["env_name"] for r in owned[-2:]],
        "eligible": [],
        "released": [],
        "skipped": {},
    }
    for run in owned[:-2]:
        name, rid = run["env_name"], upgrades.identifier(run["id"])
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
                result["released"].append(name)
                upgrades.record_locked(
                    path, "copy_released", attempt=rid, env_name=name, warnings=warnings
                )
    if not preview:
        upgrades.record(path, "final_cleanup", **result)
    return result

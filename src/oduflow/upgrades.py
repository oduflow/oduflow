"""Team-owned upgrade projects. Beads owns tasks; Docker owns execution."""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import shutil
import subprocess
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from oduflow import beads_install
from oduflow.errors import ConflictError, NotFoundError
from oduflow.fsutil import atomic_write_private_json, atomic_write_private_text
from oduflow.odoo_version import major_from_image_reference
from oduflow.settings import TeamSettings

GUIDES = Path(__file__).parent / "templates" / "upgrade_guides"


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def identifier(value: str) -> str:
    if not re.fullmatch(r"[a-f0-9]{16}", value):
        raise ValueError("Invalid upgrade or attempt ID.")
    return value


def directory(team: TeamSettings, upgrade_id: str) -> Path:
    path = Path(team.data_dir, "upgrades", identifier(upgrade_id))
    if not (path / "project.json").is_file():
        raise NotFoundError(f"Unknown upgrade {upgrade_id}")
    return path


@contextmanager
def locked(path: Path) -> Iterator[None]:
    with (path / ".lock").open("a") as stream:
        fcntl.flock(stream, fcntl.LOCK_EX)
        yield


def record(path: Path, event: str, **fields: Any) -> None:
    with locked(path):
        record_locked(path, event, **fields)


def record_locked(path: Path, event: str, **fields: Any) -> None:
    with (path / "events.jsonl").open("a", encoding="utf-8") as stream:
        stream.write(json.dumps({"time": now(), "event": event, **fields}) + "\n")
        stream.flush()
        os.fsync(stream.fileno())


def _bd(path: Path, *args: str, actor: str = "oduflow") -> str:
    binary = beads_install.binary()
    env = {
        "PATH": os.environ.get("PATH", os.defpath),
        "HOME": os.path.expanduser("~"),
        "DOLT_ROOT_PATH": str(path / ".dolt-config"),
        "BEADS_DIR": str(path / ".beads"),
        "DO_NOT_TRACK": "1",
        "GIT_AUTHOR_NAME": "Oduflow",
        "GIT_AUTHOR_EMAIL": "oduflow@localhost",
        "GIT_COMMITTER_NAME": "Oduflow",
        "GIT_COMMITTER_EMAIL": "oduflow@localhost",
        "GIT_CONFIG_COUNT": "1",
        "GIT_CONFIG_KEY_0": "core.hooksPath",
        "GIT_CONFIG_VALUE_0": os.devnull,
    }
    result = subprocess.run(
        [binary, "--actor", actor, *args],
        cwd=path,
        env=env,
        capture_output=True,
        text=True,
        timeout=90,
    )
    if result.returncode:
        raise ConflictError((result.stderr or result.stdout).strip()[-2000:])
    return result.stdout.strip()


def create(team: TeamSettings, template: str, target: int) -> dict[str, Any]:
    meta = Path(team.get_template_metadata_path(template))
    if not meta.is_file():
        raise NotFoundError(f"Unknown template {template}")
    source = major_from_image_reference(
        json.loads(meta.read_text()).get("odoo_image", "")
    )
    if source is None:
        raise ValueError(
            "The template metadata needs an identifiable Odoo source major."
        )
    if not 15 <= target <= 20 or target <= source:
        raise ValueError("Choose a newer target Odoo major between 15 and 20.")
    if target != source + 1:
        # One -u all migrates one major. Guides, mapping catalogs and data
        # checks exist per adjacent pair, so a jump would run without them.
        raise ValueError(
            f"Upgrade one major at a time: this template is Odoo {source}, so "
            f"choose target {source + 1}. After that upgrade is verified, save the "
            "upgraded copy as a template and create the next project from it."
        )
    upgrade_id = uuid.uuid4().hex[:16]
    path = Path(team.data_dir, "upgrades", upgrade_id)
    path.mkdir(parents=True, mode=0o700)
    try:
        for folder in ("runs", "work", ".dolt-config"):
            (path / folder).mkdir()
        _bd(path, "init", "--skip-hooks", "--skip-agents", "--prefix", "task")
        shutil.copyfile(GUIDES / "AGENTS.md", path / "AGENTS.md")
        info = {
            "id": upgrade_id,
            "template": template,
            "source": source,
            "target": target,
            "created": now(),
        }
        record(path, "created", template=template, target=target)
        atomic_write_private_json(str(path / "project.json"), info)
    except Exception:
        shutil.rmtree(path)
        raise
    return info


def target_code(
    path: Path,
    branch: str = "",
    repo_url: str = "",
    extras: dict[str, str] | None = None,
) -> tuple[str, str, dict[str, str]]:
    """Resolve the target checkout of an upgrade project.

    The project remembers its target branch, repository and extra addon
    branches, so later assessments and attempts use the same code without the
    agent repeating them. A value passed explicitly replaces the stored one
    and is remembered; an omitted one falls back to the stored value, then to
    the stock ``<target>.0`` branch and the template's repository.
    """
    from oduflow import extra_addons

    if branch:
        extra_addons.validate_branch_name(branch)
    if repo_url:
        from oduflow import git_ops

        git_ops.validate_repo_url(repo_url)
    with locked(path):
        info = json.loads((path / "project.json").read_text())
        stored = info.get("code", {})
        code: dict[str, Any] = {
            "branch": branch or stored.get("branch") or f"{info['target']}.0",
            "repo_url": repo_url or stored.get("repo_url", ""),
            "extra_addons": extras or stored.get("extra_addons", {}),
        }
        if code != stored and (branch or repo_url or extras or not stored):
            info["code"] = code
            atomic_write_private_json(str(path / "project.json"), info)
            # The repository URL stays out of the journal; the branch is enough
            # to explain which code later attempts used.
            record_locked(
                path,
                "target_code",
                branch=code["branch"],
                extra_addons=code["extra_addons"],
            )
    return code["branch"], code["repo_url"], dict(code["extra_addons"])


def projects(team: TeamSettings) -> list[dict[str, Any]]:
    base = Path(team.data_dir, "upgrades")
    return sorted(
        (json.loads(p.read_text()) for p in base.glob("*/project.json")),
        key=lambda p: p["created"],
        reverse=True,
    )


def task(
    path: Path,
    action: str,
    actor: str,
    issue: str = "",
    text: str = "",
    depends_on: str = "",
) -> Any:
    if not re.fullmatch(r"[\w.@-]{1,80}", actor) or actor.startswith("-"):
        raise ValueError("Provide a short stable agent name.")
    if action not in {
        "create",
        "list",
        "ready",
        "claim",
        "heartbeat",
        "reclaim",
        "comment",
        "block",
        "unblock",
        "close",
        "depend",
        "show",
    }:
        raise ValueError("Unknown task action.")
    if action not in {"create", "list", "ready"} and not re.fullmatch(
        r"task-[a-z0-9.]+", issue
    ):
        raise ValueError("Invalid Beads task ID.")
    if action in {"comment", "create"} and (
        not text.strip() or text.startswith("-") or len(text) > 4000
    ):
        raise ValueError("Provide task text (up to 4000 characters).")
    if action == "depend" and not re.fullmatch(r"task-[a-z0-9.]+", depends_on):
        raise ValueError("Provide the blocking task ID.")
    commands = {
        "create": ["create", text],
        "list": ["list", "--all", "--limit", "0"],
        "ready": ["ready"],
        "show": ["show", issue],
        "claim": ["update", issue, "--claim"],
        "heartbeat": ["heartbeat", issue],
        "reclaim": ["reclaim", "--id", issue, "--older-than", "0s"],
        "comment": ["comments", "add", issue, text],
        "block": ["update", issue, "--status", "blocked"],
        "unblock": ["update", issue, "--if-status", "blocked", "--status", "open"],
        "close": ["close", issue],
        "depend": ["dep", "add", issue, depends_on],
    }
    with locked(path):
        result = _bd(path, *commands[action], "--json", actor=actor)
        try:
            parsed: Any = json.loads(result)
        except ValueError:
            parsed = result
        if action == "create" and isinstance(parsed, dict):
            # The journal names the task the create produced.
            issue = str(parsed.get("id") or "")
        if action not in {"show", "ready", "list", "heartbeat"}:
            record_locked(
                path,
                "task_" + action,
                actor=actor,
                task=issue,
                text=text,
                depends_on=depends_on,
            )
    return parsed


def assessment_tasks(path: Path, topics: list[str]) -> dict[str, str]:
    """Reuse the Beads issue across scans, including a retry after a lost response."""
    with locked(path):
        issues = json.loads(_bd(path, "list", "--all", "--limit", "0", "--json")) or []
        known = {issue["title"]: issue["id"] for issue in issues}
        result = {}
        for topic in topics:
            title = "Preflight · " + topic
            if title not in known:
                issue = json.loads(
                    _bd(path, "create", title, "--json", actor="preflight")
                )
                known[title] = issue["id"]
                record_locked(
                    path, "task_create", task=issue["id"], text=title, actor="preflight"
                )
            result[topic] = known[title]
        return result


def detail(path: Path) -> dict[str, Any]:
    from oduflow import upgrade_runs

    info = json.loads((path / "project.json").read_text())
    runs = []
    for attempt in (path / "runs").glob("*/attempt.json"):
        run = json.loads(attempt.read_text())
        if run["state"] in {"preparing", "launching", "running"}:
            run = upgrade_runs.inspect(path, run["id"])
            run.pop("log", None)
        runs.append(run)
    runs.sort(key=lambda run: run["created"])
    with locked(path):
        events = [
            json.loads(line)
            for line in (path / "events.jsonl").read_text().splitlines()
        ]
    state = "created"
    if runs:
        state = runs[-1]["state"]
    if any(run["state"] in {"running", "launching", "preparing"} for run in runs):
        state = "in_progress"
    elif state == "succeeded":
        last = runs[-1]
        state = (
            "verified"
            if "all" in last["modules"] and "checks/verify.py" in last["inputs"]
            else "needs_verification"
        )
    return {
        **info,
        "state": state,
        "artifacts": ["AGENTS.md"]
        + sorted(
            str(p.relative_to(path / "work"))
            for p in (path / "work").rglob("*")
            if p.is_file()
            # Listed in the preflight summary, one file per scanned module.
            and not p.relative_to(path / "work").is_relative_to(PREFLIGHT_DETAILS)
        ),
        "tasks": task(path, "list", "dashboard"),
        "runs": runs,
        "events": events,
    }


def guide(source: int, target: int, module: str = "") -> str:
    path = GUIDES / f"{source}-to-{target}.md"
    text = (GUIDES / "AGENTS.md").read_text()
    if path.is_file():
        text += "\n" + path.read_text()
    catalog = GUIDES / "mappings" / f"{source}-to-{target}.json"
    if catalog.is_file():
        data = json.loads(catalog.read_text())
        text += f"\n## Upstream mappings for {source} to {target}\n"
        for kind in (
            "renamed_modules",
            "merged_modules",
            "renamed_models",
            "merged_models",
        ):
            for old, new in data.get(kind, {}).items():
                if not module or module in (old, new):
                    text += f"- {kind}: {old} → {new}\n"
        text += f"\nMapping source: {data['upstream']}\nMigration sources: {data['scripts']}\n"
        text += _data_mappings(data, module)
    else:
        text += (
            f"\nNo upstream mapping inventory is bundled for {source} to {target}.\n"
        )
    return "\n".join(
        (
            text,
            (GUIDES / "historical-patterns.md").read_text(),
            (GUIDES / "library-techniques.md").read_text(),
        )
    )


def _data_mappings(data: dict[str, Any], module: str) -> str:
    """Stock records whose identity, model or parent changes between the pair."""

    def owners(*names: str) -> set[str]:
        return {name.split(".", 1)[0] for name in names}

    lines = []
    for old, new in data.get("moved_xmlids", {}).items():
        if not module or module in owners(old, new):
            lines.append(f"- moved_xmlids: {old} → {new}")
    for xmlid, change in data.get("changed_xmlid_models", {}).items():
        if not module or module in owners(xmlid):
            lines.append(
                f"- changed_xmlid_models: {xmlid}: {change['from']} → {change['to']}"
            )
    for xmlid, parent in data.get("detached_views", {}).items():
        if not module or module in owners(xmlid, parent):
            lines.append(f"- detached_views: {xmlid} no longer extends {parent}")
    for old, new in data.get("replaced_views", {}).items():
        if not module or module in owners(old, new):
            lines.append(f"- replaced_views: {old} → {new}")
    if not lines:
        return ""
    sources = data.get("data_files", {})
    return (
        "\nStock data changes:\n"
        + "\n".join(lines)
        + "\n"
        + (
            f"Data file sources: {sources['source']} → {sources['target']}\n"
            if sources
            else ""
        )
    )


PREFLIGHT = "checks/preflight.json"
PREFLIGHT_DETAILS = "checks/preflight"
_PREFLIGHT_DETAIL = re.compile(r"checks/preflight/(?:source|target)/[\w.-]+\.json")
_AGENT_ARTIFACT = re.compile(
    r"(?:AGENTS\.md|pre\.py|migrations/[a-z][a-z0-9_]*/[0-9]+(?:\.[0-9]+)+/(?:pre|post|end)-[\w-]+\.py|(?:checks|decisions)/[\w-]+\.(?:md|py|sql|json))"
)
# Agent-authored files only. The preflight report is written by the system
# (save_preflight) and has no size cap: its size follows the codebase.
_AGENT_ARTIFACT_LIMIT = 1_000_000


def _store_locked(path: Path, name: str, content: str) -> str:
    dest = path / name if name == "AGENTS.md" else path / "work" / name
    dest.parent.mkdir(parents=True, exist_ok=True)
    digest = hashlib.sha256(content.encode()).hexdigest()
    saved = path / "revisions" / digest
    saved.parent.mkdir(exist_ok=True)
    if not saved.is_file():
        atomic_write_private_text(str(saved), content)
    atomic_write_private_text(str(dest), content)
    return digest


def preflight_json(value: Any) -> str:
    """Serialization shared by the files and the SHA-256 the summary records."""
    return json.dumps(value, sort_keys=True, indent=1)


def save_preflight(path: Path, summary: dict[str, Any], details: dict[str, Any]) -> str:
    """Replace the preflight summary and its per-module finding files.

    One journal event covers the whole report; the summary records each
    detail file's SHA-256, which is how an older detail revision is found.
    """
    with locked(path):
        folder = path / "work" / PREFLIGHT_DETAILS
        if folder.exists():
            shutil.rmtree(folder)
        for name, findings in sorted(details.items()):
            if not _PREFLIGHT_DETAIL.fullmatch(name):
                raise ValueError(f"Invalid preflight detail name {name}")
            _store_locked(path, name, preflight_json(findings))
        digest = _store_locked(path, PREFLIGHT, preflight_json(summary))
        record_locked(
            path, "artifact_saved", name=PREFLIGHT, sha256=digest, details=len(details)
        )
    return digest


def _detail_revision_known(
    path: Path, events: list[dict[str, Any]], name: str, revision: str
) -> bool:
    for event in events:
        if event.get("name") != PREFLIGHT:
            continue
        try:
            summary = json.loads((path / "revisions" / event["sha256"]).read_text())
            modules = (
                entry
                for side in summary["checkouts"].values()
                for entry in side["modules"].values()
            )
            if any(
                isinstance(m, dict)
                and m.get("detail") == name
                and m.get("detail_sha256") == revision
                for m in modules
            ):
                return True
        except (OSError, ValueError, KeyError, TypeError, AttributeError):
            continue
    return False


def artifact(
    path: Path, name: str, content: str | None = None, revision: str = ""
) -> str:
    """Plain files only; code is delivered into the disposable container."""
    detail = bool(_PREFLIGHT_DETAIL.fullmatch(name))
    if not detail and not _AGENT_ARTIFACT.fullmatch(name):
        raise ValueError(
            "Use pre.py, migrations/<module>/<version>/<phase>-<name>.py, checks/ or decisions/."
        )
    dest = path / name if name == "AGENTS.md" else path / "work" / name
    if revision:
        if content is not None or not re.fullmatch(r"[a-f0-9]{64}", revision):
            raise ValueError("Supply a saved SHA-256 revision to read.")
        with locked(path):
            with (path / "events.jsonl").open() as stream:
                events = [json.loads(line) for line in stream]
            known = any(
                event.get("name") == name and event.get("sha256") == revision
                for event in events
            ) or (detail and _detail_revision_known(path, events, name, revision))
            if not known:
                raise NotFoundError(f"Unknown revision for {name}")
            return (path / "revisions" / revision).read_text()
    if content is not None:
        if detail or name == PREFLIGHT:
            raise ValueError(
                "The preflight report is written by assess_upgrade; save notes under checks/ or decisions/."
            )
        if len(content.encode()) > _AGENT_ARTIFACT_LIMIT:
            raise ValueError("Upgrade artifact exceeds 1 MB.")
        with locked(path):
            digest = _store_locked(path, name, content)
            record_locked(path, "artifact_saved", name=name, sha256=digest)
            return content
    if not dest.is_file():
        raise NotFoundError(f"Unknown artifact {name}")
    return dest.read_text()


def mappings(
    team: TeamSettings,
    upgrade_id: str,
    module: str = "",
    decision: str = "",
    attempt_id: str = "",
) -> list[dict[str, Any]]:
    """Share a decision with other upgrades of the same version pair in this team."""
    path = directory(team, upgrade_id)
    project = json.loads((path / "project.json").read_text())
    shelf = Path(
        team.data_dir,
        "upgrade-knowledge",
        f"{project['source']}-to-{project['target']}",
    )
    if module and not re.fullmatch(r"[a-z][a-z0-9_]*", module):
        raise ValueError("Invalid module name.")
    if decision or attempt_id:
        if not module or not re.fullmatch(r"decisions/[\w-]+\.md", decision):
            raise ValueError("Supply the module and a saved decisions/<name>.md file.")
        attempt = path / "runs" / identifier(attempt_id) / "attempt.json"
        if not attempt.is_file():
            raise NotFoundError("Unknown attempt.")
        with locked(path):
            evidence = json.loads(attempt.read_text())
            if evidence["state"] not in {"failed", "succeeded", "interrupted"}:
                raise ConflictError(
                    "Inspect the finished attempt before recording its outcome."
                )
            note = artifact(path, decision)
            digest = hashlib.sha256(note.encode()).hexdigest()
            shelf.mkdir(parents=True, exist_ok=True)
            record_path = shelf / f"{module}.{upgrade_id}.{attempt_id}.{digest}.json"
            if not record_path.exists():
                entry = dict(
                    module=module,
                    upgrade=upgrade_id,
                    attempt=attempt_id,
                    outcome=evidence["state"],
                    decision=decision,
                    sha256=digest,
                    text=note,
                )
                atomic_write_private_json(str(record_path), entry)
                record_locked(
                    path,
                    "mapping_saved",
                    module=module,
                    attempt=attempt_id,
                    name=decision,
                    sha256=digest,
                )
    pattern = f"{module}.*.json" if module else "*.json"
    return [json.loads(p.read_text()) for p in sorted(shelf.glob(pattern))]

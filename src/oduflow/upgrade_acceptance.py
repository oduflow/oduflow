"""Bind a restored upgrade candidate to its source, inputs and measured differences."""

from __future__ import annotations

import ast
import fcntl
import gzip
import hashlib
import json
import os
import re
import subprocess
import tempfile
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import docker
from oduflow import (
    git_ops,
    production_registry,
    upgrade_inventory,
    upgrade_oasis,
    upgrade_preservation,
    upgrade_report,
    upgrades,
)
from oduflow.docker_ops import env_ops, system_ops
from oduflow.docker_ops.client import get_client
from oduflow.errors import ConflictError, NotFoundError
from oduflow.fsutil import atomic_write_private_json
from oduflow.naming import (
    get_team_network_name,
    normalize_env_vars,
    prod_env_name,
    validate_template_name,
)
from oduflow.settings import Settings, TeamSettings

ORIGIN = "upgrade_origin"
LABEL = "oduflow.upgrade_origin"
APPROVALS = "checks/changes.json"
ORIGIN_FILE = ".upgrade-origin.json"


WORKSPACE_OWNER = ".upgrade-owner.json"


def record_workspace_owner(workspace: Path, project: str, attempt: str) -> None:
    # Old workspaces can already contain user files. Create a private, unique
    # temporary file, then replace the marker without following an existing link.
    with tempfile.NamedTemporaryFile(dir=workspace, mode="w", delete=False) as tmp:
        try:
            json.dump({"project": project, "attempt": attempt}, tmp)
            tmp.flush()
            os.fsync(tmp.fileno())
            os.replace(tmp.name, workspace / WORKSPACE_OWNER)
        finally:
            Path(tmp.name).unlink(missing_ok=True)


def template_origin(team: TeamSettings, name: str) -> dict[str, Any]:
    folder = Path(team.get_template_dir(name))
    marker = folder / ORIGIN_FILE
    metadata = folder / "metadata.json"
    try:
        values = json.loads(metadata.read_text()) if metadata.is_file() else {}
    except (ValueError, UnicodeError):
        values = {}
    origin = values.get(ORIGIN, {}) if isinstance(values, dict) else {}
    if not os.path.lexists(marker) and not origin:
        return {}
    if (
        not isinstance(origin, dict)
        or not origin
        or marker.is_symlink()
        or not marker.is_file()
        or origin != json.loads(marker.read_text())
    ):
        raise ConflictError(
            f"Incomplete upgrade template {name}. Publish under a fresh name."
        )
    return origin


def publication_origin(team: TeamSettings, env: str, container: Any) -> dict[str, Any]:
    """Keep rehearsal copies identifiable through subsequent environment/template copies."""
    from oduflow import upgrade_runs

    labels = container.labels
    if not isinstance(labels, dict):
        return {}
    raw = labels.get(LABEL)
    if not raw:
        if labels.get("oduflow.upgrade_attempt") or re.fullmatch(
            r"upg-(?:check-)?[a-f0-9]{16}", env
        ):
            return {
                "project": "",
                "attempt": labels.get("oduflow.upgrade_attempt", ""),
                "candidate": False,
            }
        return {}
    origin = json.loads(raw)
    if not origin.get("project") or not labels.get("oduflow.upgrade_attempt"):
        return {**origin, "candidate": False}
    path = upgrades.directory(team, origin["project"])
    info = upgrade_runs.inspect(path, origin["attempt"])
    if info["state"] in {"preparing", "prepared", "launching", "running"}:
        raise ConflictError(
            "Wait for the upgrade attempt to finish before publishing its data."
        )
    return {
        **origin,
        "candidate": bool(
            origin.get("candidate")
            and info.get("release")
            and info["env_name"] == env
            and info.get("container") == container.id
            and info["state"] == "succeeded"
            and info["modules"] == ["all"]
        ),
    }


def stopped_source(
    client: Any, settings: Settings, team: TeamSettings, name: str
) -> dict[str, str] | None:
    from oduflow.docker_ops import production_ops

    container = production_ops._get_container(client, settings, team, name)
    if container is None or container.status != "exited":
        return None
    finished = container.attrs["State"].get("FinishedAt")
    if not finished:
        return None
    db = production_ops.prod_db_name(team, name)
    literal = "'" + db.replace("'", "''") + "'"
    counters = system_ops._exec_sql(
        client,
        settings,
        "SELECT json_build_array(datid, tup_inserted, tup_updated, tup_deleted, stats_reset,"
        f" pg_postmaster_start_time()) FROM pg_stat_database WHERE datname={literal} "
        "AND numbackends=0 AND current_setting('track_counts')='on'",
        container_name=settings.prod_db_container,
    ).strip()
    if not counters:
        return None
    # TRUNCATE, DDL and nextval need not increment the tuple counters. Also
    # fingerprint the entire scoped logical dump while all application writers
    # are stopped. The deterministic SQL stream is hashed inside PostgreSQL's
    # container and is never executed or saved.
    role = system_ops.scoped_dump_role(
        client,
        settings,
        team,
        prod_env_name(name),
        container_name=settings.prod_db_container,
    )
    pg = client.containers.get(settings.prod_db_container)
    result = pg.exec_run(
        [
            "bash",
            "-o",
            "pipefail",
            "-ec",
            'role=$1; db=$2; set --; case "$(pg_dump --help)" in '
            "*--restrict-key*) set -- --restrict-key=OduflowFingerprint;; esac; "
            'pg_dump -U "$role" "$@" --format=plain -- "$db" | sha256sum',
            "source-fingerprint",
            role,
            db,
        ]
    )
    checksum = (result.output or b"").split()
    if (
        result.exit_code
        or not checksum
        or not re.fullmatch(rb"[0-9a-f]{64}", checksum[0])
    ):
        raise ConflictError(
            "Could not fingerprint the stopped production database with its scoped role."
        )
    record = production_registry.get_production(team, name)
    return {
        "container": container.id,
        "finished": finished,
        "writes": counters,
        "database": checksum[0].decode("ascii"),
        "env_vars": hashlib.sha256(
            json.dumps(record.get("env_vars") or {}, sort_keys=True).encode()
        ).hexdigest(),
        "filestore": file_seal(Path(production_ops.prod_filestore_dir(team, name))),
    }


def digest(file: Path) -> str:
    result = hashlib.sha256()
    with file.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def generation(directory: Path) -> str:
    """Cheap generation identity for normal template swaps, including legacy imports."""
    stamp: list[Any] = []
    metadata = directory / "metadata.json"
    if metadata.is_file():
        values = json.loads(metadata.read_text())
        # Listing a template may recompute display sizes. Only its inputs and
        # provenance identify the generation that must be replayed.
        keys: tuple[str, ...] = (
            "snapshot_at",
            "sync_snapshot",
            "source_branch",
            "source_commit",
            "source_production",
            "stopped_source",
            "repo_url",
            "git_user",
            "odoo_image",
            "env_vars",
            "extra_addons",
            "extra_addon_revisions",
            ORIGIN,
        )
        if values.get("source") == "odoo.sh":
            keys += (
                "source",
                "source_revision",
                "source_repository",
                "odoo_version",
                "backup_datetime_utc",
            )
        stamp.append({k: values[k] for k in keys if k in values})
    for name in (
        "filestore",
        "dump.pgdump",
        "dump.sql",
        "db.dump",
        "dump.pgdump.gz",
        "dump.sql.gz",
        "db.dump.gz",
    ):
        p = directory / name
        if p.exists():
            st = p.stat()
            stamp.append((name, st.st_ino, st.st_size, st.st_mtime_ns))
    return hashlib.sha256(json.dumps(stamp, sort_keys=True).encode()).hexdigest()


def file_seal(store: Path) -> str:
    result = hashlib.sha256()
    if store.is_symlink() or not store.is_dir():
        raise ConflictError("Candidate filestore missing or symlinked.")
    for root, dirs, names in os.walk(store, onerror=_raise_walk_error):
        dirs.sort()
        for d in dirs:
            if (Path(root) / d).is_symlink():
                raise ConflictError("Symlink in candidate filestore.")
        for name in sorted(names):
            p = Path(root) / name
            if p.is_symlink() or not p.is_file():
                raise ConflictError("Non-regular file in candidate filestore.")
            result.update(
                os.fsencode(p.relative_to(store)) + b"\0" + bytes.fromhex(digest(p))
            )
    return result.hexdigest()


def _raise_walk_error(error: OSError) -> None:
    raise error


def seal(directory: Path) -> dict[str, str]:
    return {
        "dump": digest(directory / "dump.pgdump"),
        "filestore": file_seal(directory / "filestore"),
    }


def source_seal(team: TeamSettings, template: str) -> dict[str, str]:
    archive = Path(team.get_template_sql_path(template))
    if not archive.is_file() or archive.is_symlink():
        raise ConflictError(
            "Release requires a restorable source dump. Publish a fresh source template."
        )
    store = Path(team.get_template_filestore_path(template))
    return {
        "dump": digest(archive),
        "filestore": file_seal(store) if os.path.lexists(store) else "",
    }


@dataclass(frozen=True)
class Copy:
    project: str
    inventory: Path
    release: bool
    restore_dump: bool = False
    check_pair: bool = False
    reader: Path | None = None
    oasis_reader: Path | None = None
    preservation_reader: Path | None = None


def isolated_network(client: Any, settings: Settings, team: TeamSettings) -> str:
    """Only the team's release runners and development PostgreSQL join this internal bridge."""
    name = get_team_network_name(team.team_id, settings.prefix) + "-upgrade"
    labels = {settings.managed_label: "true", settings.team_label: team.team_id}
    try:
        network = client.networks.get(name)
    except docker.errors.NotFound:
        try:
            network = client.networks.create(
                name, driver="bridge", internal=True, labels=labels
            )
        except docker.errors.APIError as exc:
            if exc.status_code != 409:
                raise
            network = client.networks.get(name)
    network.reload()
    if not network.attrs.get("Internal") or not all(
        network.attrs.get("Labels", {}).get(k) == v for k, v in labels.items()
    ):
        raise ConflictError("Upgrade network identity or isolation changed.")
    pg = client.containers.get(settings.shared_db_container)
    if pg.id not in (network.attrs.get("Containers") or {}):
        try:
            network.connect(pg)
        except docker.errors.APIError:
            network.reload()
            if pg.id not in (network.attrs.get("Containers") or {}):
                raise
    return name


def capture(container: Any, db: str, dest: Path, reader: Path | None = None) -> None:
    """Stream gzip directly to the private project directory; never publish partial output."""
    api = container.client.api
    script = (reader or Path(upgrade_inventory.__file__)).read_text()
    command = api.exec_create(container.id, ["python3", "-c", script, db], user="odoo")[
        "Id"
    ]
    tmp = dest.with_suffix(".tmp")
    errors = b""
    try:
        with tmp.open("wb") as stream:
            for out, err in api.exec_start(command, stream=True, demux=True):
                if out:
                    stream.write(out)
                if err:
                    errors = (errors + err)[-2000:]
        if api.exec_inspect(command).get("ExitCode") != 0:
            raise ConflictError(
                "Upgrade inventory failed: " + errors.decode(errors="replace")
            )
        with gzip.open(tmp, "rt") as source:
            if json.loads(source.readline()).get("version") != 1:
                raise ConflictError("Invalid upgrade inventory.")
        tmp.replace(dest)
    finally:
        tmp.unlink(missing_ok=True)


def header(file: Path) -> dict[str, Any]:
    with gzip.open(file, "rt") as stream:
        value: dict[str, Any] = json.loads(stream.readline())
        return value


def inventory_digest(file: Path) -> str:
    result = hashlib.sha256()
    with gzip.open(file, "rb") as stream:
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            result.update(chunk)
    return result.hexdigest()


def rows(
    file: Path, schemas: dict[str, list[str]]
) -> Iterator[tuple[tuple[str, str], dict[str, Any]]]:
    with gzip.open(file, "rt") as stream:
        if json.loads(stream.readline()).get("version") != 1:
            raise ConflictError("Unknown inventory format.")
        table = ""
        fields: list[str] = []
        last = ("", "")
        for line in stream:
            item = json.loads(line)
            if item == ["end"] and not stream.read(1):
                return
            if item[0] == "table":
                _, table, fields = item
                schemas[table] = fields
                continue
            if item[0] != "row" or not table or len(item[2]) != len(fields):
                raise ConflictError("Malformed upgrade inventory.")
            key = (table, item[1])
            if key < last:
                raise ConflictError("Unsorted upgrade inventory.")
            last = key
            yield key, dict(zip(fields, item[2]))
    raise ConflictError("Truncated upgrade inventory.")


# Keep this list narrow. Attachments, access rules, external IDs, messages,
# relation tables and unregistered addon tables can all carry customer data.
_FRAMEWORK_TABLES = {
    "bus_bus",
    "ir_logging",
    "ir_model",
    "ir_model_constraint",
    "ir_model_fields",
    "ir_model_fields_selection",
    "ir_model_relation",
    "ir_module_category",
    "ir_module_module",
    "ir_module_module_dependency",
    "ir_module_module_exclusion",
}


class BusinessTables:
    """Accumulate counts during the existing merge, retaining only bounded ID samples."""

    def __init__(self) -> None:
        self.tables: dict[str, dict[str, Any]] = {}

    def table(self, name: str) -> dict[str, Any]:
        if name not in self.tables:
            self.tables[name] = {
                "source_rows": 0,
                "restored_rows": 0,
                "removed_rows": 0,
                "added_rows": 0,
                "changed_rows": 0,
                "examples": {"removed": [], "added": [], "changed": []},
                "source_filled": {},
                "restored_filled": {},
                "changed_fields": {},
            }
        return self.tables[name]

    def observe(self, name: str, side: str, values: dict[str, Any]) -> None:
        counts = self.table(name)
        counts[side + "_rows"] += 1
        filled = counts[side + "_filled"]
        for field, value in values.items():
            if value is not None:
                filled[field] = filled.get(field, 0) + 1

    def event(self, key: tuple[str, str], what: str) -> None:
        table, rid = key
        counts = self.tables[table]
        counts[what + "_rows"] += 1
        examples = counts["examples"][what]
        if len(examples) < 5:
            examples.append(rid)

    def finish(
        self,
        source: dict[str, list[str]],
        restored: dict[str, list[str]],
        source_header: dict[str, Any],
        restored_header: dict[str, Any],
    ) -> dict[str, Any]:
        source_transient = set(source_header.get("transient_tables", ()))
        restored_transient = set(restored_header.get("transient_tables", ()))
        if (
            "persistent_tables" in source_header
            and "persistent_tables" in restored_header
        ):
            # An old wizard can leave a physical table behind after its model is removed.
            # A source table of unknown purpose still belongs in the business report.
            restored_transient.update(
                source_transient.difference(restored_header["persistent_tables"])
            )
        result = {}
        for name in sorted(source.keys() | restored.keys()):
            if (
                name in _FRAMEWORK_TABLES
                or name in {"@large_objects", "@filestore"}
                or name.startswith("@sequence/")
            ):
                continue
            if (name not in source or name in source_transient) and (
                name not in restored or name in restored_transient
            ):
                continue
            counts = self.table(name)
            before, after = set(source.get(name, [])), set(restored.get(name, []))
            counts.update(
                source_present=name in source,
                restored_present=name in restored,
                row_delta=counts["restored_rows"] - counts["source_rows"],
            )
            old = counts.pop("source_filled")
            new = counts.pop("restored_filled")
            modified = counts.pop("changed_fields")
            counts["columns"] = {
                field: {
                    "source_filled": old.get(field, 0),
                    "restored_filled": new.get(field, 0),
                    "changed_rows": modified.get(field, 0),
                    "schema": "added"
                    if field not in before
                    else "removed"
                    if field not in after
                    else "retained",
                }
                for field in sorted(before | after)
                if field in modified
                or (field in before) != (field in after)
                or old.get(field, 0) != new.get(field, 0)
            }
            result[name] = counts
        return result


def table_sections(
    tables: dict[str, Any],
    source: dict[str, Any],
    restored: dict[str, Any],
    evidence_hooks: dict[str, str],
) -> dict[str, Any]:
    # A missing registry in an older inventory cannot establish that a table is unowned.
    classified = "persistent_tables" in source and "persistent_tables" in restored
    models = set(source.get("persistent_tables", ())) | set(
        restored.get("persistent_tables", ())
    )
    business, evidence = {}, {}
    for name, counts in tables.items():
        if (
            classified
            and name in evidence_hooks
            and name not in models
            and counts["source_present"] is False
            and counts["restored_present"] is True
        ):
            evidence[name] = {**counts, "migration_hook": evidence_hooks[name]}
        else:
            business[name] = counts
    sections = {}
    for kind, group in (("business", business), ("evidence", evidence)):
        sections[kind + "_tables"] = group
        sections[kind + "_summary"] = {
            "tables": len(group),
            **{
                metric: sum(t[metric] for t in group.values())
                for metric in (
                    "source_rows",
                    "restored_rows",
                    "row_delta",
                    "added_rows",
                    "removed_rows",
                    "changed_rows",
                )
            },
        }
    return sections


def differences(
    before: Path,
    after: Path,
    *,
    business: bool = False,
    oasis: bool = False,
    evidence_hooks: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Merge ordered streams. Additions are allowed. Every lost or changed source value counts."""
    changes: dict[str, Any] = {}
    hashes: dict[str, Any] = {}
    problems: dict[str, int] = {}
    source_schema: dict[str, list[str]] = {}
    restored_schema: dict[str, list[str]] = {}
    summary = BusinessTables() if business or oasis else None

    def record(name: str, key: str, old: Any, new: Any) -> None:
        group = changes.setdefault(name, {"count": 0, "examples": []})
        group["count"] += 1
        if len(group["examples"]) < 5:
            group["examples"].append(key)
        if name not in hashes:
            hashes[name] = hashlib.sha256()
        hashes[name].update(
            json.dumps([key, old, new], sort_keys=True).encode() + b"\n"
        )

    def checked(
        file: Path, side: str, schemas: dict[str, list[str]]
    ) -> Iterator[tuple[tuple[str, str], dict[str, Any]]]:
        for key, values in rows(file, schemas):
            if summary:
                summary.observe(key[0], side, values)
            content = values.get("@bytes") or ""
            if content.startswith("!"):
                reason = side + ": " + content[1:]
                problems[reason] = problems.get(reason, 0) + 1
            yield key, values

    target = checked(after, "restored", restored_schema)
    dest = next(target, None)
    for key, old in checked(before, "source", source_schema):
        while dest is not None and dest[0] < key:
            if summary:
                summary.event(dest[0], "added")
            dest = next(target, None)
        table, rid = key
        if dest is None or dest[0] != key:
            record(table + "/@row", rid, old, None)
            if summary:
                summary.event(key, "removed")
            continue
        new = dest[1]
        for field, value in old.items():
            if new.get(field) != value:
                record(table + "/" + field, rid, value, new.get(field))
        if summary and old != new:
            modified = summary.tables[table]["changed_fields"]
            changed = False
            for field in old.keys() | new.keys():
                if old.get(field) != new.get(field):
                    modified[field] = modified.get(field, 0) + 1
                    changed = True
            if changed:
                summary.event(key, "changed")
        dest = next(target, None)
    while dest is not None:
        if summary:
            summary.event(dest[0], "added")
        dest = next(target, None)
    for table, fields in source_schema.items():
        if table not in restored_schema:
            record("@schema/" + table, table, fields, None)
            continue
        for field in sorted(set(fields) - set(restored_schema[table])):
            record("@schema/" + table, field, field, None)
    for name, h in hashes.items():
        changes[name]["sha256"] = h.hexdigest()
    report: dict[str, Any] = {"changes": changes, "unreadable_attachments": problems}
    if summary:
        if oasis:
            source_counts = {}
            for model, rules in upgrade_oasis.RULES.items():
                table = model.replace(".", "_")
                filled = summary.table(table)["source_filled"]
                for field in rules:
                    source_counts[f"{model}/{field}"] = (
                        filled.get(field, 0)
                        if field in source_schema.get(table, ())
                        else None
                    )
            report["oasis_source_counts"] = source_counts
        source, restored = header(before), header(after)
        tables = summary.finish(source_schema, restored_schema, source, restored)
        report.update(table_sections(tables, source, restored, evidence_hooks or {}))
    return report


def script_inputs(folder: Path) -> dict[str, str]:
    return {
        p.relative_to(folder).as_posix(): digest(p)
        for p in folder.rglob("*")
        if p.is_file()
        and (
            p.relative_to(folder).parts[0] == "migrations"
            or p.relative_to(folder).as_posix()
            in (
                "pre.py",
                "checks/verify.py",
                "checks/module-plan.json",
                upgrades.PREFLIGHT,
            )
        )
    }


def module_plan_revision(path: Path) -> str:
    file = path / "work/checks/module-plan.json"
    return digest(file) if file.is_file() else ""


def read_module_plan(file: Path) -> dict[str, Any]:
    plan = json.loads(file.read_text()) if file.is_file() else {}
    if not isinstance(plan, dict) or any(
        not isinstance(plan.get(key, {}), dict)
        for key in (
            "receivers",
            "pending",
            "coverage",
            "omit_extra_addons",
            "source_freeze",
            "evidence_tables",
        )
    ):
        raise ValueError("checks/module-plan.json must contain named objects.")
    for key in ("receivers", "coverage", "omit_extra_addons"):
        if any(
            not isinstance(value, str) or not value.strip()
            for value in plan.get(key, {}).values()
        ):
            raise ValueError(
                f"Every {key} entry in checks/module-plan.json needs a nonempty string."
            )
    if any(not isinstance(value, dict) for value in plan.get("pending", {}).values()):
        raise ValueError(
            "Every pending module needs a decision in checks/module-plan.json."
        )
    root = file.parent.parent.resolve()
    for name, hook in plan.get("evidence_tables", {}).items():
        if not (
            name
            and isinstance(hook, str)
            and upgrades.MIGRATION_HOOK.fullmatch(hook)
            and (root / hook).resolve() == root / hook
            and (root / hook).is_file()
        ):
            raise ValueError(
                "Each evidence_tables entry must name an exact table and its existing migration hook."
            )
    upgrade_oasis.crosswalks(plan.get("oasis_crosswalks", {}))
    return plan


def module_outcomes(
    source: dict[str, Any],
    restored: dict[str, Any],
    preflight: dict[str, Any],
    plan: dict[str, Any],
    major: int,
    changes: dict[str, Any],
) -> tuple[dict[str, str], list[str]]:
    receivers = {}
    unresolved = []
    for name in sorted(source["installed"].keys() | source["pending"].keys()):
        receiver = plan.get("receivers", {}).get(
            name, preflight["installed"].get(name, {}).get("target", name)
        )
        decision = plan.get("pending", {}).get(name, {})
        removed = decision.get("outcome") == "uninstalled"
        version = restored["installed"].get(receiver)
        if removed and name in restored["installed"]:
            unresolved.append(name)
        elif (receiver != name or not removed) and not (version or "").startswith(
            f"{major}."
        ):
            unresolved.append(name)
        if receiver != name or name in source["pending"]:
            receivers[name] = (
                receiver if not removed or receiver != name else "(uninstalled)"
            )
            evidence = [
                name,
                source["installed"].get(name),
                source["pending"].get(name),
                receiver,
                version,
                decision,
            ]
            changes["modules/" + name] = {
                "count": 1,
                "examples": [receivers[name]],
                "sha256": hashlib.sha256(
                    json.dumps(evidence, sort_keys=True).encode()
                ).hexdigest(),
            }
    return receivers, unresolved


def integration_mismatches(
    before: dict[str, Any], after: dict[str, Any], pair: tuple[int, int]
) -> list[str]:
    """Release copies keep production mail and payment behavior, including the 19→20 state split."""
    failures = []
    for table, records in before.items():
        target_table = (
            "payment_provider"
            if table == "payment_acquirer" and pair == (15, 16)
            else table
        )
        for rid, fields in records.items():
            expected = fields.copy()
            if table == "payment_provider" and pair == (19, 20):
                old_state = expected.pop("state")
                expected.update(
                    active=old_state != "disabled", is_live=old_state == "enabled"
                )
                if old_state == "disabled" and "is_published" in expected:
                    expected["is_published"] = False
            actual = after.get(target_table, {}).get(rid, {})
            for key, value in expected.items():
                if (
                    key not in actual
                    or bool(actual[key]) != bool(value)
                    or (key == "state" and actual[key] != value)
                ):
                    failures.append(f"{target_table}/{rid}/{key}")
    return failures


def assertion_lines(file: Path) -> set[int]:
    if not file.is_file():
        return set()
    tree = ast.parse(file.read_text())
    return {
        n.lineno
        for n in ast.walk(tree)
        if isinstance(n, (ast.Assert, ast.If))
        and any(isinstance(i, ast.Name) for i in ast.walk(n.test))
        and (
            isinstance(n, ast.Assert)
            or any(isinstance(i, ast.Raise) for i in ast.walk(n))
        )
    }


def verify_business(
    container: Any, file: Path, database: str, required_lines: set[int]
) -> None:
    """Require Odoo shell to finish and at least one assertion to execute on the restore."""
    source = file.read_text()
    lines = assertion_lines(file)
    marker = "verified-" + uuid.uuid4().hex
    script = f"""
import sys
_checked_lines = set()
_database_calls = 0
env = env(context={{**env.context, "oduflow_independent_restore": True}})
_cursor = env.cr
_cursor_type = type(_cursor)
_execute = _cursor_type.execute
def _count_execute(cursor, *args, **kwargs):
    global _database_calls
    if cursor is _cursor:
        _database_calls += 1
    return _execute(cursor, *args, **kwargs)
def _trace_check(frame, event, arg):
    if frame.f_code.co_filename == 'checks/verify.py' and event == 'line':
        _checked_lines.add(frame.f_lineno)
    return _trace_check
_cursor_type.execute = _count_execute
try:
    sys.settrace(_trace_check)
    exec(compile({source!r}, 'checks/verify.py', 'exec'), globals())
finally:
    sys.settrace(None)
    _cursor_type.execute = _execute
if not _database_calls:
    raise ValueError('Business verification must query the restored database')
if not _checked_lines.intersection({lines!r}) or not {required_lines!r}.issubset(_checked_lines):
    raise ValueError('Required business assertions did not execute on the restored database')
print({marker!r})
"""
    # The script may be up to 1 MB, above Linux's per-argument size limit.
    with tempfile.NamedTemporaryFile(mode="w", dir=file.parents[2]) as runner:
        runner.write(script)
        runner.flush()
        system_ops._copy_file_to_container(
            container, runner.name, "/tmp", archive_name="oduflow_verify.py", mode=0o644
        )
    output = _checked(
        container,
        [
            "sh",
            "-c",
            'exec /entrypoint.sh odoo shell -d "$1" --no-http --max-cron-threads=0 < /tmp/oduflow_verify.py',
            "verify",
            database,
        ],
    )
    if marker.encode() not in output.splitlines():
        raise ConflictError(
            "Business verification did not finish on the independent restore."
        )


def matches_project(project: dict[str, Any], attempt: dict[str, Any]) -> bool:
    return bool(
        project.get("code") == attempt["code"]
        and (project.get("target_image") or f"odoo:{project['target']}.0")
        == attempt["image"]
    )


def verify_oasis(container: Any, run: Path, database: str) -> dict[str, Any]:
    folder = "/tmp/oduflow-oasis"
    _checked(container, ["mkdir", "-p", folder])
    files = [run / upgrade_oasis.BASELINE, run / "inputs" / upgrade_oasis.SCRIPT]
    plan = run / "inputs/checks/module-plan.json"
    if plan.is_file():
        files.append(plan)
    for file in files:
        system_ops._copy_file_to_container(container, str(file), folder, mode=0o644)
    command = (
        f"from pathlib import Path; import runpy; "
        f"runpy.run_path('{folder}/{upgrade_oasis.SCRIPT}')['run_restored'](env, Path('{folder}'))"
    )
    output = _checked(
        container,
        [
            "sh",
            "-ec",
            'printf "%s\\n" "$2" | /entrypoint.sh odoo shell -d "$1" --no-http --max-cron-threads=0',
            "oasis",
            database,
            command,
        ],
    )
    results = [
        line.removeprefix(upgrade_oasis.MARKER.encode())
        for line in output.splitlines()
        if line.startswith(upgrade_oasis.MARKER.encode())
    ]
    if len(results) != 1:
        raise ConflictError("OASIS checks did not finish on the independent restore.")
    checks = json.loads(results[0])
    expected = {
        f"{model}/{field}"
        for model, rules in upgrade_oasis.RULES.items()
        for field in rules
    }
    if not isinstance(checks, dict) or set(checks) != expected:
        raise ConflictError(
            "Incomplete OASIS result. Prepare a fresh 19 to 20 release."
        )
    return checks


def verify_preservation(container: Any, run: Path, database: str) -> dict[str, Any]:
    folder = upgrade_preservation.RESTORE_FOLDER
    _checked(container, ["mkdir", "-p", folder])
    source = run / upgrade_preservation.BASELINE
    reader = run / "inputs" / upgrade_preservation.SCRIPT
    for file in (source, reader, run / "inputs/options.json"):
        system_ops._copy_file_to_container(container, str(file), folder, mode=0o644)
    command = (
        f"from pathlib import Path; import runpy; p=Path('{folder}'); "
        f"runpy.run_path(str(p/'{upgrade_preservation.SCRIPT}'))['run_target'](env,p)"
    )
    guard = run / ".checking-preservation"
    # A reader can follow this independent restore while the migration attempt is terminal.
    # The OS releases the lock even if the accepting server is killed.
    with guard.open("w") as marker:
        fcntl.flock(marker, fcntl.LOCK_EX)
        try:
            marker.write(container.id)
            marker.flush()
            output = _checked(
                container,
                [
                    "sh",
                    "-ec",
                    'printf "%s\\n" "$2" | /entrypoint.sh odoo shell -d "$1" --no-http --max-cron-threads=0',
                    "preservation",
                    database,
                    command,
                ],
            )
        finally:
            guard.unlink(missing_ok=True)
    prefix = upgrade_preservation.MARKER.encode()
    lines = [
        line[len(prefix) :] for line in output.splitlines() if line.startswith(prefix)
    ]
    if len(lines) != 1:
        raise ConflictError(
            "Preservation checks did not finish on the independent restore."
        )
    checks = json.loads(lines[0])
    if not isinstance(checks, dict) or set(checks) != set(header(source)["groups"]):
        raise ConflictError("Incomplete independent preservation results.")
    for check in checks.values():
        if not isinstance(check, dict) or not isinstance(check.get("failures"), dict):
            raise ConflictError("Incomplete independent preservation counts.")
        failures = check["failures"]
        if (
            any(
                type(n) is not int or n < 0
                for n in (check.get("checked"), check.get("matched"))
            )
            or any(type(n) is not int or n < 1 for n in failures.values())
            or check.get("repaired") != 0
            or check["checked"] != check["matched"] + sum(failures.values())
            or not isinstance(check.get("examples"), dict)
            or set(check["examples"]) != set(failures)
            or any(
                not isinstance(ids, list)
                or not 1 <= len(ids) <= min(8, failures[reason])
                or any(type(i) is not int for i in ids)
                for reason, ids in check["examples"].items()
            )
            or check.get("status")
            != (
                "needs_review"
                if failures
                else "passed"
                if check["checked"]
                else "no_data"
            )
        ):
            raise ConflictError("Inconsistent independent preservation counts.")
    return checks


def verified_removals(report: dict[str, Any]) -> dict[str, list[str]]:
    """Only retire a physical column whose entire non-null population has an active receiver."""
    verified: dict[str, list[str]] = {}
    checks = [(name, name, check) for name, check in report["oasis_checks"].items()]
    for rule, column_path in (
        ("timesheet_billing", "account.analytic.line/timesheet_invoice_type"),
        ("leave_carryover", "hr.leave.accrual.level/postpone_max_days"),
    ):
        if check := report.get("preservation_checks", {}).get(rule):
            checks.append((column_path, rule, check))
    for name, rule, check in checks:
        model, field = name.split("/")
        table = model.replace(".", "_")
        summary = report["business_tables"].get(table, {})
        column = summary.get("columns", {}).get(field, {})
        if (
            check["status"] == "passed"
            and summary.get("restored_present")
            and column.get("schema") == "removed"
            and column["source_filled"] == check["matched"] == check["checked"] > 0
        ):
            verified.setdefault(f"{table}/{field}", []).append(rule)
    for table, summary in report["business_tables"].items():
        dropped = {
            f"{table}/{f}": c
            for f, c in summary["columns"].items()
            if c["schema"] == "removed"
        }
        # A NULL can inherit a default. Checking the explicit values does
        # not establish the old fallback for the remaining records.
        if dropped and all(
            k in verified and c["source_filled"] == summary["source_rows"]
            for k, c in dropped.items()
        ):
            verified["@schema/" + table] = [verified[k][0] for k in dropped]
    return verified


def preservation_decisions(
    report: dict[str, Any], baseline: str, restored: str
) -> list[str]:
    """Only business choices can use the existing fingerprint and executed-assertion review."""
    policies = {
        "tax_closing": {
            "payable_invalid_account",
            "receivable_invalid_account",
            "payable_ambiguous_return_or_accounts",
            "receivable_ambiguous_return_or_accounts",
            "payable_account_differs",
            "receivable_account_differs",
        },
        "asset_accounts": {
            "purchase_validation_policy_changed",
            "creation_cannot_be_disabled",
        },
        "indian_payroll_tds": {"withholding_calculation_needs_approval"},
        "website_links": {
            field + "_website_scope_changed" for field in upgrade_preservation.SOCIAL
        },
    }
    hard_failures = []
    for name, check in report["preservation_checks"].items():
        for reason, count in check["failures"].items():
            if reason not in policies.get(name, set()):
                if name not in hard_failures:
                    hard_failures.append(name)
                continue
            key = f"@preservation/{name}/{reason}"
            report["changes"][key] = {
                "count": count,
                "examples": check["examples"][reason],
                "sha256": hashlib.sha256(
                    json.dumps([key, baseline, restored, count]).encode()
                ).hexdigest(),
            }
    return hard_failures


def current(path: Path) -> dict[str, Any] | None:
    receipt = path / "accepted.json"
    if not receipt.is_file():
        return None
    data: dict[str, Any] = json.loads(receipt.read_text())
    project = json.loads((path / "project.json").read_text())
    base = path.parents[1] / "templates"
    reviews = path / "work" / APPROVALS
    if (
        not matches_project(project, data)
        or (
            (project.get("source"), project.get("target")) == (19, 20)
            and not all(
                data.get(k)
                for k in (
                    "oasis_baseline",
                    "oasis_reader",
                    "preservation_baseline",
                    "preservation_reader",
                )
            )
        )
        or script_inputs(path / "work") != data["scripts"]
        or (digest(reviews) if reviews.exists() else "") != data["reviews"]
        or generation(base / validate_template_name(data["candidate"]))
        != data["generation"]
        or generation(base / validate_template_name(project["template"]))
        != data["source_generation"]
    ):
        return None
    return data


def require_candidate(team: TeamSettings, name: str) -> dict[str, Any] | None:
    """Check each upgrade in the lineage. Ordinary templates have no receipt."""
    first = None
    visited = set()
    while origin := template_origin(team, name):
        if name in visited or not origin.get("candidate"):
            raise ConflictError(
                "This upgrade copy is a draft. Use an independently verified candidate template."
            )
        visited.add(name)
        path = upgrades.directory(team, origin["project"])
        receipt = current(path)
        if (
            not receipt
            or receipt["attempt"] != origin["attempt"]
            or receipt["candidate"] != name
        ):
            raise ConflictError(
                f"Upgrade template {name} has no current acceptance. Repeat verification."
            )
        if seal(Path(team.get_template_dir(name))) != receipt["seal"]:
            raise ConflictError(f"Verified dump or filestore of {name} changed.")
        if first is None:
            first = receipt
        name = json.loads((path / "project.json").read_text())["template"]
        if source_seal(team, name) != receipt["source_seal"]:
            raise ConflictError("The source snapshot has changed since acceptance.")
    return first


def read_report(
    path: Path,
    rid: str,
    offset: int,
    limit: int,
    section: str = "changes",
    table: str = "",
) -> dict[str, Any]:
    report_file = path / "runs" / upgrades.identifier(rid) / "acceptance-report.json"
    if not report_file.is_file():
        raise NotFoundError("Run accept_upgrade to produce the comparison.")
    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError("Use a nonnegative offset and a limit between 1 and 200.")
    report = json.loads(report_file.read_text())
    sections = {
        k: report.pop(k)
        for k in (
            "changes",
            "business_tables",
            "evidence_tables",
            "oasis_checks",
            "preservation_checks",
        )
        if k in report
    }
    unexplained = set(report.pop("unexplained"))
    if section not in {
        "changes",
        "business_tables",
        "evidence_tables",
        "columns",
        "oasis_checks",
        "preservation_checks",
    }:
        raise ValueError(
            "Choose changes, business_tables, evidence_tables, columns, oasis_checks or preservation_checks."
        )
    if bool(table) != (section == "columns"):
        raise ValueError(
            "Supply the business table or evidence table name only with section=columns."
        )
    available = ("business_tables" if section == "columns" else section) in sections
    data = sections.get(section, {})
    if section == "columns" and available:
        counts = sections["business_tables"].get(
            table, sections.get("evidence_tables", {}).get(table)
        )
        if counts is None:
            raise ValueError(
                f"No business table or evidence table {table!r} in this comparison."
            )
        data = counts["columns"]
    keys = sorted(data)
    if section in {"business_tables", "evidence_tables"}:
        keys.sort(
            key=lambda k: (
                not data[k]["removed_rows"],
                not data[k]["changed_rows"],
                not data[k]["columns"],
                not data[k]["added_rows"],
            )
        )
    if section in {"oasis_checks", "preservation_checks"}:
        keys.sort(key=lambda k: data[k]["status"] != "needs_review")
    page = {k: data[k] for k in keys[offset : offset + limit]}
    if section == "changes":
        page = {k: {**v, "requires_review": k in unexplained} for k, v in page.items()}
    if section in {"business_tables", "evidence_tables"}:
        page = {
            k: {
                **{f: count for f, count in v.items() if f != "columns"},
                "column_count": len(v["columns"]),
            }
            for k, v in page.items()
        }
    return {
        **report,
        "sections": {k: len(v) for k, v in sections.items()},
        "available": available,
        "total": len(keys),
        "unexplained": len(unexplained),
        section: page,
    }


def validate_runtime(info: dict[str, Any], result: dict[str, Any]) -> None:
    commit = git_ops.rev_parse(str(Path(result["workspace"], "repo")))
    if (
        commit != info["commit"]
        or result["image_id"] != info["image_id"]
        or result["extra_addon_revisions"] != info["extra_addon_revisions"]
    ):
        raise ConflictError(
            "Restored candidate checkout, extra addons or image differs from the migration."
        )


def verify_runner_code(container: Any, info: dict[str, Any]) -> None:
    expected = {
        "/mnt/extra-addons": info["commit"],
        **{
            "/mnt/extra-addons-" + name: sha
            for name, sha in info["extra_addon_revisions"].items()
        },
    }
    mounts = {m["Destination"]: m for m in container.attrs["Mounts"]}
    if container.attrs["Image"] != info["image_id"]:
        raise ConflictError("Release runner image changed.")
    for destination, sha in expected.items():
        mount = mounts.get(destination)
        if not mount or mount["RW"] or git_ops.rev_parse(mount["Source"]) != sha:
            raise ConflictError("Release checkout changed. Prepare a fresh attempt.")
        changed = subprocess.run(
            [
                "git",
                "--no-optional-locks",
                "-C",
                mount["Source"],
                "status",
                "--porcelain",
                "--ignored",
            ],
            env={**os.environ, **git_ops.git_config_env()},
            capture_output=True,
            check=True,
            timeout=60,
        )
        if changed.stdout:
            raise ConflictError(
                "Release checkout has uncommitted files. Prepare from committed code."
            )


def accept(
    settings: Settings, team: TeamSettings, path: Path, rid: str, candidate: str
) -> dict[str, Any]:
    """Caller holds the team gate across publication, independent restore and verification."""
    from oduflow import upgrade_runs

    validate_template_name(candidate)
    info = upgrade_runs.inspect(path, rid)
    run = path / "runs" / rid
    if not (
        info["state"] == "succeeded"
        and info.get("release")
        and info["modules"] == ["all"]
        and assertion_lines(run / "inputs/checks/verify.py")
    ):
        raise ConflictError(
            "Acceptance needs a successful isolated release run of all modules and business assertions."
        )
    project = json.loads((path / "project.json").read_text())
    code = info["code"]
    scripts = script_inputs(run / "inputs")
    oasis_pair = (project["source"], project["target"]) == (19, 20)
    if oasis_pair and (
        not info.get("oasis_reader")
        or info["inputs"].get(upgrade_oasis.SCRIPT) != info["oasis_reader"]
        or not (run / upgrade_oasis.BASELINE).is_file()
        or digest(run / upgrade_oasis.BASELINE) != info.get("oasis_baseline")
    ):
        raise ConflictError(
            "Missing or changed OASIS source evidence. Prepare a fresh 19 to 20 release."
        )
    if oasis_pair and (
        not info.get("preservation_reader")
        or info["inputs"].get(upgrade_preservation.SCRIPT)
        != info["preservation_reader"]
        or not (run / upgrade_preservation.BASELINE).is_file()
        or digest(run / upgrade_preservation.BASELINE)
        != info.get("preservation_baseline")
    ):
        raise ConflictError(
            "Missing or changed preservation evidence. Prepare a fresh 19 to 20 release."
        )
    if (
        scripts != script_inputs(path / "work")
        or not matches_project(project, info)
        or digest(run / "source.jsonl.gz") != info["baseline"]
        or (
            info["pair_checks"]
            and digest(run / "source-data.json") != info["pair_baseline"]
        )
        or any(digest(run / "inputs" / k) != v for k, v in info["inputs"].items())
    ):
        raise ConflictError(
            "The project's code or migration inputs changed. Prepare a fresh attempt."
        )
    src = Path(team.get_template_dir(project["template"]))
    if (
        generation(src) != info["source_generation"]
        or source_seal(team, project["template"]) != info["source_seal"]
    ):
        raise ConflictError("Source template changed. Reassess and replay.")
    require_candidate(team, project["template"])
    dest = Path(team.get_template_dir(candidate))
    marker = {"project": path.name, "attempt": rid, "candidate": True}
    migrated = run / "migrated.jsonl.gz"
    if not migrated.is_file() or inventory_digest(migrated) != info.get(
        "migrated_inventory"
    ):
        raise ConflictError("The completed release inventory is missing or changed.")
    if not dest.exists():
        system_ops.publish_env_as_template(
            settings, team, info["env_name"], template_name=candidate
        )
    meta = json.loads((dest / "metadata.json").read_text())
    if meta.get(ORIGIN) != marker:
        raise ConflictError(
            "Use a new template name or this attempt's existing candidate."
        )
    with upgrades.locked(path):
        latest = path / "accepted.json"
        if (
            latest.is_file()
            and json.loads(latest.read_text()).get("candidate") == candidate
        ):
            latest.unlink()
            upgrades.record_locked(path, "rechecking", attempt=rid, template=candidate)
    # A new verification container has no trigger and accepts no client writes through HTTP.
    restore_id = uuid.uuid4().hex[:16]
    env = "upg-check-" + restore_id
    upgrades.record(path, "restore_planned", attempt=rid, restored=env)
    target = run / "restored.jsonl.gz"
    spec = Copy(
        path.name,
        target,
        True,
        restore_dump=True,
        reader=run / "inputs/oduflow_inventory.py",
    )
    identity = generation(dest)
    verified_bytes = seal(dest)
    result = env_ops.create_environment(
        settings,
        team,
        code["branch"],
        meta["repo_url"],
        info["image"],
        env_name=env,
        template_name=candidate,
        git_user=meta.get("git_user", ""),
        extra_addons=code["extra_addons"],
        env_vars=normalize_env_vars(meta.get("env_vars") or {}) or None,
        upgrade_attempt=restore_id,
        upgrade_copy=spec,
    )
    try:
        validate_runtime(info, result)
        container = get_client().containers.get(result["container_id"])
        verify_runner_code(container, info)
        migrated_hash = info["migrated_inventory"]
        restored_hash = inventory_digest(target)
        if restored_hash != migrated_hash:
            mismatch = differences(migrated, target, business=True)
            mismatch["unexplained"] = list(mismatch["changes"])
            mismatch.update(
                attempt=rid,
                candidate=candidate,
                status="restore_mismatch",
                compared=["migrated", "restored"],
                migrated=migrated_hash,
                restored=restored_hash,
                unexpected_additions=list(differences(target, migrated)["changes"]),
            )
            _save_report(run, mismatch)
            raise ConflictError(
                "The restored archive differs from the completed migration. Inspect get_upgrade_acceptance_report."
            )
        plan = read_module_plan(run / "inputs/checks/module-plan.json")
        report = differences(
            run / "source.jsonl.gz",
            target,
            business=True,
            oasis=oasis_pair,
            evidence_hooks=plan.get("evidence_tables"),
        )
        source, restored = header(run / "source.jsonl.gz"), header(target)
        preflight = json.loads((run / "inputs" / upgrades.PREFLIGHT).read_text())
        receivers, unresolved = module_outcomes(
            source, restored, preflight, plan, project["target"], report["changes"]
        )
        if not (restored["installed"].get("base") or "").startswith(
            str(project["target"]) + "."
        ):
            raise ConflictError(
                "The restored database has not reached the target Odoo major."
            )
        foreign = sorted(
            set(source["foreign_tables"]) | set(restored["foreign_tables"])
        )
        integrations = integration_mismatches(
            source["settings"],
            restored["settings"],
            (project["source"], project["target"]),
        )
        report.update(
            attempt=rid,
            candidate=candidate,
            compared=["source", "restored"],
            receivers=receivers,
            pending=restored["pending"],
            missing_modules=unresolved,
            foreign_tables=foreign,
            source_settings=source["settings"],
            restored_settings=restored["settings"],
            integration_mismatches=integrations,
        )
        verified = {}
        oasis_failures = []
        preservation_failures = []
        if oasis_pair:
            counts = report.pop("oasis_source_counts")
            try:
                report["oasis_checks"] = verify_oasis(
                    container, run, result["database"]
                )
                report["preservation_checks"] = verify_preservation(
                    container, run, result["database"]
                )
                preservation_failures = preservation_decisions(
                    report, info["preservation_baseline"], restored_hash
                )
            except Exception:
                report.update(
                    status="oasis_check_failed", unexplained=sorted(report["changes"])
                )
                _save_report(run, report)
                raise
            for name, check in report["oasis_checks"].items():
                expected = counts[name]
                check["source_filled"] = expected
                if check["checked"] != (expected or 0) or (expected is None) != (
                    check["status"] == "not_applicable"
                ):
                    check.update(status="needs_review", source_coverage_mismatch=True)
            oasis_failures = [
                k
                for k, v in report["oasis_checks"].items()
                if v["status"] == "needs_review"
            ]
            report["oasis_summary"] = {
                status: sum(
                    v["status"] == status for v in report["oasis_checks"].values()
                )
                for status in (
                    "passed",
                    "needs_review",
                    "diagnostic",
                    "no_data",
                    "not_applicable",
                )
            }
            verified = verified_removals(report)
            for name in report["changes"].keys() & verified.keys():
                report["changes"][name]["verified_by"] = verified[name]
        approvals = path / "work" / APPROVALS
        review_hash = digest(approvals) if approvals.is_file() else ""
        reviewed = json.loads(approvals.read_text()) if review_hash else {}
        if not isinstance(reviewed, dict):
            raise ValueError(
                f"{APPROVALS} must map reported changes to review decisions."
            )
        checks = run / "inputs/checks/verify.py"
        lines = assertion_lines(checks)
        manual = report["changes"].keys() - verified.keys()
        report["unexplained"] = [
            name
            for name in sorted(manual)
            if not isinstance(reviewed.get(name), dict)
            or reviewed[name].get("sha256") != report["changes"][name]["sha256"]
            or type(reviewed[name].get("assertion_line")) is not int
            or reviewed[name]["assertion_line"] not in lines
            or not isinstance(reviewed[name].get("reason"), str)
            or not reviewed[name]["reason"].strip()
        ]
        for name in manual.difference(report["unexplained"]):
            report["changes"][name]["review"] = {
                "reason": reviewed[name]["reason"],
                "assertion_line": reviewed[name]["assertion_line"],
            }
        blocked = bool(
            report["unexplained"]
            or report["unreadable_attachments"]
            or unresolved
            or restored["pending"]
            or foreign
            or integrations
            or oasis_failures
            or preservation_failures
        )
        report["status"] = "needs_review" if blocked else "needs_business_verification"
        _save_report(run, report)
        if blocked:
            return {
                "status": "needs_review",
                "attempt": rid,
                "candidate": candidate,
                "unexplained": len(report["unexplained"]),
                "unreadable_attachments": report["unreadable_attachments"],
                "missing_modules": unresolved,
                "pending": restored["pending"],
                "foreign_tables": foreign,
                "integration_mismatches": integrations,
                "oasis_failures": oasis_failures,
                "preservation_failures": preservation_failures,
            }
        if info.get("pair_checks"):
            system_ops._copy_file_to_container(
                container,
                str(run / "inputs/oduflow_data_check.py"),
                "/tmp",
                archive_name="oduflow_data_check.py",
                mode=0o644,
            )
            system_ops._copy_file_to_container(
                container,
                str(run / "source-data.json"),
                env_ops._UPGRADE_ROOT,
                archive_name="source-data.json",
                mode=0o644,
            )
            _checked(
                container,
                ["python3", "/tmp/oduflow_data_check.py", "after", result["database"]],
            )
        verify_business(
            container,
            checks,
            result["database"],
            {reviewed[k]["assertion_line"] for k in manual},
        )
        if seal(dest) != verified_bytes:
            raise ConflictError(
                "Candidate contents changed during the independent restore."
            )
        receipt = dict(
            attempt=rid,
            candidate=candidate,
            restored=env,
            code=code,
            scripts=scripts,
            reviews=review_hash,
            generation=identity,
            source_generation=info["source_generation"],
            commit=info["commit"],
            extra_addon_revisions=info["extra_addon_revisions"],
            image=info["image"],
            image_id=info["image_id"],
            seal=verified_bytes,
            baseline=info["baseline"],
            source_seal=info["source_seal"],
            source_freeze=plan.get("source_freeze"),
            migrated_inventory=migrated_hash,
            restored_inventory=restored_hash,
            oasis_baseline=info.get("oasis_baseline"),
            oasis_reader=info.get("oasis_reader"),
            preservation_baseline=info.get("preservation_baseline"),
            preservation_reader=info.get("preservation_reader"),
            production=info.get("production", {}),
            accepted=upgrades.now(),
        )
        with upgrades.locked(path):
            if (
                generation(src) != receipt["source_generation"]
                or generation(dest) != identity
                or scripts != script_inputs(path / "work")
                or not matches_project(
                    json.loads((path / "project.json").read_text()), info
                )
                or (digest(approvals) if approvals.exists() else "") != review_hash
            ):
                raise ConflictError("Candidate or inputs changed during verification.")
            atomic_write_private_json(str(run / "accepted.json"), receipt)
            atomic_write_private_json(str(path / "accepted.json"), receipt)
            report["status"] = "verified"
            _save_report(run, report)
            upgrades.record_locked(
                path, "accepted", attempt=rid, template=candidate, restored=env
            )
        return {"status": "verified", **receipt}
    finally:
        env_ops.delete_environment(
            settings, team, env, delete_branch=False, upgrade_cleanup=True
        )


def _save_report(run: Path, report: dict[str, Any]) -> None:
    atomic_write_private_json(str(run / "acceptance-report.json"), report)
    upgrade_report.refresh(run.parent.parent, run.name)


def _checked(container: Any, args: list[str]) -> bytes:
    result = container.exec_run(args, user="odoo")
    if result.exit_code != 0:
        raise ConflictError(
            (result.output or b"Verification failed").decode(errors="replace")[-2000:]
        )
    return bytes(result.output or b"")

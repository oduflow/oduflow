"""Team-scoped named secrets for environment variables.

Secret values are set by a human operator in the dashboard and are never
returned by any MCP tool or REST endpoint — only the names are listable.
Env vars reference a secret as ``secret:<name>``; the reference is what gets
persisted everywhere a configuration travels (service presets, the
``oduflow.env_vars`` container label, template metadata), and the real value
is substituted only at container-creation time. That way restore/rename/
template flows migrate secrets for free, and an agent reading service or
environment info sees the reference, not the value.

The store is one plaintext JSON file per team at
``{team.data_dir}/secrets.json``, protected the same way as the other
credential files (0600, atomic replace). A process inside a container can
still read its own environment — this guards the MCP/REST read surfaces, not
the container boundary.
"""

from __future__ import annotations

import datetime
import fcntl
import json
import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any

from oduflow.errors import ConflictError, NotFoundError, PrerequisiteNotMetError
from oduflow.fsutil import atomic_write_private_json
from oduflow.locking import keyed_mutex, team_secrets_lock_key

# Re-exported: name validation lives in naming.py with the other validate_*
# helpers; existing callers keep using secret_store.validate_secret_name.
from oduflow.naming import validate_secret_name as validate_secret_name
from oduflow.settings import TeamSettings

_VERSION = 1
SECRET_REF_PREFIX = "secret:"


def secrets_path(team: TeamSettings) -> str:
    return os.path.join(team.data_dir, "secrets.json")


def is_secret_ref(value: object) -> bool:
    """Whether an env-var value is a ``secret:<name>`` reference."""
    return isinstance(value, str) and value.startswith(SECRET_REF_PREFIX)


def secret_ref_name(value: str) -> str:
    """The secret name inside a reference; raises ValueError if malformed."""
    name = value[len(SECRET_REF_PREFIX) :].strip()
    return validate_secret_name(name)


def secret_env_refs(env_vars: dict[str, str] | None) -> dict[str, str]:
    """KEY -> ``secret:<name>`` for every reference-valued env var.

    The single definition of which env vars are secret references: used both
    by resolution below and by callers that persist the reference map (the
    ``oduflow.secret_env`` container label), so the two can never diverge.
    """
    return {
        key: value for key, value in (env_vars or {}).items() if is_secret_ref(value)
    }


def _load(team: TeamSettings) -> dict[str, Any]:
    path = secrets_path(team)
    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError:
        return {"version": _VERSION, "secrets": {}}
    except (OSError, ValueError, RecursionError) as exc:
        raise PrerequisiteNotMetError(
            "The team secrets store cannot be read safely."
        ) from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != _VERSION
        or not isinstance(data.get("secrets"), dict)
    ):
        raise PrerequisiteNotMetError(
            "The team secrets store has an unsupported format."
        )
    return data


def _save(team: TeamSettings, data: dict[str, Any]) -> None:
    path = secrets_path(team)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    atomic_write_private_json(path, data)


def _reject_json_constant(value: str) -> None:
    raise ValueError("Invalid JSON value.")


def _parse_json(value: Any) -> Any:
    """Strictly parse a JSON secret value; raise ValueError without its content.

    The single definition of an acceptable JSON secret: NaN and Infinity are
    rejected, and parser errors are reduced to a position so no fragment of
    the value reaches an error message.
    """
    try:
        return json.loads(value, parse_constant=_reject_json_constant)
    except json.JSONDecodeError as exc:
        raise ValueError(
            f"Invalid JSON value at line {exc.lineno}, column {exc.colno}."
        ) from None
    except (ValueError, TypeError, RecursionError):
        raise ValueError("Invalid JSON value.") from None


def _value_type(record: dict[str, Any]) -> str:
    """A record's stored type, or the type of an untyped legacy record.

    Records written before value_type existed carry none. Reading them as
    ``text`` would leave a JSON document stored then without element updates,
    and being write-only its value cannot be read back to re-save it as JSON.
    So a value that strictly parses as a JSON object or array is ``json``;
    anything else, including scalars such as ``12345`` or ``true`` that happen
    to be valid JSON, is a plain token and ``text``.
    """
    if "value_type" in record:
        return str(record["value_type"])
    try:
        document = _parse_json(record.get("value"))
    except ValueError:
        return "text"
    return "json" if isinstance(document, (dict, list)) else "text"


def list_secrets(team: TeamSettings) -> list[dict[str, str]]:
    """Names, types and timestamps only — never secret values."""
    records = _load(team)["secrets"]
    return [
        {
            "name": name,
            "value_type": _value_type(record),
            "created_at": record.get("created_at", ""),
            "updated_at": record.get("updated_at", ""),
        }
        for name, record in sorted(records.items())
    ]


@contextmanager
def _write_lock(team: TeamSettings) -> Iterator[None]:
    # CLI imports and the dashboard can update this registry in different processes.
    with keyed_mutex(team_secrets_lock_key(team.team_id)):
        path = secrets_path(team)
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        with open(path + ".lock", "ab") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield


@dataclass(frozen=True)
class TemplateSecretChange:
    """Set a managed key or pin the reference used to download the template."""

    name: str
    value: str | None = field(default=None, repr=False)
    require_new: bool = False
    expected: str | None = field(default=None, repr=False)
    retire: str = ""


def _check_available(data: dict[str, Any], name: str, *, reading: bool = False) -> None:
    for change in data.get("template_publications", {}).values():
        # Different templates may read the same operator-supplied credential.
        writing = change["value"] is not None
        if change["retire"] == name or (
            change["name"] == name and (writing or not reading)
        ):
            raise ConflictError(f"Secret '{name}' is reserved by a template import")


def stage_template_secret(
    team: TeamSettings, transaction: str, change: TemplateSecretChange
) -> None:
    """Keep the pending value private and the current value usable until commit."""
    validate_secret_name(change.name)
    with _write_lock(team):
        data = _load(team)
        _check_available(data, change.name, reading=change.value is None)
        if change.retire:
            _check_available(data, change.retire)
        if change.value is None:
            current = data["secrets"].get(change.name)
            if not current or current.get("value") != change.expected:
                raise ConflictError(
                    f"Secret '{change.name}' changed during import. Retry the import."
                )
        if change.require_new and change.name in data["secrets"]:
            raise ConflictError(f"Secret name '{change.name}' is already in use")
        data.setdefault("template_publications", {})[transaction] = {
            "name": change.name,
            "value": change.value,
            "retire": change.retire,
        }
        _save(team, data)


def finish_template_secret(
    team: TeamSettings, transaction: str, *, commit: bool
) -> None:
    """Apply or forget a staged change atomically, including on repeated recovery."""
    with _write_lock(team):
        data = _load(team)
        pending = data.get("template_publications", {})
        change = pending.pop(transaction, None)
        if change is None:
            return
        if not pending:
            del data["template_publications"]
        if commit:
            if change["retire"]:
                data["secrets"].pop(change["retire"], None)
            if change["value"] is not None:
                _set_record(data, change["name"], change["value"], "text")
        _save(team, data)


def _set_record(
    data: dict[str, Any], name: str, value: str, value_type: str | None
) -> None:
    existing = data["secrets"].get(name)
    if value_type is None:
        value_type = _value_type(existing) if existing else "text"
    if value_type == "json":
        _parse_json(value)
    now = datetime.datetime.now(datetime.timezone.utc).isoformat()
    data["secrets"][name] = {
        "value": value,
        "value_type": value_type,
        "created_at": existing.get("created_at", now) if existing else now,
        "updated_at": now,
    }


def set_secret(
    team: TeamSettings, name: str, value: str, value_type: str | None = None
) -> dict[str, Any]:
    validate_secret_name(name)
    if not isinstance(value, str) or not value:
        raise ValueError("A secret value must be a non-empty string.")
    if value_type is not None and value_type not in ("text", "json"):
        raise ValueError("value_type must be 'text' or 'json'.")
    with _write_lock(team):
        data = _load(team)
        _check_available(data, name)
        created = name not in data["secrets"]
        _set_record(data, name, value, value_type)
        _save(team, data)
    return {"name": name, "created": created}


def backfill_value_types(team: TeamSettings) -> list[str]:
    """Persist the type of every untyped legacy record; return JSON names.

    Reads already type such records on the fly (see _value_type); this only
    records that type, so the store no longer depends on the inference.
    Values are never rewritten, and records that already carry a type are an
    operator's explicit choice and are left alone, so a rerun changes nothing.
    Returns names only.
    """
    promoted: list[str] = []
    with _write_lock(team):
        data = _load(team)
        changed = False
        for name, record in sorted(data["secrets"].items()):
            if not isinstance(record, dict) or "value_type" in record:
                continue
            record["value_type"] = _value_type(record)
            if record["value_type"] == "json":
                promoted.append(name)
            changed = True
        if changed:
            _save(team, data)
    return promoted


def _json_element_key(container: Any, token: str) -> str | int:
    """Resolve an existing object key or canonical, in-bounds array index."""
    if isinstance(container, dict) and token in container:
        return token
    if (
        isinstance(container, list)
        and re.fullmatch(r"0|[1-9][0-9]*", token)
        and len(token) <= len(str(len(container)))
    ):
        index = int(token)
        if index < len(container):
            return index
    raise ValueError("The JSON path does not identify an existing element.")


def update_secret_json(
    team: TeamSettings, name: str, path: str, value: Any
) -> dict[str, Any]:
    """Create or replace a key using JSON Pointer or dot notation, write-only.

    The read/modify/write shares the set/delete mutex so concurrent changes to
    other elements or secrets cannot be lost. An empty pointer (whole-document
    replacement) is deliberately excluded; use set_secret for that operation.
    """
    validate_secret_name(name)
    if not isinstance(path, str) or not path:
        raise ValueError("path must be a non-empty JSON Pointer or dot-separated path.")
    if path.startswith("/"):
        if re.search(r"~(?:[^01]|$)", path):
            raise ValueError(
                "Invalid JSON Pointer escape; use ~0 for '~' and ~1 for '/'."
            )
        tokens = [
            token.replace("~1", "/").replace("~0", "~") for token in path[1:].split("/")
        ]
    else:
        tokens = path.split(".")
        if "/" in path or any(not token for token in tokens):
            raise ValueError(
                "Use non-empty dot-separated keys, or a JSON Pointer starting with '/'."
            )
    with _write_lock(team):
        data = _load(team)
        _check_available(data, name)
        record = data["secrets"].get(name)
        if record is None:
            raise NotFoundError(f"Secret '{name}' not found.")
        if _value_type(record) != "json":
            raise ValueError("Element updates are only supported for JSON secrets.")
        try:
            document = _parse_json(record.get("value"))
        except ValueError:
            raise PrerequisiteNotMetError(
                "The stored secret is not valid JSON."
            ) from None
        parent = document
        for token in tokens[:-1]:
            parent = parent[_json_element_key(parent, token)]
        created = isinstance(parent, dict) and tokens[-1] not in parent
        # Only the final object key may be created. Parent containers and
        # array elements must exist; never guess missing objects or grow arrays.
        key = (
            tokens[-1]
            if isinstance(parent, dict)
            else _json_element_key(parent, tokens[-1])
        )
        parent[key] = value
        try:
            updated = json.dumps(document, allow_nan=False, indent=2)
        except (ValueError, TypeError, RecursionError):
            raise ValueError(
                "The updated secret must contain only valid JSON values."
            ) from None
        record["value"] = updated
        record["updated_at"] = datetime.datetime.now(datetime.timezone.utc).isoformat()
        _save(team, data)
    return {"name": name, "created": created, "updated": not created}


def delete_secret(team: TeamSettings, name: str) -> None:
    validate_secret_name(name)
    with _write_lock(team):
        data = _load(team)
        _check_available(data, name)
        if name not in data["secrets"]:
            raise NotFoundError(f"Secret '{name}' not found.")
        del data["secrets"][name]
        _save(team, data)


def drifted_secret_keys(
    team: TeamSettings,
    env_vars: dict[str, str] | None,
    container_env: dict[str, str],
) -> list[str]:
    """Env keys whose secret value changed since the container was created.

    A rotated secret changes neither the reference-form configuration nor the
    image, and its value is substituted only at container creation, so a
    running container keeps the old value until it is recreated. Compares the
    current value of every ``secret:<name>`` reference with what the container
    runs with. Returns key names only, never values. A dangling or malformed
    reference is not drift here; resolving it before a recreate reports it.
    """
    refs = secret_env_refs(env_vars)
    if not refs:
        return []
    records = _load(team)["secrets"]
    drifted: list[str] = []
    for key, reference in refs.items():
        try:
            name = secret_ref_name(reference)
        except ValueError:
            continue
        record = records.get(name)
        if record is not None and container_env.get(key) != str(record["value"]):
            drifted.append(key)
    return sorted(drifted)


def resolve_env_secrets(
    team: TeamSettings, env_vars: dict[str, str] | None
) -> dict[str, str] | None:
    """Substitute ``secret:<name>`` references with their stored values.

    Returns a new mapping safe to hand to Docker as the container environment;
    the caller keeps persisting the original (reference-carrying) mapping.
    Raises PrerequisiteNotMetError when a referenced secret does not exist, so
    a dangling reference aborts before any resource is created.
    """
    if not env_vars:
        return env_vars
    refs: dict[str, str] = {}
    for key, value in secret_env_refs(env_vars).items():
        try:
            refs[key] = secret_ref_name(value)
        except ValueError as exc:
            raise PrerequisiteNotMetError(
                f"Environment variable {key} holds a malformed secret reference: {exc}"
            ) from exc
    if not refs:
        return dict(env_vars)
    records = _load(team)["secrets"]
    missing = sorted({name for name in refs.values() if name not in records})
    if missing:
        raise PrerequisiteNotMetError(
            "Undefined secret(s): " + ", ".join(missing) + ". A human operator "
            "must set them in the Oduflow dashboard (Credentials tab, Secrets "
            "section) before this configuration can be applied."
        )
    resolved = dict(env_vars)
    for key, name in refs.items():
        resolved[key] = str(records[name]["value"])
    return resolved

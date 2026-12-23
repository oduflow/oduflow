"""Atomic, private publication registry; independent of dashboard share keys."""

from __future__ import annotations

import json
import os
import tempfile
import threading
import uuid
from copy import deepcopy
from pathlib import Path
from typing import Any

from oduflow.errors import FlowError
from oduflow.locking import keyed_mutex
from oduflow.naming import env_key
from oduflow.settings import Settings


def root(settings: Settings) -> Path:
    if not settings.base_data_dir:
        raise FlowError("A data directory is required for public Odoo links.")
    return Path(settings.base_data_dir) / ".tunnels"


def exists(settings: Settings) -> bool:
    return bool(settings.base_data_dir) and (root(settings) / "registry.json").is_file()


def key(team_id: str, env_name: str) -> str:
    return json.dumps([team_id, env_key(env_name)], separators=(",", ":"))


def read(settings: Settings) -> dict[str, Any]:
    path = root(settings) / "registry.json"
    try:
        data = json.loads(path.read_text())
    except FileNotFoundError:
        return {"version": 1, "instance": uuid.uuid4().hex, "publications": {}}
    except (ValueError, OSError) as exc:
        raise FlowError("Cannot read the public Odoo link registry.") from exc
    if (
        not isinstance(data, dict)
        or data.get("version") != 1
        or not isinstance(data.get("publications"), dict)
        or not isinstance(data.get("instance"), str)
    ):
        raise FlowError("Invalid public Odoo link registry; restore it from backup.")
    # Older snapshots used the exact branch spelling as the lookup key.
    # Retain that spelling in the record for validating Docker labels.
    records = data["publications"]
    for old in list(records):
        if "/" in old:
            canonical = env_key(old)
            if canonical in records:
                raise FlowError(
                    "Conflicting public Odoo link records for one environment."
                )
            records[canonical] = records.pop(old)
    return data


def reserved_hosts(settings: Settings) -> dict[str, tuple[str, str, str]]:
    """Include paused links and DNS records still awaiting cleanup."""
    live: dict[str, tuple[str, str, str]] = {}
    if exists(settings):
        registry = read(settings)
        for pending in registry.get("cleanup", {}).values():
            if host := pending["remote"].get("hostname"):
                live.setdefault(host, ("", "pending Cloudflare cleanup", host))
        for item in registry["publications"].values():
            if host := item.get("reserved_host"):
                live.setdefault(host, (item["team_id"], "tunnel", item["env_name"]))
    return live


def _inherit_owner(fd: int, parent: Path) -> None:
    if os.geteuid() == 0:
        owner = parent.stat()
        if os.fstat(fd).st_uid != owner.st_uid:
            os.fchown(fd, owner.st_uid, owner.st_gid)


def _open_directory(directory: Path) -> int:
    # A root CLI can write the first registry before any worker starts.
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    dfd = os.open(directory, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    try:
        _inherit_owner(dfd, directory.parent)
        return dfd
    except BaseException:
        os.close(dfd)
        raise


def open_lock(settings: Settings, name: str) -> int:
    directory = root(settings)
    dfd = _open_directory(directory)
    try:
        fd = os.open(name, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600, dir_fd=dfd)
        try:
            _inherit_owner(fd, directory.parent)
        except BaseException:
            os.close(fd)
            raise
        return fd
    finally:
        os.close(dfd)


def atomic_write(path: Path, data: str) -> None:
    os.close(_open_directory(path.parent))
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=".tunnel-")
    try:
        with os.fdopen(fd, "w") as stream:
            _inherit_owner(stream.fileno(), path.parent.parent)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.unlink(tmp)


class Registry:
    """Checkpoint only changed records under the file lock.

    Callers own the environment lock (and the shared agent lock for ngrok).
    Other publications can change while Docker or a provider API is busy.
    """

    def __init__(self, settings: Settings, stop: threading.Event | None = None):
        self.settings = settings
        self.stop = stop
        self.data: dict[str, Any] = {}

    def __enter__(self) -> Registry:
        with keyed_mutex("tunnel-registry", self.settings.base_data_dir):
            self.data = read(self.settings)
            if not exists(self.settings):
                atomic_write(
                    root(self.settings) / "registry.json", json.dumps(self.data) + "\n"
                )
        self._saved = deepcopy(self.data)
        return self

    @property
    def publications(self) -> dict[str, Any]:
        return self.data["publications"]  # type: ignore[no-any-return]

    def save(self) -> None:
        if self.data == self._saved:
            return
        with keyed_mutex("tunnel-registry", self.settings.base_data_dir):
            latest = read(self.settings)
            if latest["instance"] != self.data["instance"]:
                raise FlowError("The tunnel registry was replaced.")
            for section in ("publications", "cleanup"):
                previous = self._saved.get(section, {})
                updates = self.data.get(section, {})
                for key in previous.keys() | updates.keys():
                    if previous.get(key) == updates.get(key):
                        continue
                    target = latest.setdefault(section, {})
                    if target.get(key) != previous.get(key):
                        raise FlowError("Publication changed during reconciliation.")
                    if key in updates:
                        target[key] = updates[key]
                    else:
                        del target[key]
            atomic_write(
                root(self.settings) / "registry.json", json.dumps(latest) + "\n"
            )
            self._saved = deepcopy(self.data)

    def __exit__(self, *args: object) -> None:
        self.save()

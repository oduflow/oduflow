from __future__ import annotations

import fcntl
import json
import logging
import os
import tempfile
import threading
from collections.abc import Callable
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Iterator

logger = logging.getLogger("oduflow")

# The registry is team-shared state mutated from many threads (parallel API
# requests, e.g. bulk delete) and potentially from more than one oduflow
# process on the same data dir. Every read-modify-write cycle runs under a
# per-path mutex (threads) plus an flock on a sidecar file (processes).
_locks_guard = threading.Lock()
_path_locks: dict[str, threading.Lock] = {}


def _thread_lock(registry_path: str) -> threading.Lock:
    with _locks_guard:
        lock = _path_locks.get(registry_path)
        if lock is None:
            lock = threading.Lock()
            _path_locks[registry_path] = lock
        return lock


@contextmanager
def _registry_lock(registry_path: str) -> Iterator[None]:
    """Serialize registry read-modify-write across threads and processes."""
    with _thread_lock(registry_path):
        os.makedirs(os.path.dirname(registry_path) or ".", exist_ok=True)
        fd = os.open(registry_path + ".lock", os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX)
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
            os.close(fd)


def _load_registry(registry_path: str) -> dict[str, int]:
    """Load valid reservations, skipping malformed entries in a readable registry."""
    if not os.path.isfile(registry_path):
        return {}
    try:
        with open(registry_path) as f:
            data = json.load(f)
        if not isinstance(data, dict):
            # Valid JSON of the wrong shape (a truncated write leaving `null`,
            # a hand-edit) would raise AttributeError past the handlers below.
            logger.warning("Ignoring malformed port registry %s", registry_path)
            return {}
        # Keep valid reservations even if one hand-edited entry is malformed.
        registry: dict[str, int] = {}
        for name, value in data.items():
            if isinstance(value, str) and value.isdecimal() and len(value) <= 5:
                value = int(value)
            if type(value) is not int or not 1 <= value <= 65535:
                logger.warning(
                    "Ignoring invalid port for %r in %s", name, registry_path
                )
                continue
            registry[name] = value
        return registry
    except (json.JSONDecodeError, ValueError, OSError) as e:
        logger.warning("Could not load port registry %s: %s", registry_path, e)
        return {}


def _save_registry(registry_path: str, registry: dict[str, int]) -> None:
    """Atomically save the registry. Callers must hold ``_registry_lock``.

    The temp file name is unique per write: a fixed ``ports.json.tmp`` made
    concurrent writers rename each other's file away (ENOENT on bulk delete).
    """
    dir_name = os.path.dirname(registry_path) or "."
    fd, tmp_path = tempfile.mkstemp(prefix="ports.", suffix=".tmp", dir=dir_name)
    try:
        with os.fdopen(fd, "w") as f:
            json.dump(registry, f, indent=2)
            f.flush()
            os.fsync(f.fileno())
        os.chmod(tmp_path, 0o644)
        os.replace(tmp_path, registry_path)
    except BaseException:
        try:
            os.unlink(tmp_path)
        except OSError:
            pass
        raise


def allocate_port(
    registry_path: str,
    env_name: str,
    port_range_start: int,
    port_range_end: int,
    used_ports: set[int] | None = None,
    *,
    preferred_port: int | None = None,
) -> int:
    """Allocate a stable port for an environment."""
    reservation = reserve_port(
        registry_path,
        env_name,
        port_range_start,
        port_range_end,
        used_ports,
        preferred_port=preferred_port,
    )
    assert reservation.port is not None
    return reservation.port


@dataclass(frozen=True)
class PortReservation:
    port: int | None
    previous_port: int | None


def reserve_port(
    registry_path: str,
    env_name: str,
    port_range_start: int,
    port_range_end: int,
    used_ports: set[int] | None = None,
    *,
    preferred_port: int | None = None,
    probe: Callable[[int], bool] | None = None,
) -> PortReservation:
    """Select and record a port, capturing its previous assignment under the lock.

    With a host probe, an existing in-range reservation or configured binding
    is fixed. Only an unassigned environment can skip occupied candidates.
    """
    from oduflow.errors import ConflictError, FlowError

    used_ports = used_ports or set()
    candidates = range(port_range_start, port_range_end)
    with _registry_lock(registry_path):
        registry = _load_registry(registry_path)
        previous = registry.get(env_name)
        other_ports = {port for name, port in registry.items() if name != env_name}
        port: int | None
        if probe is not None:
            fixed = (
                preferred_port
                if preferred_port is not None
                else (previous if previous in candidates else None)
            )
            if fixed is not None:
                if fixed in other_ports or fixed in used_ports or not probe(fixed):
                    raise ConflictError(
                        f"Loopback port {fixed} for environment '{env_name}' is in use."
                    )
                port = fixed
            else:
                port = next(
                    (
                        p
                        for p in candidates
                        if p not in other_ports and p not in used_ports and probe(p)
                    ),
                    None,
                )
        elif previous in candidates and previous not in used_ports:
            return PortReservation(previous, previous)
        else:
            occupied = set(registry.values()) | used_ports
            if preferred_port in candidates and preferred_port not in occupied:
                port = preferred_port
            else:
                port = next((p for p in candidates if p not in occupied), None)

        if port is not None:
            if port != previous:
                registry[env_name] = port
                _save_registry(registry_path, registry)
                logger.info("Allocated port %d for environment '%s'", port, env_name)
            return PortReservation(port, previous)

    raise FlowError(
        f"No free ports in range {port_range_start}-{port_range_end}. "
        f"Delete unused environments to free ports."
    )


def rollback_port(
    registry_path: str, env_name: str, reservation: PortReservation
) -> None:
    """Undo this reservation at the environment's current key, if still owned."""
    if reservation.port == reservation.previous_port:
        return
    with _registry_lock(registry_path):
        registry = _load_registry(registry_path)
        if registry.get(env_name) != reservation.port:
            return
        if reservation.previous_port is None:
            del registry[env_name]
        else:
            registry[env_name] = reservation.previous_port
        _save_registry(registry_path, registry)


def release_port(registry_path: str, env_name: str) -> None:
    """Remove port assignment for an environment."""
    with _registry_lock(registry_path):
        registry = _load_registry(registry_path)
        if env_name in registry:
            port = registry.pop(env_name)
            _save_registry(registry_path, registry)
            logger.info("Released port %d for environment '%s'", port, env_name)


def rename_env(registry_path: str, old_name: str, new_name: str) -> None:
    """Move a reservation to a renamed environment, keeping the same port.

    A release + allocate pair would be observably different: the environment
    could come back on another port, and a concurrent allocation could take the
    old one in between. The port is part of the environment's address, so a
    rename must preserve it.
    """
    with _registry_lock(registry_path):
        registry = _load_registry(registry_path)
        if old_name not in registry:
            return
        registry[new_name] = registry.pop(old_name)
        _save_registry(registry_path, registry)
        logger.info(
            "Moved port %d from environment '%s' to '%s'",
            registry[new_name],
            old_name,
            new_name,
        )


def get_port(registry_path: str, env_name: str) -> int | None:
    """Get the assigned port for an environment, or None if not assigned."""
    registry = _load_registry(registry_path)
    return registry.get(env_name)

"""Shared filesystem helpers.

Every file that carries secrets or credentials (secrets store, service
presets, PG credentials, agent sessions, template metadata) is written the
same way: owner-only from birth (0600 on the temp file, so not even a brief
window is world-readable), fsynced, and atomically swapped into place so a
crash mid-write can never leave a truncated file behind.

A filestore is the other kind of tree handled here: its tenant can write to
it, so Oduflow copies it without following the links in it (copy_tenant_tree).
A repository checkout is the same kind of tree, read rather than copied:
read_tenant_file refuses to leave it.
"""

from __future__ import annotations

import json
import os
import shutil
import stat
from collections.abc import Callable
from typing import Any

from oduflow.errors import FlowError

# A tenant-written config file is a few lines; nothing Oduflow reads out of a
# checkout is large. The cap is what keeps the read bounded: a sparse regular
# file costs the tenant no disk and no quota (``truncate -s 100G
# .oduflow/apt_packages.txt``) but would otherwise be pulled into the host
# process whole, taking the server — every team's server — down with it.
MAX_TENANT_FILE_BYTES = 4 * 1024 * 1024


class TenantPathError(FlowError):
    """A path under a tenant-writable tree does not resolve inside it.

    A :class:`~oduflow.errors.FlowError` because the message is written to be
    shown: it names the path the tenant asked for and nothing about what it
    resolved to, so the tool and dashboard layers may surface it instead of
    masking it as an internal error.
    """


def read_tenant_file(path: str, root: str) -> str:
    """Read *path* from the tenant-writable tree *root*, or refuse.

    Oduflow reads a handful of files out of a repository checkout —
    ``.oduflow/apt_packages.txt``, ``.oduflow/odoo.conf``, the sanitize
    scripts — and hands what it read to the tenant: as ``apt-get`` arguments
    whose output is returned, as a conf copied into the container, as the
    argument of ``python3 -c``. The host runs as the account Oduflow was
    started with, usually root, so a link the tenant left in the checkout
    (``.oduflow/apt_packages.txt -> /srv/oduflow/oduflow.toml``, or to another
    team's ``env_credentials.json``) would be read with that account's reach
    and delivered straight back. ``specs/0013`` states the invariant this
    keeps: a tenant's files are never followed off its own tree.

    A link *inside* the tree stays legal, and is used — a sanitize folder
    points at shared steps with ``10_step.sql -> ../_steps/wipe.sql``. What is
    refused is a target outside *root*, and anything that is not a regular
    file (a FIFO would block, a device would return a disk).

    The check cannot be done before the open and then trusted: the tenant can
    swap the path in between. So the file is opened first and the open
    descriptor is what gets verified — on Linux through
    ``/proc/self/fd/<fd>``, which names the file the descriptor actually
    holds, and elsewhere by comparing the pre-open realpath, which is all a
    platform without it allows.

    ``O_NONBLOCK`` is what makes "refuse a FIFO" possible at all: opening one
    for reading otherwise blocks until a writer appears, so the refusal below
    would never be reached and a named pipe in the checkout would hang the
    create. On a regular file the flag does nothing.

    Raises :class:`TenantPathError` with a message safe to show the tenant —
    it names the path it was asked for, relative to the checkout, and never
    the target it resolved to nor where the checkout lives on the host.
    """
    resolved_root = os.path.realpath(root)
    shown = _relative_to(path, root)
    try:
        fd = os.open(path, os.O_RDONLY | os.O_NONBLOCK)
    except OSError as exc:
        raise TenantPathError(f"Cannot read '{shown}': {exc.strerror}.") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise TenantPathError(f"'{shown}' is not a regular file.")
        actual = _path_of_fd(fd, fallback=path)
        if not _within(actual, resolved_root):
            raise TenantPathError(
                f"'{shown}' resolves outside the repository; a link out of the "
                "checkout is not followed."
            )
        # Reject large files up front, but the tenant can still append after
        # fstat. Read one extra byte to distinguish an exact fit from overflow.
        if info.st_size <= MAX_TENANT_FILE_BYTES:
            with os.fdopen(fd, "rb", closefd=False) as handle:
                data = handle.read(MAX_TENANT_FILE_BYTES + 1)
            if len(data) <= MAX_TENANT_FILE_BYTES:
                # Preserve text mode's UTF-8 replacement and universal newlines.
                text = data.decode("utf-8", errors="replace")
                return text.replace("\r\n", "\n").replace("\r", "\n")
        raise TenantPathError(
            f"'{shown}' is larger than {MAX_TENANT_FILE_BYTES // (1024 * 1024)} MiB."
        )
    finally:
        os.close(fd)


def _relative_to(path: str, root: str) -> str:
    """*path* as the tenant knows it: relative to its checkout when it is in it."""
    try:
        relative = os.path.relpath(path, root)
    except ValueError:
        return path
    return path if relative.startswith(os.pardir) else relative


def _path_of_fd(fd: int, *, fallback: str) -> str:
    """The path *fd* actually holds, as the platform can tell it."""
    try:
        return os.readlink(f"/proc/self/fd/{fd}")
    except OSError:
        # No procfs (macOS dev machines): the pre-open realpath is the best
        # answer available. It loses the swap race, which is why the server
        # platform is the one with procfs.
        return os.path.realpath(fallback)


def _within(path: str, root: str) -> bool:
    """True when *path* is *root* or below it."""
    try:
        return os.path.commonpath([root, path]) == root
    except ValueError:
        # Different drives (Windows) or a mix of absolute and relative.
        return False


def atomic_write_private_text(path: str, text: str) -> None:
    """Atomically write *text* to *path* with owner-only (0600) permissions."""
    tmp = f"{path}.tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            # O_CREAT's mode is masked by the umask and ignored for a
            # pre-existing tmp file; fchmod pins 0600 in both cases.
            os.fchmod(handle.fileno(), 0o600)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp, path)
    finally:
        if os.path.exists(tmp):
            os.remove(tmp)


def atomic_write_private_json(
    path: str, data: dict[str, Any], *, sort_keys: bool = True
) -> None:
    """Serialize *data* and :func:`atomic_write_private_text` it to *path*."""
    atomic_write_private_text(
        path, json.dumps(data, indent=2, sort_keys=sort_keys) + "\n"
    )


def _copy_without_following(src: str, dst: str) -> None:
    # A file swapped for a link after the listing is copied as that link.
    shutil.copy2(src, dst, follow_symlinks=False)


def _not_plain_entries(directory: str, names: list[str]) -> list[str]:
    """The *names* in *directory* that are no file, directory or link."""
    skipped = []
    for name in names:
        try:
            mode = os.lstat(os.path.join(directory, name)).st_mode
        except OSError:
            # Gone since the listing; the copy reports it if it matters.
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode) or stat.S_ISLNK(mode)):
            skipped.append(name)
    return skipped


def copy_tenant_tree(
    src: str,
    dst: str,
    *,
    dirs_exist_ok: bool = False,
    copy_function: Callable[[str, str], object] = _copy_without_following,
) -> None:
    """``shutil.copytree`` for a tree its tenant can write to: a filestore.

    A plain ``copytree`` follows symbolic links. Oduflow copies as the account
    it runs as, usually root, so a link a tenant left in its filestore —
    ``aa/x -> /etc/shadow``, or a link to another team's data directory —
    would be read on the host and delivered back as an ordinary file in the
    copy. Here a link is copied as a link, which inside a container resolves
    against the container's own filesystem, and device nodes, FIFOs and
    sockets are left out: an Odoo filestore holds none, and reading one blocks
    or returns a disk.
    """
    shutil.copytree(
        src,
        dst,
        symlinks=True,
        ignore=_not_plain_entries,
        copy_function=copy_function,
        dirs_exist_ok=dirs_exist_ok,
    )

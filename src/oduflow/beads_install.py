"""Locate the Beads CLI (``bd``) for upgrade projects, installing it on demand.

Lookup order:

1. ``ODUFLOW_BEADS_BIN`` (a name on PATH or an absolute path);
2. ``bd`` on PATH (the official Docker image ships one);
3. a copy installed earlier into ``<data_dir>/tools/beads/<version>/bd``;
4. when ``[server] beads_auto_install`` is on, the latest stable GitHub release
   for this OS and CPU, verified against the release's ``checksums.txt``.

Only step 4 touches the network, and only once: later calls find the cached
copy. Until the server calls :func:`configure`, step 4 is disabled, so tests
and library imports never download anything.
"""

from __future__ import annotations

import fcntl
import hashlib
import os
import platform
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
from http.client import HTTPResponse
from pathlib import Path
from urllib.error import URLError
from urllib.request import Request, urlopen

from oduflow.errors import PrerequisiteNotMetError

REPOSITORY = "steveyegge/beads"
MIN_VERSION = (1, 3, 0)
_RELEASES = f"https://github.com/{REPOSITORY}/releases"
_TIMEOUT = 60
_MAX_CHECKSUMS = 1 << 20
_MAX_ARCHIVE = 512 << 20
_USER_AGENT = "oduflow-beads-install"

_auto_install = False
_cache_root: Path | None = None
# (path, mtime_ns) -> version; a replaced binary is checked again.
_checked: dict[tuple[str, int], tuple[int, ...]] = {}

_MANUAL = (
    f"Install Beads (bd) {'.'.join(map(str, MIN_VERSION))} or newer on the "
    f"Oduflow server from {_RELEASES} or set ODUFLOW_BEADS_BIN."
)


def configure(*, auto_install: bool, cache_dir: str) -> None:
    """Called by the server whenever settings are loaded or hot-swapped."""
    global _auto_install, _cache_root
    _auto_install = auto_install
    _cache_root = Path(cache_dir, "beads") if cache_dir else None


def binary() -> str:
    """Return a usable ``bd`` path or raise PrerequisiteNotMetError."""
    explicit = os.environ.get("ODUFLOW_BEADS_BIN")
    if explicit:
        found = shutil.which(explicit)
        if not found:
            raise PrerequisiteNotMetError(
                f"ODUFLOW_BEADS_BIN does not name an executable. {_MANUAL}"
            )
        return _usable(found)
    found = shutil.which("bd")
    path_error: PrerequisiteNotMetError | None = None
    if found:
        try:
            return _usable(found)
        except PrerequisiteNotMetError as exc:
            # An outdated bd on PATH must not block the managed copy below.
            path_error = exc
    cached = _cached()
    if cached:
        return _usable(cached)
    if not _auto_install or _cache_root is None:
        raise path_error or PrerequisiteNotMetError(_MANUAL)
    return _usable(_install(_cache_root))


def _version_key(text: str) -> tuple[int, ...] | None:
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", text)
    return tuple(map(int, match.groups())) if match else None


def _usable(path: str) -> str:
    key = (path, os.stat(path).st_mtime_ns)
    version = _checked.get(key)
    if version is None:
        try:
            result = subprocess.run(
                [path, "--version"],
                capture_output=True,
                text=True,
                timeout=30,
                env={"PATH": os.environ.get("PATH", os.defpath), "DO_NOT_TRACK": "1"},
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise PrerequisiteNotMetError(
                f"Cannot run Beads at {path}: {exc}. {_MANUAL}"
            ) from exc
        version = _version_key(result.stdout or result.stderr)
        if result.returncode or version is None:
            raise PrerequisiteNotMetError(
                f"Beads at {path} did not report its version. {_MANUAL}"
            )
        _checked[key] = version
    if version < MIN_VERSION:
        raise PrerequisiteNotMetError(
            f"Beads at {path} is {'.'.join(map(str, version))}. {_MANUAL}"
        )
    return path


def _cached() -> str | None:
    if _cache_root is None or not _cache_root.is_dir():
        return None
    versions = []
    for entry in _cache_root.iterdir():
        key = _version_key(entry.name)
        candidate = entry / "bd"
        if key and candidate.is_file() and os.access(candidate, os.X_OK):
            versions.append((key, str(candidate)))
    return max(versions)[1] if versions else None


def _platform() -> tuple[str, str]:
    system = {"linux": "linux", "darwin": "darwin"}.get(sys.platform)
    machine = {
        "x86_64": "amd64",
        "amd64": "amd64",
        "aarch64": "arm64",
        "arm64": "arm64",
    }.get(platform.machine().lower())
    if not system or not machine:
        raise PrerequisiteNotMetError(
            f"No Beads release for {sys.platform}/{platform.machine()}. {_MANUAL}"
        )
    return system, machine


def _open(url: str, method: str = "GET") -> HTTPResponse:
    request = Request(url, method=method, headers={"User-Agent": _USER_AGENT})
    response: HTTPResponse = urlopen(request, timeout=_TIMEOUT)  # noqa: S310
    return response


def latest_version() -> str:
    """Latest stable release, read from the /releases/latest redirect.

    The redirect is not subject to the anonymous GitHub API rate limit, and
    GitHub never points it at a pre-release.
    """
    with _open(f"{_RELEASES}/latest", method="HEAD") as response:
        final = response.geturl()
    match = re.search(r"/releases/tag/v?(\d+\.\d+\.\d+)$", final)
    if not match:
        raise PrerequisiteNotMetError(
            f"Could not determine the latest Beads release. {_MANUAL}"
        )
    return match.group(1)


def _expected_digest(version: str, asset: str) -> str:
    with _open(f"{_RELEASES}/download/v{version}/checksums.txt") as response:
        text = response.read(_MAX_CHECKSUMS + 1)
    if len(text) > _MAX_CHECKSUMS:
        raise PrerequisiteNotMetError("Beads checksums.txt is unexpectedly large.")
    for line in text.decode("utf-8", "replace").splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].lstrip("*") == asset:
            if re.fullmatch(r"[0-9a-f]{64}", parts[0]):
                return parts[0]
    raise PrerequisiteNotMetError(f"Beads {version} publishes no checksum for {asset}.")


def _download(version: str, asset: str, dest: Path) -> str:
    digest = hashlib.sha256()
    size = 0
    with (
        _open(f"{_RELEASES}/download/v{version}/{asset}") as response,
        dest.open("wb") as out,
    ):
        while chunk := response.read(1 << 20):
            size += len(chunk)
            if size > _MAX_ARCHIVE:
                raise PrerequisiteNotMetError("Beads archive is unexpectedly large.")
            digest.update(chunk)
            out.write(chunk)
    return digest.hexdigest()


def _extract_bd(archive: Path, dest: Path) -> None:
    """Copy only the regular file named ``bd``; never extract the archive."""
    with tarfile.open(archive, "r:gz") as tar:
        for member in tar:
            if member.isreg() and Path(member.name).name == "bd":
                source = tar.extractfile(member)
                if source is None:
                    break
                with source, dest.open("wb") as out:
                    shutil.copyfileobj(source, out)
                dest.chmod(0o755)
                return
    raise PrerequisiteNotMetError("The Beads archive contains no bd executable.")


def _install(root: Path) -> str:
    root.mkdir(parents=True, exist_ok=True)
    with (root / ".install.lock").open("a") as guard:
        fcntl.flock(guard, fcntl.LOCK_EX)
        # Another request may have finished the download while we waited.
        cached = _cached()
        if cached:
            return cached
        system, machine = _platform()
        try:
            version = latest_version()
            asset = f"beads_{version}_{system}_{machine}.tar.gz"
            expected = _expected_digest(version, asset)
            with tempfile.TemporaryDirectory(dir=root) as scratch:
                archive = Path(scratch, asset)
                if _download(version, asset, archive) != expected:
                    raise PrerequisiteNotMetError(
                        f"Beads {asset} failed sha256 verification."
                    )
                staged = Path(scratch, "bd")
                _extract_bd(archive, staged)
                target = root / version
                target.mkdir(exist_ok=True)
                os.replace(staged, target / "bd")
        except (URLError, OSError, tarfile.TarError) as exc:
            raise PrerequisiteNotMetError(
                f"Automatic Beads installation failed: {exc}. {_MANUAL}"
            ) from exc
        return str(target / "bd")

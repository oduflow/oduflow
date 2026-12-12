from __future__ import annotations

import hashlib
import io
import os
import stat
import subprocess
import tarfile
from pathlib import Path

import pytest

from oduflow import beads_install
from oduflow.errors import PrerequisiteNotMetError

FAKE_BD = "#!/bin/sh\necho 'bd version {version} (test)'\n"


@pytest.fixture(autouse=True)
def isolated(monkeypatch):
    monkeypatch.delenv("ODUFLOW_BEADS_BIN", raising=False)
    monkeypatch.setattr(beads_install.shutil, "which", lambda name: None)
    monkeypatch.setattr(beads_install, "_checked", {})
    monkeypatch.setattr(beads_install, "_auto_install", False)
    monkeypatch.setattr(beads_install, "_cache_root", None)


def _script(path: Path, version: str = "1.3.4") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(FAKE_BD.format(version=version))
    path.chmod(path.stat().st_mode | stat.S_IXUSR)
    return path


def _archive(version: str) -> bytes:
    data = io.BytesIO()
    body = FAKE_BD.format(version=version).encode()
    with tarfile.open(fileobj=data, mode="w:gz") as tar:
        for name, content in (("README.md", b"readme"), ("bd", body)):
            info = tarfile.TarInfo(name)
            info.size = len(content)
            info.mode = 0o755
            tar.addfile(info, io.BytesIO(content))
    return data.getvalue()


class _Response(io.BytesIO):
    def __init__(self, body: bytes = b"", url: str = ""):
        super().__init__(body)
        self.url = url

    def geturl(self) -> str:
        return self.url


def _github(monkeypatch, version: str, archive: bytes, digest: str | None = None):
    asset = f"beads_{version}_linux_amd64.tar.gz"
    digest = digest or hashlib.sha256(archive).hexdigest()
    calls = []

    def fake_open(url, method="GET"):
        calls.append(url)
        if url.endswith("/releases/latest"):
            return _Response(url=f"{beads_install._RELEASES}/tag/v{version}")
        if url.endswith("/checksums.txt"):
            return _Response(f"{'0' * 64}  other.tar.gz\n{digest}  {asset}\n".encode())
        if url.endswith(asset):
            return _Response(archive)
        raise AssertionError(url)

    monkeypatch.setattr(beads_install, "_open", fake_open)
    monkeypatch.setattr(beads_install, "_platform", lambda: ("linux", "amd64"))
    return calls


def test_missing_binary_without_auto_install_never_downloads(monkeypatch, tmp_path):
    beads_install.configure(auto_install=False, cache_dir=str(tmp_path))
    monkeypatch.setattr(
        beads_install, "_open", lambda *a, **k: pytest.fail("network used")
    )
    with pytest.raises(PrerequisiteNotMetError, match="Install Beads"):
        beads_install.binary()


def test_unconfigured_module_never_downloads(monkeypatch):
    monkeypatch.setattr(
        beads_install, "_open", lambda *a, **k: pytest.fail("network used")
    )
    with pytest.raises(PrerequisiteNotMetError):
        beads_install.binary()


def test_explicit_binary_and_path_take_precedence(monkeypatch, tmp_path):
    explicit = _script(tmp_path / "explicit" / "bd")
    on_path = _script(tmp_path / "path" / "bd")
    monkeypatch.setattr(
        beads_install.shutil,
        "which",
        lambda name: str(explicit if name == str(explicit) else on_path),
    )
    beads_install.configure(auto_install=True, cache_dir=str(tmp_path / "cache"))
    assert beads_install.binary() == str(on_path)
    monkeypatch.setenv("ODUFLOW_BEADS_BIN", str(explicit))
    assert beads_install.binary() == str(explicit)


def test_old_binary_is_rejected(monkeypatch, tmp_path):
    old = _script(tmp_path / "bd", version="0.9.1")
    monkeypatch.setattr(beads_install.shutil, "which", lambda name: str(old))
    with pytest.raises(PrerequisiteNotMetError, match="is 0.9.1"):
        beads_install.binary()


def test_version_check_is_cached(monkeypatch, tmp_path):
    bd = _script(tmp_path / "bd")
    monkeypatch.setattr(beads_install.shutil, "which", lambda name: str(bd))
    runs = []
    real_run = subprocess.run

    def counting_run(*args, **kwargs):
        runs.append(args)
        return real_run(*args, **kwargs)

    monkeypatch.setattr(beads_install.subprocess, "run", counting_run)
    beads_install.binary()
    beads_install.binary()
    assert len(runs) == 1


def test_auto_install_downloads_verifies_and_caches(monkeypatch, tmp_path):
    calls = _github(monkeypatch, "1.3.4", _archive("1.3.4"))
    beads_install.configure(auto_install=True, cache_dir=str(tmp_path))
    path = beads_install.binary()
    assert path == str(tmp_path / "beads" / "1.3.4" / "bd")
    assert os.access(path, os.X_OK)
    assert not (tmp_path / "beads" / "1.3.4" / "README.md").exists()
    assert len(calls) == 3
    # The cached copy is used without contacting GitHub again.
    assert beads_install.binary() == path
    assert len(calls) == 3


def test_newest_cached_version_wins(tmp_path):
    _script(tmp_path / "beads" / "1.3.4" / "bd")
    newest = _script(tmp_path / "beads" / "1.10.0" / "bd", version="1.10.0")
    beads_install.configure(auto_install=False, cache_dir=str(tmp_path))
    assert beads_install.binary() == str(newest)


def test_checksum_mismatch_installs_nothing(monkeypatch, tmp_path):
    _github(monkeypatch, "1.3.4", _archive("1.3.4"), digest="f" * 64)
    beads_install.configure(auto_install=True, cache_dir=str(tmp_path))
    with pytest.raises(PrerequisiteNotMetError, match="sha256"):
        beads_install.binary()
    assert not (tmp_path / "beads" / "1.3.4" / "bd").exists()


def test_network_failure_explains_manual_install(monkeypatch, tmp_path):
    from urllib.error import URLError

    def offline(*args, **kwargs):
        raise URLError("unreachable")

    monkeypatch.setattr(beads_install, "_open", offline)
    monkeypatch.setattr(beads_install, "_platform", lambda: ("linux", "amd64"))
    beads_install.configure(auto_install=True, cache_dir=str(tmp_path))
    with pytest.raises(PrerequisiteNotMetError, match="beads_auto_install|ODUFLOW"):
        beads_install.binary()


@pytest.mark.parametrize(
    ("machine", "expected"),
    [("x86_64", "amd64"), ("AMD64", "amd64"), ("aarch64", "arm64"), ("arm64", "arm64")],
)
def test_platform_mapping(monkeypatch, machine, expected):
    monkeypatch.setattr(beads_install.sys, "platform", "linux")
    monkeypatch.setattr(beads_install.platform, "machine", lambda: machine)
    assert beads_install._platform() == ("linux", expected)


def test_unsupported_platform(monkeypatch):
    monkeypatch.setattr(beads_install.sys, "platform", "linux")
    monkeypatch.setattr(beads_install.platform, "machine", lambda: "riscv64")
    with pytest.raises(PrerequisiteNotMetError, match="No Beads release"):
        beads_install._platform()


def test_settings_default_and_toml(tmp_path):
    from oduflow.settings import Settings

    assert Settings().beads_auto_install is True
    toml = tmp_path / "oduflow.toml"
    toml.write_text("[server]\nbeads_auto_install = false\n[team.1]\n")
    assert Settings.from_toml(str(toml)).beads_auto_install is False

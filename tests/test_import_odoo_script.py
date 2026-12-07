"""Run the real import-odoo.sh client against a fake Odoo.sh home and a stub curl."""

import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "oduflow"
    / "templates"
    / "import-odoo.sh"
)
DB = "acme-main-123"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")

# Answers the importer's requests: /status reports the manifest and dump as
# already uploaded (so no dd-based dump upload runs), /finalize succeeds, and
# streamed bodies (-T -) are drained. Every call is logged as a JSON argv line.
_CURL_STUB = """\
import json, os, sys
args = sys.argv[1:]
with open(os.environ["CURL_LOG"], "a") as log:
    log.write(json.dumps(args) + "\\n")
url = next((a for a in args if a.startswith("http")), "")
out = args[args.index("-o") + 1] if "-o" in args else None
if "-T" in args:
    sys.stdin.buffer.read()
if url.endswith("/api/templates/import/status"):
    body = {"ok": True, "progress": {"manifest": True, "dump": True}}
elif "/api/templates/import/finalize" in url:
    filestore = "kept" if "without_filestore=1" in url else "imported"
    body = {
        "ok": True,
        "result": {"template_name": "acme", "template_db": "db", "filestore": filestore},
    }
else:
    body = None
if body is not None and out:
    with open(out, "w") as f:
        json.dump(body, f)
"""

# The importer runs on Linux and reads byte ranges with GNU dd. Elsewhere, stand
# in for it, insisting on the byte-range flags: without them GNU dd would treat
# skip/count as 1 MiB blocks and corrupt every part after the first.
_DD_STUB = """\
import sys
args = dict(arg.split("=", 1) for arg in sys.argv[1:])
if set(args.get("iflag", "").split(",")) != {"skip_bytes", "count_bytes"}:
    sys.exit("dd stub: iflag=skip_bytes,count_bytes is required")
with open(args["if"], "rb") as src:
    src.seek(int(args["skip"]))
    sys.stdout.buffer.write(src.read(int(args["count"])))
"""


def _gnu_dd() -> bool:
    try:
        proc = subprocess.run(["dd", "--version"], capture_output=True, text=True)
    except OSError:
        return False
    return proc.returncode == 0 and "GNU" in proc.stdout


_HAS_GNU_DD = _gnu_dd()


def _home(tmp_path, *, with_filestore):
    home = tmp_path / "home"
    backups = home / "backup.daily"
    backups.mkdir(parents=True)
    (backups / f"{DB}_daily.sql.gz").write_bytes(b"gz")
    (backups / f"{DB}_daily.json").write_text("{}")
    if with_filestore:
        chunk = backups / f"{DB}_daily/home/odoo/data/filestore/{DB}/ab"
        chunk.mkdir(parents=True)
        (chunk / "abcdef").write_bytes(b"blob")
    return home


def _run(tmp_path, home, *flags):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir()
    stub = stub_dir / "curl"
    stub.write_text(f"#!{sys.executable}\n{_CURL_STUB}")
    stub.chmod(0o755)
    ps = stub_dir / "ps"
    ps.write_text("#!/bin/sh\necho 'Odoo.sh production build'\n")
    ps.chmod(0o755)
    if not _HAS_GNU_DD:
        dd = stub_dir / "dd"
        dd.write_text(f"#!{sys.executable}\n{_DD_STUB}")
        dd.chmod(0o755)
    log = tmp_path / "curl.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "PGDATABASE": DB,
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "CURL_LOG": str(log),
    }
    proc = subprocess.run(
        ["bash", str(SCRIPT), "--server", "https://srv", "--token", "tok", *flags],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    urls = []
    if log.exists():
        for line in log.read_text().splitlines():
            urls += [a for a in json.loads(line) if a.startswith("http")]
    return proc, urls


def test_without_filestore_imports_a_backup_that_has_no_filestore(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(tmp_path, home, "--without-filestore")

    assert proc.returncode == 0, proc.stderr
    assert "filestore: skipped (--without-filestore)" in proc.stdout
    assert "https://srv/api/templates/import/finalize?without_filestore=1" in urls
    assert not any("/filestore?chunk=" in u for u in urls)
    assert (
        "Filestore: not imported — the template keeps its existing filestore"
        in proc.stdout
    )


def test_without_filestore_does_not_upload_an_existing_filestore(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, "--without-filestore")

    assert proc.returncode == 0, proc.stderr
    assert not any("/filestore?chunk=" in u for u in urls)
    assert "https://srv/api/templates/import/finalize?without_filestore=1" in urls


def test_missing_filestore_without_flag_fails_before_upload(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(tmp_path, home)

    assert proc.returncode == 3
    assert "filestore directory not found" in proc.stderr
    assert "--without-filestore" in proc.stderr
    assert not any("/api/templates/import" in u for u in urls)


def test_full_import_uploads_filestore_chunks(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home)

    assert proc.returncode == 0, proc.stderr
    assert "https://srv/api/templates/import/filestore?chunk=ab" in urls
    assert "https://srv/api/templates/import/finalize" in urls
    assert not any("without_filestore" in u for u in urls)
    assert "Filestore: imported" in proc.stdout


def test_help_prints_the_whole_header_and_nothing_else(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(tmp_path, home, "--help")

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "--without-filestore" in proc.stdout
    assert lines[-1] == "dashboard and is valid for 15 minutes."
    assert not any(line.startswith("!") for line in lines)  # no shebang
    assert urls == []


def _uploaded(urls):
    return [u for u in urls if "/addon?" in u]


@pytest.mark.parametrize(
    ("flags", "expected"),
    [
        (["--with-enterprise"], ["enterprise"]),
        (["--with-themes"], ["themes"]),
        (["--with-enterprise", "--with-themes"], ["enterprise", "themes"]),
        (["--with-extra-addons"], []),
    ],
)
def test_addon_fallback_uses_only_requested_checkouts(tmp_path, flags, expected):
    home = _home(tmp_path, with_filestore=False)
    for name in ("enterprise", "themes", "user"):
        (home / "src" / name).mkdir(parents=True)

    proc, urls = _run(tmp_path, home, "--without-filestore", *flags)

    assert proc.returncode == 0, proc.stderr
    uploads = _uploaded(urls)
    assert len(uploads) == len(expected)
    for name in expected:
        assert any(f"name={name}&" in u and f"category={name}&" in u for u in uploads)
    assert "WARNING:" not in proc.stderr
    assert "NOT imported" not in proc.stdout


def test_missing_fallback_checkout_warns_and_imports_available_checkout(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    (home / "src/themes").mkdir(parents=True)

    proc, urls = _run(
        tmp_path, home, "--without-filestore", "--with-enterprise", "--with-themes"
    )

    assert proc.returncode == 0, proc.stderr
    assert f"WARNING: {home}/src/enterprise not found" in proc.stderr
    assert any("/addon?name=themes&" in u for u in urls)
    assert "https://srv/api/templates/import/finalize?without_filestore=1" in urls
    # The skipped category is repeated after the finalize summary.
    tail = proc.stdout.split(">> Done")[1]
    assert "requested addons were NOT imported" in tail
    assert f"- enterprise ({home}/src/enterprise not found)" in tail
    assert "- themes" not in tail


def test_category_missing_from_addons_path_uses_fallback_checkout(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    (home / "src/enterprise").mkdir(parents=True)
    themes = home / "src/themes"
    themes.mkdir()
    conf = home / ".config/odoo/odoo.conf"
    conf.parent.mkdir(parents=True)
    conf.write_text(f"[options]\naddons_path = {themes}\n")

    proc, urls = _run(
        tmp_path, home, "--without-filestore", "--with-enterprise", "--with-themes"
    )

    assert proc.returncode == 0, proc.stderr
    uploads = _uploaded(urls)
    assert len([u for u in uploads if "/addon?name=themes&" in u]) == 1
    assert len([u for u in uploads if "/addon?name=enterprise&" in u]) == 1
    assert "WARNING:" not in proc.stderr


def test_fallback_finds_extra_repos_among_user_submodules(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    user = home / "src/user"
    user.mkdir(parents=True)
    (user / ".git").mkdir()  # the user repo itself is not an extra repo
    (user / "my_module").mkdir()
    (user / "my_module/__manifest__.py").write_text("{}")
    for repo in ("oca-web", "vendor/oca-tools", "docs-only"):
        (user / repo).mkdir(parents=True)
        (user / repo / ".git").write_text("gitdir: ../.git/modules/x\n")
    for repo, module in (("oca-web", "web_x"), ("vendor/oca-tools", "tool_x")):
        (user / repo / module).mkdir()
        (user / repo / module / "__manifest__.py").write_text("{}")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-extra-addons")

    assert proc.returncode == 0, proc.stderr
    uploads = _uploaded(urls)
    assert len(uploads) == 2
    assert any("name=oca-web&" in u and "category=extra&" in u for u in uploads)
    assert any("name=vendor-oca-tools&" in u for u in uploads)
    assert "WARNING:" not in proc.stderr


def test_fallback_without_user_repo_reports_missing_extras(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-extra-addons")

    assert proc.returncode == 0, proc.stderr
    assert _uploaded(urls) == []
    assert f"WARNING: {home}/src/user not found" in proc.stderr
    assert "- extra addon repositories" in proc.stdout.split(">> Done")[1]


def test_fallback_checkout_under_home_with_comma(tmp_path):
    home = _home(tmp_path / "a,b", with_filestore=False)
    (home / "src/enterprise").mkdir(parents=True)
    (home / "src/enterprise/module.txt").write_text("x")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-enterprise")

    assert proc.returncode == 0, proc.stderr
    assert len([u for u in _uploaded(urls) if "name=enterprise&" in u]) == 1

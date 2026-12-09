"""Run the real import-odoo.sh client against a fake Odoo.sh home and a stub curl."""

import io
import json
import os
import shutil
import subprocess
import sys
import tarfile
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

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
# streamed bodies (-T -) are captured. Every call is logged as a JSON argv line.
# $CURL_STATUS maps URL substrings to an HTTP status for matching requests: 401
# answers like the server for an expired token. The status goes to stdout for
# -w '%{http_code}'.
_CURL_STUB = """\
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
log_path = Path(os.environ["CURL_LOG"])
request_id = len(log_path.read_bytes().splitlines()) if log_path.exists() else 0
with log_path.open("a") as log:
    log.write(json.dumps(args) + "\\n")
url = next((a for a in args if a.startswith("http")), "")
out = args[args.index("-o") + 1] if "-o" in args else None
if "-T" in args:
    log_path.with_suffix(f".{request_id}.body").write_bytes(sys.stdin.buffer.read())
code = next(
    (c for part, c in json.loads(os.environ.get("CURL_STATUS") or "{}").items()
     if part in url),
    200,
)
if code == 401:
    body = {"ok": False, "error": "Import token has expired: it was not used for 15 minutes."}
elif code != 200:
    body = {"ok": False, "error": "Bad gateway"}
elif url.endswith("/api/templates/import/status"):
    body = {
        "ok": True,
        "template_name": "acme",
        "progress": json.loads(os.environ["IMPORT_PROGRESS"]),
    }
elif "/api/templates/import/finalize" in url:
    filestore = "kept" if "without_filestore=1" in url else "imported"
    body = {
        "ok": True,
        "result": {"template_name": "acme", "template_db": "db", "filestore": filestore},
    }
elif "/api/templates/import/" in url:
    body = {"ok": True}
else:
    body = None
if body is not None and out:
    with open(out, "w") as f:
        json.dump(body, f)
if "-w" in args:
    sys.stdout.write(str(code))
"""

# The importer runs on Linux and reads byte ranges with GNU dd. Elsewhere, stand
# in for it, including GNU dd's block units when the byte-range flags are absent.
_DD_STUB = """\
import sys
args = dict(arg.split("=", 1) for arg in sys.argv[1:])
flags = args.get("iflag", "").split(",")
block = int(args["bs"])
with open(args["if"], "rb") as src:
    src.seek(int(args["skip"]) * (1 if "skip_bytes" in flags else block))
    sys.stdout.buffer.write(
        src.read(int(args["count"]) * (1 if "count_bytes" in flags else block))
    )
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


def _stub(path, contents):
    path.write_text(contents)
    path.chmod(0o755)


def _calls(tmp_path):
    log = tmp_path / "curl.log"
    if not log.exists():
        return
    for request_id, line in enumerate(log.read_text().splitlines()):
        args = json.loads(line)
        url = next((a for a in args if a.startswith("http")), "")
        body = log.with_suffix(f".{request_id}.body")
        yield url, args, body.read_bytes() if body.exists() else b""


def _run(
    tmp_path,
    home,
    *flags,
    progress=None,
    script=SCRIPT,
    portable_dd=False,
    find_stub=None,
    http_status=None,
):
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(parents=True)
    _stub(stub_dir / "curl", f"#!{sys.executable}\n{_CURL_STUB}")
    _stub(stub_dir / "ps", "#!/bin/sh\necho 'Odoo.sh production build'\n")
    _stub(stub_dir / "sleep", "#!/bin/sh\nexit 0\n")
    if portable_dd or not _HAS_GNU_DD:
        _stub(stub_dir / "dd", f"#!{sys.executable}\n{_DD_STUB}")
    if find_stub:
        _stub(stub_dir / "find", find_stub)
    log = tmp_path / "curl.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "PGDATABASE": DB,
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "CURL_LOG": str(log),
        "IMPORT_PROGRESS": json.dumps(
            {"manifest": True, "dump": True} if progress is None else progress
        ),
        "CURL_STATUS": json.dumps(http_status or {}),
    }
    proc = subprocess.run(
        ["bash", str(script), "--server", "https://srv", "--token", "tok", *flags],
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
    )
    urls = [url for url, _, _ in _calls(tmp_path) if url]
    return proc, urls


@pytest.mark.parametrize(
    "portable_dd",
    [
        pytest.param(
            False,
            marks=pytest.mark.skipif(not _HAS_GNU_DD, reason="GNU dd required"),
            id="gnu",
        ),
        pytest.param(True, id="portable"),
    ],
)
def test_dump_upload_sends_exact_bytes_for_each_range(tmp_path, portable_dd):
    home = _home(tmp_path, with_filestore=False)
    dump = b"\x1f\x8b\x00\x01\x02\x03\xaa\xff"
    (home / "backup.daily" / f"{DB}_daily.sql.gz").write_bytes(dump)
    script = tmp_path / "import-odoo.sh"
    script.write_text(
        SCRIPT.read_text().replace("PART_BYTES=$((90 * 1024 * 1024))", "PART_BYTES=5")
    )

    proc, _ = _run(
        tmp_path,
        home,
        "--without-filestore",
        progress={"manifest": True},
        script=script,
        portable_dd=portable_dd,
    )

    assert proc.returncode == 0, proc.stderr
    parts = [
        (parse_qs(urlsplit(url).query), len(body), body)
        for url, _, body in _calls(tmp_path)
        if "/dump?" in url
    ]
    assert parts == [
        ({"offset": ["0"], "total": ["8"]}, 5, dump[:5]),
        ({"offset": ["5"], "total": ["8"]}, 3, dump[5:]),
    ]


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
    assert (
        lines[-1]
        == "the same template: the import resumes from the parts already uploaded."
    )
    assert not any(line.startswith("!") for line in lines)  # no shebang
    assert urls == []


def _assert_new_token_instructions(proc):
    assert proc.returncode == 4, proc.stderr
    assert "no longer accepts this import token" in proc.stderr
    assert "Import token has expired" in proc.stderr  # the server's own reason
    assert "generate a new command for the same template ('acme')" in proc.stderr
    assert "It skips what is already uploaded." in proc.stderr
    assert "Re-run the same command" not in proc.stderr


def test_expired_token_mid_filestore_asks_for_a_new_token(tmp_path):
    # #412: a 401 is not retried with the same token, and the user is told how
    # to continue instead of "re-run the same command".
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/filestore?chunk=": 401})

    _assert_new_token_instructions(proc)
    assert [u for u in urls if "/filestore?chunk=" in u] == [
        "https://srv/api/templates/import/filestore?chunk=ab"
    ]
    assert not any("/finalize" in u for u in urls)


def test_expired_token_at_start_asks_for_a_new_token(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/status": 401})

    assert proc.returncode == 4, proc.stderr
    assert "no longer accepts this import token" in proc.stderr
    assert "generate a new command for the same template." in proc.stderr
    assert [u for u in urls if "/api/" in u] == [
        "https://srv/api/templates/import/status"
    ]


def test_expired_token_mid_dump_asks_for_a_new_token(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        progress={"manifest": True},
        http_status={"/dump?": 401},
    )

    _assert_new_token_instructions(proc)
    assert len([u for u in urls if "/dump?" in u]) == 1


def test_expired_token_mid_addon_removes_the_temporary_tar(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    enterprise = home / "src" / "enterprise" / "web_studio"
    enterprise.mkdir(parents=True)
    (enterprise / "__manifest__.py").write_text("{}")

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        "--with-enterprise",
        http_status={"/addon?": 401},
    )

    _assert_new_token_instructions(proc)
    assert any("/addon?" in u for u in urls)
    assert not list(home.glob(".oduflow-addon-*"))


def test_expired_token_at_finalize_asks_for_a_new_token(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, _ = _run(tmp_path, home, http_status={"/finalize": 401})

    _assert_new_token_instructions(proc)


def test_transient_upload_failure_is_retried_then_explained(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/filestore?chunk=": 502})

    assert proc.returncode == 5, proc.stderr
    assert len([u for u in urls if "/filestore?chunk=" in u]) == 3
    assert "filestore chunk 'ab': HTTP 502: Bad gateway" in proc.stderr
    assert "Re-run the same command to resume." in proc.stderr
    assert "generate a new command for the same" in proc.stderr


def _uploaded(urls):
    return [u for u in urls if "/addon?" in u]


def _addons_path(home, paths):
    conf = home / ".config/odoo/odoo.conf"
    conf.parent.mkdir(parents=True, exist_ok=True)
    conf.write_text(f"[options]\naddons_path = {','.join(map(str, paths))}\n")
    return conf


def _git(repo, *args):
    return subprocess.run(
        [
            "git",
            "-C",
            str(repo),
            "-c",
            "user.name=Odoo.sh test",
            "-c",
            "user.email=odoosh@example.invalid",
            "-c",
            "protocol.file.allow=always",
            *args,
        ],
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def _git_repo(path, files=None):
    path.mkdir(parents=True)
    _git(path, "init", "-b", "18.0")
    if files:
        for name, content in files.items():
            file = path / name
            file.parent.mkdir(parents=True, exist_ok=True)
            file.write_text(content)
        _git(path, "add", ".")
        _git(path, "commit", "-m", "Pinned files")
    return path


def _add_submodule(user, source, path):
    _git(user, "submodule", "add", "--", str(source), path)
    _git(user, "commit", "-m", f"Add {path}")
    _git(user, "submodule", "update", "--checkout", "--force", "--", path)
    return user / path


def _pinned_https_submodule(tmp_path, home):
    user = _git_repo(home / "src/user")
    source = _git_repo(
        tmp_path / "origin",
        {"addons/app_x/__manifest__.py": "{}", "README.txt": "pinned checkout"},
    )
    checkout = _add_submodule(user, source, "vendor/pinned")
    (source / "README.txt").write_text("new branch contents")
    _git(source, "commit", "-am", "Advance 18.0")
    _git(checkout, "fetch", "origin")
    assert _git(checkout, "rev-parse", "HEAD") != _git(
        checkout, "rev-parse", "origin/18.0"
    )
    _git(checkout, "remote", "set-url", "origin", "https://github.com/OCA/pinned.git")
    return checkout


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
    _addons_path(home, [themes])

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


def test_fallback_reports_uninitialized_submodule_and_imports_available_checkout(
    tmp_path,
):
    home = _home(tmp_path, with_filestore=False)
    checkout = _pinned_https_submodule(tmp_path, home)
    user = home / "src/user"
    docs = _git_repo(tmp_path / "docs", {"README.txt": "documentation"})
    _add_submodule(user, docs, "docs-only")
    missing = _add_submodule(user, tmp_path / "origin", "not initialized")
    _git(user, "submodule", "deinit", "--", missing.name)
    legacy = _git_repo(
        tmp_path / "legacy",
        {"addons/old_app/__openerp__.py": "{}", "LICENSE": "license"},
    )
    _add_submodule(user, legacy, "vendor/legacy")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-extra-addons")

    assert proc.returncode == 0, proc.stderr
    files = {}
    for url, _, body in _calls(tmp_path):
        if "/addon?" in url:
            name = parse_qs(urlsplit(url).query)["name"][0]
            with tarfile.open(fileobj=io.BytesIO(body)) as archive:
                files[name] = {
                    member.name: archive.extractfile(member).read()
                    for member in archive
                    if member.isfile()
                }
    assert files == {
        "vendor-pinned": {
            "pinned/addons/app_x/__manifest__.py": b"{}",
            "pinned/README.txt": b"pinned checkout",
        },
        "vendor-legacy": {
            "legacy/addons/old_app/__openerp__.py": b"{}",
            "legacy/LICENSE": b"license",
        },
    }
    assert not any("/addon-remote" in url for url in urls)
    summary = proc.stdout.split(">> Done")[1]
    assert "extra addon discovery was incomplete" in summary
    assert f"submodule {missing} unavailable for inspection" in summary
    assert "docs-only" not in summary
    assert str(checkout) not in summary
    assert not (missing / ".git").exists()


def test_find_failure_reports_partial_discovery_after_finalize(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    repo = home / "src/user/available"
    (repo / ".git").mkdir(parents=True)
    (repo / "app").mkdir()
    (repo / "app/__manifest__.py").write_text("{}")

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        "--with-extra-addons",
        find_stub='#!/bin/sh\nprintf "%s\\0" "$1/available/.git"\nexit 1\n',
    )

    assert proc.returncode == 0, proc.stderr
    assert len(_uploaded(urls)) == 1
    assert "name=available&" in _uploaded(urls)[0]
    assert "find failed" in proc.stdout.split(">> Done")[1]


def test_https_checkout_with_named_branch_announces_remote(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    checkout = _pinned_https_submodule(tmp_path, home)
    _git(checkout, "switch", "-c", "my-branch")
    _addons_path(home, [checkout / "addons"])

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-extra-addons")

    assert proc.returncode == 0, proc.stderr
    assert _uploaded(urls) == []
    assert [
        json.loads(args[args.index("--data-binary") + 1])
        for url, args, _ in _calls(tmp_path)
        if url.endswith("/addon-remote")
    ] == [
        {
            "name": "vendor-pinned",
            "origin_url": "https://github.com/OCA/pinned.git",
            "branch": "my-branch",
        },
    ]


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

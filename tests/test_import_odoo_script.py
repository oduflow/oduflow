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

from oduflow.import_tokens import EXPIRED_MESSAGE

SCRIPT = (
    Path(__file__).resolve().parents[1]
    / "src"
    / "oduflow"
    / "templates"
    / "import-odoo.sh"
)
DB = "acme-main-123"

_NEEDS_NEWER_BASH = (
    not shutil.which("bash")
    or subprocess.run(
        ["bash", "-c", "(( BASH_VERSINFO[0] >= 4 ))"], capture_output=True
    ).returncode
    != 0
)
_BASH_REASON = "The Odoo.sh importer requires Bash 4+ for associative arrays"
pytestmark = pytest.mark.skipif(_NEEDS_NEWER_BASH, reason=_BASH_REASON)

# Answers the importer's requests: /status reports the manifest and dump as
# already uploaded (so no dd-based dump upload runs), /finalize succeeds, and
# streamed bodies (-T -) are captured. Every call is logged as a JSON argv line.
# $CURL_STATUS maps URL substrings to the answer for matching requests: an HTTP
# status, or {"code", "exit", "body", "times"} — curl's exit code, a raw body
# (str) or JSON body, and how many matching requests get it before the rest
# succeed. A 401 answers like the server for an expired token. The status goes
# to stdout for -w '%{http_code}'.
_CURL_STUB = """\
import json, os, sys
from pathlib import Path
args = sys.argv[1:]
log_path = Path(os.environ["CURL_LOG"])
earlier = log_path.read_text().splitlines() if log_path.exists() else []
request_id = len(earlier)
with log_path.open("a") as log:
    log.write(json.dumps(args) + "\\n")
url = next((a for a in args if a.startswith("http")), "")
out = args[args.index("-o") + 1] if "-o" in args else None
if "-T" in args:
    log_path.with_suffix(f".{request_id}.body").write_bytes(sys.stdin.buffer.read())
part, spec = next(
    ((part, c) for part, c in json.loads(os.environ.get("CURL_STATUS") or "{}").items()
     if part in url),
    (None, 200),
)
if not isinstance(spec, dict):
    spec = {"code": spec}
if "times" in spec and sum(
    any(part in a for a in json.loads(line)) for line in earlier
) >= spec["times"]:
    spec = {"code": 200}
code = spec.get("code", 200)
if "body" in spec:
    body = spec["body"]
elif code == 401:
    body = {"ok": False, "error": os.environ["EXPIRED_MESSAGE"]}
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
    if "offset=" in url:
        from urllib.parse import parse_qs, urlsplit
        query = parse_qs(urlsplit(url).query)
        size = log_path.with_suffix(f".{request_id}.body").stat().st_size
        received = int(query["offset"][0]) + size
        body.update(received=received, complete=received == int(query["total"][0]))
else:
    body = None
if body is not None and out:
    with open(out, "w") as f:
        f.write(body) if isinstance(body, str) else json.dump(body, f)
if "-w" in args:
    sys.stdout.write(str(code))
if spec.get("exit"):
    sys.stderr.write(f"curl: ({spec['exit']}) stub failure\\n")
    sys.exit(spec["exit"])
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
    tar_stub=None,
    http_status=None,
):
    if _NEEDS_NEWER_BASH:
        pytest.skip(_BASH_REASON)
    stub_dir = tmp_path / "bin"
    stub_dir.mkdir(parents=True)
    _stub(stub_dir / "curl", f"#!{sys.executable}\n{_CURL_STUB}")
    _stub(stub_dir / "ps", "#!/bin/sh\necho 'Odoo.sh production build'\n")
    _stub(stub_dir / "sleep", "#!/bin/sh\nexit 0\n")
    if portable_dd or not _HAS_GNU_DD:
        _stub(stub_dir / "dd", f"#!{sys.executable}\n{_DD_STUB}")
    if find_stub:
        _stub(stub_dir / "find", find_stub)
    if tar_stub:
        _stub(stub_dir / "tar", tar_stub)
    log = tmp_path / "curl.log"
    env = {
        **os.environ,
        "HOME": str(home),
        "PGDATABASE": DB,
        # macOS bsdtar otherwise includes metadata files absent on Odoo.sh.
        "COPYFILE_DISABLE": "1",
        "PATH": f"{stub_dir}{os.pathsep}{os.environ['PATH']}",
        "CURL_LOG": str(log),
        "IMPORT_PROGRESS": json.dumps(
            {"manifest": True, "dump": True} if progress is None else progress
        ),
        "CURL_STATUS": json.dumps(http_status or {}),
        "EXPIRED_MESSAGE": EXPIRED_MESSAGE,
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
    assert "https://srv/api/templates/import/filestore?chunk=ab&trailer=1" in urls
    assert "https://srv/api/templates/import/finalize?expected_chunks=ab" in urls
    assert not any("without_filestore" in u for u in urls)
    assert "Filestore: imported" in proc.stdout


def test_help_prints_the_whole_header_and_nothing_else(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(tmp_path, home, "--help")

    assert proc.returncode == 0, proc.stderr
    lines = proc.stdout.splitlines()
    assert "--without-filestore" in proc.stdout
    assert lines[-1] == "resumes from the parts already uploaded."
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
        "https://srv/api/templates/import/filestore?chunk=ab&trailer=1"
    ]
    assert not any("/finalize" in u for u in urls)


def test_expired_token_at_start_asks_for_a_new_token(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/status": 401})

    assert proc.returncode == 4, proc.stderr
    assert "no longer accepts this import token" in proc.stderr
    assert "generate a new command for the same template\n" in proc.stderr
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


UNKNOWN_TOKEN = {
    "code": 401,
    "body": {"ok": False, "error": "Invalid or unknown import token."},
}
PROXY_401 = {
    "code": 401,
    "body": "<html><head><title>401 Authorization Required</title></head></html>",
}


def test_expired_token_lists_the_options_to_repeat(tmp_path):
    # A new command from the dashboard starts with every option cleared; the
    # resumed run must ask for the same addons and filestore mode.
    home = _home(tmp_path, with_filestore=False)
    (home / "src/enterprise/web_studio").mkdir(parents=True)

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        "--with-enterprise",
        http_status={"/addon?": 401},
    )

    _assert_new_token_instructions(proc)
    assert "with the same options as this run:" in proc.stderr
    assert "ticked:   Enterprise addons, Database only" in proc.stderr
    assert "unticked: Themes, Extra addons" in proc.stderr
    assert '"Continue if some addons are unavailable" choice' in proc.stderr
    assert not any("/finalize" in u for u in urls)


def test_expired_token_without_options_asks_to_leave_them_unticked(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, _ = _run(tmp_path, home, http_status={"/filestore?chunk=": 401})

    _assert_new_token_instructions(proc)
    assert (
        "unticked: Enterprise addons, Themes, Extra addons, Database only"
        in proc.stderr
    )
    assert "ticked:  " not in proc.stderr.replace("unticked:", "")


def test_retry_hint_lists_the_options_to_repeat(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, _ = _run(
        tmp_path, home, "--with-themes", http_status={"/filestore?chunk=": 502}
    )

    assert proc.returncode == 5, proc.stderr
    assert "Re-run the same command to resume." in proc.stderr
    assert "ticked:   Themes" in proc.stderr


def _assert_check_templates_first(proc, template="template 'acme'"):
    assert proc.returncode == 4, proc.stderr
    assert "does not know this import token" in proc.stderr
    assert "Invalid or unknown import token." in proc.stderr  # the server's reason
    assert "Templates tab" in proc.stderr
    assert f"for the {template}.\n" in proc.stderr
    assert "template name alone" in proc.stderr
    assert "If it is there, the import is done" not in proc.stderr
    # Nothing staged survives a completed import: no promise to resume.
    assert "What was uploaded so far is kept" not in proc.stderr
    assert "It skips what is already uploaded." not in proc.stderr


def test_unknown_token_at_start_checks_templates_before_a_new_token(tmp_path):
    # Re-running a command whose finalize reply was lost: the template may be
    # published already, and the template name is not known yet.
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/status": UNKNOWN_TOKEN})

    _assert_check_templates_first(proc, "template you were importing into")
    assert "with the same options as this run:" in proc.stderr
    assert [u for u in urls if "/api/" in u] == [
        "https://srv/api/templates/import/status"
    ]


def test_unknown_token_mid_upload_checks_templates_first(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/filestore?chunk=": UNKNOWN_TOKEN})

    _assert_check_templates_first(proc)
    assert len([u for u in urls if "/filestore?chunk=" in u]) == 1
    assert not any("/finalize" in u for u in urls)


def test_unknown_token_at_finalize_checks_templates_first(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/finalize": UNKNOWN_TOKEN})

    _assert_check_templates_first(proc)
    assert len([u for u in urls if "/finalize" in u]) == 1


@pytest.mark.parametrize("where", ["/status", "/filestore?chunk=", "/finalize"])
def test_proxy_401_is_not_blamed_on_the_token(tmp_path, where):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={where: PROXY_401})

    assert proc.returncode == 4, proc.stderr
    assert "HTTP 401 that did not come from Oduflow" in proc.stderr
    assert "401 Authorization Required" in proc.stderr
    assert "The import token is not the cause" in proc.stderr
    assert "generate a new command" not in proc.stderr
    assert "import token:" not in proc.stderr
    assert len([u for u in urls if where in u]) == 1  # not retried


def test_status_refusal_shows_the_server_reason(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    busy = {
        "code": 409,
        "body": {"ok": False, "error": "Template 'acme' is busy: recover_import"},
    }

    proc, urls = _run(tmp_path, home, http_status={"/status": busy})

    assert proc.returncode == 4, proc.stderr
    assert "refused the status request (HTTP 409)" in proc.stderr
    assert "Template 'acme' is busy: recover_import" in proc.stderr
    assert "--server points at" not in proc.stderr
    assert [u for u in urls if "/api/" in u] == [
        "https://srv/api/templates/import/status"
    ]


def test_status_page_from_a_proxy_still_points_at_the_url(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    page = {"code": 404, "body": "<html>Not Found</html>"}

    proc, _ = _run(tmp_path, home, http_status={"/status": page})

    assert proc.returncode == 4, proc.stderr
    assert "unexpected response from" in proc.stderr
    assert "--server points at your Oduflow dashboard URL" in proc.stderr


def test_status_cut_off_after_2xx_is_asked_again(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(
        tmp_path, home, http_status={"/status": {"code": 200, "exit": 18, "times": 1}}
    )

    assert proc.returncode == 0, proc.stderr
    assert "curl exit 18" in proc.stderr
    assert urls.count("https://srv/api/templates/import/status") == 2


def test_dump_part_cut_off_after_2xx_is_sent_again(tmp_path):
    # HTTP 200 with curl exit 18: the part may or may not have landed. It is
    # resent (the server discards a part it already has) before moving on.
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        progress={"manifest": True},
        http_status={"/dump?": {"code": 200, "exit": 18, "times": 1}},
    )

    assert proc.returncode == 0, proc.stderr
    assert "dump part at byte 0: HTTP 200, but the reply did not arrive intact" in (
        proc.stderr
    )
    assert "(curl exit 18)" in proc.stderr
    assert [u for u in urls if "/dump?" in u] == [
        "https://srv/api/templates/import/dump?offset=0&total=2"
    ] * 2
    assert any("/finalize" in u for u in urls)


def test_dump_part_never_confirmed_stops_before_finalize(tmp_path):
    home = _home(tmp_path, with_filestore=False)

    proc, urls = _run(
        tmp_path,
        home,
        "--without-filestore",
        progress={"manifest": True},
        http_status={"/dump?": {"code": 200, "exit": 18}},
    )

    assert proc.returncode == 5, proc.stderr
    assert len([u for u in urls if "/dump?" in u]) == 3
    assert not any("/finalize" in u for u in urls)
    assert "failed to upload SQL dump after retries" in proc.stderr


def test_filestore_chunk_cut_off_after_2xx_is_sent_again(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(
        tmp_path,
        home,
        http_status={"/filestore?chunk=": {"code": 200, "exit": 18, "times": 1}},
    )

    assert proc.returncode == 0, proc.stderr
    assert len([u for u in urls if "/filestore?chunk=ab" in u]) == 2


def test_manifest_cut_off_after_2xx_is_sent_again(tmp_path):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(
        tmp_path,
        home,
        progress={"dump": True},
        http_status={"/manifest": {"code": 200, "exit": 18, "times": 1}},
    )

    assert proc.returncode == 0, proc.stderr
    assert urls.count("https://srv/api/templates/import/manifest") == 2


def test_local_tar_failure_fails_the_chunk_even_after_2xx(tmp_path):
    # Even a server that mistakenly acknowledges this cannot trigger finalize.
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, tar_stub="#!/bin/sh\nprintf partial\nexit 2\n")

    assert proc.returncode == 5, proc.stderr
    assert "filestore chunk 'ab': reading the local data failed (exit 2)" in (
        proc.stderr
    )
    assert len([u for u in urls if "/filestore?chunk=" in u]) == 3
    assert not any("/finalize" in u for u in urls)


def test_only_successfully_tarred_chunks_carry_a_completion_marker(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    tar_stub = f"""#!/bin/sh
"{shutil.which("tar")}" "$@" || exit 2
if [ ! -f "$HOME/retried" ]; then touch "$HOME/retried"; exit 1; fi
"""
    proc, _ = _run(tmp_path, home, tar_stub=tar_stub)
    assert proc.returncode == 0, proc.stderr
    failed, complete = [b for u, _, b in _calls(tmp_path) if "/filestore?" in u]
    assert not failed.endswith(b"ODUFLOW-TAR-OK\n")
    assert complete.endswith(b"ODUFLOW-TAR-OK\n")
    assert tarfile.is_tarfile(io.BytesIO(failed))


@pytest.mark.parametrize("filename", ["json", "sql.gz"])
def test_rotation_during_upload_prevents_finalize(tmp_path, filename):
    home = _home(tmp_path, with_filestore=True)
    tar_stub = f"""#!/bin/sh
echo '{{"backup_datetime_utc":"next"}}' > "$HOME/backup.daily/{DB}_daily.{filename}"
exec "{shutil.which("tar")}" "$@"
"""
    proc, urls = _run(tmp_path, home, tar_stub=tar_stub)
    assert proc.returncode == 5, proc.stderr
    assert "daily backup changed" in proc.stderr
    assert not any("/finalize" in u for u in urls)


@pytest.mark.parametrize(
    ("answer", "reason"),
    [
        ({"code": 200, "exit": 18}, "HTTP 200, but the reply did not arrive intact"),
        ({"code": "000", "exit": 28}, "no reply from the server (curl exit 28)"),
        (
            {"code": 524, "body": "<html>A timeout occurred</html>"},
            "HTTP 524 from something in front of Oduflow",
        ),
    ],
    ids=["curl-18-after-200", "no-reply", "gateway-timeout"],
)
def test_lost_finalize_reply_checks_templates_without_retrying(
    tmp_path, answer, reason
):
    home = _home(tmp_path, with_filestore=True)

    proc, urls = _run(tmp_path, home, http_status={"/finalize": answer})

    assert proc.returncode == 6, proc.stderr
    assert "the result of finalize is unknown" in proc.stderr
    assert reason in proc.stderr
    assert "Templates tab" in proc.stderr
    assert "template 'acme' before running anything else" in proc.stderr
    assert len([u for u in urls if "/finalize" in u]) == 1  # never retried
    assert ">> Done" not in proc.stdout


def test_finalize_refused_by_oduflow_shows_its_reason(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    failed = {"code": 500, "body": {"ok": False, "error": "pg_restore failed"}}

    proc, urls = _run(tmp_path, home, http_status={"/finalize": failed})

    assert proc.returncode == 6, proc.stderr
    assert "finalize failed (HTTP 500): pg_restore failed" in proc.stderr
    assert "result of finalize is unknown" not in proc.stderr
    assert len([u for u in urls if "/finalize" in u]) == 1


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


def test_plain_addon_directory_respects_ignore_rules(tmp_path):
    home = _home(tmp_path, with_filestore=False)
    checkout = home / "src/enterprise"
    (checkout / "app").mkdir(parents=True)
    (checkout / "app/__manifest__.py").write_text("{}")
    (checkout / ".gitignore").write_text(".env\n")
    (checkout / ".env").write_text("private")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-enterprise")

    assert proc.returncode == 0, proc.stderr
    assert len(_uploaded(urls)) == 1
    body = next(body for url, _, body in _calls(tmp_path) if "/addon?" in url)
    with tarfile.open(fileobj=io.BytesIO(body)) as archive:
        assert {member.name for member in archive if member.isfile()} == {
            "enterprise/.gitignore",
            "enterprise/app/__manifest__.py",
        }


@pytest.mark.parametrize("metadata", ["index", "config", "pointer"])
def test_unreadable_git_metadata_aborts_addon_upload(tmp_path, metadata):
    home = _home(tmp_path, with_filestore=False)
    checkout = _git_repo(home / "src/enterprise", {"app/__manifest__.py": "{}"})
    if metadata == "pointer":
        (checkout / ".git").rename(tmp_path / "gitdir")
        (checkout / ".git").write_text("gitdir: ../missing\n")
    else:
        (checkout / ".git" / metadata).write_bytes(b"[corrupt")

    proc, urls = _run(tmp_path, home, "--without-filestore", "--with-enterprise")

    assert proc.returncode != 0
    assert not _uploaded(urls)
    assert not any("/finalize" in url for url in urls)
    assert not list(home.glob(".oduflow-addon-*.tar"))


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
        _git(
            user / repo,
            "init",
            "--separate-git-dir",
            str(tmp_path / (user / repo).name),
        )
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
    repo = _git_repo(home / "src/user/available")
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


@pytest.mark.parametrize(
    "endpoint, body",
    [
        ("/manifest", "<html>Sign in</html>"),
        ("/dump?", {"ok": True, "received": 1, "complete": False}),
        ("/dump?", {"ok": True}),
        ("/filestore?", {"ok": False, "error": "failed"}),
        ("/filestore?", "<html>Sign in</html>"),
    ],
)
def test_unconfirmed_upload_never_finalizes(tmp_path, endpoint, body):
    home = _home(tmp_path, with_filestore=True)
    proc, urls = _run(
        tmp_path, home, progress={}, http_status={endpoint: {"body": body}}
    )
    assert proc.returncode == 5
    assert len([u for u in urls if endpoint in u]) == 3
    assert not any("/finalize" in u for u in urls)


def test_finalize_includes_resumed_chunks(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    (home / f"backup.daily/{DB}_daily/home/odoo/data/filestore/{DB}/cd").mkdir()
    proc, urls = _run(
        tmp_path,
        home,
        progress={"manifest": True, "dump": True, "filestore_chunks": ["ab"]},
    )
    assert proc.returncode == 0, proc.stderr
    final = next(u for u in urls if "/finalize" in u)
    assert parse_qs(urlsplit(final).query)["expected_chunks"] == ["ab,cd"]


def test_overwrite_recovery_compares_backup_date(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    (home / f"backup.daily/{DB}_daily.json").write_text(
        json.dumps({"backup_datetime_utc": "2026-03-05 08:04:00"})
    )
    proc, _ = _run(
        tmp_path,
        home,
        http_status={"/finalize": {"code": 200, "body": "<html>login</html>"}},
    )
    assert proc.returncode == 6
    assert "2026-03-05 08:04:00" in proc.stderr
    assert "If it is there" not in proc.stderr


def test_import_refuses_a_mixed_generation(tmp_path):
    home = _home(tmp_path, with_filestore=True)
    (home / f"backup.daily/{DB}_daily.json").write_text(
        json.dumps({"backup_datetime_utc": "new"})
    )
    proc, urls = _run(
        tmp_path,
        home,
        progress={"manifest": True, "dump": True, "backup_datetime_utc": "old"},
    )
    assert proc.returncode == 4
    assert "staged backup" in proc.stderr
    assert not any("/finalize" in u for u in urls)


@pytest.mark.parametrize(
    "result",
    [
        {},
        {"template_name": "other"},
        {"template_name": "acme", "backup_datetime_utc": "old"},
    ],
)
def test_finalize_requires_a_matching_result(tmp_path, result):
    home = _home(tmp_path, with_filestore=True)
    (home / f"backup.daily/{DB}_daily.json").write_text(
        json.dumps({"backup_datetime_utc": "new"})
    )
    proc, urls = _run(
        tmp_path,
        home,
        http_status={"/finalize": {"body": {"ok": True, "result": result}}},
    )
    assert proc.returncode == 6
    assert "result of finalize is unknown" in proc.stderr
    assert ">> Done" not in proc.stdout
    assert sum("/finalize" in url for url in urls) == 1

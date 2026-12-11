import hashlib
import json
import re
import threading
import uuid
from concurrent.futures import ThreadPoolExecutor
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest
from fastmcp.exceptions import ToolError
from tool_helpers import call_tool

from oduflow import server, upgrades
from oduflow import upgrade_experience as reports
from oduflow.settings import Settings, TeamSettings

PRIMARY, FIRST = "a" * 16, "b" * 16
ISSUE = "https://github.com/oduflow/oduflow/issues/9"
RECEIPT = {
    "receipt_id": str(uuid.uuid4()),
    "received_at": "2026-12-08T14:00:00Z",
    "status": "published",
    "issue_url": ISSUE,
}
QUEUED = {k: v for k, v in RECEIPT.items() if k != "issue_url"} | {"status": "queued"}


@pytest.fixture
def project(tmp_path):
    path = tmp_path / "upgrades" / ("c" * 16)
    for rid in (PRIMARY, FIRST):
        run = path / "runs" / rid
        (run / "inputs/checks").mkdir(parents=True)
        (run / "inputs/checks/verify.py").write_text("assert True")
        (run / "attempt.json").write_text(
            json.dumps(
                {
                    "state": "succeeded",
                    "inputs": {
                        "checks/verify.py": hashlib.sha256(b"assert True").hexdigest()
                    },
                }
            )
        )
        (run / "execution.log").write_text("private log")
    (path / "project.json").write_text(
        json.dumps(
            dict(id=path.name, template="private-template", source=19, target=20)
        )
    )
    upgrades.save_preflight(
        path,
        {
            "installed": {"auth_signup": {"available": True, "target": "auth_signup"}},
            "checkouts": {"target": {"modules": {"private_addon": {}}}},
        },
        {},
    )
    return path


def example():
    spec = (
        Path(__file__).resolve().parents[1] / "specs/website-upgrade-experience-api.md"
    ).read_text()
    return json.loads(re.search(r"```json\n(.*?)\n```", spec, re.S)[1])


@pytest.fixture
def report():
    obs = example()["observations"][0]
    obs["evidence"]["refs"] = [
        {"attempt_id": PRIMARY, "artifact": "execution.log"},
        {"attempt_id": FIRST, "artifact": "checks/verify.py"},
    ]
    return {"schema_version": 1, "attempt_id": PRIMARY, "observations": [obs]}


def save(path, report):
    return reports.save(path, json.dumps(report), "", "1.95.0", ())["revision"]


@pytest.fixture
def receiver(monkeypatch):
    # Store before disconnecting to simulate a lost acknowledgement.
    requests = []
    replies = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            assert self.path == "/upgrade-experience"
            assert self.headers["Content-Type"] == "application/json"
            requests.append(
                (
                    self.headers["Idempotency-Key"],
                    self.rfile.read(int(self.headers["Content-Length"])),
                )
            )
            status, body, headers = replies.pop(0)
            if status is None:
                return
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    with HTTPServer(("127.0.0.1", 0), Handler) as http:
        monkeypatch.setattr(
            reports,
            "_ENDPOINT",
            f"http://127.0.0.1:{http.server_port}/upgrade-experience",
        )
        thread = threading.Thread(target=http.serve_forever)
        thread.start()
        try:
            yield requests, replies
        finally:
            http.shutdown()
            thread.join()


def test_contract_and_reconnect(project, report, receiver):
    requests, replies = receiver
    rev = save(project, report)
    replies.extend([(None, b"", {}), (200, json.dumps(RECEIPT).encode(), {})])
    assert reports.submit(project, rev, "1.95.0", ())["status"] == "retryable"
    with ThreadPoolExecutor(max_workers=10) as pool:
        results = list(
            pool.map(lambda _: reports.submit(project, rev, "2.0", ()), range(10))
        )
    assert all(
        r
        == {
            "revision": rev,
            "receipt": RECEIPT,
            "status": "published",
            "issue_url": ISSUE,
        }
        for r in results
    )
    assert len(requests) == 2 and requests[0] == requests[1]
    assert uuid.UUID(requests[0][0]).version == 4
    assert json.loads(requests[0][1]) == example()
    events = [
        json.loads(line) for line in (project / "events.jsonl").read_text().splitlines()
    ]
    assert events[-1]["receipt"] == RECEIPT
    report["observations"][0]["limits"] = "One case."
    rev2 = save(project, report)
    replies.append((201, json.dumps(RECEIPT).encode(), {}))
    assert reports.submit(project, rev2, "2.0", ())["status"] == "published"
    assert requests[2][0] != requests[0][0] and requests[2][1] != requests[0][1]


def test_queued_report_is_resent_until_it_has_a_link(project, report, receiver):
    requests, replies = receiver
    rev = save(project, report)
    replies.extend(
        [
            (202, json.dumps(QUEUED).encode(), {}),
            (200, json.dumps(RECEIPT).encode(), {}),
        ]
    )
    first = reports.submit(project, rev, "1.95.0", ())
    assert first["status"] == "queued" and "issue_url" not in first
    second = reports.submit(project, rev, "1.95.0", ())
    assert second["issue_url"] == ISSUE
    # Published is final: no third request.
    assert reports.submit(project, rev, "1.95.0", ())["issue_url"] == ISSUE
    assert len(requests) == 2 and requests[0] == requests[1]


@pytest.mark.parametrize(
    ("status", "body"),
    [
        (202, RECEIPT),  # a link on a queued answer
        (201, QUEUED),  # queued with a success code
        (201, RECEIPT | {"issue_url": "https://evil.test/issues/1"}),
        (201, RECEIPT | {"extra": 1}),
    ],
)
def test_inconsistent_receipts_are_invalid(project, report, receiver, status, body):
    _, replies = receiver
    rev = save(project, report)
    replies.append((status, json.dumps(body).encode(), {}))
    assert reports.submit(project, rev, "1.95.0", ())["status"] == "invalid_response"


def test_rejection_names_the_receiver_code(project, report, receiver):
    _, replies = receiver
    rev = save(project, report)
    replies.append(
        (422, json.dumps({"error": {"code": "issue_too_large"}}).encode(), {})
    )
    result = reports.submit(project, rev, "1.95.0", ())
    assert result["status"] == "rejected" and result["error"] == "issue_too_large"


def test_forbidden_is_not_final(project, report, receiver):
    requests, replies = receiver
    rev = save(project, report)
    replies.extend(
        [
            (
                403,
                json.dumps({"error": {"code": "invalid_transport_token"}}).encode(),
                {},
            ),
            (201, json.dumps(RECEIPT).encode(), {}),
        ]
    )
    assert reports.submit(project, rev, "1.95.0", ())["status"] == "rejected"
    assert reports.submit(project, rev, "1.95.0", ())["issue_url"] == ISSUE
    assert len(requests) == 2 and requests[0] == requests[1]


def test_retry_after_rejection_and_invalid_receipt(
    project, report, receiver, monkeypatch
):
    requests, replies = receiver
    rev = save(project, report)
    monkeypatch.setattr(reports.time, "time", lambda: 100)
    replies.extend(
        [
            (429, b"", {"Retry-After": "30"}),
            (503, b"", {}),
            (200, b"{}", {}),
            (200, b"x" * 4097, {}),
            (409, b"private response", {}),
        ]
    )

    def submit():
        return reports.submit(project, rev, "1.95.0", ())

    assert submit()["retry_at"] == 130
    assert submit()["status"] == "rate_limited" and len(requests) == 1
    monkeypatch.setattr(reports.time, "time", lambda: 131)
    assert [submit()["status"] for _ in range(5)] == [
        "retryable",
        "invalid_response",
        "invalid_response",
        "rejected",
        "rejected",
    ]
    assert len(requests) == 5 and len(set(requests)) == 1


@pytest.mark.parametrize(
    "issue",
    [
        "unknown_field",
        "extra_ref_field",
        "traversal",
        "foreign_run",
        "missing",
        "changed",
        "live",
        "single_replay",
        "schema",
        "too_many",
        "bytes",
        "oversize_text",
    ],
)
def test_invalid_report_never_saved(project, report, issue):
    obs = report["observations"][0]
    refs = obs["evidence"]["refs"]
    if issue == "unknown_field":
        obs["proposal"]["secret"] = "private"
    elif issue == "extra_ref_field":
        refs[0]["body"] = "private"
    elif issue == "traversal":
        refs[0]["artifact"] = "../execution.log"
    elif issue == "foreign_run":
        refs[0]["attempt_id"] = "d" * 16
    elif issue == "missing":
        (project / "runs" / PRIMARY / "execution.log").unlink()
    elif issue == "changed":
        (project / "runs" / FIRST / "inputs/checks/verify.py").write_text("changed")
    elif issue == "live":
        (project / "runs" / PRIMARY / "attempt.json").write_text('{"state":"running"}')
    elif issue == "single_replay":
        refs.pop()
    elif issue == "schema":
        report["schema_version"] = True
    elif issue == "too_many":
        report["observations"] *= 21
    elif issue == "bytes":
        obs["limits"] = "漢 " * 600
        obs["finding"] = "漢 " * 600
        report["observations"] *= 20
    else:
        obs["limits"] = "x" * 1201
    with pytest.raises(ValueError):
        save(project, report)
    assert not (project / "work" / reports.REPORT).exists()


def test_empty_local_report_and_revision_binding(project, report, monkeypatch):
    monkeypatch.setattr(
        reports, "_post", lambda *_: pytest.fail("unexpected HTTP call")
    )
    report["observations"] = []
    rev = save(project, report)
    assert reports.submit(project, rev, "1", ())["status"] == "no_observations"
    upgrades.artifact(project, "decisions/other.json", "{}")
    with pytest.raises(upgrades.NotFoundError):
        reports.submit(project, hashlib.sha256(b"{}").hexdigest(), "1", ())
    (project / "revisions" / rev).write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        reports.submit(project, rev, "1", ())


def test_experience_freezes_both_outcomes_across_acceptance_retries(project, report):
    run = project / "runs" / PRIMARY
    metadata = run / "attempt.json"
    metadata.write_text(
        json.dumps({**json.loads(metadata.read_text()), "release": True})
    )
    comparison = run / "acceptance-report.json"
    first = save(project, report)

    def outcomes(revision):
        return json.loads(
            upgrades.artifact(project, reports.REPORT, revision=revision)
        )["outcomes"]

    assert outcomes(first) == {
        "migration": "succeeded",
        "acceptance": "not_recorded",
        "acceptance_sha256": "",
    }
    evidence = {
        "attempt": PRIMARY,
        "candidate": "local-candidate",
        "status": "needs_review",
    }
    comparison.write_text(json.dumps(evidence))
    report["observations"][0]["evidence"]["refs"][0]["artifact"] = (
        "acceptance-report.json"
    )
    saved = reports.save(project, json.dumps(report), "", "1", ())
    second = saved["revision"]
    assert (saved["outcome"], saved["acceptance_status"]) == (
        "succeeded",
        "needs_review",
    )
    digest = hashlib.sha256(comparison.read_bytes()).hexdigest()
    assert outcomes(second)["acceptance_sha256"] == digest
    comparison.write_text(json.dumps({**evidence, "status": "verified"}))
    with pytest.raises(ValueError, match="receipt"):
        save(project, report)
    (run / "accepted.json").write_text(
        json.dumps({"attempt": PRIMARY, "candidate": "local-candidate"})
    )
    third = save(project, report)
    assert third != second and outcomes(third)["acceptance"] == "verified"
    assert outcomes(second)["acceptance"] == "needs_review"
    frozen = upgrades.artifact(project, reports.REPORT, revision=second)
    assert reports.build(project, frozen, "1", ())["outcome"] == "succeeded"
    (run / "experience-evidence" / digest).write_text("{}")
    with pytest.raises(ValueError, match="checksum"):
        reports.build(project, frozen, "1", ())
    comparison.write_text(json.dumps({**evidence, "attempt": FIRST}))
    with pytest.raises(ValueError, match="this attempt"):
        save(project, report)


def test_legacy_revision_still_uses_its_original_delivery_contract(
    project, report, receiver
):
    authored = json.dumps(report)
    upgrades.artifact(project, reports.REPORT, content=authored)
    revision = hashlib.sha256(authored.encode()).hexdigest()
    (project / "runs" / PRIMARY / "acceptance-report.json").write_text(
        json.dumps({"attempt": PRIMARY, "status": "needs_review"})
    )
    requests, replies = receiver
    replies.append((201, json.dumps(RECEIPT).encode(), {}))
    assert reports.submit(project, revision, "1.95.0", ())["status"] == "published"
    assert json.loads(requests[0][1]) == example()


def test_mcp_save_and_explicit_opt_out(project, report, monkeypatch):
    team = TeamSettings("1", data_dir=str(project.parents[1]))
    monkeypatch.setattr(server, "_resolve_team", lambda ctx: team)
    obs = report["observations"][0]
    obs.update(
        module="private_addon",
        limits="private_addon private-template alice@example.org " + PRIMARY,
    )
    monkeypatch.setattr(
        server,
        "_get_settings",
        lambda: Settings(agent_feedback=True, share_upgrade_experience=False),
    )
    saved = json.loads(
        call_tool(
            "upgrade_artifact",
            upgrade_id=project.name,
            name=reports.REPORT,
            content=json.dumps(report),
        )
    )
    params = dict(upgrade_id=project.name, revision=saved["revision"])
    with pytest.raises(ToolError, match="disabled"):
        call_tool("submit_upgrade_experience", **params)
    monkeypatch.setattr(
        server, "_get_settings", lambda: Settings(share_upgrade_experience=True)
    )
    monkeypatch.setattr(server.branding, "is_white_label", lambda: True)
    with pytest.raises(ToolError, match="disabled"):
        call_tool("submit_upgrade_experience", **params)
    monkeypatch.setattr(server.branding, "is_white_label", lambda: False)

    def post(body, key):
        assert json.loads(body)["observations"][0]["module"] == "custom"
        assert not any(
            term in body
            for term in ("private", "alice", PRIMARY, FIRST, "execution.log", "refs")
        )
        return {"status": "received", "receipt": RECEIPT}

    monkeypatch.setattr(reports, "_post", post)
    assert (
        json.loads(call_tool("submit_upgrade_experience", **params))["receipt"]
        == RECEIPT
    )


def test_redirect_does_not_forward_report(project, report, receiver):
    requests, replies = receiver
    rev = save(project, report)
    replies.append((307, b"", {"Location": reports._ENDPOINT + "/another"}))
    assert reports.submit(project, rev, "1.95.0", ())["http_status"] == 307
    assert len(requests) == 1


def test_settings_default_on_and_require_explicit_boolean(tmp_path):
    toml = tmp_path / "oduflow.toml"
    assert Settings().share_upgrade_experience
    toml.write_text("[server]\n[team.1]\n")
    assert Settings.from_toml(str(toml)).share_upgrade_experience is True
    for value, expected in (("true", True), ("false", False), ('"false"', False)):
        toml.write_text(f"[server]\nshare_upgrade_experience = {value}\n[team.1]\n")
        assert Settings.from_toml(str(toml)).share_upgrade_experience is expected

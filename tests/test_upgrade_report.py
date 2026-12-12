import json
from concurrent.futures import ThreadPoolExecutor
from html.parser import HTMLParser

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from oduflow import (
    upgrade_acceptance,
    upgrade_runs,
    upgrades,
)
from oduflow import (
    upgrade_report as reports,
)
from oduflow.errors import ConflictError
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui

PID = "0123456789abcdef"
RID = "fedcba9876543210"


def put(file, content):
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(json.dumps(content))


@pytest.fixture
def attempt(tmp_path):
    project = tmp_path / "upgrades" / PID
    run = project / "runs" / RID
    put(
        project / "project.json",
        {"id": PID, "template": "source", "source": 19, "target": 20},
    )
    put(
        run / "attempt.json",
        {"id": RID, "state": "failed", "exit_code": 1, "release": True},
    )
    return project, run


class Contents(HTMLParser):
    def __init__(self, html):
        super().__init__()
        self.language = ""
        self.cards = []
        self.scripts = []
        self.feed(html)

    def handle_starttag(self, tag, attrs):
        values = dict(attrs)
        if tag == "html":
            self.language = values["lang"]
        if tag == "article":
            self.cards.append(values["data-key"])
        if tag == "script":
            self.scripts.append(values)


def test_failed_attempt_uses_only_frozen_evidence_and_scoped_log_records(attempt):
    project, run = attempt
    reports.configure(project, "ru")
    reports.freeze(project, run)
    reports.configure(project, "en")
    put(
        run / "inputs" / upgrades.PREFLIGHT,
        {"cloud_attachments": {"count": 701, "declared_bytes": 100}},
    )
    put(project / "work" / upgrades.PREFLIGHT, {"cloud_attachments": {"count": 999}})
    (run / "execution.log").write_text(
        "raw-private-credential\nODUFLOW_UPGRADE_PHASE business\n"
        'OASIS46_PRESERVATION_REVIEW {"field":"account_data.foo","kind":"archived_field_needs_active_mapping","source_nonnull":8}\n'
        'OASIS46_PRESERVATION_REVIEW {"table":"dept","kind":"unresolved_source_ids","rows":4}\n'
        'OASIS46_PRESERVATION_REVIEW {"table":"links","kind":"lower_row_count","rows":3}\n'
        'ODUFLOW_UPGRADE_FINDING {"subject":"x</script>","language":"ru","action":"Сверить проводки","ids":[28,31]}\n'
        'ODUFLOW_UPGRADE_FINDING {"subject":"x</script>","language":"ru","action":"Сверить оплату","ids":[35]}\n'
        "ODUFLOW_UPGRADE_FINDING {incomplete}\n"
        "AssertionError: details which should remain in the private log\n"
    )
    out = reports.ensure(project, RID)
    html = out.read_text()
    parsed = Contents(html)
    assert parsed.language == "ru" and len(parsed.scripts) == 2
    assert len(set(parsed.cards)) == len(parsed.cards) == 8
    for value in (
        "701",
        "Сверить проводки",
        "28, 31",
        "Проверки проекта",
        "AssertionError",
        "account_data.foo",
        "x&lt;/script&gt;",
    ):
        assert value in html
    assert all(
        value not in html
        for value in (
            "raw-private-credential",
            "999",
            "details which should remain",
            "{{t:",
        )
    )
    assert out.stat().st_mode & 0o777 == 0o600
    inode = out.stat().st_ino
    with ThreadPoolExecutor(4) as pool:
        assert all(
            file.stat().st_ino == inode
            for file in pool.map(lambda _: reports.ensure(project, RID), range(8))
        )


def test_custom_language_and_legacy_backfill(attempt):
    project, run = attempt
    assert Contents(reports.ensure(project, RID).read_text()).language == "en"
    base = reports.language_spec()["messages"]
    assert base.keys() == json.loads((reports.ASSETS / "ru.json").read_text()).keys()
    for lang, cat in [
        ("../ru", None),
        ("es", None),
        ("fr", {"title": "Rapport"}),
        ("de", {**base, "title": []}),
    ]:
        with pytest.raises(ValueError):
            reports.configure(project, lang, cat)
    catalog = {key: "翻訳 · " + key for key in base}
    catalog["title"] = "移行結果 <確認> {{t:action}}"
    reports.configure(project, "ja-JP", catalog)
    result = reports.ensure(project, RID).read_text()
    assert Contents(result).language == "ja-JP"
    assert (
        "移行結果 &lt;確認&gt; {{t:action}}" in result
        and "Production cutover" not in result
    )
    assert json.loads((project / reports.LOCALE).read_text())["messages"] == catalog
    assert not (run / reports.LOCALE).exists()


def test_formal_report_refreshes_with_real_comparison_and_matching_receipt(attempt):
    project, run = attempt
    put(run / "attempt.json", {"id": RID, "state": "succeeded", "release": True})
    file = reports.ensure(project, RID)
    assert "No independent comparison is recorded" in file.read_text()
    report = {
        "attempt": RID,
        "candidate": "v20",
        "status": "restore_mismatch",
        "compared": ["migrated", "restored"],
        "business_summary": {"tables": 1, "source_rows": 80, "restored_rows": 77},
        "business_tables": {
            "acme_lines": {
                "source_rows": 80,
                "restored_rows": 77,
                "removed_rows": 3,
                "columns": {
                    "cost_old": {
                        "source_filled": 13,
                        "restored_filled": 0,
                        "changed_rows": 9,
                        "schema": "removed",
                    }
                },
            }
        },
        "unexplained": ["acme_lines/@row"],
        "changes": {"acme_lines/@row": {"count": 3, "examples": [101, 202]}},
        "unexpected_additions": ["other_table/@row"],
    }
    upgrade_acceptance._save_report(run, report)
    html = file.read_text()
    assert all(
        s in html
        for s in (
            "migrated database and its restored archive",
            "acme_lines",
            "cost_old",
            "101, 202",
            "other_table",
        )
    )
    report.update(
        compared=["source", "restored"],
        status="needs_review",
        evidence_summary={"tables": 1, "added_rows": 32},
        evidence_tables={
            "audit.old_lines": {
                "source_present": False,
                "added_rows": 32,
                "migration_hook": "pre.py",
            }
        },
        oasis_checks={
            "acme/order": {
                "status": "needs_review",
                "checked": 41,
                "matched": 40,
                "target_model": "acme.new",
                "target_paths": ["amount"],
                "failures": {"different": 1},
                "examples": {"different": [203]},
            }
        },
    )
    upgrade_acceptance._save_report(run, report)
    html = file.read_text()
    assert all(
        s in html
        for s in (
            "Original source compared",
            "acme/order",
            "203",
            "acme.new",
            "amount",
            "Migration archives and staging tables (1)",
            "audit.old_lines",
            "pre.py",
        )
    )
    report["status"] = "verified"
    upgrade_acceptance._save_report(run, report)
    assert '<div class="gate hold">' in file.read_text()
    receipt = {"attempt": RID, "candidate": "v20"}
    put(run / "accepted.json", receipt)
    put(project / "accepted.json", receipt)
    assert '<div class="gate pass">' in reports.ensure(project, RID).read_text()
    (project / "accepted.json").unlink()
    assert "Historical acceptance passed" in reports.ensure(project, RID).read_text()


def test_monitor_recovers_without_dashboard_and_uses_immutable_preflight(
    attempt, monkeypatch, tmp_path
):
    project, run = attempt
    import hashlib

    preflight = json.dumps(
        {"issues": [], "coverage": "complete", "cloud_attachments": {"count": 272}}
    )
    revision = hashlib.sha256(preflight.encode()).hexdigest()
    (project / "revisions").mkdir()
    (project / "revisions" / revision).write_text(preflight)
    meta = {
        "id": RID,
        "state": "preparing",
        "assessment": revision,
        "env_name": "upg-" + RID,
    }
    put(run / "attempt.json", meta)
    settings = Settings(teams={"1": TeamSettings(team_id="1", data_dir=str(tmp_path))})
    with pytest.raises(ConflictError):
        reports.ensure(project, RID)
    reports.sweep(settings)
    assert json.loads((run / "attempt.json").read_text())["state"] == "prepare_failed"
    assert "272" in (run / reports.FILENAME).read_text()
    (run / reports.FILENAME).unlink()
    monkeypatch.setattr(
        upgrade_runs,
        "inspect",
        lambda *_: pytest.fail("finished attempt has no live container dependency"),
    )
    reports.sweep(settings)
    assert (run / reports.FILENAME).is_file()
    put(run / "attempt.json", {**meta, "state": "prepared"})
    with pytest.raises(ConflictError):
        reports.ensure(project, RID)


def test_source_seal_failure_keeps_a_downloadable_prepare_result(
    attempt, tmp_path, monkeypatch
):
    project, run = attempt
    reports.configure(project, "ru")
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))

    def fail(*args):
        raise ConflictError("Source snapshot unavailable")

    monkeypatch.setattr(upgrade_acceptance, "source_seal", fail)
    with pytest.raises(ConflictError, match="Source snapshot unavailable"):
        upgrade_runs._prepare_locked(
            Settings(),
            team,
            project,
            {"template": "old", "source": 19, "target": 20},
            {},
            run,
            RID,
            "20.0",
            "",
            "",
            {},
            True,
            {},
            "generation",
            "",
        )
    assert json.loads((run / "attempt.json").read_text())["state"] == "prepare_failed"
    assert Contents((run / reports.FILENAME).read_text()).language == "ru"


def test_private_download_resolves_only_the_authenticated_team(attempt, tmp_path):
    project, run = attempt
    teams = {
        str(n): TeamSettings(
            team_id=str(n),
            data_dir=str(folder),
            ui_password=f"test-report-password-{n}",
        )
        for n, folder in [(1, tmp_path), (2, tmp_path / "team2")]
    }
    settings = Settings(base_data_dir=str(tmp_path), teams=teams)
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    url = f"/api/upgrades/{PID}/runs/{RID}/report"
    reports.configure(project, "ru")
    with TestClient(app) as client:
        assert client.get(url, follow_redirects=False).status_code in (303, 401, 403)
        client.post("/login", data={"password": teams["2"].ui_password})
        assert client.get(url).status_code == 404
        client.cookies.clear()
        client.post("/login", data={"password": teams["1"].ui_password})
        r = client.get(url)
        assert (
            r.status_code == 200 and r.content == (run / reports.FILENAME).read_bytes()
        )
        assert (
            "attachment" in r.headers["content-disposition"]
            and RID in r.headers["content-disposition"]
        )
        assert r.headers["cache-control"] == "private, no-store"
        assert r.headers["content-type"].startswith("text/html")
        assert client.get(url.replace(RID, "1" * 16)).status_code == 404
        assert client.get(url.replace(RID, "invalid")).status_code == 400
        put(run / "attempt.json", {"id": RID, "state": "running"})
        blocked = client.get(url)
        assert blocked.status_code == 400 and "finishes" in blocked.json()["error"]


def test_preservation_measurements_survive_a_later_failed_project_assertion(attempt):
    project, run = attempt
    reports.configure(project, "ru")
    reports.freeze(project, run)
    result = {
        "tax_closing": {
            "checked": 4,
            "matched": 2,
            "repaired": 2,
            "failures": {"receivable_invalid_account": 2},
            "examples": {"receivable_invalid_account": [5, 7]},
        }
    }
    (run / "execution.log").write_text(
        "ODUFLOW_PRESERVATION_RESULT "
        + json.dumps(result)
        + "\nAssertionError: project check\n"
    )
    html = reports.ensure(project, RID).read_text()
    assert "receivable_invalid_account" in html and "5, 7" in html
    assert "корневой компании" in html and "миграционной копии" in html

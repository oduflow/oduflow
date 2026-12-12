import hashlib
import json
import subprocess
from pathlib import Path
from unittest.mock import Mock

import pytest

from oduflow import (
    upgrade_acceptance,
    upgrade_data,
    upgrade_inventory,
    upgrade_runs,
    upgrade_scan,
    upgrades,
)
from oduflow.errors import NotFoundError
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings


@pytest.mark.parametrize("target", [17, 18, 19, 20])
def test_upstream_examples_by_target(target):
    fixture = Path(__file__).parent / "fixtures" / "upgrade_scan"
    result = upgrade_scan.scan({"main": fixture}, target)
    expected = {r["id"] for r in upgrade_scan.CATALOG["rules"] if r["since"] <= target}
    got = {f["rule"] for f in result["modules"]["legacy_v16"]["findings"]}
    assert got == expected
    assert result["modules"]["clean_v19"]["findings"] == []
    assert result["issues"] == ["main/broken_manifest: invalid manifest (SyntaxError)"]


def test_scan_skips_symlinked_source(tmp_path):
    module = tmp_path / "test_module"
    module.mkdir()
    (module / "__manifest__.py").write_text("{}")
    (module / "outside.py").symlink_to(tmp_path.parent / "outside.py")
    report = upgrade_scan.scan({"main": tmp_path}, 20)
    assert report["issues"] == ["main/test_module/outside.py: skipped non-regular file"]


def test_source_extra_scan_uses_the_captured_commit_after_the_branch_moves(
    tmp_path, monkeypatch
):
    from oduflow import upgrade_assessment as assessment

    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    repo = tmp_path / "source-repo"

    def git(*args):
        return subprocess.check_output(
            [
                "git",
                "-c",
                "user.name=Fixture",
                "-c",
                "user.email=fixture@example.test",
                *args,
            ],
            text=True,
        ).strip()

    git("init", "-qb", "19.0", str(repo))
    marker = repo / "revision.txt"
    marker.write_text("captured")
    git("-C", str(repo), "add", "revision.txt")
    git("-C", str(repo), "commit", "-qm", "snapshot")
    captured = git("-C", str(repo), "rev-parse", "HEAD")
    marker.write_text("new tip")
    git("-C", str(repo), "commit", "-qam", "post-snapshot")
    head = git("-C", str(repo), "rev-parse", "HEAD")
    bare = Path(team.shared_repos_dir) / "custom"
    bare.parent.mkdir(parents=True)
    git("clone", "--bare", str(repo), str(bare))
    monkeypatch.setattr(
        assessment.env_ops,
        "_clone_repo",
        lambda url, ref, dest, *args, **kwargs: git(
            "clone", "-q", *(["-b", ref] if ref else []), str(repo), dest
        ),
    )
    monkeypatch.setattr(
        assessment.extra_addons,
        "ensure_shared_checkout",
        lambda *args: {"path": str(repo), "revision": head},
    )
    monkeypatch.setattr(
        assessment.upgrade_scan,
        "scan",
        lambda roots, target: {
            "extra_contents": (roots["extra/custom"] / "revision.txt").read_text()
        },
    )
    result = assessment.checkout_scan(
        team,
        {"extra_addon_revisions": {"custom": captured}},
        "https://192.0.2.1/repo.git",
        "19.0",
        {"custom": "19.0"},
        20,
        captured,
    )
    assert result["revisions"] == {"main": captured, "extra/custom": captured}
    assert result["extra_contents"] == "captured"
    assert marker.read_text() == "new tip"
    # Odoo.sh supplies a commit without the customer's branch. The current
    # default branch points at a different commit and must never stand in for it.
    imported = assessment.checkout_scan(
        team, {}, "https://192.0.2.1/repo.git", "", {"custom": "19.0"}, 20, captured
    )
    assert imported["revisions"]["main"] == captured
    with pytest.raises(subprocess.CalledProcessError):
        assessment.checkout_scan(
            team, {}, "https://192.0.2.1/repo.git", "", {}, 20, "f" * 40
        )
    with pytest.raises(ValueError, match="Invalid source revision"):
        assessment.checkout_scan(
            team, {}, "https://192.0.2.1/repo.git", "", {}, 20, captured[:8]
        )


def test_verify_detects_new_ids_changed_hours_and_enabled_payments():
    before = {
        "base": {"states": [3]},
        "resource": {"paid": "paid-digest"},
        "payment": [1, 2],
    }
    values = {
        upgrade_data.ODISHA: {"states": [3], "new": 3},
        upgrade_data.WORK: {"paid": "paid-digest", "invalid": 0},
        upgrade_data.CONSTRAINT: True,
        upgrade_data.OFFLINE: [1, 2, 4],
    }
    assert all(upgrade_data.verify(values.__getitem__, before).values())
    values.update(
        {
            upgrade_data.CONSTRAINT: False,
            upgrade_data.ODISHA: {"states": [4], "new": 4},
            upgrade_data.OFFLINE: [2],
        }
    )
    assert not any(upgrade_data.verify(values.__getitem__, before).values())


def test_finalize_uses_identity_archives_and_retains_newest(tmp_path, monkeypatch):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    settings = Settings(base_data_dir=str(tmp_path))
    runs = []
    envs = []
    client = Mock()
    containers = {}
    for i in range(6):
        rid = f"{i:016x}"
        name = "upg-" + rid
        folder = tmp_path / "runs" / rid
        (folder / "inputs").mkdir(parents=True)
        (folder / "execution.log").write_text("archive")
        (folder / "inputs/check.sql").write_bytes(b"input")
        info = {
            "id": rid,
            "env_name": name,
            "state": "failed",
            "container": "docker-" + rid,
            "inputs": {"check.sql": hashlib.sha256(b"input").hexdigest()},
        }
        (folder / "attempt.json").write_text(json.dumps(info))
        runs.append(info)
        envs.append({"env_name": name, "upgrade_attempt": rid, "protected": i == 1})
        containers["oduflow-1-" + name + "-odoo"] = Mock(
            id=info["container"] if i != 2 else "replaced",
            labels={"oduflow.upgrade_attempt": rid, settings.team_label: "1"},
        )
        if i == 3:
            (folder / "inputs/check.sql").write_text("edited")
    client.containers.get.side_effect = containers.__getitem__
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: client)
    accepted = {"attempt": runs[-1]["id"], "candidate": "v20"}
    monkeypatch.setattr(
        upgrades,
        "detail",
        lambda _: {"state": "verified", "runs": runs, "accepted": accepted},
    )
    monkeypatch.setattr(upgrade_acceptance, "current", lambda _: accepted)
    monkeypatch.setattr(upgrade_acceptance, "require_candidate", lambda *_: accepted)
    monkeypatch.setattr(upgrade_runs.env_ops, "list_environments", lambda *args: envs)
    delete = Mock(return_value=[])
    monkeypatch.setattr(upgrade_runs.env_ops, "delete_environment", delete)
    args = settings, team, tmp_path, LockManager()
    plan = upgrade_runs.finalize(*args, preview=True)
    assert plan["eligible"] == [runs[0]["env_name"]]
    assert plan["retained"] == [r["env_name"] for r in runs[-2:]]
    assert len(plan["skipped"]) == 3
    delete.assert_not_called()
    actual = upgrade_runs.finalize(*args, preview=False)
    assert plan["eligible"] == actual["released"]
    delete.assert_called_once_with(
        settings, team, runs[0]["env_name"], delete_branch=False
    )


def test_tasks_recover_previous_issues(tmp_path, monkeypatch):
    issues = []

    def bd(path, *args, actor="oduflow"):
        if args[0] == "list":
            return json.dumps(issues)
        assert args[0] == "create"
        issue = {"title": args[1], "id": "task-123"}
        issues.append(issue)
        return json.dumps(issue)

    monkeypatch.setattr(upgrades, "_bd", bd)
    first = upgrades.assessment_tasks(tmp_path, ["Port contacts"])
    assert first == upgrades.assessment_tasks(tmp_path, ["Port contacts"])
    assert len(issues) == 1


@pytest.mark.parametrize("imported", [False, True])
def test_assessment_port_report_preserves_revisions_and_groups_access(
    tmp_path, monkeypatch, imported
):
    from oduflow import upgrade_assessment as assessment

    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    settings = Settings(base_data_dir=str(tmp_path))
    meta = Path(team.get_template_metadata_path("lab"))
    meta.parent.mkdir(parents=True)
    meta.write_text(
        json.dumps(
            {
                "repo_url": "https://example.test/team/module",
                **(
                    {
                        "source": "odoo.sh",
                        "source_revision": "a" * 40,
                        "odoo_version": "19.0",
                        "source_repository": "https://ignored.invalid/imported-manifest",
                    }
                    if imported
                    else {"source_branch": "19.0", "source_commit": "a" * 40}
                ),
            }
        )
    )
    (tmp_path / "project.json").write_text(
        json.dumps({"id": "a" * 16, "template": "lab", "source": 19, "target": 20})
    )
    (tmp_path / "work").mkdir()
    fixture = Path(__file__).parent / "fixtures" / "upgrade_scan"

    def checkout(team, meta, remote, branch, extras, target, commit):
        assert commit == ("" if branch == "20.0" else "a" * 40)
        assert remote == "https://example.test/team/module"
        result = upgrade_scan.scan({"main": fixture}, target)
        return {**result, "branch": branch, "revisions": {"main": commit or "b" * 40}}

    monkeypatch.setattr(assessment, "checkout_scan", checkout)
    values = {
        upgrade_inventory.PENDING: {"missing_module": "to remove"},
        upgrade_inventory.CLOUD_ATTACHMENTS: {"count": 2, "declared_bytes": 100},
        upgrade_data.MODULES: {"base": "19.0.1.0", "missing_module": "19.0.1.0"},
        upgrade_data.ODISHA: {"states": [4], "new": None},
    }
    monkeypatch.setattr(
        assessment, "template_query", lambda settings, team, template, sql: values[sql]
    )
    client = Mock()
    client.images.get.return_value.id = "stock20"
    scanner = client.containers.create.return_value
    scanner.wait.return_value = {"StatusCode": 0}
    scanner.logs.return_value = b'["base"]'
    monkeypatch.setattr(assessment, "get_client", lambda: client)
    result = assessment.assessment(settings, team, tmp_path, "20.0", "", {}, False)
    payload = json.loads(
        upgrades.artifact(tmp_path, result["artifact"], revision=result["revision"])
    )
    assert result["coverage"] == "incomplete"
    assert payload["pending"] == {"missing_module": "to remove"}
    assert (
        result["cloud_attachments"]
        == payload["cloud_attachments"]
        == {"count": 2, "declared_bytes": 100}
    )
    assert any("2 cloud_storage" in issue for issue in result["issues"])
    assert payload["checkouts"]["source"]["revisions"] == {"main": "a" * 40}
    assert payload["checkouts"]["target"]["revisions"] == {"main": "b" * 40}
    assert not payload["installed"]["missing_module"]["available"]
    assert {t for t in result["task_topics"] if "IR-ACCESS" in t} == {
        "Port legacy_v16 (V20-IR-ACCESS)"
    }
    assert payload["comparison"] and payload["rules"]["V20-IR-ACCESS"]["evidence"]


def test_preflight_summary_moves_findings_into_module_files(tmp_path):
    from oduflow import upgrade_assessment as assessment

    (tmp_path / "work").mkdir()
    (tmp_path / "events.jsonl").write_text("")
    fixture = Path(__file__).parent / "fixtures" / "upgrade_scan"
    scans = {
        side: {**upgrade_scan.scan({"main": fixture}, 20), "branch": side}
        for side in ("source", "target")
    }
    scans["target"]["modules"]["odd name!"] = {
        "repo": "main",
        "installable": True,
        "findings": [{"rule": "R", "file": "x.py", "line": 1, "severity": "breaks"}],
    }
    checkouts, details = assessment._split_findings(scans)
    first = upgrades.save_preflight(tmp_path, {"checkouts": checkouts}, details)

    summary = json.loads(upgrades.artifact(tmp_path, upgrades.PREFLIGHT))
    module = summary["checkouts"]["source"]["modules"]["legacy_v16"]
    assert isinstance(module["findings"], int) and module["findings"] > 0
    assert sum(module["rules"].values()) == module["findings"]
    findings = json.loads(upgrades.artifact(tmp_path, module["detail"]))
    assert len(findings) == module["findings"]
    odd = summary["checkouts"]["target"]["modules"]["odd name!"]["detail"]
    assert odd.startswith("checks/preflight/target/_") and odd.endswith(".json")
    # An older detail revision stays readable through the summary that named it.
    assert upgrades.artifact(
        tmp_path, module["detail"], revision=module["detail_sha256"]
    ) == upgrades.artifact(tmp_path, module["detail"])
    with pytest.raises(NotFoundError):
        upgrades.artifact(tmp_path, module["detail"], revision="0" * 64)

    # A new assessment replaces the detail set; stale module files disappear.
    upgrades.save_preflight(tmp_path, {"checkouts": {}}, {})
    with pytest.raises(NotFoundError):
        upgrades.artifact(tmp_path, module["detail"])
    assert json.loads(upgrades.artifact(tmp_path, upgrades.PREFLIGHT, revision=first))

    # The report belongs to assess_upgrade; agents keep the 1 MB cap elsewhere.
    for name in (upgrades.PREFLIGHT, module["detail"]):
        with pytest.raises(ValueError, match="assess_upgrade"):
            upgrades.artifact(tmp_path, name, "{}")
    with pytest.raises(ValueError, match="1 MB"):
        upgrades.artifact(tmp_path, "checks/notes.md", "x" * 1_000_001)


def test_preflight_has_no_size_cap(tmp_path):
    (tmp_path / "work").mkdir()
    (tmp_path / "events.jsonl").write_text("")
    big = [
        {"rule": "R", "file": f"f{i}.py", "line": i, "severity": "breaks"}
        for i in range(20_000)
    ]
    upgrades.save_preflight(
        tmp_path, {"checkouts": {}}, {"checks/preflight/source/big.json": big}
    )
    assert (
        len(json.loads(upgrades.artifact(tmp_path, "checks/preflight/source/big.json")))
        == 20_000
    )

import json
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from oduflow import upgrade_runs, upgrades
from oduflow.errors import ConflictError, NotFoundError
from oduflow.locking import LockManager
from oduflow.settings import Settings, TeamSettings
from oduflow.web_ui import mount_web_ui


@pytest.fixture
def project(tmp_path, monkeypatch):
    team = TeamSettings(
        team_id="1", data_dir=str(tmp_path), ui_password="test-upgrade-password"
    )
    meta = Path(team.get_template_metadata_path("source"))
    meta.parent.mkdir(parents=True)
    meta.write_text('{"odoo_image":"odoo:19.0"}')
    monkeypatch.setattr(upgrades, "_bd", lambda *args, **kwargs: "[]")
    result = upgrades.create(team, "source", 20)
    return team, upgrades.directory(team, result["id"])


def test_persistent_project_artifacts_and_isolation(project, tmp_path):
    team, path = project
    other = TeamSettings(team_id="2", data_dir=str(tmp_path / "other"))
    with pytest.raises(NotFoundError):
        upgrades.directory(other, path.name)
    with pytest.raises(ValueError):
        upgrades.create(team, "source", 19)
    old = Path(team.get_template_metadata_path("old"))
    old.parent.mkdir(parents=True)
    old.write_text('{"odoo_image":"odoo:18.0"}')
    with pytest.raises(ValueError, match="one major at a time.*target 19"):
        upgrades.create(team, "old", 20)
    for name in ("../../pre.py", "checks/../../key.sql", "/AGENTS.md"):
        with pytest.raises(ValueError):
            upgrades.artifact(path, name, "text")
    upgrades.artifact(path, "AGENTS.md", "Project decision")
    upgrades.artifact(path, "pre.py", "first")
    upgrades.artifact(path, "pre.py", "second")
    result = upgrades.detail(path)
    assert result["state"] == "created"
    assert result["artifacts"] == ["AGENTS.md", "pre.py"]
    assert (path / "revisions" / result["events"][-2]["sha256"]).read_text() == "first"
    assert upgrades.artifact(path, "AGENTS.md") == "Project decision"
    assert upgrades.projects(other) == []


@pytest.mark.parametrize("exit_code,expected", [(0, "succeeded"), (255, "failed")])
def test_concurrent_launch_reconnect_and_archive(
    project, monkeypatch, exit_code, expected
):
    _, path = project
    run_id = "c" * 16
    run = path / "runs" / run_id
    run.mkdir()
    info = {
        "id": run_id,
        "created": upgrades.now(),
        "state": "prepared",
        "container": "original",
    }
    (run / "attempt.json").write_text(json.dumps(info))
    upgrades.artifact(path, "checks/verify.py", "assert True")
    container = MagicMock(status="running")
    container.attrs = {"State": {"StartedAt": "boot"}}
    container.labels = {"oduflow.upgrade_attempt": run_id}
    container.exec_run.side_effect = lambda cmd, **kwargs: SimpleNamespace(
        exit_code=1 if cmd[0] == "test" else 0, output=str(exit_code).encode()
    )
    container.logs.side_effect = lambda **kwargs: (
        [b"completed"] if kwargs.get("stream") else b"completed"
    )
    client = MagicMock()
    client.containers.get.return_value = container
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: client)
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(
            pool.map(lambda _: upgrade_runs.start(path, run_id, "all"), range(2))
        )
    assert results[0] == results[1]
    container.put_archive.assert_called_once()
    with pytest.raises(ConflictError):
        upgrade_runs.start(path, run_id, "base")
    result = upgrades.detail(path)
    assert result["state"] == ("verified" if not exit_code else "failed")
    assert result["runs"][0]["state"] == expected
    client.containers.get.side_effect = AssertionError(
        "Terminal attempt must use the archive"
    )
    assert upgrade_runs.inspect(path, run_id)["log"] == "completed"
    assert upgrade_runs.start(path, run_id, "all")["state"] == expected
    events = [
        json.loads(line)["event"]
        for line in (path / "events.jsonl").read_text().splitlines()
    ]
    assert events.count("started") == events.count(expected) == 1


def test_full_19_to_20_launch_ships_the_data_checks(project, monkeypatch):
    _, path = project
    run_id = "d" * 16
    run = path / "runs" / run_id
    run.mkdir()
    info = {
        "id": run_id,
        "created": upgrades.now(),
        "state": "prepared",
        "container": "original",
        "supports_data_checks": True,
    }
    (run / "attempt.json").write_text(json.dumps(info))
    container = MagicMock(status="running")
    container.attrs = {"State": {"StartedAt": "boot"}}
    container.labels = {"oduflow.upgrade_attempt": run_id}
    client = MagicMock()
    client.containers.get.return_value = container
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: client)
    container.exec_run.side_effect = lambda cmd, **kwargs: SimpleNamespace(
        exit_code=1 if cmd[0] == "test" else 0, output=b""
    )
    info = upgrade_runs.start(path, run_id, "all")
    # The data check imports the inventory to find views that kept a parent.
    assert {"oduflow_data_check.py", "oduflow_target_data.py"} <= set(info["inputs"])
    bundle = run / "inputs"
    assert (bundle / "oduflow_target_data.py").read_text() == (
        Path(upgrade_runs.__file__).with_name("upgrade_target_data.py").read_text()
    )


def test_dashboard_reads_team_project(project, monkeypatch):
    monkeypatch.setattr(
        "oduflow.upgrade_assessment.run_assessment",
        lambda *args: {"coverage": "complete"},
    )
    team, path = project
    app = Starlette()
    settings = Settings(base_data_dir=team.data_dir, teams={"1": team})
    mount_web_ui(app, lambda: settings, LockManager())
    with TestClient(app) as client:
        assert client.get("/api/upgrades", follow_redirects=False).status_code in (
            303,
            401,
        )
        assert (
            client.post(
                "/login", data={"password": team.ui_password}, follow_redirects=False
            ).status_code
            == 303
        )
        assert client.get("/api/upgrades").json()["projects"][0]["id"] == path.name
        assert (
            client.get(f"/api/upgrades/{path.name}").json()["project"]["state"]
            == "created"
        )
        assert (
            client.post(
                "/api/upgrades", json={"template": "source", "target": 20}
            ).status_code
            == 201
        )


def test_version_scoped_guide():
    guide = upgrades.guide(19, 20, "ir.access")
    assert "ir.rule → ir.access" in guide
    assert "crm_stage_multi_team → crm" not in guide
    assert "ir.rule → ir.access" not in upgrades.guide(18, 19, "ir.access")


def test_mappings_accumulate_across_projects_with_evidence(project):
    team, path = project
    run_id = "f" * 16
    run = path / "runs" / run_id
    run.mkdir()
    (run / "attempt.json").write_text('{"state":"failed"}')
    upgrades.artifact(path, "decisions/stock.md", "One legacy ID collided")
    args = (team, path.name, "base", "decisions/stock.md", run_id)
    (entry,) = upgrades.mappings(*args)
    assert entry["outcome"] == "failed"
    assert upgrades.mappings(*args) == [entry]
    second = upgrades.create(team, "source", 20)
    assert upgrades.mappings(team, second["id"], "base") == [entry]
    assert upgrades.mappings(team, second["id"], "sale") == []
    assert (
        upgrades.artifact(path, "decisions/stock.md", revision=entry["sha256"])
        == entry["text"]
    )


def test_restarted_container_marks_inflight_attempt_interrupted(project, monkeypatch):
    _, path = project
    run_id = "a" * 16
    run = path / "runs" / run_id
    run.mkdir()
    (run / "attempt.json").write_text(
        json.dumps(
            {
                "id": run_id,
                "container": "original",
                "state": "running",
                "boot": "first",
                "modules": ["base"],
            }
        )
    )
    container = MagicMock(status="running")
    container.labels = {"oduflow.upgrade_attempt": run_id}
    container.attrs = {"State": {"StartedAt": "second"}}
    container.exec_run.return_value.exit_code = 1
    container.logs.side_effect = lambda **kwargs: (
        [b"old log"] if kwargs.get("stream") else b"old log"
    )
    client = MagicMock()
    client.containers.get.return_value = container
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: client)
    assert upgrade_runs.inspect(path, run_id)["state"] == "interrupted"
    result = upgrade_runs.inspect(path, run_id, 4)
    assert (result["log"], result["next_offset"]) == ("log", 7)
    assert upgrade_runs.start(path, run_id, "base")["state"] == "interrupted"
    container.put_archive.assert_not_called()


def test_project_remembers_its_target_code(project, monkeypatch):
    _, path = project
    monkeypatch.setattr("oduflow.git_ops.validate_repo_url", lambda url: None)
    # Nothing stored yet: the stock branch of the target major.
    assert upgrades.target_code(path) == ("20.0", "", {})
    assert json.loads((path / "project.json").read_text())["code"]["branch"] == "20.0"
    # Explicit values replace the stored ones and are remembered.
    assert upgrades.target_code(
        path, "20.0-ported", "https://git.example/repo.git", {"extra": "20.0-ported"}
    ) == ("20.0-ported", "https://git.example/repo.git", {"extra": "20.0-ported"})
    assert upgrades.target_code(path) == (
        "20.0-ported",
        "https://git.example/repo.git",
        {"extra": "20.0-ported"},
    )
    # One explicit value keeps the others.
    assert upgrades.target_code(path, "20.0-next")[2] == {"extra": "20.0-ported"}
    assert upgrades.detail(path)["code"]["branch"] == "20.0-next"
    events = [
        json.loads(line)
        for line in (path / "events.jsonl").read_text().splitlines()
        if '"target_code"' in line
    ]
    assert [e["branch"] for e in events] == ["20.0", "20.0-ported", "20.0-next"]
    assert not any("repo_url" in e for e in events)


def test_invalid_target_branch_is_not_stored(project):
    _, path = project
    with pytest.raises(ValueError):
        upgrades.target_code(path, "--upload-pack=x")
    assert "code" not in json.loads((path / "project.json").read_text())


def test_prepare_needs_extra_addon_branches_once(project, tmp_path):
    team, path = project
    meta = Path(team.get_template_metadata_path("source"))
    meta.write_text('{"odoo_image":"odoo:19.0","extra_addons":{"extra":"19.0"}}')
    with pytest.raises(ValueError, match="extra_addons"):
        upgrade_runs.prepare(Settings(), team, path, "", "", "", {})


def test_dashboard_creates_project_with_target_code(project, monkeypatch):
    team, _ = project
    calls = []
    monkeypatch.setattr(
        "oduflow.upgrade_assessment.create_project",
        lambda *args: calls.append(args[3:]) or {"id": "x"},
    )
    settings = Settings(base_data_dir=team.data_dir, teams={"1": team})
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    with TestClient(app) as client:
        client.post("/login", data={"password": team.ui_password})
        response = client.post(
            "/api/upgrades",
            json={
                "template": "source",
                "target": 20,
                "branch": " 20.0-ported ",
                "extra_addons": "extra:20.0-ported",
            },
        )
        assert response.status_code == 201
        assert client.post(
            "/api/upgrades", json={"template": "source", "target": 20, "branch": 1}
        ).status_code in (400, 422)
    assert calls == [
        ("source", 20, "20.0-ported", "", {"extra": "20.0-ported"}),
    ]

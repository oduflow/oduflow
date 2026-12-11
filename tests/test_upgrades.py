import fcntl
import json
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

import docker
from oduflow import upgrade_acceptance, upgrade_preservation, upgrade_runs, upgrades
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


@pytest.mark.parametrize(
    "modules,tamper", [("all", False), ("all", True), ("base", False)]
)
def test_full_launch_delivers_sealed_source_evidence(
    project, monkeypatch, modules, tamper
):
    _, path = project
    run = path / "runs" / ("b" * 16)
    run.mkdir()
    reader = run / upgrade_preservation.SCRIPT
    baseline = run / upgrade_preservation.BASELINE
    reader.write_text("# prepared reader")
    baseline.write_bytes(b"prepared evidence")
    info = {
        "id": run.name,
        "created": upgrades.now(),
        "state": "prepared",
        "container": "runner",
        "preservation_reader": upgrade_acceptance.digest(reader),
        "preservation_baseline": upgrade_acceptance.digest(baseline),
    }
    (run / "attempt.json").write_text(json.dumps(info))
    if tamper:
        baseline.write_bytes(b"changed evidence")
    container = MagicMock(status="running")
    container.labels = {"oduflow.upgrade_attempt": run.name}
    container.attrs = {"State": {"StartedAt": "boot"}}
    container.exec_run.side_effect = lambda cmd, **kwargs: SimpleNamespace(
        exit_code=int(cmd[0] == "test")
    )
    monkeypatch.setattr(upgrade_runs, "_container", lambda *args: container)
    upload = MagicMock()
    monkeypatch.setattr(upgrade_runs.system_ops, "_copy_file_to_container", upload)
    if tamper:
        with pytest.raises(ConflictError, match="Source preservation evidence changed"):
            upgrade_runs.start(path, run.name, modules)
        container.put_archive.assert_not_called()
        upload.assert_not_called()
        return
    result = upgrade_runs.start(path, run.name, modules)
    options = json.loads((run / "inputs/options.json").read_text())
    assert options["preservation"] == (modules == "all")
    if modules == "all":
        assert (
            result["inputs"][upgrade_preservation.SCRIPT] == info["preservation_reader"]
        )
        upload.assert_called_once_with(
            container, str(baseline), "/tmp/oduflow-upgrade", mode=0o644
        )
    else:
        assert upgrade_preservation.SCRIPT not in result["inputs"]
        upload.assert_not_called()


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
    assert result["state"] == ("needs_verification" if not exit_code else "failed")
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


def test_dashboard_reads_team_project(project, monkeypatch):
    monkeypatch.setattr(
        "oduflow.upgrade_assessment.template_query", lambda *args: {"base": "19.0.1.0"}
    )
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


def test_dashboard_polls_native_repair_and_current_independent_restore(
    project, monkeypatch
):
    team, path = project
    rid = "c" * 16
    run = path / "runs" / rid
    run.mkdir()
    info = {
        "id": rid,
        "state": "running",
        "boot": "boot",
        "container": "runner",
        "preservation_reader": "frozen",
        "modules": ["all"],
    }
    (run / "attempt.json").write_text(json.dumps(info))
    progress = {
        "mode": "repair",
        "rule": "asset_models",
        "state": "in_progress",
        "processed": 16,
        "elapsed_seconds": 18,
    }
    container = MagicMock(status="running")
    container.attrs = {"State": {"StartedAt": "boot"}}
    container.labels = {"oduflow.upgrade_attempt": rid}

    def execute(command, **kwargs):
        if command[0] == "head":
            return SimpleNamespace(exit_code=0, output=json.dumps(progress).encode())
        return SimpleNamespace(exit_code=1, output=b"")

    container.exec_run.side_effect = execute
    docker = MagicMock()
    docker.containers.get.return_value = container
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: docker)
    app = Starlette()
    mount_web_ui(app, lambda: Settings(teams={"1": team}), LockManager())
    with TestClient(app) as client:
        client.post("/login", data={"password": team.ui_password})
        url = f"/api/upgrades/{path.name}/runs/{rid}?view=status"

        def status():
            return client.get(url).json()["attempt"]

        assert status() == {"state": "running", "preservation_progress": progress}
        assert not container.logs.called
        progress["processed"] = -1
        assert status() == {"state": "running"}
        (run / "attempt.json").write_text(json.dumps({**info, "state": "succeeded"}))
        guard = run / ".checking-preservation"
        progress.update(mode="verify", processed=32)
        with guard.open("w") as marker:
            fcntl.flock(marker, fcntl.LOCK_EX)
            marker.write("a" * 64)
            marker.flush()
            assert status() == {
                "state": "succeeded",
                "checking_preservation": True,
                "preservation_progress": progress,
            }
        # A server killed before unlinking the marker is no longer checking.
        assert status() == {"state": "succeeded"}
        assert not container.logs.called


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


def test_dashboard_delete_upgrade(project, monkeypatch):
    team, path = project
    settings = Settings(base_data_dir=team.data_dir, teams={"1": team})
    run_id = "a" * 16
    name = "upg-" + run_id
    run = path / "runs" / run_id
    run.mkdir()
    (run / "attempt.json").write_text(
        json.dumps(
            {"id": run_id, "env_name": name, "container": "runner", "state": "failed"}
        )
    )
    workspace = Path(team.workspaces_dir, name)
    workspace.mkdir(parents=True)
    candidate = Path(team.get_template_dir("candidate"))
    candidate.mkdir()
    marker = {"project": path.name, "attempt": run_id, "candidate": True}
    (candidate / "metadata.json").write_text(json.dumps({"upgrade_origin": marker}))
    (candidate / ".upgrade-origin.json").write_text(json.dumps(marker))
    check_id = "b" * 16
    check_name = "upg-check-" + check_id
    check = Path(team.workspaces_dir, check_name)
    check.mkdir()
    upgrades.record(path, "restore_planned", attempt=run_id, restored=check_name)
    (check / ".upgrade-owner.json").write_text(
        json.dumps({"project": path.name, "attempt": check_id})
    )
    client_mock = MagicMock()
    client_mock.containers.get.side_effect = docker.errors.NotFound("removed")
    runner = SimpleNamespace(
        name=upgrade_runs.get_resource_name(
            name, "odoo", settings.prefix, team.team_id
        ),
        id="runner",
        labels={settings.branch_label: name, "oduflow.upgrade_attempt": run_id},
    )
    client_mock.containers.list.return_value = [runner]
    monkeypatch.setattr(upgrade_runs, "get_client", lambda: client_mock)
    app = Starlette()
    mount_web_ui(app, lambda: settings, LockManager())
    url = f"/api/upgrades/{path.name}"
    attempts = []

    def delete_env(settings, team, env_name, **kwargs):
        attempts.append(env_name)
        assert kwargs["upgrade_cleanup"]
        if len(attempts) == 1:
            client_mock.containers.list.return_value = []
            raise ConflictError("Database cleanup interrupted")
        shutil.rmtree(Path(team.workspaces_dir, env_name))

    monkeypatch.setattr(upgrade_runs.env_ops, "delete_environment", delete_env)

    def delete_template(settings, team, template_name):
        assert template_name == "candidate"
        shutil.rmtree(candidate)

    monkeypatch.setattr(upgrade_runs.system_ops, "delete_template", delete_template)
    with TestClient(app) as client:
        client.post("/login", data={"password": team.ui_password})
        preview = client.get(url + "?preview=delete").json()["cleanup"]
        assert preview["environments"] == [name, check_name]
        assert preview["templates"] == ["candidate"]
        headers = {"If-Match": preview["revision"]}
        other = upgrades.create(team, "candidate", 20, source=19)
        response = client.delete(url, headers=headers)
        assert response.status_code == 400
        assert other["id"] in response.json()["error"]
        shutil.rmtree(upgrades.directory(team, other["id"]))
        protected = workspace / ".protected"
        protected.touch()
        assert client.delete(url, headers=headers).status_code == 400
        protected.unlink()
        from oduflow import production_registry

        production_registry.create_production(
            team, "erp", {"upgrade_project": path.name}
        )
        assert "Production erp" in client.delete(url, headers=headers).json()["error"]
        production_registry.delete_production(team, "erp")
        runner.id = "replacement"
        assert client.delete(url, headers=headers).status_code == 400
        runner.id = "runner"
        assert not attempts
        assert client.delete(url, headers={"If-Match": "stale"}).status_code == 400
        assert client.delete(url).status_code == 400
        assert client.delete(url, headers=headers).status_code == 400
        assert path.is_dir() and candidate.is_dir()
        assert client.delete(url, headers=headers).status_code == 200
        assert attempts == [name, name, check_name]
        assert client.get(url).status_code == 404
        assert not candidate.exists()
        assert Path(team.get_template_metadata_path("source")).is_file()


def test_delete_empty_upgrade_without_beads_or_docker(project, monkeypatch):
    team, path = project
    settings = Settings(base_data_dir=team.data_dir, teams={"1": team})
    locks = LockManager()
    monkeypatch.setattr(upgrades, "_bd", MagicMock(side_effect=AssertionError))
    monkeypatch.setattr(
        upgrade_runs, "get_client", MagicMock(side_effect=AssertionError)
    )
    plan = upgrade_runs.delete_project(settings, team, path, locks)
    assert plan["environments"] == plan["templates"] == []
    upgrade_runs.delete_project(settings, team, path, locks, plan["revision"])
    assert not path.exists()
    assert Path(team.get_template_dir("source")).is_dir()

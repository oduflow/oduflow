"""The create fast path must preserve the identity and lifetime of an environment."""

from unittest.mock import MagicMock, patch

import pytest

from oduflow import activity
from oduflow.docker_ops import env_ops
from oduflow.errors import ConflictError
from oduflow.settings import Settings, TeamSettings


@pytest.fixture
def existing(tmp_path, monkeypatch):
    team = TeamSettings(team_id="1", data_dir=str(tmp_path))
    settings = Settings(teams={"1": team})
    client = MagicMock()
    container = client.containers.get.return_value
    container.labels = {
        settings.team_label: team.team_id,
        settings.branch_label: "feature/x",
        "oduflow.git_branch": "main",
    }
    container.attrs = {
        "NetworkSettings": {"Ports": {"8069/tcp": [{"HostPort": "50000"}]}}
    }
    monkeypatch.setattr(env_ops, "get_client", lambda: client)
    return settings, team, container


@pytest.mark.parametrize("status", ["running", "exited"])
def test_adoption_resets_idle_and_stop_clocks(existing, status):
    settings, team, container = existing
    container.status = status
    previous = "2020-01-01T00:00:00+00:00"
    activity._save(
        activity.activity_path(team),
        {
            "feature-x": {
                "last_activity": previous,
                "stopped_at": previous,
                "stopped_by": "auto",
            }
        },
    )
    with patch.object(env_ops, "start_environment") as start:
        start.side_effect = lambda *_: setattr(container, "status", "running")
        result = env_ops.adopt_existing_environment(
            settings, team, "feature/x", branch="main"
        )

    assert result["started"] is (status == "exited")
    assert start.call_count == int(status == "exited")
    record = activity.get_all(team)["feature-x"]
    assert set(record) == {"last_activity"}
    assert record["last_activity"] > previous


def test_noncanonical_name_cannot_adopt_even_on_matching_branch(existing):
    settings, team, container = existing
    container.status = "exited"
    with (
        patch.object(env_ops, "start_environment") as start,
        pytest.raises(ConflictError, match="recorded name 'feature/x'"),
    ):
        env_ops.adopt_existing_environment(settings, team, "feature-x", branch="main")

    start.assert_not_called()
    assert activity.get_all(team) == {}

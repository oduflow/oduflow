"""Admit tenant images before any process starts or deployment changes."""

from __future__ import annotations

from typing import Any

import docker
from oduflow.docker_ops.build_ops import STAGING_REPOSITORY_PREFIX, staging_repository
from oduflow.errors import NotFoundError, PrerequisiteNotMetError
from oduflow.settings import TeamSettings


def inspected_image_id(image: Any) -> str:
    """Docker merges image labels into container labels; never inherit routes or identities."""
    config = image.attrs.get("Config") or {}
    for key in config.get("Labels") or {}:
        if key.lower().startswith(("traefik.", "oduflow.")):
            raise PrerequisiteNotMetError(
                "The Docker image contains reserved Traefik or Oduflow labels. Remove them and rebuild the image."
            )
    return str(image.id)


def resolve_image(client: Any, image: str, team: TeamSettings) -> str:
    """Use only the inspected ID so a concurrent tag change cannot bypass admission."""
    return inspected_image_id(_pull_image(client, image, team))


def _pull_image(client: Any, image: str, team: TeamSettings) -> Any:
    """Resolve a tenant image and expose only safe, actionable failures.

    Registry images are pulled. A staging image produced by
    ``start_image_build`` (``oduflow-build/team-<id>:<build-id>``) exists only
    in the local daemon, so it is looked up there instead — but only the
    calling team's own staging repository: the local daemon is shared, and the
    prefix check is what keeps one team from running another team's build.
    """
    if image.startswith(STAGING_REPOSITORY_PREFIX):
        repository = image.rsplit(":", 1)[0] if ":" in image else image
        if repository != staging_repository(team.team_id):
            raise NotFoundError(
                f"Docker image '{image}' was not found or is not accessible. "
                "Staging builds can only be used by the team that built them; "
                "pass a build's local tag as reported by get_image_build."
            )
        try:
            return client.images.get(image)
        except docker.errors.ImageNotFound as exc:
            raise NotFoundError(
                f"Staging image '{image}' is not in the local Docker daemon: the "
                "build may have failed, been cancelled, or been pruned. Check "
                "get_image_build and run start_image_build again if needed."
            ) from exc
        except docker.errors.DockerException as exc:
            raise PrerequisiteNotMetError(
                f"Could not inspect staging image '{image}'. Check Docker connectivity."
            ) from exc
    try:
        return client.images.pull(image)
    except docker.errors.NotFound as exc:
        raise NotFoundError(
            f"Docker image '{image}' was not found or is not accessible. "
            "Check the image name, tag, and registry permissions."
        ) from exc
    except docker.errors.DockerException as exc:
        raise PrerequisiteNotMetError(
            f"Could not pull Docker image '{image}'. Check Docker connectivity, "
            "registry availability, and registry credentials."
        ) from exc

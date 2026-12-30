import logging
import os
import re
import socket
import time
from typing import Any

from docker.models.containers import Container

import docker
from docker import DockerClient
from oduflow.errors import FlowError, PrerequisiteNotMetError
from oduflow.settings import Settings

logger = logging.getLogger("oduflow")

_uid_gid_cache: dict[str, str] = {}
_HEX_ID_RE = re.compile(r"\b[0-9a-f]{12,64}\b")
# Absolute paths: host mount sources, /var/lib/docker/volumes/..., and the
# "/name" form Docker uses when it quotes a container name.
_ABS_PATH_RE = re.compile(r"(?<![\w.-])/[\w.@:+-]+(?:/[\w.@:+-]+)*")


# Container ID as it appears in this process' own /proc (see _own_container_id).
# The daemon bind-mounts these files from the container's own directory.
_RUNTIME_FILES = ("hosts", "hostname", "resolv.conf")
_MOUNTINFO_ROOT_RE = re.compile(
    r"/containers/([0-9a-f]{64})/(" + "|".join(map(re.escape, _RUNTIME_FILES)) + r")$"
)
_CGROUP_ID_RE = re.compile(r"\b([0-9a-f]{64})\b")


def container_log_config(settings: Settings) -> dict[str, Any]:
    """Docker requires string log options. Disposable helpers have smaller limits."""
    options = {
        "max-size": f"{settings.docker_log_max_size_mb}m",
        "max-file": str(settings.docker_log_max_files),
    }
    if settings.docker_log_max_files == 1:
        # Docker merges daemon defaults and rejects compression without rotation.
        options["compress"] = "false"
    return {"type": "json-file", "config": options}


class ConflictingContainerIdError(Exception):
    """``/proc/self/mountinfo`` names more than one container as this one."""


def _mountinfo_container_ids(text: str) -> set[str]:
    """Container IDs named by the runtime's own bind mounts in *text*.

    Only the mount root and the mount point count (fields 4 and 5 of
    ``proc_pid_mountinfo(5)``): a root ending in
    ``/containers/<64 hex>/<file>`` mounted on ``/etc/<file>`` for the same
    ``hosts``, ``hostname`` or ``resolv.conf``. Any other row, such as a bind
    of another container's log or configuration directory, is ignored.
    """
    ids: set[str] = set()
    for line in text.splitlines():
        fields = line.split()
        if len(fields) < 5:
            continue
        match = _MOUNTINFO_ROOT_RE.search(fields[3])
        if match and fields[4] == f"/etc/{match.group(2)}":
            ids.add(match.group(1))
    return ids


def _own_container_id() -> str:
    """This container's full ID read from ``/proc``, or "" when not found.

    The hostname is not reliable evidence. Docker uses the short container ID
    unless the configuration sets a hostname, Compose passes one only when the
    service declares it, and nothing stops another container from using the
    same hostname or being named after it. So the ID is taken from the
    runtime's own bookkeeping: the daemon bind-mounts
    ``/var/lib/docker/containers/<id>/{hostname,hosts,resolv.conf}`` into every
    container, which shows up in ``/proc/self/mountinfo``; cgroup v1 hosts name
    the ID in ``/proc/self/cgroup``.

    Raises :class:`ConflictingContainerIdError` when those mounts name more
    than one container. That is conflicting evidence, not absent evidence: the
    cgroup and hostname fallbacks must not choose a container then.
    """
    try:
        with open("/proc/self/mountinfo") as f:
            ids = _mountinfo_container_ids(f.read())
    except OSError:
        ids = set()
    if len(ids) > 1:
        raise ConflictingContainerIdError(
            "/proc/self/mountinfo names more than one container"
        )
    if ids:
        return ids.pop()
    try:
        with open("/proc/self/cgroup") as f:
            match = _CGROUP_ID_RE.search(f.read())
    except OSError:
        return ""
    return match.group(1) if match else ""


def covering_mount(
    path: str, mounts: list[Any] | None
) -> tuple[dict[str, Any], str] | None:
    """The most specific mount whose destination is *path* or one of its parents.

    Returns ``(mount, normalized destination)``. A mount at ``/`` never counts:
    it would cover every path without telling anything about it.
    """
    path = os.path.normpath(path or "/")
    best: dict[str, Any] | None = None
    best_dest = ""
    for mount in mounts or []:
        if not isinstance(mount, dict):
            continue
        dest = os.path.normpath(str(mount.get("Destination") or ""))
        if dest in ("", "/", "."):
            continue
        if (path == dest or path.startswith(dest + "/")) and len(dest) > len(best_dest):
            best, best_dest = mount, dest
    if best is None:
        return None
    return best, best_dest


def is_same_path_bind(path: str, mounts: list[Any] | None) -> bool:
    """Whether *path* sits under a bind mount whose host source is its destination."""
    found = covering_mount(path, mounts)
    if found is None:
        return False
    mount, dest = found
    return (
        mount.get("Type") == "bind"
        and os.path.normpath(str(mount.get("Source") or "")) == dest
    )


def _mounts_paths(container: Container, paths: tuple[str, ...]) -> bool:
    destinations = [
        os.path.normpath(mount["Destination"])
        for mount in container.attrs.get("Mounts") or []
        if mount.get("Destination")
    ]
    return all(
        any(
            path == dest or path.startswith(dest.rstrip("/") + "/")
            for dest in destinations
        )
        for path in paths
    )


def _namespace_members(client: DockerClient, owner: Container) -> list[Container]:
    """Running containers that joined *owner*'s network namespace."""
    modes = {
        f"container:{owner.id}",
        f"container:{owner.short_id}",
        f"container:{owner.name}",
        f"container:/{owner.name}",
    }
    return [
        member
        for member in client.containers.list(sparse=True)
        if (member.attrs.get("HostConfig") or {}).get("NetworkMode") in modes
    ]


def _resolve_namespace_member(
    client: DockerClient, owner: Container, paths: tuple[str, ...]
) -> Container | None:
    """Resolve container: mode when /proc names the namespace owner's mounts."""
    members = [
        member
        for member in _namespace_members(client, owner)
        if _mounts_paths(member, paths)
    ]
    if not members:
        return owner
    if len(members) != 1 or _mounts_paths(owner, paths):
        # Both the owner and a member can bind the same directories. Avoid
        # attaching another container to a network if identity is ambiguous.
        return None
    try:
        return client.containers.get(members[0].id)
    except docker.errors.NotFound:
        return None


def find_own_container(
    client: DockerClient, *, mount_paths: tuple[str, ...] = ()
) -> Container | None:
    """Identify this process, using its mounts to disambiguate a namespace owner."""
    seen: set[str] = set()
    paths = tuple(os.path.normpath(path) for path in mount_paths if path)
    try:
        own_id = _own_container_id()
    except ConflictingContainerIdError:
        # Diagnostics only: fall back to the hostnames as if no ID were found.
        own_id = ""
    for name in (
        own_id,
        os.environ.get("HOSTNAME", ""),
        socket.gethostname(),
    ):
        if not name or name in seen:
            continue
        seen.add(name)
        try:
            container = client.containers.get(name)
        except docker.errors.NotFound:
            continue
        if paths:
            return _resolve_namespace_member(client, container, paths)
        return container
    return None


def _strict_namespace_resolution(
    client: DockerClient, owner: Container, paths: tuple[str, ...]
) -> Container | None:
    """The namespace owner or its single member, or None when either could be us.

    The /proc ID and both hostnames name the owner of the network namespace:
    a ``container:`` member shares the owner's hosts, resolv.conf and hostname
    files. Only the mounts tell the owner and its members apart.
    """
    members = _namespace_members(client, owner)
    if not members:
        return owner
    matching = [member for member in members if _mounts_paths(member, paths)]
    owner_matches = _mounts_paths(owner, paths)
    if owner_matches and not matching:
        return owner
    if len(matching) != 1 or owner_matches:
        return None
    member_id = matching[0].id
    try:
        member = client.containers.get(member_id)
    except docker.errors.NotFound:
        return None
    return member if member.id == member_id else None


def _same_path_binds(container: Container, paths: tuple[str, ...]) -> bool:
    mounts = container.attrs.get("Mounts")
    return all(is_same_path_bind(path, mounts) for path in paths)


def _other_running_candidates(
    client: DockerClient, chosen: Container, paths: tuple[str, ...]
) -> bool:
    """Whether a running container other than *chosen* also mounts *paths*.

    Every running container is considered, whatever its network namespace: a
    hostname or a name proves nothing, so any other container that mounts the
    same directories could be this process.
    """
    for summary in client.containers.list(sparse=True):
        if summary.id == chosen.id:
            continue
        if _mounts_paths(summary, paths):
            return True
    return False


def find_own_container_for_routing(
    client: DockerClient, *, mount_paths: tuple[str, ...]
) -> Container | None:
    """Identify this process' container strictly enough to route traffic to it.

    Unlike :func:`find_own_container`, which serves diagnostics and may return
    a container whose mounts are wrong so that the check can report them, this
    returns ``None`` whenever another container could be the answer. The
    caller then avoids Docker DNS names and network changes.

    The full container ID from ``/proc`` is trusted when the inspected
    container has exactly that ID. A hostname is only a name: Docker, Compose
    or the operator may set it, and any container may have it or be named
    after it. A hostname candidate is accepted only when all of these hold:

    - the process hostname is known and ``$HOSTNAME``, when set, agrees;
    - the container found by that name is running and reports that hostname;
    - that container, or its single namespace member, has a same-path host
      bind as the most specific mount over every directory in *mount_paths*;
    - no other running container, in any network namespace, mounts them.

    Runtime mounts that name two containers return ``None`` at once, without
    the hostname fallback.
    Conflicting, unavailable or ambiguous evidence returns ``None``. A better
    mounted container is never chosen instead of the one the name resolves to.
    """
    paths = tuple(os.path.normpath(path) for path in mount_paths if path)
    try:
        own_id = _own_container_id()
    except ConflictingContainerIdError:
        logger.warning(
            "Not routing to this container: /proc/self/mountinfo names more "
            "than one container as this one"
        )
        return None
    if own_id:
        try:
            owner = client.containers.get(own_id)
        except docker.errors.NotFound:
            owner = None
        if owner is not None:
            if owner.id != own_id:
                return None
            return _strict_namespace_resolution(client, owner, paths)

    if not paths:
        return None
    hostname = socket.gethostname()
    env_hostname = os.environ.get("HOSTNAME", "")
    if not hostname or (env_hostname and env_hostname != hostname):
        return None
    try:
        owner = client.containers.get(hostname)
    except docker.errors.NotFound:
        return None
    # This process runs, so a stopped container of that name is not it. A
    # ``container:`` member reports the namespace owner's hostname.
    if (
        owner.status != "running"
        or (owner.attrs.get("Config") or {}).get("Hostname") != hostname
    ):
        return None
    resolved = _strict_namespace_resolution(client, owner, paths)
    if resolved is None or not _same_path_binds(resolved, paths):
        return None
    if _other_running_candidates(client, resolved, paths):
        return None
    return resolved


def docker_error_detail(exc: docker.errors.DockerException) -> str:
    """Return the actionable Docker detail without the SDK HTTP wrapper.

    ``APIError.__str__`` prefixes the daemon's explanation with the Docker API
    URL, status code and response reason.  Those details are useful in server
    logs but noisy (and unnecessarily revealing) in an MCP response.  The
    daemon explanation is the part that tells an agent what it can fix.

    Only use this where the explanation describes caller-supplied parameters
    (a service image, port or volume), and even there hex IDs and absolute
    paths are scrubbed: the daemon quotes container names as ``/name`` and
    mount failures include host and ``/var/lib/docker`` paths.  Elsewhere
    Docker errors stay masked by ``handle_errors``.
    """
    explanation = getattr(exc, "explanation", None)
    if isinstance(explanation, bytes):
        explanation = explanation.decode("utf-8", errors="replace")
    if explanation:
        # Container/image IDs and absolute paths are internal identifiers with
        # no value to a caller; drop them even from caller-facing explanations.
        detail = _HEX_ID_RE.sub("<id>", str(explanation).strip())
        return _ABS_PATH_RE.sub("<path>", detail)

    if isinstance(exc, docker.errors.APIError):
        status = exc.status_code
        reason = getattr(exc.response, "reason", "") if exc.response is not None else ""
        status_detail = " ".join(str(part) for part in (status, reason) if part)
        return (
            f"Docker API request failed ({status_detail})."
            if status_detail
            else "Docker API request failed."
        )

    detail = str(exc).strip()
    return detail or exc.__class__.__name__


def docker_operation_error(
    action: str, exc: docker.errors.DockerException
) -> FlowError:
    """Translate an expected Docker SDK failure into a client-safe FlowError."""
    return FlowError(f"Docker failed to {action}: {docker_error_detail(exc)}")


def get_client() -> DockerClient:
    try:
        return docker.from_env()
    except docker.errors.DockerException as exc:
        # Raise a FlowError (not SystemExit/BaseException) so @handle_errors and
        # the create_environment fallback can catch it and return a clean error
        # instead of tearing down the request task or the server loop. The CLI
        # entry point translates this into a friendly process exit.
        raise PrerequisiteNotMetError(
            "Cannot connect to Docker. Please make sure Docker is installed "
            "and running. https://docs.docker.com/get-docker/"
        ) from exc


def run_for_output(
    client: DockerClient,
    image: str,
    command: str | list[str],
    *,
    stdout: bool = True,
    stderr: bool = False,
    **kwargs: Any,
) -> bytes:
    """Run a throwaway container to completion and return its stdout.

    docker-py's ``containers.run()`` reads the output back only for containers
    that log through ``json-file`` or ``journald``; under any other daemon
    default (``local`` is a common one) it silently returns ``None``. Pin
    ``json-file`` for these short-lived helpers so parsing never depends on the
    host's logging configuration. A non-zero exit still raises
    ``docker.errors.ContainerError``.
    """
    # run(remove=True) removes the container but not anonymous volumes
    # declared by its image. Daemon-side auto_remove races log collection.
    # Keep the handle from create through start/wait/logs, even on failure.
    from oduflow.docker_ops.stats import default_env_limits

    for key, value in default_env_limits().items():
        kwargs.setdefault(key, value)
    from oduflow.docker_ops.bounded import logs

    kwargs["log_config"] = {
        "type": "json-file",
        "config": {"max-size": "12m", "max-file": "2"},
    }
    try:
        container = client.containers.create(image=image, command=command, **kwargs)
    except docker.errors.ImageNotFound:
        client.images.pull(image, platform=kwargs.get("platform"))
        container = client.containers.create(image=image, command=command, **kwargs)

    completed = False
    try:
        container.start()
        status = container.wait(timeout=300)["StatusCode"]
        if status != 0:
            error_output = logs(container, stdout=False, stderr=True)
            raise docker.errors.ContainerError(
                container, status, command, image, error_output
            )
        output = logs(container, stdout=stdout, stderr=stderr)
        completed = True
        return output
    finally:
        try:
            container.remove(force=True, v=True)
        except docker.errors.NotFound:
            pass
        except docker.errors.APIError:
            if completed:
                raise
            logger.warning(
                "Could not remove failed helper %s", container.id, exc_info=True
            )


def pull_with_progress(client: DockerClient, image: str, label: str) -> None:
    """Pull *image*, logging the daemon's progress at most every 15 seconds.

    ``images.pull`` drains the progress stream silently, so a large image (the
    coder image is ~1 GB compressed) shows no sign of life for minutes; during
    startup that silence would also trip the startup watchdog. An error the
    daemon reports inside the stream raises like a failed request.
    """
    last_progress = 0.0
    for event in client.api.pull(image, stream=True, decode=True):
        if event.get("error"):
            raise PrerequisiteNotMetError(f"Cannot pull {image}: {event['error']}")
        now = time.monotonic()
        if event.get("status") and (
            "progressDetail" not in event or now - last_progress >= 15
        ):
            detail = (event["status"], event.get("id"), event.get("progress"))
            logger.info("%s: %s", label, " ".join(str(p) for p in detail if p))
            last_progress = now


def wait_for_docker(timeout: float = 60.0, poll_seconds: float = 2.0) -> None:
    """Block until the Docker daemon answers, or raise after *timeout*.

    The unit is ordered after ``docker.service``, but a host-wide restart batch
    (unattended-upgrades restarting containerd, say) can still hand us a socket
    that exists while the daemon behind it is not answering yet. Retrying for a
    minute turns that race into a slower start instead of a failed one.
    """
    deadline = time.monotonic() + timeout
    announced = False
    while True:
        try:
            get_client().ping()
            if announced:
                logger.info("Docker daemon is answering")
            return
        except Exception as exc:
            if time.monotonic() >= deadline:
                raise PrerequisiteNotMetError(
                    f"The Docker daemon did not answer within {timeout:.0f}s: {exc}"
                ) from exc
            if not announced:
                logger.info("Waiting for the Docker daemon to answer (%s)", exc)
                announced = True
            time.sleep(poll_seconds)


def get_odoo_uid_gid(client: DockerClient, image: str) -> str:
    if image in _uid_gid_cache:
        return _uid_gid_cache[image]
    try:
        raw = run_for_output(client, image, "id", entrypoint="").decode().strip()
        import re

        uid_m = re.search(r"uid=(\d+)", raw)
        gid_m = re.search(r"gid=(\d+)", raw)
        if uid_m and gid_m:
            result = f"{uid_m.group(1)}:{gid_m.group(1)}"
        else:
            raise ValueError(f"unexpected id output: {raw}")
    except Exception as e:
        # Not cached: a transient failure (daemon hiccup, image pull error)
        # must not pin the fallback for this image until the server restarts —
        # the next call gets another chance at the real lookup.
        logger.warning(
            "Could not detect UID:GID from image %s: %s, falling back to 100:101",
            image,
            e,
        )
        return "100:101"
    _uid_gid_cache[image] = result
    logger.debug("Detected UID:GID for %s: %s", image, result)
    return result


def chown_recursive(
    path: str, uid: int, gid: int, client: DockerClient, image: str
) -> None:
    """Recursively chown *path* to *uid*:*gid*.

    Tries host-side ``os.chown`` first (works on Linux as root).
    On ``PermissionError`` (e.g. macOS) falls back to running
    ``chown -hR`` inside a throwaway container with *path* bind-mounted.

    The trees given away here are filestores and session directories, which
    their tenant writes to. A symbolic link in one is given away as a link and
    never followed: following it would hand whatever host file it names to the
    Odoo account. Each entry is addressed through its directory's descriptor,
    so swapping a directory for a link while the walk runs gains nothing.
    """
    top = os.path.realpath(path)
    if not os.path.isdir(top):
        # As before: a tree that is not there has nothing to give away.
        return
    try:
        os.chown(top, uid, gid)
        for _root, dirs, files, dir_fd in os.fwalk(top):
            for name in dirs + files:
                os.chown(name, uid, gid, dir_fd=dir_fd, follow_symlinks=False)
    except PermissionError:
        logger.info(
            "Host chown failed (PermissionError), falling back to in-container chown for %s",
            path,
        )
        run_for_output(
            client,
            image,
            f"chown -hR {uid}:{gid} /mnt/target",
            entrypoint="",
            user="root",
            volumes={path: {"bind": "/mnt/target", "mode": "rw"}},
        )


def container_env(container: Any) -> dict[str, str]:
    """Config.Env of a container as a dict — the values it actually runs with."""
    env_vars: dict[str, str] = {}
    for entry in container.attrs.get("Config", {}).get("Env", []) or []:
        if "=" in entry:
            key, value = entry.split("=", 1)
            env_vars[key] = value
    return env_vars

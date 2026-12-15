"""Run the unit test suite in a disposable Daytona sandbox.

    pip install daytona
    DAYTONA_API_KEY=... python scripts/daytona_tests.py [pytest args ...]

The first run builds a named Daytona image with Python, the system tools the
suite shells out to (Git, rsync, Node.js, jq, ...) and the project's pinned
dependencies. The name carries a hash of that content, so the image is reused
until pyproject.toml or the image recipe changes. Each run then creates a
sandbox from the image, uploads the working tree (tracked and untracked files
that Git does not ignore), runs pytest as an unprivileged user, prints the
summary, saves the full log locally and deletes the sandbox.

No secret enters the sandbox: only source files are uploaded. Live Docker
tests (--run-live-docker) cannot run here; they need an enrolled disposable
host (docs/internals.md).
"""

from __future__ import annotations

import argparse
import hashlib
import io
import os
import shlex
import subprocess
import sys
import tarfile
import tempfile
import time
from pathlib import Path

if sys.version_info >= (3, 11):
    import tomllib
else:  # pragma: no cover - the project's own dependency on 3.10
    import tomli as tomllib

ROOT = Path(__file__).resolve().parents[1]
WORKDIR = "/home/tester/oduflow"
USER = "tester"
APT_PACKAGES = (
    "bash",
    "ca-certificates",
    "coreutils",
    "git",
    "jq",
    "nodejs",
    "openssh-client",
    "rsync",
    "tar",
)
# The suite checks file modes and ownership, which root ignores. The project
# venv belongs to the test user so the checkout installs into it editable.
DOCKERFILE = """\
FROM python:{python}-slim-bookworm
ENV DEBIAN_FRONTEND=noninteractive PIP_DISABLE_PIP_VERSION_CHECK=1 \\
    PIP_NO_CACHE_DIR=1 PYTHONDONTWRITEBYTECODE=1
RUN apt-get update \\
 && apt-get install -y --no-install-recommends {apt} \\
 && rm -rf /var/lib/apt/lists/*
RUN useradd --create-home --shell /bin/bash {user} \\
 && python -m venv /opt/venv && chown -R {user}:{user} /opt/venv
ENV PATH=/opt/venv/bin:$PATH
USER {user}
RUN git config --global user.name tester \\
 && git config --global user.email tester@localhost \\
 && git config --global init.defaultBranch main
RUN python -m pip install --upgrade pip && python -m pip install {deps}
WORKDIR /home/{user}
"""


def project_dependencies() -> list[str]:
    with open(ROOT / "pyproject.toml", "rb") as f:
        project = tomllib.load(f)["project"]
    deps = list(project.get("dependencies", []))
    deps += project.get("optional-dependencies", {}).get("dev", [])
    return sorted(deps)


def dockerfile(python: str) -> str:
    return DOCKERFILE.format(
        python=python,
        apt=" ".join(APT_PACKAGES),
        user=USER,
        deps=" ".join(shlex.quote(dep) for dep in project_dependencies()),
    )


def image_name(content: str, python: str) -> str:
    digest = hashlib.sha256(content.encode("utf-8")).hexdigest()[:12]
    return f"oduflow-tests-py{python.replace('.', '')}-{digest}"


def ensure_image(client, name: str, content: str, build_timeout: float):
    """Reuse the named image or build it once."""
    from daytona import DaytonaNotFoundError
    from daytona.v2 import ImageBuilder

    try:
        image = client.images.get(name)
    except DaytonaNotFoundError:
        print(
            f"Building Daytona image {name} (one-time, a few minutes) ...", flush=True
        )
        image = client.images.build(ImageBuilder.from_dockerfile(content), name=name)
    if image.status != "ready":
        image = client.images.get(image.id, wait="ready", timeout=build_timeout)
    if image.status != "ready":
        print(f"Image {name} is {image.status}: {image.error or 'no error reported'}")
        try:
            client.images.follow_build_logs(
                image.id, on_logs=lambda text: print(text, end=""), timeout=60
            )
        except Exception as exc:  # noqa: BLE001 - logs are a diagnostic extra
            print(f"(build logs unavailable: {exc})")
        raise SystemExit(f"Daytona image {name} did not build.")
    return image


def source_archive() -> bytes:
    """Tracked and untracked, non-ignored files of the working tree."""
    listed = subprocess.run(
        ["git", "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        cwd=ROOT,
        check=True,
        capture_output=True,
    ).stdout
    buffer = io.BytesIO()
    with tarfile.open(fileobj=buffer, mode="w:gz") as tar:
        for raw in listed.split(b"\0"):
            if not raw:
                continue
            rel = raw.decode("utf-8", "surrogateescape")
            path = ROOT / rel
            # A deleted tracked file is still listed until it is staged.
            if path.is_symlink() or path.is_file():
                tar.add(path, arcname=rel, recursive=False)
    return buffer.getvalue()


def run(sandbox, command: str, *, timeout: float | None = None):
    return sandbox.process.run(
        command,
        cwd=WORKDIR,
        shell="bash",
        timeout=timeout,
        execution_timeout=timeout,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--python", default="3.12", help="Python version (3.10-3.14)")
    parser.add_argument("--cpu", type=float, default=2, help="sandbox CPU cores")
    parser.add_argument("--memory", type=float, default=4, help="sandbox memory, GiB")
    parser.add_argument("--disk", type=float, default=10, help="sandbox disk, GiB")
    parser.add_argument(
        "--timeout", type=float, default=3600, help="pytest time limit, seconds"
    )
    parser.add_argument(
        "--log", default=None, help="where to save the full pytest log locally"
    )
    parser.add_argument(
        "--keep", action="store_true", help="keep the sandbox for debugging"
    )
    args, pytest_args = parser.parse_known_args()
    if not os.environ.get("DAYTONA_API_KEY"):
        raise SystemExit("Set DAYTONA_API_KEY.")

    from daytona import Daytona
    from daytona.v2 import Resources

    client = Daytona().v2
    content = dockerfile(args.python)
    name = image_name(content, args.python)
    ensure_image(client, name, content, build_timeout=1800)

    archive = source_archive()
    resources = Resources(
        cpu=args.cpu,
        cpu_max=args.cpu,
        memory=args.memory,
        memory_max=args.memory,
        disk=args.disk,
        disk_max=args.disk,
    )
    print(f"Creating sandbox from {name} ...", flush=True)
    sandbox = client.create(
        name,
        labels={"purpose": "oduflow-tests"},
        resources=resources,
        user=USER,
        wait_seconds=180,
    )
    started = time.monotonic()
    try:
        if sandbox.state != "started":
            raise SystemExit(f"Sandbox {sandbox.id} is {sandbox.state}, not started.")
        with tempfile.NamedTemporaryFile(suffix=".tar.gz") as tmp:
            tmp.write(archive)
            tmp.flush()
            sandbox.fs.upload_file(tmp.name, "/tmp/oduflow-src.tar.gz")
        setup = sandbox.process.run(
            f"mkdir -p {WORKDIR} && tar -xzf /tmp/oduflow-src.tar.gz -C {WORKDIR}"
            f" && cd {WORKDIR} && git init -q && git add -A"
            " && git commit -qm 'working tree' --no-verify"
            " && python -m pip install -q --no-deps -e .",
            shell="bash",
            timeout=600,
            execution_timeout=600,
        )
        if setup.exit_code != 0:
            print(setup.output)
            raise SystemExit("Could not prepare the checkout in the sandbox.")

        quoted = " ".join(shlex.quote(arg) for arg in pytest_args)
        print(f"Running pytest {quoted} in sandbox {sandbox.id} ...", flush=True)
        result = run(
            sandbox,
            f"python -m pytest -p no:cacheprovider {quoted}"
            " > /tmp/pytest.log 2>&1; echo $? > /tmp/pytest.exit",
            timeout=args.timeout,
        )
        if result.reason == "timed_out":
            print(f"pytest did not finish within {args.timeout:.0f} s.")
        log = sandbox.fs.read_bytes("/tmp/pytest.log").decode("utf-8", "replace")
        try:
            code = int(sandbox.fs.read_text("/tmp/pytest.exit").strip())
        except Exception:  # noqa: BLE001 - a timed-out run writes no exit code
            code = 1
    finally:
        if args.keep:
            print(f"Kept sandbox {sandbox.id}. Delete it when done.")
        else:
            client.delete(sandbox)

    log_path = Path(
        args.log or tempfile.mkstemp(prefix="daytona-pytest-", suffix=".log")[1]
    )
    log_path.write_text(log, encoding="utf-8")
    tail = log.rstrip().splitlines()[-40:]
    print("\n".join(tail))
    print(
        f"\npytest exit code {code} after {time.monotonic() - started:.0f} s."
        f" Full log: {log_path}"
    )
    return code


if __name__ == "__main__":
    sys.exit(main())

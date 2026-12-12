"""Exercise the actual coder entrypoint with a temporary npm prefix and a fake registry."""

import os
import shutil
import subprocess
from pathlib import Path

import pytest


@pytest.mark.skipif(
    shutil.which("node") is None, reason="coder uses Node to publish the release"
)
def test_failed_refresh_keeps_the_previous_release(tmp_path):
    prefix = tmp_path / "prefix"
    tools = tmp_path / "bin"
    tools.mkdir()

    def executable(path, script):
        path.write_text("#!/bin/sh\n" + script + "\n")
        path.chmod(0o755)

    executable(tools / "sleep", "exit 0")
    executable(
        tools / "npm",
        """set -eu
test "$1" = install
test "$3" = --prefix
test "$4" != "$NPM_CONFIG_PREFIX"
mkdir -p "$4/bin"
for binary in claude claude-agent-acp; do
    printf '#!/bin/sh\\ntest "$1" = --version || exit 1\\necho %s\\n' "$PACKAGE_VERSION" > "$4/bin/$binary"
    chmod +x "$4/bin/$binary"
done
exit "$INSTALL_STATUS"
""",
    )
    current = prefix / "current"
    entrypoint = Path(__file__).resolve().parents[1] / "docker/agent/entrypoint.sh"

    os.symlink(shutil.which("node"), tools / "node")

    def start(version, status=0):
        # Only use test binaries, system shell tools and Node. An operator's
        # global Claude installation must not affect the first-start branch.
        env = {
            **os.environ,
            "NPM_CONFIG_PREFIX": str(prefix),
            "PATH": f"{current}/bin:{prefix}/bin:{tools}:/bin:/usr/bin",
            "PACKAGE_VERSION": version,
            "INSTALL_STATUS": str(status),
        }
        subprocess.run(
            ["bash", str(entrypoint)],
            env=env,
            check=True,
            capture_output=True,
            timeout=15,
        )

    start("broken", 1)
    assert not current.exists()
    assert not list((prefix / "releases").iterdir())

    # An existing volume starts on the legacy bin directory.
    (prefix / "bin").mkdir()
    (prefix / "lib").mkdir()
    for binary in ("claude", "claude-agent-acp"):
        executable(prefix / "bin" / binary, "echo legacy")
    start("first")
    previous = current.resolve(strict=True)
    assert (prefix / "bin").exists()
    start("broken", 1)
    assert current.resolve() == previous
    # Legacy directories may contain other globally installed tools.
    assert (prefix / "bin").exists()
    assert (prefix / "lib").exists()
    start("second")
    for binary in ("claude", "claude-agent-acp"):
        for release, expected in ((previous, b"first"), (current, b"second")):
            output = subprocess.check_output([release / "bin" / binary, "--version"])
            assert output.strip() == expected


@pytest.mark.skipif(shutil.which("jq") is None, reason="coder scripts use jq")
def test_checkout_refresh_merges_config_and_never_resets_local_work(tmp_path):
    import json

    source = tmp_path / "source"
    source.mkdir()
    checkout = tmp_path / "work"
    env = {
        "HOME": str(tmp_path),
        "PATH": os.environ["PATH"],
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_AUTHOR_NAME": "test",
        "GIT_AUTHOR_EMAIL": "test@example.invalid",
        "GIT_COMMITTER_NAME": "test",
        "GIT_COMMITTER_EMAIL": "test@example.invalid",
    }

    def git(directory, *args):
        return subprocess.check_output(
            ["git", "-C", str(directory), *args], env=env, text=True
        ).strip()

    clone = Path(__file__).resolve().parents[1] / "docker/agent/clone-env.sh"
    script = clone.read_text().replace('DEST="/workspace/$SLUG"', 'DEST="$HOME/$SLUG"')

    def refresh():
        return subprocess.run(
            [
                "bash",
                "-c",
                script,
                "clone-env",
                str(source),
                "main",
                "work",
                "http://mcp/own",
            ],
            env=env,
            check=True,
            text=True,
            capture_output=True,
            timeout=15,
        ).stderr

    git(source, "init", "-b", "main")
    git(source, "commit", "--allow-empty", "-m", "init")
    refresh()
    config = checkout / ".mcp.json"
    config.write_text('{"mcpServers":{"custom":{"type":"local"}}}')
    git(source, "commit", "--allow-empty", "-m", "upstream")
    refresh()
    assert git(checkout, "rev-parse", "HEAD") == git(source, "rev-parse", "HEAD")
    servers = json.loads(config.read_text())["mcpServers"]
    assert servers["custom"] == {"type": "local"}
    assert servers["development"]["url"] == "http://mcp/own"
    assert git(checkout, "status", "--porcelain") == ""
    git(checkout, "commit", "--allow-empty", "-m", "local")
    head = git(checkout, "rev-parse", "HEAD")
    git(source, "commit", "--allow-empty", "-m", "diverged")
    assert "NOT synced" in refresh()
    assert git(checkout, "rev-parse", "HEAD") == head
    config.write_text('{"mcpServers":{"repository":{}}}')
    git(checkout, "add", "-f", ".mcp.json")
    git(checkout, "commit", "-m", "track")
    assert "preserving repository MCP" in refresh()
    assert git(checkout, "status", "--porcelain") == ""
    assert json.loads(config.read_text()) == {"mcpServers": {"repository": {}}}


@pytest.mark.skipif(shutil.which("jq") is None, reason="coder scripts use jq")
def test_reseed_rotates_and_removes_credentials_preserving_local_codex(tmp_path):
    seed = Path(__file__).resolve().parents[1] / "docker/agent/seed-home.sh"
    env = {
        "PATH": os.environ["PATH"],
        "HOME": str(tmp_path),
        "CODEX_HOME": str(tmp_path / ".codex"),
        "CLAUDE_CONFIG_DIR": str(tmp_path / ".claude"),
        "GIT_CONFIG_NOSYSTEM": "1",
    }
    config = tmp_path / ".codex/config.toml"
    cred = tmp_path / ".git-credentials"
    for value in ("initial", "replacement"):
        subprocess.run(
            ["bash", "-c", 'exec bash "$1" 3<&0', "seed", str(seed)],
            env={**env, "SEED_GIT_CREDENTIALS": "1"},
            input=value,
            text=True,
            check=True,
            timeout=15,
        )
        assert cred.read_text() == value
        assert cred.stat().st_mode & 0o777 == 0o600
        if value == "initial":
            config.write_text("[mcp_servers.additional]\n")
    subprocess.run(["bash", str(seed)], env=env, check=True, timeout=15)
    assert not cred.exists()
    assert config.read_text() == "[mcp_servers.additional]\n"

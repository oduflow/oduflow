#!/usr/bin/env bash
# Runtime setup for the Oduflow per-team agent container.
#
# A single container serves every environment of one team, but every
# environment has its own Linux uid and HOME (created by env-user.sh, seeded
# by seed-home.sh, both driven by Oduflow via `docker exec`). This entrypoint,
# running as the shared `agent` user, only handles what is genuinely
# team-wide:
#
#   1. Install Claude Code + its ACP adapter at FIRST start, from npm, into the
#      npm prefix on the persistent home volume, and keep that prefix
#      readable-but-not-writable for the environment uids that run it. They are
#      proprietary (Anthropic Commercial Terms), so the published image must
#      not redistribute them; the container downloads them directly, once, and
#      refreshes in a separate release directory on later starts. Only a
#      verified pair is published by switching the current symlink (environment
#      uids cannot self-update a shared install).
#   2. Stay alive. Per-environment identities, checkouts and agent processes
#      are created on demand by Oduflow (`docker exec`).
#
# MCP wiring is per SESSION, not per container: the container holds no Oduflow
# token at all. Each console/chat exec runs as the environment's uid and
# injects ODUFLOW_MCP_TOKEN — the SCOPED per-environment token (see ADR 0028)
# — plus the /mcp/<env> URL into its own environment, which other
# environments' uids cannot read. See
# specs/0079-per-environment-agent-identities.md.
#
# Provider auth (team-wide, from [team.X.agent_env]) is in the container env
# and seeded into each environment's HOME by seed-home.sh:
#   CLAUDE_CODE_OAUTH_TOKEN | ANTHROPIC_API_KEY   (+ optional ANTHROPIC_MODEL)
#   OPENAI_API_KEY                                 (+ optional CODEX_MODEL)
#   OPENCODE_API_KEY | any provider-specific variables supported by OpenCode
# Mounts:
#   HOME (/home/agent)   persistent home volume (shared npm prefix, team git
#                        credentials/SSH key, per-environment HOMEs in envs/)
#   /workspace           persistent workspace volume (per-env checkouts)

set -euo pipefail

log() { printf '[agent-entrypoint] %s\n' "$*" >&2; }

CLAUDE_PACKAGES=(@anthropic-ai/claude-code @agentclientprotocol/claude-agent-acp)

# New sessions resolve current/bin first. On an existing volume the legacy
# bin directory continues serving until a complete release is available.
umask 022
prefix="$NPM_CONFIG_PREFIX"
mkdir -p -- "$prefix/releases"
# Older installs may have been created under a private umask.
chmod go+rX,go-w "$prefix" "$prefix/releases" || log "WARNING: could not adjust Claude prefix permissions"
# Other global tools may also live in the legacy prefix. Leave those
# directories intact, including their permissions.
refresh_claude() (
    set -e
    local stage
    stage="$(mktemp -d "$prefix/releases/claude.XXXXXXXX")"
    trap 'rm -rf -- "$stage"' EXIT
    npm install -g --prefix "$stage" "${CLAUDE_PACKAGES[@]}"
    chmod -R go+rX,go-w "$stage"
    "$stage/bin/claude" --version >/dev/null
    "$stage/bin/claude-agent-acp" --version >/dev/null
    ln -s -- "$stage" "$stage/link"
    node -e 'require("node:fs").renameSync(process.argv[1], process.argv[2])' "$stage/link" "$prefix/current"
    trap - EXIT
    log "Claude Code and its ACP adapter are ready"
)

# A previous container's sessions have exited. Only the currently published
# generation may have been opened since this container started.
current="$(readlink "$prefix/current" || true)"
for release in "$prefix"/releases/claude.*; do
    [[ -d "$release" && "$release" != "$current" ]] || continue
    rm -rf -- "$release"
done
if command -v claude >/dev/null && command -v claude-agent-acp >/dev/null; then
    # Orphan the installer to the container init, which reaps it on exit.
    ( ( refresh_claude ) & )
else
    # Keep Codex and OpenCode available if the first download fails.
    set +e
    refresh_claude
    status=$?
    set -e
    if (( status != 0 )); then
        log "WARNING: Claude installation failed; retry on the next restart"
    fi
fi

# --- 2. stay alive -----------------------------------------------------------
log "ready; per-environment identities, checkouts and agent processes are created on demand"
exec sleep infinity

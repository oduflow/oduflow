# 0090 — HTTP as the default server transport

**Status:** Adopted

**Type:** Server startup

**First introduced:** 2026-12-16

**Key code:** `server.py` (`_run_cli`)

## Context

[[0018-onboarding-stdio-default-auto-init]] chose stdio for a local MCP
client that launches its own server. An operator running the same command
in a terminal would get a process waiting for MCP input. Opening the dashboard
or connecting to a shared server required selecting HTTP explicitly. Docker
and systemd already launch Oduflow in HTTP mode.

## Decision

Make `oduflow` start the persistent HTTP server so the dashboard and MCP
endpoint are available from the standard startup command. Clients that own
the server process select stdio explicitly.

## How it works

The CLI selects the transport when starting a server. After automatic
initialization, the HTTP server applies its configured listener and
authentication settings and serves the dashboard at `/` and MCP at `/mcp`.
With `--transport stdio`, the server speaks MCP over the process streams.

## Consequences

The default launch binds a network socket. Existing local MCP client
configurations that launch `oduflow` or `uvx oduflow` must append
`--transport stdio` to keep using their pipes. One-shot subcommands such as
`oduflow call` continue to execute locally.

## History

- `f33dfe6` introduced stdio as the default alongside automatic initialization.
- 2026-12-16 — HTTP becomes the default for server startup.

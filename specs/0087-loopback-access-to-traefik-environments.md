# 0087 — Docker-host access to Traefik development environments

**Status:** Accepted

**Type:** Environment addressing

**First introduced:** 2026-11-23

**Key code:** `docker_ops/env_ops.py`, `port_registry.py`, `server.py`

## Context

A coding agent on the Docker host can reach Oduflow's MCP endpoint directly.
After provisioning an environment, the agent also needs an Odoo URL for HTTP
requests and browser tests. Requiring a working tunnel for this step makes
local development depend on public ingress.

## Decision

Give Traefik development environments a second address on IPv4 loopback when
the Docker daemon reports Engine 28.0.0 or newer and uses default bridge
isolation. Older releases can expose loopback publications to hosts on the
same L2 segment. On an older or unverified Engine, create, update and recreate
serve the environment through Traefik alone without a new port reservation.
[Docker Engine documentation](https://docs.docker.com/engine/network/port-publishing/#publishing-ports)

## How it works

Docker publishes the environment's Odoo HTTP port on a stable team port from
[[0004-stable-addressing-port-registry-and-traefik]]. The reservation follows
the environment through rename and recreation. True deletion frees it.
The daemon tests candidate bindings before update or recreate takes the old
container down. A port conflict at startup after the probe falls back to
public Traefik access and rolls back the change to the port reservation.
MCP and the dashboard API expose both addresses. The dashboard displays the
port number so it can also be copied from a remote browser.

Odoo's `web.base.url.freeze` keeps links on the public hostname after a local
administrator login. Oduflow updates its managed canonical URL when the route
changes and honors a different URL pinned by the administrator.

## Consequences

Each development environment with loopback access consumes one team port,
including while stopped. An existing Traefik environment gains local access
when its container is next replaced on a supported Engine. Operators can use
`update_environment` to do this while retaining the database and filestore.

Browsers share the `session_id` cookie between ports on `127.0.0.1`. Separate
browser contexts, profiles, cookie jars, or public Traefik hostnames isolate
sessions across environments.

## History

- 2026-11-23 — introduced on `litnimax/localhost-traefik`.

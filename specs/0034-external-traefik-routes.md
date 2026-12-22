# 0034 — External Traefik routes and drop-in dynamic config

**Status:** Adopted (still in force)
**Type:** Architecture / Routing
**First introduced:** `litnimax/traefik-yml-overwrite` branch (2026-07-16)
**Key code today:** `settings.py` (`ExtraRoute`, `[route.*]` parsing/validation), `docker_ops/system_ops.py` (`_write_traefik_dynamic_config`, `_resolve_upstream_url`, `_ensure_traefik` drift control)

## Context

In Traefik mode Oduflow generates a dynamic-config file that routes each team's
hostname to the Oduflow server, and Traefik obtains a Let's Encrypt certificate
per environment subdomain. Operators asked to also point an arbitrary domain at
a service **outside** Oduflow's control — another Docker container, a process on
the host, or a remote machine.

The generated file was mounted as a single read-only file and fully overwritten
on every server start, so hand-editing it never survived a restart. There were
two gaps: no supported way to declare "this host → that upstream", and no way to
add custom Traefik configuration (middleware, header rewrites, TLS options) that
Oduflow would not clobber.

## Decision

Offer two layered mechanisms, sharing the same Traefik instance and TLS/ACME
setup that already serves teams:

- **Declarative routes** — a `[route.<name>]` TOML section with `host` and an
  upstream `url`. Oduflow turns each into a Traefik router + load-balancer
  service, reusing the team routers' entrypoint/TLS logic (Let's Encrypt on
  `websecure` when `tls = true`, plain `web` otherwise). This covers the common
  hostname→URL case with automatic certificates and zero Traefik knowledge.
- **Drop-in dynamic files** — the dynamic config is mounted as a *directory*
  Traefik watches, not a single file. Oduflow writes only `oduflow.yml`;
  operator-authored `*.yml` files in the same directory are loaded by Traefik
  and never touched by Oduflow, giving unbounded expressiveness for cases the
  declarative form can't model.

An `http://` loopback upstream (`127.0.0.1` / `localhost`) is rewritten to a
reachable host gateway. The native Linux HTTP server uses the shared bridge
gateway when Docker runs locally. Containerized HTTP servers and standalone
commands that generate static-only routes use `host.docker.internal`. An
explicit `host.docker.internal` retains Docker's configured host-gateway address
so operators can target a service bound to that address. An `https://` loopback
retains its original hostname for backend certificate verification.
Declarative routes are traefik-mode only, must use an `http(s)` upstream with a
plain-hostname `host` (no path), and must not collide with another route or a
team hostname.

## How it works (macro)

`Settings` parses and validates `[route.*]` alongside team settings. On startup,
the HTTP server writes the team and declarative routes into `oduflow.yml` and
reconciles its scoped host firewall rules. A standalone Stack apply or stdio
server can provision Traefik and refresh a generated file containing only
declarative routes. If the file contains HTTP server routes, standalone commands
preserve it and reuse the existing Traefik container with its original settings.
They may start that container but never recreate it. HTTP startup applies
changes to TLS or ACME for that deployment and can recreate its container if it
is missing. Startup processes serialize the ownership check, atomic file
replacement and container reconciliation through a shared lock.

A standalone Stack run with routed resources compares the running container
with the current settings before any build or mutation. It checks the
entrypoints, the HTTPS redirect, the resolver and the certificate store. The
run is refused with migration guidance when they do not match. Preservation
stays the default, and the check never changes the proxy.

A containerized HTTP server routes to its own container by Docker DNS only when
its identity is certain. The full `/proc` container ID is enough. A hostname
must agree with the inspected container, the same-path data and configuration
binds, and the absence of another running candidate. Before the route is
published, the container must show a complete endpoint on the shared network's
actual ID. Otherwise identity falls back to the host gateway, and an
unverified attachment fails startup. Destroy releases only the endpoint
Oduflow recorded, matched by network, container and endpoint ID. A changed
endpoint ID, after a restart or a manual reconnect, is left in place for the
operator.

`_ensure_traefik` bind-mounts `<config-dir>/traefik-dynamic/` to
`/etc/traefik/dynamic` and uses the file provider in directory mode
(`--providers.file.directory`, watched) instead of the older single-file
`--providers.file.filename`. Because `_ensure_traefik` never rewrites an existing
container's args, it uses drift control when managing the config. It recreates
the Traefik container when the running one is not on the directory provider or
the TLS-redirect arg no longer matches `routing_tls`. This is preferred over a
one-shot startup migration, which could stamp itself applied while the server
ran in port mode and then never run when traefik mode returned. The ACME volume
persists across recreation, so certificates survive.

## Consequences

- Domains for non-Oduflow services can be terminated by the same Traefik, with
  Let's Encrypt handled automatically for the declarative form.
- Operators get an escape hatch (drop-in files) for arbitrary Traefik dynamic
  config that upgrades will not overwrite — the earlier "your edits get wiped"
  footgun is gone for anything placed outside `oduflow.yml`.
- The declarative form is intentionally limited to hostname→URL; richer routing
  is expected to use drop-in files rather than growing more TOML knobs.
- Operators own upstream availability, exposure and DNS. For a native Linux
  HTTP server, Oduflow adds scoped INPUT rules for HTTP targets on the shared
  bridge gateway. Routes that use Docker's host-gateway or other addresses
  remain subject to the operator's firewall policy.

## History

- `litnimax/traefik-yml-overwrite` (2026-07-16) — `[route.*]` declarative routes,
  directory-watched dynamic config with operator drop-in files, and file-provider
  drift control in `_ensure_traefik` to recreate legacy single-file Traefik
  containers onto the directory provider.
- [PR #453](https://github.com/oduflow/oduflow/pull/453) — scoped native gateway
  routing and coordination between HTTP startup and standalone route refreshes.
  Also strict container identity and verified network membership for Docker DNS
  routes, exact endpoint ownership on destroy, and a Stack guard against an
  incompatible preserved proxy.

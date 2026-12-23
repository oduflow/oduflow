# Traefik Routing (Auto-HTTPS)

By default Oduflow uses **port mode**: each environment gets a dedicated host port (e.g. `http://server:50001`). This is simple and works well for local or single-developer setups.

For production-like access with HTTPS, Oduflow can deploy a **Traefik** reverse proxy that gives every environment its own subdomain with an automatically issued Let's Encrypt certificate.

## Access from the Docker host

With Docker Engine 28.0.0 or later and the default bridge network isolation,
Traefik development environments also publish Odoo's HTTP port on the Docker
host's IPv4 loopback interface. An agent running on that host can use the local
URL for HTTP requests or browser tests even when the public tunnel is offline.
When the server version is older or cannot be verified, create, update and
recreate use the public Traefik URL alone and allocate no new loopback port.
[Docker Engine documentation](https://docs.docker.com/engine/network/port-publishing/#publishing-ports)

For example, the same environment can have a public URL of
`https://feature.dev.example.com` and a local URL of
`http://127.0.0.1:50023`. The API returns `url`, `local_url` and the numeric
`local_port`. MCP reports both URLs. The dashboard shows the port next to the
public link. Click the port to copy its number.

The host port comes from the team's `port_range` and stays assigned across
stop/start, updates, renames and recreation. Deletion frees it. Size the range
for the number of development environments, including stopped ones. For an
environment created before loopback publication was introduced, run
`update_environment` to add the binding while keeping its database and
filestore. An update or recreate checks port availability before stopping the
existing environment. If the fixed port is busy or the range is exhausted,
the operation stops before teardown. If the port becomes busy during startup
after that check, the replacement starts with its public Traefik URL alone and
the operation reports a warning.

Odoo uses the public URL for links such as password resets, including after a
local administrator login. Oduflow freezes the public `web.base.url` and
updates the value it manages when the public route changes. An administrator
can pin a different canonical URL by setting `web.base.url` and
`web.base.url.freeze` in Odoo's system parameters.

Browsers share the `session_id` cookie across all ports on `127.0.0.1` in one
profile. Signing in to a second environment can replace the first
environment's session cookie. Use a separate browser context or profile for
each local environment, or a separate cookie jar for each HTTP client session.
The distinct public Traefik hostnames also allow simultaneous sessions within
one browser profile.

## Setup

1. **Configure a wildcard DNS record.** Point `*.dev.example.com` to your server's IP address:

   ```
   *.dev.example.com  →  A  →  203.0.113.10
   ```

   Every environment will get a subdomain: `feature-login.dev.example.com`, `fix-invoice.dev.example.com`, etc.

2. **Set the configuration** in `oduflow.toml`:

   ```toml
   [routing]
   mode = "traefik"
   acme_email = "admin@example.com"

   [team.1]
   hostname = "dev.example.com"
   environment_slots = 20
   environment_hostname_mode = "branch"
   ```

3. **Start (or restart) Oduflow.** On startup, Oduflow will create a Traefik v3 container that:
   - Listens on ports 80 and 443
   - Automatically redirects HTTP to HTTPS
   - Obtains a TLS certificate from Let's Encrypt for each routed hostname via HTTP-01 challenge
   - Routes requests to the correct Odoo container based on the subdomain
   - Also routes the Oduflow server itself via the team `hostname`

### Ubuntu with UFW

For a native installation, use the [systemd service](installation.md#auto-start-with-systemd)
to restore Oduflow's scoped firewall rules on boot. Traefik uses the gateway of
`oduflow-net` to reach the host backend. With a [Docker Compose installation](docker.md#traefik-mode),
Traefik reaches the backend over the shared Docker network and the Oduflow
service has no published backend port. The public entrypoints use TCP 80 and,
when Traefik terminates TLS, TCP 443. Preserve your host access policy for
those entrypoints and SSH.

## Hostname and certificate strategies

The default `environment_hostname_mode = "branch"` keeps descriptive and
backward-compatible routes: `feature-login.dev.example.com`,
`fix-invoice.dev.example.com`, and so on. `environment_slots = 20` limits how
many environments may exist but does not change those names. This mode matches
the `*.dev.example.com` DNS record shown above and works with a Cloudflare or
other wildcard certificate for `*.dev.example.com`.

For Traefik HTTP-01 installations that need to bound Let's Encrypt issuance,
opt into a reusable pool:

```toml
[team.1]
hostname = "dev.example.com"
environment_slots = 20
environment_hostname_mode = "slots"
```

Oduflow then allocates `dev1.example.com` through `dev20.example.com` and
returns names to the pool on deletion. These names are one DNS level higher
than branch-derived routes: configure individual `dev1`…`dev20` records or a
wildcard record for `*.example.com`. A `*.dev.example.com` record or certificate
does not cover `dev1.example.com`.

`create_environment(hostname="qa")` requests `qa.example.com` in either mode:
the short name replaces the team hostname's prefix. A bare team domain such as
`example.com` has no prefix to replace, so `qa` goes under it —
`qa.example.com`, the same layer as the branch-derived names. "Bare" is decided
with the Public Suffix List, not by counting labels: a registrable domain under
a multi-label suffix (`example.co.uk`) is also kept whole, so `qa` gives
`qa.example.co.uk` — never `qa.co.uk`. The pooled
`slots` mode still needs a distinct prefix (`dev.example.com`, not bare
`example.com`) to number.

## Team base domain

Setting `base_domain` gives the team one flat DNS zone instead of nesting
everything under the dashboard hostname:

```toml
[team.1]
base_domain = "demo.example.com"
# hostname defaults to "oduflow.demo.example.com" (the dashboard)
```

With a base domain, environments and services live **directly under the
zone** — `feature-login.demo.example.com`, `meilisearch.demo.example.com` —
instead of `feature-login.oduflow.demo.example.com`, and production domains
default into the zone too (the apex `demo.example.com` for the team's first
production, `<name>.demo.example.com` afterwards; see
[Production Hosting](production.md#domains)). One `*.demo.example.com` DNS
record (plus the apex, if a production uses it) covers everything.

The zone is exclusive to the team, and every name handed out is checked
against the whole routed namespace — the dashboard hostname, production
domains of all teams, static `[route.*]` hosts, other teams' zones and the
names live environment and service containers currently serve — so two
resources can never claim the same FQDN. Existing environments keep their old
nested hostname until their next `update_environment`, which moves them into
the zone; until then that is the name they are reported at and checked
against, because a container's Traefik rule is fixed when it is created.

A service with `routes` is the one deliberate exception: it publishes only
`Host() && PathPrefix()` routers and no catch-all, so it may share the team's
dashboard hostname to expose a URL prefix beside the dashboard.

## OAuth on each team's hostname

The self-hosted [OAuth Authorization Server](security.md#self-hosted-oauth-for-claudeai-and-other-mcp-clients) is enabled automatically whenever a team has an `auth_token` and runs on **each team's own hostname** in every routing mode. With `tls = true`, the incoming host has a Let's Encrypt certificate; with `tls = false`, the upstream tunnel provides it. There is no separate OAuth section: point Claude.ai at `https://<team-hostname>/mcp` and complete the OAuth flow there.

## Service routing with Traefik

Auxiliary services also get Traefik routing. A service named `meilisearch` under team hostname `dev.example.com` becomes accessible at `https://meilisearch.dev.example.com`; with a team `base_domain` it attaches to the zone instead (`meilisearch.demo.example.com`). Custom hostnames are also supported.

## Routing extra domains to external services

Traefik in Oduflow can also forward a domain to a service that Oduflow does
**not** manage — another Docker container, a process on the host, or a machine
elsewhere. There are two ways, from simplest to most flexible.

### 1. Declarative routes in `oduflow.toml`

For the common "this hostname → that URL" case, add a `[route.<name>]` section:

```toml
[routing]
mode = "traefik"
acme_email = "admin@example.com"

[team.1]
hostname = "dev.example.com"

[route.legacy-api]
host = "api.example.com"
url  = "http://127.0.0.1:3000"
```

On the next start Oduflow generates a Traefik router for `api.example.com` and
forwards it to `http://127.0.0.1:3000`. With `tls = true`, the route gets its own
Let's Encrypt certificate (point the domain's DNS at this server first), exactly
like a team hostname. With `tls = {}`, it uses the default certificate. Behind
a `tls = false` upstream, it is served over plain HTTP on port 80.

Notes:

- **`127.0.0.1` / `localhost` mean "on the Docker host".** Traefik runs in a
  container, so Oduflow rewrites an `http://` loopback upstream to a host gateway.
  A native Linux install with a local Docker bridge uses the `oduflow-net`
  gateway. Other layouts use `host.docker.internal`. The backend on port 3000
  in `http://127.0.0.1:3000` must listen on the selected gateway address or all
  host interfaces. An explicit `http://host.docker.internal:3000` keeps Docker's
  host-gateway address. Use that address for a backend that listens only on
  `docker0`, and allow access to it through the host firewall as needed.
  Use the real IP/hostname for anything off the host.
  An `https://localhost` upstream is **not** rewritten
  (that would break backend TLS certificate verification) — for a TLS backend on
  the host, use its real hostname or a drop-in dynamic file with a
  `serversTransport`.
- `url` must be `http://…` or `https://…`; `host` must be a plain hostname (no
  path) and unique across all routes and team hostnames.
- The HTTP server regenerates the routes and reconciles host firewall rules
  on startup. Standalone `oduflow stack apply` and `--transport stdio` provision
  Traefik and refresh configured `[route.*]` routes on static-only deployments.
  These routes use `host.docker.internal` for host loopback targets and rely
  on the operator's firewall policy. If the generated file already contains
  HTTP dashboard routes, the commands preserve both the file and the existing
  proxy settings. They may start that Traefik container if it is stopped.
  Apply changes to TLS or ACME, or restore a missing Traefik container for
  that file, by starting Oduflow in HTTP mode.

#### Stack runs with a preserved Traefik container

Before a standalone Stack run changes anything, Oduflow checks that Traefik
can route an environment, production or service in the manifest. The check
covers `oduflow stack apply` and `oduflow --transport stdio --stack`. The
Traefik container must be running and match the current `[routing]` settings:

- `web` on `:80`. Without TLS, no redirect from it.
- With TLS, `websecure` on `:443` and a redirect from `web` to `websecure`
  over HTTPS.
- With `tls = true`, the `letsencrypt` resolver.
- With `acme_email` set, the `oduflow-traefik-acme` store volume, mounted on
  Traefik at `/acme`.

Otherwise the run fails with `Traefik does not match the current [routing]
settings` and names what is missing. Oduflow does not build images, start
Stack work or recreate Traefik. Start Oduflow in HTTP mode once and run the
Stack again, or move the file as described below. Forwarded-header trust and
`[route.*]` targets do not block a Stack. Neither do manifests without an
environment, production or service. Migrations and shared initialization can
already have run when the check refuses.

#### MCP tools over stdio with a preserved Traefik container

`oduflow --transport stdio` starts and serves reads as usual when it keeps
the HTTP server's Traefik container. Each MCP request that would publish new
routing labels runs the same check first, against the live proxy:

- `create_environment`, `recreate_environment`, `update_environment` and
  `switch_branch` to another branch, with changed extra addons or with a new
  name;
- `pull_and_apply` when extra-addon mounts switch or the environment is
  renamed, which recreates the container;
- `create_service`, `update_service` and `restore_service`;
- `create_production` and `reconfigure_production`;
- `restart_production`, `update_production` and `sync_production_mcp` when
  they would recreate the production container, for example to repair its
  routing labels.

A mismatch refuses the request with `Traefik does not match the current
[routing] settings, so <tool> was refused before it changed anything`, and
names what is missing. The refused request pulls no image, creates, replaces
or deletes no container, and does not touch Traefik, the route file, the
store volume or firewall rules. A stopped environment that `switch_branch` or
`pull_and_apply` wakes stays started.

`pull_and_apply` learns that extra-addon mounts switch only after it has
pulled the code, as for any apply. It then stops before it recreates the
container or applies the changes, and says so. The pulled code's diff is
kept, so the retry applies it. Likewise, when `update_production` finds only
after a successful deploy that the container would need to be recreated, it
keeps the running container, and its message says why it was not recreated.

Other requests, such as starts, restarts, module installs and in-place
`pull_and_apply`, stay available. To recover, apply the current managed
settings by starting Oduflow in HTTP mode once, or follow the static-route
procedure below. Then retry the request; the check runs again on every call.
The same rules for the resolver, the store, forwarded headers and `[route.*]`
targets apply as for Stack runs. HTTP requests are not checked, because the
HTTP server reconciles Traefik at startup. Neither are one-shot
`oduflow call` commands nor background jobs; a startup Stack run is checked
as described above.

#### Static routes without the HTTP server

Older versions wrote the HTTP server's routes to the generated file on every
start, including `--transport stdio` and `oduflow stack apply`. If such a file
is present, a standalone run logs `Traefik routes were not updated` with the
file's path. It leaves the file and the Traefik container settings unchanged,
starting the container if it is stopped. A Stack that the existing container
cannot route is refused, as described in the previous section. To apply the change, either start
Oduflow in HTTP mode or, on an installation that does not use the HTTP server,
move the file once:

1. Confirm that nothing serves the dashboard or MCP over HTTP from this
   configuration directory. For example, check that the systemd service or
   Compose service with the default transport is stopped and disabled.
2. Stop other Oduflow runs that use the same directory, such as stdio
   clients and scheduled `stack apply` jobs.
3. Move only the generated `<config-dir>/traefik-dynamic/oduflow.yml` to a
   backup outside `traefik-dynamic/`, for example
   `mv /etc/oduflow/traefik-dynamic/oduflow.yml /etc/oduflow/oduflow.yml.http-backup`.
   Leave your own drop-in files and `.oduflow.lock` in place. The team and
   `/oduflow-connect` routes disappear until the HTTP server starts again.
4. Run the standalone command again. Oduflow writes a file with only the
   `oduflow-route-*` routers and recreates Traefik if its TLS or ACME
   settings changed.
5. Check that the new `oduflow.yml` lists each configured route and open
   each route's hostname.

`oduflow destroy` keeps the generated file. If you keep the configuration
directory and later run Oduflow only through standalone commands, follow the
same steps. Oduflow never removes this file automatically.

### 2. Drop-in Traefik dynamic files

For anything the simple `host → url` form can't express — middleware, header
rewrites, custom TLS options, sticky sessions, multiple services — Oduflow
mounts a **dynamic-config directory** that Traefik watches:

- On the host it is `<config-dir>/traefik-dynamic/` — the config dir is the
  directory of the loaded `oduflow.toml` (`/etc/oduflow` or `~/.oduflow/conf`)
  unless `[storage].etc_dir` says otherwise. When Oduflow itself runs in Docker
  that directory must be a host path mounted at the same path inside the
  container (see [Running in Docker](docker.md#the-one-rule-both-directories-must-be-the-same-path-on-the-host)).
- Oduflow writes and overwrites only `oduflow.yml` there (its own routers). Any
  **other** `*.yml`/`*.yaml`/`*.toml` file you place in that directory is loaded
  by Traefik and **never touched by Oduflow** — it survives restarts and
  upgrades.

For example, `<config-dir>/traefik-dynamic/custom.yml`:

```yaml
http:
  routers:
    my-app:
      rule: "Host(`app.example.com`)"
      entryPoints: ["websecure"]
      tls:
        certResolver: letsencrypt
      service: my-app
      middlewares: ["my-headers"]
  middlewares:
    my-headers:
      headers:
        customRequestHeaders:
          X-Forwarded-Proto: "https"
  services:
    my-app:
      loadBalancer:
        servers:
          - url: "http://host.docker.internal:9000"
```

Traefik picks it up within a second (no restart needed). This is the full
Traefik [file-provider dynamic configuration](https://doc.traefik.io/traefik/providers/file/),
so use it when you outgrow the declarative routes above.

## HTTPS with a self-signed certificate

To serve HTTPS without Let's Encrypt, set an empty TLS table in `oduflow.toml`:

```toml
[routing]
mode = "traefik"
tls = {}
```

Traefik listens on **:443** and redirects **:80** to HTTPS. Oduflow enables TLS
on every generated router without a certificate resolver, so no certificates
are requested for Oduflow-managed hostnames and `acme_email` is not required.

`acme_email` still matters with `tls = {}`: when it is set, the Let's Encrypt
resolver is *declared* in Traefik (and the ACME certificate store is created and
mounted read-only into auxiliary services), but only routes that reference it
explicitly — your own [drop-in dynamic-config files](#2-drop-in-traefik-dynamic-files) —
obtain certificates through it. Note that the store contains no `acme.json`
until the first issuance. Without `acme_email` there is no resolver, no store
and no implicit service mount at all. The four combinations:

| Settings | Behavior |
| --- | --- |
| `tls = {}` + `acme_email` set | Resolver declared, used only by explicitly configured routes |
| `tls = {}` + `acme_email` empty | HTTPS without ACME |
| `tls = true` + `acme_email` set | Resolver declared and automatically assigned to every managed route |
| `tls = false` | TLS and ACME off |

Unless you provide your own certificates through Traefik's dynamic configuration,
Traefik generates and serves its default self-signed certificate. Browsers and
clients do not trust it automatically; this is suitable for local or test setups.
See [Traefik's default certificate documentation](https://doc.traefik.io/traefik/reference/routing-configuration/http/tls/tls-certificates/#default-certificate).
The generated certificate is not exported into `acme.json` for auxiliary services.

Because that certificate has no trust anchor, Oduflow skips certificate
verification when it calls its *own* public URLs — `http_request_to_odoo` and
the environment readiness check that `start_environment` / `restart_environment`
wait on. This applies to `tls = {}` only; `tls = true` and every outbound
request to a third-party host keep full verification. Your own clients
(browsers, `curl`, MCP clients) still need the certificate trusted or the check
disabled on their side.

The supported values are `true` (HTTPS with Let's Encrypt, the default),
`{}` (HTTPS without ACME), and `false` (HTTP only). Nonempty TLS tables are
rejected; this setting does not pass arbitrary options through to Traefik.

Switching modes recreates Traefik on the next Oduflow startup whenever its
command line changes (TLS on/off, or the resolver appearing/disappearing);
`tls = true` ↔ `tls = {}` with the same `acme_email` reuses the running
container and only rewrites the route configuration. Disabling ACME never
deletes the certificate store: issued certificates and the Let's Encrypt
account key survive a later re-enable. Recreate existing environments,
productions and services too: their Docker routing labels retain the previous
entrypoint and certificate resolver until their containers are recreated.

## Behind a Cloudflare tunnel (or other TLS-terminating upstream)

If HTTPS is terminated upstream — for example by a **Cloudflare tunnel** (`cloudflared`) that already serves a valid certificate — Traefik should not obtain its own certificates or redirect to HTTPS. Set `tls = false`:

```toml
[routing]
mode = "traefik"
tls = false          # Traefik listens on plain HTTP :80 only

[team.1]
hostname = "dev.example.com"
```

With `tls = false` Traefik:

- Listens on **port 80 only** (443 is not published), serving plain HTTP.
- Does **not** redirect HTTP→HTTPS and does **not** request Let's Encrypt certificates (`acme_email` is not required).
- Routes by the same `Host` rules as before, so each environment keeps its own subdomain.

Point the tunnel at the server's port 80 and route the wildcard hostname to it (e.g. `*.dev.example.com → http://localhost:80`). Cloudflare provides the certificate and forwards requests over HTTP; the tunnel sets `X-Forwarded-Proto: https`. On the `web` entrypoint Oduflow enables `forwardedHeaders.insecure` so Traefik passes those headers through (by default Traefik would overwrite `X-Forwarded-Proto` with the plain-HTTP connection scheme), letting Oduflow see the request as secure — the dashboard's session cookie stays `Secure` and every public environment/service URL Oduflow reports is still `https://…`. Because this entrypoint trusts all forwarded headers, expose port 80 **only** to the tunnel, not to the public internet.

> **Changing `tls` on a running deployment recreates Traefik but not your environments.** Each environment and service bakes its Traefik routing labels in at creation time — `entrypoints=websecure` (with Let's Encrypt) when `tls = true`, `entrypoints=web` when `tls = false`. Restarting Oduflow recreates the Traefik container in the new mode, but pre-existing environments and services keep their old labels: after the switch their routers point at an entrypoint that no longer matches, so they become unreachable until **recreated** (or, going `false → true`, get caught by the HTTP→HTTPS redirect). Treat `tls` as a deploy-time choice; if you must flip it on a live server, recreate the existing environments and services afterwards. The default is `tls = true` (Traefik terminates TLS with Let's Encrypt, as described above).

## Plain HTTP, with nothing terminating TLS

`tls = false` on its own means "**someone else** terminates TLS", so the links
Oduflow hands out — environment and service URLs, dashboard share links, MCP
endpoints — stay `https://`. If there is no such upstream (a LAN box, an
internal staging server, a local demo), those links point at an endpoint nobody
serves. Say so explicitly with `public_scheme`:

```toml
[routing]
mode = "traefik"
tls = false
public_scheme = "http"   # no TLS anywhere: hand out http:// links

[team.1]
hostname = "dev.example.com"
```

`public_scheme` sets the scheme of every public URL Oduflow reports; it defaults to
`https` in traefik mode and `http` in port mode, and is independent of `tls`
(which only decides whether *Traefik* terminates TLS). It also switches off
`forwardedHeaders.insecure` on the `web` entrypoint: with no trusted terminator
in front, that entrypoint is directly reachable and must not believe a
client-supplied `X-Forwarded-Proto`.

Changing `public_scheme` recreates the Traefik container (the forwarded-headers
argument changes) but not your environments — only the reported URLs change, so
no environment or service needs recreating.

!!! warning "Plain HTTP is unencrypted"
    Odoo logins, session cookies, the dashboard password and MCP bearer tokens
    all travel in cleartext. Use this only on a trusted network, never on a
    public-facing server.

## Mixing HTTP and HTTPS teams in one deployment

`public_scheme` can be overridden per team. The typical shape: one team is
reached directly over the LAN in plain HTTP, another is published through a
**Cloudflare tunnel** that terminates TLS — same server, same Traefik on plain
`:80`:

```toml
[routing]
mode = "traefik"
tls = false              # Traefik listens on plain HTTP :80 only
public_scheme = "http"   # default for teams without an override (the LAN team)

[team.1]
hostname = "dev.internal.example.com"   # LAN, http:// links

[team.2]
hostname = "dev.example.com"            # via Cloudflare tunnel
public_scheme = "https"                 # its links are https://
```

Point the tunnel at the server's port 80 for the second team's hostnames
(e.g. `dev.example.com` and `*.dev.example.com → http://localhost:80`); the
first team's clients resolve its hostname to the server directly. Every public URL
Oduflow hands out — dashboard links, MCP endpoints, environment and service
URLs — uses each team's resolved scheme. No `acme_email` is involved: with
`tls = false` Traefik never talks to Let's Encrypt, and the tunnel's
certificate comes from Cloudflare.

!!! warning "Forwarded-header trust is deployment-wide"
    Because at least one team resolves to `https`, the `web` entrypoint trusts
    inbound `X-Forwarded-*` headers (as in the tunnel setup above) — so the
    tunnel's `X-Forwarded-Proto: https` survives. That trust is
    **entrypoint-wide**, not per team: any client that can reach port 80
    directly can forge `X-Forwarded-Host`, `X-Forwarded-Proto` and
    `X-Forwarded-For` on requests to *any* hostname this Traefik serves —
    including the other team's environments and productions. Production Odoo
    runs in proxy mode and uses those headers to rebuild absolute URLs
    (`web.base.url`, password-reset links) and for IP logging and login
    throttling. Only mix schemes when every network that can reach port 80 is
    trusted for **all** teams on the deployment; otherwise split the teams
    onto separate deployments.

The per-team value obeys the same rules as the global one: `https` is invalid
in port mode, and `http` is invalid while TLS is enabled (`true` or `{}`) (the :80→:443 redirect
would break the links).

Production URLs are reported with the **owning team's** scheme. A production's
domain is free-form (it need not live under the team's hostname), so make sure
each production domain is fronted the same way as the rest of its team — a
plain-HTTP team's production published through the other team's tunnel would be
reported as `http://` even though only `https://` answers.

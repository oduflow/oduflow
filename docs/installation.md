# Installation

After installing locally, you can give a client an HTTPS link to an Odoo
environment using [Public Odoo links](tunnels.md). Cloudflare and ngrok
connectors run automatically in Docker; no router port forwarding is needed.

## System Requirements

- **Docker** (Docker Engine or Docker Desktop)
- **Python 3.10+**
- **Git**
- **fuse-overlayfs** (Linux only, for filestore overlay mounting) — auto-installed on first launch; see below
- **rsync** (all platforms, for incremental filestore copies) — auto-installed on first launch; see below
- **docker CLI with the buildx plugin** (optional, for [container image builds](mcp-tools.md#container-image-builds)) — included in the official Oduflow image. Without it images are built by the Docker Engine's legacy builder, which fails on Dockerfiles that need BuildKit

!!! note "macOS support"
    On macOS, Docker Desktop runs containers inside a Linux VM and projects
    files via VirtioFS. **fuse-overlayfs is not needed** — filestore overlays
    are skipped and a plain directory is used instead.
    File ownership (`chown`) is handled automatically: Oduflow detects the
    `PermissionError` that VirtioFS raises and falls back to running `chown`
    inside a throwaway container. No extra configuration is required.

### Install fuse-overlayfs

On Linux, Oduflow **auto-installs `fuse-overlayfs` on first launch** if it is
missing — it runs `apt-get install -y fuse-overlayfs` when it starts as **root**
on a Debian/Ubuntu host (the Docker image already bundles it). This is
best-effort: if Oduflow is not running as root, `apt-get` is unavailable, or the
install fails, it logs a warning and you can install the package yourself:

```bash
sudo apt install fuse-overlayfs
```

The `/dev/fuse` device must be available (present by default on Ubuntu).

Oduflow mounts each environment's filestore with `fuse-overlayfs`'s `allow_other` option so the Odoo container's (non-root) user can read it. When Oduflow runs as **root** — the default and recommended setup — no further configuration is needed. Only if you run Oduflow as a **non-root user** must you uncomment `user_allow_other` in `/etc/fuse.conf`:

```bash
# Only needed when running Oduflow as a non-root user:
sudo sed -i 's/^#user_allow_other/user_allow_other/' /etc/fuse.conf
```

### Install rsync

`rsync` is auto-installed the same way on Linux (`apt-get install -y rsync` when
running as root on a Debian/Ubuntu host; the Docker image bundles it). Unlike
fuse-overlayfs it matters on **every** platform, including macOS, where it ships
with the system:

```bash
sudo apt install rsync
```

Oduflow uses it to copy only what changed. Saving an environment as a template
snapshots its filestore by hardlinking every file that already matches the
template baseline, so a multi-gigabyte filestore costs only the environment's
own deltas. Without `rsync`, publishing still works but re-copies the whole
filestore each time (logged as a warning), and syncing a template from a local
source fails outright.

## Install Oduflow

### Run without installing

With [uv](https://docs.astral.sh/uv/) you can run Oduflow directly — no installation step needed. `uvx` downloads the package into a temporary environment and runs it:

```bash
uvx oduflow                      # HTTP server (default)
uvx oduflow --transport stdio    # local MCP client over stdin/stdout
```

This is the quickest way to try Oduflow or use it in CI pipelines.

### Permanent installation

Install via [uv](https://docs.astral.sh/uv/) (recommended — manages an isolated environment automatically):

```bash
uv tool install oduflow
```

Alternative — install via pip:

```bash
pip install oduflow
```

After installation, the `oduflow` command is available globally.

### From source

```bash
git clone https://github.com/oduflow/oduflow.git
cd oduflow
uv sync          # or: python -m venv .venv && pip install -e .
```

### Upgrade

Click the version next to **Oduflow** in the dashboard header to see whether a
newer release exists. The dialog compares the installed version with the latest
published release, names it, and links to its release notes. The check runs only
on that click — Oduflow never polls GitHub on its own.

The one-command path chains everything below and restarts the service:

```bash
oduflow self-update
```

It detects how Oduflow was installed and uses that installer (`uv tool upgrade`
or `pip install --upgrade`), then reconciles bundled files and restarts the
systemd service. It exits with an error inside a Docker container — a package
upgraded inside the container would revert on the next recreate; pull the new
image and recreate the container instead (see [Docker](docker.md)). Source
checkouts, editable installs, and `uvx` runs are likewise refused with an
explanation. See [CLI reference](cli.md#system-commands) for details.

The manual steps, equivalent to what `self-update` runs:

```bash
uv tool upgrade oduflow
oduflow upgrade
# For unattended automation:
oduflow upgrade --force
```

The first command upgrades the Python package. The second is a separate,
interactive reconciliation of each team's deployed `odoo.conf`, agent guides,
and bundled sanitize script. Package upgrade alone does not update those
deployed copies. `postgresql.conf` is intentionally separate: preview and apply
resource-tuning changes with `oduflow retune-postgres [--apply]`.

Oduflow keeps the previous pristine bundle under
`<team-data>/.bundled_upgrade/baselines/` and performs a three-way merge. An
unmodified deployed file receives the new bundle directly; local-only changes
stay untouched; disjoint local and upstream changes are merged. The pre-update
live file is retained under `.bundled_upgrade/backups/`.

For an installation created before baselines existed, the first upgrade keeps
the live file and writes the new bundle beside it as `*.oduflow-new`. Merge that
file manually into the live file, then delete the sidecar. A true merge conflict
similarly leaves the live file untouched and writes `*.oduflow-merge`; resolve
that file, install the resolved content as the live file, and remove the
sidecar. Until the sidecar is resolved, `oduflow upgrade` exits non-zero.

For unattended upgrades, pass `--force`. It skips the stdin confirmation and
resolves legacy files, conflicts, and merge failures in favour of the new
bundle: the live file is copied to `.bundled_upgrade/backups/`, then
overwritten, the baseline advances, and any stale sidecar is removed. A forced
run therefore leaves no sidecar to review and exits 0. Clean merges are still
merged and local-only changes are still preserved.

Automatic merging is the default. To opt a file out of all bundled changes,
add `# KEEP` as the **very first line**:

```conf
# KEEP
[options]
# Keep this odoo.conf entirely operator-managed.
...
```

Files marked with `# KEEP` are skipped and listed as `(kept)` in the upgrade
output, including under `--force`.

#### Upgrading PostgreSQL

Oduflow supports PostgreSQL 15, 16 and 17; Odoo 20 needs 16 or newer, and the
`postgres:18` images use a different data layout. New installations use
`pgvector/pgvector:0.8.7-pg16-trixie`. An existing cluster keeps its major version until you raise
`[database].image`: a newer default never upgrades a cluster. If
`oduflow.toml` has no `image` key while a cluster holds older data, startup
asks you to set the key explicitly, to keep the cluster or to upgrade it.

For an existing development or production volume, use an image with the same
collation versions as the volume. Recreated PostgreSQL containers check the
catalog's recorded and actual database collation versions before joining the
application networks. If you initialized the volume with Bookworm, pin a
compatible image in `[database].image`, such as
`pgvector/pgvector:0.8.7-pg16-bookworm`. A planned change of collation
requires rebuilding affected objects before refreshing their recorded
versions. Oduflow keeps the version recorded by PostgreSQL.

A mismatch in a container that already serves applications does not stop
Oduflow. It logs a warning with the container and the affected databases. Until
you fix them, text indexes there may return wrong results, and PostgreSQL
refuses to create databases from them. Back up, then in each listed database
rebuild the objects that depend on the collation (`REINDEX DATABASE` for
indexes), and only then run `ALTER DATABASE "<name>" REFRESH COLLATION VERSION`.

Managed restores support pgvector in schema `public`. If an archive declares
the extension in another schema, move it to `public` on the source
database and take a new dump. Ordinary dumps, including dumps containing a
table called `public.vector`, restore without preinstalling pgvector.

To replace a published template and keep a recoverable copy of its files,
import from an Odoo.sh upload, an S3 source or a local path outside the
published template. When refreshing from the template's own directory,
Oduflow can roll back its database and metadata changes. Files previously
overwritten by an external sync are already the refresh inputs.

Both clusters are upgraded together. Prepare the server first:

1. Delete all development environments, including stopped ones. Their
   databases are not carried over, so push their code first. Templates are
   kept and restored from their dumps on disk.
2. Back up anything you want to keep. With `[backup]` configured, the
   production cluster's WAL-G archive (`<backup.prefix>/walg/` in the bucket)
   is deleted during the upgrade, because its base backups cannot be restored
   into a newer major. Logical production snapshots stay restorable.
3. Set `[database].image` to the newer image, for example `postgres:16`, and
   restart Oduflow. `oduflow upgrade`, which `oduflow self-update` runs before
   restarting, lists anything that blocks the upgrade and exits with an error,
   so the running server stays up while you resolve it.

On startup, before changing anything, Oduflow checks that no environment
remains, that the clusters hold only databases it can restore, that the new
image provides every extension those databases use, and that there is room for
the dumps. For production and service databases, the target image must mark
extensions installed by a scoped role as trusted. Oduflow prepares pgvector
itself when it was installed in `public` on the source. It then stops services and production Odoo containers, and dumps
service databases and production databases (including productions deleted
with their data kept) together with all PostgreSQL roles and their passwords.
With `[backup]` configured, it then deletes the old WAL-G archive. Only then
does it remove the old clusters, create new ones and restore everything, so
service and production credentials stay valid. Productions and services start
again once their databases are restored (productions after WAL archiving is
verified), and a new base backup is taken shortly afterwards. Template
databases are restored from their dumps on disk last, and the dumps are
deleted. Productions and services are down while their databases are dumped
and restored.

Each production and service database is dumped out of the old cluster and
restored into the new one by its own PostgreSQL role, the one recorded in its
credentials file, never by the superuser: restoring a database runs what its
content defines, and the old cluster may run a PostgreSQL release in which
dumping one could too. The superuser dumps only the roles, and recreates only
the database itself (locale, tablespace, `ALTER DATABASE` settings, privileges
on the database) and its managed `vector` extension when present. The scoped
role owns the database and restored application objects. Privileges are
restored as recorded. Three consequences are
checked before anything is changed:

- an extension that only a superuser may create (for example `postgis` or
  `pg_stat_statements`) must be marked `trusted = true` in the new image's
  control file, or be dropped first;
- a database whose credentials file is missing has no role to dump and
  restore it. For a production, `reconfigure_production` with no settings
  changed provisions the role again and writes the file;
- a database that contains a subscription or a user mapping is refused:
  `pg_dump` leaves those out of a dump it does not take as a superuser;
- a database that contains an event trigger is refused: its dump includes the
  trigger, and only a superuser could create it again in the new cluster. Drop
  it (`DROP EVENT TRIGGER <name>;`) unless you need it — one that came with a
  template loaded by an older version is described under
  [What an older load may have left behind](templates.md#what-an-older-load-may-have-left-behind).

The role also has to be able to read everything in its database. If it cannot
— a table that still belongs to another role, a table with
`FORCE ROW LEVEL SECURITY` — the dump fails with PostgreSQL's reason, the
upgrade stops, the services and productions it had stopped are started again,
and nothing has been removed.

If you trust everything a database contains, you can let the superuser dump
and restore it as before by starting Oduflow with
`ODUFLOW_PG_UPGRADE_SUPERUSER_RESTORE=<database>[,<database>…]` in its
environment. The same variable is the way out when a restore stops on content
that only a superuser can recreate (a publication `FOR ALL TABLES`, a function
in an untrusted language): the error names the database and its kept dump; set
the variable and restart to resume. On PostgreSQL 17 and newer the superuser
restores such a database with event triggers switched off for the session, so
one that the archive creates does not fire during the rest of the restore.

A failure before an old cluster is removed, including a refused S3 delete,
leaves everything as it was, and setting the image back cancels the upgrade; if
the archive was already partly deleted, a new base backup is taken. After an
old cluster is removed, a restart resumes where it stopped, so keep the new
image configured. If a template cannot be restored, fix its dump and restart,
or delete the template with `oduflow delete-template <name> --team <id>` and
restart; productions and services keep running meanwhile.

Only the server upgrades, and only when no other Oduflow server runs on the
same data directory (an stdio MCP client starts its own): stop the others
first, or startup refuses before changing anything. `oduflow stack apply`
refuses while an upgrade is requested or under way, so restart the server
first.

## Configuration Reference

All settings are configured via a TOML file. Oduflow searches for `oduflow.toml` in the following order:

1. `ODUFLOW_TOML` environment variable (explicit path)
2. `/etc/oduflow/oduflow.toml`
3. `~/.oduflow/conf/oduflow.toml`

If no config file exists when Oduflow starts, the bundled default is copied to
`/etc/oduflow/oduflow.toml` when that directory is writable, otherwise to
`~/.oduflow/conf/oduflow.toml`. The directory the loaded `oduflow.toml` lives
in becomes the **config directory** — where `postgresql.conf`,
`postgresql-prod.conf`, `traefik-dynamic/` and `license.key` live — unless
`[storage].etc_dir` overrides it. Pointing `ODUFLOW_TOML` at a file therefore
relocates the whole config directory with it. The copied file is populated with generated
values for `[database].password`, `[team.1].auth_token`,
`[team.1].ui_password` and `[admin].password`. The file is created with mode
`0600` and the generated secrets are never printed to the log — read them from
the config file:

```bash
sudo grep -E 'auth_token|ui_password' /etc/oduflow/oduflow.toml 2>/dev/null \
  || grep -E 'auth_token|ui_password' ~/.oduflow/conf/oduflow.toml
```

Team passwords and tokens, `[admin].password` and the `[backup]` S3 keys can
also come from environment variables such as `ODUFLOW_TEAM_1_UI_PASSWORD`,
which win over the file. See
[Credentials from environment variables](security.md#credentials-from-environment-variables).

You do not have to edit this file by hand afterwards: in HTTP mode the
[Server settings console](admin.md) at `/admin` edits every section and every
team from the browser, validates each change with the same parser the server
boots with, keeps a history, and restarts Oduflow when a change needs it.

### Minimal configuration

```toml
[team.1]
hostname = "localhost"
```

### Full configuration reference

```toml
# ── Server ────────────────────────────────────────────
[server]
bind = "0.0.0.0"           # HTTP listener address; legacy "host" is accepted
port = 8000                 # HTTP server port
allow_local_path = true     # trusted single-user local development; disable on hosted/multi-user servers
# allow_insecure_http = false  # serve /mcp over HTTP with NO auth (only behind your own proxy)
# trace = false             # verbose tracing for git analysis & env ops
# disable_telemetry = false # disable anonymous first_run/env_created events

# ── Server settings console ───────────────────────────
[admin]
password = ""               # /admin console password; empty = console disabled

# ── Routing ───────────────────────────────────────────
[routing]
mode = "port"               # "port" (direct host port) | "traefik" (reverse proxy with auto-HTTPS)
# acme_email = "admin@example.com"  # required when mode = "traefik" and tls = true
# tls = true                # traefik only. {} = HTTPS without ACME (self-signed by default); false = plain HTTP on :80, no ACME (behind a Cloudflare tunnel / TLS proxy)
# public_scheme = "https"   # scheme of the URLs Oduflow hands out. Default: https (traefik) / http (port).
                            # Set "http" with tls = false when nothing terminates TLS in front.
                            # Overridable per team ([team.X] public_scheme) for mixed deployments

# ── Extra routes (Traefik only) ───────────────────────
# [route.legacy-api]
# host = "api.example.com"
# url = "http://127.0.0.1:3000"

# ── Database ──────────────────────────────────────────
[database]
user = "odoo"               # PostgreSQL user for the shared database container
# password = "..."          # auto-generated on first launch; set explicitly to override
image = "pgvector/pgvector:0.8.7-pg16-trixie"  # PostgreSQL Docker image (15-17; a newer major upgrades)

# ── Storage ───────────────────────────────────────────
[storage]
# data_dir = "/srv/oduflow"         # base directory for all data (default: /srv/oduflow or ~/.oduflow/data)
# etc_dir = "/etc/oduflow"          # config directory (default: the directory of the loaded oduflow.toml)
overlay_threshold_mb = 50            # template filestore size threshold (MB) — larger uses fuse-overlayfs, smaller uses copy
docker_log_max_size_mb = 100         # Docker JSON log rotation threshold per file
docker_log_max_files = 5             # files per container, including the active file

# ── Lifecycle ─────────────────────────────────────────
[lifecycle]
auto_stop_hours = 48        # auto-stop environments idle for N hours (no MCP/dashboard work); 0 disables
auto_delete_hours = 0       # auto-delete environments stopped for N hours; 0 disables (opt-in; DESTRUCTIVE, protected envs exempt)
prod_purge_hours = 0        # purge DB/files kept by a production deletion after N hours; 0 disables (opt-in; DESTRUCTIVE)

# ── Coding agent (optional) ───────────────────────────
# One agent container per team (Claude Code + OpenAI Codex + OpenCode), driven
# from the dashboard (Agent Chat / Agent CLI). Opt-in per team via
# agent_enabled below.
# [agent]
# image = "oduist/oduflow-coder:0.4.2"
# claude_model = ""         # optional Claude model override; empty = CLI default
# codex_model = ""          # optional Codex model override; empty = CLI default
# opencode_model = ""       # optional provider/model override; empty = OpenCode default

# Optional OpenAI-compatible gateway for OpenCode (Chat Completions); values
# of the named variables come from [team.X.agent_env].
# [agent.opencode_provider]
# id = "litellm"            # select models as "litellm/<model>"
# models = ["glm-5.3"]
# base_url_env = "OPENCODE_PROVIDER_BASE_URL"
# api_key_env = "OPENCODE_PROVIDER_API_KEY"

# ── Production hosting (optional) ─────────────────────
# [production]
# enabled = true            # opt in; requires routing.mode = "traefik"
# walg_version = ""         # empty = Oduflow's pinned WAL-G version
# workers_cap = 8           # upper bound for auto-tuned Odoo workers
# health_timeout = 180      # seconds a production may take to become healthy

# [backup]                  # optional; requires all three credentials below
# bucket = ""
# access_key = ""
# secret_key = ""
# endpoint = ""             # empty = AWS; set for MinIO/R2
# region = ""
# prefix = "oduflow"
# snapshot_time = "02:00"
# basebackup_time = "03:30"
# keep = ["30:180", "7:30", "1:7"]
# walg_keep_full = 7
# upload_threads = 16

# ── Teams ─────────────────────────────────────────────
# Each team gets isolated workspaces, templates, credentials, and services.
# At least one [team.*] section is required.

[team.1]
hostname = "localhost"               # required and unique; OAuth issuer host for this team
                                     # port mode: http://{hostname}:{port}, traefik: https://{slug}.{hostname}
# base_domain = "demo.example.com"   # team DNS zone (traefik mode): envs/services live at {name}.{base_domain},
                                     # hostname defaults to oduflow.{base_domain}, productions default into the zone
environment_slots = 20               # maximum concurrent environments; 0 = unlimited
environment_hostname_mode = "branch" # "branch": feature.dev.example.com; "slots": dev1.example.com..devN.example.com
service_slots = 10                   # maximum managed auxiliary services; 0 = unlimited
auth_token = ""                      # auto-filled in fresh configs; HTTP MCP Bearer token
ui_password = ""                     # auto-filled in fresh configs; Web UI password for admin
port_range = [50000, 50100]          # port range for Odoo containers [start, end)
# agent_enabled = false              # enable the per-team coding agent (Agent Chat / Agent CLI)
# agent_default = "claude"           # "claude" | "codex" | "opencode" — default agent
# db_quota_gb = 50                   # combined PostgreSQL database cap; 0 disables
# disk_quota_gb = 0                  # XFS project quota for team files + databases; 0 disables
# auto_stop_hours = 168              # per-team override of [lifecycle].auto_stop_hours; unset = global, 0 = never
# [team.1.agent_env]                 # provider credentials injected into the agent container
# CLAUDE_CODE_OAUTH_TOKEN = ""
# ANTHROPIC_API_KEY = ""
# OPENAI_API_KEY = ""
# OPENCODE_API_KEY = ""              # OpenCode Zen; arbitrary provider vars also work
# [team.1.image_registry]            # image build limits and the registry builds are published to
# builds_enabled = true              # false refuses new image builds for this team
# repository_prefix = "acme"         # registry namespace published images live under; omit to build without publishing
# host = "docker.io"                 # plain registry hostname, optionally with :port
# username = "acme-ci"               # optional; with token, request-scoped push credentials
# token = "<registry-token>"         # registry token/password stored in this config
# build_timeout_seconds = 1800       # per-build wall clock limit
# max_context_mb = 512               # sealed build context size cap
# max_log_mb = 16                    # persisted log cap per build
# max_concurrent_builds = 2          # active build workers allowed for this team
# keep_images = 10                   # local staging images kept per team; 0 disables pruning
```

### Server settings

| Key | Default | Description |
|---|---|---|
| `[server].bind` | `0.0.0.0` | HTTP server listener address. The legacy key `[server].host` remains accepted with a deprecation warning; if both are present they must have the same value |
| `[server].host` | *(legacy)* | Deprecated alias for `[server].bind` |
| `[server].port` | `8000` | HTTP server port |
| `[server].allow_local_path` | `true` | Allow local CLI and stdio MCP to bind a host checkout read/write. HTTP MCP and the dashboard cannot create or rebuild live-mounted environments, regardless of this setting |
| `[server].allow_insecure_http` | `false` | Serve the `/mcp` endpoint over plain HTTP with **no** authentication. Only enable behind your own authenticating proxy |
| `[server].trace` | `false` | Enable detailed trace logging for git analysis and environment operations |
| `[server].disable_telemetry` | `false` | Disable anonymous usage telemetry (see [Telemetry](#telemetry)) |

### Server settings console

| Key | Default | Description |
|---|---|---|
| `[admin].password` | *(empty; generated on fresh installs)* | Password of the deployment-wide [Server settings console](admin.md) at `/admin`, which edits this whole file from the browser. Empty = the console does not exist (404). Must differ from every team `ui_password`, `auth_token` and `production_token`. Enable it on an existing install with `oduflow admin enable`. Overridden by `ODUFLOW_ADMIN_PASSWORD` (at least 12 characters) |

### Routing settings

| Key | Default | Description |
|---|---|---|
| `[routing].mode` | `port` | `port` — direct host port mapping; `traefik` — reverse proxy with auto-HTTPS |
| `[routing].acme_email` | *(empty)* | Let's Encrypt email for TLS certificates. Required when `mode = "traefik"` and `tls = true` |
| `[routing].tls` | `true` | Traefik only. `true`: Traefik terminates TLS (:443, HTTP→HTTPS redirect, Let's Encrypt). `{}`: HTTPS on :443 with the default certificate (self-signed unless supplied), redirect, no ACME/email requirement. `false`: plain HTTP on :80 only, no redirect/ACME — for a TLS-terminating upstream (e.g. a Cloudflare tunnel). Public URLs stay `https://` either way unless `public_scheme` says otherwise |
| `[routing].public_scheme` | *(derived)* | Scheme of public URLs Oduflow hands out (dashboard links, MCP endpoints, share links, reported environment/service URLs). Derived by default: `https` in traefik mode, `http` in port mode. Set to `http` alongside `tls = false` when **nothing** terminates TLS in front — this also stops Traefik trusting inbound `X-Forwarded-*` on :80 (unless a per-team override still resolves to `https`). Overridable per team with `[team.X] public_scheme` |

### Database settings

| Key | Default | Description |
|---|---|---|
| `[database].user` | `odoo` | PostgreSQL user for the shared database container |
| `[database].password` | *(generated)* | PostgreSQL password. The bundled config omits it and one is auto-generated on first launch; set explicitly to override |
| `[database].image` | `pgvector/pgvector:0.8.7-pg16-trixie` | PostgreSQL Docker image for both the development and production clusters: PostgreSQL 15, 16 or 17. A newer major than a cluster's data upgrades it on the next start (see [Upgrading PostgreSQL](#upgrading-postgresql)); an older one is refused |

### Storage settings

| Key | Default | Description |
|---|---|---|
| `[storage].data_dir` | `/srv/oduflow` or `~/.oduflow/data` | Base directory for all data. Team data directories are `team_{ID}` subdirectories inside |
| `[storage].etc_dir` | directory of the loaded `oduflow.toml` | Config directory: `postgresql.conf`, `postgresql-prod.conf`, `traefik-dynamic/`, `license.key` (the overridable `odoo.conf` lives in each team's data directory, not here). The PostgreSQL and Traefik containers bind-mount files from here, so when Oduflow itself runs in Docker it must be a host path mounted at the same path inside the container (see [Running in Docker](docker.md#the-one-rule-both-directories-must-be-the-same-path-on-the-host)). Must exist and be writable at startup. Locked: existing containers keep mounting the old path, so move the files, edit it in Raw TOML, then recreate `oduflow-db` and Traefik |
| `[storage].overlay_threshold_mb` | `50` | Template filestore size threshold (MB). Templates smaller than this use a simple copy per environment; larger templates use fuse-overlayfs. The decision is stored in `metadata.json` at template creation time |
| `[storage].docker_log_max_size_mb` | `100` | Positive integer. Docker rotates each `json-file` log at this size in MB. Oduflow explicitly selects this driver for new Odoo environments and productions, both PostgreSQL containers, Traefik, auxiliary services and team agents, overriding the daemon's driver and both retention limits, even if `daemon.json` sets stricter limits. |
| `[storage].docker_log_max_files` | `5` | Positive integer. Number of log files per container, including the active file. `production_logs` and `get_environment_logs` can only read retained entries. Setting this to 1 disables compression. See [Applying Docker log limits](admin.md#applying-docker-log-limits) before restarting Oduflow. |
| `[lifecycle].auto_stop_hours` | `48` | Auto-stop environments after N hours without work (env-scoped MCP calls or dashboard actions). `0` disables. Protected environments are exempt. A team can override it with `[team.X] auto_stop_hours` |
| `[lifecycle].auto_delete_hours` | `0` | Auto-delete stopped environments N hours after they stopped (manual stops count). Default `0` = **disabled** — auto-delete is opt-in and destructive; set a positive value to enable. Protected environments are exempt; `pull_and_apply` wakes a stopped environment automatically |
| `[lifecycle].prod_purge_hours` | `0` | Purge the database and workspace kept by `delete_production` N hours after the deletion (tombstoned leftovers only; a re-created production is never purged). Default `0` = **disabled** — leftovers are kept forever; `oduflow cleanup --purge-deleted-productions --force` purges them immediately |

### Agent settings

The global `[agent]` section holds deployment-wide settings for the per-team coding agent (see [Coding Agent](agent.md)). Per-team enablement lives in the `[team.*]` sections below.

| Key | Default | Description |
|---|---|---|
| `[agent].image` | `oduist/oduflow-coder:0.4.2` | Immutable image for the per-team coding-agent container (Claude Code + OpenAI Codex + OpenCode); the default is coupled to the Oduflow release |
| `[agent].claude_model` | *(empty)* | Optional Claude model override for the agent; empty = CLI default |
| `[agent].codex_model` | *(empty)* | Optional Codex model override for the agent; empty = CLI default |
| `[agent].opencode_model` | *(empty)* | Optional OpenCode model override in `provider/model` format; empty = OpenCode default |
| `[agent].opencode_provider` | *(absent)* | Optional `[agent.opencode_provider]` sub-table: a custom OpenAI-compatible OpenCode provider using Chat Completions (for example a LiteLLM gateway); absent = OpenCode unchanged. See [OpenAI-compatible gateway](agent.md#openai-compatible-gateway-for-opencode) |
| `[agent.opencode_provider].id` | — | Required provider id (lowercase letters, digits, `-`, `_`; not `anthropic`, `google`, `openai`, `opencode` or `openrouter`). Select its models as `<id>/<model>` |
| `[agent.opencode_provider].models` | — | Required list of model ids as the gateway names them; an `opencode_model` naming this provider must be one of them |
| `[agent.opencode_provider].name` | *(id)* | Display name shown in OpenCode |
| `[agent.opencode_provider].base_url_env` | `OPENCODE_PROVIDER_BASE_URL` | Name of the agent environment variable holding the base URL, including `/v1` |
| `[agent.opencode_provider].api_key_env` | `OPENCODE_PROVIDER_API_KEY` | Name of the agent environment variable holding the API key |

### Production settings

Production hosting is opt-in and is documented in detail in
[Production Hosting](production.md). Production dashboard REST routes and the dashboard tab
are registered only when `[production].enabled = true`. The `/production` MCP
surface remains discoverable with a production credential and reports disabled
hosting at call time.

| Key | Default | Description |
|---|---|---|
| `[production].enabled` | `false` | Enable long-lived production environments and their dedicated PostgreSQL cluster. Requires Traefik routing |
| `[production].walg_version` | *(empty)* | WAL-G release override. Empty uses the version pinned by Oduflow |
| `[production].odumcp_repo_url` | `https://github.com/oduflow/oduflow-client-addons.git` | Source of the managed OduMCP checkout when production repositories do not provide the addon, and of `sync_production_mcp(refresh=true)`, which re-clones it. Needs one branch per Odoo version (`16.0` … `20.0`); each production uses the branch of its own Odoo version |
| `[production].workers_cap` | `8` | Upper bound for automatically calculated Odoo workers; must be at least `1` |
| `[production].health_timeout` | `180` | Seconds a production may take to become healthy after a deploy, rollback, reconfigure, restore, Stack apply or recovery start/restart; raise it for workers-mode productions with many modules |
| `[production].wal` | *(defaults below)* | Nested `[production.wal]` table for cluster-wide WAL timeouts and disk protection; active whenever production hosting is enabled |
| `[production.wal].upload_timeout` | `120` | Seconds per WAL upload before termination; forced kill follows after 5 seconds |
| `[production.wal].warn_after` | `120` | Seconds without archive progress while a queue exists before warning |
| `[production.wal].stall_after` | `300` | Seconds without progress before error; must be at least `warn_after` |
| `[production.wal].stop_free_gb` | `2` | GiB available to postgres, excluding root reserve, at which production is stopped |
| `[production.wal].resume_free_gb` | `4` | Required GiB before recovery/release; must exceed `stop_free_gb` |
| `[production.wal].stop_within` | `300` | Stop early if measured disk consumption predicts reaching the reserve within this many seconds |
| `[production.wal].warn_queue_gb` | `2` | Warn when unarchived WAL reaches this size in GiB |
| `[production.wal].critical_queue_gb` | `8` | Log an error at this queued WAL size in GiB (legacy name `stop_queue_gb`). Must exceed `warn_queue_gb` |

### Backup settings

The `[backup]` section is optional. If it is present, `bucket`, `access_key`,
and `secret_key` are all required; remove the whole section to disable backups.

| Key | Default | Description |
|---|---|---|
| `[backup].pitr_timeout_seconds` | `21600` | Timeout for fetching the base backup during a cluster restore, in seconds. Minimum 60. WAL replay after the fetch is not limited by it. |
| `[backup].bucket` | *(required)* | S3-compatible bucket name |
| `[backup].access_key` | *(required)* | S3 access key. Overridden by `ODUFLOW_BACKUP_ACCESS_KEY` |
| `[backup].secret_key` | *(required)* | S3 secret key. Overridden by `ODUFLOW_BACKUP_SECRET_KEY` |
| `[backup].endpoint` | *(empty)* | Custom S3 endpoint for MinIO, R2, or another compatible service; enables path-style addressing |
| `[backup].region` | *(empty)* | S3 region |
| `[backup].prefix` | `oduflow` | Object-key prefix, normalized without leading or trailing `/` |
| `[backup].snapshot_time` | `02:00` | Default daily per-production snapshot time in server-local `HH:MM` |
| `[backup].basebackup_time` | `03:30` | Daily WAL-G base-backup time in server-local `HH:MM` |
| `[backup].keep` | `["30:180", "7:30", "1:7"]` | Snapshot retention tiers as `interval_days:age_days` pairs |
| `[backup].walg_keep_full` | `7` | Number of WAL-G full base backups to retain; must be at least `1` |
| `[backup].upload_threads` | `16` | Concurrent filestore chunk uploads per snapshot; `1` uploads sequentially. A running snapshot buffers up to `max(64 MiB, threads x 4 MiB)` of chunk data in memory, so lower it on small-RAM hosts |

### Per-team settings

Each `[team.*]` section defines an isolated team with its own workspaces, templates, credentials, and services. At least one team is required.

| Key | Default | Description |
|---|---|---|
| `hostname` | *(required)* | Unique team hostname and host-relative OAuth identity. In port mode environment URLs use `http://{hostname}:{port}`; in traefik mode they use `https://{slug}.{hostname}`. Behind Cloudflare Tunnel, publish this same hostname and use split DNS for direct LAN access when needed |
| `base_domain` | *(empty — legacy layout)* | The team's DNS zone (traefik mode only), e.g. `demo.example.com`. When set, environments and services get hostnames directly under it (`feature.demo.example.com`), `hostname` defaults to `oduflow.{base_domain}` (the dashboard), and production domains must be the zone apex or a subdomain of it (the apex is the default for the team's first production; client-owned domains go in a production's `extra_domains`). The zone is exclusive: another team's hostname or base_domain may not live inside it. Requires `*.{base_domain}` DNS pointing at this server. Existing environments move into the zone on their next update |
| `environment_slots` | `20` | Maximum concurrent development environments for the team in port or Traefik mode. Stopped environments count; deleting one frees its reservation. `0` disables the cap |
| `environment_hostname_mode` | `branch` | Traefik public hostname strategy. `branch` keeps environment-derived names such as `feature.dev.example.com`; `slots` reuses `dev1.example.com` through `devN.example.com` and requires `environment_slots > 0` |
| `allow_host_mode` | `false` | Permit services to use the host network. Required for host-mode FreeSWITCH. |
| `allow_privileged_services` | `false` | Permit privileged services and extra Linux capabilities. Enable only for teams trusted to administer this machine. |
| `allow_external_volumes` | `false` | Allow services to mount external Docker volumes. This gives the team access to other workloads' data. |
| `service_slots` | `10` | Maximum number of managed auxiliary services for the team. Stopped services count; deleting a service frees its slot. `0` disables the cap |
| `production_token` | *(empty)* | Separate 32..512 character Bearer credential for `/production`; required for new production creation and synchronized to the Odoo administrator by OduMCP. Must differ from every dev and production token. Overridden by `ODUFLOW_TEAM_<ID>_PRODUCTION_TOKEN` |
| `auth_token` | *(generated in fresh config)* | Bearer token for MCP HTTP auth and OAuth client secret. Empty disables MCP auth only when explicitly allowed with `[server].allow_insecure_http = true`; otherwise HTTP startup refuses it. Overridden by `ODUFLOW_TEAM_<ID>_AUTH_TOKEN` |
| `ui_password` | *(generated in fresh config)* | Password for Web UI login (user: `admin`). Separate from MCP auth token. Empty disables UI auth only when explicitly allowed with `[server].allow_insecure_http = true`; otherwise HTTP startup refuses it. Overridden by `ODUFLOW_TEAM_<ID>_UI_PASSWORD` |
| `port_range` | `[50000, 50100]` | Port range for Odoo containers `[start, end)` — supports up to 100 concurrent environments |
| `agent_enabled` | `false` | Enable the per-team coding agent (dashboard Agent Chat / Agent CLI). Off by default |
| `agent_default` | `claude` | Which agent consoles/chats open by default: `claude`, `codex`, or `opencode` |
| `db_quota_gb` | `50` | Combined size cap for the team's environment and template PostgreSQL databases. `0` disables the check |
| `disk_quota_gb` | `0` | Kernel-enforced cap for team files and databases when the data filesystem supports XFS project quotas. `0` disables it |
| `public_scheme` | *(empty — global value)* | Per-team override of `[routing].public_scheme` (`http` or `https`) for the URLs handed out for this team. Lets one `tls = false` deployment mix a plain-HTTP LAN team with a team fronted by a TLS-terminating upstream such as a Cloudflare tunnel — see [Traefik routing](traefik.md#mixing-http-and-https-teams-in-one-deployment). Same wire-reality rules as the global setting: `https` is rejected in port mode, `http` is rejected with `tls = true` or `tls = {}` |
| `auto_stop_hours` | *(unset — global value)* | Per-team override of `[lifecycle].auto_stop_hours`: hours without work before this team's environments are auto-stopped. Unset uses the global value. `0` disables auto-stop for this team only. Must be a whole number `>= 0`. See [applying lifecycle settings](#applying-lifecycle-settings) below |
| `[team.X.agent_env]` | *(empty)* | Sub-table of environment variables injected into the team's agent container — provider credentials (`CLAUDE_CODE_OAUTH_TOKEN`, `ANTHROPIC_API_KEY`, `OPENAI_API_KEY`, `OPENCODE_API_KEY`, or any provider-specific OpenCode variable) and custom vars |
| `[team.X.image_registry]` | *(absent — default limits, no publishing)* | Sub-table for the container image build MCP tools. Building works without it; the section tunes the build limits, enables publishing, and can switch building off. Its keys are documented under [Image registry settings](#image-registry-settings) |

`environment_hostname_mode = "slots"` requires Traefik and a hostname with a
distinct host prefix and parent domain, such as `dev.example.com`. A bare
registrable domain such as `example.com` has no prefix to number and is
rejected. The default `branch` mode works with the existing
`*.dev.example.com` DNS and wildcard-certificate layout.

Team data is stored at `{data_dir}/team_{ID}/`:

```
team_{ID}/
├── workspaces/           # Per-branch environments
├── templates/            # Reusable database snapshots
├── shared_repos/         # Extra addon repositories (bare clones)
├── ports.json            # Port registry
├── hostnames.json        # Environment capacity reservations and optional reusable hostnames
├── .git-credentials      # Git credentials for this team
└── agent_guides/         # AI agent guides (markdown)
```

### Applying lifecycle settings

After editing `oduflow.toml` by hand, refresh the Server settings console
(`/admin`) and click **Apply now** when offered. This button appears when
all pending changes are marked **Live**. You can also restart Oduflow to
load the file. Saving through the console applies **Live** changes as
part of the save when they are valid with the running configuration.

The reaper starts if, at Oduflow startup, any team has a positive effective
auto-stop threshold (its own override or the inherited global value), or
if global `auto_delete_hours` or `prod_purge_hours` is positive. A running
reaper uses applied thresholds on its next sweep. If all three policies
were inactive at startup, restart Oduflow after enabling one.

### Image registry settings

The `[team.X.image_registry]` sub-table is **optional, and building works
without it**: a team with no section builds with the defaults below and can run
the result locally, but cannot publish it. The section does three things —
tunes the build limits, enables publishing (`repository_prefix`), and gives the
operator a switch to refuse builds entirely (`builds_enabled = false`). See
[Container Image Builds](image-builds.md) for the workflow and the trust model.

A present section must be valid, so a misconfigured registry fails at startup
rather than at the first build.

| Key | Default | Description |
|---|---|---|
| `[team.X.image_registry].builds_enabled` | `true` | Operator switch. A build runs a Dockerfile on the host's Docker daemon; `false` refuses every new build for the team — `start_image_build` on both the team and the scoped `/mcp/<env>` endpoint, and `build` on a Stack service. Must be `true` or `false` |
| `[team.X.image_registry].repository_prefix` | *(empty — publishing disabled)* | Registry namespace every published image lives under, e.g. `acme` or `acme/odoo`. **This is the authorization boundary** for [`publish_image_build`](mcp-tools.md#publish_image_build): agents choose any repository and tag below it and can reach nothing outside it. Leave it out to build and run images on this host without a registry. Must be a lowercase OCI namespace — letters and digits, `.`, `_`, `-` as separators, `/` between components; leading and trailing `/` are stripped |
| `[team.X.image_registry].host` | `docker.io` | Plain registry hostname, optionally with a port (`ghcr.io`, `registry.example.com:5000`). No scheme and no path: `https://…` or `host/namespace` is rejected. Lowercased |
| `[team.X.image_registry].username` | *(empty)* | Registry user for pushes. Must be set **together with** `token`, or both left empty to use the host Docker daemon's own `docker login` credentials; setting only one is rejected at startup, as is setting them without `repository_prefix` |
| `[team.X.image_registry].token` | *(empty)* | Registry token or password, passed per-push to the Docker API as request-scoped auth — never a daemon-wide login, and never stored in build jobs. Use a least-privilege token restricted to `repository_prefix` and keep the config file readable only by the Oduflow user |
| `[team.X.image_registry].build_timeout_seconds` | `1800` | Hard wall-clock deadline per build, including fetching a repository source; the build is terminated and the job fails. Must be `> 0` |
| `[team.X.image_registry].max_context_mb` | `512` | Size cap for the sealed build context exported from the commit, checked before the build starts. A fixed ceiling of 200 000 files also applies. Must be `> 0` |
| `[team.X.image_registry].max_log_mb` | `16` | Cap for the persisted build log per build; beyond it the log is truncated with a marker and the build continues. Must be `> 0` |
| `[team.X.image_registry].max_concurrent_builds` | `2` | Active builds allowed for the team across MCP, standalone CLI and Stack processes sharing its data directory. Further builds are refused as busy. Must be `> 0` |
| `[team.X.image_registry].keep_images` | `10` | Local staging images (`oduflow-build/team-<id>:<build-id>`) kept per team; older ones are untagged after each successful build, and tags referenced by a running or stopped container are always preserved. `0` disables pruning. Must be `>= 0` |

### Configuration file overrides

On first startup, Oduflow generates `postgresql.conf` from one host-wide
resource plan into the config directory, and reconciles the bundled `odoo.conf`
into each team's data directory (`{data_dir}/team_{ID}/odoo.conf`). These
files take **priority** over the bundled defaults — edit them to customize
PostgreSQL tuning or Odoo settings globally:

```
/etc/oduflow/             (or ~/.oduflow/conf/; see [storage].etc_dir)
  oduflow.toml            ← main configuration file
  postgresql.conf         ← dev PostgreSQL tuning (used by oduflow-db)
  postgresql-prod.conf    ← production PostgreSQL tuning (created lazily)
  license.key             ← license file (optional)
  traefik-dynamic/        ← Traefik dynamic configuration (auto-generated + drop-ins)
```

`postgresql.conf`, `postgresql-prod.conf` and `traefik-dynamic/` are
**bind-mounted** into `oduflow-db`, the production PostgreSQL container and
Traefik. The Docker daemon resolves a bind source on the host, so this
directory must be one the daemon can see — on a native install it always is;
in a Docker-out-of-Docker deployment read
[the same-path rule](docker.md#the-one-rule-both-directories-must-be-the-same-path-on-the-host).

`pg_hba.conf` remains in the PostgreSQL data volume rather than this config
directory. On every startup Oduflow reads the active file reported by
PostgreSQL and reconciles a marked block containing password-authenticated
rules for the real Docker IPAM subnets of the shared and per-team networks.
All standard and operator-managed rules outside that block are preserved. This
also repairs an existing data volume whose original image initialization did
not add a rule for Docker clients.

The resource plan considers `[production].enabled`. With production disabled,
the lean dev PostgreSQL profile targets about 10% of host RAM for
`shared_buffers` (128 MB–1 GB). With production enabled, the planner budgets
the host as a whole: dev PostgreSQL targets 5% (128–512 MB), production
PostgreSQL targets 20% (512 MB–8 GB), production Odoo worker sizing gets a 45%
RAM budget, and 20% stays reserved for the OS and other services. CPU values
are concurrency ceilings, not Docker reservations.

Generated configs contain an `ODUFLOW-TUNE` fingerprint. Oduflow warns when
CPU, RAM, or the production mode no longer matches that fingerprint, but never
rewrites or restarts PostgreSQL during a normal startup or package upgrade.
Preview and explicitly apply a new plan with:

```bash
oduflow retune-postgres          # plan + unified diff; writes nothing
oduflow retune-postgres --apply  # backup/write and stage managed configs
```

`--apply` refuses a custom config unless `--force` is also given. Existing
files are backed up with a UTC timestamp. For each existing production it also
regenerates the derived `odoo.conf` and stages it inside the Odoo container.
Restart the PostgreSQL and Odoo containers listed by the command to activate
the new database and worker settings.

If a repository contains an `odoo.conf` in its `.oduflow/` directory (`<repo>/.oduflow/odoo.conf`), it takes priority over both the bundled and system-level versions for that specific environment.

## Telemetry

Oduflow collects **anonymous** usage telemetry to help us understand adoption and prioritize development. Two events are sent:

- **`first_run`** — sent once on the very first startup (when the instance ID is created).
- **`env_created`** — sent each time a new environment is provisioned.

Each event contains only:

- The event name
- The oduflow version
- A random instance ID (UUID)

**No** personal data, hostnames, IP addresses, branch names, repository URLs, or environment details are collected.

### Opt out

Add to your `oduflow.toml`:

```toml
[server]
disable_telemetry = true
```

To disable telemetry for a single run only (for example, a test or CI run that
should not count toward usage stats), pass the global `--no-telemetry` flag
before any subcommand:

```bash
oduflow --no-telemetry --transport http
oduflow --no-telemetry stack apply oduflow.yaml
```

## Auto-start with systemd

On Linux servers, Oduflow can be registered as a systemd service so it starts automatically on boot.

### Prerequisites

```bash
# Install uv (if not already installed)
curl -LsSf https://astral.sh/uv/install.sh | sh

# Install oduflow as a tool (as root)
uv tool install oduflow

# Create the configuration file (optional — Oduflow auto-creates a default oduflow.toml on first start)
```

### Install the service

```bash
oduflow systemd-install
```

This will:

1. Generate a systemd unit file at `/etc/systemd/system/oduflow.service`
2. Write `/etc/needrestart/conf.d/oduflow.conf` (only if needrestart is installed)
3. Run `systemctl daemon-reload`
4. Enable the service for auto-start on boot

The unit is ordered after `docker.service`, `containerd.service` and
`ufw.service` when UFW is enabled. In Traefik mode, Oduflow restores the
[backend firewall rules](security.md#traefik-backend-and-the-host-firewall)
when the service starts. The unit restarts always and has no start-rate limit,
so a host that upgrades Docker underneath Oduflow cannot leave the service
parked in `failed`.

The needrestart snippet excludes `oduflow.service` from needrestart's automatic
restarts. Oduflow drives the Docker daemon; when `unattended-upgrades` restarts
a library, needrestart would otherwise restart Oduflow in the same batch as
containerd and Docker, and Oduflow's startup would race a daemon that is itself
going down. With the exclusion in place, needrestart lists Oduflow as needing a
manual restart instead:

```bash
systemctl restart oduflow
```

**Upgrading an existing service.** Package upgrades leave the installed unit
in place. To pick up the UFW startup ordering and needrestart override, save
any local edits to the unit, then run `oduflow systemd-install` as root. This
rewrites the unit and reloads systemd. Reapply local changes as appropriate
and run `systemctl restart oduflow`. Check for a
[legacy bridge rule](security.md#traefik-backend-and-the-host-firewall)
if you upgraded without rebooting.

### Manage the service

```bash
# Start
systemctl start oduflow

# Status
systemctl status oduflow

# Logs (follow)
journalctl -u oduflow -f

# Restart after config changes
systemctl restart oduflow
```

### Remove the service

```bash
oduflow systemd-uninstall
```

This stops, disables, and removes the unit file, along with the needrestart
override.

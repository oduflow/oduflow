# Running Oduflow in Docker

Oduflow can run as a Docker container. Since it manages other Docker containers (Odoo environments, PostgreSQL, etc.), it uses the **Docker-out-of-Docker** pattern — the host's Docker socket is mounted into the container.

## The one rule: both directories must be the same path on the host

Oduflow creates the containers it manages through the **host** daemon, and
every bind mount it asks for is resolved by that daemon, on the host — not
inside the Oduflow container. Two directories are handed out as bind sources:

- the **data directory** (`[storage].data_dir`, default `/srv/oduflow`):
  PostgreSQL tablespaces, the dump exchange dir, filestores, WAL-G;
- the **config directory** (`[storage].etc_dir`, default: the directory of
  the loaded `oduflow.toml`, i.e. `/etc/oduflow`): `postgresql.conf`,
  `postgresql-prod.conf` and `traefik-dynamic/`.

If either path exists only inside the Oduflow container — a named volume, a
bind from a different host path, or the container's own writable layer — the
daemon looks for it on the host, finds nothing, and silently auto-creates an
**empty directory** in its place. `oduflow-db` then crash-loops with
`input in flex scanner failed at file "/etc/postgresql/postgresql.conf"`
(PostgreSQL is parsing a directory), Traefik watches an empty dynamic
directory and loads no per-team routes, and filestores land in the void.

So mount a **host directory at the same path on both sides**, for both:

```
-v /srv/oduflow:/srv/oduflow
-v /etc/oduflow:/etc/oduflow
```

On Docker Desktop (macOS/Windows) the paths must also be under a shared
location — for example `-v $HOME/oduflow:$HOME/oduflow` together with
`[storage] data_dir = "/Users/<you>/oduflow"` and
`etc_dir = "/Users/<you>/oduflow/etc"` in `oduflow.toml` (or simply
`ODUFLOW_TOML=/Users/<you>/oduflow/etc/oduflow.toml`, which moves the config
directory with the file).

When Oduflow runs in a container it checks this at startup and on
`GET /healthz` (`self_mounts`, shown as the dashboard's `MOUNTS` chip): a
directory the daemon cannot see is logged as a warning that names the
offending mount and the fix. The check is informational — it never degrades
`/healthz` on its own.

## Build

```bash
docker build -t oduflow .
```

## Run

### Minimal example (port routing)

```bash
docker run -d \
  --name oduflow \
  -p 8000:8000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /srv/oduflow:/srv/oduflow \
  -v /etc/oduflow:/etc/oduflow \
  oduflow
```

### Full example with all typical options (port routing)

```bash
docker run -d \
  --name oduflow \
  --restart unless-stopped \
  -p 8000:8000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /srv/oduflow:/srv/oduflow \
  -v /etc/oduflow:/etc/oduflow \
  oduflow
```

## Volume Mounts

| Mount | Purpose |
|---|---|
| `/var/run/docker.sock` | **Required.** Gives Oduflow access to the host Docker daemon to manage Odoo containers, PostgreSQL, Traefik, etc. |
| `/srv/oduflow` | Oduflow data directory. Contains team directories with workspaces, templates, port registry. **Must be a host directory bound at the same path** (see the rule above) — not a named volume. |
| `/etc/oduflow` | Config directory. Contains `oduflow.toml`, license key, `postgresql.conf`, `postgresql-prod.conf`, `traefik-dynamic/`, default `odoo.conf`. **Must be a host directory bound at the same path** too: `oduflow-db` and Traefik bind-mount files from it. |

## Networking

The Oduflow container must be on the same Docker network as the containers it creates. The simplest approach is to connect it to `oduflow-net` after initialization:

```bash
# 1. Start Oduflow (Docker image defaults to HTTP mode)
docker run -d --name oduflow -p 8000:8000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /srv/oduflow:/srv/oduflow \
  -v /etc/oduflow:/etc/oduflow \
  oduist/oduflow

# 2. Connect Oduflow to the shared network (created automatically on startup)
docker network connect oduflow-net oduflow
```

Alternatively, start with `--network oduflow-net` if the network already exists.

Shared infrastructure (Docker network, PostgreSQL, team directories) is initialized automatically on startup — no separate init step needed. In Traefik mode Oduflow also connects its own container to the shared network if needed.

Oduflow also reconciles the active PostgreSQL `pg_hba.conf` with the actual
subnets reported by Docker IPAM for `oduflow-net` and every per-team network.
Only a marked `ODUFLOW MANAGED NETWORKS` block is changed; the standard local,
replication, and operator-managed rules remain intact. This works the same way
when Oduflow runs directly on the host or through Docker-out-of-Docker because
the file is updated through the Docker API rather than another host bind mount.

To set up a template database:

```bash
# From scratch (clean Odoo with specified modules)
docker exec oduflow oduflow init-template --odoo-image odoo:19.0 --template-name default --modules base,web,contacts

# Or import from a running Odoo instance
docker exec oduflow oduflow import-template https://my-odoo.example.com master_password --template-name default
```

## Configuration

Oduflow reads its configuration from `oduflow.toml`. When running in Docker, mount the config directory from the host, at the same path:

```bash
-v /etc/oduflow:/etc/oduflow
```

The directory of the loaded `oduflow.toml` is the config directory
(`[storage].etc_dir` overrides it); `postgresql.conf` and Traefik's dynamic
config are generated into it and bind-mounted into their containers, which
is why it has to be a host path and not a named volume.

Key configuration settings in `oduflow.toml`:

```toml
[server]
bind = "0.0.0.0"
port = 8000

[team.1]
hostname = "localhost"
auth_token = "your-secret-token"   # MCP Bearer token
ui_password = "your-ui-password"   # Web UI login password
```

HTTP mode refuses empty MCP or dashboard credentials unless
`[server].allow_insecure_http = true` is set explicitly. Use that escape hatch
only behind another authenticating proxy.

See [Installation — Configuration Reference](installation.md#configuration-reference) for all options.

## Docker Compose

This example uses the default `[routing] mode = "port"`. The published port
serves the dashboard and MCP directly.

```yaml
services:
  oduflow:
    image: oduist/oduflow
    ports:
      - "8000:8000"
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock
      # Host directories, same path on both sides: the host daemon resolves
      # every mount Oduflow creates under them. Named volumes here break
      # oduflow-db, Traefik and every environment (see the rule above).
      - /srv/oduflow:/srv/oduflow
      - /etc/oduflow:/etc/oduflow
    restart: unless-stopped
    networks:
      - oduflow-net

networks:
  oduflow-net:
    name: oduflow-net
```

After `docker compose up -d`, Oduflow initializes shared infrastructure automatically.

### Traefik mode

Set `[routing] mode = "traefik"` and configure the team hostname as described
in [Traefik routing](traefik.md#setup). Use the same Compose file with the
`ports` section removed from the Oduflow service. Traefik publishes the
public entrypoints and reaches the Oduflow container by its Docker DNS name
on `oduflow-net`. Leave the service attached to this network.

A container started with `docker run` without `oduflow-net` is connected to
the network on startup. Before Oduflow writes the route, a fresh inspect must
show the container on that network's ID with a complete endpoint. Otherwise
startup fails and leaves the previous route file unchanged. Oduflow records a
connection it made itself in `<config-dir>/.oduflow-traefik-endpoint.json`,
but only when the network has both `oduflow.managed=true` and
`oduflow.system=true` labels. When `oduflow destroy` runs in that container,
for example through `docker exec`, it disconnects only that recorded endpoint
before it removes the network. Compose attachments and connections made by
hand stay in place.

The record names the network, container and endpoint IDs. Destroy releases
the endpoint only while all three still match. If the endpoint ID changes,
destroy leaves the container connected. This happens when the operator
disconnects and reconnects the container. Docker can also assign a new
endpoint ID when a bridge-attached container stops and starts. Destroy then
logs `the endpoint is not the one Oduflow created`, warns that it could not
remove `oduflow-net`, keeps the record and omits the network from its
`removed` list. Oduflow cannot tell these cases apart, and it never adopts an
endpoint it did not create.

To clean up deliberately after such a destroy:

1. Run `docker network inspect oduflow-net` and list every container that is
   still attached. Make sure no other Oduflow installation, Compose project
   or service of yours still uses the network.
2. Compare `docker inspect --format '{{json .NetworkSettings.Networks}}'
   <container>` with the record. Disconnect a container only after you
   confirm that it is a leftover Oduflow attachment: `docker network
   disconnect oduflow-net <container>`. Do not use `--force`.
3. Remove the network once nothing uses it: `docker network rm oduflow-net`.
   Then delete `<config-dir>/.oduflow-traefik-endpoint.json`.

Oduflow connects its own container only when it can identify it reliably. The
container ID that the runtime exposes in `/proc` is enough. A hostname is
accepted only when every condition holds:

- `$HOSTNAME` matches the process hostname.
- The container found by that name reports the same hostname.
- The most specific mount over both the data and the configuration directory
  is a host bind from the same path.
- No other running container mounts those directories.

Otherwise Oduflow logs a warning, connects nothing and routes through
`host.docker.internal`. Traefik then reaches Oduflow through the Docker
host. Make the backend port reachable at Docker's host-gateway address from
the `oduflow-net` bridge, and allow that path in the host firewall. A port
published on all addresses is also reachable from outside; see the note on
published ports and UFW below.

With host networking or a shared namespace configured through
`network_mode: service:<name>`, Traefik reaches the backend through
`host.docker.internal`. Make the backend port reachable through that host
address. In a shared namespace, port bindings belong to the service that
owns the namespace.

On an existing Compose installation, apply the edited file with
`docker compose up -d` to recreate the Oduflow container and remove the old
binding. For `docker run`, recreate the container with its original mounts
and restart policy, omitting `-p 8000:8000`. Docker handles published ports
before UFW's host INPUT rules, so an old publish on all addresses can still
make the backend reachable directly. See
[Docker packet filtering and UFW](https://docs.docker.com/engine/network/packet-filtering-firewalls/#docker-and-ufw).

### Credentials from environment variables

Team passwords and tokens, the `[admin]` password and the `[backup]` S3 keys
can be passed as environment variables instead of being stored in
`oduflow.toml`; a set variable wins over the file:

```yaml
services:
  oduflow:
    environment:
      ODUFLOW_TEAM_1_UI_PASSWORD: ${TEAM_1_UI_PASSWORD}
      ODUFLOW_TEAM_1_AUTH_TOKEN: ${TEAM_1_AUTH_TOKEN}
      ODUFLOW_ADMIN_PASSWORD: ${ADMIN_PASSWORD}
```

See [Credentials from environment variables](security.md#credentials-from-environment-variables)
for the full list of variables.

## Security Notes

- Mounting the Docker socket gives the container **full control** over the host Docker daemon. This is equivalent to root access on the host. Only run Oduflow in trusted environments.
- Set `auth_token` in `[team.*]` to protect the MCP endpoint.
- Set `ui_password` in `[team.*]` to protect the Web UI.

## Privileged Mode and fuse-overlayfs

Oduflow uses `fuse-overlayfs` for efficient filestore sharing when templates exceed `overlay_threshold_mb` (default: 50 MB). This requires the `/dev/fuse` device inside the container.

If your templates are small (under the threshold), Oduflow falls back to simple file copy and no special privileges are needed.

For large templates, run with the fuse device:

```bash
docker run -d \
  --name oduflow \
  --device /dev/fuse \
  --cap-add SYS_ADMIN \
  -p 8000:8000 \
  -v /var/run/docker.sock:/var/run/docker.sock \
  -v /srv/oduflow:/srv/oduflow \
  -v /etc/oduflow:/etc/oduflow \
  oduflow
```

Alternatively, set a high threshold in `oduflow.toml` to avoid overlayfs entirely:

```toml
[storage]
overlay_threshold_mb = 999999
```

## Scheduled template sync

System cron runs on the Docker host and invokes the worker via `docker exec`
in this existing container. Add a writable `/etc/cron.d:/etc/cron.d` mount and
set `[template_sync] cron_container = "oduflow"` to the actual container name.
See [the complete setup](templates.md#cron-when-oduflow-runs-in-docker), including
SSH source requirements. The Oduflow web process does not launch sync workers.

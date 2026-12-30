# Server Settings Console

The Server settings console is a browser editor for the whole of
`oduflow.toml`: every global section and every team. It is served at `/admin`
in HTTP mode, so after the first start you never have to SSH into the server
to change the configuration by hand.

It is a deployment-wide tool for whoever operates the server, not part of the
team dashboard. It has its own password, separate from every team login,
because it can read and change every team's tokens and passwords.

## Enable it

Fresh installs generate a console password on first start. Read it from the
config file:

```bash
sudo grep -A1 '^\[admin\]' /etc/oduflow/oduflow.toml
```

On an existing install, enable the console once from the server shell, then
restart Oduflow:

```bash
oduflow admin enable          # prints the generated password once
sudo systemctl restart oduflow
```

If the password comes from the `ODUFLOW_ADMIN_PASSWORD` environment variable
instead (at least 12 characters), `oduflow admin` refuses to run; set, change or
unset the variable and restart. See
[Credentials from environment variables](security.md#credentials-from-environment-variables).

Open `/admin` on any hostname the server answers on, for example
`https://dev.example.com/admin` (Traefik) or `http://server:8000/admin`
(port mode). While `[admin] password` is empty the console does not exist:
every `/admin` path answers 404.

For authenticator-app 2FA, run `oduflow ui-2fa setup --admin` on the server
(see [CLI Reference](cli.md#server-settings-console)).

## What you can edit

| Section | What it covers |
|---|---|
| Server | Listener, local-path mounts, insecure-HTTP switch, tracing, telemetry |
| Routing | Port or Traefik mode, TLS, ACME e-mail, public URL scheme |
| Tunnels | [Public Odoo links](tunnels.md): select Cloudflare Quick Tunnel, managed Cloudflare Tunnel, or ngrok; configure credentials and domains |
| Extra routes | `[route.*]` Traefik routes to services Oduflow does not manage |
| Teams | Add and remove teams; per team: hostname, base domain, credentials, port range, slots, quotas, coding agent and its environment, image registry |
| Lifecycle | Auto-stop, auto-delete, deleted-production purge |
| Coding agent | Agent image and model overrides |
| Production | Production hosting, workers cap, WAL safety thresholds |
| Backups | S3 backups: enable, credentials, schedule, retention |
| Cluster DR | Cluster WAL archiving status and control, base-backup inventory, whole-cluster PITR |
| Storage, Database | Shown read-only (see below) |
| Console access | The console's own password |
| Raw TOML | The whole file, for anything the forms do not cover |
| History | Every save, with a diff and one-click revert |

Every field shows its TOML key, the default that applies when the key is
absent, and a badge saying when a change takes effect. Clearing a field
removes the key from the file, so the default applies again. The file keeps
your comments and layout: a key that the bundled template documents as a
commented-out line is uncommented in place.

## When a change takes effect

| Badge | Meaning |
|---|---|
| **Live** | Applied the moment you save — slots, quotas, lifecycle hours, team dashboard passwords, WAL thresholds, backup schedule and more |
| **Restart** | Saved now, used after Oduflow restarts — auth tokens, new teams, hostnames, ports, agent settings, production and backup enablement, extra routes |
| **Recreate** | Restart Oduflow, then recreate affected containers for routing, TLS or log changes. New log limits recreate team agents on startup, interrupting chat and CLI sessions. Environments, productions, services, both PostgreSQL containers and Traefik keep their previous limits until recreated. |
| **Read-only** | Changing the file alone would break the deployment — the PostgreSQL user, password and image, and the data directory |

The console applies live changes on its own and keeps everything else out of
the running process until a restart, so the server never runs half on the old
configuration and half on the new one. When saved changes are waiting, a
banner lists them with a **Restart server** button. The restart stops the
server gracefully and starts it again with the same command line;
environments, services and productions keep running. The console refuses to
restart while an operation (a deploy, an environment build) holds a lock.

Read-only keys need work outside Oduflow first, for example `ALTER ROLE` for
the database password or moving the data directory. Do that, then change the
key in **Raw TOML**.

## Applying Docker log limits

Changing either limit under **Storage** overrides the Docker daemon's
`max-size` and `max-file` for newly created containers. Export any logs you
need to retain and finish active agent sessions before restarting Oduflow.
Use `update_environment`, `reconfigure_production` with `recreate=true`, and
`update_service` for the application containers. Service updates also check
for a newer image. Inspect service mounts first. When logging is the only
change, Oduflow skips replacement and warns if the service has anonymous
volumes. A new image or other configuration changes can still cause those
volumes to be deleted. Back up the data and migrate it to configured
volumes before running the update.

A change to log limits alone leaves **Traefik and both PostgreSQL containers**
in place. To apply the limits to them, schedule downtime and handle one
container at a time.

1. Verify backups, pause writes and scheduled jobs, and check that no
   migration, restore or WAL protection is active. Record the current image
   and mounts with `docker inspect`. Confirm that PostgreSQL uses the expected
   named data volume (`oduflow-db-data` or `oduflow-prod-db-data`) and that
   the same PostgreSQL major version and host paths will be used. Only proceed
   with the production database if production hosting is enabled and there is
   a registered production. For Traefik, verify HTTP startup in Traefik mode,
   the dynamic configuration directory and any `oduflow-traefik-acme` volume.
   Stop here if the data location is uncertain.
2. Stop the Oduflow server and clients of the affected database. Gracefully
   stop the selected container (`oduflow-db`, `oduflow-prod-db` or
   `oduflow-traefik`) and confirm clean shutdown. Remove only that stopped
   container with `docker rm <container>`. Preserve all volumes and host
   directories. Avoid `-v`, pruning and system destruction.
3. Start Oduflow with the same configuration so startup recreates the
   missing container. Verify the reattached mounts, database readiness, routing and
   `docker inspect --format '{{json .HostConfig.LogConfig}}' <container>`
   before resuming clients and writes.

## Saving safely

1. Edits collect in a draft. **Review & save** shows each change, when it
   takes effect, and the file diff with secrets masked.
2. The candidate file is validated with the same parser and checks the server
   runs at startup, including the HTTP authentication rules. A configuration
   the next start would refuse cannot be saved.
3. The file is replaced atomically, with its owner and owner-only mode kept.
   If it changed since you opened it, by a hand edit or another admin, the
   save is refused and you reload instead of overwriting.
4. The previous and new versions go to `.oduflow-history/` next to the config
   (owner-only, last 50 saves). **History** shows each save's diff, and
   **Revert** restores the file as it was before that save, through the same
   review.

If the file on disk is invalid (for example after a broken hand edit), the
console says so and opens **Raw TOML** so you can fix it. The running server
keeps its last good configuration in the meantime.

## Teams

**Add team** suggests the next team ID and the next free 100-port block, and
generates a dashboard password and an MCP token. Copy them before saving. The
new team becomes reachable after a restart.

**Remove team** removes the `[team.<id>]` section only. The team's data
directory, databases and running containers are not deleted; clean them up
separately.

## Secrets

Secrets (passwords, tokens, S3 keys, registry tokens, agent environment
values) never reach the browser until you press **Reveal** on one field, and
each reveal is logged with the client address. Leave a secret field empty to
keep the stored value, or press **Generate** for a new random one. Diffs and
history show `********` instead of values, plus `(changed)` where a secret
changed.

A secret set by an [environment variable](security.md#credentials-from-environment-variables)
overrides the file. The console shows such a key as read-only with an **Env**
badge and the variable's name; it refuses to change or reveal the file value,
which stays unused while the variable is set. Change or unset the variable and
restart instead. The variable's value never reaches the console, and the state
API (`env_overrides`) only names the variable.

## Cluster disaster recovery

The **Cluster DR** section operates on the shared production PostgreSQL
cluster — every team's productions at once — which is why it lives here and
not on any team dashboard or MCP surface:

- **WAL archiving**: the cached monitor state (queue, disk reserve,
  disk-protection latch, local archive setup) with the cluster-wide actions
  `pause` / `resume` / `retry`, and `recover` / `release` while disk
  protection is latched. Every action asks you to type `ALL-PRODUCTIONS`.
- **Cluster restore (PITR)**: the base-backup inventory from S3 and a restore
  form (optional target time). The restore stops every production, rewrites
  the cluster from WAL-G, and restarts the productions it stopped; it asks you
  to type `RESTORE-CLUSTER`. The previous data directory is displaced inside
  the Docker volume, not destroyed.

The same actions exist on the owner CLI (`oduflow wal`,
`oduflow restore-cluster`) for headless servers and for resurrecting a cluster
on a fresh install — see [CLI](cli.md#cluster-disaster-recovery) and
[Production Hosting](production.md#backups).

## Security model

- Separate credential: `[admin] password` must differ from every team
  `ui_password`, `auth_token` and `production_token`. The console accepts a
  new password only if it has at least 12 characters.
- Separate session: a signed cookie with its own salt, valid for 12 hours,
  `HttpOnly`, `SameSite=Strict`. Changing the console password or its 2FA
  signs every console session out.
- Team sessions never reach `/admin`, and a console session does not open the
  team dashboard.
- State-changing requests from another origin are rejected, and failed
  sign-ins are rate-limited per client address.
- Saves, reveals, sign-ins and restarts are written to the server log without
  values.
- The console does not exist for MCP clients. Agents cannot change the server
  configuration.

To turn the console off, run `oduflow admin disable` on the server and
restart. If the password comes from `ODUFLOW_ADMIN_PASSWORD`, unset the
variable instead (and clear `[admin] password` in the file, if set).

## REST API

The console page uses a small JSON API under `/admin/api/`. It needs the
console session cookie; every POST must be same-origin.

| Method | Path | Purpose |
|---|---|---|
| GET | `/admin/api/state` | Schema, current values with secrets masked, revision, pending changes, keys overridden by environment variables (`env_overrides`, names only) |
| POST | `/admin/api/preview` | Validate a candidate and return changes, apply classes and the masked diff |
| POST | `/admin/api/apply` | Save a candidate if `revision` still matches; apply live values |
| POST | `/admin/api/reload` | Apply live values from the file on disk (after a hand edit) |
| POST | `/admin/api/reveal` | Return one secret value |
| GET | `/admin/api/raw` | The whole file and its revision |
| GET | `/admin/api/history` | Saved versions, newest first |
| GET | `/admin/api/history/{id}` | One save's masked diff |
| GET | `/admin/api/wal` | Cluster WAL monitor state plus the WAL-G base-backup inventory |
| POST | `/admin/api/wal/control` | Body `{"action": "pause\|resume\|retry\|recover\|release", "confirm": "ALL-PRODUCTIONS"}` — cluster-wide WAL action under the system lock |
| POST | `/admin/api/pitr` | Body `{"target_time": "...", "confirm": "RESTORE-CLUSTER"}` — whole-cluster PITR under the system lock |
| POST | `/admin/api/restart` | Restart Oduflow (refused while operations hold locks) |

`preview` and `apply` take one candidate: `{"changes": [{"path": [...],
"value": ...} | {"path": [...], "unset": true}], "revision": "..."}`, or
`{"raw": "<whole file>", "revision": "..."}`, or `{"restore": "<history id>",
"revision": "..."}`.

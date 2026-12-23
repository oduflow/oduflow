# Environment Management

![Environments Dashboard](img/envs.png)

To let a client open Odoo running on your laptop, use
[Public Odoo links](tunnels.md): choose a tunnel provider in Server settings,
then **More → Access → Publish Odoo** on the environment card.

## Creating Environments

```bash
# Create with a named template (env_name, template_name, repo_url, odoo_image)
oduflow call create_environment feature-login "" myproject https://github.com/owner/repo.git odoo:19.0

# Create without a template (fresh Odoo with -i base)
oduflow call create_environment feature-login "" none https://github.com/owner/repo.git odoo:19.0

# Create with JSON arguments (more explicit)
oduflow call create_environment '{"branch":"feature-login","template_name":"myproject","repo_url":"https://github.com/owner/repo.git","odoo_image":"odoo:19.0"}'

# Override the Traefik hostname prefix (dev.example.com -> qa.example.com)
oduflow call create_environment '{"branch":"feature-login","hostname":"qa","template_name":"myproject"}'

# Inject container environment variables (comma-separated KEY=VALUE)
oduflow call create_environment '{"branch":"feature-login","template_name":"myproject","env_vars":"WORKERS=2,LIMIT_TIME_CPU=600"}'
```

`env_vars` are added on top of the database connection variables (`HOST`/`USER`/`PASSWORD`). They are stored on the container and can later be replaced with [`update_environment`](#lifecycle-management).

Creating an environment that already exists is not an error over MCP: the call
returns that environment's URL and details right away, starts it when it was
stopped, and provisions nothing. So an agent can call `create_environment`
first, with no `list_environments` lookup before it. The one refusal is a
**branch mismatch** — an existing environment tracking another branch is left
alone, because its database and URL are in use; move it deliberately with
[`switch_branch`](#reusing-an-environment-for-the-next-branch), pick another
`env_name`, or delete it. The dashboard and the REST API keep the strict
behaviour and report the conflict instead.

`environment_slots = N` caps concurrent environments without changing their
public names. The default Traefik strategy is
`environment_hostname_mode = "branch"`, so `feature-login` remains available at
`feature-login.dev.example.com` and continues to work with
`*.dev.example.com` DNS or wildcard certificates.

Set `environment_hostname_mode = "slots"` explicitly when Let's Encrypt
certificate reuse is more important than descriptive URLs. For
`hostname = "dev.example.com"`, that mode allocates `dev1.example.com` through
`devN.example.com`; assignments survive stops and updates and return to the
pool on deletion. Pass `hostname="qa"` to request `qa.example.com` in either
mode. A bare team domain has no prefix to replace, so with
`hostname = "example.com"` the same call gives `qa.example.com` (the Public
Suffix List decides what is bare, so `example.co.uk` is also kept whole).
Explicit hostnames still consume environment capacity.

When creating an environment, Oduflow:

1. **Clones the repository** — shallow clone (`--depth 1`) for speed
2. **Creates the database** — `CREATE DATABASE ... TEMPLATE oduflow_template_{team_id}_{name}` for instant copy, or empty DB when `template=none`
3. **Mounts the filestore overlay** — fuse-overlayfs with the template as lower layer
4. **Detects UID/GID** — runs `id` in the Odoo image to set correct file ownership
5. **Installs dependencies** — auto-installs from `.oduflow/apt_packages.txt` and `.oduflow/requirements.txt` (the latter falls back to the repo root) if present
6. **Configures Odoo** — uses repo's `.oduflow/odoo.conf` if available, otherwise the default template; if the repo keeps its modules in a top-level `addons/` directory, `addons_path` points there automatically
7. **Starts the container** — with `--dev=xml` for hot-reloading XML/QWeb changes
8. **Initializes base** — when `template=none`, runs `odoo -i base --stop-after-init` in a short-lived container *before* step 7, with the same generated `odoo.conf`, so options that only matter when a database is created — demo data (`without_demo`, or `with_demo` on Odoo 19+) — follow the repo's `.oduflow/odoo.conf`. The default template sets `without_demo = True`

### Starting a New Branch

The branch must exist on the remote: Oduflow clones only what origin has, so
push it first (`git push -u origin <branch>`). Over MCP, `create_environment`
always works this way.

The dashboard's **Create Environment** dialog can start the branch for you.
Fill in **Base branch**: when the branch name does not exist on origin yet,
Oduflow clones the base branch, creates the new branch from its tip and pushes
it to origin before building the environment, so `pull_and_apply`,
`switch_branch` and the coding agent's checkout all find it there. The push
uses the team's git credential, which therefore needs write access (an SSH
deploy key needs *Allow write access*). When the branch already exists, the
base branch is ignored.

The dialog pre-fills the base branch with the template's source branch (the
code its database snapshot was taken from) or, when creating from a
production, with the production's branch. Leave it empty to require an
existing branch. A pushed branch stays on origin even if a later provisioning
step fails; a retry then simply clones it.

### Creating an Environment from Production

`from_production` builds a development environment out of a [production](production.md)'s real data — database, filestore, and the production's code origin (repo, image, extra addons):

```bash
oduflow call create_environment '{"branch":"bugfix-invoice","from_production":"erp"}'
```

It is mutually exclusive with `template_name` and `local_path`: the production supplies all of them.

In the dashboard, **Create environment** in a production card's menu opens the
same dialog with the production's repository, Odoo image, git credential and
extra addons filled in (all editable) and the base branch set to the
production's branch. When the server accepts the copy, the dialog closes and
the dashboard shows the current step and elapsed time. Reloading the same
browser tab resumes the status check without starting a second copy. On
success the dashboard focuses the new environment card, or offers **Open
environment** if you have switched views. If the server restarts or the
status expires, check the environment list before trying again.

The copy always goes through **one managed template per production**, named `prod-<name>`. It is published on the first call and **reused** by every later one, so a second environment from the same production is an instant `CREATE DATABASE ... TEMPLATE` clone plus an overlay mount — the production is dumped once, not once per environment. The result line tells you which of the two happened, including the snapshot's age when the template was reused.

Refresh the copy when it gets stale — the next `from_production` call then reuses the fresh snapshot:

```bash
oduflow call save_production_as_template '{"prod_name":"erp","template_name":"prod-erp","overwrite":true}'
```

The environment is [sanitized](#database-sanitization) on creation like any other template-based environment (`sanitize=false` to skip it — with real production data, do so deliberately). The `prod-<name>` template itself holds **unsanitized** production data; see [Create a Template from Production](templates.md#create-a-template-from-production).

An administrator can disable production→dev copies over MCP per production; publishing a new copy then refuses, while an already published `prod-<name>` template stays usable with `sanitize=true` only. See [Copying production data to dev](production.md#copying-production-data-to-dev).

### Private repository authentication

For private repos, store an access token first:

```bash
oduflow call setup_repo_auth '{"repo_url": "https://github.com/owner/private-repo.git", "token": "ghp_..."}'
```

The command checks repository access and stores the token for the team.
A public repository can allow anonymous access, so the token status stays
`unverified`. To [verify the token with the provider](security.md#managing-credentials-via-mcp),
pass `host` without `repo_url`. Use the plain URL with `create_environment`.
The legacy inline form
`oduflow call setup_repo_auth https://user:PAT@github.com/owner/private-repo.git`
still works.

#### SSH deploy key

Alternatively, use SSH instead of a token. Oduflow keeps one SSH deploy key
per team (an ed25519 keypair generated automatically at server start; the
dashboard, API and MCP tools expose only the public key). Copy the public key from the
dashboard's **Credentials** tab (SSH deploy key section) — or fetch it with
`oduflow call get_ssh_public_key` — and register it with your git hosting as
a repository **deploy key** (read access is enough) or on a machine-user
account. After that, SSH repository URLs work everywhere a repository URL is
accepted:

```bash
oduflow call create_environment '{"branch": "feature-x", "repo_url": "git@github.com:owner/private-repo.git"}'
```

Note: GitHub allows a given deploy key on **one** repository only; to reach
several repositories with the same key, attach it to a machine-user account
instead. Regenerating the key (dashboard, *Regenerate*) invalidates the old
one everywhere it was registered.

### Auto-dependency installation

Place these files in your repository for automatic installation during environment creation:

**`.oduflow/requirements.txt`** — Python packages installed via pip. Oduflow looks in
`.oduflow/` first and falls back to a `requirements.txt` in the repository root (for
compatibility with conventions used elsewhere, e.g. odoo.sh):

```
phonenumbers==8.13.0
python-barcode==0.15.1
xlsxwriter>=3.0
```

**`.oduflow/apt_packages.txt`** — System packages installed via apt. This is an
Oduflow-specific convention and is read **only** from `.oduflow/` (no repo-root fallback):

```
# Dependencies for wkhtmltopdf
libfontconfig1
libxrender1
xfonts-75dpi
```

Both files are also read from every mounted [extra addons](extra-addons.md)
repository, with the same lookup rules — declare an extra module's
dependencies in its own repo and they are installed alongside the main
repo's. A change to any of these files (main repo or extra repo) picked up
by `pull_and_apply` / `update_production` reinstalls the dependencies and
restarts the container.

## Database Sanitization

When an environment is created from a template, Oduflow **automatically sanitizes** the database to prevent the test instance from sending real emails or polling mailboxes. This is enabled by default (`sanitize=True`).

For Odoo versions that provide it, Oduflow first runs Odoo's native `odoo neutralize` command inside the serving container, after any auto-installed modules are present. Odoo 15 and earlier do not include this command, so Oduflow detects the version from both official and custom Docker image references, skips the native step there, and continues with the custom scripts below.

Custom sanitization then uses a **two-tier** approach:

1. **Team-level scripts** from `{team_data_dir}/odoo_sanitize/` — managed by the administrator, shared across all environments in the team
2. **Per-project scripts** from `.oduflow/odoo_sanitize/` in the repository root — managed by the developer, specific to the project

Both folders support `.sql` and `.py` files, executed in alphabetical order (first all `.sql`, then all `.py`). Team-level scripts run first, then per-project scripts. In both folders, scripts placed directly in the folder run for **every** environment; scripts an environment alone should run go into an [environment-named subfolder](#environment-scoped-scripts).

### Team-level sanitization

On startup, the folder `{team_data_dir}/odoo_sanitize/` is created and seeded with an example script, **`01_disable_mail.sql`**. All of its statements are commented out, so it runs without changing anything. On Odoo 16+, the native neutralization already deactivates outgoing and incoming mail servers. The example shows the format:

```sql
-- Examples:
-- UPDATE ir_mail_server SET active = false WHERE active = true;
-- UPDATE fetchmail_server SET active = false WHERE active = true;
```

Each `.sql` file runs as one transaction. If any statement fails, for example on a table whose module is not installed (`fetchmail_server` is absent until `mail` is installed), the whole file is rolled back.

The team administrator can add, modify, or remove scripts in this folder to control sanitization for all environments in the team.

!!! tip
    To disable additional cron jobs team-wide, create `{team_data_dir}/odoo_sanitize/02_disable_crons.sql`:
    ```sql
    UPDATE ir_cron SET active = false;
    ```

### Per-project sanitization

You can add project-specific sanitization under `.oduflow/odoo_sanitize/` in your repository root:

| File type | Execution method |
|-----------|-----------------|
| `*.sql`   | Executed directly against the environment database via `psql` |
| `*.py`    | Executed inside the Odoo container via `python3 -c` |

**Example SQL script** (`.oduflow/odoo_sanitize/01_clean_partners.sql`):

```sql
UPDATE res_partner SET email = 'test@example.com' WHERE email IS NOT NULL;
```

**Example Python script** (`.oduflow/odoo_sanitize/02_reset_passwords.py`):

```python
import os, psycopg2
conn = psycopg2.connect(
    host=os.environ["DB_HOST"],
    dbname=os.environ["ODOO_DB"],
    user=os.environ["DB_USER"],
    password=os.environ["DB_PASSWORD"],
)
with conn.cursor() as cr:
    cr.execute("UPDATE res_partner SET email = 'test@example.com' WHERE email IS NOT NULL")
    conn.commit()
conn.close()
```

Python scripts receive the following environment variables: `ODOO_DB`, `DB_HOST`, `DB_USER`, `DB_PASSWORD`.

### Environment-scoped scripts

Scripts directly in `odoo_sanitize/` run for every environment. To run extra scripts for one environment only, put them in a subfolder named **exactly** after the environment — the environment name, not the git branch (an environment can run any branch). This works in both the team-level and the per-project folder:

```
.oduflow/odoo_sanitize/
├── 10_anonymize.sql          # every environment
├── _steps/                   # shared assets — never executed directly
│   └── rescale_amounts.sql
├── staging/                  # only the environment named "staging"
│   ├── 10_rescale.sql -> ../_steps/rescale_amounts.sql
│   └── 20_demo_users.sql
└── jacob/                    # only the environment named "jacob"
    └── 10_rescale.sql -> ../_steps/rescale_amounts.sql
```

Rules:

- The matching subfolder's scripts run **after** the top-level scripts of its tier, with the same ordering inside it (all `.sql` alphabetically, then all `.py`). Use numeric prefixes like `10_`, `20_` to order scripts.
- Matching is an exact name comparison — no wildcards or globs. A `/` in the environment name folds to `-` in the folder name (environment `feature/x` → folder `feature-x/`), the same folding used for the environment's database and container names.
- Subfolders whose name starts with `_` or `.` are never executed; use them for shared assets (such as `_steps/` above) that environment folders symlink to. A symlinked script executes its resolved content, while the symlink's own filename decides ordering and appears in the logs.
- Any other subfolder — i.e. another environment's folder — is ignored.

The provisioning log records which subfolder matched the environment and each script executed.

### Disabling sanitization

Pass `sanitize=false` when creating an environment to skip all sanitization (both team-level and per-project):

```bash
oduflow call create_environment '{"branch":"my-branch","template_name":"mytemplate","repo_url":"https://...","odoo_image":"odoo:19.0","sanitize":false}'
```

!!! note
    Sanitization only runs when creating from a template. Environments created without a template (`template=none`) are not sanitized since they start with a clean database.

## Lifecycle Management

```bash
# List all environments with status, URL, image, and repo info
oduflow call list_environments

# Check detailed environment info (DB, URL, repo, image, CPU/RAM stats)
oduflow call get_environment_info feature-login

# Stop an environment (preserves data)
oduflow call stop_environment feature-login

# Start a stopped environment
oduflow call start_environment feature-login

# Restart the Odoo container
oduflow call restart_environment feature-login

# Re-create the container (keeps database and filestore)
oduflow call update_environment feature-login

# Switch image and/or replace env vars (keeps database and filestore)
oduflow call update_environment feature-login "WORKERS=4,LIMIT_TIME_CPU=900" odoo:19.0

# Rename it (keeps database, filestore and a pooled or explicit hostname)
oduflow call update_environment '{"env_name": "feature-login", "new_name": "login"}'

# Change the public Traefik hostname
oduflow call update_environment '{"env_name": "feature-login", "hostname": "qa"}'

# Tear down everything (container, database, filestore, workspace)
oduflow call delete_environment feature-login

# Tear down and also delete the git branch on origin (opt-in; skipped with a
# warning if another environment uses the branch or it is not merged)
oduflow call delete_environment '{"env_name": "feature-login", "delete_branch": true}'
```

With `delete_branch` (the dashboard's **Also delete git branch** checkbox) the
branch is removed from origin only when nothing is lost with it: its tip must
be contained in origin's default branch or in the base branch named when the
environment was created — so a feature branch started from `17.0` and merged
back into `17.0` qualifies even when the default branch is `main`. A squash- or
rebase-merge leaves the branch's own commits outside the target, so such a
branch is reported as not merged and has to be deleted by hand. The check
fetches a bounded slice of history (the most recent 1000 commits at most); a
merge older than that is likewise reported instead of deleted. The delete is
pinned to the exact commit that was checked (`--force-with-lease`), so if
someone pushes to the branch in the meantime origin refuses it and the branch
is kept with a warning. Whatever the
outcome, the environment itself is torn down, and the branch is only touched
after its container and database are gone.

The `hostname` parameter of `update_environment` accepts the same short hostname
as `create_environment`: for team `dev.example.com`, `qa` routes to
`qa.example.com`. It requires Traefik mode. Empty or omitted values keep the
current hostname policy. Conflicting addresses are rejected before stopping the
container. The database and filestore are preserved. You can also edit Hostname
in the dashboard's **Update environment** dialog; leaving the field unchanged
preserves the current policy, including name-derived routing during a rename.

### Reusing an Environment for the Next Branch

An environment is not tied for life to the branch it was created from. When a
branch is finished — PR merged, worktree gone — point the same environment at the
next branch instead of deleting it and provisioning a new one.

This is the answer to a **full slot pool**, not the default way to start a task.
While the team still has free `environment_slots`, create a new environment; it
costs a clone and a template copy and keeps the branches independent. Reuse when
`create_environment` reports "No free environment slots", or when that specific
database and URL are worth carrying over:

```bash
# Same environment, next branch. The branch must already exist on origin.
oduflow call switch_branch '{"env_name": "dev1", "branch": "feature/next-task"}'
```

Everything except the code stays: the environment name, its database and
filestore, its hostname and URL, its ports, its database credentials and its
scoped MCP endpoint and token. This matters twice over — provisioning is skipped
(no fresh clone, no template database copy), and the MCP client you already
pointed at `/mcp/dev1` keeps working, because the address never changed.

`list_environments` prints the evidence needed to choose a reusable slot:
current git branch, creation and last-activity timestamps, stopped time and
source, protection, Stack ownership and the operator note. Prefer an exact
branch match. Otherwise do not switch a running, protected, Stack-managed or
noted-as-reserved environment. If repository policy permits reclaiming idle
slots, rank the remaining stopped candidates by oldest activity; `unknown` is
not proof that a legacy slot is abandoned. GitHub returning no PR for a branch
is also inconclusive — confirm completion from a merged PR/branch or an explicit
operator instruction, and create a new environment when ownership is unclear.

#### Renaming While Switching

The environment name is a slot label, not a description of what the slot
currently serves — but a name left over from a finished branch can get
confusing. Pass `new_name` to relabel the slot in the same operation:

```bash
oduflow call switch_branch '{"env_name": "dev1", "branch": "feature/next-task", "new_name": "next-task"}'
```

(To rename without moving to another branch, pass `new_name` to
`update_environment` — see [Renaming an Environment](#renaming-an-environment).)

The database, filestore, ports, credentials and the environment's URL all move
with it, so the browser tab you have open keeps working. Two things to know:

- **The scoped MCP endpoint moves too**, from `/mcp/dev1` to `/mcp/next-task`
  (the token itself is unchanged). Re-point any MCP client configured against
  the old path.
- **Environments using branch-derived hostnames** get a new URL because the
  hostname follows the environment name. Pooled and explicit hostnames remain
  stable across the rename.

The name must be free: a rename onto a name that already has an environment,
workspace directory or database is refused before anything is touched.
Environments managed by a [Stack](stacks.md) are refused as well — there the
name comes from the stack definition.

After the switch, Oduflow diffs the two branch tips and applies the same logic
as [Smart Pull](#smart-pull-intelligent-change-detection). Pass
`install` / `upgrade` / `restart` when you know what changed, or leave them empty
to let Oduflow classify the difference:

```bash
oduflow call switch_branch '{"env_name": "dev1", "branch": "feature/next-task", "upgrade": "sale_custom"}'
```

Since the database is kept, it can outlive the code that created it.
`switch_branch` deliberately does not inspect installed module state before it
moves the branch. It applies the requested action and returns any real failure
from install, upgrade or restart; incompatibilities that only surface at runtime
remain visible in the normal Odoo logs. `strict: true` still refuses an explicit
action that looks incomplete for the detected file changes.

Two limits are worth knowing:

- **The branch must be pushed.** Oduflow switches its own managed clone, which
  can only fetch from origin. A branch that exists only on your machine fails
  with a "push it first" message and changes nothing.
- **Live-mounted environments are rejected.** With `local_path` the checkout is
  yours, not Oduflow's; switch the branch there and call `pull_and_apply`.

On the dashboard the branch chip (`⎇ branch`) on each environment card is also
the control: click it to switch. Extra addon repositories can move along with
the main repo by passing `extra_addons` (`"enterprise:19.0"`).

Reuse and recreate answer different questions: switch the branch when the
database is still a reasonable starting point, and **Recreate** (below) when you
want it replaced from the template.

### Renaming an Environment

A name that no longer describes what the slot holds does not have to be lived
with, and it does not need a branch switch to fix. `update_environment` takes a
`new_name`:

```bash
oduflow call update_environment '{"env_name": "dev1", "new_name": "next-task"}'
```

The container is re-created either way — it carries the environment name in its
own name, its labels and its bind mounts — so the rename rides on that same
recreate, and it can be combined with an image or env-var change in one call. On
the dashboard the **Update environment** dialog has an *Environment name* field
that does the same thing.

What moves with the name: the database, the filestore, the workspace directory,
the allocated port, the environment's PostgreSQL credentials, its activity clock
and Agent Chat history, and the coding agent's checkout (uncommitted work
included — the checkout is moved, never re-cloned). The URL is kept for pooled
and explicit hostnames.

Two things to know — the same two as for a
[rename while switching](#renaming-while-switching):

- **The scoped MCP endpoint moves**, from `/mcp/dev1` to `/mcp/next-task` (the
  token itself is unchanged). Re-point any MCP client configured against the old
  path.
- **Environments using branch-derived hostnames** get a new URL, because the
  hostname follows the environment name. Pooled and explicit hostnames stay.

The target name must be free and Oduflow's to set: a rename onto a name that
already has an environment, workspace directory or database is refused before
anything is touched. So is a rename of a production environment (its name is
recorded in `productions.json`) or of an environment managed by a
[Stack](stacks.md) (there the name comes from the stack definition).

### Recreating Environments

The **Recreate** action (available via the Web Dashboard, the REST API and the `recreate_environment` MCP tool) deletes an environment and immediately creates a fresh one using the same parameters (repo URL, Odoo image, template, extra addons). This is useful when you want a clean slate without manually re-entering all environment settings.

```bash
# Via REST API
curl -X POST http://localhost:8000/api/environments/feature-login/recreate
```

Recreate reads the original configuration from the container's Docker labels, so all parameters (repo URL, image, template, extra addons, git user) are preserved automatically.

Recreate also preserves the environment's **identity**, which a manual delete +
create does not: the [share link](security.md#shared-single-environment-dashboard-envname)
already handed to a client keeps opening
the scoped dashboard, and the scoped `/mcp/<env>` endpoint keeps the same
Secret Key, so configured MCP clients reconnect without changes. Agents should
therefore prefer `recreate_environment` over `delete_environment` +
`create_environment` whenever the environment is being replaced rather than
retired.

### Automatic Stop and Cleanup

Environments accumulate: agents create them faster than anyone cleans up. A
background sweep inside the Oduflow server keeps the fleet tidy:

- **Auto-stop** — a running environment with no *work* for `auto_stop_hours`
  (default **48**, overridable per team) is stopped. Work means any env-scoped MCP tool call
  (`pull_and_apply`, module installs, tests, logs, shell, queries, ...) or a
  lifecycle action in the Web Dashboard. Listing environments and dashboard
  polling do **not** count.
- **Auto-delete** — a stopped environment that nobody started for
  `auto_delete_hours` (default **72**) after it stopped is deleted entirely
  (container, database, filestore, workspace). Manual stops count too: a
  stopped environment is on the deletion clock.

**Keeping an environment alive.** Environments protected through
the dashboard’s Protect action are exempt from both auto-stop and
auto-delete — protect anything you hand to customers for testing. Keeping an
environment running (any activity resets the idle clock) also keeps it safe
from deletion, since only stopped environments are ever deleted.

**Waking up.** Container-level tools start a stopped environment
automatically and prepend a short note to the response
(`Note: environment was stopped; started it ...`): `pull_and_apply`, module
installs/upgrades, `run_odoo_tests`, `run_odoo_shell`, `run_odoo_command`,
`run_db_query` (its `psql` runs in the environment's Odoo container, see
[Direct SQL](#direct-sql)), the ORM tools (`odoo_search_read`, `odoo_create`,
`odoo_write`, `odoo_unlink`, `odoo_call`, `odoo_schema`), file tools
(`read/write/search_in_odoo`), `http_request_to_odoo` and
`reset_admin_password`. Read-only and diagnostic tools never wake an
environment: `list_installed_modules` asks the shared PostgreSQL directly,
and `get_environment_logs` reads logs of stopped containers — useful when
diagnosing why something died.

The dashboard shows each environment's last activity (`Active: 2h ago`) and,
for stopped ones, when and how it stopped (`Stopped: 1d ago (auto)`). Every
auto-stop/auto-delete is logged by the server
(`Auto-stopped environment 'x' of team 1 (idle longer than 48h)` — the hours
are the threshold actually applied to that team).

Configure (or disable with `0`) in `oduflow.toml`:

```toml
[lifecycle]
auto_stop_hours = 48    # stop after N hours without work; 0 disables
auto_delete_hours = 0   # delete N hours after stop; 0 disables (opt-in; DESTRUCTIVE)
prod_purge_hours = 0    # purge leftovers of deleted productions after N hours; 0 disables
```

**Per-team auto-stop.** A team whose environments must stay up longer (for
example, a test environment a customer uses only now and then) can override
the idle threshold in its own `[team.X]` section; teams without it use the
global `[lifecycle]` value, and `0` disables auto-stop for that team only:

```toml
[team.avengers]
auto_stop_hours = 168   # one week without work; 0 = never auto-stop this team
```

The same key is editable in the Server settings console (`/admin`, team
section); leaving it empty falls back to the global value. Auto-delete and
production purge stay global. Protecting an environment is still the way to
exempt a single environment while the rest of the team keeps its threshold.

After editing `oduflow.toml` by hand, refresh `/admin` and click **Apply now**
when offered, or restart Oduflow. Saving through the console applies
changes marked **Live** as part of the save when they are valid with the
running configuration.

The reaper uses applied thresholds on its next sweep. The thread starts
when Oduflow starts with a positive effective auto-stop threshold for any
team, a positive global `auto_delete_hours`, or a positive global
`prod_purge_hours`. If all three policies were inactive at startup,
restart Oduflow after enabling one.

`prod_purge_hours` concerns [productions](production.md#deleting-a-production),
not dev environments: it reclaims the database and files that
`delete_production` keeps on disk.

## Viewing Logs

```bash
# Last 100 lines (default)
oduflow call get_environment_logs feature-login

# Last 500 lines
oduflow call get_environment_logs feature-login 500
```

## Installing and Upgrading Modules

```bash
# Install modules (odoo -i)
oduflow call install_odoo_modules feature-login sale,crm,website

# Upgrade modules (odoo -u)
oduflow call upgrade_odoo_modules feature-login sale,crm

# Upgrade every installed module (odoo -u all)
oduflow call upgrade_odoo_modules feature-login all
```

## Running Tests

```bash
oduflow call run_odoo_tests feature-login sale,crm
```

For agent loops, pass `summary_only=true` to keep the complete Odoo log out of
the MCP response:

```bash
oduflow call run_odoo_tests '{"env_name":"feature-login","modules":"sale,crm","summary_only":true}'
```

The response is one `N failed, M error(s) of K tests` line plus an `output_id`.
The full log remains server-side and can be inspected with `read_output` only
when the summary reports a failure or Odoo aborts before producing a test count.

This runs `odoo --test-enable --stop-after-init --workers 0 --http-port 8089 --gevent-port 8090 -u
<modules>` inside the container. The module must already be installed — tests run via an upgrade
(`-u`); `-i` on an already-installed module is a no-op that never enters the test phase ("0 of 0
tests"). Because `--no-http` has no effect under `--test-enable` (tests require a live HTTP
server), the test server's HTTP and gevent ports are moved off the defaults (8069/8072) — already
held by the running Odoo container — to avoid a port conflict. On Odoo 15.0 and earlier the port
flag is `--longpolling-port` instead: 16.0 renamed it to `--gevent-port` and kept the old name as a
deprecated alias, and 18.0 removed that alias for good. Oduflow detects the environment's Odoo
version — from the image reference, falling back to `odoo --version` inside the container for
custom images — and uses the right flag automatically; when the version cannot be determined it
assumes `--gevent-port`. `--workers 0` makes the run deterministic (Odoo recommends single-worker
mode for unit tests).

## Smart Pull — Intelligent Change Detection

The `pull_and_apply` tool is one of Oduflow's most powerful features. It pulls the latest changes from the remote repository and **automatically determines the minimal action required**:

```bash
oduflow call pull_and_apply feature-login
```

`summary_only=true` suppresses install/upgrade logs and changed-file names from
the MCP response. It returns one line containing the applied action, changed
file count and exit status; when command output exists, the line includes an
`output_id` for targeted inspection with `read_output`.

### How it works

After `git pull --rebase`, Oduflow compares `HEAD` before and after, then classifies every changed file:

| Changed File | Analysis | Action |
|---|---|---|
| `__manifest__.py` (new module) | No previous manifest exists | **Install** the module |
| `__manifest__.py` (version changed) | `version` key differs | **Upgrade** the module |
| `__manifest__.py` (dependencies changed) | `depends` list differs | **Upgrade** the module |
| `__manifest__.py` (data/assets/demo/qweb changed) | File lists in manifest changed | **Upgrade** the module |
| `*.py` with `fields.*` changes | Field definitions added/removed/modified | **Upgrade** the module |
| `*.py` (no field changes) | Business logic change | **Restart** the container |
| `security/*.xml` | Access control or record rules | **Upgrade** the module |
| `i18n/*.po` | Translation terms, loaded into the database on upgrade | **Upgrade** the module |
| `*.xml` (not in security/) | Views, actions, data | **Refresh** (hot-reloaded via `--dev=xml`) |
| `*.js` | Frontend assets | **Refresh** (hot-reloaded via `--dev=xml`) |
| `*.md` (nothing else changed) | Documentation, never loaded by Odoo | **None** — nothing is applied |

### Action priority

`install` > `upgrade` > `restart` > `refresh` > `none`

If any module needs installation, all pending upgrades are also executed. If only Python files changed (without field modifications), a container restart is sufficient. If only XML/JS changed, no server-side action is needed — just refresh the browser. If the pull brought Markdown files only, nothing is applied at all — in development and in production alike, since the container is not restarted either.

!!! note
    `pull_and_apply` updates only the **main project repository**. Extra addons repositories are pinned to the commit they were deployed with and are not affected. See [Extra Addons — Updating](extra-addons.md#updating-extra-repos) for details.

### Module detection

Oduflow walks up from each changed file to find the nearest `__manifest__.py`, correctly identifying which Odoo module a file belongs to, even in nested directory structures.

## Reading Files Inside Environments

Use `read_file_in_odoo` to inspect files and directories inside the Odoo container without constructing shell commands:

```bash
# Read Odoo source code
oduflow call read_file_in_odoo feature-login /usr/lib/python3/dist-packages/odoo/addons/sale/models/sale_order.py

# Read a specific line range (lines 100–200)
oduflow call read_file_in_odoo feature-login /usr/lib/python3/dist-packages/odoo/addons/sale/models/sale_order.py "100:200"

# List a directory
oduflow call read_file_in_odoo feature-login /mnt/extra-addons/

# Check the generated Odoo config
oduflow call read_file_in_odoo feature-login /etc/odoo/odoo.conf

# Verify file presence after pull_and_apply
oduflow call read_file_in_odoo feature-login /mnt/extra-addons/my_module/__manifest__.py
```

- If the path is a **directory**, returns a listing (like `ls -la`).
- If the path is a **text file**, returns its contents (up to 100KB by default).
- **Binary files** are not supported — use `run_odoo_command` for binary operations.
- The optional `read_range` parameter accepts a `"START:END"` format (e.g. `"1:50"`, `"100:200"`) to read only specific lines.

!!! tip
    Prefer `read_file_in_odoo` over `run_odoo_command` with `cat` or `ls` commands — it handles file type detection, size limits, and binary file rejection automatically.

## Executing Commands Inside Environments

Run arbitrary shell commands inside the Odoo container:

```bash
# List addon files
oduflow call run_odoo_command feature-login "ls /mnt/extra-addons"

# Check Python version
oduflow call run_odoo_command feature-login "python3 --version"

# Run a Python script
oduflow call run_odoo_command feature-login "python3 -c 'import odoo; print(odoo.release.version)'"

# Install a package as root
oduflow call run_odoo_command feature-login "pip3 install phonenumbers" root

# Query the environment database directly
oduflow call run_db_query feature-login "SELECT count(*) FROM res_partner"
```

The `user` parameter defaults to `odoo`. Use `root` for privileged operations (installing packages, modifying system files).

## ORM and Database Operations

For structured record access, prefer the six `odoo_*` tools over hand-written
shell snippets. They call the running Odoo server through its dataset API and
therefore enforce the same access rights and record rules as the web client:

```bash
# Discover fields first
oduflow call odoo_schema '{"env_name":"feature-login","model":"res.partner"}'

# Search as the environment admin (the default)
oduflow call odoo_search_read '{"env_name":"feature-login","model":"res.partner","domain":[["customer_rank",">",0]],"fields":["name","email"],"limit":20}'

# Verify what another user can see
oduflow call odoo_search_read '{"env_name":"feature-login","model":"sale.order","as_user":"sales@example.com","fields":["name","amount_total"]}'
```

`odoo_create`, `odoo_write`, and `odoo_unlink` commit immediately;
`odoo_unlink` is destructive. `odoo_call` covers other public model methods,
while `odoo_schema` lists models or returns `fields_get`. Each call is a separate
transaction. Edited Python code is not visible to these tools until the serving
Odoo process has restarted.

Use `run_odoo_shell` when you need a fresh registry, `sudo()`, private methods,
or a multi-step transaction. Successful shell writes are committed by default;
pass `auto_commit=false` for a dry run whose transaction is left uncommitted.
Use `run_db_query` for direct SQL; it returns CSV (default) or a human-readable
table, at most 100 rows by default (`max_rows` changes the cap).

### Direct SQL

`run_db_query` and the dashboard's **SQL console** both run `psql` **inside the
environment's own Odoo container**, as the image's unprivileged `odoo` user.
`psql` connects to the shared PostgreSQL over the Docker network — the way Odoo
itself does — as the environment's own database role, whose password is handed
to that one process in `PGPASSWORD` (never on its command line).

It does not run inside the shared PostgreSQL container, and that is deliberate.
`psql` is a client program: `\!` opens a shell where `psql` runs, and `\c`
reconnects from there. Next to PostgreSQL that would be a root shell beside
every team's data files and a local socket that accepts any role name without a
password. From the Odoo container the same commands stay inside your own
environment: `\!` is the shell `run_odoo_command` already gives you, and `\c`
to another role or database is asked for a password like any network
connection.

What follows from running there:

- **The environment has to be running.** `run_db_query` starts a stopped one
  first (and says so); the SQL console is offered for a running environment
  only.
- **The Odoo image has to ship `psql`.** The official Odoo images do. For a
  custom image that does not, both surfaces fail with an error that says so —
  add `postgresql-client` to the image or to `.oduflow/apt_packages.txt`. There
  is no fallback to the PostgreSQL container.
- **The environment needs its own database role.** One created before
  per-environment credentials existed is refused until `update_environment`
  has given it one; the cluster's own credential is never used for it — see
  [Database isolation](#database-isolation).
- **Productions are not reachable** through either surface.

### Database isolation

Every environment has its own PostgreSQL role, which owns the environment's
database, and **no other role of the cluster may connect to that database**.
PostgreSQL by default lets every role connect to every database; Oduflow
revokes that when it creates a database — an environment's, a template's, a
production's or a service database — and, on each server start, on databases
an older version created. The owner keeps its access; a production whose
database is still owned by the superuser (one restored by an older version)
has its role granted access first, so nothing running is cut off. Databases
outside the `oduflow_` namespace are yours and are left as they are.

If you connected to an environment's database with a role of your own (a
reporting or monitoring role, for example), grant it access explicitly:
`GRANT CONNECT ON DATABASE "oduflow_<team>_<env>" TO "<role>";`. A copy made
from a template starts without it again.

Oduflow reads an environment's database the same way your code does: as the
environment's own role, never as the cluster superuser. That holds for the
checks around `install_odoo_modules` and `upgrade_odoo_modules`, the installed
modules list, the dashboard's **Connect As** user list, translation exports
and `reset_admin_password`, and for the `pg_dump` behind `save_as_template`
and a production seeded from the environment. The tables, functions and
operators in a database are its tenant's to define, and a query resolves them
with the rights of whoever runs it.

The few statements the superuser still runs inside an environment's database
(handing a new copy's tables and functions to the environment's role) are
catalog-only, and before them Oduflow disables any enabled **event trigger**
in that database: one runs its function with the rights of whoever issues
DDL. In practice only a template loaded by an older version contains one — see
[What an older load may have left behind](templates.md#what-an-older-load-may-have-left-behind).

**Environments without their own role.** An environment created before
per-environment credentials existed has no role on record, and Oduflow does
not fall back to the superuser for it. On such an environment:

- `install_odoo_modules`, `upgrade_odoo_modules` with module names and
  `pull_and_apply` with modules to install or upgrade are refused before Odoo
  runs (`upgrade_odoo_modules all` reads nothing first and still works);
- `list_installed_modules`, the dashboard's module picker and the **Connect
  As** user list report the error instead of a list;
- `run_db_query`, the SQL console, `run_odoo_shell`, `run_odoo_tests`,
  `connect_as_user` and `reset_admin_password` are refused as before;
- `save_as_template`, `create_production(from_environment=…)` and
  `restore_production(from_environment=…)` are refused before anything is
  dumped: an environment's database is dumped by its own role too (see
  [How a database is dumped](templates.md#how-a-database-is-dumped)).

The error is `Environment '<name>' has no scoped database credentials`.
Run `update_environment` on it (no arguments needed): the environment gets a
role and keeps its database and filestore. While the container is stopped for
the recreate, Oduflow creates the role, makes it the owner of the database and
of everything in it, closes the database to other roles and records the
credentials; the new container connects as that role. The result is the state
a newly created environment starts in, and the response says that a role was
provisioned. Everything that recreates the container does the same — the
dashboard's **Update**, `switch_branch`, and a `pull_and_apply` that changes
extra-addon checkouts. `recreate_environment` works too, but rebuilds the
database from its template.

If the role cannot be provisioned (the database is missing, PostgreSQL is
down), the update fails with the cause, the old container is left in place and
started again if it was running, and nothing is recreated.

**The superuser's password in old containers.** Such an environment's
container was created with the cluster superuser's login in its `USER` and
`PASSWORD` variables, and whoever has a shell in the container can read them.
Oduflow no longer creates any Odoo container that way, but a container's
variables are fixed when it is created, so an existing one keeps them until it
is recreated — starting or restarting it changes nothing. On every start the
server log names the containers concerned:

```
2 container(s) run with the PostgreSQL superuser's credentials, which anyone
with a shell in them can read: oduflow-1-legacy-odoo, oduflow-1-old-odoo. …
```

They are reported rather than repaired on start, because the repair recreates
the container, which interrupts whoever works in the environment and can fail
for reasons you need to see (an image that can no longer be pulled, a failing
dependency install). To clear the list:

1. Run `update_environment` for each environment named (and
   `reconfigure_production` for a production — see
   [Reconfiguring a production](production.md#reconfiguring-a-production)):

    ```bash
    oduflow call update_environment '{"env_name": "legacy"}'
    ```

2. Then change the superuser's password, since it has been readable in those
   containers: set a new one in PostgreSQL — in the development cluster and,
   with production hosting enabled, in the production cluster — and put the
   same value in `[database].password`:

    ```bash
    docker exec -it oduflow-db psql -U odoo -d postgres -c '\password odoo'
    docker exec -it oduflow-prod-db psql -U odoo -d postgres -c '\password odoo'
    ```

   (`odoo` is `[database].user`.) Restart Oduflow after editing the file.
   Oduflow itself reaches PostgreSQL through the containers' local socket
   and does not need the password to keep working; environments, productions
   and services connect with their own roles and are not affected. A
   container that still holds the old password stops connecting, which is
   the point — update it.

## Interactive Terminal

The Web Dashboard provides an **interactive Odoo Python shell** directly in the browser via WebSocket. It launches `odoo shell` connected to the environment's database, allowing you to inspect and manipulate Odoo models in real time.

The terminal is accessible from the environment card in the Web Dashboard. It supports:

- Full interactive Python REPL with Odoo ORM access (`self.env['res.partner'].search([])`)
- Terminal resizing (adapts to browser window)
- Standard TTY features (colors, line editing)

The WebSocket endpoint is `ws://<host>:<port>/api/environments/{branch}/terminal`.

!!! note
    The terminal requires the environment container to be running. If the container is stopped, the terminal will display an error message.

The **SQL console** next to it is an interactive `psql` on the environment's
database (`ws://<host>:<port>/api/environments/{branch}/sql`). It runs in the
same Odoo container and has the same requirement — see [Direct SQL](#direct-sql).

Closing the terminal window ends its process: Docker itself leaves a TTY
`docker exec` running after the client disconnects, so the dashboard hangs up
the `odoo shell` (and the SQL console's `psql`) and kills one that does not
exit. Uncommitted work in the shell is rolled back, and no idle process or
database connection is left behind. Minimizing the window keeps the session;
reloading the page or losing the connection ends it like closing does. A
query that is still executing when a SQL console is closed runs to completion
on the server before its connection goes away.

## Environment Protection

Environments can be **protected** from accidental deletion. A protected environment cannot be deleted until protection is removed.

Protection state is stored as a `.protected` marker file in the environment's workspace directory, so it survives container rebuilds and restarts.

When an environment is protected:

- **Delete** is blocked with a `ProtectedError`
- **Stop** is also blocked with a `ProtectedError`
- Other operations (restart, sync, install/upgrade modules) are unaffected

### Via REST API

```bash
# Protect an environment
curl -X POST http://localhost:8000/api/environments/feature-login/protect

# Unprotect an environment
curl -X POST http://localhost:8000/api/environments/feature-login/unprotect
```

### Via Web Dashboard

Click the **🔓 Protect** button on any environment card to toggle protection. When protected:

- The button shows **🔒 Protected** (highlighted)
- The **Delete** button is disabled
- Attempting to delete via MCP or API returns a `ProtectedError`

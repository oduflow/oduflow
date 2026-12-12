# Oduflow project review

**12 December 2026** · Reviewed commit [`d9bc1b61`](https://github.com/oduflow/oduflow/commit/d9bc1b6101da4881e695eda6adcb18af93359cfd) · Branch `litnimax/astra-6.3-max-review`

The review identified **26 actionable issues**, including **10 high-priority defects** involving potential data loss, incomplete backups, and service outages. Address the recovery and deletion risks before the next release.

At review time the working tree was clean and `HEAD`, `main`, and `origin/main` all pointed to the same commit. The review therefore covered the project as a whole, with a separate examination of the changes since `v1.96.0`. All source links point to the reviewed revision.

## P1 — High priority

### 1. Prevent restore operations from dropping the live production database

[`src/oduflow/backup_ops.py:620`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L620) · [`src/oduflow/backup_ops.py:852`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L852)

Both restore paths append `__restore` and `__old` to the production database name. A valid 18-character team ID and 31-character production name already consume all 63 bytes allowed by PostgreSQL. [PostgreSQL truncates longer identifiers](https://www.postgresql.org/docs/16/sql-syntax-lexical.html), so the initial `DROP DATABASE` and failure cleanup can target the live database. Generate bounded, distinct scratch identifiers and verify that neither aliases the live database before executing SQL.

### 2. Abort backup pruning when snapshot manifests cannot be read

[`src/oduflow/backup_ops.py:346`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L346) · [`src/oduflow/backup_ops.py:1046`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L1046)

A transient S3 read failure causes the manifest to disappear from the refreshed cache. Pruning can subsequently delete its filestore revision while retaining the remote database dump and manifest. A local storage test with a simulated timeout deleted revision `erp/1` without deleting its snapshot. Require a complete, validated manifest inventory before pruning.

### 3. Reject incomplete filestore backups

[`src/oduflow/chunkstore/backup.py:308`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/chunkstore/backup.py#L308)

`os.walk()` silently skips inaccessible directories, and the scanner suppresses all `lstat` errors. A simulated unreadable attachment directory produced a successful revision that omitted the attachment on restore. Fail the backup on unexpected filesystem errors and distinguish them from files legitimately removed during the scan.

### 4. Keep production stopped when filestore rollback fails

[`src/oduflow/backup_ops.py:545`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L545) · [`src/oduflow/backup_ops.py:428`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_ops.py#L428)

If installing the restored filestore fails and moving the original filestore back also fails, successful database compensation still sets `live_state_safe = True`. In a local failure simulation, the container received a start request while its live filestore directory was missing. Require successful recovery of both resources before restarting.

### 5. Recheck environment eligibility immediately before automatic deletion

[`src/oduflow/reaper.py:91`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/reaper.py#L91)

The reaper reads environment state before processing its queue. A developer can restart an eligible environment while an earlier environment is being processed. In a simulated sweep, the reaper acquired the lock and requested deletion even after the second environment's stopped timestamp had been cleared. Recheck activity, container identity, and stopped status under the lock.

### 6. Prevent deletion of nested templates through their parent directory

[`src/oduflow/docker_ops/system_ops.py:8021`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/system_ops.py#L8021) · [`src/oduflow/settings.py:322`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/settings.py#L322)

Template names support paths such as `customer/base`, but `TeamSettings.list_templates()` enumerates only top-level directories. Deleting `customer` bypasses dependency checks for `customer/base` and recursively removes its files, potentially breaking active overlay environments. Enumerate actual templates and reject destructive parent operations.

### 7. Prevent distinct templates from sharing a PostgreSQL database

[`src/oduflow/naming.py:507`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/naming.py#L507)

`customer/base` and `customer-base` both produce `oduflow_template_1_customer-base` for team `1` despite having separate directories and locks. Loading, replacing, or deleting either template can affect the other. Introduce collision-resistant identifiers or enforce uniqueness before accepting a template.

### 8. Bound complete environment database identifiers

[`src/oduflow/naming.py:310`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/naming.py#L310) · [`src/oduflow/docker_ops/env_ops.py:3335`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/env_ops.py#L3335)

The slug is limited to 63 characters before adding the team prefix. For team `1`, two environment names sharing their first 53 characters can produce distinct Python identifiers that PostgreSQL treats as identical. The collision check compares the untruncated values, allowing conflicting database operations. Apply the byte limit to the complete identifier and use that same identifier for ownership checks.

### 9. Check hostname availability before removing a running service

[`src/oduflow/docker_ops/service_ops.py:1510`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L1510) · [`src/oduflow/docker_ops/service_ops.py:513`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L513)

The update preflight validates hostname syntax. The ownership and availability checks happen during recreation, after the old container has been removed. A mocked update targeting the dashboard hostname reproduced a conflict that left the service deleted. Run the same availability checks during preflight, including the exception for path-based routes.

### 10. Verify successful upload responses before publishing an imported template

[`src/oduflow/templates/import-odoo.sh:475`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/import-odoo.sh#L475) · [`src/oduflow/docker_ops/system_ops.py:7609`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/system_ops.py#L7609)

The importer accepts any HTTP 2xx response with a successful curl exit. A proxy returning an HTML success page for one filestore chunk causes the client to advance without uploading it. Finalization accepts the remaining staged directory and can publish incomplete attachments. Require an Oduflow JSON success response for every upload.

## P2 — Correctness and reliability

### Production deployment and backup

#### 11. Roll back code when a production refresh restart fails

[`src/oduflow/docker_ops/production_ops.py:3513`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/production_ops.py#L3513)

XML/JavaScript-only deployments restart the container outside the normal rollback handler. A simulated restart exception produced zero checkout-reset attempts. The repository remains advanced, so a subsequent deploy can report that it is already up to date. Route restart exceptions through the existing deployment failure handler.

#### 12. Propagate failed extra-addon worktree resets

[`src/oduflow/docker_ops/production_ops.py:3290`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/production_ops.py#L3290)

`_reset_code()` logs worktree reset failures and continues. A simulated deployment returned `rolled_back` after an add-on reset failed. A healthy HTTP response cannot establish that the intended code revision was restored. Report an incomplete rollback when any required checkout fails to reset.

#### 13. Track scheduled pruning retries per team

[`src/oduflow/backup_scheduler.py:382`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/backup_scheduler.py#L382)

When one team is busy and another completes pruning, the global retry counter advances. After three attempts, the busy team can miss the entire weekly retention cycle. A local simulation produced three successful runs for one team and zero attempts for the other. Track completed teams and charge retries only to teams whose pruning ran and failed.

#### 14. Allow garbage collection to progress after production deletion

[`src/oduflow/chunkstore/prune.py:275`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/chunkstore/prune.py#L275)

Every stored production must advance its revision or disappear before old chunks are permanently collected. A deleted production with retained snapshots never advances. Expired chunks remained after 90 simulated days and another active backup. Preserve retained references while excluding inactive producers from the advancement requirement.

### Auxiliary services and stacks

#### 15. Reuse the image already pulled during service update

[`src/oduflow/docker_ops/service_ops.py:1601`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L1601) · [`src/oduflow/docker_ops/service_ops.py:612`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L612)

The updater pulls the image before removing the container, then `create_service()` pulls it again. A registry failure during the second pull leaves the service unavailable. A mutable tag can also resolve to a different image from the digest reported by the updater. Recreate from the verified image ID.

#### 16. Preserve service replacement eligibility after quota reductions

[`src/oduflow/docker_ops/service_ops.py:1597`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L1597) · [`src/oduflow/docker_ops/service_ops.py:454`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L454)

If an administrator lowers the service quota below current usage, updating an existing service removes its container before recreation treats it as a new allocation. A mocked update reproduced the quota rejection and service deletion. Handle replacement admission explicitly before removing the old container.

#### 17. Serialize service preset mutations

[`src/oduflow/docker_ops/service_presets.py:98`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_presets.py#L98)

Parallel service operations independently read and rewrite the same team-wide JSON file. They can overwrite another service's preset or collide on the shared temporary filename. Concurrent saves reproduced a `FileNotFoundError`. Protect the entire read-modify-write operation with the same team-scoped lock for saves and deletions.

#### 18. Preserve multi-label service hostnames in presets

[`src/oduflow/docker_ops/service_presets.py:76`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_presets.py#L76)

Saving `eu.api.team.example.org` strips the team domain and stores `eu.api`. Restoration treats that dotted value as an absolute hostname. A local check confirmed the restored hostname becomes `eu.api`. Only shorten single-label hostnames.

#### 19. Exclude image-created anonymous volumes from stack drift

[`src/oduflow/stack_ops.py:325`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/stack_ops.py#L325) · [`src/oduflow/docker_ops/service_ops.py:1119`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/docker_ops/service_ops.py#L1119)

Docker images can declare their own volumes. Stack planning compares these anonymous mounts with the explicitly requested mounts. Adding an image-created `/data` volume to an otherwise converged Redis fixture produced an unnecessary update action. This can prevent convergence and interfere with restarting stopped services. Compare only mounts managed by the stack.

### Odoo.sh imports

#### 20. Recover correctly from partially received upload ranges

[`src/oduflow/web_ui.py:3698`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/web_ui.py#L3698) · [`src/oduflow/templates/import-odoo.sh:322`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/import-odoo.sh#L322)

The receiver treats any overlapping range as fully duplicated. With six bytes stored, retrying the four-byte range starting at byte four returned HTTP 200 without adding the missing bytes. The next request failed with HTTP 409. Validate the complete range or truncate and rewrite the partial range. Check the acknowledged byte count before advancing the client offset.

#### 21. Verify template generation before declaring an uncertain import successful

[`src/oduflow/templates/import-odoo.sh:808`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/import-odoo.sh#L808) · [`src/oduflow/templates/import-odoo.sh:231`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/import-odoo.sh#L231)

The new recovery instructions tell users that seeing the template in the dashboard confirms import success. During an overwrite, the previous template already exists and remains visible after a failed restore. Check a publication receipt or matching backup metadata before advising users that the import completed.

### Dashboard and Agent Chat

#### 22. Surface unsuccessful health checks after restore and rollback

[`src/oduflow/templates/dashboard.html:11592`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/dashboard.html#L11592) · [`src/oduflow/templates/dashboard.html:11463`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/dashboard.html#L11463)

Restore and rollback display successful completion messages whenever the API returns `ok: true`. Both APIs can independently return `healthy: false`, and restore can include a code/database version warning. Display these outcomes, following the existing start/restart handling.

#### 23. Disable prompt submission while switching conversations

[`src/oduflow/templates/static/chat.js:1362`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/static/chat.js#L1362)

The transcript clears immediately, but the previous session ID remains active until loading finishes. A JavaScript test reproduced a prompt being sent to conversation A while conversation B was loading. Block submission during session transitions and bind each prompt to its intended session.

#### 24. Make cancellation invalidate pending prompt construction

[`src/oduflow/templates/static/chat.js:1190`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/templates/static/chat.js#L1190)

Stopping a request immediately clears the busy state. If an attached image is still being read, the pending promise subsequently dispatches the cancelled prompt. A delayed `FileReader` reproduced this sequence. Track cancellation per turn and disregard stale completion handlers.

### Test isolation

#### 25. Prevent configuration tests from leaking the real lock directory

[`tests/test_etc_dir.py:186`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/tests/test_etc_dir.py#L186) · [`src/oduflow/server.py:206`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/server.py#L206)

Loading settings changes the global server lock directory. The test restores `_settings` while leaving `_locks.lock_dir` pointed at the developer's default data directory. Three otherwise passing tests failed immediately after this test in a restricted environment. Restore the lock manager state in the fixture and use temporary storage.

## P3 — Lower priority

### 26. Preserve the next webhook worker's pending queue entry

[`src/oduflow/webhooks.py:181`](https://github.com/oduflow/oduflow/blob/d9bc1b6101da4881e695eda6adcb18af93359cfd/src/oduflow/webhooks.py#L181)

A worker removes its pending entry when it acquires the production lock, then removes the same key again during cleanup. If another push queues a successor during deployment, the first worker clears that successor's entry. A local simulation reproduced this race. Track ownership of the pending entry so cleanup cannot remove a newer worker's reservation.

## Verification

| Check | Result |
| --- | --- |
| Ruff lint | Passed |
| Ruff formatting | Passed |
| Mypy | Passed, 112 source files |
| JavaScript syntax | Passed |
| Import script syntax | Passed |
| Full unit suite | 6,331 passed, 191 failed, 4 skipped, 58 deselected |
| Focused suite with isolated home directory | 1,293 passed, 4 failed, 1 skipped |
| Live Docker integration tests | Not run |
| Working tree at review time | Clean |

The full-suite failures include the shared lock-directory problem and macOS compatibility differences involving Bash 3.2, GNU `timeout`, and `df -B`. All four remaining failures in the isolated focused run involved Bash 3.2 rejecting associative arrays. The focused run covered a subset of the full suite. Some of the 191 original failures remain unexplained.

The review used source inspection, existing tests, and isolated failure simulations. Live PostgreSQL, Docker, and S3 behavior remains unverified. The review made no changes to application code or tests.

## Recommended sequence

1. Fix database naming, restore compensation, and backup integrity.
2. Protect automatic deletion and template isolation.
3. Address service replacement safety and production rollback.
4. Improve import reliability, dashboard behavior, and test isolation.

Most findings predate the latest three commits. Finding 21 was introduced by the import recovery changes in [`dfdb6367`](https://github.com/oduflow/oduflow/commit/dfdb6367ec59806dbc82a1915dfbb787f9661ca9). Finding 10 remains present in the rewritten upload handling. The review identified no concrete regression in the commercial-license dashboard change.

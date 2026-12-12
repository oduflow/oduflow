# Recommendations on the 12 December project review

**12 December 2026** · Responds to [`2026-12-12-project-review.md`](2026-12-12-project-review.md) · Code checked at `d9bc1b61` (the reviewed commit)

## Summary

The review is accurate. All 26 findings were re-read against the code and every one holds; there are no false positives. Three things change how it should be acted on:

1. **The 26 findings come from eight root causes.** Fix them by cluster (below), not one by one. Three clusters make up the release gate.
2. **Some priorities should move.** Findings 2 and 5 are the ones reachable on an ordinary installation and should go first. Findings 4, 9 and 10 are P2 in practice; 13 and 24 are P3.
3. **The review missed six related defects**, one of them a second data-loss path in production restore (see "Additions").

There is also a process gap: the automatic test workflow was removed in `5956fa6` (#419), so nothing gates these fixes. Restore a Linux test gate before starting.

## How this was checked

- Each finding was read at the cited lines and its failure path traced by hand. No fix was written.
- The identifier findings (1, 7, 8) were also executed against `oduflow.naming` with PostgreSQL's 63-byte truncation applied in Python. Results are quoted below.
- The unit suite was run on Linux for a baseline: 6,525 passed, none failed (see "Test baseline").
- Not checked: behaviour against live PostgreSQL, Docker or S3. The review has the same limit, so the first step of every fix is a failing test that reproduces the finding.

## Priority changes

| Finding | Review | Recommended | Reason |
| --- | --- | --- | --- |
| 2. Prune after unreadable manifest | P1 | **P1, fix first** | Needs no unusual setup: one failed S3 read during the weekly prune. The filestore revision file is deleted immediately, so the snapshot is unrestorable although its manifest and dump remain. |
| 5. Reaper deletes on stale state | P1 | **P1, fix second** | Destroys a developer's database and uncommitted workspace. Applies only where `auto_delete_hours` is set (default is `0`). |
| 1. Restore scratch names | P1 | P1 | Catastrophic, but only when `len(team_id) + len(production name) >= 47`. With the usual short team IDs it cannot occur. |
| 4. Restart after failed filestore rollback | P1 | P2 | Needs two consecutive rename failures in one directory. The original filestore survives in the `.old-*` directory. The fix is a few lines, so ship it with finding 1. |
| 9. Hostname checked after removal | P1 | P2 | Caused by a bad user-supplied hostname. The preset and named volumes survive and `restore_service` recovers. |
| 10. Any 2xx accepted on upload | P1 | P2 | Needs a proxy that answers 2xx without forwarding. Affects a development template, which can be re-imported. Raise it back to P1 if imports feed production promotion. |
| 13. Global prune retry counter | P2 | P3 | Costs one week of extra retention for the busy team and recovers on the next cycle. |
| 24. Stop does not cancel prompt build | P2 | P3 | The window is the few milliseconds an image takes to read. |

All other findings keep the review's priority.

## Additions the review missed

**A. Restore can report success after swapping only the filestore (extends finding 1).** When the live database name is 61 or 62 bytes, `__restore` and `__old` truncate to the same identifier. `_commit_restored_pair` first drops `old_db`, which is then the freshly restored database, renames the live database to that name, and renames it straight back. The result is the current database paired with the snapshot's filestore, the previous filestore deleted, and `ok: true`. Simulated names:

| `len(team_id)` + 31-char name | Live name bytes | Outcome |
| --- | --- | --- |
| 1 to 15 | 46 to 60 | Safe |
| 16 to 17 | 61 to 62 | `restore_db == old_db`: silent database/filestore mismatch |
| 18 or more | 63 or more | `restore_db == old_db == live`: live database dropped |

**B. Template database names collide in two more ways (extends finding 7).**
- The managed production template `prod-<name>` and a user template `prod/<name>` both map to `oduflow_template_<team>_prod-<name>`. No check reserving the `prod/` prefix for templates was found.
- Template names are capped at 63 characters, but the database name adds an 18-byte or longer prefix and is never bounded. For team `1`, two names sharing their first 44 characters produce the same PostgreSQL identifier (simulated: 67 bytes, aliased). This is finding 8 again, for templates.

**C. The reaper's auto-stop has the same stale read as auto-delete (extends finding 5).** `_auto_stop` also acts on the pre-sweep snapshot. It is enabled by default (48 hours), so an environment someone has just resumed can be stopped. Nothing is lost, but fix it in the same change.

**D. Starting a new conversation has the same window as switching (extends finding 23).** `startNewConversation` keeps the old `sessionId` until `newSession` resolves, and `sendPrompt` checks only `busy` and `sessionId`.

**E. `fsutil.atomic_write_private_text` uses a fixed `<path>.tmp` name.** This is the cause of the `FileNotFoundError` in finding 17, and it affects every unserialized caller of the helper, not only presets.

**F. An active production that takes no new snapshots blocks chunk collection too (extends finding 14).** The advancement rule requires every snapshot ID to gain a newer revision. A production with scheduled backups off holds back collection for the whole team exactly as a deleted one does.

## Recommended fixes by root cause

### Release gate

**1. PostgreSQL identifiers are built without the 63-byte limit (findings 1, 7, 8; additions A, B).**
- Restore scratch databases: stop deriving them from the live name. Use a hashed name in a separate namespace, as `get_template_scratch_db_name` already does (`oduflow$tpl_<stage>_<sha>`). Before any SQL runs, assert that the live, restore and old names are pairwise distinct after truncation to 63 bytes.
- Add one function that returns the identifier PostgreSQL will actually use (the first 63 bytes) and use it in every ownership and collision check: the environment check in `env_ops.py:3322` and a new check on template create, import and rename.
- Refuse a new name that aliases an existing one; do not rename existing databases. This needs no data migration. `_bounded_pg_identifier` (digest suffix) is the cleaner long-term scheme, but existing over-long environments already live under their truncated names, so switching schemes requires a startup migration. Decide that separately.
- Reserve the `prod/` template prefix for user templates, or include it in the collision check.

**2. Destructive backup paths continue after a read error (findings 2, 3, 4).**
Adopt one rule: a path that deletes or publishes must fail when it cannot read what it needs.
- Finding 2: in `list_snapshots(refresh=True)`, never delete a cached manifest because its S3 read failed, and make `prune_backups` abort for a production when any listed manifest could not be read and validated.
- Finding 3: pass `onerror` to `os.walk` and raise on `lstat` errors other than `FileNotFoundError`. A file that vanished during the scan is normal; anything else fails the backup.
- Finding 4: set `live_state_safe = True` only after confirming the live filestore directory exists. Otherwise leave production stopped and name the `.old-*` path in the error.
- `chunkstore/prune.py` `_sweep` also skips unreadable revisions when computing referenced chunks. The two-step fossil scheme makes harm unlikely, but skip the collection for that run instead.

**3. Decisions made on a stale read, then acted on under a lock (findings 5, 6; addition C).**
- Finding 5: inside `_auto_delete` and `_auto_stop`, after acquiring the lock, re-read the activity record and container state and return unless the environment still qualifies (stopped, same `stopped_at`, not protected).
- Finding 6: make `list_templates()` walk nested directories and return the real templates, not the top-level entries. In `delete_template` and `rename_template`, refuse a name that is only a parent directory of other templates.

### After the gate

**4. `update_service` removes the old container before the new one is known to start (findings 9, 15, 16).**
Fix the three findings directly: run hostname availability and slot admission in the preflight with the service counted as a replacement, and create from the image ID already pulled. Then consider the structural fix that covers failures nobody has listed yet: rename the old container aside, create the new one, and remove the old one only on success, restoring it on failure. Check that service listings tolerate two containers with the same `oduflow.service` label inside the registry mutex before adopting it.

**5. Service presets and stack drift (findings 17, 18, 19; addition E).**
- Give `atomic_write_private_text` a unique temporary file (`mkstemp` in the target directory). This fixes the crash for every caller.
- Wrap the preset read-modify-write in the team's service registry mutex for both save and delete. That fixes the lost update, which the temp-file change does not.
- Finding 18: strip the base domain only when the remainder is a single label.
- Finding 19: have `get_service_info` mark the mounts that are team-managed volumes (`oduflow-vol-<team>-*`) and compare only those in `_actual_mounts`. Test with `redis` and `postgres` images, which declare their own volumes.

**6. Deploy rollback reports more than it knows (findings 11, 12).**
- Finding 11: move the refresh-path `assert_writable` and `container.restart()` under the same handling as a failed apply, so the code is reset.
- Finding 12: have `_reset_code` collect failures and return them. Report `rollback_failed`, not `rolled_back`, when any checkout did not reset.

**7. The import protocol trusts the transport (findings 10, 20, 21).**
One change to the script and receiver:
- Require Oduflow JSON with `ok: true` on every upload (`reply_kind` already exists), and compare the acknowledged `received` byte count before advancing the offset.
- In the receiver, when `0 < offset < current size`, truncate to `offset` and append instead of answering "duplicate". As written, the failure is safe: the next part gets HTTP 409 and a re-run resumes. This is a reliability fix, not a corruption fix.
- Send the expected chunk list at finalize so the server can refuse an incomplete filestore. This closes finding 10 on the server side as well.
- Finding 21: return a generation marker (for example the backup timestamp) from finalize and status, and have the recovery text tell the user to compare it. "The template is there" proves nothing on an overwrite.

**8. Dashboard and chat (findings 22, 23, 24; addition D).**
- Finding 22: reuse the `healthy === false` handling from `prodAction` for restore and rollback, and show the restore version warning.
- Findings 23, 24 and addition D: add one "transition" state that blocks `sendPrompt` during a session switch or new-session start, capture the session ID when the prompt is submitted, and give each turn a token so a stopped turn cannot dispatch later. Increment `CHAT_V`.

### When convenient

- Finding 13: keep `slot_attempts` per team.
- Finding 14 and addition F: require advancement only from snapshot IDs that can still produce backups. Snapshots and prune appear to serialize on the team backups lock already, so the rule may be unnecessary; confirm that for deploy-time snapshots and for a second Oduflow process before relaxing it.
- Finding 25: restore `_locks.lock_dir` in the fixture. This also removes one source of the unexplained failures in the review's test run.
- Finding 26: remove the pending entry only if this worker still owns it. Today the cost is an occasional extra no-op deploy.

## Test baseline

The review reported 6,331 passed and 191 failed, on macOS, and left some failures unexplained. The same suite on the same code on Linux (Python 3.11, a plain `pytest`, 2 min 40 s):

| Run | Passed | Failed | Skipped | Deselected |
| --- | --- | --- | --- | --- |
| Review (macOS) | 6,331 | 191 | 4 | 58 |
| This check (Linux) | 6,525 | 0 | 1 | 58 |

None of the 191 failures occurs on Linux, so they come from the reviewer's environment and are not product defects. The review names Bash 3.2, missing GNU tools and a restricted home directory as causes; the ones it left unexplained were not investigated here. Two consequences:

- The suite is green on the supported platform, so it can serve as the gate for these fixes as it stands.
- None of the 26 findings is caught by an existing test. Every fix needs a new one.

## Process recommendations

1. **Restore a Linux test gate first.** With `tests.yml` removed, 26 fixes would land with no automatic check.
2. **Ask the reviewer to commit the failure simulations as tests.** The review reproduced 18 of the 26 findings locally but committed none of the reproductions. Those scripts are the cheapest regression tests available; add them as expected failures and flip each one with its fix.
3. **One pull request per cluster, release-gate clusters first.** Each cluster shares code and tests, and AGENTS.md requires a plan and approval before code changes. This document is input to those plans, not approval of them.
4. **Decision records.** Most of this is bug fixing and needs none. Write one only if the identifier scheme changes (cluster 1 with a migration) or service replacement becomes rename-aside (cluster 4).
5. **Do not release before clusters 1 to 3 are merged**, in line with the review's own advice.

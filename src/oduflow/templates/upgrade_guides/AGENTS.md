# Working on an Odoo upgrade

Open the team project with get_upgrade. Read the source and target versions, artifact names, task dependencies and previous attempts. Use get_upgrade_run for the current process state. The selected template is addressed by name throughout this project.

## Target code

Every attempt runs the target Odoo image with the custom and extra addon modules from the project's target branch. Before the first attempt, ask the user where the target-version code is, unless they already said so:

- The modules are already ported in a branch. Use that branch (create_upgrade or assess_upgrade with branch, and extra_addons as name:branch for extra addon repositories). Do not change the module code; report module defects to the user.
- The modules still need porting. Work in your own branch of the template's repository, based on the source branch. Port the modules guided by the preflight findings and the Beads tasks, push, then run assess_upgrade with that branch.

The project remembers its target branch, repository and extra addon branches (shown as code in get_upgrade). assess_upgrade and prepare_upgrade use them when you omit them; passing new values replaces them for later calls. Push code changes before preparing an attempt, because the copy checks out the remote branch.

Creation scans the source and target checkouts against the installed module inventory. Read checks/preflight.json with upgrade_artifact and inspect its coverage, rule evidence, revisions, source/target counts and unresolved modules. The summary lists each module's finding count per rule; the file, line and rule of every finding are in the module's file named by its detail field (checks/preflight/<source|target>/<module>.json). Open those only for the modules you work on. data_conflicts compares the stock data files of the target image with the template. It lists XML IDs whose model changes (model_changes), action paths that a different record already holds (path_collisions; move_xmlid marks a merged module's record that the target reuses once its XML ID moves), stock views that became root templates but keep their old parent (stale_parents), and rows that reference stock views the target removes (removed_views). The loader stops on each of these, or the copy breaks at render time, so resolve them in pre.py or a pre-migration before the first full attempt. Repeat assess_upgrade after code changes or to switch the target branch or extra addons. Review the grouped Beads tasks.

1. Choose a ready Beads task and claim it under a stable actor name. Record the business result that will demonstrate success. Heartbeat while working. After a disconnect, inspect the existing attempt before reclaiming work.
2. Use prepare_upgrade for a separate database, filestore and target Git checkout. Inspect the old database through run_db_query using the returned env_name. The copy is neutralized: mail servers are inactive and payment providers are disabled and unpublished. The runner keeps them so through verify.py, so do not treat their state as source data. Compare schemas against a clean target installation. Identify installed custom modules and extra addon branches.
3. Save decisions with upgrade_artifact in decisions/<name>.md. Record the source, observations, chosen mapping, unresolved cases and check. Keep personal data and credentials in the environment. Store reusable instructions in AGENTS.md as the project gains evidence.
4. Save global preparation in pre.py (Odoo migrate(cr, version)). For module steps use migrations/<module>/<target-module-version>/pre-<name>.py, post-<name>.py or end-<name>.py. Put final ORM assertions in checks/verify.py. These run through Odoo shell with env bound. Assert values, access, links and attachment contents.
5. Call run_upgrade once with the attempt ID. The executor snapshots the current scripts. On reconnect use get_upgrade_run. An interrupted or failed database can contain committed module updates. Inspect it, correct the working scripts and prepare a fresh attempt. Use the same ID only to recover delivery of the original launch.
6. Close the Beads task with the evidence in a comment. A successful module-only attempt still needs an integrated run on a fresh copy. Use the normal template publication workflow after the database and filestore have passed the agreed checks.

Review the full module log for skipped constraints. Check the target constraints in PostgreSQL and compare source business records in a stable order. Run inventory assertions before creating temporary ORM fixtures that add records to the same tables. After publishing a template, repeat the data and attachment checks on an environment restored from it. Exercise entry points such as login and the shop through its ordinary HTTP service. For a shop, act as a guest with http_request_to_odoo and no session: GET /shop and the page of a published product. Then POST the add-to-cart JSON-RPC route of the target release (/shop/cart/add on 19 and 20, Content-Type:application/json, params product_template_id, product_id and quantity 1). Read session_id from its Set-Cookie header and GET /shop/cart with that session_id. Each page must return HTTP 200, and the cart page must show the product. A module update and ORM checks do not render the storefront templates. On full 19 to 20 attempts, the runner also compares state IDs, paid intervals, the duration constraint and previously disabled providers with the actual fresh copy. After accepting the restored environment, call finalize_upgrade even if team slots are available. It retains the two newest copies, protected environments and attempts without verified archives.

When preparing an experience report, compare each finding with the Oduflow version-pair guide (get_upgrade_guide), the team decisions (upgrade_mappings) and the project’s checks/preflight.json. Use the archived inputs and check results to identify what the run added, its applicability and a concrete improvement.

When an observation generalizes, record the target version, affected modules, schema prerequisites, phase, validation and source commit. Distinguish upstream analysis, an open proposal and a mapping reproduced on a customer copy. Save a reusable observation with upgrade_mappings, supplying the module, decision file and finished attempt ID. Other projects in this team can read it for the same version pair. Promote broadly applicable guidance into the bundled guide through a reviewed change.

## Record experience after a finished attempt

Read the version-pair guide, team mappings, preflight report, decisions and frozen checks. Describe each new finding, the conditions under which it applies, how you checked it and what a maintainer could change. A failed or interrupted attempt can establish a useful symptom. Use observed for a recorded symptom, verified for a targeted check and replayed for a check repeated on a fresh copy. Cite both attempts for replayed evidence.

Save decisions/upgrade-experience.json with upgrade_artifact. The outer object contains schema_version (integer 1), attempt_id (the primary finished attempt) and observations (0–20 entries). An empty list records that the run yielded no new guidance. Use this shape for each entry:

```json
{
  "module": "auth_signup",
  "phase": "verification",
  "known_before": "The target release changes the stock invitation template.",
  "finding": "A stored template expression failed when rendering an invitation.",
  "applies_when": "The source database retains the old invitation expression.",
  "evidence": {
    "level": "verified",
    "check": "Render an invitation in a transaction and roll it back.",
    "refs": [{"attempt_id": "<primary attempt ID>", "artifact": "execution.log"}]
  },
  "limits": "Only the stock expression was checked.",
  "proposal": {"kind": "regression_test", "change": "Exercise invitation rendering in each installed language."}
}
```

Use preflight, pre, load, post, end, verification or restore for phase. Choose guide, mapping, preflight_rule or regression_test for the proposal. Each observation needs 1–20 references, including the primary attempt. Use execution.log or an exact input name from get_upgrade_run. Keep each text field within 1,200 characters and the public JSON within 64 KiB. Write every text field in English, even when you talk to the user in another language: the report becomes a public issue read by the Oduflow maintainers. Write only general technical facts. Use custom for private modules. Keep people, business values, credentials, raw logs, repository names and paths out of all prose. The local refs carry the evidence.

The save result contains the SHA-256 revision. Finish the normal acceptance and cleanup workflow independently. When submit_upgrade_experience is available and the report has findings, call it with upgrade_id and that revision. The report is published as a public GitHub issue, so it must hold technical findings only. A published result carries issue_url: give that link to the user so they can review the issue. For queued, GitHub was unavailable; call again later with the same revision to get the link (no second issue is created). After a connection failure or invalid_response, retry the same revision. For rate_limited, wait until retry_at (Unix time). For rejected, read the error code (for example issue_too_large) before preparing a corrected report. Repeating a published revision returns its saved receipt and link. Maintainers review proposals before they enter the distributed guides.

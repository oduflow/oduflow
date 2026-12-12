# Working on an Odoo upgrade

Open the team project with get_upgrade. Read the source and target versions, artifact names, task dependencies and previous attempts. Use get_upgrade_run for the current process state. The selected template is addressed by name throughout this project.

## Target code

Every attempt runs the target Odoo image with the custom and extra addon modules from the project's target branch. Before the first attempt, ask the user where the target-version code is, unless they already said so:

- The modules are already ported in a branch. Use that branch (create_upgrade or assess_upgrade with branch, and extra_addons as name:branch for extra addon repositories). Do not change the module code; report module defects to the user.
- The modules still need porting. Work in your own branch of the template's repository, based on the source branch. Port the modules guided by the preflight findings and the Beads tasks, push, then run assess_upgrade with that branch.

The project remembers its target branch, repository and extra addon branches (shown as code in get_upgrade). assess_upgrade and prepare_upgrade use them when you omit them; passing new values replaces them for later calls. Push code changes before preparing an attempt, because the copy checks out the remote branch.

Creation scans the source and target checkouts against the installed module inventory. Read checks/preflight.json with upgrade_artifact and inspect its coverage, rule evidence, revisions, source/target counts and unresolved modules. The summary lists each module's finding count per rule; the file, line and rule of every finding are in the module's file named by its detail field (checks/preflight/<source|target>/<module>.json). Open those only for the modules you work on. Repeat assess_upgrade after code changes or to switch the target branch or extra addons. Review the grouped Beads tasks.

For Odoo.sh imports, supply a repository or mirror containing the full commit from the backup manifest. Check the source checkout revision in the report. An unavailable commit or an unpinned extra addon leaves the scan incomplete.

Read `cloud_attachments` before the first attempt. It counts attachments served from cloud storage and sums their declared sizes in bytes. Check the preservation of the external objects separately. A surviving reference or a local placeholder cannot verify their contents. An acknowledged preflight issue still blocks acceptance while these payloads are unverified.

1. Choose a ready Beads task and claim it under a stable actor name. Record the business result that will demonstrate success. Heartbeat while working. After a disconnect, inspect the existing attempt before reclaiming work.
2. Use prepare_upgrade for a separate database, filestore and target checkout. Rehearsals disable mail and payments after inventory. Read original integration flags from the acceptance report. Supply decisions for pending modules, missing code and module receivers in checks/module-plan.json before a release. Use assess_upgrade with target_image for dependencies already installed in a custom image.
3. Before release preparation, list migration-owned archive and staging tables in `checks/module-plan.json` under `evidence_tables`, pairing each exact inventory name with its creating hook. Review their row counts in the separate `evidence_tables` section after restoration.
   Save decisions with upgrade_artifact in decisions/<name>.md. Record the source, observations, chosen mapping, unresolved cases and check. Keep personal data and credentials in the environment. Store reusable instructions in AGENTS.md as the project gains evidence.
4. Save global preparation in pre.py (Odoo migrate(cr, version)). For module steps use migrations/<module>/<target-module-version>/pre-<name>.py, post-<name>.py or end-<name>.py. Put final ORM assertions in checks/verify.py. These run through Odoo shell with env bound. Assert values, access, links and attachment contents.
5. Call run_upgrade once with the attempt ID. The executor snapshots the current scripts. On reconnect use get_upgrade_run. An interrupted or failed database can contain committed module updates. Inspect it, correct the working scripts and prepare a fresh attempt. Use the same ID only to recover delivery of the original launch.
6. Close each Beads task with its evidence. For release, stop writes at the source, publish a fresh snapshot and reassess. Call prepare_upgrade with release=true, then run_upgrade with all modules. This copy keeps the original mail and payment settings on an internal network. Capture and document the freeze of an external source in checks/module-plan.json.
7. Call accept_upgrade with the attempt ID and a fresh template name. In get_upgrade_acceptance_report, open business_tables for row counts and ID changes, then columns with a table name for changed fields. On 19→20, open oasis_checks for missing live receivers and incomplete type maps. Resolve missing bytes, unresolved modules or a discrepancy between the migrated copy and the restored archive. For each expected change still marked requires_review, put its fingerprint, reason and executable business assertion line in checks/changes.json. Rerun accept_upgrade against the same candidate. Edits to migration scripts, code or the type maps in checks/module-plan.json require a fresh release replay.
8. Create a separate production from the accepted template and the recorded code and image. Keep the previous database, filestore and code available until the new instance passes health and business checks. Route traffic after validation. Reconcile any writes accepted by the new instance before reverting traffic. finalize_upgrade retains the accepted attempt and the two newest live copies.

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
## Handoff language and evidence

The local experience revision includes the migration outcome and the acceptance verdict at the time of saving. For the primary attempt, an observation can cite `acceptance-report.json` after a comparison exists. Give both outcomes in a finding about release readiness, including its limitations when acceptance requires review. A later acceptance retry produces a new revision when saved. Consult the current candidate receipt before cutover.

Pass the language of your conversation with the upgrade owner as `report_language`
when calling create_upgrade. When you resume an existing project or the dialogue
changes language, call configure_upgrade_report before prepare_upgrade. English
and Russian are bundled. For any other language, call configure_upgrade_report
without arguments, translate every value in its messages object into the owner's
language, and supply that object at creation or configuration. Keep technical
identifiers intact. The run freezes the selection before detaching.

The HTML download in Dashboard → Upgrades is available for every finished
attempt, including failures. To carry a customer-specific decision into it,
checks/verify.py can print a line beginning with `ODUFLOW_UPGRADE_FINDING `
followed by a JSON object with subject, kind, count, ids, language and localized
owner, action and proof. Include a verification criterion the owner can execute.
Emit the finding before the assertion that may stop the migration. Keep passwords,
personal record contents and connection strings out of the finding. Notes written
into a downloaded copy are for handoff. Bind the actual decisions to the project
and repeat accept_upgrade on the independently restored candidate.

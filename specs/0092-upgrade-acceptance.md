# 0092 · Independent acceptance of major upgrades

**Status** · Accepted

**Type** · Upgrade workflow and production cutover

**First introduced** · December 2026

**Key code** · upgrade_acceptance.py, upgrade_inventory.py, upgrade_runs.py, production_ops.py

## Context

A successful Odoo module update can leave committed partial changes, lose a customer record, or keep an attachment row whose file is missing. Neutralizing payment providers also changes the source values a migration would see. The original workflow in [[0090-team-upgrades]] could report success after an empty verification script. Copying that environment into an existing production paired its data with an independently selected checkout and consumed the rollback target.

## Decision

A production upgrade uses an independently restored candidate. Rehearsals can neutralize integrations. Release runs keep the source settings, use an internal Docker network and pin the source snapshot, target checkouts and image. An acceptance record identifies one candidate and the evidence that passed for it.

## How it works

The runner captures a read-only inventory before migration. An operator supplies the business assertions and the expected transformations. Acceptance compares the completed migration with a separate restore of its archive and filestore, then compares the result with the original inventory. Each reviewed difference binds its fingerprint to an assertion executed on the restore. Unreadable binary data, a pending module operation or a divergent restore blocks acceptance.

The business-table report counts both sides of the comparison and tracks record identity and populated columns. Experience from the OASIS 19→20 rehearsal supplies reusable checks for mapped fields. The release captures source evidence before migration and resolves its receivers through the restored registry. A complete per-record match can explain a dropped field. Customer-specific type decisions belong to the frozen module plan. Partial matches and archive-only values keep the live mapping open.

Production creation verifies the recorded inputs and bytes, and restores the candidate into a new instance. For a local production, the final snapshot is taken after writes stop. The controller checks the stopped container, a logical dump, write counters and the complete filestore again before launch. The original production and its code remain available while health probes check the new workers and load the target database registry. Project cleanup retains the accepted attempt and its archives.

## Consequences

Acceptance needs disk for a separate database and filestore and time to read their contents. An operator must define business equivalence for renamed fields, merged modules and external systems. Operators of external databases must also establish the write freeze. A rollback after new writes requires reconciling those writes.

## History

Introduced during the data-preservation review of the upgrade workflow added in `ec50566` and its target checkout selection in `6e4d27b`.

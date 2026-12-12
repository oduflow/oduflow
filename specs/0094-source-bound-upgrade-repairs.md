# 0094 · Source-bound repairs for major upgrades

**Status** · Accepted

**Type** · Upgrade execution and acceptance

**First introduced** · December 2026

**Key code** · upgrade_preservation.py, upgrade_oasis.py, upgrade_runs.py, upgrade_acceptance.py

## Context

The OASIS 19 to 20 rehearsal retained the original field values in an archive. Some live calculations and document links still changed. For example, a missing carryover cap changed future leave balances and signed working files had lost the connection to their requests. A reusable repair needs the original meaning and a measurable postcondition in the target registry.

## Decision

For supported version pairs, Oduflow freezes a repair program with a private source baseline before the target registry starts. A full module run applies the repairs after Odoo and project migrations. Release acceptance runs the same program in verification mode against an independent restore. Customer-specific projections, expected calculations and business decisions belong to the private upgrade project.

## How it works

The source reader selects observations according to the installed modules. Target rules use stable record identities, company scope and business values. A rule can reconstruct a unique receiver, recognise an already correct receiver, or record the unresolved source records. Historical transactions, payroll amounts and file contents have separate checks. The handoff reports measurements made on the working copy and identifies the measurements repeated on the restore.

The review mechanism in [[0092-upgrade-acceptance]] handles explicit policy changes. A reviewed policy is bound to the source baseline, restored inventory and an assertion executed on that restore. A missing file, altered journal item or incomplete evidence continues to block acceptance.

## Consequences

The extra source scan and target comparisons cost time and private disk space. Rerunning on the same input must preserve an already correct receiver. Source files, customer identifiers and payroll or document contents stay with the attempt. A full release prepared before these controls existed needs a fresh baseline.

## History

Introduced after the independent OASIS preservation audit, extending [[0090-team-upgrades]], [[0092-upgrade-acceptance]] and [[0093-upgrade-handoff-reports]].

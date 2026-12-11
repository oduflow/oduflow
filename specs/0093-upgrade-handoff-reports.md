# 0093 · Handoff reports for upgrade attempts

**Status** · Accepted

**Type** · Upgrade workflow

**First introduced** · December 2026

**Key code** · upgrade_report.py, upgrade_runs.py, upgrade_acceptance.py, web_ui.py

## Context

A release rehearsal left its most important business questions in a failed
assertion log. Engineers could investigate those records, but process owners
needed the affected fields, a decision to make and a way to verify it. A useful
handoff also had to distinguish a completed comparison from one the failure
prevented. Operators wanted the same report for every attempt.

## Decision

Oduflow derives a private, downloadable HTML document from the evidence of a
single attempt. The agent records the dialogue language and supplies a catalog
when it is not bundled. Freezing it during preparation lets the server finish
the handoff while the agent and dashboard are disconnected.

## How it works

Terminal state and independent acceptance drive report generation. A background
scan reconciles detached runs and recreates missing documents after restart.
The document identifies each comparison pair, includes findings from business
assertions and sets out the remaining human decisions and cutover checks.
Teams download it through their authenticated dashboard. Owners can annotate,
print and exchange a working copy offline. Formal approval still uses the
independently restored candidate and the receipt in [[0092-upgrade-acceptance]].

## Consequences

No transcript, translation service or external assets are needed at render time.
A historical attempt without a recorded language uses its project's selection.
The working copy can contain private record identifiers and team decisions. Its
distribution is controlled by its holder. Public reusable upgrade experience
continues through the separately opted-in process in [[0091-upgrade-experience-delivery]].

## History

Introduced after the preservation rehearsal that led to the business-table
classification fix in `66e8206`.

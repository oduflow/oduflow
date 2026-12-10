# 0090 · Team-owned Odoo upgrades

**Status** · Accepted  
**Type** · Development workflow  
**First introduced** · December 2026  
**Key code** · upgrades.py, upgrade_runs.py, docker_ops/env_ops.py

## Context

A major upgrade needs access to a consistent working copy before the target ORM can load it. During a 19 to 20 trial, ordinary environment provisioning rolled back the failed copy. An agent disconnect also demonstrated that execution can continue after ownership of a task expires.

## Decision

Give the team an upgrade project with a persistent ID and directory. Operators select an existing template by name and a target major. The template can change between attempts. Beads with embedded Dolt owns tasks and leases. Oduflow owns copies, scripts, execution and evidence.

## How it works

Each attempt uses a fresh development database, filestore and git checkout. Before launch an idle container provides scoped SQL access. Agent-authored scripts are frozen for that attempt. Docker owns the migration process, so another client can look up the same attempt and observe the outcome. The dashboard and MCP operate on the same project files. Each environment consumes a normal team slot. Experiments keep their intermediate databases until an operator releases them. The journal and frozen inputs survive release. A team can share a decision with subsequent projects for the same version pair, together with the attempt and its observed outcome.

## Consequences

Independent agents can test different changes concurrently. Results combine by running the scripts together on another copy. Historical mappings carry their source and applicability. An interrupted attempt remains available for diagnosis, while its committed database steps and filestore changes make a fresh replay appropriate for final verification.

## Evolution

The target code is part of the project. The target branch, repository and extra addon branches are given once, at creation or from the dashboard, and later assessments and attempts reuse them unless the agent passes new ones. Teams often port their custom modules before the database upgrade, so the stock `<target>.0` default was the wrong code for them and every call had to repeat the branch. The agent guide now starts by asking the user whether the modules are already ported in a branch, which the agent then uses unchanged, or whether the agent ports them in its own branch.

Project creation now inspects the source template and the two code revisions before allocating an environment slot. A versioned report links static findings to the rule catalogue, exact checkouts and Beads tasks. In the 19 to 20 rehearsal the scan identified both obsolete access declarations, while database behaviour needed separate checks. Full 19 to 20 attempts take fresh baselines for Odisha, working intervals and disabled payment providers and verify the resulting database. After acceptance, explicit finalization releases older audited copies even when the team still has space. The original quota-only rotation left eleven attempt environments after publication.

Upgrade copies skip the normal `odoo neutralize` step, because the target version's neutralize SQL does not fit the source schema. Odoo was assumed safe there because the runner disables HTTP and crons. Up to Odoo 18, Odoo also holds back email notifications while the registry loads. Odoo 19 removed that guard, so a notification posted by a migration script now goes out after commit. `checks/verify.py` can send mail on every version, because it runs in a fully loaded shell. Each copy now has its own neutralization, which works on both schemas. It deactivates every mail server and payment provider, unpublishes providers as the UI does, and runs at three points: on prepare, before the migration and again before verification. Before Odoo 20, payment providers are disabled through `state`.

The preflight report first went through the agent artifact helper and inherited its 1 MB cap, which made project creation fail on large codebases. The report is system-owned, so it is now written without that cap. It is split into a summary with per-module, per-rule counts and one findings file per module. An agent can read the summary whole, whatever the codebase size, and open only the modules it works on. The 1 MB cap still applies to what agents save.

Beads was the one external prerequisite that a plain installation lacked. The Docker image now bakes in the latest stable `bd` release, and the release workflow pins that version so a cached layer cannot go stale. Other installations download the latest stable release the first time a project needs it. The download is verified against the release checksums and cached under the data directory. Operators of offline servers can switch it off.

The preflight now compares data as well as code. A shared 19 to 20 report showed four conflicts that surfaced only while target data loaded or the storefront rendered. An action XML ID had changed model. A merged module's action held the path that its receiver declares. A template had become a root while the loader kept its old parent. Noupdate payment providers still pointed at removed redirect forms. The target image now inventories the stock data files of the modules the template will load. The inventory uses the standard library only, runs without network, and imports nothing from an addon. The preflight compares it with read-only queries of the template, records the four kinds of conflict under `data_conflicts` and opens a Beads task per module or table. Full 19 to 20 attempts rerun the inventory after the update and fail when a stock root view still has a parent; until then that showed up only as an HTTP 500 in the shop. The mapping catalogue lists the moved, re-modelled, detached and replaced stock records of the pair, and the guide shows them. The comparison covers stock add-ons only; ported custom modules keep their own review.

## History

Introduced with the template-based 19 to 20 rehearsal and two-agent Beads takeover experiment.

Stock data comparison in the preflight: oduflow/oduflow#423.

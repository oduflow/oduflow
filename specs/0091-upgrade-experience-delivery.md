# 0091 · Sharing experience from completed upgrade attempts

**Status** · Accepted  
**Type** · Upgrade workflow  
**First introduced** · December 2026  
**Key code** · upgrade_experience.py, server.py

## Context

The 19 to 20 rehearsal produced findings about view inheritance and invitation rendering. The evidence lives inside a team project. Maintainers need a reproducible account of what was learned before they change guidance for all teams.

## Decision

The agent authors a local report from the version-pair guide, preflight analysis, team mappings and attempt archives. Oduflow validates its structure and evidence. A team agent can explicitly submit a specific revision. Sharing is on by default so the knowledge loop works without configuration; each delivery is still an explicit call for one saved revision, the operator can turn it off with `share_upgrade_experience = false`, and white label hides it. Maintainers decide which findings to incorporate. See [[0090-team-upgrades]] and the [site contract](website-upgrade-experience-api.md).

## How it works

The report identifies a finished attempt. Each observation names a proposed change, evidence and limits. Archive references stay in the project. Delivery takes the outcome and version pair from local metadata and persists the public JSON and a random idempotency key before the HTTP request. Reconnecting agents can repeat the same revision. The site returns a receipt that Oduflow keeps with the delivery and records in the project journal.

## Evolution

Reports are published as public GitHub issues in `oduflow/oduflow` (label `upgrade-experience`) during the request itself, and the receipt carries `issue_url`, so the agent can hand the user a link to what was published. The site keeps a payload only until GitHub confirms the issue. When GitHub is unavailable the answer is `queued`; Oduflow treats that as non-final and re-sends the same bytes and key on the next call to fetch the link. Agent feedback (`submit_agent_feedback`) moved onto the same pipeline, is on by default, and its description warns the agent that the text becomes public.

## Consequences

Local revisions freeze both the terminal migration state and the formal acceptance verdict. Each revision with a verdict retains the observed comparison by SHA-256, so a later acceptance retry can supply new evidence without rewriting the previous observation. A missing comparison is recorded as `not_recorded`.

Cleanup can finish while the site is unavailable. Agents can record an empty report and teams can work entirely offline. Automated checks establish that cited evidence exists. Assessing the conclusion and reviewing free text for identifying details remain human or agent responsibilities.

## History

Introduced in the working branch after the Odoo 19 to 20 rehearsal.

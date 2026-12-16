# 0055 — Shared single-environment dashboard (`/env/<name>` + share links)

**Status:** Adopted
**Type:** Architecture / Web capability
**First introduced:** 2026-09-02
**Key code today:** `ui_scope.py` (default-deny allowlist, scoped cookie name), `env_share.py` (per-team `shares.json` secrets and logged-out cookie digests), `ui_sessions.py` (live scoped WebSocket revocation), `web_ui.py` (`scoped_env_page`, share cookie mint/verify, `UIAuthMiddleware` scoped principal, `api_share_*`), `templates/dashboard.html` (`data-scoped-env`, Share modal, scoped card rendering)

## Context

[[0028-scoped-environment-mcp-access]] solved this problem for *agents*: an
operator can hand out a `/mcp/<env>` URL plus a per-environment Bearer token and
know the holder cannot reach anything else the team owns. The dashboard had no
counterpart. Its authentication is per team and all-or-nothing: the
`ui_password` opens every environment plus templates, services, volumes, extra
repos, credentials, productions and host statistics.

So a hosting customer who wanted to show a client their staging environment —
or let them click around, watch the logs, or drive the coding agent in
chat — had to give away the team password. In practice that meant either not
sharing at all, or sharing far more than intended. The people this matters for
are not agents and often not developers: they want a browser tab, not an MCP
client.

## Decision

Serve the **same dashboard, scoped by URL**, at `/env/<name>`, and give each
environment a **share secret** the operator can mint, regenerate and revoke from
the environment card. Opening `https://<team-host>/env/<name>?key=<secret>` exchanges the
key for a signed, host-only cookie and lands on the clean `/env/<name>`.

- **One page, two faces.** The scoped view is `dashboard.html` rendered with a
  `data-scoped-env` attribute, not a second template. Agent Chat, the consoles,
  the logs viewer and the module dialogs are the ones operators already use, so
  they cannot drift apart.
- **The server is the boundary, not the rendering.** A default-deny allowlist
  (`ui_scope.is_allowed`) runs in the auth middleware for every request a scoped
  session makes — HTTP and WebSocket — and any env-addressed path must address
  the cookie's own environment. Hiding buttons is presentation; this is the
  policy.
- **Agent Chat and Agent CLI.** Both run as the environment's own uid, with
  its private checkout/HOME and scoped MCP token ([[0079-per-environment-agent-identities]]).
  Both execute commands approval-free. The dashboard boundary does not hide
  team Git/provider credentials or isolate the container's network.
- **Secrets in a registry, not a container label.** Unlike the original MCP token, the
  share secret lives in the team's `shares.json`. Labels cannot be added to a
  live container, which would have made every pre-existing environment
  unshareable — unacceptable for a feature whose whole purpose is to share the
  environment you are looking at right now.

The dev-loop actions (start/stop/restart/sync, install/upgrade modules,
consoles, Connect As, and the `/mcp/<env>` credentials) are exposed
deliberately: a share link is for someone who is meant to *work in* the
environment, and the scoped MCP endpoint already grants equivalent in-environment
power to anyone holding its token.

## How it works (macro)

- **Link → session.** `/env/<name>` is outside the team login and authenticates
  itself. With `?key=`, the secret is verified against each team's share
  registry (host-matched team first), traded for a cookie signed with the
  server secret under its own salt, and dropped from the URL by a landing-page
  navigation, so
  it does not persist in history or a `Referer`. The cookie embeds a
  fingerprint of the secret, so regenerating or revoking the link invalidates
  the old cookies. Open scoped WebSockets are tracked and closed on
  Revoke/Regenerate; a one-second recheck also covers expiry and registry changes
  from another process. Each new cookie has a random session nonce. Logout
  records its digest in `shares.json` and closes only that session's connections;
  expired logout records are pruned on subsequent logouts. Legacy cookies without
  a nonce require reopening the unchanged share link.
- **Cookie → principal.** A valid scoped cookie takes precedence over an
  operator cookie, resolving to *(team, environment)* on the request. This also
  scopes an operator's preview. Handlers act as the team within that restriction.
- **Policy, default-deny.** Every scoped request is matched against the
  allowlist before reaching a handler; a mismatch is a 403 (or a 1008 WebSocket
  close). Page *navigation* out of scope is recovered rather than refused: a
  non-API `GET`/`HEAD` is redirected back to `/env/<name>`, so a stray click or
  an old bookmark returns the visitor to their workspace instead of showing
  them a bare error. The environment list endpoint is allowed but filtered
  server-side to the one environment, mirroring how the scoped MCP endpoint
  filters `tools/list`.
- **Operator UX.** The card's **Share UI** action shows the link masked, with
  Copy, Regenerate and Revoke. The share routes are themselves outside the
  allowlist, so a shared session cannot read, reissue or revoke the link it
  arrived on.

## Consequences

- An environment can be handed to a **non-technical client in a browser** —
  card, logs, consoles, Connect As, Agent Chat and CLI — with no team password.
  Dashboard/API access to other environments and team-wide pages is denied.
- **Revocation ends dashboard access.** Open connections close and their main
  exec processes are scheduled for termination, including those still starting.
  Detached jobs, persistent files/hooks and already issued credentials (including
  the separate MCP token) remain. Recreate preserves the MCP token (ADR 0080).
- **Not a sandbox for untrusted guests.** Guests can copy team Git/provider
  credentials and logins made in the shared environment. Git write permissions
  can allow production-branch pushes and configured auto-deploys. Local ports
  and Agent Browser sessions remain reachable across environments, including
  signed-in Odoo sessions. Per-environment uids protect neighbouring files;
  they do not isolate these resources. Guest and operator sessions within the
  same environment share HOME/uid. Full guest isolation is outside this decision.
- **One scoped session per browser and host.** The cookie is single-valued, so
  opening a second share link on the same host replaces the first. Reopening
  either link restores it.
- Sharing is **operator-controlled and audit-visible**: `shares.json` records
  which environments are shared and since when.

## Evolution

- 2026-10-17 — every environment got its own Linux uid inside the team's agent
  container ([[0079-per-environment-agent-identities]]). Agent Chat behind a
  share link now reaches only its own environment's checkout, conversations
  and scoped MCP token, removing the original cross-checkout caveat. It still
  shares the team's git credentials and deploy key, the team-wide provider keys and the container network, so the link
  remains a dashboard boundary, not a sandbox.
- 2026-10-18 — the MCP token adopted this registry model (`mcp_tokens.json`),
  and recreate became identity-preserving on every surface: the dashboard
  action and the new `recreate_environment` MCP tool keep both the share secret
  and the MCP token, while a plain delete still revokes them
  ([[0080-stable-environment-identity-across-recreate]]).
- 2026-10-27 — **Agent CLI is opened to share links.** It was denied because
  `/workspace` held every checkout of the team; per-environment uids removed
  that. A CLI session now runs exactly like Agent Chat — the environment's
  uid, HOME, checkout and scoped token — and Chat already runs commands
  approval-free, so the PTY grants nothing Chat does not. What both share with
  the team is unchanged. One thing becomes more visible: interactive agent
  logins live in the environment's HOME, so a visitor can read or replace a
  login made there. Team provider credentials are also readable, so moving a
  personal subscription token into `agent_env` is not a mitigation.

- 2026-12-12 — Port routing shares a host with Odoo, so the browser sends
  session cookies to Odoo as well. The server now requires an additional
  origin-private credential for API calls and WebSockets in this mode.
  The sign-in or share exchange delivers a keyed digest of the cookie.
  Local storage isolates it by port. An operator can still preview a share
  and return to the original session. Existing API clients must retain the
  header from login, and browsers need local storage on the dashboard origin.
- 2026-12-15 — **The license banner is shown in the shared view.** It had been
  hidden with the other team-wide chrome, which let an unlicensed instance show
  its clients no notice at all ([[0008-licensing]]). A share session may now
  read `GET /api/license`, trimmed to the banner's type, label and status; the
  holder's email, plan and dates, and the activate/refresh/checkout actions,
  stay with the operator, so the badge is display-only there. White label is
  unchanged: the banner is still removed server-side.

## History

- 2026-09-02 — shared single-environment dashboard: `/env/<name>` page, per-env
  share secrets with rotate/revoke, default-deny scoped allowlist in the auth
  middleware, Share modal on the environment card.
- 2026-09-24 — dead ends made recoverable: out-of-scope page navigation
  redirects back to `/env/<name>` instead of a 403, and leaving the shared view
  lands on a page that names both ways back in. A revoked share cookie no
  longer suppresses an operator's own sign-out.
- `70cbae9` (2026-10-17, #327) — per-environment uids in the agent container
  close other environments' checkouts, conversations and tokens to a shared
  visitor's Agent Chat; the Share modal, `docs/web-api.md` and the scope
  rationale were brought in line afterwards.
- `b65376c` ([#347](https://github.com/oduflow/oduflow/pull/347), merged
  2026-11-19; first implemented 2026-10-27) — Agent CLI allowed on the shared
  card, replacing the original Chat-only policy after per-environment uids.
- `2260366` (2026-12-07, #400) — the `share_environment` MCP tool lets any caller
  with full team MCP access mint or read a link, so creating one is no longer
  operator-only. Regenerate and revoke stay in the dashboard, and scoped
  sessions and `/mcp/<env>` endpoints still cannot share.

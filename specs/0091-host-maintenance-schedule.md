# 0091 — Host maintenance schedule in the server console

**Status:** Adopted
**Type:** Architecture — operator controls for host maintenance
**First introduced:** branch `fix/oduflow-4am-daily-restart` (2026-12-13)
**Key code:** `maintenance.py`, `admin_ui.py`, `templates/admin.html`

## Context

The operator runs a nightly template refresh, cleanup, and a Docker restart
of Oduflow and Paseo from root's crontab. The jobs already share a host lock,
and a job skips its slot when that lock is held. Changing the schedule
currently requires host access. The operator wants to manage it in Oduflow.

## Decision

Give the deployment operator control over timing and enablement in
`/admin` ([[0077-server-settings-console]]). Keep execution on the host
so the job can restart Oduflow itself and still record its result. Keep the
existing script, command arguments, and container targets under the host
operator's control.

## How it works

The console saves a schedule in the shared deployment data directory. One
host cron entry checks it every minute in UTC. The dispatcher claims the due
slot, applies the existing maintenance lock, and records run history and
the heartbeat for the console. Operators can use five-field cron expressions
and temporarily pause all jobs without editing their individual schedules.
The host retains the complete command log. The console shows a bounded
output excerpt with each result. This follows the
host-owned scheduling pattern of [[0081-cron-owned-template-sync]], with a
separate dispatcher for deployment-wide operations.

## Consequences

Changing the schedule takes effect without restarting Oduflow. A new
installation starts with every job disabled. Existing hosts cut over from
their separate cron entries before enabling the managed schedule. Jobs keep
their existing maintenance behavior, including skipping rather than queuing
a slot while the lock is held.

## History

- 2026-12-13 — operator requested control from Oduflow and approved retaining
  host cron, the shared lock, and the log.

# 0089 — Production availability during WAL archive outages

**Status:** Adopted  
**Type:** Production availability / disaster recovery  
**First introduced:** 2026-11-26  
**Key code:** `wal_monitor.py`, `walg.py`

## Context

The guard introduced in [[0066-production-wal-disk-protection]] can also stop production on queue size.
A Garage outage accumulated 8 GiB of WAL in ten hours. The queue threshold
stopped the shared cluster despite ample disk headroom. Storage checks also
prevented recovery. Disabling archiving to resume service jeopardized PITR.

## Decision

Production admission requires local disk headroom and an effective retaining
archive command whenever backups are configured. Operators can start or recover
production during a storage outage using the ordinary controls.

## How it works

PostgreSQL retains unsuccessful uploads in its existing WAL queue and retries.
Queue size and age drive archive alerts. Disk headroom and sustained consumption
drive the persistent emergency stop. A previously latched cluster still requires
operator release. Log consumers correlate periodic alerts and confirmed recovery.

## Consequences

During an outage, loss of the local WAL volume can lose the pending recovery
window. Operators see the size and age of that exposure while production serves
traffic. A separate staging disk and a second remote archive remain optional
future designs.

## History

- 2026-11-26 — [Incident and operator recovery proposal](https://github.com/oduflow/oduflow/issues/396).

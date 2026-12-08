# 0087 — pgvector in the default PostgreSQL image

**Status:** Adopted
**Type:** Database runtime / Security / Template import
**First introduced:** `litnimax/pgvector` (2026-12-05)
**Key code:** `settings.py` (`DEFAULT_POSTGRES_IMAGE`), `docker_ops/pgvector.py`, `docker_ops/system_ops.py` (`enable_vector_in_empty_database`, `_create_load_db`, `restore_import_database`, template loader roles), `postgres_migration.py` (`_inventory`, `_check_extensions`, `_restore_database`), `naming.py` (`get_template_scratch_db_name`)

## Context

Odoo 20 stores embeddings in pgvector columns, so its databases need the
`vector` extension. The stock `postgres:16` image does not ship it. Before
this change, a dump that used pgvector failed to load and the operator had to
work out an image swap alone.

The extension also conflicts with the restricted-restore model of
[[0003-database-templates-and-filestore-isolation]] and
[[0076-postgresql-upgrade-on-demand]]. Tenant dumps are never run by the
cluster superuser, and only a superuser may create `vector`, because it is not
a trusted extension. A dump made on a pgvector cluster also carries
`COMMENT ON EXTENSION vector`, which only the extension owner may run.

Template imports had a related weakness. A re-import dropped the published
template database before it loaded the new one, so a broken dump left the
template unusable.

## Decision

1. **pgvector is part of the default image.** `DEFAULT_POSTGRES_IMAGE` becomes
   the pinned Trixie tag `pgvector/pgvector:0.8.7-pg16-trixie`. The PG major
   stays 16. Recreated containers check recorded and actual database
   collation versions before serving application networks. A mismatch refuses
   a container that is not yet on the shared network. For one that is, it is
   only logged: applications use it either way, and refusing would take down
   Oduflow alone. A configured `[database].image` still takes precedence.
2. **The superuser provisions `vector` into empty databases only.** New
   databases without a source get it when the image offers it. Environments
   cloned from a template inherit its extensions. A scoped restore gets it
   only if the dump declares it, or the source catalog reports it during a
   database copy. Managed restores require the extension in `public`; an
   ordinary table called `public.vector` is unaffected.
3. **Only the extension comment is filtered from a restore.** The scoped role
   cannot replay `COMMENT ON EXTENSION vector`. An archive restore therefore
   rewrites its TOC list without that one entry. A plain SQL restore tolerates
   exactly those errors, and only when they map back to that statement in the
   dump. Every other comment, including Odoo's table and column comments, is
   restored.
4. **Template imports validate, then publish.** An incoming dump loads into
   a scratch database first. A journal keeps the previous database, dump,
   filestore and metadata until publication commits. Clones hold a snapshot
   lock while reading the database and filestore. A failed or interrupted
   publication rolls back to the previous snapshot and returns moved files
   to staging so the import can retry.

## How it works (macro)

- **Restore filter.** Archive restores inspect the TOC and filter only a
  detected pgvector comment. Plain SQL diagnostics match the complete
  statement, including multiline literals. Major upgrade checks the
  planned restore commands and the template dumps on disk before
  replacing a cluster. Filtered archive restores use Bash, and gzip
  restores also require gzip.
- **PostgreSQL upgrade.** The inventory records which databases have `vector`
  in `public`. Their extension is provisioned by the superuser in the new
  cluster before the scoped role restores the rest.
- **Scratch databases.** Both stages use a bounded, hashed name under
  `oduflow$tpl_`, separate from Oduflow's published and environment names.
  The tablespace assigns scratch usage to its team. The next import
  recovers or reclaims confirmed scratch state before checking quota.
  Ambiguous names left by earlier releases require operator review.
- **Loader roles.** A template load's role name starts with a hash of the
  database it loads. A load interrupted before the role owned its database can
  then still be found and retired.

## Consequences

- Odoo 20 databases and pgvector dumps work with no operator action on new
  installs. For an existing volume initialized on a different Debian release,
  a matching image can be pinned explicitly. Existing databases get the
  extension by a one-time
  `CREATE EXTENSION`, as described in the changelog.
- The restricted-restore guarantee now has one documented exception: the
  superuser creates `vector` in an empty database.
- Ordinary uncompressed archives restore directly with `pg_restore`. An
  upgrade using an image without Bash can proceed when all planned restore
  commands use the direct path.
- Re-importing a template briefly needs space for two copies of its database.

## History

- `litnimax/pgvector` (2026-12-05) — pgvector default image, superuser
  provisioning of `vector` into empty databases, TOC filter for the extension
  comment, validate-then-swap template imports, upgrade support.

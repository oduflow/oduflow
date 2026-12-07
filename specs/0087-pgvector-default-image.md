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
   a pinned Debian `pgvector/pgvector:<version>-pg16-<distro>` tag. The PG major
   stays 16, so existing clusters start on it without an upgrade. A configured
   `[database].image` is still respected.
2. **The superuser provisions `vector` into empty databases only.** New
   template, template-build, production and restored-snapshot databases are
   created owned by the superuser. Environment databases created without a
   template also get the extension. Environments cloned from a template inherit
   whatever that template has. If the image offers pgvector, the superuser runs
   `CREATE EXTENSION vector` in `public` while the database is still empty, and
   only then gives the database to its scoped role. This is the one exception
   to "the superuser runs nothing over tenant content". It is safe because no
   tenant content exists yet. Images without pgvector keep working for ordinary
   Odoo databases.
3. **Only the extension comment is filtered from a restore.** The scoped role
   cannot replay `COMMENT ON EXTENSION vector`. An archive restore therefore
   rewrites its TOC list without that one entry. A plain SQL restore tolerates
   exactly those errors, and only when they map back to that statement in the
   dump. Every other comment, including Odoo's table and column comments, is
   restored.
4. **Template imports validate, then swap.** An incoming dump loads into a
   scratch database under the team's template prefix. The published database
   is replaced by a single-transaction rename only after the load and the
   manifest read succeed. A failed load or rename leaves the published
   template and its metadata as they were.

## How it works (macro)

- **Restore filter.** `pgvector.archive_command` wraps `pg_restore`: it lists
  the TOC, deletes the `COMMENT - EXTENSION vector` line, and restores with
  `--use-list`. The script needs bash for `pipefail`, so that a failed listing
  cannot turn into an empty, "successful" restore. The PostgreSQL upgrade
  refuses during preflight, before any old cluster is removed, when the target
  image lacks bash and a database uses `vector`.
- **PostgreSQL upgrade.** The inventory records which databases have `vector`
  in `public`. Their extension is provisioned by the superuser in the new
  cluster before the scoped role restores the rest. Journals written under the
  former implicit default (`postgres:16`) resume under the new default.
- **Scratch databases.** They are named
  `oduflow_template_<team>__{import,previous}_<hash>`. The double underscore
  cannot occur in a published template's name, and the team's template prefix
  keeps them in its quota and tablespace. The next import of the same template
  reclaims them, deleting the template removes them, and the PostgreSQL
  upgrade treats them as disposable.
- **Loader roles.** A template load's role name starts with a hash of the
  database it loads. A load interrupted before the role owned its database can
  then still be found and retired.

## Consequences

- Odoo 20 databases and pgvector dumps work with no operator action on new
  installs. On existing installs, the image changes on the next database
  container recreation. Existing databases get the extension by a one-time
  `CREATE EXTENSION`, as described in the changelog.
- The restricted-restore guarantee now has one documented exception: the
  superuser creates `vector` in an empty database.
- Restores of pgvector databases depend on bash in the PostgreSQL image. All
  official pgvector images are Debian-based. An Alpine build is refused before
  an upgrade starts.
- Re-importing a template briefly needs space for two copies of its database.

## History

- `litnimax/pgvector` (2026-12-05) — pgvector default image, superuser
  provisioning of `vector` into empty databases, TOC filter for the extension
  comment, validate-then-swap template imports, upgrade support.

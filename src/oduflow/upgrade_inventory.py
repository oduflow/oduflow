"""Read-only inventory streamed from an upgrade copy. Runs in the Odoo image."""

from __future__ import annotations

import gzip
import hashlib
import json
import os
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

PENDING = """SELECT coalesce(json_object_agg(name, state), '{}')
             FROM ir_module_module WHERE state IN ('to remove','to install','to upgrade')"""
MODULES = """SELECT coalesce(json_object_agg(name, latest_version), '{}')
             FROM ir_module_module WHERE state IN ('installed','to upgrade','to remove')"""
CLOUD_ATTACHMENTS = """SELECT json_build_object('count', count(*),
                       'declared_bytes', coalesce(sum(file_size), 0))
                       FROM ir_attachment WHERE type = 'cloud_storage'"""
FLAGS = {
    "payment_acquirer": ("state", "is_published"),
    "payment_provider": ("state", "active", "is_live", "is_published"),
    "ir_mail_server": ("active",),
    "fetchmail_server": ("active",),
}


def attachment(root: Path, stored: str, checksum: str, size: int | None) -> str:
    """Read only Odoo's content-addressed files. Other storage needs its own reader."""
    if not re.fullmatch(r"[a-f0-9]{2}/[a-f0-9]{40}", stored):
        return "!external storage"
    file = root / stored
    if (
        root.is_symlink()
        or file.is_symlink()
        or file.parent.is_symlink()
        or not file.is_file()
    ):
        return "!missing or non-regular file"
    actual = hashlib.sha1()
    strong = hashlib.sha256()
    with file.open("rb") as stream:
        if size is not None and os.fstat(stream.fileno()).st_size != size:
            return "!file size mismatch"
        for chunk in iter(lambda: stream.read(1024 * 1024), b""):
            actual.update(chunk)
            strong.update(chunk)
    if actual.hexdigest() != (checksum or stored.split("/")[1]):
        return "!content checksum mismatch"
    return strong.hexdigest()


def files(root: Path, directory: Path) -> Iterator[list[Any]]:
    """Include addon-managed and unreferenced files as well as ir.attachment objects."""
    for path in sorted(
        directory.iterdir(), key=lambda p: p.name + ("/" if p.is_dir() else "")
    ):
        if path.is_symlink() or not (path.is_dir() or path.is_file()):
            raise ValueError("Non-regular filestore entry")
        if path.is_dir():
            yield from files(root, path)
        else:
            strong = hashlib.sha256()
            with path.open("rb") as stream:
                for chunk in iter(lambda: stream.read(1024 * 1024), b""):
                    strong.update(chunk)
            yield ["row", path.relative_to(root).as_posix(), [strong.hexdigest()]]


def inline_checksum(conn: Any, rid: str, size: int) -> str:
    """Validate Odoo's recorded SHA-1 without loading an entire attachment into RAM."""
    checksum = hashlib.sha1()
    chunk_size = 1024 * 1024
    with conn.cursor() as cr:
        for offset in range(0, size, chunk_size):
            cr.execute(
                "SELECT substring(db_datas FROM %s FOR %s) FROM ir_attachment WHERE id=%s",
                (offset + 1, chunk_size, rid),
            )
            checksum.update(cr.fetchone()[0])
    return checksum.hexdigest()


def attachment_content(
    conn: Any, root: Path, record: tuple[Any, ...], inline_digest: str | None
) -> str:
    rid, _, stored, checksum, storage_type, size, inline_size, url = record
    if storage_type == "cloud_storage":
        # Odoo reads the remote object even when db_datas holds a local placeholder.
        return "!unverified cloud storage"
    if stored:
        return attachment(root, stored, checksum, size)
    if storage_type == "url":
        return "url-reference"
    if url and inline_size is None:
        return "!external binary storage"
    if inline_digest is None:
        if size or checksum not in (None, "", hashlib.sha1(b"").hexdigest()):
            return "!missing bytes"
        return hashlib.sha256(b"").hexdigest()
    if size is not None and size != inline_size:
        return "!inline content mismatch"
    if checksum and inline_checksum(conn, rid, inline_size) != checksum:
        return "!inline checksum mismatch"
    return inline_digest


def inventory(conn: Any, db: str, output: Any, root: Path) -> None:
    from psycopg2 import sql

    def emit(value: Any) -> None:
        output.write(
            (json.dumps(value, separators=(",", ":"), sort_keys=True) + "\n").encode()
        )

    with conn.cursor() as cr:
        cr.execute("SET LOCAL row_security=off")
        cr.execute("SET LOCAL timezone='UTC'")
        cr.execute("SET LOCAL datestyle='ISO, YMD'")
        cr.execute(MODULES)
        installed = cr.fetchone()[0]
        cr.execute(PENDING)
        pending = cr.fetchone()[0]
        cr.execute("""
            SELECT n.nspname,c.relname,c.relkind, a.attname
            FROM pg_catalog.pg_class c JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
            LEFT JOIN pg_catalog.pg_attribute a ON a.attrelid=c.oid AND a.attnum>0 AND NOT a.attisdropped
            WHERE left(n.nspname,3)<>'pg_' AND n.nspname<>'information_schema'
            AND c.relkind IN ('r','p','m','S','f') AND (NOT c.relispartition OR c.relkind='f')
            ORDER BY a.attnum
        """)
        relations: dict[str, tuple[str, str, str, list[str]]] = {}
        external = []
        for schema, table, kind, field in cr:
            label = ("" if schema == "public" else schema + ".") + table
            if kind == "S":
                label = "@sequence/" + label
            if kind == "f":
                external.append(label)
                continue
            stored = relations.setdefault(label, (schema, table, kind, []))
            if stored[:3] != (schema, table, kind) or label in {
                "@large_objects",
                "@filestore",
            }:
                raise ValueError("Ambiguous inventory table name: " + label)
            if field:
                stored[3].append(field)
        model_tables: dict[str, list[str]] = {"transient_tables": []}
        if "ir_model" in relations and {"model", "transient"}.issubset(
            relations["ir_model"][3]
        ):
            model_tables["persistent_tables"] = []
            # A persistent model takes precedence if model names map to the same table.
            cr.execute("""
                SELECT replace(model, '.', '_'), bool_and(transient IS TRUE)
                FROM ir_model WHERE model IS NOT NULL GROUP BY 1 ORDER BY 1
            """)
            for name, transient in cr:
                kind = "transient_tables" if transient else "persistent_tables"
                model_tables[kind].append(name)
        flags = {}
        for table, options in FLAGS.items():
            columns = [
                k for k in options if table in relations and k in relations[table][3]
            ]
            if columns:
                cr.execute(
                    sql.SQL("SELECT id,{} FROM {} ORDER BY id").format(
                        sql.SQL(",").join(map(sql.Identifier, columns)),
                        sql.Identifier(table),
                    )
                )
                flags[table] = {str(r[0]): dict(zip(columns, r[1:])) for r in cr}
        emit(
            {
                "version": 1,
                "installed": installed,
                "pending": pending,
                "settings": flags,
                "foreign_tables": sorted(set(external)),
                **model_tables,
            }
        )
    relations["@large_objects"] = ("", "", "L", [])
    relations["@filestore"] = ("", "", "F", [])
    for label, (schema, table, kind, columns) in sorted(relations.items()):
        if kind == "F":
            emit(["table", label, ["content"]])
            for entry in files(root, root):
                emit(entry)
            continue
        if kind == "L":
            emit(["table", label, ["content"]])
            with conn.cursor(name="oduflow_objects") as objects:
                objects.execute(
                    'SELECT oid FROM pg_largeobject_metadata ORDER BY oid::text COLLATE "C"'
                )
                for (oid,) in objects:
                    obj = conn.lobject(oid, mode="rb")
                    try:
                        content_hash = hashlib.sha256()
                        for chunk in iter(lambda: obj.read(1024 * 1024), b""):
                            content_hash.update(chunk)
                        emit(["row", str(oid), [content_hash.hexdigest()]])
                    finally:
                        obj.close()
            continue
        relation = sql.Identifier(schema, table)
        if kind == "S":
            emit(["table", label, ["last_value", "is_called"]])
            with conn.cursor() as cr:
                cr.execute(
                    sql.SQL("SELECT last_value::text,is_called::text FROM {}").format(
                        relation
                    )
                )
                emit(["row", "sequence", cr.fetchone()])
            continue
        fields = sorted(columns)
        # Keep customer values in PostgreSQL. Only identifiers and fixed-size
        # fingerprints cross the process boundary, including inline binaries.
        hashes = [
            sql.SQL("encode(sha256({}), 'hex')").format(
                sql.Identifier(k)
                if label == "ir_attachment" and k == "db_datas"
                else sql.SQL("convert_to({}::text,'UTF8')").format(sql.Identifier(k))
            )
            for k in fields
        ]
        key = (
            sql.SQL("t.id::text")
            if "id" in fields
            else sql.SQL("encode(sha256(convert_to(to_jsonb(t)::text,'UTF8')),'hex')")
        )
        extra = sql.SQL("")
        is_attachment = label == "ir_attachment"
        if is_attachment:
            extra = sql.SQL(
                ",store_fname,checksum,type,file_size,octet_length(db_datas),url"
            )
        query = sql.SQL(
            'SELECT {} COLLATE "C", ARRAY[{}]::text[] {} FROM {} t ORDER BY 1'
        ).format(key, sql.SQL(",").join(hashes), extra, relation)
        emit(["table", label, fields + (["@bytes"] if is_attachment else [])])
        with conn.cursor(name="oduflow_inventory") as rows:
            rows.itersize = 128
            rows.execute(query)
            for record in rows:
                values = record[1]
                if is_attachment:
                    values.append(
                        attachment_content(
                            conn, root, record, values[fields.index("db_datas")]
                        )
                    )
                emit(["row", record[0], values])
    emit(["end"])


def main(db: str) -> None:
    import psycopg2
    from odoo.tools import config

    config.parse_config(["-c", "/etc/odoo/odoo.conf"])
    root = Path(config.filestore(db))
    mount = Path("/var/lib/odoo/.local/share/Odoo/filestore") / db
    if not root.is_dir() or not mount.samefile(root):
        raise ValueError(
            "The configured Odoo filestore does not match the mounted upgrade copy"
        )
    with psycopg2.connect(
        dbname=db,
        host=os.environ["HOST"],
        user=os.environ["USER"],
        password=os.environ["PASSWORD"],
    ) as conn:
        conn.set_session(readonly=True, isolation_level="REPEATABLE READ")
        with gzip.GzipFile(
            fileobj=sys.stdout.buffer, mode="wb", compresslevel=1, mtime=0
        ) as out:
            inventory(conn, db, out, root)


if __name__ == "__main__":
    main(sys.argv[1])

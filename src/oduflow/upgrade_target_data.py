"""Records the clean target declares, compared with the source database.

The first half is an inventory of the stock data files of the target image. It
runs inside that image (``python3 -c`` with this file's source and module names
as arguments, network disabled) and also next to the upgrade runner, so it uses
the standard library only. It reads manifests and data files and never imports
an addon.

The second half compares that inventory with read-only queries of the source
template. It finds the conflicts that a 19 to 20 rehearsal hit only while the
target data was loading: an XML ID whose model changed, an action path claimed
by a different record, a view that became a root template while the loader kept
its old parent, and rows that still point to stock views which the target no
longer defines.
"""

from __future__ import annotations

import ast
import csv
import json
import re
import sys
import xml.etree.ElementTree as ElementTree
from collections.abc import Callable, Iterable
from pathlib import Path
from typing import Any

# Older element shortcuts that create records, with the model they create.
SHORTCUTS = {
    "act_window": "ir.actions.act_window",
    "report": "ir.actions.report",
}
DATA_ROOTS = {"odoo", "openerp", "data"}
_EVAL_REF = re.compile(r"""ref\(\s*['"]([\w.]+)['"]\s*\)""")


def _qualify(module: str, ident: str) -> str:
    return ident if "." in ident else f"{module}.{ident}"


class _Inventory:
    def __init__(self) -> None:
        self.records: dict[str, str] = {}
        # xmlid -> parent XML ID; "" when the data clears it; None when no
        # declaration writes inherit_id, so an update keeps the old parent.
        self.views: dict[str, str | None] = {}
        self.paths: dict[str, str] = {}
        self.issues: list[str] = []

    def declare(self, xmlid: str, model: str) -> None:
        self.records.setdefault(xmlid, model)

    def view(self, xmlid: str, parent: str | None) -> None:
        # A declaration that names a parent wins over one that clears it,
        # which wins over one that does not write inherit_id at all.
        current = self.views.get(xmlid)
        if (
            xmlid not in self.views
            or (parent and not current)
            or (parent == "" and current is None)
        ):
            self.views[xmlid] = parent

    def record(self, module: str, element: ElementTree.Element) -> None:
        ident, model = element.get("id"), element.get("model")
        if not ident or not model:
            return
        xmlid = _qualify(module, ident)
        self.declare(xmlid, model)
        parent: str | None = None
        for field in element.findall("field"):
            name = field.get("name")
            if model == "ir.ui.view" and name == "inherit_id":
                ref = field.get("ref") or ""
                if not ref and (match := _EVAL_REF.search(field.get("eval", ""))):
                    ref = match.group(1)
                parent = _qualify(module, ref) if ref else ""
            elif model.startswith("ir.actions.") and name == "path":
                if field.text and field.text.strip():
                    self.paths.setdefault(field.text.strip(), xmlid)
            for child in field.findall("record"):
                self.record(module, child)
        if model == "ir.ui.view":
            self.view(xmlid, parent)

    def template(self, module: str, element: ElementTree.Element) -> None:
        ident = element.get("id") or element.get("t-name")
        if not ident:
            return
        xmlid = _qualify(module, ident)
        if module.startswith("theme_"):
            self.declare(xmlid, "theme.ir.ui.view")
            return
        self.declare(xmlid, "ir.ui.view")
        inherit = element.get("inherit_id")
        self.view(xmlid, _qualify(module, inherit) if inherit else None)

    def menu(self, module: str, element: ElementTree.Element) -> None:
        if element.get("id"):
            self.declare(_qualify(module, element.get("id", "")), "ir.ui.menu")
        for child in element.findall("menuitem"):
            self.menu(module, child)

    def walk(self, module: str, root: ElementTree.Element) -> None:
        for element in root:
            tag = element.tag
            if tag in DATA_ROOTS:
                self.walk(module, element)
            elif tag == "record":
                self.record(module, element)
            elif tag == "template":
                self.template(module, element)
            elif tag == "menuitem":
                self.menu(module, element)
            elif tag in SHORTCUTS and element.get("id"):
                self.declare(_qualify(module, element.get("id", "")), SHORTCUTS[tag])
            elif tag == "asset" and element.get("id"):
                model = "theme.ir.asset" if module.startswith("theme_") else "ir.asset"
                self.declare(_qualify(module, element.get("id", "")), model)

    def load(self, module: str, root: Path) -> list[str]:
        """Read one module's data files and return its dependencies."""
        manifest = root / "__manifest__.py"
        if not manifest.is_file():
            manifest = root / "__openerp__.py"
        try:
            info = ast.literal_eval(manifest.read_text(encoding="utf-8"))
        except (OSError, ValueError, SyntaxError) as exc:
            self.issues.append(f"{module}: invalid manifest ({type(exc).__name__})")
            return []
        files = [
            *info.get("data", []),
            *info.get("init_xml", []),
            *info.get("update_xml", []),
        ]
        for name in files:
            path = root / name
            try:
                if name.endswith(".xml"):
                    self.walk(module, ElementTree.parse(path).getroot())
                elif name.endswith(".csv"):
                    model = path.stem.split("-")[0]
                    with path.open(newline="", encoding="utf-8") as stream:
                        for row in csv.DictReader(stream):
                            if row.get("id"):
                                self.declare(_qualify(module, row["id"]), model)
            except (OSError, ElementTree.ParseError, csv.Error, UnicodeError) as exc:
                self.issues.append(
                    f"{module}/{name}: unreadable ({type(exc).__name__})"
                )
        return [str(name) for name in info.get("depends", [])]


def inventory(roots: Iterable[Path], modules: Iterable[str]) -> dict[str, Any]:
    """Records, view parents and action paths declared by stock data files.

    Dependencies are followed, because a module the target adds as a new
    dependency is installed by the same update and loads its data too.
    """
    roots = list(roots)
    found = _Inventory()
    parsed: set[str] = set()
    pending = sorted(set(modules), reverse=True)
    while pending:
        module = pending.pop()
        if module in parsed or not re.fullmatch(r"[A-Za-z0-9_]+", module):
            continue
        path = next(
            (
                Path(root, module)
                for root in roots
                if Path(root, module, "__manifest__.py").is_file()
                or Path(root, module, "__openerp__.py").is_file()
            ),
            None,
        )
        if path is None:
            continue
        parsed.add(module)
        pending.extend(found.load(module, path))
    return {
        "modules": sorted(parsed),
        "records": found.records,
        "views": found.views,
        "paths": found.paths,
        "issues": found.issues,
    }


def image_inventory(modules: Iterable[str]) -> dict[str, Any]:
    """Inventory of the Odoo installed in the running interpreter's image."""
    import odoo.addons  # noqa: PLC0415

    return inventory((Path(p) for p in odoo.addons.__path__), modules)


# Source queries. Each returns one JSON value from the read-only template or
# copy; jsonb keeps it on one output line for psql. Reflection rows (models,
# fields, modules) never come from data files.
INSTALLED = "SELECT name FROM ir_module_module WHERE state='installed'"
XMLIDS = f"""SELECT coalesce(jsonb_object_agg(d.module || '.' || d.name, d.model), '{{}}')
    FROM ir_model_data d WHERE d.module IN ({INSTALLED}) AND d.model NOT IN
    ('ir.model', 'ir.model.fields', 'ir.model.fields.selection',
     'ir.model.constraint', 'ir.model.relation', 'ir.module.module')"""
HAS_ACTION_PATHS = """SELECT EXISTS (SELECT FROM pg_attribute
    WHERE attrelid = 'ir_actions'::regclass AND attname = 'path'
    AND NOT attisdropped)"""
# ir_actions is the parent of every action table, so this covers all types.
ACTION_PATHS = """SELECT coalesce(jsonb_agg(jsonb_build_array(a.path, a.type,
    (SELECT d.module || '.' || d.name FROM ir_model_data d
     WHERE d.model = a.type AND d.res_id = a.id ORDER BY d.id LIMIT 1))
    ORDER BY a.path, a.id), '[]')
    FROM ir_actions a WHERE a.path IS NOT NULL"""
_VIEW_XMLID = """(SELECT d.module || '.' || d.name FROM ir_model_data d
    WHERE d.model = 'ir.ui.view' AND d.res_id = {} ORDER BY d.id LIMIT 1)"""
INHERITED_VIEWS = f"""SELECT coalesce(jsonb_agg(jsonb_build_array(v.id,
    {_VIEW_XMLID.format("v.id")}, v.key, {_VIEW_XMLID.format("v.inherit_id")},
    v.mode, v.active) ORDER BY v.id), '[]')
    FROM ir_ui_view v WHERE v.inherit_id IS NOT NULL"""
# Columns whose foreign key keeps a referenced view from being deleted. The
# loader removes a stock view the target no longer declares; such a reference
# makes that cleanup fail. A view's own parent link is left to view unlink.
VIEW_FOREIGN_KEYS = """SELECT coalesce(jsonb_agg(jsonb_build_array(
    c.conrelid::regclass::text, a.attname) ORDER BY c.conrelid::regclass::text,
    a.attname), '[]')
    FROM pg_constraint c JOIN pg_attribute a
      ON a.attrelid = c.conrelid AND a.attnum = c.conkey[1]
    WHERE c.contype = 'f' AND c.confrelid = 'ir_ui_view'::regclass
      AND c.confdeltype IN ('r', 'a') AND cardinality(c.conkey) = 1
      AND NOT (c.conrelid = 'ir_ui_view'::regclass AND a.attname = 'inherit_id')
      AND EXISTS (SELECT FROM pg_attribute i WHERE i.attrelid = c.conrelid
                  AND i.attname = 'id' AND NOT i.attisdropped)"""
_IDENTIFIER = re.compile(r"[a-z_][a-z0-9_]{0,62}")


def view_references_sql(table: str, column: str) -> str:
    """Rows of *table* whose *column* holds a stock view, with the view XML ID."""
    if not (_IDENTIFIER.fullmatch(table) and _IDENTIFIER.fullmatch(column)):
        raise ValueError("Unexpected identifier")
    return f"""SELECT coalesce(jsonb_agg(jsonb_build_array(t.id,
        d.module || '.' || d.name, d.noupdate) ORDER BY t.id), '[]')
        FROM "{table}" t JOIN ir_model_data d
          ON d.model = 'ir.ui.view' AND d.res_id = t."{column}"
        WHERE d.module IN ({INSTALLED})"""


def source_data(query: Callable[[str], Any]) -> dict[str, Any]:
    """Collect what compare() needs from the source database."""
    references = []
    for table, column in query(VIEW_FOREIGN_KEYS):
        if _IDENTIFIER.fullmatch(table) and _IDENTIFIER.fullmatch(column):
            for row_id, view, noupdate in query(view_references_sql(table, column)):
                references.append([table, column, row_id, view, noupdate])
    return {
        "records": query(XMLIDS),
        "paths": query(ACTION_PATHS) if query(HAS_ACTION_PATHS) else [],
        "views": query(INHERITED_VIEWS),
        "references": references,
    }


def root_views(target: dict[str, Any]) -> set[str]:
    """Target views that no declaration gives a parent.

    Loading such a view writes neither inherit_id nor mode, so a database
    whose copy of it still extends another view keeps that parent.
    """
    parsed = set(target["modules"])
    return {
        xmlid
        for xmlid, parent in target["views"].items()
        if parent is None
        and xmlid.split(".", 1)[0] in parsed
        and target["records"].get(xmlid) == "ir.ui.view"
    }


def stale_parents(views: list[list[Any]], roots: set[str]) -> list[dict[str, Any]]:
    """Source views that keep a parent although the target declares a root.

    Website copies of a stock template carry its XML ID in ``key`` only. A
    merged module's view is a different record from the receiver's view of
    the same name, so names are not translated through module mappings.
    """
    found = []
    for view_id, xmlid, key, parent, mode, active in views:
        target = next((n for n in (xmlid, key) if n and n in roots), None)
        if target:
            found.append(
                {
                    "id": view_id,
                    "xmlid": xmlid,
                    "key": key,
                    "target": target,
                    "parent": parent,
                    "mode": mode,
                    "active": active,
                }
            )
    return found


def compare(
    target: dict[str, Any], source: dict[str, Any], catalog: dict[str, Any]
) -> dict[str, Any]:
    """Conflicts that the target data load would meet in the source database."""
    receivers = {
        **catalog.get("renamed_modules", {}),
        **catalog.get("merged_modules", {}),
    }
    expected = {
        **catalog.get("renamed_models", {}),
        **catalog.get("merged_models", {}),
    }
    moved = catalog.get("moved_xmlids", {})
    records = target["records"]

    def candidates(xmlid: str) -> list[str]:
        module, _, name = xmlid.partition(".")
        names = [xmlid]
        if xmlid in moved:
            names.append(moved[xmlid])
        elif module in receivers:
            names.append(f"{receivers[module]}.{name}")
        return names

    model_changes = []
    for xmlid, model in sorted(source["records"].items()):
        for name in candidates(xmlid):
            new = records.get(name)
            if new and new != model and expected.get(model) != new:
                model_changes.append(
                    {
                        "xmlid": xmlid,
                        "target_xmlid": name,
                        "source_model": model,
                        "target_model": new,
                    }
                )
    path_of = {xmlid: path for path, xmlid in target["paths"].items()}
    path_collisions = []
    for path, model, xmlid in source["paths"]:
        owner = target["paths"].get(path)
        if not owner or owner == xmlid:
            continue
        entry = {
            "path": path,
            "source_xmlid": xmlid,
            "source_model": model,
            "target_xmlid": owner,
            "target_model": records.get(owner),
        }
        if xmlid and owner in candidates(xmlid):
            # Moving the XML ID lets the target data reuse the same record.
            entry["move_xmlid"] = True
        if xmlid in path_of:
            # The target gives the source record another path; the order in
            # which the two modules load decides whether they collide.
            entry["source_target_path"] = path_of[xmlid]
        path_collisions.append(entry)
    parsed = set(target["modules"])
    replaced = catalog.get("replaced_views", {})
    removed_views = []
    for table, column, row_id, view, noupdate in source["references"]:
        module = view.split(".", 1)[0]
        if module not in parsed or view in records or noupdate:
            continue
        entry = {"table": table, "column": column, "id": row_id, "view": view}
        if replaced.get(view) in records:
            entry["replacement"] = replaced[view]
        removed_views.append(entry)
    return {
        "model_changes": model_changes,
        "path_collisions": path_collisions,
        "stale_parents": stale_parents(source["views"], root_views(target)),
        "removed_views": removed_views,
    }


def task_topics(conflicts: dict[str, Any]) -> set[str]:
    """One Beads task per module or table, so a rescan reuses the same tasks."""
    topics = set()
    for item in conflicts.get("model_changes", []):
        topics.add(
            "Migrate records whose XML ID changes model in "
            + item["xmlid"].split(".", 1)[0]
        )
    for item in conflicts.get("path_collisions", []):
        topics.add(
            "Resolve action path collisions in " + item["target_xmlid"].split(".", 1)[0]
        )
    for item in conflicts.get("stale_parents", []):
        topics.add(
            "Detach views that became root templates in "
            + item["target"].split(".", 1)[0]
        )
    for item in conflicts.get("removed_views", []):
        topics.add(f"Repoint {item['table']} references to removed views")
    return topics


if __name__ == "__main__":
    print(json.dumps(image_inventory(sys.argv[1:])))

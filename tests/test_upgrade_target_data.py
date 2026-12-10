"""Target data inventory and its comparison with the source template.

The fixtures reproduce, in miniature, the Odoo 19 → 20 data changes from the
upgrade report in oduflow/oduflow#423.
"""

import json
import subprocess
import sys
from pathlib import Path

import pytest

from oduflow import upgrade_data, upgrades
from oduflow import upgrade_target_data as td

CATALOG = json.loads(
    (upgrades.GUIDES / "mappings" / "19-to-20.json").read_text(encoding="utf-8")
)


def _module(root: Path, name: str, files: dict[str, str], depends=()) -> None:
    folder = root / name
    folder.mkdir(parents=True)
    data = [f for f in files if f.endswith((".xml", ".csv"))]
    manifest = {"name": name, "depends": list(depends), "data": data}
    (folder / "__manifest__.py").write_text(repr(manifest))
    for rel, content in files.items():
        (folder / rel).parent.mkdir(parents=True, exist_ok=True)
        (folder / rel).write_text(content)


@pytest.fixture
def addons20(tmp_path):
    """Odoo 20 shaped stock data for the four reported cases."""
    root = tmp_path / "addons20"
    _module(
        root,
        "base",
        {
            "security/ir.access.csv": "id,name,model_id:id\n"
            "access_res_partner,partner,model_res_partner\n",
        },
    )
    _module(
        root,
        "sale",
        {
            "wizard/accrued.xml": """<odoo>
  <record id="action_accrued_revenue_entry_sale_order_line" model="ir.actions.server">
    <field name="name">Accrued Revenue Entry</field>
    <field name="state">code</field>
  </record>
</odoo>""",
        },
        depends=["base"],
    )
    _module(
        root,
        "payment",
        {
            "views/forms.xml": """<odoo>
  <template id="payment.generic_redirect_form"><form/></template>
</odoo>""",
        },
        depends=["base"],
    )
    _module(
        root,
        "payment_custom",
        {
            "views/templates.xml": """<odoo>
  <template id="payment_custom.token_form" inherit_id="payment.token_form">
    <xpath expr="." position="inside"/>
  </template>
</odoo>""",
        },
        depends=["payment"],
    )
    _module(
        root,
        "website_sale",
        {
            "views/category.xml": """<odoo>
  <record id="product_attribute_category_tree_view" model="ir.ui.view">
    <field name="model">product.attribute.category</field>
    <field name="arch" type="xml"><list><field name="inherit_id"/></list></field>
  </record>
  <record id="product_attribute_category_action" model="ir.actions.act_window">
    <field name="res_model">product.attribute.category</field>
    <field name="path">attribute-categories</field>
  </record>
  <menuitem id="menu_catalog" name="Catalog">
    <menuitem id="menu_attribute_category_action"
              action="product_attribute_category_action"/>
  </menuitem>
</odoo>""",
            "templates/cart.xml": """<odoo>
  <template id="website_sale.cart_lines">
    <div><t t-call="website_sale.suggested_products_list"/></div>
  </template>
  <template id="website_sale.suggested_products_list" name="Accessories">
    <h5>Suggested accessories</h5>
  </template>
  <template id="cart_summary" inherit_id="website_sale.cart_lines" primary="True">
    <xpath expr="." position="inside"/>
  </template>
  <record id="cleared_view" model="ir.ui.view">
    <field name="inherit_id" eval="False"/>
  </record>
  <record id="eval_child" model="ir.ui.view">
    <field name="inherit_id" eval="ref('website_sale.cart_lines')"/>
  </record>
</odoo>""",
        },
        depends=["payment", "website_new_dependency"],
    )
    _module(
        root,
        "website_new_dependency",
        {
            "data/data.xml": """<odoo><data noupdate="1">
  <record id="new_root" model="ir.ui.view"><field name="name">x</field></record>
  <record id="order" model="sale.order">
    <field name="order_line">
      <record id="nested_line" model="sale.order.line"/>
    </field>
  </record>
</data></odoo>""",
        },
    )
    return root


def _source() -> dict:
    """What the source queries return for a stock Odoo 19 storefront."""
    return {
        "records": {
            "sale.action_accrued_revenue_entry_sale_order_line": "ir.actions.act_window",
            "base.access_res_partner": "ir.model.access",
            "website_sale.suggested_products_list": "ir.ui.view",
            "website_sale_comparison.product_attribute_category_action": "ir.actions.act_window",
            "website_sale_comparison.product_attribute_category_tree_view": "ir.ui.view",
        },
        "paths": [
            [
                "attribute-categories",
                "ir.actions.act_window",
                "website_sale_comparison.product_attribute_category_action",
            ],
            ["custom-path", "ir.actions.act_window", None],
        ],
        "views": [
            # id, xmlid, key, parent, mode, active
            [
                7,
                "website_sale.suggested_products_list",
                "website_sale.suggested_products_list",
                "website_sale.cart_lines",
                "extension",
                True,
            ],
            # A website-specific copy has the key but no XML ID.
            [
                8,
                None,
                "website_sale.suggested_products_list",
                "website_sale.cart_lines",
                "extension",
                True,
            ],
            [
                9,
                "website_sale.cart_summary",
                None,
                "website_sale.cart_lines",
                "primary",
                True,
            ],
        ],
        "references": [
            # table, column, row id, view XML ID, view noupdate
            [
                "payment_provider",
                "redirect_form_view_id",
                1,
                "payment_custom.redirect_form",
                False,
            ],
            [
                "payment_provider",
                "redirect_form_view_id",
                2,
                "payment_custom.redirect_form",
                False,
            ],
            [
                "payment_provider",
                "inline_form_view_id",
                3,
                "payment_custom.kept_by_noupdate",
                True,
            ],
            [
                "payment_provider",
                "redirect_form_view_id",
                4,
                "payment.generic_redirect_form",
                False,
            ],
            [
                "payment_provider",
                "redirect_form_view_id",
                5,
                "custom_module.form",
                False,
            ],
        ],
    }


def test_inventory_reads_stock_data_like_the_loader(addons20):
    found = td.inventory([addons20], ["website_sale", "sale", "unknown", "bad name!"])

    # Dependencies the target adds are read too; unknown modules are skipped.
    assert "website_new_dependency" in found["modules"]
    assert "payment" in found["modules"] and "unknown" not in found["modules"]
    records = found["records"]
    assert records["sale.action_accrued_revenue_entry_sale_order_line"] == (
        "ir.actions.server"
    )
    assert records["base.access_res_partner"] == "ir.access"
    assert records["website_sale.menu_attribute_category_action"] == "ir.ui.menu"
    assert records["website_new_dependency.nested_line"] == "sale.order.line"
    assert found["paths"] == {
        "attribute-categories": "website_sale.product_attribute_category_action"
    }
    views = found["views"]
    # A <template> without inherit_id writes no parent: an update keeps the old one.
    assert views["website_sale.suggested_products_list"] is None
    assert views["website_sale.cart_summary"] == "website_sale.cart_lines"
    assert views["website_sale.eval_child"] == "website_sale.cart_lines"
    assert views["website_sale.cleared_view"] == ""
    # An <field name="inherit_id"> inside an arch is not the view's own parent.
    assert views["website_sale.product_attribute_category_tree_view"] is None
    assert found["issues"] == []
    assert td.root_views(found) >= {
        "website_sale.suggested_products_list",
        "website_sale.cart_lines",
    }
    assert "website_sale.cleared_view" not in td.root_views(found)


def test_inventory_reports_unreadable_files(tmp_path):
    _module(tmp_path, "broken", {"views/x.xml": "<odoo><record"})
    (tmp_path / "bad").mkdir()
    (tmp_path / "bad" / "__manifest__.py").write_text("{")
    found = td.inventory([tmp_path], ["broken", "bad"])
    assert found["issues"] == [
        "bad: invalid manifest (SyntaxError)",
        "broken/views/x.xml: unreadable (ParseError)",
    ]


def test_compare_finds_the_four_reported_conflicts(addons20):
    target = td.inventory([addons20], ["website_sale", "sale", "payment_custom"])
    result = td.compare(target, _source(), CATALOG)

    # sale · load: the accrued revenue action became a server action.
    assert result["model_changes"] == [
        {
            "xmlid": "sale.action_accrued_revenue_entry_sale_order_line",
            "target_xmlid": "sale.action_accrued_revenue_entry_sale_order_line",
            "source_model": "ir.actions.act_window",
            "target_model": "ir.actions.server",
        }
    ]
    # website_sale · load: the merged comparison action keeps its path.
    assert result["path_collisions"] == [
        {
            "path": "attribute-categories",
            "source_xmlid": "website_sale_comparison.product_attribute_category_action",
            "source_model": "ir.actions.act_window",
            "target_xmlid": "website_sale.product_attribute_category_action",
            "target_model": "ir.actions.act_window",
            "move_xmlid": True,
        }
    ]
    # website_sale · restore: the stock view and its website copy keep a parent.
    assert [(v["id"], v["target"]) for v in result["stale_parents"]] == [
        (7, "website_sale.suggested_products_list"),
        (8, "website_sale.suggested_products_list"),
    ]
    # payment · end: two providers point at a form the target removes.
    assert result["removed_views"] == [
        {
            "table": "payment_provider",
            "column": "redirect_form_view_id",
            "id": row,
            "view": "payment_custom.redirect_form",
            "replacement": "payment.generic_redirect_form",
        }
        for row in (1, 2)
    ]
    assert td.task_topics(result) == {
        "Migrate records whose XML ID changes model in sale",
        "Resolve action path collisions in website_sale",
        "Detach views that became root templates in website_sale",
        "Repoint payment_provider references to removed views",
    }


def test_compare_skips_expected_changes_and_flags_repathed_sources(addons20):
    target = td.inventory([addons20], ["website_sale"])
    target["paths"]["new-path"] = "sale.kept_action"
    source = {
        # ir.model.access → ir.access is a catalogued model merge.
        "records": {"base.access_res_partner": "ir.model.access"},
        "paths": [
            [
                "attribute-categories",
                "ir.actions.act_window",
                "website_sale.product_attribute_category_action",
            ],
            ["attribute-categories", "ir.actions.act_window", "sale.kept_action"],
        ],
        "views": [],
        "references": [],
    }
    result = td.compare(target, source, CATALOG)
    assert result["model_changes"] == []
    assert result["path_collisions"] == [
        {
            "path": "attribute-categories",
            "source_xmlid": "sale.kept_action",
            "source_model": "ir.actions.act_window",
            "target_xmlid": "website_sale.product_attribute_category_action",
            "target_model": "ir.actions.act_window",
            "source_target_path": "new-path",
        }
    ]


def test_source_data_queries_only_safe_identifiers():
    seen = []

    def query(sql):
        seen.append(sql)
        if sql == td.VIEW_FOREIGN_KEYS:
            return [
                ["payment_provider", "redirect_form_view_id"],
                ['"Odd"', "x"],
                ["public.other", "view_id"],
            ]
        if sql == td.HAS_ACTION_PATHS:
            return False
        if sql == td.XMLIDS:
            return {"base.main_company": "res.company"}
        if sql == td.INHERITED_VIEWS:
            return []
        assert '"payment_provider" t' in sql and 't."redirect_form_view_id"' in sql
        return [[1, "payment_custom.redirect_form", False]]

    data = td.source_data(query)
    assert data["paths"] == [] and td.ACTION_PATHS not in seen
    assert data["references"] == [
        [
            "payment_provider",
            "redirect_form_view_id",
            1,
            "payment_custom.redirect_form",
            False,
        ]
    ]
    with pytest.raises(ValueError):
        td.view_references_sql('x"; DROP TABLE y; --', "id")


def test_runner_check_names_views_that_kept_their_parent(addons20):
    inventory = td.inventory([addons20], ["website_sale"])
    views = _source()["views"]
    stale = upgrade_data.stale_views(
        {td.INHERITED_VIEWS: views}.__getitem__, td, inventory
    )
    assert [v["id"] for v in stale] == [7, 8]
    fixed = [v for v in views if v[0] == 9]
    assert (
        upgrade_data.stale_views({td.INHERITED_VIEWS: fixed}.__getitem__, td, inventory)
        == []
    )


def test_after_checks_add_the_view_check(addons20, capsys):
    inventory = td.inventory([addons20], ["website_sale"])
    values = {
        upgrade_data.ODISHA: {"states": [], "new": None},
        upgrade_data.MODULES: {"website_sale": "20.0.1.0"},
        td.INHERITED_VIEWS: _source()["views"],
    }

    class Image:
        INHERITED_VIEWS = td.INHERITED_VIEWS
        stale_parents = staticmethod(td.stale_parents)
        root_views = staticmethod(td.root_views)

        @staticmethod
        def image_inventory(modules):
            assert list(modules) == ["website_sale"]
            return inventory

    before = {"base": {"states": []}}
    checks = upgrade_data.after_checks(values.__getitem__, before, Image)
    assert checks == {"base": True, "views": False}
    assert "website_sale.suggested_products_list" in capsys.readouterr().out
    # Attempts launched before the runner shipped the inventory skip the check.
    assert upgrade_data.after_checks(values.__getitem__, before, None) == {"base": True}

    class Broken(Image):
        @staticmethod
        def image_inventory(modules):
            raise ImportError("odoo")

    assert upgrade_data.after_checks(values.__getitem__, before, Broken) == {
        "base": True
    }
    assert "View check unavailable" in capsys.readouterr().out


def test_inventory_runs_as_a_standalone_script(addons20, tmp_path):
    """The preflight passes this file to python3 -c inside the target image."""
    package = tmp_path / "fake" / "odoo" / "addons"
    package.mkdir(parents=True)
    (package.parent / "__init__.py").write_text("")
    (package / "__init__.py").write_text(f"__path__ = [{str(addons20)!r}]\n")
    output = subprocess.run(
        [sys.executable, "-c", Path(td.__file__).read_text(), "sale"],
        capture_output=True,
        check=True,
        text=True,
        env={"PYTHONPATH": str(tmp_path / "fake")},
    ).stdout
    assert json.loads(output)["modules"] == ["base", "sale"]


def test_guide_lists_stock_data_changes_by_module():
    guide = upgrades.guide(19, 20, "website_sale")
    assert (
        "moved_xmlids: website_sale_comparison.product_attribute_category_action"
        " → website_sale.product_attribute_category_action"
    ) in guide
    assert (
        "detached_views: website_sale.suggested_products_list no longer extends"
        " website_sale.cart_lines"
    ) in guide
    assert "- changed_xmlid_models:" not in guide
    sale = upgrades.guide(19, 20, "sale")
    assert (
        "changed_xmlid_models: sale.action_accrued_revenue_entry_sale_order_line:"
        " ir.actions.act_window → ir.actions.server"
    ) in sale
    payment = upgrades.guide(19, 20, "payment_custom")
    assert (
        "replaced_views: payment_custom.redirect_form → payment.generic_redirect_form"
        in payment
    )
    assert "Stock data changes:\n- " not in upgrades.guide(18, 19)

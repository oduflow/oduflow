"""The 19 to 20 field-move checks and guide mappings on real PostgreSQL.

Opt-in: set ODUFLOW_TEST_POSTGRES_DSN to a disposable database, for example
``host=/tmp port=5432 dbname=postgres user=postgres``. Each test builds the
19 layout in a private schema inside one transaction and rolls it back.

The fixture stands in for an Odoo update: it creates the target columns with
the values a target module load leaves (default review state, computed routing
pairs, conflicting target values), runs the SQL mappings published in the
19-to-20 guide, then drops the source columns as the end of the update does.
"""

from __future__ import annotations

import os
import re
import uuid
from pathlib import Path

import pytest

from oduflow import upgrade_data as data

DSN = os.environ.get("ODUFLOW_TEST_POSTGRES_DSN", "")

GUIDE = (
    Path(data.__file__).parent / "templates" / "upgrade_guides" / "19-to-20.md"
).read_text()
MAPPINGS = {
    module: sql
    for sql, module in re.findall(r"```sql\n(-- (\w+): .*?)```", GUIDE, re.S)
}

SOURCE = """
CREATE TABLE ir_model_fields (id serial PRIMARY KEY, model varchar, name varchar);
CREATE TABLE ir_model_fields_selection (
    id serial PRIMARY KEY, field_id int, value varchar);
CREATE TABLE res_country_state (id serial PRIMARY KEY, country_id int, code varchar);
CREATE TABLE res_country (id serial PRIMARY KEY, code varchar);
CREATE TABLE ir_model_data (
    id serial PRIMARY KEY, module varchar, name varchar, model varchar, res_id int);
CREATE TABLE account_move (id int PRIMARY KEY, checked boolean);
CREATE TABLE res_bank (id int PRIMARY KEY, name varchar NOT NULL, bic varchar);
CREATE TABLE res_partner_bank (id int PRIMARY KEY, bank_id int);
CREATE TABLE res_partner (
    id int PRIMARY KEY, peppol_eas varchar, peppol_endpoint varchar);

-- 1 checked, 2 unchecked, 3 checked and supervised by the target load,
-- 4 never computed (NULL), 5 unchecked and supervised by the target load.
INSERT INTO account_move VALUES (1, true), (2, false), (3, true), (4, NULL), (5, false);
-- 11 lower-case BIC, 12 no BIC, 13 the target load sets a different name,
-- 14 no bank at all.
INSERT INTO res_bank VALUES
    (1, 'First Bank', 'bnkaaa22'), (2, 'Second Bank', NULL), (3, 'Third Bank', 'CCCCDEFF');
INSERT INTO res_partner_bank VALUES (11, 1), (12, 2), (13, 3), (14, NULL);
-- 21 valid pair with an empty target, 22 the target computes the same pair,
-- 23 the target computes a different pair, 24 scheme outside the target
-- selection, 25 scheme without an endpoint.
INSERT INTO res_partner VALUES
    (21, '0208', '0123456789'), (22, '9925', 'BE0123456789'),
    (23, '0088', '5790000435968'), (24, 'ZZZZ', 'ABC1'), (25, '0208', NULL);
"""

# What a target module load leaves behind before the post-migrations run.
TARGET_LOAD = """
ALTER TABLE account_move ADD COLUMN review_state varchar NOT NULL DEFAULT 'no_review';
UPDATE account_move SET review_state = 'supervised' WHERE id IN (3, 5);
ALTER TABLE res_partner_bank ADD COLUMN bank_name varchar, ADD COLUMN bank_bic varchar;
UPDATE res_partner_bank SET bank_name = 'Renamed Bank' WHERE id = 13;
ALTER TABLE res_partner
    ADD COLUMN routing_scheme varchar, ADD COLUMN routing_endpoint varchar;
UPDATE res_partner SET routing_scheme = '9925', routing_endpoint = 'BE0123456789'
    WHERE id IN (22, 23);
INSERT INTO ir_model_fields (id, model, name) VALUES (1, 'res.partner', 'routing_scheme');
INSERT INTO ir_model_fields_selection (field_id, value)
    VALUES (1, '0088'), (1, '0208'), (1, '9925');
"""

# The end of the update drops what the target no longer declares.
CLEANUP = """
ALTER TABLE account_move DROP COLUMN checked;
ALTER TABLE res_partner_bank DROP COLUMN bank_id;
DROP TABLE res_bank;
ALTER TABLE res_partner DROP COLUMN peppol_eas, DROP COLUMN peppol_endpoint;
"""


@pytest.fixture
def cr():
    if not DSN:
        pytest.skip("ODUFLOW_TEST_POSTGRES_DSN not set")
    psycopg2 = pytest.importorskip("psycopg2")
    conn = psycopg2.connect(DSN)
    try:
        with conn.cursor() as cursor:
            schema = "oduflow_upgrade_" + uuid.uuid4().hex[:12]
            cursor.execute(f"CREATE SCHEMA {schema}")
            cursor.execute(f"SET LOCAL search_path TO {schema}")
            cursor.execute(SOURCE)
            yield cursor
    finally:
        conn.rollback()
        conn.close()


def _query(cr):
    def query(sql):
        cr.execute(sql)
        return cr.fetchone()[0]

    return query


def _migrate(cr, *modules):
    cr.execute(TARGET_LOAD)
    for module in modules:
        cr.execute(MAPPINGS[module])
    cr.execute(CLEANUP)


def test_guide_publishes_one_mapping_per_field_move():
    assert set(MAPPINGS) == {"account", "base", "account_edi_ubl_cii"}


def test_source_baseline_holds_ids_and_digests(cr):
    before = data.snapshot(_query(cr), {"base": "19.0.1.3", "account": "19.0.1.4"})
    assert before["account_review"] == {
        "checked": [1, 3],
        "unchecked": [2, 4, 5],
        "supervised": [],
    }
    assert set(before["partner_bank"]) == {"11", "12", "13"}
    assert before["partner_bank"]["12"][1] is None
    assert set(before["peppol_routing"]) == {"21", "22", "23", "24"}
    assert before["peppol_routing"]["21"][0] == "0208"
    for text in ("First Bank", "BNKAAA22", "0123456789"):
        assert text not in str(before)


def test_guide_mappings_pass_and_keep_conflicts_visible(cr):
    query = _query(cr)
    before = data.snapshot(query, {})
    _migrate(cr, "account", "base", "account_edi_ubl_cii")

    cr.execute("SELECT id, review_state FROM account_move ORDER BY id")
    assert cr.fetchall() == [
        (1, "reviewed"),
        (2, "no_review"),
        (3, "supervised"),  # the target state wins over checked
        (4, "no_review"),
        (5, "supervised"),
    ]
    cr.execute("SELECT id, bank_name, bank_bic FROM res_partner_bank ORDER BY id")
    assert cr.fetchall() == [
        (11, "First Bank", "BNKAAA22"),
        (12, "Second Bank", None),
        (13, "Renamed Bank", "CCCCDEFF"),  # not overwritten
        (14, None, None),
    ]
    cr.execute(
        "SELECT id, routing_scheme, routing_endpoint FROM res_partner ORDER BY id"
    )
    assert cr.fetchall() == [
        (21, "0208", "0123456789"),
        (22, "9925", "BE0123456789"),
        (23, "9925", "BE0123456789"),  # computed pair kept
        (24, None, None),  # unsupported scheme not copied
        (25, None, None),
    ]

    details: dict = {}
    checks = data.verify(query, before, details)
    assert checks == {
        "base": True,
        "account_review": True,
        "partner_bank": False,
        "peppol_routing": False,
    }
    assert details == {
        "partner_bank": {"conflict": [13]},
        "peppol_routing": {
            "unsupported": [24],
            "conflict": [23],
            "unsupported_schemes": ["ZZZZ"],
        },
    }


def test_checks_fail_when_the_mappings_are_skipped(cr):
    query = _query(cr)
    before = data.snapshot(query, {})
    _migrate(cr)
    details: dict = {}
    assert data.verify(query, before, details) == {
        "base": True,
        "account_review": False,
        "partner_bank": False,
        "peppol_routing": False,
    }
    assert details["account_review"] == {"checked_not_reviewed": [1]}
    assert details["partner_bank"] == {"empty": [11, 12, 13]}
    assert details["peppol_routing"]["empty"] == [21]


def test_a_supervised_source_state_survives_only_the_guarded_mapping(cr):
    cr.execute(
        "ALTER TABLE account_move ADD COLUMN review_state varchar;"
        "UPDATE account_move SET review_state = 'supervised' WHERE id = 3"
    )
    query = _query(cr)
    before = data.snapshot(query, {})
    assert before["account_review"]["supervised"] == [3]
    cr.execute(
        "ALTER TABLE account_move ALTER COLUMN review_state SET DEFAULT 'no_review';"
        "UPDATE account_move SET review_state = 'no_review' WHERE review_state IS NULL;"
    )
    cr.execute("SAVEPOINT guarded")
    cr.execute(MAPPINGS["account"])
    assert data.verify(query, before)["account_review"] is True

    cr.execute("ROLLBACK TO SAVEPOINT guarded")
    cr.execute("UPDATE account_move SET review_state = 'reviewed' WHERE checked")
    details: dict = {}
    assert data.verify(query, before, details)["account_review"] is False
    assert details["account_review"] == {"supervised_lost": [3]}

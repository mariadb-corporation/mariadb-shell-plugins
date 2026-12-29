# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is designed to work with certain software (including
# but not limited to OpenSSL) that is licensed under separate terms, as
# designated in a particular file or component or in included license
# documentation.  The authors of MySQL hereby grant you an additional
# permission to link the program and your derivative works with the
# separately licensed software that they have either included with
# the program or referenced in the documentation.
#
# This program is distributed in the hope that it will be useful,  but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,

"""Two versions of a schema compared: lib/schema_diff.py (two catalogs
compared), live_schema.live_catalog (the server's catalog) and
lib/live_compare.py (the sides to compare).

The tests against the sandbox need the mariadb-lsp binary, which reads both
sides (MSM_TEST_LSP names one, the binary or its folder, else the binaries
msm would find are tried).
"""

import copy

import pytest

from msm_plugin.lib import diagrams, live_compare, live_schema, lsp, management, modeling
from msm_plugin.lib import references
from msm_plugin.lib import schema_diff
from msm_plugin.lib.management import create_schema_project_folder
from msm_plugin.tests.unit import helpers

LSP = helpers.find_test_lsp(lambda binary: "column_types" in lsp.outline_features(binary))
needs_lsp = pytest.mark.skipif(
    LSP is None, reason="no mariadb-lsp binary that outlines column types (MSM_TEST_LSP names one)"
)
KEYS = LSP is not None and lsp.keys_canonically(LSP)
needs_keys = pytest.mark.skipif(
    not KEYS, reason="no mariadb-lsp binary with `canonical` (lsp-server #70; MSM_TEST_LSP names one)"
)
needs_partitioning_keys = pytest.mark.skipif(
    not KEYS or "partitioning" not in lsp.canonical_kinds(LSP),
    reason="no mariadb-lsp binary that keys PARTITION BY (lsp-server #72; MSM_TEST_LSP names one)",
)

SCHEMA = "msm_compare_test"

# Written as a person writes it: every kind of object, and what a server
# spells its own way (the normalization guard: a type, default or implied
# object that compares unequal right after a deployment is fixed here)
TABLES_SQL = """
CREATE SEQUENCE IF NOT EXISTS `numbers` START WITH 1000;

CREATE TABLE IF NOT EXISTS `parent` (
    id INT PRIMARY KEY
);

CREATE TABLE IF NOT EXISTS `t` (
    id SERIAL,
    a INT NOT NULL DEFAULT 5 COMMENT 'c',
    b BIGINT UNSIGNED,
    c VARCHAR(10),
    d BOOLEAN DEFAULT TRUE,
    e DECIMAL(10,2) DEFAULT 1.5,
    f JSON,
    g UUID,
    h TIMESTAMP DEFAULT CURRENT_TIMESTAMP ON UPDATE CURRENT_TIMESTAMP,
    i INT AS (a + 1) STORED,
    j INT AS (a * 2),
    k BIT(1) NOT NULL DEFAULT 0,
    p INT,
    s VARCHAR(5) NOT NULL DEFAULT 'x''y',
    n VARCHAR(20) CHARACTER SET latin1 DEFAULT "x",
    en ENUM('a','B') NOT NULL DEFAULT 'a',
    ts DATETIME(6) NOT NULL DEFAULT NOW(6),
    txt TEXT COLLATE utf8mb4_bin,
    FOREIGN KEY (p) REFERENCES parent (id),
    CHECK (a > 0),
    UNIQUE KEY (n, en),
    KEY k2 (n(5) DESC) USING BTREE COMMENT 'ic',
    KEY (c)
) COMMENT 'x';

CREATE TABLE IF NOT EXISTS `child` (
    a_id INT NOT NULL,
    other INT,
    CONSTRAINT fk_child FOREIGN KEY (a_id) REFERENCES parent (id) ON DELETE CASCADE ON UPDATE RESTRICT,
    FOREIGN KEY (other) REFERENCES parent (id) ON DELETE SET NULL
) ENGINE=InnoDB DEFAULT CHARSET=utf8mb4 COLLATE=utf8mb4_bin ROW_FORMAT=DYNAMIC;

CREATE TABLE IF NOT EXISTS `lonely` (
    id INT PRIMARY KEY,
    v INT
);
"""

PROCEDURE_SQL = """CREATE PROCEDURE `p`(IN x INT, OUT y VARCHAR(10))
BEGIN
    -- A comment the server keeps
    SELECT x;
    SET y = 'a';
END"""

OBJECTS_SQL = f"""
DELIMITER %%

CREATE OR REPLACE VIEW `v` AS SELECT id FROM t%%

DROP PROCEDURE IF EXISTS `p`%%
{PROCEDURE_SQL}%%

DROP FUNCTION IF EXISTS `f`%%
CREATE FUNCTION `f`(x INT) RETURNS INT DETERMINISTIC SQL SECURITY INVOKER COMMENT 'fc'
RETURN x * 2%%

DROP TRIGGER IF EXISTS `tr`%%
CREATE TRIGGER `tr` BEFORE INSERT ON `t` FOR EACH ROW SET NEW.a = 1%%

CREATE OR REPLACE EVENT `ev` ON SCHEDULE EVERY 1 DAY DO DELETE FROM lonely%%

DELIMITER ;
"""


# -----------------------------------------------------------------------------
# Two catalogs compared (no server)


@pytest.mark.parametrize("one, other", [
    ("a + 1", "(`a` + 1)"),
    ("A  IN ('x', 'Y')", "`a` in (_utf8mb4'x',_utf8mb4'Y')"),
    ("x != 5", "`x` <> 5"),
    ('JSON_EXTRACT(c, "$.in")', "json_extract(`c`,'$.in')"),
    ("((a))", "a"),
])
def test_an_expression_compares_however_it_is_spelled(one, other):
    assert schema_diff.expression_key(one) == schema_diff.expression_key(other)


@pytest.mark.parametrize("one, other", [
    ("'a'", "'A'"),
    ("(a + 1) * 2", "a + (1 * 2)"),
    ("(a) + (b)", "a + b"),
])
def test_an_expression_that_says_something_else_does_not_compare(one, other):
    assert schema_diff.expression_key(one) != schema_diff.expression_key(other)


@pytest.mark.parametrize("one, other", [
    (None, "NULL"),
    ("CURRENT_TIMESTAMP", "current_timestamp()"),
    ("NOW(6)", "current_timestamp(6)"),
    ("TRUE", "1"),
    ("0", "b'0'"),
    ("1.0", "1"),
    ("'5'", "5"),
    ('"x"', "'x'"),
    ("'x\\'y'", "'x''y'"),
])
def test_a_default_compares_however_it_is_spelled(one, other):
    assert schema_diff._default_key(one) == schema_diff._default_key(other)
    assert schema_diff._default_key(one) != schema_diff._default_key("'other'")


def _table(**members) -> dict:
    return {"name": "t", "options": {}, "columns": [], "indexes": [], "foreign_keys": [],
            "checks": [], "partitioning": None, "system_versioning": False, **members}


def _column(name: str, **members) -> dict:
    return {"name": name, "type": "INT", "column_type": "int(11)", "nullable": True,
            "default": None, **members}


def _catalog(*tables, **kinds) -> dict:
    return {"format": diagrams.CATALOG_FORMAT, "schema": "s", "tables": list(tables),
            "views": [], "routines": [], "triggers": [], "events": [], "sequences": [], **kinds}


def differences(diff: dict) -> list:
    """A comparison's differences, flat: (kind, name, added | dropped), (kind,
    name, member, expected, actual), and for a table's parts (tables, name,
    part, item, added | dropped) and (tables, name, part, item, member,
    expected, actual); `reordered` and options likewise."""
    found = []
    for kind in schema_diff.DIFF_KINDS:
        found += [(kind, name, "added") for name in diff[kind]["added"]]
        found += [(kind, name, "dropped") for name in diff[kind]["dropped"]]
        for changed in diff[kind]["changed"]:
            name = changed["name"]
            if kind != "tables":
                found += [(kind, name, change["member"], change["expected"], change["actual"])
                          for change in changed["changes"]]
                continue
            found += [(kind, name, "options", change["member"], change["expected"], change["actual"])
                      for change in changed["options"]]
            if changed["columns"]["reordered"]:
                found.append((kind, name, "columns", "reordered"))
            for part in schema_diff.TABLE_PARTS:
                found += [(kind, name, part, item, "added") for item in changed[part]["added"]]
                found += [(kind, name, part, item, "dropped") for item in changed[part]["dropped"]]
                found += [
                    (kind, name, part, change["name"], change["member"], change["expected"],
                     change["actual"])
                    for change in changed[part]["changed"]
                ]
    assert diff["equal"] is (not found)
    return found


def test_equal_catalogs_have_no_differences():
    catalog = _catalog(_table(columns=[_column("id")]))
    diff = schema_diff.compare_catalogs(catalog, copy.deepcopy(catalog))
    assert differences(diff) == [] and diff["uncertain"] == []


def test_what_the_server_adds_by_itself_is_no_difference():
    expected = _catalog(_table(
        columns=[_column("id", type="SERIAL", column_type="bigint(20) unsigned", nullable=False,
                         auto_increment=True),
                 _column("doc", type="JSON", column_type="longtext"),
                 _column("p")],
        indexes=[{"name": None, "kind": "index", "columns": ["doc"]}],
        foreign_keys=[{"name": "t_ibfk_1", "generated_name": True, "columns": ["p"],
                       "references": {"schema": None, "table": "parent", "columns": ["id"]},
                       "on_delete": "RESTRICT", "on_update": None}],
        checks=[{"name": None, "expression": "p > 0", "column": None}],
    ))
    actual = _catalog(_table(
        options={"engine": "InnoDB", "charset": "utf8mb4", "collation": "utf8mb4_general_ci"},
        columns=[_column("id", type="bigint(20) unsigned", column_type="bigint(20) unsigned",
                         nullable=False, auto_increment=True),
                 _column("doc", type="longtext", column_type="longtext", default="NULL",
                         charset="utf8mb4", collation="utf8mb4_bin"),
                 _column("p", type="int(11)", default="NULL")],
        indexes=[{"name": "id", "kind": "unique", "columns": ["id"]},
                 {"name": "doc", "kind": "index", "columns": ["doc"]},
                 {"name": "p", "kind": "index", "columns": ["p"]}],
        # A server that numbers its unnamed foreign keys, and one in another schema's words
        foreign_keys=[{"name": "1", "columns": ["p"],
                       "references": {"schema": "S", "table": "Parent", "columns": ["id"]},
                       "on_delete": None, "on_update": None}],
        checks=[{"name": None, "expression": "json_valid(`doc`)", "column": "doc"},
                {"name": "CONSTRAINT_1", "expression": "`p` > 0", "column": None}],
    ))
    diff = schema_diff.compare_catalogs(expected, actual)
    assert differences(diff) == [] and diff["uncertain"] == []


def test_a_table_differs_by_its_parts():
    expected = _catalog(_table(
        options={"engine": "InnoDB", "comment": "old"},
        columns=[_column("a"), _column("b", default="1"), _column("gone")],
        indexes=[{"name": "k", "kind": "index", "columns": ["a"]}],
        foreign_keys=[{"name": "fk", "columns": ["a"],
                       "references": {"schema": None, "table": "p", "columns": ["id"]},
                       "on_delete": "CASCADE", "on_update": None}],
        checks=[{"name": "positive", "expression": "a > 0", "column": None}],
    ))
    actual = _catalog(_table(
        options={"engine": "Aria", "charset": "utf8mb4"},
        columns=[_column("b", default="2", nullable=False), _column("a"), _column("new")],
        indexes=[{"name": "k", "kind": "unique", "columns": ["a", "b"]},
                 {"name": "hand", "kind": "index", "columns": ["b"]}],
        foreign_keys=[{"name": "fk", "columns": ["a"],
                       "references": {"schema": None, "table": "q", "columns": ["id"]},
                       "on_delete": None, "on_update": None}],
        checks=[],
    ))
    diff = schema_diff.compare_catalogs(expected, actual)
    assert differences(diff) == [
        ("tables", "t", "options", "engine", "InnoDB", "Aria"),
        ("tables", "t", "options", "comment", "old", ""),
        ("tables", "t", "columns", "reordered"),
        ("tables", "t", "columns", "new", "added"),
        ("tables", "t", "columns", "gone", "dropped"),
        ("tables", "t", "columns", "b", "nullable", True, False),
        ("tables", "t", "columns", "b", "default", "1", "2"),
        ("tables", "t", "indexes", "hand", "added"),
        ("tables", "t", "indexes", "k", "kind", "index", "unique"),
        ("tables", "t", "indexes", "k", "columns", ["a"], ["a", "b"]),
        ("tables", "t", "foreign_keys", "fk", "references",
         {"schema": None, "table": "p", "columns": ["id"]},
         {"schema": None, "table": "q", "columns": ["id"]}),
        ("tables", "t", "foreign_keys", "fk", "on_delete", "CASCADE", None),
        ("tables", "t", "checks", "positive", "dropped"),
    ]


def test_a_text_the_server_may_have_rewritten_is_uncertain_not_a_difference():
    expected = _catalog(
        _table(
            columns=[_column("size", generated="(LENGTH(content))"),
                     _column("id", default="(uuid())")],
            checks=[{"name": "no_at", "expression": "INSTR(name, '@') = 0", "column": None},
                    {"name": None, "expression": "LENGTH(name) > 1", "column": None}],
        ),
        views=[{"name": "v", "definition": "SELECT id FROM t", "algorithm": None,
                "security": None, "check_option": None}],
    )
    actual = _catalog(
        _table(
            columns=[_column("size", generated="(octet_length(`content`))"),
                     _column("id", default="uuid()")],
            checks=[{"name": "no_at", "expression": "locate('@',`name`) = 0", "column": None},
                    {"name": "CONSTRAINT_1", "expression": "octet_length(`name`) > 1",
                     "column": None}],
        ),
        views=[{"name": "v", "definition": "select `t`.`id` AS `id` from `t`",
                "algorithm": "UNDEFINED", "security": "DEFINER", "check_option": None}],
    )
    diff = schema_diff.compare_catalogs(expected, actual)
    assert differences(diff) == []
    assert [(each["kind"], each["name"], each["part"], each["item"], each["member"])
            for each in diff["uncertain"]] == [
        ("tables", "t", "columns", "size", "generated"),
        ("tables", "t", "checks", "no_at", "expression"),
        ("tables", "t", "checks", "CONSTRAINT_1", "expression"),
        ("views", "v", None, None, "definition"),
    ]
    assert diff["uncertain"][0]["expected"] == "(LENGTH(content))"
    assert diff["uncertain"][0]["actual"] == "(octet_length(`content`))"

    # A generated column that is none on the server is a difference for certain
    del actual["tables"][0]["columns"][0]["generated"]
    assert ("tables", "t", "columns", "size", "generated", "(LENGTH(content))", None) in differences(
        schema_diff.compare_catalogs(expected, actual)
    )


def test_a_procedure_and_a_function_of_one_name_are_two_objects():
    def routine(kind, body):
        return {"name": "r", "kind": kind, "parameters": [], "returns": None, "body": body}

    expected = _catalog(routines=[routine("procedure", "SELECT 1"), routine("function", "RETURN 1")])
    actual = _catalog(routines=[routine("function", "RETURN 2")])
    assert differences(schema_diff.compare_catalogs(expected, actual)) == [
        ("procedures", "r", "dropped"),
        ("functions", "r", "body", "RETURN 1", "RETURN 2"),
    ]


def test_a_body_compares_but_for_line_ends_and_trailing_spaces():
    def trigger(body):
        return {"name": "tr", "timing": "BEFORE", "events": "INSERT", "table": "t", "body": body}

    expected = _catalog(triggers=[trigger("BEGIN\r\n  SET NEW.a = 1;  \r\nEND\n")])
    actual = _catalog(triggers=[trigger("BEGIN\n  SET NEW.a = 1;\nEND")])
    assert differences(schema_diff.compare_catalogs(expected, actual)) == []
    actual["triggers"][0]["body"] = "BEGIN\n SET NEW.a = 1;\nEND"
    assert [found[:3] for found in differences(schema_diff.compare_catalogs(expected, actual))] == [
        ("triggers", "tr", "body")
    ]


def test_a_body_compares_without_the_qualifiers_of_its_own_schema():
    def procedure(body):
        return {"name": "p", "kind": "procedure", "parameters": [], "body": body}

    # The live catalog, as an import, leaves `s`. out; a project may keep it
    expected = _catalog(routines=[procedure("BEGIN INSERT INTO `s`.`log` VALUES (1); END")])
    actual = _catalog(routines=[procedure("BEGIN INSERT INTO `log` VALUES (1); END")])
    assert differences(schema_diff.compare_catalogs(expected, actual)) == []
    actual["routines"][0]["body"] = "BEGIN INSERT INTO `other`.`log` VALUES (1); END"
    assert [found[:3] for found in differences(schema_diff.compare_catalogs(expected, actual))] == [
        ("procedures", "p", "body")
    ]


def test_utf8_compares_as_the_utf8mb3_the_server_writes():
    expected = _catalog(_table(
        options={"charset": "utf8", "collation": "utf8_general_ci"},
        columns=[_column("a", type="VARCHAR(5)", column_type="varchar(5)", charset="utf8")],
    ))
    actual = _catalog(_table(
        options={"charset": "utf8mb3", "collation": "utf8mb3_general_ci"},
        columns=[_column("a", type="varchar(5)", column_type="varchar(5)", charset="utf8mb3")],
    ))
    assert differences(schema_diff.compare_catalogs(expected, actual)) == []


def test_the_summary_names_what_differs():
    expected = _catalog(_table(columns=[_column("a")]), _table(name="gone"))
    actual = _catalog(_table(columns=[_column("a", type="BIGINT", column_type="bigint(20)")]))
    result = {"schema": "s", "expected": "deployed", "actual": "live", "version": "1.0.0",
              "diff": schema_diff.compare_catalogs(expected, actual)}
    assert live_compare.summary_lines(result) == [
        "The schema `s` (version 1.0.0) compared with the catalog its deployment left: "
        "2 object(s) differ.",
        "  table `gone`: missing on the server",
        "  table `t`: column `a` type (INT -> BIGINT)",
    ]
    result["diff"] = schema_diff.compare_catalogs(expected, copy.deepcopy(expected))
    result.update(expected="1.0.0", version=None)
    assert live_compare.summary_lines(result) == [
        "The schema `s` compared with release 1.0.0 of the project: no differences."
    ]
    result.update(diff=schema_diff.compare_catalogs(expected, actual), actual="development")
    assert live_compare.summary_lines(result)[:2] == [
        "The schema `s`: the project's development snapshot compared with release 1.0.0 of "
        "the project: 2 object(s) differ.",
        "  table `gone`: missing in the project's development snapshot",
    ]


def _rewritten_catalogs() -> tuple:
    """(expected, actual): a project's texts and the server's rewrite of
    each, which a text rule cannot tell apart from a change."""
    columns = [_column("size", generated="(LENGTH(content))"),
               _column("content", type="VARCHAR(20)", column_type="varchar(20)"),
               _column("name", type="VARCHAR(20)", column_type="varchar(20)")]
    expected = _catalog(
        _table(
            columns=copy.deepcopy(columns),
            checks=[{"name": "no_at", "expression": "INSTR(name, '@') = 0", "column": None},
                    {"name": None, "expression": "LENGTH(name) > 1", "column": None}],
            partitioning="PARTITION BY HASH (LENGTH(name)) PARTITIONS 2",
        ),
        views=[{"name": "v", "columns": ["k"], "definition": "SELECT size FROM t",
                "algorithm": None, "security": None, "check_option": None}],
    )
    columns[0]["generated"] = "(octet_length(`content`))"
    actual = _catalog(
        _table(
            columns=columns,
            checks=[{"name": "no_at", "expression": "locate('@',`name`) = 0", "column": None},
                    {"name": "CONSTRAINT_1", "expression": "octet_length(`name`) > 1",
                     "column": None}],
            partitioning="PARTITION BY HASH (octet_length(`name`)) PARTITIONS 2",
        ),
        views=[{"name": "v", "columns": [], "definition": "select `t`.`size` AS `k` from `t`",
                "algorithm": "UNDEFINED", "security": "DEFINER", "check_option": None}],
    )
    return expected, actual


def test_the_canonical_request_asks_for_both_texts_of_each_pair():
    expected, actual = _rewritten_catalogs()
    expected["tables"][0]["columns"].append(_column("gone", default="(1 + 1)"))
    actual["tables"][0]["columns"].append(_column("gone", default="2"))
    uncertain = schema_diff.compare_catalogs(expected, actual)["uncertain"]
    assert [each["member"] for each in uncertain] == [
        "generated", "default", "expression", "expression", "partitioning", "definition"
    ]
    request = schema_diff.canonical_request(uncertain, expected, actual)
    assert request["format"] == 1 and request["database"] == "s"
    # The partitioning (4) is a whole clause, no expression to key
    assert [item["id"] for item in request["items"]] == [
        f"{number}{side}" for number in (0, 1, 2, 3, 5) for side in "ea"
    ]
    assert request["items"][0] == {
        "id": "0e", "kind": "expression", "table": "t", "text": "(LENGTH(content))"
    }
    # A DEFAULT names its column, for the type a literal is stored in
    assert request["items"][3] == {
        "id": "1a", "kind": "expression", "table": "t", "column": "gone", "text": "2"
    }
    # The view's column list is only on the expected side
    assert request["items"][8:] == [
        {"id": "5e", "kind": "query", "text": "SELECT size FROM t", "columns": ["k"]},
        {"id": "5a", "kind": "query", "text": "select `t`.`size` AS `k` from `t`"},
    ]
    assert [table["name"] for table in request["tables"]] == ["t"]
    assert request["tables"][0]["columns"][1] == {"name": "content", "column_type": "varchar(20)"}
    assert [view["name"] for view in request["views"]] == ["v"]

    # A binary that keys PARTITION BY clauses is asked about the partitioning too
    request = schema_diff.canonical_request(uncertain, expected, actual, frozenset({"partitioning"}))
    assert request["items"][8:10] == [
        {"id": "4e", "kind": "partitioning", "table": "t",
         "text": "PARTITION BY HASH (LENGTH(name)) PARTITIONS 2"},
        {"id": "4a", "kind": "partitioning", "table": "t",
         "text": "PARTITION BY HASH (octet_length(`name`)) PARTITIONS 2"},
    ]


@pytest.mark.parametrize("help_text, kinds", [
    ("  outline  ...\n", set()),
    ("  canonical  keys of ...\n", {"query", "expression"}),
    ("  canonical  keys of ...\n           canonical kinds: query expression partitioning\n",
     {"query", "expression", "partitioning"}),
])
def test_the_kinds_a_binary_keys_are_read_from_its_help(monkeypatch, help_text, kinds):
    monkeypatch.setattr(lsp, "_help", lambda binary: help_text)
    assert lsp.canonical_kinds("mariadb-lsp") == kinds


def test_a_table_or_column_only_the_project_has_is_in_the_request():
    expected, actual = _rewritten_catalogs()
    expected["tables"][0]["columns"].append(_column("planned"))
    expected["tables"].append(_table(name="later", columns=[_column("x")]))
    uncertain = schema_diff.compare_catalogs(expected, actual)["uncertain"]
    request = schema_diff.canonical_request(uncertain, expected, actual)
    tables = {table["name"]: [column["name"] for column in table["columns"]]
              for table in request["tables"]}
    assert tables == {"t": ["size", "content", "name", "planned"], "later": ["x"]}


def test_verdicts_settle_the_uncertain_texts():
    expected, actual = _rewritten_catalogs()
    uncertain = schema_diff.compare_catalogs(expected, actual)["uncertain"]
    answered = [
        {"id": "0e", "key": "g", "reason": None}, {"id": "0a", "key": "g", "reason": None},
        {"id": "1e", "key": "c1", "reason": None}, {"id": "1a", "key": "c2", "reason": None},
        {"id": "2e", "key": None, "reason": "unknown-function", "detail": "x"},
        {"id": "2a", "key": "c3", "reason": None},
        {"id": "4e", "key": "q", "reason": None}, {"id": "4a", "key": "q", "reason": None},
    ]
    verdicts = schema_diff.verdicts(uncertain, answered)
    diff = schema_diff.compare_catalogs(expected, actual, verdicts)
    # Equal keys: gone; different keys: a change; no key: still uncertain, with why
    assert differences(diff) == [
        ("tables", "t", "checks", "no_at", "expression", "INSTR(name, '@') = 0",
         "locate('@',`name`) = 0"),
    ]
    assert [(each["item"], each["member"], each.get("reason"), each.get("detail"))
            for each in diff["uncertain"]] == [
        ("CONSTRAINT_1", "expression", "unknown-function", "x"),
        (None, "partitioning", None, None),
    ]


def test_a_catalog_restricted_to_some_objects():
    catalog = _catalog(
        _table(name="a"), _table(name="B"),
        views=[{"name": "v", "reads": [{"kind": "table_or_view", "schema": None, "name": "w"}]},
               {"name": "w", "reads": [{"kind": "table_or_view", "schema": "s", "name": "a"},
                                       {"kind": "table_or_view", "schema": "other", "name": "x"}]}],
        routines=[{"name": "f", "kind": "function"}, {"name": "f", "kind": "procedure"}],
        triggers=[{"name": "tr", "table": "b"}, {"name": "tr2", "table": "a"}],
    )
    kept = schema_diff.restricted(catalog, {"tables": ["b", "gone"], "functions": ["F"]})
    assert [table["name"] for table in kept["tables"]] == ["B"]
    assert kept["views"] == [] and kept["routines"] == [{"name": "f", "kind": "function"}]
    assert [trigger["name"] for trigger in kept["triggers"]] == ["tr"]
    kept = schema_diff.restricted(catalog, {"tables": ["b"], "triggers": ["tr2"]})
    assert [trigger["name"] for trigger in kept["triggers"]] == ["tr2"]
    assert schema_diff.restricted(catalog, None) is catalog
    # Through the view it reads, but not into another schema
    assert schema_diff.view_reads(catalog["views"][:1], catalog) == {"w", "a"}
    with pytest.raises(ValueError, match="`objects.tables` must be a list of names"):
        schema_diff.checked_objects({"tables": "t"})


def _keyed_diff(expected: dict, actual: dict) -> dict:
    """compare_catalogs with its uncertain texts keyed by the binary."""
    uncertain = schema_diff.compare_catalogs(expected, actual)["uncertain"]
    verdicts = live_compare._settled(uncertain, expected, actual, LSP, [])
    return schema_diff.compare_catalogs(expected, actual, verdicts)


@needs_keys
def test_the_binary_settles_what_the_server_rewrote():
    expected, actual = _rewritten_catalogs()
    diff = _keyed_diff(expected, actual)
    assert differences(diff) == []
    # The partitioning stays uncertain where the binary does not key it
    assert [each["member"] for each in diff["uncertain"]] == (
        [] if "partitioning" in lsp.canonical_kinds(LSP) else ["partitioning"]
    )

    # What was changed is a change, for certain
    expected["views"][0]["definition"] = "SELECT size + 1 FROM t"
    expected["tables"][0]["checks"][0]["expression"] = "INSTR(name, '#') = 0"
    assert differences(_keyed_diff(expected, actual)) == [
        ("tables", "t", "checks", "no_at", "expression", "INSTR(name, '#') = 0",
         "locate('@',`name`) = 0"),
        ("views", "v", "definition", "SELECT size + 1 FROM t", "select `t`.`size` AS `k` from `t`"),
    ]


@needs_partitioning_keys
def test_the_binary_settles_a_rewritten_partitioning():
    expected, actual = _rewritten_catalogs()
    expected["tables"][0]["partitioning"] = "PARTITION BY HASH (MOD(size, 7)) PARTITIONS 2"
    actual["tables"][0]["partitioning"] = "PARTITION BY HASH (`size` MOD 7)\nPARTITIONS 2"
    assert differences(_keyed_diff(expected, actual)) == []
    assert _keyed_diff(expected, actual)["uncertain"] == []

    actual["tables"][0]["partitioning"] = "PARTITION BY HASH (`size` MOD 5)\nPARTITIONS 2"
    assert differences(_keyed_diff(expected, actual)) == [
        ("tables", "t", "options", "partitioning", "PARTITION BY HASH (MOD(size, 7)) PARTITIONS 2",
         "PARTITION BY HASH (`size` MOD 5)\nPARTITIONS 2"),
    ]


# -----------------------------------------------------------------------------
# Against the sandbox


@pytest.fixture(scope="module")
def deployment(sandbox_session, tmp_path_factory):
    """A project released as 1.0.0 and deployed on the sandbox: (session,
    project path, deploy_schema's answer with its verification)."""
    from msm_plugin.management import deploy_schema, generate_deployment_script, prepare_release

    path = create_schema_project_folder(
        schema_name=SCHEMA, target_path=str(tmp_path_factory.mktemp("compare")),
        copyright_holder="Example Ltd.", license="MIT",
    )
    dev_file = management.get_schema_development_file_path(path)
    management.set_section_sql_content("140", TABLES_SQL, dev_file)
    management.set_section_sql_content("150", OBJECTS_SQL, dev_file)
    prepare_release(schema_project_path=path, version="1.0.0", next_version="1.1.0")
    generate_deployment_script(schema_project_path=path, version="1.0.0")
    # The release moved the development script on to 1.1.0
    modeling.update_schema_definition(path, LSP)
    sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")
    answer = deploy_schema(
        schema_project_path=path, version="1.0.0", lsp_path=LSP, with_verification=True
    )
    yield sandbox_session, path, answer
    sandbox_session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")


@pytest.fixture(scope="module")
def deployed(deployment):
    """The `deployment` fixture's (session, project path)."""
    return deployment[:2]


def compare(session, expected="deployed", **kwargs) -> dict:
    return live_compare.compare_schema(session, SCHEMA, expected, lsp_path=LSP, **kwargs)


@needs_lsp
def test_a_deployed_schema_equals_what_it_was_deployed_from(deployed):
    session, path = deployed
    for expected, options in (
        ("deployed", {}),
        ("development", {"schema_project_path": path}),
        ("release", {"schema_project_path": path}),
    ):
        result = compare(session, expected, **options)
        assert differences(result["diff"]) == [], expected
        assert result["equal"] is True and result["version"] == "1.0.0"
        assert "uncertain" not in result["diff"]
        if KEYS:
            # The view's SELECT the server rewrote is keyed as the same
            assert result["uncertain"] == [] and result["warnings"] == []
            continue
        # Only the view's SELECT is a text the server rewrote beyond telling
        assert [(each["kind"], each["name"], each["member"]) for each in result["uncertain"]] == [
            ("views", "v", "definition")
        ]
        (warning,) = result["warnings"]
        assert "1 view SELECT(s)" in warning and "`canonical` command" in warning
    assert result["expected"] == result["expected_version"] == "1.0.0"
    assert result["actual"] == "live" and "partial" not in result
    # Deployed against live has no development side
    assert "source_hash" not in compare(session, "deployed")
    assert compare(session, "development", schema_project_path=path)["snapshot_current"] is True


@needs_lsp
def test_a_deployment_tells_that_it_is_verified(deployment):
    _, _, answer = deployment
    message = answer["result"]
    deployed_and_verified = (
        f"Deployment of `{SCHEMA}` version 1.0.0 completed successfully. "
        "Verified: the schema on the server matches release 1.0.0."
    )
    if KEYS:
        assert message == deployed_and_verified
        assert answer["verification"] == {"status": "verified", "version": "1.0.0"}
    else:
        assert answer["verification"] == {
            "status": "verified", "version": "1.0.0", "uncertain": 1
        }
        # The view's SELECT the server rewrote stays uncertain
        assert message.startswith(deployed_and_verified + " 1 text(s) the server keeps")
        assert "msm.compare_schema with `expected` 1.0.0" in message


@needs_lsp
def test_a_schema_deployed_with_the_views_old_name_is_compared_too(deployed):
    session, _path = deployed
    names = f"`{SCHEMA}`.`msm_metadata`", f"`{SCHEMA}`.`msm_schema_diagrams`"
    session.run_sql(f"RENAME TABLE {names[0]} TO {names[1]}")
    try:
        result = compare(session, "deployed")
        assert result["equal"] is True and differences(result["diff"]) == []
    finally:
        session.run_sql(f"RENAME TABLE {names[1]} TO {names[0]}")


@needs_lsp
def test_a_verification_names_what_differs_from_the_release(deployed):
    session, path = deployed
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` MODIFY `v` BIGINT")
    try:
        message, verification = management._verified_deployment(
            session, path, SCHEMA, "1.0.0", None, LSP
        )
    finally:
        session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` MODIFY `v` INT")
    assert verification == {
        "status": "differs", "version": "1.0.0", "objects": [{"kind": "tables", "name": "lonely"}]
    }
    assert message == (
        "Verification: the schema on the server differs from release 1.0.0 in 1 object(s): "
        "table `lonely`. msm.compare_schema with `expected` 1.0.0 and `actual` live lists them."
    )


def test_a_verification_that_cannot_run_is_told_not_raised(monkeypatch):
    def failing(*_, **__):
        raise ValueError("No mariadb-lsp binary was found.")

    monkeypatch.setattr(live_compare, "compare_schema", failing)
    logged = []
    monkeypatch.setattr(
        management.lib.core, "write_to_msm_schema_update_log",
        lambda level, text: logged.append((level, text)),
    )
    message, verification = management._verified_deployment(
        None, "/nowhere", SCHEMA, "1.0.0", None, None
    )
    assert verification == {
        "status": "failed", "version": "1.0.0", "reason": "No mariadb-lsp binary was found."
    }
    assert message == (
        f"Not verified: comparing `{SCHEMA}` with release 1.0.0 failed. "
        "No mariadb-lsp binary was found."
    )
    assert logged == [("WARNING", message)]


@needs_lsp
def test_a_deployment_without_verification_tells_none(deployed, monkeypatch):
    from msm_plugin.management import deploy_schema

    session, path = deployed

    def unexpected(*_, **__):
        raise AssertionError("the schema was compared")

    monkeypatch.setattr(live_compare, "compare_schema", unexpected)
    # Deployed again as the fixture deployed it, so the tests after this one find it so
    session.run_sql(f"DROP SCHEMA IF EXISTS `{SCHEMA}`")
    assert deploy_schema(
        schema_project_path=path, version="1.0.0", verify=False, with_verification=True
    ) == {"result": f"Deployment of `{SCHEMA}` version 1.0.0 completed successfully."}
    # Nothing deployed: nothing compared, no verification
    assert "verification" not in deploy_schema(
        schema_project_path=path, version="1.0.0", with_verification=True
    )


@needs_keys
def test_a_failing_binary_leaves_the_texts_uncertain(deployed, monkeypatch):
    session, _ = deployed

    def failing(*_):
        raise lsp.LspError("`mariadb-lsp canonical` failed (exit 2): broken")

    monkeypatch.setattr(lsp, "canonical_keys", failing)
    result = compare(session)
    assert result["equal"] is True
    assert [(each["kind"], each["name"], each["member"]) for each in result["uncertain"]] == [
        ("views", "v", "definition")
    ]
    keyed, summary = result["warnings"]
    assert keyed.startswith("The uncertain texts could not be keyed: ")
    assert summary.endswith("not counted as differences.")


PARTITIONED_SQL = """CREATE TABLE `by_day` (
    id INT NOT NULL,
    d DATE NOT NULL,
    PRIMARY KEY (id, d)
) PARTITION BY RANGE (TO_DAYS(d)) (
    PARTITION p0 VALUES LESS THAN (TO_DAYS('2020-01-01')),
    PARTITION p1 VALUES LESS THAN MAXVALUE
)"""


@needs_partitioning_keys
def test_a_partitioning_the_server_rewrote_is_settled(deployed):
    session, _ = deployed
    schema = "msm_compare_partitions"
    session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")
    session.run_sql(f"CREATE SCHEMA `{schema}`")
    try:
        session.run_sql(f"USE `{schema}`")
        session.run_sql(PARTITIONED_SQL)
        actual, _ = live_schema.live_catalog(session, schema, LSP)
        expected = diagrams.catalog_document(diagrams.schema_document_from_outline(
            lsp.outline(LSP, f"USE `{schema}`;\n{PARTITIONED_SQL};\n"), schema, [], ""
        ))
    finally:
        session.run_sql(f"DROP SCHEMA IF EXISTS `{schema}`")
    # The server writes the computed bound, 737790, where the CREATE has TO_DAYS(...)
    (pair,) = schema_diff.compare_catalogs(expected, actual)["uncertain"]
    assert pair["member"] == "partitioning" and "737790" in pair["actual"]
    diff = _keyed_diff(expected, actual)
    assert differences(diff) == [] and diff["uncertain"] == []


@needs_lsp
def test_a_stale_snapshot_is_told(deployed):
    session, path = deployed
    dev_file = management.get_schema_development_file_path(path)
    before = management.get_file_section(dev_file, "140")["sql_content"]
    helpers.write_section_unchecked(dev_file, "140", before + "\nCREATE TABLE `later` (id INT);\n")
    try:
        result = compare(session, "development", schema_project_path=path)
    finally:
        helpers.write_section_unchecked(dev_file, "140", before)
    # The snapshot is compared as it is: the new table is not in it
    assert result["snapshot_current"] is False and result["equal"] is True
    # The hash of what was compared: the snapshot's, not the script's now
    assert result["source_hash"] == helpers.snapshot_file(path)["source_hash"]
    assert any("snapshot is not current" in warning for warning in result["warnings"])


@needs_lsp
def test_the_live_catalog_has_the_servers_objects_but_msms_own(deployed):
    session, _ = deployed
    catalog, warnings = live_schema.live_catalog(session, SCHEMA, LSP)
    assert warnings == [] and catalog["format"] == diagrams.CATALOG_FORMAT
    assert sorted(table["name"] for table in catalog["tables"]) == ["child", "lonely", "parent", "t"]
    assert [view["name"] for view in catalog["views"]] == ["v"]
    assert sorted(routine["name"] for routine in catalog["routines"]) == ["f", "p"]
    assert '"range"' not in str(catalog) and "DEFINER" not in str(catalog["routines"])
    child = next(table for table in catalog["tables"] if table["name"] == "child")
    assert len(child["foreign_keys"]) == 2


# Each: what is done to the server by hand, what puts it back, and the
# differences from what was deployed: exactly these
DRIFT = {
    "a column's type": (
        ["ALTER TABLE `t` MODIFY `c` VARCHAR(20)"],
        ["ALTER TABLE `t` MODIFY `c` VARCHAR(10)"],
        [("tables", "t", "columns", "c", "type", "VARCHAR(10)", "varchar(20)")],
    ),
    "a column added": (
        ["ALTER TABLE `t` ADD COLUMN `extra` INT DEFAULT 3"],
        ["ALTER TABLE `t` DROP COLUMN `extra`"],
        [("tables", "t", "columns", "extra", "added")],
    ),
    "a column dropped": (
        ["ALTER TABLE `lonely` DROP COLUMN `v`"],
        ["ALTER TABLE `lonely` ADD COLUMN `v` INT"],
        [("tables", "lonely", "columns", "v", "dropped")],
    ),
    "a column's default and nullability": (
        ["ALTER TABLE `lonely` MODIFY `v` INT NOT NULL DEFAULT 7"],
        ["ALTER TABLE `lonely` MODIFY `v` INT"],
        [("tables", "lonely", "columns", "v", "nullable", True, False),
         ("tables", "lonely", "columns", "v", "default", None, "7")],
    ),
    "an index added": (
        ["ALTER TABLE `t` ADD INDEX `by_hand` (`b`)"],
        ["ALTER TABLE `t` DROP INDEX `by_hand`"],
        [("tables", "t", "indexes", "by_hand", "added")],
    ),
    "a foreign key dropped": (
        ["ALTER TABLE `child` DROP FOREIGN KEY `fk_child`, DROP INDEX `fk_child`"],
        ["ALTER TABLE `child` ADD CONSTRAINT `fk_child` FOREIGN KEY (`a_id`) "
         "REFERENCES `parent` (`id`) ON DELETE CASCADE"],
        [("tables", "child", "foreign_keys", "fk_child", "dropped")],
    ),
    "a table's options": (
        ["ALTER TABLE `child` ROW_FORMAT=COMPACT, COMMENT='by hand'"],
        ["ALTER TABLE `child` ROW_FORMAT=DYNAMIC, COMMENT=''"],
        [("tables", "child", "options", "row_format", "DYNAMIC", "COMPACT"),
         ("tables", "child", "options", "comment", "", "by hand")],
    ),
    "a table dropped": (
        ["DROP TABLE `lonely`"],
        ["CREATE TABLE `lonely` (`id` INT PRIMARY KEY, `v` INT)"],
        [("tables", "lonely", "dropped")],
    ),
    "a table added": (
        ["CREATE TABLE `by_hand` (`id` INT)"],
        ["DROP TABLE `by_hand`"],
        [("tables", "by_hand", "added")],
    ),
    "a trigger's body": (
        ["DROP TRIGGER `tr`",
         "CREATE TRIGGER `tr` BEFORE INSERT ON `t` FOR EACH ROW SET NEW.a = 2"],
        ["DROP TRIGGER `tr`",
         "CREATE TRIGGER `tr` BEFORE INSERT ON `t` FOR EACH ROW SET NEW.a = 1"],
        [("triggers", "tr", "body", "SET NEW.a = 1", "SET NEW.a = 2")],
    ),
    "a routine dropped": (
        ["DROP PROCEDURE `p`"],
        [PROCEDURE_SQL],
        [("procedures", "p", "dropped")],
    ),
    "a function's characteristics": (
        ["ALTER FUNCTION `f` SQL SECURITY DEFINER COMMENT 'by hand'"],
        ["ALTER FUNCTION `f` SQL SECURITY INVOKER COMMENT 'fc'"],
        [("functions", "f", "security", "INVOKER", None),
         ("functions", "f", "comment", "fc", "by hand")],
    ),
    "a view's algorithm": (
        ["CREATE OR REPLACE ALGORITHM=TEMPTABLE VIEW `v` AS SELECT `id` FROM `t`"],
        ["CREATE OR REPLACE VIEW `v` AS SELECT `id` FROM `t`"],
        [("views", "v", "algorithm", None, "TEMPTABLE")],
    ),
    "an event disabled": (
        ["ALTER EVENT `ev` DISABLE"],
        ["ALTER EVENT `ev` ENABLE"],
        [("events", "ev", "status", None, "DISABLE")],
    ),
    "a sequence's increment": (
        ["ALTER SEQUENCE `numbers` INCREMENT BY 5"],
        ["ALTER SEQUENCE `numbers` INCREMENT BY 1"],
        [("sequences", "numbers", "increment", None, "5")],
    ),
}


# Changes found only by the keys of what a text means: the server rewrites
# each text, so a text rule cannot tell them from that rewrite
KEYED_DRIFT = {
    "a view's SELECT": (
        ["CREATE OR REPLACE VIEW `v` AS SELECT `id` FROM `t` WHERE `id` > 0"],
        ["CREATE OR REPLACE VIEW `v` AS SELECT `id` FROM `t`"],
        [("views", "v", "definition", "SELECT id FROM t",
          "select `t`.`id` AS `id` from `t` where `t`.`id` > 0")],
    ),
    "a generated column's expression": (
        ["ALTER TABLE `t` MODIFY `j` INT AS (LENGTH(`c`))"],
        ["ALTER TABLE `t` MODIFY `j` INT AS (`a` * 2)"],
        [("tables", "t", "columns", "j", "generated", "(a * 2)", "(octet_length(`c`))")],
    ),
}


@needs_keys
@pytest.mark.parametrize("case", KEYED_DRIFT)
def test_what_was_changed_in_a_rewritten_text_is_found(deployed, case):
    _found(deployed, *KEYED_DRIFT[case])


@needs_lsp
@pytest.mark.parametrize("case", DRIFT)
def test_what_was_changed_by_hand_is_found(deployed, case):
    _found(deployed, *DRIFT[case])


def _found(deployed, change: list, undo: list, expected: list) -> None:
    """Asserts that a change by hand gives exactly the expected differences,
    then undoes it."""
    session, _ = deployed
    session.run_sql(f"USE `{SCHEMA}`")
    try:
        for sql in change:
            session.run_sql(sql)
        result = compare(session)
        assert differences(result["diff"]) == expected
        assert result["equal"] is False
    finally:
        for sql in undo:
            session.run_sql(sql)
    assert compare(session)["equal"] is True, "the undo of the case does not restore the schema"


@needs_lsp
def test_without_the_servers_type_names_types_compare_as_written(deployed, monkeypatch):
    session, _ = deployed
    outline = lsp.outline

    def without_column_types(value):
        if isinstance(value, dict):
            return {key: without_column_types(member) for key, member in value.items()
                    if key not in ("column_type", "returns_column_type")}
        if isinstance(value, list):
            return [without_column_types(member) for member in value]
        return value

    monkeypatch.setattr(lsp, "outline", lambda *args, **kwargs: without_column_types(
        outline(*args, **kwargs)))
    monkeypatch.setattr(live_schema, "_outline_features", lambda binary: frozenset())
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` MODIFY `v` BIGINT")
    try:
        # The project's own catalog has the type names: compared with a release, read afresh
        result = compare(session, "release", schema_project_path=deployed[1])
    finally:
        session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` MODIFY `v` INT")
    assert any("compared as written" in warning for warning in result["warnings"])
    found = differences(result["diff"])
    # INT is int(11) on the server: no difference; BIGINT is one
    assert ("tables", "lonely", "columns", "v", "type", "INT", "bigint(20)") in found
    assert not any(each[:4] == ("tables", "parent", "columns", "id") for each in found)
    # What only the server's spelling tells apart is reported
    assert ("tables", "t", "columns", "d", "type", "BOOLEAN", "tinyint(1)") in found


@needs_lsp
def test_what_there_is_nothing_to_compare_with_is_refused(deployed, tmp_path):
    session, path = deployed
    with pytest.raises(ValueError, match="`expected` must be one of deployed, release, "
                                         "development, previous or a release's version"):
        compare(session, "server")
    with pytest.raises(ValueError, match="`actual` must be one of live, development"):
        compare(session, actual="deployed")
    with pytest.raises(ValueError, match="needs the project"):
        compare(session, "development")
    with pytest.raises(ValueError, match="are both `development`"):
        compare(session, "development", actual="development", schema_project_path=path)
    with pytest.raises(ValueError, match="are both `1.0.0`"):
        compare(session, "release", actual="1.0.0", schema_project_path=path)
    with pytest.raises(ValueError, match="needs a connection to the server"):
        live_compare.compare_schema(None, None, schema_project_path=path, lsp_path=LSP)
    with pytest.raises(ValueError, match="has no release 9.9.9.*its releases: 1.0.0"):
        compare(session, "9.9.9", schema_project_path=path)
    # A version names a file of the project's releases only
    with pytest.raises(ValueError, match="must be one of"):
        compare(session, "1.0.0/../../../x", schema_project_path=path)
    with pytest.raises(ValueError, match="`substitutions` are only given where"):
        compare(session, "deployed", substitutions={"x": "y"})
    with pytest.raises(ValueError, match="`substitutions` are only given where"):
        live_compare.compare_schema(
            expected="1.0.0", actual="development", schema_project_path=path,
            substitutions={"x": "y"}, lsp_path=LSP,
        )
    with pytest.raises(ValueError, match="Unknown object kind `indexes`"):
        compare(session, objects={"indexes": ["x"]})
    with pytest.raises(ValueError, match="has no schema `nowhere`"):
        live_compare.compare_schema(session, "nowhere", lsp_path=LSP)
    empty = create_schema_project_folder(
        schema_name="msm_compare_empty", target_path=str(tmp_path),
        copyright_holder="Example Ltd.", license="MIT",
    )
    with pytest.raises(ValueError, match="no release before its development version"):
        live_compare.compare_schema(
            expected="previous", actual="development", schema_project_path=empty, lsp_path=LSP
        )

    session.run_sql("CREATE SCHEMA IF NOT EXISTS `msm_compare_plain`")
    try:
        session.run_sql("CREATE TABLE `msm_compare_plain`.`x` (`id` INT)")
        with pytest.raises(ValueError, match="it was not deployed by msm, or this account cannot read the view"):
            live_compare.compare_schema(session, "msm_compare_plain", lsp_path=LSP)
        with pytest.raises(ValueError, match="has no msm_schema_version"):
            live_compare.compare_schema(
                session, "msm_compare_plain", "release", schema_project_path=path, lsp_path=LSP
            )
        # A schema deployed by an msm that wrote the snapshot into the VIEW
        session.run_sql(
            "CREATE VIEW `msm_compare_plain`.`msm_metadata` (`name`, `format`, `document`) "
            "AS SELECT 'schema_definition', 'msm-schema/1', '{}'"
        )
        with pytest.raises(ValueError, match="deployed by an msm from before it wrote one"):
            live_compare.compare_schema(session, "msm_compare_plain", lsp_path=LSP)
        # The VIEW under its old name is only read where the schema has none
        # under the new one
        session.run_sql(
            "CREATE VIEW `msm_compare_plain`.`msm_schema_diagrams` (`name`, `format`, "
            "`document`) AS SELECT 'schema_definition', 'msm-catalog/1', '[]'"
        )
        with pytest.raises(ValueError, match="`msm_metadata` view .* from before it wrote one"):
            live_compare.compare_schema(session, "msm_compare_plain", lsp_path=LSP)
        session.run_sql("DROP VIEW `msm_compare_plain`.`msm_metadata`")
        with pytest.raises(ValueError, match="`msm_schema_diagrams` view .* not a JSON object"):
            live_compare.compare_schema(session, "msm_compare_plain", lsp_path=LSP)
        # Compared with a project all the same: everything of it is missing
        result = live_compare.compare_schema(
            session, "msm_compare_plain", "development", schema_project_path=path, lsp_path=LSP
        )
        assert result["version"] is None and result["equal"] is False
        assert result["diff"]["tables"]["added"] == ["x"]
        assert sorted(result["diff"]["tables"]["dropped"]) == ["child", "lonely", "parent", "t"]
    finally:
        session.run_sql("DROP SCHEMA IF EXISTS `msm_compare_plain`")


@needs_lsp
def test_the_shell_function_returns_the_comparison(deployed):
    from msm_plugin.modeling import compare_schema

    session, path = deployed
    result = compare_schema(SCHEMA, session=session, lsp_path=LSP)
    assert result["expected"] == "deployed" and result["equal"] is True
    result = compare_schema(
        SCHEMA, session=session, expected="1.0.0", schema_project_path=path, lsp_path=LSP,
    )
    assert result["expected_version"] == "1.0.0" and result["equal"] is True
    # No server side: no session is looked for
    result = compare_schema(
        expected="previous", actual="development", schema_project_path=path, lsp_path=LSP,
    )
    assert result["expected"] == "1.0.0" and result["schema"] == SCHEMA


@needs_lsp
def test_two_versions_of_the_project_compare_without_a_server(deployed):
    _, path = deployed
    result = live_compare.compare_schema(
        expected="previous", actual="development", schema_project_path=path, lsp_path=LSP
    )
    # The release moved the development script on to 1.1.0 without a change
    assert result["expected"] == "1.0.0" and result["actual"] == "development"
    assert result["version"] is None and result["snapshot_current"] is True
    assert result["source_hash"] == helpers.snapshot_file(path)["source_hash"]
    assert result["equal"] is True and result["uncertain"] == []
    dev_file = management.get_schema_development_file_path(path)
    before = management.get_file_section(dev_file, "140")["sql_content"]
    management.set_section_sql_content(
        "140", before + "\nCREATE TABLE `later` (id INT);\n", dev_file
    )
    try:
        modeling.update_schema_definition(path, LSP)
        result = live_compare.compare_schema(
            expected="1.0.0", actual="development", schema_project_path=path, lsp_path=LSP
        )
        assert differences(result["diff"]) == [("tables", "later", "added")]
        lines = live_compare.summary_lines(result)
        assert lines[1] == "  table `later`: only in the project's development snapshot"
    finally:
        management.set_section_sql_content("140", before, dev_file)
        modeling.update_schema_definition(path, LSP)


@needs_lsp
def test_only_the_objects_named_are_compared(deployed):
    session, _ = deployed
    session.run_sql(f"USE `{SCHEMA}`")
    session.run_sql("ALTER TABLE `t` MODIFY `c` VARCHAR(20)")
    session.run_sql("ALTER TABLE `lonely` ADD COLUMN `extra` INT")
    session.run_sql("CREATE TABLE `by_hand` (id INT)")
    try:
        result = compare(session, objects={"tables": ["lonely", "by_hand", "never_made"]})
        assert result["partial"] is True and result["equal"] is False
        assert differences(result["diff"]) == [
            ("tables", "by_hand", "added"),
            ("tables", "lonely", "columns", "extra", "added"),
        ]
        # A table brings its triggers, unless a triggers list is given
        read = []
        outline = lsp.outline

        def counted(binary, script, *args, **kwargs):
            read.append(script)
            return outline(binary, script, *args, **kwargs)

        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(lsp, "outline", counted)
            result = compare(session, objects={"tables": ["t"]})
        (script,) = read
        assert "CREATE TRIGGER `tr`" in script and "`lonely`" not in script
        assert differences(result["diff"]) == [
            ("tables", "t", "columns", "c", "type", "VARCHAR(10)", "varchar(20)")
        ]
        result = compare(session, objects={"tables": ["t"], "triggers": []})
        assert result["diff"]["triggers"] == {"added": [], "dropped": [], "changed": []}
        assert compare(session, objects={"views": ["v"], "procedures": ["p"]})["equal"] is True
    finally:
        session.run_sql("ALTER TABLE `t` MODIFY `c` VARCHAR(10)")
        session.run_sql("ALTER TABLE `lonely` DROP COLUMN `extra`")
        session.run_sql("DROP TABLE `by_hand`")


@needs_keys
def test_a_view_compared_by_itself_is_keyed_with_what_it_reads(deployed, monkeypatch):
    session, _ = deployed
    read = []
    live_catalog = live_schema.live_catalog

    def recorded(session, schema, lsp_path=None, objects=None, listed=None, *args):
        read.append(objects)
        return live_catalog(session, schema, lsp_path, objects, listed, *args)

    monkeypatch.setattr(live_schema, "live_catalog", recorded)
    result = compare(session, objects={"views": ["v"]})
    assert result["equal"] is True and result["uncertain"] == []
    # The view, then the table it reads for the request, which is not compared
    assert read == [{"views": ["v"]}, {"tables": ["t"], "views": ["t"], "triggers": []}]
    assert result["diff"]["tables"] == {"added": [], "dropped": [], "changed": []}


@needs_lsp
def test_a_release_is_outlined_once_per_content(deployed, monkeypatch):
    _, path = deployed
    live_compare._RELEASE_CATALOGS.clear()
    calls = []
    outline = lsp.outline

    def counted(*args, **kwargs):
        calls.append(args)
        return outline(*args, **kwargs)

    monkeypatch.setattr(lsp, "outline", counted)
    for _ in range(2):
        result = live_compare.compare_schema(
            expected="1.0.0", actual="development", schema_project_path=path, lsp_path=LSP,
            objects={"tables": ["t"]},
        )
        assert result["equal"] is True
    assert len(calls) == 1
    # One catalog, shared; the warnings a list of each call's own
    first, warnings = live_compare._release_catalog(path, "1.0.0", LSP)
    second, _ = live_compare._release_catalog(path, "1.0.0", LSP)
    assert first is second and second["tables"] and len(calls) == 1
    warnings.append("mine")
    assert live_compare._release_catalog(path, "1.0.0", LSP)[1] == []


# -----------------------------------------------------------------------------
# A referenced schema against the server

def _referring_project(tmp_path, dependencies: list) -> str:
    """A project of its own schema that refers to SCHEMA."""
    path = create_schema_project_folder(
        schema_name="msm_compare_shop", target_path=str(tmp_path),
        copyright_holder="Example Ltd.", license="MIT",
    )
    management.set_project_settings(path, {"schemaDependencies": dependencies}, LSP)
    return path


def compare_reference(session, path, **kwargs) -> dict:
    return live_compare.compare_schema(
        session, schema_project_path=path, reference=SCHEMA, lsp_path=LSP, **kwargs
    )


@needs_lsp
def test_a_stored_reference_is_compared_on_what_it_holds(deployed, tmp_path):
    from msm_plugin.lib import reference_editing

    session, _ = deployed
    path = _referring_project(tmp_path, [SCHEMA])
    reference_editing.import_schema_reference(
        session, path, SCHEMA, {"tables": ["parent", "child"], "sequences": ["numbers"]}, LSP
    )
    result = compare_reference(session, path)
    assert result["equal"] is True and result["warnings"] == []
    assert result["schema"] == SCHEMA and "partial" not in result
    assert (result["expected"], result["actual"]) == ("development", "live")
    assert result["reference"] == {"name": SCHEMA, "origin": "file"}
    # The hash of the reference file it read, as the snapshot's entry has it
    project = modeling._Project.load(path)
    (dependency,) = references.dependencies(project.settings)
    assert result["source_hash"] == modeling._ReferenceSource.read(project, dependency).hash
    assert live_compare.summary_lines(result)[0].startswith(
        f"The schema `{SCHEMA}` (version 1.0.0) compared with the project's stored reference "
        f"of `{SCHEMA}`"
    )

    session.run_sql(f"USE `{SCHEMA}`")
    session.run_sql("ALTER TABLE `child` ADD COLUMN `extra` INT")
    # Not held by the reference: no difference
    session.run_sql("ALTER TABLE `lonely` ADD COLUMN `extra` INT")
    try:
        result = compare_reference(session, path)
        assert differences(result["diff"]) == [("tables", "child", "columns", "extra", "added")]
        (warning,) = result["warnings"]
        assert "msm.import_schema_reference (an MCP client: msm.import_schema with the source" in warning
        # objects narrows what the reference holds; a kind it never holds is none
        result = compare_reference(session, path, objects={"tables": ["parent", "t"],
                                                           "procedures": ["p"]})
        assert result["equal"] is True and result["partial"] is True
        # child read by itself keeps its key to parent, which the reference holds
        result = compare_reference(session, path, objects={"tables": ["child"]})
        assert differences(result["diff"]) == [("tables", "child", "columns", "extra", "added")]
    finally:
        session.run_sql("ALTER TABLE `child` DROP COLUMN `extra`")
        session.run_sql("ALTER TABLE `lonely` DROP COLUMN `extra`")


@needs_lsp
def test_a_stored_reference_keeps_the_keys_between_its_own_tables(deployed, tmp_path):
    from msm_plugin.lib import reference_editing

    session, _ = deployed
    path = _referring_project(tmp_path, [SCHEMA])
    # child's keys point at parent, which the reference does not hold
    reference_editing.import_schema_reference(session, path, SCHEMA, {"tables": ["child"]}, LSP)
    session.run_sql("CREATE SCHEMA IF NOT EXISTS `msm_compare_other`")
    session.run_sql("CREATE TABLE IF NOT EXISTS `msm_compare_other`.`x` (id INT PRIMARY KEY)")
    session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` ADD CONSTRAINT `fk_other` "
                    "FOREIGN KEY (`v`) REFERENCES `msm_compare_other`.`x` (`id`)")
    try:
        assert compare_reference(session, path)["equal"] is True
        reference_editing.import_schema_reference(
            session, path, SCHEMA, {"tables": ["child", "lonely"]}, LSP
        )
        assert compare_reference(session, path)["equal"] is True
    finally:
        session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` DROP FOREIGN KEY `fk_other`")
        session.run_sql(f"ALTER TABLE `{SCHEMA}`.`lonely` DROP INDEX `fk_other`")
        session.run_sql("DROP SCHEMA `msm_compare_other`")


@needs_lsp
def test_a_linked_project_is_compared_on_all_its_objects(deployed, tmp_path):
    session, linked = deployed
    path = _referring_project(tmp_path, [{"schema": SCHEMA, "project": linked}])
    result = compare_reference(session, path)
    assert result["equal"] is True
    assert result["reference"] == {"name": SCHEMA, "origin": "project", "project": linked}
    assert result["source_hash"] == modeling.current_source_hash(linked)
    assert not any("import_schema_reference" in warning for warning in result["warnings"])
    assert f"compared with the linked project `{linked}`" in live_compare.summary_lines(result)[0]
    session.run_sql(f"USE `{SCHEMA}`")
    session.run_sql("CREATE TABLE `by_hand` (id INT)")
    try:
        result = compare_reference(session, path)
        assert differences(result["diff"]) == [("tables", "by_hand", "added")]
    finally:
        session.run_sql("DROP TABLE `by_hand`")


@needs_lsp
def test_what_a_referenced_schema_cannot_be_compared_with_is_refused(deployed, tmp_path):
    session, _ = deployed
    path = _referring_project(tmp_path, [SCHEMA])
    with pytest.raises(ValueError, match="has no file yet.*msm.import_schema_reference"):
        compare_reference(session, path)
    with pytest.raises(ValueError, match="`expected` development.*`actual` live"):
        compare_reference(session, path, expected="deployed")
    with pytest.raises(ValueError, match="`expected` development.*`actual` live"):
        compare_reference(session, path, actual="development")
    with pytest.raises(ValueError, match="`substitutions` are not given with `reference`"):
        compare_reference(session, path, substitutions={"x": "y"})
    with pytest.raises(ValueError, match="does not refer to the schema `elsewhere`: add it"):
        live_compare.compare_schema(session, schema_project_path=path, reference="elsewhere",
                                    lsp_path=LSP)
    assert live_compare.needs(None, None, SCHEMA) == (True, True)
    with pytest.raises(ValueError, match="needs a connection to the server and the project"):
        live_compare.compare_schema(None, schema_project_path=path, reference=SCHEMA,
                                    lsp_path=LSP)

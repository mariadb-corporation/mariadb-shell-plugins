# Copyright (c) 2026, MariaDB plc.
#
# This program is free software; you can redistribute it and/or modify
# it under the terms of the GNU General Public License, version 2.0,
# as published by the Free Software Foundation.
#
# This program is distributed in the hope that it will be useful, but
# WITHOUT ANY WARRANTY; without even the implied warranty of
# MERCHANTABILITY or FITNESS FOR A PARTICULAR PURPOSE.  See
# the GNU General Public License, version 2.0, for more details.
#
# You should have received a copy of the GNU General Public License
# along with this program; if not, write to the Free Software Foundation, Inc.,
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Tests for the limit and offset of db.execute_sql and db.execute_sql_script.

A client pages through a large result by asking for a limit: every SELECT
that can take one is given ``LIMIT limit+1``, the extra row is dropped again,
and ``has_more_pages`` says whether it came back. What can take a LIMIT is
decided by the statement's top-level words, so most of these are about
telling a SELECT that can from one that cannot - and about never changing
anything else.

The session is a stub that records what reached it and answers with the rows
it is given, because what matters is the SQL that was sent and what came back
of the rows, not what a server made of them. The flow against a real server
is in test_db_sql.py.
"""

# cSpell:ignore mysqlsh MariaDB NOWAIT

import pytest

# The Context annotation of the db tools comes from the MCP SDK.
pytest.importorskip("mcp")

from mcp.server.mcpserver.exceptions import ToolError
import mysqlsh

from mcp_plugin.lib import db_functions
import mcp_plugin.tests.unit.helpers as helpers

limit_statement = db_functions._limit_statement


# --- which statements get a LIMIT --------------------------------------------


@pytest.mark.parametrize(
    "statement",
    [
        "SELECT * FROM t",
        "select a from t where b = 1 order by a",
        "SELECT 1",
        "SELECT * FROM t1 UNION SELECT * FROM t2",
        "(SELECT a FROM t1) UNION (SELECT a FROM t2 LIMIT 5)",
        "WITH c AS (SELECT 1 AS a) SELECT * FROM c",
        "WITH RECURSIVE c AS (SELECT 1 UNION SELECT 2) SELECT * FROM c",
        "SELECT * FROM (SELECT * FROM t LIMIT 10) AS d",
        "SELECT * FROM t WHERE a IN (SELECT a FROM u LIMIT 1)",
        "SELECT * FROM t FOR SYSTEM_TIME ALL",
        "SELECT 'LIMIT 5' AS a",
        "SELECT `limit` FROM t",
        "SELECT a /* LIMIT 5 */ FROM t",
        "-- LIMIT 5\nSELECT a FROM t",
        "SELECT a, ROW_NUMBER() OVER w FROM t WINDOW w AS (ORDER BY a)",
        "SELECT \"it's\" FROM t",
        "SELECT 'a\\'b' FROM t",
    ],
)
def test_a_select_that_can_take_one_gets_a_limit(statement):
    assert limit_statement(statement, 201) == f"{statement}\nLIMIT 201"


@pytest.mark.parametrize(
    "statement",
    [
        # Limits itself already.
        "SELECT * FROM t LIMIT 10",
        "SELECT * FROM t LIMIT 10 OFFSET 5",
        "SELECT * FROM t LIMIT 5, 10",
        "SELECT * FROM t ORDER BY a FETCH FIRST 3 ROWS ONLY",
        "SELECT * FROM t ORDER BY a OFFSET 2 ROWS",
        "SELECT * FROM t1 UNION SELECT * FROM t2 LIMIT 3",
        # A LIMIT would have to come before these clauses.
        "SELECT * FROM t FOR UPDATE",
        "SELECT * FROM t FOR UPDATE NOWAIT",
        "SELECT * FROM t FOR SHARE",
        "SELECT * FROM t LOCK IN SHARE MODE",
        "SELECT a INTO @x FROM t",
        "SELECT a FROM t INTO @x",
        "SELECT * FROM t INTO OUTFILE '/tmp/t.txt'",
        "SELECT * FROM t PROCEDURE ANALYSE()",
        # Not a SELECT at all.
        "INSERT INTO t SELECT * FROM u",
        "UPDATE t SET a = 1",
        "DELETE FROM t",
        "SHOW TABLES",
        "EXPLAIN SELECT * FROM t",
        "CALL p()",
        "VALUES (1), (2)",
        "WITH c AS (SELECT 1 AS a) INSERT INTO t SELECT * FROM c",
        "",
        "-- only a comment",
    ],
)
def test_anything_else_is_left_as_written(statement):
    assert limit_statement(statement, 201) is None


def test_no_limit_asked_for_changes_nothing():
    assert limit_statement("SELECT * FROM t", None) is None


def test_an_offset_goes_after_the_limit():
    assert (
        limit_statement("SELECT * FROM t", 201, 400)
        == "SELECT * FROM t\nLIMIT 201 OFFSET 400"
    )


def test_a_zero_offset_is_left_out():
    assert limit_statement("SELECT 1", 3, 0) == "SELECT 1\nLIMIT 3"


def test_the_limit_is_not_swallowed_by_a_trailing_comment():
    """On a line of its own, so a closing -- comment cannot comment it out."""
    assert (
        limit_statement("SELECT a FROM t -- the rows\n", 5)
        == "SELECT a FROM t -- the rows\nLIMIT 5"
    )


# --- the arguments ------------------------------------------------------------


@pytest.mark.parametrize(
    "limit, offset",
    [(-1, None), (1.5, None), ("10", None), (True, None), (10, -1), (None, 5)],
)
def test_a_limit_or_offset_that_is_no_row_count_is_refused(limit, offset):
    with pytest.raises(ToolError):
        db_functions._check_paging(limit, offset)


def test_a_whole_number_of_rows_is_fine():
    db_functions._check_paging(None)
    db_functions._check_paging(0)
    db_functions._check_paging(200, 400)


# --- cutting the result back --------------------------------------------------


def test_the_extra_row_says_there_is_more_and_is_dropped():
    output = db_functions._page_result({"result_sets": [{"rows": [1, 2, 3]}]}, 2)

    assert output == {"result_sets": [{"rows": [1, 2], "has_more_pages": True}]}


def test_no_extra_row_is_the_last_page():
    output = db_functions._page_result({"result_sets": [{"rows": [1, 2]}]}, 2)

    assert output == {"result_sets": [{"rows": [1, 2], "has_more_pages": False}]}


def test_a_result_without_result_sets_is_left_alone():
    output = db_functions._page_result(
        {"affected_items_count": 0, "result_sets": []}, 2
    )

    assert output == {"affected_items_count": 0, "result_sets": []}


class _SyntaxError(Exception):
    """A server error, carrying its code as a mysqlsh.DBError does."""

    def __init__(self, code):
        super().__init__(f"error {code}")
        self.code = code


class _RefusingSession:
    """Refuses any statement that ends in a LIMIT, with the given code."""

    def __init__(self, code):
        self.code = code
        self.statements = []

    def run_sql(self, sql, _params=None):
        self.statements.append(sql)
        if "\nLIMIT" in sql:
            raise _SyntaxError(self.code)

        return "result"


def test_a_limit_the_server_finds_bad_syntax_is_run_without():
    """1064 means nothing ran, so the statement can go again as written."""
    session = _RefusingSession(1064)

    result, limited = db_functions._run_limited(session, "SELECT 1", [], 5)

    assert (result, limited) == ("result", False)
    assert session.statements == ["SELECT 1\nLIMIT 6", "SELECT 1"]


def test_any_other_failure_is_not_retried():
    """It may have run, and running it twice could take effect twice."""
    session = _RefusingSession(1146)

    with pytest.raises(_SyntaxError):
        db_functions._run_limited(session, "SELECT 1", [], 5)
    assert session.statements == ["SELECT 1\nLIMIT 6"]


# --- through the tools --------------------------------------------------------


@pytest.fixture
def tools(monkeypatch):
    """Registers the db tools over a session answering from 25 rows."""
    with helpers.stub_db_tools(monkeypatch, lambda: helpers.TableSession(range(25))) as stubbed:
        yield stubbed


def _set(result):
    [result_set] = result["result_sets"]
    return result_set


def _values(result):
    return [row["n"] for row in _set(result)["rows"]]


def test_a_script_returns_the_first_page_of_each_select(tools):
    results = tools.script("SELECT n FROM t; SELECT n FROM t LIMIT 3;", limit=10)

    assert tools.opened[0].statements == [
        "SELECT n FROM t\nLIMIT 11",
        "SELECT n FROM t LIMIT 3",
    ]
    assert _values(results[0]) == list(range(10))
    assert _set(results[0])["has_more_pages"] is True
    # Its own LIMIT: run as written, all of its rows, nothing to page.
    assert "has_more_pages" not in _set(results[1])


def test_a_script_without_a_limit_is_unchanged(tools):
    results = tools.script("SELECT n FROM t;")

    assert tools.opened[0].statements == ["SELECT n FROM t"]
    assert len(_set(results[0])["rows"]) == 25
    assert "has_more_pages" not in _set(results[0])


def test_a_statement_pages_on_with_an_offset(tools):
    second = tools.sql("SELECT n FROM t", limit=10, offset=10)
    last = tools.sql("SELECT n FROM t", limit=10, offset=20)

    assert _values(second) == list(range(10, 20))
    assert _set(second)["has_more_pages"] is True
    assert _values(last) == list(range(20, 25))
    assert _set(last)["has_more_pages"] is False
    assert tools.opened[0].statements[-1] == "SELECT n FROM t\nLIMIT 11 OFFSET 20"


def test_a_page_that_ends_exactly_on_the_limit_is_the_last(tools):
    """25 rows in pages of 5: the fifth has five rows and nothing after."""
    page = tools.sql("SELECT n FROM t", limit=5, offset=20)

    assert _values(page) == [20, 21, 22, 23, 24]
    assert _set(page)["has_more_pages"] is False


def test_a_statement_that_cannot_be_limited_runs_as_written(tools):
    result = tools.sql("SELECT n FROM t FOR UPDATE", limit=10, offset=10)

    assert tools.opened[0].statements == ["SELECT n FROM t FOR UPDATE"]
    assert "has_more_pages" not in _set(result)


def test_a_bad_limit_is_refused_before_anything_runs(tools):
    # The registrar hands the refusal to the client as the SDK's ToolError.
    with pytest.raises(Exception, match="needs a 'limit'"):
        tools.sql("SELECT n FROM t", offset=10)
    with pytest.raises(Exception, match="non-negative integer"):
        tools.script("SELECT n FROM t;", limit=-1)

    assert tools.opened[0].statements == []


# --- db.list_schemas / db.list_objects pages ----------------------------------


def test_a_listing_without_a_page_goes_out_unchanged():
    listings = [db_functions._list_objects_sql([t], "s")[0] for t in db_functions._OBJECT_TYPES]
    for sql in [db_functions._LIST_SCHEMAS_SQL, *listings]:
        for prefix in (None, ""):
            assert db_functions._paged_listing(sql, ["s"], ("name",), None, 0, name_prefix=prefix) == (sql, ["s"])


def test_a_page_wraps_the_listing_and_binds_limit_and_offset():
    sql, params = db_functions._paged_listing(
        "SELECT 1 AS name", ["s"], ("name",), 200, 400, "listing.name > 0"
    )
    assert sql == (
        "SELECT * FROM (SELECT 1 AS name) AS listing WHERE listing.name > 0 "
        "ORDER BY listing.name, CAST(listing.name AS BINARY) LIMIT ? OFFSET ?"
    )
    assert params == ["s", 200, 400]


@pytest.mark.parametrize(
    "limit, offset",
    [(0, 0), (-1, 0), (True, 0), (2.5, 0), (10, -1), (10, True), (None, 5)],
)
def test_a_bad_limit_or_offset_is_refused(limit, offset):
    with pytest.raises(ToolError):
        db_functions._paged_listing("SELECT 1 AS name", [], ("name",), limit, offset)


def test_a_name_prefix_is_text_not_a_pattern():
    """%, _ and the escape character match only themselves; the filter joins
    the other condition, before the page."""
    sql, params = db_functions._paged_listing(
        "SELECT 1 AS name", ["s"], ("name",), 10, 0, "listing.name > 0", name_prefix="a_b%c!d"
    )
    assert sql == (
        "SELECT * FROM (SELECT 1 AS name) AS listing WHERE listing.name > 0 AND "
        "LOWER(listing.name) LIKE LOWER(?) ESCAPE '!' "
        "ORDER BY listing.name, CAST(listing.name AS BINARY) LIMIT ? OFFSET ?"
    )
    assert params == ["s", "a!_b!%c!!d%", 10, 0]


def test_names_and_a_tie_break_join_the_page():
    """object_names are matched ignoring case; a tie-break column orders
    after the name's bytes."""
    sql, params = db_functions._paged_listing(
        "SELECT 1 AS name", ["s"], ("name",), None, 0, tie_break=("type",), names=["A", "b"]
    )
    assert sql == (
        "SELECT * FROM (SELECT 1 AS name) AS listing WHERE "
        "LOWER(listing.name) IN (LOWER(?), LOWER(?)) "
        "ORDER BY listing.name, CAST(listing.name AS BINARY), listing.type"
    )
    assert params == ["s", "A", "b"]


def test_no_listing_looks_triggers_up_by_trigger_schema():
    """TRIGGER_SCHEMA would make the server read every schema's triggers."""
    sql, _ = db_functions._list_objects_sql(list(db_functions._OBJECT_TYPES), "s")
    assert "TRIGGER_SCHEMA" not in sql.replace("EVENT_OBJECT_SCHEMA", "")


def test_types_sharing_a_table_are_read_together():
    """One SELECT per INFORMATION_SCHEMA table, every ? the schema."""
    sql, params = db_functions._list_objects_sql(list(db_functions._OBJECT_TYPES), "s")
    assert sql.count(" UNION ALL ") == 3
    assert sql.count("FROM INFORMATION_SCHEMA.TABLES") == 1
    assert "INFORMATION_SCHEMA.SEQUENCES" not in sql
    assert "WHEN 'SEQUENCE' THEN 'sequence'" in sql
    assert sql.count("FROM INFORMATION_SCHEMA.ROUTINES") == 1
    assert "WHEN 'VIEW' THEN 'view'" in sql
    assert sql.endswith("ORDER BY name, CAST(name AS BINARY), type")
    assert params == ["s"] * sql.count("?")

    sql, params = db_functions._list_objects_sql(["view", "procedure"], "s")
    assert "'view' AS type" in sql and "TABLE_TYPE IN ('VIEW')" in sql
    assert params == ["s", "s"]


@pytest.mark.parametrize(
    "object_type, expected",
    [
        ("Table", (["table"], False)),
        (" all ", (list(db_functions._OBJECT_TYPES), True)),
        (["view", "TABLE", "view"], (["table", "view"], True)),
        (["table"], (["table"], True)),
        (["all", "view"], (list(db_functions._OBJECT_TYPES), True)),
    ],
)
def test_the_listed_object_types(object_type, expected):
    assert db_functions._listing_object_types(object_type) == expected


@pytest.mark.parametrize("object_type", ["tables", [], ["table", "views"]])
def test_a_bad_listed_object_type_is_refused(object_type):
    with pytest.raises(ToolError):
        db_functions._listing_object_types(object_type)


def test_a_row_keeps_the_columns_of_its_type():
    row = {"name": "n", "comment": None}
    assert db_functions._object_row({**row, "type": "trigger"}, True, {}) == {"name": "n", "type": "trigger"}
    assert db_functions._object_row({**row, "type": "view", "comment": ""}, False, {}) == {
        "name": "n", "comment": "",
    }
    assert db_functions._object_row({**row, "type": "sequence", "comment": ""}, True, {"n": "bigint"}) == {
        "name": "n", "type": "sequence", "datatype": "bigint",
    }
    # A server without INFORMATION_SCHEMA.SEQUENCES reports no data type.
    assert db_functions._object_row({**row, "type": "sequence"}, False, {}) == {"name": "n"}


class _DBError(Exception):
    def __init__(self, code):
        super().__init__(f"error {code}")
        self.code = code


def test_sequence_types_are_looked_up_by_name_where_the_server_has_them(monkeypatch):
    queries = []

    def query_rows(session, sql, params):
        queries.append((sql, params))
        return [{"name": "sq", "datatype": "bigint"}]

    monkeypatch.setattr(db_functions, "_query_rows", query_rows)
    rows = [{"name": "t", "type": "table"}, {"name": "sq", "type": "sequence"}]
    assert db_functions._sequence_types(None, "s", rows) == {"sq": "bigint"}
    assert "SEQUENCE_NAME IN (?)" in queries[0][0]
    assert queries[0][1] == ["s", "sq"]

    # No sequence listed, no query.
    assert db_functions._sequence_types(None, "s", rows[:1]) == {}
    assert len(queries) == 1

    def unknown_table(session, sql, params):
        raise _DBError(db_functions._ER_UNKNOWN_TABLE)

    monkeypatch.setattr(db_functions, "_query_rows", unknown_table)
    assert db_functions._sequence_types(None, "s", rows) == {}

    def other_error(session, sql, params):
        raise _DBError(1142)

    monkeypatch.setattr(db_functions, "_query_rows", other_error)
    with pytest.raises(_DBError):
        db_functions._sequence_types(None, "s", rows)


def test_a_name_prefix_that_is_not_text_is_refused():
    with pytest.raises(ToolError):
        db_functions._paged_listing("SELECT 1 AS name", [], ("name",), None, 0, name_prefix=5)

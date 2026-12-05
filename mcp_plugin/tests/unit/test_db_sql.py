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

"""End-to-end tests for the db.connect / execute_sql / close tools.

Uses the shared sandbox deployed by ``test_sandbox_deploy`` (see the ``sandbox``
fixture in conftest.py, which also stores its connection in the secret store).
The db tools are driven against it over a single persistent MCP stdio session.
The test schema it creates is dropped and the connection closed at the end; the
sandbox itself is torn down by ``test_sandbox_shutdown``.
"""

# cSpell:ignore mysqlsh MariaDB mcpserver mariadbd

import asyncio
import os
import uuid

import pytest

# The MCP client SDK is required to talk to the stdio server.
pytest.importorskip("mcp")

import mcp_plugin.tests.unit.helpers as helpers


async def _db_flow(uri, script_dir):
    """Drives connect -> execute_sql -> execute_sql_script -> close.

    ``script_dir`` is an allowed directory used to exercise
    db.execute_sql_script with a script read from a file on disk.
    """
    async with helpers.mcp_session(["db"]) as call:
        # Open the connection and cache it in the server process.
        connect_result = await call("db.connect", {"uri": uri})
        assert connect_result.is_error is False
        connection_id = helpers.tool_payload(connect_result)
        assert isinstance(connection_id, str) and connection_id != ""

        # SELECT @@version returns a single non-empty version string.
        version_result = await call(
            "db.execute_sql",
            {"connection_id": connection_id, "sql": "SELECT @@version"},
        )
        assert version_result.is_error is False
        version_rows = helpers.tool_rows(version_result)
        assert len(version_rows) == 1
        version_value = list(version_rows[0].values())[0]
        assert isinstance(version_value, str) and version_value != ""

        # Values with no JSON representation of their own survive the trip as
        # the text the shell hands them back as, decimals included.
        typed_result = await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": (
                    "SELECT CAST(2 AS DECIMAL(10,2)) AS whole, "
                    "CAST(1.5 AS DECIMAL(10,2)) AS fraction, "
                    "CAST('2026-07-29 12:00:00' AS DATETIME) AS moment"
                ),
            },
        )
        assert typed_result.is_error is False
        typed_row = helpers.tool_rows(typed_result)[0]
        assert typed_row["whole"] == "2.00"
        assert typed_row["fraction"] == "1.50"
        assert typed_row["moment"].startswith("2026-07-29")

        # Two columns can share a label - joining two tables that both have an
        # id is the everyday case - and a row is a dict, so they have to be
        # keyed apart or one of them is lost on the way out.
        duplicate_result = await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": "SELECT 1 AS id, 2 AS id, 3 AS other",
            },
        )
        assert duplicate_result.is_error is False
        duplicate_payload = helpers.result_set(
            helpers.tool_payload(duplicate_result)
        )
        assert duplicate_payload["columns"] == ["id", "id_2", "other"]
        assert duplicate_payload["rows"] == [{"id": 1, "id_2": 2, "other": 3}]

        # As a text grid, aligned by what the server says of each column:
        # numbers to the right, the rest to the left, binary in hex.
        grid_payload = helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": (
                        "SELECT 1 AS n, 'abc' AS s, x'00ff' AS h, "
                        "CAST(1.5 AS DECIMAL(10,2)) AS d, NULL AS z "
                        "UNION ALL SELECT 100, 'x', NULL, 22.25, NULL"
                    ),
                    "output_format": "table",
                },
            )
        ))
        assert grid_payload == {
            "table": (
                "+-----+-----+--------+-------+------+\n"
                "| n   | s   | h      | d     | z    |\n"
                "+-----+-----+--------+-------+------+\n"
                "|   1 | abc | 0x00FF |  1.50 | NULL |\n"
                "| 100 | x   | NULL   | 22.25 | NULL |\n"
                "+-----+-----+--------+-------+------+"
            ),
            "row_count": 2,
        }

        # Every cell as the mariadb client (--binary-as-hex) shows it - the
        # expected grid is the client's own, but for the column widths it
        # pads binary columns to: both labels id, the server's text of a
        # double, fractional seconds to the column's precision, 1 for TRUE.
        client_payload = helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": (
                        "SELECT 1 AS id, 2 AS id, CAST(1e16 AS DOUBLE) AS d, "
                        "CAST(0.00001 AS DOUBLE) AS small, b'101' AS bits, "
                        "CAST('2026-01-01 00:00:00' AS DATETIME(3)) AS dt, "
                        "TRUE AS t"
                    ),
                    "output_format": "table",
                },
            )
        ))
        assert client_payload["table"].splitlines()[1:4] == [
            "| id | id | d    | small   | bits | dt                      | t |",
            "+----+----+------+---------+------+-------------------------+---+",
            "|  1 |  2 | 1e16 | 0.00001 | 0x05 | 2026-01-01 00:00:00.000 | 1 |",
        ]

        # Multi-statement script: create schema, table and insert rows in one
        # call, exercising db.execute_sql_script.
        schema = "mcp_test_" + uuid.uuid4().hex
        script = (
            f"CREATE SCHEMA `{schema}`;"
            f"CREATE TABLE `{schema}`.`items` "
            f"(id INT PRIMARY KEY, name VARCHAR(50));"
            f"INSERT INTO `{schema}`.`items` (id, name) "
            f"VALUES (1, 'a'), (2, 'b'), (3, 'c');"
        )
        script_result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "sql_script": script},
        )
        assert script_result.is_error is False
        statements = helpers.tool_payload(script_result)
        assert isinstance(statements, list) and len(statements) == 3
        # The INSERT (third statement) affected three rows.
        assert statements[2]["affected_items_count"] == 3
        # Each entry says where in the script it came from and how long it
        # took, so a caller can line the results up with the statements it
        # sent and report them one by one.
        assert [entry["statement_index"] for entry in statements] == [0, 1, 2]
        for entry in statements:
            assert isinstance(entry["execution_time"], float)
            assert entry["execution_time"] >= 0

        # Asked for, every column reports its metadata as the shell has it:
        # the mysql.Type name, and the flags that tell a BLOB from a
        # VARBINARY - both BYTES.
        typed_payload = helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": (
                        "SELECT 1 AS i, 'x' AS s, x'00ff' AS h, "
                        "JSON_OBJECT('a', 1) AS j, "
                        "ST_GeomFromText('POINT(1 1)') AS g"
                    ),
                    "column_metadata": True,
                },
            )
        ))
        assert [column["type"] for column in typed_payload["column_metadata"]] == [
            "INT", "STRING", "BYTES", "JSON", "GEOMETRY",
        ]
        assert len(typed_payload["column_metadata"]) == len(
            typed_payload["columns"])
        assert typed_payload["rows"][0]["h"] == "00ff"
        # Not asked for, it is not there.
        assert "column_metadata" not in helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql",
                {"connection_id": connection_id, "sql": "SELECT 1 AS i"},
            )
        ))
        await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": (
                    f"CREATE TABLE `{schema}`.`blobs` "
                    "(id INT PRIMARY KEY, b BLOB, vb VARBINARY(255));"
                    f"INSERT INTO `{schema}`.`blobs` VALUES (1, 'a', 'b');"
                ),
            },
        )
        blob_payload = helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql_script",
                {
                    "connection_id": connection_id,
                    "sql_script": f"SELECT b, vb FROM `{schema}`.`blobs`",
                    "column_metadata": True,
                },
            )
        ))
        blob, varbinary = blob_payload["column_metadata"]
        assert (blob["type"], varbinary["type"]) == ("BYTES", "BYTES")
        assert "BLOB" in blob["flags"] and "BLOB" not in varbinary["flags"]
        assert set(blob) == {"type", "flags"}
        await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": f"DROP TABLE `{schema}`.`blobs`",
            },
        )

        # Paging: a limit makes each SELECT come back a page at a time, with
        # has_more_pages saying whether there is another, and the extra row
        # asked for to find that out is not among the rows returned.
        paged_result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": (
                    f"SELECT id FROM `{schema}`.`items` ORDER BY id;"
                    f"SELECT id FROM `{schema}`.`items` ORDER BY id LIMIT 3;"
                ),
                "limit": 2,
            },
        )
        paged = [
            helpers.result_set(entry)
            for entry in helpers.tool_payload(paged_result)
        ]
        assert [row["id"] for row in paged[0]["rows"]] == [1, 2]
        assert paged[0]["has_more_pages"] is True
        # A LIMIT of its own: run as written, nothing to page.
        assert len(paged[1]["rows"]) == 3
        assert "has_more_pages" not in paged[1]

        last_page = helpers.result_set(helpers.tool_payload(
            await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": f"SELECT id FROM `{schema}`.`items` ORDER BY id",
                    "limit": 2,
                    "offset": 2,
                },
            )
        ))
        assert [row["id"] for row in last_page["rows"]] == [3]
        assert last_page["has_more_pages"] is False

        # Every form that is given a LIMIT is one the server accepts with it,
        # and every form left alone still runs - a real server is the only
        # judge of either.
        forms = [
            "SELECT 1 UNION SELECT 2",
            "(SELECT 1) UNION (SELECT 2)",
            "WITH c AS (SELECT 1 AS a) SELECT * FROM c",
            f"SELECT * FROM (SELECT id FROM `{schema}`.`items` LIMIT 2) AS d",
            f"SELECT id, ROW_NUMBER() OVER w FROM `{schema}`.`items` "
            "WINDOW w AS (ORDER BY id)",
            # The newline keeps the delimiter the forms are joined with out
            # of the comment, which would otherwise run on into the next.
            f"SELECT id FROM `{schema}`.`items` -- trailing comment\n",
            f"SELECT id FROM `{schema}`.`items` FOR UPDATE",
            f"SELECT id FROM `{schema}`.`items` LOCK IN SHARE MODE",
            f"SELECT id INTO @paging_probe FROM `{schema}`.`items` LIMIT 1",
            f"SELECT id FROM `{schema}`.`items` ORDER BY id "
            "FETCH FIRST 1 ROWS ONLY",
        ]
        forms_result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": ";\n".join(forms) + ";",
                "limit": 1,
                "stop_on_error": False,
            },
        )
        form_entries = helpers.tool_payload(forms_result)
        assert [entry.get("error") for entry in form_entries] == [None] * len(
            forms
        )
        # SELECT ... INTO returns no result set, so has nothing to page.
        assert [
            entry["result_sets"][0].get("has_more_pages")
            if entry["result_sets"] else None
            for entry in form_entries
        ] == [
            True, True, False, True, True, True, None, None, None, None,
        ]

        # A whole-line comment is not a statement to run. The shell's splitter
        # returns one as a statement of its own and the server accepts it as a
        # query rather than rejecting it, so this is asserted against a real
        # server: nothing but the query comes back, and it is numbered 1, as
        # the comment still takes up an index.
        commented_result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": (
                    f"-- MariaDB connection: {uri}\n"
                    f"\n"
                    f"SELECT COUNT(*) AS cnt FROM `{schema}`.`items`;"
                ),
            },
        )
        assert commented_result.is_error is False
        # One entry, which the wire format renders as the entry itself rather
        # than as a list of one - the same as any single-statement script.
        commented = helpers.tool_payload(commented_result)
        assert commented["statement_index"] == 1
        assert helpers.result_set(commented)["rows"] == [{"cnt": 3}]

        # Warnings, against a real server because both halves of this were
        # got wrong against a stub. A SELECT that warns only knows it has
        # once its rows have been read, so the count used to come back 0 for
        # every one of them; and a warning is a shell Row, so its fields have
        # to be read by attribute rather than subscripted by name.
        warned_result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": (
                    "SELECT CAST('not-a-number' AS UNSIGNED) AS n;"
                    f"DROP TABLE IF EXISTS `{schema}`.`not_there`;"
                ),
            },
        )
        assert warned_result.is_error is False
        warned = helpers.tool_payload(warned_result)
        # The one with a result set, which is the case that was broken.
        assert warned[0]["warnings_count"] == 1
        assert warned[0]["warnings"] == [{
            "level": "Warning",
            "code": 1292,
            "message": "Truncated incorrect INTEGER value: 'not-a-number'",
        }]
        # And the one without, where the level is a Note rather than a Warning.
        assert warned[1]["warnings_count"] == 1
        assert warned[1]["warnings"][0]["level"] == "Note"
        assert warned[1]["warnings"][0]["code"] == 1051

        # A statement that warned about nothing says so by carrying no
        # warnings at all, which is what lets a client skip the key.
        assert "warnings" not in commented
        assert commented["warnings_count"] == 0

        # A failing statement stops the script but does not raise: the
        # entries for what already ran are returned, and the failing one
        # carries the error and the statement instead of a result set. The
        # statements after it never ran, so they have no entries.
        failing_script = (
            f"INSERT INTO `{schema}`.`items` (id, name) VALUES (90, 'x');"
            f"INSERT INTO `{schema}`.`items` (id, name) VALUES (90, 'y');"
            f"INSERT INTO `{schema}`.`items` (id, name) VALUES (91, 'z');"
        )
        failing_result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "sql_script": failing_script},
        )
        assert failing_result.is_error is False
        failing = helpers.tool_payload(failing_result)
        assert isinstance(failing, list) and len(failing) == 2
        assert failing[0]["affected_items_count"] == 1
        assert "error" in failing[1]
        assert failing[1]["statement_index"] == 1
        assert "Duplicate entry" in failing[1]["error"]
        assert "VALUES (90, 'y')" in failing[1]["statement"]
        assert "result_sets" not in failing[1]

        # The first of the two inserts really did run and was not rolled
        # back, which is why the caller is told about it at all.
        survivor = await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": f"SELECT name FROM `{schema}`.`items` WHERE id = 90",
            },
        )
        assert helpers.tool_rows(survivor) == [{"name": "x"}]

        # With stop_on_error false every statement is attempted, so the
        # third one runs even though the second failed, and there is one
        # entry per statement.
        continued_result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": failing_script,
                "stop_on_error": False,
            },
        )
        assert continued_result.is_error is False
        continued = helpers.tool_payload(continued_result)
        assert isinstance(continued, list) and len(continued) == 3
        # 90 is already there from the run above, so the first two both
        # collide now and only the third gets in.
        assert "error" in continued[0]
        assert "error" in continued[1]
        assert "error" not in continued[2]
        assert continued[2]["affected_items_count"] == 1
        assert [entry["statement_index"] for entry in continued] == [0, 1, 2]

        landed = await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": f"SELECT id FROM `{schema}`.`items` WHERE id = 91",
            },
        )
        assert helpers.tool_rows(landed) == [{"id": 91}]

        await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": f"DELETE FROM `{schema}`.`items` WHERE id >= 90",
            },
        )

        await _transaction_flow(call, connection_id, schema)

        # db.list_schemas sees the freshly created schema as a user schema, plus
        # the server's own system schemas.
        schemas_result = await call(
            "db.list_schemas", {"connection_id": connection_id}
        )
        assert schemas_result.is_error is False
        schemas = helpers.tool_payload(schemas_result)
        assert isinstance(schemas, list)
        by_name = {entry["schema_name"]: entry for entry in schemas}
        assert by_name[schema]["schema_type"] == "User Schema"
        assert by_name["mysql"]["schema_type"] == "System Schema"
        assert (
            by_name["information_schema"]["schema_type"]
            == "System Information Schema"
        )

        # MRS metadata schemas, several on one server with their prefix and
        # postfix, are system schemas; a user schema whose name merely holds
        # the text, without MSM's msm_schema_version view, is not
        metadata_like = {
            "acme_mariadb_rest_service_eu": ("view", "System Schema"),
            "mariadb_rest_service_beta": ("view", "System Schema"),
            "my_mariadb_rest_service_notes": (None, "User Schema"),
            "mariadb_rest_service_mariadb_rest_service": ("view", "User Schema"),
            "mariadb_rest_servicex": ("view", "User Schema"),
        }
        try:
            for name, (view, _) in metadata_like.items():
                statements = [f"CREATE SCHEMA `{name}`"]
                if view:
                    statements.append(
                        f"CREATE VIEW `{name}`.`msm_schema_version` "
                        "AS SELECT 5 AS major, 0 AS minor, 0 AS patch"
                    )
                for sql in statements:
                    await call(
                        "db.execute_sql",
                        {"connection_id": connection_id, "sql": sql},
                    )
            listed = helpers.tool_payload(
                await call("db.list_schemas", {"connection_id": connection_id})
            )
            types = {entry["schema_name"]: entry["schema_type"] for entry in listed}
            for name, (_, expected) in metadata_like.items():
                assert types[name] == expected, name

            # The same under NO_BACKSLASH_ESCAPES, where a backslash in a
            # string literal is a plain character, a name prefix included.
            await call(
                "db.execute_sql",
                {"connection_id": connection_id,
                 "sql": "SET SESSION sql_mode = CONCAT(@@sql_mode, ',NO_BACKSLASH_ESCAPES')"},
            )
            try:
                mode = helpers.tool_rows(
                    await call("db.execute_sql", {"connection_id": connection_id, "sql": "SELECT @@sql_mode AS m"})
                )
                assert "NO_BACKSLASH_ESCAPES" in mode[0]["m"]
                listed = helpers.tool_list(
                    await call("db.list_schemas", {"connection_id": connection_id})
                )
                types = {entry["schema_name"]: entry["schema_type"] for entry in listed}
                for name, (_, expected) in metadata_like.items():
                    assert types[name] == expected, f"{name} under NO_BACKSLASH_ESCAPES"
                prefixed = helpers.tool_list(
                    await call(
                        "db.list_schemas",
                        {"connection_id": connection_id, "name_prefix": "my_mariadb_rest", "limit": 5},
                    )
                )
                assert [entry["schema_name"] for entry in prefixed] == ["my_mariadb_rest_service_notes"]
            finally:
                await call(
                    "db.execute_sql",
                    {"connection_id": connection_id,
                     "sql": "SET SESSION sql_mode = REPLACE(@@sql_mode, 'NO_BACKSLASH_ESCAPES', '')"},
                )
        finally:
            for name in metadata_like:
                await call(
                    "db.execute_sql",
                    {
                        "connection_id": connection_id,
                        "sql": f"DROP SCHEMA IF EXISTS `{name}`",
                    },
                )

        await _list_schemas_in_pages(call, connection_id)

        # One object of every type db.list_objects knows about. All are single
        # statements without embedded semicolons, so split_script handles them
        # without a DELIMITER dance. The trigger sits on `noted` rather than on
        # `items` so it cannot interfere with the row assertions below.
        objects_script = (
            f"CREATE TABLE `{schema}`.`noted` (id INT) COMMENT 'a noted table';"
            f"CREATE TABLE `{schema}`.`versioned` (id INT) WITH SYSTEM VERSIONING;"
            f"CREATE TABLE `{schema}`.`orders` "
            f"(id INT PRIMARY KEY, item_id INT NOT NULL, "
            f"CONSTRAINT fk_orders_item FOREIGN KEY (item_id) "
            f"REFERENCES `{schema}`.`items` (id));"
            # A composite foreign key whose columns are declared in an order
            # other than the table's own, so that the two candidate orderings of
            # the reference mapping can be told apart at all.
            f"CREATE TABLE `{schema}`.`pairs` "
            f"(low INT, high INT, PRIMARY KEY (low, high));"
            f"CREATE TABLE `{schema}`.`pair_refs` "
            f"(id INT PRIMARY KEY, second INT NOT NULL, first INT NOT NULL, "
            f"CONSTRAINT fk_pair FOREIGN KEY (first, second) "
            f"REFERENCES `{schema}`.`pairs` (low, high));"
            f"CREATE VIEW `{schema}`.`item_ids` AS "
            f"SELECT id FROM `{schema}`.`items`;"
            f"CREATE FUNCTION `{schema}`.`answer`(bonus INT) RETURNS INT "
            f"COMMENT 'the answer' RETURN 42 + bonus;"
            f"CREATE PROCEDURE `{schema}`.`noop`(OUT total INT, step INT DEFAULT 1) "
            f"SET total = step;"
            f"CREATE SEQUENCE `{schema}`.`counter`;"
            f"CREATE TRIGGER `{schema}`.`noted_bi` BEFORE INSERT "
            f"ON `{schema}`.`noted` FOR EACH ROW SET NEW.id = NEW.id;"
            f"CREATE EVENT `{schema}`.`nightly` ON SCHEDULE EVERY 1 DAY "
            f"DO SELECT 1;"
        )
        objects_result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "sql_script": objects_script},
        )
        assert objects_result.is_error is False
        assert len(helpers.tool_payload(objects_result)) == 11

        async def list_objects(object_type=None, **arguments):
            """Calls db.list_objects, omitting object_type when not given."""
            if object_type is not None:
                arguments["object_type"] = object_type
            result = await call(
                "db.list_objects",
                {"connection_id": connection_id, "schema_name": schema, **arguments},
            )
            assert result.is_error is False, helpers.tool_payload(result)
            return helpers.tool_list(result)

        # object_type defaults to table: base tables and the system-versioned
        # table, but neither the view nor the sequence.
        default_tables = await list_objects()
        assert [entry["name"] for entry in default_tables] == [
            "items",
            "noted",
            "orders",
            # The server's own collation order, which puts `pairs` before
            # `pair_refs` rather than sorting the underscore first.
            "pairs",
            "pair_refs",
            "versioned",
        ]
        assert default_tables == await list_objects("table")
        # Tables carry their comment.
        comments = {entry["name"]: entry["comment"] for entry in default_tables}
        assert comments["noted"] == "a noted table"

        # Views are listed separately, also with a comment column.
        views = await list_objects("view")
        assert [entry["name"] for entry in views] == ["item_ids"]
        assert "comment" in views[0]

        # Routines are split by ROUTINE_TYPE, and carry a name only.
        assert await list_objects("function") == [{"name": "answer"}]
        assert await list_objects("procedure") == [{"name": "noop"}]

        # Triggers and events likewise.
        assert await list_objects("trigger") == [{"name": "noted_bi"}]
        assert await list_objects("event") == [{"name": "nightly"}]

        # Sequences carry their value data type instead of a comment.
        sequences = await list_objects("sequence")
        assert [entry["name"] for entry in sequences] == ["counter"]
        assert "bigint" in sequences[0]["datatype"].lower()

        # The object type is matched case-insensitively, an unknown one errors
        # out and an unknown schema is simply empty.
        assert await list_objects("TABLE") == default_tables
        bad_type = await call(
            "db.list_objects",
            {
                "connection_id": connection_id,
                "schema_name": schema,
                "object_type": "sequences",
            },
        )
        assert bad_type.is_error is True
        # The tool's OWN words reach the client, not just the error flag. The db
        # group is the largest and this is its only assertion of that, so it is
        # the one that fails if the refusal stops being a `ToolError`: on SDK 2.1
        # the SDK then treats it as a crash and the payload is reduced to
        # "Error executing tool db.list_objects".
        bad_type_payload = helpers.tool_payload(bad_type)
        assert "is not a supported object type" in bad_type_payload, bad_type_payload
        missing_schema = await call(
            "db.list_objects",
            {"connection_id": connection_id, "schema_name": "no_such_schema_here"},
        )
        assert missing_schema.is_error is False
        assert (helpers.tool_payload(missing_schema) or []) == []

        # Paged: two pages of 4 and 2 make up the listing; a short page is the
        # last one.
        first, second = await list_objects(limit=4), await list_objects(limit=4, offset=4)
        assert [len(first), len(second)] == [4, 2]
        assert first + second == default_tables
        assert await list_objects(limit=4, offset=8) == []

        # A name prefix: "pair_" does not take _ as a wildcard (no `pairs`),
        # case is ignored, and it pages.
        async def object_names(**arguments):
            return [row["name"] for row in await list_objects(**arguments)]

        assert await object_names(name_prefix="pair_") == ["pair_refs"]
        assert await object_names(name_prefix="PAI") == ["pairs", "pair_refs"]
        assert await object_names(name_prefix="pai", limit=1, offset=1) == ["pair_refs"]
        assert await object_names(name_prefix="") == [row["name"] for row in default_tables]

        # "all" lists every type in one call, each row with its type and the
        # columns its type has, sorted by name in the server's collation (as
        # `pairs` before `pair_refs`), then type.
        every = await list_objects("all")
        assert [(row["name"], row["type"]) for row in every] == [
            ("answer", "function"),
            ("counter", "sequence"),
            ("items", "table"),
            ("item_ids", "view"),
            ("nightly", "event"),
            ("noop", "procedure"),
            ("noted", "table"),
            ("noted_bi", "trigger"),
            ("orders", "table"),
            ("pairs", "table"),
            ("pair_refs", "table"),
            ("versioned", "table"),
        ]
        by_name = {row["name"]: row for row in every}
        assert by_name["noted"] == {"name": "noted", "type": "table", "comment": "a noted table"}
        assert by_name["answer"] == {"name": "answer", "type": "function"}
        assert set(by_name["counter"]) == {"name", "type", "datatype"}
        assert "bigint" in by_name["counter"]["datatype"].lower()
        assert await list_objects("ALL") == every

        # Pages, a prefix and names apply to the whole list.
        assert await list_objects("all", limit=5) + await list_objects(
            "all", limit=10, offset=5
        ) == every
        assert [row["name"] for row in await list_objects("all", name_prefix="no")] == [
            "noop", "noted", "noted_bi",
        ]
        assert [
            (row["name"], row["type"])
            for row in await list_objects(
                "all", object_names=["NOOP", "counter", "no_such_object"]
            )
        ] == [("counter", "sequence"), ("noop", "procedure")]
        assert await list_objects("all", object_names=[]) == []

        # A list of types lists just those, in the same shape.
        assert await list_objects(["view", "sequence", "view"]) == [
            by_name["counter"], by_name["item_ids"],
        ]
        # object_names works on one type too, in that type's shape.
        assert await list_objects("function", object_names=["Answer"]) == [{"name": "answer"}]

        for bad_types, words in (
            (["table", "tables"], "is not a supported object type"),
            ([], "non-empty list"),
        ):
            refused = await call(
                "db.list_objects",
                {"connection_id": connection_id, "schema_name": schema, "object_type": bad_types},
            )
            assert refused.is_error is True
            assert words in helpers.tool_payload(refused)

        # A bad page is refused in the tool's own words (the cases are in
        # test_db_paging.py).
        refused = await call(
            "db.list_objects",
            {"connection_id": connection_id, "schema_name": schema, "limit": 0},
        )
        assert refused.is_error is True
        assert "'limit' must be at least 1" in helpers.tool_payload(refused)

        async def get_details(object_name, object_type=None):
            """Calls db.get_object_details, omitting object_type if not given."""
            arguments = {
                "connection_id": connection_id,
                "schema_name": schema,
                "object_name": object_name,
            }
            if object_type is not None:
                arguments["object_type"] = object_type
            result = await call("db.get_object_details", arguments)
            assert result.is_error is False
            return helpers.tool_payload(result)

        # The referenced side of the foreign key: `items` is described with its
        # own columns and primary key, and sees the incoming 1:n reference.
        items_details = await get_details("items")
        assert items_details["basic"] == {
            "schema": schema,
            "name": "items",
            "type": "table",
            "comment": "",
        }
        item_columns = items_details["columns"]
        assert [entry["name"] for entry in item_columns] == ["id", "name"]
        # The flag columns are SQL comparisons, so they arrive as 1/0 rather
        # than as JSON booleans.
        assert item_columns[0]["is_primary"]
        assert item_columns[0]["not_null"]
        assert item_columns[0]["datatype"].startswith("int")
        assert not item_columns[1]["is_primary"]

        # Only `items`' own PRIMARY constraint, on its own `id` column: joining
        # the constraint tables on the schema alone would drag in the primary
        # keys of every other table in the schema.
        assert items_details["constraints"] == [
            {
                "constraint_name": "PRIMARY",
                "constraint_type": "PRIMARY KEY",
                "column_name": "id",
            }
        ]

        # The incoming reference is reported as 1:n with an expanded mapping.
        assert len(items_details["references"]) == 1
        incoming = items_details["references"][0]
        assert incoming["name"] == "orders"
        assert incoming["ref_column_names"] == "item_id"
        assert incoming["reference_mapping"]["kind"] == "1:n"
        assert incoming["reference_mapping"]["to_many"]
        assert incoming["reference_mapping"]["referenced_table"] == "orders"
        assert incoming["reference_mapping"]["column_mapping"] == [
            {"base": "id", "ref": "item_id"}
        ]

        # The referencing side sees the same foreign key as an outgoing n:1.
        orders_details = await get_details("orders", "table")
        outgoing = [
            entry
            for entry in orders_details["references"]
            if entry["reference_mapping"]["kind"] == "n:1"
        ]
        assert len(outgoing) == 1
        assert outgoing[0]["name"] == "items"
        assert not outgoing[0]["reference_mapping"]["to_many"]
        assert outgoing[0]["reference_mapping"]["referenced_table"] == "items"
        assert outgoing[0]["reference_mapping"]["column_mapping"] == [
            {"base": "item_id", "ref": "id"}
        ]
        # Both constraints of `orders` are reported, the primary key and the
        # foreign key.
        assert {
            (entry["constraint_type"], entry["column_name"])
            for entry in orders_details["constraints"]
        } == {("PRIMARY KEY", "id"), ("FOREIGN KEY", "item_id")}

        # A composite foreign key is reported in the order the KEY declares, not
        # the order the columns happen to sit in the table. `pair_refs` is
        # (id, second, first) with FOREIGN KEY (first, second) REFERENCES
        # pairs (low, high), so the two orders disagree and only the key's makes
        # the mapping reconstructable: first->low, second->high. Ordered by the
        # table instead, it would read second->high, first->low; unordered, it is
        # whatever the plan produced.
        pair_refs_details = await get_details("pair_refs", "table")
        composite = [
            entry
            for entry in pair_refs_details["references"]
            if entry["reference_mapping"]["kind"] == "n:1"
        ]
        assert len(composite) == 1
        assert composite[0]["ref_column_names"] == "first, second"
        assert composite[0]["reference_mapping"]["column_mapping"] == [
            {"base": "first", "ref": "low"},
            {"base": "second", "ref": "high"},
        ]

        # And the same key seen from the referenced side keeps that order too.
        pairs_details = await get_details("pairs", "table")
        incoming_composite = [
            entry
            for entry in pairs_details["references"]
            if entry["name"] == "pair_refs"
        ]
        assert len(incoming_composite) == 1
        assert incoming_composite[0]["ref_column_names"] == "first, second"
        assert incoming_composite[0]["reference_mapping"]["column_mapping"] == [
            {"base": "low", "ref": "first"},
            {"base": "high", "ref": "second"},
        ]

        # A view is described by its columns alone: no constraints, no
        # references.
        view_details = await get_details("item_ids", "view")
        assert view_details["basic"]["type"] == "view"
        assert sorted(view_details) == ["basic", "columns"]
        assert [entry["name"] for entry in view_details["columns"]] == ["id"]

        # A table comment is reported as part of the basic data.
        assert (await get_details("noted"))["basic"]["comment"] == "a noted table"

        # A function reports its parameters and the type it returns, and the
        # RETURNS clause is not mistaken for a parameter.
        function_details = await get_details("answer", "function")
        assert function_details["basic"]["comment"] == "the answer"
        assert function_details["parameters"] == [
            {
                "name": "bonus",
                "mode": "IN",
                "datatype": "int(11)",
                "parameter_default": None,
            }
        ]
        assert function_details["returns"] == "int(11)"

        # A procedure reports its parameters with their mode and default, and
        # returns nothing.
        procedure_details = await get_details("noop", "procedure")
        assert procedure_details["parameters"] == [
            {
                "name": "total",
                "mode": "OUT",
                "datatype": "int(11)",
                "parameter_default": None,
            },
            {
                "name": "step",
                "mode": "IN",
                "datatype": "int(11)",
                "parameter_default": "1",
            },
        ]
        assert procedure_details["returns"] is None

        # A sequence reports its value type and stepping.
        sequence_details = (await get_details("counter", "sequence"))["details"]
        assert sequence_details["data_type"] == "bigint"
        # The information_schema reports the sequence bounds as text, not as
        # numbers, so they arrive as strings.
        assert int(sequence_details["start_value"]) == 1
        assert int(sequence_details["increment"]) == 1

        # A trigger reports what it fires on, and its body.
        trigger_details = (await get_details("noted_bi", "trigger"))["details"]
        assert trigger_details["event_manipulation"] == "INSERT"
        assert trigger_details["action_timing"] == "BEFORE"
        assert trigger_details["action_orientation"] == "ROW"
        assert trigger_details["table_name"] == "noted"
        assert "NEW.id" in trigger_details["action_statement"]
        # A DATETIME has no JSON representation, so it arrives as a string.
        assert isinstance(trigger_details["created"], str)

        # An event reports its schedule, its status and its body.
        event_details = (await get_details("nightly", "event"))["details"]
        assert event_details["event_type"] == "RECURRING"
        assert str(event_details["interval_value"]) == "1"
        assert event_details["interval_field"] == "DAY"
        assert event_details["event_definition"] == "SELECT 1"
        assert isinstance(event_details["starts"], str)

        # An object that does not exist is an error rather than an empty
        # description, whatever its type.
        for arguments in (
            {"object_name": "no_such_table_here"},
            {"object_name": "no_such_routine", "object_type": "procedure"},
            {"object_name": "items", "object_type": "sequence"},
        ):
            rejected = await call(
                "db.get_object_details",
                {
                    "connection_id": connection_id,
                    "schema_name": schema,
                    **arguments,
                },
            )
            assert rejected.is_error is True

        # The same script read from a file on disk (within an allowed path)
        # adds two more rows, exercising the file_path parameter.
        script_path = os.path.join(script_dir, f"{schema}.sql")
        with open(script_path, "w", encoding="utf-8") as script_file:
            script_file.write(
                f"INSERT INTO `{schema}`.`items` (id, name) VALUES (4, 'd');"
                f"INSERT INTO `{schema}`.`items` (id, name) VALUES (5, 'e');"
            )
        file_result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "file_path": script_path},
        )
        assert file_result.is_error is False
        file_statements = helpers.tool_payload(file_result)
        assert isinstance(file_statements, list) and len(file_statements) == 2
        assert file_statements[0]["affected_items_count"] == 1
        assert file_statements[1]["affected_items_count"] == 1

        # A file outside the allowed paths is rejected.
        denied_result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "file_path": "/etc/hosts"},
        )
        assert denied_result.is_error is True
        denied_payload = helpers.tool_payload(denied_result)
        assert "not allowed" in denied_payload, denied_payload

        try:
            # Aggregate SELECT.
            count_result = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": f"SELECT COUNT(*) AS cnt FROM `{schema}`.`items`",
                },
            )
            assert count_result.is_error is False
            assert helpers.tool_rows(count_result)[0]["cnt"] == 5

            # Ordered SELECT returns the rows in insertion order.
            rows_result = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": f"SELECT id, name FROM `{schema}`.`items` ORDER BY id",
                },
            )
            rows = helpers.tool_rows(rows_result)
            assert [row["name"] for row in rows] == ["a", "b", "c", "d", "e"]

            # Parameterized SELECT binds the ? placeholder.
            one_result = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": f"SELECT name FROM `{schema}`.`items` WHERE id = ?",
                    "params": [2],
                },
            )
            one_rows = helpers.tool_rows(one_result)
            assert len(one_rows) == 1 and one_rows[0]["name"] == "b"

            # A procedure that runs two SELECTs returns two result sets from
            # one CALL, in order, rather than the second being dropped.
            procedure_result = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": (
                        f"CREATE PROCEDURE `{schema}`.`two_sets`() BEGIN "
                        f"SELECT id FROM `{schema}`.`items` WHERE id < 3 "
                        "ORDER BY id; "
                        "SELECT 'x' AS letter, 42 AS answer; END"
                    ),
                },
            )
            assert procedure_result.is_error is False

            for tool, sql_key in (
                ("db.execute_sql", "sql"),
                ("db.execute_sql_script", "sql_script"),
            ):
                call_result = await call(
                    tool,
                    {
                        "connection_id": connection_id,
                        sql_key: f"CALL `{schema}`.`two_sets`()",
                    },
                )
                assert call_result.is_error is False
                payload = helpers.tool_payload(call_result)
                entry = payload[0] if isinstance(payload, list) else payload
                assert entry["result_sets"] == [
                    {"columns": ["id"], "rows": [{"id": 1}, {"id": 2}]},
                    {
                        "columns": ["letter", "answer"],
                        "rows": [{"letter": "x", "answer": 42}],
                    },
                ]

            # A statement that returns no rows has an empty list of sets.
            empty = helpers.tool_payload(
                await call(
                    "db.execute_sql",
                    {"connection_id": connection_id, "sql": "SET @x = 1"},
                )
            )
            assert empty["result_sets"] == []
        finally:
            # Drop the test schema.
            drop_result = await call(
                "db.execute_sql",
                {"connection_id": connection_id, "sql": f"DROP SCHEMA `{schema}`"},
            )
            assert drop_result.is_error is False

        # Close the connection.
        close_result = await call("db.close", {"connection_id": connection_id})
        assert close_result.is_error is False

        # The connection id is no longer usable after closing.
        reused = await call(
            "db.execute_sql",
            {"connection_id": connection_id, "sql": "SELECT 1"},
        )
        assert reused.is_error is True


_TRANSACTION_KEYS = {"transaction_rolled_back", "transaction_open", "rollback_error"}


async def _list_schemas_in_pages(call, connection_id):
    """db.list_schemas page by page: the pages make up the whole listing with
    no row twice or missing, and the user-schema filter applies before the
    limit, so a page is full of user schemas although system ones sort first."""

    async def schemas(**arguments):
        result = await call("db.list_schemas", {"connection_id": connection_id, **arguments})
        assert result.is_error is False, helpers.tool_payload(result)
        return helpers.tool_list(result)

    async def script(statement):
        result = await call(
            "db.execute_sql_script",
            {
                "connection_id": connection_id,
                "sql_script": "".join(f"{statement} `{name}`;\n" for name in created + look_alikes),
            },
        )
        assert result.is_error is False, helpers.tool_payload(result)

    created = [f"paging_schema_{i}" for i in range(5)]
    # Names a prefix with an unescaped % or _ would also match.
    look_alikes = ["mcpp_pref_x", "mcpp_prefXx", "mcpp_pref%x", "mcpp_prefYx", "mcpp_sales_eu"]
    try:
        await script("CREATE SCHEMA")
        everything = await schemas()
        user = [row for row in everything if row["schema_type"] == "User Schema"]
        assert len(user) >= 5 and len(everything) > len(user)

        for include_system, expected in ((True, everything), (False, user)):
            pages, offset = [], 0
            while True:
                page = await schemas(limit=3, offset=offset, include_system_schemas=include_system)
                pages += page
                if len(page) < 3:
                    break
                offset += 3
            assert pages == expected

        first = await schemas(limit=2, include_system_schemas=False)
        assert first == user[:2]
        assert await schemas(include_system_schemas=False) == user

        # A name prefix: plain text, case ignored, before the page and with
        # the system filter; "" is no filter.
        def names(rows):
            return [row["schema_name"] for row in rows]

        assert await schemas(name_prefix="") == everything
        assert names(await schemas(name_prefix="paging_schema_")) == created
        pages = [await schemas(name_prefix="PAGING_SCHEMA_", include_system_schemas=False, limit=2, offset=o) for o in (0, 2, 4)]
        assert [names(page) for page in pages] == [created[:2], created[2:4], created[4:]]
        assert names(await schemas(name_prefix="paging_schema!")) == []
        assert names(await schemas(name_prefix="pagingXschema")) == []
        assert names(await schemas(name_prefix="mcpp_pref_")) == ["mcpp_pref_x"]
        assert names(await schemas(name_prefix="mcpp_pref%")) == ["mcpp_pref%x"]
        assert names(await schemas(name_prefix="MCPP_Sales")) == ["mcpp_sales_eu"]
        assert "mysql" in names(await schemas(name_prefix="MYS"))
        assert "mysql" not in names(await schemas(name_prefix="MYS", include_system_schemas=False))
    finally:
        await script("DROP SCHEMA IF EXISTS")

    refused = await call("db.list_schemas", {"connection_id": connection_id, "offset": 1})
    assert refused.is_error is True
    assert "needs a 'limit'" in helpers.tool_payload(refused)


async def _transaction_flow(call, connection_id, schema):
    """What a failed script does with the transaction it leaves (issue #125).

    Against a real server, because what matters is the server's state after
    the call: @@in_transaction and whether the pending row is still there.
    The session is the one the db tools keep for the next call, which is
    where a transaction left open used to stay, with its locks.
    """
    items = f"`{schema}`.`items`"

    async def script(sql_script, **options):
        result = await call(
            "db.execute_sql_script",
            {"connection_id": connection_id, "sql_script": sql_script, **options},
        )
        assert result.is_error is False
        entries = helpers.tool_payload(result)
        return entries if isinstance(entries, list) else [entries]

    async def state(item_id):
        """The session's @@in_transaction, and whether the row is there."""
        rows = helpers.tool_rows(await call(
            "db.execute_sql",
            {
                "connection_id": connection_id,
                "sql": (
                    "SELECT @@in_transaction AS in_trx, "
                    f"(SELECT COUNT(*) FROM {items} WHERE id = {item_id}) AS n"
                ),
            },
        ))
        return rows[0]["in_trx"], rows[0]["n"]

    async def sql(statement):
        result = await call(
            "db.execute_sql", {"connection_id": connection_id, "sql": statement}
        )
        assert result.is_error is False

    def failing_insert(item_id):
        return (
            f"INSERT INTO {items} (id, name) VALUES ({item_id}, 'a');"
            f"INSERT INTO {items} (id, name) VALUES ({item_id}, 'b');"
        )

    # The case of the issue: the script opened the transaction and failed in
    # it. Rolled back - the first insert is gone and nothing is open.
    entries = await script("START TRANSACTION;" + failing_insert(95))
    assert "Duplicate entry" in entries[-1]["error"]
    assert entries[-1]["transaction_rolled_back"] is True
    assert await state(95) == (0, 0)

    # Under autocommit=0 the first insert opens the transaction by itself.
    # Back to autocommit before looking: under autocommit=0 the SELECT that
    # looks would open a transaction of its own. SET autocommit = 1 commits
    # whatever is pending, so the row being gone proves the rollback.
    entries = await script("SET autocommit = 0;" + failing_insert(96))
    assert entries[-1]["transaction_rolled_back"] is True
    await sql("SET autocommit = 1")
    assert await state(96) == (0, 0)

    # Even a FAILED first statement opens one under autocommit=0, which the
    # status flags of the reply before it cannot show: the session asks the
    # server after an error. 91 is committed first, so the insert collides.
    await sql(f"INSERT INTO {items} (id, name) VALUES (91, 'a')")
    entries = await script(
        f"SET autocommit = 0; INSERT INTO {items} (id, name) VALUES (91, 'b');"
    )
    assert "Duplicate entry" in entries[-1]["error"]
    assert entries[-1]["transaction_rolled_back"] is True
    await sql("SET autocommit = 1")
    assert await state(91) == (0, 1)

    # A transaction the caller opened in an earlier call is theirs: left
    # open, with the insert before the failure still pending in it.
    await sql("START TRANSACTION")
    entries = await script(failing_insert(97))
    assert entries[-1]["transaction_open"] is True
    assert "transaction_rolled_back" not in entries[-1]
    assert await state(97) == (1, 1)
    await sql("ROLLBACK")
    assert await state(97) == (0, 0)

    # A script that ends its own transaction leaves nothing to settle, even
    # with a failure inside it: its COMMIT kept the first insert.
    entries = await script(
        "START TRANSACTION;" + failing_insert(98) + "COMMIT;",
        stop_on_error=False,
    )
    # START TRANSACTION, the insert, the failing insert, COMMIT.
    assert "error" in entries[2]
    assert "error" not in entries[3]
    assert not _TRANSACTION_KEYS & set(entries[-1])
    assert await state(98) == (0, 1)

    # With stop_on_error false, a failure outside a transaction rolls back
    # nothing: the transaction the script opens after it is meant to stay.
    entries = await script(
        f"DROP TABLE `{schema}`.`not_there`;"
        f"START TRANSACTION; INSERT INTO {items} (id, name) VALUES (92, 'a');",
        stop_on_error=False,
    )
    assert "error" in entries[0]
    assert not _TRANSACTION_KEYS & set(entries[-1])
    assert await state(92) == (1, 1)
    await sql("ROLLBACK")

    # The state is read from the session, not asked for with a query, so a
    # script still sees the diagnostics of the call before it.
    await sql(f"INSERT INTO {items} (id, name) VALUES (93, 'a'), (94, 'b')")
    entries = await script("SELECT ROW_COUNT() AS n;")
    assert helpers.result_set(entries[0])["rows"] == [{"n": 2}]

    # rollback_on_error false: as before the fix, the transaction stays open.
    entries = await script(
        "START TRANSACTION;" + failing_insert(99), rollback_on_error=False
    )
    assert "error" in entries[-1]
    assert not _TRANSACTION_KEYS & set(entries[-1])
    assert await state(99) == (1, 1)
    await sql("ROLLBACK")

    await sql(f"DELETE FROM {items} WHERE id >= 90")


async def _source_flow(uri, script_dir):
    """Runs a development script with two section files, by file_path.

    The tables come from one section, and the body of a procedure - inside a
    DELIMITER block - from lines of the other, as an MSM project's
    development script pulls its sections in.
    """
    schema = "mcp_source_" + uuid.uuid4().hex
    project = os.path.join(script_dir, schema)
    tables = helpers.write_file(
        project,
        "sections/tables.sql",
        f"CREATE TABLE `{schema}`.`t` (id INT PRIMARY KEY);\n"
        f"INSERT INTO `{schema}`.`t` VALUES (1), (2);\n",
    )
    helpers.write_file(
        project,
        "sections/body.sql",
        "-- the body\n"
        f"INSERT INTO `{schema}`.`t` VALUES (3);\n"
        f"SELECT COUNT(*) AS n FROM `{schema}`.`t`;\n"
        "-- not part of it\n",
    )
    script_path = helpers.write_file(
        project,
        "schema_next.sql",
        f"CREATE SCHEMA `{schema}`;\n"
        "SOURCE 'sections/tables.sql';\n"
        "DELIMITER %%\n"
        f"CREATE PROCEDURE `{schema}`.`p`()\n"
        "BEGIN\n"
        "    SOURCE 'sections/body.sql'[ln2:ln3];\n"
        "END%%\n"
        "DELIMITER ;\n",
    )

    async with helpers.mcp_session(["db"]) as call:
        connection_id = helpers.tool_payload(await call("db.connect", {"uri": uri}))
        try:
            entries = helpers.tool_payload(
                await call(
                    "db.execute_sql_script",
                    {"connection_id": connection_id, "file_path": script_path},
                )
            )
            assert [entry.get("error") for entry in entries] == [None] * 4, entries
            # The script's own numbering: the section's two statements are
            # the directive's, and the procedure keeps its place.
            assert [entry["statement_index"] for entry in entries] == [0, 1, 1, 2]
            assert entries[2]["source"] == {
                "file": os.path.realpath(tables),
                "line": 2,
            }

            # The tables, the rows and the procedure built from the sections.
            called = helpers.result_set(
                helpers.tool_payload(
                    await call(
                        "db.execute_sql",
                        {"connection_id": connection_id, "sql": f"CALL `{schema}`.`p`()"},
                    )
                )
            )
            assert called["rows"] == [{"n": 3}]
        finally:
            await call(
                "db.execute_sql",
                {"connection_id": connection_id, "sql": f"DROP SCHEMA IF EXISTS `{schema}`"},
            )
            await call("db.close", {"connection_id": connection_id})


def test_a_development_script_runs_with_its_section_files(sandbox):
    """SOURCE directives against the shared sandbox, as MSM writes them."""
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    asyncio.run(_source_flow(sandbox.uri, sandbox.sandbox_dir))


def test_db_connect_execute_and_close(sandbox):
    """Exercises the db connection/SQL tools against the shared sandbox.

    Runs after test_sandbox_deploy and before test_sandbox_shutdown; the sandbox
    connection is already registered in the secret store by the fixture.
    """
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    asyncio.run(_db_flow(sandbox.uri, sandbox.sandbox_dir))


async def _relations_flow(uri):
    """Drives db.get_object_details over tables related in every way it reports.

    Two schemas: the table `parent` is referenced 1:1 by `twin` (whose primary
    key is the foreign key), 1:n by `line` (composite primary key) and from the
    other schema by `cross_ref`. `loose` references it without a primary key of
    its own, `tree` references itself, `Gadget` has a mixed-case name and
    `checked` a CHECK constraint.
    """
    async with helpers.mcp_session(["db"]) as call:
        connect_result = await call("db.connect", {"uri": uri})
        assert connect_result.is_error is False
        connection_id = helpers.tool_payload(connect_result)
        schema = "mcp_rel_" + uuid.uuid4().hex
        other = "mcp_rel_other_" + uuid.uuid4().hex
        in_mysql = "mcp_rel_" + uuid.uuid4().hex

        async def get_details(object_name, schema_name=schema):
            result = await call(
                "db.get_object_details",
                {
                    "connection_id": connection_id,
                    "schema_name": schema_name,
                    "object_name": object_name,
                },
            )
            assert result.is_error is False, helpers.tool_payload(result)
            return helpers.tool_payload(result)

        try:
            script_result = await call(
                "db.execute_sql_script",
                {
                    "connection_id": connection_id,
                    "sql_script": (
                        f"CREATE SCHEMA `{schema}`;"
                        f"CREATE SCHEMA `{other}`;"
                        f"CREATE TABLE `{schema}`.`parent` (id INT PRIMARY KEY);"
                        f"CREATE TABLE `{schema}`.`twin` (id INT PRIMARY KEY, "
                        f"CONSTRAINT fk_twin_parent FOREIGN KEY (id) "
                        f"REFERENCES `{schema}`.`parent` (id));"
                        f"CREATE TABLE `{schema}`.`line` (line_no INT, "
                        f"order_id INT, PRIMARY KEY (order_id, line_no), "
                        f"CONSTRAINT fk_line_parent FOREIGN KEY (order_id) "
                        f"REFERENCES `{schema}`.`parent` (id));"
                        f"CREATE TABLE `{other}`.`cross_ref` (id INT PRIMARY KEY, "
                        f"note INT, parent_id INT, "
                        f"CONSTRAINT fk_cross_parent FOREIGN KEY (parent_id) "
                        f"REFERENCES `{schema}`.`parent` (id));"
                        f"CREATE TABLE `{schema}`.`loose` (parent_id INT, "
                        f"CONSTRAINT fk_loose_parent FOREIGN KEY (parent_id) "
                        f"REFERENCES `{schema}`.`parent` (id));"
                        f"CREATE TABLE `{schema}`.`tree` (id INT PRIMARY KEY, "
                        f"parent_id INT, CONSTRAINT fk_tree_tree "
                        f"FOREIGN KEY (parent_id) REFERENCES `{schema}`.`tree` (id));"
                        f"CREATE TABLE `{schema}`.`Gadget` (Id INT PRIMARY KEY);"
                        f"CREATE TABLE `{schema}`.`gadget_parts` (id INT PRIMARY KEY, "
                        f"gadget_id INT, CONSTRAINT fk_part_gadget "
                        f"FOREIGN KEY (gadget_id) REFERENCES `{schema}`.`Gadget` (Id));"
                        f"CREATE TABLE `{schema}`.`checked` (id INT PRIMARY KEY, "
                        f"n INT, CONSTRAINT positive_n CHECK (n > 0));"
                    ),
                },
            )
            assert script_result.is_error is False, helpers.tool_payload(script_result)

            references =(await get_details("parent"))["references"]
            assert [
                (
                    entry["name"],
                    entry["reference_mapping"]["kind"],
                    entry["reference_mapping"]["to_many"],
                    entry["reference_mapping"]["referenced_schema"],
                    entry["position"],
                )
                for entry in references
            ] == [
                # twin's primary key is its foreign key to parent: 1:1.
                ("twin", "1:1", False, schema, 1001),
                # line's primary key holds a column of its own too: 1:n.
                ("line", "1:n", True, schema, 1002),
                # Found in the other schema as well.
                ("cross_ref", "1:n", True, other, 1003),
                # loose, without a primary key, is left out.
            ]
            assert references[2]["reference_mapping"]["constraint"] == (
                f"{other}.fk_cross_parent"
            )
            assert references[2]["table_schema"] == schema
            assert references[2]["table_name"] == "parent"

            # The referencing side of the cross-schema key sees it as n:1.
            cross = (await get_details("cross_ref", other))["references"]
            assert [
                (entry["name"], entry["reference_mapping"]["referenced_schema"])
                for entry in cross
            ] == [("parent", schema)]

            # A table referencing itself sees the key from both ends.
            tree = (await get_details("tree"))["references"]
            assert [
                (entry["name"], entry["position"], entry["ref_column_names"])
                for entry in tree
            ] == [("tree", 102, "parent_id"), ("tree", 1002, "parent_id")]

            # Mixed-case names are reported as declared.
            gadget = (await get_details("Gadget"))["references"]
            assert len(gadget) == 1
            assert gadget[0]["name"] == "gadget_parts"
            assert gadget[0]["reference_mapping"]["column_mapping"] == [
                {"base": "Id", "ref": "gadget_id"}
            ]

            # A CHECK constraint has no key columns: one entry, without one.
            assert {
                (entry["constraint_name"], entry["constraint_type"], entry["column_name"])
                for entry in (await get_details("checked"))["constraints"]
            } == {("PRIMARY", "PRIMARY KEY", "id"), ("positive_n", "CHECK", None)}

            # A table in a schema the incoming search skips still sees the
            # foreign keys of its own schema, here its own.
            created = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": (
                        f"CREATE TABLE mysql.`{in_mysql}` (id INT PRIMARY KEY, "
                        f"parent_id INT, FOREIGN KEY (parent_id) "
                        f"REFERENCES mysql.`{in_mysql}` (id))"
                    ),
                },
            )
            assert created.is_error is False, helpers.tool_payload(created)
            assert [
                entry["position"]
                for entry in (await get_details(in_mysql, "mysql"))["references"]
            ] == [102, 1002]
        finally:
            dropped = await call(
                "db.execute_sql",
                {
                    "connection_id": connection_id,
                    "sql": f"DROP TABLE IF EXISTS mysql.`{in_mysql}`",
                },
            )
            assert dropped.is_error is False
            for name in (other, schema):
                dropped = await call(
                    "db.execute_sql",
                    {
                        "connection_id": connection_id,
                        "sql": f"DROP SCHEMA IF EXISTS `{name}`",
                    },
                )
                assert dropped.is_error is False
            await call("db.close", {"connection_id": connection_id})


def test_object_details_relations(sandbox):
    """db.get_object_details reports constraints and references in every shape.

    Runs between test_sandbox_deploy and test_sandbox_shutdown, like the test
    above.
    """
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    asyncio.run(_relations_flow(sandbox.uri))


async def _schema_columns_flow(uri):
    """Drives db.get_schema_columns over a schema with every kind of key.

    `beta` has a composite primary key declared in an order other than the
    table's, a unique key and a foreign key to `alpha`. `gamma` has no primary
    key and a composite foreign key to `beta`. A table in another schema
    references `alpha`, which must not show up in this schema's description.
    """
    async with helpers.mcp_session(["db"]) as call:
        connect_result = await call("db.connect", {"uri": uri})
        assert connect_result.is_error is False
        connection_id = helpers.tool_payload(connect_result)
        schema = "mcp_cols_" + uuid.uuid4().hex
        other = "mcp_cols_other_" + uuid.uuid4().hex

        async def schema_columns(**arguments):
            result = await call(
                "db.get_schema_columns",
                {"connection_id": connection_id, "schema_name": schema, **arguments},
            )
            assert result.is_error is False, helpers.tool_payload(result)
            return helpers.tool_payload(result)

        try:
            script_result = await call(
                "db.execute_sql_script",
                {
                    "connection_id": connection_id,
                    "sql_script": (
                        f"CREATE SCHEMA `{schema}`;"
                        f"CREATE SCHEMA `{other}`;"
                        f"CREATE TABLE `{schema}`.`alpha` (id INT PRIMARY KEY, "
                        f"code VARCHAR(10) UNIQUE, "
                        f"name VARCHAR(20) COMMENT 'the name') COMMENT 'first';"
                        f"CREATE TABLE `{schema}`.`beta` (a INT, b INT, "
                        f"alpha_id INT, PRIMARY KEY (b, a), "
                        f"CONSTRAINT uq_beta UNIQUE (alpha_id, a), "
                        f"CONSTRAINT fk_beta_alpha FOREIGN KEY (alpha_id) "
                        f"REFERENCES `{schema}`.`alpha` (id));"
                        f"CREATE TABLE `{schema}`.`gamma` (x INT, y INT, "
                        f"CONSTRAINT fk_gamma_beta FOREIGN KEY (y, x) "
                        f"REFERENCES `{schema}`.`beta` (b, a));"
                        f"CREATE VIEW `{schema}`.`v_alpha` AS "
                        f"SELECT id, code FROM `{schema}`.`alpha`;"
                        f"CREATE TABLE `{other}`.`delta` (id INT PRIMARY KEY, "
                        f"alpha_id INT, FOREIGN KEY (alpha_id) "
                        f"REFERENCES `{schema}`.`alpha` (id));"
                    ),
                },
            )
            assert script_result.is_error is False, helpers.tool_payload(script_result)

            described = await schema_columns()
            assert described["schema"] == schema
            # No limit, no page flag.
            assert "has_more_pages" not in described
            objects = {entry["name"]: entry for entry in described["objects"]}
            assert [entry["name"] for entry in described["objects"]] == [
                "alpha",
                "beta",
                "gamma",
                "v_alpha",
            ]

            alpha = objects["alpha"]
            assert (alpha["type"], alpha["comment"]) == ("table", "first")
            # The columns are exactly the rows db.get_object_details reports.
            details = await call(
                "db.get_object_details",
                {
                    "connection_id": connection_id,
                    "schema_name": schema,
                    "object_name": "alpha",
                },
            )
            assert alpha["columns"] == helpers.tool_payload(details)["columns"]
            assert alpha["keys"] == [
                {"name": "PRIMARY", "type": "PRIMARY KEY", "columns": ["id"]},
                {"name": "code", "type": "UNIQUE", "columns": ["code"]},
            ]
            # delta, in the other schema, points at alpha but is not listed.
            assert alpha["foreign_keys"] == []

            beta = objects["beta"]
            assert [column["name"] for column in beta["columns"]] == [
                "a",
                "b",
                "alpha_id",
            ]
            # Key columns in the order the key declares them.
            assert beta["keys"] == [
                {"name": "PRIMARY", "type": "PRIMARY KEY", "columns": ["b", "a"]},
                {"name": "uq_beta", "type": "UNIQUE", "columns": ["alpha_id", "a"]},
            ]
            assert beta["foreign_keys"] == [
                {
                    "name": "fk_beta_alpha",
                    "columns": ["alpha_id"],
                    "referenced_schema": schema,
                    "referenced_table": "alpha",
                    "referenced_columns": ["id"],
                }
            ]

            gamma = objects["gamma"]
            assert gamma["keys"] == []
            assert gamma["foreign_keys"] == [
                {
                    "name": "fk_gamma_beta",
                    "columns": ["y", "x"],
                    "referenced_schema": schema,
                    "referenced_table": "beta",
                    "referenced_columns": ["b", "a"],
                }
            ]

            # A view has columns but no keys.
            view = objects["v_alpha"]
            assert view["type"] == "view"
            assert [column["name"] for column in view["columns"]] == ["id", "code"]
            assert "keys" not in view and "foreign_keys" not in view

            # Pages: two of two, the second the last one.
            first = await schema_columns(limit=2)
            second = await schema_columns(limit=2, offset=2)
            assert [entry["name"] for entry in first["objects"]] == ["alpha", "beta"]
            assert first["has_more_pages"] is True
            assert [entry["name"] for entry in second["objects"]] == [
                "gamma",
                "v_alpha",
            ]
            assert second["has_more_pages"] is False
            assert first["objects"] + second["objects"] == described["objects"]

            # Named objects only, ignoring case; unknown names are left out.
            named = await schema_columns(object_names=["GAMMA", "no_such_table"])
            assert [entry["name"] for entry in named["objects"]] == ["gamma"]
            assert named["objects"][0] == gamma

            # An unknown schema has no objects.
            unknown = await call(
                "db.get_schema_columns",
                {"connection_id": connection_id, "schema_name": "no_such_schema_here"},
            )
            assert unknown.is_error is False
            assert helpers.tool_payload(unknown)["objects"] == []

            # Bad arguments are refused in the tool's own words.
            for arguments, words in (
                ({"limit": 0}, "'limit' must be at least 1"),
                ({"offset": 2}, "An 'offset' needs a 'limit'"),
            ):
                refused = await call(
                    "db.get_schema_columns",
                    {"connection_id": connection_id, "schema_name": schema, **arguments},
                )
                assert refused.is_error is True
                assert words in helpers.tool_payload(refused)
        finally:
            for name in (other, schema):
                dropped = await call(
                    "db.execute_sql",
                    {
                        "connection_id": connection_id,
                        "sql": f"DROP SCHEMA IF EXISTS `{name}`",
                    },
                )
                assert dropped.is_error is False
            await call("db.close", {"connection_id": connection_id})


def test_schema_columns(sandbox):
    """db.get_schema_columns describes a schema's tables and views in one call.

    Runs between test_sandbox_deploy and test_sandbox_shutdown, like the tests
    above.
    """
    if not sandbox.deployed:
        pytest.skip("sandbox was not deployed")

    asyncio.run(_schema_columns_flow(sandbox.uri))

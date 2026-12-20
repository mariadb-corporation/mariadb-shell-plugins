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
# 51 Franklin St, Fifth Floor, Boston, MA 02110-1301 USA

"""Two catalogs of a schema compared, object by object.

A catalog (diagrams.CATALOG_FORMAT) is what mariadb-lsp's outline reads from
CREATE statements. compare_catalogs takes the one a project (or a release,
or a deployment) states as `expected` and the one of a schema on a server
(live_schema.live_catalog) as `actual`, and tells what the server has more,
lacks, or has differently: the drift. Two versions of a project compare
the same way, the later one as `actual`; restricted() limits both to some
objects.

The two were written differently: the expected one by a person, the actual
one by the server's SHOW CREATE, which spells types and expressions its own
way, names what was left unnamed and adds what a CREATE statement implies.
The rules that keep that from counting as a difference:

- What the expected side leaves unset and the server fills with a default
  of its own is not compared: a table's engine, character set, collation
  and row format, a sequence's bounds, an index's algorithm.
- What has a known default is compared with it filled in: a column without
  a DEFAULT has DEFAULT NULL, a view is ALGORITHM=UNDEFINED and SQL
  SECURITY DEFINER, a generated column is VIRTUAL, an event is enabled.
- Types compare by the outline's `column_type` (the server's own spelling,
  outline feature column_types) where both sides have it, else as written
  without display widths; expressions (defaults, generated columns,
  checks, partitioning) without quoting, case and spacing.
- An object the expected side leaves unnamed (an index, a check, a foreign
  key) is found by what it is made of.
- The server's own additions are not differences: the index it makes for
  a foreign key, the unique key of a SERIAL column, the JSON_VALID check
  and the binary collation of a JSON column.

Some texts the server rewrites beyond what these rules undo: a view's
SELECT always (qualified names, aliases, its own function names), and so the
expression of a check, a generated column, a DEFAULT or a partitioning
(INSTR becomes LOCATE, LENGTH becomes OCTET_LENGTH, parentheses go). Where
two such texts still differ, nothing here can tell a rewrite from a change,
so the difference is listed as `uncertain`, apart from the changes, and does
not make the schemas unequal.

mariadb-lsp's `canonical` command (lsp-server docs/canonical-format.md)
settles most of them: it keys both texts of a pair by what they mean, the
server's rewrites folded. canonical_request asks for the keys of every
uncertain pair in one request, verdicts reads the answer, and
compare_catalogs, given the verdicts, drops a pair whose keys are equal and
counts one whose keys differ as a change. A pair without both keys stays
uncertain, with the binary's reason.

This module has no shell imports, nor do the modules it imports.
"""

import re
from typing import Callable, Optional

from msm_plugin.lib.diagrams import unescape_string
from msm_plugin.lib.script_format import normalize_line_breaks
from msm_plugin.lib.statements import unqualified

# The kinds of a comparison's result. A catalog has routines; here
# procedures and functions are apart, as their names are on a server.
DIFF_KINDS = ("tables", "views", "procedures", "functions", "triggers", "events", "sequences")

# The parts of a table a comparison lists by name
TABLE_PARTS = ("columns", "indexes", "foreign_keys", "checks")

# Table options that say nothing about the table's definition
_IGNORED_TABLE_OPTIONS = ("auto_increment", "avg_row_length")

# Table options the server fills in where a CREATE TABLE leaves them out
_SERVER_FILLED_TABLE_OPTIONS = ("charset", "collation")

_TOKEN = re.compile(
    r"""'(?:[^'\\]|\\.|'')*'|"(?:[^"\\]|\\.|"")*"|`(?:[^`]|``)*`|\s+|[()]|[^'"`\s()]+""",
    re.DOTALL,
)
_INTRODUCER = re.compile(r"(?:^|(?<=[^\w$]))_(?:utf8mb4|utf8mb3|utf8|latin1|binary|ascii|ucs2)$")
_INT_WIDTH = re.compile(r"\b(tinyint|smallint|mediumint|int|integer|bigint)\(\d+\)")
_NOW = re.compile(r"(?:current_timestamp|now|localtime|localtimestamp)(?:\((\d*)\))?")
_STARTS = re.compile(r"starts'[^']*'")


def _lower(name):
    return name.lower() if isinstance(name, str) else name


def expression_key(text: Optional[str]) -> Optional[str]:
    """An SQL expression as it compares: without spacing, identifier quotes,
    case (outside strings), character set introducers of strings and
    parentheses around the whole of it; `!=` as `<>`, a "string" as a
    'string'. None for None."""
    if text is None:
        return None
    tokens = []
    for token in _TOKEN.findall(text):
        if token.isspace():
            continue
        if token[0] in "'\"":
            if tokens and not tokens[-1][0] in "'\"":
                tokens[-1] = _INTRODUCER.sub("", tokens[-1])
                if not tokens[-1]:
                    tokens.pop()
            if token[0] == '"':
                # As a string (no ANSI_QUOTES), quoted as the server writes it
                token = "'" + token[1:-1].replace('""', '"').replace("'", "''") + "'"
            tokens.append(token)
        elif token[0] == "`":
            tokens.append(token[1:-1].replace("``", "`").lower())
        else:
            tokens.append(token.lower().replace("!=", "<>"))
    while len(tokens) >= 2 and tokens[0] == "(" and tokens[-1] == ")":
        depth = 0
        for position, token in enumerate(tokens):
            depth += (token == "(") - (token == ")")
            if depth == 0:
                break
        if position != len(tokens) - 1:
            break
        tokens = tokens[1:-1]
    return "".join(tokens)


def _default_key(text: Optional[str]) -> Optional[str]:
    """A column's DEFAULT (or ON UPDATE) as it compares: none and NULL are
    one, as are the names of the current time, a number however written,
    and a string however quoted."""
    key = expression_key(text)
    if key is None or key == "null":
        return None
    if key in ("true", "false"):
        return "number:1.0" if key == "true" else "number:0.0"
    now = _NOW.fullmatch(key)
    if now:
        return f"current_timestamp({now.group(1) or ''})"
    bits = re.fullmatch(r"b'([01]+)'", key)
    if bits:
        return f"number:{float(int(bits.group(1), 2))!r}"
    quoted = len(key) >= 2 and key[0] == key[-1] == "'"
    value = key[1:-1] if quoted else key
    try:
        return f"number:{float(value)!r}"
    except ValueError:
        pass
    if quoted:
        return "string:" + unescape_string(value)
    return key


def _is_literal_default(key: Optional[str]) -> bool:
    """Whether a _default_key is of a default the server writes back as
    given: none, a number, a string or the current time; not an expression."""
    return key is None or key.startswith(("number:", "string:", "current_timestamp("))


def _written_type(text: Optional[str]) -> Optional[str]:
    """A type as written, as it compares: lower-cased outside strings,
    without spacing and the display widths of the integer types."""
    key = expression_key(text)
    return None if key is None else _INT_WIDTH.sub(r"\1", key)


def _same_type(expected: dict, actual: dict, typed: str, written: str) -> bool:
    """Whether two typed things (columns, parameters, a function's RETURNS)
    have one type: by the outline's server spelling where both have it."""
    if expected.get(typed) and actual.get(typed):
        return expression_key(expected[typed]) == expression_key(actual[typed])
    return _written_type(expected.get(written)) == _written_type(actual.get(written))


def _own_unqualified(text: Optional[str], schemas: set) -> Optional[str]:
    """A text without the schemas' own names in front of what they qualify:
    an import, and the live catalog, leave them out, a project may not."""
    for schema in schemas:
        text = text if text is None else unqualified(text, schema)
    return text


def _body(text: Optional[str], schemas: set) -> str:
    """A routine, trigger or event body as it compares: as written, but for
    line ends, the white space around it and at the end of its lines, and
    the qualifiers of the schemas' own names."""
    lines = normalize_line_breaks(_own_unqualified(text, schemas) or "").strip().split("\n")
    return "\n".join(line.rstrip() for line in lines)


def _charset_key(name):
    """A character set or collation name as it compares: utf8 is utf8mb3,
    the name the server writes for it."""
    name = _lower(name)
    if not isinstance(name, str):
        return name
    if name == "utf8" or name.startswith("utf8_"):
        return "utf8mb3" + name[4:]
    return name


def _upper(value, default=None):
    return value.upper() if isinstance(value, str) else default


def _change(member: str, expected, actual) -> dict:
    return {"member": member, "expected": expected, "actual": actual}


class _Changes(list):
    """The members two objects differ in, collected by comparing them. One
    marked `uncertain` is a text the server may only have rewritten."""

    def compare(
        self, member: str, expected, actual, key: Callable = lambda value: value,
        uncertain: bool = False,
    ) -> None:
        if key(expected) != key(actual):
            self.append(_change(member, expected, actual))
            if uncertain:
                self[-1]["uncertain"] = True

    def compare_text(self, member: str, expected, actual) -> None:
        """Compares an expression the server may rewrite: uncertain where
        both sides have one."""
        self.compare(
            member, expected, actual, expression_key,
            uncertain=expected is not None and actual is not None,
        )


# What a verdict says of an uncertain pair: one meaning, or two
_SAME = "same"
_DIFFERENT = "different"

# The members of an uncertain entry that tell it from any other
_UNCERTAIN_KEY = ("kind", "name", "part", "item", "member", "expected", "actual")


def _uncertain_key(entry: dict) -> tuple:
    """What a verdict on an uncertain entry is stored by."""
    return tuple(entry.get(member) for member in _UNCERTAIN_KEY)


class _Uncertain(list):
    """The uncertain changes found so far, each with where it is, and the
    verdicts that settle them (_uncertain_key -> _SAME, _DIFFERENT, or the
    {reason, detail} of why there is none)."""

    def __init__(self, verdicts: Optional[dict] = None):
        super().__init__()
        self.verdicts = verdicts or {}

    def sorted_out(self, changes: list, **where) -> list:
        """The changes that are certain, a settled one included; the
        uncertain ones go here, a pair settled as the same nowhere."""
        certain = []
        for change in changes:
            if not change.pop("uncertain", False):
                certain.append(change)
                continue
            entry = {**where, **change}
            verdict = self.verdicts.get(_uncertain_key(entry))
            if verdict == _SAME:
                continue
            if verdict == _DIFFERENT:
                certain.append(change)
                continue
            if isinstance(verdict, dict):
                entry.update(verdict)
            self.append(entry)
        return certain


# -----------------------------------------------------------------------------
# Tables

def _option(table: dict, name: str):
    return (table.get("options") or {}).get(name)


def _is_json(column: dict) -> bool:
    return _written_type(column.get("type")) == "json"


def _column_changes(expected: dict, actual: dict, expected_table: dict, actual_table: dict) -> list:
    changes = _Changes()
    if not _same_type(expected, actual, "column_type", "type"):
        changes.append(_change("type", expected.get("type"), actual.get("type")))
    primary = {
        column.lower()
        for index in expected_table.get("indexes", []) if index.get("kind") == "primary"
        for column in index.get("columns", [])
    }
    nullable = (
        expected.get("nullable", True)
        and not expected.get("auto_increment")
        and expected["name"].lower() not in primary
    )
    changes.compare("nullable", bool(nullable), bool(actual.get("nullable", True)))
    for member in ("default", "on_update"):
        stated, live = _default_key(expected.get(member)), _default_key(actual.get(member))
        changes.compare(
            member, expected.get(member), actual.get(member), _default_key,
            uncertain=None not in (stated, live)
            and not (_is_literal_default(stated) and _is_literal_default(live)),
        )
    for member in ("auto_increment", "invisible"):
        changes.compare(member, bool(expected.get(member)), bool(actual.get(member)))
    changes.compare("comment", expected.get("comment") or "", actual.get("comment") or "")
    changes.compare_text("generated", expected.get("generated"), actual.get("generated"))
    if expected.get("generated") is not None and actual.get("generated") is not None:
        changes.compare(
            "generated_storage",
            _upper(expected.get("generated_storage"), "VIRTUAL"),
            _upper(actual.get("generated_storage"), "VIRTUAL"),
        )
    # A column the server writes no character set for has its table's
    for member in ("charset", "collation"):
        stated, live = expected.get(member), actual.get(member)
        of_table = _option(actual_table, member)
        if stated:
            if (live or of_table) and _charset_key(stated) != _charset_key(live or of_table):
                changes.append(_change(member, stated, live or of_table))
        elif (
            live and of_table and _charset_key(live) != _charset_key(of_table)
            and not _is_json(expected) and not expected.get("collation")
            and not expected.get("charset")
        ):
            # Stated on the server only: the column no longer has its table's
            changes.append(_change(member, None, live))
    return changes


def _key_parts(index: dict) -> tuple:
    parts = index.get("key_parts")
    if not parts:
        return tuple((column.lower(), None, "ASC") for column in index.get("columns", []))
    return tuple(
        (_lower(part.get("column")), part.get("length"), _upper(part.get("order"), "ASC"),
         expression_key(part.get("expression")))
        if part.get("expression") is not None
        else (_lower(part.get("column")), part.get("length"), _upper(part.get("order"), "ASC"))
        for part in parts
    )


def _index_changes(expected: dict, actual: dict) -> list:
    changes = _Changes()
    changes.compare("kind", expected.get("kind"), actual.get("kind"))
    if _key_parts(expected) != _key_parts(actual):
        changes.append(_change("columns", expected.get("columns"), actual.get("columns")))
    if expected.get("using") and actual.get("using"):
        changes.compare("using", expected["using"], actual["using"], _upper)
    changes.compare("comment", expected.get("comment") or "", actual.get("comment") or "")
    changes.compare("ignored", bool(expected.get("ignored")), bool(actual.get("ignored")))
    return changes


def _index_signature(index: dict) -> tuple:
    return (index.get("kind"), _key_parts(index))


def _reference(foreign_key: dict, own_schemas: set) -> tuple:
    references = foreign_key.get("references") or {}
    schema = _lower(references.get("schema"))
    return (
        None if schema in own_schemas else schema,
        _lower(references.get("table")),
        tuple(column.lower() for column in references.get("columns") or []),
    )


def _foreign_key_signature(foreign_key: dict, own_schemas: set) -> tuple:
    return (
        tuple(column.lower() for column in foreign_key.get("columns", [])),
        _reference(foreign_key, own_schemas),
    )


def _foreign_key_changes(own_schemas: set) -> Callable:
    def changes_of(expected: dict, actual: dict) -> list:
        changes = _Changes()
        changes.compare(
            "columns", expected.get("columns"), actual.get("columns"),
            lambda columns: [column.lower() for column in columns or []],
        )
        if _reference(expected, own_schemas) != _reference(actual, own_schemas):
            changes.append(_change("references", expected.get("references"), actual.get("references")))
        # RESTRICT is what a foreign key does that says nothing, and the server writes nothing for it
        for member in ("on_delete", "on_update"):
            changes.compare(
                member, expected.get(member), actual.get(member),
                lambda action: _upper(action, "RESTRICT"),
            )
        return changes

    return changes_of


def _check_changes(expected: dict, actual: dict) -> list:
    changes = _Changes()
    changes.compare_text("expression", expected.get("expression"), actual.get("expression"))
    return changes


def _matched(expected: list, actual: list, find: Callable) -> tuple:
    """Pairs each expected item with the actual one find(expected item,
    actual items left) gives.

    Returns:
        (pairs, expected items without one, actual items left over).
    """
    left = list(actual)
    pairs, missing = [], []
    for item in expected:
        other = find(item, left)
        if other is None:
            missing.append(item)
        else:
            left.remove(other)
            pairs.append((item, other))
    return pairs, missing, left


def _matched_by_name(expected: list, actual: list) -> tuple:
    """_matched with _by_name, by a lookup instead of a scan per item: a
    schema's tables or a table's columns can be many."""
    named = {}
    for other in actual:
        named.setdefault(_lower(other.get("name")), []).append(other)
    pairs, missing, taken = [], [], set()
    for item in expected:
        others = named.get(_lower(item.get("name")))
        if others:
            other = others.pop(0)
            taken.add(id(other))
            pairs.append((item, other))
        else:
            missing.append(item)
    return pairs, missing, [other for other in actual if id(other) not in taken]


def _by_name(item: dict, others: list) -> Optional[dict]:
    name = _lower(item.get("name"))
    return next((other for other in others if _lower(other.get("name")) == name), None)


def _find_index(index: dict, others: list) -> Optional[dict]:
    if index.get("kind") == "primary":
        return next((other for other in others if other.get("kind") == "primary"), None)
    if index.get("name") is not None:
        return _by_name(index, others)
    signature = _index_signature(index)
    return next((other for other in others if _index_signature(other) == signature), None)


def _find_foreign_key(own_schemas: set) -> Callable:
    def find(foreign_key: dict, others: list) -> Optional[dict]:
        # A name msm gave an unnamed foreign key is the one InnoDB gives it, where
        # the server still names them so; otherwise it is found by what it joins
        found = _by_name(foreign_key, others)
        if found is None and foreign_key.get("generated_name"):
            signature = _foreign_key_signature(foreign_key, own_schemas)
            found = next(
                (other for other in others
                 if _foreign_key_signature(other, own_schemas) == signature),
                None,
            )
        return found

    return find


def _find_check(check: dict, others: list) -> Optional[dict]:
    if check.get("name") is not None:
        return _by_name(check, others)
    key = expression_key(check.get("expression"))
    return next((other for other in others if expression_key(other.get("expression")) == key), None)


def _is_implied_index(index: dict, expected: dict, actual: dict) -> bool:
    """Whether an index only the server has is one it made by itself: for a
    foreign key (on exactly its columns), or as the unique key of a SERIAL
    column."""
    columns = [column.lower() for column in index.get("columns", [])]
    if index.get("kind") == "index":
        return any(
            columns == [column.lower() for column in foreign_key.get("columns", [])]
            for foreign_key in actual.get("foreign_keys", [])
        )
    if index.get("kind") == "unique" and len(columns) == 1:
        return any(
            column["name"].lower() == columns[0] and _written_type(column.get("type")) == "serial"
            for column in expected.get("columns", [])
        )
    return False


def _is_implied_check(check: dict, expected: dict) -> bool:
    """Whether a check only the server has is the JSON_VALID of a column
    the expected table declares as JSON."""
    key = expression_key(check.get("expression")) or ""
    return any(
        _is_json(column) and key == f"json_valid({column['name'].lower()})"
        for column in expected.get("columns", [])
    )


def _name_of(item: dict, other: Optional[dict] = None):
    """What a table's part is listed as: its name, the server's for one the
    expected side leaves unnamed, else what it is made of."""
    for each in (item, other):
        if each is not None and each.get("name") is not None:
            return each["name"]
    if "expression" in item:
        return item["expression"]
    return ", ".join(item.get("columns", []))


def _part_diff(
    pairs: list, missing: list, added: list, changes_of: Callable, uncertain: _Uncertain,
    where: dict,
) -> dict:
    changed = []
    for expected, actual in pairs:
        name = _name_of(expected, actual)
        changed += [
            {"name": name, **change}
            for change in uncertain.sorted_out(changes_of(expected, actual), **where, item=name)
        ]
    return {
        "added": [_name_of(item) for item in added],
        "dropped": [_name_of(item) for item in missing],
        "changed": changed,
    }


def _table_option_changes(expected: dict, actual: dict) -> list:
    changes = _Changes()
    stated = expected.get("options") or {}
    live = actual.get("options") or {}
    for name, value in stated.items():
        if name == "comment" or name in _IGNORED_TABLE_OPTIONS or name.startswith("stats_"):
            continue
        if name in _SERVER_FILLED_TABLE_OPTIONS and live.get(name) is None:
            continue
        key = _charset_key if name in _SERVER_FILLED_TABLE_OPTIONS else _lower
        changes.compare(
            name, value, live.get(name), lambda option: key(str(option)) if option is not None else None
        )
    changes.compare("comment", stated.get("comment") or "", live.get("comment") or "")
    changes.compare_text("partitioning", expected.get("partitioning"), actual.get("partitioning"))
    changes.compare(
        "system_versioning", bool(expected.get("system_versioning")),
        bool(actual.get("system_versioning")),
    )
    return changes


_SERVER_NAMED_CHECK = re.compile(r"CONSTRAINT_\d+", re.IGNORECASE)


def _pair_unnamed_checks(pairs: list, missing: list, added: list) -> None:
    """Pairs the checks the expected side leaves unnamed and that were not
    found by their expression with the ones the server named itself, in
    order: the server may have rewritten the expression. Moves them from
    `missing` and `added` to `pairs`.

    Paired by order, not by meaning: where unnamed checks were both dropped
    and added by hand, a pair may be the wrong two, and canonical keys then
    report it as a changed expression."""
    unnamed = [check for check in missing if check.get("name") is None]
    server_named = [
        check for check in added
        if check.get("name") is None or _SERVER_NAMED_CHECK.fullmatch(check["name"])
    ]
    for stated, live in zip(unnamed, server_named):
        pairs.append((stated, live))
        missing.remove(stated)
        added.remove(live)


def _table_diff(
    expected: dict, actual: dict, own_schemas: set, uncertain: _Uncertain,
) -> Optional[dict]:
    """What a table on the server differs in from the expected one; None
    where nothing. What may only be rewritten goes to `uncertain`."""
    def where(part):
        return {"kind": "tables", "name": expected["name"], "part": part}

    pairs, missing, added = _matched_by_name(expected.get("columns", []), actual.get("columns", []))
    columns = _part_diff(
        pairs, missing, added,
        lambda stated, live: _column_changes(stated, live, expected, actual),
        uncertain, where("columns"),
    )
    common = [_lower(actual_column["name"]) for _, actual_column in pairs]
    columns["reordered"] = common != [
        _lower(column["name"]) for column in actual.get("columns", [])
        if _lower(column["name"]) in common
    ]

    pairs, missing, added = _matched(expected.get("indexes", []), actual.get("indexes", []), _find_index)
    added = [index for index in added if not _is_implied_index(index, expected, actual)]
    indexes = _part_diff(pairs, missing, added, _index_changes, uncertain, where("indexes"))

    pairs, missing, added = _matched(
        expected.get("foreign_keys", []), actual.get("foreign_keys", []),
        _find_foreign_key(own_schemas),
    )
    foreign_keys = _part_diff(
        pairs, missing, added, _foreign_key_changes(own_schemas), uncertain, where("foreign_keys")
    )

    pairs, missing, added = _matched(expected.get("checks", []), actual.get("checks", []), _find_check)
    added = [check for check in added if not _is_implied_check(check, expected)]
    _pair_unnamed_checks(pairs, missing, added)
    checks = _part_diff(pairs, missing, added, _check_changes, uncertain, where("checks"))

    diff = {
        "name": expected["name"],
        "columns": columns,
        "indexes": indexes,
        "foreign_keys": foreign_keys,
        "checks": checks,
        "options": uncertain.sorted_out(
            _table_option_changes(expected, actual), **where("options"), item=None
        ),
    }
    differs = (
        diff["options"] or columns["reordered"]
        or any(diff[part][member] for part in TABLE_PARTS for member in ("added", "dropped", "changed"))
    )
    return diff if differs else None


# -----------------------------------------------------------------------------
# The other kinds

def _view_changes(expected: dict, actual: dict, schemas: set) -> list:
    changes = _Changes()
    changes.compare(
        "algorithm", expected.get("algorithm"), actual.get("algorithm"),
        lambda algorithm: _upper(algorithm, "UNDEFINED"),
    )
    changes.compare(
        "security", expected.get("security"), actual.get("security"),
        lambda security: _upper(security, "DEFINER"),
    )
    changes.compare("check_option", expected.get("check_option"), actual.get("check_option"), _upper)
    changes.compare_text(
        "definition", _own_unqualified(expected.get("definition"), schemas),
        _own_unqualified(actual.get("definition"), schemas),
    )
    return changes


def _parameters_text(routine: dict) -> str:
    return ", ".join(
        " ".join(str(part) for part in (parameter.get("mode"), parameter.get("name"),
                                        parameter.get("type")) if part)
        for parameter in routine.get("parameters") or []
    )


def _routine_changes(expected: dict, actual: dict, schemas: set) -> list:
    changes = _Changes()
    stated, live = expected.get("parameters") or [], actual.get("parameters") or []
    same = len(stated) == len(live) and all(
        _upper(one.get("mode"), "IN") == _upper(other.get("mode"), "IN")
        and _lower(one.get("name")) == _lower(other.get("name"))
        and _same_type(one, other, "column_type", "type")
        for one, other in zip(stated, live)
    )
    if not same:
        changes.append(_change("parameters", _parameters_text(expected), _parameters_text(actual)))
    if not _same_type(expected, actual, "returns_column_type", "returns"):
        changes.append(_change("returns", expected.get("returns"), actual.get("returns")))
    changes.compare(
        "body", expected.get("body"), actual.get("body"), lambda body: _body(body, schemas)
    )
    for member in ("deterministic", "aggregate"):
        changes.compare(member, bool(expected.get(member)), bool(actual.get(member)))
    changes.compare(
        "data_access", expected.get("data_access"), actual.get("data_access"),
        lambda access: _upper(access, "CONTAINS SQL"),
    )
    changes.compare(
        "security", expected.get("security"), actual.get("security"),
        lambda security: _upper(security, "DEFINER"),
    )
    changes.compare("comment", expected.get("comment") or "", actual.get("comment") or "")
    return changes


def _trigger_changes(expected: dict, actual: dict, schemas: set) -> list:
    changes = _Changes()
    for member in ("timing", "events"):
        changes.compare(member, expected.get(member), actual.get(member), _upper)
    changes.compare("table", expected.get("table"), actual.get("table"), _lower)
    changes.compare(
        "update_columns", expected.get("update_columns") or [], actual.get("update_columns") or [],
        lambda columns: [column.lower() for column in columns],
    )
    if expected.get("order") is not None:
        changes.compare("order", expected.get("order"), actual.get("order"), expression_key)
    changes.compare(
        "body", expected.get("body"), actual.get("body"), lambda body: _body(body, schemas)
    )
    return changes


def _event_changes(expected: dict, actual: dict, schemas: set) -> list:
    changes = _Changes()
    stated = expression_key(expected.get("schedule")) or ""
    live = expression_key(actual.get("schedule")) or ""
    if "starts" not in stated:
        # The server writes when a schedule without STARTS started
        live = _STARTS.sub("", live)
    if stated != live:
        changes.append(_change("schedule", expected.get("schedule"), actual.get("schedule")))
    changes.compare(
        "on_completion_preserve", bool(expected.get("on_completion_preserve")),
        bool(actual.get("on_completion_preserve")),
    )
    changes.compare(
        "status", expected.get("status"), actual.get("status"),
        lambda status: _upper(status, "ENABLE"),
    )
    changes.compare("comment", expected.get("comment") or "", actual.get("comment") or "")
    changes.compare(
        "body", expected.get("body"), actual.get("body"), lambda body: _body(body, schemas)
    )
    return changes


def _sequence_changes(expected: dict, actual: dict, _schemas: set) -> list:
    changes = _Changes()
    for member in ("type", "start", "increment", "minvalue", "maxvalue", "cache", "cycle"):
        # What a CREATE SEQUENCE leaves out the server fills in: with a default
        # of its own for these three, by the sequence's type and direction otherwise
        default = _SEQUENCE_DEFAULTS.get(member)
        if expected.get(member) is not None or default is not None:
            changes.compare(
                member, expected.get(member), actual.get(member),
                lambda value: _lower(str(default if value is None else value)),
            )
    return changes


# What a sequence has where its CREATE SEQUENCE does not say
_SEQUENCE_DEFAULTS = {"increment": "1", "cache": "1000", "cycle": False}

_CHANGES_OF = {
    "views": _view_changes,
    "procedures": _routine_changes,
    "functions": _routine_changes,
    "triggers": _trigger_changes,
    "events": _event_changes,
    "sequences": _sequence_changes,
}


def _objects(catalog: dict, kind: str) -> list:
    """A catalog's objects of a kind of DIFF_KINDS."""
    if kind in ("procedures", "functions"):
        return [routine for routine in catalog.get("routines", [])
                if routine.get("kind") == kind[:-1]]
    return catalog.get(kind, [])


def compare_catalogs(expected: dict, actual: dict, verdicts: Optional[dict] = None) -> dict:
    """What a schema (actual, the catalog of a server's) differs in from
    the one expected (a project's, a release's or a deployment's catalog).

    Args:
        expected: The catalog the schema should have.
        actual: The catalog of the schema on the server.
        verdicts: What settles the uncertain texts, from verdicts() on the
            answer to the canonical_request of this comparison's
            `uncertain`; without, every such text is uncertain.

    Returns:
        {tables, views, procedures, functions, triggers, events, sequences:
        {added: [name], dropped: [name], changed: [...]}, equal}. `added`
        are the objects only the actual side has, `dropped` those only the
        expected side has, each named as its own side names it. A changed
        table is {name, columns: {added, dropped, changed, reordered},
        indexes, foreign_keys, checks: {added, dropped, changed}, options:
        [{member, expected, actual}]}, the parts' `changed` each [{name,
        member, expected, actual}], one per member that differs. A changed
        object of another kind is {name, changes: [{member, expected,
        actual}]}. `equal` is whether nothing differs for certain.

        `uncertain` lists the texts that are written differently and may
        only have been rewritten by the server (see the module's rules), each
        {kind, name, part: the table's part or None, item: the column's,
        check's ... name or None, member, expected, actual}: a view's
        `definition`, a check's `expression`, a column's `generated`
        expression or expression `default`, a table's `partitioning`. An
        entry the verdicts have no verdict for also has the `reason` and
        `detail` mariadb-lsp gave for a text it could not key.
    """
    schemas = {expected.get("schema"), actual.get("schema")} - {None}
    own_schemas = {_lower(schema) for schema in schemas}
    result = {}
    uncertain = _Uncertain(verdicts)
    for kind in DIFF_KINDS:
        pairs, missing, added = _matched_by_name(_objects(expected, kind), _objects(actual, kind))
        changed = []
        for stated, live in pairs:
            if kind == "tables":
                diff = _table_diff(stated, live, own_schemas, uncertain)
                if diff is not None:
                    changed.append(diff)
            else:
                changes = uncertain.sorted_out(
                    _CHANGES_OF[kind](stated, live, schemas),
                    kind=kind, name=stated["name"], part=None, item=None,
                )
                if changes:
                    changed.append({"name": stated["name"], "changes": changes})
        result[kind] = {
            "added": [item["name"] for item in added],
            "dropped": [item["name"] for item in missing],
            "changed": changed,
        }
    result["equal"] = not any(
        result[kind][member] for kind in DIFF_KINDS for member in ("added", "dropped", "changed")
    )
    result["uncertain"] = list(uncertain)
    return result


def differing_objects(diff: dict):
    """The objects compare_catalogs' result names, kind by kind: (kind, member,
    entry) for each, member `added` or `dropped` with the name as entry,
    `changed` with the changed object's entry."""
    for kind in DIFF_KINDS:
        for member in ("added", "dropped", "changed"):
            for entry in diff[kind][member]:
                yield kind, member, entry


# -----------------------------------------------------------------------------
# Comparing only some objects

def checked_objects(objects) -> Optional[dict]:
    """`objects` as compare_schema takes it, checked: None (all objects), or
    {kind of DIFF_KINDS: [name]}, each kind optional.

    Raises:
        ValueError: For something else, or an unknown kind.
    """
    if objects is None:
        return None
    if not isinstance(objects, dict):
        raise ValueError("`objects` must be an object of lists of names, or null for all.")
    unknown = set(objects) - set(DIFF_KINDS)
    if unknown:
        raise ValueError(
            f"Unknown object kind `{sorted(unknown)[0]}`; the kinds are {', '.join(DIFF_KINDS)}."
        )
    for kind, names in objects.items():
        # A kind given as null selects none of it, as an empty list does
        if names is None:
            continue
        if not isinstance(names, list) or not all(isinstance(name, str) for name in names):
            raise ValueError(f"`objects.{kind}` must be a list of names.")
    return objects


def wanted_names(objects: dict) -> dict:
    """{kind: {lower-cased name}} of a checked `objects`, every kind there;
    `triggers` None where objects has no triggers list, which stands for
    the triggers of the wanted tables."""
    wanted = {kind: {_lower(name) for name in objects.get(kind) or []} for kind in DIFF_KINDS}
    if "triggers" not in objects:
        wanted["triggers"] = None
    return wanted


def is_wanted(wanted: dict, kind: str, name: str, table: Optional[str] = None) -> bool:
    """Whether wanted_names' result takes an object; `table` is a
    trigger's table."""
    if kind == "triggers" and wanted["triggers"] is None:
        return _lower(table) in wanted["tables"]
    return _lower(name) in wanted[kind]


def restricted(catalog: dict, objects: Optional[dict]) -> dict:
    """A catalog with only the objects a checked `objects` names (all for
    None). A name the catalog lacks is no error: the comparison lists it
    as added or dropped where the other side has it, and not at all where
    neither has. Without a `triggers` list, the named tables bring their
    triggers."""
    if objects is None:
        return catalog
    wanted = wanted_names(objects)
    result = dict(catalog)
    for kind in ("tables", "views", "events", "sequences"):
        result[kind] = [
            item for item in catalog.get(kind) or [] if is_wanted(wanted, kind, item.get("name"))
        ]
    result["routines"] = [
        routine for routine in catalog.get("routines") or []
        if routine.get("kind") in ("procedure", "function")
        and is_wanted(wanted, routine["kind"] + "s", routine.get("name"))
    ]
    result["triggers"] = [
        trigger for trigger in catalog.get("triggers") or []
        if is_wanted(wanted, "triggers", trigger.get("name"), trigger.get("table"))
    ]
    return result


def view_reads(views: list, *catalogs: dict) -> set:
    """The lower-cased names of the tables and views of the schema that the
    given views (catalog views, with the outline's `reads`) read, directly
    or through a view one of the catalogs has."""
    by_name = {}
    for catalog in catalogs:
        for view in catalog.get("views") or []:
            by_name.setdefault(_lower(view.get("name")), []).append(view)
    schemas = {_lower(catalog.get("schema")) for catalog in catalogs} | {None}
    found, todo = set(), list(views)
    while todo:
        for read in todo.pop().get("reads") or []:
            name = _lower(read.get("name"))
            if _lower(read.get("schema")) not in schemas or name in found:
                continue
            found.add(name)
            todo += by_name.get(name, [])
    return found


# -----------------------------------------------------------------------------
# Settling the uncertain texts with mariadb-lsp's canonical keys

def _named(objects: list) -> dict:
    return {_lower(item.get("name")): item for item in objects or []}


def _merged(actual: list, expected: list) -> list:
    """The server's objects, then the expected ones it lacks, paired by
    name as the comparison pairs them."""
    _, missing, _ = _matched_by_name(expected or [], actual or [])
    return list(actual or []) + missing


def _request_columns(columns: list) -> list:
    return [
        {"name": column["name"], "column_type": column["column_type"]}
        if column.get("column_type") else {"name": column["name"]}
        for column in columns
    ]


def _request_tables(expected: dict, actual: dict) -> list:
    """The tables the texts of both sides name, with their columns: the
    server's, and those only the expected side has, so a text of either
    side resolves its names."""
    pairs, missing, added = _matched_by_name(expected.get("tables") or [], actual.get("tables") or [])
    tables = [
        {"name": live["name"],
         "columns": _request_columns(_merged(live.get("columns"), stated.get("columns")))}
        for stated, live in pairs
    ]
    return tables + [
        {"name": table["name"], "columns": _request_columns(table.get("columns") or [])}
        for table in added + missing
    ]


def _query_item(text: str, view: Optional[dict]) -> dict:
    item = {"kind": "query", "text": text}
    if view and view.get("columns"):
        item["columns"] = list(view["columns"])
    return item


def canonical_request(
    uncertain: list, expected: dict, actual: dict, kinds: frozenset = frozenset(),
) -> Optional[dict]:
    """The mariadb-lsp `canonical` request (format 1) for the keys of the
    texts of compare_catalogs' `uncertain`, both sides of every pair in the
    one request, as keys compare only within one answer: items `<n>e` and
    `<n>a`, the expected and the actual text of uncertain[n].

    Args:
        uncertain: compare_catalogs' `uncertain`.
        expected: The catalog compare_catalogs was given as expected.
        actual: The catalog it was given as actual.
        kinds: The item kinds the binary keys besides query and expression
            (lsp.canonical_kinds): a table's `partitioning`, a whole
            PARTITION BY clause, is asked about only with `partitioning`.

    Returns:
        The request, or None where there is nothing to ask.
    """
    stated_views, live_views = _named(expected.get("views")), _named(actual.get("views"))
    live_tables = _named(actual.get("tables"))
    items = []
    for number, entry in enumerate(uncertain):
        # A table as the request's tables name it: the server's name where it has one
        table = live_tables.get(_lower(entry["name"]), {}).get("name", entry["name"])
        if entry["kind"] == "views":
            name = _lower(entry["name"])
            pair = (_query_item(entry["expected"], stated_views.get(name)),
                    _query_item(entry["actual"], live_views.get(name)))
        elif entry["member"] == "partitioning":
            if "partitioning" not in kinds:
                continue
            pair = tuple(
                {"kind": "partitioning", "table": table, "text": text}
                for text in (entry["expected"], entry["actual"])
            )
        elif entry["kind"] == "tables":
            column = {"column": entry["item"]} if entry["member"] == "default" else {}
            pair = tuple(
                {"kind": "expression", "table": table, "text": text, **column}
                for text in (entry["expected"], entry["actual"])
            )
        else:
            continue
        items += [{"id": f"{number}{side}", **item} for side, item in zip("ea", pair)]
    if not items:
        return None
    request = {
        "format": 1,
        "database": actual.get("schema") or expected.get("schema"),
        "tables": _request_tables(expected, actual),
        "views": [
            {key: view.get(key) for key in ("name", "columns", "definition")}
            for view in _merged(actual.get("views"), expected.get("views"))
        ],
        "routines": [
            {"name": routine["name"], "kind": routine.get("kind")}
            for routine in _merged(actual.get("routines"), expected.get("routines"))
        ],
        "items": items,
    }
    return request


def verdicts(uncertain: list, answered: list) -> dict:
    """The verdicts on the uncertain entries canonical_request asked about,
    from the `items` of the binary's answer: same for equal keys, different
    for two keys that differ, else {reason, detail} of the side without a
    key. An entry not asked about has none."""
    keys = {item.get("id"): item for item in answered if isinstance(item, dict)}
    result = {}
    for number, entry in enumerate(uncertain):
        sides = [keys.get(f"{number}{side}") for side in "ea"]
        if None in sides:
            continue
        if all(isinstance(side.get("key"), str) for side in sides):
            same = sides[0]["key"] == sides[1]["key"]
            result[_uncertain_key(entry)] = _SAME if same else _DIFFERENT
            continue
        keyless = next(side for side in sides if not isinstance(side.get("key"), str))
        result[_uncertain_key(entry)] = {
            "reason": keyless.get("reason") or "no-key", "detail": keyless.get("detail"),
        }
    return result

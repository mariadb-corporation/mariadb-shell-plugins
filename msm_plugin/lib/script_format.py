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

"""The MSM script format: section banners, read and written.

The grammar is docs/script-format.md "Section banners". This module is the
one place that reads (get_script_sections) and writes (banner) it. No shell
or msm imports, so management, sections and statements import it at the top.
"""

import re

# A banner's `###` and `---` lines are this wide.
BANNER_WIDTH = 80

# An MSM section banner in text with `\n` line breaks. Every line must start
# at column 0: find_banners checks the first one (a leading `^` would cost
# the regex engine its fast literal search, ten times slower on MB scripts),
# the pattern itself the others. `-- MSM Section <3 digits>: <title>`, then
# description lines (`--` followed by a blank or the line's end), then a
# closing line of `#` only, so a `-- # note` line does not close it. The
# match ends after the closing `#`s; a section's body starts with that
# line's break. Group 1 is the id, group 2 the untrimmed title after the
# colon's blank (None for none: `-- MSM Section 140:Title` is no banner).
SECTION_BANNER = re.compile(
    r"-- #+[ \t]*\n"
    r"-- MSM Section ([0-9]{3}):([ \t][^\n]*)?\n"
    r"(?:--(?:[ \t][^\n]*)?\n)*?"
    r"-- #+(?=[ \t]*$)",
    re.MULTILINE,
)

# A line break: `\n`, `\r\n` or a lone `\r`, as Python's text mode (every
# msm file read) and LSP count them.
_LINE_BREAK = re.compile(r"\r\n?")


def normalize_line_breaks(text: str) -> str:
    """The text with every line break as `\\n`, as msm reads files."""
    return _LINE_BREAK.sub("\n", text) if "\r" in text else text


# The kind section of a deployment script, which has the deployment
# template's order; every other script's ids ascend.
DEPLOYMENT_KIND_ID = "003"


# What a line break can be in without ending an SQL line: a quoted string or
# name. Comments are matched so that a quote in one starts no string; what
# is in an executable comment (`/*! */`, `/*M! */`) is SQL.
_QUOTED_OR_COMMENT = re.compile(
    r"(?P<quoted>'(?:[^'\\]++|\\.)*+'|\"(?:[^\"\\]++|\\.)*+\"|`[^`]*+`)"
    r"|--(?=\s|$)[^\n]*+|#[^\n]*+|/\*(?!M?!).*?\*/",
    re.DOTALL,
)


def indent_sql(sql: str, width: int) -> str:
    """SQL with every line indented but blank ones, and those that start
    within a quoted string or name: blanks there are part of its value."""
    quoted_breaks = {
        match.start() + offset
        for match in _QUOTED_OR_COMMENT.finditer(sql) if match["quoted"]
        for offset, char in enumerate(match["quoted"]) if char == "\n"
    }
    lines, start = [], 0
    for line in sql.split("\n"):
        kept = not line.strip() or start - 1 in quoted_breaks
        lines.append(line if kept else " " * width + line)
        start += len(line) + 1
    return "\n".join(lines)


def rule(char: str) -> str:
    """A full-width comment rule line, e.g. `-- ####...`, without line break."""
    return "-- " + char * (BANNER_WIDTH - 3)


def find_banners(script: str) -> list:
    """The SECTION_BANNER matches in a script with `\\n` line breaks that
    start a line.

    A match that does not start a line is no banner, and the search goes on
    at the next line, not after the match: the lines it covered may hold a
    banner of their own.
    """
    found, position = [], 0
    while (match := SECTION_BANNER.search(script, position)) is not None:
        start = match.start()
        if start == 0 or script[start - 1] == "\n":
            found.append(match)
            position = match.end()
        else:
            position = script.find("\n", start) + 1 or len(script)
    return found


def parse_banner(match: re.Match) -> tuple:
    """The id and the trimmed title of a banner match."""
    return match.group(1), (match.group(2) or "").strip()


def banner(section_id: str, title: str, description_lines: tuple = ()) -> str:
    """An MSM section banner, ending with a line break. An empty
    description line is written as `--`. A description line must hold no
    line break and not be `#` only, which would close the banner."""
    if not re.fullmatch(r"[0-9]{3}", str(section_id)) or "\n" in title or "\r" in title:
        raise ValueError(f"`{section_id}: {title}` cannot be an MSM section banner.")
    for line in description_lines:
        if "\n" in line or "\r" in line or re.fullmatch(r"#+[ \t]*", line):
            raise ValueError(f"`{line}` cannot be a description line of an MSM section banner.")
    lines = [rule("#"), f"-- MSM Section {section_id}: {title.strip()}".rstrip()]
    if description_lines:
        lines.append(rule("-"))
        lines += [f"-- {line}".rstrip() for line in description_lines]
    lines.append(rule("#"))
    return "\n".join(lines) + "\n"


def _check_ids(script: str, matches: list) -> None:
    """Refuses an id that appears twice, and a descending one unless the
    script is a deployment script (its first section is its kind, 003)."""
    ordered = not matches or matches[0].group(1) != DEPLOYMENT_KIND_ID
    seen, highest = {}, None
    for match in matches:
        section_id = match.group(1)
        if section_id in seen or (ordered and highest is not None and section_id < highest):
            line = script.count("\n", 0, match.start()) + 2
            if section_id in seen:
                first = script.count("\n", 0, seen[section_id].start()) + 2
                raise ValueError(
                    f"MSM Section {section_id} appears twice, at lines {first} and {line}."
                )
            raise ValueError(
                f"MSM Section {highest} comes before {section_id} (line {line}); "
                "the sections of this script have to be in ascending order."
            )
        seen[section_id] = match
        highest = max(highest or section_id, section_id)


def get_script_sections(script: str) -> dict:
    """The MSM sections of a script, by id in the order of the script.

    Text before the first banner is the pseudo-section `license`. A
    `\\r\\n` or a lone `\\r` is a line break, as when msm reads a file:
    contents and positions are those of normalize_line_breaks(script),
    which is what msm writes back.

    Each section: `full_content` (banner included), `sql_content` (after the
    banner), `title` (the banner's, "" for `license`), `sql_start` (where
    sql_content starts in full_content), `start_position` / `end_position`
    and `sql_end` (in the script; a section ends before the line break that
    precedes the next banner).

    Raises:
        ValueError: An id appears twice, or one is lower than one before it
            in a script other than a deployment script.
    """
    script = normalize_line_breaks(script)
    matches = find_banners(script)
    _check_ids(script, matches)

    headers = []
    if matches and matches[0].start() > 0:
        headers.append(("license", "", 0, 0))
    for match in matches:
        section_id, title = parse_banner(match)
        headers.append((section_id, title, match.start(), match.end() - match.start()))

    sections = {}
    for index, (section_id, title, start, header_length) in enumerate(headers):
        end = headers[index + 1][2] - 1 if index + 1 < len(headers) else len(script)
        sections[section_id] = {
            "full_content": script[start:end],
            "sql_content": script[start + header_length : end],
            "title": title,
            "sql_start": header_length,
            "sql_end": end,
            "start_position": start,
            "end_position": end,
        }
    return sections


def banner_lines(text: str) -> dict:
    """The banners of a text by 0-based line, each its id. Lines are counted
    as msm reads files (normalize_line_breaks), which is how LSP counts
    them, so they compare with a language server's positions."""
    text = normalize_line_breaks(text)
    return {text.count("\n", 0, match.start()): match.group(1) for match in find_banners(text)}


def banner_difference(texts: list, outline_sections: list):
    """The first place where msm's banners and a language server's differ.

    msm reads banners line by line, so a banner-shaped comment inside a
    string literal, a block comment or a routine body is one to it;
    mariadb-lsp tokenizes the SQL and does not take it (its `outline`
    feature `sections`). Such a script splits differently depending on
    the reader, so msm refuses it.

    Args:
        texts: The texts the outline was made of: the script first, then
            each file of the outline's `includes`, in their order (None for
            one that could not be read, which is skipped).
        outline_sections: The outline's `sections`.

    Returns:
        (text index, 0-based line, id, whether msm sees it), or None where
        both readers agree.
    """
    found = {}
    for entry in outline_sections:
        index = entry["source"] + 1 if isinstance(entry.get("source"), int) else 0
        found.setdefault(index, {})[entry["range"]["start"]["line"]] = entry["id"]
    for index, text in enumerate(texts):
        if text is None:
            continue
        mine, theirs = banner_lines(text), found.get(index, {})
        differing = set(mine) ^ set(theirs)
        if differing:
            line = min(differing)
            return index, line, {**theirs, **mine}[line], line in mine
    return None


def join_sections(sections: dict) -> str:
    """The script of get_script_sections' sections, as msm writes it."""
    return "\n".join(section["full_content"] for section in sections.values())

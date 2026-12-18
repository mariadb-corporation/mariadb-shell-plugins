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

"""msmCoreExt.exportSchemaOverview: a human readable overview of a schema,
in Markdown or HTML.

`overview` builds the document from a schema snapshot and the statements of
its objects and imports nothing of the shell; `export_schema_overview` is the
run, which reads them through msm_plugin.lib.extension_api and writes the file.
"""

import base64
import html
import os
import re

from mysqlsh.plugin_manager import plugin_function

from msm_core_extensions_plugin.common import api

FORMATS = ("markdown", "html")
_EXTENSIONS = {"markdown": "md", "html": "html"}
_FILE_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]*$")

# The selection kinds, in the order the overview lists them; each one's
# object kind is the singular
KINDS = ("tables", "views", "procedures", "functions", "triggers", "events", "sequences")

# A comment line that only draws a rule: ----, ====, ****
_RULE = re.compile(r"^[-=*#/\s]*$")


def comment_text(comment: str) -> str:
    """The text of comment lines as written above a statement: without their
    `--`, `#`, `/*`, `*/` and leading `*` marks and without rule lines."""
    lines = []
    for line in (comment or "").splitlines():
        text = line.strip()
        if _RULE.match(text):
            continue
        if text.startswith(("--", "#")):
            # A line comment keeps its text as written: `-- *note*` stays
            text = re.sub(r"^(--|#)\s?", "", text)
        else:
            text = re.sub(r"^/\*+\s?|\s?\*+/$", "", text)
            text = re.sub(r"^\*\s?", "", text)
        lines.append(text.rstrip())
    while lines and not lines[0]:
        lines.pop(0)
    while lines and not lines[-1]:
        lines.pop()
    return "\n".join(lines)


def _anchor(kind: str, name: str) -> str:
    # Letters and digits of any script stay: a name of non-ASCII letters
    # gets an anchor of its own
    return re.sub(r"[\W_]+", "-", f"{kind}-{name}".lower()).strip("-")


def _value(value) -> str:
    return "" if value is None else str(value)


def _facts(kind: str, item: dict) -> list:
    """(label, value) lines an object of the kind shows above its SQL; an
    empty value is left out."""
    if kind in ("procedure", "function"):
        parameters = ", ".join(
            " ".join(part for part in (p.get("mode"), p.get("name"), p.get("type")) if part)
            for p in item.get("parameters") or []
        )
        facts = [("Parameters", parameters or "none"), ("Returns", item.get("returns")),
                 ("Security", item.get("security"))]
    elif kind == "trigger":
        facts = [("Fires", f"{_value(item.get('timing'))} {_value(item.get('events'))} "
                           f"ON {_value(item.get('table'))}")]
    elif kind == "event":
        facts = [("Schedule", item.get("schedule")), ("Status", item.get("status"))]
    elif kind == "view":
        facts = [("Columns", ", ".join(item.get("columns") or [])), ("Security", item.get("security"))]
    elif kind == "table":
        facts = [("Engine", (item.get("options") or {}).get("engine"))]
    else:
        facts = []
    return [(label, _value(value).strip()) for label, value in facts if _value(value).strip()]


def _comment_clause(kind: str, item: dict) -> str:
    if kind == "table":
        return _value((item.get("options") or {}).get("comment"))
    return _value(item.get("comment"))


def _tables_of(kind: str, item: dict) -> list:
    """(title, header, rows) of the tables an object shows: a table's columns,
    indexes and foreign keys."""
    if kind != "table":
        return []
    primary = {
        column.lower()
        for index in item.get("indexes") or [] if index.get("kind") == "primary"
        for column in index.get("columns") or []
    }
    foreign = {
        column.lower() for key in item.get("foreign_keys") or [] for column in key.get("columns") or []
    }
    columns = []
    for column in item.get("columns") or []:
        name = column.get("name") or ""
        keys = " ".join(
            mark for mark, inside in (("PK", primary), ("FK", foreign)) if name.lower() in inside
        )
        columns.append([
            name, _value(column.get("type")), keys, "YES" if column.get("nullable") else "NO",
            _value(column.get("default")), _value(column.get("comment")),
        ])
    indexes = [
        [
            index.get("name") or ("PRIMARY" if index.get("kind") == "primary" else ""),
            _value(index.get("kind")), ", ".join(index.get("columns") or []),
            _value(index.get("comment")),
        ]
        for index in item.get("indexes") or []
    ]
    keys = []
    for key in item.get("foreign_keys") or []:
        references = key.get("references") or {}
        target = ".".join(part for part in (references.get("schema"), references.get("table")) if part)
        keys.append([
            _value(key.get("name")), ", ".join(key.get("columns") or []),
            f"{target} ({', '.join(references.get('columns') or [])})",
            _value(key.get("on_delete")), _value(key.get("on_update")),
        ])
    tables = []
    if columns:
        tables.append(("Columns", ["Column", "Type", "Key", "Null", "Default", "Comment"], columns))
    if indexes:
        tables.append(("Indexes", ["Index", "Kind", "Columns", "Comment"], indexes))
    if keys:
        tables.append(("Foreign keys", ["Foreign key", "Columns", "References", "On delete",
                                        "On update"], keys))
    return tables


def overview(schema_name: str, selected: dict, statements: dict, fmt: str, title: str = None) -> str:
    """The overview document.

    Args:
        schema_name: The schema.
        selected: The objects by selection kind (extension_api.select_objects).
        statements: {(kind, name): get_object_sql's answer} of the objects.
        fmt: markdown or html.
        title: The document's title; "Schema <name>" by default.
    """
    sections = []
    used = set()
    for plural in KINDS:
        kind = plural[:-1]
        entries = []
        for item in selected.get(plural, []):
            name = item.get("name") or ""
            statement = statements.get((kind, name)) or {}
            # Names that differ only in other characters (a_b, a-b) get
            # anchors of their own
            anchor = base = _anchor(kind, name)
            number = 2
            while anchor in used:
                anchor, number = f"{base}-{number}", number + 1
            used.add(anchor)
            entries.append({
                "kind": kind,
                "name": name,
                "anchor": anchor,
                "comment": _comment_clause(kind, item),
                "notes": comment_text(statement.get("comment", "")),
                "facts": _facts(kind, item),
                "tables": _tables_of(kind, item),
                "sql": (statement.get("sql") or "").strip(),
                "where": (f"{statement['file']}, line {statement['line']}"
                          if statement.get("file") else ""),
            })
        if entries:
            sections.append((plural.capitalize(), kind, entries))
    return _RENDERERS[fmt](title or f"Schema {schema_name}", sections)


def _md_cell(text: str) -> str:
    return text.replace("\\", "\\\\").replace("|", "\\|").replace("\n", "<br>")


def _markdown(title: str, sections: list) -> str:
    out = [f"# {title}", ""]
    for heading, kind, entries in sections:
        out.append(f"- [{heading}](#{_anchor('section', heading)}) ({len(entries)})")
    out.append("")
    for heading, kind, entries in sections:
        out += [f'<a id="{_anchor("section", heading)}"></a>', "", f"## {heading}", ""]
        out += [f"- [{entry['name']}](#{entry['anchor']})" for entry in entries]
        out.append("")
        for entry in entries:
            out += [f'<a id="{entry["anchor"]}"></a>', "", f"### {entry['kind'].capitalize()} `{entry['name']}`", ""]
            if entry["comment"]:
                out += ["  \n".join(entry["comment"].splitlines()), ""]
            if entry["notes"]:
                out += ["\n".join("> " + line if line else ">" for line in entry["notes"].splitlines()), ""]
            for label, value in entry["facts"]:
                out.append(f"- **{label}:** {value}")
            if entry["facts"]:
                out.append("")
            for table_title, header, rows in entry["tables"]:
                out += [f"**{table_title}**", "", "| " + " | ".join(header) + " |",
                        "|" + "|".join("---" for _ in header) + "|"]
                out += ["| " + " | ".join(_md_cell(cell) for cell in row) + " |" for row in rows]
                out.append("")
            if entry["sql"]:
                fence = "````" if "```" in entry["sql"] else "```"
                if entry["where"]:
                    out += [f"*{entry['where']}*", ""]
                out += [f"{fence}sql", entry["sql"], fence, ""]
    return "\n".join(out).rstrip("\n") + "\n"


# The icon of each kind of object, as the MSM Projects view of the VS Code
# extension shows it
ICONS_FOLDER = os.path.join(os.path.dirname(os.path.abspath(__file__)), "icons")


def _icon_css() -> str:
    """CSS classes icon-<kind> with each kind's SVG icon inline, as data URIs."""
    rules = []
    for kind in (plural[:-1] for plural in KINDS):
        with open(os.path.join(ICONS_FOLDER, f"{kind}.svg"), "rb") as f:
            data = base64.b64encode(f.read()).decode("ascii")
        rules.append(f'.icon-{kind}{{background-image:url("data:image/svg+xml;base64,{data}")}}')
    return "\n".join(rules)


_STYLE = """:root{color-scheme:light dark;--fg:#1f2328;--muted:#59636e;--line:#d0d7de;
--soft:#f6f8fa;--accent:#0969da}
@media (prefers-color-scheme:dark){:root{--fg:#e6edf3;--muted:#9198a1;--line:#3d444d;
--soft:#151b23;--accent:#4493f8}.icon{filter:invert(1)}}
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;color:var(--fg);
line-height:1.5}
header{position:sticky;top:0;z-index:1;background:Canvas;border-bottom:1px solid var(--line);
padding:.75rem 1rem;display:flex;gap:.75rem;align-items:center;flex-wrap:wrap}
header h1{font-size:1.25rem;margin:0 auto 0 0}
header input{padding:.3rem .6rem;border:1px solid var(--line);border-radius:6px;min-width:14rem;
background:Canvas;color:var(--fg)}
header button{padding:.3rem .7rem;border:1px solid var(--line);border-radius:6px;
background:var(--soft);color:var(--fg);cursor:pointer}
main{max-width:72rem;margin:0 auto;padding:0 1rem 3rem}
a{color:var(--accent);text-decoration:none}a:hover{text-decoration:underline}
h2{border-bottom:1px solid var(--line);padding-bottom:.3rem;margin-top:2.5rem}
h3{margin:0;font-size:1.05rem;display:flex;align-items:center;gap:.4rem}
.object{border:1px solid var(--line);border-radius:8px;padding:.8rem 1rem;margin:1rem 0;
scroll-margin-top:4.5rem}
.icon{display:inline-block;width:16px;height:16px;flex:none;background-size:16px 16px;
background-repeat:no-repeat;vertical-align:-3px}
.toc{columns:3 14rem;padding-left:0;list-style:none}.toc li{break-inside:avoid}
.count{color:var(--muted)}
code,pre{font-family:ui-monospace,SFMono-Regular,Menlo,monospace}
pre{background:var(--soft);padding:1rem;overflow:auto;border-radius:6px;font-size:.85rem;margin:.5rem 0 0}
details.sql summary{cursor:pointer;color:var(--muted);font-size:.9rem}
details.sql summary:hover{color:var(--accent)}
table{border-collapse:collapse;margin:.5rem 0 1rem;font-size:.9rem}
th,td{border:1px solid var(--line);padding:.3rem .6rem;text-align:left;vertical-align:top}
th{background:var(--soft)}
blockquote{color:var(--muted);border-left:4px solid var(--line);margin:.5rem 0;padding:0 1rem;
white-space:pre-wrap}
.comment{white-space:pre-wrap;margin:.5rem 0}.facts{margin:.5rem 0;padding-left:1.2rem}
.hidden{display:none}"""

_SCRIPT = """const filter=document.getElementById('filter');
filter.addEventListener('input',()=>{const text=filter.value.trim().toLowerCase();
document.querySelectorAll('[data-name]').forEach(item=>{
item.classList.toggle('hidden',!!text&&!item.dataset.name.includes(text));});
document.querySelectorAll('section.kind').forEach(section=>{
section.classList.toggle('hidden',!section.querySelector('.object:not(.hidden)'));});});
function showSql(open){document.querySelectorAll('details.sql').forEach(d=>{d.open=open;});}
document.getElementById('expand').addEventListener('click',()=>showSql(true));
document.getElementById('collapse').addEventListener('click',()=>showSql(false));
window.addEventListener('hashchange',()=>{const target=document.getElementById(location.hash.slice(1));
const sql=target&&target.querySelector('details.sql');if(sql){sql.open=true;}});"""


def _html(title: str, sections: list) -> str:
    """An HTML5 page: sticky header with a filter by name and buttons that
    expand and collapse every statement, an icon per kind, and each object's
    SQL in a <details> element, collapsed."""
    e = html.escape
    out = ["<!DOCTYPE html>", '<html lang="en">', "<head>", '<meta charset="utf-8">',
           '<meta name="viewport" content="width=device-width, initial-scale=1">',
           f"<title>{e(title)}</title>", f"<style>{_STYLE}\n{_icon_css()}</style>", "</head>",
           "<body>", "<header>", f"<h1>{e(title)}</h1>",
           '<input id="filter" type="search" placeholder="Filter by name" aria-label="Filter by name">',
           '<button id="expand" type="button">Expand all SQL</button>',
           '<button id="collapse" type="button">Collapse all SQL</button>', "</header>", "<main>",
           '<ul class="toc">']
    for heading, kind, entries in sections:
        out.append(f'<li><span class="icon icon-{kind}"></span> <a href="#{_anchor("section", heading)}">'
                   f'{e(heading)}</a> <span class="count">({len(entries)})</span></li>')
    out.append("</ul>")
    for heading, kind, entries in sections:
        out += [f'<section class="kind" id="{_anchor("section", heading)}">', f"<h2>{e(heading)}</h2>",
                '<ul class="toc">']
        out += [f'<li data-name="{e(entry["name"].lower())}"><span class="icon icon-{entry["kind"]}"></span> '
                f'<a href="#{entry["anchor"]}">{e(entry["name"])}</a></li>' for entry in entries]
        out.append("</ul>")
        for entry in entries:
            out.append(f'<article class="object" id="{entry["anchor"]}" data-name="{e(entry["name"].lower())}">')
            out.append(f'<h3><span class="icon icon-{entry["kind"]}" title="{e(entry["kind"])}"></span>'
                       f'{e(entry["kind"].capitalize())} <code>{e(entry["name"])}</code></h3>')
            if entry["comment"]:
                out.append(f'<p class="comment">{e(entry["comment"])}</p>')
            if entry["notes"]:
                out.append(f"<blockquote>{e(entry['notes'])}</blockquote>")
            if entry["facts"]:
                out.append('<ul class="facts">' + "".join(
                    f"<li><strong>{e(label)}:</strong> {e(value)}</li>" for label, value in entry["facts"]
                ) + "</ul>")
            for table_title, header, rows in entry["tables"]:
                out.append(f"<p><strong>{e(table_title)}</strong></p>")
                out.append("<table><tr>" + "".join(f"<th>{e(cell)}</th>" for cell in header) + "</tr>")
                out += ["<tr>" + "".join(f"<td>{e(cell)}</td>" for cell in row) + "</tr>" for row in rows]
                out.append("</table>")
            if entry["sql"]:
                where = f" ({e(entry['where'])})" if entry["where"] else ""
                out.append(f'<details class="sql"><summary>SQL{where}</summary>'
                           f"<pre><code>{e(entry['sql'])}</code></pre></details>")
            out.append("</article>")
        out.append("</section>")
    out += ["</main>", f"<script>{_SCRIPT}</script>", "</body>", "</html>"]
    return "\n".join(out) + "\n"


_RENDERERS = {"markdown": _markdown, "html": _html}


@plugin_function(
    "msmCoreExt.exportSchemaOverview",
    shell=True,
    cli=True,
    msm={
        "caption": "Export a schema overview",
        "icon": "book",
        "targets": ["project", "schema"],
        "objects": {"kinds": list(KINDS), "default": "all"},
        "parameters": {
            "format": {"caption": "Format", "choices": list(FORMATS)},
            "directory": {"caption": "Directory", "input": "directory"},
            "file_name": {"caption": "File name"},
        },
    },
)
def export_schema_overview(schema_project_path, directory, objects=None, format="markdown",
                           file_name=None):
    """Exports a human readable overview of a schema, in Markdown or HTML.

    Lists the schema's objects by kind, with a table of contents. Each object
    comes with its COMMENT, the comment lines written above its statement in
    the script, what it is made of (a table's columns, indexes and foreign
    keys, a routine's parameters, a trigger's table and event, an event's
    schedule) and its CREATE statement as the script writes it. The HTML
    page needs no other file: it filters the objects by name and folds their
    statements. Nothing of the project changes.

    Args:
        schema_project_path (str): The path to the schema project.
        directory (str): The folder to write the overview into; a relative
            one is the project folder's. It is made where it is missing.
        objects (dict): The objects to cover, {kind: [names]}. Defaults to
            every object of the schema.
        format (str): markdown (the default) or html.
        file_name (str): The file's name. Defaults to
            <schema>_overview.md or .html.

    Returns:
        A message and the file written.
    """
    if format not in FORMATS:
        raise ValueError(f"The format must be one of {', '.join(FORMATS)}, not {format}.")
    if file_name is not None and not _FILE_NAME.match(file_name):
        raise ValueError(f"`{file_name}` is no file name: a name without a folder.")
    extension_api = api()
    snapshot = extension_api.get_schema_snapshot(schema_project_path)
    selected = extension_api.select_objects(snapshot, objects, KINDS)
    statements = {}
    for plural, items in selected.items():
        for item in items:
            statement = extension_api.get_object_sql(
                schema_project_path, plural[:-1], item.get("name"), snapshot=snapshot)
            if statement is not None:
                statements[(plural[:-1], item.get("name"))] = statement
    schema_name = snapshot.get("schema") or os.path.basename(schema_project_path)
    document = overview(schema_name, selected, statements, format)

    # Run through msm, the folder is resolved already; called directly, not
    folder = extension_api.directory_path(schema_project_path, directory)
    os.makedirs(folder, exist_ok=True)
    extension = _EXTENSIONS[format]
    name = file_name or f"{schema_name}_overview.{extension}"
    if "." not in name:
        name = f"{name}.{extension}"
    target = os.path.join(folder, name)
    with open(target, "w", encoding="utf-8", newline="\n") as f:
        f.write(document)
    extension_api.wrote([target])
    count = sum(len(items) for items in selected.values())
    return {"message": f"The overview of {count} object(s) is in {target}.", "file": target}

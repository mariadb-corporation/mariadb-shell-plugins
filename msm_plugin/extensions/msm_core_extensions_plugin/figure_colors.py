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

"""msmCoreExt.colorFigures: gives the figures selected on a diagram a colour."""

import re

from mysqlsh.plugin_manager import plugin_function

from msm_core_extensions_plugin.common import api

_COLOR = re.compile(r"^#[0-9A-Fa-f]{6}$")


@plugin_function(
    "msmCoreExt.colorFigures",
    shell=True,
    cli=True,
    msm={
        "caption": "Colour the selected figures",
        "icon": "paintcan",
        "diagram": {},
        "parameters": {"color": {"caption": "Colour (#RRGGBB)"}},
    },
)
def color_figures(schema_project_path, diagram=None, color="#FF0000"):
    """Gives the figures selected on a diagram a colour.

    Args:
        schema_project_path (str): The path to the schema project.
        diagram (dict): The diagram and the figures selected on it.
        color (str): The colour, written #RRGGBB. Defaults to #FF0000.

    Returns:
        A message and the figures coloured.
    """
    if not _COLOR.match(color or ""):
        raise ValueError(f"The colour must be written #RRGGBB, not {color}.")
    figures = (diagram or {}).get("figures") or []
    if not figures:
        raise ValueError("Select the figures to colour on a diagram first.")
    api().edit_diagram(
        schema_project_path, diagram["name"],
        [{"op": "set_figure", "figure": figure, "color": color} for figure in figures],
    )
    return {
        "message": f"{len(figures)} figure(s) coloured {color} on {diagram['name']}.",
        "figures": figures,
    }

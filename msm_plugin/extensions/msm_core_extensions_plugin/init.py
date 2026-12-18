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

"""msm_core_extensions_plugin: the MSM extensions that come with msm.

A MariaDB Shell plugin. It comes with msm_plugin, which loads it, and works
as well copied into the shell's plugins folder on its own. Each extension is
a module of its own that declares its @plugin_function; this file declares
the plugin object and imports them.
"""

import inspect

from mysqlsh.plugin_manager import plugin, plugin_function

if "msm" not in inspect.signature(plugin_function).parameters:
    raise ImportError(
        "msm_core_extensions_plugin needs a MariaDB Shell whose @plugin_function takes msm=."
    )


@plugin
class msmCoreExt:
    """The MSM extensions that come with msm.

    Each works on an MSM schema project: run one with
    msm.runExtension("msmCoreExt.<name>"), from the MSM Projects view of the
    VS Code extension, or through MCP (msm.run_extension).
    """


# Each module registers its extension. Imported while the plugin loads: the
# shell takes the plugins folder off sys.path again afterwards
from msm_core_extensions_plugin import (  # noqa: E402, F401
    audit_log_triggers,
    figure_colors,
    schema_overview,
)

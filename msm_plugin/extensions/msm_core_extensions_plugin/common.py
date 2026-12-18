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

"""What the extensions of msm_core_extensions_plugin share."""


def api():
    """msm_plugin.lib.extension_api, imported at call time: when this plugin
    is installed on its own, the shell may load it before msm_plugin."""
    from msm_plugin.lib import extension_api

    return extension_api

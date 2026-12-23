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

"""The engine: what keeps a deployment's database sets running
(dba_plugin/docs/topology-manager-analysis.md, sections 3 and 4.3).

Much of it is translated from the MIT-licensed mariadb-operator. The pure
parts - GTIDs, the Galera state files, the server configuration, the rules
that pick a failover candidate or a bootstrap source - read and answer
plain values and reach no node; the parts that act on the nodes are written
against :class:`~dba_plugin.dba_core.lib.access.base.NodeAccess` only.
``operator/`` holds the upstream commit the translation matches
(``UPSTREAM``), which Python module comes from which Go files and functions
(``PORTMAP.json``) and the operator's licence; every ported function carries
an ``# operator: <file> <function>`` marker, and
``tools/operator_port/check.py`` shows what changed upstream since.
"""

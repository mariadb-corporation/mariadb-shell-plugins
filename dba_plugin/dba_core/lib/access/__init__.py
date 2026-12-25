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

"""Node access: running commands and moving files on a deployment's nodes
(dba_plugin/docs/topology-manager-contract.md, section 9.1).

:mod:`.base` holds :class:`~.base.NodeAccess`, which the engine is written
against; :mod:`.fake` the scripted :class:`~.fake.FakeAccess` its tests use;
:mod:`.container` the :class:`~.container.ContainerAccess` of container
nodes, over the container engine's API. ``SshAccess`` (VMs, over the
shell's libssh) comes as its own module.
"""

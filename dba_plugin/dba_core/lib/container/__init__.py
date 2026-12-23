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

"""The container backend (dba_plugin/docs/topology-manager-analysis.md,
section 6): a topology's nodes as containers on the user's container engine.

* :mod:`.engine` - the engine's endpoint, found as the Docker CLI finds it,
  and a small client of its API (the Docker Engine API, which Podman serves
  too).
* :mod:`.preflight` - whether the engine can host a deployment, each problem
  with its cause and its fix.
* :mod:`.images` - the node image, built on the engine from the
  checksum-verified Linux server package.
* :mod:`.provider` - the provisioner of a container target, over the
  ``container`` vendor.

Node access to a container node is :mod:`..access.container`.
"""

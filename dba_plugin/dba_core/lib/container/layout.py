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

"""How a deployment lies on a container engine (topology-manager-analysis.md,
section 6.3): the names and labels the provisioner, the container vendor and
node access agree on.

* One bridge network per deployment, ``<topology>-<target>``, on which each
  node is reached by its name.
* A node is a group of containers sharing one network namespace, as in a
  Kubernetes pod: the node container, named as the node, holds the
  namespace and the node's address and runs nothing but an idle process;
  each component runs in a container of its own, ``<node>-<component>``,
  which joins the node container's namespace and its volumes; the engine
  makes it (``NodeAccess.define_service``).
* A node hosting a database server has a named volume ``<node>-data``,
  mounted at :data:`DATA_DIR` by the node container and later by the
  server's.
* The node hosting ``monitoring`` has one, ``<node>-monitoring``, with its
  settings, its metrics and Grafana's data, mounted at :data:`MONITORING_DIR`.

Every object carries the provisioner's labels (``dba_deployment`` and the
others of the contract's section 9.2) and :data:`LABEL_MANAGED`, by which
the container vendor lists only what the dba plugin made.
"""

# cSpell:ignore MariaDB

from dba_plugin.dba_core.lib.cluster import monitoring, server, tls

# Every object the container vendor creates carries it; the vendor lists
# nothing else, so no container, volume or network of another program is
# ever listed, changed or deleted.
LABEL_MANAGED = "dba_managed"
MANAGED = "true"
# On a component's container: the component it runs. A node container has none.
LABEL_COMPONENT = "dba_component"
# On a one-off container running beside a stopped component.
LABEL_OFFLINE = "dba_offline"
# On a one-off container running a client apart from the servers (its tool).
LABEL_CLIENT = "dba_client"
# What a benchmark client of an earlier version carried instead; one it left
# behind is still no node container.
LABEL_BENCHMARK_CLIENT = "dba_benchmark"

# Where a node's data volume is mounted, in the node container and in the
# server's: the server's data directory.
DATA_DIR = server.DATA_DIR
# A component's configuration, in its own container: what a one-off
# container running beside it is given (NodeAccess.run_offline).
CONFIG_FILES = (server.CONFIG_FILE,)
DATA_VOLUME_SUFFIX = "-data"
# Where a node's TLS volume is mounted, in the node container and in its
# components' (they take the node container's volumes): the deployment's
# authority and the node's key and certificate, kept outside the data
# directory, so state transfers and backups never copy them, and kept when
# the node container is made again.
TLS_MOUNT = tls.BASE_DIR
TLS_VOLUME_SUFFIX = "-tls"
MONITORING_DIR = monitoring.DIR
MONITORING_VOLUME_SUFFIX = "-monitoring"

# The port each component listens on inside its node, for what the
# target's ``publish`` maps a host port to. Components not listed are not
# published yet.
COMPONENT_PORTS = {"mariadb": 3306, "nginx": 443, "monitoring": monitoring.GRAFANA_PORT}


def data_volume(node: str) -> str:
    """The name of a node's data volume."""
    return node + DATA_VOLUME_SUFFIX


def tls_volume(node: str) -> str:
    """The name of a node's TLS volume."""
    return node + TLS_VOLUME_SUFFIX


def monitoring_volume(node: str) -> str:
    """The name of the volume of a node hosting ``monitoring``."""
    return node + MONITORING_VOLUME_SUFFIX


def component_container(node: str, component) -> str:
    """The container of a component on a node; the node container itself for None."""
    return node if component in (None, "") else f"{node}-{component}"

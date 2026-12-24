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

"""The deployment lock on a node (dba_plugin/docs/topology-manager-contract.md,
section 10.2): :data:`NODE_LOCK_PATH` on the lock node, kept over SFTP by the
protocol of :mod:`..lock_file` that the store's lock on this machine follows
too. It locks out every machine that reaches the node, a colleague's too.

:class:`NodeLock` answers the lock methods of :class:`~..store.Store`
(``get_lock``, ``take_lock``, ``update_lock``, ``release_lock``), so that an
operation takes, renews and releases it as it does the store's. Which node
holds it is :func:`lock_node`'s choice.
"""

# cSpell:ignore MariaDB

from typing import Optional

from dba_plugin.dba_core.lib.access.ssh import WORK_DIR, SshAccess
from dba_plugin.dba_core.lib.lock_file import LockFile

NODE_LOCK_PATH = f"{WORK_DIR}/lock"


def lock_nodes(nodes: list, sets: list, monitoring_groups=()) -> list:
    """The nodes that may hold the lock, in the order they are tried: those
    of the group hosting ``monitoring``, then those of the groups of the
    first set, each by group and index.

    Args:
        nodes (list): The deployment's nodes, as :meth:`NodeProvider.nodes`
            answers them.
        sets (list): The design's set names, the first first.
        monitoring_groups: The groups hosting ``monitoring``.
    """
    first_set = sets[0] if sets else None
    found = []
    for wanted in (lambda node: node["group"] in monitoring_groups,
                   lambda node: first_set is not None and node["set"] == first_set):
        found += sorted((node for node in nodes if wanted(node) and node not in found),
                        key=lambda node: (str(node["group"]), node["index"] or 0))
    return found


def lock_node(nodes: list, sets: list, monitoring_groups=()) -> Optional[dict]:
    """The node that holds the lock, of those that answer: the first of
    :func:`lock_nodes`; None where no such node is ready.

    Args:
        nodes (list): The deployment's nodes that answer, as
            :meth:`NodeProvider.nodes` answers them.
        sets (list): The design's set names, the first first.
        monitoring_groups: The groups hosting ``monitoring``.
    """
    found = lock_nodes(nodes, sets, monitoring_groups)
    return found[0] if found else None


class NodeLock:
    """The deployment lock on one node, with the store's lock methods.

    Args:
        access (SshAccess): Access to the lock node.
        path (str): Where the lock is; :data:`NODE_LOCK_PATH`.
    """

    def __init__(self, access: SshAccess, path: str = NODE_LOCK_PATH):
        self.access = access
        self.path = path

    def _lock(self, deployment_id: str) -> LockFile:
        return LockFile(self.access.files(), self.path, deployment_id)

    def get_lock(self, deployment_id: str) -> Optional[dict]:
        """The lock, expired or not; None where there is none."""
        return self._lock(deployment_id).get()

    def take_lock(self, deployment_id: str, lock: dict, *, break_lock: bool = False) -> Optional[dict]:
        """Takes the lock; see :meth:`~..store.Store.take_lock`."""
        self.access.ensure_work_dir()
        return self._lock(deployment_id).take(lock, break_lock=break_lock)

    def update_lock(self, deployment_id: str, token: str, changes: dict) -> None:
        """Renews the lock holding ``token``; see :meth:`~..store.Store.update_lock`."""
        self._lock(deployment_id).update(token, changes)

    def release_lock(self, deployment_id: str, token: str) -> None:
        """Releases the lock holding ``token``; see :meth:`~..store.Store.release_lock`."""
        self._lock(deployment_id).release(token)

    @property
    def node_name(self) -> str:
        """The name of the node holding the lock."""
        return str(self.access.node.get("name"))

    def close(self) -> None:
        """Lets go of the access to the lock node."""
        self.access.close()

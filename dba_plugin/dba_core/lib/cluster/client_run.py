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

"""What the actions that run a client apart from the servers share - the
benchmark (:mod:`.benchmark`) and the backup (:mod:`.backup`): where a set
takes writes and reads, a stage waiting for a member, and a clean-up that
runs also where the task was cancelled."""

# cSpell:ignore MariaDB

from dataclasses import dataclass
from typing import Optional

from dba_plugin.dba_core.lib.access.base import NodeTimeout, NodeUnreachable
from dba_plugin.dba_core.lib.cluster import commands, server
from dba_plugin.dba_core.lib.general import DbaError, as_dict

# What a wait for a member to catch up may take, at the least.
CATCH_UP_SECONDS = 600


@dataclass
class Targets:
    """Where a set's clients go: the ``writer`` and the members that serve
    reads, the writer among them."""

    writer: str
    readers: list

    @property
    def others(self) -> list:
        """The readers but the writer."""
        return [name for name in self.readers if name != self.writer]


def targets_of(set_name: str, spec: dict, nodes) -> Targets:
    """The set's :class:`Targets`, from its kind's ``client_targets``.

    Raises:
        DbaError: The set has no writer.
    """
    writer, readers = commands.hook(as_dict(spec).get("kind"), commands.HOOK_CLIENT_TARGETS)(set_name, spec, nodes)
    return Targets(writer, readers)


def wait(stages, access, name: str, until, what: str, seconds: float = CATCH_UP_SECONDS) -> None:
    """A stage waiting until ``until(access)`` says so, up to ``seconds``;
    it fails at once where the server stops."""
    stages.run(name, lambda: not server.wait_ready(access, stages.task, seconds, until=until, what=what))


def try_clean_up(stages, name: str, clean_up) -> Optional[str]:
    """A stage running ``clean_up()``; why it could not, where it could not.
    Also in a cancelled task, whose stages refuse to start: the clean-up is
    the run's own, so it is done all the same before the cancel goes on."""
    started = []

    def step() -> bool:
        started.append(True)
        return clean_up()

    try:
        stages.run(name, step)
    except (DbaError, NodeUnreachable, NodeTimeout) as e:
        return str(e)
    except BaseException:
        if not started:   # cancelled before the step ran
            try:
                clean_up()
            except (DbaError, NodeUnreachable, NodeTimeout):
                pass   # the cancel is what the user is told; the next run cleans up the leftovers
        raise
    return None

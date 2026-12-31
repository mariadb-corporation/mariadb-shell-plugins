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

"""A tool's questions to the user (mcp_plugin.lib.user_input): sent as a
request up to 2025-11-25, and in the call's result from 2026-07-28 on."""

import asyncio
import json
from types import SimpleNamespace

import pytest

pytest.importorskip("mcp")

from mcp_plugin.lib import general, user_input  # noqa: E402
from mcp_plugin.tests.unit import helpers  # noqa: E402

QUESTION = "An agent asks to delete `shop/test` and everything in it. Allow it?"


def _confirm(ctx, message=QUESTION, field="allow", log=None):
    return asyncio.run(user_input.confirm(ctx, message, field, "Allow it?", log=log))


def _needed(ctx, message=QUESTION, field="allow"):
    with pytest.raises(user_input.InputNeeded) as raised:
        _confirm(ctx, message, field)
    return raised.value


class _Elicits:
    """A context of a revision before 2026-07-28, answering as told."""

    protocol_version = "2025-11-25"

    def __init__(self, action="accept", ticked=True, error=None):
        self.action, self.ticked, self.error, self.asked = action, ticked, error, []

    async def elicit(self, message, schema):
        self.asked.append(message)
        if self.error:
            raise self.error
        return SimpleNamespace(action=self.action, data=schema(allow=self.ticked))


# --- up to 2025-11-25: a request of the server's -------------------------------


def test_nobody_is_asked_without_a_context():
    assert _confirm(None) is False


@pytest.mark.parametrize("action, ticked, confirmed", [
    ("accept", True, True), ("accept", False, False), ("decline", True, False), ("cancel", True, False)])
def test_before_2026_07_28_the_question_is_a_request_to_the_client(action, ticked, confirmed):
    ctx = _Elicits(action, ticked)
    assert _confirm(ctx) is confirmed
    assert ctx.asked == [QUESTION]


def test_a_context_without_a_revision_is_asked_with_a_request():
    """The fake contexts of the tests, and a call outside a request."""
    ctx = _Elicits()
    del type(ctx).protocol_version
    try:
        assert _confirm(ctx) is True
    finally:
        type(ctx).protocol_version = "2025-11-25"


def test_a_client_that_cannot_be_asked_is_a_no_that_is_logged():
    lines = []
    assert _confirm(_Elicits(error=RuntimeError("no elicitation")), log=lines.append) is False
    assert lines == [f'server: the user could not be asked "{QUESTION}": no elicitation']


def test_generals_confirm_logs_to_the_servers_log(monkeypatch):
    lines = []
    monkeypatch.setattr(general, "log_event", lines.append)
    assert asyncio.run(general.confirm(_Elicits(error=ValueError()), QUESTION, "allow", "Allow it?")) is False
    assert lines == [f'server: the user could not be asked "{QUESTION}": ValueError']


# --- from 2026-07-28: in the call's result -------------------------------------


def test_on_2026_07_28_the_question_leaves_the_tool_for_the_calls_result():
    needed = _needed(helpers.modern_context())
    result = needed.result()
    assert list(result.input_requests) == [needed.key]
    request = result.input_requests[needed.key]
    assert request.method == "elicitation/create" and request.params.message == QUESTION
    assert request.params.requested_schema["properties"]["allow"]["type"] == "boolean"
    assert json.loads(result.request_state) == {"v": 1, "asked": {needed.key: "allow"}, "answers": {}}


@pytest.mark.parametrize("action, content, confirmed", [
    ("accept", {"allow": True}, True), ("accept", {"allow": False}, False), ("accept", {}, False),
    ("accept", {"allow": "yes"}, False), ("decline", {}, False), ("cancel", {}, False)])
def test_the_next_round_reads_the_clients_answer(action, content, confirmed):
    needed = _needed(helpers.modern_context())
    assert _confirm(helpers.answered(needed, action, **content)) is confirmed


def test_an_answer_to_a_question_never_put_is_not_read():
    """A client cannot answer ahead: without the state of a round that asked,
    its answer is nothing, and the question is put."""
    from mcp.types import ElicitResult

    needed = _needed(helpers.modern_context())
    ahead = helpers.modern_context(
        None, {needed.key: ElicitResult(action="accept", content={"allow": True})})
    assert _needed(ahead).key == needed.key


def test_an_answer_counts_for_the_question_shown_only():
    needed = _needed(helpers.modern_context())
    other = _needed(helpers.answered(needed, allow=True), "An agent asks to delete `shop/live`. Allow it?")
    assert other.key != needed.key
    # the first answer is kept for the question it was given to
    assert other.answers == {needed.key: True}


def test_a_call_with_two_questions_asks_each_of_them_once():
    first = _needed(helpers.modern_context(), "Trust the path?", "trust")
    ctx = helpers.answered(first, trust=True)
    assert _confirm(ctx, "Trust the path?", "trust") is True
    second = _needed(ctx)
    assert json.loads(second.result().request_state) == {
        "v": 1, "asked": {second.key: "allow"}, "answers": {first.key: True}}
    last = helpers.answered(second, "decline")
    assert _confirm(last, "Trust the path?", "trust") is True
    assert _confirm(last) is False


@pytest.mark.parametrize("state", ["not json", "[]", '{"v": 0, "asked": {}, "answers": {}}',
                                   '{"v": 1, "asked": [], "answers": 1}'])
def test_a_state_that_is_not_ours_is_no_state(state):
    needed = _needed(helpers.modern_context())
    ctx = helpers.answered(needed, allow=True)
    ctx.request_state = state
    assert _needed(ctx).answers == {}


def test_a_client_that_shows_no_forms_is_a_no_that_is_logged():
    from mcp.types import ClientCapabilities, ElicitationCapability, UrlElicitationCapability

    lines = []
    assert _confirm(helpers.modern_context(forms=False), log=lines.append) is False
    assert lines == [f'server: the user could not be asked "{QUESTION}": the client shows no forms (it declares '
                     "no elicitation)"]
    url_only = helpers.modern_context()
    url_only.client_capabilities = ClientCapabilities(
        elicitation=ElicitationCapability(url=UrlElicitationCapability()))
    assert _confirm(url_only) is False

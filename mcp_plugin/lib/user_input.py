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

"""Questions a tool puts to the user, on either era of the protocol.

A tool asks the user to trust a path, to allow an agent's delete, to install
the REST Daemon. How the question travels depends on the protocol revision
the client speaks:

- Up to 2025-11-25 the server sends ``elicitation/create`` to the client in
  the middle of the call and waits for the answer (``ctx.elicit``).
- From 2026-07-28 a server may send a client no request at all, and the SDK
  refuses one before it is sent. The question travels in the call's result
  instead: the tool answers with an ``InputRequiredResult`` naming it, the
  client asks the user and calls the tool again with the answer, and the
  tool runs once more from the top. Claude Code speaks this revision.

:func:`confirm` does either. On the newer revision a question not answered
yet leaves the tool as :class:`InputNeeded`, which the tool registrar turns
into the result (see :func:`mcp_plugin.lib.tool_registrar.tool_registrar`).
So a tool must have changed nothing before it asks: everything up to the
question runs again with the answer.

What the rounds of one call know of each other travels in the result's
``request_state``, which the client echoes and the SDK seals (see
``mcp.server.request_state``), so what is read here is what was written
here. It holds the question asked - an answer counts only for the very
question the user was shown, a client cannot answer one that was never put -
and the answers of the rounds before, so that a call with two questions
asks each of them once.
"""
# cSpell:ignore mcpserver

import base64
import hashlib
import json

# The first protocol revision whose questions travel in the call's result.
INPUT_REQUIRED_VERSION = "2026-07-28"

# What request_state holds; one of another version is read as empty.
_STATE_VERSION = 1


class InputNeeded(Exception):
    """A tool's question to the user that the client has not answered yet.

    Raised by :func:`confirm` on a 2026-07-28 connection and turned into the
    call's result by the tool registrar. Not an error: nothing may catch it
    on its way out of the tool.

    Args:
        key (str): The question's key in the result's ``input_requests``.
        field (str): The boolean field of the form that is the user's yes.
        request: The ``ElicitRequest`` the client shows.
        answers (dict): The answers of the rounds before, by key.
    """

    def __init__(self, key: str, field: str, request, answers: dict):
        super().__init__("The call needs the user's answer first.")
        self.key, self.field, self.request, self.answers = key, field, request, answers

    def result(self):
        """The ``InputRequiredResult`` that puts the question to the client."""
        from mcp.types import InputRequiredResult

        state = {"v": _STATE_VERSION, "asked": {self.key: self.field}, "answers": self.answers}
        return InputRequiredResult(
            input_requests={self.key: self.request},
            request_state=json.dumps(state, separators=(",", ":"), sort_keys=True),
        )


def uses_input_required(ctx) -> bool:
    """Whether the call's questions travel in its result (2026-07-28 on)."""
    try:
        from mcp_types.version import is_version_at_least
    except ImportError:  # an SDK from before the revision, which cannot speak it
        return False

    version = getattr(ctx, "protocol_version", None)
    return isinstance(version, str) and is_version_at_least(version, INPUT_REQUIRED_VERSION)


def _question_key(request) -> str:
    """The key of a question: a digest of what the client shows, so that an
    answer can only be read as the answer to that very question."""
    rendered = json.dumps(
        request.params.model_dump(mode="json", by_alias=True, exclude_none=True),
        separators=(",", ":"), sort_keys=True,
    )
    digest = hashlib.sha256(rendered.encode()).digest()[:16]
    return "confirm-" + base64.urlsafe_b64encode(digest).decode().rstrip("=")


def _state(ctx) -> tuple:
    """What the round before asked - each key with the field that is its
    yes - and the answers kept from the rounds before it; nothing where the
    state is missing or not ours."""
    try:
        state = json.loads(getattr(ctx, "request_state", None) or "{}")
    except ValueError:
        return {}, {}
    if not isinstance(state, dict) or state.get("v") != _STATE_VERSION:
        return {}, {}
    asked, answers = state.get("asked"), state.get("answers")
    return (
        {key: field for key, field in asked.items() if isinstance(field, str)} if isinstance(asked, dict) else {},
        {key: value for key, value in answers.items() if isinstance(value, bool)}
        if isinstance(answers, dict) else {},
    )


def _confirmed(answer, field: str) -> bool:
    """Whether a client's answer is the user's yes: accepted, with the field ticked."""
    content = getattr(answer, "content", None)
    return getattr(answer, "action", None) == "accept" and isinstance(content, dict) and content.get(field) is True


def _answers(ctx) -> dict:
    """Every answer the call has so far, by key: those of the rounds before
    and the client's to what the last round asked."""
    asked, answers = _state(ctx)
    responses = getattr(ctx, "input_responses", None) or {}
    for key, field in asked.items():
        if key in responses:
            answers[key] = _confirmed(responses[key], field)
    return answers


def _can_be_asked(ctx) -> bool:
    """Whether the client shows a form to its user: one that declares
    elicitation, with the form mode or - as before there were modes - none."""
    capabilities = getattr(ctx, "client_capabilities", None)
    elicitation = getattr(capabilities, "elicitation", None)
    return elicitation is not None and (elicitation.form is not None or elicitation.url is None)


async def confirm(ctx, message: str, field: str, description: str, log=None) -> bool:
    """Asks the user a yes/no question.

    Args:
        ctx: The MCP request context, or ``None``.
        message (str): The question.
        field (str): The name of the one boolean field the client shows.
        description (str): That field's description.
        log: ``log(text)``, told why the user could not be asked.

    Returns:
        True if the user accepted and ticked the field; False if the user
        declined or canceled, or if the client cannot ask.

    Raises:
        InputNeeded: On a 2026-07-28 connection, while the client has not
            answered: the tool registrar turns it into the call's result.
    """
    if ctx is None:
        return False

    from pydantic import Field, create_model

    log = log or (lambda text: None)
    schema = create_model(
        "Confirm", **{field: (bool, Field(default=False, description=description))}
    )

    if not uses_input_required(ctx):
        try:
            result = await ctx.elicit(message=message, schema=schema)
        except Exception as error:  # noqa: BLE001 - a client that cannot ask says so in many ways
            log(f"server: the user could not be asked \"{message}\": {str(error) or type(error).__name__}")
            return False

        return result.action == "accept" and getattr(result.data, field, False) is True

    from mcp.server.elicitation import render_elicitation_schema
    from mcp.types import ElicitRequest, ElicitRequestFormParams

    request = ElicitRequest(
        params=ElicitRequestFormParams(message=message, requested_schema=render_elicitation_schema(schema))
    )
    key = _question_key(request)
    answers = _answers(ctx)
    if key in answers:
        return answers[key]
    if not _can_be_asked(ctx):
        log(f"server: the user could not be asked \"{message}\": the client shows no forms (it declares no "
            "elicitation)")
        return False

    raise InputNeeded(key, field, request, answers)

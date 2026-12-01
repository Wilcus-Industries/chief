"""The tool loop: call the model, run its tool calls, repeat until text-only.

Mutates the caller's ``messages`` list in place (assistant turns and tool
results are appended) so the session owns the full transcript afterwards.
Tool results pass through the optional ``post_tool`` screen before they are
appended, so a hook can tag or withhold untrusted output before the model
reads it.
"""

import json
from collections.abc import Awaitable, Callable
from typing import Any

from chief.agent.inbox import Injections, OnInterim
from chief.agent.model_call import OnDelta, assistant_message, stream_once
from chief.agent.silent_tool import ACCEPTED, END_TURN_SILENT
from chief.agent.timestamps import tool_message
from chief.hooks.context import TurnResult
from chief.hooks.posttool import PostTool
from chief.hooks.pretool import CURRENT_TURN, Turn
from chief.provider.base import Provider, ToolCall, Usage
from chief.tools import ToolDispatcher

# Fires as each requested tool call fires, so an observer can emit a name-only
# tool tick to a watching client (#263). Independent of on_commit (which
# persists) — this one is purely for live streaming.
OnTool = Callable[[ToolCall], Awaitable[None]]

# Fires after a tool result lands (post-screen), so an observer can stream the
# result body live (inline mode). Distinct from on_tool, which fires before the
# call runs and so has no result yet.
OnToolResult = Callable[[ToolCall, str], Awaitable[None]]

# Fires right after a message (assistant turn or tool result) is appended to
# ``messages``, so a caller can persist it immediately instead of waiting for
# the whole turn to finish — the transcript view's "pending" tool-call state
# depends on this landing in the store as it happens (#261).
OnCommit = Callable[[dict[str, Any]], Awaitable[None]]

# Fires with each model call's usage as it lands, so a caller whose turn may be
# cancelled midway (a detached subagent) still records what it spent.
OnUsage = Callable[[Usage], Awaitable[None]]

# Backstop against a model that never stops calling tools; generous because
# real multi-step work legitimately chains many calls. REPEAT_LIMIT catches
# identical repeats and the session's SpendStop a spent budget; this catches
# the rest.
MAX_ITERATIONS = 100

# Perseveration breaker: the same tool call with identical arguments ran this
# many times in one turn — a fourth run cannot yield new information, only
# burn spend (prod once repeated an identical mkdir/git-commit pair ~30 times
# in two minutes). The call is refused with a course-correcting error instead.
REPEAT_LIMIT = 3


async def run_turn(
    *,
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    post_tool: PostTool | None = None,
    on_commit: OnCommit | None = None,
    on_tool: OnTool | None = None,
    on_tool_result: OnToolResult | None = None,
    injections: Injections | None = None,
    on_interim: OnInterim | None = None,
    on_reasoning: OnDelta | None = None,
    stop: Callable[[], bool] | None = None,
    on_usage: OnUsage | None = None,
    max_iterations: int = MAX_ITERATIONS,
    effort: str | None = None,
) -> TurnResult:
    """Drive the model until it answers with text and no tool calls.

    Owner messages injected mid-turn join the transcript after each tool batch.
    One still waiting when the model answers text-only means the owner spoke
    before that answer reached them: the answer goes out via ``on_interim`` and
    the turn continues on the new text, keeping the conversation in order.

    Reasoning is stored on its assistant message for display, but is stripped
    from everything sent to the model.

    Args:
        provider: Model provider to stream from.
        model: Model name for every call in the turn.
        messages: Transcript, extended in place.
        tools: Dispatcher that runs the model's tool calls.
        on_delta: Receives streamed answer text.
        post_tool: Screens each tool result before the model sees it.
        on_commit: Fires after each message is appended, to persist it.
        on_tool: Fires as each tool call starts.
        on_tool_result: Fires after each tool result lands.
        injections: Inbox of owner messages offered mid-turn.
        on_interim: Receives an answer superseded by a waiting injection.
        on_reasoning: Receives streamed reasoning text.
        stop: Returning True after a tool batch ends the turn there with the
            last assistant text (a subagent that called ``finish`` costs no
            further model call).
        on_usage: Sees each model call's usage as it lands.
        max_iterations: Cap on model calls in the turn.
        effort: Reasoning effort each call asks for; None leaves it to the
            model's default.

    Returns:
        The final text and summed usage, with what providers refused along
        the way; an error text on hitting the cap.
    """
    usage = Usage()
    last_prompt = 0
    seen_calls: dict[tuple[str, str], int] = {}
    # The caller appended this turn's message last; injections land after it.
    turn = Turn(messages, max(0, len(messages) - 1))
    last_text = ""
    notes: list[str] = []
    rejected: str | None = None

    def finish(
        text: str, *, silent: bool = False, prompt_tokens: int = 0
    ) -> TurnResult:
        return TurnResult(
            text=text,
            usage=usage,
            last_prompt_tokens=prompt_tokens,
            silent=silent,
            notes=tuple(notes),
            rejected_effort=rejected,
        )

    for iteration in range(max_iterations):
        completion = await stream_once(
            provider, model, messages, tools, on_delta, on_reasoning, effort
        )
        notes.extend(completion.notes)
        if completion.rejected_effort is not None:
            # Refused once: the rest of the turn asks for the model's default.
            rejected, effort = completion.rejected_effort, None
        usage = usage + completion.usage
        last_prompt = completion.usage.prompt_tokens
        if on_usage is not None:
            await on_usage(completion.usage)
        last_text = completion.text or last_text
        message = assistant_message(completion)
        messages.append(message)
        if on_commit is not None:
            await on_commit(message)
        # Never take on the last iteration: the model could not see the text,
        # so leave it for the inbox's close to hand back for requeueing.
        inbox = injections if iteration < max_iterations - 1 else None
        if not completion.tool_calls:
            if inbox is None or not inbox.pending():
                return finish(completion.text, prompt_tokens=last_prompt)
            if on_interim is not None and completion.text:
                await on_interim(completion.text)
        elif await _dispatch_calls(
            completion.tool_calls,
            tools,
            turn,
            seen_calls,
            post_tool,
            on_commit,
            on_tool,
            on_tool_result,
        ):
            # Before the inbox is read: an owner message still waiting is
            # handed back for its own turn rather than swallowed in silence.
            return finish("", silent=True)
        for user_message in await inbox.take() if inbox is not None else []:
            messages.append(user_message)
            if on_commit is not None:
                await on_commit(user_message)
        if stop is not None and stop():
            return finish(last_text)
    return finish("error: turn exceeded the tool-call iteration limit")


async def _dispatch_calls(
    calls: tuple[ToolCall, ...],
    tools: ToolDispatcher,
    turn: Turn,
    seen_calls: dict[tuple[str, str], int],
    post_tool: PostTool | None,
    on_commit: OnCommit | None,
    on_tool: OnTool | None,
    on_tool_result: OnToolResult | None,
) -> bool:
    """Run a tool batch; report whether it accepted ``end_turn_silent``."""
    silent = False
    for call in calls:
        if on_tool is not None:
            await on_tool(call)
        key = (call.name, json.dumps(call.arguments, sort_keys=True))
        # Checked first so a refused call is not counted as one that ran.
        alone = call.name != END_TURN_SILENT or len(calls) == 1
        seen_calls[key] = seen_calls.get(key, 0) + int(alone)
        if not alone:
            result = (
                "error: call end_turn_silent alone, after you have seen every "
                "other result"
            )
        elif seen_calls[key] > REPEAT_LIMIT:
            result = (
                f"error: this exact {call.name} call already ran "
                f"{REPEAT_LIMIT} times this turn with identical arguments "
                # "a different approach" used to sit here, which on a
                # repeated *denial* authorised the exact workaround the
                # gate's denial texts forbid (gate_text.py).
                "— repeating it cannot change the result. Stop. If "
                "something refused this call, do not look for another way "
                "to get the same effect — tell the owner. Otherwise "
                "rethink the approach or ask the owner for help."
            )
        else:
            # The gate's pre_tool hooks read the transcript from here.
            token = CURRENT_TURN.set(turn)
            try:
                result = await tools.dispatch(call)
            finally:
                CURRENT_TURN.reset(token)
            silent = silent or (call.name, result) == (END_TURN_SILENT, ACCEPTED)
            if post_tool is not None:
                result = await post_tool(call, result)
        message = tool_message(call.id, result)
        turn.messages.append(message)
        if on_commit is not None:
            await on_commit(message)
        if on_tool_result is not None:
            await on_tool_result(call, result)
    return silent

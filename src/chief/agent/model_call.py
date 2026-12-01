"""One model call inside the tool loop.

Stream it, then shape its transcript message. Split out of ``loop.py`` (length
cap); the loop owns iteration, tool dispatch, and injections.
"""

import json
import logging
from collections.abc import Awaitable, Callable
from functools import partial
from typing import Any

from chief.provider.base import (
    EMPTY_TURN,
    Completion,
    Provider,
    ProviderError,
    ReasoningDelta,
    Sampling,
    TextDelta,
    ToolCall,
    for_model,
)
from chief.provider.images import image_count
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)

OnDelta = Callable[[str], Awaitable[None]]


async def stream_once(
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    on_reasoning: OnDelta | None,
    effort: str | None = None,
) -> Completion:
    """Stream one model call, sending ``messages`` minus display-only keys.

    Stored reasoning is stripped and photos are loaded. A backend that refuses
    before streaming anything (a text-only model, an oversized request) gets one
    retry with the photos as ``[photo]`` stubs, so one picture can never brick a
    thread.

    Args:
        provider: Model provider to stream from.
        model: Model name.
        messages: Transcript to send.
        tools: Dispatcher whose specs are offered to the model.
        on_delta: Receives streamed answer text.
        on_reasoning: Receives streamed reasoning text, if wanted.
        effort: Reasoning effort to ask for; None leaves it to the model's
            default (``chief.provider.sampling``).

    Returns:
        The final completion.

    Raises:
        ProviderError: The backend refused and a retry would not help.
        RuntimeError: The stream ended without a completion.
    """
    started: list[bool] = []
    attempt = partial(
        _stream,
        provider,
        model,
        messages,
        tools,
        on_delta,
        on_reasoning,
        started,
        Sampling(effort=effort),
    )
    try:
        return await attempt(images=True)
    except ProviderError:
        if started or not image_count(messages):
            raise
        logger.warning("model %s refused the photos; retrying without them", model)
        return await attempt(images=False)


async def _stream(
    provider: Provider,
    model: str,
    messages: list[dict[str, Any]],
    tools: ToolDispatcher,
    on_delta: OnDelta,
    on_reasoning: OnDelta | None,
    started: list[bool],
    sampling: Sampling,
    images: bool,
) -> Completion:
    completion: Completion | None = None
    stream = provider.stream(
        model=model,
        messages=for_model(messages, images=images),
        tools=tools.specs(),
        sampling=sampling,
    )
    async for event in stream:
        started.append(True)
        if isinstance(event, TextDelta):
            await on_delta(event.text)
        elif isinstance(event, ReasoningDelta):
            if on_reasoning is not None:
                await on_reasoning(event.text)
        else:
            completion = event
    if completion is None:
        raise RuntimeError("provider stream ended without a Completion")
    return completion


def assistant_message(completion: Completion) -> dict[str, Any]:
    """Build the transcript message for a completion.

    Args:
        completion: The finished model call.

    Returns:
        An assistant message; non-blank reasoning rides along under
        ``reasoning`` for display.
    """
    content = completion.text if completion.text.strip() else None
    if content is None and not completion.tool_calls:
        # An empty completion (no text, no calls) persisted as content=None
        # poisons the thread: Anthropic rejects every later turn with
        # "Assistant message must have either content, tool_calls".
        content = EMPTY_TURN
    message: dict[str, Any] = {"role": "assistant", "content": content}
    if completion.reasoning.strip():
        message["reasoning"] = completion.reasoning
    if completion.tool_calls:
        message["tool_calls"] = [_wire_call(call) for call in completion.tool_calls]
    return message


def _wire_call(call: ToolCall) -> dict[str, Any]:
    return {
        "id": call.id,
        "type": "function",
        "function": {"name": call.name, "arguments": json.dumps(call.arguments)},
    }

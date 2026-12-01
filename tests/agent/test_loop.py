"""The tool loop: streaming, dispatch, transcript building, iteration cap."""

from typing import Any

from chief.agent.loop import run_turn
from chief.agent.silent_tool import register_end_turn_silent_tool
from chief.provider.base import (
    Completion,
    ProviderEvent,
    ReasoningDelta,
    TextDelta,
    ToolCall,
    ToolSpec,
    Usage,
)
from chief.tools import Tool, ToolContext, ToolRegistry
from tests.fakes import FakeProvider, text_turn

ECHO_SPEC = ToolSpec(
    name="echo",
    description="Echo the input back.",
    parameters={
        "type": "object",
        "properties": {"text": {"type": "string"}},
        "required": ["text"],
    },
)


def echo_registry() -> ToolRegistry:
    async def echo(text: str) -> str:
        return f"echo: {text}"

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=echo))
    return registry


class DeltaSink:
    def __init__(self) -> None:
        self.chunks: list[str] = []

    async def __call__(self, text: str) -> None:
        self.chunks.append(text)


async def test_text_only_turn_streams_and_returns() -> None:
    provider = FakeProvider([text_turn("hello there")])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    sink = DeltaSink()
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=sink,
    )
    assert result.text == "hello there"
    assert "".join(sink.chunks) == "hello there"
    assert messages[-1] == {"role": "assistant", "content": "hello there"}


async def test_tool_call_turn_dispatches_and_loops() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.01))],
            [TextDelta("done"), Completion(text="done", usage=Usage(cost=0.02))],
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "echo hi"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "done"
    assert result.usage.cost == 0.03
    roles = [m["role"] for m in messages]
    assert roles == ["user", "assistant", "tool", "assistant"]
    tool_message = messages[2]
    assert tool_message == {
        "role": "tool",
        "tool_call_id": "c1",
        "content": "echo: hi",
    }
    # The second model call must see the tool result.
    assert provider.calls[1][-1] == tool_message


async def test_on_commit_fires_for_the_assistant_call_before_its_result() -> None:
    """The tool-call transcript view's "pending" state depends on the
    assistant's tool_calls message landing before the matching tool result —
    ``on_commit`` is the seam that lets a caller persist each as it happens."""
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), usage=Usage(cost=0.01))],
            [TextDelta("done"), Completion(text="done", usage=Usage(cost=0.02))],
        ]
    )
    committed: list[dict[str, Any]] = []

    async def on_commit(message: dict[str, Any]) -> None:
        committed.append(message)

    messages: list[dict[str, Any]] = [{"role": "user", "content": "echo hi"}]
    await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        on_commit=on_commit,
    )
    # Same order the real messages list gets them: the tool_calls turn first,
    # then its result — never the reverse, or "pending" couldn't be real.
    assert [m["role"] for m in committed] == ["assistant", "tool", "assistant"]
    assert committed[0]["tool_calls"][0]["id"] == "c1"
    assert committed[1] == {"role": "tool", "tool_call_id": "c1", "content": "echo: hi"}


async def test_identical_repeat_calls_are_refused_after_limit() -> None:
    # Perseveration breaker (audit H2): the 4th identical call is refused with
    # a course-correcting error instead of running — prod once repeated one
    # command ~30 times in two minutes.
    ran: list[str] = []

    async def echo(text: str) -> str:
        ran.append(text)
        return f"echo: {text}"

    registry = ToolRegistry()
    registry.register(Tool(spec=ECHO_SPEC, handler=echo))
    call = ToolCall(id="c1", name="echo", arguments={"text": "same"})
    rounds: list[list[Any]] = [
        [Completion(text="", tool_calls=(call,))] for _ in range(5)
    ]
    rounds.append(text_turn("gave up"))
    provider = FakeProvider(rounds)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=registry,
        on_delta=DeltaSink(),
    )
    assert result.text == "gave up"
    assert len(ran) == 3  # 4th and 5th refused
    refusals = [
        m for m in messages if m["role"] == "tool" and "already ran" in m["content"]
    ]
    assert len(refusals) == 2
    # The breaker must not authorise routing around a refusal — that is the
    # workaround the gate's own denial texts forbid (gate_text.py).
    assert "do not look for another way" in refusals[0]["content"]
    assert "different approach" not in refusals[0]["content"]


async def test_distinct_arguments_do_not_trip_the_repeat_breaker() -> None:
    calls = [
        ToolCall(id=f"c{i}", name="echo", arguments={"text": f"v{i}"}) for i in range(5)
    ]
    rounds: list[list[Any]] = [[Completion(text="", tool_calls=(c,))] for c in calls]
    rounds.append(text_turn("done"))
    provider = FakeProvider(rounds)
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "done"
    assert not any(
        "already ran" in m["content"] for m in messages if m["role"] == "tool"
    )


async def test_unknown_tool_result_feeds_back_to_the_model() -> None:
    call = ToolCall(id="c1", name="missing", arguments={})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("recovered")]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=DeltaSink(),
    )
    assert result.text == "recovered"
    assert messages[2]["content"].startswith("error: unknown tool 'missing'")


async def test_iteration_cap_stops_a_tool_loop_runaway() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "again"})
    looping: list[list[Any]] = [
        [Completion(text="", tool_calls=(call,))] for _ in range(3)
    ]
    provider = FakeProvider(looping)
    result = await run_turn(
        provider=provider,
        model="test-model",
        messages=[{"role": "user", "content": "go"}],
        tools=echo_registry(),
        on_delta=DeltaSink(),
        max_iterations=3,
    )
    assert "iteration limit" in result.text
    assert len(provider.calls) == 3


async def test_empty_completion_never_persists_null_content() -> None:
    """A completion with no text and no tool calls must not commit an
    assistant message with content=None: Anthropic rejects every later turn
    of that thread with "must have either content, tool_calls"."""
    from chief.agent.model_call import assistant_message
    from chief.provider.base import EMPTY_TURN

    for text in ("", "  \n"):
        message = assistant_message(Completion(text=text))
        assert message == {"role": "assistant", "content": EMPTY_TURN}


async def test_reasoning_streams_to_its_callback_and_is_kept_for_display() -> None:
    provider = FakeProvider(
        [
            [
                ReasoningDelta("think"),
                TextDelta("hi"),
                Completion(text="hi", reasoning="think"),
            ]
        ]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "hi"}]
    seen: list[str] = []

    async def on_reasoning(text: str) -> None:
        seen.append(text)

    await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=ToolRegistry(),
        on_delta=DeltaSink(),
        on_reasoning=on_reasoning,
    )
    assert seen == ["think"]
    assert messages[-1] == {"role": "assistant", "content": "hi", "reasoning": "think"}


async def test_stored_reasoning_never_reaches_the_model() -> None:
    """Display-only: the model's context is exactly what it was before."""
    call = ToolCall(id="c1", name="echo", arguments={"text": "x"})
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(call,), reasoning="private")],
            [TextDelta("done"), Completion(text="done")],
        ]
    )
    messages: list[dict[str, Any]] = [
        {"role": "user", "content": "earlier"},
        {"role": "assistant", "content": "ok", "reasoning": "old thoughts"},
        {"role": "user", "content": "hi"},
    ]
    await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
    )
    for sent in provider.calls:
        assert all("reasoning" not in m for m in sent)
    assert messages[1]["reasoning"] == "old thoughts"  # the transcript keeps it


async def test_stop_ends_the_turn_after_the_tool_batch_without_a_model_call() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "hi"})
    provider = FakeProvider([[Completion(text="wrapping up", tool_calls=(call,))]])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=echo_registry(),
        on_delta=DeltaSink(),
        stop=lambda: True,
    )
    assert result.text == "wrapping up"
    assert len(provider.calls) == 1
    assert messages[-1]["role"] == "tool"


async def test_end_turn_silent_ends_the_turn_with_nothing_to_send() -> None:
    registry = echo_registry()
    register_end_turn_silent_tool(registry)
    call = ToolCall(id="c1", name="end_turn_silent", arguments={})
    provider = FakeProvider([[Completion(text="stale alert", tool_calls=(call,))]])
    result = await run_turn(
        provider=provider,
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=_Bound(registry, ToolContext("+1555", "imessage")),
        on_delta=DeltaSink(),
    )
    assert (result.silent, result.text) == (True, "")
    assert len(provider.calls) == 1


async def test_a_refused_end_turn_silent_does_not_end_the_turn() -> None:
    registry = echo_registry()
    register_end_turn_silent_tool(registry)
    call = ToolCall(id="c1", name="end_turn_silent", arguments={})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("hi")]
    )
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=_Bound(registry, ToolContext("web:t", "web")),
        on_delta=DeltaSink(),
    )
    assert (result.silent, result.text) == (False, "hi")
    assert "iMessage" in messages[2]["content"]


class _Bound:
    """A registry with a fixed context, as a session's dispatcher has."""

    def __init__(self, registry: ToolRegistry, context: ToolContext) -> None:
        self._registry, self._context = registry, context

    def specs(self) -> list[ToolSpec]:
        return self._registry.specs()

    async def dispatch(self, call: ToolCall, context: ToolContext | None = None) -> str:
        return await self._registry.dispatch(call, self._context)


def test_end_turn_silent_raises_no_approval_card() -> None:
    registry = ToolRegistry()
    register_end_turn_silent_tool(registry)
    (spec,) = registry.specs()
    assert spec.read_only


async def test_end_turn_silent_beside_another_call_is_refused() -> None:
    """The model has not seen the other call's result yet, so it cannot know
    silence is right."""
    registry = echo_registry()
    register_end_turn_silent_tool(registry)
    calls = (
        ToolCall(id="c1", name="echo", arguments={"text": "check"}),
        ToolCall(id="c2", name="end_turn_silent", arguments={}),
    )
    provider = FakeProvider([[Completion(text="", tool_calls=calls)], text_turn("hi")])
    messages: list[dict[str, Any]] = [{"role": "user", "content": "go"}]
    result = await run_turn(
        provider=provider,
        model="m",
        messages=messages,
        tools=_Bound(registry, ToolContext("+1555", "imessage")),
        on_delta=DeltaSink(),
    )
    assert (result.silent, result.text) == (False, "hi")
    assert "alone" in messages[3]["content"]


async def test_refused_silent_calls_do_not_use_up_the_repeat_limit() -> None:
    registry = echo_registry()
    register_end_turn_silent_tool(registry)
    silent = ToolCall(id="s", name="end_turn_silent", arguments={})
    batches: list[list[ProviderEvent]] = [
        [Completion(text="", tool_calls=(silent, silent))],
        [Completion(text="", tool_calls=(silent, silent))],
        [Completion(text="", tool_calls=(silent,))],
    ]
    result = await run_turn(
        provider=FakeProvider(batches),
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=_Bound(registry, ToolContext("+1555", "imessage")),
        on_delta=DeltaSink(),
    )
    assert result.silent


async def test_sampling_notes_from_every_call_reach_the_turn_result() -> None:
    call = ToolCall(id="c1", name="echo", arguments={"text": "x"})
    refused = "m rejected max; using medium"
    no_temperature = "m doesn't take temperature; turned it off in config.yaml"
    first = Completion(
        text="", tool_calls=(call,), notes=(refused,), rejected_effort="max"
    )
    provider = FakeProvider(
        [[first], [Completion(text="done", notes=(no_temperature,))]]
    )
    result = await run_turn(
        provider=provider,
        model="m",
        messages=[{"role": "user", "content": "go"}],
        tools=echo_registry(),
        on_delta=DeltaSink(),
        effort="max",
    )
    assert result.notes == (refused, no_temperature)
    assert result.rejected_effort == "max"
    # A level the provider refused is not asked for again within the turn.
    assert [sampling.effort for sampling in provider.samplings] == ["max", None]

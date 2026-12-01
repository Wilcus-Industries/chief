"""The sampling policy: what effort and temperature each call sends, and how a
provider's refusal is retried and remembered."""

import asyncio
import json
from collections.abc import AsyncIterator, Callable
from datetime import date
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.config import AliasSpec, load_config, turn_off
from chief.provider.anthropic import AnthropicProvider
from chief.provider.base import (
    DEFAULT_SAMPLING,
    Completion,
    Provider,
    ProviderError,
    ProviderEvent,
    Sampling,
    TextDelta,
    ToolSpec,
)
from chief.provider.openrouter import OpenRouterProvider
from chief.provider.sampling import HINT, SamplingPolicy

Refuse = Callable[[Sampling], str | None]


class Backend:
    """Records what each call sent; refuses with a 400 when ``refuse`` says so."""

    def __init__(self, refuse: Refuse = lambda sent: None) -> None:
        self.sent: list[Sampling] = []
        self._refuse = refuse

    async def stream(
        self,
        *,
        model: str,
        messages: list[dict[str, Any]],
        tools: list[ToolSpec],
        sampling: Sampling = DEFAULT_SAMPLING,
    ) -> AsyncIterator[ProviderEvent]:
        self.sent.append(sampling)
        await asyncio.sleep(0)  # the request is in flight: other calls may run
        if (body := self._refuse(sampling)) is not None:
            raise ProviderError(f"OpenRouter HTTP 400: {body}")
        yield TextDelta("ok")
        yield Completion(text="ok")


def refuse_effort_except(*taken: str) -> Refuse:
    def refuse(sent: Sampling) -> str | None:
        if sent.effort is None or sent.effort in taken:
            return None
        return '{"error": {"message": "unsupported reasoning_effort"}}'

    return refuse


def refuse_temperature(sent: Sampling) -> str | None:
    return "`temperature` is deprecated for this model" if sent.temperature else None


Written = list[tuple[str, str, AliasSpec]]


def make_policy(
    backend: Backend, aliases: dict[str, AliasSpec] | None = None, saved: bool = True
) -> tuple[SamplingPolicy, Written]:
    written: Written = []

    def turn_off(model: str, setting: str, alias: AliasSpec) -> bool:
        written.append((model, setting, alias))
        return saved

    return SamplingPolicy(backend, dict(aliases or {}), turn_off), written


async def final(
    policy: SamplingPolicy, model: str = "m", effort: str | None = None
) -> Completion:
    events = [
        event
        async for event in policy.stream(
            model=model, messages=[], tools=[], sampling=Sampling(effort=effort)
        )
    ]
    assert isinstance(events[-1], Completion)
    return events[-1]


OPUS = AliasSpec(backend="proxy", model="claude-opus-4-8")


@pytest.mark.parametrize(
    ("alias", "thread", "sent"),
    [
        (None, None, Sampling("medium", True)),
        (OPUS, None, Sampling("medium", True)),
        (AliasSpec("proxy", "x", effort="high"), None, Sampling("high", True)),
        (AliasSpec("proxy", "x", effort="high"), "xhigh", Sampling("xhigh", True)),
        (AliasSpec("proxy", "x", effort="off"), "xhigh", Sampling(None, True)),
        (None, "off", Sampling(None, True)),
        (AliasSpec("proxy", "x", effort="high"), "Off", Sampling(None, True)),
        (AliasSpec("proxy", "x", temperature=False), None, Sampling("medium", False)),
    ],
)
async def test_what_a_call_sends(
    alias: AliasSpec | None, thread: str | None, sent: Sampling
) -> None:
    # Config off > the thread's choice (off sends none) > the alias's level > medium.
    backend = Backend()
    policy, _ = make_policy(backend, {"m": alias} if alias else {})
    done = await final(policy, effort=thread)
    assert backend.sent == [sent]
    assert (done.notes, done.rejected_effort) == ((), None)


async def test_a_refused_thread_level_falls_back_to_medium() -> None:
    backend = Backend(refuse_effort_except("medium"))
    policy, written = make_policy(backend)
    done = await final(policy, effort="xhigh")
    assert [s.effort for s in backend.sent] == ["xhigh", "medium"]
    assert done.text == "ok"
    assert done.notes == ("m rejected xhigh; using medium",)
    assert done.rejected_effort == "xhigh"
    assert written == []


async def test_a_refused_alias_level_falls_back_once_per_process() -> None:
    backend = Backend(refuse_effort_except("medium"))
    policy, _ = make_policy(backend, {"m": AliasSpec("proxy", "x", effort="max")})
    first = await final(policy)
    second = await final(policy)
    assert [s.effort for s in backend.sent] == ["max", "medium", "medium"]
    assert first.notes == ("m rejected max; using medium",)
    assert second.notes == ()


async def test_a_refused_medium_turns_effort_off_in_config() -> None:
    backend = Backend(refuse_effort_except())
    policy, written = make_policy(backend, {"opus": OPUS})
    done = await final(policy, model="opus", effort="high")
    assert [s.effort for s in backend.sent] == ["high", "medium", None]
    assert done.notes == ("opus doesn't take effort; turned it off in config.yaml",)
    assert done.rejected_effort is None  # medium failed too: nothing to reset
    assert written == [("opus", "effort", OPUS)]
    await final(policy, model="opus", effort="high")
    assert backend.sent[-1].effort is None  # learned: no more failed calls


@pytest.mark.parametrize(
    ("saved", "note"),
    [
        (True, "m doesn't take effort; turned it off in config.yaml"),
        (False, "m doesn't take effort; turned it off until restart"),
    ],
)
async def test_calls_refused_side_by_side_save_the_setting_once(
    saved: bool, note: str
) -> None:
    # The second call reports what the first one's write did, failed or not.
    policy, written = make_policy(Backend(refuse_effort_except()), saved=saved)
    first, second = await asyncio.gather(final(policy), final(policy))
    assert len(written) == 1
    assert first.notes == second.notes
    assert first.notes[0].startswith(note)


async def test_an_unaliased_model_is_learned_on_the_default_backend() -> None:
    policy, written = make_policy(Backend(refuse_effort_except()))
    await final(policy, model="z/glm-4")
    assert written == [("z/glm-4", "effort", AliasSpec("default", "z/glm-4"))]


async def test_a_refused_temperature_is_turned_off() -> None:
    backend = Backend(refuse_temperature)
    policy, written = make_policy(backend, {"opus": OPUS})
    done = await final(policy, model="opus")
    assert [s.temperature for s in backend.sent] == [True, False]
    assert done.notes == (
        "opus doesn't take temperature; turned it off in config.yaml",
    )
    assert written == [("opus", "temperature", OPUS)]


async def test_a_config_write_that_failed_is_not_claimed() -> None:
    policy, _ = make_policy(Backend(refuse_temperature), saved=False)
    done = await final(policy)
    assert "until restart" in done.notes[0]
    assert "turned it off in config.yaml" not in done.notes[0]


PHI = "microsoft/phi-4-reasoning"
INVALID_PHI = json.dumps({"error": {"message": f"{PHI} is not a valid model ID"}})
UPSTREAM_RAW = json.dumps(
    {
        "error": {
            "message": "Provider returned error",
            "metadata": {"raw": "temperature and reasoning_effort"},
        }
    }
)


@pytest.mark.parametrize(
    ("model", "aliases", "body"),
    [
        ("m", {}, "context length exceeded"),
        (PHI, {}, INVALID_PHI),  # the echoed id names "reasoning"
        ("phi", {"phi": AliasSpec("default", PHI)}, INVALID_PHI),
        (PHI, {}, "model Phi-4-reasoning not found"),  # not JSON: all of it is read
        ("m", {}, UPSTREAM_RAW),  # only the message is read, not metadata.raw
    ],
)
async def test_a_400_whose_message_names_neither_setting_gets_the_hint(
    model: str, aliases: dict[str, AliasSpec], body: str
) -> None:
    backend = Backend(lambda sent: body)
    policy, written = make_policy(backend, aliases)
    with pytest.raises(ProviderError) as raised:
        await final(policy, model=model)
    assert str(raised.value).endswith(HINT)
    assert body in str(raised.value)
    assert (len(backend.sent), written) == (1, [])


async def test_an_alias_named_like_a_setting_still_hears_its_refusal() -> None:
    # Only the id the provider saw is cut from its message, not the alias name.
    alias = AliasSpec("proxy", "acme/r1")
    body = json.dumps({"error": {"message": "reasoning is not supported"}})
    backend = Backend(lambda sent: body if sent.effort else None)
    policy, written = make_policy(backend, {"reasoning": alias})
    await final(policy, model="reasoning")
    assert [sent.effort for sent in backend.sent] == ["medium", None]
    assert written == [("reasoning", "effort", alias)]


async def test_a_non_400_error_is_neither_retried_nor_hinted() -> None:
    class Down(Backend):
        async def stream(
            self, *, sampling: Sampling = DEFAULT_SAMPLING, **_: Any
        ) -> AsyncIterator[ProviderEvent]:
            self.sent.append(sampling)
            raise ProviderError("OpenRouter HTTP 500: reasoning_effort upstream")
            yield  # pragma: no cover - keeps this an async generator

    backend = Down()
    policy, written = make_policy(backend)
    with pytest.raises(ProviderError, match="^OpenRouter HTTP 500") as raised:
        await final(policy)
    assert HINT not in str(raised.value)
    assert (len(backend.sent), written) == (1, [])


@pytest.mark.parametrize(
    ("make_backend", "field", "body"),
    [
        (
            lambda client: OpenRouterProvider("k", client=client),
            "reasoning_effort",
            '{"error": {"message": "reasoning_effort is not supported", "code": 400}}',
        ),
        (
            lambda client: AnthropicProvider("k", client=client),
            "output_config",
            '{"type": "error", "error": {"type": "invalid_request_error", '
            '"message": "output_config.effort: Extra inputs are not permitted"}}',
        ),
    ],
)
async def test_a_real_backend_refusing_effort_turns_it_off_in_config(
    tmp_path: Path,
    make_backend: Callable[[httpx.AsyncClient], Provider],
    field: str,
    body: str,
) -> None:
    def handle(request: httpx.Request) -> httpx.Response:
        if field in json.loads(request.content):
            return httpx.Response(400, text=body)
        return httpx.Response(500, text="the call went out without effort")

    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: m  # the only one\n")
    backend = make_backend(httpx.AsyncClient(transport=httpx.MockTransport(handle)))
    policy = SamplingPolicy(
        backend,
        {},
        lambda model, setting, alias: turn_off(
            path, model, setting, alias.backend, alias.model, date(2026, 12, 1)
        ),
    )
    # Both effort attempts are refused; the third goes without and gets the 500.
    with pytest.raises(ProviderError, match="without effort"):
        await final(policy, effort="high")
    assert load_config(path).provider_aliases["m"].effort == "off"
    assert "# the only one" in path.read_text()


async def test_a_refusal_after_output_is_never_retried() -> None:
    class Cut(Backend):
        async def stream(
            self, *, sampling: Sampling = DEFAULT_SAMPLING, **_: Any
        ) -> AsyncIterator[ProviderEvent]:
            self.sent.append(sampling)
            yield TextDelta("partial")
            raise ProviderError("OpenRouter HTTP 400: reasoning_effort")

    backend = Cut()
    policy, written = make_policy(backend)
    with pytest.raises(ProviderError):
        await final(policy, effort="high")
    assert (len(backend.sent), written) == (1, [])

"""Whole-daemon integration through build_app: the production wiring with
only the LLM provider swapped (PRD #183 testing seam)."""

import asyncio
import contextlib
import json
import logging
import socket
from pathlib import Path
from typing import Any

import httpx
import pytest

from chief.adapters.base import Message
from chief.agent.windows import WindowResolver
from chief.boot.app import App, build_app
from chief.boot.mcp import build_mcp_configs
from chief.boot.wiring import build_compactor, build_provider
from chief.bus import Event
from chief.config import AliasSpec, BackendSpec, Config, load_config
from chief.mcpclient.manager import ServerConfig
from chief.policy import RICH, StreamPolicy
from chief.provider.anthropic import AnthropicProvider
from chief.provider.base import Completion, Provider, ToolCall
from chief.provider.openrouter import OpenRouterProvider
from chief.provider.router import RouterProvider
from chief.provider.sampling import SamplingPolicy
from chief.tools.shell.service import GUARD_REFUSED_EXIT_CODE
from tests.fakes import CapturingAdapter, FakeProvider, text_turn
from tests.provider.test_sampling import Backend, refuse_effort_except

Streams = tuple[asyncio.StreamReader, asyncio.StreamWriter]


def make_config(tmp_path: Path, sock: Path, **overrides: Any) -> Config:
    return Config(
        models={"default": "test-model"},
        db_path=tmp_path / "chief.db",
        socket_path=sock,
        **overrides,
    )


async def boot(config: Config, provider: FakeProvider) -> tuple[App, Streams]:
    app = await build_app(config, provider=provider)
    await app.start()
    streams = await asyncio.open_unix_connection(str(config.socket_path))
    return app, streams


async def shutdown(app: App, streams: Streams) -> None:
    streams[1].close()
    await app.stop()


def send_frame(streams: Streams, text: str, thread: str = "t1") -> None:
    streams[1].write(json.dumps({"thread": thread, "text": text}).encode() + b"\n")


async def read_finals(
    streams: Streams, count: int, *, announcements: bool = False
) -> list[dict[str, Any]]:
    """Read ``count`` final frames. Gate tool-call announcements ("⚙ …") are
    skipped unless asked for — one precedes every non-card gated call."""
    finals: list[dict[str, Any]] = []
    while len(finals) < count:
        line = await asyncio.wait_for(streams[0].readline(), timeout=5)
        assert line, "connection closed early"
        frame = json.loads(line)
        if frame["type"] != "final":
            continue
        if announcements or not frame["text"].startswith("⚙"):
            finals.append(frame)
    return finals


async def test_boot_answers_a_turn_when_no_packages_declare_hooks(
    tmp_path: Path, sock_path: Path
) -> None:
    # Regression: the hooks load phase must never block boot. With nothing
    # installed, load_hooks is a no-op and the daemon answers normally.
    provider = FakeProvider([text_turn("hello from chief")])
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "hi", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "hello from chief"
    finally:
        await shutdown(app, streams)


def routed(provider: Provider) -> Provider:
    """The provider the sampling policy hands each call to."""
    assert isinstance(provider, SamplingPolicy)
    return provider._inner


def test_build_provider_empty_config_is_plain_openrouter() -> None:
    provider = build_provider(Config(openrouter_api_key="k"))
    assert isinstance(routed(provider), OpenRouterProvider)


def test_build_provider_assembles_a_router_when_backends_configured() -> None:
    config = Config(
        provider_backends={
            "proxy": BackendSpec(base_url="http://127.0.0.1:8000/v1", api_key="x")
        },
        provider_aliases={"opus": AliasSpec(backend="proxy", model="claude-opus-4-8")},
    )
    assert isinstance(routed(build_provider(config)), RouterProvider)


def test_a_learned_alias_still_sizes_its_window_like_the_bare_model() -> None:
    # Only an alias onto a named backend skips the OpenRouter window lookup;
    # one the sampling policy learned is still the bare default-backend model.
    config = Config(
        provider_aliases={
            "z/glm-4": AliasSpec(backend="default", model="z/glm-4", effort="off"),
            "opus": AliasSpec(backend="proxy", model="claude-opus-4-8"),
        }
    )
    resolver = build_compactor(config, FakeProvider([]))._resolver
    assert isinstance(resolver, WindowResolver)
    assert resolver._aliases == {"opus"}


async def test_build_provider_writes_a_learned_off_to_its_config(
    tmp_path: Path,
) -> None:
    path = tmp_path / "config.yaml"
    path.write_text("models:\n  default: z/glm-4  # the cheap one\n")
    policy = build_provider(Config(), path)
    assert isinstance(policy, SamplingPolicy)
    policy._inner = Backend(refuse_effort_except())
    async for _ in policy.stream(model="z/glm-4", messages=[], tools=[]):
        pass
    assert "# the cheap one" in path.read_text()
    assert load_config(path).provider_aliases["z/glm-4"].effort == "off"


def test_build_provider_builds_an_anthropic_backend_by_kind() -> None:
    config = Config(
        provider_backends={
            "anthropic": BackendSpec(
                base_url="https://api.anthropic.com/v1", api_key="k", kind="anthropic"
            )
        },
        provider_aliases={
            "haiku": AliasSpec(backend="anthropic", model="claude-haiku-5-5")
        },
    )
    router = routed(build_provider(config))
    assert isinstance(router, RouterProvider)
    backend, real_model = router._route("haiku")
    assert isinstance(backend, AnthropicProvider)
    assert real_model == "claude-haiku-5-5"


async def test_build_provider_sends_no_temperature_to_an_anthropic_backend() -> None:
    config = Config(
        provider_backends={
            "anthropic": BackendSpec(
                base_url="https://api.anthropic.com/v1", api_key="k", kind="anthropic"
            )
        },
        provider_aliases={
            "haiku": AliasSpec(backend="anthropic", model="claude-haiku-5-5")
        },
    )
    policy = build_provider(config)
    assert isinstance(policy, SamplingPolicy)
    policy._inner = backend = Backend()
    for model in ("haiku", "z/glm-4"):
        async for _ in policy.stream(model=model, messages=[], tools=[]):
            pass
    assert [sent.temperature for sent in backend.sent] == [False, True]


def test_build_provider_rejects_an_alias_to_an_unknown_backend() -> None:
    config = Config(
        provider_backends={
            "proxy": BackendSpec(base_url="http://127.0.0.1:8000/v1", api_key="x")
        },
        provider_aliases={"opus": AliasSpec(backend="typo", model="m")},
    )
    with pytest.raises(ValueError, match="opus.*typo"):
        build_provider(config)


def test_build_mcp_configs_translates_yaml_entries_to_server_configs() -> None:
    config = Config(
        mcp_servers={
            "http_server": {"url": "http://127.0.0.1:9000"},
            "stdio_server": {
                "command": ["python", "server.py"],
                "env": {"API_KEY": "secret"},
                "cwd": "/srv/mcp",
                "timeout": 90,
            },
            "bare_stdio": {"command": ["mcp-tool"]},
        }
    )
    mcp_configs = build_mcp_configs(config)
    by_name = {sc.name: sc for sc in mcp_configs}

    assert by_name["http_server"] == ServerConfig(
        name="http_server", url="http://127.0.0.1:9000"
    )
    assert by_name["stdio_server"] == ServerConfig(
        name="stdio_server",
        command=("python", "server.py"),
        env={"API_KEY": "secret"},
        cwd="/srv/mcp",
        timeout=90.0,
    )
    # No env/cwd/timeout declared: both stay None, timeout defaults to 30s.
    assert by_name["bare_stdio"] == ServerConfig(
        name="bare_stdio", command=("mcp-tool",)
    )
    assert by_name["bare_stdio"].timeout == 30.0


def test_build_mcp_configs_empty_config_yields_no_servers() -> None:
    mcp_configs = build_mcp_configs(Config())
    assert mcp_configs == ()


def test_build_mcp_configs_rejects_non_numeric_timeout_without_crashing_boot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = Config(
        mcp_servers={
            "good": {"url": "http://127.0.0.1:9000"},
            "bad": {"url": "http://127.0.0.1:9001", "timeout": "not-a-number"},
        }
    )
    with caplog.at_level("WARNING"):
        mcp_configs = build_mcp_configs(config)
    names = {sc.name for sc in mcp_configs}
    assert names == {"good"}
    assert "bad" in caplog.text


def test_build_mcp_configs_rejects_non_positive_timeout_without_crashing_boot(
    caplog: pytest.LogCaptureFixture,
) -> None:
    config = Config(
        mcp_servers={
            "good": {"url": "http://127.0.0.1:9000"},
            "bad": {"url": "http://127.0.0.1:9001", "timeout": 0},
        }
    )
    with caplog.at_level("WARNING"):
        mcp_configs = build_mcp_configs(config)
    names = {sc.name for sc in mcp_configs}
    assert names == {"good"}
    assert "bad" in caplog.text


async def test_nonweb_turn_ticks_through_real_dispatch(
    tmp_path: Path, sock_path: Path
) -> None:
    # Central mechanism, end to end: a completed turn on a non-web channel runs
    # through the real dispatcher → session → hub and lands one coarse tick on a
    # browser observer — the whole "watch any thread from the web" slice, with a
    # system-sender wake standing in for a monitor/cron turn.
    app, streams = await boot(
        make_config(tmp_path, sock_path), FakeProvider([text_turn("hi back")])
    )
    queue = app.hub.listen()
    try:
        await app.dispatcher.handle(
            Message(
                channel="cli",
                sender="system",
                thread_key="cli:home",
                text="ping",
            )
        )
        tick = await asyncio.wait_for(queue.get(), timeout=5)
        assert tick == {
            "type": "tick",
            "thread": "cli:home",
            "channel": "cli",
            "preview": "hi back",
        }
    finally:
        await shutdown(app, streams)


def _drain_hub(queue: asyncio.Queue[dict[str, Any]]) -> list[dict[str, Any]]:
    frames = []
    while not queue.empty():
        frames.append(queue.get_nowait())
    return frames


async def test_focused_nonweb_turn_streams_over_real_dispatch(
    tmp_path: Path, sock_path: Path
) -> None:
    # Central mechanism end to end: a client tapped into a non-web thread gets
    # that turn's inbound text, a name-only tool tick as the call fires, live
    # deltas, and the coarse tick — real dispatcher → session → loop → hub →
    # subscribed queue, with a system-sender wake standing in for a monitor.
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("read the manifest")]
    )
    # cli defaults coarse; opt it into RICH to keep this slice's rich-stream intent.
    config = make_config(tmp_path, sock_path, stream_channel_defaults={"cli": RICH})
    app, streams = await boot(config, provider)
    queue = app.hub.listen("cli:home")
    try:
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        frames = _drain_hub(queue)
    finally:
        await shutdown(app, streams)
    by_type = {f["type"]: f for f in frames}
    assert by_type["inbound"] == {
        "type": "inbound",
        "thread": "cli:home",
        "text": "ping",
    }
    # Name only — no args/result on the wire (they load via lazy fetch, AC6).
    assert by_type["tool"] == {
        "type": "tool",
        "thread": "cli:home",
        "call_id": "c1",
        "name": "read_file",
    }
    assert [f for f in frames if f["type"] == "delta"], "expected live deltas"
    assert by_type["tick"]["thread"] == "cli:home"


async def test_two_focused_clients_get_independent_streams(
    tmp_path: Path, sock_path: Path
) -> None:
    # AC4: two clients focused on different threads each receive their own rich
    # stream; the other sees only the broadcast coarse tick, never its deltas.
    provider = FakeProvider([text_turn("aye"), text_turn("bee")])
    config = make_config(tmp_path, sock_path, stream_channel_defaults={"cli": RICH})
    app, streams = await boot(config, provider)
    q_a = app.hub.listen("cli:a")
    q_b = app.hub.listen("cli:b")
    try:
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:a", text="pa")
        )
        a_first, b_first = _drain_hub(q_a), _drain_hub(q_b)
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:b", text="pb")
        )
        a_second, b_second = _drain_hub(q_a), _drain_hub(q_b)
    finally:
        await shutdown(app, streams)
    # The cli:a turn: q_a streams its rich frames, q_b gets only the coarse tick.
    assert {"inbound", "delta", "final", "tick"} <= {f["type"] for f in a_first}
    assert [f["type"] for f in b_first] == ["tick"]
    assert b_first[0]["thread"] == "cli:a"
    # The cli:b turn: mirror image.
    assert {"inbound", "delta", "final", "tick"} <= {f["type"] for f in b_second}
    assert [f["type"] for f in a_second] == ["tick"]
    assert a_second[0]["thread"] == "cli:b"


async def test_persisted_row_policy_drives_real_hub_output(
    tmp_path: Path, sock_path: Path
) -> None:
    # A session-row stream_policy (deltas off, tools on) drives the real
    # dispatcher → session → loop → hub end to end: the tapped observer sees the
    # tool tick but no delta, proving the persisted override gates live output.
    call = ToolCall(id="c1", name="read_file", arguments={"path": "x"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        await app.store.ensure_session("cli:home", "cli")
        await app.store.set_stream_policy(
            "cli:home", StreamPolicy(deltas=False, tools=True, results="lazy").to_dict()
        )
        queue = app.hub.listen("cli:home")
        await app.dispatcher.handle(
            Message(channel="cli", sender="system", thread_key="cli:home", text="ping")
        )
        frames = _drain_hub(queue)
    finally:
        await shutdown(app, streams)
    types = [f["type"] for f in frames]
    assert "tool" in types
    assert "delta" not in types


async def test_switch_model_is_gated_and_persists_the_override(
    tmp_path: Path, sock_path: Path
) -> None:
    switch = ToolCall(id="c1", name="switch_model", arguments={"model": "opus"})
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(switch,))], text_turn("switched")]
    )
    # `opus` has to be a configured alias to be accepted — a bare name that
    # routes nowhere is rejected before it can wedge the thread.
    config = make_config(
        tmp_path,
        sock_path,
        provider_aliases={"opus": AliasSpec(backend="proxy", model="claude-opus-4-8")},
    )
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "use opus please", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert "approve tool call switch_model" in card["text"]
        send_frame(streams, "yes", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "switched"
        assert await app.store.model_override("cli:t1") == "opus"
    finally:
        await shutdown(app, streams)


async def test_agent_creates_a_monitor_and_it_fires(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="monitor",
        arguments={
            "action": "create",
            "description": "urgent watcher",
            "pattern": "urgent",
        },
    )
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(create,))],
            text_turn("watching for urgent messages"),
            # No TypeSafe key: the injection screen's fallback turn, passing.
            text_turn("CLEAN"),
            text_turn("monitor woke me, on it"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("monitor",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "watch this channel for urgent stuff", thread="t1")
        first = await read_finals(streams, 1)
        assert first[0]["text"] == "watching for urgent messages"
        monitors = await app.monitor_service.list_monitors()
        assert len(monitors) == 1
        assert monitors[0].wake_thread == "cli:t1"

        # A stranger's urgent message on the watched channel wakes t1 through
        # the monitor. (Owner messages already dispatch, so monitors skip them.)
        await app.bus.publish(
            Event(
                type="message.inbound",
                channel="cli",
                payload={
                    "thread_key": "cli:stranger",
                    "sender": "+15559998888",
                    "text": "URGENT: the roof is leaking",
                },
            )
        )
        final = (await read_finals(streams, 1))[0]
        assert final["thread"] == "cli:t1"
        assert final["text"] == "monitor woke me, on it"
    finally:
        await shutdown(app, streams)


async def test_agent_reads_a_bundled_package_manifest(
    tmp_path: Path, sock_path: Path
) -> None:
    # Discovery is read-tool driven now: read_file is read_only, so it needs
    # no approval, and it reaches the bundled manifests under packages/.
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("read the manifest")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "what does build-imessage need?", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "read the manifest"
        result = provider.calls[1][-1]
        assert result["role"] == "tool"
        assert "build-imessage" in result["content"]
        assert "screening" in result["content"]
    finally:
        await shutdown(app, streams)


async def test_uncarded_tool_call_is_announced_on_the_channel(
    tmp_path: Path, sock_path: Path
) -> None:
    """A call that needs no approval still shows up on the owner's surface."""
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "read it", thread="t1")
        frames = await read_finals(streams, 2, announcements=True)
        assert frames[0]["thread"] == "cli:t1"
        assert frames[0]["text"].startswith("⚙ read_file")
        assert "manifest.yaml" in frames[0]["text"]
        assert frames[1]["text"] == "done"
    finally:
        await shutdown(app, streams)


async def test_announcements_are_off_when_configured(
    tmp_path: Path, sock_path: Path
) -> None:
    call = ToolCall(
        id="c1",
        name="read_file",
        arguments={"path": "packages/build-imessage/manifest.yaml"},
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(call,))], text_turn("done")]
    )
    config = make_config(tmp_path, sock_path, gate_announce=False)
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "read it", thread="t1")
        frames = await read_finals(streams, 1, announcements=True)
        assert frames[0]["text"] == "done"
    finally:
        await shutdown(app, streams)


async def test_gray_tool_raises_an_approval_card_first_answer_wins(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "daily checkin",
            "spec": "0 9 * * *",
            "prompt": "say hi",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("scheduled")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "remind me daily", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert "approve tool call schedule" in card["text"]
        send_frame(streams, "yes", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        schedules = await app.cron_service.list_enabled()
        assert len(schedules) == 1
        assert schedules[0].spec == "0 9 * * *"
    finally:
        await shutdown(app, streams)


async def test_denied_card_blocks_the_tool(tmp_path: Path, sock_path: Path) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "d",
            "spec": "@every 60",
            "prompt": "p",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("understood, denied")]
    )
    app, streams = await boot(make_config(tmp_path, sock_path), provider)
    try:
        send_frame(streams, "remind me", thread="t1")
        await read_finals(streams, 1)  # the card
        send_frame(streams, "no", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "understood, denied"
        assert await app.cron_service.list_enabled() == []
        # The model was told the gate denied it.
        denied = provider.calls[1][-1]
        assert denied["role"] == "tool"
        assert "did not approve" in denied["content"]
    finally:
        await shutdown(app, streams)


def command_create(command: str) -> ToolCall:
    return ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "prune the cache",
            "spec": "0 4 * * *",
            "command": command,
        },
    )


async def test_scheduled_command_creation_raises_a_card(
    tmp_path: Path, sock_path: Path
) -> None:
    # gate_approved=("schedule",) is load-bearing: the gate raises no card for
    # this call, so any card that appears came from the tool itself.
    command = "rm -rf /tmp/chief-cache"
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(command_create(command),))],
            text_turn("scheduled"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "prune the cache nightly", thread="t1")
        card = (await read_finals(streams, 1))[0]
        assert command in card["text"]
        send_frame(streams, "yes", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        schedules = await app.cron_service.list_enabled()
        assert len(schedules) == 1
        assert schedules[0].command == command
    finally:
        await shutdown(app, streams)


async def test_declined_scheduled_command_creates_no_row(
    tmp_path: Path, sock_path: Path
) -> None:
    provider = FakeProvider(
        [
            [Completion(text="", tool_calls=(command_create("rm -rf /tmp/x"),))],
            text_turn("understood"),
        ]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "prune the cache nightly", thread="t1")
        await read_finals(streams, 1)  # the tool's card
        send_frame(streams, "no", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "understood"
        assert await app.cron_service.list_enabled() == []
        result = provider.calls[1][-1]
        assert result["role"] == "tool"
        assert "not created" in result["content"]
    finally:
        await shutdown(app, streams)


async def test_prompt_schedule_creation_raises_no_card(
    tmp_path: Path, sock_path: Path
) -> None:
    create = ToolCall(
        id="c1",
        name="schedule",
        arguments={
            "action": "create",
            "description": "daily checkin",
            "spec": "0 9 * * *",
            "prompt": "say hi",
        },
    )
    provider = FakeProvider(
        [[Completion(text="", tool_calls=(create,))], text_turn("scheduled")]
    )
    config = make_config(tmp_path, sock_path, gate_approved=("schedule",))
    app, streams = await boot(config, provider)
    try:
        send_frame(streams, "remind me daily", thread="t1")
        final = (await read_finals(streams, 1))[0]
        assert final["text"] == "scheduled"
        assert len(await app.cron_service.list_enabled()) == 1
    finally:
        await shutdown(app, streams)


async def test_web_send_drives_the_real_cross_channel_dispatch_path(
    tmp_path: Path, sock_path: Path
) -> None:
    # #277: an authed POST /send for the owner's non-web 1:1 thread runs through
    # the REAL dispatcher → session turn → the thread's registered origin
    # adapter, and the outbound reply mirrors to the web hub. Only the model
    # (FakeProvider) and the device transport (the capturing adapter's send) are
    # faked. (A stranger's thread stays quiet instead: test_owner_audience.)
    # An ephemeral port, so the test never collides with a live daemon on 8130.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    config = make_config(
        tmp_path,
        sock_path,
        web_password="hunter2",
        web_port=free_port,
        imessage_owner_handles=("+15551234567",),
    )
    app, streams = await boot(config, FakeProvider([text_turn("on my way")]))
    device = CapturingAdapter("imessage")
    app.dispatcher.register(device)
    assert app.web_server is not None
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app.web_server.app),
        base_url="http://web",
    )
    hub = app.hub.listen()  # coarse subscriber sees the outbound mirror tick
    try:
        await app.store.ensure_session("+15551234567", "imessage")
        resp = await client.post("/login", data={"password": "hunter2"})
        client.cookies.update(resp.cookies)
        resp = await client.post(
            "/send", json={"thread": "+15551234567", "text": "you around?"}
        )
        assert resp.status_code == 202
        tick = await asyncio.wait_for(hub.get(), timeout=5)
    finally:
        await client.aclose()
        await shutdown(app, streams)
    # The reply exited the thread's real origin adapter, keyed on its real key.
    assert device.sent == [("+15551234567", "on my way")]
    # …and mirrored to the hub as the coarse tick the cockpit watches.
    assert tick == {
        "type": "tick",
        "thread": "+15551234567",
        "channel": "imessage",
        "preview": "on my way",
    }


async def test_scheduled_command_gets_the_owner_send_guard(
    tmp_path: Path, sock_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The shell tool's echo-loop seatbelt must also cover cron's unattended
    # runner — an approved schedule is otherwise a way around it, with nobody
    # present to notice the loop start.
    config = make_config(tmp_path, sock_path, imessage_owner_handles=("+15551234567",))
    app = await build_app(config, provider=FakeProvider([]))
    marker = tmp_path / "sent.txt"
    # Created before start(): the loop sleeps its full poll when it boots empty.
    await app.cron_service.create(
        description="page the owner",
        spec="@every 0.05",
        wake_channel="cli",
        wake_thread="cli:home",
        command=f"echo sent > {marker}; imsg send --to +15551234567 hi",
    )
    with caplog.at_level(logging.INFO, logger="chief.cron.service"):
        await app.start()
        streams = await asyncio.open_unix_connection(str(config.socket_path))
        try:
            for _ in range(200):
                if any("command exit=" in r.getMessage() for r in caplog.records):
                    break
                await asyncio.sleep(0.02)
        finally:
            await shutdown(app, streams)
    fired = [r.getMessage() for r in caplog.records if "command exit=" in r.message]
    assert fired, "the command schedule never fired"
    # Refused by the guard before reaching the shell — so `echo` never ran.
    assert f"exit={GUARD_REFUSED_EXIT_CODE}" in fired[0]
    assert not marker.exists()


async def test_stop_completes_while_a_web_events_stream_is_open(
    tmp_path: Path, sock_path: Path
) -> None:
    # Regression: an open web UI tab holds a /events SSE stream that only ends
    # when the hub closes. stop() used to await the web server's graceful
    # shutdown (which waits for every open connection) BEFORE closing the hub,
    # so any restart with a tab open hung forever holding the instance lock.
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        free_port = probe.getsockname()[1]
    config = make_config(
        tmp_path, sock_path, web_password="hunter2", web_port=free_port
    )
    app, streams = await boot(config, FakeProvider([]))
    base = f"http://127.0.0.1:{free_port}"
    async with httpx.AsyncClient(base_url=base, timeout=10) as client:
        for _ in range(100):  # start() only schedules uvicorn; wait for bind
            with contextlib.suppress(httpx.ConnectError):
                resp = await client.post("/login", data={"password": "hunter2"})
                break
            await asyncio.sleep(0.05)
        client.cookies.update(resp.cookies)
        opened = asyncio.Event()

        async def hold_events_open() -> None:
            async with client.stream("GET", "/events") as events:
                assert events.status_code == 200
                opened.set()
                async for _ in events.aiter_bytes():
                    pass

        reader = asyncio.create_task(hold_events_open())
        await asyncio.wait_for(opened.wait(), timeout=5)
        # Backstop for any other long-lived connection: graceful shutdown of
        # the web server is bounded, never "wait for every client forever".
        assert app.web_server is not None
        assert app.web_server.graceful_shutdown_seconds is not None
        streams[1].close()
        # Well under the backstop: the stream must END (hub closed first),
        # not merely be abandoned when the graceful-shutdown timeout fires.
        await asyncio.wait_for(app.stop(), timeout=3)
        reader.cancel()
        with contextlib.suppress(asyncio.CancelledError, httpx.HTTPError):
            await reader

"""Web UI: auth, chat send, SSE frames, monitor list."""

import asyncio
import json
from pathlib import Path

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine
from starlette.applications import Starlette

from chief.adapters.base import Message, Requeue
from chief.agent.manager import SessionManager
from chief.approvals import Approval, ApprovalBroker
from chief.bus import EventBus
from chief.classifiers import Classifier, ClassifierRegistry
from chief.hub import ObserverHub
from chief.mcpclient.oauth import OAuthBroker
from chief.monitors.service import MonitorService
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.policy import COARSE, DEFAULT_CHANNEL_DEFAULTS, RICH
from chief.tools import ToolRegistry
from chief.web.adapter import WebAdapter
from chief.web.app import build_web_app
from chief.web.auth import Auth
from chief.web.script_send import PENDING_SCRIPT
from chief.web.styles import STYLES
from chief.web.view import render_transcript
from tests.agent.test_loop import echo_registry
from tests.agent.test_session import noop_delta
from tests.fakes import FakeProvider, text_turn, tool_turn
from tests.node_js import needs_node, run_js

HANDLED: list[Message] = []
# Messages offered mid-turn; INJECT_TAKES decides whether the "turn" takes them.
INJECTED: list[Message] = []
INJECT_TAKES = [True]


async def handle(message: Message) -> None:
    HANDLED.append(message)


def inject(message: Message, requeue: Requeue) -> bool:
    INJECTED.append(message)
    return INJECT_TAKES[0]


async def _no_wake(message: Message) -> None:
    raise AssertionError("unexpected wake")


def _palette() -> list[str]:
    return ["/help", "/model", "/monitors"]


WebParts = tuple[
    httpx.AsyncClient,
    WebAdapter,
    MonitorService,
    MessageStore,
    SessionManager,
    ObserverHub,
    ApprovalBroker,
]


def build_app(
    engine: AsyncEngine, oauth: OAuthBroker | None = None
) -> tuple[Starlette, WebParts]:
    """Build the web app over real core services, plus a client for it."""
    hub = ObserverHub()
    adapter = WebAdapter(hub)
    factory = make_session_factory(engine)
    monitors = MonitorService(
        factory,
        EventBus(),
        _no_wake,
        Classifier(FakeProvider([]), ClassifierRegistry(Path("classifiers")), "m"),
    )
    store = MessageStore(factory)
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=lambda thread, channel: ToolRegistry(),
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
    )
    approvals = ApprovalBroker()
    app = build_web_app(
        Auth("hunter2"),
        adapter,
        hub,
        handle,
        inject,
        monitors,
        store,
        _palette,
        manager,
        approvals,
        DEFAULT_CHANNEL_DEFAULTS,
        ("+15550009999",),
        oauth,
    )
    client = httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://web"
    )
    return app, (client, adapter, monitors, store, manager, hub, approvals)


@pytest.fixture
def web(engine: AsyncEngine) -> WebParts:
    HANDLED.clear()
    INJECTED.clear()
    INJECT_TAKES[0] = True
    return build_app(engine)[1]


async def login(client: httpx.AsyncClient) -> None:
    response = await client.post("/login", data={"password": "hunter2"})
    assert response.status_code == 303
    client.cookies.update(response.cookies)


async def test_unauthed_root_shows_login(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/")
    assert "owner password" in response.text


async def test_wrong_password_is_rejected(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/login", data={"password": "nope"})
    assert response.status_code == 401
    assert "wrong password" in response.text


async def test_login_then_chat_page(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.get("/")
    assert "message chief" in response.text


async def test_send_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/send", json={"thread": "main", "text": "hi"})
    assert response.status_code == 401
    assert HANDLED == []


async def test_send_dispatches_an_owner_message(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "hi"})
    assert response.status_code == 202
    await asyncio.sleep(0)  # let the dispatched task run
    assert len(HANDLED) == 1
    message = HANDLED[0]
    assert message.channel == "web"
    assert message.sender == "owner"
    assert message.thread_key == "web:main"
    assert message.text == "hi"


async def test_plain_send_queues_and_never_injects(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "hi"})
    assert response.text == "queued"
    await asyncio.sleep(0)
    assert INJECTED == []
    assert [m.text for m in HANDLED] == ["hi"]


async def test_interrupt_send_offers_the_message_to_the_running_turn(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "stop", "interrupt": True}
    )
    assert response.status_code == 202
    assert response.text == "injected"
    await asyncio.sleep(0)
    assert [m.text for m in INJECTED] == ["stop"]
    assert HANDLED == []  # the running turn took it — no second turn


async def test_interrupt_send_on_an_idle_thread_runs_a_normal_turn(
    web: WebParts,
) -> None:
    INJECT_TAKES[0] = False
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "hi", "interrupt": True}
    )
    assert response.text == "queued"
    await asyncio.sleep(0)
    assert [m.text for m in HANDLED] == ["hi"]


async def test_send_while_a_card_is_pending_answers_it(web: WebParts) -> None:
    """The reply says so, so the client can drop its pending bubble — that
    message will never start a turn or stream an inbound frame."""
    client, _, _, _, _, _, approvals = web
    card = asyncio.create_task(approvals.ask("web:main", "ok?", _noop_send))
    await asyncio.sleep(0)
    await login(client)
    response = await client.post("/send", json={"thread": "web:main", "text": "yes"})
    assert response.text == "answered"
    assert await card is Approval.ONCE
    assert HANDLED == []


async def test_slash_command_send_says_command_and_never_injects(
    web: WebParts,
) -> None:
    client, *_ = web
    await login(client)
    response = await client.post(
        "/send", json={"thread": "web:main", "text": "/model", "interrupt": True}
    )
    assert response.text == "command"
    await asyncio.sleep(0)
    assert INJECTED == []
    assert [m.text for m in HANDLED] == ["/model"]


async def test_send_omitted_thread_defaults_to_web_main(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/send", json={"text": "hi"})
    assert response.status_code == 202
    await asyncio.sleep(0)
    assert HANDLED[0].channel == "web"
    assert HANDLED[0].thread_key == "web:main"


async def test_send_routes_to_the_threads_real_channel(web: WebParts) -> None:
    """A non-web thread keeps its real key and its origin channel (resolved from
    the store), so the turn's reply exits on that channel — not a web buffer."""
    client, _adapter, _monitors, store, _, _, _ = web
    await store.ensure_session("+15551234567", "imessage")
    await login(client)
    response = await client.post(
        "/send", json={"thread": "+15551234567", "text": "on my way"}
    )
    assert response.status_code == 202
    await asyncio.sleep(0)
    message = HANDLED[0]
    assert message.channel == "imessage"
    assert message.thread_key == "+15551234567"  # no web: prefix
    assert message.sender == "owner"


async def test_send_refuses_a_group_thread(web: WebParts) -> None:
    """Groups have no core send path (imsg only); the cockpit keeps them view-
    only, and the route refuses a send rather than run an undeliverable turn."""
    client, _adapter, _monitors, store, _, _, _ = web
    group = "3f2a1b0c9d8e7f6a5b4c3d2e1f0a9b8c"
    await store.ensure_session(group, "imessage")
    await login(client)
    response = await client.post("/send", json={"thread": group, "text": "hey all"})
    assert response.status_code == 400
    await asyncio.sleep(0)
    assert HANDLED == []


async def test_sessions_marks_only_a_non_owner_audience_guarded(
    web: WebParts,
) -> None:
    """send_guard is True only for a deliverable non-owner thread (external 1:1
    iMessage). The owner self-DM, a cli thread, and web buffers are owner-only."""
    client, _adapter, _monitors, store, _, _, _ = web
    await store.ensure_session("+15551234567", "imessage")  # external peer
    await store.ensure_session("+15550009999", "imessage")  # owner self-DM
    await store.ensure_session("cli:t", "cli")
    await store.ensure_session("web:main", "web")
    await login(client)
    rows = (await client.get("/sessions")).json()
    guard = {r["thread"]: r["send_guard"] for r in rows}
    assert guard == {
        "+15551234567": True,
        "+15550009999": False,
        "cli:t": False,
        "web:main": False,
    }


async def test_adapter_broadcasts_frames_to_listeners() -> None:
    """A web-origin turn streams its delta/final to the browser via the hub —
    to the client watching that thread, not every connected one."""
    hub = ObserverHub()
    adapter = WebAdapter(hub)
    queue = hub.listen("web:main")
    await adapter.send_delta("web:main", "he")
    await adapter.send("web:main", "hello")
    delta = queue.get_nowait()
    final = queue.get_nowait()
    assert delta == {"type": "delta", "thread": "web:main", "text": "he"}
    assert final == {"type": "final", "thread": "web:main", "text": "hello"}
    hub.drop(queue)
    await adapter.send("web:main", "gone")
    assert queue.empty()


async def test_hub_tick_broadcasts_to_listeners() -> None:
    """A coarse tick reaches every hub listener (the non-web observation path)."""
    hub = ObserverHub()
    queue = hub.listen()
    hub.tick("cli:t", "cli", "hey")
    assert queue.get_nowait() == {
        "type": "tick",
        "thread": "cli:t",
        "channel": "cli",
        "preview": "hey",
    }


async def test_events_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/events")
    assert response.status_code == 401


async def test_events_streams_a_tick_to_a_connected_client(web: WebParts) -> None:
    """The central mechanism end to end: an authed browser holding GET /events
    receives a hub tick as a real SSE `data:` frame — the leg the socket-side
    acceptance test can't exercise. (ASGITransport buffers the body, so the
    feeder closes the stream after the tick to let the response complete.)"""
    client, _, _, _, _, hub, _ = web
    await login(client)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.tick("cli:home", "cli", "hi back")
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames == [
        {"type": "tick", "thread": "cli:home", "channel": "cli", "preview": "hi back"},
    ]


async def test_events_thread_param_subscribes_to_that_thread(
    web: WebParts,
) -> None:
    """The client-facing join: GET /events?thread= must feed the param straight
    into hub.listen(thread) so a rich to_watchers frame for that thread reaches
    this client. A param-name mismatch between the JS and the route would leave
    the listener on the coarse (None) subscription — the rich frame would never
    arrive and this assertion would fail (not hang: the hub close ends it)."""
    client, _, _, _, _, hub, _ = web
    await login(client)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.to_watchers(
            "cli:home", {"type": "final", "thread": "cli:home", "text": "done"}
        )
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events?thread=cli:home") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames == [
        {"type": "final", "thread": "cli:home", "text": "done"},
    ]


async def _noop_send(_: str) -> None:
    return None


async def test_approve_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/approve", json={"thread": "cli:t", "answer": "yes"})
    assert response.status_code == 401


async def test_approve_resolves_the_broker_like_an_origin_channel_answer(
    web: WebParts,
) -> None:
    """Answering from the dashboard unblocks the same pending card an
    origin-channel typed reply would — the identical broker, the identical
    Approval verdict (#267 AC1/AC2's central mechanism)."""
    client, _, _, _, _, _, approvals = web
    await login(client)

    card = asyncio.create_task(
        approvals.ask("cli:t", "approve rm_rf? yes/no", _noop_send)
    )
    await asyncio.sleep(0.01)
    response = await client.post("/approve", json={"thread": "cli:t", "answer": "yes"})
    assert response.status_code == 200
    assert await card is Approval.ONCE


async def test_approve_racing_answers_only_one_resolves(web: WebParts) -> None:
    """Two answers race for the same card; exactly one resolves — the other is
    a no-op, never a second resolution (#267 AC3)."""
    client, _, _, _, _, _, approvals = web
    await login(client)

    card = asyncio.create_task(approvals.ask("cli:t", "ok?", _noop_send))
    await asyncio.sleep(0.01)
    first = await client.post("/approve", json={"thread": "cli:t", "answer": "yes"})
    second = await client.post("/approve", json={"thread": "cli:t", "answer": "no"})
    assert first.status_code == 200
    assert second.status_code == 409
    assert await card is Approval.ONCE  # the winning (first) answer stands


async def test_approve_with_no_pending_card_is_a_409(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    response = await client.post("/approve", json={"thread": "cli:t", "answer": "yes"})
    assert response.status_code == 409


async def test_events_replays_a_pending_card_to_a_late_joiner(
    web: WebParts,
) -> None:
    """A blocked, watched thread shows the pending card instead of stalling
    silently — even for a client that connects after the card was raised
    (#267 AC4)."""
    client, _, _, _, _, hub, approvals = web
    await login(client)
    card = asyncio.create_task(approvals.ask("cli:home", "approve rm_rf?", _noop_send))
    await asyncio.sleep(0.01)

    async def feed() -> None:
        while not hub._watchers:  # wait until the route registers its listener
            await asyncio.sleep(0)
        hub.close()

    feeder = asyncio.create_task(feed())
    try:
        async with client.stream("GET", "/events?thread=cli:home") as response:
            assert response.status_code == 200
            frames = [
                json.loads(line.removeprefix("data: "))
                async for line in response.aiter_lines()
                if line.startswith("data: ")
            ]
    finally:
        await feeder
    assert frames == [
        {"type": "approval", "thread": "cli:home", "question": "approve rm_rf?"},
    ]
    approvals.resolve("cli:home", "no")
    assert await card is Approval.DENY


async def test_monitor_list_route(web: WebParts) -> None:
    client, _, monitors, _store, _, _, _ = web
    await login(client)
    assert (await client.get("/monitors")).text == "none"
    await monitors.create(
        description="urgent watcher",
        watch_channel="cli",
        wake_channel="cli",
        wake_thread="cli:t",
        predicate={"kind": "code", "field": "text", "pattern": "x"},
    )
    assert "urgent watcher" in (await client.get("/monitors")).text


async def test_sessions_requires_auth(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/sessions")).status_code == 401


async def test_sessions_lists_threads_with_metadata(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append("web:main", [{"role": "user", "content": "hi"}])
    await store.ensure_session("imessage:+1", "imessage")

    data = (await client.get("/sessions")).json()
    by_thread = {s["thread"]: s for s in data}
    assert by_thread["web:main"]["channel"] == "web"
    assert by_thread["web:main"]["count"] == 1
    assert by_thread["imessage:+1"]["channel"] == "imessage"


async def test_history_renders_owner_and_chief_rows(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {"role": "system", "content": "prompt"},
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "hello"},
                    {"type": "tool_use", "id": "1", "name": "x", "input": {}},
                ],
            },
        ],
    )
    rows = (await client.get("/history?thread=web:main")).json()
    assert rows == [
        {"role": "owner", "text": "hi"},
        {"role": "chief", "text": "hello"},
    ]


async def test_history_without_thread_is_empty(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert (await client.get("/history")).json() == []


def test_history_shows_stored_reasoning_as_a_thinking_row_before_its_step() -> None:
    rows = render_transcript(
        [
            {"role": "user", "content": "hi"},
            {
                "role": "assistant",
                "content": None,
                "reasoning": "check disk",
                "tool_calls": [{"id": "c1", "function": {"name": "bash"}}],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "ok"},
            {"role": "assistant", "content": "fine", "reasoning": "  "},
        ]
    )
    assert rows == [
        {"role": "owner", "text": "hi"},
        {"role": "thinking", "text": "check disk"},
        {"role": "tool", "call_id": "c1", "name": "bash"},
        {"role": "chief", "text": "fine"},  # blank reasoning shows nothing
    ]


async def test_history_includes_collapsed_tool_rows(web: WebParts) -> None:
    """A tool call shows as a name + call-id row, interleaved in order — no
    args or result in the list payload (#261)."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {"role": "user", "content": "read that file"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "x" * 5_000_000},
            {"role": "assistant", "content": "done"},
        ],
    )
    response = await client.get("/history?thread=web:main")
    assert len(response.content) < 10_000  # the huge tool result never leaks in
    assert response.json() == [
        {"role": "owner", "text": "read that file"},
        {"role": "tool", "call_id": "c1", "name": "read_file"},
        {"role": "chief", "text": "done"},
    ]


async def test_history_tool_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.status_code == 401


async def test_history_tool_returns_args_and_result(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {
                            "name": "read_file",
                            "arguments": '{"path": "/tmp/x"}',
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        ],
    )
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.json() == {
        "status": "ok",
        "name": "read_file",
        "args": {"path": "/tmp/x"},
        "result": "file contents",
    }


async def stamped_turn(store: MessageStore) -> None:
    """One real session turn on ``web:main`` — the owner's text, a tool call and
    its result, a reply — over the store the web app reads. Run it under
    ``@pytest.mark.timestamps`` so the messages carry real arrival stamps."""
    manager = SessionManager(
        provider=FakeProvider(
            [tool_turn("echo", {"text": "hi"}, "c1"), text_turn("deployed")]
        ),
        tools_factory=lambda thread, channel: echo_registry(),
        store=store,
        default_model="m",
        system_prompt="s",
        max_concurrent=1,
        soul_reader=lambda: "",
    )
    session = await manager.get_or_create("web:main", "web")
    await session.run_turn("deploy it", noop_delta)


@pytest.mark.timestamps
async def test_history_after_a_stamped_turn_shows_what_was_said(
    web: WebParts,
) -> None:
    """The stamp belongs to the model: history shows the owner's own words, and
    a tool call's full view is the same raw result its live preview showed."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await stamped_turn(store)

    rows = (await client.get("/history?thread=web:main")).json()
    assert [r for r in rows if r["role"] in ("owner", "chief")] == [
        {"role": "owner", "text": "deploy it"},
        {"role": "chief", "text": "deployed"},
    ]
    loaded = (await client.get("/history/tool?thread=web:main&call_id=c1")).json()
    assert loaded["result"] == "echo: hi"


@pytest.mark.timestamps
@needs_node
async def test_a_stamped_turn_still_settles_the_pending_copy_the_cockpit_holds(
    web: WebParts,
) -> None:
    """The cockpit shows a sent message as pending until history has an owner
    row with the *same text* (``reconcilePending``). A stamp inside the stored
    text left a stale pending copy behind after a buffer switch or reconnect,
    so the owner resent."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await stamped_turn(store)
    rows = (await client.get("/history?thread=web:main")).json()

    left = run_js(
        PENDING_SCRIPT
        + """
const owners = JSON.parse(require("fs").readFileSync(0, "utf8"));
const list = [{text: "deploy it", mode: "queued", seen: 0}];
reconcilePending(list, owners);
process.stdout.write(JSON.stringify(list));
""",
        stdin=json.dumps([r["text"] for r in rows if r["role"] == "owner"]),
    )

    assert left == []


async def test_history_ignores_a_coarse_stream_policy(web: WebParts) -> None:
    """AC5: a thread whose row carries an off/coarse policy still returns its
    tool rows from /history and a loadable result from /history/tool — the live
    stream policy never gates the persisted transcript."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.set_stream_policy(
        "web:main", {"deltas": False, "tools": False, "results": "off"}
    )
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": "{}"},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": "file contents"},
        ],
    )
    rows = (await client.get("/history?thread=web:main")).json()
    assert {"role": "tool", "call_id": "c1", "name": "read_file"} in rows
    loaded = (await client.get("/history/tool?thread=web:main&call_id=c1")).json()
    assert loaded["result"] == "file contents"


async def test_history_tool_pending_when_result_not_yet_committed(
    web: WebParts,
) -> None:
    """The call landed but its result hasn't — a real mid-turn snapshot, not
    a fake status (#261's central mechanism: real stored wire messages)."""
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.append(
        "web:main",
        [
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "shell", "arguments": "{}"},
                    }
                ],
            }
        ],
    )
    response = await client.get("/history/tool?thread=web:main&call_id=c1")
    assert response.json() == {"status": "pending"}


async def test_history_tool_pending_while_call_id_unwritten_and_thread_busy(
    web: WebParts,
) -> None:
    """The call id isn't in the store at all yet — the turn hasn't produced
    it — but the thread is mid-turn, so this is pending, not an error."""
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    session = await manager.get_or_create("web:main", "web")
    async with session.lock:  # a turn holds this for its whole duration
        response = await client.get(
            "/history/tool?thread=web:main&call_id=never-committed"
        )
    assert response.json() == {"status": "pending"}


async def test_history_tool_compacted_when_call_id_is_gone(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    response = await client.get("/history/tool?thread=web:main&call_id=gone")
    assert response.json() == {"status": "compacted"}


async def test_commands_route_returns_palette(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert (await client.get("/commands")).json() == ["/help", "/model", "/monitors"]


async def test_delete_requires_auth(web: WebParts) -> None:
    client, *_ = web
    response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 401


async def test_delete_removes_a_scratch_buffer(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:scratch", "web")
    await store.append("web:scratch", [{"role": "user", "content": "hi"}])

    response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 200

    threads = {s["thread"] for s in await store.list_sessions()}
    assert "web:scratch" not in threads


async def test_delete_refuses_a_busy_buffer_with_409(web: WebParts) -> None:
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:scratch", "web")
    await store.append("web:scratch", [{"role": "user", "content": "hi"}])
    session = await manager.get_or_create("web:scratch", "web")
    async with session.lock:  # a turn holds this for its whole duration
        response = await client.post("/delete", json={"thread": "web:scratch"})
    assert response.status_code == 409
    threads = {s["thread"] for s in await store.list_sessions()}
    assert "web:scratch" in threads


async def test_delete_refuses_primary_and_non_web_threads(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await store.ensure_session("imessage:+1", "imessage")

    primary = await client.post("/delete", json={"thread": "web:main"})
    assert primary.status_code == 400
    assert (
        await client.post("/delete", json={"thread": "imessage:+1"})
    ).status_code == 400

    threads = {s["thread"] for s in await store.list_sessions()}
    assert {"web:main", "imessage:+1"} <= threads


async def test_policy_requires_auth(web: WebParts) -> None:
    client, *_ = web
    assert (await client.get("/policy?thread=web:main")).status_code == 401
    assert (await client.post("/policy", json={"thread": "x"})).status_code == 401


async def test_policy_resolves_the_channel_default_absent_an_override(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["channel"] == "web"
    assert data["override"] is None
    assert data["default"] == RICH.to_dict()
    assert data["resolved"] == RICH.to_dict()


async def test_policy_post_sets_an_override_that_get_reflects(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    response = await client.post(
        "/policy", json={"thread": "web:main", "policy": COARSE.to_dict()}
    )
    assert response.status_code == 200

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["override"] == COARSE.to_dict()
    assert data["resolved"] == COARSE.to_dict()
    assert data["default"] == RICH.to_dict()  # provenance: default unchanged


async def test_policy_post_null_clears_the_override_back_to_default(
    web: WebParts,
) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web", stream_policy=COARSE.to_dict())

    response = await client.post("/policy", json={"thread": "web:main", "policy": None})
    assert response.status_code == 200

    data = (await client.get("/policy?thread=web:main")).json()
    assert data["override"] is None
    assert data["resolved"] == RICH.to_dict()


async def test_policy_post_rejects_an_unknown_results_mode(web: WebParts) -> None:
    client, _, _, store, _, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")

    response = await client.post(
        "/policy",
        json={"thread": "web:main", "policy": {"results": "nope"}},
    )
    assert response.status_code == 400
    assert await store.stream_policy("web:main") is None  # untouched


async def test_policy_override_survives_a_fresh_manager_lookup(
    web: WebParts,
) -> None:
    """AC2: the manager the dispatcher reads per-turn sees the same value —
    the write is the one and only override row, no cache to go stale."""
    client, _, _, store, manager, _, _ = web
    await login(client)
    await store.ensure_session("web:main", "web")
    await client.post(
        "/policy", json={"thread": "web:main", "policy": COARSE.to_dict()}
    )
    assert await manager.stream_policy("web:main") == COARSE.to_dict()


async def test_policy_panel_and_route_wired_into_the_page(web: WebParts) -> None:
    client, *_ = web
    await login(client)
    assert 'id="policy"' in (await client.get("/")).text
    js = (await client.get("/app.js")).text
    assert "/policy" in js and "loadPolicy" in js and "savePolicy" in js


def test_sidebar_cannot_be_stretched_by_a_long_snippet() -> None:
    # A flex item defaults to min-width:auto, so one long nowrap snippet (a
    # tool call's args) widened the sidebar to thousands of px instead of
    # ellipsizing. min-width:0 pins it to its flex-basis.
    rule = STYLES.split("#buffers{", 1)[1].split("}", 1)[0]
    assert "min-width:0" in rule.replace(" ", "")


async def test_assets_are_served(web: WebParts) -> None:
    client, *_ = web
    css = await client.get("/app.css")
    assert css.headers["content-type"].startswith("text/css")
    assert "--orange" in css.text
    js = await client.get("/app.js")
    assert "javascript" in js.headers["content-type"]
    assert "EventSource" in js.text
    assert "/approve" in js.text
    assert "addApproval" in js.text

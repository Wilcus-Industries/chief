"""Fresh prompt schedules: the session is cleared before the wake."""

import asyncio

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.adapters.base import Message
from chief.cron.service import CronService
from chief.cron.tools import register_cron_tools
from chief.persistence.db import make_session_factory
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry


class WakeSink:
    def __init__(self) -> None:
        self.messages: list[Message] = []
        self.fired = asyncio.Event()

    async def __call__(self, message: Message) -> None:
        self.messages.append(message)
        self.fired.set()


async def test_fresh_schedule_clears_before_it_wakes(engine: AsyncEngine) -> None:
    order: list[str] = []
    wake = WakeSink()

    async def clear(thread_key: str) -> bool:
        order.append(f"clear:{thread_key}")
        return True

    async def waking(message: Message) -> None:
        order.append(f"wake:{message.thread_key}")
        await wake(message)

    service = CronService(
        make_session_factory(engine),
        waking,
        quiet=None,
        poll_seconds=0.02,
        clear_session=clear,
    )
    await service.create(
        description="brief",
        spec="@every 0.05",
        wake_channel="cli",
        wake_thread="briefs",
        prompt="do it",
        fresh=True,
    )
    service.start()
    try:
        await asyncio.wait_for(wake.fired.wait(), timeout=2)
    finally:
        await service.stop()
    assert order[:2] == ["clear:briefs", "wake:briefs"]


async def test_plain_schedule_never_clears(engine: AsyncEngine) -> None:
    cleared: list[str] = []
    wake = WakeSink()

    async def clear(thread_key: str) -> bool:
        cleared.append(thread_key)
        return True

    service = CronService(
        make_session_factory(engine),
        wake,
        quiet=None,
        poll_seconds=0.02,
        clear_session=clear,
    )
    await service.create(
        description="x",
        spec="@every 0.05",
        wake_channel="cli",
        wake_thread="t",
        prompt="p",
    )
    service.start()
    try:
        await asyncio.wait_for(wake.fired.wait(), timeout=2)
    finally:
        await service.stop()
    assert cleared == []


async def test_fresh_still_fires_when_the_clear_is_refused(
    engine: AsyncEngine,
) -> None:
    wake = WakeSink()

    async def busy(thread_key: str) -> bool:
        return False

    service = CronService(
        make_session_factory(engine),
        wake,
        quiet=None,
        poll_seconds=0.02,
        clear_session=busy,
    )
    await service.create(
        description="x",
        spec="@every 0.05",
        wake_channel="cli",
        wake_thread="t",
        prompt="p",
        fresh=True,
    )
    service.start()
    try:
        await asyncio.wait_for(wake.fired.wait(), timeout=2)
    finally:
        await service.stop()
    assert wake.messages


async def test_schedule_tool_fresh_rules(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    service = CronService(factory, WakeSink(), quiet=None, poll_seconds=0.02)
    await MessageStore(factory).ensure_session("briefs", "cli")
    registry = ToolRegistry()
    register_cron_tools(registry, service)
    ctx = ToolContext(thread_key="home", channel="cli")

    async def create(**args: object) -> str:
        return await registry.dispatch(
            ToolCall(id="1", name="schedule", arguments={"action": "create", **args}),
            context=ctx,
        )

    base = {"description": "d", "spec": "0 9 * * *", "prompt": "p"}
    # Fresh may not aim at the creating thread (implicitly or explicitly).
    assert (await create(**base, fresh=True)).startswith("error")
    assert (await create(**base, fresh=True, target_session="home")).startswith("error")
    out = await create(**base, fresh=True, target_session="briefs")
    assert "created" in out
    listing = await registry.dispatch(
        ToolCall(id="2", name="schedule", arguments={"action": "list"}),
        context=ctx,
    )
    assert "wakes briefs (fresh)" in listing


async def test_a_fresh_schedule_cannot_be_retargeted_at_the_caller(
    engine: AsyncEngine,
) -> None:
    factory = make_session_factory(engine)
    service = CronService(factory, WakeSink(), quiet=None, poll_seconds=0.02)
    store = MessageStore(factory)
    for thread in ("briefs", "other"):
        await store.ensure_session(thread, "cli")
    registry = ToolRegistry()
    register_cron_tools(registry, service)
    schedule_id = await service.create(
        description="d",
        spec="0 9 * * *",
        wake_channel="cli",
        wake_thread="briefs",
        prompt="p",
        fresh=True,
    )

    async def retarget(**args: object) -> str:
        return await registry.dispatch(
            ToolCall(
                id="1",
                name="schedule",
                arguments={"action": "retarget", "schedule_id": schedule_id, **args},
            ),
            context=ToolContext(thread_key="home", channel="cli"),
        )

    # Retargeting defaults to the caller: that would wipe "home" every fire.
    assert (await retarget()).startswith("error")
    assert (await retarget(target_session="home")).startswith("error")
    assert "now wakes other" in await retarget(target_session="other")


async def test_a_string_false_never_arms_a_fresh_schedule(engine: AsyncEngine) -> None:
    factory = make_session_factory(engine)
    service = CronService(factory, WakeSink(), quiet=None, poll_seconds=0.02)
    registry = ToolRegistry()
    register_cron_tools(registry, service)
    out = await registry.dispatch(
        ToolCall(
            id="1",
            name="schedule",
            arguments={
                "action": "create",
                "description": "d",
                "spec": "0 9 * * *",
                "prompt": "p",
                "fresh": "false",
            },
        ),
        context=ToolContext(thread_key="home", channel="cli"),
    )
    assert "created" in out
    assert not (await service.list_enabled())[0].fresh

"""The `session` native tool: the agent listing/creating/deleting its threads."""

from sqlalchemy.ext.asyncio import AsyncEngine

from chief.agent.manager import SessionManager, ToolsFactory
from chief.agent.session_tools import register_session_tools
from chief.persistence.store import MessageStore
from chief.provider.base import ToolCall
from chief.tools import ToolContext, ToolRegistry
from tests.fakes import FakeProvider


def make_registry(
    store: MessageStore,
    owner_handles: tuple[str, ...] = (),
    primary: tuple[str, str] | None = None,
    tools_factory: ToolsFactory = lambda thread, channel: ToolRegistry(),
) -> tuple[ToolRegistry, SessionManager]:
    manager = SessionManager(
        provider=FakeProvider([]),
        tools_factory=tools_factory,
        store=store,
        default_model="default-model",
        system_prompt="s",
        max_concurrent=4,
    )
    registry = ToolRegistry()
    register_session_tools(
        registry,
        manager,
        owner_handles=owner_handles,
        primary=primary,
        model_aliases=frozenset({"opus"}),
    )
    return registry, manager


def call(action: str, **args: object) -> ToolCall:
    return ToolCall(id="1", name="session", arguments={"action": action, **args})


CTX = ToolContext(thread_key="cli:self", channel="cli")


async def test_list_reports_known_threads(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("imessage:+1", "imessage")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("list"), context=CTX)
    assert "imessage:+1" in result
    assert "imessage" in result


async def test_list_tags_threads_that_reach_only_the_owner(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A session that must reach the owner (the forward-to-owner rule in the
    messaging skill) finds the owner's iMessage thread by this tag; a
    stranger's 1:1 on the same channel stays untagged."""
    await store.ensure_session("+15550001", "imessage")
    await store.ensure_session("+15559999", "imessage")
    await store.ensure_session("web:main", "web")
    registry, _ = make_registry(store, owner_handles=("+15550001",))
    lines = (await registry.dispatch(call("list"), context=CTX)).splitlines()
    by_thread = {line.split()[1]: line for line in lines}
    assert "(owner)" in by_thread["+15550001"]
    assert "(owner)" in by_thread["web:main"]
    assert "(owner)" not in by_thread["+15559999"]
    assert "primary" not in "".join(lines)


async def test_list_tags_the_primary_owner_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """With several owner threads (phone and email handles), exactly one —
    ``primary_target`` — is where a forward to the owner goes."""
    await store.ensure_session("+15550001", "imessage")
    await store.ensure_session("owner@example.com", "imessage")
    registry, _ = make_registry(
        store,
        owner_handles=("+15550001", "owner@example.com"),
        primary=("imessage", "+15550001"),
    )
    lines = (await registry.dispatch(call("list"), context=CTX)).splitlines()
    by_thread = {line.split()[1]: line for line in lines}
    assert "(owner, primary)" in by_thread["+15550001"]
    assert "primary" not in by_thread["owner@example.com"]
    assert "(owner)" in by_thread["owner@example.com"]


async def test_list_when_empty(engine: AsyncEngine, store: MessageStore) -> None:
    registry, _ = make_registry(store)
    assert await registry.dispatch(call("list"), context=CTX) == "no sessions"


async def test_create_registers_a_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", channel="cli"), context=CTX
    )
    assert "cli:new" in result
    assert await store.channel("cli:new") == "cli"


async def test_create_defaults_channel_to_context(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert await store.channel("cli:new") == "cli"


async def test_create_with_policy_persists_a_normalized_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """AC4: a `policy` arg on create stores the full normalized policy dict."""
    registry, _ = make_registry(store)
    await registry.dispatch(
        call(
            "create",
            thread_key="cli:new",
            policy={"deltas": True, "tools": True, "results": "inline"},
        ),
        context=CTX,
    )
    assert await store.stream_policy("cli:new") == {
        "deltas": True,
        "tools": True,
        "results": "inline",
        "send_guard": False,
    }


async def test_create_on_existing_thread_reports_unchanged(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Re-creating a known thread without a policy is honest about the no-op."""
    await store.ensure_session("cli:new", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("create", thread_key="cli:new"), context=CTX)
    assert "already exists" in result
    assert "registered" not in result


async def test_create_with_policy_on_existing_thread_updates_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A policy on an already-existing thread is applied, not silently dropped."""
    await store.ensure_session("cli:new", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call(
            "create",
            thread_key="cli:new",
            policy={"deltas": True, "tools": True, "results": "inline"},
        ),
        context=CTX,
    )
    assert "already exists" in result
    assert await store.stream_policy("cli:new") == {
        "deltas": True,
        "tools": True,
        "results": "inline",
        "send_guard": False,
    }


async def test_create_with_a_bad_policy_errors_and_creates_no_override(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", policy={"results": "nope"}),
        context=CTX,
    )
    assert result.startswith("error: invalid stream policy")
    assert await store.channel("cli:new") is None  # no row created


async def test_create_seeds_a_new_threads_model_and_effort(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A lead starts a manager thread already on its model and effort."""
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", model="opus", effort="high"),
        context=CTX,
    )
    assert "registered" in result
    assert await store.model_override("cli:new") == "opus"
    assert await store.effort_override("cli:new") == "high"


async def test_create_refuses_model_or_effort_on_an_existing_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Seed-only: an existing thread changes model via its own `switch_model`."""
    await store.ensure_session("cli:other", "cli")
    await store.ensure_session("cli:self", "cli")
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:other", "cli")
    for key in ("cli:other", "cli:self"):  # another thread, and your own
        for kwargs in ({"model": "opus"}, {"effort": "high"}):
            result = await registry.dispatch(
                call("create", thread_key=key, **kwargs), context=CTX
            )
            assert result.startswith("error:") and "switch_model" in result
    assert (session.model, session.effort) != ("opus", "high")
    assert await store.model_override("cli:other") is None


async def test_create_with_an_unknown_model_errors_and_writes_nothing(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Same check as `switch_model`, made before anything is written."""
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("create", thread_key="cli:new", model="sonnet", effort="high"),
        context=CTX,
    )
    assert result.startswith("error:")
    assert "opus" in result  # names the known models
    assert await store.channel("cli:new") is None  # no row created


async def test_create_seeds_nothing_when_the_row_appeared_after_the_check(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A row created between the existence check and create isn't re-modelled."""
    await store.ensure_session("cli:other", "cli")
    registry, manager = make_registry(store)

    async def no_row(thread_key: str) -> None:  # the check ran before the row
        return None

    manager.channel = no_row  # type: ignore[method-assign]
    result = await registry.dispatch(
        call("create", thread_key="cli:other", model="opus"), context=CTX
    )
    assert result.startswith("error:")
    assert await store.model_override("cli:other") is None


async def test_create_builds_a_new_threads_session_on_its_own_channel(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """Seeding from another channel must not gate the new thread there."""
    channels: list[str] = []

    def tools_factory(thread: str, channel: str) -> ToolRegistry:
        channels.append(channel)
        return ToolRegistry()

    registry, _ = make_registry(store, tools_factory=tools_factory)
    await registry.dispatch(
        call("create", thread_key="swarm:x", channel="web", model="opus"),
        context=CTX,
    )
    assert channels == ["web"]


async def test_delete_removes_a_thread(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:other", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(
        call("delete", thread_key="cli:other"), context=CTX
    )
    assert "cli:other" in result
    assert await store.channel("cli:other") is None


async def test_clear_wipes_transcript_keeps_row(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:other", "cli")
    await store.append("cli:other", [{"role": "user", "content": "hi"}])
    registry, _ = make_registry(store)
    await registry.dispatch(call("clear", thread_key="cli:other"), context=CTX)
    assert await store.load("cli:other") == []
    assert await store.channel("cli:other") == "cli"


async def test_delete_own_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:self", "cli")
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("delete", thread_key="cli:self"), context=CTX)
    assert result.startswith("error")
    assert await store.channel("cli:self") == "cli"


async def test_clear_own_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:self", "cli")
    await store.append("cli:self", [{"role": "user", "content": "hi"}])
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("clear", thread_key="cli:self"), context=CTX)
    assert result.startswith("error")
    assert await store.load("cli:self") == [{"role": "user", "content": "hi"}]


async def test_delete_busy_other_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:busy", "cli")
    await store.append("cli:busy", [{"role": "user", "content": "hi"}])
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:busy", "cli")
    async with session.lock:  # a turn holds this lock for its whole duration
        result = await registry.dispatch(
            call("delete", thread_key="cli:busy"), context=CTX
        )
    assert result.startswith("error")
    assert await store.channel("cli:busy") == "cli"
    assert await store.load("cli:busy") == [{"role": "user", "content": "hi"}]


async def test_clear_busy_other_thread_refused(
    engine: AsyncEngine, store: MessageStore
) -> None:
    await store.ensure_session("cli:busy", "cli")
    await store.append("cli:busy", [{"role": "user", "content": "hi"}])
    registry, manager = make_registry(store)
    session = await manager.get_or_create("cli:busy", "cli")
    async with session.lock:  # a turn holds this lock for its whole duration
        result = await registry.dispatch(
            call("clear", thread_key="cli:busy"), context=CTX
        )
    assert result.startswith("error")
    assert await store.load("cli:busy") == [{"role": "user", "content": "hi"}]


async def test_delete_requires_thread_key(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("delete"), context=CTX)
    assert result.startswith("error")


async def test_unknown_action_errors(engine: AsyncEngine, store: MessageStore) -> None:
    registry, _ = make_registry(store)
    result = await registry.dispatch(call("frobnicate"), context=CTX)
    assert result.startswith("error")


async def test_mcp_sets_this_threads_opt_in_globs_live_and_persisted(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert "mcp_big_*" in result
    assert manager.mcp_tools("cli:self") == ("mcp_big_*",)
    assert await store.mcp_tools("cli:self") == ["mcp_big_*"]


async def test_mcp_targets_another_thread_and_an_empty_list_clears_it(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, manager = make_registry(store)
    await store.ensure_session("cli:other", "cli")
    await registry.dispatch(
        call("mcp", thread_key="cli:other", mcp=["mcp_big_*"]), context=CTX
    )
    await registry.dispatch(call("mcp", thread_key="cli:other", mcp=[]), context=CTX)
    assert manager.mcp_tools("cli:other") == ()
    assert await store.mcp_tools("cli:other") is None


async def test_mcp_without_a_list_reports_the_threads_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    await store.ensure_session("cli:self", "cli")
    assert "none" in await registry.dispatch(call("mcp"), context=CTX)
    await registry.dispatch(call("mcp", mcp=["mcp_big_*"]), context=CTX)
    assert "mcp_big_*" in await registry.dispatch(call("mcp"), context=CTX)


async def test_mcp_refuses_an_unknown_thread_and_bad_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    registry, _ = make_registry(store)
    unknown = await registry.dispatch(
        call("mcp", thread_key="cli:nope", mcp=["x"]), context=CTX
    )
    assert unknown.startswith("error:")
    await store.ensure_session("cli:self", "cli")
    bad = await registry.dispatch(call("mcp", mcp=["ok", 3]), context=CTX)
    assert bad.startswith("error:")


async def test_mcp_refuses_a_bare_string_and_strips_padded_globs(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A string would iterate into one-char globs, `*` among them."""
    registry, manager = make_registry(store)
    await store.ensure_session("cli:self", "cli")
    bare = await registry.dispatch(call("mcp", mcp="mcp_big_*"), context=CTX)
    assert bare.startswith("error:")
    assert manager.mcp_tools("cli:self") == ()
    await registry.dispatch(call("mcp", mcp=[" mcp_big_* "]), context=CTX)
    assert manager.mcp_tools("cli:self") == ("mcp_big_*",)


async def test_mcp_flags_a_glob_matching_no_opt_in_tool(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """A short name (`search`, not `mcp_big_search`) is the likely mistake."""
    registry, manager = make_registry(store)
    manager.mcp_opt_in.add("mcp_big_search")
    await store.ensure_session("cli:self", "cli")
    result = await registry.dispatch(
        call("mcp", mcp=["mcp_big_*", "search"]), context=CTX
    )
    assert "matches no opt-in tool: search" in result
    assert "mcp_big_*" not in result.split("matches no")[1]


async def test_stored_globs_reload_into_a_fresh_manager(
    engine: AsyncEngine, store: MessageStore
) -> None:
    """They survive a restart: a new manager reads them off the row."""
    await store.ensure_session("cli:t", "cli")
    await store.set_mcp_tools("cli:t", ["mcp_big_*"])
    _, manager = make_registry(store)
    await manager.get_or_create("cli:t", "cli")
    assert manager.mcp_tools("cli:t") == ("mcp_big_*",)

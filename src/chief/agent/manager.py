"""Session manager: one Session per thread, N turns concurrent overall."""

import asyncio
from collections.abc import Callable
from typing import Any

from chief.agent.compaction import Compactor
from chief.agent.restart_gate import RestartGate
from chief.agent.session import Session
from chief.agent.timestamps import tool_message
from chief.agent.wipe import StoreWipe, wipe_thread
from chief.budget import Budget
from chief.hooks import HookRegistry
from chief.persistence.store import MessageStore
from chief.provider.base import Provider
from chief.tools import ToolDispatcher

# Builds the (possibly gated) tool dispatcher for one session's context.
ToolsFactory = Callable[[str, str], ToolDispatcher]


class SessionManager:
    """Creates, caches, and resumes per-thread sessions."""

    def __init__(
        self,
        *,
        provider: Provider,
        tools_factory: ToolsFactory,
        store: MessageStore,
        default_model: str,
        system_prompt: str,
        max_concurrent: int,
        budget: Budget | None = None,
        downgrade_model: str | None = None,
        compactor: Compactor | None = None,
        restart_gate: RestartGate | None = None,
        soul_reader: Callable[[], str] | None = None,
        hooks: HookRegistry | None = None,
        hooks_timeout_seconds: float = 10.0,
    ) -> None:
        """Wire the shared dependencies every session is built from.

        Args:
            provider: Model provider shared by all sessions.
            tools_factory: Builds a session's tool dispatcher from
                ``(thread_key, channel)``.
            store: Persisted transcripts.
            default_model: Model for threads with no override.
            system_prompt: System prompt for every session.
            max_concurrent: Cap on turns running at once across threads.
            budget: Spend budget, if any.
            downgrade_model: Cheaper model used when the budget runs low.
            compactor: Compacts long transcripts, if any.
            restart_gate: Gates self-edit restarts, if any.
            soul_reader: Returns the soul text for the prompt, if any.
            hooks: Hook registry run around turns, if any.
            hooks_timeout_seconds: Time limit for each hook.
        """
        self._provider = provider
        self._tools_factory = tools_factory
        self._store = store
        self._default_model = default_model
        self._system_prompt = system_prompt
        self._semaphore = asyncio.Semaphore(max_concurrent)
        self._budget = budget
        self._downgrade_model = downgrade_model
        self._compactor = compactor
        self._restart_gate = restart_gate
        self._soul_reader = soul_reader
        self._hooks = hooks
        self._hooks_timeout_seconds = hooks_timeout_seconds
        self._sessions: dict[str, Session] = {}
        self._mcp: dict[str, tuple[str, ...]] = {}
        # Names of ``opt_in`` MCP servers' tools; McpManager fills it.
        self.mcp_opt_in: set[str] = set()
        self._create_lock = asyncio.Lock()
        self._on_wipe: list[Callable[[str], None]] = []

    async def get_or_create(self, thread_key: str, channel: str) -> Session:
        """Return the live session for a thread, resuming history from disk."""
        if session := self._sessions.get(thread_key):
            return session
        async with self._create_lock:
            if session := self._sessions.get(thread_key):
                return session
            await self._store.ensure_session(thread_key, channel)
            history = await self._repair_interrupted(
                thread_key, await self._store.load(thread_key)
            )
            override = await self._store.model_override(thread_key)
            origin = await self._store.channel(thread_key)
            # Before tools_factory: its opt-in filter reads this live.
            globs = await self._store.mcp_tools(thread_key)
            self._mcp[thread_key] = tuple(globs or ())
            session = Session(
                thread_key=thread_key,
                provider=self._provider,
                tools=self._tools_factory(thread_key, channel),
                store=self._store,
                model=override or self._default_model,
                system_prompt=self._system_prompt,
                history=history,
                turn_semaphore=self._semaphore,
                budget=self._budget,
                downgrade_model=self._downgrade_model,
                compactor=self._compactor,
                restart_gate=self._restart_gate,
                origin_channel=origin,
                soul_reader=self._soul_reader,
                hooks=self._hooks,
                hooks_timeout_seconds=self._hooks_timeout_seconds,
                effort=await self._store.effort_override(thread_key),
            )
            self._sessions[thread_key] = session
            return session

    def peek(self, thread_key: str) -> Session | None:
        """Return the cached live session for a thread, never creating one.

        Lets a read-only caller (the web history-tool route) check ``.busy``
        without spinning up a session it isn't otherwise touching.

        Args:
            thread_key: Thread to look up.

        Returns:
            The session, or None when none is cached.
        """
        return self._sessions.get(thread_key)

    async def _repair_interrupted(
        self, thread_key: str, history: list[dict[str, Any]]
    ) -> list[dict[str, Any]]:
        """Fill an error result in for each tool call a crash left unanswered."""
        # Only runs at session creation, so it can't mistake a live in-flight
        # call for one `Session._live_append` left orphaned.
        # Find the last assistant tool_calls message by role, not tail position:
        # a parallel call can crash after only some results land, tailing on a
        # tool-role message.
        last_call = None
        for m in history:
            if m.get("role") == "assistant" and m.get("tool_calls"):
                last_call = m
        if last_call is None:
            return history
        calls = last_call.get("tool_calls") or []
        seen = {m.get("tool_call_id") for m in history if m.get("role") == "tool"}
        missing = [call for call in calls if call.get("id") not in seen]
        if not missing:
            return history
        repairs = [
            tool_message(
                call.get("id"),
                "error: interrupted before this tool call finished (process restarted)",
            )
            for call in missing
        ]
        await self._store.append(thread_key, repairs)
        return [*history, *repairs]

    async def create(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
    ) -> bool:
        """Register a thread without a live session (a monitor can wake it).

        Args:
            thread_key: Thread to register.
            channel: Channel the thread belongs to.
            stream_policy: Seeds the override at creation, or updates an
                existing thread's.

        Returns:
            True only when a new row was made.
        """
        created = await self._store.ensure_session(thread_key, channel, stream_policy)
        if not created and stream_policy is not None:
            await self._store.set_stream_policy(thread_key, stream_policy)
        return created

    async def stream_policy(self, thread_key: str) -> dict[str, Any] | None:
        """Return a thread's stored stream policy override, or None."""
        return await self._store.stream_policy(thread_key)

    async def channel(self, thread_key: str) -> str | None:
        """Return a thread's origin channel, or None for an unknown thread."""
        return await self._store.channel(thread_key)

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List every known thread (the agent's own `session` list tool)."""
        return await self._store.list_sessions()

    @property
    def default_model(self) -> str:
        """The model a thread runs on with no override — see ``set_model``."""
        return self._default_model

    async def set_model(self, thread_key: str, channel: str, model: str) -> None:
        """Override a thread's model on the live session and the persisted row.

        Args:
            thread_key: Thread to override.
            channel: Channel the thread belongs to.
            model: Model name to use from now on.
        """
        session = await self.get_or_create(thread_key, channel)
        session.model = model
        await self._store.set_model_override(thread_key, model)

    async def set_effort(
        self, thread_key: str, channel: str, effort: str | None
    ) -> None:
        """Set or clear a thread's reasoning effort, live and persisted.

        Args:
            thread_key: Thread to set it on.
            channel: Channel the thread belongs to.
            effort: The level its calls ask for from now on; None returns the
                thread to its model's default.
        """
        session = await self.get_or_create(thread_key, channel)
        session.effort = effort
        await self._store.set_effort_override(thread_key, effort)

    def mcp_tools(self, thread_key: str) -> tuple[str, ...]:
        """The globs over ``opt_in`` MCP tools a thread sees (none by default)."""
        return self._mcp.get(thread_key, ())

    async def set_mcp_tools(self, thread_key: str, globs: tuple[str, ...]) -> None:
        """Set a thread's opt-in MCP globs, live and persisted; () clears them."""
        self._mcp[thread_key] = globs
        await self._store.set_mcp_tools(thread_key, list(globs) or None)

    async def compact(self, thread_key: str) -> str:
        """Force-compact one thread now (``/compact`` and nightly autocompact).

        Args:
            thread_key: Thread to compact.

        Returns:
            The outcome message, or an error text for an unknown thread.
        """
        # Compact the live session so in-memory history folds too; a store-only
        # compaction is clobbered by the session's next commit.
        channel = await self._store.channel(thread_key)
        if channel is None:
            return f"no such thread: {thread_key}"
        session = await self.get_or_create(thread_key, channel)
        return await session.compact()

    def set_on_wipe(self, callback: Callable[[str], None]) -> None:
        """Add a callback run after each successful clear or delete.

        Late-bound because its users (the subagent pool, monitors) are built
        after the manager.

        Args:
            callback: Called with the wiped thread key.
        """
        self._on_wipe.append(callback)

    async def clear(self, thread_key: str) -> bool:
        """Wipe a thread's transcript, keeping its row.

        Args:
            thread_key: Thread to clear.

        Returns:
            False when refused mid-turn (see
            :func:`chief.agent.wipe.wipe_thread`), else True.
        """
        return await self._wipe(thread_key, self._store.clear)

    async def delete(self, thread_key: str) -> bool:
        """Delete a thread entirely.

        Args:
            thread_key: Thread to delete.

        Returns:
            False when refused mid-turn (see ``wipe_thread``), else True.
        """
        return await self._wipe(thread_key, self._store.delete_session)

    async def _wipe(self, thread_key: str, op: StoreWipe) -> bool:
        wiped = await wipe_thread(self._sessions, thread_key, op)
        if wiped:
            for callback in self._on_wipe:
                callback(thread_key)
        return wiped

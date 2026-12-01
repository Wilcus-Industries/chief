"""Per-thread session: serial turn queue over a persisted transcript.

styleguide: file-length — one cohesive Session class (turn queue, budget,
compaction, prompt assembly); splitting it would scatter one lifecycle.

The system prompt is injected at call time rather than stored, so prompt
edits apply to existing threads on the next turn. The budget is checked
before each turn and recorded after.
"""

import asyncio
import json
import logging
from collections.abc import Awaitable, Callable
from dataclasses import replace
from typing import Any

from chief.agent.compaction import Compactor, estimate_tokens
from chief.agent.inbox import Inbox, Injected, OnInterim
from chief.agent.loop import OnTool, OnToolResult, run_turn
from chief.agent.model_call import OnDelta
from chief.agent.prompt import read_soul
from chief.agent.restart_gate import NullGate, RestartGate, TurnTicket
from chief.agent.timestamps import user_message
from chief.agent.turn_budget import (
    BUDGET_STOP_TEXT,
    SpendStop,
    refuse_over_budget,
    settle_budget,
)
from chief.budget import Budget, BudgetState
from chief.hooks import (
    HookRegistry,
    TurnContext,
    assemble_system,
    run_post_turn,
    tool_screener,
)
from chief.hooks.context import TurnResult
from chief.persistence.store import MessageStore
from chief.provider.base import Provider, for_model
from chief.tools import ToolDispatcher

logger = logging.getLogger(__name__)

# iMessage renders plain text only: markdown shows up as literal asterisks,
# pound signs and backticks on the owner's phone.
IMESSAGE_STYLE_NOTE = (
    "Your reply is delivered as an iMessage text to the owner's phone. "
    "Write plain text only: no markdown (no **bold**, no # headings, no "
    "backticks or code fences, no tables, no [text](url) links). Keep it "
    "short and conversational; use plain sentences or simple line breaks. "
    "Emojis are fine."
)


class Session:
    """One conversation thread, whose turns run strictly one at a time."""

    def __init__(
        self,
        *,
        thread_key: str,
        provider: Provider,
        tools: ToolDispatcher,
        store: MessageStore,
        model: str,
        system_prompt: str,
        history: list[dict[str, Any]],
        turn_semaphore: asyncio.Semaphore,
        budget: Budget | None = None,
        downgrade_model: str | None = None,
        compactor: Compactor | None = None,
        restart_gate: RestartGate | None = None,
        origin_channel: str | None = None,
        soul_reader: Callable[[], str] | None = None,
        hooks: HookRegistry | None = None,
        hooks_timeout_seconds: float = 10.0,
        effort: str | None = None,
    ) -> None:
        """Build a session over an already-loaded history.

        Args:
            thread_key: Key of the thread this session serves.
            provider: Model provider.
            tools: Dispatcher that runs tool calls.
            store: Persisted transcripts.
            model: Model the thread runs on; settable later via ``model``.
            effort: The thread's ``/effort`` level, None for the model's
                default; settable later via ``effort``.
            system_prompt: Base system prompt, injected at call time.
            history: Loaded transcript; extended in place.
            turn_semaphore: Shared cap on turns running at once.
            budget: Spend budget, checked before each turn and recorded after.
            downgrade_model: Model used once the budget is exhausted; without
                it an exhausted budget refuses the turn.
            compactor: Compacts long transcripts, if any.
            restart_gate: Brackets turns for self-edit restarts.
            origin_channel: Channel the thread came from, noted in the prompt.
            soul_reader: Returns the soul text, read fresh each turn.
            hooks: Hook registry run around turns, if any.
            hooks_timeout_seconds: Time limit for each hook.
        """
        self.thread_key = thread_key
        self.model = model
        self.effort = effort
        self._provider = provider
        self._tools = tools
        self._store = store
        self._system_prompt = system_prompt
        self._messages = history
        self._lock = asyncio.Lock()
        self._semaphore = turn_semaphore
        self._budget = budget
        self._downgrade_model = downgrade_model
        self._compactor = compactor
        self._gate: RestartGate = restart_gate or NullGate()
        self._origin_channel = origin_channel
        self._read_soul = soul_reader or read_soul
        self._hooks = hooks
        self._hooks_timeout_seconds = hooks_timeout_seconds
        self._session_started = False
        # Tokens sent besides the transcript (system prompt, tool specs, hook
        # context). Seeded from static text, then calibrated after each turn
        # against the provider's exact reported prompt size.
        self._overhead = self._static_overhead()
        self._inbox = Inbox()

    @property
    def busy(self) -> bool:
        """Whether a turn is in flight (the lock is held for all of ``run_turn``)."""
        return self._lock.locked()

    @property
    def lock(self) -> asyncio.Lock:
        """The per-turn lock; a wipe holds it so no turn starts mid-write."""
        return self._lock

    def inject(self, item: Injected) -> bool:
        """Offer an owner message to the in-flight turn.

        It is seen at the turn's next tool boundary, or handed back via
        ``item.on_leftover``.

        Args:
            item: The message to offer.

        Returns:
            False when no turn is running, else True.
        """
        return self._inbox.offer(item)

    async def run_turn(
        self,
        user_text: str,
        on_delta: OnDelta,
        sender: str,
        on_tool: OnTool | None = None,
        on_tool_result: OnToolResult | None = None,
        on_compact: Callable[[], Awaitable[None]] | None = None,
        on_begin: Callable[[], Awaitable[None]] | None = None,
        on_interim: OnInterim | None = None,
        on_reasoning: OnDelta | None = None,
        ticket: TurnTicket | None = None,
        at: float | None = None,
        images: tuple[str, ...] = (),
    ) -> TurnResult:
        """Queue one user turn and run it once it holds the thread.

        Args:
            user_text: The user's message.
            on_delta: Receives streamed answer text.
            sender: Who is speaking (``"owner"``, ``"system"``, or a stranger
                id), carried to the context hooks so private-data hooks can
                gate on it, and stored on the message (``SENDER_KEY``). No
                default: the most trusted value must never be the implicit one.
            on_tool: Fires as each tool call starts.
            on_tool_result: Fires after each tool result lands.
            on_compact: Awaited once just before a compaction actually runs.
            on_begin: Fires once the turn holds the thread: the moment its user
                text becomes the conversation's next message, not when it was
                queued.
            on_interim: Delivers an answer an injected message overtook (see
                :func:`chief.agent.loop.run_turn`).
            on_reasoning: Streams the model's thinking, display only.
            ticket: The message's in-flight record; the caller owns and ends
                it, the session only marks it started once the text is stored.
            at: When the text arrived (epoch seconds; now by default). The
                message is stamped with it, however long the turn waited, and
                with when it was read too if the wait passed
                ``BACKLOG_SECONDS``.
            images: Photo paths the turn carries (``provider.images``).

        Returns:
            The turn's result, once the model finishes its reply.
        """
        # The per-thread lock is taken before the global semaphore so queued
        # turns on one busy thread can't starve every concurrency slot.
        async with self._lock:
            async with self._semaphore:
                # Held new turns wait here while a restart drains; active ones
                # are tracked so the restart waits for this turn to commit. The
                # restart itself fires at the outermost boundary (dispatcher /
                # imessage poll) once the reply — and the inbound cursor — are
                # durable too, never here where the reply is still un-sent.
                await self._gate.enter_turn()
                self._inbox.open()
                try:
                    if on_begin is not None:
                        await on_begin()
                    return await self._one_turn(
                        user_text,
                        on_delta,
                        sender,
                        on_tool,
                        on_tool_result,
                        on_compact,
                        on_interim,
                        on_reasoning,
                        ticket,
                        at,
                        images,
                    )
                finally:
                    try:
                        self._inbox.close()
                    finally:
                        self._gate.leave_turn()

    async def _one_turn(
        self,
        user_text: str,
        on_delta: OnDelta,
        sender: str,
        on_tool: OnTool | None = None,
        on_tool_result: OnToolResult | None = None,
        on_compact: Callable[[], Awaitable[None]] | None = None,
        on_interim: OnInterim | None = None,
        on_reasoning: OnDelta | None = None,
        ticket: TurnTicket | None = None,
        at: float | None = None,
        images: tuple[str, ...] = (),
    ) -> TurnResult:
        user = user_message(user_text, at, images, sender)
        model = self.model
        status = await self._budget.status() if self._budget else None
        if status is not None and status.state is BudgetState.EXHAUSTED:
            if self._downgrade_model is None:
                return await refuse_over_budget(self._commit, user, status)
            model = self._downgrade_model
        await self._maybe_compact(on_compact)
        system = await self._assemble_system(user_text, sender)
        # The user turn is persisted up front — before the model even starts —
        # so it's never lost to a mid-turn crash; the assistant/tool messages
        # the loop produces persist as they land (`_live_append`), not batched
        # at the end, so a thread viewed mid-turn shows real progress instead
        # of nothing (#261's pending tool-call state depends on this).
        await self._store.append(self.thread_key, [user])
        if ticket is not None:
            ticket.started()  # a cut-off turn is now woken, not replayed
        transcript = [
            {"role": "system", "content": system},
            *self._messages,
            user,
        ]
        baseline = len(transcript)
        spend = SpendStop(status)
        try:
            result = await run_turn(
                provider=self._provider,
                model=model,
                messages=transcript,
                tools=self._tools,
                on_delta=on_delta,
                post_tool=tool_screener(
                    self._hooks, self._hooks_timeout_seconds, logger
                ),
                on_commit=self._live_append,
                on_tool=on_tool,
                on_tool_result=on_tool_result,
                injections=self._inbox,
                on_interim=on_interim,
                on_reasoning=on_reasoning,
                stop=spend.stop,
                on_usage=spend.on_usage,
                effort=self.effort,
            )
        except BaseException:
            # A provider/network raise mid-turn must not orphan the turn: the
            # store already has the user message and whatever `_live_append`
            # committed (`transcript` is mutated in place by `run_turn`), so
            # in-memory history has to catch up to the same point before the
            # exception propagates — otherwise the next turn diverges from
            # what's on disk.
            self._messages.extend([user, *transcript[baseline:]])
            raise
        if spend.stop() and not result.text:
            result = replace(result, text=BUDGET_STOP_TEXT)
        new_messages = [user, *transcript[baseline:]]
        self._messages.extend(new_messages)
        if result.last_prompt_tokens:
            # That prompt carried everything but the reply it produced.
            sent = estimate_tokens(self._messages[:-1])
            self._overhead = max(0, result.last_prompt_tokens - sent)
        if self._hooks is not None:
            await run_post_turn(
                self._hooks.post_turn(),
                result,
                for_model(new_messages),
                self._hooks_timeout_seconds,
                logger,
            )
        result = await settle_budget(self._budget, self.thread_key, result, status)
        return await self._settle_sampling(result)

    async def _settle_sampling(self, result: TurnResult) -> TurnResult:
        """Drop a thread level the provider refused; tell the owner what changed."""
        if self.effort is not None and result.rejected_effort == self.effort:
            # Medium answered instead; keeping the level would cost every
            # later turn a refused call.
            self.effort = None
            await self._store.set_effort_override(self.thread_key, None)
        if not result.notes:
            return result
        notice = "\n".join(filter(None, (result.notice, *result.notes)))
        return replace(result, notice=notice)

    async def _assemble_system(self, user_text: str, sender: str) -> str:
        """Compose the system prompt fresh each turn, never persisting it."""
        first_turn = not self._session_started
        self._session_started = True
        # The context hooks see the transcript before this user turn, in the
        # form a model is sent it (each stamp folded into its content), so a
        # hook judges relevance against the conversation as the model sees it.
        turn = TurnContext(
            user_text=user_text,
            messages=for_model(self._messages),
            sender=sender,
            thread_key=self.thread_key,
            channel=self._origin_channel,
        )
        return await assemble_system(
            base=self._base_system(),
            soul_reader=self._read_soul,
            hooks=self._hooks,
            turn=turn,
            first_turn=first_turn,
            timeout=self._hooks_timeout_seconds,
            logger=logger,
        )

    def _base_system(self) -> str:
        """Add the thread's origin channel to the base prompt."""
        prompt = self._system_prompt
        if self._origin_channel:
            prompt = (
                f"{prompt}\n\nYou are talking with the owner over "
                f"the '{self._origin_channel}' channel."
            )
            if self._origin_channel == "imessage":
                prompt = f"{prompt}\n\n{IMESSAGE_STYLE_NOTE}"
        return prompt

    async def _maybe_compact(
        self, on_compact: Callable[[], Awaitable[None]] | None = None
    ) -> None:
        """Fold old history into a note once the transcript outgrows the window."""
        if self._compactor is None:
            return
        thread = (self.thread_key, self._origin_channel or "")
        compacted = await self._compactor.compact(
            self._messages,
            model=self.model,
            on_start=on_compact,
            overhead=self._overhead,
            thread=thread,
        )
        if compacted is not None:
            self._messages = compacted
            await self._store.replace(self.thread_key, compacted)

    def _static_overhead(self) -> int:
        """Estimate the tokens every call carries beyond the transcript."""
        # Chars/4 of the system prompt and tool specs. The soul and hook context
        # are learned from the first turn's reported size (reading the soul here
        # would consume a stateful reader).
        specs = json.dumps(
            [
                {"n": t.name, "d": t.description, "p": t.parameters}
                for t in self._tools.specs()
            ]
        )
        return (len(self._system_prompt) + len(specs)) // 4

    async def context(self) -> str:
        """Describe context usage in one line, for the ``/context`` command.

        Returns:
            The transcript estimate (chars/4) plus the system/tool overhead,
            calibrated to the provider's reported prompt size, against the
            compaction threshold.
        """
        if self._compactor is None:
            return "compaction is not configured"
        used, threshold, window = await self._compactor.usage(
            self._messages, self.model, self._overhead
        )
        pct = round(100 * used / threshold) if threshold else 0
        return (
            f"~{used // 1000}k / {threshold // 1000}k tokens before compaction "
            f"({pct}%), window {window // 1000}k, {len(self._messages)} messages, "
            f"model {self.model}"
        )

    async def compact(self) -> str:
        """Force a compaction now, bypassing the threshold.

        Serves the ``/compact`` command and nightly autocompact. Refuses
        mid-turn rather than block on the turn lock, so a caller never hangs
        behind a long reply.

        Returns:
            A message saying what happened or why nothing did.
        """
        if self._compactor is None:
            return "compaction is not configured"
        if self._lock.locked():
            return "thread is mid-turn — try again in a moment"
        async with self._lock:
            before = len(self._messages)
            compacted = await self._compactor.compact(
                self._messages, model=self.model, force=True
            )
            if compacted is None:
                return "nothing to compact"
            self._messages = compacted
            await self._store.replace(self.thread_key, compacted)
            return f"compacted {before} messages into {len(compacted)}"

    async def _commit(self, new_messages: list[dict[str, Any]]) -> None:
        self._messages.extend(new_messages)
        await self._store.append(self.thread_key, new_messages)

    async def _live_append(self, message: dict[str, Any]) -> None:
        """Persist one turn message the instant the loop produces it."""
        # ``self._messages`` is extended once, in ``_one_turn``, after the whole
        # turn finishes; this only writes the store early, so a concurrent
        # reader sees real progress mid-turn.
        await self._store.append(self.thread_key, [message])

"""The pre_tool seam: let a package decide a gray-zone tool call.

A ``pre_tool`` hook gets the :class:`ToolCall`, the session's
:class:`ToolContext`, and the :class:`Turn` so far, and answers one
:class:`Verdict` or None ("no opinion"). The gate consults the hooks only for
calls neither ``never``, ``CORE_APPROVED``, nor ``read_only`` already decided,
and *before* the approved list, so a hook can also send an "always"-approved
call back to a card (``chief.gate.GatedTools.dispatch``).

Verdicts combine strictest-first: any DENY wins, else any ASK, else any ALLOW.
A hook that raises, times out, or returns anything but a Verdict or None
counts as ASK — the gate fails toward the owner's card, never toward running
the call.

Any installed package may register one (owner decision, see SECURITY.md): a
package already runs in-process, so this grants no power it lacked.
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from dataclasses import dataclass
from enum import Enum
from typing import TYPE_CHECKING, Any

from chief.provider.base import ToolCall
from chief.tools import ToolContext

if TYPE_CHECKING:
    from chief.hooks.registry import HookRegistry


class Verdict(Enum):
    """A pre_tool hook's decision on one call."""

    ALLOW = "allow"
    DENY = "deny"
    ASK = "ask"


@dataclass(frozen=True)
class Turn:
    """The running turn's transcript, as a pre_tool hook sees it.

    Attributes:
        messages: The transcript so far, live (the loop appends to it).
        start: Index of the message that started this turn. Messages injected
            mid-turn come after it, so it is the only reliable turn boundary.
    """

    messages: list[dict[str, Any]]
    start: int


PreToolHook = Callable[[ToolCall, ToolContext, Turn], Awaitable[Verdict | None]]
PreToolEntry = tuple[str, PreToolHook]
# What the gate calls: the deciding ``(package, verdict)``, or None.
PreTool = Callable[[ToolCall, ToolContext], Awaitable[tuple[str, Verdict] | None]]

# The turn running in this task. ``run_turn`` sets it around each dispatch, so
# the gate (reached through the ``ToolDispatcher`` protocol, which carries no
# transcript) can hand it to hooks without widening that protocol for every
# dispatcher. Session and subagent turns each set their own.
CURRENT_TURN: ContextVar[Turn | None] = ContextVar("CURRENT_TURN", default=None)

_RANK = {Verdict.ALLOW: 0, Verdict.ASK: 1, Verdict.DENY: 2}


async def run_pre_tool(
    entries: list[PreToolEntry],
    call: ToolCall,
    context: ToolContext,
    turn: Turn,
    timeout: float,
    logger: logging.Logger,
) -> tuple[str, Verdict] | None:
    """Run the pre_tool hooks and combine their verdicts strictest-first.

    Args:
        entries: The ``(package, hook)`` pairs, in registry order.
        call: The call being gated.
        context: The calling session's thread, channel and subagent.
        turn: The turn so far.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The strictest ``(package, verdict)``; None when every hook abstained.
    """
    strictest: tuple[str, Verdict] | None = None
    for name, fn in entries:
        try:
            verdict = await asyncio.wait_for(fn(call, context, turn), timeout)
        except Exception:
            logger.error(
                "pre_tool hook %r failed; asking the owner", name, exc_info=True
            )
            verdict = Verdict.ASK
        if verdict is None:
            continue
        if not isinstance(verdict, Verdict):
            logger.error(
                "pre_tool hook %r returned %r; asking the owner", name, verdict
            )
            verdict = Verdict.ASK
        if strictest is None or _RANK[verdict] > _RANK[strictest[1]]:
            strictest = (name, verdict)
        if verdict is Verdict.DENY:
            break  # nothing outranks it
    return strictest


def tool_decider(
    hooks: "HookRegistry | None", timeout: float, logger: logging.Logger
) -> PreTool | None:
    """Build the ``pre_tool`` callable the gate takes.

    Args:
        hooks: Registry to read pre_tool hooks from, or None.
        timeout: Seconds each hook may take.
        logger: Where failed hooks are logged.

    Returns:
        The deciding callable, or None when there is no registry.
    """
    if hooks is None:
        return None

    async def decide(
        call: ToolCall, context: ToolContext
    ) -> tuple[str, Verdict] | None:
        entries = hooks.pre_tool()
        if not entries:
            return None
        turn = CURRENT_TURN.get() or Turn([], 0)
        return await run_pre_tool(entries, call, context, turn, timeout, logger)

    return decide

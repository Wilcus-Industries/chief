"""Where the gate's output lands: approval cards and the announce line.

An owner thread gets its card and announcements on its own surface, as ever.
A thread whose surface reaches a non-owner (a stranger's 1:1, a group) gets
neither there — nothing is auto-sent to a non-owner (PRD #308). Its card
renders only in the web cockpit (the hub tap, replayed to a late watcher by
``/events``), and a one-line pointer on the owner's primary surface makes sure
the owner notices it. Only an owner answer resolves a card (the dispatcher's
``resolve_approval`` checks the sender), so the stranger can't approve either.
"""

import logging
from collections.abc import Awaitable, Callable

from chief.agent.silent_tool import IMESSAGE_CHANNEL
from chief.approvals import Approval, ApprovalBroker
from chief.dispatch import WEB_CHANNEL, Dispatcher
from chief.gate import Announce, AskApproval
from chief.gate_text import DENIED_SUFFIX
from chief.policy import Audience
from chief.tools import ToolContext

logger = logging.getLogger(__name__)

# Tells the owner a card is waiting in a thread they can't answer on.
Pointer = Callable[[str], Awaitable[None]]


def _pointer_text(thread_key: str) -> str:
    """Build the one-line pointer for a card raised in a non-owner thread.

    Args:
        thread_key: Thread the card is waiting in.

    Returns:
        The pointer text.
    """
    return f"approval pending in thread {thread_key} — answer in the web cockpit"


def card_pointer(dispatcher: Dispatcher, target: tuple[str, str]) -> Pointer:
    """Build a sender of :func:`_pointer_text` to the owner's primary surface.

    Best effort: a send failure is logged, not raised.

    Args:
        dispatcher: Resolves the target channel's adapter.
        target: The ``(channel, thread)`` of the owner's primary surface.

    Returns:
        An async callable taking the non-owner thread key.
    """
    channel, thread = target

    async def point(thread_key: str) -> None:
        # A dead primary channel must not turn the card into a failed tool call;
        # the card still waits in the cockpit.
        try:
            await dispatcher.adapter(channel).send(thread, _pointer_text(thread_key))
        except Exception:
            logger.exception("failed to send the card pointer for %s", thread_key)

    return point


def approval_asker(
    dispatcher: Dispatcher,
    approvals: ApprovalBroker,
    audience: Audience | None = None,
    pointer: Pointer | None = None,
) -> AskApproval:
    """Build the card path that approval cards take to the owner.

    The card is mirrored to any dashboard client tapped into the calling thread
    (#267), and sent on the thread's own surface only when that surface is the
    owner's; a non-owner thread gets ``pointer`` instead. Shared by the gate's
    gray-zone cards and by tools that raise their own card (``schedule``'s
    command creation), so both reach the owner the same way.

    Args:
        dispatcher: Taps web clients and resolves channel adapters.
        approvals: Broker that waits for the owner's answer.
        audience: Tells whether a thread's surface is the owner's; None treats
            every thread as the owner's (unit-test wiring).
        pointer: Notifies the owner of a card raised in a non-owner thread.

    Returns:
        An async callable taking the tool context and question, returning the
        owner's verdict.
    """

    async def ask(ctx: ToolContext, question: str) -> Approval:
        tk = ctx.thread_key
        owner_surface = audience is None or audience(ctx.channel, tk)

        async def send_and_card(q: str) -> None:
            dispatcher.tapped(tk, {"type": "approval", "thread": tk, "question": q})
            if not owner_surface:
                if pointer is not None:
                    await pointer(tk)
            elif ctx.channel != WEB_CHANNEL:  # web's card above is enough (#267)
                await dispatcher.adapter(ctx.channel).send(tk, q)

        answer = await approvals.ask(tk, question, send_and_card)
        dispatcher.tapped(
            tk, {"type": "approval_resolved", "thread": tk, "verdict": answer.value}
        )
        return answer

    return ask


def channel_announcer(dispatcher: Dispatcher, audience: Audience) -> Announce:
    """Build an announcer for starting tool calls on the thread's own surface.

    Args:
        dispatcher: Resolves channel adapters.
        audience: Tells whether a thread's surface is the owner's.

    Returns:
        An async callable that sends the text on owner surfaces only.
    """

    async def announce(ctx: ToolContext, text: str) -> None:
        # An iMessage thread is a phone's text thread: a "⚙ tool args" text per
        # call is noise there. The cockpit's tool ticks still show the work. A
        # refusal still goes out: the owner wants to know chief tried.
        if ctx.channel == IMESSAGE_CHANNEL and not text.endswith(DENIED_SUFFIX):
            return
        # Never on a non-owner surface: it would leak the agent's work to a stranger.
        if audience(ctx.channel, ctx.thread_key):
            await dispatcher.adapter(ctx.channel).send(ctx.thread_key, text)

    return announce

"""Approval cards: ask the owner on the session's surface, first answer wins.

The dispatcher offers every inbound message here before starting a turn, so
an answer is consumed even while the thread's session is mid-turn (a turn
blocked on this very approval would otherwise deadlock the reply behind the
session lock).
"""

import asyncio
import logging
from collections.abc import Awaitable, Callable
from enum import Enum

logger = logging.getLogger(__name__)


class Approval(Enum):
    """The owner's answer to an approval card."""

    DENY = "deny"
    ONCE = "once"  # approve this one call
    ALWAYS = "always"  # approve and stop asking about this tool (#187)


# "always" must be checked before the plain yes-set so it wins.
ALWAYS_ANSWERS = frozenset({"always", "always allow", "a", "aa"})
YES_ANSWERS = frozenset({"yes", "y", "approve", "approved", "ok"})

# Fail closed: an unanswered card denies after this long.
APPROVAL_TIMEOUT_SECONDS = 600.0

SendText = Callable[[str], Awaitable[None]]


def parse_answer(text: str) -> Approval:
    """Map a free-text card answer to an Approval; anything unclear denies.

    Args:
        text: The owner's reply to the card.

    Returns:
        ``ALWAYS`` or ``ONCE`` for a clear yes, otherwise ``DENY``.
    """
    answer = text.strip().lower()
    if answer in ALWAYS_ANSWERS:
        return Approval.ALWAYS
    if answer in YES_ANSWERS:
        return Approval.ONCE
    return Approval.DENY


class ApprovalBroker:
    """At most one pending approval per thread; unanswered cards deny."""

    def __init__(self, timeout: float = APPROVAL_TIMEOUT_SECONDS) -> None:
        """Create a broker with no pending cards.

        Args:
            timeout: Seconds an unanswered card waits before it denies.
        """
        self._timeout = timeout
        self._pending: dict[str, tuple[str, asyncio.Future[Approval]]] = {}

    def resolve(self, thread_key: str, text: str) -> bool:
        """Try to consume an inbound message as an approval answer.

        The verdict (deny/once/always) is passed to the waiting card; anything
        that isn't a clear yes/always denies. First answer wins: a race between
        two callers (e.g. the origin channel and the dashboard) resolves once.

        Args:
            thread_key: Thread whose pending card the message may answer.
            text: The inbound message text.

        Returns:
            True when the message answered a pending card (and so must not
            start a turn); False for the loser of a race or when none is pending.
        """
        entry = self._pending.get(thread_key)
        if entry is None or entry[1].done():
            return False
        entry[1].set_result(parse_answer(text))
        return True

    def pending_question(self, thread_key: str) -> str | None:
        """Return the card text still waiting on a thread.

        Lets a late subscriber (dashboard reconnect) render the card.

        Args:
            thread_key: Thread to look up.

        Returns:
            The pending card text, or None when nothing is pending.
        """
        entry = self._pending.get(thread_key)
        return entry[0] if entry is not None else None

    async def ask(self, thread_key: str, question: str, send: SendText) -> Approval:
        """Render one card and wait for the first answer (or time out to deny).

        A second card on a thread that already has one pending is denied.

        Args:
            thread_key: Thread the card belongs to.
            question: Card text shown to the owner.
            send: Delivers the card text to the owner's surface.

        Returns:
            The owner's verdict; ``DENY`` on timeout.
        """
        if thread_key in self._pending:
            logger.warning(
                "approval already pending on %s; denying new card", thread_key
            )
            return Approval.DENY
        future: asyncio.Future[Approval] = asyncio.get_running_loop().create_future()
        self._pending[thread_key] = (question, future)
        try:
            await send(question)
            return await asyncio.wait_for(future, self._timeout)
        except TimeoutError:
            return Approval.DENY
        finally:
            del self._pending[thread_key]

"""The restart gate seam: bracket a turn for a pending self-edit restart.

A pending restart drains the turn before exec. Kept apart from the session so
the turn path stays focused on assembling and running turns.
``chief.selfedit.recovery.RestartController`` is the production implementation;
``_NullGate`` is the no-op used by tests and non-daemon runs.
"""

from typing import Protocol


class RestartGate(Protocol):
    """Brackets a turn so a pending self-edit restart drains it before exec.

    ``enter_turn`` blocks while a restart is pending and otherwise registers
    the turn as active; ``leave_turn`` deregisters it; ``fire_if_requested``
    restarts (never returning) once the turn has committed.
    """

    async def enter_turn(self) -> None:
        """Block while a restart is pending, else register the turn as active."""
        ...

    def leave_turn(self) -> None:
        """Deregister the turn."""
        ...

    async def fire_if_requested(self) -> None:
        """Restart (never returning) if one is requested."""
        ...


class _NullGate:
    """No-op gate for sessions with no restart coordinator (tests, non-daemon)."""

    async def enter_turn(self) -> None: ...

    def leave_turn(self) -> None: ...

    async def fire_if_requested(self) -> None: ...


class TurnTicket(Protocol):
    """One message's entry in the durable in-flight record.

    The record is ``chief.selfedit.inflight``, held by whoever owns the message
    from the moment it reaches chief. A message whose ticket isn't done when the
    process dies is replayed or woken by the next boot.
    """

    def started(self) -> None:
        """Mark that the user message is in the transcript."""
        ...

    def done(self) -> None:
        """Mark the message answered, failed, or never a turn."""
        ...


class NullTicket:
    """The ticket where nothing is recorded (tests, strangers, no log)."""

    def started(self) -> None:
        """Do nothing."""

    def done(self) -> None:
        """Do nothing."""

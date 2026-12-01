"""Wake-target plumbing shared by the schedule and monitor services and tools."""

from collections.abc import Awaitable, Callable
from typing import Any, Literal

from sqlalchemy.ext.asyncio import AsyncSession

from chief.persistence.db import SessionFactory
from chief.persistence.models import MonitorRow, ScheduleRow
from chief.persistence.store import MessageStore
from chief.tools import ToolContext

#: How a retarget went; ``"command"`` is a schedule that wakes no session,
#: ``"fresh-self"`` a fresh schedule aimed at the calling thread.
RetargetStatus = Literal["ok", "missing", "command", "unknown-target", "fresh-self"]

#: Re-points row ``id`` to ``target`` (or the default channel and thread),
#: returning the status and the new wake thread (empty unless ``"ok"``).
Retarget = Callable[[int, str | None, str, str], Awaitable[tuple[RetargetStatus, str]]]

COMMAND_TARGET_ERROR = (
    "error: a command schedule wakes no session, so target_session does not apply"
)

#: A fresh schedule wipes its target every fire, so it may never aim at the
#: conversation that set it up (explicitly or by defaulting to it).
FRESH_SELF_ERROR = (
    "error: fresh needs an explicit target_session other than this thread"
)

WakeRow = MonitorRow | ScheduleRow


def unknown_session(target: str | None) -> str:
    """Reply for a target naming no existing session.

    Args:
        target: The rejected target.

    Returns:
        The tool's error reply.
    """
    return f"error: no such session '{target}'"


async def repoint(
    db: AsyncSession,
    store: MessageStore,
    row: WakeRow | None,
    target: str | None,
    default_channel: str,
    default_thread: str,
) -> tuple[RetargetStatus, str]:
    """Point ``row``'s wake at ``target`` and commit.

    The target is resolved only after the row is found, so a rejected
    retarget writes nothing.

    Args:
        db: The session ``row`` was loaded in.
        store: Resolves the target to a known session.
        row: The row to re-point; None if it does not exist.
        target: Thread key of the session to wake; None for the default.
        default_channel: Channel used when ``target`` is None.
        default_thread: Thread used when ``target`` is None.

    Returns:
        The status and the new wake thread (empty unless ``"ok"``).
    """
    if row is None:
        return "missing", ""
    resolved = await store.resolve_wake_target(target, default_channel, default_thread)
    if resolved is None:
        return "unknown-target", ""
    row.wake_channel, row.wake_thread = resolved
    await db.commit()
    return "ok", resolved[1]


async def delete_row(
    factory: SessionFactory, model: type[WakeRow], row_id: int
) -> bool:
    """Delete one row by id.

    Args:
        factory: Database session factory.
        model: The row's table.
        row_id: The row to delete.

    Returns:
        True if it existed.
    """
    async with factory() as db:
        row = await db.get(model, row_id)
        if row is None:
            return False
        await db.delete(row)
        await db.commit()
        return True


async def retarget_reply(
    noun: str,
    context: ToolContext | None,
    row_id: Any,
    target: str | None,
    retarget: Retarget,
) -> str:
    """Run a tool's retarget action and phrase the result.

    Args:
        noun: What the tool manages, ``"schedule"`` or ``"monitor"``.
        context: The calling session; the default wake target.
        row_id: The id the model passed, unchecked.
        target: Thread key of the session to wake; None for the caller's.
        retarget: The service's retarget.

    Returns:
        The tool's reply.
    """
    if context is None:
        return "error: retarget needs a session context"
    if not isinstance(row_id, int):
        return f"error: retarget needs {noun}_id"
    status, wake_thread = await retarget(
        row_id, target, context.channel, context.thread_key
    )
    if status == "missing":
        return f"error: no such {noun}"
    if status == "command":
        return COMMAND_TARGET_ERROR
    if status == "fresh-self":
        return FRESH_SELF_ERROR
    if status == "unknown-target":
        return unknown_session(target)
    return f"{noun} #{row_id} now wakes {wake_thread}"


async def delete_reply(
    noun: str, row_id: Any, delete: Callable[[int], Awaitable[bool]]
) -> str:
    """Run a tool's delete action and phrase the result.

    Args:
        noun: What the tool manages, ``"schedule"`` or ``"monitor"``.
        row_id: The id the model passed, unchecked.
        delete: The service's delete.

    Returns:
        The tool's reply.
    """
    if not isinstance(row_id, int):
        return f"error: delete needs {noun}_id"
    if await delete(row_id):
        return f"{noun} #{row_id} deleted"
    return f"error: no such {noun}"

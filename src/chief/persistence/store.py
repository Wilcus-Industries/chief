"""Message store: persist and reload per-thread transcripts."""

from typing import Any

from sqlalchemy import delete, func, select
from sqlalchemy.orm import InstrumentedAttribute

from chief.persistence.db import SessionFactory
from chief.persistence.models import MessageRow, SessionRow


class MessageStore:
    """Reads and writes session transcripts, one commit per operation."""

    def __init__(self, session_factory: SessionFactory) -> None:
        """Bind the store to a session factory.

        Args:
            session_factory: Opens one database session per operation.
        """
        self._factory = session_factory

    async def ensure_session(
        self,
        thread_key: str,
        channel: str,
        stream_policy: dict[str, Any] | None = None,
    ) -> bool:
        """Create the session row if this thread has never been seen.

        Args:
            thread_key: The thread's key.
            channel: The thread's origin channel.
            stream_policy: Seeds the per-thread override at creation only; an
                existing row keeps whatever policy it already has.

        Returns:
            True when a new row was created, False when the thread already
            existed (so a caller can tell the agent its policy was not applied).
        """
        async with self._factory() as db:
            if await db.get(SessionRow, thread_key) is None:
                db.add(
                    SessionRow(
                        thread_key=thread_key,
                        channel=channel,
                        stream_policy=stream_policy,
                    )
                )
                await db.commit()
                return True
            return False

    async def has_sessions(self) -> bool:
        """Report whether any thread has ever existed; False means a fresh install."""
        async with self._factory() as db:
            row = await db.scalar(select(SessionRow.thread_key).limit(1))
            return row is not None

    async def list_sessions(self) -> list[dict[str, Any]]:
        """List every thread with its channel, model, message count and activity.

        Returns:
            One dict per thread, newest activity first; a thread with no
            messages yet falls back to its creation time so it still sorts.
        """
        async with self._factory() as db:
            rows = await db.execute(
                select(
                    SessionRow.thread_key,
                    SessionRow.channel,
                    SessionRow.model_override,
                    SessionRow.created_at,
                    func.count(MessageRow.id),
                    func.max(MessageRow.created_at),
                )
                .outerjoin(MessageRow, MessageRow.thread_key == SessionRow.thread_key)
                .group_by(SessionRow.thread_key)
            )
            sessions = [
                {
                    "thread": thread_key,
                    "channel": channel,
                    "model": model,
                    "count": count,
                    "last": (last or created).isoformat(),
                }
                for thread_key, channel, model, created, count, last in rows
            ]
        sessions.sort(key=lambda item: item["last"], reverse=True)
        return sessions

    async def channel(self, thread_key: str) -> str | None:
        """Look up a thread's origin channel, the first device that spoke on it.

        Args:
            thread_key: The thread's key.

        Returns:
            The channel, or None if the thread has no session row.
        """
        return await self._row_value(thread_key, SessionRow.channel)

    async def resolve_wake_target(
        self, target: str | None, default_channel: str, default_thread: str
    ) -> tuple[str, str] | None:
        """Pick the (channel, thread) a monitor or schedule should wake.

        No target means the caller's own thread. A named target must already be
        a known session; its own channel is used, so the wake routes to the
        adapter that owns it.

        Args:
            target: The named wake target, if any.
            default_channel: The caller's channel, used when there is no target.
            default_thread: The caller's thread, used when there is no target.

        Returns:
            The ``(channel, thread)`` pair, or None if the target names no
            existing session.
        """
        # None lets the caller report an error rather than silently creating a
        # new (possibly external) recipient.
        if not target:
            return default_channel, default_thread
        channel = await self.channel(target)
        if channel is None:
            return None
        return channel, target

    async def model_override(self, thread_key: str) -> str | None:
        """Look up the owner's per-thread model override.

        Args:
            thread_key: The thread's key.

        Returns:
            The override, or None if there is none.
        """
        return await self._row_value(thread_key, SessionRow.model_override)

    async def set_model_override(self, thread_key: str, model: str) -> None:
        """Persist the owner's per-thread model override.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            model: The model to use for the thread.
        """
        await self._set_row_value(thread_key, SessionRow.model_override, model)

    async def effort_override(self, thread_key: str) -> str | None:
        """Look up the owner's per-thread reasoning effort (``/effort``).

        Args:
            thread_key: The thread's key.

        Returns:
            The level, or None when the thread uses its model's default.
        """
        return await self._row_value(thread_key, SessionRow.effort_override)

    async def set_effort_override(self, thread_key: str, effort: str | None) -> None:
        """Persist or clear the owner's per-thread reasoning effort.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            effort: The level, or None for the model's default.
        """
        await self._set_row_value(thread_key, SessionRow.effort_override, effort)

    async def stream_policy(self, thread_key: str) -> dict[str, Any] | None:
        """Look up a thread's persisted stream-policy override.

        Args:
            thread_key: The thread's key.

        Returns:
            The override, or None if there is none.
        """
        return await self._row_value(thread_key, SessionRow.stream_policy)

    async def set_stream_policy(
        self, thread_key: str, policy: dict[str, Any] | None
    ) -> None:
        """Persist or clear a thread's stream-policy override.

        Args:
            thread_key: The thread's key; a thread with no row is ignored.
            policy: The override, or None to clear it.
        """
        await self._set_row_value(thread_key, SessionRow.stream_policy, policy)

    async def mcp_tools(self, thread_key: str) -> list[str] | None:
        """A thread's opt-in MCP tool globs, or None when it has none."""
        return await self._row_value(thread_key, SessionRow.mcp_tools)

    async def set_mcp_tools(self, thread_key: str, globs: list[str] | None) -> None:
        """Persist or clear a thread's opt-in MCP tool globs (no row: ignored)."""
        await self._set_row_value(thread_key, SessionRow.mcp_tools, globs)

    async def _row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T]
    ) -> T | None:
        """One column of a thread's session row; None when it has no row."""
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            value: T | None = getattr(row, column.key) if row else None
            return value

    async def _set_row_value[T](
        self, thread_key: str, column: InstrumentedAttribute[T], value: T
    ) -> None:
        """Set one column of a thread's session row; a thread with no row is ignored."""
        async with self._factory() as db:
            row = await db.get(SessionRow, thread_key)
            if row is not None:
                setattr(row, column.key, value)
                await db.commit()

    async def append(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Persist new transcript entries for a thread.

        Args:
            thread_key: The thread's key.
            messages: The wire messages to append, in order.
        """
        async with self._factory() as db:
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
            await db.commit()

    async def replace(self, thread_key: str, messages: list[dict[str, Any]]) -> None:
        """Swap a thread's whole persisted transcript in one commit.

        Args:
            thread_key: The thread's key.
            messages: The wire messages that become the whole transcript.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            for message in messages:
                db.add(MessageRow(thread_key=thread_key, message=message))
            await db.commit()

    async def clear(self, thread_key: str) -> None:
        """Wipe a thread's transcript but keep its session row.

        Args:
            thread_key: The thread's key.
        """
        await self.replace(thread_key, [])

    async def delete_session(self, thread_key: str) -> None:
        """Delete a thread's session row and its whole transcript.

        Args:
            thread_key: The thread's key.
        """
        async with self._factory() as db:
            await db.execute(
                delete(MessageRow).where(MessageRow.thread_key == thread_key)
            )
            await db.execute(
                delete(SessionRow).where(SessionRow.thread_key == thread_key)
            )
            await db.commit()

    async def load(self, thread_key: str) -> list[dict[str, Any]]:
        """Reload a thread's transcript in insertion order.

        Args:
            thread_key: The thread's key.

        Returns:
            The wire messages, oldest first.
        """
        async with self._factory() as db:
            rows = await db.scalars(
                select(MessageRow)
                .where(MessageRow.thread_key == thread_key)
                .order_by(MessageRow.id)
            )
            return [dict(row.message) for row in rows]

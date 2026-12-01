"""iMessage adapter: a dumb pipe over the local Messages store, macOS-only.

Registration is darwin-gated in app wiring; the module is platform-neutral so
tests drive it with a fake chat.db and send runner. Inbound is a poll loop with
a persisted rowid cursor advanced at read, each row onto its thread's FIFO
worker, turns at most once (docs/LIFECYCLE.md).

Two postures, per config ``imessage.mode``. ``self`` (default): chief shares
the owner's Apple ID, so the owner's texts to it are ``is_from_me = 1`` rows in
the self-chat, and four mechanisms compensate — the self-chat query scope
(``imessage_store``) and twin-row dedup (``imessage_dedup``), the BOT_PREFIX
stamped on replies and filtered on the way back, the out-of-band send guard
(``imessage_send``).
``dedicated``: chief holds its own Apple ID in its own user session, the owner
is an ordinary correspondent, and all four switch off (the guard, in
``boot/app.py``; see :func:`.imessage_map.map_row` for delivery). The scope is
turned *off*, never repointed at the owner's handle — that chat is now chief's
real conversation with them, so scoping it would poll chief's own replies back
as owner input.
"""

import asyncio
import logging
import sqlite3
from collections.abc import Callable
from dataclasses import replace
from pathlib import Path

from chief.adapters.base import OWNER, Adapter, Inject, Message
from chief.adapters.imessage_attachments import ImageStash, Labelled
from chief.adapters.imessage_cursor import RowCursor, Store
from chief.adapters.imessage_dedup import RecentDedup, has_guid
from chief.adapters.imessage_fifo import HandleTicketed, ThreadFifo, Track
from chief.adapters.imessage_map import BOT_PREFIX, map_row
from chief.adapters.imessage_send import (
    SEND_TEXT_SCRIPT,
    RunJxa,
    run_jxa_subprocess,
)
from chief.agent.restart_gate import RestartBoundary, TurnTicket

logger = logging.getLogger(__name__)

__all__ = ["BOT_PREFIX", "IMessageAdapter"]


class IMessageAdapter(Adapter):
    """Polls the Messages store inbound; sends via OS automation outbound."""

    name = "imessage"

    def __init__(
        self,
        on_message: HandleTicketed,
        *,
        db_path: Path,
        cursor_path: Path,
        owner_handles: tuple[str, ...],
        poll_seconds: float = 2.0,
        run_jxa: RunJxa = run_jxa_subprocess,
        restart: RestartBoundary | None = None,
        resolve_approval: Callable[[Message], bool] | None = None,
        inject: Inject | None = None,
        dedicated: bool = False,
        owner_db_path: Path | None = None,
        self_handles: tuple[str, ...] = (),
        track: Track | None = None,
        stash: ImageStash | None = None,
    ) -> None:
        """Wire the adapter to its stores; nothing is read until :meth:`start`.

        Args:
            on_message: Coroutine run for each inbound message with its record.
            db_path: Chief's own ``chat.db``.
            cursor_path: File the rowid cursor is persisted in.
            owner_handles: The owner's handles.
            poll_seconds: Delay between polls.
            run_jxa: Runs a JXA script for sending.
            restart: Boundary fired after each turn, if a self-edit asked for one.
            resolve_approval: Returns True when a message answers a pending
                approval card, consuming it.
            inject: Offers a message to its thread's running turn.
            dedicated: Whether chief has its own Apple ID rather than the
                owner's.
            owner_db_path: The owner's ``chat.db``, polled read-only so their
                monitors keep working; None to skip it.
            self_handles: Chief's own handles, to drop its replies seen from the
                owner's store.
            track: Records a message in flight as it is enqueued.
            stash: Stashes the owner's photos for a model to see.
        """
        self._on_message = on_message
        self._owner_handles = frozenset(owner_handles)
        self._self_handles = frozenset(self_handles)
        self._dedicated = dedicated
        self._stash = stash  # the owner's photos, for a model to see
        self._photo_rows: set[tuple[str, int]] = set()  # owner photo turns queued
        self._poll_seconds = poll_seconds
        self._run_jxa = run_jxa
        # Drained at poll stage, ahead of the FIFO worker: a gated turn suspends
        # its worker awaiting the answer, so the answer must bypass the worker
        # or it deadlocks that thread until the card times out.
        self._resolve_approval = resolve_approval
        # Same bypass for texting's interrupt-by-default: an owner text landing
        # mid-turn goes to that turn, its leftover back through the FIFO.
        self._inject = inject
        self._dedup = RecentDedup()
        self._task: asyncio.Task[None] | None = None
        # The worker stashes a photo turn's photos as it starts: a photo still
        # downloading then holds up only its own thread, never the poll loop.
        self._fifo = ThreadFifo(self._deliver, restart, track)
        self._stores = [Store(db_path, RowCursor(cursor_path))]
        if owner_db_path is not None and owner_db_path != db_path:
            self._stores.append(
                Store(
                    owner_db_path,
                    RowCursor(cursor_path.with_name(cursor_path.name + ".owner")),
                    mine=False,
                )
            )

    async def start(self) -> None:
        """Prime every store's cursor and start the poll loop.

        Raises:
            Exception: Whatever priming chief's own store raised; an unreadable
                owner store is dropped instead.
        """
        for store in list(self._stores):
            try:
                await asyncio.to_thread(store.prime)
            except Exception:
                if store.mine:
                    raise
                # The owner's store needs its own Full Disk Access grant and a
                # readable ~/Library/Messages (docs/OPERATIONS.md). Missing
                # either must cost chief that store, not the daemon — and with
                # it the web UI, which is the other half of the boot check.
                logger.exception("imessage: dropping unreadable %s", store.db_path)
                self._stores.remove(store)
        self._task = asyncio.create_task(self._poll_loop())

    async def stop(self) -> None:
        """Stop the poll loop and every thread worker."""
        if self._task is not None:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
        self._task = None
        await self._fifo.stop()

    async def send(self, thread_key: str, text: str) -> None:
        """Send a message to a handle, prefixing replies into the owner's self-chat.

        Args:
            thread_key: Handle to send to.
            text: Message body.
        """
        if not self._dedicated and thread_key in self._owner_handles:
            text = BOT_PREFIX + text
        await self._run_jxa(SEND_TEXT_SCRIPT, (thread_key, text))

    async def _poll_loop(self) -> None:
        while True:
            try:
                await self.poll_once()
            except Exception:
                logger.exception("imessage poll tick failed")
            await asyncio.sleep(self._poll_seconds)

    async def poll_once(self) -> None:
        """Enqueue new rows onto their thread's worker without awaiting a turn.

        A slow or hung turn therefore cannot stall the poll loop.
        """
        # The cursor is persisted at READ, before the turn runs: a crash drops
        # that row rather than answering it twice (at-most-once); graceful
        # self-edit restarts drain instead. Dedicated mode polls with an EMPTY
        # scope, so the self-chat clause matches nothing and only real inbound
        # rows qualify.
        scope = frozenset() if self._dedicated else self._owner_handles
        for store in self._stores:
            rows = await asyncio.to_thread(store.fetch, scope)
            for rowid, sender, text, from_me, group_chat, in_self, date, guid in rows:
                store.advance(rowid)
                if not store.mine and sender in self._self_handles:
                    # Chief's own reply, seen from the owner's side as an
                    # ordinary inbound row. Polling it would answer itself.
                    continue
                owner = bool(in_self) or sender in self._owner_handles
                labelled = Labelled(text)
                if self._stash is not None:
                    labelled = await asyncio.to_thread(
                        self._stash.label, store.db_path, rowid, text, owner
                    )
                message = map_row(
                    self.name,
                    sender,
                    labelled.text,
                    from_me,
                    group_chat,
                    in_self,
                    date,
                    self._owner_handles,
                    self._dedicated,
                )
                if message is None:
                    continue
                if guid and await self._read_before(store, guid):
                    continue
                if not self._dedicated and self._dedup.is_duplicate(
                    (
                        message.thread_key,
                        message.sender,
                        message.text,
                        labelled.fingerprint,
                    ),
                    message.at,
                ):
                    continue  # twin rows are a self-DM artefact only
                message = replace(message, store=str(store.db_path), rowid=rowid)
                photo = labelled.owner_photos and message.sender == OWNER
                if photo:
                    self._photo_rows.add((message.store, rowid))
                if self._resolve_approval is not None and self._resolve_approval(
                    message
                ):
                    continue  # answered a pending card — bypass the FIFO worker
                # An injected turn carries text only: a photo turn queues.
                if (
                    not photo
                    and self._inject is not None
                    and self._inject(message, self._fifo.put)
                ):
                    continue  # taken by the thread's running turn
                self._fifo.put(message)

    async def _read_before(self, store: Store, guid: str) -> bool:
        """Say whether the other store's poll already read this message."""
        # A group chat both accounts are in holds every message once per store,
        # under different rowids but one guid — which the text key cannot tell
        # apart from two people typing "ok". Whichever copy is read first wins;
        # saved positions outlive a restart, so the check does too.
        for other in self._stores:
            if other is store:
                continue
            try:
                if await asyncio.to_thread(
                    has_guid, other.db_path, guid, other.base, other.position
                ):
                    return True
            except sqlite3.Error:
                # The cursor is already past this row: a lost lookup must not
                # lose the message too. The worst case is one duplicate.
                logger.exception("imessage: guid lookup in %s failed", other.db_path)
        return False

    async def _deliver(self, message: Message, ticket: TurnTicket) -> None:
        """The worker's delivery: an owner photo turn's photos stash here."""
        key = (message.store, message.rowid)
        if key in self._photo_rows and self._stash is not None:
            self._photo_rows.discard(key)
            message = await asyncio.to_thread(self._stash.attach, message)
        await self._on_message(message, ticket)

    async def drain(self) -> None:
        """Block until every per-thread queue is empty (test seam)."""
        await self._fifo.drain()

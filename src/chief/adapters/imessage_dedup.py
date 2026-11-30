"""Collapsing repeated ``chat.db`` rows to one delivery.

Two kinds of repeat: self-DM twin rows, which macOS writes as separate rows
with different guids (:class:`RecentDedup`), and one message read from both
stores in dedicated mode, which carries the same guid in each
(:class:`SeenGuids`, :func:`has_guid`).
"""

from collections import OrderedDict
from pathlib import Path

from chief.adapters.imessage_store import open_ro

GUID_QUERY = "SELECT 1 FROM message WHERE guid = ? LIMIT 1"

# macOS records one owner self-DM as several rows — an is_from_me=1 send plus
# one (sometimes more) is_from_me=0 receive twins, same text, dates within tens
# of ms, different guids. Delivering each would run a turn per copy, so chief
# answers the one message twice. Dedup by (sender, text) over this window.
DEDUP_WINDOW_SECONDS = 5.0


class RecentDedup:
    """Collapses self-DM twin rows to one delivery.

    A ``(thread_key, sender, text)`` key seen again within ``window`` seconds of
    its last sighting is a redelivery of the same logical message — skip it. The
    thread is part of the key so two people saying "ok" in different group
    chats at once stay two messages. The window keeps a genuine later repeat of
    the same text (owner types it again minutes on) from being swallowed. State
    is in-memory: a fresh boot re-primes from the store cursor, never replaying
    an already-delivered twin.

    Callers pass when the row was sent *after* :func:`sent_at` has made it a
    usable time. A row with no usable date (NULL, 0) is placed at the poll time,
    never at its raw date: that is 2001 for every such row, so two of them hours
    apart would be twins.
    """

    def __init__(self, window: float = DEDUP_WINDOW_SECONDS) -> None:
        """Start with nothing seen.

        Args:
            window: Seconds within which a repeated key is a twin.
        """
        self._window = window
        self._seen: dict[tuple[str, ...], float] = {}

    def is_duplicate(self, key: tuple[str, ...], at: float) -> bool:
        """Report whether a key was seen within the window, and record this sighting.

        Args:
            key: Identity of the message, e.g. thread, sender, text.
            at: When the row was sent, in epoch seconds.

        Returns:
            True when ``key`` was last seen within the window of ``at``, before
            or after it.
        """
        # Rows come in rowid order, not date order: a twin can carry an earlier
        # date than the one polled before it, and a sync backfill can land a
        # repeat from hours ago after one from now. So the match is on the size
        # of the gap, not its sign. The prune is one-sided on purpose: an entry
        # ahead of ``at`` stays, because a later row may still be its twin.
        self._seen = {k: t for k, t in self._seen.items() if at - t <= self._window}
        prev = self._seen.get(key)
        self._seen[key] = at
        return prev is not None and abs(at - prev) <= self._window


class SeenGuids:
    """Remembers the last ``limit`` message guids, oldest forgotten first.

    One message in both stores carries the same guid in each, where self-DM
    twins carry different ones, so a repeated guid is exact rather than a
    heuristic. Bounded by count, not by time: a catch-up batch can put any
    number of newer rows between the two copies.
    """

    def __init__(self, limit: int = 10_000) -> None:
        """Start with nothing seen.

        Args:
            limit: How many guids to remember.
        """
        self._limit = limit
        self._seen: OrderedDict[str, None] = OrderedDict()

    def seen(self, guid: str) -> bool:
        """Report whether a guid was already seen, and remember it.

        Args:
            guid: The row's ``message.guid``.

        Returns:
            True when ``guid`` is among the last ``limit`` remembered.
        """
        if guid in self._seen:
            return True
        self._seen[guid] = None
        if len(self._seen) > self._limit:
            self._seen.popitem(last=False)
        return False


def has_guid(db_path: Path, guid: str) -> bool:
    """Report whether a store holds a message with this guid.

    Synchronous; callers thread it off the loop.

    Args:
        db_path: The ``chat.db`` to read.
        guid: The ``message.guid`` to look for.

    Returns:
        True when the store has that message.
    """
    with open_ro(db_path) as conn:
        return conn.execute(GUID_QUERY, (guid,)).fetchone() is not None

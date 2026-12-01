"""Where chief is in each Messages store it polls.

The persisted rowid cursor the at-most-once contract hangs on, and the
per-store pairing of a ``chat.db`` with its own cursor. Split from
:mod:`.imessage_store` — that module is the read layer (SQL and decoding),
this one is position.
"""

import logging
from dataclasses import dataclass
from pathlib import Path

from chief.adapters.imessage_store import PolledRow, fetch_rows, head_rowid

__all__ = ["RowCursor", "Store"]

logger = logging.getLogger(__name__)


class RowCursor:
    """The persisted rowid cursor; saving at read is the at-most-once contract."""

    def __init__(self, path: Path) -> None:
        """Bind the cursor to its file.

        Args:
            path: File the rowid is persisted in.
        """
        self._path = path

    def load(self) -> int:
        """Read the saved rowid.

        Returns:
            The saved rowid, or 0 when none has been saved yet.
        """
        if self._path.exists():
            return int(self._path.read_text().strip() or 0)
        return 0

    def start(self) -> "RowCursor":
        """Return the cursor holding where this one first started.

        Returns:
            A cursor beside this one, for the rowid a first boot began at.
        """
        return RowCursor(self._path.with_name(self._path.name + ".base"))

    def save(self, value: int) -> None:
        """Persist a rowid, creating the file's directory if needed.

        Args:
            value: Rowid to store.
        """
        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._path.write_text(str(value))


@dataclass
class Store:
    """One ``chat.db`` chief polls, with its own cursor.

    Rowids are per-store, so two stores need two cursors — one shared cursor
    would skip rows in whichever store is behind. ``mine`` is False for the
    owner's store, which chief reads so the owner's existing monitors keep
    working; see the adapter for what it drops from there.
    """

    db_path: Path
    cursor: RowCursor
    position: int = 0
    mine: bool = True
    base: int = 0

    def prime(self) -> None:
        """Load the cursor, or start at the store's head — no history replay.

        ``base`` is where a first boot started: rows at or below it were
        skipped, never read. An install from before it was recorded reads 0.
        """
        self.position = self.cursor.load()
        head = head_rowid(self.db_path)
        if self.position > head:
            # Saved against another chat.db (data/ moved to chief's own
            # account, or the db rebuilt): trusted here it would hide every
            # row below it, so start over as a first boot would.
            logger.warning(
                "imessage: cursor %d is past %s's head %d; starting at its head",
                self.position,
                self.db_path,
                head,
            )
            self.position = 0
        if self.position:
            self.base = self.cursor.start().load()
        else:
            self.position = self.base = head
            self.cursor.start().save(self.base)
        self.cursor.save(self.position)

    def fetch(self, scope: frozenset[str]) -> list[PolledRow]:
        """Read the rows past the current position.

        Args:
            scope: Handles whose rows are of interest.

        Returns:
            The new rows, oldest first.
        """
        return fetch_rows(self.db_path, scope, self.position)

    def advance(self, rowid: int) -> None:
        """Move the position forward and persist it.

        Args:
            rowid: The new position.
        """
        self.position = rowid
        self.cursor.save(rowid)

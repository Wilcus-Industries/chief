"""Freshness helpers: diff the vault against the index to re-embed only changes.

Kept out of ``index.py`` so that module stays focused on embedding and querying.
The sweep is *mtime-gated*: a note's on-disk mtime (a ``stat``, not a read) picks
which notes are candidates, and only those get read and content-hashed — so a
touch that leaves the bytes unchanged never re-embeds, and an untouched note
costs a single ``stat``. The one thing this trades away: a content change that
does not advance mtime (a git checkout, a timestamp-preserving sync) is missed
until a full ``reindex`` — the documented, accepted corner.
"""

import hashlib
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from chief_obsidian_memory import store
from chief_obsidian_memory.chunk import iter_note_paths
from chief_obsidian_memory.config import MemorySettings


def content_hash(text: str) -> str:
    """Hash a note's text.

    Args:
        text: The note's contents.

    Returns:
        The SHA-256 hex digest.
    """
    return hashlib.sha256(text.encode()).hexdigest()


@dataclass(frozen=True)
class IndexedNote:
    """What the index remembers about a note.

    The mtime it was embedded at (the cheap staleness signal) and the hash of its
    bytes (the authoritative one).
    """

    mtime: float
    content_hash: str


def indexed_meta(conn: sqlite3.Connection) -> dict[str, IndexedNote]:
    """Read each note's indexed mtime and content hash from the store.

    Args:
        conn: An open connection to the index store.

    Returns:
        One record per note path.
    """
    # A note has one row per chunk, all carrying the same mtime and hash;
    # DISTINCT collapses them to one record each.
    return {
        note_path: IndexedNote(mtime=mtime, content_hash=digest)
        for note_path, mtime, digest in conn.execute(
            "SELECT DISTINCT note_path, mtime, content_hash FROM chunks"
        )
    }


def sweep_plan(
    vault: Path, settings: MemorySettings, indexed: dict[str, IndexedNote]
) -> tuple[list[str], list[str]]:
    """Diff disk against the index, mtime-gated.

    Unchanged notes cost one ``stat`` and no read. A note that vanishes mid-sweep
    or won't decode is skipped, never raised, so one bad file can't abort the
    sweep and, with it, the whole search.

    Args:
        vault: The vault root.
        settings: Supplies the include/exclude prefixes.
        indexed: What the index already holds, by note path.

    Returns:
        ``(to_reindex, to_delete)``: notes that are new, or whose mtime advanced
        past the index and whose bytes actually changed; and indexed notes no
        longer present on disk or in scope.
    """
    # A note can vanish between the walk and the stat (an external sync or an
    # editor delete; the store lock only serializes chief's own processes).
    on_disk: set[str] = set()
    to_reindex: list[str] = []
    for rel in iter_note_paths(vault, settings):
        path = vault / rel
        try:
            mtime = path.stat().st_mtime
        except OSError:
            continue  # gone since the walk: left out of on_disk, so it drops
        on_disk.add(rel)
        record = indexed.get(rel)
        if record is None:
            to_reindex.append(rel)  # never indexed
            continue
        if mtime <= record.mtime:
            continue  # mtime unmoved: assume bytes unchanged (accepted corner)
        try:
            changed = content_hash(path.read_text()) != record.content_hash
        except (OSError, UnicodeDecodeError):
            continue  # unreadable right now: keep the existing index entry
        if changed:
            to_reindex.append(rel)
    to_delete = [rel for rel in indexed if rel not in on_disk]
    return to_reindex, to_delete


def sweep_due(stamp: Path, now: float, settings: MemorySettings) -> bool:
    """Decide whether the read-path sweep should run.

    Args:
        stamp: The per-vault file holding the last automatic sweep's time.
        now: The current time.
        settings: Supplies ``auto_refresh`` and ``refresh_min_interval_s``.

    Returns:
        False when auto-refresh is off or the last sweep is inside the
        throttle window; True otherwise, including a missing or garbled stamp.
    """
    if not settings.auto_refresh:
        return False
    interval = settings.refresh_min_interval_s
    if interval <= 0:
        return True
    try:
        last = float(stamp.read_text())
    except (OSError, ValueError):
        return True
    # Only the automatic path stamps, so a manual refresh/reindex does not
    # reset the window; at worst one redundant (idempotent) sweep follows.
    return (now - last) >= interval


def reconcile(
    conn: sqlite3.Connection,
    vault: Path,
    settings: MemorySettings,
    index_note: Callable[[str, str], int],
) -> int:
    """Apply the sweep plan: drop deleted notes, re-index changed and new ones.

    Args:
        conn: The store.
        vault: The vault root.
        settings: Supplies the include/exclude prefixes.
        index_note: Indexes one note given its path and text.

    Returns:
        How many notes were touched.
    """
    to_reindex, to_delete = sweep_plan(vault, settings, indexed_meta(conn))
    for rel in to_delete:
        store.delete_note(conn, rel)
    for rel in to_reindex:
        store.delete_note(conn, rel)
        try:
            text = (vault / rel).read_text()
        except (OSError, UnicodeDecodeError):
            # Vanished since the plan, or non-UTF-8: leave it dropped rather
            # than abort the search; a later sweep retries it.
            continue
        index_note(rel, text)
    return len(to_reindex) + len(to_delete)

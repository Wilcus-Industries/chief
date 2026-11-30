"""Hybrid index over an Obsidian vault: one SQLite file, both retrieval halves.

Chunks are embedded with a cached model2vec static model and written into a
single SQLite database at ``index_home`` — always *outside* the vault, so
indexing never litters the notes. The file is keyed to the vault path, so one
index home can hold several vaults. Heavy imports (sqlite-vec, model2vec)
happen lazily inside the functions that touch them.

Retrieval has two halves: meaning (``vec0`` cosine kNN) and literal text (FTS5 +
BM25). Semantic-only recall fails on exactly what a personal vault is full of —
project names, people, tools: a static embedding of a token the model never saw
is near-noise, so the note ranks nowhere while a literal match finds it
instantly. Both halves live in one store (see ``store``) so they cannot drift.

``search`` fuses both halves by reciprocal-rank fusion; ``semantic`` and
``grep`` are the narrow verbs for when the caller knows which half it wants.
``ambient_candidates`` is the recall hook's own selection — same two halves,
but reserving slots rather than ranking.
"""

import hashlib
import sqlite3
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from chief_obsidian_memory import heal, store
from chief_obsidian_memory.chunk import chunk_note, iter_notes
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.embedding import embed, load_model
from chief_obsidian_memory.retrieval import (
    KEYWORD,
    SEMANTIC,
    SearchHit,
    fts_query,
    fuse,
    reserve,
    significant,
)
from chief_obsidian_memory.storelock import StoreLock

# Each half is asked for this many times ``k`` chunks, so that dedup by
# note_path still leaves enough distinct notes to fill ``k`` slots.
_OVERSAMPLE = 3

Blend = Callable[[list[SearchHit], list[SearchHit], int], list[SearchHit]]


class VaultIndex:
    """A vault's chunks in one SQLite file under ``index_home``.

    ``model`` may be injected (tests share one loaded model); otherwise it is
    lazily loaded and cached on first use.
    """

    def __init__(
        self,
        vault: Path,
        index_home: Path,
        settings: MemorySettings,
        model: Any | None = None,
        now: Callable[[], float] | None = None,
    ) -> None:
        """Create an index handle; nothing is opened until first use.

        Args:
            vault: The vault root.
            index_home: Directory holding the SQLite store, outside the vault.
            settings: Embedding model, scope and refresh policy.
            model: A loaded model to use, else one is loaded and cached lazily.
            now: Clock behind the refresh throttle; tests inject one so they
                need not sleep.
        """
        self._vault = Path(vault)
        self._index_home = Path(index_home)
        self._settings = settings
        self._model = model
        self._now = now or time.time
        self._db: sqlite3.Connection | None = None
        # The daemon hook and the CLI share this store across processes; the
        # public entry points hold this flock so a CLI reindex can't race the
        # hook's build/heal.
        self._lock = StoreLock(self._index_home)

    def build(self) -> int:
        """(Re)build the whole index from the vault.

        Every table is emptied first so removed notes and headings don't linger.

        Returns:
            The number of chunks indexed.

        Raises:
            FileNotFoundError: If the vault path is missing, so a misconfigured
                vault fails loudly instead of yielding empty recall.
        """
        if not self._vault.is_dir():
            raise FileNotFoundError(f"vault path does not exist: {self._vault}")
        with self._lock:
            dim = len(self._embed(["x"])[0])
            store.reset(self._open(), dim, self._settings.embed_model)
            count = 0
            for rel, text in iter_notes(self._vault, self._settings):
                count += self._index_note(rel, text)
            return count

    def search(self, query: str, k: int) -> list[SearchHit]:
        """Find the best notes, meaning and literal matches fused into one rank.

        Self-heals a missing, emptied, corrupt, or other-model index by building
        it, then runs the cheap mtime-gated sweep (:meth:`refresh`) so new,
        edited, and deleted notes are reconciled before the query. The sweep is
        skippable via ``auto_refresh`` and rate-limited by
        ``refresh_min_interval_s``.

        Args:
            query: The text to search for.
            k: Maximum number of notes to return.

        Returns:
            One hit per note, best first, tagged with the half that found it.

        Raises:
            FileNotFoundError: If the vault is missing and the index must be
                built.
        """
        return self._blended(query, k, fuse)

    def ambient_candidates(self, query: str, k: int) -> list[SearchHit]:
        """Pick the candidates the ambient recall hook spends its gate calls on.

        Not :meth:`search`: that verb ranks, because something reads its list
        in order; this one covers, because every slot is a gate call already
        paid for and the gate judges each candidate alone. So half the slots
        are reserved per half (:func:`retrieval.reserve`).

        Args:
            query: The incoming owner turn.
            k: Number of candidates (gate calls).

        Returns:
            Up to ``k`` hits, one per note.
        """
        return self._blended(query, k, reserve)

    def semantic(self, query: str, k: int) -> list[SearchHit]:
        """Search the meaning half alone, by cosine distance.

        Same self-heal and sweep as :meth:`search`.

        Args:
            query: The text to search for.
            k: Maximum number of chunks to return.

        Returns:
            The closest chunks first.
        """
        if k <= 0:
            return []
        with self._lock:
            return self._semantic(query, k) if self._prepare() else []

    def grep(self, query: str, k: int) -> list[SearchHit]:
        """Search the literal half alone, by BM25.

        Same self-heal and sweep as :meth:`search`. Unfiltered: asked for
        literal matches, the honest answer on a small vault is the weak ones.

        Args:
            query: The text to match; a single balanced ``"phrase"`` is matched
                as a phrase, anything else as OR-joined literal terms.
            k: Maximum number of chunks to return.

        Returns:
            The best-matching chunks first.
        """
        if k <= 0:
            return []
        with self._lock:
            return self._keyword(query, k) if self._prepare() else []

    def refresh(self) -> int:
        """Reconcile the index with the vault.

        Re-embeds only the notes whose mtime advanced and bytes changed, indexes
        new notes, and drops deleted ones. The manual counterpart to the
        in-search sweep: it always runs, ignoring ``auto_refresh`` and the
        throttle. Cheap, since an untouched note costs one ``stat``.

        Returns:
            How many notes were touched.
        """
        with self._lock:
            return self._sweep_now()

    def _blended(self, query: str, k: int, blend: Blend) -> list[SearchHit]:
        if k <= 0:
            return []
        with self._lock:
            if not self._prepare():
                return []
            return blend(
                self._semantic(query, k * _OVERSAMPLE),
                significant(self._keyword(query, k * _OVERSAMPLE)),
                k,
            )

    def _prepare(self) -> bool:
        """Self-heal and sweep; False when the index is empty (an empty vault)."""
        # Assumes the store lock is held.
        self._ensure()
        self._maybe_sweep()
        return store.count(self._open()) > 0

    def _semantic(self, query: str, k: int) -> list[SearchHit]:
        rows = store.nearest(self._open(), self._embed([query])[0], k)
        return [SearchHit(*row, SEMANTIC) for row in rows]

    def _keyword(self, query: str, k: int) -> list[SearchHit]:
        match = fts_query(query)
        if not match:
            return []
        return [
            SearchHit(*row, KEYWORD) for row in store.matching(self._open(), match, k)
        ]

    def _maybe_sweep(self) -> None:
        """Sweep on the read path unless config or the throttle skips it."""
        # Assumes the store lock is held.
        if not self._settings.auto_refresh or self._throttled():
            return
        self._sweep_now()
        # Only the automatic path stamps: the throttle window tracks the last
        # in-search sweep. A manual `refresh`/`reindex` deliberately does not
        # reset it — at worst one redundant (idempotent) sweep follows.
        self._stamp_path().write_text(repr(self._now()))

    def _sweep_now(self) -> int:
        """Run the mtime-gated reconcile; the store lock must be held."""
        conn = self._ensure()
        to_reindex, to_delete = heal.sweep_plan(
            self._vault, self._settings, heal.indexed_meta(conn)
        )
        for rel in to_delete:
            store.delete_note(conn, rel)
        for rel in to_reindex:
            self._reindex_note(rel)
        return len(to_reindex) + len(to_delete)

    def _throttled(self) -> bool:
        interval = self._settings.refresh_min_interval_s
        if interval <= 0:
            return False
        try:
            last = float(self._stamp_path().read_text())
        except (OSError, ValueError):
            return False  # no/garbled stamp — sweep and (re)write it
        return (self._now() - last) < interval

    def _stamp_path(self) -> Path:
        # Per-vault (keyed on the store name), so one vault's sweep never
        # throttles another sharing the same index home.
        return self._index_home / f"{self._store_name()}.sweep"

    def _ensure(self) -> sqlite3.Connection:
        """Open the store, rebuilding it when empty or built with another model."""
        conn = self._open()
        if (
            store.count(conn) == 0
            or store.built_with(conn) != self._settings.embed_model
        ):
            self.build()
            conn = self._open()
        return conn

    def _reindex_note(self, rel: str) -> None:
        store.delete_note(self._open(), rel)
        try:
            text = (self._vault / rel).read_text()
        except (OSError, UnicodeDecodeError):
            # Vanished between the sweep and here, or non-UTF-8: leave it
            # dropped rather than aborting the whole search; a later sweep
            # retries it. One bad note must never take down recall.
            return
        self._index_note(rel, text)

    def _index_note(self, rel: str, text: str) -> int:
        chunks = chunk_note(rel, text)
        if not chunks:
            return 0
        store.insert_note(
            self._open(),
            rel,
            chunks,
            self._embed([c.text for c in chunks]),
            (self._vault / rel).stat().st_mtime,
            heal.content_hash(text),
        )
        return len(chunks)

    def _embed(self, texts: list[str]) -> list[list[float]]:
        return embed(self._get_model(), texts)

    def _get_model(self) -> Any:
        if self._model is None:
            self._model = load_model(self._settings.embed_model)
        return self._model

    def _open(self) -> sqlite3.Connection:
        if self._db is None:
            try:
                self._db = store.connect(self._db_path())
            except sqlite3.DatabaseError:
                # Not a database: truncated, half-copied, or corrupted. This
                # would otherwise raise out of every verb *including* build,
                # leaving `reindex` (the documented recovery) equally broken.
                # Discard and start clean; the vault is the source of truth.
                for path in self._index_home.glob(f"{self._store_name()}.db*"):
                    path.unlink(missing_ok=True)
                self._db = store.connect(self._db_path())
        return self._db

    def _db_path(self) -> Path:
        return self._index_home / f"{self._store_name()}.db"

    def _store_name(self) -> str:
        digest = hashlib.sha256(str(self._vault.resolve()).encode()).hexdigest()
        return f"vault_{digest[:16]}"

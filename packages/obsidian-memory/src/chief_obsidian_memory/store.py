"""The SQLite store behind the index: schema, writes, and the two raw queries.

One file holds both retrieval halves — ``chunks_fts`` (FTS5) for literal text
and ``chunks_vec`` (sqlite-vec ``vec0``) for meaning — keyed by the ``chunks``
rowid. Every write here moves all three tables in a single transaction; that is
the whole sync guarantee of the single-store design, so the self-heal (which
reads only ``chunks``) never has to reconcile the halves against each other.

All SQL binds its values, ``MATCH`` input included. ``sqlite_vec`` is imported
inside the functions that need it so importing this module stays light.
"""

import logging
import sqlite3
from collections.abc import Sequence
from pathlib import Path

from chief_obsidian_memory.chunk import Chunk

# meta/chunks/fts only: ``chunks_vec`` needs the model's dimensionality, so
# :func:`reset` creates it once that is known.
_SCHEMA = """
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS chunks (
  id           INTEGER PRIMARY KEY,
  note_path    TEXT NOT NULL,
  heading      TEXT NOT NULL,
  text         TEXT NOT NULL,
  mtime        REAL NOT NULL,
  content_hash TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS chunks_by_note ON chunks(note_path);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, heading);
"""

Row = tuple[str, str, str, float]

logger = logging.getLogger(__name__)

# The only errors that mean the file itself is bad. Anything else ("database is
# locked", disk I/O, an extension that will not load) is a live problem that
# deleting the store would not fix, and could lose another process's write.
_CORRUPT = {sqlite3.SQLITE_CORRUPT, sqlite3.SQLITE_NOTADB}


def open_store(path: Path) -> sqlite3.Connection:
    """Open the store, replacing a file that is not a database or is corrupt.

    Args:
        path: The ``.db`` file.

    Returns:
        An open connection (see :func:`connect`).

    Raises:
        sqlite3.DatabaseError: For any failure other than a corrupt file.
    """
    try:
        return connect(path)
    except sqlite3.DatabaseError as exc:
        # The vault is the source of truth, so a bad file is rebuilt, not
        # repaired; otherwise it would break every verb including `reindex`.
        if getattr(exc, "sqlite_errorcode", 0) & 0xFF not in _CORRUPT:
            raise
        logger.warning("discarding corrupt memory index %s: %s", path, exc)
        discard(path)
        return connect(path)


def discard(path: Path) -> None:
    """Delete the store file and its WAL sidecars, if present.

    Args:
        path: The ``.db`` file.
    """
    for file in path.parent.glob(f"{path.name}*"):
        file.unlink(missing_ok=True)


def connect(path: Path) -> sqlite3.Connection:
    """Open the store at ``path``, loading sqlite-vec and creating the schema.

    Args:
        path: The ``.db`` file; its directory is created if missing.

    Returns:
        An open connection in WAL mode.

    Raises:
        sqlite3.DatabaseError: If the file exists but is not a database.
    """
    import sqlite_vec

    path.parent.mkdir(parents=True, exist_ok=True)
    # Thread-affine by default, which is safe only because every caller builds
    # its own VaultIndex in the thread that uses it (the ambient hook constructs
    # one inside its asyncio.to_thread worker).
    conn = sqlite3.connect(path)
    conn.enable_load_extension(True)
    sqlite_vec.load(conn)
    conn.enable_load_extension(False)
    # WAL: the CLI and the daemon hook open the same file from separate
    # processes (the store flock serializes their writes, not their reads).
    conn.execute("PRAGMA journal_mode=WAL")
    conn.executescript(_SCHEMA)
    return conn


def reset(conn: sqlite3.Connection, dim: int, embed_model: str) -> None:
    """Empty every table and recreate the vector one at ``dim`` columns.

    Args:
        conn: The store.
        dim: The embedding model's dimensionality.
        embed_model: The model name recorded so a later change forces a rebuild.
    """
    with conn:
        conn.execute("DELETE FROM chunks")
        conn.execute("DELETE FROM chunks_fts")
        conn.execute("DROP TABLE IF EXISTS chunks_vec")
        # dim is an int from len(); the column width cannot be a bound value.
        conn.execute(
            "CREATE VIRTUAL TABLE chunks_vec USING "
            f"vec0(embedding float[{int(dim)}] distance_metric=cosine)"
        )
        # Only the model name is recorded: chunks_vec's own column width
        # rejects a same-named model whose dimensionality changed.
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_model', ?)",
            (embed_model,),
        )


def insert_note(
    conn: sqlite3.Connection,
    rel: str,
    chunks: Sequence[Chunk],
    vectors: Sequence[list[float]],
    mtime: float,
    digest: str,
) -> None:
    """Write one note's chunks into all three tables in one transaction.

    Args:
        conn: The store.
        rel: The note's vault-relative path.
        chunks: The note's chunks.
        vectors: One embedding per chunk.
        mtime: The note's mtime when read.
        digest: The note's content hash.
    """
    from sqlite_vec import serialize_float32

    with conn:
        for chunk, vector in zip(chunks, vectors, strict=True):
            row_id = conn.execute(
                "INSERT INTO chunks(note_path, heading, text, mtime, content_hash) "
                "VALUES (?, ?, ?, ?, ?)",
                (rel, chunk.heading, chunk.text, mtime, digest),
            ).lastrowid
            conn.execute(
                "INSERT INTO chunks_fts(rowid, text, heading) VALUES (?, ?, ?)",
                (row_id, chunk.text, chunk.heading),
            )
            conn.execute(
                "INSERT INTO chunks_vec(rowid, embedding) VALUES (?, ?)",
                (row_id, serialize_float32(vector)),
            )


def delete_note(conn: sqlite3.Connection, rel: str) -> None:
    """Drop one note's rows from all three tables in one transaction.

    Args:
        conn: The store.
        rel: The note's vault-relative path.
    """
    with conn:
        ids = [
            (row[0],)
            for row in conn.execute("SELECT id FROM chunks WHERE note_path = ?", (rel,))
        ]
        # The virtual tables carry no foreign key, so their rows go explicitly.
        conn.executemany("DELETE FROM chunks_fts WHERE rowid = ?", ids)
        conn.executemany("DELETE FROM chunks_vec WHERE rowid = ?", ids)
        conn.execute("DELETE FROM chunks WHERE note_path = ?", (rel,))


def nearest(conn: sqlite3.Connection, vector: list[float], k: int) -> list[Row]:
    """The ``k`` chunks closest to ``vector``.

    Args:
        conn: The store.
        vector: The query embedding.
        k: How many rows to return.

    Returns:
        ``(note_path, heading, text, cosine similarity)`` rows, closest first.
    """
    from sqlite_vec import serialize_float32

    rows = conn.execute(
        "SELECT c.note_path, c.heading, c.text, v.distance "
        "FROM chunks_vec v JOIN chunks c ON c.id = v.rowid "
        "WHERE v.embedding MATCH ? AND k = ? ORDER BY v.distance",
        (serialize_float32(vector), k),
    ).fetchall()
    # vec0 is declared cosine, so distance maps back onto a similarity.
    return [(path, heading, text, 1.0 - dist) for path, heading, text, dist in rows]


def matching(conn: sqlite3.Connection, match: str, k: int) -> list[Row]:
    """The ``k`` chunks best matching an FTS5 expression, by BM25.

    Args:
        conn: The store.
        match: An FTS5 ``MATCH`` expression, bound as a parameter.
        k: How many rows to return.

    Returns:
        ``(note_path, heading, text, score)`` rows, best first; the score is
        BM25 negated, so higher is better.
    """
    rows = conn.execute(
        "SELECT chunks.note_path, chunks.heading, chunks.text, bm25(chunks_fts) "
        "FROM chunks_fts JOIN chunks ON chunks.id = chunks_fts.rowid "
        "WHERE chunks_fts MATCH ? ORDER BY bm25(chunks_fts) LIMIT ?",
        (match, k),
    ).fetchall()
    return [(path, heading, text, -rank) for path, heading, text, rank in rows]


def count(conn: sqlite3.Connection) -> int:
    """Count the indexed chunks.

    Args:
        conn: The store.

    Returns:
        The chunk count.
    """
    return int(conn.execute("SELECT count(*) FROM chunks").fetchone()[0])


def built_with(conn: sqlite3.Connection) -> str | None:
    """The embed model the stored vectors were built with.

    Args:
        conn: The store.

    Returns:
        The model name, or None for a store never built.
    """
    row = conn.execute("SELECT value FROM meta WHERE key = 'embed_model'").fetchone()
    return None if row is None else str(row[0])

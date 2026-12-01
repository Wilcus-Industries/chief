"""Hybrid retrieval: FTS5 keywords + sqlite-vec vectors, blended into one rank.

The motivating case is the rare proper noun, and it only reproduces *under
competition*. A four-note vault has nothing to crowd a match out, so semantic
search finds anything; a real vault has hundreds of similarly worded notes, and
the sentence embedding of a query whose one distinctive token is a project name
lands nearer a dozen of those than the note that actually names it. The
``crowded_vault`` fixture below is the smallest thing that reproduces that, and
``test_search_surfaces_a_rare_proper_noun_the_vector_half_loses`` is the feature.

The small shared ``vault`` and ``embedder`` fixtures (conftest) cover everything
that does not need scale.
"""

import os
import random
import sqlite3
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from chief_obsidian_memory import store
from chief_obsidian_memory.config import MemorySettings
from chief_obsidian_memory.index import VaultIndex
from chief_obsidian_memory.retrieval import (
    BOTH,
    KEYWORD,
    SEMANTIC,
    SearchHit,
    _ranked,
)

_INSTALL_SH = Path(__file__).parents[2] / "packages" / "obsidian-memory" / "install.sh"

# An invented token no note but one contains — a stand-in for the project
# names, people, and tools a personal vault is mostly made of.
_RARE = "Voxwell"

# One sentence per topic, so the crowded vault occupies a realistically
# structured embedding space rather than uniform noise. Every tenth note shares
# the target note's phrasing, which is what makes the vector half lose it.
_TOPICS = (
    "The raised beds get morning sun and the {} seedlings need deep watering.",
    "Called the plumber about the {} pipe under the kitchen sink again.",
    "Booked flights for the {} trip in March and paid the deposit.",
    "The {} recipe needs an hour of resting before the dough is workable.",
    "Renewed the {} insurance policy; the premium went up by a fifth.",
    "Practiced the {} scales for twenty minutes before the lesson.",
    "The car needs new {} tyres before the winter sets in properly.",
    "Read a chapter of the {} book on the train and took notes.",
    "Signed the {} agreement for the north wing of the house.",
    "Weekly shop: {} bread, milk, eggs, coffee, and a bag of oranges.",
)
_FILLERS = (
    "tomato copper spring sourdough home piano front history builders rye"
).split()


@pytest.fixture
def crowded_vault(tmp_path: Path) -> Path:
    """200 notes of plausible, repetitive vault prose plus one note that names
    ``_RARE`` once — the competition a rare token has to survive."""
    vault = tmp_path / "crowded"
    vault.mkdir()
    rnd = random.Random(7)  # deterministic: the ranking assertions depend on it
    for i in range(200):
        topic = _TOPICS[i % len(_TOPICS)]
        body = " ".join(topic.format(rnd.choice(_FILLERS)) for _ in range(4))
        (vault / f"n{i:03d}.md").write_text(f"# Note {i}\n\n{body}\n")
    (vault / "vendors.md").write_text(
        "# Vendors\n\n"
        + " ".join(_TOPICS[8].format(rnd.choice(_FILLERS)) for _ in range(3))
        + f" {_RARE} is doing the work. "
        + " ".join(_TOPICS[9].format(rnd.choice(_FILLERS)) for _ in range(3))
        + "\n"
    )
    return vault


def _index(vault: Path, embedder: Any, **kwargs: Any) -> VaultIndex:
    return VaultIndex(
        vault=vault,
        index_home=vault.parent / "index",
        settings=MemorySettings(**kwargs),
        model=embedder,
    )


# --- the motivating case ----------------------------------------------------


def test_search_surfaces_a_rare_proper_noun_the_vector_half_loses(
    crowded_vault: Path, embedder: Any
) -> None:
    index = _index(crowded_vault, embedder)
    index.build()
    query = f"what did we agree with {_RARE} about the north wing"

    # The vector half loses it outright: 200 notes share the query's ordinary
    # vocabulary, and a static embedding cannot make one unseen token carry a
    # whole sentence. At the ambient hook's slot count it is not close.
    assert all(hit.note_path != "vendors.md" for hit in index.semantic(query, k=4))

    # The literal half finds it instantly, and ranks it first by a clear BM25
    # margin over the notes that merely share the phrasing.
    literal = index.grep(query, k=5)
    assert literal[0].note_path == "vendors.md"
    assert literal[0].score > literal[1].score

    # Which is the whole point: the verb the agent and the ambient hook call
    # surfaces the note the vector half could not.
    hits = index.search(query, k=4)
    assert "vendors.md" in {hit.note_path for hit in hits}


def test_search_ranks_a_bare_rare_token_first(
    crowded_vault: Path, embedder: Any
) -> None:
    # Asked for the token alone, with nothing else to fuse on, the one note
    # containing it leads.
    index = _index(crowded_vault, embedder)
    index.build()
    assert index.search(_RARE, k=4)[0].note_path == "vendors.md"


def test_search_still_answers_a_conceptual_query(vault: Path, embedder: Any) -> None:
    # The keyword half must not cost the meaning half: a question sharing
    # almost no vocabulary with the note still lands on it.
    index = _index(vault, embedder)
    index.build()
    hits = index.search("water leaking through the ceiling when it rains", k=4)
    assert hits[0].note_path == "roof.md"


# --- blending ---------------------------------------------------------------


def test_a_note_found_by_both_halves_outranks_one_half(
    vault: Path, embedder: Any
) -> None:
    index = _index(vault, embedder)
    index.build()
    hits = index.search("heirloom tomato seedlings want deep watering", k=4)
    assert hits[0].source == BOTH
    assert hits[0].note_path == "tomatoes.md"
    # RRF sums both halves' contributions, so one-half notes rank below.
    single = [hit for hit in hits if hit.source != BOTH]
    assert all(hits[0].score > hit.score for hit in single)


def test_search_keeps_a_slot_for_the_best_literal_match(
    crowded_vault: Path, embedder: Any
) -> None:
    # The one correction to plain RRF, and deliberately the smallest that
    # works. Fusion ranks by position, so a plateau of notes sharing the
    # query's ordinary words out-scores the single note holding the rare term;
    # the best literal match therefore keeps the last slot when fusion drops
    # it. Reserving a *share* of the slots would also fix this case, at the
    # cost of evicting agreed-on notes from ordinary queries — see
    # test_search_does_not_spend_slots_on_the_keyword_half.
    index = _index(crowded_vault, embedder)
    index.build()
    query = f"what did we agree with {_RARE} about the north wing"
    assert index.grep(query, k=1)[0].note_path == "vendors.md"
    hits = index.search(query, k=4)
    assert hits[-1].note_path == "vendors.md"
    assert len(hits) == len({hit.note_path for hit in hits}) == 4


def test_search_costs_plain_fusion_at_most_one_slot(
    crowded_vault: Path, embedder: Any
) -> None:
    """The guarantee is bounded: it may displace one result, never a quota.

    This is the property that makes it the *small* correction. A policy that
    reserved a share of the slots for each half could displace several — and
    would do so on every query, including conceptual ones where the keyword
    half earned nothing.
    """
    index = _index(crowded_vault, embedder)
    index.build()
    for query in (
        "how much did the insurance go up",
        "when do I need to water the young plants",
        f"what did we agree with {_RARE} about the north wing",
    ):
        got = {hit.note_path for hit in index.search(query, k=4)}
        plain = {hit.note_path for hit in _plain_rrf(index, query, k=4)}
        assert len(plain - got) <= 1, query


def test_blending_drops_keyword_hits_that_are_only_noise(
    crowded_vault: Path, embedder: Any
) -> None:
    """A common-word query must not win a guaranteed slot for an arbitrary note.

    FTS5 clamps a zero IDF to 1e-6 rather than 0, so every note holding "the"
    still comes back with a fractionally positive BM25 score. Testing `> 0`
    filtered nothing, and `_fuse` then handed one of those notes the guaranteed
    literal slot on every conceptual query — tagged `[kw]` to a gate that has
    just been told an exact keyword match is strong evidence on its own.
    """
    index = _index(crowded_vault, embedder)
    index.build()
    # Every term ubiquitous: "the" is in 181 of the 201 notes, so its IDF is
    # negative and FTS5 clamps it. There is no literal signal to find here.
    query = "the"

    # grep still answers honestly: these are the literal matches it has.
    raw = index.grep(query, k=10)
    assert raw, "grep should still return its weak literal matches"
    assert max(hit.score for hit in raw) < 0.01, "expected clamp-noise scores"

    # Blending drops them, so no slot is spent on a note matched by nothing.
    assert all(hit.source != KEYWORD for hit in index.search(query, k=4))
    assert all(hit.source != KEYWORD for hit in index.ambient_candidates(query, k=4))


def test_a_malformed_quoted_query_does_not_raise(vault: Path, embedder: Any) -> None:
    """Owner chat text reaches this parser through the ambient hook.

    "Starts and ends with a quote" also describes `"a" OR "` (FTS5 syntax, an
    unterminated string) and `"foo": "bar"` (a column filter for a column that
    does not exist). Both used to escape as sqlite3.OperationalError — killing
    recall for that turn, and an uncaught traceback on the CLI.
    """
    index = _index(vault, embedder)
    index.build()
    for query in ('"a" OR "', '"foo": "bar"', '"unbalanced', '"a" AND "b" OR "'):
        index.grep(query, k=3)
        index.search(query, k=3)
        index.ambient_candidates(query, k=3)
    # The balanced single phrase still passes through as a phrase query.
    assert index.grep('"cracked and need replacing"', k=5)


def test_narrow_verbs_and_blends_handle_degenerate_k(
    vault: Path, embedder: Any
) -> None:
    index = _index(vault, embedder)
    index.build()
    for k in (0, -1):
        assert index.search("roof", k) == []
        assert index.grep("roof", k) == []
        assert index.semantic("roof", k) == []
        assert index.ambient_candidates("roof", k) == []


def test_search_at_k_1_keeps_the_fusion_winner_over_the_literal_slot(
    crowded_vault: Path, embedder: Any
) -> None:
    # The query where the reserved literal slot fires at k=4: at k=1 it must
    # not evict the fusion winner — that would make `search --k 1` a slower
    # `grep --k 1`.
    index = _index(crowded_vault, embedder)
    index.build()
    query = f"what did we agree with {_RARE} about the north wing"
    assert index.grep(query, k=1)[0].note_path == "vendors.md"
    top = index.search(query, k=1)
    assert len(top) == 1
    assert top[0].note_path == _plain_rrf(index, query, k=1)[0].note_path
    assert top[0].note_path != "vendors.md"


def test_a_corrupt_store_is_rebuilt_rather_than_raising(
    vault: Path, embedder: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """State is one file now, so a corrupt one must not break `reindex` too.

    Before, `executescript` on non-database bytes raised out of every verb
    including build — leaving the recovery step SKILL.md and INSTALL.md both
    name as the fix equally broken, with no in-product way back.
    """
    index = _index(vault, embedder)
    index.build()
    index._open().close()
    index._db = None
    index._db_path().write_bytes(b"this is not a database, it is garbage\n")

    hits = index.search("water leaking through the ceiling", k=3)
    assert hits and hits[0].note_path == "roof.md"
    assert "discarding corrupt memory index" in caplog.text


def test_reindex_recovers_a_store_damaged_past_its_header(
    vault: Path, embedder: Any
) -> None:
    # The header still reads as SQLite, so the store opens; the damage only
    # shows when a table is touched. reindex is the documented recovery, so it
    # must start from a fresh file rather than emptying tables in place.
    index = _index(vault, embedder)
    index.build()
    index._open().close()
    index._db = None
    db = index._db_path()
    size = db.stat().st_size
    assert size > 3 * 4096
    with db.open("r+b") as handle:
        handle.seek(4096)
        handle.write(b"\xff" * (size - 4096))

    assert index.build() > 0
    hits = index.search("water leaking through the ceiling", k=3)
    assert hits and hits[0].note_path == "roof.md"


def test_a_locked_store_raises_and_is_never_deleted(
    vault: Path, embedder: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Only a file that is not a database, or is corrupt, is discarded. A busy
    # store is another process mid-write: deleting it would lose its work.
    index = _index(vault, embedder)
    index.build()
    index._open().close()
    index._db = None

    def locked(path: Path) -> Any:
        error = sqlite3.OperationalError("database is locked")
        error.sqlite_errorcode = sqlite3.SQLITE_BUSY  # type: ignore[attr-defined]
        raise error

    monkeypatch.setattr(store, "connect", locked)
    with pytest.raises(sqlite3.OperationalError, match="locked"):
        index.search("roof", k=3)
    assert index._db_path().is_file()


def _plain_rrf(index: VaultIndex, query: str, k: int) -> list[SearchHit]:
    """What unguaranteed reciprocal-rank fusion alone would have returned."""
    ranked: list[SearchHit] = _ranked(
        index.semantic(query, k * 3), index.grep(query, k * 3)
    )
    return ranked[:k]


def test_search_dedups_by_note_path(vault: Path, embedder: Any) -> None:
    # roof.md has two headings ("Roof repair", "Budget") and both match this
    # query, but one note may only ever occupy one result slot.
    index = _index(vault, embedder)
    index.build()
    hits = index.search("roof repair budget dollars this autumn", k=4)
    paths = [hit.note_path for hit in hits]
    assert "roof.md" in paths
    assert len(paths) == len(set(paths))


# --- ambient slots: coverage, not ranking ----------------------------------


def test_ambient_candidates_reserve_slots_for_both_halves(
    crowded_vault: Path, embedder: Any
) -> None:
    # The hook's slots are gate calls already paid for, so they buy coverage
    # rather than a ranked list: the literal half is represented even when the
    # vector half would out-fuse it everywhere.
    index = _index(crowded_vault, embedder)
    index.build()
    hits = index.ambient_candidates(
        f"what did we agree with {_RARE} about the north wing", k=4
    )
    assert len(hits) == 4
    assert "vendors.md" in {hit.note_path for hit in hits}
    assert any(hit.source in (KEYWORD, BOTH) for hit in hits)
    assert any(hit.source in (SEMANTIC, BOTH) for hit in hits)


def test_ambient_candidates_backfill_when_dedup_collapses_a_slot(
    vault: Path, embedder: Any
) -> None:
    # Both halves agree on the same notes here, so the reserved slots collapse
    # on dedup; the freed slots must be spent, not dropped — every one is a
    # gate call the hook already paid for.
    index = _index(vault, embedder)
    index.build()
    paths = [
        hit.note_path for hit in index.ambient_candidates("roof repair budget", k=4)
    ]
    assert len(paths) == 4
    assert len(paths) == len(set(paths))


def test_ambient_candidates_cannot_exceed_the_notes_that_exist(
    vault: Path, embedder: Any
) -> None:
    index = _index(vault, embedder)
    index.build()
    paths = [hit.note_path for hit in index.ambient_candidates("roof", k=10)]
    assert len(paths) == len(set(paths)) == 4


def test_search_cannot_exceed_the_notes_that_exist(vault: Path, embedder: Any) -> None:
    # Four in-scope notes: asking for more slots than the vault can fill
    # returns what exists rather than repeating a note to pad.
    index = _index(vault, embedder)
    index.build()
    paths = [hit.note_path for hit in index.search("roof", k=10)]
    assert len(paths) == len(set(paths)) == 4


# --- one store, one transaction ---------------------------------------------


def test_sweep_reconciles_the_keyword_and_vector_halves_together(
    vault: Path, embedder: Any
) -> None:
    # The single-store bet: a note added, edited, or deleted moves all three
    # tables in one transaction, so the halves cannot drift apart — and the
    # self-heal, which reads only `chunks`, stays able to repair either.
    index = _index(vault, embedder)
    index.build()
    assert _aligned(index)

    (vault / "vendors.md").write_text(
        f"# {_RARE}\n\nSigned the {_RARE} agreement for the north wing.\n"
    )
    assert index.refresh() >= 1
    assert _aligned(index)
    assert index.grep(_RARE, k=5)[0].note_path == "vendors.md"

    (vault / "vendors.md").unlink()
    assert index.refresh() >= 1
    assert _aligned(index)
    assert index.grep(_RARE, k=5) == []


def test_changing_the_embed_model_forces_a_rebuild(vault: Path, embedder: Any) -> None:
    # Before, a changed embed_model silently answered with garbage until
    # someone ran a manual reindex. meta records the model the vectors were
    # built with, so a mismatch rebuilds on the next entry point instead.
    index = _index(vault, embedder)
    index.build()
    conn = index._open()
    with conn:
        conn.execute(
            "INSERT OR REPLACE INTO meta(key, value) VALUES ('embed_model', ?)",
            ("some/other-model",),
        )

    hits = index.search("water leaking through the ceiling", k=4)
    assert hits and hits[0].note_path == "roof.md"
    # The rebuild starts a fresh file, so read through the index's connection.
    stored = (
        index._open()
        .execute("SELECT value FROM meta WHERE key = 'embed_model'")
        .fetchone()[0]
    )
    assert stored == MemorySettings().embed_model


def test_the_store_is_one_sqlite_file_outside_the_vault(
    vault: Path, embedder: Any
) -> None:
    index = _index(vault, embedder)
    index.build()
    assert index._db_path().is_file()
    assert index._db_path().parent == vault.parent / "index"
    assert list(vault.rglob("*.db")) == []


# --- lock coverage for the new verbs ----------------------------------------


def test_grep_and_semantic_take_the_lock_and_self_heal(
    vault: Path, tmp_path: Path, embedder: Any
) -> None:
    # Every public verb holds the store flock, and each self-heals an empty
    # index by building it (re-entering the lock rather than deadlocking).
    fresh = VaultIndex(
        vault=vault,
        index_home=tmp_path / "idx",
        settings=MemorySettings(),
        model=embedder,
    )
    assert fresh.grep("leaking roof in the rain", k=3)
    assert (tmp_path / "idx" / ".lock").exists()
    other = VaultIndex(
        vault=vault,
        index_home=tmp_path / "idx2",
        settings=MemorySettings(),
        model=embedder,
    )
    assert other.semantic("leaking roof in the rain", k=3)


# --- FTS5 query construction ------------------------------------------------


def test_grep_survives_punctuation_and_matches_a_whole_sentence(
    vault: Path, embedder: Any
) -> None:
    # Terms are OR-joined and individually quoted: a full sentence still
    # matches (FTS5 defaults to AND) and vault punctuation never becomes FTS5
    # syntax — an unquoted `-` or `"` is a query error, not a search.
    index = _index(vault, embedder)
    index.build()
    assert index.grep('the roof -- "leaks" when it rains!', k=5)
    assert index.grep("!!!", k=5) == []


def test_grep_treats_a_quoted_query_as_a_phrase(vault: Path, embedder: Any) -> None:
    index = _index(vault, embedder)
    index.build()
    assert index.grep('"cracked and need replacing"', k=5)
    assert index.grep('"replacing need and cracked"', k=5) == []


def test_fts5_syntax_in_queries_and_titles_stays_plain_words(
    vault: Path, embedder: Any
) -> None:
    """Query text is bound and every term quoted, so FTS5 operators are words.

    Each query below would mean something else as raw FTS5 — a column filter, a
    prefix match, a leading NOT (a syntax error) — and the assertions pin that
    none of those meanings apply. The note's own title carries the same syntax
    and must index and match like any other text.
    """
    (vault / "ops.md").write_text(
        '# NOT a "quoted" AND/OR NEAR(x, y) heading:* ^start\n\n'
        'Zephyrine keeps the ledger; it\'s -- "odd" * stuff.\n'
    )
    index = _index(vault, embedder)
    index.build()

    def paths(query: str) -> set[str]:
        return {hit.note_path for hit in index.grep(query, k=10)}

    # Raw `heading:Zephyrine` would search only the heading column and miss.
    assert "ops.md" in paths("heading:Zephyrine")
    # Raw `NOT Zephyrine` is a syntax error; quoted, both are plain terms.
    assert "ops.md" in paths("NOT Zephyrine")
    # Raw `Zephyr*` is a prefix match; quoted, it is the absent word "zephyr".
    assert paths("Zephyr*") == set()
    # The title's operator words are searchable text.
    assert "ops.md" in paths("NEAR")
    for query in ("NEAR(roof leaking)", "^roof", "it's \"odd", "roof AND NOT"):
        index.grep(query, k=3)
        index.search(query, k=3)
        index.ambient_candidates(query, k=3)


# --- upgrade from the chromadb index ----------------------------------------


def test_an_old_chromadb_index_home_neither_crashes_nor_blocks_recall(
    vault: Path, embedder: Any
) -> None:
    # A box upgrading from the chromadb release still has chroma's files in the
    # same index home. The new store is its own `vault_<hash>.db`, so it never
    # opens them: the first search builds the SQLite store beside them.
    home = vault.parent / "index"
    (home / "3f2a9c1e-0000-4000-8000-000000000000").mkdir(parents=True)
    (home / "3f2a9c1e-0000-4000-8000-000000000000" / "data_level0.bin").write_bytes(
        b"\0" * 64
    )
    (home / "chroma.sqlite3").write_bytes(b"SQLite format 3\0 not ours")
    index = _index(vault, embedder)
    (home / f"{index._store_name()}.sweep").write_text("9e99")  # old stamp

    hits = index.search("water leaking through the ceiling", k=3)
    assert hits and hits[0].note_path == "roof.md"
    assert index._db_path().is_file()
    assert (home / "chroma.sqlite3").read_bytes().endswith(b"not ours")


# --- install guard ----------------------------------------------------------


def test_install_aborts_loudly_without_sqlite_extension_loading(
    tmp_path: Path,
) -> None:
    # A Python whose sqlite3 has no enable_load_extension, simulated by a
    # stand-in module shadowing the stdlib one; `uv run python` is a shim.
    fake = tmp_path / "fake"
    fake.mkdir()
    (fake / "sqlite3.py").write_text(
        "class OperationalError(Exception):\n    pass\n\n\n"
        "class _Conn:\n    def execute(self, *args):\n        return self\n\n\n"
        "def connect(*args):\n    return _Conn()\n"
    )
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    shim = bin_dir / "uv"
    shim.write_text(f'#!/bin/sh\nshift 2\nexec "{sys.executable}" "$@"\n')
    shim.chmod(0o755)
    work = tmp_path / "repo"
    work.mkdir()

    result = subprocess.run(
        ["bash", str(_INSTALL_SH)],
        cwd=work,
        env={
            **os.environ,
            "PATH": f"{bin_dir}:{os.environ['PATH']}",
            "PYTHONPATH": str(fake),
            "VAULT_PATH": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 1
    assert "extension loading" in result.stderr
    assert "aborting" in result.stderr
    assert list(work.iterdir()) == []  # failed before touching anything


def _aligned(index: VaultIndex) -> bool:
    """True when all three tables hold a row per chunk — no half-written note."""
    conn = index._open()
    counts = {
        table: conn.execute(f"SELECT count(*) FROM {table}").fetchone()[0]
        for table in ("chunks", "chunks_fts", "chunks_vec")
    }
    return len(set(counts.values())) == 1 and counts["chunks"] > 0

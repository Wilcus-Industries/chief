"""Pure ranking and query construction, on made-up hit lists (no store)."""

from chief_obsidian_memory.retrieval import (
    _MAX_TERMS,
    KEYWORD,
    SEMANTIC,
    SearchHit,
    fts_query,
    fuse,
    reserve,
)


def _hits(paths: str, source: str) -> list[SearchHit]:
    return [SearchHit(p, "h", "t", 1.0 - i / 100, source) for i, p in enumerate(paths)]


def _paths(hits: list[SearchHit]) -> list[str]:
    return [hit.note_path for hit in hits]


# --- fts_query bounds -------------------------------------------------------


def test_fts_query_dedupes_terms_case_insensitively() -> None:
    assert fts_query("Roof roof ROOF leak roof") == '"roof" OR "leak"'
    assert fts_query("the " * 5000) == '"the"'


def test_fts_query_caps_the_number_of_terms() -> None:
    # FTS5 cost grows with the term count; a pasted essay must not stall the
    # hook while it holds the store lock.
    expression = fts_query(" ".join(f"w{i}" for i in range(2000)))
    assert expression.count(" OR ") == _MAX_TERMS - 1
    assert expression.startswith('"w0" OR "w1"')


def test_an_oversized_phrase_falls_back_to_capped_terms() -> None:
    phrase = '"' + " ".join(f"w{i}" for i in range(2000)) + '"'
    assert fts_query(phrase).count(" OR ") == _MAX_TERMS - 1
    # A normal phrase still passes through as a phrase.
    assert fts_query('"cracked and need replacing"') == '"cracked and need replacing"'


# --- fuse: RRF plus one reserved literal slot -------------------------------


def test_fuse_gives_the_top_literal_the_last_slot_displacing_one() -> None:
    # Notes a-d are found by both halves, so they out-fuse z, the only note
    # holding the rare term; z takes the last slot and displaces d alone.
    semantic = _hits("abcde", SEMANTIC)
    keyword = _hits("zabcd", KEYWORD)
    assert _paths(fuse(semantic, keyword, 4)) == ["a", "b", "c", "z"]


def test_fuse_leaves_the_ranking_alone_when_the_literal_already_placed() -> None:
    semantic = _hits("abcde", SEMANTIC)
    keyword = _hits("bxyz", KEYWORD)
    assert _paths(fuse(semantic, keyword, 4)) == ["b", "a", "x", "c"]


def test_fuse_at_k_1_keeps_the_fusion_winner() -> None:
    assert _paths(fuse(_hits("abcde", SEMANTIC), _hits("zabcd", KEYWORD), 1)) == ["a"]


# --- reserve: half the slots per half ----------------------------------------


def test_reserve_splits_slots_between_the_halves() -> None:
    # Fusion would spend every slot on the notes both halves agree on (c-f);
    # reserve keeps two for the meaning half's own best (a, b).
    semantic = _hits("abcdef", SEMANTIC)
    keyword = _hits("cdefxy", KEYWORD)
    assert set(_paths(fuse(semantic, keyword, 4))) == set("cdef")
    assert set(_paths(reserve(semantic, keyword, 4))) == set("abcd")


def test_reserve_backfills_a_slot_dedup_collapsed() -> None:
    semantic = _hits("abcdef", SEMANTIC)
    keyword = _hits("abx", KEYWORD)
    assert set(_paths(reserve(semantic, keyword, 4))) == set("abxc")


def test_reserve_at_k_1_gives_the_slot_to_the_literal_half() -> None:
    assert _paths(reserve(_hits("abc", SEMANTIC), _hits("xyz", KEYWORD), 1)) == ["x"]

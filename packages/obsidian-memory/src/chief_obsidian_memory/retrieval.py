"""Ranking and query construction: the pure half of retrieval.

No database, no vault, no I/O — the functions that turn two ranked lists into
one answer, and a natural-language query into an FTS5 expression. Split out of
``index.py`` because the choices here — how fusion is corrected, what counts as
a real keyword match — are the ones most likely to be revisited.
"""

import re
from typing import NamedTuple

# Which half of the index produced a hit. Carried through to the relevance gate
# and the CLI, so a literal match is judged on its own merits rather than as a
# weak vector neighbour.
SEMANTIC = "sem"
KEYWORD = "kw"
BOTH = "both"

# ponytail: the standard RRF constant; tune only if fusion visibly misranks.
_RRF_K = 60

# Below this, a BM25 score is noise rather than a match. FTS5 clamps a term's
# IDF to 1e-6 instead of 0 (fts5_aux.c), so a chunk matching only ubiquitous
# words — every note holding "the" against an OR-joined sentence — still scores
# fractionally above zero, and a `> 0` test would keep every one of them.
# Measured, the two populations sit orders of magnitude apart: real matches
# score 3e-1 to 5e0, pure clamp noise 1e-6 to 3e-6 whatever the vault size.
_BM25_FLOOR = 1e-4

_TERM = re.compile(r"\w+")

# FTS5's cost grows with the term count (measured: seconds past the hook's
# timeout for a pasted essay), and the hook holds the store lock meanwhile.
# ponytail: keeps the FIRST 64 distinct words, so a rare word late in a long
# message (a name in a pasted email's signature) never reaches FTS5. Upgrade
# path: pick the 64 rarest terms by doc count from an fts5vocab table.
_MAX_TERMS = 64


class SearchHit(NamedTuple):
    """One search result.

    The note it came from, its heading, the chunk text, a score (higher is
    better), and which half of the index found it (:data:`SEMANTIC`,
    :data:`KEYWORD` or :data:`BOTH`).
    """

    note_path: str
    heading: str
    text: str
    score: float
    # No default: the gate weighs this label, so an omission must be a type
    # error rather than a silent claim that a keyword hit matched by meaning.
    source: str


def fts_query(query: str) -> str:
    """Turn a natural-language query into an FTS5 ``MATCH`` expression.

    Terms are OR-joined rather than FTS5's default AND, so a whole sentence
    still matches; BM25's rarity weighting then does the selecting. Each term
    is a run of word characters, double-quoted, so no query text can become
    FTS5 syntax (``NOT``, ``NEAR``, ``col:``, ``*``, ``^``, quotes) and change
    what is searched for. Terms are lowercased (the tokenizer folds case
    anyway), deduplicated, and capped at the first 64.

    Args:
        query: Free text; a single balanced ``"phrase"`` of at most 64 words
            passes through as an exact-sequence query.

    Returns:
        The expression, or ``""`` when the query holds no terms.
    """
    stripped = query.strip()
    terms = list(dict.fromkeys(term.lower() for term in _TERM.findall(stripped)))
    # The balance check is the whole safety property: "starts and ends with a
    # quote" also describes `"a" OR "` and `"foo": "bar"`, which are FTS5 syntax
    # and a syntax error, and this text arrives from owner chat via the hook.
    if (
        len(stripped) > 1
        and stripped.startswith('"')
        and stripped.endswith('"')
        and stripped.count('"') == 2
        and len(_TERM.findall(stripped)) <= _MAX_TERMS
    ):
        return stripped
    return " OR ".join(f'"{term}"' for term in terms[:_MAX_TERMS])


def significant(hits: list[SearchHit]) -> list[SearchHit]:
    """Keep the literal hits carrying real signal, for the blended verbs only.

    A chunk that matched nothing but ubiquitous words is not evidence, and
    letting one through costs more than a missed hit: :func:`fuse` guarantees
    the top literal match a slot, and the relevance gate is told an exact
    keyword match is strong on its own.

    Args:
        hits: Keyword hits, scored as negated BM25.

    Returns:
        The hits scoring at or above the noise floor, order kept.
    """
    return [hit for hit in hits if hit.score >= _BM25_FLOOR]


def fuse(
    semantic: list[SearchHit], keyword: list[SearchHit], k: int
) -> list[SearchHit]:
    """Rank notes by reciprocal-rank fusion, keeping a slot for the best literal.

    RRF ranks by *position*, which discards how decisive a BM25 match was. A
    vault of similarly worded notes hands both halves a plateau of near-misses
    carrying the query's ordinary words, and they out-fuse the single note that
    holds the rare proper noun. So the best literal match takes the last slot
    when fusion would have dropped it — the smallest correction that fixes the
    case; it displaces at most one fused result.

    Args:
        semantic: Meaning-half hits, best first.
        keyword: Literal-half hits, best first.
        k: Number of notes to return.

    Returns:
        Up to ``k`` hits, one per note, scored by RRF.
    """
    if k <= 0:
        return []
    ranked = _ranked(semantic, keyword)
    top = _dedup(keyword)[:1]
    # At k == 1 the guarantee would evict the fusion winner outright and make
    # search a slower grep, so it needs a slot to spare.
    if k > 1 and top and all(hit.note_path != top[0].note_path for hit in ranked[:k]):
        # Last slot, not first: fusion's ordering is still the better guide for
        # everything it did rank, and this note is here on one half's word.
        literal = [hit for hit in ranked if hit.note_path == top[0].note_path]
        return ranked[: k - 1] + literal[:1]
    return ranked[:k]


def reserve(
    semantic: list[SearchHit], keyword: list[SearchHit], k: int
) -> list[SearchHit]:
    """Pick ``k`` notes with half the slots reserved for each half, RRF-ordered.

    The ambient hook's policy: these are gate calls, already paid for, so
    coverage beats a finely ordered list, and a strong vector query cannot take
    every slot and leave the literal half unrepresented. When dedup collapses a
    reserved slot the freed one is backfilled from whichever half still has
    candidates.

    Args:
        semantic: Meaning-half hits, best first.
        keyword: Literal-half hits, best first.
        k: Number of notes to return.

    Returns:
        Up to ``k`` hits, one per note, highest RRF score first.
    """
    if k <= 0:
        return []
    picked: dict[str, None] = {}  # insertion-ordered: score ties keep pick order

    def take(hits: list[SearchHit], upto: int) -> None:
        for hit in _dedup(hits):
            if len(picked) >= upto:
                return
            picked.setdefault(hit.note_path)

    # Floor division: at k == 1 the single slot belongs to the literal half,
    # the half this function exists to protect.
    take(semantic, k // 2)
    take(keyword, k)
    take(semantic, k)
    ranked = {hit.note_path: hit for hit in _ranked(semantic, keyword)}
    return sorted((ranked[path] for path in picked), key=lambda hit: -hit.score)


def _ranked(semantic: list[SearchHit], keyword: list[SearchHit]) -> list[SearchHit]:
    """Every note either half found, RRF-scored and provenance-tagged, best first."""
    scores, sources = _rrf(semantic, keyword)
    best: dict[str, SearchHit] = {}
    for hit in _dedup(semantic) + _dedup(keyword):
        best.setdefault(hit.note_path, hit)
    tagged = [
        hit._replace(score=scores[path], source=_source(sources[path]))
        for path, hit in best.items()
    ]
    return sorted(tagged, key=lambda hit: -hit.score)


def _dedup(hits: list[SearchHit]) -> list[SearchHit]:
    """Keep each note's best-ranked chunk: one note may fill one slot."""
    best: dict[str, SearchHit] = {}
    for hit in hits:
        best.setdefault(hit.note_path, hit)
    return list(best.values())


def _rrf(
    semantic: list[SearchHit], keyword: list[SearchHit]
) -> tuple[dict[str, float], dict[str, set[str]]]:
    """Score notes by ``Σ 1/(60 + rank)`` over both halves, with who found each."""
    # Rank-based, so the halves' incomparable scales (cosine vs BM25) never
    # need normalizing, and a note both halves found outranks a one-half note.
    scores: dict[str, float] = {}
    sources: dict[str, set[str]] = {}
    for source, hits in ((SEMANTIC, semantic), (KEYWORD, keyword)):
        for rank, hit in enumerate(_dedup(hits), start=1):
            scores[hit.note_path] = scores.get(hit.note_path, 0.0) + 1 / (_RRF_K + rank)
            sources.setdefault(hit.note_path, set()).add(source)
    return scores, sources


def _source(found_by: set[str]) -> str:
    return BOTH if len(found_by) > 1 else next(iter(found_by))

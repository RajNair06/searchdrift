"""Deterministic scoring: compare vendor results to a question's gold answer.

Rules are locked in docs/entities/Question.md §5 and docs/entities/Score.md §4.

This module has two layers:
1. Canonicalisation: make "the same thing" compare equal.
   - Text: normalize_text() + mentions() for entity questions.
   - URLs: canonical_url() + url_matches() for URL questions.
2. Scoring: score_results() grades one trial: precision / recall / F1, ranking
   quality (reciprocal rank, nDCG@5) and how much text the reader must read.

Everything here is a pure function: same input → same output, no I/O.
That is what makes a score reproducible.
"""

import re
import unicodedata
from dataclasses import dataclass
from math import log2
from urllib.parse import parse_qsl, urlencode, urlsplit

from searchdrift.enums import ScoringUnit
from searchdrift.vendors.types import SearchResult

# Characters of result text searched for entities (after normalisation).
# Same for every vendor; see Score.md §4.1. Changing it changes scores, and
# shows up in Run.code_version.
TEXT_LIMIT = 500

# nDCG looks at the results ranked 1 to this. Part of the metric's name
# (ndcg_at_5), so it is a constant and not the run's k.
NDCG_DEPTH = 5

# ---------------------------------------------------------------------------
# Text (entity questions)
# ---------------------------------------------------------------------------

# Any character that is not a letter, digit, underscore or whitespace.
_PUNCTUATION = re.compile(r"[^\w\s]")
_WHITESPACE = re.compile(r"\s+")


def normalize_text(text: str) -> str:
    """Normalise text so that equal words compare equal.

    Steps, in order:
    1. NFKC: one form per character ("ﬁ" → "fi", full-width "Ｐ" → "P").
    2. casefold: case-insensitive, stronger than lower() ("ß" → "ss").
    3. Punctuation → space: "van Rossum," → "van rossum ", "Node.js" → "node js".
    4. Collapse runs of whitespace to one space, strip the ends.
    """
    text = unicodedata.normalize("NFKC", text)
    text = text.casefold()
    # A space, not "": deleting would glue words ("end.Start" → "endstart").
    text = _PUNCTUATION.sub(" ", text)
    text = _WHITESPACE.sub(" ", text)
    return text.strip()


def mentions(normalized_text: str, alias: str) -> bool:
    """True if the alias appears in the text as whole words.

    Both sides are normalised the same way, so after normalize_text() every
    word is separated by exactly one space. Padding both with spaces turns
    "whole word" into a plain substring check: " go " is not in " good ".

    Args:
        normalized_text: text already passed through normalize_text()
            (done once per result, not once per alias).
        alias: a gold alias as written in the gold set (normalised here).
    """
    alias_n = normalize_text(alias)
    if not alias_n:
        # An alias of only punctuation ("++") must never match everything.
        return False
    return f" {alias_n} " in f" {normalized_text} "


# ---------------------------------------------------------------------------
# URLs (url questions)
# ---------------------------------------------------------------------------


def canonical_url(url: str) -> str:
    """Reduce a URL to the parts that identify the page.

    URL anatomy (RFC 3986): scheme://host:port/path?query#fragment

    Kept:    host (lowercased), port, path (case kept), query (minus tracking)
    Dropped: scheme, "www.", fragment, utm_* parameters, trailing "/"

    Examples:
        "https://www.Python.org/about/#history" → "python.org/about"
        "python.org/about?utm_source=x&page=2"  → "python.org/about?page=2"
    """
    url = url.strip()
    # Without "//", urlsplit reads "python.org/about" as a path with no host.
    if "://" not in url:
        url = "//" + url
    parts = urlsplit(url)

    host = parts.netloc.lower()  # hosts are case-insensitive (RFC 3986 §3.2.2)
    if host.startswith("www."):
        host = host[4:]

    # Paths ARE case-sensitive on most servers: keep the case.
    path = parts.path.rstrip("/")

    # Drop tracking parameters; keep the others in their original order.
    query_pairs = [
        (key, value)
        for key, value in parse_qsl(parts.query, keep_blank_values=True)
        if not key.lower().startswith("utm_")
    ]
    query = urlencode(query_pairs)

    # The fragment (#...) is never sent to the server: same page.
    return host + path + (f"?{query}" if query else "")


def url_matches(result_url: str, gold_item: dict) -> bool:
    """True if a result URL matches one gold URL item.

    gold_item: {"url": "...", "match": "exact" | "prefix"}; "match" is
    optional and defaults to "exact".

    - exact:  the canonical URLs are equal.
    - prefix: the result is the gold page or any page under its path.
      The query string is ignored, and the prefix must end at a "/",
      so "/docs" matches "/docs/intro" but not "/docsearch".
    """
    result = canonical_url(result_url)
    gold = canonical_url(gold_item["url"])

    if gold_item.get("match", "exact") == "exact":
        return result == gold

    result_page = result.split("?", 1)[0]
    gold_page = gold.split("?", 1)[0]
    return result_page == gold_page or result_page.startswith(gold_page + "/")


# ---------------------------------------------------------------------------
# Scoring one trial
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ScoreResult:
    """The grade of one trial (one row of the Score table, without ids).

    matched_gold:   indexes into the question's gold list that were found.
    relevant_ranks: vendor ranks of the results that were relevant.
    Both are kept as evidence: a human can check a grade, and week 5 can
    explain why a question's score moved.

    reciprocal_rank: 1 / rank of the first relevant result, 0 if none.
        hit@k is not a field: it is exactly "reciprocal_rank >= 1/k".
    ndcg_at_5:       are the gold items found early? See _ndcg().
    context_chars:   characters of title + text in the whole response, uncut:
        what an app pays its LLM to read.
    chars_to_answer: the same, counted from the top to the end of the first
        relevant result. None if there is none.
    """

    precision: float
    recall: float
    f1: float
    matched_gold: tuple[int, ...]
    relevant_ranks: tuple[int, ...]
    reciprocal_rank: float
    ndcg_at_5: float
    context_chars: int
    chars_to_answer: int | None


def entity_text(result: SearchResult, text_limit: int = TEXT_LIMIT) -> str:
    """The normalised text searched for entities: title + first N chars of text.

    The cut happens AFTER normalisation, so the same text always gives the
    same cut. If the cut lands inside a word, that partial word is dropped:
    "good" cut to "go" must not match the alias "Go".
    """
    text = normalize_text(result.text)
    if len(text) > text_limit:
        cut = text[:text_limit]
        if text[text_limit] != " ":
            # Cut is mid-word: drop the partial last word.
            cut = cut.rsplit(" ", 1)[0] if " " in cut else ""
        text = cut
    return f"{normalize_text(result.title)} {text}".strip()


def _full_texts(results: list[SearchResult]) -> list[str]:
    """Each result's whole title + text, normalised.

    One text per result: glued together, the end of one text and the start of
    the next could form a name that no page contains.
    """
    return [f"{normalize_text(r.title)} {normalize_text(r.text)}" for r in results]


def constraint_coverage(
    results: list[SearchResult], gold: list[dict], constraints: list[dict]
) -> float:
    """Share of a question's constraints that the results give evidence for.

    Evidence = ONE result that mentions both a gold answer and one of the
    constraint's aliases. In two different results they prove nothing: "MIT
    License" on a page about another tool says nothing about our answer.

    Words, not meaning: "is not under the MIT License" counts too. Uncut,
    like answer_in_text().
    """
    about_answer = [
        text
        for text in _full_texts(results)
        if any(mentions(text, alias) for item in gold for alias in item["aliases"])
    ]
    met = [
        any(mentions(text, alias) for text in about_answer for alias in constraint["aliases"])
        for constraint in constraints
    ]
    return sum(met) / len(met)


def constraints_in_one_result(
    results: list[SearchResult], gold: list[dict], constraints: list[dict]
) -> bool:
    """Does ONE result mention a gold answer and evidence for EVERY constraint?

    Stricter than constraint_coverage(), which may take each constraint from
    another result. Here a reader needs a single page to check the whole answer.
    """
    return any(constraint_coverage([r], gold, constraints) == 1 for r in results)


def answering_results(results: list[SearchResult], gold: list[dict]) -> list[SearchResult]:
    """The results that, read in full and alone, mention every gold entity."""
    return [r for r in results if answer_in_text([r], gold)]


def answer_in_text(results: list[SearchResult], gold: list[dict]) -> bool:
    """Does the response, read in FULL, mention every gold entity?

    Two differences from recall: no cut at TEXT_LIMIT, because an LLM reads
    everything the vendor returned, and all or nothing, because half of a
    list of authors does not answer the question.

    It is a ceiling, not answerability: a name that is absent can't be quoted,
    but one that is present may still sit in a sentence about something else.
    """
    texts = _full_texts(results)
    return all(
        any(mentions(text, alias) for text in texts for alias in item["aliases"]) for item in gold
    )


def _dedupe(results: list[SearchResult]) -> list[SearchResult]:
    """Drop repeated URLs (same canonical URL), keeping the first one.

    Without this, a vendor that returns one good page twice would get
    precision credit twice for one piece of evidence.
    """
    seen: set[str] = set()
    unique = []
    for result in results:
        key = canonical_url(result.url)
        if key not in seen:
            seen.add(key)
            unique.append(result)
    return unique


def _ndcg(gains: list[tuple[int, int]], scoring_unit: ScoringUnit, gold_count: int) -> float:
    """nDCG@5 where only NEW gold items count (Score.md §4.5).

    gains: (rank, gold items found for the first time at that rank).

    DCG  = Σ gain / log2(rank + 1): the same find is worth less further down.
    nDCG = DCG / the DCG of a perfect response, so 1.0 = nothing could be better.

    The perfect response depends on the scoring unit. One text can mention
    every entity, so all of them at rank 1 is possible. One result is only one
    URL, so the best is one gold page per rank.
    """
    if scoring_unit == ScoringUnit.ENTITIES:
        ideal = float(gold_count)  # all at rank 1, and log2(1 + 1) = 1
    else:
        # A page is one find, even if two overlapping gold URLs match it.
        # Without this cap the score could go above 1.
        gains = [(rank, min(new, 1)) for rank, new in gains]
        ideal = sum(1 / log2(i + 1) for i in range(1, min(gold_count, NDCG_DEPTH) + 1))
    dcg = sum(new / log2(rank + 1) for rank, new in gains if rank <= NDCG_DEPTH)
    return dcg / ideal


def score_results(
    results: list[SearchResult],
    scoring_unit: ScoringUnit,
    gold: list[dict],
    text_limit: int = TEXT_LIMIT,
) -> ScoreResult:
    """Grade one trial's results against the gold answer.

    precision = relevant results / results returned (after dedupe)
    recall    = gold items found in any result / total gold items
    F1        = 2PR / (P + R), or 0 if P + R = 0
    The ranking and text-size metrics are described on ScoreResult.

    Ranks are the vendor's own ranks, duplicates included: a repeated page
    really does push the next one down, and its text really is read again.

    A result is relevant if it matches at least one gold item:
    - "entities": its title + first text_limit chars mention any alias
      (aliases only; the gold "name" is a label, see Question.md §7).
    - "urls": its URL matches a gold URL (exact or prefix).

    Raises:
        ValueError: unknown scoring_unit, or empty gold (recall undefined).
    """
    if scoring_unit not in ScoringUnit:  # also catches a bare str typo
        raise ValueError(f"Unknown scoring_unit: {scoring_unit!r}")
    if not gold:
        raise ValueError("Gold answer is empty: recall would divide by zero")

    unique = _dedupe(results)
    if not unique:
        # 0 results is a vendor answer ("nothing"), and it scores 0.
        return ScoreResult(0.0, 0.0, 0.0, (), (), 0.0, 0.0, 0, None)

    found: set[int] = set()
    relevant_ranks: list[int] = []
    gains: list[tuple[int, int]] = []  # (rank, gold items seen for the first time)

    for result in unique:
        if scoring_unit == ScoringUnit.ENTITIES:
            text = entity_text(result, text_limit)
            hits = {
                i
                for i, item in enumerate(gold)
                if any(mentions(text, alias) for alias in item["aliases"])
            }
        else:
            hits = {i for i, item in enumerate(gold) if url_matches(result.url, item)}

        if hits:
            relevant_ranks.append(result.rank)
            gains.append((result.rank, len(hits - found)))
            found |= hits  # one result can find several gold items

    precision = len(relevant_ranks) / len(unique)
    recall = len(found) / len(gold)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    first = min(relevant_ranks, default=None)
    sizes = [(result.rank, len(result.title) + len(result.text)) for result in results]

    return ScoreResult(
        precision=precision,
        recall=recall,
        f1=f1,
        matched_gold=tuple(sorted(found)),
        relevant_ranks=tuple(relevant_ranks),
        reciprocal_rank=1 / first if first else 0.0,
        ndcg_at_5=_ndcg(gains, scoring_unit, len(gold)),
        context_chars=sum(size for _, size in sizes),
        chars_to_answer=sum(size for rank, size in sizes if rank <= first) if first else None,
    )

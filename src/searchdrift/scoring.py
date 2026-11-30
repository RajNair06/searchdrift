"""Deterministic scoring: compare vendor results to a question's gold answer.

Rules are locked in docs/entities/Question.md §5 and docs/entities/Score.md §4.

This module has two layers:
1. Canonicalisation: make "the same thing" compare equal.
   - Text: normalize_text() + mentions() for entity questions.
   - URLs: canonical_url() + url_matches() for URL questions.
2. Scoring: score_results() gives precision / recall / F1 for one trial.

Everything here is a pure function: same input → same output, no I/O.
That is what makes a score reproducible.
"""

import re
import unicodedata
from dataclasses import dataclass
from urllib.parse import parse_qsl, urlencode, urlsplit

from searchdrift.enums import ScoringUnit
from searchdrift.vendors.types import SearchResult

# Characters of result text searched for entities (after normalisation).
# Same for every vendor; see Score.md §4.1. Changing it changes scores, and
# shows up in Run.code_version.
TEXT_LIMIT = 500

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
    """

    precision: float
    recall: float
    f1: float
    matched_gold: tuple[int, ...]
    relevant_ranks: tuple[int, ...]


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
        return ScoreResult(0.0, 0.0, 0.0, (), ())

    found: set[int] = set()
    relevant_ranks: list[int] = []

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
            found |= hits  # one result can find several gold items

    precision = len(relevant_ranks) / len(unique)
    recall = len(found) / len(gold)
    f1 = 2 * precision * recall / (precision + recall) if precision + recall else 0.0

    return ScoreResult(
        precision=precision,
        recall=recall,
        f1=f1,
        matched_gold=tuple(sorted(found)),
        relevant_ranks=tuple(relevant_ranks),
    )

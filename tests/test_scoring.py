"""Tests for scoring: canonicalisation (chunk 3) and score_results (chunk 4).

Each rule has a case that must match and a case that must not.
Pure functions only: no database, no network.
"""

import pytest

from searchdrift.scoring import (
    ScoreResult,
    answer_in_text,
    answering_results,
    canonical_url,
    constraint_coverage,
    constraints_in_one_result,
    entity_text,
    mentions,
    normalize_text,
    score_results,
    url_matches,
)
from searchdrift.vendors.types import SearchResult

# ---------------------------------------------------------------------------
# normalize_text
# ---------------------------------------------------------------------------


class TestNormalizeText:
    def test_case_insensitive(self):
        assert normalize_text("Guido VAN Rossum") == "guido van rossum"

    def test_casefold_stronger_than_lower(self):
        # lower() keeps "ß"; casefold() turns it into "ss".
        assert normalize_text("Straße") == normalize_text("STRASSE")

    def test_nfkc_ligature_and_full_width(self):
        assert normalize_text("ﬁle") == "file"  # one-character "fi" ligature
        assert normalize_text("Ｐｙｔｈｏｎ") == "python"  # full-width letters

    def test_combining_accent_equals_precomposed(self):
        precomposed = "café"  # é as one character
        combining = "café"  # e + combining accent
        assert normalize_text(precomposed) == normalize_text(combining)

    def test_punctuation_becomes_space(self):
        assert normalize_text("van Rossum, Guido.") == "van rossum guido"
        assert normalize_text("Node.js") == "node js"

    def test_punctuation_does_not_glue_words(self):
        # Deleting "." would give "endstart"; a space keeps two words.
        assert normalize_text("end.Start") == "end start"

    def test_whitespace_collapsed(self):
        assert normalize_text("  Guido \n\t van   Rossum ") == "guido van rossum"

    def test_non_breaking_space(self):
        # NFKC turns U+00A0 into a normal space.
        assert normalize_text("van Rossum") == "van rossum"


# ---------------------------------------------------------------------------
# mentions
# ---------------------------------------------------------------------------


class TestMentions:
    def test_alias_found(self):
        text = normalize_text("Python was created by Guido van Rossum in 1991.")
        assert mentions(text, "Guido van Rossum")

    def test_alias_found_regardless_of_case_and_punctuation(self):
        text = normalize_text("— GUIDO VAN ROSSUM, creator —")
        assert mentions(text, "guido van rossum")

    def test_whole_word_only(self):
        text = normalize_text("This is a good language.")
        assert not mentions(text, "Go")

    def test_whole_word_at_start_and_end(self):
        assert mentions(normalize_text("Go is fast"), "Go")
        assert mentions(normalize_text("I like Go"), "Go")

    def test_multi_word_alias_must_be_contiguous(self):
        text = normalize_text("Guido and Rossum van")
        assert not mentions(text, "Guido van Rossum")

    def test_alias_with_punctuation(self):
        text = normalize_text("Built with Node.js and npm")
        assert mentions(text, "Node.js")

    def test_alias_of_only_punctuation_never_matches(self):
        assert not mentions(normalize_text("C++ is a language"), "++")

    def test_not_present(self):
        assert not mentions(normalize_text("Python is a language"), "Guido van Rossum")


# ---------------------------------------------------------------------------
# canonical_url
# ---------------------------------------------------------------------------


class TestCanonicalUrl:
    def test_scheme_dropped(self):
        assert canonical_url("https://python.org/about") == "python.org/about"
        assert canonical_url("http://python.org/about") == "python.org/about"

    def test_no_scheme_accepted(self):
        assert canonical_url("python.org/about") == "python.org/about"
        assert canonical_url("www.python.org") == "python.org"

    def test_www_dropped(self):
        assert canonical_url("https://www.python.org/about") == "python.org/about"

    def test_only_leading_www_dropped(self):
        # "www" inside the host is part of the name.
        assert canonical_url("https://wwwx.com") == "wwwx.com"

    def test_host_lowercased_path_case_kept(self):
        assert canonical_url("https://Docs.Python.ORG/3/Library") == "docs.python.org/3/Library"

    def test_fragment_dropped(self):
        assert canonical_url("https://python.org/about#history") == "python.org/about"

    def test_trailing_slash_dropped(self):
        assert canonical_url("https://python.org/about/") == "python.org/about"
        assert canonical_url("https://python.org/") == "python.org"

    def test_utm_params_dropped_others_kept(self):
        url = "https://python.org/about?utm_source=x&page=2&UTM_Medium=y"
        assert canonical_url(url) == "python.org/about?page=2"

    def test_query_kept(self):
        assert canonical_url("https://python.org/search?q=asyncio") == "python.org/search?q=asyncio"

    def test_only_utm_params_leaves_no_question_mark(self):
        assert canonical_url("https://python.org/?utm_source=x") == "python.org"

    def test_different_pages_stay_different(self):
        assert canonical_url("https://python.org/about") != canonical_url("https://python.org/doc")


# ---------------------------------------------------------------------------
# url_matches
# ---------------------------------------------------------------------------


class TestUrlMatches:
    def test_exact_is_default(self):
        gold = {"url": "https://docs.python.org/3/library/asyncio.html"}
        assert url_matches("http://www.docs.python.org/3/library/asyncio.html#top", gold)
        assert not url_matches("https://docs.python.org/3/library/asyncio-task.html", gold)

    def test_exact_does_not_match_subpage(self):
        gold = {"url": "https://olympics.com/", "match": "exact"}
        assert url_matches("https://www.olympics.com", gold)
        assert not url_matches("https://olympics.com/en/", gold)

    def test_prefix_matches_page_and_subpages(self):
        gold = {"url": "https://docs.python.org/3/library/asyncio", "match": "prefix"}
        assert url_matches("https://docs.python.org/3/library/asyncio", gold)
        assert url_matches("https://docs.python.org/3/library/asyncio/task.html", gold)

    def test_prefix_stops_at_path_segment(self):
        gold = {"url": "https://example.com/docs", "match": "prefix"}
        assert not url_matches("https://example.com/docsearch", gold)

    def test_prefix_ignores_query(self):
        gold = {"url": "https://example.com/docs", "match": "prefix"}
        assert url_matches("https://example.com/docs/intro?lang=en", gold)

    def test_prefix_whole_site(self):
        gold = {"url": "https://olympics.com", "match": "prefix"}
        assert url_matches("https://www.olympics.com/en/paris-2024", gold)
        assert not url_matches("https://olympics.org/", gold)

    def test_prefix_different_host_never_matches(self):
        gold = {"url": "https://python.org", "match": "prefix"}
        assert not url_matches("https://python.org.evil.com/page", gold)


@pytest.mark.parametrize(
    "a, b",
    [
        ("https://www.python.org/about/", "python.org/about"),
        ("HTTP://PYTHON.ORG/about#x", "https://python.org/about?utm_campaign=z"),
    ],
)
def test_equivalent_urls_have_same_canonical_form(a, b):
    assert canonical_url(a) == canonical_url(b)


# ---------------------------------------------------------------------------
# score_results (chunk 4)
# ---------------------------------------------------------------------------


def r(rank: int, url: str, title: str = "", text: str = "") -> SearchResult:
    """Build one search result (short helper for tests)."""
    return SearchResult(rank=rank, url=url, title=title, text=text)


AUTHORS = [
    "Ashish Vaswani",
    "Noam Shazeer",
    "Niki Parmar",
    "Jakob Uszkoreit",
    "Llion Jones",
    "Aidan Gomez",
    "Lukasz Kaiser",
    "Illia Polosukhin",
]
AUTHORS_GOLD = [{"name": a, "aliases": [a]} for a in AUTHORS]


class TestScoreResultsEntities:
    def test_attention_example_from_question_doc(self):
        """Question.md §5: 4 of 5 results relevant, 6 of 8 authors found."""
        results = [
            r(1, "https://a.com", text="By Ashish Vaswani and Noam Shazeer."),
            r(2, "https://b.com", text="Niki Parmar and Jakob Uszkoreit co-wrote it."),
            r(3, "https://c.com", text="Llion Jones worked on attention."),
            r(4, "https://d.com", text="Aidan Gomez later founded Cohere."),
            r(5, "https://e.com", text="Transformers changed NLP."),
        ]
        score = score_results(results, "entities", AUTHORS_GOLD)

        assert score.precision == pytest.approx(0.80)
        assert score.recall == pytest.approx(0.75)
        assert score.f1 == pytest.approx(2 * 0.8 * 0.75 / 1.55)  # ≈ 0.774
        assert score.matched_gold == (0, 1, 2, 3, 4, 5)
        assert score.relevant_ranks == (1, 2, 3, 4)

    def test_title_counts(self):
        gold = [{"name": "Guido van Rossum", "aliases": ["Guido van Rossum"]}]
        results = [r(1, "https://a.com", title="Guido van Rossum - Bio", text="A short bio.")]
        assert score_results(results, "entities", gold).precision == 1.0

    def test_aliases_only_name_is_not_matched(self):
        """The gold "name" is a label (Question.md §7): only aliases are searched."""
        gold = [{"name": "Massachusetts Institute of Technology", "aliases": ["MIT"]}]
        text = "She studied at Massachusetts Institute of Technology."
        results = [r(1, "https://a.com", text=text)]
        assert score_results(results, "entities", gold).recall == 0.0

    def test_any_alias_finds_the_item(self):
        gold = [{"name": "Guido van Rossum", "aliases": ["Guido van Rossum", "van Rossum"]}]
        results = [r(1, "https://a.com", text="Van Rossum designed it.")]
        score = score_results(results, "entities", gold)
        assert (score.precision, score.recall) == (1.0, 1.0)

    def test_text_after_limit_is_not_searched(self):
        gold = [{"name": "Guido van Rossum", "aliases": ["Guido van Rossum"]}]
        buried = "filler " * 100 + "Guido van Rossum"  # name starts at char 700
        results = [r(1, "https://a.com", text=buried)]
        assert score_results(results, "entities", gold).f1 == 0.0
        # The same text with a larger limit does match: the cut is the cause.
        assert score_results(results, "entities", gold, text_limit=2000).f1 == 1.0

    def test_cut_mid_word_drops_partial_word(self):
        """'good' cut to 'go' must not match the alias 'Go'."""
        text = "x" * 7 + " good"  # normalised: "xxxxxxx good"; limit 10 → "xxxxxxx go"
        result = r(1, "https://a.com", text=text)
        assert entity_text(result, text_limit=10) == "xxxxxxx"
        gold = [{"name": "Go", "aliases": ["Go"]}]
        assert score_results([result], "entities", gold, text_limit=10).f1 == 0.0

    def test_cut_at_word_end_keeps_the_word(self):
        result = r(1, "https://a.com", text="hello world again")
        assert entity_text(result, text_limit=11) == "hello world"


class TestScoreResultsUrls:
    GOLD = [{"url": "https://docs.python.org/3/library/asyncio.html"}]

    def test_exact_match(self):
        results = [
            r(1, "https://docs.python.org/3/library/asyncio.html#top"),
            r(2, "https://realpython.com/async-io-python/"),
        ]
        score = score_results(results, "urls", self.GOLD)
        assert (score.precision, score.recall) == (0.5, 1.0)
        assert score.relevant_ranks == (1,)

    def test_prefix_match(self):
        gold = [{"url": "https://docs.python.org/3/library/asyncio", "match": "prefix"}]
        results = [r(1, "https://docs.python.org/3/library/asyncio/task.html")]
        assert score_results(results, "urls", gold).f1 == 1.0

    def test_text_is_ignored_for_urls(self):
        results = [r(1, "https://other.com", text="docs.python.org/3/library/asyncio.html")]
        assert score_results(results, "urls", self.GOLD).f1 == 0.0


class TestScoreResultsEdgeCases:
    GOLD = [{"url": "https://python.org"}]

    def test_zero_results_score_zero(self):
        score = score_results([], "urls", self.GOLD)
        assert score == ScoreResult(0.0, 0.0, 0.0, (), (), 0.0, 0.0, 0, None)

    def test_duplicate_urls_count_once(self):
        """Same page twice (after canonicalisation) is one result, not two."""
        results = [
            r(1, "https://python.org"),
            r(2, "https://www.python.org/#about"),  # same page
            r(3, "https://example.com"),
        ]
        score = score_results(results, "urls", self.GOLD)
        assert score.precision == 0.5  # 1 relevant of 2 unique, not 2 of 3
        assert score.relevant_ranks == (1,)

    def test_no_relevant_results_gives_f1_zero(self):
        score = score_results([r(1, "https://example.com")], "urls", self.GOLD)
        assert (score.precision, score.recall, score.f1) == (0.0, 0.0, 0.0)

    def test_unknown_scoring_unit_raises(self):
        with pytest.raises(ValueError, match="Unknown scoring_unit"):
            score_results([], "pages", self.GOLD)

    def test_empty_gold_raises(self):
        with pytest.raises(ValueError, match="empty"):
            score_results([r(1, "https://python.org")], "urls", [])


class TestRankMetrics:
    """Expected values are worked out by hand from the formulas in Score.md §4.5."""

    PAGE = [{"url": "https://a.com"}]
    PAIR = [{"name": "Ann", "aliases": ["Ann"]}, {"name": "Bob", "aliases": ["Bob"]}]

    @pytest.mark.parametrize("rank, ndcg", [(1, 1.0), (2, 0.6309), (3, 0.5), (5, 0.3869)])
    def test_one_gold_page_at_each_rank(self, rank, ndcg):
        results = [
            r(i, "https://a.com" if i == rank else f"https://x.com/{i}") for i in range(1, 6)
        ]
        score = score_results(results, "urls", self.PAGE)
        assert score.reciprocal_rank == 1 / rank
        assert score.ndcg_at_5 == pytest.approx(ndcg, abs=1e-4)

    def test_nothing_relevant(self):
        score = score_results([r(1, "https://x.com", text="abc")], "urls", self.PAGE)
        assert (score.reciprocal_rank, score.ndcg_at_5) == (0.0, 0.0)
        assert (score.context_chars, score.chars_to_answer) == (3, None)

    def test_all_entities_in_the_first_result_is_perfect(self):
        results = [r(1, "https://a.com", text="Ann and Bob")]
        assert score_results(results, "entities", self.PAIR).ndcg_at_5 == 1.0

    def test_repeating_a_found_entity_earns_nothing(self):
        """Ann at rank 1, Ann again at 2, Bob at 3: (1/log2(2) + 1/log2(4)) / 2."""
        texts = ["Ann", "Ann", "Bob"]
        results = [r(i, f"https://x.com/{i}", text=t) for i, t in enumerate(texts, 1)]
        assert score_results(results, "entities", self.PAIR).ndcg_at_5 == pytest.approx(0.75)

    def test_two_gold_pages_on_top_is_perfect(self):
        gold = [{"url": "https://a.com"}, {"url": "https://b.com"}]
        results = [r(1, "https://b.com"), r(2, "https://a.com"), r(3, "https://c.com")]
        assert score_results(results, "urls", gold).ndcg_at_5 == 1.0

    def test_overlapping_gold_urls_stay_at_most_one(self):
        """One page that matches two gold items must not push nDCG above 1."""
        gold = [{"url": "https://a.com/x"}, {"url": "https://a.com", "match": "prefix"}]
        results = [r(1, "https://a.com/x"), r(2, "https://a.com/y")]
        assert score_results(results, "urls", gold).ndcg_at_5 <= 1.0

    def test_rank_six_counts_for_mrr_but_not_for_ndcg_at_5(self):
        results = [r(i, f"https://x.com/{i}") for i in range(1, 6)] + [r(6, "https://a.com")]
        score = score_results(results, "urls", self.PAGE)
        assert (score.reciprocal_rank, score.ndcg_at_5) == (1 / 6, 0.0)

    def test_text_size_counts_uncut_text_and_duplicates(self):
        results = [
            r(1, "https://x.com", title="ab", text="c" * 1000),  # 1002: not cut to 500
            r(2, "https://x.com", text="d" * 10),  # duplicate page, still read
            r(3, "https://a.com", text="e" * 5),  # the answer
            r(4, "https://y.com", text="f" * 7),
        ]
        score = score_results(results, "urls", self.PAGE)
        assert score.reciprocal_rank == 1 / 3  # the vendor's rank, not the deduplicated one
        assert score.chars_to_answer == 1002 + 10 + 5
        assert score.context_chars == 1002 + 10 + 5 + 7


# ---------------------------------------------------------------------------
# answer_in_text
# ---------------------------------------------------------------------------


class TestAnswerInText:
    GOLD = [{"aliases": ["Larry Page"]}, {"aliases": ["Sergey Brin", "Brin"]}]

    def test_names_may_come_from_different_results(self):
        results = [r(1, "a.com", title="Larry Page"), r(2, "b.com", text="and Brin.")]
        assert answer_in_text(results, self.GOLD)

    def test_half_the_names_is_not_the_answer(self):
        assert not answer_in_text([r(1, "a.com", text="Larry Page")], self.GOLD)

    def test_reads_past_the_scoring_cut(self):
        late = [r(1, "a.com", text="word " * 200 + "Larry Page, Sergey Brin")]
        assert score_results(late, "entities", self.GOLD).recall == 0
        assert answer_in_text(late, self.GOLD)

    def test_no_name_across_two_results(self):
        split = [r(1, "a.com", text="Larry"), r(2, "b.com", text="Page Brin")]
        assert not answer_in_text(split, self.GOLD)

    def test_no_results(self):
        assert not answer_in_text([], self.GOLD)


class TestConstraintCoverage:
    GOLD = [{"aliases": ["SQLite"]}]
    CONSTRAINTS = [{"aliases": ["public domain"]}, {"aliases": ["single file", "one file"]}]

    def cover(self, *texts):
        results = [r(i, f"{i}.com", text=text) for i, text in enumerate(texts, start=1)]
        return constraint_coverage(results, self.GOLD, self.CONSTRAINTS)

    def test_share_of_constraints(self):
        assert self.cover("SQLite is a database") == 0
        assert self.cover("SQLite is in the public domain") == 0.5
        assert self.cover("SQLite: public domain, one file") == 1

    def test_evidence_may_come_from_different_results(self):
        assert self.cover("SQLite is public domain", "SQLite uses a single file") == 1

    def test_evidence_without_the_answer_proves_nothing(self):
        assert self.cover("SQLite is a database", "qmail is in the public domain") == 0

    def test_reads_past_the_scoring_cut_and_handles_no_results(self):
        assert self.cover("word " * 300 + "SQLite, public domain, one file") == 1
        assert self.cover() == 0


class TestConstraintsInOneResult:
    GOLD = TestConstraintCoverage.GOLD
    CONSTRAINTS = TestConstraintCoverage.CONSTRAINTS

    def one(self, *texts):
        results = [r(i, f"{i}.com", text=text) for i, text in enumerate(texts, start=1)]
        return constraints_in_one_result(results, self.GOLD, self.CONSTRAINTS)

    def test_evidence_spread_over_results_is_not_enough(self):
        spread = ("SQLite is public domain", "SQLite uses a single file")
        assert TestConstraintCoverage().cover(*spread) == 1
        assert not self.one(*spread)

    def test_any_rank_counts(self):
        assert self.one("nothing", "SQLite: public domain, one file")

    def test_the_answer_must_be_there_too(self):
        assert not self.one("qmail: public domain, one file")
        assert not self.one()


def test_answering_results_need_the_whole_answer_each():
    gold = [{"aliases": ["Larry Page"]}, {"aliases": ["Sergey Brin"]}]
    both = r(1, "a.com", text="word " * 300 + "Larry Page and Sergey Brin")
    half = r(2, "b.com", text="Larry Page")
    assert answering_results([both, half], gold) == [both]
    assert answering_results([half], gold) == []

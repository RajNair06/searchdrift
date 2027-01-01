"""Bootstrap confidence intervals (stats.py). Pure functions: no database."""

from types import SimpleNamespace

import pytest

from searchdrift.report import CI_METRICS
from searchdrift.stats import (
    PAIRED_RESAMPLES,
    bootstrap_ci,
    bootstrap_cis,
    paired_bootstrap_ci,
    paired_resamples,
)


def coin(n: int) -> list[list[float]]:
    """n questions, one trial each, half right (1) and half wrong (0)."""
    return [[float(i % 2)] for i in range(n)]


class TestBootstrapCI:
    def test_no_variation_gives_zero_width(self):
        assert bootstrap_ci([[0.7], [0.7], [0.7]]) == pytest.approx((0.7, 0.7))

    def test_contains_the_mean_over_trials(self):
        # 3 repeats of a right answer + 1 trial of a wrong one: trial mean 0.75
        # (what the report's avg() shows), not the question mean 0.5.
        low, high = bootstrap_ci([[1.0, 1.0, 1.0], [0.0]])
        assert low <= 0.75 <= high

    def test_same_input_same_interval(self):
        # Fixed seed: a replay must give the exact same report.
        scores = [[(i * i % 17) / 17] for i in range(50)]  # varied, so seeds can differ
        assert bootstrap_ci(scores) == bootstrap_ci(scores)
        assert bootstrap_ci(scores) != bootstrap_ci(scores, seed=1)

    def test_question_order_matters(self):
        # The draws are question positions, so the caller must pass questions
        # in a fixed order (report.vendor_cis sorts by question key).
        scores = [[(i * i % 17) / 17] for i in range(50)]
        assert bootstrap_ci(scores) != bootstrap_ci(scores[::-1])

    def test_more_questions_narrower_interval(self):
        width = lambda ci: ci[1] - ci[0]  # noqa: E731
        assert width(bootstrap_ci(coin(400))) < width(bootstrap_ci(coin(20)))

    def test_matches_the_textbook_width(self):
        # Mean of 400 coin flips: standard error sqrt(0.25 / 400) = 0.025, so a
        # 95% interval is about 0.5 ± 1.96 * 0.025 = 0.451 to 0.549.
        low, high = bootstrap_ci(coin(400))
        assert low == pytest.approx(0.451, abs=0.01)
        assert high == pytest.approx(0.549, abs=0.01)

    def test_questions_without_values_are_dropped(self):
        assert bootstrap_ci([[], [0.5], []]) == pytest.approx((0.5, 0.5))

    def test_nothing_measured_gives_none(self):
        assert bootstrap_ci([]) is None
        assert bootstrap_ci([[], []]) is None

    def test_several_metrics(self):
        out = bootstrap_cis({"f1": coin(10), "mrr": []})
        assert out["f1"] is not None and out["mrr"] is None


class TestCIMetrics:
    """How report.py reads each metric from a Score row (same as its SQL)."""

    def score(self, rr):
        return SimpleNamespace(
            precision=0.2, recall=1.0, f1=0.33, reciprocal_rank=rr, ndcg_at_5=0.5
        )

    def test_hit_at_k_from_reciprocal_rank(self):
        rank_3 = self.score(1 / 3)
        assert [CI_METRICS[f"hit_at_{k}"](rank_3) for k in (1, 3, 5)] == [0.0, 1.0, 1.0]

    def test_old_grades_are_not_measured(self):
        old = self.score(None)
        assert CI_METRICS["hit_at_1"](old) is None
        assert CI_METRICS["mrr"](old) is None
        assert CI_METRICS["f1"](old) == 0.33


class TestPairedBootstrap:
    def test_identical_vendors_no_difference(self):
        scores = [[(i * i % 17) / 17] for i in range(50)]
        assert paired_bootstrap_ci(scores, scores) == pytest.approx((0.0, 0.0, 0.0))

    def test_pairing_cancels_question_difficulty(self):
        """B is always 0.05 below A. Questions range from easy to hard.

        Each vendor's own interval is wide (hard and easy questions vary a lot)
        and the two overlap; paired, every question differs by exactly 0.05.
        """
        a = [[(i * i % 17) / 17] for i in range(50)]
        b = [[x - 0.05 for x in q] for q in a]
        assert paired_bootstrap_ci(a, b) == pytest.approx((0.05, 0.05, 0.05))
        low_a, _ = bootstrap_ci(a)
        _, high_b = bootstrap_ci(b)
        assert high_b > low_a  # the separate intervals overlap: "can't tell"

    def test_sign_follows_a_minus_b(self):
        a, b = coin(100), [[1.0]] * 100  # B is right on every question
        difference, low, high = paired_bootstrap_ci(a, b)
        assert difference == pytest.approx(-0.5) and high < 0

    def test_only_shared_questions(self):
        # Question 2: B failed (no value), so it is left out for BOTH.
        assert paired_bootstrap_ci([[1.0], [0.0], [1.0]], [[1.0], [0.0], []]) == pytest.approx(
            (0.0, 0.0, 0.0)
        )
        assert paired_bootstrap_ci([[1.0]], [[]]) is None

    def test_wider_interval_for_more_pairs(self):
        a, b = coin(100), [[0.5]] * 100
        _, low95, high95 = paired_bootstrap_ci(a, b, confidence=0.95)
        _, low99, high99 = paired_bootstrap_ci(a, b, confidence=1 - 0.05 / 6)
        assert low99 < low95 and high99 > high95


def test_paired_resamples_grow_with_the_number_of_tests():
    def per_tail(tests):
        confidence = 1 - 0.05 / tests
        return paired_resamples(confidence) * (1 - confidence) / 2

    assert paired_resamples(1 - 0.05 / 10) == PAIRED_RESAMPLES  # published intervals don't move
    assert per_tail(30) == pytest.approx(25, abs=0.1)


def test_more_wordings_per_question_do_not_narrow_the_interval():
    """Three wordings that always agree are one piece of evidence, not three."""
    grouped = [values * 3 for values in coin(30)]
    as_if_independent = [v for v in coin(30) for _ in range(3)]
    low, high = bootstrap_ci(coin(30))
    assert bootstrap_ci(grouped) == pytest.approx((low, high))
    wrong_low, wrong_high = bootstrap_ci(as_if_independent)
    assert wrong_high - wrong_low < high - low

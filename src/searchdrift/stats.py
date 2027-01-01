"""Confidence intervals by the bootstrap. Pure functions, no database.

The question: we measured a vendor on 100 questions and got F1 0.60. With 100
OTHER questions of the same kind, how different could that number be?

The bootstrap answers it from the data we have: draw 100 questions from our
100, WITH replacement (some twice, some not at all), take the mean, repeat
2,000 times. The spread of those 2,000 means shows how much the score depends
on which questions happened to be in the set. The middle 95% of them is the
95% confidence interval ("percentile bootstrap").

The unit we draw is the QUESTION, not the trial: the repeats of one question
are not independent (same question, same vendor, similar results), so drawing
trials would pretend we have more information than we do and give an interval
that is too narrow.
"""

from collections.abc import Mapping, Sequence

import numpy as np

RESAMPLES = 2000
CONFIDENCE = 0.95
SEED = 0  # fixed: the same run always gives the same interval (replay must be exact)


def bootstrap_ci(
    per_question: Sequence[Sequence[float]],
    *,
    resamples: int = RESAMPLES,
    confidence: float = CONFIDENCE,
    seed: int = SEED,
) -> tuple[float, float] | None:
    """95% interval for the mean over ALL trials, resampling whole questions.

    ``per_question`` holds one list of trial values per question (one value per
    scored repeat). Each resample takes questions with replacement and computes
    sum(values) / count(values) over the questions it took. So with no resampling
    this is exactly the plain mean over trials that the report shows: the
    interval is around the same number, even if some repeats failed.

    Questions with no values are dropped. None if no question is left.
    """
    groups = [g for g in per_question if len(g) > 0]
    if not groups:
        return None
    sums = np.array([sum(g) for g in groups], dtype=float)
    counts = np.array([len(g) for g in groups], dtype=float)
    rng = np.random.default_rng(seed)
    # One row per resample: which questions it took (len(groups) of them).
    picks = rng.integers(0, len(groups), size=(resamples, len(groups)))
    means = sums[picks].sum(axis=1) / counts[picks].sum(axis=1)
    tail = (1 - confidence) / 2
    low, high = np.quantile(means, [tail, 1 - tail])
    return float(low), float(high)


def bootstrap_cis(
    per_question: Mapping[str, Sequence[Sequence[float]]], **kwargs
) -> dict[str, tuple[float, float] | None]:
    """bootstrap_ci() for several metrics: {metric: per-question values} → {metric: interval}."""
    return {metric: bootstrap_ci(groups, **kwargs) for metric, groups in per_question.items()}


# More resamples for paired comparisons: their intervals are wider than 95%
# (see paired_bootstrap_ci), so each tail holds fewer resamples. 10,000 keeps
# about 40 in each tail even with 6 vendor pairs.
PAIRED_RESAMPLES = 10_000


def paired_resamples(confidence: float) -> int:
    """Resamples for one paired interval: at least 25 in each tail.

    The end of an interval is read from its tail. 30 tests (10 pairs × 3 intents)
    mean 99.83% intervals, and 10,000 resamples would leave 8 there: too few
    for a stable end. Up to 10 tests this is the 10,000 it always was.
    """
    return max(PAIRED_RESAMPLES, round(25 / ((1 - confidence) / 2)))


def paired_bootstrap_ci(
    a: Sequence[Sequence[float]],
    b: Sequence[Sequence[float]],
    *,
    resamples: int = PAIRED_RESAMPLES,
    confidence: float = CONFIDENCE,
    seed: int = SEED,
) -> tuple[float, float, float] | None:
    """(difference, low, high) of mean(a) - mean(b), measured on the SAME questions.

    ``a[i]`` and ``b[i]`` are the trial values of two vendors on question i.
    Each resample draws questions once and scores BOTH vendors on them, so a
    hard question lowers both scores and cancels out of the difference. That
    is why a paired interval is much narrower than comparing two separate
    intervals: only the questions where the vendors disagree move it.

    Only questions with values for both vendors count (a question one vendor
    failed has nothing to pair with). None if no question is shared.
    """
    pairs = [(x, y) for x, y in zip(a, b, strict=True) if len(x) > 0 and len(y) > 0]
    if not pairs:
        return None
    picks = np.random.default_rng(seed).integers(0, len(pairs), size=(resamples, len(pairs)))

    def means(side: int) -> tuple[float, np.ndarray]:
        """One vendor: (mean over all shared questions, mean in each resample)."""
        sums = np.array([sum(p[side]) for p in pairs], dtype=float)
        counts = np.array([len(p[side]) for p in pairs], dtype=float)
        return sums.sum() / counts.sum(), sums[picks].sum(axis=1) / counts[picks].sum(axis=1)

    (mean_a, resampled_a), (mean_b, resampled_b) = means(0), means(1)
    diffs = resampled_a - resampled_b  # same questions in both: the pairing
    tail = (1 - confidence) / 2
    low, high = np.quantile(diffs, [tail, 1 - tail])
    difference = mean_a - mean_b
    return float(difference), float(low), float(high)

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

"""Ranking similarity: values worked out by hand from the formulas."""

import pytest

from searchdrift.stability import distinct_sites, rbo, url_overlap

A, B, C, D = (f"https://{x}.com" for x in "abcd")


@pytest.mark.parametrize("metric", [url_overlap, rbo])
def test_limits(metric):
    assert metric([A, B, C], [A, B, C]) == pytest.approx(1.0)
    assert metric([A, B], [C, D]) == 0.0
    assert metric([], []) == 1.0  # "no results" twice is the same answer
    assert metric([A], []) == 0.0
    assert metric([A, B], [B, C, D]) == pytest.approx(metric([B, C, D], [A, B]))  # symmetric


@pytest.mark.parametrize("metric", [url_overlap, rbo])
def test_same_page_written_differently(metric):
    assert metric(["http://www.a.com/#top", A, B], [A, "https://b.com/"]) == pytest.approx(1.0)


def test_overlap_ignores_order_and_rbo_does_not():
    assert url_overlap([A, B], [B, A]) == 1.0
    # depth 1: 0 shared; depth 2: 2/2. Weights 1 and 0.8.
    assert rbo([A, B], [B, A]) == pytest.approx(0.8 / 1.8)


def test_overlap_value():
    assert url_overlap([A, B, C], [A, B, D]) == 0.5  # 2 shared of 4 pages


def test_rbo_change_at_the_top_costs_more():
    assert rbo([A, B, C], [D, B, C]) < rbo([A, B, C], [A, B, D])


def test_distinct_sites():
    assert distinct_sites([]) == 0
    same = ["https://www.a.com/x", "http://A.com/y#top", "https://a.com?q=1", "https://a.com"]
    assert distinct_sites(same) == 1
    assert distinct_sites([A, B, "https://docs.a.com/x"]) == 3  # a subdomain is its own site

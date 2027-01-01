"""How alike are two result lists? Two numbers from 0 (nothing shared) to 1 (same).

No gold answer is needed: this measures whether a vendor CHANGED, not whether
it is good. A vendor can swap four of its five pages and keep the same F1.

Pure functions, like scoring.py. Pages are compared by canonical_url(), so
"http://www.a.com/#top" and "https://a.com" are the same page.
"""

import re

from searchdrift.scoring import canonical_url

# How much each next rank counts, compared with the one above it. At 0.8, rank
# 1's agreement weighs 1, then 0.8, 0.64, ... The usual 0.9 is for longer
# lists: over 5 results it is nearly flat. Changing it changes every RBO.
RBO_P = 0.8


def _pages(urls: list[str]) -> list[str]:
    """Canonical URLs in rank order, each page once (dict keeps the order)."""
    return list(dict.fromkeys(canonical_url(url) for url in urls))


def distinct_sites(urls: list[str]) -> int:
    """How many different hosts a result list draws on ("www." ignored).

    Describes ONE list, needs no gold answer. Subdomains count as different
    sites (docs.python.org, wiki.python.org): telling which hosts share an
    owner needs the Public Suffix List, a dependency this doesn't justify.
    """
    # canonical_url() = host[:port] + path + "?" + query
    return len({re.split(r"[/?]", canonical_url(url), maxsplit=1)[0] for url in urls})


def url_overlap(a: list[str], b: list[str]) -> float:
    """Pages in both lists / pages in either list (Jaccard). Order is ignored."""
    pages_a, pages_b = set(_pages(a)), set(_pages(b))
    if not pages_a and not pages_b:
        return 1.0  # "no results" twice is the same answer
    return len(pages_a & pages_b) / len(pages_a | pages_b)


def rbo(a: list[str], b: list[str], p: float = RBO_P) -> float:
    """Rank-biased overlap (Webber, Moffat & Zobel 2010), cut at the longer list.

    At each depth d, agreement = pages shared by the two top-d lists / d. The
    result is the weighted mean of the agreements, with weight p^(d-1), so a
    change at rank 1 costs more than one at rank 5.

    The original is a sum over endless lists, so two equal lists of 5 would
    score below 1. Dividing by the weights we used fixes that. Values are
    therefore not comparable with RBO_EXT from other tools.
    """
    pages_a, pages_b = _pages(a), _pages(b)
    depth = max(len(pages_a), len(pages_b))
    if depth == 0:
        return 1.0
    total = weights = 0.0
    for d in range(1, depth + 1):
        weight = p ** (d - 1)
        total += weight * len(set(pages_a[:d]) & set(pages_b[:d])) / d
        weights += weight
    return total / weights

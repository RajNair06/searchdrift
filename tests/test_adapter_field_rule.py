"""The field rule, checked the same way for every adapter (2026-12-01).

URL required: a result without one raises KeyError (→ the trial's parse_error).
Title and text optional: missing OR null becomes "", the other results are kept.
Why: one odd result used to fail a whole Serper trial (14 of 100 in the first
live run), which dropped Serper's other results and skewed its average.
"""

import pytest

from searchdrift.vendors import get_adapter

# vendor: (wrap a list of result dicts into a response, url key, title key, text key)
SHAPES = {
    "tavily": (lambda items: {"results": items}, "url", "title", "content"),
    "exa": (lambda items: {"results": items}, "url", "title", "highlights"),
    "serper": (lambda items: {"organic": items}, "link", "title", "snippet"),
    "firecrawl": (lambda items: {"data": {"web": items}}, "url", "title", "description"),
    "ateve": (lambda items: {"results": items}, "url", "title", "snippet"),
}
VENDORS = list(SHAPES)


def _text_value(vendor: str, text: str):
    return [text] if vendor == "exa" else text  # Exa's highlights are a list


@pytest.mark.parametrize("vendor", VENDORS)
def test_missing_url_raises(vendor):
    wrap, _, title, text = SHAPES[vendor]
    response = wrap([{title: "T", text: _text_value(vendor, "S")}])

    with pytest.raises(KeyError):
        get_adapter(vendor).parse_response(response)


@pytest.mark.parametrize("vendor", VENDORS)
@pytest.mark.parametrize("how", ["missing", "null"])
def test_missing_or_null_title_and_text_become_empty(vendor, how):
    wrap, url, title, text = SHAPES[vendor]
    odd = {url: "https://odd.example"}
    if how == "null":
        odd |= {title: None, text: None}
    normal = {url: "https://ok.example", title: "Ottawa", text: _text_value(vendor, "Capital")}

    results = get_adapter(vendor).parse_response(wrap([normal, odd]))

    # The odd result is kept with empty strings; the normal one is untouched.
    assert [(r.rank, r.url, r.title, r.text) for r in results] == [
        (1, "https://ok.example", "Ottawa", "Capital"),
        (2, "https://odd.example", "", ""),
    ]

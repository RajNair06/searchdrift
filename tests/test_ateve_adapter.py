"""Tests for the Ateve adapter (fixture data, no network calls).

Missing url / title / snippet: tests/test_adapter_field_rule.py.
"""

import pytest

from searchdrift.vendors import get_adapter

# Shortened from a real response (2026-12-30).
RESPONSE = {
    "id": "req_c783675f89ca403796a310c342774536",
    "created": 1798641835,
    "latency_ms": 957,
    "query": {"original": "Who created the Python programming language?"},
    "results": [
        {
            "id": "results.#0",
            "title": "Guido van Rossum",
            "url": "https://archania.org/p/individuals/software-developers/guido-van-rossum",
            "language": "en",
            "published_at": "2026-08-11T01:45:24.000Z",
            "snippet": "Guido van Rossum (born January 31, 1956) is a Dutch programmer",
            "images": [],
            "is_safe": True,
        },
        {
            "id": "results.#1",
            "title": "who created python",
            "url": "https://code.maxinterview.com/code/who-created-python-F1FDF1B424FC040/",
            "language": "en",
            "published_at": None,
            "snippet": "Python programming language was created by Guido van Rossum",
            "images": [],
            "is_safe": True,
        },
    ],
}


@pytest.fixture
def adapter():
    return get_adapter("ateve")


def test_registered(adapter):
    assert adapter.vendor_id == "ateve"


def test_build_request(adapter):
    """No "content": page text would be an unfair length advantage."""
    request = adapter.build_request(query="Who created Python?", k=5)

    assert request.method == "POST"
    assert request.url == "https://api.ateve.ai/v1/search"
    assert request.headers == {"Content-Type": "application/json"}  # no key: it gets recorded
    assert request.body == {
        "query": "Who created Python?",
        "max_results": 5,
        "safe_search": True,
    }


def test_parse_response(adapter):
    results = adapter.parse_response(RESPONSE)

    assert [r.rank for r in results] == [1, 2]
    assert results[0].url == RESPONSE["results"][0]["url"]
    assert results[0].title == "Guido van Rossum"
    assert results[0].text == RESPONSE["results"][0]["snippet"]


def test_parse_response_empty(adapter):
    """An empty list is a valid answer (Ateve's docs say so), not an error."""
    assert adapter.parse_response({"results": []}) == []


def test_parse_response_malformed(adapter):
    """An error envelope has no "results": KeyError (becomes a parse_error)."""
    with pytest.raises(KeyError):
        adapter.parse_response({"id": "req_x", "error": {"code": "invalid_api_key"}})


def test_add_auth_headers(adapter):
    headers = {"Content-Type": "application/json"}

    assert adapter.add_auth_headers(headers, "sk_test") == {
        "Content-Type": "application/json",
        "Authorization": "Bearer sk_test",
    }
    assert headers == {"Content-Type": "application/json"}  # input not modified

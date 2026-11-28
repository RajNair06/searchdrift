"""Tests for the Exa adapter.

These tests use fixture data (no network calls). They verify that:
1. build_request produces the right HTTP request shape for Exa
2. parse_response correctly translates Exa's response into SearchResults
3. Edge cases like empty results are handled
"""

import pytest

from searchdrift.vendors.exa import ExaAdapter


class TestExaAdapter:
    """Test suite for ExaAdapter."""

    def setup_method(self):
        """Create a fresh adapter for each test."""
        self.adapter = ExaAdapter()

    def test_vendor_id(self):
        """Adapter exposes the correct vendor_id."""
        assert self.adapter.vendor_id == "exa"

    def test_build_request(self):
        """build_request produces the right shape for Exa's API."""
        request = self.adapter.build_request(query="Who created Python?", k=5)

        assert request.method == "POST"
        assert request.url == "https://api.exa.ai/search"
        assert request.headers == {"Content-Type": "application/json"}
        assert request.body == {
            "query": "Who created Python?",
            "type": "auto",
            "numResults": 5,
            "contents": {"highlights": True},
        }

    def test_parse_response(self):
        """parse_response translates Exa's response into SearchResults."""
        response = {
            "results": [
                {
                    "url": "https://docs.python.org/3/faq/general.html",
                    "title": "General Python FAQ",
                    "highlights": [
                        "Guido van Rossum created Python.",
                        "It was first released in 1991.",
                    ],
                },
                {
                    "url": "https://en.wikipedia.org/wiki/Guido_van_Rossum",
                    "title": "Guido van Rossum - Wikipedia",
                    "highlights": ["Guido van Rossum is a Dutch programmer..."],
                },
            ]
        }

        results = self.adapter.parse_response(response)

        assert len(results) == 2
        assert results[0].rank == 1
        assert results[0].url == "https://docs.python.org/3/faq/general.html"
        assert results[0].title == "General Python FAQ"
        # Excerpts are joined with one space
        assert results[0].text == "Guido van Rossum created Python. It was first released in 1991."

        assert results[1].rank == 2
        assert results[1].url == "https://en.wikipedia.org/wiki/Guido_van_Rossum"

    def test_parse_response_empty(self):
        """parse_response handles empty results gracefully."""
        response = {"results": []}

        results = self.adapter.parse_response(response)

        assert results == []

    def test_parse_response_empty_highlights(self):
        """A result with no highlights gets empty text (not an error)."""
        response = {
            "results": [
                {"url": "https://example.com", "title": "Example", "highlights": []},
            ]
        }

        results = self.adapter.parse_response(response)

        assert results[0].text == ""

    def test_parse_response_missing_highlights(self):
        """parse_response raises KeyError if highlights are missing.

        This happens when "contents": {"highlights": true} was not in the
        request: an adapter bug, so it must fail loudly.
        """
        response = {
            "results": [
                {"url": "https://example.com", "title": "Example"},
            ]
        }

        with pytest.raises(KeyError):
            self.adapter.parse_response(response)

    def test_add_auth_headers(self):
        """add_auth_headers adds x-api-key header in Exa's format."""
        headers = {"Content-Type": "application/json"}
        api_key = "exa-test-key-123"

        result = self.adapter.add_auth_headers(headers, api_key)

        assert result == {
            "Content-Type": "application/json",
            "x-api-key": "exa-test-key-123",
        }
        # Original headers should not be modified
        assert headers == {"Content-Type": "application/json"}

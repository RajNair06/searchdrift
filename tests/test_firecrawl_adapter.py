"""Tests for the Firecrawl adapter.

These tests use fixture data (no network calls). They verify that:
1. build_request produces the right HTTP request shape for Firecrawl
2. parse_response correctly translates Firecrawl's response into SearchResults
3. Edge cases (empty results, missing description, malformed response) are handled
"""

import pytest

from searchdrift.vendors import get_adapter
from searchdrift.vendors.firecrawl import FirecrawlAdapter


class TestFirecrawlAdapter:
    """Test suite for FirecrawlAdapter."""

    def setup_method(self):
        """Create a fresh adapter for each test."""
        self.adapter = FirecrawlAdapter()

    def test_vendor_id(self):
        """Adapter exposes the correct vendor_id."""
        assert self.adapter.vendor_id == "firecrawl"

    def test_registered(self):
        """The registry returns a Firecrawl adapter."""
        assert get_adapter("firecrawl").vendor_id == "firecrawl"

    def test_build_request(self):
        """build_request sends only query + limit (no scrapeOptions: extra credits)."""
        request = self.adapter.build_request(query="Who created Python?", k=5)

        assert request.method == "POST"
        assert request.url == "https://api.firecrawl.dev/v2/search"
        assert request.headers == {"Content-Type": "application/json"}
        assert request.body == {"query": "Who created Python?", "limit": 5}

    def test_parse_response(self):
        """parse_response reads data.web[] and maps description → text."""
        response = {
            "success": True,
            "data": {
                "web": [
                    {
                        "url": "https://en.wikipedia.org/wiki/Guido_van_Rossum",
                        "title": "Guido van Rossum - Wikipedia",
                        "description": "Guido van Rossum is a Dutch programmer...",
                        "position": 1,
                    },
                    {
                        "url": "https://www.python.org/about/",
                        "title": "About Python",
                        "description": "Python was created by Guido van Rossum.",
                        "position": 2,
                    },
                ]
            },
        }

        results = self.adapter.parse_response(response)

        assert len(results) == 2
        assert results[0].rank == 1
        assert results[0].url == "https://en.wikipedia.org/wiki/Guido_van_Rossum"
        assert results[0].title == "Guido van Rossum - Wikipedia"
        assert results[0].text == "Guido van Rossum is a Dutch programmer..."
        assert results[1].rank == 2

    def test_parse_response_empty(self):
        """An empty web list gives no results."""
        response = {"success": True, "data": {"web": []}}

        assert self.adapter.parse_response(response) == []

    def test_parse_response_missing_description(self):
        """A result without a description gets empty text, not an error."""
        response = {
            "success": True,
            "data": {"web": [{"url": "https://example.com", "title": "Example"}]},
        }

        results = self.adapter.parse_response(response)

        assert results[0].text == ""

    def test_parse_response_malformed(self):
        """A response without data.web raises KeyError (becomes a parse_error)."""
        with pytest.raises(KeyError):
            self.adapter.parse_response({"success": False, "error": "Unauthorized"})

    def test_add_auth_headers(self):
        """add_auth_headers adds a Bearer token and does not modify the input."""
        headers = {"Content-Type": "application/json"}

        result = self.adapter.add_auth_headers(headers, "fc-test-key-123")

        assert result == {
            "Content-Type": "application/json",
            "Authorization": "Bearer fc-test-key-123",
        }
        assert headers == {"Content-Type": "application/json"}

"""Adapter for a fake vendor on our own machine (chaos/mock_vendor.py).

Lets real workers make real HTTP calls that cost nothing. Registered only when
the environment variable MOCK_VENDOR_URL is set. Same response shape as Tavily.
"""

from searchdrift.vendors.tavily import TavilyAdapter
from searchdrift.vendors.types import HttpRequest


class MockAdapter(TavilyAdapter):
    def __init__(self, url: str):
        self._url = url

    @property
    def vendor_id(self) -> str:
        return "mock"

    def build_request(self, query: str, k: int) -> HttpRequest:
        return HttpRequest(
            method="POST",
            url=self._url,
            headers={"Content-Type": "application/json"},
            body={"query": query, "max_results": k},
        )

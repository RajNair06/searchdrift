"""Firecrawl adapter: translates between Firecrawl's search API and our common interface.

Firecrawl's search API (v2) differs from the others:
- "limit" instead of "max_results" / "numResults" / "num"
- results are nested by source: response["data"]["web"]
- "description" is the query-relevant snippet

We send only "query" and "limit". We do NOT send "scrapeOptions": scraping
costs 1 extra credit per page and returns whole pages, which would give
Firecrawl the same length advantage we removed for Exa (Score.md §4.1).
"""

from searchdrift.vendors.types import HttpRequest, SearchResult


class FirecrawlAdapter:
    """Adapter for Firecrawl's search API (api.firecrawl.dev/v2/search).

    Firecrawl's response format (no scraping):
    {
      "success": true,
      "data": {
        "web": [
          {
            "url": "https://example.com",
            "title": "Example Title",
            "description": "Snippet text here...",
            "position": 1
          },
          ...
        ]
      }
    }

    Cost: 2 credits per search of up to 10 results (k = 5 → 2 credits/call).
    """

    @property
    def vendor_id(self) -> str:
        return "firecrawl"

    def build_request(self, query: str, k: int) -> HttpRequest:
        """Build the HTTP request for Firecrawl's search endpoint.

        Firecrawl expects:
        - POST to https://api.firecrawl.dev/v2/search
        - JSON body with "query" and "limit"

        Args:
            query: the search query
            k: number of results to request

        Returns:
            HttpRequest ready to be hashed and sent
        """
        return HttpRequest(
            method="POST",
            url="https://api.firecrawl.dev/v2/search",
            headers={"Content-Type": "application/json"},
            body={
                "query": query,
                "limit": k,
            },
        )

    def parse_response(self, response: dict) -> list[SearchResult]:
        """Parse Firecrawl's response into normalized SearchResults.

        We read data.web[], and map url, title and description (→ text),
        adding a 1-based rank from the list order.

        A result can come without a description; it then gets empty text
        and is scored on its title.

        Field rule (same in all four adapters, 2026-12-01): the URL is
        required (KeyError if missing: a result we can't identify is
        malformed). Title and text are optional: missing or null becomes ""
        and the result is scored on what it has. One odd result must not fail
        the whole trial; that hid 14 Serper trials and skewed its average.

        Args:
            response: Firecrawl's JSON response as a dict

        Returns:
            List of SearchResult

        Raises:
            KeyError: if the response has no "data"/"web", or a result has no "url"
        """
        results = []
        for i, item in enumerate(response["data"]["web"], start=1):
            results.append(
                SearchResult(
                    rank=i,
                    url=item["url"],
                    title=item.get("title") or "",
                    text=item.get("description") or "",
                )
            )
        return results

    def add_auth_headers(self, headers: dict[str, str], api_key: str) -> dict[str, str]:
        """Add Firecrawl's API key to headers.

        Firecrawl uses: Authorization: Bearer <key>
        """
        return {**headers, "Authorization": f"Bearer {api_key}"}

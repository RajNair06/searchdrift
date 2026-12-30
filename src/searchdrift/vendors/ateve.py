"""Ateve adapter: translates between Ateve's search API and our common interface.

Ateve's request and response are close to Tavily's; the text field is "snippet".

We read "snippet" (in every result, chosen for the query), and do NOT send
"content": "content.text" returns page text, the length advantage we removed
for Exa (Score.md §4.1), and "content.highlights" came back as nearly the same
text as the snippet when checked live (2026-12-30).
"""

from searchdrift.vendors.types import HttpRequest, SearchResult


class AteveAdapter:
    """Adapter for Ateve's search API (api.ateve.ai/v1/search).

    Ateve's response format (fields we don't read are left out):
    {
      "id": "req_...",
      "results": [
        {
          "url": "https://example.com",
          "title": "Example Title",
          "snippet": "Excerpt text here..."
        },
        ...
      ]
    }

    Cost: 1 request per search.
    """

    @property
    def vendor_id(self) -> str:
        return "ateve"

    def build_request(self, query: str, k: int) -> HttpRequest:
        """Build the HTTP request for Ateve's search endpoint.

        Args:
            query: the search query
            k: number of results to request

        Returns:
            HttpRequest ready to be hashed and sent
        """
        return HttpRequest(
            method="POST",
            url="https://api.ateve.ai/v1/search",
            headers={"Content-Type": "application/json"},
            body={
                "query": query,
                "max_results": k,
                # Ateve's default, pinned: if the default changed, results
                # would change silently (looks like drift).
                "safe_search": True,
            },
        )

    def parse_response(self, response: dict) -> list[SearchResult]:
        """Parse Ateve's response into normalized SearchResults.

        Rank is the 1-based list order (results come ranked).

        Field rule (same in every adapter, 2026-12-01): the URL is required;
        a missing or null title or text becomes "" and the result is scored
        on what it has, so one odd result doesn't fail the whole trial.

        Args:
            response: Ateve's JSON response as a dict

        Returns:
            List of SearchResult

        Raises:
            KeyError: if the response has no "results", or a result has no "url"
        """
        return [
            SearchResult(
                rank=i,
                url=item["url"],
                title=item.get("title") or "",
                text=item.get("snippet") or "",
            )
            for i, item in enumerate(response["results"], start=1)
        ]

    def add_auth_headers(self, headers: dict[str, str], api_key: str) -> dict[str, str]:
        """Add Ateve's API key to headers.

        Ateve uses: Authorization: Bearer <key>
        """
        return {**headers, "Authorization": f"Bearer {api_key}"}

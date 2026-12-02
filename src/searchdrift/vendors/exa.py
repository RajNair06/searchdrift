"""Exa adapter: translates between Exa's API and our common interface.

Exa's search API has different field names than Tavily:
- "numResults" instead of "max_results"
- no snippet by default: text must be requested via "contents"

We request "highlights" (query-relevant excerpts), not "text" (the whole
page). Serper and Tavily already return a snippet chosen for the query, so
this makes all three vendors comparable. See docs/entities/Score.md §4.1.

This adapter normalizes Exa's response into our common SearchResult shape,
so the scoring layer doesn't need to know which vendor it came from.
"""

from searchdrift.vendors.types import HttpRequest, SearchResult


class ExaAdapter:
    """Adapter for Exa's search API (api.exa.ai).

    Exa's response format:
    {
      "results": [
        {
          "url": "https://example.com",
          "title": "Example Title",
          "highlights": ["excerpt 1", "excerpt 2"],  // only if requested
          ...
        },
        ...
      ]
    }

    Note: Exa returns "highlights" only if the request asks for them in
    "contents". Without them, entity questions would always score 0 on Exa.
    """

    @property
    def vendor_id(self) -> str:
        return "exa"

    def build_request(self, query: str, k: int) -> HttpRequest:
        """Build the HTTP request for Exa's search endpoint.

        Exa expects:
        - POST to https://api.exa.ai/search
        - JSON body with "query", "type" (pinned to "auto") and "numResults"
        - "contents": {"highlights": true} to get query-relevant excerpts

        Args:
            query: the search query
            k: number of results to request

        Returns:
            HttpRequest ready to be hashed and sent
        """
        return HttpRequest(
            method="POST",
            url="https://api.exa.ai/search",
            headers={"Content-Type": "application/json"},
            body={
                "query": query,
                # Pinned, not left to Exa's default: if the default changed,
                # price and results would change silently (looks like drift).
                # "auto" = $7 per 1k requests, highlights included for ≤ 10 results.
                "type": "auto",
                "numResults": k,
                # Query-relevant excerpts, not the whole page ("text"): the
                # whole page gives Exa an unfair length advantage.
                "contents": {"highlights": True},
            },
        )

    def parse_response(self, response: dict) -> list[SearchResult]:
        """Parse Exa's response into normalized SearchResults.

        Exa returns:
        {
          "results": [
            {"url": "...", "title": "...", "highlights": ["...", "..."], ...},
            ...
          ]
        }

        We extract url and title, join the highlights into one text (one
        space between excerpts), and add a 1-based rank. Missing or empty
        highlights give empty text (the result then scores on its title).

        Field rule (same in all four adapters, 2026-12-01): the URL is
        required (KeyError if missing: a result we can't identify is
        malformed). Title and text are optional: missing or null becomes ""
        and the result is scored on what it has. One odd result must not fail
        the whole trial; that hid 14 Serper trials and skewed its average.
        Trade-off: a request that forgot "contents" used to fail loudly
        (KeyError on "highlights"); now it shows up as empty text and low
        scores. Request settings are pinned and tested (test_build_request).

        Args:
            response: Exa's JSON response as a dict

        Returns:
            List of SearchResult

        Raises:
            KeyError: if the response has no "results", or a result has no "url"
        """
        results = []
        for i, item in enumerate(response["results"], start=1):
            results.append(
                SearchResult(
                    rank=i,
                    url=item["url"],
                    title=item.get("title") or "",
                    text=" ".join(item.get("highlights") or []),
                )
            )
        return results

    def add_auth_headers(self, headers: dict[str, str], api_key: str) -> dict[str, str]:
        """Add Exa's API key to headers.

        Exa uses: x-api-key: <key>
        """
        return {**headers, "x-api-key": api_key}

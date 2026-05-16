import logging

import httpx
import trafilatura

logger = logging.getLogger(__name__)


async def fetch_and_extract(url: str, *, client: httpx.AsyncClient) -> str:
    """Fetch a URL and return main-content text extracted via trafilatura.

    Failure semantics (REQ-411 / REQ-412):

    - `httpx.HTTPError` (connect / read / 4xx / 5xx via `raise_for_status`)
      propagates to the caller. A failed fetch is a fetch failure.
    - When trafilatura returns no body from successfully-fetched HTML, this
      function returns `""`. The caller treats empty text as an `"empty"`
      failure rather than substituting a feed-side `title + summary`
      snippet — embedding a snippet that did not come from the article body
      pollutes centroid / similarity computations and bypasses the
      `failed_entries` backoff that would otherwise classify the URL.
    - A `trafilatura.extract` exception (the library raises several
      subclasses on edge-case HTML) is treated as "no body extracted" and
      collapses into the same empty-string return — a library crash on
      valid HTML is a library issue, not an article-content signal.
    """
    resp = await client.get(url, follow_redirects=True)
    resp.raise_for_status()
    html = resp.text

    try:
        text = trafilatura.extract(html) or ""
    except Exception as exc:  # noqa: BLE001 — trafilatura raises various subclasses
        logger.warning("trafilatura extract failed for %s: %s", url, exc)
        text = ""

    if not text.strip():
        return ""
    return text

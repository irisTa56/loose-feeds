import logging

import httpx
import trafilatura

logger = logging.getLogger(__name__)


async def fetch_and_extract(
    url: str,
    *,
    client: httpx.AsyncClient,
    fallback_title: str | None = None,
    fallback_summary: str | None = None,
) -> str:
    """Fetch a URL and return main-content text extracted via trafilatura.

    On any failure (HTTP error, empty extraction) falls back to the feed
    `title + summary` so downstream embedding still receives non-empty text.
    Returns an empty string only when both extraction and fallback are empty —
    callers treat that as a non-embeddable item. Phase 1 uses trafilatura
    alone; CSS selectors are deferred to Phase 2.
    """
    try:
        resp = await client.get(url, follow_redirects=True)
        resp.raise_for_status()
        html = resp.text
    except httpx.HTTPError as exc:
        logger.warning("content fetch failed for %s: %s", url, exc)
        return _fallback(fallback_title, fallback_summary)

    try:
        text = trafilatura.extract(html) or ""
    except Exception as exc:  # noqa: BLE001 — trafilatura raises various subclasses
        logger.warning("trafilatura extract failed for %s: %s", url, exc)
        text = ""

    if not text.strip():
        return _fallback(fallback_title, fallback_summary)
    return text


def _fallback(title: str | None, summary: str | None) -> str:
    parts = [p for p in (title, summary) if p]
    return "\n\n".join(parts)

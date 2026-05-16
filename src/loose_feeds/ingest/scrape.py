"""Scrape-based ingester for non-RSS sites (REQ-302 / REQ-306).

Polls `site.index_url` as plain HTML, applies `site.article_url_pattern`
to each in-host `<a href>` path, and emits a `FeedEntry` per match so the
downstream pipeline is unchanged from the feed path.

CON-306: this path deliberately uses `client.get` directly rather than
`_safe_fetch`. `sites.toml` is trusted configuration; SSRF guards apply at
the discover / add-site boundary where the URL first enters the system.
"""

from __future__ import annotations

import logging
import re
import time
from urllib.parse import urlsplit

import httpx
from selectolax.parser import HTMLParser

from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.url import resolve_link
from loose_feeds.ingest.rss import FeedEntry
from loose_feeds.store.sqlite import MetadataStore

logger = logging.getLogger(__name__)


async def fetch_scrape(
    site: SiteConfig,
    store: MetadataStore,
    *,
    client: httpx.AsyncClient,
) -> list[FeedEntry]:
    """Fetch `site.index_url` and yield matching article URLs in DOM order.

    `published_at`, `title`, and `summary` are left as `None`; the existing
    `fetch_and_extract` step downstream populates body text and any incidental
    metadata trafilatura recovers. Duplicates within a single pass are
    collapsed by absolute URL.
    """
    if not site.index_url or not site.article_url_pattern:
        return []
    now = int(time.time())
    try:
        resp = await client.get(site.index_url, follow_redirects=True)
    except httpx.HTTPError as exc:
        logger.error("scrape fetch failed for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, now)
        return []
    if resp.status_code >= 400:
        logger.error("scrape fetch %s returned %d", site.id, resp.status_code)
        store.record_fetch_failure(site.id, now)
        return []

    try:
        tree = HTMLParser(resp.text)
    except Exception:  # noqa: BLE001
        logger.exception("scrape parse failed for %s", site.id)
        store.record_fetch_failure(site.id, now)
        return []

    try:
        pattern = re.compile(site.article_url_pattern)
    except re.error as exc:
        logger.error("invalid article_url_pattern for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, now)
        return []

    base_url = str(resp.url)
    seen: set[str] = set()
    out: list[FeedEntry] = []
    # REQ-310: cap on entries surfaced per pass. RSS sites get implicit
    # backfill bounding from the `published_at` age filter; scrape entries
    # have no `published_at` (URL-pattern enumeration cannot derive one), so
    # a paginated archive would otherwise let `per_pass_limit` consume
    # entries tick-by-tick indefinitely. The cap is applied here — in DOM
    # order — so an index page that puts newest entries first naturally
    # surfaces the most recent N. `None` means no cap (preserves prior
    # behavior for sites whose index is naturally small).
    cap = site.max_index_entries
    for link in tree.css("a"):
        absolute = resolve_link(base_url, link.attributes.get("href"), require_same_host=True)
        if absolute is None:
            continue
        parts = urlsplit(absolute)
        # Drop query / fragment so a single article URL with rotating tracking
        # params (e.g. `?utm_source=...`) does not produce multiple entries.
        clean = f"{parts.scheme}://{parts.netloc}{parts.path}"
        if clean in seen:
            continue
        if not pattern.search(parts.path or "/"):
            continue
        seen.add(clean)
        out.append(
            FeedEntry(
                site_id=site.id,
                url=clean,
                title=None,
                summary=None,
                published_at=None,
            )
        )
        if cap is not None and len(out) >= cap:
            break
    # Scrape sites had no feed_state write at all before site-health landed,
    # so `last_fetched_at` was never updated for them. Recording success here
    # fixes that as a side effect. `entries_observed` is wired to the
    # post-pattern-match count so the `"empty"` soft-error badge applies
    # uniformly to scrape and feed sites: an index page that suddenly stops
    # producing pattern-matching links is the same operational signal as a
    # feed that returns zero `<item>`s. If a future code path makes the
    # scrape side intentionally noisy, gate this at the call site rather
    # than silently dropping it back to the 304-equivalent default.
    store.record_fetch_success(site.id, now, entries_observed=bool(out))
    return out

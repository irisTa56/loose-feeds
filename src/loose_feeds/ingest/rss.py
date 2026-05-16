import logging
import time
from dataclasses import dataclass

import feedparser
import httpx

from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.feed_entries import (
    entry_published_at,
    filter_by_age,
    prepare_feed_entries,
)
from loose_feeds.store.sqlite import FeedState, MetadataStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedEntry:
    """Ingest-side shape: a `PreparedEntry` plus the owning `site_id`.

    Stays in `ingest/` because only ingest knows about `SiteConfig.id`;
    the discover preview operates on `PreparedEntry` (in
    `domain/feed_entries`) directly and never materializes a `FeedEntry`.
    """

    site_id: str
    url: str
    title: str | None
    summary: str | None
    published_at: int | None


def _conditional_headers(state: FeedState | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if state and state.etag:
        headers["If-None-Match"] = state.etag
    if state and state.last_modified:
        headers["If-Modified-Since"] = state.last_modified
    return headers


async def fetch_feed(
    site: SiteConfig,
    store: MetadataStore,
    *,
    client: httpx.AsyncClient,
    max_article_age_days: int | None = None,
) -> list[FeedEntry]:
    """Fetch a single feed using a conditional GET when ETag/Last-Modified is known.

    Returns parsed entries (empty list on 304 Not Modified, transport failure,
    or malformed feed). The feed_state row is persisted only after the body
    parses successfully — otherwise a one-time XML breakage would lock us into
    a permanent 304 loop because the next request would carry the broken-fetch
    ETag.
    """
    state = store.get_feed_state(site.id)
    try:
        resp = await client.get(
            site.feed_url,
            headers=_conditional_headers(state),
            follow_redirects=True,
        )
    except httpx.HTTPError as exc:
        logger.error("feed fetch failed for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, int(time.time()))
        return []

    now = int(time.time())
    if resp.status_code == 304:
        # 304 = source confirms our cached body. Counts as success for health
        # purposes; the COALESCE semantic preserves the prior `etag` /
        # `last_modified` without a special-case branch here.
        store.record_fetch_success(site.id, now)
        return []
    if resp.status_code >= 400:
        logger.error("feed fetch %s returned %d", site.id, resp.status_code)
        store.record_fetch_failure(site.id, now)
        return []

    parsed = feedparser.parse(resp.content)
    raw_entries = getattr(parsed, "entries", []) or []
    # `bozo=True with no entries` is treated as a parse failure (dead path),
    # not an empty observation. The body was unparseable; we have no evidence
    # of feed health at all. `bozo=True with entries` (feedparser recovered
    # some items) falls through to the success path below, where the resolved
    # entry count drives the empty counter normally.
    if getattr(parsed, "bozo", False) and not raw_entries:
        logger.error(
            "feed parse failed for %s: %s",
            site.id,
            getattr(parsed, "bozo_exception", "unknown"),
        )
        store.record_fetch_failure(site.id, now)
        return []

    # Resolve URLs + order once. The age-filter, ingest output, and the
    # `entries_observed` empty-pass signal all consume slices of this one
    # list, and the discover preview goes through the same pipeline (see
    # `prepare_feed_entries`).
    prepared_all = prepare_feed_entries(parsed, str(resp.url))

    # `last_entry_published_at` deliberately re-scans `raw_entries` rather
    # than reusing `prepared_all`: the field's contract is "newest pubDate
    # the feed declared", which must include entries whose URLs are
    # unresolvable (e.g. fragment-only links) — those still legitimately
    # carry a declared date, and the site-health detail page surfaces this
    # as informational metadata independent of whether ingest could
    # consume the entry.
    last_entry_published_at = max(
        (ts for ts in (entry_published_at(e) for e in raw_entries) if ts is not None),
        default=None,
    )

    age_cutoff_ts = now - max_article_age_days * 86400 if max_article_age_days is not None else None
    prepared = filter_by_age(prepared_all, age_cutoff_ts)
    if age_cutoff_ts is not None:
        age_dropped = len(prepared_all) - len(prepared)
        if age_dropped > 0:
            logger.info(
                "max_article_age_days=%d dropped %d entries from feed %s",
                max_article_age_days,
                age_dropped,
                site.id,
            )

    # `entries_observed` semantics: the boundary is "did the feed deliver
    # any entry whose URL we can actually use" — i.e., post-`resolve_link`,
    # PRE-age-filter. Two asymmetries this draws:
    #
    #   - Age-filter drops are NOT counted as empty. A feed of year-0001
    #     docs is not in a soft-error state; `max_article_age_days` is an
    #     operator-intended filter.
    #   - `resolve_link` drops ARE counted as empty. A feed emitting only
    #     fragment-only / `javascript:` / non-http hrefs is malformed at
    #     the source, and that is exactly what this badge is for.
    store.record_fetch_success(
        site.id,
        now,
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
        last_entry_published_at=last_entry_published_at,
        entries_observed=bool(prepared_all),
    )
    return [
        FeedEntry(
            site_id=site.id,
            url=p.url,
            title=p.title,
            summary=p.summary,
            published_at=p.published_at,
        )
        for p in prepared
    ]

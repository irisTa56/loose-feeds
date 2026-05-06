import calendar
import logging
import time
from dataclasses import dataclass

import feedparser
import httpx

from loose_feeds.config.sites import SiteConfig
from loose_feeds.store.sqlite import FeedState, MetadataStore

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class FeedEntry:
    site_id: str
    url: str
    title: str | None
    summary: str | None
    published_at: int | None


def _entry_published_at(entry: object) -> int | None:
    # feedparser returns *_parsed as UTC time.struct_time. time.mktime() would
    # interpret them as local time and shift by the host TZ offset, so use
    # calendar.timegm to keep the UTC contract.
    for key in ("published_parsed", "updated_parsed"):
        v = getattr(entry, key, None)
        if v:
            try:
                return int(calendar.timegm(v))
            except (TypeError, ValueError, OverflowError):
                continue
    return None


def _conditional_headers(state: FeedState | None) -> dict[str, str]:
    headers: dict[str, str] = {}
    if state and state.etag:
        headers["If-None-Match"] = state.etag
    if state and state.last_modified:
        headers["If-Modified-Since"] = state.last_modified
    return headers


def _parsed_to_entries(parsed: object, site_id: str) -> list[FeedEntry]:
    out: list[FeedEntry] = []
    for entry in getattr(parsed, "entries", []):
        link = getattr(entry, "link", None)
        if not link:
            continue
        out.append(
            FeedEntry(
                site_id=site_id,
                url=str(link),
                title=getattr(entry, "title", None) or None,
                summary=getattr(entry, "summary", None) or None,
                published_at=_entry_published_at(entry),
            )
        )
    return out


async def fetch_feed(
    site: SiteConfig,
    store: MetadataStore,
    *,
    client: httpx.AsyncClient,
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
        return []

    now = int(time.time())
    if resp.status_code == 304:
        # Refresh last_fetched_at only; ETag/Last-Modified are unchanged.
        store.upsert_feed_state(
            site.id,
            etag=state.etag if state else None,
            last_modified=state.last_modified if state else None,
            last_fetched_at=now,
        )
        return []
    if resp.status_code >= 400:
        logger.error("feed fetch %s returned %d", site.id, resp.status_code)
        return []

    parsed = feedparser.parse(resp.content)
    if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", []):
        logger.error(
            "feed parse failed for %s: %s",
            site.id,
            getattr(parsed, "bozo_exception", "unknown"),
        )
        return []

    store.upsert_feed_state(
        site.id,
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
        last_fetched_at=now,
    )
    return _parsed_to_entries(parsed, site.id)

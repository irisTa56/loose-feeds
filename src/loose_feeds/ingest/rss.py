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


def entry_published_at(entry: object) -> int | None:
    """Extract a UTC unix timestamp from a feedparser entry, or None.

    Shared with `domain/discover.py` so the registration preview and the
    ingest pipeline agree on what counts as "dated" and on the resulting
    chronological order. If you teach this to recognize a new date field,
    both the dated-count surfaced at registration and the per-pass order
    update together — the whole point of having a single helper.

    feedparser returns `*_parsed` as UTC `time.struct_time`. `time.mktime()`
    would interpret them as local time and shift by the host TZ offset, so
    use `calendar.timegm` to keep the UTC contract.
    """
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
                published_at=entry_published_at(entry),
            )
        )
    # Stable sort by published_at DESC so `per_pass_limit` consumes newest
    # entries first when the source order is something other than reverse
    # chronological (e.g. akash.network/blog.xml is sorted by title). Entries
    # without a parseable date keep their source order at the tail — the
    # discover-side `dated_entry_count` surfaces this to the operator at
    # registration time so the fallback is visible. Two passes (rather than
    # one tuple key with an `or 0` fallback) so an entry with `published_at
    # == 0` (epoch) is not silently sort-keyed alongside undated entries.
    dated = [e for e in out if e.published_at is not None]
    undated = [e for e in out if e.published_at is None]
    dated.sort(key=lambda e: e.published_at if e.published_at is not None else 0, reverse=True)
    return dated + undated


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
    if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", []):
        logger.error(
            "feed parse failed for %s: %s",
            site.id,
            getattr(parsed, "bozo_exception", "unknown"),
        )
        store.record_fetch_failure(site.id, now)
        return []

    entries = _parsed_to_entries(parsed, site.id)
    last_entry_published_at = max(
        (e.published_at for e in entries if e.published_at is not None),
        default=None,
    )
    store.record_fetch_success(
        site.id,
        now,
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
        last_entry_published_at=last_entry_published_at,
    )
    return entries

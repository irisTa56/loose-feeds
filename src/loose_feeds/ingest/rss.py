import calendar
import logging
import time
from dataclasses import dataclass

import feedparser
import httpx

from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.url import resolve_link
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


def _parsed_to_entries(
    parsed: object,
    site_id: str,
    base_url: str,
    *,
    age_cutoff_ts: int | None = None,
) -> list[FeedEntry]:
    out: list[FeedEntry] = []
    for entry in getattr(parsed, "entries", []):
        # Feeds occasionally emit relative `<link>` values (no `xml:base`,
        # no `<link rel="self">`). feedparser returns those as-is, which
        # then explodes downstream in `httpx.get` with `ValueError: unknown
        # url type`. `resolve_link` normalizes against the feed's final URL
        # (post-redirect — `str(resp.url)`) so the entry always carries an
        # absolute URL keyed off the actually-serving host.
        # No same-host guard: cross-host links are legitimate for syndication
        # aggregators; downstream dedupe via `canonicalize` (REQ-002) handles
        # the resulting duplication across sites.
        absolute = resolve_link(base_url, getattr(entry, "link", None))
        if absolute is None:
            continue
        published_at = entry_published_at(entry)
        # `age_cutoff_ts` filters only entries that carry a parseable date;
        # undated entries pass through so feeds that legitimately omit dates
        # are not silently filtered (settings docstring in `config/settings.py`
        # spells out the rationale). The motivating case is Hugo-generated
        # docs feeds emitting `pubDate: Mon, 01 Jan 0001 ...` for every page;
        # the timestamp parses far below any reasonable cutoff and is dropped
        # by the generic `published_at < age_cutoff_ts` check below — nothing
        # in this branch depends on the value being negative.
        if age_cutoff_ts is not None and published_at is not None and published_at < age_cutoff_ts:
            continue
        out.append(
            FeedEntry(
                site_id=site_id,
                url=absolute,
                title=getattr(entry, "title", None) or None,
                summary=getattr(entry, "summary", None) or None,
                published_at=published_at,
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

    # `last_entry_published_at` records what the feed *declared* — used by the
    # site-health detail page as informational metadata. Compute it from the
    # unfiltered parse so the filter does not erase the diagnostic signal
    # (a Hugo year-0001 feed shows year-0001 here, which tells the operator
    # exactly why `max_article_age_days` is doing work; a feed whose newest
    # entry is older than the window shows that age, so the operator can see
    # the feed has gone quiet rather than seeing a blank field).
    last_entry_published_at = max(
        (ts for ts in (entry_published_at(e) for e in raw_entries) if ts is not None),
        default=None,
    )

    age_cutoff_ts = now - max_article_age_days * 86400 if max_article_age_days is not None else None
    if age_cutoff_ts is not None:
        # Count exact age-filter drops separately from `_parsed_to_entries`'s
        # other rejections (relative-link / non-http schemes via `resolve_link`)
        # so the log line reflects only what `max_article_age_days` did. The
        # per-entry re-eval is O(entries) and not load-bearing — feed sizes
        # are small.
        age_dropped = sum(
            1
            for e in raw_entries
            if (ts := entry_published_at(e)) is not None and ts < age_cutoff_ts
        )
        if age_dropped > 0:
            logger.info(
                "max_article_age_days=%d dropped %d entries from feed %s",
                max_article_age_days,
                age_dropped,
                site.id,
            )
    entries = _parsed_to_entries(parsed, site.id, str(resp.url), age_cutoff_ts=age_cutoff_ts)
    # `entries_observed` semantics: the boundary is "did the feed deliver any
    # entry whose URL we can actually use" — i.e., post-`resolve_link`,
    # PRE-age-filter. Two asymmetries this draws:
    #
    #   - Age-filter drops are NOT counted as empty. A feed of year-0001 docs
    #     is not in a soft-error state; `max_article_age_days` is an
    #     operator-intended filter.
    #   - `resolve_link` drops ARE counted as empty. A feed emitting only
    #     fragment-only / `javascript:` / non-http hrefs is malformed at the
    #     source, and that is exactly what this badge is for.
    #
    # Counted inline to avoid threading a second return value through
    # `_parsed_to_entries`; feed sizes are small so the O(N) re-eval is free.
    resolvable_count = sum(
        1 for e in raw_entries if resolve_link(str(resp.url), getattr(e, "link", None)) is not None
    )
    store.record_fetch_success(
        site.id,
        now,
        etag=resp.headers.get("ETag"),
        last_modified=resp.headers.get("Last-Modified"),
        last_entry_published_at=last_entry_published_at,
        entries_observed=bool(resolvable_count),
    )
    return entries

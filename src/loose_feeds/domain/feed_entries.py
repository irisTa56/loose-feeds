"""Shared feed-entry pipeline (URL resolution, ordering, age filtering).

Lives in `domain/` rather than `ingest/` because both `ingest/rss.py` and
`domain/discover.py` need exactly the same logic to keep "what the operator
previews at registration" aligned with "what the pipeline will actually
ingest" (REQ-303). Placing it under `ingest/` would force `domain/` to
depend on `ingest/`, which inverts the intended layer direction
(`domain` is the shared core; `ingest` is a feature module).

`FeedEntry` (ingest-specific shape with `site_id`) deliberately stays in
`ingest/rss.py` — it is consumed by the ingest pipeline and the scrape
adapter, neither of which `domain/` needs to know about.
"""

from __future__ import annotations

import calendar
from dataclasses import dataclass

from loose_feeds.domain.url import resolve_link


@dataclass(frozen=True)
class PreparedEntry:
    """A feedparser entry after URL resolution and ordering, before any
    consumer-specific shaping (e.g. attaching `site_id`).

    Lives separately from `FeedEntry` so the discover-side preview, which
    does not have a `SiteConfig` in hand, can consume the same pipeline
    without inventing a placeholder `site_id`. `title` / `summary` are
    carried through so `fetch_feed`'s `FeedEntry` shaping is a flat field
    copy and the discover side does not need to re-extract them.
    """

    url: str
    title: str | None
    summary: str | None
    published_at: int | None


def entry_published_at(entry: object) -> int | None:
    """Extract a UTC unix timestamp from a feedparser entry, or None.

    Single source of truth for "what counts as dated" — every consumer
    (ingest pipeline, discover preview, any future surface) reaches
    `published_at` through this function, so teaching it to recognize a
    new date field updates every downstream signal in lockstep (dated
    count, order, age filter eligibility).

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


def prepare_feed_entries(
    parsed: object,
    base_url: str,
) -> list[PreparedEntry]:
    """Resolve URLs and order a feedparser-parsed feed.

    Single source of truth for the feed-entry pipeline: every consumer
    (`fetch_feed`, the discover preview at
    `domain/discover.py::_validate_candidate`, any future surface) goes
    through this function, so URL resolution rules, ordering, and which
    `<link>` shapes are accepted cannot diverge. The previous arrangement
    had each side reimplement the same loop with "mirror this on the other
    side" comments — the structural smell that let new behavior (the age
    filter; future fields) leak in on one side only.

    Steps applied (in order):

    1. **URL resolution** via `resolve_link` against `base_url` (the feed's
       post-redirect URL). Entries with unresolvable links (`#fragment` /
       `javascript:` / non-http(s) / missing) are dropped. No same-host
       guard — cross-host links from syndication aggregators are legitimate
       and dedupe via `canonicalize` (REQ-002).
    2. **Ordering**: dated entries by `published_at` DESC, undated entries
       in source order at the tail. Two-pass (rather than `or 0` tuple key)
       so an entry with `published_at == 0` (epoch) is not silently
       sort-keyed alongside undated entries. The `per_pass_limit` contract
       relies on this order at ingest, and the discover preview uses the
       same order so `sample_urls[:5]` matches what ingest will consume
       first (REQ-303).

    **No age filter here.** That filter is applied *outside* this function
    (see `filter_by_age`, called by `fetch_feed` and `_validate_candidate`)
    because callers also need the pre-filter set: `fetch_feed` counts
    URL-resolvable entries for the soft-error `consecutive_empty_passes`
    signal regardless of the age window. Bundling the filter here would
    either re-walk the entries or return a second list — both worse than
    splitting the pipeline at this seam.
    """
    out: list[PreparedEntry] = []
    for entry in getattr(parsed, "entries", []) or []:
        absolute = resolve_link(base_url, getattr(entry, "link", None))
        if absolute is None:
            continue
        out.append(
            PreparedEntry(
                url=absolute,
                title=getattr(entry, "title", None) or None,
                summary=getattr(entry, "summary", None) or None,
                published_at=entry_published_at(entry),
            )
        )
    dated = [p for p in out if p.published_at is not None]
    undated = [p for p in out if p.published_at is None]
    dated.sort(key=lambda p: p.published_at if p.published_at is not None else 0, reverse=True)
    return dated + undated


def filter_by_age(
    prepared: list[PreparedEntry],
    age_cutoff_ts: int | None,
) -> list[PreparedEntry]:
    """Drop dated entries older than `age_cutoff_ts`. Undated entries pass
    through unchanged. `age_cutoff_ts is None` is the identity transform.

    Split from `prepare_feed_entries` so callers can observe both the
    pre-filter set (for diagnostics: `last_entry_published_at`, the
    `consecutive_empty_passes` "resolvable entries observed" signal) and
    the post-filter set (for what actually gets ingested / previewed).
    """
    if age_cutoff_ts is None:
        return prepared
    return [p for p in prepared if p.published_at is None or p.published_at >= age_cutoff_ts]

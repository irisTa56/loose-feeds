from __future__ import annotations

import enum
import hashlib
import logging
import sqlite3
import time
from dataclasses import dataclass
from typing import TYPE_CHECKING

import httpx

from loose_feeds.config.settings import DEFAULT_HTTP_HEADERS, AppSettings
from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.url import canonicalize
from loose_feeds.embed.base import Embedder
from loose_feeds.ingest.browser import (
    fetch_and_extract_via_browser,
    fetch_feed_via_browser,
    fetch_scrape_via_browser,
)
from loose_feeds.ingest.extract import ExtractedArticle, fetch_and_extract
from loose_feeds.ingest.rss import FeedEntry, fetch_feed
from loose_feeds.ingest.scrape import fetch_scrape
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore

if TYPE_CHECKING:
    from loose_feeds.domain.components import Components

logger = logging.getLogger(__name__)

# REQ-404 (revised in Phase 5): per-URL exponential backoff.
#
# Schedule: `backoff(N) = ingest_interval_sec * 2**N`, capped at
# `_FAILURE_BACKOFF_MAX_SECONDS` (24 hr, reached at failure_count = 6).
# The base equals one ingest tick, so after the first failure the URL waits
# at least 2 ticks before the next retry (ASSUMPTION-401: the tick after the
# failure is always suppressed; the tick after that retries).
#
# The base is sourced from the caller's `ingest_interval_sec` rather than a
# module constant so an operator changing the scheduler interval does not
# silently desync the backoff schedule from the tick cadence. Tests can rely
# on the default via `DEFAULT_INGEST_INTERVAL_SEC`; production callers must
# pass `settings.ingest_interval_sec` explicitly (see scheduler/runner.py
# and api/routes_jobs.py).
_FAILURE_BACKOFF_MAX_SECONDS = 86400

# Test-ergonomics defaults. Production callers MUST pass the live
# `AppSettings` values; the defaults here exist only so tests that do not
# exercise the affected behavior can omit the kwarg. Sourcing from
# `AppSettings.model_fields[...].default` makes the link to settings a
# single declaration: an operator changing the AppSettings default
# automatically updates the run_ingest default, with no separate drift
# guard required.
DEFAULT_INGEST_INTERVAL_SEC: int = AppSettings.model_fields["ingest_interval_sec"].default
DEFAULT_HTTP_TIMEOUT_SEC: float = AppSettings.model_fields["http_timeout_sec"].default
DEFAULT_MAX_ARTICLE_AGE_DAYS: int | None = AppSettings.model_fields["max_article_age_days"].default


def _backoff_seconds(failure_count: int, *, base_seconds: int) -> int:
    return min(base_seconds * (2**failure_count), _FAILURE_BACKOFF_MAX_SECONDS)


def article_id_for(canonical_url: str) -> str:
    """First 32 hex chars of SHA-256(canonical_url) (PAT-004)."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class IngestReport:
    # Count of entries enumerated from feed / scrape index pages, before
    # dedupe and before any per-entry HTTP fetch. NOT the count of articles
    # actually downloaded — most are typically duplicates of known canonical
    # URLs and are short-circuited before `fetch_and_extract` runs. The
    # accounting identity is
    # `seen_entries == new_articles + skipped_duplicates + failed
    #               + skipped_recent_failure + skipped_excluded`.
    seen_entries: int
    new_articles: int
    skipped_duplicates: int
    failed: int
    # Per-URL backoff (failed_entries within window): transient — the URL
    # might recover on a later tick. Operationally separate from
    # `skipped_excluded` (permanent operator-initiated exclusion).
    skipped_recent_failure: int
    skipped_excluded: int

    def format_summary(self) -> str:
        """Single source of truth for the human log line. Both the scheduler
        loop and the manual-ingest HTTP endpoint render the same body via
        this method so a future field addition only has to land here."""
        return (
            f"new={self.new_articles} dup={self.skipped_duplicates} "
            f"failed={self.failed} backoff={self.skipped_recent_failure} "
            f"excluded={self.skipped_excluded} "
            f"(seen={self.seen_entries} entries from feed/index pages)"
        )


class _Outcome(enum.Enum):
    NEW = enum.auto()
    DUPLICATE = enum.auto()
    FAILED = enum.auto()
    SKIPPED = enum.auto()
    # Operator-initiated permanent exclusion. Shares the
    # "do-not-consume-per_pass_limit" property with SKIPPED but is reported
    # separately so log lines distinguish transient backoff from intent.
    EXCLUDED = enum.auto()


@dataclass
class _Context:
    """Bundle of dependencies threaded through the per-entry pipeline."""

    meta: MetadataStore
    vector: VectorStore
    embedder: Embedder
    http_client: httpx.AsyncClient
    # Backoff base derived from the caller's scheduler interval — see the
    # `_FAILURE_BACKOFF_MAX_SECONDS` block comment for the coupling.
    backoff_base_seconds: int
    # `components` is required only on the browser-dispatch path
    # (REQ-908): the per-article `_safe_extract` and `fetch_feed_via_browser`
    # / `fetch_scrape_via_browser` all reach Playwright through
    # `components.ensure_browser()`. The httpx path never touches it. Tests
    # that exercise only the httpx path can omit `components` and the
    # site-level dispatch will short-circuit before any browser call.
    components: Components | None = None
    http_timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC


async def run_ingest(
    meta: MetadataStore,
    vector: VectorStore,
    embedder: Embedder,
    sites: list[SiteConfig],
    *,
    ingest_interval_sec: int = DEFAULT_INGEST_INTERVAL_SEC,
    max_article_age_days: int | None = DEFAULT_MAX_ARTICLE_AGE_DAYS,
    http_timeout_sec: float = DEFAULT_HTTP_TIMEOUT_SEC,
    http_client: httpx.AsyncClient | None = None,
    components: Components | None = None,
) -> IngestReport:
    """Run one ingest pass: feed fetch -> entry enumeration -> dedupe ->
    extract -> embed -> persist (status="pending"). Re-ingest of the same
    canonical URL is a no-op (REQ-002).

    URLs with a recent failure record in `failed_entries` are short-circuited
    as `_Outcome.SKIPPED` per REQ-401; URLs in `excluded_urls` short-circuit
    as `_Outcome.EXCLUDED` per REQ-409. Neither consumes `per_pass_limit`
    (REQ-405).
    """
    owns_http = http_client is None
    if http_client is None:
        http_client = httpx.AsyncClient(
            timeout=DEFAULT_HTTP_TIMEOUT_SEC,
            headers=DEFAULT_HTTP_HEADERS,
        )
    ctx = _Context(
        meta=meta,
        vector=vector,
        embedder=embedder,
        http_client=http_client,
        backoff_base_seconds=ingest_interval_sec,
        components=components,
        http_timeout_sec=http_timeout_sec,
    )

    fetched = 0
    counts = dict.fromkeys(_Outcome, 0)
    try:
        for site in sites:
            # REQ-908: dispatch fans out across the cross-product of
            # backing-shape (REQ-304) and transport (REQ-901). The browser
            # path needs `components` so it can reach Playwright via
            # `ensure_browser`; a flagged site with `components=None`
            # cannot run and raises explicitly (better than silently
            # falling back to httpx, which would defeat the point of the
            # flag).
            if site.requires_browser:
                if components is None:
                    raise RuntimeError(
                        f"site {site.id!r} has requires_browser=true but run_ingest "
                        "was called without `components=`; the browser path needs "
                        "Components.ensure_browser to reach Playwright"
                    )
                if site.kind == "scrape":
                    entries = await fetch_scrape_via_browser(
                        site,
                        meta,
                        components=components,
                        http_timeout_sec=http_timeout_sec,
                    )
                else:
                    entries = await fetch_feed_via_browser(
                        site,
                        meta,
                        components=components,
                        http_timeout_sec=http_timeout_sec,
                        max_article_age_days=max_article_age_days,
                    )
            elif site.kind == "scrape":
                # Scrape entries have no `published_at` (URL-pattern enumeration
                # cannot derive one), so `max_article_age_days` is a no-op here
                # by construction — the filter only drops entries with a
                # parseable date.
                entries = await fetch_scrape(site, meta, client=http_client)
            else:
                entries = await fetch_feed(
                    site,
                    meta,
                    client=http_client,
                    max_article_age_days=max_article_age_days,
                )
            fetched += len(entries)
            # REQ-305 / GUD-302: per-pass rate limit on *new* entries. Dedupe
            # against existing canonical URLs happens inside `_process_entry`,
            # so DUPLICATE outcomes do not count against the cap — only NEW
            # ones do. The cap therefore caps backfill bandwidth per tick
            # rather than capping total ingest (an unbounded index page is
            # consumed across multiple passes). For a steady-state site that
            # publishes a few entries per pass, the cap is a no-op.
            new_this_pass = 0
            for entry in entries:
                outcome = await _process_entry(ctx, site, entry)
                counts[outcome] += 1
                if outcome is _Outcome.NEW:
                    new_this_pass += 1
                    if site.per_pass_limit is not None and new_this_pass >= site.per_pass_limit:
                        logger.info(
                            "per_pass_limit=%d reached for site %s; "
                            "remaining entries deferred to next pass",
                            site.per_pass_limit,
                            site.id,
                        )
                        break
    finally:
        if owns_http:
            await http_client.aclose()

    return IngestReport(
        seen_entries=fetched,
        new_articles=counts[_Outcome.NEW],
        skipped_duplicates=counts[_Outcome.DUPLICATE],
        failed=counts[_Outcome.FAILED],
        skipped_recent_failure=counts[_Outcome.SKIPPED],
        skipped_excluded=counts[_Outcome.EXCLUDED],
    )


async def _process_entry(
    ctx: _Context,
    site: SiteConfig,
    entry: FeedEntry,
) -> _Outcome:
    """Dedupe, extract, embed, and persist a single feed entry.

    Each helper either returns a result or raises; this function owns the
    failure-handling policy so `run_ingest` stays a clean orchestration loop.
    """
    canon = canonicalize(entry.url)
    # Pre-check ordering (REQ-409). Each predicate is one SQLite point lookup
    # via the shared `_conn`; an operator-initiated exclude landing AFTER
    # this block but before the success-path persist creates a narrow
    # cross-table-invariant race (see RISK-407 in the plan / repaired
    # eventually on the next tick's DUPLICATE branch). `record_failure` is
    # hardened against the symmetric failure-path race via single-statement
    # SQL (`MetadataStore.record_failure`).
    # 1. `articles` row exists -> DUPLICATE (operative state; clear stale failure).
    # 2. `excluded_urls` row exists -> EXCLUDED (no failure-row touch).
    # 3. `failed_entries` row exists AND now - last_failed_at < backoff(count) -> SKIPPED.
    # 4. Proceed with extract / embed / insert.
    if ctx.meta.get_by_canonical_url(canon) is not None:
        ctx.meta.clear_failure(canon)
        return _Outcome.DUPLICATE
    if ctx.meta.is_excluded(canon):
        return _Outcome.EXCLUDED
    failure = ctx.meta.get_failure(canon)
    if failure is not None:
        last_failed_at, failure_count, _ = failure
        if int(time.time()) - last_failed_at < _backoff_seconds(
            failure_count, base_seconds=ctx.backoff_base_seconds
        ):
            return _Outcome.SKIPPED

    extracted = await _safe_extract(entry, ctx, site=site)
    if extracted is None:
        ctx.meta.record_failure(canon, "extract")
        return _Outcome.FAILED
    if not extracted.text.strip():
        # Both extraction and feed metadata were empty. Embedding the canonical
        # URL alone yields a meaningless vector that would pollute similarity
        # search and history centroids, so drop the entry.
        logger.warning("no embeddable text for %s; skipping", entry.url)
        ctx.meta.record_failure(canon, "empty")
        return _Outcome.FAILED

    vec = _safe_embed(ctx.embedder, extracted.text, entry.url)
    if vec is None:
        ctx.meta.record_failure(canon, "embed")
        return _Outcome.FAILED

    aid = article_id_for(canon)
    # REQ-309: `fetched_at` is unconditionally the ingest timestamp. Decay
    # uses this clock; `published_at` is preserved separately as informational
    # metadata when the source format provides it.
    fetched_at = int(time.time())

    # Failure-mode note (RISK-101): the SQLite-first write order means a
    # crash between the two writes leaves a SQLite row with no LanceDB row —
    # the same orphan window as before, with the surface moved from "SQLite
    # row with NULL content" to "SQLite row missing in LanceDB".
    insert_outcome = _safe_insert(ctx.meta, aid, canon, site, entry, extracted, fetched_at)
    if insert_outcome is _Outcome.FAILED:
        ctx.meta.record_failure(canon, "insert")
        return insert_outcome
    if insert_outcome is _Outcome.DUPLICATE:
        # IntegrityError branch: a parallel writer landed the row, so any
        # stale failure record is no longer load-bearing.
        ctx.meta.clear_failure(canon)
        return insert_outcome

    if not _safe_vector_upsert(ctx.vector, aid, vec, fetched_at, entry.url, extracted.text):
        ctx.meta.record_failure(canon, "vector")
        return _Outcome.FAILED
    # REQ-403: success path clears any prior failure record (covers a URL
    # that previously failed at embed/vector and is now being retried after
    # backoff).
    ctx.meta.clear_failure(canon)
    # The site-health surface reads `last_new_article_at` for staleness.
    # `_process_entry` is the single producer — `submit_url` has no
    # `site_id` and intentionally never advances any site's staleness clock.
    ctx.meta.record_new_article(entry.site_id, fetched_at)
    return _Outcome.NEW


async def _safe_extract(
    entry: FeedEntry,
    ctx: _Context,
    *,
    site: SiteConfig,
) -> ExtractedArticle | None:
    """Per-article body extraction with site-level transport dispatch.

    Tri-valued return (GUD-1401):

    - `None` — transport / unexpected exception → caller records
      `_Outcome.FAILED` with `last_error="extract"` (REQ-411).
    - `ExtractedArticle("", None)` — HTTP succeeded but body
      unextractable → caller classifies as `"empty"` (REQ-412).
    - `ExtractedArticle(text, title_or_None)` — success.

    The two failure shapes MUST stay distinguishable; collapsing them
    would lose the existing classification. The broad `except` is the
    per-entry loop guard — one bad URL must not kill the loop —
    retained for both transports so the failure boundary is uniform.
    """
    if site.requires_browser:
        if ctx.components is None:
            logger.error(
                "extract for %s: site %s flagged requires_browser but "
                "ctx.components is unset; failing the entry",
                entry.url,
                site.id,
            )
            return None
        try:
            return await fetch_and_extract_via_browser(
                entry.url,
                components=ctx.components,
                http_timeout_sec=ctx.http_timeout_sec,
            )
        except Exception:  # noqa: BLE001 — same loop-guard rationale as httpx path
            logger.exception("browser extract failed for %s", entry.url)
            return None
    try:
        return await fetch_and_extract(entry.url, client=ctx.http_client)
    except Exception:  # noqa: BLE001 — never let one entry kill the loop
        logger.exception("extract failed for %s", entry.url)
        return None


def _safe_embed(embedder: Embedder, text: str, url: str) -> list[float] | None:
    try:
        [vec] = embedder.embed([text])
    except Exception:  # noqa: BLE001
        logger.exception("embed failed for %s", url)
        return None
    return vec


def _safe_insert(
    meta: MetadataStore,
    aid: str,
    canon: str,
    site: SiteConfig,
    entry: FeedEntry,
    extracted: ExtractedArticle,
    fetched_at: int,
) -> _Outcome:
    # REQ-1403 precedence: feed-side title wins over extracted when
    # non-empty after strip. Scrape entries are constructed with
    # `entry.title=None` (CON-1400), so the fallback path is the realistic
    # production driver. The blank-string branch is the atypical-feed
    # defensive case (TASK-1442).
    feed_title = entry.title.strip() if entry.title else ""
    title_for_insert = feed_title or extracted.title
    try:
        meta.insert_article(
            id=aid,
            canonical_url=canon,
            status="pending",
            source_id=site.id,
            title=title_for_insert,
            fetched_at=fetched_at,
            summary=entry.summary,
            published_at=entry.published_at,
        )
    except sqlite3.IntegrityError:
        # Concurrent ingest landed the same canonical URL first. Any other
        # sqlite error (NOT NULL, disk full, schema) is reported as `failed`
        # so it does not silently masquerade as a duplicate.
        logger.info("duplicate insert for %s", entry.url)
        return _Outcome.DUPLICATE
    except sqlite3.Error:
        logger.exception("insert failed for %s", entry.url)
        return _Outcome.FAILED
    return _Outcome.NEW


def _safe_vector_upsert(
    vector: VectorStore,
    aid: str,
    vec: list[float],
    fetched_at: int,
    url: str,
    content: str,
) -> bool:
    """Persist the embedding plus the body text colocated in LanceDB."""
    try:
        vector.upsert(aid, vec, fetched_at, content=content)
    except Exception:  # noqa: BLE001
        logger.exception("vector upsert failed for %s", url)
        return False
    return True

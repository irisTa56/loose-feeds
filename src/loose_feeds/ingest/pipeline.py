import enum
import hashlib
import logging
import sqlite3
import time
from dataclasses import dataclass

import httpx

from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.url import canonicalize
from loose_feeds.embed.base import Embedder
from loose_feeds.ingest.extract import fetch_and_extract
from loose_feeds.ingest.rss import FeedEntry, fetch_feed
from loose_feeds.ingest.scrape import fetch_scrape
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore

logger = logging.getLogger(__name__)


def article_id_for(canonical_url: str) -> str:
    """First 32 hex chars of SHA-256(canonical_url) (PAT-004)."""
    return hashlib.sha256(canonical_url.encode("utf-8")).hexdigest()[:32]


@dataclass(frozen=True)
class IngestReport:
    fetched_entries: int
    new_articles: int
    skipped_duplicates: int
    failed: int


class _Outcome(enum.Enum):
    NEW = enum.auto()
    DUPLICATE = enum.auto()
    FAILED = enum.auto()


@dataclass
class _Context:
    """Bundle of dependencies threaded through the per-entry pipeline."""

    meta: MetadataStore
    vector: VectorStore
    embedder: Embedder
    http_client: httpx.AsyncClient


async def run_ingest(
    meta: MetadataStore,
    vector: VectorStore,
    embedder: Embedder,
    sites: list[SiteConfig],
    *,
    http_client: httpx.AsyncClient | None = None,
) -> IngestReport:
    """Run one ingest pass: feed fetch -> entry enumeration -> dedupe ->
    extract -> embed -> persist (status="pending"). Re-ingest of the same
    canonical URL is a no-op (REQ-002).
    """
    owns_http = http_client is None
    if http_client is None:
        http_client = httpx.AsyncClient(timeout=30.0)
    ctx = _Context(meta=meta, vector=vector, embedder=embedder, http_client=http_client)

    fetched = 0
    counts = dict.fromkeys(_Outcome, 0)
    try:
        for site in sites:
            if site.kind == "scrape":
                entries = await fetch_scrape(site, meta, client=http_client)
            else:
                entries = await fetch_feed(site, meta, client=http_client)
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
        fetched_entries=fetched,
        new_articles=counts[_Outcome.NEW],
        skipped_duplicates=counts[_Outcome.DUPLICATE],
        failed=counts[_Outcome.FAILED],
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
    if ctx.meta.get_by_canonical_url(canon) is not None:
        return _Outcome.DUPLICATE

    text = await _safe_extract(entry, ctx.http_client)
    if text is None:
        return _Outcome.FAILED
    if not text.strip():
        # Both extraction and feed metadata were empty. Embedding the canonical
        # URL alone yields a meaningless vector that would pollute similarity
        # search and history centroids, so drop the entry.
        logger.warning("no embeddable text for %s; skipping", entry.url)
        return _Outcome.FAILED

    vec = _safe_embed(ctx.embedder, text, entry.url)
    if vec is None:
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
    insert_outcome = _safe_insert(ctx.meta, aid, canon, site, entry, fetched_at)
    if insert_outcome is not _Outcome.NEW:
        return insert_outcome

    if not _safe_vector_upsert(ctx.vector, aid, vec, fetched_at, entry.url, text):
        return _Outcome.FAILED
    return _Outcome.NEW


async def _safe_extract(entry: FeedEntry, client: httpx.AsyncClient) -> str | None:
    try:
        return await fetch_and_extract(
            entry.url,
            client=client,
            fallback_title=entry.title,
            fallback_summary=entry.summary,
        )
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
    fetched_at: int,
) -> _Outcome:
    try:
        meta.insert_article(
            id=aid,
            canonical_url=canon,
            status="pending",
            source_id=site.id,
            title=entry.title,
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

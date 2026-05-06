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
from loose_feeds.ingest.rss import fetch_feed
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
    fetched = 0
    new_count = 0
    dup = 0
    failed = 0

    owns_http = http_client is None
    if http_client is None:
        http_client = httpx.AsyncClient(timeout=30.0)

    try:
        for site in sites:
            entries = await fetch_feed(site, meta, client=http_client)
            fetched += len(entries)
            for entry in entries:
                canon = canonicalize(entry.url)
                if meta.get_by_canonical_url(canon) is not None:
                    dup += 1
                    continue
                try:
                    text = await fetch_and_extract(
                        entry.url,
                        client=http_client,
                        fallback_title=entry.title,
                        fallback_summary=entry.summary,
                    )
                except Exception:  # noqa: BLE001 — never let one entry kill the loop
                    logger.exception("extract failed for %s", entry.url)
                    failed += 1
                    continue

                if not text.strip():
                    # Both extraction and feed metadata were empty. Embedding the
                    # canonical URL alone yields a meaningless vector that would
                    # pollute similarity search and history centroids, so drop
                    # the entry rather than persist a junk vector.
                    logger.warning("no embeddable text for %s; skipping", entry.url)
                    failed += 1
                    continue

                try:
                    [vec] = embedder.embed([text])
                except Exception:  # noqa: BLE001
                    logger.exception("embed failed for %s", entry.url)
                    failed += 1
                    continue

                aid = article_id_for(canon)
                # `or` would fall through when published_at == 0 (epoch); use
                # explicit None check so a legitimate UTC-0 timestamp survives.
                fetched_at = (
                    entry.published_at if entry.published_at is not None else int(time.time())
                )
                try:
                    meta.insert_article(
                        id=aid,
                        canonical_url=canon,
                        status="pending",
                        source_id=site.id,
                        title=entry.title,
                        content=text,
                        fetched_at=fetched_at,
                        summary=entry.summary,
                    )
                except sqlite3.IntegrityError:
                    # Concurrent ingest landed the same canonical URL first.
                    # Any other sqlite error (NOT NULL, disk full, schema)
                    # propagates as `failed` so it does not silently masquerade
                    # as a duplicate.
                    logger.info("duplicate insert for %s", entry.url)
                    dup += 1
                    continue
                except sqlite3.Error:
                    logger.exception("insert failed for %s", entry.url)
                    failed += 1
                    continue

                try:
                    vector.upsert(aid, vec, fetched_at)
                except Exception:  # noqa: BLE001
                    logger.exception("vector upsert failed for %s", entry.url)
                    failed += 1
                    continue

                new_count += 1
    finally:
        if owns_http:
            await http_client.aclose()

    return IngestReport(
        fetched_entries=fetched,
        new_articles=new_count,
        skipped_duplicates=dup,
        failed=failed,
    )

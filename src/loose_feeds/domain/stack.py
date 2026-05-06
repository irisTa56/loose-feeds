import logging
import sqlite3
import time
from dataclasses import dataclass

import httpx

from loose_feeds.domain.components import Components
from loose_feeds.domain.url import canonicalize
from loose_feeds.ingest.extract import fetch_and_extract
from loose_feeds.ingest.pipeline import article_id_for

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class StackResult:
    article_id: str
    canonical_url: str
    created: bool


class StackError(Exception):
    """Raised when content cannot be fetched / embedded for stacking."""


# TODO(RISK-005): SSRF surface. `url` reaches httpx with no allow/deny list,
# so a caller on the loopback bind can still reach other localhost services
# (Redis, internal admin UIs, cloud metadata at 169.254.169.254). Phase 2
# should add `_is_safe_url` here so HTTP and MCP both inherit the check.
async def stack_url(
    url: str,
    components: Components,
    *,
    source_hint: str | None = None,
) -> StackResult:
    """Synchronously fetch, embed, and persist a URL with status="stocked"
    (REQ-008, PAT-002). Re-stacking a known URL is a no-op that returns the
    existing article id.
    """
    canon = canonicalize(url)
    existing = components.meta.get_by_canonical_url(canon)
    if existing is not None:
        return StackResult(article_id=existing.id, canonical_url=canon, created=False)

    try:
        text = await fetch_and_extract(
            url, client=components.http_client, propagate_http_error=True
        )
    except httpx.HTTPError as exc:
        raise StackError(f"fetch failed for {url}") from exc
    if not text.strip():
        raise StackError(f"no extractable content at {url}")

    try:
        [vec] = components.embedder.embed([text])
    except Exception as exc:  # noqa: BLE001
        raise StackError(f"embed failed for {url}") from exc

    aid = article_id_for(canon)
    fetched_at = int(time.time())
    try:
        components.meta.insert_article(
            id=aid,
            canonical_url=canon,
            status="stocked",
            source_id=source_hint,
            content=text,
            fetched_at=fetched_at,
        )
    except sqlite3.IntegrityError:
        # Concurrent stack of the same canonical URL landed first; the prior
        # winner already upserted the vector, so we just return its id.
        existing = components.meta.get_by_canonical_url(canon)
        if existing is not None:
            return StackResult(article_id=existing.id, canonical_url=canon, created=False)
        raise

    components.vector.upsert(aid, vec, fetched_at)
    return StackResult(article_id=aid, canonical_url=canon, created=True)

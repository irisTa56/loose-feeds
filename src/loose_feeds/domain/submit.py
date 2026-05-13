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
class SubmitResult:
    article_id: str
    canonical_url: str
    created: bool


class SubmitError(Exception):
    """Raised when content cannot be fetched / embedded for submission."""


class SubmitExcludedError(SubmitError):
    """Raised when the URL's canonical form is in `excluded_urls` (REQ-410).

    Distinct from a transient fetch/embed failure: the operator explicitly
    marked this URL as excluded, so overriding requires explicit Unexclude.
    HTTP maps to 409; MCP raises `ValueError`.
    """


# TODO(RISK-005): SSRF surface. `url` reaches httpx with no allow/deny list,
# so a caller on the loopback bind can still reach other localhost services
# (Redis, internal admin UIs, cloud metadata at 169.254.169.254). A future
# hardening pass should add `_is_safe_url` here so HTTP and MCP both inherit
# the check.
async def submit_url(
    url: str,
    components: Components,
    *,
    source_hint: str | None = None,
) -> SubmitResult:
    """Synchronously fetch, embed, and persist a URL with status="pending"
    so user-submitted URLs flow through the same recommender pass as
    RSS-ingested ones (PAT-002). Re-submitting a known URL is a no-op that
    returns the existing article id.
    """
    canon = canonicalize(url)
    if components.meta.is_excluded(canon):
        # REQ-410: refuse before any HTTP / embed work so an excluded URL
        # cannot sneak in via the submit path. Distinct from `SubmitError`
        # so the boundary layers can map this to a different status.
        raise SubmitExcludedError(f"URL is excluded: {url}")
    existing = components.meta.get_by_canonical_url(canon)
    if existing is not None:
        # REQ-403 stale-row hygiene: a URL that previously failed but landed
        # via some other path (different feed, manual submit) should not
        # leave a `failed_entries` row alive indefinitely.
        components.meta.clear_failure(canon)
        return SubmitResult(article_id=existing.id, canonical_url=canon, created=False)

    try:
        text = await fetch_and_extract(
            url, client=components.http_client, propagate_http_error=True
        )
    except httpx.HTTPError as exc:
        raise SubmitError(f"fetch failed for {url}") from exc
    if not text.strip():
        raise SubmitError(f"no extractable content at {url}")

    try:
        [vec] = components.embedder.embed([text])
    except Exception as exc:  # noqa: BLE001
        raise SubmitError(f"embed failed for {url}") from exc

    aid = article_id_for(canon)
    fetched_at = int(time.time())
    # Failure-mode note (RISK-101): SQLite is written first, so a crash
    # between the two writes leaves a SQLite row with no LanceDB row. The
    # IntegrityError branch below returns the winner's id without confirming
    # the winner's body has landed in LanceDB — same orphan window as the
    # ingest pipeline, surface moved from SQLite NULL content to a missing
    # LanceDB row.
    try:
        components.meta.insert_article(
            id=aid,
            canonical_url=canon,
            status="pending",
            source_id=source_hint,
            fetched_at=fetched_at,
        )
    except sqlite3.IntegrityError:
        # Concurrent submit of the same canonical URL landed first. The prior
        # winner intends to upsert the vector next; if it died between the
        # SQLite insert and the LanceDB upsert (RISK-101 orphan window), the
        # startup orphan check repairs. Returning the winner's id here is
        # consistent with the contract: SQLite is authoritative for article
        # existence; LanceDB-side body availability can be degraded.
        existing = components.meta.get_by_canonical_url(canon)
        if existing is not None:
            # REQ-403: race-loser path is just as stale-row-sensitive as the
            # early-existing path above — clear before returning.
            components.meta.clear_failure(canon)
            return SubmitResult(article_id=existing.id, canonical_url=canon, created=False)
        raise

    components.vector.upsert(aid, vec, fetched_at, content=text)
    # REQ-403: a user-submitted URL that previously failed during scheduled
    # ingest must escape its prior failure record. Caller-side clear; do not
    # encapsulate inside `insert_article` (the IntegrityError race path would
    # abort a colocated DELETE).
    components.meta.clear_failure(canon)
    return SubmitResult(article_id=aid, canonical_url=canon, created=True)

"""Article-body replacement primitive (REQ-920 family).

Re-runs fetch + extract + embed against an already-ingested article id
and upserts the result into LanceDB and the body-clock columns of
SQLite. Status, summary, reason, history, and `published_at` are
preserved by construction (the SQLite writer targets only
`fetched_at` / `updated_at`).

Use case shape: an operator notices an article's body is wrong (an
extractor regression, a paginated article whose first page is empty, a
Cloudflare-blocked fetch that succeeded only after the operator flagged
the site as `requires_browser`). Operator hits `POST
/api/articles/{id}/re-extract`. The body re-flows through the same
extract / embed / upsert pipeline ingest uses, no user-visible state
change.

HTTP-only by design (REQ-921 / PAT-902): re-extract is an operator
judgement ("this body looks wrong, redo it"), not an LLM-facing action.
The MCP surface is deliberately not extended — an agent that could
trigger re-extract on heuristic dissatisfaction would thrash bodies in
ways the user did not intend.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

from loose_feeds.config.sites import load_sites
from loose_feeds.domain.components import Components
from loose_feeds.ingest.browser import (
    AllowlistOverride,
    BrowserFetchError,
    UnsafeURLError,
    fetch_and_extract_via_browser,
)
from loose_feeds.ingest.extract import fetch_and_extract
from loose_feeds.store.sqlite import ArticleNotFoundError as ArticleNotFoundError

logger = logging.getLogger(__name__)

# Re-exporting `ArticleNotFoundError` is intentional: the HTTP route's
# error mapping (TASK-920) imports the symbol from this module so the
# 404 mapping touches one import line, not two. The state-machine
# module already re-exports the same class for the same reason — the
# canonical location is the SQLite store.


@dataclass(frozen=True)
class ReExtractResult:
    """Surface for `POST /api/articles/{id}/re-extract` (TASK-920).

    `content_length` measures the *post-extract* text — the operator's
    primary diagnostic for "did the body actually grow / change". Not
    the raw HTML length, not the byte size of the embedded vector.
    """

    id: str
    fetched_at: int
    content_length: int


class ReExtractEmptyError(Exception):
    """Raised when re-extract yields an empty body.

    Maps to HTTP 422 at the route boundary (TASK-920). Distinct from
    `BrowserFetchError` / `httpx.HTTPError` so the operator gets a
    different status code for "URL fetched fine but trafilatura found
    no body" vs "transport failed".
    """


def _site_for_article(components: Components, source_id: str | None):
    """Return the `SiteConfig` matching *source_id*, or `None`.

    Args:
        source_id: nullable because `submit_url`-origin articles have no
            matching site row (`source_hint` is a free-form string,
            not an id). Re-extract on those uses the httpx path unless
            the caller forces browser.
    """
    if source_id is None or components.sites_toml_path is None:
        return None
    for site in load_sites(components.sites_toml_path):
        if site.id == source_id:
            return site
    return None


async def re_extract(
    article_id: str,
    *,
    components: Components,
    force_browser: bool = False,
    http_timeout_sec: float = 30.0,
) -> ReExtractResult:
    """Re-run fetch + extract + embed against an existing article id.

    Steps mirror REQ-920:

    1. Look up `canonical_url`, `source_id`, `status` from SQLite.
       Raises `ArticleNotFoundError` (404 at HTTP boundary).
    2. Resolve the source site (if any) to decide transport. Browser
       path runs when the site is flagged `requires_browser=true` OR
       the caller passes `force_browser=True`. The latter lets an
       operator re-extract a `submit_url`-origin article (no matching
       site row) through the browser when they know it needs it.
    3. Fetch + extract. Empty body raises `ReExtractEmptyError` (422).
       Transport / Playwright errors propagate as `BrowserFetchError`
       / `httpx.HTTPError` (502).
    4. Embed the new text — same `embedder.embed([text])` shape as
       ingest, not a separate API.
    5. Upsert the LanceDB row by id (atomic via `merge_insert`); the
       prior body + vector are overwritten in place.
    6. Refresh `fetched_at` / `updated_at` on the SQLite row via the
       PAT-001-bypassing primitive `refresh_article_body` (REQ-924).
    7. Invalidate the centroid cache iff the article is `interested`
       (its vector contributed to the centroid; the replacement
       changes it). Anchor cache is left alone — anchor embeddings
       are computed from anchor text in `domain/anchors.py` and never
       reference article vectors.

    REQ-922: this function deliberately does NOT consult or update
    `failed_entries`. The operator's intent is "try again
    unconditionally"; a new failure surfaces as a 422 / 502 to the
    caller and does not start a backoff cycle for an URL whose original
    insert succeeded.

    `excluded_urls` is also NOT consulted, despite the parallel with
    `submit_url` / `_process_entry`. Exclusion blocks **new ingest** of
    a URL (preventing future article rows from being created), whereas
    re-extract refreshes the body of an **already-existing** article
    row. The two operations are orthogonal: a re-extract on an
    excluded URL does not undo the exclusion (the next ingest tick
    still skips the URL), and the article row would only be present
    in the first place because it was ingested before the exclusion.
    Adding an excluded-URL check here would impose a stricter "exclusion
    freezes everything about this URL" semantic that the rest of the
    system does not implement.
    """
    article = components.meta.get_article(article_id)
    if article is None:
        raise ArticleNotFoundError(article_id)

    site = _site_for_article(components, article.source_id)
    use_browser = force_browser or (site is not None and site.requires_browser)

    if use_browser:
        # `submit_url`-origin articles (source_id=None) reach here only
        # via `force_browser=True`. Their host is not in `sites.toml`,
        # so the browser allowlist would refuse the navigation. Widen
        # transiently via the `AllowlistOverride` machinery — same
        # mechanism `add_site` probe uses, but applied to the article's
        # canonical URL host.
        text = await _browser_extract_with_allowlist(
            article.canonical_url,
            components=components,
            site_registered=site is not None,
            http_timeout_sec=http_timeout_sec,
        )
    else:
        text = await fetch_and_extract(article.canonical_url, client=components.http_client)
    if not text.strip():
        raise ReExtractEmptyError(f"re-extract of {article.canonical_url!r} produced no body")

    [vec] = components.embedder.embed([text])
    fetched_at = int(time.time())
    components.vector.upsert(article_id, vec, fetched_at, content=text)
    # Order of writes: LanceDB first, then SQLite clock. The transient
    # state if `refresh_article_body` fails after the vector upsert is
    # "new body in LanceDB, stale `fetched_at` in SQLite" — benign
    # (operators see the old fetched_at but the right body). Reachable
    # failure modes for the SQLite call are `ArticleNotFoundError` (we
    # just confirmed the row at step 1, so this only fires under a
    # concurrent delete) and `sqlite3.OperationalError` (locked DB,
    # disk full); both propagate to the caller as 500-class.
    components.meta.refresh_article_body(article_id, fetched_at)

    if article.status == "interested":
        # PAT-702 invalidation contract: the centroid cache is keyed off
        # the union of interested articles' vectors. Replacing one
        # vector requires a recompute on next access. The state machine
        # is the other invalidation source — re-extract joins it as a
        # peer. Logged at INFO because cache invalidation is a non-
        # obvious side-effect of an operator-initiated body refresh.
        components.invalidate_centroid_cache()
        logger.info(
            "re_extract: invalidated centroid cache for interested article %s",
            article_id,
        )

    return ReExtractResult(
        id=article_id,
        fetched_at=fetched_at,
        content_length=len(text),
    )


async def _browser_extract_with_allowlist(
    url: str,
    *,
    components: Components,
    site_registered: bool,
    http_timeout_sec: float,
) -> str:
    """Wrapper around `fetch_and_extract_via_browser` that widens the
    SSRF allowlist for the article's host when needed.

    Article URLs whose source site is registered are already in
    `bundle.allowed_hosts` (via `compute_allowed_hosts`), so the
    override is unnecessary. The override is only needed for
    `submit_url`-origin articles (no matching site row) when the
    operator forces the browser path.
    """
    if site_registered:
        return await fetch_and_extract_via_browser(
            url, components=components, http_timeout_sec=http_timeout_sec
        )
    # Submit-origin: widen for the duration of the call. Reuses the
    # add-site probe primitive so the lock + cleanup semantics are
    # identical.
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        raise UnsafeURLError(f"missing host in {url!r}")
    bundle = await components.ensure_browser()
    async with AllowlistOverride(bundle, host):
        return await fetch_and_extract_via_browser(
            url, components=components, http_timeout_sec=http_timeout_sec
        )


# Re-export of `BrowserFetchError` is intentional: the route's error
# mapping (TASK-920) catches it as a transport failure (502). Keeping
# the import here is a small leak but it documents that re-extract is
# expected to surface this exception class. Tests in the route layer
# rely on this re-export.
__all__ = [
    "ArticleNotFoundError",
    "BrowserFetchError",
    "ReExtractEmptyError",
    "ReExtractResult",
    "re_extract",
]

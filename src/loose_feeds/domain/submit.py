import logging
import sqlite3
import time
from dataclasses import dataclass
from urllib.parse import urlsplit

import httpx

from loose_feeds.config.sites import load_sites
from loose_feeds.domain.components import Components
from loose_feeds.domain.url import canonicalize
from loose_feeds.ingest.browser import (
    BrowserFetchError,
    fetch_and_extract_via_browser,
)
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


class SubmitInvalidURLError(SubmitError):
    """Raised when the input URL is not a usable http(s) URL.

    Only the FastAPI JSON route pre-validates via pydantic `HttpUrl`; the
    HTMX form route and the MCP `submit_url` tool both accept a bare
    `str`. Routing the shape check through `submit_url` itself keeps the
    contract honored regardless of the caller (PAT-002 — submit semantics
    belong in the domain function, not at each boundary). Distinct
    `SubmitError` subclass so boundaries can map shape errors to a
    different code / message than transient fetch failures.
    """


def _validate_url_shape(url: str) -> None:
    """Reject inputs that are not http(s) URLs with a hostname.

    Mirrors the constraints pydantic's `HttpUrl` enforces at the API
    boundary, so the MCP and HTMX entry points get the same guarantee.
    """
    parts = urlsplit(url.strip())
    if parts.scheme not in ("http", "https"):
        raise SubmitInvalidURLError(f"invalid URL (scheme must be http or https): {url}")
    if not parts.hostname:
        raise SubmitInvalidURLError(f"invalid URL (missing host): {url}")


def _matched_site_requires_browser(url: str, components: Components) -> bool:
    """Look up the registered site (if any) for *url* and report its flag.

    REQ-910 / TASK-917: submit accepts arbitrary URLs (PAT-002), so a
    paste with no matching `sites.toml` row continues through the httpx
    path. Spinning up Playwright for every untrusted paste would defeat
    NFR-901 — only URLs whose host matches a flagged registered site go
    through the browser. Host match is exact + case-insensitive: a
    submit for `https://EXAMPLE.com/a` against a registered `example.com`
    site uses the browser path.

    `sites.toml` is re-read on every submit call by design — the file
    is rewritten by `add_site` / `delete_site`, and the submit path must
    pick up changes within the same process lifetime without a restart.
    Cost is one small TOML parse; submit is not on a hot path.
    """
    if components.sites_toml_path is None:
        return False
    host = (urlsplit(url).hostname or "").lower()
    if not host:
        return False
    for site in load_sites(components.sites_toml_path):
        for site_url in (site.feed_url, site.index_url):
            if not site_url:
                continue
            if (urlsplit(site_url).hostname or "").lower() == host:
                return site.requires_browser
    return False


# TODO(RISK-005): SSRF surface (httpx path only). `url` reaches httpx with
# no allow/deny list, so a caller on the loopback bind can still reach
# other localhost services (Redis, internal admin UIs, cloud metadata at
# 169.254.169.254). The browser dispatch path picked up via
# `_matched_site_requires_browser` is already protected by the
# `ingest/browser.py` allowlist (REQ-913); only the httpx fallback below
# is unguarded.
async def submit_url(
    url: str,
    components: Components,
    *,
    source_hint: str | None = None,
    http_timeout_sec: float = 30.0,
) -> SubmitResult:
    """Synchronously fetch, embed, and persist a URL with status="pending"
    so user-submitted URLs flow through the same recommender pass as
    RSS-ingested ones (PAT-002). Re-submitting a known URL is a no-op that
    returns the existing article id.

    `http_timeout_sec` is only consulted on the browser-dispatch branch
    (TASK-917). The httpx branch reads the timeout from `components.http_client`
    which is configured by the caller; defaulting to 30.0 matches the
    `AppSettings.http_timeout_sec` default so a caller that forgets to
    thread it does not silently shorten the browser-side budget.
    """
    _validate_url_shape(url)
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

    # REQ-910: dispatch on the matched site's `requires_browser` flag.
    # Unmatched URLs continue through httpx (PAT-002 untrusted-paste
    # case). The two transports map their failure shape to `SubmitError`
    # identically — `BrowserFetchError` is the browser-side analog of
    # `httpx.HTTPError` and is wrapped the same way.
    use_browser = _matched_site_requires_browser(url, components)
    if use_browser:
        try:
            extracted = await fetch_and_extract_via_browser(
                url,
                components=components,
                http_timeout_sec=http_timeout_sec,
            )
        except BrowserFetchError as exc:
            raise SubmitError(f"browser fetch failed for {url}") from exc
    else:
        try:
            extracted = await fetch_and_extract(url, client=components.http_client)
        except httpx.HTTPError as exc:
            raise SubmitError(f"fetch failed for {url}") from exc
    # REQ-1404: emptiness check runs on the body, not the title — a row
    # with a usable body but no extractable title still inserts (with
    # `title=None`); an empty body always rejects, even when a title was
    # available.
    if not extracted.text.strip():
        raise SubmitError(f"no extractable content at {url}")

    try:
        [vec] = components.embedder.embed([extracted.text])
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
            title=extracted.title,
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

    components.vector.upsert(aid, vec, fetched_at, content=extracted.text)
    # REQ-403: a user-submitted URL that previously failed during scheduled
    # ingest must escape its prior failure record. Caller-side clear; do not
    # encapsulate inside `insert_article` (the IntegrityError race path would
    # abort a colocated DELETE).
    components.meta.clear_failure(canon)
    return SubmitResult(article_id=aid, canonical_url=canon, created=True)

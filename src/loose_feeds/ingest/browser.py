"""Playwright-backed browser fetch path (REQ-901 family).

Two layers live in this module:

1. **Lifecycle scaffolding** (Phase 2): `BrowserBundle`, the
   `require_playwright_if_needed` startup gate, the `BROWSER_CONCURRENCY`
   cap. Imported by `domain/components.py`.
2. **Fetchers + SSRF guard** (Phase 3): `fetch_via_browser` (rendered
   HTML), `_fetch_raw_via_browser` (raw response bytes — used for RSS
   feed XML which must not pass through the browser's HTML renderer),
   `fetch_and_extract_via_browser` / `fetch_feed_via_browser` /
   `fetch_scrape_via_browser` (the three pipeline-dispatch siblings),
   and the two-layer allowlist (entry-point host check + per-request
   `context.route` interception, REQ-913).

Layout rationale:

- `BrowserBundle` lives here rather than `domain/components.py` so the
  Playwright import stays gated on opt-in. `Components` references the
  bundle through a `TYPE_CHECKING` import, and only instantiates it
  inside `ensure_browser`, which itself is reached only after the
  `require_playwright_if_needed` gate.
- `BROWSER_CONCURRENCY = 2` is a module constant (REQ-907) so the bound
  is visible next to the fetcher functions, not buried inside
  `Components`.
- The route handler reads `bundle.allowed_hosts` on every request, so
  callers refresh the field (or the override) before navigating. The
  reference assignment is atomic in CPython, so the read side does not
  need to lock.

`require_playwright_if_needed` reads `sites.toml` rather than taking a
list of `SiteConfig`s so the same call works from both entry points
(`api/app.py::_build_default_components` and `mcp/server.py::main`)
*before* the stores are even constructed — the check is purely a
configuration-file inspection (REQ-905 / NFR-901: do NOT launch Playwright
at startup).
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import re
import time
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlsplit

import feedparser
import trafilatura
from selectolax.parser import HTMLParser

from loose_feeds.config.sites import SiteConfig, load_sites
from loose_feeds.domain.discover import UnsafeURLError
from loose_feeds.domain.feed_entries import (
    entry_published_at,
    filter_by_age,
    prepare_feed_entries,
)
from loose_feeds.domain.url import resolve_link
from loose_feeds.store.sqlite import MetadataStore

if TYPE_CHECKING:
    # Real Playwright types — only imported when type-checking, so the
    # runtime path stays opt-in.
    from playwright.async_api import Browser, BrowserContext, Playwright

    from loose_feeds.domain.components import Components
    from loose_feeds.ingest.rss import FeedEntry

logger = logging.getLogger(__name__)


# REQ-907: cap concurrent `fetch_via_browser` calls at 2. The choice is
# intentionally low for a single-user local app; raising it would inflate
# peak memory (each open page holds DOM + JS heap) without a workload that
# benefits. Phase 3's `fetch_via_browser` acquires this semaphore around
# the per-page work; the bundle owns it so the limit is shared across
# every dispatch site (feed, scrape index, per-article extract).
BROWSER_CONCURRENCY = 2

# REQ-913: hosts that the Cloudflare Turnstile (and similar bot-management
# flows) load subresources from. The route guard MUST allow these even
# though they are not in `sites.toml` — otherwise the challenge JS cannot
# complete and every fetch fails. Keep the set tight: anything that isn't
# load-bearing for completing a real ingest navigation does not belong
# here.
BROWSER_INFRA_HOSTS: frozenset[str] = frozenset({"challenges.cloudflare.com"})

# Per-fetch body size cap, applied to both `fetch_via_browser`
# (rendered HTML) and `_fetch_raw_via_browser` (raw body). Symmetric
# with the httpx-side `_MAX_BODY_BYTES = 2 MiB` in `domain/discover.py`
# but more generous because rendered article HTML legitimately exceeds
# 2 MiB on long-form sites (10 MiB covers every page we have observed).
# Without this, a 200 MB page (malicious or accidental — operator paste
# of a CDN download URL, etc.) is fully buffered into the Python
# process before `BrowserFetchError` can fire. The route guard does
# not help here because the request itself is on an allowlisted host;
# the cap is the only defense against runaway body size.
_MAX_BROWSER_BODY_BYTES = 10 * 1024 * 1024


class MissingPlaywrightError(RuntimeError):
    """Raised when `requires_browser=True` is configured but `playwright` is not installed.

    CON-903: the dependency is an optional extra. Failing fast at startup
    (rather than at the first ingest tick) means the operator sees the
    install command in the traceback before the scheduler is ever armed.
    """


class BrowserFetchError(RuntimeError):
    """Raised when the Playwright fetch path fails (REQ-909).

    Maps at `_safe_extract` / `_safe_fetch` choke points to the same
    failure shape as `httpx.HTTPError` — `record_failure(canon,"extract")`
    on the ingest path, `SubmitError` on the submit path. The exception
    type is distinct so the dispatch boundary can recognize browser-side
    failures without having to inspect the message.
    """


@dataclass
class BrowserBundle:
    """Holds the Playwright instance, Chromium browser, and persistent context.

    Lifetime is owned by `Components.ensure_browser` / `Components.close`.
    The single-context design (REQ-907) is what lets `cf_clearance` and
    similar anti-bot cookies persist across all flagged sites in one
    `storage_state.json`; per-host contexts would defeat NFR-903.

    The `lock` field is the `asyncio.Lock` used by `Components.ensure_browser`
    for the double-checked init pattern (REQ-905). It lives on the bundle —
    rather than on `Components` — so a future `Components` design that
    swaps the bundle wholesale (e.g. for testing) does not orphan the
    lock from the resource it guards.
    """

    playwright: Playwright
    browser: Browser
    context: BrowserContext
    # Storage-state path is captured at construction so `close` can persist
    # cookies back to the same file `ensure_browser` loaded from, even if
    # `data_dir` is later mutated on the owning Components.
    storage_state_path: Path
    # Bounded concurrency (REQ-907). The fetcher acquires this around
    # each per-page navigation; the bundle owns it so the cap is shared
    # across every dispatch site rather than fragmented per call site.
    semaphore: asyncio.Semaphore = field(
        default_factory=lambda: asyncio.Semaphore(BROWSER_CONCURRENCY)
    )
    # REQ-913 layer-2: per-request SSRF allowlist consulted by the route
    # handler installed at context creation. A `frozenset` is used so
    # reassignment is atomic — callers swap the whole set rather than
    # mutating in place, which avoids a torn-read race between the goto's
    # subresource fetches and a concurrent refresh.
    allowed_hosts: frozenset[str] = field(default_factory=frozenset)
    # Transient override used by the `add_site` probe (REQ-913 / TASK-918)
    # to widen the allowlist with the candidate's own host for the
    # duration of one probe call. Lives on the bundle so the per-context
    # route handler can see it; cleared after the probe so concurrent
    # ingest does not keep the probe host trusted.
    allowed_hosts_override: frozenset[str] | None = None
    # Lock guarding `allowed_hosts_override` swap so the add-site probe is
    # serialized against itself. Concurrent ingest fetches do not take this
    # lock — they read `allowed_hosts` (atomic reference) without coordination.
    override_lock: asyncio.Lock = field(default_factory=asyncio.Lock)


def _playwright_installed() -> bool:
    """Return True iff `import playwright` would succeed without side effects.

    Uses `importlib.util.find_spec` rather than a try/except import so the
    check is cheap (no module body execution) and idempotent. Negative
    cache miss is acceptable — `find_spec` raises only on import-system
    pathologies, which are not worth special-casing here.
    """
    return importlib.util.find_spec("playwright") is not None


def require_playwright_if_needed(sites_toml_path: Path | None) -> None:
    """Fail fast at startup if any site needs the browser but the extra is missing.

    Implements TASK-910 / CON-903. Called from both `api/app.py` and
    `mcp/server.py` so the two entry points share one check body.

    Reads `sites.toml` directly (rather than scanning live `SiteConfig`
    instances) because this runs *before* `Components` is constructed —
    pulling stores up only to then realize the install is missing would
    leak file handles on the failure path. `load_sites` already tolerates
    a missing file by returning `[]`, which short-circuits to a no-op.
    """
    if sites_toml_path is None or not sites_toml_path.exists():
        return
    sites = load_sites(sites_toml_path)
    flagged = [s.id for s in sites if s.requires_browser]
    if not flagged:
        return
    if _playwright_installed():
        return
    raise MissingPlaywrightError(
        f"sites.toml lists requires_browser=true site(s) {flagged!r} but the "
        "'playwright' package is not installed. Install with: "
        "  uv sync --extra browser && uv run playwright install chromium"
    )


# --- SSRF allowlist -------------------------------------------------------


def _hostname(url: str) -> str:
    """Return the lowercased hostname for a URL, or `""` if absent.

    Centralized so the entry-point check and the route handler use the
    same canonicalization (one defines the gate; the other re-checks the
    same gate at a different layer, so they MUST agree)."""
    return (urlsplit(url).hostname or "").lower()


def compute_allowed_hosts(
    sites_toml_path: Path | None,
    extras: Iterable[str] = (),
) -> frozenset[str]:
    """Build the SSRF allowlist for the browser path (REQ-913).

    Union of: every registered site's host (feed or index) from
    `sites.toml`, the `BROWSER_INFRA_HOSTS` constant, and the caller-
    supplied `extras` (used by the `add_site` probe to allow the
    candidate's own host transiently). Hosts are lowercased so the
    route-handler comparison is case-insensitive in the same way Python
    `urlsplit` already lowercases.

    Re-read from disk on every call rather than cached, because `add_site`
    rewrites `sites.toml` and the next ingest tick must see the new host
    in the allowlist without a process restart.
    """
    hosts: set[str] = set(BROWSER_INFRA_HOSTS)
    if sites_toml_path is not None and sites_toml_path.exists():
        for s in load_sites(sites_toml_path):
            for url in (s.feed_url, s.index_url):
                h = _hostname(url) if url else ""
                if h:
                    hosts.add(h)
    for e in extras:
        h = e.lower().strip()
        if h:
            hosts.add(h)
    return frozenset(hosts)


def _current_allowlist(bundle: BrowserBundle) -> frozenset[str]:
    """Return the allowlist the route handler should consult right now.

    Snapshot the override into a local first, then fall back to the base
    allowlist. Reading two attributes back-to-back across a concurrent
    `__aexit__` clear or `refresh_browser_allowlist` swap is safe — each
    attribute load is one CPython bytecode op (atomic under the GIL),
    and the only observable interleavings are:

      - override present at read → return override (probe sees its widen)
      - override cleared between reads → fall through to current base
        (route handler sees the post-probe state, which is what we want)
      - base swapped between reads → return the new base (route handler
        sees the post-`refresh_browser_allowlist` state)

    None of these can return a torn / hybrid frozenset because each
    `frozenset` reference is itself atomic. The local snapshot pattern
    documents this — a future reader should not need to re-derive the
    safety argument from the `or` short-circuit semantics."""
    override = bundle.allowed_hosts_override
    return override if override is not None else bundle.allowed_hosts


async def _install_route_guard(bundle: BrowserBundle) -> None:
    """Wire `context.route("**/*", handler)` so subresources go through
    the allowlist (REQ-913 layer 2).

    Without this, a page rendered for an allowlisted host could still
    issue in-page `fetch('http://169.254.169.254/...')` to a disallowed
    host and exfiltrate the response — the entry-point check (layer 1)
    does not see subresource requests. The route handler must therefore
    be installed BEFORE `page.goto` so the initial navigation's
    subresource cascade is gated too.
    """

    # The handler captures the bundle by reference. The closure reads the
    # *current* `allowed_hosts` at request time, so a refresh after
    # `add_site` is visible to the next subresource fetch without
    # re-installing the route.
    async def handler(route, request) -> None:  # noqa: ANN001 — Playwright types
        host = _hostname(request.url)
        allowlist = _current_allowlist(bundle)
        if host and host in allowlist:
            await route.continue_()
            return
        logger.warning(
            "browser route guard aborted %s (host=%s not in allowlist)",
            request.url,
            host,
        )
        await route.abort()

    await bundle.context.route("**/*", handler)


# --- Fetch primitives -----------------------------------------------------


async def _open_page(
    url: str,
    *,
    bundle: BrowserBundle,
    http_timeout_sec: float,
):  # noqa: ANN201 — returns (Page, Response | None), Playwright types are lazy
    """Open a fresh page, navigate, return `(page, response)`.

    REQ-913 layer 1: the host check happens before `new_page`, so a
    refused URL leaves no resource trail. Caller is responsible for
    closing the page (in a `finally`) — this helper opens the page and
    hands ownership over so each caller can pick the right "extract"
    primitive (`page.content()` for rendered HTML, `response.body()` for
    raw bytes) without re-doing the navigation.

    `wait_until="load"` is the right wait condition for our use case.
    Live-probed alternatives:

      - `networkidle` (500 ms of zero network activity): deadlocks
        because the route guard installed in `_install_route_guard`
        aborts every cross-host subresource (image CDNs, Google Fonts,
        analytics beacons — typical pages have dozens). Each abort
        registers as network activity, so the 500 ms idle window
        never opens within the 30 s timeout. This was the prior
        choice; replaced after observing 30 s timeouts on
        `lab-brains.as-1.co.jp` even though the page itself loads in
        under a second.
      - `domcontentloaded`: fires before SPA-hydrated content has
        rendered. Works for plain HTML pages and feed XML, but would
        miss the body on JS-rendered article pages — exactly the
        case `requires_browser=true` exists for.
      - `load`: fires after main resources have loaded or errored
        (aborted resources count as errored). Slow only when many
        legitimate subresources actually load; for our route-guard-
        heavy case it's fast because aborts resolve immediately.

    Cloudflare challenge note: the previous comment claimed
    `networkidle` was required for Turnstile. Live probes against
    `lab-brains.as-1.co.jp` showed that headless Chromium with
    Playwright's default `HeadlessChrome` UA cannot solve the
    challenge regardless of wait condition (no `cf_clearance` is ever
    issued). With the UA strip in `Components.ensure_browser`,
    Cloudflare no longer serves a challenge on this class of site, so
    waiting for the post-challenge reload is moot. Sites that DO
    serve a challenge despite the UA strip fall under RISK-904 and
    are operator-unflagged.
    """
    host = _hostname(url)
    if not host:
        raise UnsafeURLError(f"missing host in {url!r}")
    allowlist = _current_allowlist(bundle)
    if host not in allowlist:
        raise UnsafeURLError(f"refusing to fetch {url!r}: host {host!r} not in browser allowlist")
    page = await bundle.context.new_page()
    try:
        response = await page.goto(
            url,
            wait_until="load",
            timeout=http_timeout_sec * 1000.0,
        )
        return page, response
    except Exception:
        await page.close()
        raise


async def fetch_via_browser(
    url: str,
    *,
    bundle: BrowserBundle,
    http_timeout_sec: float,
) -> str:
    """Return the post-JS rendered HTML for *url* (REQ-903).

    The semaphore is acquired here so every browser navigation in the
    process — feed, scrape index, per-article extract — shares the same
    concurrency cap. Failures (timeout, navigation error, content read
    error) wrap in `BrowserFetchError` (REQ-909); the entry-point host
    check raises `UnsafeURLError` *before* the semaphore is acquired so
    a misconfigured caller does not steal a slot from legitimate work."""
    # Host check first (cheap, no resource cost on the failure path).
    host = _hostname(url)
    if not host:
        raise UnsafeURLError(f"missing host in {url!r}")
    if host not in _current_allowlist(bundle):
        raise UnsafeURLError(f"refusing to fetch {url!r}: host {host!r} not in browser allowlist")
    async with bundle.semaphore:
        try:
            page, _ = await _open_page(url, bundle=bundle, http_timeout_sec=http_timeout_sec)
        except UnsafeURLError:
            raise
        except Exception as exc:
            raise BrowserFetchError(f"goto failed for {url!r}: {exc}") from exc
        try:
            try:
                html = await page.content()
            except Exception as exc:
                raise BrowserFetchError(f"content() failed for {url!r}: {exc}") from exc
            # Body-size guard: `page.content()` already loaded the full
            # rendered DOM into the Python str, so by the time we check
            # the cap the memory is allocated. Failing here is still
            # better than passing a multi-hundred-MB string downstream
            # to trafilatura / feedparser / SQLite — those would either
            # OOM or take seconds per call. Use `len(html)` (code-point
            # count) rather than UTF-8 byte length to skip the encode
            # round-trip; for the practical case (mostly-ASCII HTML)
            # the two are equal, and for CJK heavy pages code-point
            # count is the smaller of the two — failing safe.
            if len(html) > _MAX_BROWSER_BODY_BYTES:
                raise BrowserFetchError(
                    f"rendered HTML for {url!r} exceeds "
                    f"{_MAX_BROWSER_BODY_BYTES} bytes ({len(html)} chars)"
                )
            return html
        finally:
            await page.close()


async def _fetch_raw_via_browser(
    url: str,
    *,
    bundle: BrowserBundle,
    http_timeout_sec: float,
) -> tuple[str, bytes, dict[str, str]]:
    """Return `(final URL after redirects, raw body bytes, response headers)`.

    Used by `fetch_feed_via_browser` because RSS / Atom feeds are XML;
    `page.content()` would wrap the XML in the browser's DOM tree-view
    envelope, which `feedparser` would then fail to parse. `response.body()`
    returns the bytes Playwright actually received on the wire, after
    the browser solved any redirect / challenge chain needed to reach
    the resource.

    Also returned: the post-redirect URL (`response.url`) and the
    response headers. The URL is what `domain/discover.py::_safe_fetch`
    surfaces so the discover-via-browser variant can resolve relative
    `<link rel="alternate">` against the right base. The headers carry
    `ETag` / `Last-Modified` so feed-path callers can persist them
    for site-health parity with the httpx path.

    Risk note (Phase 5 integration test, TASK-925, validates against
    real Chromium): if a future Playwright version stops surfacing the
    raw body for navigations Chromium rendered as XML tree views, this
    primitive starts returning empty bytes. The integration test must
    detect that — the fakes in `tests/ingest/test_browser_fetch.py`
    cannot model it because they pre-stuff the body."""
    host = _hostname(url)
    if not host:
        raise UnsafeURLError(f"missing host in {url!r}")
    if host not in _current_allowlist(bundle):
        raise UnsafeURLError(f"refusing to fetch {url!r}: host {host!r} not in browser allowlist")
    async with bundle.semaphore:
        try:
            page, response = await _open_page(url, bundle=bundle, http_timeout_sec=http_timeout_sec)
        except UnsafeURLError:
            raise
        except Exception as exc:
            raise BrowserFetchError(f"goto failed for {url!r}: {exc}") from exc
        try:
            if response is None:
                # Playwright returns `None` for same-document navigations
                # (anchor scrolls, history.pushState) — not expected for a
                # top-level feed URL but failing fast is better than
                # silently returning empty bytes that would later parse
                # as a bozo feed.
                raise BrowserFetchError(f"no navigation response for {url!r}")
            if response.status >= 400:
                raise BrowserFetchError(f"raw fetch of {url!r} returned HTTP {response.status}")
            try:
                body = await response.body()
            except Exception as exc:
                raise BrowserFetchError(f"body() failed for {url!r}: {exc}") from exc
            # Body-size guard mirrors `fetch_via_browser` above; without
            # it a 200 MB feed XML (or a CDN URL the operator pasted
            # into discover) is fully buffered. The cap also bounds the
            # downstream feedparser parse / discover HTML processing.
            if len(body) > _MAX_BROWSER_BODY_BYTES:
                raise BrowserFetchError(
                    f"raw body for {url!r} exceeds "
                    f"{_MAX_BROWSER_BODY_BYTES} bytes ({len(body)} bytes)"
                )
            # Playwright normalizes header names to lowercase; the caller
            # is responsible for case-insensitive lookup.
            return str(response.url), body, dict(response.headers)
        finally:
            await page.close()


# --- Dispatch siblings ----------------------------------------------------


async def fetch_and_extract_via_browser(
    url: str,
    *,
    components: Components,
    http_timeout_sec: float,
) -> str:
    """Browser-side analog of `ingest/extract.py::fetch_and_extract`.

    Same return contract: extracted body text on success, `""` when the
    rendered HTML carries no extractable body. `BrowserFetchError` and
    `UnsafeURLError` propagate to the caller; `trafilatura.extract`
    raising is treated as "no body extracted" (matches httpx-path
    REQ-412 semantics so the failure-policy mapping at `_safe_extract`
    does not have to branch on transport)."""
    bundle = await components.ensure_browser()
    html = await fetch_via_browser(url, bundle=bundle, http_timeout_sec=http_timeout_sec)
    try:
        text = trafilatura.extract(html) or ""
    except Exception as exc:  # noqa: BLE001 — trafilatura raises several subclasses
        logger.warning("trafilatura extract failed for %s: %s", url, exc)
        text = ""
    if not text.strip():
        return ""
    return text


async def fetch_feed_via_browser(
    site: SiteConfig,
    store: MetadataStore,
    *,
    components: Components,
    http_timeout_sec: float,
    max_article_age_days: int | None = None,
) -> list[FeedEntry]:
    """Browser-side analog of `ingest/rss.py::fetch_feed`.

    Reuses the same `feedparser` parse path so RSS / Atom semantics are
    identical between transports. Conditional-GET headers
    (`If-None-Match` / `If-Modified-Since`) are NOT sent on the browser
    path — the cf_clearance cookie is the load-bearing freshness primitive
    for sites that need this transport, and stacking conditional GET on
    top would interact with challenge replay in non-obvious ways.
    The response's `ETag` / `Last-Modified` ARE persisted on success so
    the site-health UI shows the same fields it does for httpx-routed
    feeds (operator-visible parity).
    """
    # Local import: `FeedEntry` lives in `ingest/rss.py` which has its own
    # httpx-specific code path we don't want to load eagerly.
    from loose_feeds.ingest.rss import FeedEntry

    now = int(time.time())
    try:
        # `_` is the post-redirect URL. We deliberately pass
        # `site.feed_url` (NOT the post-redirect URL) to
        # `prepare_feed_entries` below so the canonical feed identity
        # stays anchored to what the operator registered, even if the
        # feed is currently mirrored through a CDN that adds a path
        # segment. Trade-off acknowledged: real RSS / Atom feeds
        # typically embed absolute entry URLs, so the base only matters
        # for relative-link resolution. If a feed publishes relative
        # entry links AND uses cross-path redirects (uncommon
        # combination), the resolved entry URLs will be wrong here —
        # accept that for canonical-id stability over redirect target
        # tracking.
        _, raw, headers = await _fetch_raw_via_browser(
            site.feed_url,
            bundle=await components.ensure_browser(),
            http_timeout_sec=http_timeout_sec,
        )
    except (BrowserFetchError, UnsafeURLError) as exc:
        logger.error("browser feed fetch failed for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, now)
        return []

    parsed = feedparser.parse(raw)
    raw_entries = parsed.entries or []
    if getattr(parsed, "bozo", False) and not raw_entries:
        logger.error(
            "browser feed parse failed for %s: %s",
            site.id,
            getattr(parsed, "bozo_exception", "unknown"),
        )
        store.record_fetch_failure(site.id, now)
        return []

    prepared_all = prepare_feed_entries(parsed, site.feed_url)
    last_entry_published_at = max(
        (ts for ts in (entry_published_at(e) for e in raw_entries) if ts is not None),
        default=None,
    )
    age_cutoff_ts = now - max_article_age_days * 86400 if max_article_age_days is not None else None
    prepared = filter_by_age(prepared_all, age_cutoff_ts)

    # Playwright lowercases header names; httpx preserves source casing.
    # Look up both so a future Playwright change in casing policy does
    # not silently drop the field — the httpx path uses
    # `resp.headers.get("ETag")` (case-sensitive), and we want the same
    # persisted value to land regardless of transport.
    etag = headers.get("etag") or headers.get("ETag")
    last_modified = headers.get("last-modified") or headers.get("Last-Modified")
    store.record_fetch_success(
        site.id,
        now,
        etag=etag,
        last_modified=last_modified,
        last_entry_published_at=last_entry_published_at,
        entries_observed=bool(prepared_all),
    )
    return [
        FeedEntry(
            site_id=site.id,
            url=p.url,
            title=p.title,
            summary=p.summary,
            published_at=p.published_at,
        )
        for p in prepared
    ]


async def fetch_scrape_via_browser(
    site: SiteConfig,
    store: MetadataStore,
    *,
    components: Components,
    http_timeout_sec: float,
) -> list[FeedEntry]:
    """Browser-side analog of `ingest/scrape.py::fetch_scrape`.

    Re-uses the URL-pattern enumeration verbatim — only the index-page
    fetch is swapped. The rendered HTML is fed through `selectolax` and
    `re` exactly as the httpx path does, so a site whose `article_url_pattern`
    relies on JS-injected anchors works here while failing under httpx.
    """
    from loose_feeds.ingest.rss import FeedEntry

    if not site.index_url or not site.article_url_pattern:
        return []
    now = int(time.time())
    try:
        bundle = await components.ensure_browser()
        html = await fetch_via_browser(
            site.index_url, bundle=bundle, http_timeout_sec=http_timeout_sec
        )
    except (BrowserFetchError, UnsafeURLError) as exc:
        logger.error("browser scrape fetch failed for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, now)
        return []

    try:
        tree = HTMLParser(html)
    except Exception:  # noqa: BLE001
        logger.exception("browser scrape parse failed for %s", site.id)
        store.record_fetch_failure(site.id, now)
        return []

    try:
        pattern = re.compile(site.article_url_pattern)
    except re.error as exc:
        logger.error("invalid article_url_pattern for %s: %s", site.id, exc)
        store.record_fetch_failure(site.id, now)
        return []

    seen: set[str] = set()
    out: list[FeedEntry] = []
    cap = site.max_index_entries
    for link in tree.css("a"):
        absolute = resolve_link(site.index_url, link.attributes.get("href"), require_same_host=True)
        if absolute is None:
            continue
        parts = urlsplit(absolute)
        clean = f"{parts.scheme}://{parts.netloc}{parts.path}"
        if clean in seen:
            continue
        if not pattern.search(parts.path or "/"):
            continue
        seen.add(clean)
        out.append(
            FeedEntry(
                site_id=site.id,
                url=clean,
                title=None,
                summary=None,
                published_at=None,
            )
        )
        if cap is not None and len(out) >= cap:
            break

    store.record_fetch_success(site.id, now, entries_observed=bool(out))
    return out


# --- add_site probe helper -------------------------------------------------


class AllowlistOverride:
    """Async context manager that widens `bundle.allowed_hosts` for one probe.

    Plays the role REQ-913 calls out for the `add_site` flow: the
    candidate host is not yet in `sites.toml`, so the route handler
    would abort the navigation. The override is set inside
    `bundle.override_lock` so two concurrent probes serialize naturally,
    and cleared in `__aexit__` so a probe failure does not leave the
    override sticky.

    Concurrency note: the lock is held for the entire `async with`
    body, which means a hanging `fetch_via_browser` inside the probe
    holds the lock until `http_timeout_sec` expires. Two concurrent
    `POST /api/sites` calls with `requires_browser=true` therefore
    serialize, with each one bounded by the per-request timeout. This is
    acceptable because probes are operator-initiated one-offs, not hot-
    path requests."""

    def __init__(self, bundle: BrowserBundle, extra_host: str) -> None:
        self._bundle = bundle
        self._extra = extra_host.lower()

    async def __aenter__(self) -> BrowserBundle:
        await self._bundle.override_lock.acquire()
        # Guard the assignment so a pathological failure between acquire
        # and assign (e.g. an out-of-memory frozenset construction) does
        # not leak the lock — `__aexit__` is NOT called when `__aenter__`
        # raises, so the cleanup must happen here.
        try:
            self._bundle.allowed_hosts_override = frozenset(
                self._bundle.allowed_hosts | {self._extra}
            )
        except BaseException:
            self._bundle.override_lock.release()
            raise
        return self._bundle

    async def __aexit__(self, exc_type, exc, tb) -> None:  # noqa: ANN001
        self._bundle.allowed_hosts_override = None
        self._bundle.override_lock.release()


async def probe_via_browser(url: str, *, components: Components, http_timeout_sec: float) -> None:
    """Probe *url* via the browser to verify it produces non-empty HTML.

    TASK-918: called from `POST /api/sites` when the request body sets
    `requires_browser=True`. Raises `BrowserFetchError` if the navigation
    fails or the rendered HTML is empty — both surface as 502 at the
    HTTP boundary. Successful probe leaves no side effects (no row
    written, no allowlist change persisted)."""
    bundle = await components.ensure_browser()
    async with AllowlistOverride(bundle, _hostname(url)):
        html = await fetch_via_browser(url, bundle=bundle, http_timeout_sec=http_timeout_sec)
    if not html.strip():
        raise BrowserFetchError(f"probe of {url!r} returned empty HTML")

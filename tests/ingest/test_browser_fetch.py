"""Phase 3 coverage for `ingest/browser.py` fetchers + SSRF allowlist.

What is exercised here without real Chromium:

- `compute_allowed_hosts`: union behavior across sites.toml + extras +
  `BROWSER_INFRA_HOSTS`.
- Entry-point host check (REQ-913 layer 1) on `fetch_via_browser` and
  `_fetch_raw_via_browser`.
- Route-handler guard (REQ-913 layer 2): handler aborts disallowed
  subresource fetches and allows infra hosts.
- `AllowlistOverride` widens then restores the bundle's override.
- The three dispatch siblings (`fetch_and_extract_via_browser`,
  `fetch_feed_via_browser`, `fetch_scrape_via_browser`) hit
  `components.ensure_browser` and produce the same shapes their httpx
  analogs do.

The fake Playwright surface used here is a small extension of the one
in `test_browser_lifecycle.py` — pages, responses, and route handlers
become first-class so the dispatch can be driven through them.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import httpx
import pytest

from loose_feeds.config.settings import DEFAULT_HTTP_HEADERS
from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.components import Components
from loose_feeds.domain.discover import UnsafeURLError
from loose_feeds.ingest.browser import (
    BROWSER_INFRA_HOSTS,
    AllowlistOverride,
    BrowserBundle,
    BrowserFetchError,
    _install_route_guard,
    compute_allowed_hosts,
    fetch_and_extract_via_browser,
    fetch_feed_via_browser,
    fetch_scrape_via_browser,
    fetch_via_browser,
    probe_via_browser,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests._playwright_fake import install_fake_playwright_module
from tests.conftest import FakeEmbedder

# --- compute_allowed_hosts ------------------------------------------------


def test_compute_allowed_hosts_no_file() -> None:
    """Missing `sites.toml` collapses to just the infra hosts. Pins the
    cold-boot semantic for a brand-new install."""
    hosts = compute_allowed_hosts(None)
    assert hosts == BROWSER_INFRA_HOSTS


def test_compute_allowed_hosts_union(tmp_path: Path) -> None:
    """Registered sites contribute feed + index hosts; extras are
    lowercased and union-ed in; infra hosts are always included."""
    p = tmp_path / "sites.toml"
    p.write_text(
        '[[site]]\nid = "f"\nname = "F"\nfeed_url = "https://feed.test/rss"\n'
        '[[site]]\nid = "s"\nname = "S"\n'
        'index_url = "https://scrape.test/blog"\n'
        'article_url_pattern = "^/blog/[^/]+$"\n',
        encoding="utf-8",
    )
    hosts = compute_allowed_hosts(p, extras=["Probe.example"])
    assert "feed.test" in hosts
    assert "scrape.test" in hosts
    assert "probe.example" in hosts  # lowercased
    assert "challenges.cloudflare.com" in hosts  # infra


# --- Fake Playwright surface ----------------------------------------------


class _FakeResponse:
    """Fake `Response` returned by `page.goto`.

    Phase 3 (`fetch_feed_via_browser`) reads `response.headers` to
    persist `ETag` / `Last-Modified`; surface those here so the feed
    path can be driven through the fake. Real Playwright normalizes
    header names to lowercase — the fake mirrors that so the case-
    insensitive lookup in `fetch_feed_via_browser` is exercised.

    `url` carries the post-redirect URL `_fetch_raw_via_browser` now
    returns (REQ-911 follow-up: discover-via-browser needs the final
    URL to resolve relative `<link>` tags). Stored as the original
    request URL when no redirect is simulated.

    Redirect caveat: this fake does NOT model multi-hop redirects.
    Real Playwright sets `response.url` to the post-redirect URL and
    invokes `context.route` on every redirect target. A future test
    that needs to exercise redirect-chain semantics must thread a
    `final_url` argument through `_FakePage.goto` and have it return
    a `_FakeResponse(url=final_url, ...)`. Today no test relies on
    the difference."""

    def __init__(
        self,
        status: int = 200,
        body: bytes = b"",
        headers: dict[str, str] | None = None,
        url: str = "https://example.test/",
    ) -> None:
        self.status = status
        self._body = body
        self.headers = {k.lower(): v for k, v in (headers or {}).items()}
        self.url = url

    async def body(self) -> bytes:
        return self._body


class _FakePage:
    """Fake `Page` minimal enough for the fetchers under test."""

    def __init__(self, content: str, response: _FakeResponse | None) -> None:
        self._content = content
        self._response = response
        self.closed = False
        self.goto_calls: list[tuple[str, dict[str, Any]]] = []

    async def goto(self, url: str, **kwargs: Any) -> _FakeResponse | None:
        # Record kwargs so a regression that changes `wait_until` away
        # from "load" — load-bearing because the route guard aborts
        # external subresources and `networkidle` would never settle —
        # gets caught by `test_fetch_via_browser_uses_load_wait`.
        self.goto_calls.append((url, kwargs))
        return self._response

    async def content(self) -> str:
        return self._content

    async def close(self) -> None:
        self.closed = True


class _FakeContext:
    """Fake `BrowserContext` recording installed routes and produced pages."""

    def __init__(
        self,
        *,
        rendered_html: str = "<html><body>ok</body></html>",
        raw_body: bytes = b"<rss></rss>",
        response_status: int = 200,
        response_headers: dict[str, str] | None = None,
    ) -> None:
        self.routes: list[tuple[str, Any]] = []
        self.opened_pages: list[_FakePage] = []
        self._rendered_html = rendered_html
        self._raw_body = raw_body
        self._response_status = response_status
        self._response_headers = response_headers or {}

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))

    async def new_page(self) -> _FakePage:
        page = _FakePage(
            content=self._rendered_html,
            response=_FakeResponse(self._response_status, self._raw_body, self._response_headers),
        )
        self.opened_pages.append(page)
        return page

    async def storage_state(self, *, path: str) -> dict[str, Any]:
        Path(path).write_text('{"cookies": []}', encoding="utf-8")
        return {"cookies": []}


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch,
    *,
    context: _FakeContext,
) -> None:
    install_fake_playwright_module(monkeypatch, context=context)


@pytest.fixture
async def components(tmp_path: Path) -> AsyncIterator[Components]:
    """Real-store-backed `Components` for the dispatch tests.

    The browser path is faked via `_install_fake_playwright`; everything
    else is real so the store interactions in `fetch_feed_via_browser` /
    `fetch_scrape_via_browser` exercise the actual `record_fetch_success`
    semantics (regression guard against silently breaking those between
    the httpx and browser paths)."""
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    client = httpx.AsyncClient(headers=DEFAULT_HTTP_HEADERS)
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text("", encoding="utf-8")
    c = Components(
        meta=meta,
        vector=vec,
        embedder=FakeEmbedder(),
        http_client=client,
        sites_toml_path=sites_toml,
        data_dir=tmp_path,
    )
    try:
        yield c
    finally:
        await c.close()
        await client.aclose()
        meta.close()
        vec.close()


# --- Entry-point host check (REQ-913 layer 1) -----------------------------


async def test_fetch_via_browser_refuses_off_allowlist() -> None:
    """Entry-point check rejects an unregistered host without ever
    touching the context. Pins layer 1 of REQ-913 — without it, a
    misconfigured caller could reach arbitrary hosts by bypassing the
    sites.toml-driven allowlist."""
    bundle = MagicMock(spec=BrowserBundle)
    bundle.allowed_hosts = frozenset({"example.test"})
    bundle.allowed_hosts_override = None
    with pytest.raises(UnsafeURLError, match="allowlist"):
        await fetch_via_browser("https://evil.test/", bundle=bundle, http_timeout_sec=1.0)


async def test_fetch_raw_via_browser_refuses_off_allowlist() -> None:
    """Counterpart for the raw-body primitive. Both fetchers must gate
    on the same allowlist or feed XML could bypass what HTML cannot."""
    from loose_feeds.ingest.browser import _fetch_raw_via_browser

    bundle = MagicMock(spec=BrowserBundle)
    bundle.allowed_hosts = frozenset({"example.test"})
    bundle.allowed_hosts_override = None
    with pytest.raises(UnsafeURLError, match="allowlist"):
        await _fetch_raw_via_browser("https://evil.test/feed", bundle=bundle, http_timeout_sec=1.0)


# --- Route handler (REQ-913 layer 2) --------------------------------------


async def test_route_guard_aborts_disallowed_subresource(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-913 layer 2: a page rendered for an allowlisted host could
    still issue `fetch('http://169.254.169.254/...')` — the route guard
    must abort it. Drives the handler installed by `ensure_browser`
    directly to assert the abort/continue decisions without booting
    Chromium."""
    ctx = _FakeContext()
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"example.test", "challenges.cloudflare.com"})

    # _install_route_guard ran during ensure_browser; one handler installed.
    assert len(ctx.routes) == 1
    _, handler = ctx.routes[0]

    # Allowlisted host -> continue
    allowed_route = MagicMock()
    allowed_route.continue_ = AsyncMock()
    allowed_route.abort = AsyncMock()
    await handler(
        allowed_route,
        MagicMock(url="https://example.test/path"),
    )
    allowed_route.continue_.assert_awaited_once()
    allowed_route.abort.assert_not_called()

    # Infra host (Cloudflare challenge subresources) -> continue
    infra_route = MagicMock()
    infra_route.continue_ = AsyncMock()
    infra_route.abort = AsyncMock()
    await handler(
        infra_route,
        MagicMock(url="https://challenges.cloudflare.com/turnstile.js"),
    )
    infra_route.continue_.assert_awaited_once()

    # Off-allowlist (cloud-metadata exfil attempt) -> abort
    blocked_route = MagicMock()
    blocked_route.continue_ = AsyncMock()
    blocked_route.abort = AsyncMock()
    await handler(
        blocked_route,
        MagicMock(url="http://169.254.169.254/computeMetadata/v1/"),
    )
    blocked_route.abort.assert_awaited_once()
    blocked_route.continue_.assert_not_called()


async def test_route_guard_aborts_redirect_to_disallowed_host(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-913 layer 2 — redirect-target case.

    The entry-point check (layer 1) gates the URL the operator hands in,
    but it does NOT re-check the redirect target. Playwright's
    `context.route` handler IS invoked for every hop of a redirect chain
    (top-level navigation included), so this is what stops an
    allowlisted host that 302s to `http://169.254.169.254/...` from
    actually following the redirect.

    The fake cannot model real Playwright redirect chasing, so the test
    drives the handler directly with the redirect target — semantically
    identical to what Playwright does on the redirect request. Pinning
    this closes the gap the reviewer flagged: without an explicit test,
    a Playwright version that stops invoking the handler on top-level
    navigations would silently re-open the SSRF hole."""
    ctx = _FakeContext()
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"allowed.test"})

    _, handler = ctx.routes[0]

    # Simulated redirect target the browser would request after the
    # navigation to https://allowed.test/start returned a 302.
    redirect_target_route = MagicMock()
    redirect_target_route.continue_ = AsyncMock()
    redirect_target_route.abort = AsyncMock()
    await handler(
        redirect_target_route,
        MagicMock(url="http://169.254.169.254/computeMetadata/v1/instance/token"),
    )
    redirect_target_route.abort.assert_awaited_once()
    redirect_target_route.continue_.assert_not_called()


async def test_route_guard_reads_override_first() -> None:
    """The `add_site` probe widens the allowlist via `allowed_hosts_override`.
    The route handler must read the override (not just the base allowlist)
    so the probe can navigate the candidate host. Without this the probe
    would deadlock waiting for goto on an aborted navigation."""
    bundle = MagicMock(spec=BrowserBundle)
    bundle.context = _FakeContext()
    bundle.allowed_hosts = frozenset()
    bundle.allowed_hosts_override = frozenset({"probe.test"})

    await _install_route_guard(bundle)
    _, handler = bundle.context.routes[0]

    route = MagicMock()
    route.continue_ = AsyncMock()
    route.abort = AsyncMock()
    await handler(route, MagicMock(url="https://probe.test/"))
    route.continue_.assert_awaited_once()


# --- AllowlistOverride ---------------------------------------------------


async def test_allowlist_override_widens_and_restores() -> None:
    """Probe wrapper: inside the `async with`, the override union is
    visible; on exit (success OR exception) the override is cleared so
    a probe failure does not leave the probe host trusted for later
    ingest fetches."""
    bundle = MagicMock(spec=BrowserBundle)
    import asyncio

    bundle.allowed_hosts = frozenset({"a.test"})
    bundle.allowed_hosts_override = None
    bundle.override_lock = asyncio.Lock()

    async with AllowlistOverride(bundle, "PROBE.test"):
        assert bundle.allowed_hosts_override == frozenset({"a.test", "probe.test"})
    assert bundle.allowed_hosts_override is None

    # Exception path: override must still clear
    with pytest.raises(RuntimeError):
        async with AllowlistOverride(bundle, "x.test"):
            raise RuntimeError("boom")
    assert bundle.allowed_hosts_override is None


# --- Dispatch siblings ----------------------------------------------------


async def test_fetch_via_browser_uses_load_wait(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`wait_until="load"` is load-bearing because the route guard
    installed in `_install_route_guard` aborts every cross-host
    subresource (image CDNs, fonts, analytics) on a typical page.
    Each abort registers as network activity, so `wait_until="networkidle"`
    would never settle within the timeout — verified live against
    `lab-brains.as-1.co.jp`, which hit a 30 s timeout on networkidle
    despite the page itself loading in under a second. `load` fires
    after main resources have loaded or errored (aborts count as
    errored), which is fast and correct for our extract / parse
    consumers.

    Pin the kwarg via the fake so a refactor that swaps `load` back to
    `networkidle` (or to `domcontentloaded`, which would miss
    SPA-hydrated bodies) fails here."""
    ctx = _FakeContext()
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"example.test"})

    await fetch_via_browser("https://example.test/x", bundle=bundle, http_timeout_sec=5.0)
    assert ctx.opened_pages, "expected one page opened"
    _, goto_kwargs = ctx.opened_pages[0].goto_calls[0]
    assert goto_kwargs.get("wait_until") == "load"


async def test_fetch_and_extract_via_browser_returns_extracted_body(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The browser-side extract function must return trafilatura output
    for rendered HTML — same return contract as the httpx-side
    `fetch_and_extract`. Empty extraction collapses to `""` so the
    pipeline's `last_error="empty"` arm fires uniformly."""
    html = (
        "<html><body><article>"
        "<p>This is the actual rendered article body. It has enough "
        "text to keep trafilatura from giving up.</p>"
        "<p>Second paragraph for ballast.</p>"
        "</article></body></html>"
    )
    ctx = _FakeContext(rendered_html=html)
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"example.test"})

    text = await fetch_and_extract_via_browser(
        "https://example.test/article",
        components=components,
        http_timeout_sec=5.0,
    )
    assert "actual rendered article body" in text


async def test_fetch_feed_via_browser_records_success_and_returns_entries(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The browser feed path must produce the same `FeedEntry` shape as
    the httpx path and must call `record_fetch_success` so site-health
    surfaces correctly. Otherwise a flagged site would appear `unfetched`
    indefinitely even when ingest succeeds."""
    feed_xml = (
        b'<?xml version="1.0"?>'
        b"<rss><channel>"
        b"<item><title>A</title><link>https://example.test/a</link></item>"
        b"<item><title>B</title><link>https://example.test/b</link></item>"
        b"</channel></rss>"
    )
    ctx = _FakeContext(raw_body=feed_xml)
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"example.test"})

    site = SiteConfig(
        id="ex",
        name="Ex",
        feed_url="https://example.test/feed.xml",
        requires_browser=True,
    )
    entries = await fetch_feed_via_browser(
        site, components.meta, components=components, http_timeout_sec=5.0
    )
    assert [e.url for e in entries] == [
        "https://example.test/a",
        "https://example.test/b",
    ]
    state = components.meta.get_feed_state("ex")
    assert state is not None
    assert state.last_fetched_at is not None


async def test_fetch_feed_via_browser_persists_etag_and_last_modified(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The browser feed path must persist `ETag` and `Last-Modified` so
    the site-health UI shows the same fields it does for httpx-routed
    feeds. The reviewer flagged a drift here: the prior implementation
    dropped both fields, leaving browser-routed sites with "never seen
    ETag" forever. Playwright lowercases header names, so the persistence
    helper must look up both cases — pin that here too."""
    feed_xml = (
        b'<?xml version="1.0"?>'
        b"<rss><channel>"
        b"<item><title>X</title><link>https://example.test/x</link></item>"
        b"</channel></rss>"
    )
    ctx = _FakeContext(
        raw_body=feed_xml,
        response_headers={"etag": '"abc123"', "last-modified": "Wed, 01 Jan 2025 00:00:00 GMT"},
    )
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"example.test"})

    site = SiteConfig(
        id="ex",
        name="Ex",
        feed_url="https://example.test/feed.xml",
        requires_browser=True,
    )
    await fetch_feed_via_browser(site, components.meta, components=components, http_timeout_sec=5.0)
    state = components.meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == '"abc123"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"


async def test_fetch_scrape_via_browser_uses_rendered_html(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Scrape via browser feeds page.content() (post-JS DOM) through the
    same URL-pattern enumeration as the httpx path. A JS-injected anchor
    that httpx never sees would surface here — the pattern + enumeration
    is unchanged, only the index-page fetch swaps."""
    html = (
        "<html><body>"
        '<a href="/blog/alpha">A</a>'
        '<a href="/blog/beta">B</a>'
        '<a href="/about">should not match pattern</a>'
        "</body></html>"
    )
    ctx = _FakeContext(rendered_html=html)
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset({"blog.test"})

    site = SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
        max_index_entries=20,
        requires_browser=True,
    )
    entries = await fetch_scrape_via_browser(
        site, components.meta, components=components, http_timeout_sec=5.0
    )
    assert {e.url for e in entries} == {
        "https://blog.test/blog/alpha",
        "https://blog.test/blog/beta",
    }


async def test_fetch_feed_via_browser_wraps_unsafe_url_as_fetch_failure(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The entry-point host check raises `UnsafeURLError`, but the
    pipeline-facing contract is "failures record_fetch_failure and
    return []" — same shape as `httpx.HTTPError` on the non-browser
    path (REQ-909). Otherwise an off-allowlist feed URL would crash the
    whole ingest pass."""
    ctx = _FakeContext()
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset()  # nothing allowed

    site = SiteConfig(
        id="ex",
        name="Ex",
        feed_url="https://not-allowed.test/feed.xml",
        requires_browser=True,
    )
    entries = await fetch_feed_via_browser(
        site, components.meta, components=components, http_timeout_sec=5.0
    )
    assert entries == []
    state = components.meta.get_feed_state("ex")
    # `record_fetch_failure` increments `consecutive_failures` and does
    # not touch `last_success_at`. Asserting both pins the failure
    # branch unambiguously (a regression that records success instead
    # would leave consecutive_failures=0 and set last_success_at).
    assert state is not None
    assert state.consecutive_failures >= 1
    assert state.last_success_at is None


# --- probe_via_browser ----------------------------------------------------


async def test_probe_via_browser_widens_then_restores(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-912 / TASK-918: the probe widens the allowlist to include
    the candidate host, fetches once, and restores. After the probe the
    host is no longer trusted — only the eventual `add_site` +
    `refresh_browser_allowlist` makes it permanent."""
    ctx = _FakeContext(rendered_html="<html><body><p>hi there</p></body></html>")
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset()  # not yet registered

    await probe_via_browser(
        "https://candidate.test/feed",
        components=components,
        http_timeout_sec=5.0,
    )
    # Restored: probe host no longer in the override.
    assert bundle.allowed_hosts_override is None


async def test_probe_via_browser_raises_on_empty(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Empty rendered HTML means the URL is unreachable (or returned a
    blank challenge page that never resolved). The probe must fail so
    `POST /api/sites` returns 502 instead of persisting an unreachable
    row."""
    ctx = _FakeContext(rendered_html="   ")
    _install_fake_playwright(monkeypatch, context=ctx)
    bundle = await components.ensure_browser()
    bundle.allowed_hosts = frozenset()

    with pytest.raises(BrowserFetchError, match="empty"):
        await probe_via_browser(
            "https://candidate.test/feed",
            components=components,
            http_timeout_sec=5.0,
        )

"""`discover_site` happy paths plus SEC-001 / NFR-001 guards."""

from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.discover import (
    UnreachableURLError,
    UnsafeURLError,
    _safe_fetch,
    _slugify_host,
    _unique_id,
    discover_site,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests._playwright_fake import install_fake_playwright_module
from tests.conftest import FakeEmbedder

RSS_BODY = (
    b'<?xml version="1.0"?><rss version="2.0"><channel>'
    b"<title>Example Feed</title>"
    b"<item><title>Hello</title><link>https://example.com/a</link></item>"
    b"</channel></rss>"
)
ATOM_BODY = (
    b'<?xml version="1.0"?><feed xmlns="http://www.w3.org/2005/Atom">'
    b"<title>Atomic</title>"
    b"<entry><title>x</title><link href='https://example.com/b'/></entry>"
    b"</feed>"
)
HTML_WITH_RSS_LINK = b"""<!doctype html><html><head>
<title>My Site</title>
<link rel="alternate" type="application/rss+xml" href="/feed.xml">
</head><body>hi</body></html>"""

HTML_WITH_TWO_LINKS = b"""<!doctype html><html><head>
<title>Both</title>
<link rel="alternate" type="application/rss+xml" href="https://example.com/rss">
<link rel="alternate" type="application/atom+xml" href="https://example.com/atom">
</head><body></body></html>"""

HTML_NO_LINKS = b"<!doctype html><html><head><title>x</title></head><body>n</body></html>"


def _build_components(
    tmp_path: Path, handler: Callable[[httpx.Request], httpx.Response]
) -> Components:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    return Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http,
        sites_toml_path=tmp_path / "sites.toml",
    )


@pytest.fixture(autouse=True)
def _bypass_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    """Pretend every host resolves to a public IP so MockTransport stays in charge."""
    import socket

    def fake_getaddrinfo(host: str, *a: object, **kw: object) -> list:
        # Hosts the SEC tests use explicitly stay routed to their literal addrs.
        explicit = {
            "127.0.0.1": "127.0.0.1",
            "localhost": "127.0.0.1",
            "10.0.0.1": "10.0.0.1",
            "ipv6.test": "::1",
            # IPv4-mapped IPv6 representation of an RFC1918 address — the
            # naive `is_private` check on an IPv6Address misses this without
            # ipv4_mapped normalization (SEC-001).
            "mapped.test": "::ffff:10.0.0.1",
        }
        addr = explicit.get(host, "93.184.216.34")  # example.com public IP
        family = socket.AF_INET6 if ":" in addr else socket.AF_INET
        return [(family, socket.SOCK_STREAM, 0, "", (addr, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", fake_getaddrinfo)


async def _aclose(components: Components) -> None:
    await components.http_client.aclose()
    components.meta.close()
    components.vector.close()


@pytest.fixture
async def components_factory(
    tmp_path: Path,
) -> AsyncIterator[Callable[[Callable[[httpx.Request], httpx.Response]], Components]]:
    built: list[Components] = []

    def _factory(handler: Callable[[httpx.Request], httpx.Response]) -> Components:
        c = _build_components(tmp_path, handler)
        built.append(c)
        return c

    try:
        yield _factory
    finally:
        for c in built:
            await _aclose(c)


# --- TASK-017 happy paths ---------------------------------------------------


async def test_discover_html_with_one_alternate_link(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=RSS_BODY, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_url == "https://example.com/feed.xml"
    assert cand.feed_type == "rss"
    assert cand.entry_count == 1
    assert cand.suggested_id == "example-com"


async def test_discover_returns_both_rss_and_atom(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/rss":
            return httpx.Response(
                200, content=RSS_BODY, headers={"Content-Type": "application/rss+xml"}
            )
        if req.url.path == "/atom":
            return httpx.Response(
                200, content=ATOM_BODY, headers={"Content-Type": "application/atom+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_TWO_LINKS, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    types = sorted(c.feed_type for c in result.candidates)
    assert types == ["atom", "rss"]


async def test_discover_url_is_itself_a_feed(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, content=RSS_BODY, headers={"Content-Type": "application/rss+xml"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/rss", c)
    assert len(result.candidates) == 1
    assert result.candidates[0].feed_type == "rss"


async def test_discover_rejects_when_no_feeds_and_no_cluster(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """TASK-308: an HTML page with neither feeds nor a qualifying article
    cluster surfaces as `needs_js` rather than a silent empty result."""
    from loose_feeds.domain.discover import DiscoveryRejection

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=HTML_NO_LINKS, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/", c)
    assert exc_info.value.reason == "needs_js"


async def test_discover_drops_zero_entry_feed(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """A declared-but-empty RSS feed must not short-circuit discovery. With
    no other feed sources and no scrape-able cluster the site is rejected as
    `needs_js`."""
    from loose_feeds.domain.discover import DiscoveryRejection

    empty_rss = b'<?xml version="1.0"?><rss version="2.0"><channel><title>e</title></channel></rss>'

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=empty_rss, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/", c)
    assert exc_info.value.reason == "needs_js"


# --- TASK-018 SEC-001 cases -------------------------------------------------


async def test_safe_fetch_rejects_non_http_scheme(tmp_path: Path) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        with pytest.raises(UnsafeURLError):
            await _safe_fetch("file:///etc/passwd", client)
    finally:
        await client.aclose()


async def test_safe_fetch_rejects_loopback(tmp_path: Path) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        with pytest.raises(UnsafeURLError):
            await _safe_fetch("http://127.0.0.1/x", client)
    finally:
        await client.aclose()


async def test_safe_fetch_rejects_private_ip(tmp_path: Path) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        with pytest.raises(UnsafeURLError):
            await _safe_fetch("http://10.0.0.1/x", client)
    finally:
        await client.aclose()


async def test_safe_fetch_rejects_ipv6_loopback(tmp_path: Path) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        with pytest.raises(UnsafeURLError):
            await _safe_fetch("http://ipv6.test/x", client)
    finally:
        await client.aclose()


async def test_safe_fetch_rejects_ipv4_mapped_ipv6(tmp_path: Path) -> None:
    """SEC-001: `::ffff:10.0.0.1` must be treated as the embedded RFC1918
    address. Without ipv4_mapped normalization, `IPv6Address.is_private`
    returns False and the SSRF guard is bypassed."""
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        with pytest.raises(UnsafeURLError):
            await _safe_fetch("http://mapped.test/x", client)
    finally:
        await client.aclose()


async def test_safe_fetch_follows_redirect_with_guard(tmp_path: Path) -> None:
    """A 30x response is followed manually (httpx auto-follow is disabled so
    the SSRF guard fires on each hop). The final body and URL come back to
    the caller."""
    final_body = b"<html><title>moved</title></html>"

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/start":
            return httpx.Response(302, headers={"Location": "https://example.com/final"})
        return httpx.Response(200, content=final_body, headers={"Content-Type": "text/html"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        fetched = await _safe_fetch("https://example.com/start", client)
    finally:
        await client.aclose()
    assert fetched.url == "https://example.com/final"
    assert fetched.content == final_body


async def test_safe_fetch_caps_redirect_hops(tmp_path: Path) -> None:
    def handler(req: httpx.Request) -> httpx.Response:
        # Endless redirect chain.
        return httpx.Response(302, headers={"Location": "https://example.com/loop"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    try:
        with pytest.raises(UnreachableURLError, match="too many redirects"):
            await _safe_fetch("https://example.com/loop", client)
    finally:
        await client.aclose()


async def test_safe_fetch_rejects_4xx(tmp_path: Path) -> None:
    client = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(404)))
    try:
        with pytest.raises(UnreachableURLError, match="http 404"):
            await _safe_fetch("https://example.com/missing", client)
    finally:
        await client.aclose()


# --- TASK-019 NFR-001 -------------------------------------------------------


async def test_safe_fetch_truncates_oversize_body(tmp_path: Path) -> None:
    big = b"a" * (3 * 1024 * 1024)
    client = httpx.AsyncClient(
        transport=httpx.MockTransport(
            lambda _: httpx.Response(200, content=big, headers={"Content-Type": "text/html"})
        )
    )
    try:
        with pytest.raises(UnreachableURLError, match="exceeds"):
            await _safe_fetch("https://example.com/big", client)
    finally:
        await client.aclose()


async def test_safe_fetch_maps_connect_error(tmp_path: Path) -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    try:
        with pytest.raises(UnreachableURLError):
            await _safe_fetch("https://example.com/x", client)
    finally:
        await client.aclose()


# --- helpers ---------------------------------------------------------------


def test_slugify_host_rules() -> None:
    assert _slugify_host("Example.COM") == "example-com"
    assert _slugify_host("a__b!!c") == "a-b-c"
    assert _slugify_host("") == "site"
    assert len(_slugify_host("x" * 100)) == 32


def test_unique_id_appends_suffix() -> None:
    assert _unique_id("foo", set()) == "foo"
    assert _unique_id("foo", {"foo"}) == "foo-2"
    assert _unique_id("foo", {"foo", "foo-2"}) == "foo-3"


# --- Phase 1: typical-path probing + sample URLs (TASK-304) -----------------


def _rss_body(entry_links: list[str]) -> bytes:
    items = "".join(
        f"<item><title>e{i}</title><link>{link}</link></item>" for i, link in enumerate(entry_links)
    )
    return (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>Probed</title>" + items.encode("utf-8") + b"</channel></rss>"
    )


async def test_dated_entry_count_reflects_pubdate_coverage(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """`dated_entry_count` mirrors how many feed entries had a parseable
    `pubDate`/`updated`, so the registration UI can flag feeds where
    ingest will fall back to source order (akash.network/blog.xml style)."""
    mixed = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>Mixed</title>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>"
        b"<item><title>b</title><link>https://example.com/b</link></item>"
        b"<item><title>c</title><link>https://example.com/c</link>"
        b"<pubDate>Mon, 01 Jul 2024 00:00:00 GMT</pubDate></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=mixed, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.entry_count == 3
    assert cand.dated_entry_count == 2


async def test_sample_urls_follow_ingest_order(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """Preview samples mirror the ingest order (`published_at` DESC, undated
    tail in source order) so the operator's eyeball check at registration
    matches what `per_pass_limit` will actually consume first."""
    body = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>T</title>"
        b"<item><title>old</title><link>https://example.com/old</link>"
        b"<pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>"
        b"<item><title>newest</title><link>https://example.com/new</link>"
        b"<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>"
        b"<item><title>middle</title><link>https://example.com/mid</link>"
        b"<pubDate>Mon, 01 Jul 2024 00:00:00 GMT</pubDate></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=body, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert result.candidates[0].sample_urls == (
        "https://example.com/new",
        "https://example.com/mid",
        "https://example.com/old",
    )


async def test_discover_applies_max_article_age_filter_to_preview(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """When `max_article_age_days` is set, the preview reflects what ingest will
    actually consume: out-of-window dated entries drop from `entry_count`,
    `dated_entry_count`, and `sample_urls`; undated entries pass through.

    Two in-window dated entries with different pubDates pin the
    "filter before ordering" invariant — a refactor that orders the raw
    entries then truncates the top 5 would still pass an assertion with
    only one in-window dated entry. With two, the ordering must put the
    newer in-window entry first AND the year-0001 entry must be gone."""
    mixed = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>T</title>"
        b"<item><title>year-0001</title><link>https://example.com/a</link>"
        b"<pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>"
        b"<item><title>recent-older</title><link>https://example.com/b</link>"
        b"<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>"
        b"<item><title>recent-newer</title><link>https://example.com/d</link>"
        b"<pubDate>Sat, 01 Mar 2025 00:00:00 GMT</pubDate></item>"
        b"<item><title>undated</title><link>https://example.com/c</link></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=mixed, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    # 100-year window: drops year-0001, keeps year-2025 regardless of system
    # clock at test time (see test_fetch_feed_drops_dated_entries_older_than_max_age).
    result = await discover_site("https://example.com/", c, max_article_age_days=365 * 100)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.entry_count == 3
    assert cand.dated_entry_count == 2
    # March-2025 (newer dated) first, then January-2025, then undated tail.
    # If filter ran after ordering, the year-0001 entry would steal the top
    # slot (year-0001 is the absolute newest in DESC if we sort the raw set
    # incorrectly — wait, no: year-0001 is the oldest. The actual trap is
    # the opposite: if filter ran after `[:5]` truncation, a feed with many
    # year-0001 entries followed by recent ones could surface only year-0001
    # in the slice and then filter to empty. Locking entry_count=3 plus the
    # full sample tuple guards both failure modes.)
    assert cand.sample_urls == (
        "https://example.com/d",
        "https://example.com/b",
        "https://example.com/c",
    )


async def test_discover_max_age_dropping_all_entries_still_emits_candidate(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """A feed whose entries are all outside the age window is still surfaced
    as a candidate, with `entry_count=0` and empty `sample_urls`. Feed
    detection (is this URL a feed?) is decided by raw entries returned from
    feedparser; the age filter only shapes the preview. Hiding the candidate
    would push the operator into the scrape fallback for any infrequently-
    updated feed (Wolfram-style monthly blogs)."""
    all_old = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>T</title>"
        b"<item><title>old</title><link>https://example.com/a</link>"
        b"<pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        # Same RSS body for any path: layer (a) and any layer (c) probe
        # arrive at the same all-filtered-out feed.
        return httpx.Response(200, content=all_old, headers={"Content-Type": "application/rss+xml"})

    c = components_factory(handler)
    # 100-year window drops the year-0001 entry deterministically.
    result = await discover_site("https://example.com/feed.xml", c, max_article_age_days=365 * 100)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_type == "rss"
    assert cand.feed_url == "https://example.com/feed.xml"
    assert cand.entry_count == 0
    assert cand.dated_entry_count == 0
    assert cand.out_of_window is True
    # Pre-filter sample so the operator can still click through and
    # verify (REQ-303). The post-filter `entry_count` is 0; the sample
    # URLs are flagged out-of-window in the UI.
    assert cand.sample_urls == ("https://example.com/a",)


async def test_discover_alt_link_out_of_window_feed_surfaces_with_pre_filter_samples(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """The Wolfram-style failure mode: the user URL is an HTML page that
    declares an alternate RSS link to a feed whose entries are all outside
    the age window. Layer (b) must surface the feed (not fall through to
    the scrape fallback in layer (d)), and the candidate's `sample_urls`
    must come from the pre-filter top so the operator can verify the feed
    matches the section they pointed at — REQ-303 verifiability."""
    html_with_alt = (
        b"<html><head>"
        b'<link rel="alternate" type="application/rss+xml" '
        b'href="https://example.com/feed.xml">'
        b"<title>Wolfram-style Blog</title>"
        b"</head><body></body></html>"
    )
    all_old = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>WS</title>"
        b"<item><title>old-a</title><link>https://example.com/post/a</link>"
        b"<pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>"
        b"<item><title>old-b</title><link>https://example.com/post/b</link>"
        b"<pubDate>Tue, 02 Jan 0001 00:00:00 +0000</pubDate></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=all_old, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(200, content=html_with_alt, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c, max_article_age_days=365 * 100)
    # Exactly one RSS candidate (the alt-link feed) — no scrape fallback,
    # no typical-path duplicate, because the alt-link validated and that
    # short-circuits layers (c) and (d).
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_type == "rss"
    assert cand.feed_url == "https://example.com/feed.xml"
    assert cand.entry_count == 0
    assert cand.out_of_window is True
    # Pre-filter top in pipeline order (`prepare_feed_entries` puts dated
    # entries newest-first), so `old-b` (Jan 2) precedes `old-a` (Jan 1).
    assert cand.sample_urls == (
        "https://example.com/post/b",
        "https://example.com/post/a",
    )


async def test_dated_entry_count_zero_for_feed_without_dates(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """Feed with no pubDate on any entry: `dated_entry_count == 0` so the UI
    can warn the operator that ingest will use source order."""
    no_dates = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>T</title>"
        b"<item><title>a</title><link>https://example.com/a</link></item>"
        b"<item><title>b</title><link>https://example.com/b</link></item>"
        b"</channel></rss>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(
                200, content=no_dates, headers={"Content-Type": "application/rss+xml"}
            )
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    assert result.candidates[0].entry_count == 2
    assert result.candidates[0].dated_entry_count == 0


async def test_typical_path_probe_finds_hidden_rss(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-301 (a): the site declares no `<link rel=alternate>` but exposes
    an RSS file at a conventional path (mirrors lancedb.com/blog/rss.xml)."""
    rss = _rss_body([f"https://example.com/blog/p{i}" for i in range(3)])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/blog/rss.xml":
            return httpx.Response(200, content=rss, headers={"Content-Type": "application/rss+xml"})
        if req.url.path == "/blog":
            return httpx.Response(200, content=HTML_NO_LINKS, headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_url == "https://example.com/blog/rss.xml"
    assert cand.entry_count == 3
    assert cand.sample_urls == (
        "https://example.com/blog/p0",
        "https://example.com/blog/p1",
        "https://example.com/blog/p2",
    )


async def test_typical_path_probe_fires_when_declared_alt_is_broken(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-301 (b): a declared `<link rel=alternate>` that 404s must NOT
    short-circuit discovery — the typical-path layer must still fire
    (mirrors influxdata.com/feed.xml)."""
    declared_broken = b"""<!doctype html><html><head>
<title>Broken</title>
<link rel="alternate" type="application/rss+xml" href="/feed.xml">
</head><body></body></html>"""
    rss = _rss_body(["https://example.com/a", "https://example.com/b"])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/":
            return httpx.Response(
                200, content=declared_broken, headers={"Content-Type": "text/html"}
            )
        if req.url.path == "/feed.xml":
            return httpx.Response(404)
        if req.url.path == "/rss.xml":
            return httpx.Response(200, content=rss, headers={"Content-Type": "application/rss+xml"})
        return httpx.Response(404)

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    assert result.candidates[0].feed_url == "https://example.com/rss.xml"


async def test_typical_path_probe_skipped_when_alt_validates(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-301: when at least one declared alternate-link validates, the
    typical-path layer MUST NOT issue any extra requests."""
    rss = _rss_body(["https://example.com/a"])
    paths_seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        paths_seen.append(req.url.path)
        if req.url.path == "/feed.xml":
            return httpx.Response(200, content=rss, headers={"Content-Type": "application/rss+xml"})
        if req.url.path == "/":
            return httpx.Response(
                200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
            )
        return httpx.Response(404)

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    # Only the initial fetch and the declared /feed.xml validation.
    assert paths_seen == ["/", "/feed.xml"]


async def test_sample_urls_capped_at_five(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-303: sample_urls is capped at 5 even when the feed has more."""
    rss = _rss_body([f"https://example.com/a{i}" for i in range(10)])

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(200, content=rss, headers={"Content-Type": "application/rss+xml"})
        return httpx.Response(
            200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"}
        )

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert len(result.candidates) == 1
    assert len(result.candidates[0].sample_urls) == 5


def test_typical_path_candidates_covers_root_and_directory() -> None:
    from loose_feeds.domain.discover import _typical_path_candidates

    urls = _typical_path_candidates("https://example.com/blog")
    # Root-relative variants come first, then directory variants.
    assert "https://example.com/feed.xml" in urls
    assert "https://example.com/blog/feed.xml" in urls
    # Cap respected.
    assert len(urls) <= 12


def test_typical_path_candidates_handles_trailing_slash() -> None:
    from loose_feeds.domain.discover import _typical_path_candidates

    urls = _typical_path_candidates("https://example.com/blog/")
    assert "https://example.com/blog/rss.xml" in urls


# --- Phase 2: URL-pattern scrape detection (TASK-310) -----------------------


def _index_html_with_blog_links(n: int, *, extra_nav: bool = True) -> bytes:
    """Build an index page modeled on `mem0.ai/blog`: many `/blog/<slug>` links
    plus a handful of nav-style links the cluster algorithm should ignore."""
    blog_links = "".join(f'<a href="/blog/post-{i}">post {i}</a>' for i in range(n))
    nav = (
        '<a href="/">home</a><a href="/about">about</a>'
        '<a href="/contact">contact</a><a href="/pricing">pricing</a>'
        if extra_nav
        else ""
    )
    return (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + nav.encode("utf-8")
        + blog_links.encode("utf-8")
        + b"</body></html>"
    )


async def test_scrape_detects_dominant_url_pattern(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-302: index page with no RSS produces a scrape candidate carrying
    the inferred regex and sample URLs."""
    body = _index_html_with_blog_links(60)

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/blog":
            return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_type == "scrape"
    assert cand.feed_url == ""
    assert cand.index_url == "https://example.com/blog"
    assert cand.article_url_pattern == r"^/blog/[^/]+/?$"
    assert cand.entry_count == 60
    # DOM order preserved; first 5 only.
    assert cand.sample_urls == tuple(f"https://example.com/blog/post-{i}" for i in range(5))
    # Scrape candidates carry no publish-date information; the UI uses this
    # to suppress the "dates: M/N" row entirely for scrape kind.
    assert cand.dated_entry_count == 0


async def test_discover_non_html_body_returns_empty(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """TASK-308: `needs_js` only makes sense when the body is HTML. A JSON
    endpoint that failed feed parsing should return an empty result rather
    than be mislabeled as JS-rendered."""
    json_body = b'{"items": [{"id": 1}, {"id": 2}]}'

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=json_body, headers={"Content-Type": "application/json"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/api/feed", c)
    assert result.candidates == ()


async def test_scrape_rejects_when_below_threshold(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-302: fewer than 5 matching links means no qualifying cluster; the
    site is rejected with `needs_js` (no other layers had material either)."""
    from loose_feeds.domain.discover import DiscoveryRejection

    body = _index_html_with_blog_links(4)

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/blog", c)
    assert exc_info.value.reason == "needs_js"


async def test_scrape_skipped_when_rss_validates(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """When the alternate-link layer produced a validated candidate the
    scrape branch must not fire — only the RSS candidate is returned."""
    rss = _rss_body(["https://example.com/a"])
    body = HTML_WITH_RSS_LINK[: -len(b"</body></html>")] + (
        b'<a href="/blog/x1"></a><a href="/blog/x2"></a><a href="/blog/x3"></a>'
        b'<a href="/blog/x4"></a><a href="/blog/x5"></a><a href="/blog/x6"></a>'
        b"</body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/feed.xml":
            return httpx.Response(200, content=rss, headers={"Content-Type": "application/rss+xml"})
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    types = [cand.feed_type for cand in result.candidates]
    assert types == ["rss"]


def test_cluster_link_patterns_deep_segment() -> None:
    """GUD-301: a deeper key (`/blog/category/<slug>`) produces a regex that
    matches only that depth and excludes shallower paths."""
    import re as _re

    from loose_feeds.domain.discover import _cluster_link_patterns, _regex_for_cluster_key

    html = (
        "<html><body>"
        + "".join(f'<a href="/blog/category/p{i}">p{i}</a>' for i in range(6))
        + "</body></html>"
    )
    clusters = _cluster_link_patterns(html, "https://example.com/")
    assert clusters
    key, urls = clusters[0]
    assert key == "/blog/category/<slug>"
    pattern = _regex_for_cluster_key(key)
    assert pattern == r"^/blog/category/[^/]+/?$"
    rx = _re.compile(pattern)
    assert rx.match("/blog/category/foo")
    assert not rx.match("/blog/foo")


def test_cluster_regex_round_trips_samples() -> None:
    """TASK-310 (d): the synthesized regex must match its own sample URLs."""
    import re as _re

    from loose_feeds.domain.discover import _cluster_link_patterns, _regex_for_cluster_key

    html = _index_html_with_blog_links(8).decode("utf-8")
    clusters = _cluster_link_patterns(html, "https://example.com/blog")
    key, urls = clusters[0]
    rx = _re.compile(_regex_for_cluster_key(key))
    for u in urls:
        path = u[len("https://example.com") :]
        assert rx.match(path), f"regex should match {u}"


async def test_scrape_reports_no_article_clusters_when_only_siblings_qualify(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """When the user passes `https://vast.ai/blog` and the only qualifying
    cluster is site-wide navigation (`/developers`, `/pricing`, ...), discover
    must NOT report `needs_js` — that would tell the operator to enable JS
    rendering when the actual cause is "the page only has navigation links,
    not articles". A distinct `no_article_clusters` reason carries the
    actionable remediation (point at the real article-listing page)."""
    from loose_feeds.domain.discover import DiscoveryRejection

    nav_links = "".join(
        f'<a href="/{slug}">{slug}</a>'
        for slug in (
            "developers",
            "pricing",
            "model-library",
            "hosting",
            "data-center-application",
            "about",
            "contact",
        )
    )
    body = (
        b"<!doctype html><html><head><title>Blog | Vast.ai</title></head><body>"
        + nav_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/blog", c)
    assert exc_info.value.reason == "no_article_clusters"


async def test_scrape_needs_js_still_fires_when_no_cluster_qualifies(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """Sanity-check the other branch of the same dispatch: when the HTML has
    no qualifying cluster anywhere (descendant or otherwise), the rejection
    reason is still `needs_js`, not `no_article_clusters`. This is what
    distinguishes "page is empty / JS-rendered" from "user pointed at the
    wrong sub-path"."""
    from loose_feeds.domain.discover import DiscoveryRejection

    body = b"<!doctype html><html><head><title>x</title></head><body><p>hi</p></body></html>"

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/blog", c)
    assert exc_info.value.reason == "needs_js"


async def test_scrape_picks_under_index_path_over_larger_sibling(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """Even when nav-style sibling links (`/<slug>`) outnumber the actual
    article links (`/blog/<slug>`), the under-index-path cluster wins because
    sibling clusters are filtered out entirely."""
    nav_links = "".join(f'<a href="/nav-{i}">n{i}</a>' for i in range(20))
    blog_links = "".join(f'<a href="/blog/post-{i}">p{i}</a>' for i in range(6))
    body = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + nav_links.encode("utf-8")
        + blog_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_type == "scrape"
    assert cand.article_url_pattern == r"^/blog/[^/]+/?$"
    assert cand.entry_count == 6


def _urls_under(prefix: str, n: int = 5) -> list[str]:
    """Build a list of `n` cluster-member URLs sharing the given path prefix.
    Default `n` matches `_CLUSTER_MIN_SIZE`, keeping unit-test fixtures the
    same shape `_cluster_link_patterns` produces in production."""
    return [f"https://example.com{prefix}-{i}" for i in range(n)]


def test_drop_navigation_clusters_drops_sibling_at_same_depth() -> None:
    """A cluster at the same depth as the index URL with matching
    prefix-except-last is dropped as a sibling (site nav at the same level
    as the index page). Catches a `<` → `<=` mutation in the depth check
    that would let the sibling check leak into descendants."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [("/<slug>", _urls_under("/nav"))]
    kept = _drop_navigation_clusters(clusters, "https://example.com/blog")
    assert kept == []


def test_drop_navigation_clusters_keeps_cross_path_at_same_depth() -> None:
    """A cluster at the same depth but with a different prefix-except-last
    is a "cousin", not a sibling — keep it. This is the vast.ai case:
    user pointed at `/blog`, articles live under `/article/<slug>`."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [("/article/<slug>", _urls_under("/article/post"))]
    kept = _drop_navigation_clusters(clusters, "https://example.com/blog")
    assert kept == clusters


def test_drop_navigation_clusters_sibling_check_is_segment_level() -> None:
    """Sibling check compares the prefix-except-last segment-by-segment, not
    as a string. `/blog` and `/blo` differ in their last (and only) segment
    AT THE SAME DEPTH, so a hypothetical cluster `/blog/<slug>` is at a
    different depth and not a sibling — kept. Catches a regression to
    `key.startswith(index_path)` or similar."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [("/blog/<slug>", _urls_under("/blog/post"))]
    kept = _drop_navigation_clusters(clusters, "https://example.com/blo")
    assert kept == clusters


def test_drop_navigation_clusters_drops_shallower_than_index() -> None:
    """A cluster shallower than the index URL is top-level nav from the
    layout (header/footer). For index `/news/tech` (depth 2), a `/<slug>`
    cluster of top-level pages is dropped even though it doesn't share the
    index's prefix — depth alone is the signal."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [("/<slug>", _urls_under("/page"))]
    kept = _drop_navigation_clusters(clusters, "https://example.com/news/tech")
    assert kept == []


def test_drop_navigation_clusters_trailing_slash_equivalent() -> None:
    """`/blog` and `/blog/` describe the same index — both must drop the
    same sibling cluster (catches segment-splitting bugs that count the
    empty trailing component as an extra segment, which would make
    `/blog/` appear to be at depth 2 and silently keep `/<slug>` siblings)."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [("/<slug>", _urls_under("/nav"))]
    assert _drop_navigation_clusters(clusters, "https://example.com/blog") == []
    assert _drop_navigation_clusters(clusters, "https://example.com/blog/") == []


def test_drop_navigation_clusters_multi_segment_index() -> None:
    """Index `/news/tech` (depth 2):
    - `/news/tech/<slug>` (deeper descendant) — kept
    - `/news/<slug>` (sibling at depth 2) — dropped
    - `/news/biz/<slug>` (deeper cousin, different second segment) — kept
    - `/<slug>` (shallower nav) — dropped"""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [
        ("/news/tech/<slug>", _urls_under("/news/tech/a")),
        ("/news/<slug>", _urls_under("/news/x")),
        ("/news/biz/<slug>", _urls_under("/news/biz/y")),
        ("/<slug>", _urls_under("/about")),
    ]
    kept_keys = [k for k, _ in _drop_navigation_clusters(clusters, "https://example.com/news/tech")]
    assert kept_keys == ["/news/tech/<slug>", "/news/biz/<slug>"]


def test_drop_navigation_clusters_root_index_keeps_everything() -> None:
    """When the index URL is the host root, there are no shallower clusters
    and no siblings at depth 0 — every cluster passes through unchanged."""
    from loose_feeds.domain.discover import _drop_navigation_clusters

    clusters = [
        ("/<slug>", _urls_under("/page")),
        ("/blog/<slug>", _urls_under("/blog/post")),
    ]
    kept = _drop_navigation_clusters(clusters, "https://example.com/")
    assert kept == clusters


async def test_scrape_picks_cross_path_articles_at_same_depth(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """vast.ai pattern: user points at `/blog`, but actual articles live at
    `/article/<slug>` (separated listing-path from article-path). The
    `/article/<slug>` cluster is a same-depth cousin (different prefix) of
    `/blog` — must be kept and chosen over site-wide `/<slug>` nav."""
    nav_links = "".join(
        f'<a href="/{slug}">{slug}</a>' for slug in ("developers", "pricing", "blog")
    )
    article_links = "".join(f'<a href="/article/post-{i}">a{i}</a>' for i in range(8))
    body = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + nav_links.encode("utf-8")
        + article_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    assert len(result.candidates) == 1
    cand = result.candidates[0]
    assert cand.feed_type == "scrape"
    assert cand.article_url_pattern == r"^/article/[^/]+/?$"
    assert cand.entry_count == 8


async def test_scrape_descendant_axis_uses_user_url_not_post_redirect(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """A `/blog` → `/blog/index.html` canonicalization must NOT cause the
    `/blog/<slug>` cluster to be filtered out — the navigation-filter axis
    is the user-supplied URL, not the post-redirect `final_url`."""
    blog_links = "".join(f'<a href="/blog/post-{i}">p{i}</a>' for i in range(6))
    body = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + blog_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/blog":
            return httpx.Response(301, headers={"Location": "/blog/index.html"})
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    assert len(result.candidates) == 1
    assert result.candidates[0].article_url_pattern == r"^/blog/[^/]+/?$"


async def test_scrape_emits_all_surviving_clusters_descendant_first(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """A page with multiple article-shaped clusters (e.g. `/blog/<slug>`
    real articles and `/tag/<slug>` tag pages — the latter typically has
    more entries because every article carries multiple tags) must NOT
    silently collapse to "winner by size". Both must appear as scrape
    candidates so the operator can pick from `sample_urls`; descendants
    of the user URL come first because they are most likely to be the
    intended target."""
    blog_links = "".join(f'<a href="/blog/post-{i}">b{i}</a>' for i in range(8))
    tag_links = "".join(f'<a href="/tag/topic-{i}">t{i}</a>' for i in range(20))
    body = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + blog_links.encode("utf-8")
        + tag_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/blog", c)
    patterns = [c.article_url_pattern for c in result.candidates]
    # Descendant `/blog/<slug>` ranks before cousin `/tag/<slug>` even though
    # tag cluster has 20 entries vs 8 — descendant precedence beats raw size.
    assert patterns == [r"^/blog/[^/]+/?$", r"^/tag/[^/]+/?$"]
    # Suggested IDs must be unique even when both come from the same host.
    ids = [c.suggested_id for c in result.candidates]
    assert len(set(ids)) == len(ids)


async def test_scrape_rejects_shallower_only_with_no_article_clusters(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """End-to-end mirror of `test_drop_navigation_clusters_drops_shallower_than_index`:
    a deep user URL (`/news/tech`) whose page's only qualifying cluster is
    a shallow `/<slug>` top-menu must reject with `no_article_clusters`, not
    `needs_js`. Catches a regression where the shallower-drop branch silently
    falls through to "site needs JS" — the HTML clearly has clusters, they're
    just nav."""
    from loose_feeds.domain.discover import DiscoveryRejection

    nav_links = "".join(
        f'<a href="/{slug}">{slug}</a>'
        for slug in ("about", "pricing", "careers", "blog", "contact", "support", "docs")
    )
    body = (
        b"<!doctype html><html><head><title>Tech</title></head><body>"
        + nav_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/news/tech", c)
    assert exc_info.value.reason == "no_article_clusters"


async def test_scrape_rejects_single_article_url_as_index(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    """REQ-303a: passing a single-article URL by mistake (a leaf, not a
    listing page) must NOT produce a scrape candidate. The article cluster
    `/blog/<slug>` is a sibling of the user-supplied `/blog/awesome-post`
    (same depth, same prefix-except-last `[blog]`) and is dropped as
    navigation-shaped — the "related posts" widget links look exactly like
    article-listing links structurally, but the user-supplied URL is itself
    a leaf and the operator needs to be told so."""
    from loose_feeds.domain.discover import DiscoveryRejection

    sibling_links = "".join(f'<a href="/blog/post-{i}">p{i}</a>' for i in range(8))
    body = (
        b"<!doctype html><html><head><title>An Article</title></head><body>"
        + sibling_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=body, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    with pytest.raises(DiscoveryRejection) as exc_info:
        await discover_site("https://example.com/blog/awesome-post", c)
    assert exc_info.value.reason == "no_article_clusters"


def test_typical_path_candidates_dedupes_root_input() -> None:
    """When the input URL is the host root, root and directory coincide and
    the function must not emit duplicates."""
    from loose_feeds.domain.discover import _typical_path_candidates

    urls = _typical_path_candidates("https://example.com/")
    assert len(urls) == len(set(urls))


# --- discover via browser (REQ-911 follow-up) ------------------------------
#
# These tests inject a fake `playwright.async_api` so `ensure_browser`'s
# lazy import resolves without a real Chromium install. The fake response
# replays a deterministic body for each requested URL — same shape the
# httpx happy-path tests above use.


def _install_fake_playwright_for_discover(
    monkeypatch: pytest.MonkeyPatch,
    handler: Callable[[str], tuple[int, bytes, dict[str, str]]],
) -> None:
    """Inject a fake `playwright.async_api` whose page.goto returns the
    handler's `(status, body, headers)` for the requested URL.

    The fake builds its own discover-specific `_FakeContext` (dispatches
    via `handler` per URL — the test_browser_fetch.py fake instead
    pre-stuffs a single body) and reuses the shared install boilerplate
    from `tests/_playwright_fake.py`.

    Redirect caveat: `_FakeResp.url == request URL`. Real Playwright
    sets `response.url` to the post-redirect URL. A future test that
    needs to simulate a redirect chain must extend `_FakeResp` to take
    a `final_url` parameter (defaulting to `url`) and have `goto`
    construct it explicitly. Today no test exercises the redirect
    semantics, so the simpler default suffices."""

    class _FakeResp:
        def __init__(self, url: str, status: int, body: bytes, headers: dict[str, str]) -> None:
            self.url = url
            self.status = status
            self._body = body
            self.headers = {k.lower(): v for k, v in headers.items()}

        async def body(self) -> bytes:
            return self._body

    class _FakePage:
        async def goto(self, url: str, **_: object):
            status, body, headers = handler(url)
            return _FakeResp(url, status, body, headers)

        async def content(self) -> str:
            # `discover` uses raw body via `_fetch_raw_via_browser`, not
            # `page.content()`, so this is unused — included so the
            # shape matches in case future tests poke it.
            return ""

        async def close(self) -> None:
            pass

    class _FakeContext:
        def __init__(self) -> None:
            self.routes: list[tuple[str, object]] = []

        async def route(self, pattern: str, h: object) -> None:
            self.routes.append((pattern, h))

        async def new_page(self) -> _FakePage:
            return _FakePage()

        async def storage_state(self, *, path: str):
            Path(path).write_text('{"cookies": []}', encoding="utf-8")
            return {"cookies": []}

    install_fake_playwright_module(monkeypatch, context=_FakeContext())


async def test_discover_via_browser_routes_through_playwright(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """REQ-911 follow-up: `use_browser=True` runs discover through
    Playwright instead of httpx. The httpx mock transport is configured
    to fail on every request — if discover accidentally falls back to
    httpx, the test fails with a connection error."""

    def httpx_handler(_: httpx.Request) -> httpx.Response:
        # Defensive: the browser path must not touch httpx. If it does,
        # this 599 propagates as `UnreachableURLError` and the test
        # below fails on the candidate assertion.
        return httpx.Response(599, text="should not be hit")

    def browser_handler(url: str) -> tuple[int, bytes, dict[str, str]]:
        if url.endswith("/feed.xml"):
            return 200, RSS_BODY, {"content-type": "application/rss+xml"}
        return 200, HTML_WITH_RSS_LINK, {"content-type": "text/html"}

    c = components_factory(httpx_handler)
    c.data_dir = tmp_path
    _install_fake_playwright_for_discover(monkeypatch, browser_handler)

    try:
        result = await discover_site("https://example.com/", c, use_browser=True)
    finally:
        await c.close()
    assert len(result.candidates) == 1
    assert result.candidates[0].feed_url == "https://example.com/feed.xml"


async def test_discover_via_browser_widens_then_restores_allowlist(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """The `AllowlistOverride` covering the discover body must be
    released on exit, even when discovery raises. Without this guard
    the operator would silently leak trust for a probed host after a
    failed discover attempt."""

    def httpx_handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(599)

    def browser_handler(_url: str) -> tuple[int, bytes, dict[str, str]]:
        return 200, HTML_NO_LINKS, {"content-type": "text/html"}

    c = components_factory(httpx_handler)
    c.data_dir = tmp_path
    _install_fake_playwright_for_discover(monkeypatch, browser_handler)

    try:
        # No feeds, no clusters -> `needs_js` rejection. The override
        # must still be cleaned up on the exception path.
        from loose_feeds.domain.discover import DiscoveryRejection as _Rej

        with pytest.raises(_Rej):
            await discover_site("https://example.com/", c, use_browser=True)
        bundle = c._browser
        assert bundle is not None
        assert bundle.allowed_hosts_override is None
    finally:
        await c.close()

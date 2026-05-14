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


def test_typical_path_candidates_dedupes_root_input() -> None:
    """When the input URL is the host root, root and directory coincide and
    the function must not emit duplicates."""
    from loose_feeds.domain.discover import _typical_path_candidates

    urls = _typical_path_candidates("https://example.com/")
    assert len(urls) == len(set(urls))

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
    meta = MetadataStore(tmp_path / "meta.db")
    vector = LanceVectorStore(tmp_path / "lance", dim=FakeEmbedder.dim)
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


async def test_discover_returns_empty_when_no_feeds(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=HTML_NO_LINKS, headers={"Content-Type": "text/html"})

    c = components_factory(handler)
    result = await discover_site("https://example.com/", c)
    assert result.candidates == ()


async def test_discover_drops_zero_entry_feed(
    components_factory: Callable[[Callable[[httpx.Request], httpx.Response]], Components],
) -> None:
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
    result = await discover_site("https://example.com/", c)
    assert result.candidates == ()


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

"""MCP tool coverage for the site management surface (REQ-006, TASK-023).

Asserts payload-shape parity with the HTTP layer
(`tests/api/test_sites_api.py`) and the `SiteAlreadyExistsError`,
`SiteNotFoundError`, `UnsafeURLError`, and `UnreachableURLError` mappings
into `ToolError` — without these, a refactor that swaps a domain exception
type can pass every happy-path test and still break the MCP boundary.

Fixture convention follows `tests/mcp/test_tools.py`: a single shared
`components` / `server` fixture for happy-path cases, and a self-contained
`Components` built inline for failing-transport scenarios.
"""

from __future__ import annotations

import socket
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError

from loose_feeds.domain.components import Components
from loose_feeds.mcp.server import build_mcp_server
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests._site_fixtures import (
    discovery_handler,
    patch_dns_to_public_address,
)
from tests.conftest import FakeEmbedder


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_dns_to_public_address(monkeypatch)


def _build_components(tmp_path: Path, handler: httpx.MockTransport | None = None) -> Components:
    sites_toml = tmp_path / "sites.toml"
    meta = MetadataStore(tmp_path / "meta.db")
    vector = LanceVectorStore(tmp_path / "lance", dim=FakeEmbedder.dim)
    transport = handler or httpx.MockTransport(discovery_handler)
    http_client = httpx.AsyncClient(transport=transport)
    return Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http_client,
        sites_toml_path=sites_toml,
    )


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    c = _build_components(tmp_path)
    try:
        yield c
    finally:
        c.meta.close()
        c.vector.close()


@pytest.fixture
async def server(
    components: Components,
) -> AsyncIterator[tuple[FastMCP, Components]]:
    mcp = build_mcp_server(components)
    try:
        yield mcp, components
    finally:
        await components.http_client.aclose()


async def test_list_sites_empty(server: tuple[FastMCP, Components]) -> None:
    mcp, _ = server
    result = await mcp.call_tool("list_sites", {})
    assert result.structured_content is not None
    assert result.structured_content["result"] == []


async def test_add_site_then_list(server: tuple[FastMCP, Components]) -> None:
    mcp, _ = server
    add = await mcp.call_tool(
        "add_site",
        {"id": "ex", "name": "Ex", "feed_url": "https://example.com/feed.xml"},
    )
    assert add.structured_content is not None
    assert add.structured_content["id"] == "ex"
    # Pinned for the same reason as the HTTP test: a default change in
    # `SiteEntryInput.half_life_days` should surface as a contract break.
    assert add.structured_content["half_life_days"] == 14

    listing = await mcp.call_tool("list_sites", {})
    assert listing.structured_content is not None
    assert [s["id"] for s in listing.structured_content["result"]] == ["ex"]


async def test_add_site_duplicate_raises(server: tuple[FastMCP, Components]) -> None:
    mcp, _ = server
    body = {"id": "dup", "name": "Dup", "feed_url": "https://example.com/feed.xml"}
    await mcp.call_tool("add_site", body)
    with pytest.raises(ToolError, match="already exists"):
        await mcp.call_tool("add_site", body)


async def test_add_site_canonical_variant_raises(
    server: tuple[FastMCP, Components],
) -> None:
    """PAT-004 at the MCP boundary — parallel to the HTTP test."""
    mcp, _ = server
    await mcp.call_tool(
        "add_site",
        {"id": "ex", "name": "Ex", "feed_url": "https://example.com/feed.xml"},
    )
    with pytest.raises(ToolError, match="already"):
        await mcp.call_tool(
            "add_site",
            {
                "id": "other",
                "name": "Other",
                "feed_url": "https://example.com/feed.xml/?utm_source=x",
            },
        )


async def test_add_site_invalid_id_raises(server: tuple[FastMCP, Components]) -> None:
    """`SiteEntryInput`'s validator raises `ValidationError`; the tool wraps
    it into a `ValueError("invalid site entry: ...")` so MCP returns a clean
    `ToolError` rather than a Pydantic stack trace."""
    mcp, _ = server
    with pytest.raises(ToolError, match="invalid site entry"):
        await mcp.call_tool(
            "add_site",
            {"id": "BAD", "name": "n", "feed_url": "https://example.com/feed.xml"},
        )


async def test_delete_site_round_trip(server: tuple[FastMCP, Components]) -> None:
    mcp, _ = server
    await mcp.call_tool(
        "add_site",
        {"id": "gone", "name": "Gone", "feed_url": "https://example.com/feed.xml"},
    )
    await mcp.call_tool("delete_site", {"site_id": "gone"})
    listing = await mcp.call_tool("list_sites", {})
    assert listing.structured_content is not None
    assert listing.structured_content["result"] == []


async def test_delete_missing_raises(server: tuple[FastMCP, Components]) -> None:
    mcp, _ = server
    with pytest.raises(ToolError, match="not found"):
        await mcp.call_tool("delete_site", {"site_id": "ghost"})


async def test_discover_site_returns_candidates(
    server: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server
    result = await mcp.call_tool("discover_site", {"url": "https://example.com/"})
    assert result.structured_content is not None
    payload = result.structured_content
    assert payload["source_url"].startswith("https://example.com/")
    assert len(payload["candidates"]) == 1
    assert payload["candidates"][0]["feed_type"] == "rss"


async def test_discover_site_unreachable_raises(tmp_path: Path) -> None:
    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dead")

    components = _build_components(tmp_path, handler=httpx.MockTransport(boom))
    mcp = build_mcp_server(components)
    try:
        with pytest.raises(ToolError, match="unreachable"):
            await mcp.call_tool("discover_site", {"url": "https://example.com/"})
    finally:
        await components.http_client.aclose()
        components.meta.close()
        components.vector.close()


async def test_discover_site_needs_js_prefix(tmp_path: Path) -> None:
    """PAT-002: the HTTP layer maps `DiscoveryRejection(reason="needs_js")` to
    a structured 422; the MCP boundary must encode the same category as a
    `<reason>:` prefix on the `ToolError` message so a refactor that swaps
    the exception type fails this test rather than degrading to a generic
    `discovery failed:` body."""
    html = (
        b"<!doctype html><html><head><title>Bare</title></head>"
        b"<body><p>no articles here</p></body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html, headers={"Content-Type": "text/html"})

    components = _build_components(tmp_path, handler=httpx.MockTransport(handler))
    mcp = build_mcp_server(components)
    try:
        with pytest.raises(ToolError, match="needs_js"):
            await mcp.call_tool("discover_site", {"url": "https://example.com/"})
    finally:
        await components.http_client.aclose()
        components.meta.close()
        components.vector.close()


async def test_discover_site_scrape_candidate_exposes_pattern_fields(tmp_path: Path) -> None:
    """PAT-002: scrape candidates must carry `index_url` and
    `article_url_pattern` through the MCP boundary — otherwise an MCP client
    cannot subsequently register the site."""
    blog_links = b"".join(f'<a href="/blog/post-{i}">p{i}</a>'.encode() for i in range(8))
    html = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + blog_links
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html, headers={"Content-Type": "text/html"})

    components = _build_components(tmp_path, handler=httpx.MockTransport(handler))
    mcp = build_mcp_server(components)
    try:
        result = await mcp.call_tool("discover_site", {"url": "https://example.com/blog"})
        assert result.structured_content is not None
        candidates = result.structured_content["candidates"]
        assert len(candidates) == 1
        cand = candidates[0]
        assert cand["feed_type"] == "scrape"
        assert cand["index_url"] == "https://example.com/blog"
        assert cand["article_url_pattern"] == r"^/blog/[^/]+/?$"
    finally:
        await components.http_client.aclose()
        components.meta.close()
        components.vector.close()


async def test_discover_site_rejects_private_address(
    server: tuple[FastMCP, Components],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-001 at the MCP boundary: `127.0.0.1` must surface as
    `ToolError("unsafe url: ...")`. Mirrors the HTTP-side coverage so the
    `UnsafeURLError → ValueError` mapping in `discover_site_impl` is pinned
    independently of the HTTP `map_site_error` table.
    """
    mcp, _ = server

    def real_lookup(host: str, *a: object, **kw: object) -> list:
        if host == "127.0.0.1":
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", real_lookup)
    with pytest.raises(ToolError, match="unsafe url"):
        await mcp.call_tool("discover_site", {"url": "http://127.0.0.1/feed.xml"})

"""Tests for the URL-pattern scrape ingester (REQ-302 / TASK-321)."""

from __future__ import annotations

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.scrape import fetch_scrape


def _make_client(html: str, *, url: str = "https://blog.test/index") -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if str(request.url).startswith(url):
            return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


def _scrape_site() -> SiteConfig:
    return SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
    )


async def test_fetch_scrape_matches_pattern_in_dom_order() -> None:
    html = """<html><body>
      <a href="/blog/first">first</a>
      <a href="/about">about</a>
      <a href="/blog/second/">second</a>
      <a href="/blog/category/foo">excluded (deeper)</a>
      <a href="/blog/third">third</a>
    </body></html>"""
    site = _scrape_site()

    class _NullStore:
        pass

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, _NullStore(), client=client)  # type: ignore[arg-type]

    urls = [e.url for e in entries]
    assert urls == [
        "https://blog.test/blog/first",
        "https://blog.test/blog/second/",
        "https://blog.test/blog/third",
    ]
    for e in entries:
        assert e.title is None
        assert e.summary is None
        assert e.published_at is None
        assert e.site_id == "blog"


async def test_fetch_scrape_deduplicates() -> None:
    html = """<html><body>
      <a href="/blog/x">x</a>
      <a href="/blog/x">x again</a>
      <a href="/blog/x?utm_source=nav">x with query</a>
    </body></html>"""
    site = _scrape_site()
    async with _make_client(html) as client:
        entries = await fetch_scrape(site, None, client=client)  # type: ignore[arg-type]
    assert [e.url for e in entries] == ["https://blog.test/blog/x"]


async def test_fetch_scrape_strips_cross_host() -> None:
    html = """<html><body>
      <a href="https://other.test/blog/foo">cross-host</a>
      <a href="/blog/foo">local</a>
    </body></html>"""
    site = _scrape_site()
    async with _make_client(html) as client:
        entries = await fetch_scrape(site, None, client=client)  # type: ignore[arg-type]
    assert [e.url for e in entries] == ["https://blog.test/blog/foo"]


async def test_fetch_scrape_returns_empty_on_http_error() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    site = _scrape_site()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_scrape(site, None, client=client)  # type: ignore[arg-type]
    assert entries == []


async def test_fetch_scrape_invalid_pattern_logs_and_returns_empty(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import logging

    site = SiteConfig(
        id="bad",
        name="Bad",
        index_url="https://blog.test/index",
        article_url_pattern="[unclosed",
    )
    async with _make_client("<html><body></body></html>") as client:
        with caplog.at_level(logging.ERROR, logger="loose_feeds.ingest.scrape"):
            entries = await fetch_scrape(site, None, client=client)  # type: ignore[arg-type]
    assert entries == []
    assert any("invalid article_url_pattern" in r.message for r in caplog.records)

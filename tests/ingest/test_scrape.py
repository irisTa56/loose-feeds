"""Tests for the URL-pattern scrape ingester (REQ-302 / TASK-321)."""

from __future__ import annotations

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.scrape import fetch_scrape
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    s = MetadataStore(tmp_path / "loose-feeds.db")
    try:
        yield s
    finally:
        s.close()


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


async def test_fetch_scrape_matches_pattern_in_dom_order(store: MetadataStore) -> None:
    html = """<html><body>
      <a href="/blog/first">first</a>
      <a href="/about">about</a>
      <a href="/blog/second/">second</a>
      <a href="/blog/category/foo">excluded (deeper)</a>
      <a href="/blog/third">third</a>
    </body></html>"""
    site = _scrape_site()

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)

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
    # Success path records health: last_fetched_at + last_success_at are set,
    # consecutive_failures is zero. Closes a pre-existing gap where scrape
    # sites never persisted last_fetched_at at all.
    state = store.get_feed_state("blog")
    assert state is not None
    assert state.consecutive_failures == 0
    assert state.last_success_at is not None


async def test_fetch_scrape_advances_empty_counter_when_pattern_matches_nothing(
    store: MetadataStore,
) -> None:
    """An index page that fetches fine but produces zero pattern matches is
    the scrape-side equivalent of a feed returning zero `<item>`s. The
    `"empty"` soft-error badge must apply to scrape sites symmetrically with
    feed sites — without this wire the column exists but the scrape path
    silently inherits the 304-equivalent default (counter never moves)."""
    html = """<html><body>
      <a href="/about">about</a>
      <a href="/contact">contact</a>
    </body></html>"""
    site = _scrape_site()

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)
        assert entries == []
        s = store.get_feed_state("blog")
        assert s is not None and s.consecutive_empty_passes == 1
        await fetch_scrape(site, store, client=client)
        s = store.get_feed_state("blog")
        assert s is not None and s.consecutive_empty_passes == 2


async def test_fetch_scrape_resets_empty_counter_on_match(
    store: MetadataStore,
) -> None:
    """One successful pattern match zeros the counter — single recovery
    pulls the site out of `empty` immediately."""
    empty_html = "<html><body><a href='/about'>about</a></body></html>"
    matching_html = "<html><body><a href='/blog/first'>first</a></body></html>"
    site = _scrape_site()

    async with _make_client(empty_html) as client:
        await fetch_scrape(site, store, client=client)
        await fetch_scrape(site, store, client=client)
    s = store.get_feed_state("blog")
    assert s is not None and s.consecutive_empty_passes == 2

    async with _make_client(matching_html) as client:
        await fetch_scrape(site, store, client=client)
    s = store.get_feed_state("blog")
    assert s is not None and s.consecutive_empty_passes == 0


async def test_fetch_scrape_deduplicates(store: MetadataStore) -> None:
    html = """<html><body>
      <a href="/blog/x">x</a>
      <a href="/blog/x">x again</a>
      <a href="/blog/x?utm_source=nav">x with query</a>
    </body></html>"""
    site = _scrape_site()
    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)
    assert [e.url for e in entries] == ["https://blog.test/blog/x"]


async def test_fetch_scrape_strips_cross_host(store: MetadataStore) -> None:
    html = """<html><body>
      <a href="https://other.test/blog/foo">cross-host</a>
      <a href="/blog/foo">local</a>
    </body></html>"""
    site = _scrape_site()
    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)
    assert [e.url for e in entries] == ["https://blog.test/blog/foo"]


async def test_fetch_scrape_returns_empty_on_http_error(store: MetadataStore) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(500)

    site = _scrape_site()
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_scrape(site, store, client=client)
    assert entries == []
    state = store.get_feed_state("blog")
    assert state is not None
    assert state.consecutive_failures == 1


async def test_fetch_scrape_invalid_pattern_logs_and_returns_empty(
    store: MetadataStore,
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
            entries = await fetch_scrape(site, store, client=client)
    assert entries == []
    assert any("invalid article_url_pattern" in r.message for r in caplog.records)
    state = store.get_feed_state("bad")
    assert state is not None
    assert state.consecutive_failures == 1

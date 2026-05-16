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


def _scrape_site(max_index_entries: int | None = 20) -> SiteConfig:
    """Match what `load_sites` produces for a scrape row: REQ-310's
    20-default is materialized at the registration / loader boundary, so
    tests that pass through neither and construct a `SiteConfig` directly
    should pin the cap explicitly. The kwarg lets a test opt out (e.g.,
    `None` for the unlimited semantic) without going through the full
    constructor."""
    return SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
        max_index_entries=max_index_entries,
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


async def test_fetch_scrape_respects_max_index_entries(store: MetadataStore) -> None:
    """REQ-310: when `max_index_entries` is set, only the first N pattern-
    matching links are emitted. The cap is applied in DOM order so an
    index that puts newest entries first naturally surfaces the most
    recent N — closing the unbounded-backfill window that scrape sites
    otherwise have (no `published_at` → no age filter)."""
    html = """<html><body>
      <a href="/blog/a">a</a>
      <a href="/blog/b">b</a>
      <a href="/blog/c">c</a>
      <a href="/blog/d">d</a>
      <a href="/blog/e">e</a>
    </body></html>"""
    site = SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
        max_index_entries=2,
    )

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)

    assert [e.url for e in entries] == [
        "https://blog.test/blog/a",
        "https://blog.test/blog/b",
    ]


async def test_fetch_scrape_default_cap_mirrors_per_pass_limit(
    store: MetadataStore,
) -> None:
    """REQ-310: default cap is 20, matching `per_pass_limit`. The two caps
    work as a pair so a freshly-registered scrape site is bounded out of
    the box rather than waiting for an operator to remember the cap."""
    site = _scrape_site()
    assert site.max_index_entries == 20

    links = "\n".join(f'<a href="/blog/p{i}">{i}</a>' for i in range(25))
    html = f"<html><body>{links}</body></html>"

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)

    assert len(entries) == 20
    assert entries[0].url == "https://blog.test/blog/p0"
    assert entries[-1].url == "https://blog.test/blog/p19"


async def test_fetch_scrape_explicit_none_disables_cap(store: MetadataStore) -> None:
    """`None` is the in-memory unlimited sentinel — reachable only by
    direct `SiteConfig` construction. `SiteEntryInput._validate_shape`
    coerces operator-supplied `None` to 20 on registration, and the JSON
    PATCH path treats `None` as 'skip' rather than 'set to None', so no
    persistence-facing surface can reach this state on a stored row.
    The test confirms the runtime path still honors `None` for hand-
    built configs."""
    links = "\n".join(f'<a href="/blog/p{i}">{i}</a>' for i in range(30))
    html = f"<html><body>{links}</body></html>"
    site = _scrape_site(max_index_entries=None)

    async with _make_client(html) as client:
        entries = await fetch_scrape(site, store, client=client)

    assert len(entries) == 30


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

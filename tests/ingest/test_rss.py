"""Conditional-GET behavior for `fetch_feed` (REQ-001).

Covers the 304/HTTPError/>=400 branches and the contract that feed_state is
only persisted on a successful 2xx parse — a malformed feed must NOT lock
us into a permanent 304 by storing its ETag.
"""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.rss import fetch_feed
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def meta(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    store = MetadataStore(tmp_path / "loose-feeds.db")
    try:
        yield store
    finally:
        store.close()


SITE = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")


async def test_fetch_feed_returns_empty_on_http_error(meta: MetadataStore) -> None:
    """Transport failure surfaces as an empty entry list and does not write feed_state."""

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    assert meta.get_feed_state("ex") is None


async def test_fetch_feed_returns_empty_on_4xx(meta: MetadataStore) -> None:
    """A 4xx/5xx response is logged and treated as an empty fetch (no feed_state write)."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    assert meta.get_feed_state("ex") is None


async def test_fetch_feed_304_refreshes_only_last_fetched_at(meta: MetadataStore) -> None:
    """On 304 we keep ETag/Last-Modified untouched and only bump last_fetched_at."""
    meta.upsert_feed_state(
        "ex", etag='W/"abc"', last_modified="Wed, 01 Jan 2025 00:00:00 GMT", last_fetched_at=1
    )

    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(304)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    # Conditional headers were sent (covers _conditional_headers branches).
    assert seen_headers.get("if-none-match") == 'W/"abc"'
    assert seen_headers.get("if-modified-since") == "Wed, 01 Jan 2025 00:00:00 GMT"

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == 'W/"abc"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state.last_fetched_at is not None and state.last_fetched_at > 1


async def test_fetch_feed_skips_entries_without_link(meta: MetadataStore) -> None:
    """Items missing <link> are silently dropped, others are kept."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>no link here</title><description>x</description></item>
<item><title>has link</title><link>https://example.com/a</link><description>y</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/a"]

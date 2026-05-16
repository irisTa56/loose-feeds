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
    """Transport failure surfaces empty entries and increments consecutive_failures."""

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 1
    assert state.last_success_at is None


async def test_fetch_feed_returns_empty_on_4xx(meta: MetadataStore) -> None:
    """A 4xx/5xx response is logged and recorded as a fetch failure."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 1
    assert state.last_success_at is None


async def test_fetch_feed_failure_sequence_then_recovery(meta: MetadataStore) -> None:
    """Three failures push consecutive_failures to 3; one success zeros it.

    Guards against happy-path-only test regression: the counter must climb
    monotonically and reset on success.
    """
    fail_handler = httpx.MockTransport(lambda _: httpx.Response(503))
    feed_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
        b"<link>https://example.com/</link><description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<description>y</description></item></channel></rss>"
    )
    ok_handler = httpx.MockTransport(
        lambda _: httpx.Response(200, content=feed_xml, headers={"ETag": "v1"})
    )

    async with httpx.AsyncClient(transport=fail_handler) as client:
        await fetch_feed(SITE, meta, client=client)
        await fetch_feed(SITE, meta, client=client)
        await fetch_feed(SITE, meta, client=client)
    state = meta.get_feed_state("ex")
    assert state is not None and state.consecutive_failures == 3

    async with httpx.AsyncClient(transport=ok_handler) as client:
        await fetch_feed(SITE, meta, client=client)
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 0
    assert state.last_success_at is not None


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


async def test_fetch_feed_200_without_etag_preserves_prior_etag(
    meta: MetadataStore,
) -> None:
    """A 200 response that omits ETag must not clear a previously-stored ETag.

    Pins the COALESCE("None means preserve") contract on the success path;
    a future regression that drops the COALESCE would silently strip the
    conditional-GET headers and cost a full re-fetch every tick.
    """
    meta.upsert_feed_state(
        "ex",
        etag='W/"old"',
        last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
        last_fetched_at=1,
    )
    feed_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
        b"<link>https://example.com/</link><description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<description>y</description></item></channel></rss>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        # Deliberately no ETag / Last-Modified on the response.
        return httpx.Response(200, content=feed_xml)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_feed(SITE, meta, client=client)

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == 'W/"old"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state.last_success_at is not None
    assert state.consecutive_failures == 0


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


async def test_fetch_feed_sorts_by_published_at_desc(meta: MetadataStore) -> None:
    """Entries with parseable dates are returned newest-first; this guards the
    `per_pass_limit` contract for sources whose source order is not reverse
    chronological (e.g. akash.network/blog.xml is sorted by title)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>old</title><link>https://example.com/old</link>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>newest</title><link>https://example.com/new</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
<item><title>middle</title><link>https://example.com/mid</link>
  <pubDate>Mon, 01 Jul 2024 00:00:00 GMT</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/new",
        "https://example.com/mid",
        "https://example.com/old",
    ]


async def test_fetch_feed_equal_published_at_preserves_source_order(
    meta: MetadataStore,
) -> None:
    """When multiple entries share the exact same `pubDate` (e.g. a bulk
    import stamped at midnight UTC), the stable sort keeps their source
    order — otherwise `per_pass_limit` consumption becomes non-deterministic
    across passes."""
    same_date = "Wed, 01 Jan 2025 00:00:00 GMT"
    feed_xml = f"""<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>first</title><link>https://example.com/a</link>
  <pubDate>{same_date}</pubDate></item>
<item><title>second</title><link>https://example.com/b</link>
  <pubDate>{same_date}</pubDate></item>
<item><title>third</title><link>https://example.com/c</link>
  <pubDate>{same_date}</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]


async def test_fetch_feed_undated_entries_keep_source_order_at_tail(
    meta: MetadataStore,
) -> None:
    """Mixed: dated entries come first sorted desc, undated entries keep
    their original source order at the tail (stable sort)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>no-date-first</title><link>https://example.com/u1</link></item>
<item><title>dated-old</title><link>https://example.com/d1</link>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>no-date-second</title><link>https://example.com/u2</link></item>
<item><title>dated-new</title><link>https://example.com/d2</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/d2",
        "https://example.com/d1",
        "https://example.com/u1",
        "https://example.com/u2",
    ]

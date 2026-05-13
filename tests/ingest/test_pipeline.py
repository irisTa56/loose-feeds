from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.pipeline import article_id_for, run_ingest
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

RSS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example Feed</title>
    <link>https://example.com/</link>
    <description>test</description>
    {items}
  </channel>
</rss>
"""

ITEM_TEMPLATE = """
<item>
  <title>{title}</title>
  <link>{link}</link>
  <description>{summary}</description>
</item>
"""

HTML_BODY = """<!doctype html><html><head><title>{t}</title></head>
<body><article><h1>{t}</h1><p>{body}</p></article></body></html>"""


def _build_rss(items: list[tuple[str, str, str]]) -> str:
    rendered = "".join(ITEM_TEMPLATE.format(title=t, link=link, summary=s) for t, link, s in items)
    return RSS_TEMPLATE.format(items=rendered)


def _make_transport(
    feed_xml: str,
    pages: dict[str, str],
    *,
    feed_headers: dict[str, str] | None = None,
) -> httpx.MockTransport:
    headers = {"Content-Type": "application/rss+xml", "ETag": "v1"}
    if feed_headers:
        headers.update(feed_headers)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers=headers)
        if url in pages:
            return httpx.Response(200, text=pages[url], headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[tuple[MetadataStore, LanceVectorStore]]:
    meta = MetadataStore(tmp_path / "meta.db")
    vec = LanceVectorStore(tmp_path / "lance", dim=FakeEmbedder.dim)
    try:
        yield meta, vec
    finally:
        meta.close()
        vec.close()


async def test_ingest_dedupe_and_persist(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    items = [
        ("Post A", "https://example.com/a", "summary A"),
        ("Post B", "https://example.com/b?utm_source=feed", "summary B"),
        # duplicate of A under tracking-param canonicalization
        ("Post A again", "https://example.com/a?utm_campaign=x", "dup"),
    ]
    feed_xml = _build_rss(items)
    pages = {
        "https://example.com/a": HTML_BODY.format(t="Post A", body="hello world body of A"),
        "https://example.com/b?utm_source=feed": HTML_BODY.format(
            t="Post B", body="body of B with content"
        ),
        "https://example.com/a?utm_campaign=x": HTML_BODY.format(t="Post A", body="dup"),
    }
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.fetched_entries == 3
    assert report.new_articles == 2
    assert report.skipped_duplicates == 1
    assert report.failed == 0

    pending = meta.list_by_status("pending")
    assert len(pending) == 2
    canon_urls = {a.canonical_url for a in pending}
    assert canon_urls == {"https://example.com/a", "https://example.com/b"}

    for art in pending:
        assert art.id == article_id_for(art.canonical_url)
        body = vec.get_content(art.id)
        assert body is not None and body.strip() != ""

    assert len(vec) == 2

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == "v1"


async def test_ingest_rerun_is_noop(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    feed_xml = _build_rss([("Post A", "https://example.com/a", "summary A")])
    pages = {"https://example.com/a": HTML_BODY.format(t="Post A", body="body")}
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    for _ in range(2):
        async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
            await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert len(meta.list_by_status("pending")) == 1
    assert len(vec) == 1


async def test_ingest_falls_back_when_extraction_fails(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    feed_xml = _build_rss([("Only Title", "https://example.com/x", "feed summary text")])

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(500)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.new_articles == 1
    pending = meta.list_by_status("pending")
    assert len(pending) == 1
    assert pending[0].title == "Only Title"
    assert pending[0].summary == "feed summary text"


async def test_ingest_skips_when_no_embeddable_text(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """Entry with no body, no title, and no summary is dropped (#5).

    Embedding the canonical URL alone would pollute the vector store.
    """
    meta, vec = stores
    feed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>F</title><link>https://example.com/</link>
<description>x</description>
<item><link>https://example.com/empty</link></item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(500)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.new_articles == 0
    assert report.failed == 1
    assert meta.list_by_status("pending") == []
    assert len(vec) == 0


async def test_ingest_does_not_advance_etag_on_parse_failure(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """Malformed feed must not persist ETag/Last-Modified (#8).

    Otherwise the next conditional GET would receive 304 and the broken
    state would be locked in forever.
    """
    meta, vec = stores

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<<not valid xml>>",
            headers={"ETag": "broken", "Content-Type": "application/rss+xml"},
        )

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert meta.get_feed_state("ex") is None


async def test_ingest_routes_scrape_site(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-306: scrape-kind sites flow through `fetch_scrape` and produce
    rows with `published_at = NULL` and `fetched_at = now`."""
    import time as _time

    meta, vec = stores
    index_html = """<html><body>
      <a href="/blog/alpha">A</a>
      <a href="/blog/beta">B</a>
    </body></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://blog.test/index":
            return httpx.Response(200, text=index_html, headers={"Content-Type": "text/html"})
        if "/blog/" in url:
            return httpx.Response(
                200,
                text=HTML_BODY.format(t="Post", body="body of " + url),
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404)

    site = SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
        per_pass_limit=None,
    )
    before = int(_time.time())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    after = int(_time.time())

    assert report.fetched_entries == 2
    assert report.new_articles == 2
    rows = meta.list_by_status("pending")
    assert {a.canonical_url for a in rows} == {
        "https://blog.test/blog/alpha",
        "https://blog.test/blog/beta",
    }
    for a in rows:
        assert a.published_at is None
        assert before <= (a.fetched_at or -1) <= after


async def test_ingest_per_pass_limit_rate_limits_backfill(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-305: `per_pass_limit` caps NEW entries per pass; dedupe outcomes
    do not consume the budget, so a backlog drains across multiple passes
    without re-counting what we already have.

    Scenario: 30 entries on the feed, `per_pass_limit=20`. Pass 1 persists
    20 (cap hit). Pass 2 persists the remaining 10 (cap not hit — 10 < 20).
    Pass 3 persists 0 (everything dedupes).
    """
    meta, vec = stores
    items = [(f"Post {i}", f"https://example.com/p{i}", f"summary {i}") for i in range(30)]
    feed_xml = _build_rss(items)
    pages = {
        f"https://example.com/p{i}": HTML_BODY.format(t=f"P{i}", body=f"body {i}")
        for i in range(30)
    }
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=20,
    )

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report1 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report1.new_articles == 20
    assert len(meta.list_by_status("pending")) == 20

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report2 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    # The remaining 10 are below the cap, so pass 2 ingests all of them in
    # one go. The 20 already-ingested entries dedupe and DO NOT count
    # against `per_pass_limit` — this is the property that distinguishes
    # the new semantic from a naive "cap total work per pass."
    assert report2.new_articles == 10
    assert report2.skipped_duplicates == 20
    assert len(meta.list_by_status("pending")) == 30

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report3 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report3.new_articles == 0
    assert report3.skipped_duplicates == 30


async def test_ingest_per_pass_limit_disabled_with_none(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """`per_pass_limit=None` (in-memory unlimited; not reachable from API)
    consumes the full backlog in a single pass."""
    meta, vec = stores
    items = [(f"Post {i}", f"https://example.com/p{i}", f"summary {i}") for i in range(30)]
    feed_xml = _build_rss(items)
    pages = {
        f"https://example.com/p{i}": HTML_BODY.format(t=f"P{i}", body=f"body {i}")
        for i in range(30)
    }
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=None,
    )
    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report.new_articles == 30


async def test_published_at_uses_utc(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """`pubDate` must be parsed as UTC, not local time (#12).

    Since REQ-309 decoupled `fetched_at` from `published_at`, the UTC
    correctness now lives on `published_at`; `fetched_at` is the ingest
    clock.
    """
    import time as _time

    meta, vec = stores
    feed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>F</title><link>https://example.com/</link>
<description>x</description>
<item>
  <title>Dated</title>
  <link>https://example.com/dated</link>
  <description>body</description>
  <pubDate>Thu, 01 Jan 1970 00:00:00 GMT</pubDate>
</item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(
            200,
            text=HTML_BODY.format(t="Dated", body="body"),
            headers={"Content-Type": "text/html"},
        )

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    before = int(_time.time())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    after = int(_time.time())

    pending = meta.list_by_status("pending")
    assert len(pending) == 1
    assert pending[0].published_at == 0
    assert before <= (pending[0].fetched_at or -1) <= after

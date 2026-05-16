"""Load-bearing test for the REQ-009 logical-delete framing (TASK-010b).

If this test ever fails, the entire `/pending` delete UI is a zombie
generator — an operator's delete would silently come back on the next
ingest pass. The test exercises the full pipeline both before and after
the delete to confirm:

1. The first ingest pass admits the article (NEW outcome).
2. After `delete_pending_article`, the article is gone from both stores
   and the canonical URL is in `excluded_urls`.
3. A second ingest pass with the same feed body short-circuits as
   EXCLUDED (not NEW, not DUPLICATE) and does not re-create the row.
"""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.components import Components
from loose_feeds.domain.delete import delete_pending_article
from loose_feeds.ingest.pipeline import run_ingest
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

RSS = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Z</title>
    <link>https://example.com/</link>
    <description>t</description>
    <item>
      <title>Post</title>
      <link>https://example.com/p</link>
      <description>summary</description>
    </item>
  </channel>
</rss>
"""

HTML = (
    "<!doctype html><html><body><article><h1>Post</h1>"
    "<p>real article body content here</p></article></body></html>"
)


def _make_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(
                200,
                content=RSS.encode("utf-8"),
                headers={"Content-Type": "application/rss+xml", "ETag": "v1"},
            )
        if url == "https://example.com/p":
            return httpx.Response(200, text=HTML, headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[tuple[MetadataStore, LanceVectorStore]]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        yield meta, vec
    finally:
        meta.close()
        vec.close()


async def test_deleted_pending_does_not_resurrect_on_next_ingest(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    embedder = FakeEmbedder()

    async with httpx.AsyncClient(transport=_make_transport()) as client:
        first = await run_ingest(meta, vec, embedder, [site], http_client=client)

    assert first.new_articles == 1
    pending = meta.list_by_status("pending")
    assert len(pending) == 1
    article = pending[0]
    assert article.canonical_url == "https://example.com/p"
    assert vec.get_content(article.id) is not None

    components = Components(
        meta=meta,
        vector=vec,
        embedder=embedder,
        http_client=httpx.AsyncClient(),
    )
    try:
        delete_pending_article(components, article.id)
    finally:
        await components.http_client.aclose()

    assert meta.list_by_status("pending") == []
    assert vec.get_content(article.id) is None
    assert meta.is_excluded("https://example.com/p") is True

    async with httpx.AsyncClient(transport=_make_transport()) as client:
        second = await run_ingest(meta, vec, embedder, [site], http_client=client)

    assert second.new_articles == 0
    assert second.skipped_duplicates == 0
    assert second.skipped_excluded == 1
    assert meta.list_by_status("pending") == []
    assert vec.get_content(article.id) is None

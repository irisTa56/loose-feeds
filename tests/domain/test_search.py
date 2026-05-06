import time
from collections.abc import AsyncIterator

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.search import search_articles
from loose_feeds.ingest.pipeline import article_id_for


@pytest.fixture
async def components(
    tmp_metadata_store, tmp_vector_store, fake_embedder
) -> AsyncIterator[Components]:
    # Async fixture so we can `aclose()` the httpx client deterministically;
    # `filterwarnings = ["error::ResourceWarning"]` in pyproject.toml turns any
    # leak into a test failure, so dropping the reference is not safe even if
    # the client never opens a connection.
    http_client = httpx.AsyncClient()
    try:
        yield Components(
            meta=tmp_metadata_store,
            vector=tmp_vector_store,
            embedder=fake_embedder,
            http_client=http_client,
        )
    finally:
        await http_client.aclose()


def _ingest(components: Components, url: str, status: str, text: str) -> str:
    aid = article_id_for(url)
    [vec] = components.embedder.embed([text])
    components.meta.insert_article(
        id=aid,
        canonical_url=url,
        status=status,
        title=text[:20],
        content=text,
        fetched_at=int(time.time()),
    )
    components.vector.upsert(aid, vec, int(time.time()))
    return aid


async def test_search_filters_by_status(components: Components) -> None:
    _ingest(components, "https://example.com/a", "pending", "alpha bravo charlie")
    _ingest(components, "https://example.com/b", "recommended", "alpha bravo charlie delta")
    _ingest(components, "https://example.com/c", "stocked", "totally unrelated text")

    all_hits = search_articles("alpha bravo", components, k=10)
    assert {h.status for h in all_hits} >= {"pending", "recommended", "stocked"}

    only_pending = search_articles("alpha bravo", components, status_filter="pending", k=10)
    assert len(only_pending) == 1
    assert only_pending[0].status == "pending"


async def test_search_returns_empty_for_zero_k(components: Components) -> None:
    assert search_articles("anything", components, k=0) == []

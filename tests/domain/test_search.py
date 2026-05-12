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
        fetched_at=int(time.time()),
    )
    components.vector.upsert(aid, vec, int(time.time()), content=text)
    return aid


async def test_search_filters_by_status(components: Components) -> None:
    _ingest(components, "https://example.com/a", "pending", "alpha bravo charlie")
    _ingest(components, "https://example.com/b", "recommended", "alpha bravo charlie delta")
    _ingest(components, "https://example.com/c", "interested", "totally unrelated text")

    all_hits = search_articles("alpha bravo", components, k=10)
    assert {h.status for h in all_hits} >= {"pending", "recommended", "interested"}

    only_pending = search_articles("alpha bravo", components, status_filter="pending", k=10)
    assert len(only_pending) == 1
    assert only_pending[0].status == "pending"


async def test_search_returns_empty_for_zero_k(components: Components) -> None:
    assert search_articles("anything", components, k=0) == []


async def test_search_skips_orphan_vector(components: Components) -> None:
    """Vector hit pointing at a SQLite row that no longer exists is dropped.

    The vector store and SQLite store can drift if a previous ingest crashed
    between the two writes (RISK-007). Search must ignore such orphans rather
    than raising or surfacing an empty/None article.
    """
    # Real article that should win.
    _ingest(components, "https://example.com/real", "pending", "alpha bravo charlie")

    # Orphan vector: write to Lance but NOT to SQLite.
    orphan_id = "0" * 32
    [vec] = components.embedder.embed(["alpha bravo charlie delta"])
    components.vector.upsert(orphan_id, vec, int(time.time()), content=None)

    hits = search_articles("alpha bravo", components, k=10)
    assert orphan_id not in {h.id for h in hits}
    # The real article still comes through.
    assert any(h.canonical_url == "https://example.com/real" for h in hits)


async def test_search_truncates_at_k(components: Components) -> None:
    """The early-break-at-k branch fires when more candidates exist than k.

    `k * 4` candidates are pulled from Lance; when all match the status
    filter, the `len(hits) >= k` break must trigger.
    """
    for i in range(6):
        _ingest(
            components,
            f"https://example.com/m{i}",
            "pending",
            f"alpha bravo charlie {i}",
        )
    hits = search_articles("alpha bravo", components, k=2)
    assert len(hits) == 2

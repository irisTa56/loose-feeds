"""Pipeline error/race-handling branches.

These cover defensive paths that the happy-path tests in `test_pipeline.py`
do not touch:

- IntegrityError on insert -> classified as DUPLICATE (concurrent ingest).
- Other sqlite errors -> classified as FAILED (so disk-full / NOT NULL
  violations don't masquerade as duplicates — see comment in pipeline.py).
- Vector upsert failure after a successful SQLite insert -> FAILED.
- Embed failure -> FAILED.

The fakes are duck-typed (no MetadataStore inheritance) so they don't carry
along the real store's __init__ side effects (sqlite connection, schema
migration). The pipeline only touches a small surface of the store; pinning
that surface in the fake makes the test fail loudly if the surface grows.
"""

import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.pipeline import run_ingest
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import Article, MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

FEED_XML = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>P</title><link>https://example.com/p</link><description>body text</description></item>
</channel></rss>"""

PAGE_HTML = (
    "<!doctype html><html><body><article><h1>P</h1>"
    "<p>real article body content for trafilatura</p></article></body></html>"
)

SITE = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")


def _transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=FEED_XML.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(200, text=PAGE_HTML, headers={"Content-Type": "text/html"})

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


class _MetaFake:
    """Duck-typed MetadataStore for ingest tests.

    Implements only the surface the pipeline touches; `insert_article` is
    parameterized with the exception to raise, so one fake covers both the
    IntegrityError and OperationalError cases.
    """

    def __init__(self, insert_error: Exception) -> None:
        self._insert_error = insert_error

    def get_feed_state(self, _site_id: str) -> None:
        return None

    def upsert_feed_state(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_fetch_success(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_fetch_failure(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def record_new_article(self, *_args: Any, **_kwargs: Any) -> None:
        return None

    def get_by_canonical_url(self, _canonical_url: str) -> Article | None:
        return None

    def insert_article(self, **_kwargs: Any) -> None:
        raise self._insert_error

    def list_by_status(self, *_args: Any, **_kwargs: Any) -> list[Article]:
        return []

    def get_failure(self, _canonical_url: str) -> tuple[int, int, str] | None:
        return None

    def record_failure(self, _canonical_url: str, _error_kind: str) -> None:
        return None

    def clear_failure(self, _canonical_url: str) -> None:
        return None

    def is_excluded(self, _canonical_url: str) -> bool:
        return False


class _RaisingEmbedder:
    dim = FakeEmbedder.dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        raise RuntimeError("embedder offline")

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(texts)


class _RaisingVectorStore:
    """LanceVectorStore-shaped fake whose upsert always fails.

    The MCP read (`get_content`) and startup orphan check
    (`list_ids_with_content`) paths are not exercised by the ingest tests
    that use this fake; route through this fake from those surfaces and
    you will get a `NotImplementedError` rather than silent wrong-shape
    behavior.
    """

    dim = FakeEmbedder.dim

    def upsert(self, *_args: object, **_kwargs: object) -> None:
        raise RuntimeError("lance offline")

    def search(self, *_args: object, **_kwargs: object) -> list[tuple[str, float]]:
        return []

    def get_content(self, _id: str) -> str | None:
        raise NotImplementedError("ingest-only fake")

    def list_ids_with_content(self, _ids: object) -> set[str]:
        raise NotImplementedError("ingest-only fake")

    def delete(self, _id: str) -> None:
        pass

    def close(self) -> None:
        pass


async def test_integrity_error_classifies_as_duplicate(tmp_path: Path) -> None:
    meta = _MetaFake(sqlite3.IntegrityError("UNIQUE constraint failed: articles.canonical_url"))
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        async with httpx.AsyncClient(transport=_transport()) as client:
            report = await run_ingest(meta, vec, FakeEmbedder(), [SITE], http_client=client)
    finally:
        vec.close()

    assert report.fetched_entries == 1
    assert report.skipped_duplicates == 1
    assert report.new_articles == 0
    assert report.failed == 0


async def test_other_sqlite_error_classifies_as_failed(tmp_path: Path) -> None:
    """Non-UNIQUE sqlite errors must NOT silently masquerade as duplicates."""
    meta = _MetaFake(sqlite3.OperationalError("disk I/O error"))
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        async with httpx.AsyncClient(transport=_transport()) as client:
            report = await run_ingest(meta, vec, FakeEmbedder(), [SITE], http_client=client)
    finally:
        vec.close()

    assert report.failed == 1
    assert report.skipped_duplicates == 0
    assert report.new_articles == 0


async def test_embedder_failure_classifies_as_failed(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    async with httpx.AsyncClient(transport=_transport()) as client:
        report = await run_ingest(meta, vec, _RaisingEmbedder(), [SITE], http_client=client)

    assert report.failed == 1
    assert report.new_articles == 0
    assert meta.list_by_status("pending") == []


async def test_vector_upsert_failure_classifies_as_failed(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """When SQLite insert succeeds but Lance upsert raises, the entry is `failed`.

    The SQLite row remains as a side effect (Phase 1 accepts this; reconciliation
    is REQ-009 / RISK-007). What we pin here is the *report* classification —
    a vector-side failure must not be reported as success.
    """
    meta, _ = stores
    async with httpx.AsyncClient(transport=_transport()) as client:
        report = await run_ingest(
            meta, _RaisingVectorStore(), FakeEmbedder(), [SITE], http_client=client
        )

    assert report.failed == 1
    assert report.new_articles == 0


async def test_run_ingest_creates_default_http_client_when_omitted(tmp_path: Path) -> None:
    """`http_client=None` path: run_ingest must build and close its own client.

    No site is configured here so we exercise only the client lifecycle —
    `fetch_feed` is never called and ResourceWarning-as-error from
    pyproject.toml ensures the client is actually closed.
    """
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        report = await run_ingest(meta, vec, FakeEmbedder(), [])
    finally:
        meta.close()
        vec.close()

    assert report.fetched_entries == 0

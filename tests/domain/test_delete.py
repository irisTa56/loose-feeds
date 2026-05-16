"""Domain-layer tests for `delete_pending_article` (TASK-010).

The store-level happy / error branches are covered by
`tests/store/test_sqlite_delete_pending.py`; this module focuses on the
two-store contract: SQLite-then-LanceDB ordering, the `OrphanVectorError`
path, and the assertion that `vector.delete` is not called when the SQLite
transaction raises.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.delete import (
    DELETED_FROM_PENDING_REASON,
    ArticleNotFoundError,
    OrphanVectorError,
    WrongStatusForDeleteError,
    delete_pending_article,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
async def components(tmp_path: Path) -> AsyncIterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    try:
        yield Components(
            meta=meta,
            vector=vec,
            embedder=FakeEmbedder(),
            http_client=http_client,
        )
    finally:
        await http_client.aclose()
        meta.close()
        vec.close()


def _seed_pending(components: Components, *, aid: str, url: str, content: str) -> None:
    components.meta.insert_article(id=aid, canonical_url=url, status="pending", fetched_at=1000)
    components.vector.upsert(aid, components.embedder.embed([content])[0], 1000, content)


def test_delete_pending_clears_both_stores_and_excludes(components: Components) -> None:
    aid = "a" * 32
    url = "https://x.test/a"
    _seed_pending(components, aid=aid, url=url, content="body")

    delete_pending_article(components, aid)

    assert components.meta.get_article(aid) is None
    assert components.vector.get_content(aid) is None
    assert components.meta.is_excluded(url) is True
    excl = components.meta.list_exclusions()
    assert len(excl) == 1
    assert excl[0].reason == DELETED_FROM_PENDING_REASON


def test_delete_pending_missing_id_does_not_touch_vector(components: Components) -> None:
    other_id = "b" * 32
    _seed_pending(components, aid=other_id, url="https://x.test/b", content="body")

    calls: list[str] = []
    real_delete = components.vector.delete

    def spy(article_id: str) -> None:
        calls.append(article_id)
        real_delete(article_id)

    components.vector.delete = spy  # type: ignore[assignment]

    with pytest.raises(ArticleNotFoundError):
        delete_pending_article(components, "c" * 32)

    assert calls == []
    assert components.vector.get_content(other_id) == "body"
    assert components.meta.list_exclusions() == []


def test_delete_pending_wrong_status_does_not_touch_vector(components: Components) -> None:
    aid = "d" * 32
    url = "https://x.test/d"
    _seed_pending(components, aid=aid, url=url, content="body")
    components.meta.transition_status(aid, "pending", "recommended", "recommender")

    calls: list[str] = []
    real_delete = components.vector.delete

    def spy(article_id: str) -> None:
        calls.append(article_id)
        real_delete(article_id)

    components.vector.delete = spy  # type: ignore[assignment]

    with pytest.raises(WrongStatusForDeleteError):
        delete_pending_article(components, aid)

    assert calls == []
    assert components.vector.get_content(aid) == "body"
    assert components.meta.is_excluded(url) is False


def test_delete_pending_orphan_vector_path(
    components: Components, caplog: pytest.LogCaptureFixture
) -> None:
    """RISK-002 / NFR-002: if `vector.delete` raises after the SQLite
    transaction committed, the route still gets a deterministic signal
    (`OrphanVectorError`), the SQLite delete is final (no double-write
    rollback), and the operator gets a WARNING log carrying the article id.
    """
    aid = "e" * 32
    url = "https://x.test/e"
    _seed_pending(components, aid=aid, url=url, content="body")

    def raising_delete(article_id: str) -> None:
        raise RuntimeError("lance is sad")

    components.vector.delete = raising_delete  # type: ignore[assignment]

    with (
        caplog.at_level("WARNING", logger="loose_feeds.domain.delete"),
        pytest.raises(OrphanVectorError) as exc_info,
    ):
        delete_pending_article(components, aid)

    assert exc_info.value.article_id == aid
    assert components.meta.get_article(aid) is None
    assert components.meta.is_excluded(url) is True
    assert any(aid in record.message for record in caplog.records)

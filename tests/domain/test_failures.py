"""Domain-layer tests for the operator-facing failure lifecycle helpers
(TASK-429 h, REQ-410). The cross-table invariant — `exclude_url` must clear
any colocated `failed_entries` row — is enforced here rather than in the
store, so this is the right place to pin it.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.failures import (
    exclude_url,
    list_exclusion_records,
    list_failure_records,
    retry_failure,
    unexclude_url,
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


def test_exclude_url_clears_pre_existing_failure(components: Components) -> None:
    """TASK-429 (h): excluding a URL that already has a `failed_entries`
    row drops the failure row — the two tables must not both reference the
    same canonical URL."""
    url = "https://example.com/x"
    components.meta.record_failure(url, "extract")
    assert components.meta.get_failure(url) is not None

    exclude_url(url, "permanent failure", components)
    assert components.meta.is_excluded(url) is True
    assert components.meta.get_failure(url) is None


def test_retry_failure_clears_row(components: Components) -> None:
    url = "https://example.com/x"
    components.meta.record_failure(url, "embed")
    retry_failure(url, components)
    assert components.meta.get_failure(url) is None


def test_unexclude_lifts_exclusion(components: Components) -> None:
    url = "https://example.com/x"
    components.meta.add_exclusion(url, "r")
    unexclude_url(url, components)
    assert components.meta.is_excluded(url) is False


def test_listings_return_dataclass_records(components: Components) -> None:
    """Boundary surfaces (API / UI) read these — pin the record shape."""
    components.meta.record_failure("https://example.com/a", "extract")
    components.meta.add_exclusion("https://example.com/b", "r")
    failures = list_failure_records(components)
    exclusions = list_exclusion_records(components)
    assert len(failures) == 1 and failures[0].canonical_url == "https://example.com/a"
    assert len(exclusions) == 1 and exclusions[0].canonical_url == "https://example.com/b"

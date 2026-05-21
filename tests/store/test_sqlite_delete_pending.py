"""Tests for `MetadataStore.delete_pending_article` (TASK-009).

Covers the SQL primitive's contract: pending happy path, missing id,
wrong-status branches, plus the cross-table invariants (excluded_urls
upsert, failed_entries cleanup, articles_audit DELETE trigger). The
"no exclusion on status-mismatch raise" cases pin the atomicity of the
single transaction — if the exclusion insert were not in the same
transaction as the SELECT status check, a `status='recommended'` URL
would silently get excluded.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import (
    ArticleNotFoundError,
    MetadataStore,
    WrongStatusForDeleteError,
)
from tests.conftest import FakeEmbedder


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    s = MetadataStore(tmp_path / "loose-feeds.db")
    try:
        yield s
    finally:
        s.close()


def _audit_ops(store: MetadataStore, article_id: str) -> list[str]:
    rows = store.conn.execute(
        "SELECT op FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (article_id,),
    ).fetchall()
    return [r["op"] for r in rows]


def test_delete_pending_removes_row_and_records_exclusion(store: MetadataStore) -> None:
    aid = "a" * 32
    store.insert_article(id=aid, canonical_url="https://x.test/a", status="pending")
    # INSERT trigger fired once.
    assert _audit_ops(store, aid) == ["INSERT"]

    store.delete_pending_article(aid, "reason-x")

    assert store.get_article(aid) is None
    # DELETE trigger appended an audit row capturing the removed state.
    assert _audit_ops(store, aid) == ["INSERT", "DELETE"]
    assert store.is_excluded("https://x.test/a") is True
    exclusions = store.list_exclusions()
    assert len(exclusions) == 1
    assert exclusions[0].canonical_url == "https://x.test/a"
    assert exclusions[0].reason == "reason-x"


def test_delete_pending_clears_colocated_failed_entries(store: MetadataStore) -> None:
    aid = "b" * 32
    canon = "https://x.test/b"
    store.insert_article(id=aid, canonical_url=canon, status="pending")
    store.record_failure(canon, "extract")
    assert store.get_failure(canon) is not None

    store.delete_pending_article(aid, "r")

    assert store.get_failure(canon) is None
    assert store.is_excluded(canon) is True


def test_delete_pending_missing_id_raises_and_creates_no_exclusion(store: MetadataStore) -> None:
    with pytest.raises(ArticleNotFoundError):
        store.delete_pending_article("c" * 32, "r")

    assert store.list_exclusions() == []


def test_delete_pending_wrong_status_raises_and_rolls_back(store: MetadataStore) -> None:
    """Atomicity: a `status='recommended'` row must NOT get its URL excluded
    just because the operator tried to delete it.
    """
    aid = "d" * 32
    canon = "https://x.test/d"
    store.insert_article(id=aid, canonical_url=canon, status="pending")
    store.transition_status(aid, "pending", "recommended", summary="s")
    # INSERT + UPDATE for the transition.
    assert _audit_ops(store, aid) == ["INSERT", "UPDATE"]

    with pytest.raises(WrongStatusForDeleteError) as exc_info:
        store.delete_pending_article(aid, "r")

    assert exc_info.value.article_id == aid
    assert exc_info.value.actual_status == "recommended"
    got = store.get_article(aid)
    assert got is not None
    assert got.status == "recommended"
    # No DELETE audit row recorded — the SELECT-status guard raised first.
    assert _audit_ops(store, aid) == ["INSERT", "UPDATE"]
    assert store.is_excluded(canon) is False
    assert store.list_exclusions() == []


def test_delete_pending_interested_status_raises_and_rolls_back(store: MetadataStore) -> None:
    aid = "e" * 32
    canon = "https://x.test/e"
    store.insert_article(id=aid, canonical_url=canon, status="pending")
    store.transition_status(aid, "pending", "recommended")
    store.transition_status(aid, "recommended", "interested")
    ops_before = _audit_ops(store, aid)
    assert ops_before == ["INSERT", "UPDATE", "UPDATE"]

    with pytest.raises(WrongStatusForDeleteError):
        store.delete_pending_article(aid, "r")

    got = store.get_article(aid)
    assert got is not None
    assert got.status == "interested"
    assert _audit_ops(store, aid) == ops_before
    assert store.is_excluded(canon) is False

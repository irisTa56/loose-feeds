"""Tests for the v7 interpretation columns and `set_interpretation` store method.

Covers REQ-010..REQ-018 (interpretation fields, atomic setter, three-state
encoding, status guard, overwrite semantics) and TASK-601/602/603/606b.
"""

from __future__ import annotations

import time

import pytest

from loose_feeds.store.sqlite import (
    ArticleNotFoundError,
    IllegalInterpretationStatusError,
    MetadataStore,
)


def _insert_pending(store: MetadataStore, aid: str, url: str = "https://t/a") -> None:
    store.insert_article(id=aid, canonical_url=url, status="pending", title="t")


def test_v7_adds_four_nullable_columns_and_existing_rows_default_unjudged(
    tmp_metadata_store: MetadataStore,
) -> None:
    """TASK-601 + REQ-014: pre-judge default is `interpreted_at IS NULL`."""
    cols = {
        row[1]: row
        for row in tmp_metadata_store.conn.execute("PRAGMA table_info(articles)").fetchall()
    }
    assert "interpretation_summary" in cols
    assert "quality" in cols
    assert "shelf_life_days" in cols
    assert "interpreted_at" in cols
    # Nullable (notnull == 0).
    for name in ("interpretation_summary", "quality", "shelf_life_days", "interpreted_at"):
        assert cols[name][3] == 0
    _insert_pending(tmp_metadata_store, "a" * 32)
    article = tmp_metadata_store.get_article("a" * 32)
    assert article is not None
    assert article.interpreted_at is None
    assert article.shelf_life_days is None
    assert article.quality is None
    assert article.interpretation_summary is None


def test_set_interpretation_happy_path_writes_all_four_columns(
    tmp_metadata_store: MetadataStore,
) -> None:
    """REQ-015 atomic write of the four columns."""
    aid = "a" * 32
    _insert_pending(tmp_metadata_store, aid)
    was_rejudgement = tmp_metadata_store.set_interpretation(
        aid,
        interpretation_summary="hi",
        quality="concrete",
        shelf_life_days=7,
        interpreted_at=1000,
    )
    assert was_rejudgement is False
    article = tmp_metadata_store.get_article(aid)
    assert article is not None
    assert article.interpretation_summary == "hi"
    assert article.quality == "concrete"
    assert article.shelf_life_days == 7
    assert article.interpreted_at == 1000


def test_set_interpretation_overwrite_returns_was_rejudgement(
    tmp_metadata_store: MetadataStore,
) -> None:
    """REQ-018: second call returns `was_rejudgement=True`."""
    aid = "a" * 32
    _insert_pending(tmp_metadata_store, aid)
    tmp_metadata_store.set_interpretation(
        aid,
        interpretation_summary="hi",
        quality="concrete",
        shelf_life_days=7,
        interpreted_at=1000,
    )
    was_rejudgement = tmp_metadata_store.set_interpretation(
        aid,
        interpretation_summary="bye",
        quality="systematic",
        shelf_life_days=None,
        interpreted_at=2000,
    )
    assert was_rejudgement is True
    article = tmp_metadata_store.get_article(aid)
    assert article is not None
    assert article.interpretation_summary == "bye"
    assert article.quality == "systematic"
    assert article.shelf_life_days is None
    assert article.interpreted_at == 2000


def test_set_interpretation_status_guard_raises(tmp_metadata_store: MetadataStore) -> None:
    """REQ-016: non-pending rows refuse."""
    aid = "a" * 32
    tmp_metadata_store.insert_article(id=aid, canonical_url="https://t/a", status="recommended")
    with pytest.raises(IllegalInterpretationStatusError):
        tmp_metadata_store.set_interpretation(
            aid,
            interpretation_summary="hi",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=1000,
        )


def test_set_interpretation_missing_id_raises(tmp_metadata_store: MetadataStore) -> None:
    with pytest.raises(ArticleNotFoundError):
        tmp_metadata_store.set_interpretation(
            "z" * 32,
            interpretation_summary="hi",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=1000,
        )


def test_list_expiry_candidates_matches_only_judged_finite_past_deadline(
    tmp_metadata_store: MetadataStore,
) -> None:
    """REQ-104: predicate covers all four conjuncts."""
    now = int(time.time())
    # 0: judged-finite, past deadline -> match.
    aid0 = "0" * 32
    _insert_pending(tmp_metadata_store, aid0, "https://t/0")
    tmp_metadata_store.set_interpretation(
        aid0,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=0,
        interpreted_at=now - 100,
    )
    # 1: unjudged -> no match.
    aid1 = "1" * 32
    _insert_pending(tmp_metadata_store, aid1, "https://t/1")
    # 2: judged-evergreen -> no match.
    aid2 = "2" * 32
    _insert_pending(tmp_metadata_store, aid2, "https://t/2")
    tmp_metadata_store.set_interpretation(
        aid2,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=now - 100,
    )
    # 3: judged-finite within window -> no match.
    aid3 = "3" * 32
    _insert_pending(tmp_metadata_store, aid3, "https://t/3")
    tmp_metadata_store.set_interpretation(
        aid3,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=365,
        interpreted_at=now,
    )
    candidates = tmp_metadata_store.list_expiry_candidates(now)
    assert {a.id for a in candidates} == {aid0}


def test_list_pending_unjudged_and_judged_partition_pending(
    tmp_metadata_store: MetadataStore,
) -> None:
    aid_u = "0" * 32
    aid_j = "1" * 32
    _insert_pending(tmp_metadata_store, aid_u, "https://t/u")
    _insert_pending(tmp_metadata_store, aid_j, "https://t/j")
    tmp_metadata_store.set_interpretation(
        aid_j,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=1000,
    )
    assert {a.id for a in tmp_metadata_store.list_pending_unjudged()} == {aid_u}
    assert {a.id for a in tmp_metadata_store.list_pending_judged()} == {aid_j}

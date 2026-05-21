"""Sequential-interleaving tests for `delete_pending_article` vs. state transition (TASK-013, RISK-001).

The realistic race is the operator clicking delete while the recommender's
APScheduler thread is mid-transition for the same article. `MetadataStore`
shares one sqlite3 connection across threads (`check_same_thread=False`),
and SQLite serializes writes on that connection — so an actual concurrent
race resolves to one of the two orderings tested below, with the loser
observing the winner's post-state. We exercise the two orderings
sequentially on a single connection, which is structurally equivalent to
the post-serialization outcome of either real interleaving.

Both orderings must leave the row in a coherent state — never a
half-deleted row, never an excluded URL when the article was
transitioned to `recommended`. The `articles_audit` log captures every
write regardless of which side wins.
"""

from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import (
    MetadataStore,
    StaleStateError,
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


def test_delete_wins_then_transition_loses(store: MetadataStore) -> None:
    """Operator delete commits first. The recommender's later
    `transition_status` finds no matching row and raises `StaleStateError`.
    The deleted row stays deleted; no exclusion contamination."""
    aid = "a" * 32
    canon = "https://x.test/a"
    store.insert_article(id=aid, canonical_url=canon, status="pending")

    store.delete_pending_article(aid, "reason")

    with pytest.raises(StaleStateError):
        store.transition_status(aid, "pending", "recommended")

    assert store.get_article(aid) is None
    assert store.is_excluded(canon) is True


def test_transition_wins_then_delete_loses(store: MetadataStore) -> None:
    """Recommender commits first (pending -> recommended). The operator's
    later delete sees `status='recommended'` and raises `IllegalTransitionError`.
    Critically, no exclusion row is created for a URL whose article is
    now actively recommended — that would have hidden the article from any
    subsequent re-ingest if the operator unrecommends it later."""
    aid = "b" * 32
    canon = "https://x.test/b"
    store.insert_article(id=aid, canonical_url=canon, status="pending")

    store.transition_status(aid, "pending", "recommended", summary="s")
    pre_audit = store.conn.execute(
        "SELECT COUNT(*) AS n FROM articles_audit WHERE article_id = ?", (aid,)
    ).fetchone()["n"]
    # INSERT + UPDATE for the transition.
    assert pre_audit == 2

    with pytest.raises(WrongStatusForDeleteError) as exc_info:
        store.delete_pending_article(aid, "reason")
    assert exc_info.value.actual_status == "recommended"

    article = store.get_article(aid)
    assert article is not None and article.status == "recommended"
    post_audit = store.conn.execute(
        "SELECT COUNT(*) AS n FROM articles_audit WHERE article_id = ?", (aid,)
    ).fetchone()["n"]
    assert post_audit == pre_audit
    assert store.is_excluded(canon) is False

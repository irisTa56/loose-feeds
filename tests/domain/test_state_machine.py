from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    transition,
)
from loose_feeds.store.migrations import SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    s = MetadataStore(tmp_path / SQLITE_FILENAME)
    try:
        yield s
    finally:
        s.close()


def _seed(store: MetadataStore, status: str, aid: str = "a" * 32) -> str:
    store.insert_article(id=aid, canonical_url=f"https://t/{aid}", status=status)
    return aid


def test_pending_to_recommended(store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    transition(store, aid, "recommended", "recommender", summary="s", reason="r")
    assert store.get_article(aid).status == "recommended"  # type: ignore[union-attr]
    history = store.get_history(aid)
    assert len(history) == 1
    assert history[0]["from_status"] == "pending"
    assert history[0]["to_status"] == "recommended"
    assert history[0]["actor"] == "recommender"


def test_pending_to_rejected(store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    transition(store, aid, "rejected", "recommender", reason="nope")
    assert store.get_article(aid).status == "rejected"  # type: ignore[union-attr]


def test_recommended_to_interested(store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    transition(store, aid, "interested", "user")
    assert store.get_article(aid).status == "interested"  # type: ignore[union-attr]


def test_recommended_to_rejected(store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    transition(store, aid, "rejected", "user")
    assert store.get_article(aid).status == "rejected"  # type: ignore[union-attr]


@pytest.mark.parametrize("to_state", ["read", "stocked"])
def test_recommended_user_legacy_targets_forbidden(store: MetadataStore, to_state: str) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, to_state, "user")  # type: ignore[arg-type]


def test_stocked_to_archived_forbidden(store: MetadataStore) -> None:
    # Seed a retired status directly — SQLite has no Python-level Literal
    # check, so a leftover `stocked` row from a pre-refactor DB is physically
    # representable. The transition lookup must still reject `stocked →
    # archived`, which was the consumer-driven edge under the old contract.
    aid = _seed(store, "stocked")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "archived", "consumer")  # type: ignore[arg-type]


def test_consumer_actor_rejected(store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "interested", "consumer")  # type: ignore[arg-type]


def test_user_actor_rejected_on_recommender_edges(store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "recommended", "user")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "rejected", "user")
    # Rejected transitions must not append history.
    assert store.get_history(aid) == []


def test_recommender_actor_rejected_on_user_edges(store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "interested", "recommender")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "rejected", "recommender")


def test_missing_article(store: MetadataStore) -> None:
    with pytest.raises(ArticleNotFoundError):
        transition(store, "z" * 32, "recommended", "recommender")

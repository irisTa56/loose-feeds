from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    transition,
)
from loose_feeds.store.sqlite import MetadataStore


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    s = MetadataStore(tmp_path / "m.db")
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


@pytest.mark.parametrize("to_state", ["rejected", "read", "stocked"])
def test_recommended_user_transitions(store: MetadataStore, to_state: str) -> None:
    aid = _seed(store, "recommended")
    transition(store, aid, to_state, "user")  # type: ignore[arg-type]
    assert store.get_article(aid).status == to_state  # type: ignore[union-attr]


def test_stocked_to_archived(store: MetadataStore) -> None:
    aid = _seed(store, "stocked")
    transition(store, aid, "archived", "consumer")
    assert store.get_article(aid).status == "archived"  # type: ignore[union-attr]


def test_pending_to_read_forbidden(store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "read", "user")


def test_read_to_stocked_forbidden(store: MetadataStore) -> None:
    aid = _seed(store, "read")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "stocked", "user")


def test_archived_terminal(store: MetadataStore) -> None:
    aid = _seed(store, "archived")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "stocked", "user")


def test_wrong_actor(store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    with pytest.raises(IllegalTransitionError):
        transition(store, aid, "recommended", "user")
    # Rejected transitions must not append history.
    assert store.get_history(aid) == []


def test_missing_article(store: MetadataStore) -> None:
    with pytest.raises(ArticleNotFoundError):
        transition(store, "z" * 32, "recommended", "recommender")

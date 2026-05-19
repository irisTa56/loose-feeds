from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    transition,
)
from loose_feeds.store.migrations import LANCE_DIRNAME, SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / SQLITE_FILENAME)
    vector = LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    c = Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http_client,
    )
    try:
        yield c
    finally:
        import asyncio

        asyncio.run(http_client.aclose())
        meta.close()
        vector.close()


@pytest.fixture
def store(components: Components) -> MetadataStore:
    """Backwards-compatible shortcut for tests that only assert on SQLite state."""
    return components.meta


def _seed(store: MetadataStore, status: str, aid: str = "a" * 32) -> str:
    store.insert_article(id=aid, canonical_url=f"https://t/{aid}", status=status)
    return aid


def test_pending_to_recommended(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    transition(
        components,
        aid,
        "recommended",
        "recommender",
        summary="s",
        recommend_category="A-urgent:safety",
    )
    assert store.get_article(aid).status == "recommended"  # type: ignore[union-attr]
    history = store.get_history(aid)
    assert len(history) == 1
    assert history[0]["from_status"] == "pending"
    assert history[0]["to_status"] == "recommended"
    assert history[0]["actor"] == "recommender"


def test_pending_to_rejected(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "pending")
    transition(
        components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    assert store.get_article(aid).status == "rejected"  # type: ignore[union-attr]


def test_recommended_to_interested(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    transition(components, aid, "interested", "user")
    assert store.get_article(aid).status == "interested"  # type: ignore[union-attr]


def test_recommended_to_rejected(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    transition(components, aid, "rejected", "user")
    assert store.get_article(aid).status == "rejected"  # type: ignore[union-attr]


@pytest.mark.parametrize("to_state", ["read", "stocked"])
def test_recommended_user_legacy_targets_forbidden(
    components: Components, store: MetadataStore, to_state: str
) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, to_state, "user")  # type: ignore[arg-type]


def test_stocked_to_archived_forbidden(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "stocked")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "archived", "consumer")  # type: ignore[arg-type]


def test_consumer_actor_rejected(components: Components, store: MetadataStore) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "interested", "consumer")  # type: ignore[arg-type]


def test_user_actor_rejected_on_recommender_edges(
    components: Components, store: MetadataStore
) -> None:
    aid = _seed(store, "pending")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "recommended", "user")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "rejected", "user")
    assert store.get_history(aid) == []


def test_recommender_actor_rejected_on_user_edges(
    components: Components, store: MetadataStore
) -> None:
    aid = _seed(store, "recommended")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "interested", "recommender")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "rejected", "recommender")


def test_missing_article(components: Components) -> None:
    with pytest.raises(ArticleNotFoundError):
        transition(components, "z" * 32, "recommended", "recommender")


# --- PAT-702: centroid cache invalidation on `interested` transitions ---


def test_recommended_to_interested_invalidates_centroid(components: Components) -> None:
    """Behavioral assertion: after the transition, get_centroid recomputes."""
    aid = _seed(components.meta, "recommended")
    calls = {"n": 0}
    import loose_feeds.domain.prefilter as pre_mod

    real = pre_mod._compute_centroid_payload

    def counting(c: Components) -> pre_mod.CentroidPayload:
        calls["n"] += 1
        return real(c)

    pre_mod._compute_centroid_payload = counting  # type: ignore[attr-defined]
    try:
        # Populate cache (empty interested history -> fallback payload, but the call counts).
        components.get_centroid()
        assert calls["n"] == 1
        components.get_centroid()
        assert calls["n"] == 1  # cached

        transition(components, aid, "interested", "user")

        components.get_centroid()
        assert calls["n"] == 2  # recomputed after invalidation
    finally:
        pre_mod._compute_centroid_payload = real  # type: ignore[attr-defined]


def test_centroid_payload_reflects_post_invalidation_interested(
    components: Components,
) -> None:
    """TASK-824: the post-invalidation payload reflects the newly-added
    interested vector.

    Companion to `test_recommended_to_interested_invalidates_centroid`. That
    test proves the cache miss happens; this one proves the cache miss
    re-reads the underlying interested set rather than e.g. memoizing on
    `interested` row count alone. A regression that recomputed an
    `interested_vectors` field from a stale source (cache slot, snapshot)
    would pass the call-count check but fail this structural assertion.
    """
    import numpy as np

    aid = "f" * 32
    components.meta.insert_article(id=aid, canonical_url="https://t/f", status="recommended")
    # Upsert a vector for the article so post-invalidation recompute can see it.
    vec = np.zeros(FakeEmbedder.dim, dtype=np.float32)
    vec[0] = 1.0
    components.vector.upsert(aid, vec.tolist(), fetched_at=1, content=None)

    before = components.get_centroid()
    assert before.mode == "fallback_history"
    assert before.interested_vectors == []

    transition(components, aid, "interested", "user")

    after = components.get_centroid()
    # Still fallback (only 1 interested row, well below HISTORY_THRESHOLD)
    # but `interested_vectors` is now populated — that's the REQ-808
    # cold-start data path.
    assert after.mode == "fallback_history"
    assert len(after.interested_vectors) == 1


def test_non_interested_transitions_do_not_invalidate_centroid(
    components: Components,
) -> None:
    """Negative case: pending → recommended and recommended → rejected must NOT
    invalidate the centroid cache. Without this assertion, an always-invalidate
    regression would pass the happy-path test silently."""
    aid_p = _seed(components.meta, "pending", aid="b" * 32)
    aid_r = _seed(components.meta, "recommended", aid="c" * 32)

    calls = {"n": 0}
    import loose_feeds.domain.prefilter as pre_mod

    real = pre_mod._compute_centroid_payload

    def counting(c: Components) -> pre_mod.CentroidPayload:
        calls["n"] += 1
        return real(c)

    pre_mod._compute_centroid_payload = counting  # type: ignore[attr-defined]
    try:
        components.get_centroid()
        assert calls["n"] == 1

        transition(components, aid_p, "recommended", "recommender")
        transition(components, aid_r, "rejected", "user")

        components.get_centroid()
        assert calls["n"] == 1  # still cached — neither edge touched `interested`
    finally:
        pre_mod._compute_centroid_payload = real  # type: ignore[attr-defined]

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


def _audit_ops(store: MetadataStore, article_id: str) -> list[str]:
    rows = store.conn.execute(
        "SELECT op FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (article_id,),
    ).fetchall()
    return [r["op"] for r in rows]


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
    # INSERT (seed) + UPDATE (transition).
    assert _audit_ops(store, aid) == ["INSERT", "UPDATE"]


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
    # Forbidden transitions raised before any UPDATE landed: only the
    # seed INSERT audit row exists.
    assert _audit_ops(store, aid) == ["INSERT"]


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


# --- REQ-1500 family: rejected → pending revive edge ----------------------


def test_rejected_to_pending_by_user(components: Components, store: MetadataStore) -> None:
    """REQ-1500: the user-driven revive edge restores a rejected row
    back to `pending` so the recommender re-evaluates it."""
    # Seed via real edges: pending → rejected by recommender with a
    # reason, then revive. This avoids the self-edge writer pattern
    # that would bypass `ALLOWED_TRANSITIONS` and leave a junk history
    # row.
    aid = _seed(store, "pending")
    transition(
        components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
        reject_note="stale note",
    )
    transition(components, aid, "pending", "user")
    row = store.get_article(aid)
    assert row is not None
    assert row.status == "pending"
    assert row.reject_reason is None
    assert row.reject_note is None
    # `articles_audit` records both edges in order: INSERT (seed) +
    # two UPDATEs for the two transitions.
    import json

    rows = store.conn.execute(
        "SELECT op, old_row, new_row FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (aid,),
    ).fetchall()
    assert [r["op"] for r in rows] == ["INSERT", "UPDATE", "UPDATE"]
    first_old = json.loads(rows[1]["old_row"])
    first_new = json.loads(rows[1]["new_row"])
    assert (first_old["status"], first_new["status"]) == ("pending", "rejected")
    second_old = json.loads(rows[2]["old_row"])
    second_new = json.loads(rows[2]["new_row"])
    assert (second_old["status"], second_new["status"]) == ("rejected", "pending")


def test_rejected_to_pending_preserves_recommend_category(
    components: Components, store: MetadataStore
) -> None:
    """When the prior path was `pending → recommended → rejected (by user)`,
    `recommend_category` carries information the recommender produced
    and is preserved across the revive — only the reject signals are
    cleared (REQ-1501).

    Seeded via the real edge sequence (pending → recommended →
    rejected) so the test exercises the production flow and asserts
    that `clear_reject_signals` does not also nuke `recommend_category`.
    """
    aid = _seed(store, "pending")
    transition(
        components,
        aid,
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    transition(
        components,
        aid,
        "rejected",
        "user",
        reject_reason="user:not_interested",
    )
    transition(components, aid, "pending", "user")
    row = store.get_article(aid)
    assert row is not None
    assert row.recommend_category == "A-urgent:safety"
    assert row.reject_reason is None


def test_rejected_to_pending_rejects_recommender_actor(
    components: Components, store: MetadataStore
) -> None:
    """The revive edge is `user`-only by design (REQ-1500). The
    recommender pushing rejected → pending on its own would defeat
    the no-loop property of the state machine."""
    aid = _seed(store, "pending")
    transition(components, aid, "rejected", "recommender")
    with pytest.raises(IllegalTransitionError):
        transition(components, aid, "pending", "recommender")


def test_pending_to_rejected_does_not_clear_recommend_category(
    components: Components, store: MetadataStore
) -> None:
    """Negative pin: `clear_reject_signals` MUST only fire on the
    rejected → pending edge, never on other transitions.

    Seeded via the real `pending → recommended` edge to set
    `recommend_category` (rather than a self-edge writer bypass).
    Then `recommended → rejected` by user — the standard path
    that produces a `recommend_category + reject_reason` row.
    """
    aid = _seed(store, "pending")
    transition(
        components,
        aid,
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    transition(
        components,
        aid,
        "rejected",
        "user",
        reject_reason="user:not_interested",
    )
    row = store.get_article(aid)
    assert row is not None
    assert row.recommend_category == "A-urgent:safety"
    assert row.reject_reason == "user:not_interested"


def test_only_revive_edge_passes_clear_reject_signals_to_writer(
    components: Components, store: MetadataStore, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Pins CLAUDE.md's "the revive edge is the only transition that
    clears columns" claim by spying on `transition_status` and
    asserting `clear_reject_signals=True` is passed ONLY on
    `rejected → pending` and never on any of the other 4 edges.

    Without this guard, a future refactor that adds a clear semantic
    to an unrelated edge (e.g., "also clear reject_reason on
    interested → ...") would silently invalidate the documentation
    claim and risk losing operator-visible state on edges they did
    not expect to be destructive.
    """
    seen: list[tuple[str, str, bool]] = []
    real_transition_status = store.transition_status

    def spy(
        article_id,
        from_status,
        to_status,
        *,
        clear_reject_signals=False,
        **kwargs,
    ):
        seen.append((from_status, to_status, clear_reject_signals))
        return real_transition_status(
            article_id,
            from_status,
            to_status,
            clear_reject_signals=clear_reject_signals,
            **kwargs,
        )

    monkeypatch.setattr(store, "transition_status", spy)
    # Drive every allowed edge once.
    a1 = _seed(store, "pending", aid="a" * 32)
    transition(components, a1, "recommended", "recommender", recommend_category="A-urgent:safety")
    a2 = _seed(store, "pending", aid="b" * 32)
    transition(components, a2, "rejected", "recommender", reject_reason="learn-triage:off-domain")
    a3 = _seed(store, "pending", aid="c" * 32)
    transition(components, a3, "recommended", "recommender")
    transition(components, a3, "interested", "user")
    a4 = _seed(store, "pending", aid="d" * 32)
    transition(components, a4, "recommended", "recommender")
    transition(components, a4, "rejected", "user", reject_reason="user:not_interested")
    a5 = _seed(store, "pending", aid="e" * 32)
    transition(components, a5, "rejected", "recommender", reject_reason="learn-triage:off-domain")
    transition(components, a5, "pending", "user")

    edges_with_clear = [(frm, to) for (frm, to, clear) in seen if clear]
    assert edges_with_clear == [("rejected", "pending")]

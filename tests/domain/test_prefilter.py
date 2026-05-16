"""Tests for `domain/prefilter.py`: centroid ranking + anchor floor."""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path

import httpx
import numpy as np
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.prefilter import (
    HISTORY_THRESHOLD,
    prefilter_vector_topk,
)
from loose_feeds.store.migrations import LANCE_DIRNAME, SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore

DIM = 16


class _StubEmbedder:
    """Records the dim only; tests bypass embedding by upserting vectors directly."""

    dim: int = DIM

    def embed(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover
        raise NotImplementedError

    def embed_query(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover
        raise NotImplementedError


def _unit(seed: int, *, axis: int, perturb: float = 0.0) -> list[float]:
    """Deterministic axis-aligned unit vector with optional Gaussian perturbation.

    Used to construct controllable cosine geometry: two `_unit(_, axis=0)`
    vectors have similarity ≈ 1, and `_unit(_, axis=0)` vs `_unit(_, axis=7)`
    have similarity ≈ 0. `seed` only matters when `perturb > 0`.
    """
    v = np.zeros(DIM, dtype=np.float32)
    v[axis] = 1.0
    if perturb:
        rng = np.random.default_rng(seed)
        v = v + rng.standard_normal(DIM).astype(np.float32) * perturb
    v = v / np.linalg.norm(v)
    return v.tolist()


def _aid(n: int) -> str:
    return f"{n:032x}"


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=DIM)
    meta = MetadataStore(tmp_path / SQLITE_FILENAME)
    vector = LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=DIM)
    http_client = httpx.AsyncClient()
    c = Components(
        meta=meta,
        vector=vector,
        embedder=_StubEmbedder(),  # type: ignore[arg-type]
        http_client=http_client,
    )
    try:
        yield c
    finally:
        import asyncio

        asyncio.run(http_client.aclose())
        meta.close()
        vector.close()


def _seed_article(
    components: Components,
    *,
    aid: str,
    status: str,
    vector: list[float],
    created_at: int = 1,
) -> None:
    components.meta.insert_article(id=aid, canonical_url=f"https://t/{aid}", status=status)
    # `created_at` is set by insert; override directly for `since` tests.
    components.meta.conn.execute(
        "UPDATE articles SET created_at = ? WHERE id = ?", (created_at, aid)
    )
    components.meta.conn.commit()
    components.vector.upsert(aid, vector, fetched_at=created_at, content=None)


def test_below_history_threshold_returns_unfiltered_pending(components: Components) -> None:
    # Fewer than HISTORY_THRESHOLD interested → fall back.
    for i in range(3):
        _seed_article(components, aid=_aid(i), status="interested", vector=_unit(i, axis=0))
    for i in range(5):
        _seed_article(components, aid=_aid(100 + i), status="pending", vector=_unit(i, axis=1))

    items, strategy = prefilter_vector_topk(components, limit=10, since=None)
    assert strategy == "vector_topk_fallback_history"
    assert {it.article.id for it in items} == {_aid(100 + i) for i in range(5)}


def test_centroid_ranks_pending_by_similarity(components: Components) -> None:
    # Seed HISTORY_THRESHOLD `interested` vectors clustered near axis=0.
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # Pending: near-axis-0 (close to centroid) and far-from-axis-0.
    near = _aid(200)
    far = _aid(201)
    _seed_article(components, aid=near, status="pending", vector=_unit(999, axis=0))
    _seed_article(components, aid=far, status="pending", vector=_unit(999, axis=5))

    items, strategy = prefilter_vector_topk(components, limit=10, since=None)
    assert strategy == "vector_topk_single_centroid"
    ids = [it.article.id for it in items]
    # Both pending should appear; the near-centroid one should come earlier.
    assert near in ids and far in ids
    assert ids.index(near) < ids.index(far)


def test_since_filter_respected(components: Components) -> None:
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    old = _aid(300)
    new = _aid(301)
    boundary = _aid(302)
    _seed_article(components, aid=old, status="pending", vector=_unit(0, axis=0), created_at=10)
    _seed_article(components, aid=new, status="pending", vector=_unit(1, axis=0), created_at=100)
    # `created_at == since` must survive — matches the inclusive semantic of
    # `MetadataStore.list_by_status(..., since=...)` so the centroid path and
    # the below-threshold fallback path return the same boundary rows.
    _seed_article(
        components, aid=boundary, status="pending", vector=_unit(2, axis=0), created_at=50
    )

    items, _ = prefilter_vector_topk(components, limit=10, since=50)
    ids = {it.article.id for it in items}
    assert new in ids
    assert boundary in ids
    assert old not in ids


def test_anchor_floor_force_inserts_outside_topn(components: Components) -> None:
    # Interested cluster on axis=0 (centroid points there).
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # Top-N candidates (axis=0 cluster).
    for i in range(5):
        _seed_article(
            components,
            aid=_aid(400 + i),
            status="pending",
            vector=_unit(900 + i, axis=0),
        )
    # Off-axis pending that matches an anchor exactly.
    forced = _aid(500)
    anchor_vec_list = _unit(7, axis=7)  # unit vector along axis 7
    _seed_article(components, aid=forced, status="pending", vector=anchor_vec_list)

    # Register one anchor whose embedding equals `anchor_vec_list`.
    anchor_bytes = np.asarray(anchor_vec_list, dtype=np.float32).tobytes()
    components.meta.add_anchor(
        text="topic-7", embedding=anchor_bytes, embedding_dim=DIM, created_at=1
    )

    # Sanity: similarity(anchor, forced) ≈ 1 → distance ≈ 0 < ANCHOR_THRESHOLD_DISTANCE.
    sim = sum(a * b for a, b in zip(anchor_vec_list, anchor_vec_list, strict=False))
    assert math.isclose(sim, 1.0, abs_tol=1e-5)

    items, strategy = prefilter_vector_topk(components, limit=10, since=None)
    assert strategy == "vector_topk_single_centroid"
    ids = [it.article.id for it in items]
    assert forced in ids
    # Anchor-forced articles come first (PAT-803 ordering preserves the
    # recall-safety semantic under truncation by the caller).
    assert ids[0] == forced
    # The remaining slots are filled by the centroid set (5 axis=0 pendings).
    centroid_ids = [i for i in ids if i != forced]
    assert len(centroid_ids) == 5


def test_anchor_floor_does_not_duplicate_centroid_hit(components: Components) -> None:
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # A pending article that is BOTH a top-N centroid hit AND an anchor match.
    overlap = _aid(600)
    overlap_vec = _unit(0, axis=0)
    _seed_article(components, aid=overlap, status="pending", vector=overlap_vec)

    components.meta.add_anchor(
        text="overlaps-centroid",
        embedding=np.asarray(overlap_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    ids = [it.article.id for it in items]
    assert ids.count(overlap) == 1


def test_anchor_above_threshold_does_not_force_insert(components: Components) -> None:
    """An anchor whose best pending match is BEYOND the floor must not fire.

    The observable signature of a non-firing anchor is ordering: forced
    articles are prepended (REQ-704 step 6), so if the anchor fires on a
    centroid hit, the hit moves to the front. Here both pending articles are
    far from the anchor; the result ordering must be centroid-by-distance,
    not anchor-forced-first.
    """
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # A near-centroid pending (axis=0) and an off-axis pending (axis=3) —
    # neither is on axis=7 where the anchor lives.
    near_centroid = _aid(700)
    off_axis = _aid(701)
    _seed_article(components, aid=near_centroid, status="pending", vector=_unit(0, axis=0))
    _seed_article(components, aid=off_axis, status="pending", vector=_unit(1, axis=3))

    components.meta.add_anchor(
        text="lonely",
        embedding=np.asarray(_unit(2, axis=7), dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    ids = [it.article.id for it in items]
    # Both pending rows are present via the centroid path.
    assert set(ids) == {near_centroid, off_axis}
    # Order is centroid-by-distance (near_centroid first), NOT anchor-first.
    # If the anchor incorrectly fired on either pending, it would be prepended.
    assert ids[0] == near_centroid

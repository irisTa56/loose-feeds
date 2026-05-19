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
    EXPLORATION_RATIO,
    HISTORY_THRESHOLD,
    MULTIMODAL_HISTORY_THRESHOLD,
    _allocate_per_cluster,
    _collect_anchor_floor,
    _compute_centroid_payload,
    _nearest_interested_distances,
    _reorder_clusters_by_size,
    _sample_exploration,
    prefilter_vector_topk,
)
from loose_feeds.store.migrations import LANCE_DIRNAME, SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests._vector_fixtures import aid_hex as _aid
from tests._vector_fixtures import axis_unit_vector

DIM = 16


class _StubEmbedder:
    """Records the dim only; tests bypass embedding by upserting vectors directly."""

    dim: int = DIM

    def embed(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover
        raise NotImplementedError

    def embed_query(self, texts: list[str]) -> list[list[float]]:  # pragma: no cover
        raise NotImplementedError


def _unit(seed: int, *, axis: int, perturb: float = 0.0) -> list[float]:
    """Thin file-local wrapper that pins `dim=DIM` for this test module."""
    return axis_unit_vector(seed, axis=axis, dim=DIM, perturb=perturb)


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


# ---------------------------------------------------------------------------
# Phase 2: cluster centroid payload (TASK-818)
# ---------------------------------------------------------------------------


def _seed_interested_cluster(
    components: Components,
    *,
    base_aid: int,
    count: int,
    axis: int,
    perturb: float = 0.02,
) -> None:
    """Helper: seed `count` interested rows on the given axis."""
    for i in range(count):
        _seed_article(
            components,
            aid=_aid(base_aid + i),
            status="interested",
            vector=_unit(base_aid + i, axis=axis, perturb=perturb),
        )


def test_centroid_payload_clusters_above_multimodal_threshold(components: Components) -> None:
    """≥ MULTIMODAL_HISTORY_THRESHOLD interested → mode='clusters'."""
    # Two clearly-separated regions (axis=0 and axis=7), 30 each → 60 total.
    _seed_interested_cluster(components, base_aid=0, count=30, axis=0)
    _seed_interested_cluster(components, base_aid=1000, count=30, axis=7)
    payload = _compute_centroid_payload(components)
    assert payload.mode == "clusters"
    assert len(payload.centroids) == 3  # CLUSTER_COUNT
    assert len(payload.interested_vectors) == 60
    assert len(payload.assignment) == 60


def test_centroid_payload_single_between_thresholds(components: Components) -> None:
    """HISTORY_THRESHOLD ≤ interested < MULTIMODAL_HISTORY_THRESHOLD → 'single'."""
    _seed_interested_cluster(components, base_aid=0, count=HISTORY_THRESHOLD, axis=0)
    payload = _compute_centroid_payload(components)
    assert payload.mode == "single"
    assert len(payload.centroids) == 1
    assert payload.interested_vectors  # populated for nearest_interested REQ-808
    assert payload.assignment == [0] * HISTORY_THRESHOLD


def test_centroid_payload_fallback_with_nonempty_interested(components: Components) -> None:
    """< HISTORY_THRESHOLD with non-empty interested still keeps vectors.

    The REQ-808 cold-start coverage: nearest_interested signal must survive
    even when the centroid signal is suppressed.
    """
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)
    payload = _compute_centroid_payload(components)
    assert payload.mode == "fallback_history"
    assert payload.centroids == []
    assert len(payload.interested_vectors) == 3


def test_centroid_payload_fallback_with_empty_interested(components: Components) -> None:
    """Empty interested → fallback with empty interested_vectors."""
    payload = _compute_centroid_payload(components)
    assert payload.mode == "fallback_history"
    assert payload.interested_vectors == []


def test_cluster_ids_descending_by_size(components: Components) -> None:
    """CON-804: cluster_id=0 is the largest cluster."""
    # 40 on axis=0, 20 on axis=7. Two natural clusters with sizes 40 and 20;
    # k=3 produces an extra cluster that empty-cluster repair fills, expected
    # to be small. Largest must get id 0.
    _seed_interested_cluster(components, base_aid=0, count=40, axis=0)
    _seed_interested_cluster(components, base_aid=1000, count=20, axis=7)
    payload = _compute_centroid_payload(components)
    assert payload.mode == "clusters"
    sizes = [payload.assignment.count(c) for c in range(len(payload.centroids))]
    # Descending: sizes[0] >= sizes[1] >= sizes[2].
    assert sizes == sorted(sizes, reverse=True)
    assert sizes[0] > sizes[-1]


def test_cluster_payload_deterministic_across_runs(components: Components) -> None:
    """Fixed RNG seed → identical centroid sets across re-runs."""
    _seed_interested_cluster(components, base_aid=0, count=30, axis=0)
    _seed_interested_cluster(components, base_aid=1000, count=30, axis=7)
    payload_a = _compute_centroid_payload(components)
    payload_b = _compute_centroid_payload(components)
    assert payload_a.mode == payload_b.mode == "clusters"
    # Centroid coordinates identical.
    for ca, cb in zip(payload_a.centroids, payload_b.centroids, strict=True):
        assert ca == cb
    assert payload_a.assignment == payload_b.assignment


def test_reorder_equal_size_clusters_lex_tiebreak() -> None:
    """CON-804 tiebreaker: equal cluster sizes resolve by ascending lex order.

    Direct unit test on the reorder helper — testing this via the full
    `_compute_centroid_payload` path is flaky because k-means convergence
    doesn't reliably produce exactly-equal clusters even on perfectly-equal
    synthetic input.
    """
    # Three centroids with the only non-zero coordinate at axis 5, 2, 7.
    # Element-wise lex ordering of those tuples (compared left-to-right) is:
    #     axis=7 (0,0,0,0,0,0,0,1)
    #   < axis=5 (0,0,0,0,0,1,0,0)
    #   < axis=2 (0,0,1,0,0,0,0,0)
    # The first non-zero element is at index 2/5/7 respectively, so the row
    # whose non-zero sits at the LATEST index has the SMALLEST tuple.
    centroids = np.array(
        [
            [0.0, 0.0, 0.0, 0.0, 0.0, 1.0, 0.0, 0.0],  # axis=5
            [0.0, 0.0, 1.0, 0.0, 0.0, 0.0, 0.0, 0.0],  # axis=2
            [0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0, 1.0],  # axis=7
        ],
        dtype=np.float32,
    )
    assignment = np.array([0, 0, 1, 1, 2, 2], dtype=np.int64)
    new_centroids, new_assignment = _reorder_clusters_by_size(centroids, assignment)
    # Expected new order under ascending lex: axis=7, axis=5, axis=2.
    expected_peaks = [7, 5, 2]
    actual_peaks = [int(np.argmax(np.abs(c))) for c in new_centroids]
    assert actual_peaks == expected_peaks
    # All cluster sizes remain 2 after relabeling.
    assert [int((new_assignment == c).sum()) for c in range(3)] == [2, 2, 2]


# ---------------------------------------------------------------------------
# Phase 3: per-cluster allocation (TASK-819)
# ---------------------------------------------------------------------------


def test_allocate_equal_split() -> None:
    assert _allocate_per_cluster([10, 10, 10], 30) == [10, 10, 10]


def test_allocate_remainder_to_largest() -> None:
    """`[5,3,2]` total=11 → `[6,3,2]`: the +1 lands on the largest cluster."""
    assert _allocate_per_cluster([5, 3, 2], 11) == [6, 3, 2]


def test_allocate_tie_breaks_toward_smaller_id() -> None:
    """`[4,4,2]` total=11 → `[5,4,2]`: tied fractional parts resolve to id 0."""
    assert _allocate_per_cluster([4, 4, 2], 11) == [5, 4, 2]


def test_allocate_zero_total() -> None:
    assert _allocate_per_cluster([5, 3, 2], 0) == [0, 0, 0]


def test_allocate_total_below_cluster_count() -> None:
    """One slot per the `total` largest clusters; rest get zero."""
    assert _allocate_per_cluster([10, 8, 5], 2) == [1, 1, 0]


# ---------------------------------------------------------------------------
# Phase 4: nearest_interested_distance (TASK-820)
# ---------------------------------------------------------------------------


def test_nearest_interested_identical_vector(components: Components) -> None:
    """Identical vector → distance ≈ 0."""
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0, perturb=0.0)
    candidate_id = _aid(500)
    _seed_article(components, aid=candidate_id, status="pending", vector=_unit(0, axis=0))
    payload = _compute_centroid_payload(components)
    distances = _nearest_interested_distances([candidate_id], components, payload)
    assert distances[candidate_id] is not None
    assert distances[candidate_id] == pytest.approx(0.0, abs=1e-5)


def test_nearest_interested_orthogonal_vector(components: Components) -> None:
    """Orthogonal vector → distance ≈ 1.0."""
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0, perturb=0.0)
    candidate_id = _aid(500)
    _seed_article(components, aid=candidate_id, status="pending", vector=_unit(99, axis=7))
    payload = _compute_centroid_payload(components)
    distances = _nearest_interested_distances([candidate_id], components, payload)
    assert distances[candidate_id] == pytest.approx(1.0, abs=1e-5)


def test_nearest_interested_missing_from_vector_store(components: Components) -> None:
    """Cross-store drift: candidate id not in vector store → None."""
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)
    payload = _compute_centroid_payload(components)
    missing_id = _aid(9999)
    distances = _nearest_interested_distances([missing_id], components, payload)
    assert distances[missing_id] is None


def test_nearest_interested_fallback_with_nonempty_interested(components: Components) -> None:
    """REQ-808 cold-start: distances are real even in fallback_history mode.

    This is the regression guard against re-introducing the "None whenever
    fallback" bug. Below HISTORY_THRESHOLD interested, the centroid signal is
    suppressed but the instance-view nearest-example signal still informs the
    recommender.
    """
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0, perturb=0.0)  # < threshold
    candidate_id = _aid(500)
    _seed_article(components, aid=candidate_id, status="pending", vector=_unit(0, axis=0))
    payload = _compute_centroid_payload(components)
    assert payload.mode == "fallback_history"
    distances = _nearest_interested_distances([candidate_id], components, payload)
    # Not None — the regression guard.
    assert distances[candidate_id] is not None
    assert distances[candidate_id] == pytest.approx(0.0, abs=1e-5)


def test_nearest_interested_empty_interested(components: Components) -> None:
    """Empty interested set → every candidate maps to None."""
    candidate_id = _aid(500)
    _seed_article(components, aid=candidate_id, status="pending", vector=_unit(0, axis=0))
    payload = _compute_centroid_payload(components)
    distances = _nearest_interested_distances([candidate_id], components, payload)
    assert distances[candidate_id] is None


# ---------------------------------------------------------------------------
# Phase 3/5: exploration budget (TASK-821)
# ---------------------------------------------------------------------------


def test_exploration_disjoint_from_centroid_and_anchor(components: Components) -> None:
    """`is_exploration=True` items are absent from cluster top-N AND anchor floor.

    The pending pool must be large enough that exploration is forced to sample
    non-trivially — otherwise `exploration_ids` is empty and the disjointness
    set-intersection is vacuously satisfied (passes for the wrong reason).
    """
    # Above-threshold interested on axis=0 → centroid path runs.
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # 30 pending so that with limit=10 (centroid_budget ≈ 7, exploration_budget = 2)
    # the centroid set cannot absorb the entire pool — exploration is forced
    # to pull from the complement.
    for i in range(30):
        _seed_article(components, aid=_aid(500 + i), status="pending", vector=_unit(i, axis=3))
    # An anchor that fires on an off-axis pending so the forced set is non-empty.
    anchor_vec = _unit(0, axis=7)
    anchored = _aid(900)
    _seed_article(components, aid=anchored, status="pending", vector=anchor_vec)
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    centroid_ids = {
        it.article.id for it in items if not it.is_exploration and it.cluster_id is not None
    }
    forced_ids = {
        it.article.id
        for it in items
        if not it.is_exploration and it.cluster_id is None and it.matched_anchors
    }
    exploration_ids = {it.article.id for it in items if it.is_exploration}
    # Preconditions: each of the three sets must be non-empty so the
    # disjointness assertions are not vacuously true.
    assert centroid_ids, "centroid set empty — disjointness check would be vacuous"
    assert forced_ids, "anchor floor did not fire — disjointness check would be vacuous"
    assert exploration_ids, "exploration set empty — disjointness check would be vacuous"
    assert centroid_ids & exploration_ids == set()
    assert forced_ids & exploration_ids == set()
    assert forced_ids & centroid_ids == set()


def test_exploration_budget_matches_ratio(components: Components) -> None:
    """When the unselected pool is large, exploration delivers round(limit * ratio)."""
    # Above-threshold interested; many off-axis pendings so the unselected
    # pool is plenty.
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # 50 axis=3 pendings — far from centroid, so the centroid set takes a
    # handful and the rest are available to exploration.
    for i in range(50):
        _seed_article(components, aid=_aid(500 + i), status="pending", vector=_unit(i, axis=3))
    limit = 20
    items, _ = prefilter_vector_topk(components, limit=limit, since=None)
    exploration_count = sum(1 for it in items if it.is_exploration)
    assert exploration_count == int(round(limit * EXPLORATION_RATIO))


def test_exploration_silently_truncates_on_small_pool(components: Components) -> None:
    """Pool < budget → return as many as available, no exception (CON-805)."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # Only 2 pending; with limit=20 the centroid set takes both and exploration
    # has nothing left.
    _seed_article(components, aid=_aid(500), status="pending", vector=_unit(0, axis=0))
    _seed_article(components, aid=_aid(501), status="pending", vector=_unit(1, axis=0))
    items, _ = prefilter_vector_topk(components, limit=20, since=None)
    exploration_count = sum(1 for it in items if it.is_exploration)
    assert exploration_count == 0  # silently truncated


def test_exploration_partial_pool_returns_what_is_available(components: Components) -> None:
    """Pool > 0 but < budget → return exactly the pool size (the "as many as
    available" half of CON-805 that pure pool=0 cases do not pin).

    Sized so the centroid set saturates its budget on axis=0 hits, leaving
    a single off-axis pending in the complement pool, which is strictly less
    than `round(limit * EXPLORATION_RATIO)`.
    """
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    # limit=10 → exploration_budget = round(1.5) = 2, centroid_budget = 8.
    # 8 axis=0 pendings fill centroid_budget; 1 axis=3 pending is the
    # exploration-pool leftover (well-defined because axis=3 sorts after
    # all axis=0 candidates under centroid cosine distance).
    for i in range(8):
        _seed_article(components, aid=_aid(500 + i), status="pending", vector=_unit(i, axis=0))
    leftover = _aid(700)
    _seed_article(components, aid=leftover, status="pending", vector=_unit(0, axis=3))

    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    exploration_items = [it for it in items if it.is_exploration]
    # Pool of 1 < budget of 2 → exactly 1 exploration item delivered.
    assert len(exploration_items) == 1
    assert exploration_items[0].article.id == leftover


def test_exploration_sampler_deterministic_under_injected_rng(components: Components) -> None:
    """Injecting two distinct Generator seeds yields two distinct samples.

    Verifies the sampling contract without time-based flakiness — the
    production caller uses `np.random.default_rng()` (time-derived entropy)
    so silent-recall-regression observation varies across calls, but the
    sampler itself is deterministic given a seed (REQ-806).
    """
    for i in range(50):
        _seed_article(components, aid=_aid(500 + i), status="pending", vector=_unit(i, axis=0))
    sample_a = _sample_exploration(
        components, taken_ids=set(), budget=5, since=None, rng=np.random.default_rng(42)
    )
    sample_b = _sample_exploration(
        components, taken_ids=set(), budget=5, since=None, rng=np.random.default_rng(7)
    )
    sample_a_repeat = _sample_exploration(
        components, taken_ids=set(), budget=5, since=None, rng=np.random.default_rng(42)
    )
    # Same seed → same sample.
    assert [a.id for a in sample_a] == [a.id for a in sample_a_repeat]
    # Distinct seeds → distinct samples (with 50 candidates and 5 picks, a
    # collision is astronomically unlikely; the test is deterministic given
    # the fixed seeds, not flaky).
    assert [a.id for a in sample_a] != [a.id for a in sample_b]


def test_exploration_respects_since_filter(components: Components) -> None:
    """`created_at < since` items never appear in the exploration sample."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    old_id = _aid(500)
    new_id = _aid(501)
    _seed_article(components, aid=old_id, status="pending", vector=_unit(0, axis=3), created_at=10)
    _seed_article(components, aid=new_id, status="pending", vector=_unit(1, axis=3), created_at=100)
    # Run many iterations to maximize the chance of sampling `old_id` if the
    # since filter were broken. With the filter on `created_at >= since=50`,
    # `old_id` is never eligible.
    for _ in range(20):
        items, _ = prefilter_vector_topk(components, limit=20, since=50)
        ids = {it.article.id for it in items}
        assert old_id not in ids


# ---------------------------------------------------------------------------
# matched_anchors surfacing (TASK-822)
# ---------------------------------------------------------------------------


def test_matched_anchors_on_anchor_forced_item(components: Components) -> None:
    """Anchor-forced item carries the matching anchor text."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    forced_id = _aid(500)
    anchor_vec = _unit(7, axis=7)
    _seed_article(components, aid=forced_id, status="pending", vector=anchor_vec)
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )
    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    forced_items = [it for it in items if it.article.id == forced_id]
    assert len(forced_items) == 1
    assert forced_items[0].matched_anchors == ("topic-7",)


def test_matched_anchors_on_centroid_selected_item(components: Components) -> None:
    """Cluster-selected item that ALSO matches an anchor surfaces the anchor.

    REQ-807: the field semantics are "which anchors match this item", not
    "which anchors caused this item to be returned." A centroid hit that
    happens to overlap an anchor must still carry the anchor text.
    """
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    overlap = _aid(600)
    overlap_vec = _unit(0, axis=0)  # near centroid AND anchor
    _seed_article(components, aid=overlap, status="pending", vector=overlap_vec)
    components.meta.add_anchor(
        text="overlap-anchor",
        embedding=np.asarray(overlap_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )
    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    overlap_items = [it for it in items if it.article.id == overlap]
    assert len(overlap_items) == 1
    assert overlap_items[0].matched_anchors == ("overlap-anchor",)


def test_matched_anchors_multiple_anchors(components: Components) -> None:
    """An item matching multiple anchors lists all of them."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    target = _aid(700)
    target_vec = _unit(0, axis=0)
    _seed_article(components, aid=target, status="pending", vector=target_vec)
    # Two anchors with the same vector → both match.
    for text in ("anchor-A", "anchor-B"):
        components.meta.add_anchor(
            text=text,
            embedding=np.asarray(target_vec, dtype=np.float32).tobytes(),
            embedding_dim=DIM,
            created_at=1,
        )
    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    target_items = [it for it in items if it.article.id == target]
    assert len(target_items) == 1
    assert set(target_items[0].matched_anchors) == {"anchor-A", "anchor-B"}


def test_matched_anchors_empty_when_no_match(components: Components) -> None:
    """No anchor match → empty tuple, NOT None."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    target = _aid(800)
    _seed_article(components, aid=target, status="pending", vector=_unit(0, axis=0))
    # No anchors registered.
    items, _ = prefilter_vector_topk(components, limit=10, since=None)
    target_items = [it for it in items if it.article.id == target]
    assert len(target_items) == 1
    assert target_items[0].matched_anchors == ()


def test_matched_anchors_on_fallback_history_items(components: Components) -> None:
    """In fallback_history mode, matched_anchors is populated on every item.

    Even when the pending pool fits inside `limit` so anchor force-insertion
    has nothing extra to do, every returned item must still carry its
    `matched_anchors`. The window-overflow case where force-insertion is the
    *only* way an anchor match survives is covered separately by
    `test_fallback_history_force_inserts_outside_ingest_order_window`.
    """
    # Below HISTORY_THRESHOLD → fallback_history path.
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)
    target = _aid(900)
    target_vec = _unit(0, axis=7)
    _seed_article(components, aid=target, status="pending", vector=target_vec)
    components.meta.add_anchor(
        text="fallback-anchor",
        embedding=np.asarray(target_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )
    items, strategy = prefilter_vector_topk(components, limit=10, since=None)
    assert strategy == "vector_topk_fallback_history"
    target_items = [it for it in items if it.article.id == target]
    assert len(target_items) == 1
    assert target_items[0].matched_anchors == ("fallback-anchor",)


def test_fallback_history_force_inserts_outside_ingest_order_window(
    components: Components,
) -> None:
    """PAT-803 recall safety applies to fallback_history too.

    `prefilter_vector_topk` calls `list_by_status(..., limit=limit)` in the
    fallback path; SQLite orders `created_at ASC, id ASC` (see
    `MetadataStore.list_by_status`) so the top-`limit` window holds the
    OLDEST pending rows. An anchor match with `created_at` past that
    window — i.e. a newer pending row — would be dropped unless
    force-insertion rescues it. This is the same recall-safety contract as
    the centroid modes. Forced items are prepended; while forced ≤ limit
    they take slots from the tail of the ingest-order window (PAT-803 size
    invariant: `total ≤ max(limit, len(forced))`).
    """
    # Below HISTORY_THRESHOLD interested → fallback_history path.
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)

    # `limit` non-anchor pending rows at the EARLIEST created_at values, so
    # the top-`limit` (oldest-first) window is fully occupied by them.
    limit = 5
    for i in range(limit):
        _seed_article(
            components,
            aid=_aid(500 + i),
            status="pending",
            vector=_unit(i, axis=3),
            created_at=10 + i,
        )

    # The anchor-matching pending is NEWER than the window — its higher
    # `created_at` puts it past the oldest-`limit` cutoff. Without
    # force-insertion it would be dropped.
    forced_id = _aid(900)
    anchor_vec = _unit(0, axis=7)
    _seed_article(
        components,
        aid=forced_id,
        status="pending",
        vector=anchor_vec,
        created_at=1000,
    )
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, strategy = prefilter_vector_topk(components, limit=limit, since=None)
    assert strategy == "vector_topk_fallback_history"
    ids = [it.article.id for it in items]
    # Recall: anchor match survives despite sitting past the oldest-`limit`
    # cutoff.
    assert forced_id in ids
    # PAT-803 ordering: forced items are prepended.
    assert ids[0] == forced_id
    assert items[0].matched_anchors == ("topic-7",)
    # Size invariant: forced ≤ limit → total == limit (forced takes one slot
    # from the tail of the ingest-order window). The four oldest rows fill
    # the rest.
    assert len(items) == limit
    rest_ids = [i for i in ids if i != forced_id]
    assert set(rest_ids) == {_aid(500 + i) for i in range(limit - 1)}
    # `is_exploration` is False on all fallback_history items (no exploration
    # in this mode).
    assert all(not it.is_exploration for it in items)


def test_fallback_history_force_insert_does_not_duplicate_window_hit(
    components: Components,
) -> None:
    """When an anchor match is ALSO inside the ingest-order window, no duplicate.

    The overfetch + filter step in the fallback branch must drop the forced
    id from the pool-fill so the same article does not appear twice.
    """
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)

    # The anchor target is itself in the top-`limit` (oldest-first) window —
    # smallest `created_at`. The remaining pending also sit in the window.
    overlap_id = _aid(900)
    anchor_vec = _unit(0, axis=7)
    _seed_article(
        components,
        aid=overlap_id,
        status="pending",
        vector=anchor_vec,
        created_at=1,
    )
    for i in range(3):
        _seed_article(
            components,
            aid=_aid(500 + i),
            status="pending",
            vector=_unit(i, axis=3),
            created_at=10 + i,
        )
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, strategy = prefilter_vector_topk(components, limit=5, since=None)
    assert strategy == "vector_topk_fallback_history"
    ids = [it.article.id for it in items]
    # No duplicate even though the forced id was inside the ingest-order
    # window.
    assert ids.count(overlap_id) == 1
    # Forced is still prepended.
    assert ids[0] == overlap_id


def test_fallback_history_forced_exceeds_limit_overflows(components: Components) -> None:
    """`len(forced) > limit` → all forced items returned, total exceeds limit.

    PAT-803 size invariant: `total ≤ max(limit, len(forced))`. Forced is the
    only contributor allowed to push total above `limit`. This test pins the
    overflow case in the fallback branch independently of the centroid
    branches' equivalent (the two paths share `_collect_anchor_floor` but
    compose it differently).
    """
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)

    # Three anchor-matching pending rows — more than `limit`.
    anchor_vec = _unit(0, axis=7)
    forced_ids = [_aid(900 + i) for i in range(3)]
    for fid in forced_ids:
        _seed_article(components, aid=fid, status="pending", vector=anchor_vec)
    # One non-anchor pending so `rest` would be non-empty if `remaining > 0`.
    _seed_article(components, aid=_aid(500), status="pending", vector=_unit(0, axis=3))

    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    limit = 2
    items, strategy = prefilter_vector_topk(components, limit=limit, since=None)
    assert strategy == "vector_topk_fallback_history"
    ids = [it.article.id for it in items]
    # All three forced rows survive, exceeding `limit=2`.
    assert set(forced_ids) <= set(ids)
    # `remaining = max(0, limit - len(forced)) = 0` → no non-forced fill.
    assert _aid(500) not in ids
    # Size invariant: total == len(forced).
    assert len(items) == len(forced_ids)


def test_fallback_history_since_filter_applies_to_forced(components: Components) -> None:
    """`since` filters both `forced` and the pool fill consistently.

    `_collect_anchor_floor` and `list_by_status` both apply `since` as an
    inclusive lower bound on `created_at`. An anchor match with
    `created_at < since` must NOT be force-inserted — surfacing it would
    leak a row the caller explicitly excluded.
    """
    _seed_interested_cluster(components, base_aid=0, count=3, axis=0)

    anchor_vec = _unit(0, axis=7)
    # Two anchor-matching pendings: one before `since`, one after.
    excluded_forced = _aid(900)
    included_forced = _aid(901)
    _seed_article(
        components,
        aid=excluded_forced,
        status="pending",
        vector=anchor_vec,
        created_at=10,
    )
    _seed_article(
        components,
        aid=included_forced,
        status="pending",
        vector=anchor_vec,
        created_at=100,
    )
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    items, strategy = prefilter_vector_topk(components, limit=10, since=50)
    assert strategy == "vector_topk_fallback_history"
    ids = {it.article.id for it in items}
    # The excluded forced row is NOT surfaced despite being an anchor match.
    assert excluded_forced not in ids
    # The included forced row IS surfaced.
    assert included_forced in ids


# ---------------------------------------------------------------------------
# _collect_anchor_floor coverage smoke (kept minimal — the integration tests
# above exercise the round-trip via prefilter_vector_topk)
# ---------------------------------------------------------------------------


def test_collect_anchor_floor_returns_map_for_all_matches(components: Components) -> None:
    """The map covers every pending item that crosses any anchor's threshold."""
    a1 = _aid(1)
    a2 = _aid(2)
    vec = _unit(0, axis=7)
    _seed_article(components, aid=a1, status="pending", vector=vec)
    _seed_article(components, aid=a2, status="pending", vector=vec)
    components.meta.add_anchor(
        text="t",
        embedding=np.asarray(vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )
    _forced, matched_map = _collect_anchor_floor(
        components, limit=10, since=None, exclude_ids=set()
    )
    assert set(matched_map.keys()) >= {a1, a2}
    assert "t" in matched_map[a1]
    assert "t" in matched_map[a2]


# ---------------------------------------------------------------------------
# exclude_ids — REQ-1200 / REQ-1202 / REQ-1206
# ---------------------------------------------------------------------------


def test_prefilter_vector_topk_excludes_ids_in_clusters_mode(components: Components) -> None:
    """Clusters mode: ids returned on call 1 must not re-appear on call 2."""
    half = MULTIMODAL_HISTORY_THRESHOLD // 2
    for i in range(half):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.02),
        )
    for i in range(MULTIMODAL_HISTORY_THRESHOLD - half):
        _seed_article(
            components,
            aid=_aid(1000 + i),
            status="interested",
            vector=_unit(1000 + i, axis=7, perturb=0.02),
        )
    for i in range(30):
        _seed_article(
            components,
            aid=_aid(5000 + i),
            status="pending",
            vector=_unit(i, axis=(0 if i % 2 == 0 else 7), perturb=0.05),
        )

    items1, applied1 = prefilter_vector_topk(components, limit=10, since=None)
    assert applied1 == "vector_topk_clusters"
    seen = {it.article.id for it in items1}
    items2, _ = prefilter_vector_topk(components, limit=10, since=None, exclude_ids=seen)
    returned2 = {it.article.id for it in items2}
    assert returned2 & seen == set()


def test_prefilter_vector_topk_excludes_ids_in_single_centroid_mode(
    components: Components,
) -> None:
    """Single-centroid mode: same two-call exclusion roundtrip."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    for i in range(20):
        _seed_article(
            components,
            aid=_aid(500 + i),
            status="pending",
            vector=_unit(i, axis=0, perturb=0.05),
        )
    items1, applied1 = prefilter_vector_topk(components, limit=5, since=None)
    assert applied1 == "vector_topk_single_centroid"
    seen = {it.article.id for it in items1}
    items2, _ = prefilter_vector_topk(components, limit=5, since=None, exclude_ids=seen)
    returned2 = {it.article.id for it in items2}
    assert returned2 & seen == set()


def test_prefilter_vector_topk_excludes_ids_in_fallback_history_mode(
    components: Components,
) -> None:
    """Fallback mode: list_by_status overfetch keeps `min(limit, pool_remainder)`."""
    for i in range(5):
        _seed_article(components, aid=_aid(i), status="interested", vector=_unit(i, axis=0))
    for i in range(20):
        _seed_article(
            components,
            aid=_aid(500 + i),
            status="pending",
            vector=_unit(i, axis=3),
            created_at=10 + i,
        )
    items1, applied1 = prefilter_vector_topk(components, limit=5, since=None)
    assert applied1 == "vector_topk_fallback_history"
    seen = {it.article.id for it in items1}
    assert len(items1) == 5
    items2, _ = prefilter_vector_topk(components, limit=5, since=None, exclude_ids=seen)
    returned2 = {it.article.id for it in items2}
    assert returned2 & seen == set()
    assert len(items2) == 5


def test_prefilter_vector_topk_excludes_anchor_forced_when_in_exclude_ids(
    components: Components,
) -> None:
    """REQ-1202: anchor exemption is from `limit`, not from identity."""
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    forced = _aid(500)
    anchor_vec = _unit(7, axis=7)
    _seed_article(components, aid=forced, status="pending", vector=anchor_vec)
    components.meta.add_anchor(
        text="t-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )
    items1, _ = prefilter_vector_topk(components, limit=10, since=None)
    assert forced in {it.article.id for it in items1}
    items2, _ = prefilter_vector_topk(components, limit=10, since=None, exclude_ids={forced})
    assert forced not in {it.article.id for it in items2}


def test_prefilter_vector_topk_anchor_surfaces_past_base_overfetch(
    components: Components,
) -> None:
    """Anchor-floor counterpart to the centroid overfetch test.

    `_collect_anchor_floor` issues `vector.search(anchor, k=base_overfetch)`
    per anchor. The base is `max(limit * 4, 1)`. We seed `base_overfetch + N`
    pending vectors all matching one anchor; after a first call captures the
    top `limit` matches, the second call's `exclude_ids` could knock out the
    top of LanceDB's per-anchor result. Anchor matches past `base_overfetch`
    survive only if `k` grew with `len(exclude_ids)`.
    """
    # Single-centroid path is enough — anchor logic is independent of mode.
    for i in range(HISTORY_THRESHOLD):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.01),
        )
    anchor_vec = _unit(0, axis=7)
    # limit=10 → base anchor overfetch = 40. Seed 80 anchor-matching pendings.
    matching_ids = [_aid(5000 + i) for i in range(80)]
    for aid in matching_ids:
        _seed_article(components, aid=aid, status="pending", vector=anchor_vec)
    components.meta.add_anchor(
        text="t-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=DIM,
        created_at=1,
    )

    # Call 1 captures up to `limit` anchor-forced matches (or more — the
    # anchor layer is exempt from `limit`, but with one anchor whose matches
    # are all identical the ordering picks an arbitrary prefix).
    items1, _ = prefilter_vector_topk(components, limit=10, since=None)
    seen = {it.article.id for it in items1}
    assert seen, "first call must return items"

    # Call 2 must surface anchor matches not in `seen`. Without the
    # `+ len(exclude_ids)` bump on the anchor-side overfetch, LanceDB's per-
    # anchor top-40 could be entirely in `seen`, and the anchor layer would
    # silently surface nothing.
    items2, _ = prefilter_vector_topk(components, limit=10, since=None, exclude_ids=seen)
    returned2_anchor = {
        it.article.id for it in items2 if it.matched_anchors and not it.is_exploration
    }
    assert returned2_anchor, (
        "anchor layer collapsed under deep exclude_ids — per-anchor overfetch "
        "did not compensate for the excluded prefix"
    )
    assert returned2_anchor.isdisjoint(seen)


def test_prefilter_vector_topk_centroid_surfaces_past_base_overfetch(
    components: Components,
) -> None:
    """RISK-1201 + reviewer C1: across an iteration that accumulates more
    excluded ids than the base per-cluster overfetch, the centroid layer must
    keep surfacing fresh candidates.

    `candidate_lists` is built once per call as `vector.search(centroid, k=overfetch)`.
    The base overfetch is `max(limit, per_cluster_alloc * 4, 1)`. As the
    recommender iterates, `exclude_ids` grows — eventually past the base
    overfetch — and the centroid layer collapses unless `k` grows with
    `len(exclude_ids)`. The reporter's 11-call / 530-item pass that motivated
    this plan is exactly this regime.
    """
    half = MULTIMODAL_HISTORY_THRESHOLD // 2
    for i in range(half):
        _seed_article(
            components,
            aid=_aid(i),
            status="interested",
            vector=_unit(i, axis=0, perturb=0.02),
        )
    for i in range(MULTIMODAL_HISTORY_THRESHOLD - half):
        _seed_article(
            components,
            aid=_aid(1000 + i),
            status="interested",
            vector=_unit(1000 + i, axis=7, perturb=0.02),
        )
    # 100 perfectly axis-aligned pendings per cluster — deep enough that
    # accumulating exclude_ids past the base overfetch (≤ 20 per cluster at
    # limit=4) takes ~5 iterations but the true pool is far from drained.
    for i in range(100):
        _seed_article(components, aid=_aid(5000 + i), status="pending", vector=_unit(0, axis=0))
    for i in range(100):
        _seed_article(components, aid=_aid(6000 + i), status="pending", vector=_unit(0, axis=7))

    limit = 4
    seen: set[str] = set()
    centroid_yield_per_call: list[int] = []
    # 8 iterations × limit 4 = 32 accumulated exclude_ids — well past the
    # base per-cluster overfetch.
    for _ in range(8):
        items, applied = prefilter_vector_topk(
            components, limit=limit, since=None, exclude_ids=seen
        )
        assert applied == "vector_topk_clusters"
        batch_ids = {it.article.id for it in items}
        # Each call yields fresh ids only.
        assert batch_ids.isdisjoint(seen)
        seen.update(batch_ids)
        centroid_yield_per_call.append(
            sum(1 for it in items if it.cluster_id is not None and not it.is_exploration)
        )
    # The centroid layer kept contributing in late iterations — if the bug
    # were present, the final iterations would be exploration-only and the
    # tail of `centroid_yield_per_call` would be zeros.
    assert centroid_yield_per_call[-1] > 0, (
        f"centroid layer collapsed in late iterations: yields={centroid_yield_per_call}"
    )

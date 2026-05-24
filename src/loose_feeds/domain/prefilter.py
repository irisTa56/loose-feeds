"""Pre-filter strategies for the MCP `list_pending_articles` tool.

This module owns the `vector_topk` strategy. The single entry point is
`prefilter_vector_topk`, which returns three disjoint sets in this order
(PAT-803):

1. anchor_forced — pending items whose cosine similarity to any operator-
   curated anchor exceeds `ANCHOR_THRESHOLD_SIMILARITY` (recall safety net).
   Active in all three cold-start modes — fallback_history is also subject
   to a filter (`list_by_status(limit=limit)` truncates by ingest order,
   `created_at ASC` so the window holds the OLDEST pending rows) so anchor
   matches outside that window need the same rescue path as in the
   centroid modes.
2. centroid_selected — top-N from k cluster centroids over the `interested`
   vectors, allocated proportionally by cluster size.
3. exploration — uniform sample from the remaining pending pool (recall
   regression observation, doubling as PRD §7 random-bypass). Omitted in
   `fallback_history` mode where the pool is already centroid-unbiased.

Every returned `PrefilterItem` carries triage metadata (`cluster_id`,
`centroid_distance`, `nearest_interested_distance`, `matched_anchors`,
`is_exploration`) so a profile-aware recommender can order
`get_article_content` calls cheaply.

The `PrefilterApplied` Literal communicates cold-start gradation:
- `vector_topk_clusters`: interested ≥ `MULTIMODAL_HISTORY_THRESHOLD`, k-means path.
- `vector_topk_single_centroid`: `HISTORY_THRESHOLD ≤ interested < MULTIMODAL_HISTORY_THRESHOLD`, single-mean path.
- `vector_topk_fallback_history`: interested < `HISTORY_THRESHOLD`, unfiltered pending.
"""

from __future__ import annotations

from collections.abc import Set as AbstractSet
from dataclasses import dataclass
from typing import Literal

import numpy as np

from loose_feeds.domain.components import Components
from loose_feeds.store.sqlite import Article

# Below this many `interested` interactions, the centroid is more noise than
# signal — fall back to the unfiltered pending list. Tunable per PRD §8 OQ.
HISTORY_THRESHOLD: int = 20

# Initial cluster count for the multi-modal path. Range 3–5 per PRD §8 OQ;
# raise after a week of operation if observed cluster purity is low.
CLUSTER_COUNT: int = 3

# Fraction of `limit` reserved for the uniformly-sampled exploration budget
# (PRD §5.2 Phase 2 + §7 random-bypass unification). Tunable per PRD §8 OQ.
EXPLORATION_RATIO: float = 0.15

# Gate above which the multi-modal k-means path runs. Derived from
# `CLUSTER_COUNT * HISTORY_THRESHOLD` rather than introduced as a separate
# constant — keeps the two thresholds in sync if either is tuned (REQ-804).
MULTIMODAL_HISTORY_THRESHOLD: int = CLUSTER_COUNT * HISTORY_THRESHOLD

# An article is force-inserted into the result when its cosine similarity to
# any anchor exceeds this floor. ANCHOR_THRESHOLD_DISTANCE = 1 - similarity
# is the form LanceDB returns under the `metric("cosine")` pin
# (CON-706 in `vector.py`).
ANCHOR_THRESHOLD_SIMILARITY: float = 0.5
ANCHOR_THRESHOLD_DISTANCE: float = 1.0 - ANCHOR_THRESHOLD_SIMILARITY

# Seed for the k-means RNG. Fixed across process restarts so cluster ids are
# stable as long as the interested set has not changed (CON-804).
_KMEANS_SEED: int = 0
_KMEANS_MAX_ITER: int = 50
_KMEANS_TOL: float = 1e-4

PrefilterApplied = Literal[
    "vector_topk_clusters",
    "vector_topk_single_centroid",
    "vector_topk_fallback_history",
]


@dataclass(frozen=True)
class PrefilterItem:
    """One returned candidate plus the triage metadata REQ-810 surfaces.

    `matched_anchors` is a tuple so `frozen=True` is structurally honoured:
    consumers cannot mutate the list of anchor texts they observe.
    """

    article: Article
    cluster_id: int | None
    centroid_distance: float | None
    nearest_interested_distance: float | None
    matched_anchors: tuple[str, ...]
    is_exploration: bool


@dataclass(frozen=True)
class CentroidPayload:
    """Cached output of `_compute_centroid_payload`.

    `interested_vectors` is populated whenever the interested set is non-empty
    regardless of mode — this is what lets `nearest_interested_distance` work
    in the cold-start `fallback_history` path (REQ-808 / REQ-809).
    """

    mode: Literal["clusters", "single", "fallback_history"]
    centroids: list[list[float]]
    assignment: list[int]
    interested_vectors: list[list[float]]


# ---------------------------------------------------------------------------
# k-means: k-means++ init + Lloyd iterations on L2-normalized cosine geometry
# ---------------------------------------------------------------------------


def _kmeans_plusplus_init(vectors: np.ndarray, k: int, rng: np.random.Generator) -> np.ndarray:
    """Distance-weighted seeding (Arthur & Vassilvitskii 2007).

    Under CON-803, `vectors` is L2-normalized so cosine distance is
    `1 - vectors @ centroid`. Returns a `(k, dim)` array of initial centroids.
    """
    n = vectors.shape[0]
    centroids = np.empty((k, vectors.shape[1]), dtype=vectors.dtype)
    # Pick the first centroid uniformly at random.
    first_idx = int(rng.integers(0, n))
    centroids[0] = vectors[first_idx]
    # Squared cosine distance to the nearest existing centroid.
    closest_sq = (1.0 - vectors @ centroids[0]) ** 2
    for i in range(1, k):
        total = float(closest_sq.sum())
        if total <= 0.0:
            # Degenerate — every point coincides with an existing centroid.
            # Fall back to a uniform pick; further iterations of Lloyd will
            # converge with empty-cluster repair handling the rest.
            idx = int(rng.integers(0, n))
        else:
            probs = closest_sq / total
            idx = int(rng.choice(n, p=probs))
        centroids[i] = vectors[idx]
        new_dist_sq = (1.0 - vectors @ centroids[i]) ** 2
        closest_sq = np.minimum(closest_sq, new_dist_sq)
    return centroids


def _lloyd_iterations(
    vectors: np.ndarray,
    centroids: np.ndarray,
    max_iter: int = _KMEANS_MAX_ITER,
    tol: float = _KMEANS_TOL,
) -> tuple[np.ndarray, np.ndarray]:
    """Standard Lloyd updates with empty-cluster repair (REQ-803 / CON-802).

    Distance is cosine (`1 - dot`) under CON-803. Convergence: max centroid
    shift below `tol`. Empty-cluster repair: re-seed an empty cluster's
    centroid from the assigned point currently farthest from its own cluster
    centroid (without this, downstream vector search against an undefined
    centroid is meaningless near the `MULTIMODAL_HISTORY_THRESHOLD` edge).
    """
    k = centroids.shape[0]
    n = vectors.shape[0]
    assignment = np.zeros(n, dtype=np.int64)
    for _ in range(max_iter):
        # (n, k) cosine distance.
        distances = 1.0 - vectors @ centroids.T
        assignment = np.argmin(distances, axis=1)

        # First pass: compute means against the frozen `assignment` snapshot.
        # Empty clusters get a placeholder we overwrite below. Critically, we
        # do NOT mutate `assignment` during this pass — doing so would make
        # later clusters' `members` views inconsistent with their own slice
        # of the original assignment and silently drop points from their mean.
        new_centroids = np.empty_like(centroids)
        empty_clusters: list[int] = []
        for c in range(k):
            members = vectors[assignment == c]
            if members.shape[0] == 0:
                empty_clusters.append(c)
            else:
                new_centroids[c] = members.mean(axis=0)

        # Second pass: repair empties by re-seeding from points farthest from
        # their currently-assigned centroid. The next Lloyd iteration's
        # assignment step will pull those points (and possibly others) into
        # the repaired clusters — no manual reassignment needed.
        if empty_clusters:
            per_point_dist = distances[np.arange(n), assignment].copy()
            for c in empty_clusters:
                worst_idx = int(np.argmax(per_point_dist))
                new_centroids[c] = vectors[worst_idx]
                # Block this point from being chosen again as the seed for
                # another empty cluster in this iteration.
                per_point_dist[worst_idx] = -np.inf

        # Re-normalize centroids back onto the unit sphere so cosine distance
        # in the next iteration stays consistent with the input geometry.
        norms = np.linalg.norm(new_centroids, axis=1, keepdims=True)
        norms = np.where(norms == 0.0, 1.0, norms)
        new_centroids = new_centroids / norms

        shift = float(np.max(1.0 - np.sum(new_centroids * centroids, axis=1)))
        centroids = new_centroids
        if shift < tol:
            break
    # Recompute final assignment against converged centroids.
    distances = 1.0 - vectors @ centroids.T
    assignment = np.argmin(distances, axis=1)
    return centroids, assignment


def _reorder_clusters_by_size(
    centroids: np.ndarray, assignment: np.ndarray
) -> tuple[np.ndarray, np.ndarray]:
    """Assign cluster ids in descending cluster size (CON-804).

    Tiebreaker for equal sizes: ascending lexicographic order of the centroid
    coordinate tuple. Deterministic without prior payload state.
    """
    k = centroids.shape[0]
    sizes = np.bincount(assignment, minlength=k)

    def _sort_key(c: int) -> tuple[int, tuple[float, ...]]:
        return (-int(sizes[c]), tuple(float(x) for x in centroids[c]))

    order = sorted(range(k), key=_sort_key)
    # Map old cluster id -> new cluster id.
    remap = np.empty(k, dtype=np.int64)
    for new_id, old_id in enumerate(order):
        remap[old_id] = new_id
    new_centroids = centroids[order]
    new_assignment = remap[assignment]
    return new_centroids, new_assignment


# ---------------------------------------------------------------------------
# Centroid payload computation
# ---------------------------------------------------------------------------


def _compute_centroid_payload(components: Components) -> CentroidPayload:
    """Compute the centroid payload for the current `interested` set.

    Three-mode gradation per REQ-802 / REQ-809:
    - Empty interested → `fallback_history` with empty `interested_vectors`.
    - 0 < interested < `HISTORY_THRESHOLD` → `fallback_history` with the
      loaded vectors (still feeds `nearest_interested_distance` per REQ-808).
    - `HISTORY_THRESHOLD ≤ interested < MULTIMODAL_HISTORY_THRESHOLD` →
      `single` mode, one centroid = mean.
    - Else → `clusters` mode, k-means++ + Lloyd, reordered by size.
    """
    interested = components.meta.list_by_status("interested")
    if not interested:
        return CentroidPayload(
            mode="fallback_history",
            centroids=[],
            assignment=[],
            interested_vectors=[],
        )

    ids = [a.id for a in interested]
    by_id = components.vector.get_vectors(ids)
    # Missing vectors (cross-store drift) are dropped silently; the gates
    # below still apply against the live count.
    vectors = [by_id[i] for i in ids if i in by_id]

    if len(vectors) < HISTORY_THRESHOLD:
        return CentroidPayload(
            mode="fallback_history",
            centroids=[],
            assignment=[],
            interested_vectors=vectors,
        )

    if len(vectors) < MULTIMODAL_HISTORY_THRESHOLD:
        arr = np.asarray(vectors, dtype=np.float32)
        mean_vec = arr.mean(axis=0)
        norm = float(np.linalg.norm(mean_vec))
        if norm > 0.0:
            mean_vec = mean_vec / norm
        return CentroidPayload(
            mode="single",
            centroids=[mean_vec.astype(np.float32).tolist()],
            assignment=[0] * len(vectors),
            interested_vectors=vectors,
        )

    arr = np.asarray(vectors, dtype=np.float32)
    rng = np.random.default_rng(_KMEANS_SEED)
    initial = _kmeans_plusplus_init(arr, CLUSTER_COUNT, rng)
    final_centroids, assignment = _lloyd_iterations(arr, initial)
    final_centroids, assignment = _reorder_clusters_by_size(final_centroids, assignment)
    return CentroidPayload(
        mode="clusters",
        centroids=[c.astype(np.float32).tolist() for c in final_centroids],
        assignment=[int(x) for x in assignment],
        interested_vectors=vectors,
    )


# ---------------------------------------------------------------------------
# Per-cluster limit allocation
# ---------------------------------------------------------------------------


def _allocate_per_cluster(cluster_sizes: list[int], total: int) -> list[int]:
    """Proportional allocation with fractional-remainder distribution.

    Floor-divide proportional allocation; distribute positive remainder by
    decreasing fractional part, breaking ties toward the smaller cluster id
    (REQ-805 + TASK-819 example `[4,4,2]` total=11 → `[5,4,2]`).

    Boundaries: `total == 0` returns all zeros; `total < len(cluster_sizes)`
    returns one slot to each of the `total` largest clusters.
    """
    k = len(cluster_sizes)
    if k == 0 or total <= 0:
        return [0] * k

    pool = sum(cluster_sizes)
    if pool <= 0:
        return [0] * k

    if total < k:
        # One slot to each of the `total` largest clusters (ties broken toward
        # smaller cluster id via stable sort).
        order = sorted(range(k), key=lambda i: (-cluster_sizes[i], i))
        out = [0] * k
        for i in order[:total]:
            out[i] = 1
        return out

    raw = [total * n / pool for n in cluster_sizes]
    floors = [int(r) for r in raw]
    used = sum(floors)
    remainder = total - used
    if remainder > 0:
        # Sort indices by (-fractional_part, cluster_id) so larger fractional
        # parts win and ties go to the smaller id.
        fractional = [(raw[i] - floors[i], i) for i in range(k)]
        fractional.sort(key=lambda t: (-t[0], t[1]))
        for _frac, idx in fractional[:remainder]:
            floors[idx] += 1
    return floors


# ---------------------------------------------------------------------------
# Centroid set selection
# ---------------------------------------------------------------------------


def _select_centroid_set(
    components: Components,
    payload: CentroidPayload,
    *,
    limit: int,
    since: int | None,
    exclude_ids: set[str],
    judged_only: bool = False,
) -> tuple[list[tuple[Article, int, float]], int]:
    """Return `(triples, slack)` where each triple is
    `(article, cluster_id, centroid_distance)` and `slack` is unfilled slots.

    For `mode="single"` allocation is `[limit]`. For `mode="clusters"`
    allocation is proportional to cluster size (REQ-805). Within-cluster
    dedupe is by membership-by-construction (per cluster's own search); cross-
    cluster dedupe assigns a multi-matching article to the cluster whose
    centroid is closer. Items in `exclude_ids` (anchor matches) are skipped so
    the centroid_selected ∩ anchor_forced invariant from PAT-803 holds.

    Slack: a cluster may underfill when its per-cluster pending pool is
    exhausted by status / since / exclude_ids filters. One redistribution
    pass forwards slack across clusters that still have headroom; any
    remaining slack is returned to the caller for the exploration budget.
    """
    if limit <= 0 or not payload.centroids:
        return ([], 0)

    cluster_count = len(payload.centroids)
    if payload.mode == "single":
        # Single mode has exactly one cluster spanning all interested vectors;
        # the size value only matters as the input weight to allocation, which
        # for a single cluster trivially yields `[limit]`.
        cluster_sizes = [len(payload.interested_vectors)]
    else:
        cluster_sizes = [0] * cluster_count
        for c in payload.assignment:
            cluster_sizes[c] += 1

    allocation = _allocate_per_cluster(cluster_sizes, limit)

    # Per-cluster ranked candidate lists (lazy; we only scan as many as the
    # allocation needs, but always over-fetch so small clusters have a deep
    # enough pool).
    candidate_lists: list[list[tuple[str, float]]] = []
    for c in range(cluster_count):
        per_cluster_alloc = allocation[c]
        # `overfetch = max(limit, per_cluster_allocation * 4)` per REQ-805,
        # extended by `len(exclude_ids)` (REQ-1206 / RISK-1201). Without this,
        # an `exclude_ids` set deeper than the base overfetch could wipe every
        # candidate from a cluster's list and leave slack redistribution with
        # nothing to redistribute — `candidate_lists` is built once and the
        # second pass at `_take_allocated` re-walks the same prefix.
        overfetch = max(limit, per_cluster_alloc * 4, 1) + len(exclude_ids)
        candidate_lists.append(components.vector.search(payload.centroids[c], k=overfetch))

    # Per-article best (closest) cluster assignment across the candidate
    # lists, so an article only counts toward one cluster.
    best_cluster: dict[str, tuple[int, float]] = {}
    for c, candidates in enumerate(candidate_lists):
        for aid, dist in candidates:
            current = best_cluster.get(aid)
            if current is None or dist < current[1]:
                best_cluster[aid] = (c, dist)

    # Run a first pass with the proportional allocation.
    triples, used_per_cluster, taken_ids = _take_allocated(
        candidate_lists,
        best_cluster,
        allocation,
        components=components,
        since=since,
        exclude_ids=exclude_ids,
        judged_only=judged_only,
    )

    # Redistribute slack (REQ-805 slack handling).
    slack = sum(allocation) - sum(used_per_cluster)
    if slack > 0:
        remaining_capacity = [
            max(0, sum(1 for aid, _d in candidate_lists[c] if aid not in taken_ids))
            for c in range(cluster_count)
        ]
        # For redistribution, allocate the slack across clusters that still
        # have candidates, weighted by their original sizes.
        redistribution_sizes = [
            cluster_sizes[c] if remaining_capacity[c] > 0 else 0 for c in range(cluster_count)
        ]
        extra_alloc = _allocate_per_cluster(redistribution_sizes, slack)
        more_triples, more_used, taken_ids = _take_allocated(
            candidate_lists,
            best_cluster,
            extra_alloc,
            components=components,
            since=since,
            exclude_ids=exclude_ids | taken_ids,
            seen_ids=taken_ids,
            judged_only=judged_only,
        )
        triples.extend(more_triples)
        slack = sum(extra_alloc) - sum(more_used)

    return (triples, slack)


def _take_allocated(
    candidate_lists: list[list[tuple[str, float]]],
    best_cluster: dict[str, tuple[int, float]],
    allocation: list[int],
    *,
    components: Components,
    since: int | None,
    exclude_ids: set[str],
    seen_ids: set[str] | None = None,
    judged_only: bool = False,
) -> tuple[list[tuple[Article, int, float]], list[int], set[str]]:
    """Walk each cluster's candidate list up to its allocation.

    Filters: status == 'pending', `created_at >= since` (REQ-812), id not in
    `exclude_ids`. Cross-cluster ownership via `best_cluster`: a candidate
    counts toward its closest cluster only.
    """
    triples: list[tuple[Article, int, float]] = []
    used = [0] * len(allocation)
    taken: set[str] = set(seen_ids) if seen_ids is not None else set()
    for c, candidates in enumerate(candidate_lists):
        target = allocation[c]
        if target <= 0:
            continue
        for aid, dist in candidates:
            if used[c] >= target:
                break
            if aid in taken or aid in exclude_ids:
                continue
            owner = best_cluster.get(aid)
            if owner is None or owner[0] != c:
                continue
            article = components.meta.get_article(aid)
            if article is None or article.status != "pending":
                continue
            if judged_only and article.interpreted_at is None:
                continue
            if since is not None and article.created_at < since:
                continue
            triples.append((article, c, float(dist)))
            taken.add(aid)
            used[c] += 1
    return triples, used, taken


# ---------------------------------------------------------------------------
# Anchor floor + matched_anchors map
# ---------------------------------------------------------------------------


def _collect_anchor_floor(
    components: Components,
    *,
    limit: int,
    since: int | None,
    exclude_ids: set[str],
    judged_only: bool = False,
) -> tuple[list[tuple[Article, list[str]]], dict[str, list[str]]]:
    """Return `(forced, matched_anchors_by_id)`.

    `forced` is one entry per pending article that crosses any anchor's
    threshold; the `matched_anchors` list per entry holds every anchor text
    whose similarity exceeds the floor (REQ-807 — surfacing is "which anchors
    match", not "which caused force-insertion").

    `matched_anchors_by_id` covers ALL pending items that matched any anchor,
    not only the forced ones, so cluster-selected / exploration items can
    look up their own anchor matches at assembly time.

    `exclude_ids` filters forced items by identity (REQ-1202). The PAT-803
    anchor exemption is from `limit` (size), not from identity — an id the
    caller has already processed in this session must not re-surface even if
    it would otherwise be force-inserted. The per-session semantic means an
    anchor match suppressed here re-surfaces unconditionally in the next
    session (which starts with `exclude_ids` empty), preserving REQ-705 /
    REQ-807 recall safety across the session boundary.
    """
    matched_anchors_by_id: dict[str, list[str]] = {}
    # Best-distance-per-article (across anchors) for ordering forced items.
    best_distance: dict[str, float] = {}

    # `overfetch` extended by `len(exclude_ids)` so anchor matches that would
    # have surfaced within the base window still surface after the caller's
    # accumulated set knocks out the top of LanceDB's per-anchor result. The
    # early-break at `distance >= ANCHOR_THRESHOLD_DISTANCE` bounds the actual
    # work — beyond-threshold candidates are not iterated.
    overfetch = max(limit * 4, 1) + len(exclude_ids)
    for anchor, anchor_vec in components.get_anchors():
        candidates = components.vector.search(anchor_vec, k=overfetch)
        for aid, distance in candidates:
            if distance >= ANCHOR_THRESHOLD_DISTANCE:
                # Sorted ascending; rest of this anchor is outside the floor.
                break
            matched_anchors_by_id.setdefault(aid, []).append(anchor.text)
            current = best_distance.get(aid)
            if current is None or distance < current:
                best_distance[aid] = distance

    # Filter to pending + since, build the forced list ordered by best
    # distance ascending (closest match first → strongest recall signal).
    forced: list[tuple[Article, list[str], float]] = []
    for aid, anchors in matched_anchors_by_id.items():
        if aid in exclude_ids:
            continue
        article = components.meta.get_article(aid)
        if article is None or article.status != "pending":
            continue
        if judged_only and article.interpreted_at is None:
            continue
        if since is not None and article.created_at < since:
            continue
        forced.append((article, anchors, best_distance[aid]))
    forced.sort(key=lambda t: t[2])
    forced_clean = [(a, anchors) for a, anchors, _d in forced]
    return forced_clean, matched_anchors_by_id


# ---------------------------------------------------------------------------
# Exploration sampling
# ---------------------------------------------------------------------------


def _sample_exploration(
    components: Components,
    *,
    taken_ids: set[str],
    budget: int,
    since: int | None,
    rng: np.random.Generator,
    judged_only: bool = False,
) -> list[Article]:
    """Uniform sample without replacement from `pending - taken_ids`.

    Honours `since` with the same `created_at >= since` semantic as
    `MetadataStore.list_by_status` (REQ-812). Silently truncates when the
    pool is smaller than `budget` (CON-805); the recommender observes the
    actual delivered exploration count via `is_exploration=True` items.
    """
    if budget <= 0:
        return []
    if judged_only:
        pool = components.meta.list_pending_judged(limit=None, since=since)
    else:
        pool = components.meta.list_by_status("pending", limit=None, since=since)
    candidates = [a for a in pool if a.id not in taken_ids]
    if not candidates:
        return []
    n = min(budget, len(candidates))
    chosen_idx = rng.choice(len(candidates), size=n, replace=False)
    return [candidates[int(i)] for i in chosen_idx]


# ---------------------------------------------------------------------------
# Nearest-interested distance
# ---------------------------------------------------------------------------


def _nearest_interested_distances(
    candidate_ids: list[str],
    components: Components,
    payload: CentroidPayload,
) -> dict[str, float | None]:
    """Minimum cosine distance per candidate to any vector in the interested
    set (REQ-808).

    Reuses `payload.interested_vectors` so no second `vector.get_vectors`
    query for interested items. Computed via a single matmul + min under
    CON-803 (vectors are L2-normalized). If `interested_vectors` is empty,
    every candidate maps to `None`. Candidates missing from the vector store
    (cross-store drift) map to `None`.
    """
    if not candidate_ids:
        return {}
    if not payload.interested_vectors:
        return {aid: None for aid in candidate_ids}

    by_id = components.vector.get_vectors(candidate_ids)
    interested = np.asarray(payload.interested_vectors, dtype=np.float32)
    out: dict[str, float | None] = {}
    present_ids: list[str] = []
    present_vecs: list[list[float]] = []
    for aid in candidate_ids:
        vec = by_id.get(aid)
        if vec is None:
            out[aid] = None
        else:
            present_ids.append(aid)
            present_vecs.append(vec)
    if present_ids:
        arr = np.asarray(present_vecs, dtype=np.float32)
        # (n_candidates, n_interested) cosine distance.
        distances = 1.0 - arr @ interested.T
        mins = distances.min(axis=1)
        for aid, d in zip(present_ids, mins, strict=True):
            out[aid] = float(d)
    return out


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def prefilter_vector_topk(
    components: Components,
    *,
    limit: int,
    since: int | None,
    exclude_ids: AbstractSet[str] | None = None,
    judged_only: bool = False,
) -> tuple[list[PrefilterItem], PrefilterApplied]:
    """Single entry point for the `vector_topk` MCP strategy.

    Algorithm (PAT-803 ordering):

    1. Resolve `payload = components.get_centroid()`.
    2. `fallback_history` branch: anchor_forced items go in first (the
       `list_by_status(limit=limit)` call orders `created_at ASC, id ASC`,
       so the top-`limit` window is the OLDEST pending rows — anchor
       matches with `created_at` past that window would otherwise be
       dropped), then the remaining `limit - len(forced)` slots are filled
       from the pending pool with forced ids excluded.
       `nearest_interested_distance` is populated when interested is
       non-empty (REQ-808 cold-start coverage). Exploration is omitted in
       this mode: the pool itself is already centroid-unbiased so the
       recall-regression safety net has nothing to guard against.
    3. Else: compute exploration_budget, anchor_floor (forced + map),
       centroid_set with remaining budget, exploration sample over the
       complement, and assemble the response in order
       anchor_forced → centroid_selected → exploration.

    Response-shape asymmetry: only this tool's response carries the per-item
    triage metadata (REQ-811). `get_user_history` / `search_articles` keep
    the bare-article shape because the metadata is the prefilter contract,
    not the article contract. The exploration budget is silently truncated
    when the unselected pool is undersized — the recommender must read
    actual `is_exploration=true` counts to learn the delivered size
    (GUD-801).

    Size invariant: anchor_forced is the only contributor exempt from
    `limit` (PAT-803 recall safety). Exploration is clamped so
    `len(centroid_selected) + len(exploration) ≤ max(0, limit - len(forced))`;
    total response size is therefore `≤ max(limit, len(forced))`.

    `exclude_ids` (REQ-1200 / REQ-1206) shrinks the candidate pool *before*
    each layer ranks (PAT-1200) — every returned item's `id` is guaranteed
    absent from the set. Applied uniformly across all three modes and across
    the anchor layer (identity ≠ size exemption, REQ-1202). The per-session
    semantic is the caller's contract: the recommender accumulates ids across
    a triage pass and starts empty at the next pass.
    """
    client_exclude_ids: set[str] = set(exclude_ids or ())
    payload = components.get_centroid()

    # Pick the strategy label from the payload mode so a `limit <= 0` caller
    # still gets the cold-start signal it would have gotten at `limit > 0`.
    applied: PrefilterApplied
    if payload.mode == "fallback_history":
        applied = "vector_topk_fallback_history"
    elif payload.mode == "clusters":
        applied = "vector_topk_clusters"
    else:
        applied = "vector_topk_single_centroid"

    if limit <= 0:
        return ([], applied)

    # --- fallback_history branch -----------------------------------------
    if payload.mode == "fallback_history":
        forced_pairs, matched_anchors_by_id = _collect_anchor_floor(
            components,
            limit=limit,
            since=since,
            exclude_ids=client_exclude_ids,
            judged_only=judged_only,
        )
        forced_ids = {a.id for a, _anchors in forced_pairs}
        # Remaining budget for the ingest-order pool fill. `list_by_status`
        # orders `created_at ASC, id ASC` (see `MetadataStore.list_by_status`)
        # so the top-`limit` window is the OLDEST pending rows — anchor
        # matches whose `created_at` falls past that window are dropped
        # unless force-insertion rescues them. `forced` is the only
        # contributor allowed to push total above `limit` (PAT-803), so the
        # rest is clamped to `limit - len(forced)`. Overfetch by
        # `len(forced_ids)` so that even if every forced row also happens to
        # sit inside the ingest-order window we still land `remaining`
        # non-forced rows.
        remaining = max(0, limit - len(forced_pairs))
        # Overfetch by `len(forced_ids) + len(client_exclude_ids)` so even if
        # every excluded id sits inside the oldest-`remaining` ingest-order
        # window, the post-filter slice still yields `remaining` rows whenever
        # the true pending pool is large enough. When the pool is smaller, the
        # response naturally falls below `limit` — REQ-1204's termination
        # signal.
        if judged_only:
            pool = components.meta.list_pending_judged(
                limit=remaining + len(forced_ids) + len(client_exclude_ids),
                since=since,
            )
        else:
            pool = components.meta.list_by_status(
                "pending",
                limit=remaining + len(forced_ids) + len(client_exclude_ids),
                since=since,
            )
        rest = [a for a in pool if a.id not in forced_ids and a.id not in client_exclude_ids][
            :remaining
        ]

        all_ids = [a.id for a, _ in forced_pairs] + [a.id for a in rest]
        nid_map = _nearest_interested_distances(all_ids, components, payload)
        items: list[PrefilterItem] = []
        for article, anchors in forced_pairs:
            items.append(
                PrefilterItem(
                    article=article,
                    cluster_id=None,
                    centroid_distance=None,
                    nearest_interested_distance=nid_map.get(article.id),
                    matched_anchors=tuple(anchors),
                    is_exploration=False,
                )
            )
        for article in rest:
            items.append(
                PrefilterItem(
                    article=article,
                    cluster_id=None,
                    centroid_distance=None,
                    nearest_interested_distance=nid_map.get(article.id),
                    matched_anchors=tuple(matched_anchors_by_id.get(article.id, [])),
                    is_exploration=False,
                )
            )
        return (items, applied)

    # --- single / clusters branch ----------------------------------------
    forced_pairs, matched_anchors_by_id = _collect_anchor_floor(
        components,
        limit=limit,
        since=since,
        exclude_ids=client_exclude_ids,
        judged_only=judged_only,
    )
    forced_ids = {a.id for a, _anchors in forced_pairs}

    # Clamp exploration so anchor_forced is the only contributor allowed to
    # push total above `limit` (PAT-803). Without this, a wide anchor floor
    # plus a fixed `round(limit * EXPLORATION_RATIO)` exploration slot would
    # silently inflate the response past `limit` even when centroid_budget
    # is already clamped to zero.
    nominal_exploration = int(round(limit * EXPLORATION_RATIO))
    exploration_budget = max(0, min(nominal_exploration, limit - len(forced_pairs)))

    centroid_budget = max(0, limit - exploration_budget - len(forced_pairs))
    centroid_triples, slack = _select_centroid_set(
        components,
        payload,
        limit=centroid_budget,
        since=since,
        exclude_ids=forced_ids | client_exclude_ids,
        judged_only=judged_only,
    )
    centroid_ids = {a.id for a, _c, _d in centroid_triples}

    taken_for_exploration = forced_ids | centroid_ids | client_exclude_ids
    exploration_articles = _sample_exploration(
        components,
        taken_ids=taken_for_exploration,
        budget=exploration_budget + slack,
        since=since,
        rng=np.random.default_rng(),
        judged_only=judged_only,
    )

    all_ids = (
        [a.id for a, _anchors in forced_pairs]
        + [a.id for a, _c, _d in centroid_triples]
        + [a.id for a in exploration_articles]
    )
    nid_map = _nearest_interested_distances(all_ids, components, payload)

    items: list[PrefilterItem] = []
    for article, anchors in forced_pairs:
        items.append(
            PrefilterItem(
                article=article,
                cluster_id=None,
                centroid_distance=None,
                nearest_interested_distance=nid_map.get(article.id),
                matched_anchors=tuple(anchors),
                is_exploration=False,
            )
        )
    for article, cluster_id, distance in centroid_triples:
        items.append(
            PrefilterItem(
                article=article,
                cluster_id=cluster_id,
                centroid_distance=distance,
                nearest_interested_distance=nid_map.get(article.id),
                matched_anchors=tuple(matched_anchors_by_id.get(article.id, [])),
                is_exploration=False,
            )
        )
    for article in exploration_articles:
        items.append(
            PrefilterItem(
                article=article,
                cluster_id=None,
                centroid_distance=None,
                nearest_interested_distance=nid_map.get(article.id),
                matched_anchors=tuple(matched_anchors_by_id.get(article.id, [])),
                is_exploration=True,
            )
        )

    return (items, applied)

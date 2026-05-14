"""Pre-filter strategies for the MCP `list_pending_articles` tool.

This module owns the `vector_topk` strategy: rank pending articles by cosine
similarity to the positive-interest centroid, and force-insert any pending
article that matches an operator-curated anchor above a similarity floor.

The single entry point is `prefilter_vector_topk`. Constants
(`HISTORY_THRESHOLD`, `ANCHOR_THRESHOLD_SIMILARITY`) are module-level so they
can be tuned without touching call sites.
"""

from __future__ import annotations

from typing import Literal

import numpy as np

from loose_feeds.domain.components import Components
from loose_feeds.store.sqlite import Article

# Below this many `interested` interactions, the centroid is more noise than
# signal — fall back to the unfiltered pending list. The constant is tunable
# per PRD §8 OQ; raise it if false-positive top-N rate becomes noisy in
# operation.
HISTORY_THRESHOLD: int = 20

# An article is force-inserted into the result when its cosine similarity to
# any anchor exceeds this floor. ANCHOR_THRESHOLD_DISTANCE = 1 - similarity
# is the form LanceDB returns under the `metric("cosine")` pin
# (CON-706 in `vector.py`).
ANCHOR_THRESHOLD_SIMILARITY: float = 0.5
ANCHOR_THRESHOLD_DISTANCE: float = 1.0 - ANCHOR_THRESHOLD_SIMILARITY

PrefilterApplied = Literal["vector_topk_centroid", "vector_topk_fallback_history"]


def _compute_centroid(components: Components) -> list[float] | None:
    """Return the mean of `interested` article vectors, or None if too few.

    "Too few" is `< HISTORY_THRESHOLD`. The centroid is computed lazily from
    SQLite + LanceDB on every cache miss; the caller (`Components.get_centroid`)
    memoizes the result behind a `threading.Lock`.
    """
    interested = components.meta.list_by_status("interested")
    if len(interested) < HISTORY_THRESHOLD:
        return None
    ids = [a.id for a in interested]
    by_id = components.vector.get_vectors(ids)
    # Missing vectors are rare (would indicate a cross-store drift) but the
    # mean is well-defined as long as at least one vector is present. If the
    # entire batch is missing we have no signal — treat as below-threshold.
    vectors = [by_id[i] for i in ids if i in by_id]
    if len(vectors) < HISTORY_THRESHOLD:
        return None
    arr = np.asarray(vectors, dtype=np.float32)
    return np.mean(arr, axis=0).tolist()


def prefilter_vector_topk(
    components: Components,
    *,
    limit: int,
    since: int | None,
) -> tuple[list[Article], PrefilterApplied]:
    """Rank pending articles by centroid similarity, with an anchor-floor union.

    Algorithm (REQ-704 / REQ-705):

    1. Compute the positive-interest centroid (cached on `Components`).
       If `interested` history is below `HISTORY_THRESHOLD`, return the
       unfiltered pending list — the centroid would be noise-dominated, and
       making this fallback observable to the recommender (via the second
       tuple element) lets it adjust prompt budget.
    2. Retrieve `limit * 4` candidates from LanceDB ranked by cosine distance
       to the centroid (over-fetch covers the sparse-pending case described
       in `domain/search.py`'s PAT-005), then post-filter to `status =
       'pending'` and `created_at > since`. The first `limit` survivors form
       the centroid set.
    3. For each cached anchor, retrieve `limit * 4` candidates by cosine
       distance to the anchor's embedding; collect pending articles whose
       distance is below `ANCHOR_THRESHOLD_DISTANCE`. Across anchors take the
       union (an article matching ANY anchor is included — PRD §5.2 "max
       over anchors, not sum"). Articles already in the centroid set are NOT
       duplicated; the anchor floor only ADDS, never re-ranks (PRD §5.2
       "floor, not boost").
    4. Return `(anchor_forced ++ centroid_remaining, "vector_topk_centroid")`.
       Anchor-forced articles come first so a caller that truncates still
       preserves the recall-safety semantic.
    """
    if limit <= 0:
        return ([], "vector_topk_centroid")

    centroid = components.get_centroid()
    if centroid is None:
        return (
            components.meta.list_by_status("pending", limit=limit, since=since),
            "vector_topk_fallback_history",
        )

    # --- Centroid set ---
    overfetch = limit * 4
    centroid_candidates = components.vector.search(centroid, k=overfetch)
    centroid_articles: list[Article] = []
    centroid_ids: set[str] = set()
    for aid, _distance in centroid_candidates:
        article = components.meta.get_article(aid)
        if article is None or article.status != "pending":
            continue
        # `since` is an inclusive lower bound, matching `MetadataStore.list_by_status`
        # so the centroid and fallback paths return the same boundary rows.
        if since is not None and article.created_at < since:
            continue
        centroid_articles.append(article)
        centroid_ids.add(article.id)
        if len(centroid_articles) >= limit:
            break

    # --- Anchor-floor set ---
    forced: list[Article] = []
    forced_ids: set[str] = set()
    for _anchor, anchor_vec in components.get_anchors():
        anchor_candidates = components.vector.search(anchor_vec, k=overfetch)
        for aid, distance in anchor_candidates:
            if distance >= ANCHOR_THRESHOLD_DISTANCE:
                # Candidates come back sorted by ascending distance; once we
                # cross the floor, the rest of this anchor's list is also
                # outside the floor.
                break
            if aid in centroid_ids or aid in forced_ids:
                continue
            article = components.meta.get_article(aid)
            if article is None or article.status != "pending":
                continue
            if since is not None and article.created_at <= since:
                continue
            forced.append(article)
            forced_ids.add(article.id)

    return (forced + centroid_articles, "vector_topk_centroid")

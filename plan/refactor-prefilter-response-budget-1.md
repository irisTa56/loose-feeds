---
goal: Bound the `list_pending_articles` MCP response size by capping the anchor-forced layer to `ceil(limit * ANCHOR_FORCE_RATIO)` and trimming `summary` from the listing-specific per-item projection.
version: 1.0
date_created: 2026-05-18
owner: irisTa56
status: 'Planned'
tags: ['refactor', 'mcp', 'prefilter', 'response-size']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

A recent recommender pass exceeded the MCP tool response budget: `list_pending_articles(limit=200)` returned 386K characters and forced a retry at `limit=30`. The retry surfaced a second failure — 38 anchor-forced items came back, leaving zero budget for the centroid / exploration layers, so triage ran on the anchor layer only.

Two distinct symptoms share one design property — the prefilter's response is not bounded predictably. Symptom A (layer starvation) is bounded item count; symptom B (byte overflow) is bounded byte count per item. The fixes are independent (the anchor cap addresses A; the projection trim addresses B) and are bundled because shipping only one leaves the other failure mode active and because both edit the same MCP response contract (REQ-810 / REQ-811).

Pagination is rejected because the prefilter's exploration layer is an unseeded random sample, so consecutive pages cannot be made stable without state the FastMCP-mounted server does not carry.

## 1. Requirements & Constraints

- **REQ-1100**: `prefilter_vector_topk` MUST cap the anchor-forced layer to `ceil(limit * ANCHOR_FORCE_RATIO)` items where `ANCHOR_FORCE_RATIO: float = 0.5` is a new module-level constant in `src/loose_feeds/domain/prefilter.py`. Truncation applies to the best-distance-ascending list produced by `_collect_anchor_floor`, so kept anchors are the closest matches and discarded ones are the weakest.
- **REQ-1101**: The cap MUST be applied in BOTH branches of `prefilter_vector_topk` — the `fallback_history` branch ([src/loose_feeds/domain/prefilter.py:675-724](../src/loose_feeds/domain/prefilter.py#L675-L724)) and the `clusters` / `single` branch ([src/loose_feeds/domain/prefilter.py:726-801](../src/loose_feeds/domain/prefilter.py#L726-L801)). Enforcement lives in the entry point, not inside `_collect_anchor_floor`. The truncation MUST run BEFORE `forced_ids` is derived (fallback branch line 680, main branch line 730) so every downstream derivation — `forced_ids`, `remaining`, `centroid_budget`, `exclude_ids`, `taken_for_exploration` — sees only the post-cap set.
- **REQ-1102**: The size invariant on `prefilter_vector_topk` MUST tighten from `total response size ≤ max(limit, len(forced))` ([src/loose_feeds/domain/prefilter.py:655-658](../src/loose_feeds/domain/prefilter.py#L655-L658)) to `total response size ≤ limit`. The docstring MUST be rewritten to reflect this.
- **REQ-1103**: `matched_anchors_by_id` MUST remain populated for ALL pending items that matched any anchor, including those whose forced entry was truncated by the cap. Centroid-selected and exploration-sampled items keep surfacing their anchor labels at assembly time ([src/loose_feeds/domain/prefilter.py:785](../src/loose_feeds/domain/prefilter.py#L785), [src/loose_feeds/domain/prefilter.py:796](../src/loose_feeds/domain/prefilter.py#L796)). This requirement preserves label fidelity for items that DO re-surface via another layer — it does NOT promise that every truncated-tail anchor will re-surface. Truncated-tail recall loss is a designed consequence of the cap (see RISK-1100).
- **REQ-1104**: The centroid / exploration budget MUST be computed against the POST-cap `len(forced_pairs)`. After this plan, `nominal_exploration = round(limit * EXPLORATION_RATIO)` and `centroid_budget = limit - exploration_budget - len(forced_pairs)` are guaranteed `≥ 0` and centroid + exploration jointly retain `≥ floor(limit * 0.5)` slots.
- **REQ-1110**: `list_pending_articles_impl` ([src/loose_feeds/mcp/server.py:75-121](../src/loose_feeds/mcp/server.py#L75-L121)) MUST emit items via a new `_pending_listing_item` helper that drops the `summary` field. Other fields (`id`, `canonical_url`, `title`, `status`, `fetched_at`, `created_at`) plus the triage metadata spread are preserved.
- **REQ-1111**: `_article_summary` ([src/loose_feeds/mcp/server.py:36-45](../src/loose_feeds/mcp/server.py#L36-L45)) MUST remain unchanged in shape. `get_user_history_impl` and `search_articles_impl` continue to use it.
- **REQ-1112**: Both `prefilter_strategy` branches inside `list_pending_articles_impl` (`"none"` at line 94 and `"vector_topk"` at line 101) MUST emit the same leaner projection. Response shape uniformity across strategies is load-bearing for REQ-810.
- **REQ-1113**: The new projection MUST include all five triage fields (`cluster_id`, `centroid_distance`, `nearest_interested_distance`, `matched_anchors`, `is_exploration`). The `_empty_prefilter_metadata` helper ([src/loose_feeds/mcp/server.py:48-62](../src/loose_feeds/mcp/server.py#L48-L62)) is reused unchanged.
- **REQ-1120**: `CLAUDE.md`'s `prefilter_vector_topk` bullet MUST be updated to mention `ANCHOR_FORCE_RATIO` and the bounded total. The "three disjoint sets in return order" phrasing stays.
- **CON-1100**: `ANCHOR_FORCE_RATIO` MUST be in `(0.0, 1.0]`. The cap MUST use `max(1, math.ceil(limit * ANCHOR_FORCE_RATIO))` so `limit == 1` does not collapse the layer to zero.
- **CON-1101**: The payload trim MUST NOT add a "summary preview" with character truncation. A preview reintroduces contract surface (length, word-alignment, HTML handling) for marginal benefit — the recommender either needs the full summary (and will fetch it via `get_article_content`) or it does not need it at all.
- **CON-1102**: Pagination (cursor / offset) MUST NOT be introduced. The exploration layer is sampled via `np.random.default_rng()` with no seed ([src/loose_feeds/domain/prefilter.py:756](../src/loose_feeds/domain/prefilter.py#L756)) so consecutive pages cannot be made stable, and the FastMCP-mounted server has no session model for the carry-state alternative.
- **GUD-1100**: Anchor cap enforcement is a layer-assembly concern, not an anchor-discovery concern. `_collect_anchor_floor` keeps returning the unfiltered match set so `matched_anchors_by_id` stays complete for downstream layers.
- **PAT-1100**: Listing-tool projection is a tool-level contract, not an article-level contract. This generalises REQ-811's "triage metadata is the prefilter contract" stance to per-tool item shape.
- **REQ-1121**: The anchor cap supersedes the unconditional recall-safety framing of REQ-705 / REQ-807 in [plan/feature-prefilter-anchor-1.md](feature-prefilter-anchor-1.md). This plan does NOT edit that prior plan in place; instead, a one-line note in the `prefilter_vector_topk` source docstring MUST cross-reference REQ-1100 so a future reader following the REQ-705/807 trail finds the supersedence.

## 2. Implementation Steps

### Implementation Phase 1 — Anchor-forced cap

- GOAL-1100: Bounded total response item count with anchor-forced layer truncated to its closest matches.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1100 | In [src/loose_feeds/domain/prefilter.py](../src/loose_feeds/domain/prefilter.py), add `ANCHOR_FORCE_RATIO: float = 0.5` next to `EXPLORATION_RATIO` (around line 51). Add a docstring noting CON-1100 and pointing at this plan. Also import `math` at module top. | |  |
| TASK-1101 | In `prefilter_vector_topk`, insert the cap as the FIRST statement after `_collect_anchor_floor` returns, in both branches — fallback branch between lines 679 and 680, main branch between lines 729 and 730. The two-line insertion is `anchor_cap = max(1, math.ceil(limit * ANCHOR_FORCE_RATIO))` then `forced_pairs = forced_pairs[:anchor_cap]`. Because the truncation precedes every downstream derivation (`forced_ids` line 680/731, `remaining` line 691, `centroid_budget` line 740, `exclude_ids` line 746, `taken_for_exploration` line 750), no other line needs editing to honour REQ-1104 — verify this by reading the post-edit file once and checking that no name shadowing was introduced. | |  |
| TASK-1102 | Rewrite the `prefilter_vector_topk` docstring "Size invariant" paragraph (lines 655-658) to state `total response size ≤ limit` and describe the cap mechanism. Also update the module docstring (lines 1-29) to mention `ANCHOR_FORCE_RATIO` alongside `HISTORY_THRESHOLD` / `CLUSTER_COUNT` / `EXPLORATION_RATIO`. Add a one-line REQ-1121 supersedence note cross-referencing REQ-705 / REQ-807. | |  |

### Implementation Phase 2 — Listing-only projection

- GOAL-1101: `list_pending_articles` per-item byte cost dropped to title + triage metadata, with other tools unchanged.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1110 | In [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py), define `_pending_listing_item(article: Article) -> dict[str, Any]` directly above `_empty_prefilter_metadata`. Returns `{"id", "canonical_url", "title", "status", "fetched_at", "created_at"}` — identical to `_article_summary` minus `summary`. Docstring cites REQ-1110 / PAT-1100 and the triage-then-fetch workflow. | |  |
| TASK-1111 | Replace `_article_summary` with `_pending_listing_item` at both call sites inside `list_pending_articles_impl`: line 94 (`prefilter_strategy="none"` branch) and line 101 (`vector_topk` branch). Do NOT touch the call sites in `get_user_history_impl` (line 151) or downstream code paths. | |  |
| TASK-1112 | Add a one-line comment to `_article_summary` noting that `list_pending_articles` deliberately uses the leaner `_pending_listing_item` projection (REQ-1110 reference). | |  |

### Implementation Phase 3 — Documentation

- GOAL-1102: Operator-facing documentation reflects the new invariants.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1120 | In [CLAUDE.md](../CLAUDE.md), update the `prefilter_vector_topk` bullet to mention `ANCHOR_FORCE_RATIO` and the bounded total response size. Preserve the existing structure (the three-layer enumeration and cache invalidation note). | |  |

### Implementation Phase 4 — Tests

- GOAL-1103: Regression tests for both failure modes that fail on `main` and pass after Phase 1 / Phase 2.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1130 | Add `test_anchor_layer_capped_when_matches_exceed_ratio` to [tests/domain/test_prefilter.py](../tests/domain/test_prefilter.py). Setup: 20 anchors whose embeddings all satisfy `sim ≥ 0.5` against a 30-row pending pool. Call `prefilter_vector_topk(limit=10)`. Assert: `len(items) == 10`; the anchor-forced subset (`matched_anchors` non-empty AND `cluster_id is None` AND `is_exploration is False`) has size `≤ 5`; the kept anchors are the 5 closest by best-distance ordering. | |  |
| TASK-1131 | Add `test_anchor_cap_preserves_matched_anchors_for_other_layers` to the same file. Setup matches TASK-1130 but ensures one truncated-tail anchor id also appears in the centroid or exploration result. Assert: that item's `matched_anchors` tuple is non-empty (REQ-1103). | |  |
| TASK-1132 | Add `test_anchor_cap_edge_limit_one` to the same file. Call `prefilter_vector_topk(limit=1)` against a pool with multiple anchor matches. Assert: `len(items) == 1` AND the single returned item is anchor-forced (verifies `max(1, ceil(1 * 0.5)) == 1` floor in CON-1100). | |  |
| TASK-1133 | Add `test_anchor_cap_honours_since_filter` to the same file. Setup: half the anchor-matching rows have `created_at` below a `since` boundary. Call `prefilter_vector_topk(limit=10, since=boundary)`. Assert: every returned anchor-forced item has `created_at >= since`; the cap is computed against the post-`since` candidate set, not the raw match set (`_collect_anchor_floor` already filters by `since` before sorting; this test pins the ordering). | |  |
| TASK-1134 | Add `test_list_pending_articles_omits_summary` to [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) covering BOTH `prefilter_strategy="none"` and `prefilter_strategy="vector_topk"`. Assert: every item dict has no `summary` key; the five triage-metadata keys ARE present; `len(items) <= limit` (binds the size invariant at the MCP boundary, not only in the domain test). | |  |
| TASK-1135 | Add `test_get_user_history_still_emits_summary` to the same file. Assert: `summary` key IS present (regression guard on REQ-1111). | |  |
| TASK-1136 | Audit existing prefilter tests for assertions that depend on the old `≤ max(limit, len(forced))` invariant. Run `grep -n "len(items)" tests/domain/test_prefilter.py` and inspect each hit; the anchor-floor force-insertion tests around the `test_anchor_floor_force_inserts_outside_topn` family, the multimodal anchor regressions, and any `vector_topk_fallback_history` test that exercises a wide anchor floor are the likely affected sites. Each hit needs either rewriting against the new `≤ limit` invariant or a justification that it is testing an unrelated path. | |  |

## 3. Alternatives

- **ALT-1100**: Cursor / offset pagination on `list_pending_articles`. Rejected per CON-1102 — exploration layer is unseeded random; FastMCP has no session model for carrying prior-page state.
- **ALT-1101**: Truncate `summary` to N characters (e.g. 200) instead of dropping it. Rejected per CON-1101 — introduces contract surface (length policy, alignment, HTML handling) for marginal recommender benefit.
- **ALT-1102**: Raise `ANCHOR_THRESHOLD_SIMILARITY` from 0.5 to e.g. 0.7. Rejected — the threshold is a recall design variable, not a response-size knob. Raising it silently drops low-but-real matches across all callers (HTTP and any future surface) and does not solve the size problem for an operator with many anchors.
- **ALT-1103**: Lower the default `limit` from 50. Rejected as primary fix — does not address the structural problem (anchor overflow still exempt from limit; per-row payload cost unchanged). The default at [src/loose_feeds/mcp/server.py:77](../src/loose_feeds/mcp/server.py#L77) stays.
- **ALT-1104**: Per-anchor quota cap (`ceil(anchor_cap / n_anchors)` slots per anchor, then fill remaining cap by closest-distance across the union). Rejected for the initial implementation as a complexity / payoff trade — closest-distance ordering across all anchors is the simplest signal-preserving truncation and is symmetric across anchor counts. The pathology this alternative would fix — a single dominant anchor (e.g. "machine learning") swallowing the entire cap and starving other curated topics — is real but currently hypothetical. If observed in practice, revisit by adding a per-anchor quota stage before the closest-distance fill; the cap mechanism itself does not need redesign for the quota variant to be layered on top.

## 4. Dependencies

- **DEP-1100**: Python `math.ceil` (standard library) for the cap arithmetic. No new third-party dependencies.
- **DEP-1101**: No store / schema changes. Anchor cap and projection trim are pure in-memory transforms.

## 5. Files

- **FILE-1100**: [src/loose_feeds/domain/prefilter.py](../src/loose_feeds/domain/prefilter.py) — add `ANCHOR_FORCE_RATIO`, apply cap in both `prefilter_vector_topk` branches, rewrite size-invariant docstring.
- **FILE-1101**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — add `_pending_listing_item`, swap two call sites inside `list_pending_articles_impl`.
- **FILE-1102**: [CLAUDE.md](../CLAUDE.md) — `prefilter_vector_topk` bullet updated to mention `ANCHOR_FORCE_RATIO` and bounded total.
- **FILE-1103**: [tests/domain/test_prefilter.py](../tests/domain/test_prefilter.py) — anchor cap regressions (TASK-1130, TASK-1131).
- **FILE-1104**: [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) — projection regressions (TASK-1132, TASK-1133).

## 6. Testing

- **TEST-1100**: TASK-1130 — anchor cap honoured under wide-match conditions.
- **TEST-1101**: TASK-1131 — REQ-1103 invariant: truncated-tail anchors still surface labels via other layers.
- **TEST-1102**: TASK-1132 — `limit=1` edge: the `max(1, ...)` floor keeps the anchor layer alive at the smallest valid limit.
- **TEST-1103**: TASK-1133 — `since` interaction: cap operates on the post-`since` candidate set.
- **TEST-1104**: TASK-1134 — `summary` absent from `list_pending_articles` response across both strategies AND `len(items) ≤ limit` at the MCP boundary.
- **TEST-1105**: TASK-1135 — `summary` present in `get_user_history` response (regression guard).
- **TEST-1106**: TASK-1136 — existing-test audit produces zero residual references to the old `≤ max(limit, len(forced))` invariant.
- **TEST-1107**: `mise run pre-commit` passes per CON-004 in [feature-mvp-1.md](feature-mvp-1.md) — coverage floor 80% sustained.

## 7. Risks & Assumptions

- **RISK-1100**: Every pass where `len(forced_pairs) > anchor_cap` drops the tail. The tail comprises the lowest-similarity matches above `ANCHOR_THRESHOLD_SIMILARITY = 0.5`, so by construction they are the weakest signals — but they ARE signals the pre-cap implementation chose to surface as "recall safety". A truncated-tail article re-surfaces only if it is independently picked up by centroid_selected (its id lands in some cluster's top-k overfetch, [src/loose_feeds/domain/prefilter.py:394-395](../src/loose_feeds/domain/prefilter.py#L394-L395)) or by exploration (it survives the uniform sample over `pool - taken_for_exploration`, [src/loose_feeds/domain/prefilter.py:744-757](../src/loose_feeds/domain/prefilter.py#L744-L757)). Neither path guarantees survival, so the cap genuinely narrows the recall envelope of the anchor layer. This is the intended trade-off — bounded response is the goal; unconditional anchor recall is what this plan supersedes (REQ-1121). Mitigation if signal loss is observed in practice: narrow anchor texts, raise `ANCHOR_FORCE_RATIO`, or adopt ALT-1104.
- **RISK-1101**: Dropping `summary` from the listing response may push the recommender into more `get_article_content` calls per pass. This is the intended trade — content fetch already happens for items the recommender acts on, so the marginal calls are limited to items the recommender chose to investigate, not every pending row.
- **ASSUMPTION-1100**: The 386K-character payload reported by the recommender is dominated by `summary` text rather than `canonical_url` / `title`. Validate before landing Phase 2 by running a one-shot diagnostic against the live SQLite (e.g. `SELECT max(length(summary)), avg(length(summary)), max(length(canonical_url)), max(length(title)) FROM articles WHERE status = 'pending'`). If the assumption fails (summary not the dominant field), the projection design needs reconsideration, not just the cited assumption — title or URL is unlikely to have the multi-paragraph tail RSS `<description>` ([src/loose_feeds/ingest/rss.py:152](../src/loose_feeds/ingest/rss.py#L152)) carries, but the diagnostic forecloses surprise.
- **ASSUMPTION-1101**: Recommender consumers treat `summary` as optional. The MCP tool schema does not pin its presence, and the recommender prompt already handles articles whose `summary` is `None` (pending rows from scrape ingest always have `summary = None` per REQ-309).

## 8. Related Specifications / Further Reading

- [plan/feature-prefilter-anchor-1.md](feature-prefilter-anchor-1.md) — original PAT-803 / REQ-807 anchor floor design.
- [plan/feature-prefilter-multimodal-1.md](feature-prefilter-multimodal-1.md) — REQ-802 / REQ-810 / REQ-811 prefilter response contract.
- [plan/feature-anchor-mcp-tools-1.md](feature-anchor-mcp-tools-1.md) — anchor curation surface; explains why a recommender pass can encounter many simultaneous anchor matches.
- [plan/feature-mvp-1.md](feature-mvp-1.md) — REQ-810 / REQ-811 contracts and CON-004 completion criterion.

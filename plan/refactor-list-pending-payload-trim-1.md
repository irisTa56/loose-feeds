---
goal: Bound the per-item byte cost of `list_pending_articles` by dropping `summary` from a listing-specific projection (`_pending_listing_item`), keeping `_article_summary` unchanged for `get_user_history` / `search_articles`.
version: 1.0
date_created: 2026-05-18
owner: irisTa56
status: 'Completed'
tags: ['refactor', 'mcp', 'response-size']
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

A recent recommender pass exceeded the MCP tool response budget: `list_pending_articles(limit=200)` returned 386K characters and forced a retry at `limit=30`. The retry returned 38 anchor-forced items, leaving zero budget for the centroid / exploration layers — triage ran on the anchor layer only.

Two phenomena are observable here, and the distinction is load-bearing for the fix:

- **The byte overflow** is the *bug*. The MCP response contract bounds item count (`limit`) but not byte cost per item. `_article_summary` ([src/loose_feeds/mcp/server.py:36-45](../src/loose_feeds/mcp/server.py#L36-L45)) emits the RSS `<description>`-derived `summary` for every pending row, which can run to paragraphs (set at ingest by `fetch_rss`, [src/loose_feeds/ingest/rss.py:152](../src/loose_feeds/ingest/rss.py#L152)). At limit=200 the average per-item cost was ≈ 1.9KB, dominated by `summary`.
- **The layer starvation** is *by design*. PAT-803 / REQ-705 make the anchor-forced layer exempt from `limit` as a recall safety net ([src/loose_feeds/domain/prefilter.py:655-658](../src/loose_feeds/domain/prefilter.py#L655-L658)). At small `limit`, this exemption can dominate the response. That is the intended behaviour — anchor matches are operator-curated signals worth surfacing even at the cost of crowding the other layers — and it becomes painful only because the byte overflow forced the recommender into a small-limit retry in the first place.

The two phenomena are independent (small limit alone, or many anchor matches alone, never causes the observed pathology) but they compound. Fixing the bug (bounded byte cost) removes the compounding: the recommender can stay at large `limit` where the anchor exemption is harmless, and PAT-803 keeps its original recall-safety semantics. This plan therefore addresses byte cost only; anchor-layer capping is explicitly rejected as a separate, observation-driven concern (ALT-1103).

## 1. Requirements & Constraints

- **REQ-1100**: `list_pending_articles_impl` ([src/loose_feeds/mcp/server.py:75-121](../src/loose_feeds/mcp/server.py#L75-L121)) MUST emit items via a new `_pending_listing_item` helper that drops the `summary` field. Other `_article_summary` fields (`id`, `canonical_url`, `title`, `status`, `fetched_at`, `created_at`) plus the triage metadata spread are preserved.
- **REQ-1101**: `_article_summary` ([src/loose_feeds/mcp/server.py:36-45](../src/loose_feeds/mcp/server.py#L36-L45)) MUST remain unchanged in shape. `get_user_history_impl` ([src/loose_feeds/mcp/server.py:145-151](../src/loose_feeds/mcp/server.py#L145-L151)) continues to use it; `search_articles_impl` ([src/loose_feeds/mcp/server.py:191-208](../src/loose_feeds/mcp/server.py#L191-L208)) emits its own shape that already includes `summary` and is similarly unaffected.
- **REQ-1102**: Both `prefilter_strategy` branches inside `list_pending_articles_impl` (`"none"` at line 94 and `"vector_topk"` at line 101) MUST emit the same leaner projection. Response shape uniformity across strategies (REQ-810) is preserved.
- **REQ-1103**: The new projection MUST include all five triage-metadata fields (`cluster_id`, `centroid_distance`, `nearest_interested_distance`, `matched_anchors`, `is_exploration`). The `_empty_prefilter_metadata` helper ([src/loose_feeds/mcp/server.py:48-62](../src/loose_feeds/mcp/server.py#L48-L62)) is reused unchanged.
- **REQ-1104**: PAT-803 / REQ-705 / REQ-807 anchor-layer semantics MUST NOT be edited by this plan. The recall safety net stays exempt from `limit`. Operator-facing documentation (CLAUDE.md, REQ source plans) needs no update.
- **CON-1100**: The payload trim MUST NOT add a "summary preview" with character truncation. A preview reintroduces contract surface (length policy, word alignment, HTML handling) for marginal benefit — the recommender either needs the full summary (and will fetch it via `get_article_content`) or it does not need it at all.
- **CON-1101**: Pagination (cursor / offset) MUST NOT be introduced. The exploration layer is sampled via `np.random.default_rng()` with no seed ([src/loose_feeds/domain/prefilter.py:756](../src/loose_feeds/domain/prefilter.py#L756)) so consecutive pages cannot be made stable, and the FastMCP-mounted server has no session model for the carry-state alternative.
- **GUD-1100**: Per-tool projection is a tool-level contract, not an article-level contract. `list_pending_articles` operates on a high-volume listing surface and earns a leaner row shape; `get_user_history` / `search_articles` operate on user-filtered subsets and keep the richer shape. REQ-811's "triage metadata is the prefilter contract" stance generalises to "row projection is the tool contract".
- **PAT-1100**: The triage-then-fetch workflow is the design baseline. `list_pending_articles` returns title + triage metadata; the recommender shortlists; `get_article_content` ([src/loose_feeds/mcp/server.py:124-142](../src/loose_feeds/mcp/server.py#L124-L142)) returns body + summary for items the recommender chose to investigate. Sending summaries up-front pays per-row cost regardless of which rows the recommender will act on.

## 2. Implementation Steps

### Implementation Phase 1 — Listing-only projection

- GOAL-1100: `list_pending_articles` per-item byte cost dropped to title + triage metadata; sibling tools unchanged.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1100 | In [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py), define `_pending_listing_item(article: Article) -> dict[str, Any]` directly above `_empty_prefilter_metadata`. Returns `{"id", "canonical_url", "title", "status", "fetched_at", "created_at"}` — identical to `_article_summary` minus `summary`. Docstring cites REQ-1100 / GUD-1100 / PAT-1100 and the triage-then-fetch workflow. | ✅ | 2026-05-18 |
| TASK-1101 | Replace `_article_summary` with `_pending_listing_item` at both call sites inside `list_pending_articles_impl`: line 94 (`prefilter_strategy="none"` branch) and line 101 (`vector_topk` branch). The triage-metadata spread (`**_empty_prefilter_metadata()` and the per-item triage dict) is unchanged. Do NOT touch the call site in `get_user_history_impl` (line 151). | ✅ | 2026-05-18 |
| TASK-1102 | Add a one-line comment to `_article_summary` noting that `list_pending_articles` deliberately uses the leaner `_pending_listing_item` projection (REQ-1100 reference). The comment goes inside the function body or immediately above the def so it is co-located with the shape it documents. | ✅ | 2026-05-18 |
| TASK-1103 | Before landing Phase 1, run a one-shot diagnostic against the live SQLite to validate that `summary` is the dominant per-row field: `SELECT max(length(summary)), avg(length(summary)), max(length(canonical_url)), max(length(title)) FROM articles WHERE status = 'pending'`. If `summary` is NOT dominant, stop and revisit the design — the projection plan is wrong and needs the actual driver identified before continuing. Result: `summary` max 85,764 / avg 1,811; canonical_url max 165; title max 153 — summary dominant by ~10×. | ✅ | 2026-05-18 |

### Implementation Phase 2 — Tests

- GOAL-1101: Regression tests cover both projection branches and the sibling-tool guard.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1110 | Add `test_list_pending_articles_omits_summary` to [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) covering BOTH `prefilter_strategy="none"` and `prefilter_strategy="vector_topk"`. Assert: every item dict has no `summary` key; the five triage-metadata keys ARE present. | ✅ | 2026-05-18 |
| TASK-1111 | Add `test_get_user_history_still_emits_summary` to the same file. Assert: `summary` key IS present in every returned item across statuses (`interested`, `rejected`). Regression guard on REQ-1101. | ✅ | 2026-05-18 |
| TASK-1112 | Add `test_search_articles_still_emits_summary` to the same file (search has its own dict shape, not `_article_summary`, but the contract is the same). Assert: `summary` key IS present. Regression guard on REQ-1101. | ✅ | 2026-05-18 |

## 3. Alternatives

- **ALT-1100**: Cursor / offset pagination on `list_pending_articles`. Rejected per CON-1101 — exploration layer is unseeded random; FastMCP has no session model for carrying prior-page state.
- **ALT-1101**: Truncate `summary` to N characters (e.g. 200) instead of dropping it. Rejected per CON-1100 — introduces contract surface (length policy, alignment, HTML handling) for marginal recommender benefit.
- **ALT-1102**: Lower the default `limit` from 50 ([src/loose_feeds/mcp/server.py:77](../src/loose_feeds/mcp/server.py#L77)). Rejected — narrows the recommender's working set without reducing per-row cost; the byte overflow at limit=200 would still happen the next time the recommender chose a large limit.
- **ALT-1103**: Cap the anchor-forced layer at `ceil(limit * ratio)` to prevent layer starvation at small `limit`. Rejected on principle and on evidence. On principle: PAT-803 / REQ-705 / REQ-807 designed the anchor layer as a recall safety net intentionally exempt from `limit`; capping it reverses the design intent. On evidence: the observed starvation occurred only because byte overflow forced the recommender into a small-limit retry. With this plan landed, the recommender stays at large `limit` where 38 anchor-forced items consume ≈ 19% of a `limit=200` response — well within the EXPLORATION_RATIO=0.15 plus cluster-allocation envelope. If a future pass exhibits anchor-layer dominance at unconstrained large limit (e.g. via the new MAX_ANCHORS=100 surface in [feature-anchor-mcp-tools-1.md](feature-anchor-mcp-tools-1.md)), revisit then with measured behaviour rather than preemptive structural change.
- **ALT-1104**: Push `summary` enrichment into a separate MCP tool (`get_pending_summaries(ids=[...])`) so callers opt into the bytes. Rejected — duplicates `get_article_content`'s role for marginal ergonomic gain.

## 4. Dependencies

- **DEP-1100**: No new third-party libraries. No store / schema changes. The trim is a pure in-memory dict projection.

## 5. Files

- **FILE-1100**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — add `_pending_listing_item`, swap two call sites inside `list_pending_articles_impl`, add a co-located comment on `_article_summary`.
- **FILE-1101**: [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) — projection regressions (TASK-1110 / TASK-1111 / TASK-1112).

## 6. Testing

- **TEST-1100**: TASK-1110 — `summary` absent from `list_pending_articles` response across both strategies; triage-metadata keys present.
- **TEST-1101**: TASK-1111 — `summary` present in `get_user_history` response (regression guard).
- **TEST-1102**: TASK-1112 — `summary` present in `search_articles` response (regression guard).
- **TEST-1103**: `mise run pre-commit` passes per CON-004 in [feature-mvp-1.md](feature-mvp-1.md) — coverage floor 80% sustained.

## 7. Risks & Assumptions

- **RISK-1100**: Dropping `summary` from the listing response may push the recommender into more `get_article_content` calls per pass. This is the intended trade — content fetch already happens for items the recommender acts on, so the marginal additional calls are limited to items the recommender chose to investigate, not every pending row. If observed call-volume growth becomes a cost issue, the cheaper next step is per-summary content caching, not re-adding `summary` to the listing.
- **RISK-1101**: A recommender prompt that branches on the presence of `summary` in `list_pending_articles` items will silently behave differently after this change. Mitigation: the recommender prompt is co-owned with this codebase and should be audited for `summary` references in the same change; the audit is implicit in the test sweep but worth calling out so it does not slip.
- **ASSUMPTION-1100**: The 386K-character payload reported by the recommender is dominated by `summary` text rather than `canonical_url` / `title`. TASK-1103 is the validation step — if the assumption fails, the projection design is wrong and needs rethinking, not just adjusting.
- **ASSUMPTION-1101**: The recommender does not require `summary` to perform its first-pass triage. The natural workflow is "title + triage metadata → decide whether to deep-dive → `get_article_content`". If the recommender's actual prompt design needs `summary` for triage (i.e. title alone is too thin), this plan needs to introduce a paged or filtered alternative — but the failure mode would have surfaced as recommender quality regression, not as a budget overflow.

## 8. Related Specifications / Further Reading

- [plan/feature-prefilter-multimodal-1.md](feature-prefilter-multimodal-1.md) — REQ-810 / REQ-811 prefilter response contract.
- [plan/feature-prefilter-anchor-1.md](feature-prefilter-anchor-1.md) — REQ-705 / REQ-807 / PAT-803 anchor recall safety net (untouched by this plan, per REQ-1104).
- [plan/feature-anchor-mcp-tools-1.md](feature-anchor-mcp-tools-1.md) — MAX_ANCHORS=100 ceiling; relevant if anchor-layer dominance ever needs revisiting (ALT-1103).
- [plan/feature-mvp-1.md](feature-mvp-1.md) — REQ-810 / REQ-811 contracts and CON-004 completion criterion.

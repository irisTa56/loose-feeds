---
goal: Surface objective interpretation scalars (`quality`, `shelf_life_days`) in the `list_pending_articles` per-item payload
version: 1.0
date_created: 2026-05-24
last_updated: 2026-05-24
owner: irisTa56
status: 'Completed'
tags: [feature, mcp, recommender]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

Follow-up to [feature-interpretation-shelf-life-expiry-1.md](feature-interpretation-shelf-life-expiry-1.md) (Completed). Widens `_pending_listing_item` ([src/loose_feeds/mcp/server.py:91-109](../src/loose_feeds/mcp/server.py#L91-L109)) by exactly two scalar fields — `quality` and `shelf_life_days` — so the upcoming subjective-recommendation job can make its two triage decisions (surface-reject with anchor exception; shelf-life-gated off-domain reject) without falling back to per-item `get_article_content` calls. Body-bearing fields stay fetch-on-demand; this is a deliberate, narrow walk-back of TASK-309's "do not widen `_pending_listing_item`" decision, scoped to two scalars whose per-row cost is negligible.

## 1. Requirements & Constraints

- **REQ-1100-A**: `list_pending_articles` per-item payload carries `quality: Quality | None` and `shelf_life_days: int | None` in BOTH `mode="recommendation"` and `mode="interpretation"`, and across all `prefilter_strategy` values that reach `_pending_listing_item` (`none`, `vector_topk`).
- **REQ-1100-B**: In `mode="recommendation"`, every emitted row satisfies `interpreted_at IS NOT NULL`. The guarantee crosses two contracts: the `prefilter_strategy="none"` branch calls `list_pending_judged` ([src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py)); the `vector_topk` branch passes `judged_only=True` into `prefilter_vector_topk` ([src/loose_feeds/domain/prefilter.py](../src/loose_feeds/domain/prefilter.py)), which is enforced **three times independently** — at `_take_allocated` (line 488), `_collect_anchor_floor` (line 560) so anchor-forced rows are NOT exempt, and `_sample_exploration` (line 593-594) via `list_pending_judged`. Given `interpreted_at IS NOT NULL`, `quality` is non-null because `MetadataStore.set_interpretation` ([src/loose_feeds/store/sqlite.py:446-474](../src/loose_feeds/store/sqlite.py#L446-L474)) writes the four interpretation columns in one `with self._conn:` block — atomicity is the load-bearing invariant here, not the `interpreted_at` predicate alone. The `shelf_life_days` null-vs-int distinction then unambiguously encodes evergreen-vs-finite per REQ-014. In `mode="interpretation"`, every emitted row satisfies `interpreted_at IS NULL` (via `list_pending_unjudged`), so by the same atomic-write invariant both `quality` and `shelf_life_days` are NULL. The projection helper does no per-mode branching — it reads the columns and emits them as-is; the invariants live in the row-source layer, not in the projection.
- **REQ-1100-C**: `interpretation_summary` MUST NOT be added to `_pending_listing_item`. The 4096-char per-row cost would defeat the triage-then-fetch rationale that motivates `_pending_listing_item`'s narrow shape.
- **REQ-1100-D**: `_history_item`, `search_articles_impl`, and `get_article_content_impl` payload shapes are unchanged.
- **CON-001**: `Quality` Literal stays the source of truth — the projection emits the stored string (or `None`); no re-validation at the projection boundary.
- **CON-004**: `mise run pre-commit` is the completion gate (CLAUDE.md).
- **GUD-1100**: Per-tool projection contract — this plan widens exactly one tool's projection by exactly two scalars; sibling tools' shapes remain distinct.
- **PAT-1100**: Triage-then-fetch (recommender shortlists on listing payload, then calls `get_article_content` only for items it acts on). The two scalars are triage inputs — adding them keeps the call pattern intact; adding `interpretation_summary` would break it.

## 2. Implementation Steps

### Implementation Phase 1

- GOAL-001: Widen `_pending_listing_item` by two scalars and update tests so the new keys are asserted on both prefilter strategies; verify pre-commit green.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Edit [src/loose_feeds/mcp/server.py:91-109](../src/loose_feeds/mcp/server.py#L91-L109): add `"quality": article.quality` and `"shelf_life_days": article.shelf_life_days` to the dict returned by `_pending_listing_item`. Update the docstring to (a) state the two new keys are part of the projection, (b) cite REQ-1100-B for the null-vs-int semantics in `mode="recommendation"` (evergreen vs finite per REQ-014), (c) explicitly note `interpretation_summary` is intentionally NOT in the projection per REQ-1100-C — preserving the rationale in code so a future widening pass sees the boundary. | ✅ | 2026-05-24 |
| TASK-002 | Extend [tests/mcp/test_tools.py::test_list_pending_articles_omits_summary](../tests/mcp/test_tools.py#L727) to assert that BOTH `prefilter_strategy="none"` and `prefilter_strategy="vector_topk"` items carry `quality == "concrete"` and `shelf_life_days is None` (the seeded interpretation in that test uses `quality="concrete"`, `shelf_life_days=None` → evergreen). Keep the existing `"summary" not in item` and `triage_keys <= item.keys()` assertions intact. Also assert `"interpretation_summary" not in item` (REQ-1100-C regression guard). NOTE: this test only exercises the centroid branch of `vector_topk` — the anchor-forced branch is covered by TASK-003. | ✅ | 2026-05-24 |
| TASK-003 | Extend [tests/mcp/test_tools.py::test_list_pending_articles_vector_topk_centroid_path](../tests/mcp/test_tools.py#L168) to additionally assert `item["quality"] == "concrete"` and `item["shelf_life_days"] is None` on the anchor-forced `forced` row at line 222-223. This is the one place where the test suite reaches `_collect_anchor_floor` ([src/loose_feeds/domain/prefilter.py:560](../src/loose_feeds/domain/prefilter.py#L560)) end-to-end; without this assertion REQ-1100-B's anchor-floor independent enforcement is paper-only. | ✅ | 2026-05-24 |
| TASK-004 | Add an interpretation-mode test (new sibling in `tests/mcp/test_tools.py`): seed one unjudged pending row, call `list_pending_articles_impl(components, mode="interpretation")`, assert the returned item carries `quality is None` AND `shelf_life_days is None` (REQ-1100-B, null branch). This is the only test that exercises the unjudged listing path's new keys end-to-end. | ✅ | 2026-05-24 |
| TASK-005 | Append a brief `Subsequent change:` footnote to [plan/feature-interpretation-shelf-life-expiry-1.md](feature-interpretation-shelf-life-expiry-1.md) (top of file, after the introduction) pointing at this plan's file. TASK-309 there states "`_pending_listing_item` is **not** widened"; without a back-link a future reader auditing that decision will treat the stale-as-stated claim as load-bearing. Per `.claude/rules/plan-task-completion.md`, do NOT rewrite the historical `✅` marks in the prior plan. | ✅ | 2026-05-24 |
| TASK-006 | Run `mise run pre-commit` (CON-004). Must pass with no manual edits to coverage gates or lint configuration. | ✅ | 2026-05-24 |

## 3. Alternatives

- **ALT-001**: Add an opt-in flag to `_pending_listing_item` (e.g., `include_interpretation: bool`). Rejected — the projection has exactly two call sites and both want the same shape; a flag introduces branching without payload savings.
- **ALT-002**: Add `interpretation_summary` alongside `quality` / `shelf_life_days`. Rejected per REQ-1100-C — the 4096-char-per-row cost re-introduces the problem the two-job split was created to solve. Body-bearing context stays fetch-on-demand via `get_article_content_impl` ([src/loose_feeds/mcp/server.py:273-297](../src/loose_feeds/mcp/server.py#L273-L297)), which already carries `interpretation_summary` and the other three interpretation fields.
- **ALT-003**: Have the recommendation SKILL call `get_article_content` per triaged item to read the two scalars. Rejected per the request's primary motivation — this re-loads bodies into agent context for every triage decision, defeating the triage-then-fetch pattern (PAT-1100).

## 4. Dependencies

- **DEP-001**: `Article.quality` and `Article.shelf_life_days` exist as nullable columns on `articles` (v7 schema). No migration required.
- **DEP-002**: `Quality` Literal in [src/loose_feeds/domain/quality.py](../src/loose_feeds/domain/quality.py). The projection emits the stored string verbatim; no import needed since `_pending_listing_item` operates on the already-typed `Article` dataclass.

## 5. Files

- **FILE-001**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — extend `_pending_listing_item` dict and its docstring.
- **FILE-002**: [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) — extend the existing `test_list_pending_articles_omits_summary` test and add one interpretation-mode test.

## 6. Testing

- **TEST-001**: `test_list_pending_articles_omits_summary` (modified, TASK-002) — asserts `quality` and `shelf_life_days` are present with the seeded values across `prefilter_strategy="none"` and the centroid branch of `"vector_topk"`, AND that `interpretation_summary`/`summary` are absent (REQ-1100-A, REQ-1100-C).
- **TEST-002**: `test_list_pending_articles_vector_topk_centroid_path` (modified, TASK-003) — adds the per-key assertion on the anchor-forced row, covering the `_collect_anchor_floor` branch that TEST-001 does not reach.
- **TEST-003**: New interpretation-mode test (TASK-004) — asserts both new keys are present with value `None` on an unjudged pending row (REQ-1100-B null branch).
- **TEST-004**: `mise run pre-commit` (CON-004) — full gate including coverage floor.
- **VERIFY-001**: Inspected at `tests/mcp/test_tools.py:756-768`: assertions use `"summary" not in item` and `triage_keys <= item.keys()` (subset), both of which tolerate additions to the projection without false failure. No other test pins the `_pending_listing_item` key set with equality.

## 7. Risks & Assumptions

- **RISK-001**: A downstream consumer (recommendation SKILL not yet checked in) reads `shelf_life_days == None` as "unjudged" in `mode="recommendation"`. Mitigated by the docstring on `_pending_listing_item` (TASK-001) and by REQ-1100-B's explicit semantics. The SKILL is out of scope per the request; correctness there is the SKILL's responsibility.
- **ASSUMPTION-001**: The recommendation job will continue to fetch `interpretation_summary` (for the user-facing summary on recommended items) via `get_article_content_impl`, which already carries it. Verified at [src/loose_feeds/mcp/server.py:293](../src/loose_feeds/mcp/server.py#L293).

## 8. Related Specifications / Further Reading

- [plan/feature-interpretation-shelf-life-expiry-1.md](feature-interpretation-shelf-life-expiry-1.md) — REQ-014, REQ-201, PAT-1100, TASK-309 (the prior decision this plan narrowly walks back).
- [src/loose_feeds/mcp/server.py:91-109](../src/loose_feeds/mcp/server.py#L91-L109) — `_pending_listing_item` definition and docstring (the file to edit).
- [src/loose_feeds/mcp/server.py:273-297](../src/loose_feeds/mcp/server.py#L273-L297) — `get_article_content_impl` for the body-bearing fetch path.
- [src/loose_feeds/domain/quality.py](../src/loose_feeds/domain/quality.py) — `Quality` Literal and `INTERPRETATION_SUMMARY_MAX_LEN`.

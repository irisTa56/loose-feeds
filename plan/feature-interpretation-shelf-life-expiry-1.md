---
goal: Add objective interpretation fields (summary / quality / shelf_life_days), an `expired` status with a periodic sweep job, and a dual-mode `list_pending_articles` so the recommender can be split into an objective interpretation job and a subjective recommendation job
version: 1.0
date_created: 2026-05-24
last_updated: 2026-05-24
owner: irisTa56
status: 'Completed'
tags: [feature, schema, mcp, scheduler, state-machine]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

The recommender (a separate scheduled SKILL, out of this repo) is being split into two jobs with different invariants. The **interpretation** job reads each pending article body exactly once and emits user-context-independent labels (objective `summary`, `quality`, `shelf_life_days`). The **recommendation** job applies the user's current anchors / interests / feedback to those stored labels without re-reading the body. The payoff depends on one property: interpretation output must not go stale across changes to the user's interests — only the recommendation job re-runs.

This plan delivers the server-side primitives the split needs:

1. Four new columns on `articles` encoding the **three-state shelf-life** (unjudged / judged-finite / judged-evergreen) via an `interpreted_at` marker.
2. A new metadata-write surface (MCP tool `set_interpretation`, store method `set_interpretation`) that writes the three fields atomically, is audited (PAT-1500) but is NOT a state-machine transition, parallel to `refresh_article_body` (PAT-902).
3. A new `expired` status, a new `expiry` actor, a single new allow-table edge `pending → expired` by `expiry`, plus an `expired → pending` user-revive edge.
4. A periodic `expiry_sweep` job under `scheduler/` that transitions exactly the rows matching the criterion through the single state-machine entry point (PAT-001).
5. `list_pending_articles` gains a `mode` parameter — `interpretation` (cheap unjudged listing) and `recommendation` (existing prefilter, restricted to judged rows).
6. `submit_url` handles re-submitted `expired` rows symmetrically with `rejected`: refuse-and-revive opt-in via `revive_expired=True`.
7. HTTP / MCP read surfaces typed on `Status` (`get_user_history`, `GET /api/articles?status=`) round-trip the widened `expired` value.

The recommender SKILL change (how quality / shelf-life are produced, the off-domain-by-shelf-life rule, surface-quality reject, cap logic) is **out of scope** — see Section 7. The negative ranking signal derived from `recommended → rejected` is also deferred (see ALT-002).

> **Subsequent change:** TASK-309's "`_pending_listing_item` is **not** widened" decision was narrowly walked back for two scalars (`quality`, `shelf_life_days`) by [feature-pending-listing-interpretation-scalars-1.md](feature-pending-listing-interpretation-scalars-1.md). `interpretation_summary` remains fetch-on-demand.

## 1. Requirements & Constraints

### Interpretation fields

- **REQ-010**: `articles` gains four columns, all nullable: `interpretation_summary TEXT`, `quality TEXT`, `shelf_life_days INTEGER`, `interpreted_at INTEGER`.
- **REQ-011**: `interpretation_summary` is a **distinct column** from the existing `summary`. `summary` continues to be written by the recommender's `mark_recommended` and is user-facing; `interpretation_summary` is the objective handoff to the recommendation job. Both columns can be populated simultaneously and never alias each other.
- **REQ-012**: `quality` is constrained to the closed `Literal` set `{"concrete", "systematic", "surface"}` defined in a new module `src/loose_feeds/domain/quality.py`, mirroring the structure of [`domain/reject_reason.py`](../src/loose_feeds/domain/reject_reason.py).
- **REQ-013**: `shelf_life_days` is null or a non-negative integer. The deadline is `interpreted_at + shelf_life_days * 86400` in wall-clock seconds (REQ-104), and the sweep transitions the row at some later tick once that deadline has passed. The exact expiry instant is not specified — only the guarantee "a finite-shelf-life row is eventually transitioned to `expired` after its deadline" matters. `shelf_life_days=0` is legal and means "expire on the next sweep tick after judgement."
- **REQ-014**: `interpreted_at` is the **judged marker**. Setting it (non-null) signals interpretation has been performed; clearing it (null) signals re-judgement is required. The three-state encoding is:
  - `interpreted_at IS NULL` → *unjudged*
  - `interpreted_at IS NOT NULL AND shelf_life_days IS NULL` → *judged, evergreen*
  - `interpreted_at IS NOT NULL AND shelf_life_days IS NOT NULL` → *judged, finite* (expires at `interpreted_at + shelf_life_days * 86400`)

  `(interpreted_at IS NULL AND shelf_life_days IS NOT NULL)` is an unreachable ghost combination: every documented writer of `shelf_life_days` (`set_interpretation`) also stamps `interpreted_at`, and every clearing writer (the `expired → pending` revive edge) NULLs both columns in the same UPDATE. Tests assert the ghost cannot be produced (TASK-602). Existing rows are *unjudged* by default — `interpreted_at` is `NULL` for all rows after v7 applies, which is the correct semantic.
- **REQ-015**: The setter writes all three observable fields plus `interpreted_at` **atomically** inside one SQLite transaction so "judged" is never partially observable.
- **REQ-016**: The setter is allowed on `status='pending'` only. Re-judging an already-judged pending row (overwrite of all four columns) is allowed. All other statuses raise `IllegalInterpretationStatusError` mapped to `ValueError` at the MCP boundary.
- **REQ-017**: `quality` invalid value, `shelf_life_days < 0`, `interpretation_summary` empty / whitespace-only, and `interpretation_summary` length exceeding `INTERPRETATION_SUMMARY_MAX_LEN = 4096` all raise validation errors at the MCP boundary as `ValueError`.
- **REQ-018**: The MCP `set_interpretation` response carries `was_rejudgement: bool` so callers can log first-judgement vs overwrite without a second read. True iff the pre-update row's `interpreted_at IS NOT NULL`; the store computes this inside the same transaction as the UPDATE so the read-then-write window cannot drift.

### `expired` status and sweep

- **REQ-100**: `Status` Literal in [`state_machine.py`](../src/loose_feeds/domain/state_machine.py) widens to `Literal["pending", "recommended", "rejected", "interested", "expired"]`. `Status` is public schema (CLAUDE.md "Architecture" — both `get_user_history` and `GET /api/articles?status=…` type their parameter on it), so widening `Status` widens their accepted input — both surfaces must accept and round-trip `expired` without error.
- **REQ-101**: `Actor` Literal widens to `Literal["recommender", "user", "expiry"]`.
- **REQ-102**: `ALLOWED_TRANSITIONS` gains two edges:
  - `("pending", "expired"): "expiry"` — sweep edge.
  - `("expired", "pending"): "user"` — submit revive edge (REQ-300).
- **REQ-103**: The `expired → pending` revive edge clears the four interpretation columns to NULL (parallels how `rejected → pending` clears `reject_reason` / `reject_note`). Caller intent on revive is "re-judge from scratch under current policy."
- **REQ-104**: The expiry sweep transitions exactly the rows matching ALL of:
  - `status = 'pending'`
  - `interpreted_at IS NOT NULL` (judged; unjudged is drained by interpretation, not by time)
  - `shelf_life_days IS NOT NULL` (finite; evergreen never expires)
  - `interpreted_at + shelf_life_days * 86400 <= now`
- **REQ-105**: The sweep runs through `state_machine.transition(..., to_state="expired", actor="expiry")` per row — never a direct `transition_status` call. The transition is captured by `articles_audit` (PAT-1500). The sweep is the **only** writer of the `pending → expired` edge by construction of `ALLOWED_TRANSITIONS` (no other actor is permitted by the allow-table), and this uniqueness is what makes the forensic recipe in REQ-400 identify the writer from the state-pair alone. Adding any future writer of this edge requires updating the recipe.
- **REQ-106**: Sweep cadence defaults to `expiry_sweep_interval_sec = 3600` (one hour) and is configurable via `AppSettings.expiry_sweep_interval_sec`. Cadence does not bound semantics (an item is "expired" the second it crosses the deadline, observable later).
- **REQ-107**: `expired` is a non-`interested` state. Cache invalidation in `state_machine.transition` is unchanged — neither side of the new edge touches `interested`.

### Dual-mode `list_pending_articles`

- **REQ-200**: A new `mode: Literal["interpretation", "recommendation"]` parameter on `list_pending_articles`. Default `"recommendation"` preserves all current behaviour for callers that omit it. Default is enforced at the FastMCP schema layer (Literal narrowing).
- **REQ-201**: `mode="interpretation"` returns *unjudged* pending rows (`interpreted_at IS NULL`). The path is a cheap `list_by_status("pending", ...)` with the unjudged predicate and the cursor-driven seen-set filter, no anchor / centroid / exploration logic. The response carries the same `_pending_listing_item` shape and uniform `_empty_prefilter_metadata` so the wire shape is constant across modes (preserves REQ-810).
- **REQ-202**: `mode="recommendation"` runs the existing `prefilter_vector_topk` pipeline, but every contributing layer restricts its candidate pool to judged pending rows (`interpreted_at IS NOT NULL`). This **must** cover all four code paths in `prefilter.py` that read pending rows: (a) `_take_allocated` (centroid layer), (b) `_collect_anchor_floor` (anchor layer), (c) `_sample_exploration` (exploration layer), and (d) the `fallback_history` branch's direct `list_by_status("pending", limit=…, since=…)` call at `prefilter.py:707-763`. Layer (d) is the cold-start path (`interested < HISTORY_THRESHOLD`) and is the bug-trap: it bypasses the three helpers, so a `judged_only` plumbing that only threads through (a)/(b)/(c) silently surfaces unjudged rows in the cold-start case. The interested-set used to compute the centroid is unaffected — interested rows are past `pending` and the unjudged filter does not apply to them (interested rows pre-dating v7 carry `interpreted_at IS NULL`, by design — see RISK-005).
- **REQ-203**: `mode` is part of the per-pass pinned parameters (alongside `since` and `prefilter_strategy`). Changing `mode` mid-pass raises `PassParameterMismatchError` mapped to `ValueError`. The drain-signal proof (REQ-1608) depends on the candidate pool not changing mid-pass; mode pins the pool semantics. To keep the new pin compatible with all existing callers, `PassRegistry.start_pass` and `PassRegistry.seen` gain a required keyword-only `mode: str` parameter and `mcp/server.py::list_pending_articles_impl` always threads the call's `mode` value (default `"recommendation"`) into both calls — there is no default-of-`""` on the registry side that could spuriously mismatch against the impl's `"recommendation"` default.
- **REQ-204**: Interpretation mode's mid-pass self-mutation (the recommender judges items the pass has already returned, removing them from the "unjudged" predicate) does NOT produce duplicates because the cursor's seen-set is identity-keyed and survives the predicate flip. Confirm-by-test (no new machinery).

### Submit / revive for `expired`

- **REQ-300**: `submit_url` adds a `revive_expired: bool = False` kwarg parallel to `revive_rejected`. When the canonical URL maps to an `expired` row and `revive_expired=False`, the call raises `SubmitExpiredError` (subclass of `SubmitError`).
- **REQ-301**: `revive_expired=True` drives the `expired → pending` edge via `_attempt_revive`. Race-tolerant semantics mirror `_attempt_revive` for rejected: a concurrent winner that already produced `pending` returns idempotent success (`revived=False`).
- **REQ-302**: `excluded > expired` precedence: an excluded URL refuses before the revive path is consulted, matching the existing `excluded > rejected` precedence (REQ-410 in submit).
- **REQ-303**: The MCP `submit_url` tool gains a flat `revive_expired: bool = False` parameter. Cowork-client compatibility: bool is already a flat type; no `anyOf` exposure.

### Audit completeness

- **PAT-1500**: Every write to `articles` (interpretation setter, expiry sweep, expired-revive) fires `articles_audit` via existing triggers — no new application logging.
- **PAT-1501**: The v7 migration's `apply_sqlite` callback ends with `install_articles_audit_triggers(conn)` so the trigger DDL is re-derived against the post-migration column list.

### Forensic recoverability

- **REQ-400**: The forensic recipe at the top of [`store/audit.py`](../src/loose_feeds/store/audit.py) is extended with:
  - `old_row.status='pending' AND new_row.status='expired'` → **expiry sweep** (state-pair alone; structurally unique per REQ-105 — `ALLOWED_TRANSITIONS` permits no other actor for this edge).
  - `old_row.status='expired' AND new_row.status='pending' AND new_row.interpreted_at IS NULL AND new_row.quality IS NULL AND new_row.shelf_life_days IS NULL AND new_row.interpretation_summary IS NULL` → **user revive of expired**.
  - `json_extract(new_row,'$.interpreted_at') IS NOT json_extract(old_row,'$.interpreted_at') AND json_extract(new_row,'$.interpreted_at') IS NOT NULL AND json_extract(new_row,'$.status') IS json_extract(old_row,'$.status')` → **interpretation setter** (status-preserving, `interpreted_at` advances from NULL to non-NULL; the existing `refresh_article_body` recipe is distinct because that writer advances `new_row.fetched_at`/`updated_at` only, leaving `interpreted_at` unchanged). Recipe form follows REQ-100 of [`plan/refactor-articles-audit-diff-format-1.md`](refactor-articles-audit-diff-format-1.md): NULL-safe `IS` / `IS NOT` between `json_extract` results, so the predicate resolves identically against pre-v8 snapshot rows (status key present and equal on both sides) and v8+ diff rows (status key absent on both sides because it did not change).
  - Interaction with the existing recipes: a row may legally show an audit chain like `recommended → (interpretation setter on pending-equivalent state)` is **impossible** since the interpretation setter is `pending`-only (REQ-016). But the chain `pending-INSERT → interpretation setter UPDATE → mark_recommended UPDATE → user-interested UPDATE` is normal — the interpretation row sits between ingest and the first recommender row. Future readers of the recipe MUST scan multi-row chains, not just adjacent pairs, when reconstructing per-row history (ASSUMPTION-002 corollary).

### Constraints

- **CON-001**: The MCP schema flatness rule is **scoped**, not universal — see CON-1401 in [`fix-list-pending-exclude-ids-flat-schema-1.md`](fix-list-pending-exclude-ids-flat-schema-1.md). Only `list[T] | None` was empirically reported to break Claude Desktop / the Cowork harness (the array got coerced to a JSON string), so that one case requires the `Annotated[list[str], Field(default_factory=list)]` workaround. Scalar `T | None` (`since: int | None`, `source_hint: str | None`, `reason_note: str | None`) is the repo's established idiom and has not been reported as a client-compatibility problem. The new `shelf_life_days: int | None = None` parameter therefore follows the scalar-`T | None` idiom rather than carrying a sentinel — this also makes the wire shape mirror the storage encoding (`shelf_life_days INTEGER NULL` → `None` is evergreen, REQ-014) 1:1. The dedicated schema test on `shelf_life_days` (TASK-607) pins the desired `anyOf(int, null)` shape so a future refactor cannot regress it in either direction. List parameters added in this plan (none today) would still require the flat-array workaround.
- **CON-002**: Sweep is a single-process job. The job MUST be registered only when `settings.scheduler_enabled` is True (matches `IngestScheduler` policy). Fork-based deploys are already refused by `PassRegistry` (CON-1604).
- **CON-003**: Migration v7 is append-only. `apply_sqlite` is idempotent (re-applies are guarded by `PRAGMA table_info`).
- **CON-004**: `mise run pre-commit` is the completion criterion. No task is `✅` until pre-commit is green.

### Guidelines

- **GUD-001**: Feature-boundary placement — `quality.py` and the new `set_interpretation` domain wrapper live under `domain/`. The setter MUST NOT import FastAPI or FastMCP types (mirrors `state_machine.py`).
- **GUD-002**: The interpretation setter is **MCP-only** (no HTTP exposure), mirroring why `re_extract` is HTTP-only (PAT-902): interpretation is an LLM-driven judgement, not an operator-driven one, and the HTTP / HTMX UI has no caller that wants to write these columns directly. A future operator-facing "edit interpretation" UI would need a separate HTTP route with its own error-mapping; that is out of scope here.

### Patterns followed

- **PAT-001**: Single state-machine entry point. The sweep transitions through `state_machine.transition`.
- **PAT-902**: Body-clock-style write surface — the interpretation setter is named distinctly from `transition_status` (`set_interpretation`) so the bypass is visible.
- **PAT-1100**: Per-tool projection. Interpretation mode's listing keeps the bare `_pending_listing_item` shape; the new `interpretation_summary` is NOT exposed in this projection (interpretation-job callers already have what they need to read the body; recommendation-job callers fetch it via `get_article_content` extension below).
- **PAT-1600**: Server-issued opaque cursor. The cursor pins `(since, prefilter_strategy, mode)` per pass.

## 2. Implementation Steps

### Implementation Phase 1 — schema migration v7

- GOAL-001: Land the four new columns on `articles` and re-derive audit triggers, with no behaviour change yet.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-001 | Append a `Migration(version=7, ...)` entry to `MIGRATIONS` in [`src/loose_feeds/store/migrations.py`](../src/loose_feeds/store/migrations.py) with `apply_sqlite=_apply_v7_sqlite` and `apply_lance=None`. Description names the four added columns (`interpretation_summary` / `quality` / `shelf_life_days` / `interpreted_at`). | ✅ | 2026-05-24 |
| TASK-002 | Implement `_apply_v7_sqlite(conn)` using the v5-style guarded ALTER pattern: add the four columns under a `PRAGMA table_info(articles)` guard so a re-apply is a no-op, then end with `install_articles_audit_triggers(conn)` (PAT-1501). Create two indices: `idx_articles_interpreted_at(interpreted_at)` for the sweep predicate's `interpreted_at IS NOT NULL` scan, and a partial index `idx_articles_unjudged_pending` on `(created_at, id)` `WHERE status='pending' AND interpreted_at IS NULL` for the interpretation-mode listing path (the predicate is selective once the backlog drains, so the partial index keeps both reads narrow). Post-review: a third partial index `idx_articles_judged_pending(interpreted_at, shelf_life_days, created_at, id) WHERE status='pending' AND interpreted_at IS NOT NULL` was also added (review M3) to keep the sweep predicate and recommendation-mode listing narrow once judged rows accumulate. | ✅ | 2026-05-24 |
| TASK-003 | Extend the `Article` dataclass in [`src/loose_feeds/store/sqlite.py`](../src/loose_feeds/store/sqlite.py) with four nullable fields: `interpretation_summary` (nullable str), `quality` (nullable str), `shelf_life_days` (nullable int), `interpreted_at` (nullable int). Update `_row_to_article` to populate them. | ✅ | 2026-05-24 |

### Implementation Phase 2 — quality vocabulary + interpretation setter (store + domain)

- GOAL-002: Land the closed `Quality` Literal and the audited write surface for setting the three interpretation fields atomically.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-101 | Create a new module `src/loose_feeds/domain/quality.py` exporting `Quality = Literal["concrete", "systematic", "surface"]` and `INTERPRETATION_SUMMARY_MAX_LEN = 4096`. Add `class IllegalInterpretationStatusError(Exception)` and `class InterpretationValidationError(ValueError)`. Module docstring mirrors `reject_reason.py`. Implementation note: `IllegalInterpretationStatusError` is defined in `store/sqlite.py` (where it is raised) and re-exported from `domain/quality.py`, mirroring how `state_machine.py` re-exports `ArticleNotFoundError`. | ✅ | 2026-05-24 |
| TASK-102 | Add `MetadataStore.set_interpretation` to [`src/loose_feeds/store/sqlite.py`](../src/loose_feeds/store/sqlite.py). Keyword-only args: `interpretation_summary: str`, `quality: str`, `shelf_life_days` (nullable int), `interpreted_at: int`. Atomic single-statement UPDATE inside `with self._conn:`, guarded `WHERE id = ? AND status = 'pending'`. The implementation also returns a `was_rejudgement: bool` (true iff the pre-update row had `interpreted_at IS NOT NULL`) so the domain wrapper can pass it to the MCP response (REQ-018). Distinguishes the two failure modes via a pre-check SELECT inside the same `with self._conn:` block — same pattern as `delete_pending_article` — raising `ArticleNotFoundError` if no row matches by id and `IllegalInterpretationStatusError` if the id exists but status is not `pending`. | ✅ | 2026-05-24 |
| TASK-103 | Add `MetadataStore.list_expiry_candidates(now: int) -> list[Article]` returning rows matching REQ-104: `status='pending' AND interpreted_at IS NOT NULL AND shelf_life_days IS NOT NULL AND interpreted_at + shelf_life_days * 86400 <= now`. Used only by the sweep job; ordering by `id ASC` is enough since the sweep visits every candidate. | ✅ | 2026-05-24 |
| TASK-104 | Add `domain.interpretation.set_interpretation` in a new file `src/loose_feeds/domain/interpretation.py`. Signature mirrors the store method minus `interpreted_at` (the domain layer stamps `int(time.time())`); returns the `was_rejudgement` flag from the store. Performs validation (REQ-017), then calls the store. Module docstring states the PAT-001 bypass rationale (status-preserving body-clock-style write, PAT-902 analog). | ✅ | 2026-05-24 |

### Implementation Phase 3 — state machine widening + expiry sweep

- GOAL-003: Add `expired` status and `expiry` actor, register the periodic sweep job under APScheduler.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-201 | Widen `Status` to include `"expired"` and `Actor` to include `"expiry"` in [`src/loose_feeds/domain/state_machine.py`](../src/loose_feeds/domain/state_machine.py). Add the two new entries to `ALLOWED_TRANSITIONS`. | ✅ | 2026-05-24 |
| TASK-202 | Extend `transition()` to clear the four interpretation columns on the `expired → pending` revive edge (parallel to `clear_reject_signals` for the `rejected → pending` edge). Plumb a `clear_interpretation_signals` kwarg through `MetadataStore.transition_status`. Mutually-exclusive guard with explicit interpretation fields (callers cannot both set and clear). | ✅ | 2026-05-24 |
| TASK-203 | Create a new file `src/loose_feeds/scheduler/expiry.py` exposing `make_expiry_job(components)` returning an awaitable callable. The job calls `components.meta.list_expiry_candidates(int(time.time()))` and runs `state_machine.transition(components, aid, "expired", "expiry")` per row, catching `StaleStateError` and `IllegalTransitionError` (logged at INFO — a row that left `pending` between the SELECT and the UPDATE is benign). Log per-tick summary at INFO. | ✅ | 2026-05-24 |
| TASK-204 | Extend [`src/loose_feeds/scheduler/runner.py`](../src/loose_feeds/scheduler/runner.py): in `IngestScheduler.start`, after the ingest job is registered, register the expiry job. APScheduler kwargs match the existing ingest job shape — `trigger="interval"`, `seconds=settings.expiry_sweep_interval_sec`, `id="expiry_sweep"`, `replace_existing=True`, `max_instances=1`, `coalesce=True`. `replace_existing=True` is load-bearing for test-fixture re-init (matches the existing ingest job at `runner.py:71-79`); without it APScheduler raises `ConflictingIdError`. Sweep registration honours `scheduler_enabled`. | ✅ | 2026-05-24 |
| TASK-205 | Add `expiry_sweep_interval_sec: int = 3600` to `AppSettings` (`src/loose_feeds/config/settings.py`). | ✅ | 2026-05-24 |

### Implementation Phase 4 — MCP surface

- GOAL-004: Add the `set_interpretation` tool and extend `list_pending_articles` with `mode`.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-301 | Add `set_interpretation_impl` in [`src/loose_feeds/mcp/server.py`](../src/loose_feeds/mcp/server.py). Parameters mirror the MCP tool annotations (TASK-302). Calls `validate_article_id`, dispatches to `domain.interpretation.set_interpretation`, maps `ArticleNotFoundError` / `IllegalInterpretationStatusError` / `InterpretationValidationError` / bare `ValueError` all to `ValueError` for the FastMCP boundary. Returns `{"id", "interpreted_at", "was_rejudgement"}` (REQ-018). **Revised post-implementation (ALT-008):** the originally-planned `shelf_life_days = -1` sentinel decode was removed — `shelf_life_days` (nullable int) flows through unchanged, matching the storage encoding (REQ-014). | ✅ | 2026-05-24 |
| TASK-302 | Register `set_interpretation` tool inside `build_mcp_server`. Parameter annotations: `id` as `str`; `interpretation_summary` as `Annotated[str, Field(min_length=1, max_length=INTERPRETATION_SUMMARY_MAX_LEN)]`; `quality` as `Quality`; `shelf_life_days` as the scalar nullable-int union annotated with `Field(default=None, ge=0)` and a Python-level default of `None`. Docstring documents the `None`-means-evergreen encoding (REQ-014). **Revised post-implementation (ALT-008):** originally specified with a `Field(default=-1, ge=-1)` sentinel; revised to scalar nullable int once CON-1401's scope was rechecked. | ✅ | 2026-05-24 |
| TASK-303 | Add `mode: PendingListMode` to `list_pending_articles_impl` and the registered tool, where `PendingListMode = Literal["interpretation", "recommendation"]`. Default `"recommendation"` preserves current behaviour. Dispatch: `mode="interpretation"` runs the cheap unjudged listing (TASK-304); `mode="recommendation"` runs the existing prefilter pipeline with the judged restriction (TASK-305). | ✅ | 2026-05-24 |
| TASK-304 | Implement the interpretation-mode listing path via a new `MetadataStore.list_pending_unjudged(limit, since)` that returns rows where `status='pending' AND interpreted_at IS NULL`, ordered `created_at ASC, id ASC` (matches `list_by_status`'s ordering, and uses `idx_articles_unjudged_pending` from TASK-002). The MCP impl overfetches by `len(excluded)` and post-filters by the per-pass seen-set — same shape as the existing `prefilter_strategy="none"` branch. Response uses `_pending_listing_item` + `_empty_prefilter_metadata` so wire shape is constant across modes (REQ-810 in [`feature-prefilter-anchor-1.md`](feature-prefilter-anchor-1.md)). | ✅ | 2026-05-24 |
| TASK-305 | Plumb `judged_only: bool` through `prefilter_vector_topk`. The flag is forwarded to **all four** code paths that read pending rows (REQ-202): (a) `_take_allocated` adds `article.interpreted_at is not None` to its filter chain; (b) `_collect_anchor_floor` adds the same filter on `forced` candidates; (c) `_sample_exploration` switches its pool source from `list_by_status("pending", ...)` to a new `MetadataStore.list_pending_judged(limit=None, since=...)`; (d) the `fallback_history` branch's direct `list_by_status("pending", limit=..., since=...)` call (lines 707-763 of [`domain/prefilter.py`](../src/loose_feeds/domain/prefilter.py)) switches the same way. Centroid payload is unaffected — interested rows are not subject to the judged filter. Per-layer tests (TASK-617) lock each filter point. | ✅ | 2026-05-24 |
| TASK-306 | Extend `PassRegistry._PassEntry` with a `mode: str` field (no default). Make `mode` a required keyword-only parameter on `PassRegistry.start_pass` and `PassRegistry.seen`, alongside `since` and `prefilter_strategy`. The MCP impl always passes the current `mode` value (default `"recommendation"`) into both calls — there is no `""` default on the registry side that could spuriously mismatch the impl-side `"recommendation"` default. `PassParameterMismatchError` covers a mode flip mid-pass (REQ-203). | ✅ | 2026-05-24 |
| TASK-307 | Update the FastMCP-tool docstring for `list_pending_articles` to document `mode`. Note the per-mode candidate pool and that `mode` is pinned per pass. | ✅ | 2026-05-24 |
| TASK-308 | Extend `get_article_content` projection in [`src/loose_feeds/mcp/server.py`](../src/loose_feeds/mcp/server.py) to include `interpretation_summary`, `quality`, `shelf_life_days`, `interpreted_at`. This is the read surface the recommendation job calls when it needs the labels alongside the body. | ✅ | 2026-05-24 |
| TASK-309 | Extend `_history_item` projection (consumed by `get_user_history`) to include the same four interpretation fields, so `expired` rows surfaced under `status="expired"` carry their judgement context. `_pending_listing_item` is **not** widened — PAT-1100 per-tool projection keeps the triage path narrow; interpretation-mode callers that need the body use `get_article_content`. (TASK-308 / TASK-309 are split because the two projections belong to different read contracts per PAT-1100; updating them under one task would conflate them.) | ✅ | 2026-05-24 |

### Implementation Phase 5 — submit / revive for `expired`

- GOAL-005: Symmetric revive handling for `expired` rows on `submit_url`.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-401 | Add `class SubmitExpiredError(SubmitError)` in [`src/loose_feeds/domain/submit.py`](../src/loose_feeds/domain/submit.py) carrying `article_id` and `expired_at` (set from `existing.updated_at`; the precise moment is recoverable from `articles_audit`). | ✅ | 2026-05-24 |
| TASK-402 | Extend `submit_url` with `revive_expired: bool = False`. After the `existing.status == "rejected"` branch, add a parallel `existing.status == "expired"` branch: refuse with `SubmitExpiredError` unless `revive_expired=True`, in which case call `_attempt_revive(components, existing.id, canon)`. The helper already handles race-tolerant outcomes via `IllegalTransitionError` and `StaleStateError` rebinding. | ✅ | 2026-05-24 |
| TASK-403 | Generalise `_attempt_revive` to handle two expected from-states. Race-outcome handling: re-read post-failure; if now `pending`, return idempotent success; if now `rejected`, raise `SubmitRejectedError`; if now `expired`, raise `SubmitExpiredError`; otherwise generic `SubmitError`. Cross-flag race asymmetry is intentional fail-safe (review C2): the caller's opt-in is NOT threaded into the helper, so a `revive_rejected=True` call that races into `expired` raises `SubmitExpiredError` (asking the caller to re-confirm intent under the new flag) rather than silently consenting to the parallel revive. | ✅ | 2026-05-24 |
| TASK-404 | Extend the MCP `submit_url` tool with `revive_expired: bool = False`. Update docstring. Map `SubmitExpiredError` through the existing `SubmitError → ValueError` boundary (already covered by the catch-all `except SubmitError`). | ✅ | 2026-05-24 |
| TASK-405 | HTTP submit route ([`src/loose_feeds/api/routes_submit.py`](../src/loose_feeds/api/routes_submit.py)) — map `SubmitExpiredError` to HTTP 409 with a structured detail including `article_id`. Mirror the existing `SubmitRejectedError` mapping. | ✅ | 2026-05-24 |

### Implementation Phase 6 — HTTP surface widening (Status)

- GOAL-006: `Status` widening flows through HTTP without breaking type-check or rendering.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-501 | Verify that the `status` query parameter in [`src/loose_feeds/api/routes_articles.py`](../src/loose_feeds/api/routes_articles.py) (typed on the optional `Status` Literal) accepts `expired`. The widened `Status` Literal flows through automatically — no source change is required beyond confirmation. | ✅ | 2026-05-24 |
| TASK-502 | HTMX `/articles` page templates — if any template hard-codes the status set, widen accordingly. Search [`src/loose_feeds/web/`](../src/loose_feeds/web/) and adjust. Result: only `web/routes.py::_STATUS_DISPLAY_ORDER` hard-codes the status set (controls the sites-page per-status counts column); templates are status-agnostic. Widened to include `"expired"`. | ✅ | 2026-05-24 |

### Implementation Phase 7 — tests

- GOAL-007: Each REQ / PAT / RISK has at least one direct test; coverage floor stays ≥ 80% with `--cov-branch`.

| Task     | Description | Completed | Date |
|----------|-------------|-----------|------|
| TASK-601 | Migration test: applying v7 against a v6 fixture adds the four columns nullable, the index, re-runs trigger install. Re-apply is a no-op (idempotent). Existing rows have `interpreted_at IS NULL` (REQ-005, unjudged default). | ✅ | 2026-05-24 |
| TASK-602 | Three-state encoding tests: rows with `interpreted_at IS NULL`, `(interpreted_at, shelf_life_days=NULL)`, and `(interpreted_at, shelf_life_days=N)` round-trip through the dataclass and SQL queries with the right state-distinguishing predicates. | ✅ | 2026-05-24 |
| TASK-603 | `set_interpretation` happy path: atomic write of all four columns; subsequent read returns the values; `articles_audit` has an UPDATE row whose `new_row.interpreted_at IS NOT NULL` and `old_row.interpreted_at IS NULL` (REQ-400 forensic recipe). Audit-row check is covered by TASK-621 (full 4-step chain). | ✅ | 2026-05-24 |
| TASK-604 | `set_interpretation` validation: empty / whitespace-only summary, over-length summary, negative `shelf_life_days`, invalid `quality` each raise the right exception class and map to MCP `ValueError`. | ✅ | 2026-05-24 |
| TASK-605 | `set_interpretation` status guard: calling on `recommended` / `rejected` / `interested` / `expired` rows raises `IllegalInterpretationStatusError` mapped to `ValueError`. | ✅ | 2026-05-24 |
| TASK-606 | `set_interpretation` overwrite: re-judging a pending row that already has `interpreted_at` set overwrites all four fields and advances `interpreted_at` to the new wall-clock. The MCP response carries `was_rejudgement=true` for the second call and `was_rejudgement=false` for the first (REQ-018). | ✅ | 2026-05-24 |
| TASK-606b | `set_interpretation` re-judgement shifts the expiry deadline (RISK-003): a row that would have been swept under the original `shelf_life_days` is no longer in `list_expiry_candidates` after a re-judge with a larger `shelf_life_days`; symmetrically, a shorter re-judge brings a previously-out-of-window row into the candidate set on the next sweep tick. Test against the real store. | ✅ | 2026-05-24 |
| TASK-607 | `set_interpretation` rendered-schema test: `mcp.list_tools()` introspection shows `shelf_life_days` rendered as `anyOf: [{type:"integer", minimum:0}, {type:"null"}]` with `default: null`, and the sibling non-nullable parameters (`id`, `interpretation_summary`, `quality`) carry NO `anyOf` (CON-001). **Revised post-implementation (ALT-008):** originally asserted the sentinel shape (`type:"integer"`, `default:-1`, `minimum:-1`); revised to assert the scalar-nullable shape once CON-1401's scope was rechecked. | ✅ | 2026-05-24 |
| TASK-608 | Expiry sweep: a row with `(judged, finite, past deadline)` is transitioned exactly once per sweep tick; the resulting `articles_audit` row matches the REQ-400 recipe for "expiry sweep." Audit-row recipe check is covered by TASK-621. | ✅ | 2026-05-24 |
| TASK-609 | Expiry sweep negative cases (all assert "still pending" after sweep): unjudged pending, judged-evergreen pending, judged-finite within window, `recommended` past the deadline, `interested`, `rejected`. (RISK-001 — exhaustive non-eligibility.) Covered split across `list_expiry_candidates` store-level test (predicate's `status='pending'` + `interpreted_at`/`shelf_life_days` conjuncts mechanically exclude `unjudged` / `evergreen` / `within-window` / `interested` / `rejected`) and integration-level `test_expiry_sweep_leaves_recommended_past_deadline_untouched`. | ✅ | 2026-05-24 |
| TASK-610 | Expiry sweep concurrency: a row transitioned to `recommended` between `list_expiry_candidates` and `transition` is observed via `StaleStateError`, logged at INFO, sweep continues to next row (RISK-002). | ✅ | 2026-05-24 |
| TASK-611 | Status round-trip: `get_user_history(status="expired")` and `GET /api/articles?status=expired` both accept and return expired rows; their projections include `interpretation_summary` / `quality` / `shelf_life_days` / `interpreted_at`. | ✅ | 2026-05-24 |
| TASK-612 | Submit revive of `expired`: default `revive_expired=False` raises `SubmitExpiredError` (HTTP 409, MCP `ValueError`). With `revive_expired=True`, row transitions to `pending`, all four interpretation columns are NULL after revive (REQ-103); audit row matches the revive recipe. Audit-row check folded into TASK-621. | ✅ | 2026-05-24 |
| TASK-613 | Submit revive race: two concurrent `submit_url(revive_expired=True)` calls — one succeeds with `revived=True`, the other returns `revived=False` idempotent (`_attempt_revive` re-read path). | ✅ | 2026-05-24 |
| TASK-614 | Submit revive precedence: an excluded URL that also happens to have an `expired` row raises `SubmitExcludedError` first (REQ-302). | ✅ | 2026-05-24 |
| TASK-615 | Submit revive forensics: re-submit of an `expired` row clears the interpretation columns; an `articles_audit` UPDATE row matches REQ-400 "user revive of expired" recipe. Covered by TASK-621 chain (row 4 asserts `old.status=expired`, `new.status=pending`, and all four interpretation columns NULL). | ✅ | 2026-05-24 |
| TASK-616 | `list_pending_articles(mode="interpretation")`: returns only unjudged pending; judged rows never surface; cursor works (multiple pages drain monotonically; drain signal `cursor == ""`). | ✅ | 2026-05-24 |
| TASK-617 | `list_pending_articles(mode="recommendation")`: returns only judged pending; an unjudged pending row never appears in any of the four layers — anchor / centroid / exploration / fallback_history (REQ-202 / S1 review fix). Each layer is exercised independently: anchor coverage uses a curated anchor that matches an unjudged row (must not surface); centroid coverage uses an unjudged row whose vector is close to the interested centroid; exploration coverage uses an unjudged row in a pending pool above the exploration sample size; fallback_history coverage forces `interested < HISTORY_THRESHOLD` and asserts the unjudged row is filtered from the cold-start unfiltered pool. | ✅ | 2026-05-24 |
| TASK-618 | Mid-pass mode flip: `mode="interpretation"` continuation call with `mode="recommendation"` raises `PassParameterMismatchError` mapped to `ValueError`. | ✅ | 2026-05-24 |
| TASK-619 | Interpretation-mode mid-pass self-mutation (REQ-204): start a pass, call `set_interpretation` on returned ids, request next page — confirm zero duplicates and that the once-unjudged items do not surface again (their ids are in the seen-set). | ✅ | 2026-05-24 |
| TASK-620 | Interpretation-mode rendered-schema test: `mode` is a flat `string` enum, no `anyOf`; default `"recommendation"`. | ✅ | 2026-05-24 |
| TASK-621 | Audit completeness sweep: a fixture that exercises insert → set_interpretation → expire → revive yields four `articles_audit` rows whose state-pairs match the REQ-400 recipe in order (PAT-1500 mechanical coverage). | ✅ | 2026-05-24 |
| TASK-622 | `pre-commit` green: `mise run pre-commit` passes (CON-004). Coverage stays ≥ 80% with `--cov-branch`. Final result: 761 tests pass, 92.88% coverage. | ✅ | 2026-05-24 |

## 3. Alternatives

- **ALT-001 — `shelf_life_days IS NULL` overload for both "unjudged" and "evergreen".** Rejected (REQ-005 rationale): two distinct semantic states cannot share one encoding without surfacing a separate marker elsewhere. The introduced `interpreted_at` column is small (8 bytes nullable) and doubles as forensic information for the recipe in REQ-400.
- **ALT-002 — Fold the negative ranking signal (`recommended → rejected` history into prefilter) into this plan.** Deferred (per request's explicit "out of scope" note). It is a `domain/prefilter.py` change, independent of the schema and sweep work here. One forward-pointer for the eventual implementer: the new `pending → expired` and `expired → pending` audit rows are NOT user-driven negative signals and must be filtered out of the negative-signal source set — keying on the state-pair (`old.status='recommended' AND new.status='rejected'`) already excludes them, but any implementation that broadens to "anything that exited `pending`" must explicitly exclude `actor='expiry'`-equivalent edges (identifiable via the REQ-400 recipe).
- **ALT-003 — Sweep elapsed time measured from `fetched_at` instead of `interpreted_at`.** Rejected (the user's explicit decision after the design question). The `interpreted_at` basis honours the design intent that unjudged items drain by being judged, not by time; tying expiry to `fetched_at` would expire long-backlog rows in the same tick as their first judgement.
- **ALT-004 — Silent revive of `expired` on `submit_url` (no `revive_expired` flag).** Rejected (the user's explicit decision). The opt-in mirrors `revive_rejected` and lets caller intent be inspected; the symmetry simplifies the boundary error mapping.
- **ALT-005 — Add `quality` to the LanceDB schema for cheap pre-filtering.** Rejected (PAT-005: status / labels live only in SQLite to avoid sync drift). LanceDB stays the vector + body store.
- **ALT-006 — Two separate MCP tools (`list_unjudged_pending` and `list_pending_articles`) instead of a `mode` arg.** Rejected: doubles the tool surface for a one-axis switch and would require duplicate cursor / pass machinery. The Literal-narrowed `mode` parameter is a cleaner shape and pins per pass.
- **ALT-007 — Overload the existing `summary` column for both recommend-time and interpretation-time text.** Rejected (REQ-002): the two writers and their consumers are different — recommender-Japanese-user-facing vs objective-LLM-handoff. Overloading would conflate them and obstruct future tooling that wants both simultaneously.
- **ALT-008 — `shelf_life_days: int = -1` sentinel on the MCP wire (`-1` = evergreen).** Considered and initially adopted; reverted after noticing CON-1401 in [`fix-list-pending-exclude-ids-flat-schema-1.md`](fix-list-pending-exclude-ids-flat-schema-1.md) restricts the no-`anyOf` rule to `list[T] | None` (the empirically-reported symptom). Scalar `T | None` is the repo's established idiom — adopting a sentinel for `shelf_life_days` would have introduced a one-off translation layer that did not exist for any other scalar nullable parameter in the codebase.
- **ALT-009 — `is_evergreen: bool` plus `shelf_life_days: int` two-field encoding.** Rejected: the wire only needs to convey one signal ("how long is the judgement valid"), and `interpreted_at` is server-stamped so the wire never carries it. Splitting the one signal across two fields would be pure redundancy at the boundary while the storage already encodes the three states across `interpreted_at` + `shelf_life_days`. See also ALT-008 / CON-001 — the two alternatives share the same misreading of CON-1401 as their motivation (both presume scalar `T | None` is forbidden, which it is not).

## 4. Dependencies

- **DEP-001**: SQLite ≥ 3.24 (already required, REQ-401 in `MetadataStore.__init__`). No new SQL surface used.
- **DEP-002**: APScheduler `AsyncIOScheduler` (already used by `IngestScheduler`). No new package.
- **DEP-003**: FastMCP / Pydantic v2 (already used). Schema rendering for `shelf_life_days: int | None` is verified by TASK-607 — the rendered shape is `anyOf: [{type:integer, minimum:0}, {type:null}]` with `default: null`, matching the scalar `T | None` idiom used elsewhere in `mcp/server.py`.
- **DEP-004**: No LanceDB schema changes. `apply_lance` is `None` for migration v7.

## 5. Files

- **FILE-001**: [`src/loose_feeds/store/migrations.py`](../src/loose_feeds/store/migrations.py) — add v7 migration (TASK-001 / TASK-002).
- **FILE-002**: [`src/loose_feeds/store/sqlite.py`](../src/loose_feeds/store/sqlite.py) — extend `Article` (TASK-003), add `set_interpretation` / `list_expiry_candidates` / `list_pending_unjudged` / `list_pending_judged`, extend `transition_status` with `clear_interpretation_signals` (TASK-102 / TASK-103 / TASK-202 / TASK-304 / TASK-305).
- **FILE-003**: [`src/loose_feeds/store/audit.py`](../src/loose_feeds/store/audit.py) — extend forensic-recipe docstring (REQ-400).
- **FILE-004**: `src/loose_feeds/domain/quality.py` — new (TASK-101).
- **FILE-005**: `src/loose_feeds/domain/interpretation.py` — new (TASK-104).
- **FILE-006**: [`src/loose_feeds/domain/state_machine.py`](../src/loose_feeds/domain/state_machine.py) — widen `Status` / `Actor`, extend `ALLOWED_TRANSITIONS`, plumb `clear_interpretation_signals` (TASK-201 / TASK-202).
- **FILE-007**: [`src/loose_feeds/domain/submit.py`](../src/loose_feeds/domain/submit.py) — `SubmitExpiredError`, `revive_expired` plumbing, `_attempt_revive` generalization (TASK-401 / TASK-402 / TASK-403).
- **FILE-008**: [`src/loose_feeds/domain/prefilter.py`](../src/loose_feeds/domain/prefilter.py) — plumb `judged_only` through the three layers (TASK-305).
- **FILE-009**: [`src/loose_feeds/domain/pass_registry.py`](../src/loose_feeds/domain/pass_registry.py) — pin `mode` in `_PassEntry` (TASK-306).
- **FILE-010**: `src/loose_feeds/scheduler/expiry.py` — new (TASK-203).
- **FILE-011**: [`src/loose_feeds/scheduler/runner.py`](../src/loose_feeds/scheduler/runner.py) — register expiry job (TASK-204).
- **FILE-012**: [`src/loose_feeds/config/settings.py`](../src/loose_feeds/config/settings.py) — `expiry_sweep_interval_sec` (TASK-205).
- **FILE-013**: [`src/loose_feeds/mcp/server.py`](../src/loose_feeds/mcp/server.py) — new `set_interpretation` tool, `mode` parameter on `list_pending_articles`, projection updates (TASK-301 / TASK-302 / TASK-303 / TASK-304 / TASK-307 / TASK-308).
- **FILE-014**: [`src/loose_feeds/api/routes_submit.py`](../src/loose_feeds/api/routes_submit.py) — `SubmitExpiredError → 409` (TASK-405).
- **FILE-015**: [`src/loose_feeds/web/`](../src/loose_feeds/web/) — only if any template hard-codes the status set (TASK-502).
- **FILE-016**: New tests under `tests/` mirroring the structure of `tests/domain/`, `tests/store/`, `tests/mcp/`, `tests/scheduler/` (TASK-601 … TASK-621).

## 6. Testing

- **TEST-001**: Migration v7 idempotency and column shape (TASK-601).
- **TEST-002**: Three-state encoding round-trip (TASK-602).
- **TEST-003**: `set_interpretation` happy path + audit (TASK-603, PAT-1500 coverage).
- **TEST-004**: `set_interpretation` validation matrix (TASK-604).
- **TEST-005**: `set_interpretation` status guard (TASK-605).
- **TEST-006**: `set_interpretation` overwrite semantics (TASK-606).
- **TEST-007**: `set_interpretation` MCP schema flatness (TASK-607, CON-001).
- **TEST-008**: Expiry sweep transitions matched candidate (TASK-608).
- **TEST-009**: Expiry sweep leaves all non-eligible rows untouched — six exhaustive negatives (TASK-609, RISK-001).
- **TEST-010**: Expiry sweep concurrency `StaleStateError` tolerance (TASK-610, RISK-002).
- **TEST-011**: `Status="expired"` round-trips through `get_user_history` + HTTP (TASK-611).
- **TEST-012**: `submit_url` expired refuse-and-revive + interpretation clear (TASK-612, REQ-103).
- **TEST-013**: `submit_url` expired revive race (TASK-613, race surface from `_attempt_revive`).
- **TEST-014**: `submit_url` excluded supersedes expired (TASK-614, REQ-302).
- **TEST-015**: `submit_url` revive forensic recipe (TASK-615, REQ-400).
- **TEST-016**: `list_pending_articles(mode="interpretation")` end-to-end (TASK-616).
- **TEST-017**: `list_pending_articles(mode="recommendation")` end-to-end with anchor / centroid / exploration restricted to judged (TASK-617).
- **TEST-018**: Mid-pass mode flip refused (TASK-618, REQ-203).
- **TEST-019**: Mid-pass interpretation self-mutation produces no duplicates (TASK-619, REQ-204).
- **TEST-020**: `list_pending_articles` `mode` parameter MCP schema flatness (TASK-620, CON-001).
- **TEST-021**: End-to-end audit chain through insert → set_interpretation → expire → revive (TASK-621, PAT-1500).
- **TEST-022**: `mise run pre-commit` (TASK-622, CON-004).

## 7. Risks & Assumptions

- **RISK-001**: The expiry sweep is the highest-risk new write — it is the only auto-driven irreversible-feeling transition. The mitigations are the structural REQ-104 criterion (no unjudged / no evergreen / no `recommended` ever expires) and the test-side exhaustive negatives (TASK-609). The user revive edge (REQ-300) is the operator's recovery path.
- **RISK-002**: The sweep operates on a snapshot from `list_expiry_candidates` and may race with state-machine writes that transition the row to a non-`pending` state. Handled by `StaleStateError` from `transition_status`'s guarded UPDATE; the sweep logs and continues.
- **RISK-003**: Re-judgement of an already-judged pending row (REQ-007) is allowed. If the recommender's prompt produces a different `shelf_life_days` on a second pass, the sweep's expiry deadline changes mid-life. This is intentional — the design treats interpretation as overwritable as long as the row is still pending.
- **RISK-004**: The forensic recipe relies on column-set diffs to identify the writer (no parallel intent log). Two future writers whose column-set diffs are identical would collide on the recipe. Today no such pair exists. New writers MUST update the REQ-400 recipe.
- **RISK-005**: Migration v7's `interpretation_summary` is empty-by-default for legacy rows. Recommendation-mode listings post-v7 deploy will see zero judged rows until the interpretation job catches up — operator-visible behaviour change. The interpretation job's backlog drain is the recovery path.
- **RISK-006**: The `judged_only` plumbing through `prefilter_vector_topk` adds a filter at every layer. A bug that drops the filter on one layer (e.g., exploration sampling) silently surfaces unjudged rows to the recommendation job, which would re-judge instead of recommend. TASK-617 + a per-layer assertion in tests close this.
- **ASSUMPTION-001**: The interpretation job is single-instance (matches CON-002 single-process assumption). Multi-instance interpretation would race on `set_interpretation` overwrites; refused by the existing `PassRegistry` fork detection.
- **ASSUMPTION-002**: The recommender SKILL will call `set_interpretation` before `mark_recommended` / `mark_rejected` for any given pending row. The MCP layer does NOT enforce ordering — `mark_recommended` on an unjudged pending row is still legal (would set `summary` / `recommend_category` without touching the interpretation columns). The plan does not introduce that ordering constraint because it would mean the recommender SKILL change happens in two repos at once. Corollary for the audit chain: an interpretation row may legally sit between ingest and the recommender's first write, and a re-judgement row may sit between any two state-machine edges on the same `pending` row — readers reconstructing per-row history must scan the full chain rather than adjacent pairs (this is the multi-step case called out in REQ-400).
- **ASSUMPTION-003**: `now()` for the sweep deadline is wall-clock seconds (`int(time.time())`), matching `fetched_at` / `created_at` / `updated_at` semantics everywhere else.

## 8. Related Specifications / Further Reading

- [`plan/refactor-articles-write-audit-1.md`](refactor-articles-write-audit-1.md) — PAT-1500 / PAT-1501 audit-trigger contract.
- [`plan/feature-feedback-signal-split-1.md`](feature-feedback-signal-split-1.md) — model for closed-vocabulary domain modules (`reject_reason.py` → `quality.py`).
- [`plan/feature-list-pending-cursor-1.md`](feature-list-pending-cursor-1.md) — `PassRegistry` cursor model and pinned-parameter contract.
- [`plan/feature-prefilter-anchor-1.md`](feature-prefilter-anchor-1.md) — `prefilter_vector_topk` layer model for the `judged_only` plumbing.
- [`plan/refactor-content-storage-lancedb-1.md`](refactor-content-storage-lancedb-1.md) — PAT-005 status-only-in-SQLite rationale, motivates ALT-005.
- [`plan/refactor-recommendation-only-1.md`](refactor-recommendation-only-1.md) — re-extract / `refresh_article_body` pattern reused by `set_interpretation` (PAT-902 analog).

## 9. Post-implementation notes

Adjustments made after the initial implementation pass, all driven by a single round of code review (see review log in the implementation conversation):

- **REQ-013 wording (M2)**: replaced the imprecise "expires the same calendar day" phrasing with a guarantee-only statement — the deadline is `interpreted_at + shelf_life_days * 86400`, the sweep transitions the row at some later tick after that deadline, and the exact expiry instant is intentionally not specified. The implementation stays second-granular (`<= now`); recommender SKILLs that need a calendar-day semantic encode it via their choice of `shelf_life_days` + judgement timing.
- **Third partial index (M3)**: TASK-002 originally specified two indices (`idx_articles_interpreted_at` flat + `idx_articles_unjudged_pending` partial). A third partial index `idx_articles_judged_pending(interpreted_at, shelf_life_days, created_at, id) WHERE status='pending' AND interpreted_at IS NOT NULL` was added inside the v7 migration to keep the expiry sweep predicate and the recommendation-mode listing pool narrow once judged rows accumulate.
- **PAT-1501 unconditional install (C1)**: `_apply_v7_sqlite` calls `install_articles_audit_triggers(conn)` unconditionally (the helper internally no-ops when `articles` is absent). The early-return short-circuit was removed so the contract "every migration that touches `articles` columns ends with trigger reinstall" stays mechanically visible.
- **`_attempt_revive` fail-safe docstring (C2)**: the helper's cross-flag race asymmetry was made explicit in the docstring — a `revive_rejected=True` call that races into `expired` raises `SubmitExpiredError` (and symmetric for the parallel case), asking the caller to re-confirm intent under the matching flag rather than silently consenting to a parallel revive.
- **Test fixture default (review H2)**: `_seed_pending` / `_seed_pending_at` keep `interpret=False` as the default (matches a fresh-ingest row pre-interpretation). Tests that list under the default `mode="recommendation"` pass `interpret=True` explicitly. Default-to-judged would have silently hidden which tests depend on judgement.
- **Status header**: updated to `Completed`.

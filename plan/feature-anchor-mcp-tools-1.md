---
goal: Expose anchor curation (create / delete / list) on the MCP tool surface with a hard upper bound of 100 anchors, reversing the REQ-710 "HTTP-only" stance for anchor management.
version: 1.0
date_created: 2026-05-18
owner: irisTa56
status: 'Planned'
tags: ['feature', 'mcp', 'anchors', 'curation']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

Anchors are operator-curated free-text topics that act as a recall-safety floor inside `prefilter_vector_topk` (REQ-705 / REQ-807). Each anchor row carries a one-time `embed_query` embedding (CON-701) consulted on every prefilter pass. Today, curation is HTTP-only by deliberate choice ([src/loose_feeds/api/anchors.py:7-8](../src/loose_feeds/api/anchors.py#L7-L8), REQ-710 / PRD §5.4): anchors were treated as parallel to site management — a one-off human activity not appropriate for the LLM tool surface.

That stance is reversed by this plan. The reasoning is narrow and bounded: the only LLM-driven cost vector on the curation path is the single `embed_query` call inside `create_anchor` ([src/loose_feeds/domain/anchors.py:71](../src/loose_feeds/domain/anchors.py#L71)); `delete_anchor` and `list_anchors` do zero embedding work and zero network I/O beyond SQLite. A hard cap of 100 anchors makes the worst-case Voyage exposure deterministic (`MAX_ANCHORS * embed_query 1-call`) regardless of how aggressively a recommender chooses to call the new tools, which closes the cost concern that motivated REQ-710 in the first place. Site management remains HTTP-only — site registration genuinely is a one-off human activity with no LLM utility — and this plan does NOT touch the site surface.

Three MCP tools are added: `list_anchors`, `create_anchor`, `delete_anchor`. They are thin closures over the existing `domain/anchors.py` entry points, following the `submit_url` precedent (PAT-002 — one domain function shared by HTTP and MCP, so error mapping is the only per-surface code).

## 1. Requirements & Constraints

### Anchor-count cap

- **REQ-1001**: `domain/anchors.py` MUST define a module-level constant `MAX_ANCHORS = 100`. This is the only place the cap is encoded — no `Settings` field, no env override. Hard-coded because the cap exists to bound Voyage API exposure under LLM-driven curation; allowing operators to lift the cap via env would move the responsibility onto operations and re-open the cost concern the cap was added to close.
- **REQ-1002**: `create_anchor` MUST raise a new `AnchorLimitExceededError` (subclass of bare `Exception`, defined in `store/sqlite.py` next to `AnchorExistsError`/`AnchorNotFoundError`, re-exported through `domain/anchors.py.__all__`) when the insert would push the total row count above `MAX_ANCHORS`. The check MUST be enforced inside the SQL writer (REQ-1003), not as a pre-check in `domain/anchors.py`. The MCP layer wraps every domain anchor error in `ValueError(str(exc))` (REQ-1007) so the wire-visible failure shape is uniform across `Empty`/`Exists`/`Limit`; this is why the limit error is `Exception`-based like its siblings rather than `ValueError`-based.
- **REQ-1003**: `MetadataStore.add_anchor` ([src/loose_feeds/store/sqlite.py:781](../src/loose_feeds/store/sqlite.py#L781)) MUST accept a `max_anchors: int = MAX_ANCHORS` keyword-only argument and enforce the cap atomically. Implementation MUST be a conditional INSERT of the shape `INSERT INTO anchors (...) SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM anchors) < ?`, then a `cur.rowcount == 0` check to detect "no row inserted". A `rowcount == 0` after this INSERT MUST raise a new `AnchorLimitExceededError` (defined in `store/sqlite.py` alongside `AnchorExistsError`/`AnchorNotFoundError` — subclass of bare `Exception` to match its siblings; the MCP layer wraps it in `raise ValueError(str(exc)) from exc` so the base class is opaque to the wire) and re-exported through `domain/anchors.py`. The pre-existing `AnchorExistsError` path (UNIQUE collision on `text`) MUST remain distinguishable from the limit path so HTTP and MCP can map them differently. When both conditions trigger simultaneously (concurrent insert of the same `text` at the cap boundary), the cap check fires first because the conditional `WHERE` is evaluated before the UNIQUE constraint — the loser of such a race sees `AnchorLimitExceededError`, not `AnchorExistsError`. This precedence is incidental, not load-bearing; callers MUST treat both as conflict-on-current-state.
- **REQ-1004**: Failed inserts (limit OR unique collision) MUST NOT call `components.invalidate_anchor_cache()`. The existing `create_anchor` already orders invalidation strictly after the store call returns; the new exception path inherits that ordering.

### MCP tool surface

- **REQ-1005**: `src/loose_feeds/mcp/server.py` MUST register three tools — `list_anchors`, `create_anchor`, `delete_anchor` — each as a thin `@mcp.tool` closure delegating to a module-scope `*_impl` function, matching the existing pattern documented at [src/loose_feeds/mcp/server.py:57-65](../src/loose_feeds/mcp/server.py#L57-L65) (module-scope so tests can call `*_impl` directly with a synthetic `components`).
- **REQ-1006**: `list_anchors_impl(components)` MUST return `list[dict[str, Any]]` shaped as `{"id": int, "text": str, "created_at": int}` per row. The `embedding` bytes MUST NOT be in the response — same projection as `AnchorOut` in [src/loose_feeds/api/anchors.py:43-48](../src/loose_feeds/api/anchors.py#L43-L48). Wire bandwidth aside, exposing raw float32 bytes to an LLM tool is pure noise.
- **REQ-1007**: `create_anchor_impl(components, text)` MUST return the same `{"id", "text", "created_at"}` projection as `list_anchors_impl`. It MUST translate `AnchorTextEmptyError`, `AnchorExistsError`, and `AnchorLimitExceededError` into `ValueError` with the exception's stringified message, following the existing MCP error-mapping convention ([src/loose_feeds/mcp/server.py:162-168](../src/loose_feeds/mcp/server.py#L162-L168)). FastMCP surfaces `ValueError` as a tool error, so an LLM sees a structured failure rather than a 500.
- **REQ-1008**: `delete_anchor_impl(components, anchor_id)` MUST return `{"id": anchor_id}` on success and translate `AnchorNotFoundError` into `ValueError`. The id parameter is typed `int` to match `MetadataStore.delete_anchor`'s signature; FastMCP's schema layer rejects non-integers before the impl runs.
- **REQ-1009**: None of the three new tools take a `components` parameter on their public schema — the `build_mcp_server` closures capture it, same as every existing tool. REQ-005 (clean tool schema) is load-bearing for the recommender prompt budget.

### HTTP-side parity

- **REQ-1010**: `api/anchors.py::post_anchor` MUST gain an `AnchorLimitExceededError` branch and map it to `HTTPException(status_code=409)`. 409 is reused (the same status the existing `AnchorExistsError` branch uses) because both errors are "the create conflicts with current state" semantically; the distinguishing information is in the response `detail` string. Adding a third HTTP status (e.g. 429) would imply rate-limiting semantics that do not apply — the cap is not a rate, it is a steady-state inventory ceiling.
- **REQ-1011**: The HTMX route in `web/routes.py` that mirrors `api/anchors.py` MUST gain the same `AnchorLimitExceededError` mapping. The two HTTP surfaces have always agreed on error mapping ([src/loose_feeds/domain/anchors.py:3-7](../src/loose_feeds/domain/anchors.py#L3-L7)) and must keep doing so — drift between the JSON router and the HTMX page is exactly what `domain/anchors.py` exists to prevent.

### Documentation

- **REQ-1012**: Three doc surfaces carry the "anchor management is HTTP-only" claim today and MUST be updated in lockstep so the on-disk truth and the documented invariant match:
  - `docs/prd.md` §5.4 line 135 (PRD): "Site management ... and anchor management (`/api/anchors`, see §5.5) are HTTP-only — both are one-off human curation activities, not part of the recommender's tool surface." MUST be rewritten so anchor management is documented as MCP-exposed with a hard count cap; site management stays HTTP-only with the unchanged rationale.
  - `src/loose_feeds/api/anchors.py:7-8` (module docstring): "The MCP surface deliberately does NOT expose these endpoints — anchors are a human-curation concern, parallel to site management (REQ-710, PRD §5.4)." MUST be rewritten to describe the bounded-cost-via-cap reasoning that supersedes REQ-710 and to cross-link this plan.
  - `CLAUDE.md` `prefilter_vector_topk` bullet: "the **anchor** cache by `domain/anchors.py::create_anchor / delete_anchor` (HTTP-only)" MUST drop the `(HTTP-only)` qualifier — invalidation is driven by the domain function regardless of surface. The "Site management is HTTP-only" bullet in `CLAUDE.md` does NOT mention anchors and requires no edit.

### Guidelines & patterns

- **GUD-1001**: New tools follow the `submit_url` precedent (PAT-002): one `domain/anchors.py` function, two surface adapters (HTTP + MCP), one error class per failure mode. Do NOT duplicate normalization or cache-invalidation logic at the MCP layer.
- **PAT-1001**: The cap-enforcement contract lives on `MetadataStore.add_anchor` (REQ-1003), not on its callers. The `max_anchors` parameter is keyword-only with a default of `MAX_ANCHORS` so production code calls `add_anchor(...)` without thinking about the cap — the SQL writer itself is the choke point (CON-1001). Tests MAY override `max_anchors=` to exercise cap boundaries without re-creating 100 fixture rows; they do NOT need to pass it on every fixture-setup call. The "force every call site to acknowledge the cap" defense is misaligned with the actual threat: the only production call site is `domain/anchors.py::create_anchor`, and the SQL-level enforcement protects against the threat (concurrent inserts at the boundary) without help from the caller.

### Constraints

- **CON-1001**: The cap MUST be enforced at the SQL layer, not by a Python-level pre-check in `domain/anchors.py`. A pre-check of the shape "count, then INSERT if under limit" is a check-then-act race; two concurrent MCP calls with the cache cold would both see `count == 99` and both proceed to insert.
- **CON-1002**: The cap value (100) is chosen to comfortably exceed `prefilter.MULTIMODAL_HISTORY_THRESHOLD = CLUSTER_COUNT * HISTORY_THRESHOLD = 60` and the practical "things I genuinely want never to miss" inventory while staying well inside Voyage's free-tier comfort. At 100 anchors, the lifetime Voyage cost is exactly 100 `embed_query` calls (CON-701 — anchors embed once at insert and never re-embed), so even if an LLM exhausts the cap on day one, the total cost is one batched embed of 100 short strings (≤ 1 cent at current Voyage pricing). Lower would reject legitimate operator usage; higher would erode the floor's signal-to-noise inside `prefilter_vector_topk` because the anchor floor would dominate the centroid + exploration budget.

## 2. Implementation Steps

### Implementation Phase 1 — Store-layer cap

- GOAL-001: Atomic anchor-count cap enforced at the SQL layer with a distinct error class.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | In `src/loose_feeds/store/sqlite.py`, define `class AnchorLimitExceededError(Exception)` next to `AnchorExistsError` / `AnchorNotFoundError`. Docstring states the SQL-level enforcement (REQ-1003) and that the count is checked atomically. | |  |
| TASK-002 | Add a keyword-only `max_anchors: int = MAX_ANCHORS` parameter to `MetadataStore.add_anchor` (import `MAX_ANCHORS` from `loose_feeds.domain.anchors` — yes, this introduces a domain → store import direction reversal; the alternative is a duplicate constant which is worse. If the import direction is too uncomfortable, define `MAX_ANCHORS` in `store/sqlite.py` next to `AnchorLimitExceededError` and re-export from `domain/anchors.py`). Rewrite the INSERT as `INSERT INTO anchors (text, embedding, embedding_dim, created_at) SELECT ?, ?, ?, ? WHERE (SELECT COUNT(*) FROM anchors) < ?`. After execute, inspect `cur.rowcount`: `0` → `raise AnchorLimitExceededError(max_anchors)`; otherwise proceed to read `lastrowid` and return the `Anchor` as today. Keep the `sqlite3.IntegrityError → AnchorExistsError` path for UNIQUE collisions on `text`. | |  |
| TASK-003 | Audit `add_anchor` call sites. Production: `domain/anchors.py::create_anchor` is the only one. Tests: ~17 fixture-setup call sites under `tests/store/test_sqlite.py`, `tests/web/test_anchors_ui.py`, `tests/mcp/test_tools.py`, `tests/domain/test_prefilter.py`. These require NO change because the new parameter is keyword-only with a default (PAT-1001). Cap-boundary tests (TASK-017, TASK-018) may pass a lower `max_anchors=` to avoid creating 100 rows. | |  |

### Implementation Phase 2 — Domain-layer cap and exports

- GOAL-002: Wire `MAX_ANCHORS` and the new error class through `domain/anchors.py`.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-004 | In `src/loose_feeds/domain/anchors.py`, add `MAX_ANCHORS = 100` as a module-level constant. Add a short docstring noting the rationale (REQ-1001) and pointing at this plan. | |  |
| TASK-005 | Re-export `AnchorLimitExceededError` from `domain/anchors.py` by importing it alongside `AnchorExistsError` / `AnchorNotFoundError` and adding it to `__all__`. Surface adapters then import everything from `domain.anchors`, never directly from `store.sqlite`. | |  |
| TASK-006 | Update `create_anchor` to pass `max_anchors=MAX_ANCHORS` to `components.meta.add_anchor`. No other change to the function body — invalidation ordering already satisfies REQ-1004 (invalidation is strictly after the store call returns). | |  |

### Implementation Phase 3 — MCP surface

- GOAL-003: Three new MCP tools (`list_anchors`, `create_anchor`, `delete_anchor`) with consistent error mapping.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-007 | In `src/loose_feeds/mcp/server.py`, add an import block for `domain.anchors` symbols: `AnchorExistsError`, `AnchorLimitExceededError`, `AnchorNotFoundError`, `AnchorTextEmptyError`, `MAX_ANCHORS`, `create_anchor as create_anchor_domain`, `delete_anchor as delete_anchor_domain`. | |  |
| TASK-008 | Add `list_anchors_impl(components) -> list[dict[str, Any]]` at module scope. Body: `rows = components.meta.list_anchors(); return [{"id": a.id, "text": a.text, "created_at": a.created_at} for a in rows]`. No error mapping needed — `list_anchors` never raises. | |  |
| TASK-009 | Add `create_anchor_impl(components, text: str) -> dict[str, Any]` at module scope. Wrap `create_anchor_domain(components, text)` in a `try/except (AnchorTextEmptyError, AnchorExistsError, AnchorLimitExceededError) as exc: raise ValueError(str(exc)) from exc`. Return `{"id": anchor.id, "text": anchor.text, "created_at": anchor.created_at}`. | |  |
| TASK-010 | Add `delete_anchor_impl(components, anchor_id: int) -> dict[str, int]` at module scope. Wrap `delete_anchor_domain(components, anchor_id)` in `try/except AnchorNotFoundError as exc: raise ValueError(str(exc)) from exc`. Return `{"id": anchor_id}`. | |  |
| TASK-011 | Register all three as `@mcp.tool` closures inside `build_mcp_server`. Each closure captures `components` and delegates to its `*_impl`. The tool decorator default-names match the function names (`list_anchors` / `create_anchor` / `delete_anchor`); no `name=` override needed. | |  |

### Implementation Phase 4 — HTTP-surface parity

- GOAL-004: HTTP and HTMX surfaces map `AnchorLimitExceededError` to 409 in lockstep.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-012 | In `src/loose_feeds/api/anchors.py`, import `AnchorLimitExceededError` from `domain.anchors`. Add a third `except` branch in `post_anchor`: `except AnchorLimitExceededError as exc: raise HTTPException(status_code=409, detail=str(exc)) from exc`. Order the branches `AnchorTextEmptyError` (422) → `AnchorLimitExceededError` (409) → `AnchorExistsError` (409). | |  |
| TASK-013 | In `src/loose_feeds/web/routes.py`, locate the anchor-create HTMX route and mirror the same three-branch mapping. The HTMX surface returns an HTML fragment on error, not a JSON detail, so the rendering must include a user-visible message that mentions the cap. | |  |

### Implementation Phase 5 — Documentation

- GOAL-005: PRD, CLAUDE.md, module docstrings, and related plans all reflect the new invariant in lockstep.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-014 | Rewrite the `api/anchors.py` module docstring (currently lines 1-14, especially lines 7-8). Remove "The MCP surface deliberately does NOT expose these endpoints" and the "parallel to site management (REQ-710, PRD §5.4)" framing. Replace with a note that anchors are now exposed on both HTTP and MCP, both surfaces flow through `domain/anchors.py` so error mapping cannot drift, and the bounded Voyage cost rationale supersedes REQ-710. Cross-link this plan. | |  |
| TASK-015 | Update the `prefilter_vector_topk` bullet in `CLAUDE.md`: change "the **anchor** cache by `domain/anchors.py::create_anchor / delete_anchor` (HTTP-only)" to drop the "(HTTP-only)" qualifier — invalidation is driven by the domain function regardless of surface. The "Site management is HTTP-only" bullet does NOT mention anchors and requires no edit. | |  |
| TASK-016 | Update `docs/prd.md` §5.4 line 135. Current text: "Site management ... and anchor management (`/api/anchors`, see §5.5) are HTTP-only — both are one-off human curation activities, not part of the recommender's tool surface." Rewrite so site management retains the HTTP-only status with the unchanged rationale, and anchor management is documented as MCP-exposed with a hard cap of `MAX_ANCHORS` (100). The §5.4 tool table should gain `list_anchors` / `create_anchor` / `delete_anchor` rows. | |  |
| TASK-017 | Add a one-line cross-link in `plan/feature-prefilter-anchor-1.md`'s related-reading section pointing at this plan, so future readers of the original anchor design see the surface reversal. | |  |

### Implementation Phase 6 — Tests

- GOAL-006: New behavior is covered with a focus on REQ-tagged branches, race correctness, and surface parity (per the repo testing policy's "happy-path coverage is not enough" rule).

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-018 | Add a unit test against a real `MetadataStore` (`tmp_metadata_store` fixture) that inserts rows up to a low `max_anchors=` (e.g. 3) to keep the test fast, then asserts the next `add_anchor` raises `AnchorLimitExceededError`. Then `delete_anchor` one row and assert the next `add_anchor` succeeds — proves the cap is "current count", not a monotonic counter. Use a small override rather than 100 rows to keep the suite snappy. | |  |
| TASK-019 | Add a serialization-behavior test (NOT a race test). With the single-connection model documented in CLAUDE.md ("one process owns one SQLite connection"), Python-level interleaving cannot actually race two writes through the connection — the connection's internal lock serializes them. The SQL-level cap exists as defense-in-depth against future architectural changes (connection pooling, multi-process) where the race window would open. The test: drive `add_anchor` calls serially at the `max_anchors - 1` boundary and assert the first succeeds and the second raises `AnchorLimitExceededError`. Do NOT claim this test demonstrates race-safety; it demonstrates that the conditional INSERT closes the boundary under the trivial case, and the same SQL semantics extend to multi-connection scenarios when they arise. | |  |
| TASK-020 | Add a test that on `AnchorLimitExceededError` (and on `AnchorExistsError` / `AnchorTextEmptyError`), `components.invalidate_anchor_cache` is NOT called. Use a spy / mock on `invalidate_anchor_cache`. Defends REQ-1004 explicitly so a future refactor that moves invalidation before the store call cannot regress silently. | |  |
| TASK-021 | Add MCP-surface tests that call `create_anchor_impl` directly with a fake/real `components` and assert: (a) `AnchorTextEmptyError` → `ValueError`, (b) `AnchorExistsError` → `ValueError`, (c) `AnchorLimitExceededError` → `ValueError`, (d) `AnchorNotFoundError` from `delete_anchor_impl` → `ValueError`. Use `pytest.raises(ValueError, match=...)` per the testing convention; do NOT bare-`Exception` match. | |  |
| TASK-022 | Add an HTTP integration test for `POST /api/anchors` that drives the store to the cap and asserts the next request returns HTTP 409 with a detail string mentioning the limit. Reuse the existing FastAPI test client fixture. | |  |
| TASK-023 | Add a smoke test that round-trips through the actual FastMCP transport (in-process client) for `list_anchors` → `create_anchor` → `list_anchors` → `delete_anchor` → `list_anchors`. This catches schema-layer regressions (e.g., the `int` type on `anchor_id`) that direct `*_impl` calls bypass. | |  |
| TASK-024 | Run `mise run pre-commit` and fix any lint / type / format issues until green. CON-004 in the MVP plan is the only "done" criterion; partial green is not done. | |  |

## 3. Alternatives

- **ALT-001**: Keep anchors HTTP-only (status quo). Rejected because the operator now sometimes wants to add a "must not miss" topic while in the middle of an MCP-driven triage session, and bouncing out to the HTMX page mid-flow is friction. The bounded-cost argument removes the original objection.
- **ALT-002**: Make `MAX_ANCHORS` an `AppSettings` field with env override. Rejected per REQ-1001 — moving the cap into operations re-opens the cost concern the cap exists to close. If a future operator genuinely needs more, the constant can be bumped with a one-line edit, which is a more deliberate act than flipping an env var.
- **ALT-003**: Add a `cooldown_seconds` rate-limit instead of a count cap. Rejected because the cost concern is total inventory of `embed_query` calls, not call frequency; an LLM that adds 100 anchors over an hour costs the same as one that adds 100 in a minute.
- **ALT-004**: Enforce the cap with a CHECK constraint or trigger on the `anchors` table. Rejected as overkill — the existing `AnchorExistsError`-via-`IntegrityError` path proves that constraint-driven errors are workable, but the conditional INSERT (REQ-1003) is shorter, lives next to the code that needs it, and does not require a schema migration.
- **ALT-005**: Expose ONLY `list_anchors` on MCP and keep create/delete HTTP-only ("read-only-only"). Rejected because if the LLM cannot create or delete, the entire reason for MCP exposure (avoiding context-switch to the HTMX page mid-triage) disappears, and `list_anchors` alone duplicates what the prefilter response already carries via `matched_anchors`. `list_anchors` is still included in the final design (REQ-1005) as a write-side dedupe check before `create_anchor` calls.

## 4. Dependencies

- **DEP-001**: No new packages. The change reuses `fastmcp`, `pydantic`, `sqlite3`, and `numpy` already on the project's dependency graph.
- **DEP-002**: No schema migration. The `anchors` table is unchanged; the cap is enforced by the writer, not by the schema. `store/migrations.py` is not touched.

## 5. Files

- **FILE-001**: `src/loose_feeds/store/sqlite.py` — add `AnchorLimitExceededError`; modify `add_anchor` to take keyword-only `max_anchors=MAX_ANCHORS` and enforce atomically (TASK-001, TASK-002).
- **FILE-002**: `src/loose_feeds/domain/anchors.py` — add `MAX_ANCHORS`; re-export `AnchorLimitExceededError`; rewrite the module docstring to drop the HTTP-only framing (TASK-004 — TASK-006).
- **FILE-003**: `src/loose_feeds/mcp/server.py` — add three `*_impl` functions and matching `@mcp.tool` closures inside `build_mcp_server` (TASK-007 — TASK-011).
- **FILE-004**: `src/loose_feeds/api/anchors.py` — add the `AnchorLimitExceededError → 409` branch (TASK-012); rewrite the module docstring (TASK-014).
- **FILE-005**: `src/loose_feeds/web/routes.py` — mirror the 409 mapping in the HTMX anchor-create route (TASK-013).
- **FILE-006**: `CLAUDE.md` — drop the `(HTTP-only)` qualifier on the anchor-cache-invalidation note (TASK-015).
- **FILE-007**: `docs/prd.md` §5.4 — rewrite line 135 and add the three new tool rows to the §5.4 tool table (TASK-016).
- **FILE-008**: `plan/feature-prefilter-anchor-1.md` — add a cross-link to this plan in related-reading (TASK-017).
- **FILE-009**: `tests/store/test_sqlite.py` — cap-boundary test and serialization-behavior test (TASK-018, TASK-019). Existing fixture-setup call sites need NO change (TASK-003).
- **FILE-010**: `tests/domain/test_anchors.py` (or a new file under `tests/domain/`) — invalidation-cache-not-called test on failure paths (TASK-020).
- **FILE-011**: `tests/mcp/test_tools.py` — direct `*_impl` error-mapping tests and in-process FastMCP round-trip (TASK-021, TASK-023).
- **FILE-012**: `tests/api/test_anchors.py` — HTTP 409-at-cap test (TASK-022).

## 6. Testing

- **TEST-001**: Cap is enforced at the row-count boundary, not a count-after-deletes monotonic counter (TASK-018).
- **TEST-002**: SQL-level serialization at the boundary under the single-connection model (TASK-019). NOT framed as a "race test" — the connection lock makes Python-level races impossible to observe here; the test demonstrates that the conditional INSERT enforces the cap under the trivial case and that the same SQL semantics extend to future multi-connection scenarios. Defends REQ-1003 / CON-1001 against a "simplification" back to a Python-level pre-check.
- **TEST-003**: `components.invalidate_anchor_cache` is NOT called on any failure path (`AnchorTextEmptyError` / `AnchorExistsError` / `AnchorLimitExceededError`) (TASK-020). Defends REQ-1004.
- **TEST-004**: Each MCP tool's error class is mapped to `ValueError` with a useful message (TASK-021).
- **TEST-005**: HTTP 409 with a cap-mentioning detail when the cap is hit (TASK-022).
- **TEST-006**: FastMCP in-process transport round-trip for all three tools, including schema-layer rejection of bad input types (TASK-023).
- **TEST-007**: `qa:py:test` 80% coverage floor stays green. The new branches are small but tested; do not let line coverage on `domain/anchors.py` regress.

## 7. Risks & Assumptions

- **RISK-001**: An LLM repeatedly hitting the cap could waste the user's token budget on retries. Mitigation: the `ValueError` message returned by `create_anchor_impl` is the stringified `AnchorLimitExceededError("100")` — explicit enough that a well-prompted recommender will stop retrying after one failure. We do NOT add server-side backoff; the cap is a hard ceiling, not a rate limit.
- **RISK-002**: The cap silently bounds future anchor-driven recall improvements (e.g., a "topic of the week" automation that wants 200 anchors). Mitigation: bumping `MAX_ANCHORS` is a one-line edit and the `embed_query` cost scales linearly with N — the value is conservative-by-default precisely so it can be raised deliberately, not lowered in panic.
- **RISK-003**: Cross-surface drift between HTTP / HTMX / MCP error mapping reappears the moment someone touches one surface without the others. Mitigation: REQ-1010 / REQ-1011 + the existing pattern of routing all three surfaces through `domain/anchors.py` keeps the divergence surface small. `domain/anchors.py:3-7`'s docstring already calls out this invariant.
- **RISK-004**: A future production caller that adds anchors via a path other than `domain/anchors.py::create_anchor` could pass a different `max_anchors=` and effectively bypass the cap. Mitigation: the `add_anchor` docstring (TASK-002) calls out that `MAX_ANCHORS` is the only sanctioned value for production callers; overrides are a testing affordance. The HTMX and JSON routers both go through `domain/anchors.py::create_anchor` (REQ-1011), and the MCP layer does the same (REQ-1007), so all three surface paths inherit the default.
- **ASSUMPTION-001**: Per-anchor `embed_query` cost is the only LLM-driven cost lever on the curation path. Verified: `delete_anchor` and `list_anchors` perform zero embedding / zero network I/O ([src/loose_feeds/domain/anchors.py:83-90](../src/loose_feeds/domain/anchors.py#L83-L90), [src/loose_feeds/store/sqlite.py:764-779](../src/loose_feeds/store/sqlite.py#L764-L779)). The prefilter-side anchor floor uses cached vectors loaded once at startup and refreshed only on cache invalidation, so adding tools does not change recommender-hot-path costs.
- **ASSUMPTION-002**: `MAX_ANCHORS = 100` comfortably exceeds practical operator inventory. If real-world usage reveals otherwise we bump the constant; the cap exists to bound LLM-driven blast radius, not to enforce a minimalist curation aesthetic.

## 8. Related Specifications / Further Reading

- [plan/feature-prefilter-anchor-1.md](feature-prefilter-anchor-1.md) — original anchor design, including REQ-705 / REQ-707 / REQ-708 / REQ-710 and CON-701 (the `embed_query` encoding choice).
- [plan/feature-prefilter-multimodal-1.md](feature-prefilter-multimodal-1.md) — `prefilter_vector_topk` consumer side; explains where the anchor floor sits in the three-set composition.
- [plan/feature-mvp-1.md](feature-mvp-1.md) — PAT-002 ("one domain function shared by HTTP and any other entry point") and CON-004 (`mise run pre-commit` as the completion criterion).
- [plan/refactor-mcp-mount-fastapi-1.md](refactor-mcp-mount-fastapi-1.md) — the in-process MCP mount that this plan extends; reading the lifespan ordering helps anyone debugging tool-registration races.

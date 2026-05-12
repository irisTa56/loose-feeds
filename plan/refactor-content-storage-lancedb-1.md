---
goal: Move article body text from SQLite `articles.content` to the LanceDB `articles` table so storage aligns with data lifecycle (SQLite = mutable relational state, LanceDB = immutable embedding-adjacent data)
version: 1.0
date_created: 2026-05-11
last_updated: 2026-05-12
owner: irisTa56
status: 'Completed'
tags: ['refactor', 'architecture', 'storage', 'migration']
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

Article body text (`articles.content`, trafilatura-extracted at ingest) is currently stored in SQLite alongside relational metadata. The only reader is the MCP `get_article_content` tool, which feeds the recommender LLM. UI and search use `summary` (not `content`).

Storing `content` in SQLite conflates two lifecycles: (a) **mutable relational state** owned by SQLite (`status`, `history`, `summary`, dedupe via `canonical_url UNIQUE`) and (b) **immutable embedding-adjacent data** that lives and dies with the vector. This plan colocates `content` with its vector in LanceDB so:

- Future embedder migrations (RISK flagged in [docs/prd.md](../docs/prd.md):168) can use LanceDB schema evolution / multi-vector columns without touching SQLite.
- Content has a single producer (ingest/submit) and a single consumer (MCP `get_article_content`), matching LanceDB's append-once usage.
- The "vector exists ↔ content exists" invariant is enforced by a single row in a single store, eliminating the current "SQLite has content, LanceDB has vector" split-write race.

There is no production data; a drop-and-rebuild migration is acceptable (Phase 1 MVP per [docs/prd.md](../docs/prd.md):159).

## 1. Requirements & Constraints

- **REQ-101**: Article body text MUST be persisted at ingest time and retrievable by `article_id` for the recommender LLM.
- **REQ-102**: MCP `get_article_content(id)` MUST return the same fields it returns today (`id`, `canonical_url`, `title`, `content`, `status`, `summary`, `fetched_at`).
- **REQ-103**: User-submitted URLs (`submit_url` / `POST /api/submit`, plus the MCP tool that wraps it) MUST persist content via the same code path as RSS ingest (preserves PAT-002).
- **PAT-001**: All status changes continue to go through `domain/state_machine.py::transition`. Untouched by this refactor.
- **PAT-002**: Dedupe race semantics — `canonical_url UNIQUE` in SQLite remains the single arbiter. SQLite insert wins/loses before any LanceDB write happens.
- **PAT-004**: `article_id = SHA-256(canonical_url)[:32]` remains the join key between SQLite `articles.id` and LanceDB `articles.id`.
- **PAT-005**: Status lives only in SQLite. LanceDB MUST NOT gain a `status` column. This refactor moves `content` (insert-once, never mutated by state transitions) and is consistent with PAT-005's reasoning.
- **CON-101**: Drop-and-rebuild is acceptable; no in-place data migration code is required. Operators are expected to delete `~/Library/Application Support/loose-feeds/` (or equivalent `data_dir`) once before first run on the new code.
- **CON-102**: `mise run pre-commit` MUST pass on every commit on the implementation branch (CON-004 in [plan/feature-mvp-1.md](feature-mvp-1.md)).
- **CON-103**: Test coverage MUST stay ≥ 80% (`--cov-fail-under=80` in [pyproject.toml](../pyproject.toml)).
- **CON-104**: No new third-party dependencies.
- **GUD-001**: Feature-boundary layout preserved — `store/`, `ingest/`, `domain/`, `mcp/` keep their current responsibilities.
- **PAT-101** (new): Cross-store read for content uses SQLite as the metadata source-of-truth (existence, status) and LanceDB as the body source. Missing body when row exists is a degraded state, not an error.

## 2. Implementation Steps

### Implementation Phase 1 — LanceDB schema & API

- GOAL-001: Extend `LanceVectorStore` to carry `content` alongside `vector`, with both a single-row read (for MCP) and a batch existence primitive (for the startup orphan check). New behavior is additive; existing tests stay green.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Add `content: pa.string()` (nullable) to the pyarrow schema in [src/loose_feeds/store/vector.py](../src/loose_feeds/store/vector.py) `LanceVectorStore.__init__`. | Yes | 2026-05-12 |
| TASK-001a | In `LanceVectorStore.__init__`, after `open_table`, validate the on-disk schema includes `content`. If not, raise `RuntimeError` with an actionable message ("LanceDB table predates the content-column migration; remove `<data_dir>` and re-ingest. See plan/refactor-content-storage-lancedb-1.md."). Closes RISK-103 — turn the implicit "schema mismatch on write" into an explicit startup-time failure. | Yes | 2026-05-12 |
| TASK-002 | Extend the `VectorStore` Protocol: change `upsert(id, vector, fetched_at)` → `upsert(id, vector, fetched_at, content: str \| None = None)`. Default keeps current callers compiling during the phased rollout. | Yes | 2026-05-12 |
| TASK-003 | Update `LanceVectorStore.upsert` to include `content` in the record dict written through `merge_insert("id")`. | Yes | 2026-05-12 |
| TASK-004 | Add `LanceVectorStore.get_content(id: str) -> str \| None`. Implementation: `self._table.search().where(f"id = '{id}'").limit(1).select(["content"]).to_list()`, return `row["content"]` (which is itself `None` if the row exists with NULL content) or `None` if no row. Validate `id` with `validate_article_id`. The two "None" cases are intentionally collapsed because both mean "no body text to return" — see PAT-101 below. | Yes | 2026-05-12 |
| TASK-005 | Add `VectorStore.get_content(id)` and `VectorStore.list_ids_with_content(ids: Iterable[str]) -> set[str]` to the Protocol so `Components` consumers can rely on them without isinstance checks. | Yes | 2026-05-12 |
| TASK-005a | Add `LanceVectorStore.list_ids_with_content(ids: Iterable[str]) -> set[str]`. Implementation: one `self._table.to_lance().to_table(columns=["id", "content"], filter=f"id IN (...)")` or equivalent single-shot read; return the set of ids whose `content` is non-null. This is the batch primitive the startup orphan check consumes (replaces an O(N) per-id scan loop). | Yes | 2026-05-12 |
| TASK-006 | Update `tests/store/test_vector.py` to (a) write a record with content and assert `get_content` returns it, (b) assert `get_content` returns `None` for unknown id and for row-with-null-content (same return value), (c) assert `list_ids_with_content` returns exactly the subset of input ids whose stored `content` is non-null, including the empty-input case. | Yes | 2026-05-12 |
| TASK-006a | Verify VectorStore fakes in the test suite still satisfy the extended Protocol. `_RaisingVectorStore` at [tests/ingest/test_pipeline_errors.py:103](../tests/ingest/test_pipeline_errors.py#L103) currently accepts `*args, **kwargs` on `upsert`, so the `upsert` extension is forward-compatible there; it lacks `get_content` and `list_ids_with_content` but is never passed to code that calls them (MCP, startup). Document this in a comment on the fake to prevent future regressions, and grep the suite to confirm no other VectorStore fake exists. | Yes | 2026-05-12 |

**Completion criteria for Phase 1:** `uv run pytest tests/store/test_vector.py -q` passes; `mise run pre-commit` passes; no production module outside `store/vector.py` changed.

### Implementation Phase 2 — Writers move content to LanceDB

- GOAL-002: Ingest and submit flows write `content` to LanceDB instead of SQLite. SQLite `content` column is still present but receives `NULL` from new writes (preserves rollback).

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-007 | In [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) `_safe_insert`, drop the `text` parameter and remove `content=text` from `meta.insert_article(...)`. `_safe_insert` no longer needs the body. | Yes | 2026-05-12 |
| TASK-008 | Change `_safe_vector_upsert(vector, aid, vec, fetched_at, url)` → `_safe_vector_upsert(vector, aid, vec, fetched_at, url, content)` and pass `content=content` through to `vector.upsert(...)`. Update the single call site in `_process_entry` to forward `text` as the new `content` argument. Update the docstring/comments to reflect that vector upsert now carries the body. | Yes | 2026-05-12 |
| TASK-009 | In [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py) `submit_url`, remove `content=text` from `components.meta.insert_article(...)` and pass it to `components.vector.upsert(aid, vec, fetched_at, content=text)` instead. | Yes | 2026-05-12 |
| TASK-010 | Document the failure-mode change at the top of `submit.py` and `pipeline.py` (one comment each, near the SQLite/LanceDB write boundary): pre-refactor a `IntegrityError` return left the *winner's* body already-in-SQLite; post-refactor the loser returns the winner's id without confirming the winner's body has actually landed in LanceDB. This is the same orphan window as today (RISK-101) but the surface moves from "SQLite row with NULL content" to "SQLite row with no LanceDB row". | Yes | 2026-05-12 |
| TASK-011 | Update [tests/ingest/test_pipeline.py](../tests/ingest/test_pipeline.py) and [tests/ingest/test_pipeline_errors.py](../tests/ingest/test_pipeline_errors.py): add positive assertion that `vector.get_content(aid) == extracted_text` after a successful ingest. No existing assertions on `meta.get_article(aid).content` need rewriting (none exist today). | Yes | 2026-05-12 |
| TASK-012 | Update [tests/domain/test_submit.py](../tests/domain/test_submit.py) including the race test that pre-seeds the winner row (line ~171): drop the `content="winner"` kwarg on `meta.insert_article` and instead pre-seed the LanceDB row via `vector.upsert(winner_id, [0.0]*dim, fetched_at, content="winner")`. | Yes | 2026-05-12 |

**Completion criteria for Phase 2:** `uv run pytest tests/ingest tests/domain/test_submit.py -q` passes; new SQLite rows have `content IS NULL`; new LanceDB rows have content populated; `mise run pre-commit` passes.

### Implementation Phase 3 — MCP reader & cross-store join

- GOAL-003: `get_article_content` reads body from LanceDB joined to SQLite metadata. Degraded state (row in SQLite but missing in LanceDB) yields `content=None` rather than an error.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-013 | In [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) `get_article_content_impl`, replace `"content": article.content` with `"content": components.vector.get_content(id)`. Keep the `article` lookup for the existence check and metadata fields. | Yes | 2026-05-12 |
| TASK-014 | Add a short comment in `get_article_content_impl` documenting PAT-101: SQLite is the authority for *article existence*; LanceDB is the authority for *body availability*. A `None` `content` value means "no body available" and intentionally collapses two underlying cases (no LanceDB row at all; row exists with NULL content). Callers MUST NOT treat `None` as 404 — the recommender LLM is expected to fall back to title+summary. | Yes | 2026-05-12 |
| TASK-015 | Update [tests/mcp/test_tools.py](../tests/mcp/test_tools.py)::`test_get_article_content_returns_body` (around line 137) — seed content via `vector.upsert(..., content="hello body")` rather than `meta.insert_article(..., content="hello body")`. | Yes | 2026-05-12 |
| TASK-016 | Add a new test `test_get_article_content_returns_none_when_body_missing`: insert article in SQLite, do not write to LanceDB, assert `payload["content"] is None` and call succeeds. Exercises PAT-101. | Yes | 2026-05-12 |
| TASK-017 | Audit `tests/mcp/test_tools.py::_seed_pending` (around line 55) — adjust the helper to also accept an optional `body_in_vector` flag so the new test and existing tests can pick the desired state. | Yes | 2026-05-12 |

**Completion criteria for Phase 3:** `uv run pytest tests/mcp/test_tools.py -q` passes; `mise run pre-commit` passes.

### Implementation Phase 4 — Drop SQLite `content` column

- GOAL-004: Remove `content` from the SQLite schema, dataclass, and all references. Move the orphan-pending check to use the cross-store invariant (SQLite row exists ⇒ LanceDB row must exist).

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-018 | In [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py): remove `content TEXT` from `SCHEMA` (line 13), `content` field from `Article` dataclass (line 50), `content` mapping in `_row_to_article` (line 77), `content` parameter from `MetadataStore.insert_article` (line 114) and from its SQL/values. | Yes | 2026-05-12 |
| TASK-019 | Remove `MetadataStore.list_orphan_pending` (lines 181-198): the new orphan definition is "SQLite pending row with no LanceDB row", which is no longer a single-store query. | Yes | 2026-05-12 |
| TASK-020 | In [src/loose_feeds/startup.py](../src/loose_feeds/startup.py), refactor `warn_on_orphan_pending` to take both `meta: MetadataStore` and `vector: VectorStore`. New logic: read pending SQLite rows (cap at e.g. 1000), pass their ids to `vector.list_ids_with_content(ids)` in a single call, count `pending_ids - resolved_ids`. Preserve the existing log line shape and the `int` return. The batch primitive (TASK-005a) is what makes this O(1) LanceDB scan instead of O(N). | Yes | 2026-05-12 |
| TASK-021 | Update `run_startup_checks` signature to forward `vector` and update its single caller in [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) lifespan. | Yes | 2026-05-12 |
| TASK-022 | Update [tests/store/test_sqlite.py](../tests/store/test_sqlite.py) (lines 25, 94-97 and any other `content=` kwargs) to drop the kwarg. Remove tests that exercise `list_orphan_pending` directly. | Yes | 2026-05-12 |
| TASK-023 | Update [tests/test_startup.py](../tests/test_startup.py): (a) `test_warn_on_orphan_pending_detects_missing_content` (~ line 100) — construct both stores, seed combinations of (SQLite-only) vs (SQLite + LanceDB row with content), assert the warning fires for the SQLite-only case and not for the both-stores case; (b) `test_run_startup_checks_swallows_exceptions` (~ line 158) — replace `ExplodingMeta.list_orphan_pending` with an `ExplodingVector.list_ids_with_content` that raises, since the new orphan check delegates to the vector store. | Yes | 2026-05-12 |
| TASK-024 | Update [tests/domain/test_search.py](../tests/domain/test_search.py) (line 40) — drop `content=text` from `insert_article` calls. | Yes | 2026-05-12 |
| TASK-025 | Verify no remaining `content=` kwargs on `insert_article` by grepping every call site directly: `rg -n "insert_article\(" src/ tests/` and inspecting each block for a `content=` argument. The kwarg-based audit is more reliable than substring filtering because `content=` recurs in `httpx.Response(...)`, `MockTransport`, and similar test fixtures. | Yes | 2026-05-12 |

**Completion criteria for Phase 4:** `mise run pre-commit` passes; `uv run pytest -q` passes with coverage ≥ 80%; SQLite schema has no `content` column; LanceDB schema has `content`; full ingest → MCP read round-trip works against fresh `data_dir`.

### Implementation Phase 5 — Documentation & PRD reconciliation

- GOAL-005: Reflect the new invariant in operator-facing docs and PRD risk section.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-026 | Update [CLAUDE.md](../CLAUDE.md) architecture section: (a) add a bullet "Article body lives in LanceDB next to its vector (PAT-101); SQLite holds relational metadata, status, history, summary only."; (b) replace stale references to `stack_url` / `domain/stack.py` / `StackError` (pre-existing drift surfaced during this refactor) with their current names `submit_url` / `domain/submit.py` / `SubmitError`; (c) update the "no embeddable text" / "orphan" wording so the orphan window matches the new cross-store definition. | Yes | 2026-05-12 |
| TASK-027 | Update [docs/prd.md](../docs/prd.md): (a) line 63 / "Steps: fetch new entries → extract main content → embed → persist to LanceDB (vectors) + SQLite (metadata)" — change to reflect that the extracted body is persisted to LanceDB alongside the vector and only relational fields go to SQLite; (b) line 168 (Embedding-model migration risk) — note that content survives vector rebuild because it is colocated in LanceDB and Lance supports schema evolution. | Yes | 2026-05-12 |
| TASK-028 | Document the one-time dev-data wipe in [CLAUDE.md](../CLAUDE.md) under the testing or repository-conventions section: `rm -rf "$LOOSE_FEEDS_DATA_DIR"` (defaulting to `~/Library/Application Support/loose-feeds/`) before first run on the new code. Pair this with the explicit startup-time `RuntimeError` from TASK-001a so operators get the same instruction from both directions. | Yes | 2026-05-12 |
| TASK-029 | Add a one-line note to [plan/feature-mvp-1.md](feature-mvp-1.md) referencing this plan as the source of PAT-101 and the orphan-window redefinition. | Yes | 2026-05-12 |

**Completion criteria for Phase 5:** Markdown lint passes (`mise run qa:md` / `rumdl`); docs reflect the new invariant.

## 3. Alternatives

- **ALT-001**: **Keep `content` in SQLite (status quo — what the codebase has today).** Rejected. Conflates two lifecycles, leaves the embedder-migration story tied to a re-fetch / rebuild plan that the codebase does not yet have, and forces orphan detection to live in SQLite even though "did the body land?" is a question about LanceDB state.
- **ALT-002**: **Move `content` to LanceDB AND add a SQLite mirror for fast cached reads.** Rejected. Double-write reintroduces split-store consistency problems for zero performance benefit (LanceDB point lookup on `id` is fast enough; MCP tool is not hot path).
- **ALT-003**: **Introduce a third store (e.g. on-disk blob/CAS keyed by `article_id`).** Rejected. Adds a dependency and ops surface for a problem LanceDB already solves.
- **ALT-004**: **In-place migration (read old `content` from SQLite, write to LanceDB, then drop column).** Rejected per CON-101 — no prod data yet; the cost of writing a robust migration outweighs the cost of `rm -rf data_dir`.

## 4. Dependencies

- **DEP-001**: `lancedb` (already a dependency) — verify its `merge_insert` and `where` clauses behave with a nullable string column. Smoke-checked in TASK-006.
- **DEP-002**: `pyarrow` (transitive via lancedb) — schema definition.
- **DEP-003**: No new packages.

## 5. Files

- **FILE-001**: [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py) — drop `content` from `SCHEMA`, `Article`, `_row_to_article`, `insert_article`; remove `list_orphan_pending`.
- **FILE-002**: [src/loose_feeds/store/vector.py](../src/loose_feeds/store/vector.py) — add `content` column to schema, validate schema on open (TASK-001a), extend `upsert`, add `get_content` and `list_ids_with_content`, extend `VectorStore` Protocol.
- **FILE-003**: [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) — move `text` argument from `meta.insert_article` to `vector.upsert`.
- **FILE-004**: [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py) — same move as FILE-003 for the user-submission path.
- **FILE-005**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — `get_article_content_impl` reads content from `components.vector.get_content(id)`.
- **FILE-006**: [src/loose_feeds/startup.py](../src/loose_feeds/startup.py) — orphan-pending check becomes a cross-store join; signature gains `vector`.
- **FILE-007**: [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) — update `run_startup_checks` call site to forward `vector`.
- **FILE-008**: [tests/store/test_sqlite.py](../tests/store/test_sqlite.py), [tests/store/test_vector.py](../tests/store/test_vector.py) — schema and API tests.
- **FILE-009**: [tests/ingest/test_pipeline.py](../tests/ingest/test_pipeline.py), [tests/ingest/test_pipeline_errors.py](../tests/ingest/test_pipeline_errors.py) — assert content lands in LanceDB, not SQLite.
- **FILE-010**: [tests/domain/test_submit.py](../tests/domain/test_submit.py) — race test pre-seeds LanceDB content for the winner.
- **FILE-011**: [tests/domain/test_search.py](../tests/domain/test_search.py) — drop `content=` from seeded inserts.
- **FILE-012**: [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) — `get_article_content` test seeds via `vector.upsert`; add degraded-state test.
- **FILE-013**: [tests/test_startup.py](../tests/test_startup.py) — orphan-pending detection updated to cross-store.
- **FILE-014**: [CLAUDE.md](../CLAUDE.md), [docs/prd.md](../docs/prd.md), [plan/feature-mvp-1.md](feature-mvp-1.md) — invariant documentation.

## 6. Testing

- **TEST-001** (PAT-101, new): `tests/store/test_vector.py::test_get_content_round_trip` — upsert with content; `get_content` returns the string. Reuses existing `tmp_vector_store` fixture.
- **TEST-002** (PAT-101): `tests/store/test_vector.py::test_get_content_returns_none_for_unknown_id_or_null_content` — both unknown-id and row-with-null-content return `None` (collapsed by design — see TASK-014).
- **TEST-003** (RISK-101, new): `tests/store/test_vector.py::test_list_ids_with_content` — seed three rows (with content / null content / absent), assert `list_ids_with_content` returns exactly the first id. Cover the empty-input case (returns empty set, no LanceDB call needed).
- **TEST-004** (REQ-101): `tests/ingest/test_pipeline.py` — after a full `run_ingest`, assert `vector.get_content(aid) == extracted_text`. Post-Phase 4: confirm `Article` dataclass no longer carries a `content` field (a compile-time check via `ty` suffices).
- **TEST-005** (REQ-103, PAT-002): `tests/domain/test_submit.py::test_submit_url_race_loses_to_existing_winner` — pre-seed winner in SQLite + LanceDB (with content); assert second submit returns existing id, no double-write to LanceDB.
- **TEST-006** (REQ-102): `tests/mcp/test_tools.py::test_get_article_content_returns_body` — body comes through MCP unchanged after move.
- **TEST-007** (PAT-101, new): `tests/mcp/test_tools.py::test_get_article_content_returns_none_when_body_missing` — degraded state surfaces `content=None`, not error; covers both (a) no LanceDB row and (b) LanceDB row with null content (parametrize).
- **TEST-008** (RISK-101, batch primitive): `tests/test_startup.py::test_warn_on_orphan_pending_detects_missing_lance_row` — seed mixed (SQLite-only, SQLite + LanceDB) pending rows; assert warning fires only for the SQLite-only subset and the count matches.
- **TEST-009** (RISK-103, new): `tests/store/test_vector.py::test_open_pre_migration_table_raises` — write a table with the old schema using a fresh `lancedb.connect`, then attempt to instantiate `LanceVectorStore` over it; assert the `RuntimeError` from TASK-001a fires with the expected message fragment.
- **TEST-010** (coverage floor): full `mise run qa:py:test` passes with `--cov-fail-under=80 --cov-branch`.

## 7. Risks & Assumptions

- **RISK-101**: **Cross-store orphan window widens.** Pre-refactor: orphan = SQLite row with NULL `content` (a single-store check). Post-refactor: orphan = SQLite pending row whose id is not in `vector.list_ids_with_content(ids)` (cross-store check). Mitigation: TASK-020 keeps the warning at startup using the batch primitive; the ingest ordering still writes SQLite first, so a crash between the two writes is the only orphan-creating path, identical to today.
- **RISK-102**: **LanceDB `where` filter performance on `id`.** `get_content` does a filtered scan rather than a primary-key lookup (LanceDB has no PK index by default). For the MCP single-id read this is acceptable. The startup orphan check avoids the O(N) trap by using the batch primitive `list_ids_with_content` (TASK-005a / TASK-020) which does one scan total. If single-row reads become hot in the future, add a scalar index via `table.create_scalar_index("id")` in `__init__`.
- **RISK-103**: **Schema drift on existing dev `data_dir`.** A pre-existing LanceDB table created without the `content` column will not be auto-migrated. Mitigation: TASK-001a turns this into an explicit `RuntimeError` at startup with an actionable wipe instruction (rather than relying on LanceDB's underlying write-time error message); CON-101 documents the `rm -rf data_dir` step in CLAUDE.md (TASK-028). The two surfaces converge on the same fix.
- **RISK-104**: **Test fixtures depending on `Article.content`.** Compile-time risk: removing the dataclass field will break any test still constructing or destructuring `Article(..., content=...)` or accessing `.content` on a returned row. Mitigation: TASK-025 grep on `insert_article(` call sites directly (the more reliable form), plus the dataclass change is itself a fail-fast on `ty` runs.
- **RISK-105**: **`merge_insert` semantics with nullable string.** New for this refactor. `LanceVectorStore.upsert` writes `{"id", "vector", "fetched_at", "content"}` through `merge_insert("id").when_matched_update_all().when_not_matched_insert_all()`. `update_all` will overwrite a previously-stored non-null `content` with a new `None`. This is acceptable because today's two writers always pass the just-extracted body — there is no upsert path that intentionally preserves an older `content` value. Reassess if a future caller wants to update only `fetched_at` without touching `content`.
- **RISK-106**: **Dead column bytes after embedder swap.** After a future `drop_columns(["vector"])`, the old vector bytes remain physically in the original fragment data files (the operation is metadata-only — see FACT-102). Disk usage decreases only after running [`compact_files`](https://lance.org/guide/data_evolution/) or equivalent compaction. Mitigation: schedule periodic compaction as part of the embedder-migration runbook; not blocking for MVP because no embedder swap is planned yet.
- **FACT-101**: No code outside `mcp/server.py` reads `article.content`. Verified by `rg "\.content" src/loose_feeds/`: the only article-row reader is [src/loose_feeds/mcp/server.py:78](../src/loose_feeds/mcp/server.py#L78); other matches are `httpx.Response.content` (bytes, in [src/loose_feeds/ingest/rss.py:104](../src/loose_feeds/ingest/rss.py#L104)) and the row-mapping function itself ([src/loose_feeds/store/sqlite.py:77](../src/loose_feeds/store/sqlite.py#L77)).
- **FACT-102**: A future embedder swap can replace the vector column without rewriting `content` bytes. Lance's [`add_columns`](https://lance.org/guide/data_evolution/) writes a new per-fragment data file for the added column (existing files untouched), and [`drop_columns`](https://lance.org/guide/data_evolution/) is metadata-only ("does not delete the data on disk"). This is the default schema-evolution behavior and does not require a special option at `create_table`. There is no Lance API to ask for "column X and column Y in separate files from the start" — the guarantee comes from the add/drop semantics, not from initial-write layout. This fact upgrades the embedder-migration argument in ALT-001 from "conceptually clean" to "backed by documented Lance semantics".
- **ASSUMPTION-102**: LanceDB's `merge_insert` upsert is atomic per row; concurrent writes to the same `id` resolve to last-write-wins. Today's ingest never concurrently writes the same `id` (PAT-002 gates this in SQLite), so the assumption is only load-bearing under operator error.
- **ASSUMPTION-103**: The recommender LLM's only access to body text is via MCP `get_article_content`; no future surface will need synchronous SQL-side joins of `content` with metadata. If a use case appears (e.g. full-text search over body text), revisit storage placement.

## 8. Related Specifications / Further Reading

- [plan/feature-mvp-1.md](feature-mvp-1.md) — REQ / PAT / RISK identifier source.
- [docs/prd.md](../docs/prd.md):54 — "extracted text is kept only for embedding and search" — original lifecycle intent.
- [docs/prd.md](../docs/prd.md):168 — embedding-model migration risk this refactor reduces.
- [CLAUDE.md](../CLAUDE.md) — Architecture / Testing policy / Repository conventions; PAT-005 reasoning that this plan extends.
- [LanceDB schema evolution](https://lancedb.github.io/lancedb/guides/tables/) — supports adding vector columns without rewriting existing rows (referenced in ALT rationale).

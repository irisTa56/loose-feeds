---
goal: Ship the `vector_topk` pre-filter strategy (positive-centroid ranking with history-size fallback) and the anchor-floor mechanism (topic-level safety net for must-not-miss categories) so recommender token cost is bounded before operational use.
version: 1.0
date_created: 2026-05-13
owner: irisTa56
status: 'Planned'
tags: ['feature', 'recommender', 'prefilter', 'anchors', 'pre-operation']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

This is the third of the three [`Pre-operation hardening`](../docs/prd.md#8-phasing) plans in PRD §8. It activates the `vector_topk` pre-filter strategy that is already exposed in the MCP tool signature ([src/loose_feeds/mcp/server.py:55-61](../src/loose_feeds/mcp/server.py#L55-L61)) but rejected at runtime with `ValueError("prefilter_strategy=… is not supported in Phase 1")`, and ships the **anchor floor** mechanism that PRD §5.2 introduces as the recall-safety counterpart to centroid ranking.

The motivation has two halves. First: today's `list_pending_articles` returns the entire `pending` pool regardless of size. PRD §1.3's success criterion bounds recommender daily token cost to the user's existing LLM subscription quota; with no pre-filter, every pending article gets evaluated, and at sustained ingest rates of a few hundred articles per day the recommender's token bill scales linearly with ingest volume. Phase 1's `"none"` strategy is therefore untenable for daily operational use. Second: pure centroid ranking biases toward what the user has already interacted with, so categories the user wants to watch but has not yet acted on (security advisories, major-product release notes, OSS breaking-change announcements) drop silently out of top-N. The anchor floor is the explicit fix — user registers free-text anchors, each one embedded once, and any pending article whose `max_i sim(anchor_i) > θ` is force-inserted into the returned set regardless of centroid rank (PRD §5.2 "Anchor floor").

The plan delivers four pieces:

1. A new domain function `prefilter_vector_topk(components, limit, since) -> list[Article]` that computes the positive-interest centroid from `interested` history, ranks `pending` articles by cosine similarity to that centroid, force-inserts any pending article whose `max_i sim(anchor_i)` exceeds the per-anchor floor threshold, and returns the top-N union.
2. A history-size fallback: below `HISTORY_THRESHOLD` (default 20 `interested` interactions), `prefilter_vector_topk` returns the unfiltered `pending` list (equivalent to today's `"none"` strategy) so the centroid is not derived from too thin a signal.
3. A v3 schema migration adding an `anchors` SQLite table (id, text, embedding blob, created_at), with the embedding computed once at insert time via `components.embedder.embed_query`.
4. An HTMX `/anchors` page plus `GET / POST / DELETE /api/anchors` endpoints for human anchor curation (PRD §5.5). Anchor management stays HTTP-only — the recommender does not see these tools (PRD §5.4 confirms anchors are operator-curation, not LLM-curation).

The MCP `list_pending_articles` tool's runtime guard ([src/loose_feeds/mcp/server.py:60-61](../src/loose_feeds/mcp/server.py#L60-L61)) is rewritten so `prefilter_strategy="vector_topk"` dispatches to the new domain function while `"hybrid"` keeps the current `ValueError` until Phase 2 ships the negative centroid + time decay. The `current_recommended_count` field already on the response (PRD §5.4, [src/loose_feeds/mcp/server.py:65](../src/loose_feeds/mcp/server.py#L65)) is unchanged.

Two design choices made up front and worth re-reading before implementation:

- **Anchor matching is a floor, not a score boost** (PRD §5.2). A pending article that matches any anchor with similarity above the threshold is added to the returned set as a non-negotiable inclusion, not given a numeric bonus to compete with centroid hits. This matches the "must not miss" intent in a way an additive bonus cannot — additive bonuses let many weak anchor matches drown out a genuine top-N centroid hit.
- **Anchor matching uses `max` over anchors, not `sum`** (PRD §5.2). One anchor matching strongly is the signal; multiple anchors matching weakly is not (`sum` would let a vague article match three or four anchors weakly and force-insert despite being off-topic for all of them).

## 1. Requirements & Constraints

- **REQ-701**: A new domain function `prefilter_vector_topk(components: Components, limit: int, since: int | None) -> list[Article]` MUST live in `src/loose_feeds/domain/prefilter.py` (new file). It is the single entry point shared by the MCP tool ([src/loose_feeds/mcp/server.py:51](../src/loose_feeds/mcp/server.py#L51)) and any future HTTP exposure. Domain function shape is parallel to `search_articles` in `src/loose_feeds/domain/search.py` (PAT-002).
- **REQ-702**: The positive-interest centroid MUST be `mean(vector_for(id) for id in interested_ids)` where `interested_ids` is the list of article ids with `status = 'interested'`. The centroid is computed lazily on first call within a process and cached as an instance attribute on `Components` (or equivalent module-level singleton); invalidation MUST happen on every successful `transition` to or from `interested` (i.e., every `recommended → interested` event invalidates the cache). The cache lives in memory only — there is no persistence requirement, and process restart recomputes from history.
- **REQ-703**: A history-size threshold `HISTORY_THRESHOLD: int = 20` MUST be defined as a module-level constant in `src/loose_feeds/domain/prefilter.py`. If `count(interested) < HISTORY_THRESHOLD`, `prefilter_vector_topk` MUST short-circuit by returning `components.meta.list_by_status("pending", limit=limit, since=since)` directly — i.e., behave identically to `prefilter_strategy="none"`. Rationale: a centroid derived from fewer than ~20 interactions amplifies noise far more than signal; better to keep the `"none"` fallback than ship a misleading ranking. The constant is tunable per OQ in PRD §8 Pre-operation hardening.
- **REQ-704**: The top-N selection algorithm MUST be: (1) compute centroid; (2) call `components.vector.search(centroid, k=limit * 4)` to get up to `limit * 4` candidate ids with distances; (3) post-filter to `status = 'pending'` and (if `since` is given) `created_at > since`, preserving the existing search-then-filter pattern in `domain/search.py` (PAT-005); (4) take the first `limit` survivors as the centroid set; (5) compute the anchor-floor set per REQ-705; (6) union the two sets, returning at most `limit + anchor_count` articles ordered with anchor-forced articles first, then centroid hits by distance. The `k * 4` over-fetch matches the existing search code's compromise for sparse status filters.
- **REQ-705**: The anchor-floor set MUST be computed as: for each anchor `a` in the in-memory anchor cache, call `components.vector.search(a.embedding, k=ANCHOR_SEARCH_K)` (default `ANCHOR_SEARCH_K = limit`); collect pending article ids whose cosine **distance** is below `ANCHOR_THRESHOLD_DISTANCE` (where `ANCHOR_THRESHOLD_DISTANCE = 1.0 - ANCHOR_THRESHOLD_SIMILARITY`, default `ANCHOR_THRESHOLD_SIMILARITY = 0.5`). Across anchors, take the **union** (an article matching any anchor is included); within an anchor, take the **best distance** (max similarity). Excluding articles already in the centroid set (to avoid duplicates) MUST happen after union, so the dedupe is a single deterministic pass and matches the "floor" semantic (anchors don't *boost* an article that is already in top-N; they only *add* articles that were not).
- **REQ-706**: The anchor table schema MUST be `CREATE TABLE anchors (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL UNIQUE, embedding BLOB NOT NULL, embedding_dim INTEGER NOT NULL, created_at INTEGER NOT NULL)`. The `embedding` column stores the 1024-float vector as `numpy.ndarray.tobytes()` output (the dtype is `float32` to match `voyage-3` SDK's emission and LanceDB's `pa.list_(pa.float32(), dim)` storage). `embedding_dim` is persisted alongside so a future embedder change with a different dim raises at startup rather than silently mismatches at search time — see RISK-702.
- **REQ-707**: Anchor CRUD MUST be expressed as three `Components.meta` methods: `list_anchors() -> list[Anchor]`, `add_anchor(text: str, embedder: Embedder, now: int) -> Anchor` (which computes the embedding via `embedder.embed_query([text])` and rejects duplicates via the `UNIQUE` constraint with a typed `AnchorExistsError`), and `delete_anchor(id: int) -> None`. The in-memory anchor cache MUST be invalidated on `add_anchor` and `delete_anchor`.
- **REQ-708**: HTTP surface (added to the existing FastAPI app):
  - `GET /anchors` — HTMX page rendering the anchor list and an add form.
  - `GET /api/anchors` — JSON list (`[{id, text, created_at}, ...]`, embedding NOT exposed).
  - `POST /api/anchors` — body `{text: str}`; computes embedding, inserts, returns the new `Anchor`. 409 on duplicate text.
  - `DELETE /api/anchors/{id}` — removes. 404 on unknown id.
  - HTMX page calls the JSON endpoints with `hx-post` / `hx-delete` and swaps the list fragment.
- **REQ-709**: The MCP runtime guard ([src/loose_feeds/mcp/server.py:60-61](../src/loose_feeds/mcp/server.py#L60-L61)) MUST be rewritten as a dispatch: `"none"` → existing behavior; `"vector_topk"` → call `prefilter_vector_topk`; `"hybrid"` → keep the existing `ValueError`. The `current_recommended_count` field on the response is unchanged across strategies (PRD §5.4).
- **REQ-710**: Anchor management MUST NOT be exposed as MCP tools (PRD §5.4 — anchors are operator-curation, parallel to site management). The MCP tool surface is unchanged except for the `list_pending_articles` dispatch in REQ-709.
- **CON-701**: Anchor embeddings are computed via `embedder.embed_query`, not `embedder.embed`. Rationale: an anchor is semantically a *query* ("articles like this"), not a document — REQ-203 of [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md) makes the same distinction for search queries. The `voyage-3` `input_type` parameter differs accordingly.
- **CON-702**: No per-site bypass flag (`must_review` on `sites.toml`) is added. Per PRD §10, that alternative was considered and rejected. This plan MUST NOT introduce it as a "convenience while we're here" — the topic-level anchor is the structural answer, and per-site bypass would compete with it.
- **CON-703**: The anchor threshold `ANCHOR_THRESHOLD_SIMILARITY = 0.5` is a starting point per PRD §8 OQ. It MUST live as a module-level constant in `src/loose_feeds/domain/prefilter.py` for cheap adjustment, not in `sites.toml` or `AppSettings`. When real anchor data exposes false-insertion rate, tune the constant.
- **CON-704**: The in-memory centroid cache and anchor cache live on `Components` (or a singleton it owns). They MUST NOT be persisted across process restarts — recomputation is cheap (one DB read + one numpy mean for the centroid, one DB read for anchors), and persisting them adds an invalidation surface for marginal benefit.
- **CON-705**: The anchor `embedding` column stores raw `float32` bytes (no compression, no serialization framework). `numpy.frombuffer(blob, dtype=np.float32)` reads it back. Plain bytes keep the read path one function call long and avoid pulling in any serialization dependency.
- **PAT-701**: Domain function `prefilter_vector_topk` takes `Components` and returns `list[Article]`, matching the shape of `search_articles` ([src/loose_feeds/domain/search.py:16](../src/loose_feeds/domain/search.py#L16)). The MCP tool implementation `list_pending_articles_impl` is the only caller that wraps the result in the response dict — domain logic stays free of FastAPI / FastMCP types per CLAUDE.md's "Architecture" section.
- **PAT-702**: Cache invalidation for the centroid is centralized in `domain/state_machine.py::transition`. When `to_status == "interested"` or `from_status == "interested"`, the transition function MUST call `components.invalidate_centroid_cache()` (or equivalent) after the SQLite write commits. This is the single place that mutates `interested` membership, so wiring invalidation there guarantees no caller can skip it (PAT-001 spirit).
- **GUD-701**: The anchor-floor algorithm description (REQ-705) and the centroid-ranking description (REQ-704) MUST appear together in a single docstring on `prefilter_vector_topk`. A future reader needs both to understand why a particular pending article showed up — splitting the explanation across files invites partial reading.

## 2. Implementation Steps

### Implementation Phase 1 — Schema migration

- GOAL-701: Land the v3 migration adding the `anchors` table via the Plan A framework.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-701 | In `src/loose_feeds/store/migrations.py`, append `Migration(version=3, description="add anchors table", apply_sqlite=_v3_apply_sqlite, apply_lance=None)`. Define `_v3_apply_sqlite(conn)` to execute `CREATE TABLE IF NOT EXISTS anchors (id INTEGER PRIMARY KEY AUTOINCREMENT, text TEXT NOT NULL UNIQUE, embedding BLOB NOT NULL, embedding_dim INTEGER NOT NULL, created_at INTEGER NOT NULL)` and `CREATE INDEX IF NOT EXISTS idx_anchors_created_at ON anchors(created_at)`. The `IF NOT EXISTS` clauses are the REQ-510 SQLite idempotency guard; no `PRAGMA table_info` check needed because `CREATE TABLE IF NOT EXISTS` is already conditional. | | |
| TASK-702 | Update `SCHEMA` in `src/loose_feeds/store/sqlite.py` to include the `anchors` table definition (REQ-511 SCHEMA-as-current rule from [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md)). Plan A's TEST-507 catches any divergence between this edit and TASK-701's CREATE. | | |
| TASK-703 | In `tests/store/test_migrations.py`, add a v2→v3 integration test: start with `user_version = 2` and the pre-v3 SQLite shape, run `run_migrations`, verify `user_version = 3` and `anchors` table is queryable. | | |

### Implementation Phase 2 — Store layer

- GOAL-702: Land `Anchor` dataclass, three `MetadataStore` accessors, and the typed exception for duplicate-text inserts.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-704 | In `src/loose_feeds/store/sqlite.py`, define `@dataclass(frozen=True) class Anchor` with fields `id: int`, `text: str`, `embedding: bytes`, `embedding_dim: int`, `created_at: int`. Define `class AnchorExistsError(Exception)` and `class AnchorNotFoundError(Exception)`. | | |
| TASK-705 | Add `MetadataStore.list_anchors() -> list[Anchor]` returning rows ordered by `created_at ASC`. Add `MetadataStore.add_anchor(*, text: str, embedding: bytes, embedding_dim: int, created_at: int) -> Anchor` that performs the INSERT and returns the inserted row (using `lastrowid`); on `sqlite3.IntegrityError` from the UNIQUE constraint, raise `AnchorExistsError(text)`. Add `MetadataStore.delete_anchor(id: int) -> None` that performs `DELETE FROM anchors WHERE id = ?` and raises `AnchorNotFoundError(id)` if `cursor.rowcount == 0`. | | |
| TASK-706 | Add round-trip tests in `tests/store/test_sqlite.py`: (a) `add_anchor` + `list_anchors` round-trip; (b) duplicate text raises `AnchorExistsError`; (c) `delete_anchor` removes the row; (d) `delete_anchor` on unknown id raises `AnchorNotFoundError`. | | |

### Implementation Phase 3 — Domain layer (centroid, anchor cache, prefilter)

- GOAL-703: Land the centroid computation, anchor cache, and the `prefilter_vector_topk` algorithm. This is the load-bearing phase.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-707 | Extend `LanceVectorStore` (`src/loose_feeds/store/vector.py`) with `get_vectors(ids: Iterable[str]) -> dict[str, list[float]]` that fetches the `vector` column for the given ids. Use `table.search().where("id IN (...)")` or the equivalent LanceDB filter; verify the exact API during implementation. Returns a dict so callers can detect missing ids. This is needed for centroid computation (REQ-702). | | |
| TASK-708 | Create `src/loose_feeds/domain/prefilter.py`. Define module-level `HISTORY_THRESHOLD: int = 20`, `ANCHOR_THRESHOLD_SIMILARITY: float = 0.5`, `ANCHOR_THRESHOLD_DISTANCE: float = 1.0 - ANCHOR_THRESHOLD_SIMILARITY`, `ANCHOR_SEARCH_K: int = 100` (a generous default; the actual cap is `limit` at call time per REQ-705). Define `def _compute_centroid(components: Components) -> list[float] | None` that returns the mean of all `interested` article vectors, or `None` if fewer than `HISTORY_THRESHOLD`. Use `numpy.mean(axis=0)`. | | |
| TASK-709 | In `domain/prefilter.py`, define `def prefilter_vector_topk(components: Components, *, limit: int, since: int | None) -> list[Article]` per REQ-704 and REQ-705. The single docstring covers both the centroid path and the anchor floor (GUD-701). Below-threshold short-circuit returns `components.meta.list_by_status("pending", limit=limit, since=since)` unchanged (REQ-703). | | |
| TASK-710 | Extend `Components` in `src/loose_feeds/domain/components.py` to own the centroid cache and the anchor cache. Add `_centroid: list[float] | None` and `_anchors: list[(Anchor, list[float])] | None` as private attributes initialized to `None`. Add `get_centroid() -> list[float] | None` (lazy compute via `_compute_centroid`), `get_anchors() -> list[(Anchor, list[float])]` (lazy load from DB + decode embedding via `numpy.frombuffer`), `invalidate_centroid_cache() -> None`, `invalidate_anchor_cache() -> None`. Caches MUST NOT persist across process restarts (CON-704). | | |
| TASK-711 | In `src/loose_feeds/domain/state_machine.py::transition`, after the successful SQLite write, call `components.invalidate_centroid_cache()` whenever `to_status == "interested"` or `from_status == "interested"` (PAT-702). Note that `from_status == "interested"` arises only if the state machine ever ships a `interested → X` transition; today it does not (PRD §5.3), but the guard belongs in the cache invalidation logic, not on the assumption. | | |
| TASK-712 | Tests in `tests/domain/test_prefilter.py` (new file). Use `FakeEmbedder` from `tests/conftest.py` and synthetic vectors with known cosine relationships (e.g., one cluster of "interested" vectors near a known centroid, plus pending articles with controllable similarity to that centroid). Cases: (a) below-threshold short-circuit returns the unfiltered pending list; (b) above-threshold returns top-N by distance; (c) `since` filter is respected; (d) anchor floor force-inserts a pending article whose distance to one anchor is below `ANCHOR_THRESHOLD_DISTANCE` even if it is outside top-N centroid; (e) anchor floor does NOT duplicate-insert an article that is already in the centroid top-N. | | |
| TASK-713 | Cache invalidation test: in `tests/domain/test_state_machine.py` (or extend the existing test file), assert that a `recommended → interested` transition invalidates the centroid cache. Verify by: (1) seed history above HISTORY_THRESHOLD; (2) call `components.get_centroid()` to populate; (3) issue the transition; (4) assert `components._centroid is None` (or that the next `get_centroid()` call recomputes — pick whichever assertion is less brittle against future refactors). | | |

### Implementation Phase 4 — MCP dispatch

- GOAL-704: Wire `vector_topk` into the existing MCP tool; keep `hybrid` rejected.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-714 | Rewrite the guard in `src/loose_feeds/mcp/server.py:60-61` (REQ-709). Dispatch: `"none"` → `components.meta.list_by_status("pending", limit=limit, since=since)`; `"vector_topk"` → `prefilter_vector_topk(components, limit=limit, since=since)`; `"hybrid"` → `raise ValueError("prefilter_strategy='hybrid' is not supported until Phase 2")`. Both supported paths return the same response shape — `{"items": [...], "current_recommended_count": ...}`. | | |
| TASK-715 | Update `tests/mcp/test_tools.py` to add: (a) `vector_topk` happy path returning ordered ids; (b) `vector_topk` below-threshold returning unfiltered list (the REQ-703 fallback path is observable from this layer); (c) `hybrid` still raises `ValueError`; (d) anchor force-insertion observable in the response items. | | |

### Implementation Phase 5 — HTTP / HTMX UI

- GOAL-705: Land the operator surface for anchor curation.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-716 | Create `src/loose_feeds/api/anchors.py` with FastAPI routes `GET /api/anchors`, `POST /api/anchors`, `DELETE /api/anchors/{id}` per REQ-708. POST body model is `AnchorCreate(text: str)`. Map `AnchorExistsError` → HTTP 409, `AnchorNotFoundError` → HTTP 404. POST calls `components.meta.add_anchor` with `embedding = numpy.asarray(components.embedder.embed_query([text])[0], dtype=np.float32).tobytes()` and `embedding_dim = components.embedder.dim`. Wire the router in `src/loose_feeds/api/app.py`. | | |
| TASK-717 | Add `GET /anchors` HTMX page handler in `src/loose_feeds/web/routes.py` rendering a template (path TBD during implementation; follow the `/sites` and `/failures` template conventions). The template lists `(id, text, created_at)` rows with a Delete button (`hx-delete="/api/anchors/{id}"`) and an add form (`hx-post="/api/anchors"`). The list fragment is swapped on add/delete. | | |
| TASK-718 | Tests in `tests/api/test_anchors.py` (new file): (a) `GET /api/anchors` empty list; (b) `POST /api/anchors` happy path; (c) duplicate text returns 409; (d) `DELETE` removes; (e) `DELETE` unknown id returns 404. Use the existing `tmp_metadata_store` fixture and `FakeEmbedder`. | | |
| TASK-719 | Tests in `tests/web/test_anchors_ui.py` (new file): page renders empty state, then renders rows after seeding the DB; HTMX swap targets are present (`hx-post`, `hx-delete`, `hx-swap`). | | |

### Implementation Phase 6 — Documentation

- GOAL-706: Update the small set of in-tree docs that reference the prefilter behavior.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-720 | Update CLAUDE.md "Architecture" section: under the `Status is a public schema` bullet (or a new bullet adjacent to it), add a one-line pointer to `domain/prefilter.py` as the single entry point for centroid + anchor logic. The bullet should also restate PAT-702 (state-machine-side cache invalidation) so future contributors who add new state transitions remember to wire invalidation. | | |
| TASK-721 | Verify PRD §5.2 / §5.4 references resolve cleanly; no edit expected. PRD §8 Pre-operation hardening OQs (`pre-filter activation threshold`, `anchor threshold θ`) are satisfied by the constants in `domain/prefilter.py` and need no plan-side acknowledgment — the OQ pattern already says "adjust the constant rather than reopening the design." | | |

## 3. Alternatives

- **ALT-701**: Score-additive anchor matching (`final_score = α · sim(centroid) + δ · max_i sim(anchor_i)`). Rejected per PRD §5.2 — additive scoring lets many weak anchor matches drown out a legitimate top-N centroid hit, defeating "must not miss." Floor semantics force inclusion without competing.
- **ALT-702**: Sum-of-anchors matching (`δ · sum_i sim(anchor_i)`). Rejected per PRD §5.2 — sum lets a vague article weakly match three or four anchors and force-insert despite being off-topic for each. `max` is the OR-of-anchors semantic the design wants.
- **ALT-703**: Per-site `must_review` bypass instead of topic-level anchors. Rejected per PRD §10 — the natural unit of "must not miss" is a topic, not a site (a single site carries both on-topic and off-topic items), and tagging sites requires going back when a new watch-topic surfaces. CON-702 reinforces this rejection at the plan level.
- **ALT-704**: Store anchor embeddings in LanceDB instead of SQLite. Rejected for v1: anchors are queries (we run `vector.search(anchor, k=...)` against the articles table), not haystack data, so they do not need vector indexing themselves. SQLite BLOB + in-memory cache is two orders of magnitude simpler than maintaining a second LanceDB table for ~10 rows. Revisit if anchor count ever exceeds ~10,000 — not in scope for any visible roadmap.
- **ALT-705**: Persist the centroid in SQLite for fast startup. Rejected per CON-704 — startup recomputation is cheap (one DB scan over `interested` ids, one batch vector fetch, one numpy mean), and persistence adds an invalidation surface (SQL writes to the persisted centroid every time history changes) for marginal benefit.
- **ALT-706**: Compute the centroid lazily inside `prefilter_vector_topk` without a cache. Rejected because `list_pending_articles` is called every recommender pass; recomputing for each call would do one full `interested` history scan per pass. The in-memory cache (REQ-702) amortizes the cost over the process lifetime, with state-machine-side invalidation (PAT-702) as the correctness contract.
- **ALT-707**: Anchor matching using the same query path as `search_articles` (run each anchor as a `search_articles` call). Rejected: `search_articles` re-embeds the query string every call, but anchor embeddings are computed once at insert time (REQ-707). Reusing the path would either drop the cached embedding or push embedding caching into `search_articles`, complicating an unrelated function. Direct `components.vector.search(anchor.embedding, k=...)` is cleaner.

## 4. Dependencies

- **DEP-701**: [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md) MUST be fully merged and migration v1 in place. Hard dependency.
- **DEP-702**: [`plan/feature-site-health-surface-1.md`](feature-site-health-surface-1.md) (v2) SHOULD land before this plan's v3 to keep migration version ordering tidy, but is NOT a strict dependency — v3 only touches the new `anchors` table and is independent of `feeds` table changes.
- **DEP-703**: `numpy` is already a transitive dependency via `lancedb`. Verify in `pyproject.toml` and confirm `numpy.frombuffer` / `numpy.asarray` / `numpy.mean(axis=0)` work against the Voyage embedding shape during TASK-708.
- **DEP-704**: `voyage-3` embedder per [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md). Anchor embedding uses `embed_query` (CON-701).

## 5. Files

- **FILE-701**: `src/loose_feeds/store/migrations.py` — modified. Append v3 entry per TASK-701.
- **FILE-702**: `src/loose_feeds/store/sqlite.py` — modified. `SCHEMA` gets the `anchors` table; `Anchor` / `AnchorExistsError` / `AnchorNotFoundError` defined; three new accessors added.
- **FILE-703**: `src/loose_feeds/store/vector.py` — modified. `get_vectors(ids)` accessor added (TASK-707).
- **FILE-704**: `src/loose_feeds/domain/prefilter.py` — **new**. Thresholds, centroid computation, `prefilter_vector_topk`.
- **FILE-705**: `src/loose_feeds/domain/components.py` — modified. Centroid + anchor caches with lazy load and invalidate methods.
- **FILE-706**: `src/loose_feeds/domain/state_machine.py` — modified. Centroid invalidation wired into `transition` (PAT-702).
- **FILE-707**: `src/loose_feeds/mcp/server.py` — modified. Dispatch `vector_topk` and `hybrid` in `list_pending_articles_impl`.
- **FILE-708**: `src/loose_feeds/api/anchors.py` — **new**. FastAPI router for `/api/anchors` CRUD.
- **FILE-709**: `src/loose_feeds/api/app.py` — modified. Wire the anchors router.
- **FILE-710**: `src/loose_feeds/web/routes.py` — modified. `GET /anchors` HTMX page handler.
- **FILE-711**: `src/loose_feeds/web/templates/anchors.html` (path to verify) — **new**. HTMX list + add form.
- **FILE-712**: `tests/store/test_migrations.py` — modified. v2→v3 migration test.
- **FILE-713**: `tests/store/test_sqlite.py` — modified. Anchor CRUD tests.
- **FILE-714**: `tests/domain/test_prefilter.py` — **new**. Centroid + anchor floor algorithm tests.
- **FILE-715**: `tests/domain/test_state_machine.py` — modified. Centroid invalidation test.
- **FILE-716**: `tests/mcp/test_tools.py` — modified. Strategy dispatch tests.
- **FILE-717**: `tests/api/test_anchors.py` — **new**. Anchor API tests.
- **FILE-718**: `tests/web/test_anchors_ui.py` — **new**. HTMX page tests.
- **FILE-719**: `CLAUDE.md` — modified. One-line pointer to `domain/prefilter.py` and PAT-702 reminder.

## 6. Testing

- **TEST-701**: v2→v3 migration applies, `anchors` table exists with correct columns and unique index on `text` (TASK-703).
- **TEST-702**: `add_anchor` / `list_anchors` / `delete_anchor` round-trip; `AnchorExistsError` on duplicate; `AnchorNotFoundError` on unknown id (TASK-706).
- **TEST-703**: Centroid falls back to `None` below `HISTORY_THRESHOLD` and `prefilter_vector_topk` returns the unfiltered pending list (TASK-712a).
- **TEST-704**: Above-threshold centroid drives top-N ordering (TASK-712b).
- **TEST-705**: Anchor force-insertion: pending article with high anchor sim but low centroid sim appears in the result (TASK-712d).
- **TEST-706**: Anchor floor does NOT duplicate an article already in centroid top-N (TASK-712e).
- **TEST-707**: `recommended → interested` transition invalidates the centroid cache (TASK-713).
- **TEST-708**: MCP `vector_topk` dispatches correctly; `hybrid` still raises `ValueError` (TASK-715).
- **TEST-709**: HTTP `/api/anchors` POST 200, duplicate-text 409, DELETE 200, unknown-id 404 (TASK-718).
- **TEST-710**: HTMX `/anchors` page renders empty and populated states with correct `hx-*` attributes (TASK-719).
- Coverage floor 80% must hold; the algorithm-heavy `prefilter.py` is the principal coverage focus.

## 7. Risks & Assumptions

- **RISK-701**: The centroid computed from a small `interested` history (just above `HISTORY_THRESHOLD = 20`) may still be noisy enough that top-N drifts unpredictably across additions. Mitigation: the threshold is a tunable constant (REQ-703), and the anchor floor (REQ-705) provides a recall safety net for the "this category is missing" failure mode. If false-positive top-N rate becomes operationally annoying, raise the threshold rather than redesign.
- **RISK-702**: An embedder change (e.g., dim or model swap) silently breaks anchor matching because anchor embeddings on disk encode the old space. Mitigation: `embedding_dim` is persisted alongside the embedding (REQ-706), and the load path in `components.get_anchors()` MUST assert `anchor.embedding_dim == components.embedder.dim` and raise a clear startup error if not. The recovery is "re-add anchors after the embedder change" — there is no reasonable automatic re-embedding (the prior text could be re-embedded but only if the user kept it; we did, so the recovery is actually simple).
- **RISK-703**: The `ANCHOR_THRESHOLD_SIMILARITY = 0.5` starting point is a guess. If too low, anchors force-insert noise; if too high, the floor never fires. The constant is tunable (CON-703); first operational signal informs the actual value. PRD §9 already lists this as the explicit OQ for this plan.
- **RISK-704**: `LanceVectorStore.get_vectors(ids)` exact LanceDB API is verified during implementation (TASK-707) — if the `IN` filter is unavailable in the pinned version, the fallback is N individual `search`-by-id queries, which is slower but functionally equivalent. Out of scope for plan design; surface during implementation if it bites.
- **ASSUMPTION-701**: The `interested` cohort is the right positive signal. The PRD's recommendation-only refactor (`plan/refactor-recommendation-only-1.md`) made `interested` the user's positive feedback channel; nothing else qualifies. If a future plan splits user feedback into more states, this assumption needs revisiting.
- **ASSUMPTION-702**: Anchor count stays in the dozens, not thousands. The in-memory cache (REQ-707) is fine at that scale. ALT-704 documents the threshold at which the design would need revisiting.
- **ASSUMPTION-703**: The recommender consumes the returned `items` list verbatim — there is no Phase 1 caller that ignores order. If a future client re-sorts, the anchor-first / centroid-after ordering (REQ-704 step 6) loses its meaning; flag if such a client appears.

## 8. Related Specifications / Further Reading

- [docs/prd.md §5.2 — Pre-filtering and time decay](../docs/prd.md#52-pre-filtering-and-time-decay)
- [docs/prd.md §5.4 — MCP server (stdio)](../docs/prd.md#54-mcp-server-stdio)
- [docs/prd.md §5.5 — HTTP API (`/anchors`, `/api/anchors`)](../docs/prd.md#55-http-api)
- [docs/prd.md §8 — Pre-operation hardening (`vector_topk + anchor floor`)](../docs/prd.md#8-phasing)
- [plan/feature-schema-migration-infra-1.md](feature-schema-migration-infra-1.md) — migration framework providing the v3 entry.
- [plan/refactor-recommendation-only-1.md](refactor-recommendation-only-1.md) — established `interested` as the positive feedback channel this plan reads.
- [plan/feature-voyage-embedder-1.md](feature-voyage-embedder-1.md) — `embed_query` vs `embed` asymmetric encoding contract (CON-701).

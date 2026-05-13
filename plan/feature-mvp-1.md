---
goal: Loose Feeds project setup and PRD Phase 1 (MVP) implementation
version: 1.2
date_created: 2026-05-06
last_updated: 2026-05-06
owner: irisTa56
status: 'Superseded in part'
tags: [feature, mvp, setup, architecture]
---

# Introduction

> **Superseded in part by [`plan/refactor-recommendation-only-1.md`](refactor-recommendation-only-1.md).** The stack / direct-add path, the three-action card UI, and the six-state lifecycle described below no longer reflect the codebase; the recommendation-only refactor collapsed the state machine to `pending → {recommended, rejected, interested}`, replaced `stack_url` with `submit_url`, and narrowed the UI to two buttons. The ingest, embedding, MCP, and infrastructure portions of this plan still hold.

![Status: Superseded in part](https://img.shields.io/badge/status-Superseded%20in%20part-orange)

This plan implements §8 Phase 1 (MVP) of [`docs/prd.md`](../docs/prd.md). Scope:

- Python project setup (uv-managed, directory layout, pre-commit integration)
- RSS ingest + lightweight direct scraping
- Embedding generation + LanceDB persistence, SQLite metadata
- HTMX card stack UI (3 actions), HTTP API with `status` filter
- MCP minimal toolset (`prefilter_strategy="none"`), launchd-resident
- Implement features and unit tests in the same phase; pre-commit lint/format/test must pass

## 1. Requirements & Constraints

### Functional Requirements (from PRD)

- **REQ-001**: §5.1 ingest job — Async job triggered by `POST /api/jobs/ingest` plus a fixed-interval schedule. Flow: fetch RSS feeds → extract content → embed → persist to LanceDB (vectors) + SQLite (metadata) with `status=pending`
- **REQ-002**: §5.1 deduplication — Use canonical URL (with `utm_*` / `fbclid` / `gclid` and similar tracking parameters stripped) as the unique key
- **REQ-003**: §5.2 Phase 1 prefilter — Implement only `prefilter_strategy="none"`; return all pending items
- **REQ-004**: §5.3 state machine — Implement `pending|recommended|rejected|read|stocked|archived` and accept only allowed transitions; reject others with HTTP 409
- **REQ-005**: §5.4 MCP stdio — Provide `list_pending_articles` / `get_article_content` / `get_user_history` / `mark_recommended` / `mark_rejected` / `search_articles` / `stack_url`. No score parameter
- **REQ-006**: §5.5 HTTP API — Provide `POST /api/stack` / `GET /api/articles` / `POST /api/articles/<id>/status` / `POST /api/jobs/ingest`
- **REQ-007**: HTMX card UI — Show only `status=recommended` cards with three actions (*Not interested* / *Read* / *Stock*). Phase 1 uses ingest order with no time decay
- **REQ-008**: §4.1 direct URL add — Allow ingest as `stocked` from share sheets / agents (both HTTP and MCP)
- **REQ-009**: §4.1 semantic search — Provide vector similarity search across articles in any state
- **REQ-010**: §4.1 launchd resident — Crash-recoverable; the process must not exit when `sites.toml` is missing or malformed

### Non-Functional Requirements

- **NFR-001**: §6 Runtime — macOS (Apple Silicon), launchd-resident; do not assume continuous 24/7 operation
- **NFR-002**: §6 Storage — LanceDB (vectors) + SQLite (metadata / state / history)
- **NFR-003**: §6 LLM providers — Exclude OpenAI. Embeddings are pluggable via the `Embedder` interface. Phase 1 ships two local options: [BGE-M3](https://huggingface.co/BAAI/bge-m3) as the default (multilingual, 1024-dim) targeting the 16 GB Apple Silicon host; [multilingual-e5-base](https://huggingface.co/intfloat/multilingual-e5-base) (768-dim, ~278M params) as the lighter-RAM fallback. Both are loaded via a single parameterised `SentenceTransformersEmbedder` in `embed/local.py`. Cloud providers (Google `text-embedding-004` etc.) are out of scope for Phase 1; Ruri v3-310m was dropped as Japanese-only when feeds are expected to mix Japanese and English. *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).*
- **NFR-004**: §6 Language — Python. Use `sentence-transformers`, `lancedb`, `feedparser`, `httpx`, `trafilatura`, `selectolax`, `fastapi`, `fastmcp`, `pydantic`, `apscheduler`/`anyio`, etc.
- **NFR-005**: §6 Access control — Bind to `127.0.0.1` by default. Assume access via a private network like Tailscale; no authentication is implemented

### Constraints / Guidelines / Patterns

- **CON-001**: Manage Python dependencies with `uv`; pin the runtime (Python 3.13+) in [`mise.toml`](../mise.toml)
- **CON-002**: The existing `pre-commit` task in [`mise.toml`](../mise.toml) depends on `qa:*`. Add new tasks under the `qa:` prefix
- **CON-003**: Each feature implementation must include corresponding unit tests in the same PR. Phases cannot be marked complete without tests
- **CON-004**: Passing `pre-commit` is the absolute completion criterion for every phase. `qa:py:test` enforces a `--cov-fail-under=80` gate (configured in `pyproject.toml [tool.pytest.ini_options]`) so missing tests surface as a hard failure rather than a silent regression. Coverage runtime overhead is negligible at MVP scale, so it stays in the same `qa:py:test` task; split into a dedicated task only if it materially slows pre-commit later
- **CON-005**: When `sites.toml` parsing fails, log an error and fall back; do not crash the server process
- **CON-006**: Phase 1 does not implement LLM selector inference / Playwright / time decay / hybrid prefilter (deferred to Phase 2+)
- **GUD-001**: Split packages by feature boundary: `ingest`, `embed`, `store`, `api`, `mcp`, `web`, `config`, `scheduler`
- **GUD-002**: Access vector and metadata stores through abstract interfaces (`VectorStore`, `MetadataStore`) so implementations can be swapped
- **PAT-001**: Route all state transitions through a single `transition(article_id, to_state, actor)` function with a data-driven allow-table
- **PAT-002**: Both the HTTP and MCP "stack URL" paths delegate to the same `stack_url(url, source_hint)` domain function
- **PAT-003**: Tests use `pytest` + `pytest-asyncio`. Inject fakes for external I/O (HTTP / embedding model) via interfaces
- **PAT-004**: Article ID is the first 32 hex characters of `SHA-256(canonical_url)`. This makes deduplication on re-ingest and key matching between LanceDB and SQLite deterministic
- **PAT-005**: Vector search retrieves candidate IDs from LanceDB, then post-filters by `status` on the SQLite side. Do not duplicate `status` into LanceDB records — avoids sync cost and consistency drift across state transitions

## 2. Implementation Steps

### Implementation Phase 1: Project foundation and pre-commit

- GOAL-001: Scaffold the Python project so that lint / format / test run via pre-commit

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Create `pyproject.toml` (`[project]` name=`loose-feeds`, requires-python=`>=3.13`). Minimal runtime deps: `fastapi`, `uvicorn`, `httpx`, `feedparser`, `trafilatura`, `selectolax`, `lancedb`, `sentence-transformers`, `fastmcp`, `pydantic`, `pydantic-settings`, `apscheduler`, `python-multipart`, `jinja2`. Read `sites.toml` with the standard-library `tomllib`. Dev deps via `[dependency-groups].dev`: `pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `ty`. `[project.scripts]` is intentionally deferred to Phase 5/6 (the entry callables do not yet exist) | ✅ | 2026-05-06 |
| TASK-002 | Add `python = "3.13"`, `uv = "latest"` under `[tools]` in [`mise.toml`](../mise.toml). Add `[tasks]`: `qa:py:lint` (`uv run ruff check .`), `qa:py:fmt` (`uv run ruff format --check .`), `qa:py:type` (`uv run ty check src`), `qa:py:test` (`uv run pytest -q`). The existing `pre-commit` task depends on `qa:*`, so additions run via pre-commit automatically | ✅ | 2026-05-06 |
| TASK-003 | Create directories: `src/loose_feeds/{__init__.py,config,ingest,embed,store,api,mcp,web,scheduler,domain}/__init__.py`, `tests/`, `templates/`, `static/`, `scripts/`. Place a `.gitkeep` in any directory that would otherwise be empty so git tracks it | ✅ | 2026-05-06 |
| TASK-004 | Configure `[tool.ruff]` in pyproject: `line-length=100`, `target-version="py313"`, `[tool.ruff.lint] extend-select=["I","UP","B","SIM","N"]` (extend-select keeps the default `E`/`F` rules) | ✅ | 2026-05-06 |
| TASK-005 | Configure `[tool.ty.environment]` in pyproject: `root=["src"]`. Use [astral-sh/ty](https://github.com/astral-sh/ty) instead of mypy for faster type-checking | ✅ | 2026-05-06 |
| TASK-006 | Add `[tool.pytest.ini_options]` in pyproject: `testpaths=["tests"]`, `asyncio_mode="auto"`, `addopts="-ra"` | ✅ | 2026-05-06 |
| TASK-007 | Add a smoke test (`def test_import(): import loose_feeds`) at `tests/test_smoke.py` and verify `mise run pre-commit` passes locally | ✅ | 2026-05-06 |
| TASK-008 | Add `.venv/`, `__pycache__/`, `.pytest_cache/`, `.mypy_cache/`, `.ruff_cache/`, `data/`, `*.db`, `*.lance` to `.gitignore` | ✅ | 2026-05-06 |
| TASK-008b | Place a `FakeEmbedder` (fixed dimension, deterministic vector derived from input hash) and `tmp_metadata_store` / `tmp_vector_store` pytest fixtures in `tests/conftest.py` so all Phase 2+ tests can share them (PAT-003, RISK-001). The store fixtures use `pytest.importorskip` so Phase 1 collection succeeds even before the Phase 2 store modules exist | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds.

### Implementation Phase 2: Config / persistence layer + state machine

- GOAL-002: Implement `sites.toml` loading, the SQLite schema and `MetadataStore`, the LanceDB-backed `VectorStore`, and state-transition domain logic

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-009 | Define `AppSettings` based on `pydantic.BaseSettings` in `src/loose_feeds/config/settings.py`. Fields: `data_dir` (default `~/Library/Application Support/loose-feeds`), `host` (`127.0.0.1`), `port` (`8765`), `ingest_interval_sec` (`1800`), `embedder` (`"bge-m3" \| "multilingual-e5-base"`, default `"bge-m3"`), `sites_toml_path` (default `<data_dir>/sites.toml`). Env-var prefix is `LOOSE_FEEDS_` (*Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md)*) | ✅ | 2026-05-06 |
| TASK-010 | Implement `load_sites(path) -> list[SiteConfig]` in `src/loose_feeds/config/sites.py`, reading `sites.toml` via `tomllib`. `SiteConfig` carries `id, name, feed_url, css_selectors?, half_life_days=14`. On missing file or parse error, emit `logger.error` and return `[]` (REQ-010, CON-005) | ✅ | 2026-05-06 |
| TASK-011 | Unit tests for TASK-010 in `tests/config/test_sites.py`: 4 cases — valid toml / missing file / malformed toml / extra fields | ✅ | 2026-05-06 |
| TASK-012 | Implement SQLite connection and **bootstrap** schema in `src/loose_feeds/store/sqlite.py`. Tables: `articles(id TEXT PRIMARY KEY, canonical_url TEXT UNIQUE NOT NULL, source_id TEXT, title TEXT, content TEXT, fetched_at INTEGER, status TEXT NOT NULL, summary TEXT, reason TEXT, created_at INTEGER NOT NULL, updated_at INTEGER NOT NULL)` (`id` per PAT-004 is the first 32 hex chars of SHA-256(canonical_url); `created_at` is ingest time, used for REQ-007 ingest order); `history(id INTEGER PK, article_id TEXT, from_status TEXT, to_status TEXT, actor TEXT, at INTEGER)`; `feeds(site_id TEXT PRIMARY KEY, etag TEXT, last_modified TEXT, last_fetched_at INTEGER)` (for the conditional GET in TASK-023). The `MetadataStore` class implements CRUD, `transition_status` (atomic UPDATE+history under a guarded `WHERE id=? AND status=?`, raising `StaleStateError` on `rowcount==0`), and `feeds` get/upsert. Schema setup is idempotent `CREATE TABLE IF NOT EXISTS` only; versioned migration is deferred to RISK-007 | ✅ | 2026-05-06 |
| TASK-013 | Unit tests for TASK-012 in `tests/store/test_sqlite.py`: with a `:memory:` DB, verify insert / get / update / `canonical_url` UNIQUE violation / history append | ✅ | 2026-05-06 |
| TASK-014 | Implement the allow-table and `transition(store, article_id, to_state, actor) -> Result` in `src/loose_feeds/domain/state_machine.py`. Allow-table per §5.3 (PAT-001): `pending→recommended\|rejected` (actor=`recommender`), `recommended→rejected\|read\|stocked` (actor=`user`), `stocked→archived` (actor=`consumer`). Violations raise `IllegalTransition` | ✅ | 2026-05-06 |
| TASK-015 | Unit tests for TASK-014 in `tests/domain/test_state_machine.py`: cover all allowed transitions plus representative forbidden ones (`pending→read`, `read→stocked`, `archived→*`) | ✅ | 2026-05-06 |
| TASK-016 | Define the `VectorStore` interface and a LanceDB implementation in `src/loose_feeds/store/vector.py`. Schema: `id: str, vector: list[float], fetched_at: int` (`status` is owned solely by SQLite, PAT-005). API: `upsert(id, vector, fetched_at)`, `search(query_vec, k=20) -> list[(id, score)]`, `delete(id)`. Status filtering happens at the caller by joining SQLite | ✅ | 2026-05-06 |
| TASK-017 | Unit tests for TASK-016 in `tests/store/test_vector.py`: against a tmp-directory LanceDB, verify upsert / search (with `k`) / delete and that re-upsert does not create duplicates | ✅ | 2026-05-06 |
| TASK-018 | Implement `canonicalize(url) -> str` in `src/loose_feeds/domain/url.py`. Strip `utm_*`, `fbclid`, `gclid`, `mc_eid`, `ref`, `ref_src`, `igshid`. Drop fragments, lowercase the host, normalize trailing slashes (REQ-002) | ✅ | 2026-05-06 |
| TASK-019 | Unit tests for TASK-018 in `tests/domain/test_url.py`: at least 5 cases (multiple params / mixed case / fragment / already clean / no query) | ✅ | 2026-05-06 |
| TASK-019b | Unit tests for TASK-009 in `tests/config/test_settings.py`: defaults / `LOOSE_FEEDS_*` env-var override / `resolved_sites_toml_path` precedence (explicit `sites_toml_path` wins over `data_dir/sites.toml`). Added retroactively after a coverage review found `config/settings.py` at 0% line coverage | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds.

### Implementation Phase 3: Embedding + ingest pipeline

- GOAL-003: Complete the async pipeline from RSS → content extraction → embedding → persistence

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-020 | Define the `Embedder` Protocol in `src/loose_feeds/embed/base.py` (`embed(texts: list[str]) -> list[list[float]]`, `dim: int`) (NFR-003) | ✅ | 2026-05-06 |
| TASK-021 | Implement a single parameterised `SentenceTransformersEmbedder` in `src/loose_feeds/embed/local.py` that lazy-loads any HF model id with optional `passage_prefix` / `query_prefix`. The factory in `embed/base.py` maps `AppSettings.embedder` (`"bge-m3"` / `"multilingual-e5-base"`) to a model-id + prefix preset and instantiates the class. No per-model subclasses or cloud backends in Phase 1. *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).* | ✅ | 2026-05-06 |
| TASK-022 | Unit tests for TASK-020/021 in `tests/embed/test_factory.py`: instantiate via `build_embedder` for each `AppSettings.embedder` value and assert `model_id` / prefix attributes match the preset. Lazy-load means construction does not touch HF, so no monkeypatching is needed and the real model is never loaded (avoid CI bloat). *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).* | ✅ | 2026-05-06 |
| TASK-023 | Implement `fetch_feed(site)` in `src/loose_feeds/ingest/rss.py`: enumerate entries from feed URLs via `feedparser`, persist ETag / Last-Modified to `MetadataStore`, and issue conditional GETs | ✅ | 2026-05-06 |
| TASK-024 | Implement `src/loose_feeds/ingest/extract.py`: fetch HTML via `httpx.AsyncClient` and extract main content with `trafilatura.extract` (CSS selectors are deferred to Phase 2; Phase 1 uses trafilatura alone). Fall back to title + summary on failure | ✅ | 2026-05-06 |
| TASK-025 | Implement `run_ingest(stores, embedder, sites) -> IngestReport` in `src/loose_feeds/ingest/pipeline.py`. Flow: feed fetch → entry enumeration → dedupe via `canonicalize` → content extraction → embedding → `MetadataStore.insert(status="pending")` + `VectorStore.upsert`. Re-ingest of the same URL is a no-op (REQ-002) | ✅ | 2026-05-06 |
| TASK-026 | Unit tests for TASK-023/024/025 in `tests/ingest/test_pipeline.py`: inject a fake feed (static RSS XML string) / fake `httpx` transport / fake Embedder; verify 2 new + 1 duplicate → 2 DB rows and 2 vectors, and that a re-run does not increase counts | ✅ | 2026-05-06 |
| TASK-027 | Implement `src/loose_feeds/scheduler/runner.py`: invoke `run_ingest` at an interval of `ingest_interval_sec` seconds via APScheduler's `AsyncIOScheduler`. Start/stop within the FastAPI lifespan | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds.

### Implementation Phase 4: HTTP API + HTMX UI

- GOAL-004: Serve the API with FastAPI and implement the HTMX card-stack UI

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-028 | Construct the `FastAPI` instance in `src/loose_feeds/api/app.py` with DI: hold `MetadataStore`, `VectorStore`, `Embedder`, `AppSettings` in `app.state`. Start the scheduler in `lifespan` (REQ-001) | ✅ | 2026-05-06 |
| TASK-029 | Implement `GET /api/articles?status=` (REQ-006) in `src/loose_feeds/api/routes_articles.py`. Return a JSON array of `id, canonical_url, title, status, summary, fetched_at` | ✅ | 2026-05-06 |
| TASK-030 | Implement `POST /api/articles/{id}/status` (REQ-004, REQ-006) with body `{"to": <state>, "actor": "user"\|"consumer"}`. Call `domain.state_machine.transition`; on violation respond with HTTP 409 | ✅ | 2026-05-06 |
| TASK-031 | Implement `POST /api/stack` (REQ-008) in `src/loose_feeds/api/routes_stack.py` with body `{"url": str, "source_hint": str?}`. Delegate to the `stack_url` domain function (PAT-002) and synchronously fetch content, embed, and persist with `status="stocked"` | ✅ | 2026-05-06 |
| TASK-032 | Implement `POST /api/jobs/ingest` (REQ-001) in `src/loose_feeds/api/routes_jobs.py`. Run `run_ingest` as a background task and return `{"started": true}` | ✅ | 2026-05-06 |
| TASK-033 | Unit tests for TASK-029/030/031/032 in `tests/api/test_routes.py`: drive every endpoint via `httpx.ASGITransport`. Verify 409 on illegal transitions and that re-posting the same URL to `POST /api/stack` keeps a single row | ✅ | 2026-05-06 |
| TASK-034 | Implement HTMX card UI (REQ-007) in `src/loose_feeds/web/routes.py` and `templates/cards.html`. `GET /` renders `status=recommended` articles in ingest order (no time decay in Phase 1). Each card has *Not interested* / *Read* / *Stock* buttons; clicking calls `POST /api/articles/{id}/status` and removes the card via `hx-swap="outerHTML"` | ✅ | 2026-05-06 |
| TASK-035 | Unit tests for TASK-034 in `tests/web/test_cards.py`: 1) `GET /` renders only `recommended`, 2) hitting an action via HTMX removes the card and transitions DB state | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds.

### Implementation Phase 5: MCP server + semantic search

- GOAL-005: Stand up the FastMCP stdio server and expose recommender-facing tools plus search

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-036 | Implement `search_articles(query, status_filter=None, k=20)` in `src/loose_feeds/domain/search.py`. Embed the query → fetch a wider candidate set via `VectorStore.search(k * 4)` → join `id` against `MetadataStore` and post-filter by `status_filter` (PAT-005) → return the top `k`. Returned fields: `id, canonical_url, title, status, summary, score` (REQ-009) | ✅ | 2026-05-06 |
| TASK-037 | Unit tests for TASK-036 in `tests/domain/test_search.py`: with fake Embedder + tmp LanceDB, ingest 3 items and verify the status filter applies | ✅ | 2026-05-06 |
| TASK-038 | Construct the `FastMCP` instance in `src/loose_feeds/mcp/server.py`. Tool definitions (REQ-005): `list_pending_articles(limit:int=50, since:int\|None=None, prefilter_strategy:Literal["none"]="none")` (Phase 1 accepts only `"none"`; in addition to the `Literal` annotation, add a runtime guard `if prefilter_strategy != "none": raise ValueError(...)` in the function body); `get_article_content(id)`; `get_user_history(status, limit=50)`; `mark_recommended(id, summary, reason)` (`pending→recommended`); `mark_rejected(id, reason)` (`pending→rejected`); `search_articles(query, status_filter=None, k=20)` (the `k` param is a strict superset of the PRD signature, exposed so recommender agents can request more candidates without a separate tool); `stack_url(url, source_hint=None)`. The `list_pending_articles` response is `{"items": [...], "current_recommended_count": int}` (PRD §5.4) | ✅ | 2026-05-06 |
| TASK-039 | Implement `main()` in `loose_feeds/mcp/server.py` and register it in `pyproject.toml` `[project.scripts]` as `loose-feeds-mcp = "loose_feeds.mcp.server:main"`. Do not create `scripts/run_mcp.py` (the entry-point alone suffices) | ✅ | 2026-05-06 |
| TASK-040 | Unit tests for TASK-038 in `tests/mcp/test_tools.py`: invoke tools directly via FastMCP's in-process API. Verify that `mark_recommended` transitions state and that `prefilter_strategy="vector_topk"` is rejected | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds.

### Implementation Phase 6: launchd resident + startup scripts + docs

- GOAL-006: Set up launchd-resident config and write README + operations docs

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-041 | Implement a `uvicorn.run(...)`-based server entry in `src/loose_feeds/__main__.py`. Register `loose-feeds = "loose_feeds.__main__:main"` in `pyproject.toml` `[project.scripts]` | ✅ | 2026-05-06 |
| TASK-042 | Place a launchd plist template at `scripts/loose-feeds.plist.template`. Make `Label` a `{{LABEL}}` placeholder; `scripts/install_launchd.sh` substitutes via the `LOOSE_FEEDS_LABEL` env var (default `local.loose-feeds`). RunAtLoad=true, KeepAlive=true; StandardOutPath / StandardErrorPath point at the log directory; ProgramArguments is the equivalent of `uv run loose-feeds`. `install_launchd.sh` installs to `~/Library/LaunchAgents/` and runs `launchctl load` | ✅ | 2026-05-06 |
| TASK-043 | Add startup crash recovery to `src/loose_feeds/__main__.py`: scan `pending` rows in `MetadataStore` whose body is missing and emit a startup-log warning. A missing `sites.toml` is warning-only (REQ-010) | ✅ | 2026-05-06 |
| TASK-044 | Unit tests for TASK-043 in `tests/test_startup.py`: `create_app()` completes without exceptions when `sites.toml` is missing, and a warning appears in the startup log | ✅ | 2026-05-06 |
| TASK-045 | Update [`README.md`](../README.md): setup steps (`mise install`, `uv sync`, `mise run pre-commit`), local startup (`uv run loose-feeds`), launchd registration, and MCP stdio client integration (`uv run loose-feeds-mcp`) | ✅ | 2026-05-06 |
| TASK-046 | Create `docs/operations.md`: log paths, data-directory layout, rebuild procedure, troubleshooting (e.g., how to inspect `sites.toml` parse errors) | ✅ | 2026-05-06 |

Completion criterion: `mise run pre-commit` succeeds. MVP acceptance: 1) Adding any RSS feed to `sites.toml` triggers ingest; 2) `mark_recommended` via MCP is reflected in the UI; 3) The three UI actions transition state correctly; 4) `POST /api/stack` lands a URL directly in `stocked`; 5) launchd keeps the service resident and auto-recovers after re-login.

## 3. Alternatives

- **ALT-001**: Use Node/TypeScript as the runtime — Rejected. Library coverage for `sentence-transformers` / `trafilatura` / `feedparser` equivalents is thinner, and PRD §6 specifies Python
- **ALT-002**: Consolidate metadata into LanceDB as a single store — Rejected. SQLite is more stable for state-transition / history consistency, JOINs, and transactional requirements
- **ALT-003**: Replace `apscheduler` with `asyncio.create_task` + a hand-rolled loop — Rejected. The library leaves room for future persistence and additional scheduled events
- **ALT-004**: Manage pre-commit via the `pre-commit` framework — Rejected. Aligning with the existing `mise generate git-pre-commit` pipeline in [`mise.toml`](../mise.toml) keeps tooling consistent
- **ALT-005**: Defer all tests to a final phase — Rejected per user requirement. Tests ship with each feature in the same phase

## 4. Dependencies

- **DEP-001**: Runtime — Python 3.13+, `uv`, `mise`
- **DEP-002**: Web/HTTP — `fastapi`, `uvicorn`, `httpx`, `python-multipart`, `jinja2` (HTMX templates)
- **DEP-003**: Ingest/Parse — `feedparser`, `trafilatura`, `selectolax`
- **DEP-004**: Embedding — `sentence-transformers` only (BGE-M3 default, multilingual-e5-base fallback). Cloud embedders are deferred. *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).*
- **DEP-005**: Storage — `lancedb`, standard-library `sqlite3`
- **DEP-006**: Scheduling — `apscheduler`
- **DEP-007**: MCP — `fastmcp`
- **DEP-008**: Dev — `pytest`, `pytest-asyncio`, `pytest-cov`, `ruff`, `ty`
- **DEP-009**: Existing tooling in [`mise.toml`](../mise.toml): `gitleaks`, `lychee`, `rumdl`

## 5. Files

- **FILE-001**: `pyproject.toml` — Python project definition (deps, scripts, lint/format/test config)
- **FILE-002**: [`mise.toml`](../mise.toml) — Add Python/uv tools and `qa:py:*` tasks
- **FILE-003**: `src/loose_feeds/config/{settings.py,sites.py}` — Settings and `sites.toml` loader
- **FILE-004**: `src/loose_feeds/store/{sqlite.py,vector.py}` — `MetadataStore`, `VectorStore`
- **FILE-005**: `src/loose_feeds/domain/{state_machine.py,url.py,search.py}` — State transitions, URL canonicalization, search domain
- **FILE-006**: `src/loose_feeds/embed/{base.py,local.py}` — Embedder Protocol + factory, and the parameterised `SentenceTransformersEmbedder`. *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).*
- **FILE-007**: `src/loose_feeds/ingest/{rss.py,extract.py,pipeline.py}` — Feed fetch, content extraction, pipeline
- **FILE-008**: `src/loose_feeds/scheduler/runner.py` — APScheduler runner
- **FILE-009**: `src/loose_feeds/api/{app.py,routes_articles.py,routes_stack.py,routes_jobs.py}` — FastAPI routes
- **FILE-010**: `src/loose_feeds/web/routes.py`, `templates/cards.html`, `static/` — HTMX card UI
- **FILE-011**: `src/loose_feeds/mcp/server.py` — FastMCP stdio server (`main()` registered as `loose-feeds-mcp`)
- **FILE-012**: `src/loose_feeds/__main__.py` — uvicorn startup entry
- **FILE-013**: `scripts/loose-feeds.plist.template`, `scripts/install_launchd.sh` — launchd integration (`Label` is placeholder-substituted)
- **FILE-014**: `tests/**` — Unit tests paired with each feature
- **FILE-015**: [`README.md`](../README.md), `docs/operations.md` — Setup and operations documentation

## 6. Testing

Each test ships in the same phase as its implementation (CON-003). `mise run pre-commit` (which includes `qa:py:test`) must pass to complete a phase (CON-004).

- **TEST-001**: `tests/test_smoke.py` — Package import (Phase 1)
- **TEST-002**: `tests/config/test_sites.py` — `sites.toml` loader (valid / missing / malformed) (Phase 2)
- **TEST-002b**: `tests/config/test_settings.py` — `AppSettings` defaults / env-var override / `resolved_sites_toml_path` precedence (Phase 2; tracked under TASK-019b)
- **TEST-003**: `tests/store/test_sqlite.py` — `MetadataStore` CRUD and UNIQUE constraint (Phase 2)
- **TEST-004**: `tests/domain/test_state_machine.py` — All allowed transitions + representative forbidden ones (Phase 2)
- **TEST-005**: `tests/store/test_vector.py` — LanceDB upsert/search/delete (Phase 2)
- **TEST-006**: `tests/domain/test_url.py` — URL canonicalization (Phase 2)
- **TEST-007**: `tests/embed/test_factory.py` — Embedder factory branching (Phase 3)
- **TEST-008**: `tests/ingest/test_pipeline.py` — RSS → extract → embed → persist + dedupe (Phase 3)
- **TEST-009**: `tests/api/test_routes.py` — All HTTP API endpoints and 409 (Phase 4)
- **TEST-010**: `tests/web/test_cards.py` — HTMX card UI flow (Phase 4)
- **TEST-011**: `tests/domain/test_search.py` — Semantic search (Phase 5)
- **TEST-012**: `tests/mcp/test_tools.py` — MCP tools (Phase 5)
- **TEST-013**: `tests/test_startup.py` — Tolerant startup with missing `sites.toml` (Phase 6)

## 7. Risks & Assumptions

- **RISK-001**: First-time BGE-M3 load (~1.2 GB fp16 weights) inflates test runtime and memory use — Standardize on fake-Embedder injection in tests; loading the real model is out of CI scope (TASK-022). The same applies to the multilingual-e5-base fallback. *Superseded by [`feature-voyage-embedder-1.md`](feature-voyage-embedder-1.md).*
- **RISK-002**: LanceDB schema evolution can be breaking — Document a migration strategy (rebuild script) in the README during Phase 1 (consistent with PRD §9)
- **RISK-003**: HTMX UI tests can be brittle — Verify response JSON / state-transition postconditions rather than DOM string matching
- **RISK-004**: Duplicate startup of `apscheduler` and FastAPI lifespan — Add a config guard so the scheduler does not start under `--reload`
- **RISK-005**: `POST /api/stack` fetches arbitrary URLs, opening SSRF surface — Acceptable in Phase 1 under the `127.0.0.1` bind + private-network assumption; introduce an allow/deny list rejecting loopback / link-local / private IP ranges in Phase 2 (NFR-005, ASSUMPTION-002)
- **RISK-006**: The synchronous flow in `POST /api/stack` (fetch + embed) can incur multi-second response latency — Acceptable for the MVP; consider moving it to a background task in Phase 2
- **RISK-007**: Phase 2 SQLite schema setup is bootstrap-only (`CREATE TABLE IF NOT EXISTS` in `executescript`); it cannot evolve a schema across versions. The first time a column or table changes, this approach silently leaves existing DBs on the old shape. Mitigation: when the first incompatible schema change lands (likely Phase 3 ingest pipeline or Phase 5 search index), introduce `PRAGMA user_version`-based versioning with ordered migration scripts under `src/loose_feeds/store/migrations/`. Until then, the rebuild script flagged by RISK-002 doubles as the SQLite escape hatch as well
- **RISK-008**: Phase 5 MCP tools (`mark_recommended`, `mark_rejected`, `get_article_content`, `stack_url`) collapse `ArticleNotFoundError`, `IllegalTransitionError`, and `StaleStateError` into bare `ValueError`, so a recommender agent cannot distinguish "retry on stale-state" from "fatal not-found" without parsing the message string. Acceptable in Phase 1 — Phase 6 should add a stable error-kind discriminator (a `not_found:` / `illegal_transition:` / `stale:` prefix, or a structured error payload) before the MVP acceptance milestone so the contract is machine-readable
- **RISK-009**: Phase 5 MCP tool response shapes are inconsistent across tools — some return envelopes (`list_pending_articles` → `{"items": [...], "current_recommended_count": int}`), some return bare lists that FastMCP wraps as `{"result": [...]}` (`search_articles`, `get_user_history`), some return single-object dicts (`mark_recommended` → `{"id": ..., "to": ...}`). Acceptable in Phase 1 since each tool's shape is pinned by its tests, but Phase 6 should do a normalization pass before the MVP release so the recommender-agent contract is uniform (e.g. always envelope, always include a `kind` discriminator)
- **ASSUMPTION-001**: The user's machine is Apple Silicon + macOS 14+ with Python 3.13 available via `mise`
- **ASSUMPTION-002**: Remote access is reached via a private network such as Tailscale; Phase 1 implements no authentication (NFR-005)
- **ASSUMPTION-003**: Phase 1 does not need Playwright / LLM selector inference / time decay / hybrid prefilter (deferred to PRD §8 Phase 2)

## 8. Related Specifications / Further Reading

- [`docs/prd.md`](../docs/prd.md) — Loose Feeds PRD (parent spec for this plan)
- [`refactor-content-storage-lancedb-1.md`](refactor-content-storage-lancedb-1.md) — introduces PAT-101 (article body colocated in LanceDB) and redefines the orphan-pending window as a cross-store check.
- [trafilatura](https://github.com/adbar/trafilatura) — Content extraction
- [FastMCP](https://github.com/PrefectHQ/fastmcp) — MCP stdio server
- [LanceDB](https://lancedb.github.io/lancedb/) — Vector store
- [BGE-M3](https://huggingface.co/BAAI/bge-m3) — Phase 1 default embedding model (multilingual, 1024-dim)
- [multilingual-e5-base](https://huggingface.co/intfloat/multilingual-e5-base) — Lighter-RAM fallback embedding model
- [oksskolten](https://github.com/babarot/oksskolten) — Reference implementation for non-RSS fallback (used in Phase 2)

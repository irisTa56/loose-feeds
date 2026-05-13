# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

All quality gates run through `mise`:

```sh
mise run pre-commit         # qa:* fan-out (md / lint / fmt / type / secrets / test)
mise run qa:py:test         # pytest only
mise run qa:py:lint         # ruff check
mise run qa:py:fmt          # ruff format --check
mise run qa:py:type         # ty check src
```

`mise run pre-commit` is the absolute completion criterion (CON-004 in [`plan/feature-mvp-1.md`](plan/feature-mvp-1.md)). Do not declare a change finished until it passes.

Single-test invocations go through `uv run` because the venv is uv-managed:

```sh
uv run pytest tests/api/test_app.py::test_lifespan_starts_and_stops_scheduler -q
uv run pytest -k submit -q
uv run pytest --no-cov tests/path/to/file.py    # bypass --cov-fail-under during iteration
```

Two console scripts ship from [`pyproject.toml`](pyproject.toml):

```sh
uv run loose-feeds          # FastAPI + APScheduler on 127.0.0.1:8765
uv run loose-feeds-mcp      # MCP stdio server (blocks waiting for JSON-RPC input)
```

## Architecture

The codebase is split by feature boundary (GUD-001): `ingest`, `embed`, `store`, `api`, `mcp`, `web`, `config`, `scheduler`, `domain`. `domain` owns logic that has to be identical between the HTTP and MCP entry points; everything in `domain/` is callable from both surfaces and must stay free of FastAPI / FastMCP types.

A few load-bearing patterns that are easy to miss reading one file at a time:

- **`Components` bundle** ([`src/loose_feeds/domain/components.py`](src/loose_feeds/domain/components.py)) carries `meta` (SQLite), `vector` (LanceDB), `embedder`, and `http_client` together. Domain functions take `Components` rather than four positional args; tests build a `Components` with fakes.
- **`submit_url` is shared** between `POST /api/articles` and the MCP `submit_url` tool (PAT-002). It inserts user-submitted URLs as `pending` so they flow through the same recommender pass as RSS-ingested rows. Any change to dedupe, fetch, or embed semantics belongs in [`src/loose_feeds/domain/submit.py`](src/loose_feeds/domain/submit.py), not at the boundaries.
- **Site management is HTTP-only.** The HTMX `/sites` page and `/api/sites/*` share the same domain functions: `domain/discover.py` runs SSRF-guarded fetches to surface RSS / Atom / scrape candidates, and `domain/sites.py` is the CRUD layer over `sites.toml`, which remains the on-disk backend with atomic-replace writes (NFR-002). The MCP server no longer exposes `discover_site` / `add_site` / `list_sites` / `delete_site` — site registration is a one-off human activity and is not part of the LLM tool surface.
- **Sites are either feed-backed or scrape-backed** (REQ-304). A `SiteConfig` row sets exactly one of `feed_url` or `index_url`+`article_url_pattern`; `site.kind` (`"feed"` / `"scrape"`) dispatches between [`src/loose_feeds/ingest/rss.py`](src/loose_feeds/ingest/rss.py) and [`src/loose_feeds/ingest/scrape.py`](src/loose_feeds/ingest/scrape.py) in the pipeline loop. Both paths yield the same `FeedEntry`; scrape entries always have `title=None`, `summary=None`, `published_at=None` and rely on `fetch_and_extract` for body text. The scrape ingester deliberately uses `client.get` directly (not the discover-side `_safe_fetch`) — `sites.toml` is trusted configuration; SSRF guards live at the discover / add-site boundary (CON-306).
- **`fetched_at` is the ingest clock, not the article's published date** (REQ-309). [`src/loose_feeds/ingest/pipeline.py`](src/loose_feeds/ingest/pipeline.py) sets `fetched_at = int(time.time())` unconditionally; any future decay implementation reads from `fetched_at`. The source's `published_at` (when RSS / Atom hands it to us) is persisted as a nullable column in `articles` for informational use only — scrape entries always store `NULL` because URL-pattern enumeration cannot derive a publication date.
- **`per_pass_limit` rate-limits backfill across passes, not total ingest** (REQ-305). The pipeline counts only `_Outcome.NEW` against the budget and breaks out of the per-site loop when the count reaches `site.per_pass_limit`; `DUPLICATE` outcomes (already-ingested canonical URLs) do not consume the budget. So a site with 100 entries and `per_pass_limit=20` drains in 5 passes; in steady state where the index has only a handful of new entries, the cap is a no-op. At the HTTP boundary `SiteEntryInput.per_pass_limit` is `int` (no `None`) because TOML cannot represent the unlimited sentinel — `SiteConfig.per_pass_limit: int | None` keeps the in-memory unlimited semantic available for tests. Per-site override via `sites.toml` is the lever for sites whose index page rotates entries quickly enough that B's slower backfill could miss them (see RISK-307).
- **Single state-machine entry point** (PAT-001): all status changes go through `domain/state_machine.py::transition`. The allow-table is four edges (`pending → recommended | rejected` by `recommender`; `recommended → interested | rejected` by `user`). The HTTP layer exposes the two user edges as `POST /api/articles/{id}/interested` and `POST /api/articles/{id}/rejected` and maps `ArticleNotFoundError` / `IllegalTransitionError` / `StaleStateError` to 404/409/409 in `api/transitions.py`; the MCP layer maps the same set to `ValueError` in `mcp/server.py`. If you add a new error class, both mappings need updating.
- **`Status` is a public schema, not just an internal enum** (REQ-006). The `get_user_history` MCP tool and `GET /api/articles?status=…` both type their `status` parameter as the same `Status` Literal, so narrowing `Status` narrows their accepted input — retired values (`stocked` / `archived` / `read`) now return a validation error rather than an empty result.
- **Article id is `SHA-256(canonical_url)[:32]`** (PAT-004). This is what makes dedupe across re-ingest deterministic and what joins LanceDB and SQLite. Do not generate ids any other way.
- **Status lives only in SQLite, never in LanceDB** (PAT-005). Search retrieves `k * 4` candidate ids from LanceDB and post-filters by status against SQLite. Adding `status` to the Lance schema would re-introduce sync drift across every state transition — don't.
- **Article body lives in LanceDB next to its vector** (PAT-101, see [`plan/refactor-content-storage-lancedb-1.md`](plan/refactor-content-storage-lancedb-1.md)). SQLite holds relational metadata, status, history, and summary only. The MCP `get_article_content` tool joins the two stores: SQLite is authoritative for *article existence* (404 on missing row); LanceDB is authoritative for *body availability* (a `None` content is a degraded state — no LanceDB row, or row with NULL content — collapsed by design, never a 404). The startup orphan check redefines "orphan" as a SQLite pending row whose id is not in `vector.list_ids_with_content(...)`. If you change the LanceDB schema, run with a fresh `data_dir` — the store raises `RuntimeError` at startup when an older table lacks the `content` column.
- **`fetch_and_extract` has two modes** ([`src/loose_feeds/ingest/extract.py`](src/loose_feeds/ingest/extract.py)). Default behavior swallows `httpx.HTTPError` and falls back to feed `title + summary` (used by the ingest pipeline, which has feed metadata). The submit flow passes `propagate_http_error=True` so a connect failure surfaces as `SubmitError("fetch failed for ...")` instead of the misleading `no extractable content`. If you add a third caller, decide which mode it needs.
- **`create_app` is two-modal** ([`src/loose_feeds/api/app.py`](src/loose_feeds/api/app.py)). Pass `settings=` for production (lifespan owns component cleanup) or `state=` for tests (fixture owns cleanup). The two are mutually exclusive — `create_app` raises if both are given. `httpx.ASGITransport` does NOT run the lifespan; tests that need to exercise lifespan use `app.router.lifespan_context(app)` directly (see [`tests/api/test_app.py`](tests/api/test_app.py)).
- **`MetadataStore` connection is shared** across the APScheduler ingest thread and FastAPI handlers via `check_same_thread=False`. Per-connection writes serialize through SQLite's lock; do not introduce a second `MetadataStore` instance pointing at the same DB.

## Testing policy

The `qa:py:test` task gates on `--cov-fail-under=80` and `--cov-branch` ([`pyproject.toml`](pyproject.toml)). Treat 80% as a floor, not a target.

What this floor will and will not catch:

- It catches modules that drop to 0% (a missing test file).
- It does NOT catch the pattern this repo has been bitten by: happy-path tests that hit every line, leaving every error / race / mapping branch untested. A REQ- or PAT-tagged behavior with a comment explaining why it exists is exactly the kind of branch the floor will let you skip.

When adding tests, give priority to:

1. **REQ / PAT / RISK-tagged behavior**. Comments in the source cite identifiers from [`plan/feature-mvp-1.md`](plan/feature-mvp-1.md). Each cited behavior should have at least one test that fails if the behavior breaks. Examples already in the suite: REQ-001 conditional GET ([`tests/ingest/test_rss.py`](tests/ingest/test_rss.py)), PAT-002 submit race ([`tests/domain/test_submit.py`](tests/domain/test_submit.py)), PAT-005 orphan vector ([`tests/domain/test_search.py`](tests/domain/test_search.py)).
2. **Error-mapping boundaries**. Every domain exception that gets translated to an HTTP status or an MCP tool error should be exercised end-to-end. Use `fastmcp.exceptions.ToolError` for tool-body errors and `pydantic.ValidationError` for schema-level rejections — never bare `Exception` with `match=`.
3. **Race / concurrency paths**. Reproduce them against real stores when feasible (see the `IntegrityError` test in [`tests/domain/test_submit.py`](tests/domain/test_submit.py): pre-seed the winner row, force `get_by_canonical_url` to miss exactly once, let real SQLite raise the real `IntegrityError`). Scripted fakes that fake both sides of a race tend to pass for the wrong reason.

Conventions that recur in the suite:

- `tests/conftest.py` provides `FakeEmbedder` (deterministic 16-dim vectors hashed from input) and `tmp_metadata_store` / `tmp_vector_store` fixtures. Reuse them rather than rebuilding.
- `filterwarnings = ["error::ResourceWarning"]` is set in [`pyproject.toml`](pyproject.toml). A leaked `httpx.AsyncClient` or sqlite connection fails loudly. Async fixtures must `aclose()` clients explicitly.
- For test fakes, prefer duck-typed classes over subclassing the real store. Subclassing inherits `__init__` side effects (sqlite connect, schema bootstrap) the test does not need. See `_MetaFake` in [`tests/ingest/test_pipeline_errors.py`](tests/ingest/test_pipeline_errors.py).
- Do not mutate `app_state.components.http_client` mid-test. Build a fresh `AppState` / `Components` for failing-transport scenarios.

## Repository conventions

- `pyproject.toml` `[tool.ruff.lint]` extends `["I","UP","B","SIM","N"]`. UP037 (quoted forward refs) fires inside function bodies on Python 3.13 — reorder definitions instead of suppressing.
- `ty` (not mypy) is the type-checker, configured with `root=["src"]`. Test files are not type-checked.
- Markdown is linted by `rumdl`; run `mise run fmt:md` to autofix.
- `gitleaks` scans the staged set on every commit via `qa:secrets`.
- `lychee` link-checks the repo but is intentionally outside `qa:*` (network-bound). Run `mise run check:links` manually before docs-heavy PRs.
- Embeddings go through the Voyage AI API. `VOYAGE_API_KEY` (or `LOOSE_FEEDS_VOYAGE_API_KEY`) must be set or `build_embedder` raises at startup. Defaults: `voyage_embed_model="voyage-3"`, `voyage_embed_dim=1024`. The dim is fixed at construction time (no API round-trip on startup) and must match what `LanceVectorStore` was created with — changing it requires a `data_dir` wipe. See [`plan/feature-voyage-embedder-1.md`](plan/feature-voyage-embedder-1.md).
- After pulling a change that touches the LanceDB schema, wipe the local data directory before the next run: `rm -rf "$LOOSE_FEEDS_DATA_DIR"` (defaulting to `~/Library/Application Support/loose-feeds/` on macOS). The store raises `RuntimeError` at startup if it opens a pre-migration table — the wipe is the supported fix while the project is pre-Phase-1. Migration note: the Voyage cutover changes the vector space, so first-run after upgrade requires the same wipe. The same applies to SQLite schema changes: this plan adds `published_at` to the `articles` table, and `MetadataStore.__init__` raises at startup when the column is missing — the wipe is the supported fix.

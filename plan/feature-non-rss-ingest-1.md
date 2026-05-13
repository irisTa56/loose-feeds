---
goal: Extend ingest to cover sites without a declared RSS feed via two new discovery layers (typical-path probing for hidden RSS, and URL-pattern scraping of blog index pages); decouple decay from per-article `published_at`; remove site-management MCP tools.
version: 1.0
date_created: 2026-05-13
owner: irisTa56
status: 'Planned'
tags: ['feature', 'ingest', 'discovery', 'sites', 'scope-change']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

Today Loose Feeds can only subscribe to sites that publish an RSS / Atom feed *and* declare it via `<link rel="alternate">`. Several blogs the user wants to follow fall outside this surface:

- Sites with no RSS at all (e.g., `mem0.ai/blog`, `memvid.com/blog`, `nosana.com/blog`, `terramate.io/rethinking-iac`, `vast.ai/blog`, `daft.ai/blog`, `meilisearch.com/blog`, `thundercompute.com/blog`).
- Sites whose RSS lives at a conventional path but is not declared in the HTML head (e.g., `lancedb.com/blog/rss.xml` — currently invisible to discovery).
- Sites that ship a broken RSS while the human-facing index still works (e.g., `pathway.com/rss.xml` returns an empty channel; `influxdata.com/feed.xml` is declared but 404).

A probe experiment under [experiments/probe_non_rss.py](../experiments/probe_non_rss.py) measured 12 candidate sites:

- 10 expose article links in raw HTML at the blog index page, each identifiable by a single dominant URL pattern (`/blog/<slug>$` and variants). These are the Tier-1 targets.
- 1 site (`vast.ai`) has two co-existing patterns (`/article/<slug>` and `/blog/<slug>`); the proposed single-cluster algorithm will cover only the dominant one — Phase 1 accepts partial coverage rather than introducing multi-cluster support (see ALT-306).
- 2 sites (`cube.dev`, `pathway.com`) ship CSR-only index pages that return no article links to a plain `httpx` fetch. These are deferred to `feature-non-rss-js-rendered-1.md` (stub).

This plan delivers two additions to [`discover.py`](../src/loose_feeds/domain/discover.py) (typical-path probing for hidden RSS; URL-pattern scrape detection for non-RSS sites), a new scrape-based ingest path that reuses the existing `FeedEntry` shape, and a sites.toml schema extension that lets a site be backed by either `feed_url` or `index_url + article_url_pattern`. Sites for which neither layer yields entries are rejected at registration time with an actionable error, so the user never silently ends up with a site that produces zero articles.

Two adjacent decisions are folded in to avoid a second round of churn.

The first is about `published_at`. It becomes purely informational metadata, populated only when the source format hands it to us (RSS, occasional `<meta>` / JSON-LD picked up incidentally by trafilatura). It is no longer the basis for time decay; the recency clock is `fetched_at`, set unconditionally to ingestion time. This removes the requirement to mine per-article publication timestamps from scraped HTML — a class of fragility we do not want to take on.

The second is unrelated to discovery but lands in the same plan because it touches the same files: the four site-management MCP tools (`discover_site`, `add_site`, `list_sites`, `delete_site`) are removed. RSS / scrape registration is a one-off human activity; the LLM has no reason to drive it, and removing the surface halves the cost of every future change to discovery semantics under PAT-002. `submit_url` remains.

## 1. Requirements & Constraints

- **REQ-301**: `discover.py` MUST attempt typical RSS / Atom paths (e.g., `/feed.xml`, `/rss.xml`, `/atom.xml`, `/index.xml`, and the same set under the directory portion of the input URL) when no prior layer has produced a *validated* candidate (PAT-301). "Validated" means `_validate_candidate` returned a non-`None` result. This catches both (a) sites whose RSS exists but is not declared in HTML head (verified case: `lancedb.com/blog/rss.xml`) and (b) sites whose declared `<link rel="alternate">` points to a broken URL (verified case: `influxdata.com/feed.xml` 404).
- **REQ-302**: When typical-path probing also yields no validated candidate, `discover.py` MUST fetch the input URL, treat it as an index page, cluster all in-host `<a href>` paths by path-skeleton (replacing the final segment with `<slug>`), and emit the dominant cluster as a non-RSS `DiscoveryCandidate` if the cluster size is `>= 5`.
- **REQ-303**: Every `DiscoveryCandidate` (RSS, Atom, or scrape) MUST carry a `sample_urls: tuple[str, ...]` field with up to 5 representative article URLs so the user can click through and verify the match before persisting the site.
- **REQ-303a**: `discover_site` MUST accept the user-supplied URL as-given and MUST NOT crawl the site to locate a different index page. The caller is responsible for passing an index URL (e.g., `https://mem0.ai/blog`, not `https://mem0.ai`). Passing a non-index URL is a user error that surfaces via low cluster sizes and inappropriate sample URLs; the operator can spot it before accepting (REQ-303).
- **REQ-304**: `SiteConfig` ([src/loose_feeds/config/sites.py](../src/loose_feeds/config/sites.py)) MUST accept either of two mutually exclusive shapes:
  - feed-backed: `feed_url` set, `index_url` and `article_url_pattern` empty / null
  - scrape-backed: `index_url` and `article_url_pattern` set, `feed_url` empty / null
- **REQ-305**: `SiteConfig` MUST gain an optional `initial_limit: int | None = 20` field. On the first ingest pass for a site (i.e., when SQLite has zero articles with that `source_id`), the pipeline takes at most `initial_limit` newest-looking entries; `None` disables the cap. Subsequent passes are uncapped.
- **REQ-306**: The ingest pipeline ([src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py)) MUST route per site: feed-backed sites continue through `fetch_feed`; scrape-backed sites go through a new `fetch_scrape(site, store, client) -> list[FeedEntry]` that emits the same `FeedEntry` dataclass so downstream code is unchanged.
- **REQ-307**: Registration (`POST /api/sites/discover` + `POST /api/sites`) MUST refuse to persist a site when neither RSS probing nor URL-pattern scraping produces at least 1 candidate entry. The HTTP response MUST distinguish "site needs JS rendering" (no `<a href>` matched the pattern but the index page returned HTML) from "site unreachable" (transport failure).
- **REQ-307a**: When more than one validated candidate is available at the same discovery layer (e.g., a site declares two `<link rel="alternate">` URLs, or typical-path probing returns multiple working feeds), `discover_site` MUST return all of them in the response so the operator picks one. Order is preserved from the layer's enumeration order. Tie-breaking between layers does not apply because layers are tried sequentially (PAT-301).
- **REQ-307b**: `DiscoveryCandidate.feed_type` is widened from `"rss" | "atom"` to `"rss" | "atom" | "scrape"`. This is an externally visible change to `POST /api/sites/discover` response bodies; any client that switches on `feed_type` MUST handle the new value. Within the project the only consumer is the HTMX `/sites` page, which is updated in Phase 6.
- **REQ-308**: `published_at` on stored articles MUST become optional metadata. The SQLite `articles` table gains a nullable `published_at INTEGER` column (added directly to the `SCHEMA` string in [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py); see CON-305 for the migration story). The ingest pipeline writes it only when `FeedEntry.published_at is not None`. Nothing in the recommender or UI reads it for ranking. The column is reserved for future "sort by publication date" UI features; if such a feature later surfaces it via `get_user_history` (MCP) or `GET /api/articles`, that is a deliberate public-schema change at that point, not a side effect of this plan.
- **REQ-309**: The ingest pipeline MUST set `fetched_at = int(time.time())` unconditionally for every newly inserted article. The current behavior at [pipeline.py:117](../src/loose_feeds/ingest/pipeline.py#L117) (`fetched_at = entry.published_at if entry.published_at is not None else int(time.time())`) is replaced. This decouples decay from the article's claimed publication date and removes the requirement to derive `published_at` from scraped HTML.
- **REQ-310**: The MCP server MUST drop the four site-management tools (`discover_site`, `add_site`, `list_sites`, `delete_site`). `submit_url` remains.
- **NFR-301**: All new outbound HTTP calls performed at registration time (typical-path probing, index-page scraping, sample-URL validation) MUST go through [`_safe_fetch`](../src/loose_feeds/domain/discover.py) so SSRF mitigation (SEC-001) is uniform. `_safe_fetch` already raises `UnsafeURLError` on private-address redirects; the existing `asyncio.gather(..., return_exceptions=True)` path in `discover_site` continues to absorb both `UnreachableURLError` and `UnsafeURLError` as dropped candidates, by design. The ingest-time fetch in `fetch_scrape` deliberately does NOT use `_safe_fetch` (see CON-306).
- **NFR-302**: Typical-path probing for a single discovery call MUST issue probes in parallel via `asyncio.gather` and MUST cap the total path-probe count at 12 to keep registration latency under `~3s` on a healthy network. The current spec (6 suffixes × 2 bases = 12) leaves no slack; raising the suffix count requires raising the cap.
- **CON-301**: Phase 1 does NOT include Playwright or any headless-browser dependency. Sites whose index page returns no matching `<a href>` to plain `httpx` are rejected at registration; Phase 2 (`feature-non-rss-js-rendered-1.md`) will lift this.
- **CON-302**: The full `mise run pre-commit` gate MUST pass, including `--cov-fail-under=80` and `--cov-branch` (CON-004 in [feature-mvp-1.md](feature-mvp-1.md)).
- **CON-303**: `sites.toml` MUST remain backward-compatible. Existing rows with only `feed_url` continue to load as feed-backed sites without edits. Loader changes are additive.
- **CON-304**: No CSS-selector based extraction is added in this plan. The scrape path uses URL-pattern matching only. Selector inference (PRD §5.1 stages 2-3) is out of scope.
- **CON-305**: The `published_at` column is added to the SQLite `SCHEMA` string directly. No in-place migration is implemented. This is consistent with how the project handles schema changes pre-Phase-1 (the LanceDB `content` column and the Voyage cutover both required a `data_dir` wipe; see CLAUDE.md). Operators upgrading past this plan MUST `rm -rf "$LOOSE_FEEDS_DATA_DIR"`. The CLAUDE.md upgrade note is updated by TASK-325b.
- **CON-306**: `fetch_scrape` (ingest path) deliberately uses `client.get` directly rather than `_safe_fetch`. Rationale: ingest reads `index_url` from `sites.toml`, which is treated as trusted configuration. SSRF guards apply at the boundary where the URL enters the system (the discover / add-site path). If `sites.toml` is hand-edited to contain an internal URL the SSRF guard does not catch that, just as it does not catch a malicious `feed_url`. Both paths share this trust model.
- **PAT-301**: Discovery follows a strict fallback order: (a) input URL parsed as feed, (b) `<link rel="alternate">` in HTML, (c) typical-path probing, (d) URL-pattern scrape of the index page, (e) reject. **Layer N is attempted only if layer N-1 yielded zero VALIDATED candidates** (i.e., `_validate_candidate` returned a non-`None` result for at least one URL). "Enumerated but all-invalid" counts as zero — this is what lets `influxdata.com` (declared `<link rel="alternate">` pointing to a 404) fall through into the scrape branch. A site whose declared RSS validates with `entry_count >= 1` short-circuits at layer (b) even if its entries are stale; recovery from a stale-but-non-empty declared RSS is out of scope (see RISK-306).
- **PAT-302**: `FeedEntry` ([src/loose_feeds/ingest/rss.py](../src/loose_feeds/ingest/rss.py)) is the common interface for both ingest paths. The scrape path constructs `FeedEntry` instances with `published_at=None`, `title=None`, `summary=None`; trafilatura supplies the real text in the existing `fetch_and_extract` step.
- **GUD-301**: URL-pattern detection uses path-segment clustering, not LLM inference. Cluster key: drop the last segment, replace with `<slug>`. Dominant cluster wins. Tie-break by URL count desc, then by lexicographic path. This is the cheapest robust signal that worked on 10/13 sites in the scratch experiment.
- **GUD-302**: When a site is registered with `initial_limit`, the scrape path emits entries in DOM order (top of page first) and the cap applies after URL-pattern filtering. RSS-backed sites already emit feed-order entries from feedparser; the same cap applies.

## 2. Implementation Steps

### Implementation Phase 1 — Discovery: typical-path probing + sample URLs

- GOAL-301: Extend `discover.py` to find hidden RSS feeds at conventional paths and to surface representative URLs to the caller.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-301 | In [src/loose_feeds/domain/discover.py](../src/loose_feeds/domain/discover.py), add a module-level constant `_TYPICAL_FEED_SUFFIXES = ("feed.xml", "rss.xml", "atom.xml", "index.xml", "feed", "rss")`. Implement `def _typical_path_candidates(source_url: str) -> list[str]` that returns absolute URLs by joining each suffix against (a) the host root and (b) the directory portion of `source_url` (e.g., for `https://www.lancedb.com/blog` the directory is `https://www.lancedb.com/blog/`). Deduplicate while preserving order. Cap output at 12 URLs (NFR-302). | | |
| TASK-302 | In `discover_site`, refactor the candidate-collection control flow so each discovery layer is gated on the validation result of the previous layer, not on its enumeration result. Concretely: after the existing `<link rel="alternate">` extraction produces `unique_seed`, run `asyncio.gather` over `_validate_candidate(...)` for those URLs first; if the resulting validated list is empty, run a second `gather` over the typical-path candidates from TASK-301 (with `declared_type=None`). This is the structural change that makes `influxdata.com` (declared-but-broken alternate link) fall through to typical paths. The existing `_validate_candidate` already drops non-feed responses (200 HTML, 404, parse error). | | |
| TASK-303 | Extend `DiscoveryCandidate` with `sample_urls: tuple[str, ...]`. Update `_validate_candidate` to return up to 5 entry URLs from `parsed.entries[:5]` (using `entry.link`); thread them through to the `DiscoveryCandidate(...)` construction in `discover_site`. Stable anchor: the `_validate_candidate` definition near the dataclass declarations in `discover.py`. | | |
| TASK-304 | Add tests in `tests/domain/test_discover.py`: (a) typical-path probe finds a feed when alternate-links are absent; (b) typical-path probe also fires when alternate-links are declared but all fail validation (REQ-301 (b) — `influxdata` scenario); (c) typical-path probe does NOT fire when at least one alternate-link validates successfully; (d) `sample_urls` is populated and capped at 5. Use `httpx.MockTransport` for deterministic fixtures. | | |

### Implementation Phase 2 — Discovery: URL-pattern scrape detection

- GOAL-302: Add a third fallback that surfaces non-RSS sites as scrape-backed candidates with auto-discovered URL patterns.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-305 | Widen `DiscoveryCandidate.feed_type` from `"rss"` / `"atom"` to also allow `"scrape"`. Update the inline comment in `discover.py` documenting the field. Add new fields: `article_url_pattern: str = ""` (scrape only; empty for RSS/Atom), `index_url: str = ""` (scrape only; empty for RSS/Atom). For scrape candidates `feed_url` is the empty string. The widening is externally visible (REQ-307b). | | |
| TASK-306 | In `discover.py`, add `def _cluster_link_patterns(html: str, base_url: str) -> list[tuple[str, list[str]]]` that parses HTML with `selectolax.HTMLParser`, extracts all in-host `<a href>`, normalizes to absolute URLs, drops query and fragment, derives a cluster key by replacing **only the final non-empty path segment** with the literal token `<slug>` (e.g., `/blog/foo` -> `/blog/<slug>`; `/blog/category/ai` -> `/blog/category/<slug>`; clusters with multiple slug positions are impossible by construction). Return clusters sorted by `len(urls) desc, key asc`. Skip clusters with `len(urls) < 5`. | | |
| TASK-307 | In `discover_site`, after typical-path probing also fails to produce validated candidates, call `_cluster_link_patterns` on the originally fetched body (the variable holding the index page HTML in `discover_site`). If the dominant cluster has `>= 5` URLs, derive a regex from its key by the following deterministic rule: split the key on `/`, for each non-empty segment emit either `re.escape(segment)` (literal) or `[^/]+` (when the segment is the literal token `<slug>`), join with `/`, prefix with `^/`, suffix with `/?$`. Example: key `/blog/<slug>` produces `^/blog/[^/]+/?$`. Append a single scrape `DiscoveryCandidate(feed_url="", feed_type="scrape", index_url=final_url, article_url_pattern=<regex>, entry_count=len(cluster_urls), sample_urls=tuple(cluster_urls[:5]), title=html_title or host, suggested_id=_slugify_host(host), suggested_name=html_title or host)`. Tie-handling: `_cluster_link_patterns` already sorts deterministically by `(len desc, key asc)`, so the dominant cluster is unique. | | |
| TASK-308 | Define `class DiscoveryRejection(DiscoveryError)` with `reason: Literal["needs_js", "unreachable", "no_articles"]`. After the scrape branch, if still no candidates AND the index page returned 2xx with non-empty HTML AND `_cluster_link_patterns` returned nothing usable, raise `DiscoveryRejection(reason="needs_js", ...)`. If the index fetch failed earlier the existing `UnreachableURLError` already covers it; map it through. | | |
| TASK-309 | Update [src/loose_feeds/api/sites.py](../src/loose_feeds/api/sites.py) to map `DiscoveryRejection(reason="needs_js")` to HTTP 422 with a body like `{"error": "needs_js_rendering", "message": "This site requires JavaScript rendering to enumerate articles. Not supported in the current version."}`. `UnreachableURLError` continues to map as today. Update `DiscoveryCandidateOut` (response model in `api/sites.py`) to expose the new `feed_type="scrape"` value plus `index_url` and `article_url_pattern` (REQ-307b). | | |
| TASK-310 | Add tests in `tests/domain/test_discover.py`: (a) URL-pattern detection on a fixture HTML body modeled on `mem0.ai/blog` (60 `/blog/<slug>` links, mixed nav links); (b) cluster threshold rejects a body with 4 matching links (`needs_js`); (c) sample URLs are the first 5 in DOM order; (d) the suggested regex compiles and re-matches its own samples; (e) regex synthesis with a deeper key (e.g., `/blog/category/<slug>`) produces `^/blog/category/[^/]+/?$` and excludes `/blog/foo`. | | |

### Implementation Phase 3 — sites.toml schema extension

- GOAL-303: Persist scrape-backed sites without breaking existing feed-backed entries.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-311 | In [src/loose_feeds/config/sites.py](../src/loose_feeds/config/sites.py), extend `SiteConfig` with three optional fields: `index_url: str = ""`, `article_url_pattern: str = ""`, `initial_limit: int \| None = 20`. Keep `feed_url: str` (no default; required for feed sites but loader allows empty). Add a `@property kind(self) -> Literal["feed", "scrape"]` that returns `"scrape"` if `article_url_pattern` is set, else `"feed"`. | | |
| TASK-312 | Update `load_sites` to: (a) read the three new fields with defaults; (b) reject entries where neither `feed_url` nor `article_url_pattern` is set (log and skip); (c) reject entries where both are set (log and skip — ambiguous). Existing rows continue to load unchanged. | | |
| TASK-313 | Update [src/loose_feeds/api/sites.py](../src/loose_feeds/api/sites.py) `POST /api/sites` to accept the scrape shape (`index_url`, `article_url_pattern`, optional `initial_limit`). The HTMX `/ui/sites/add` form gains the same fields, hidden by default and revealed when the chosen `DiscoveryCandidate.feed_type == "scrape"`. | | |
| TASK-314 | Add tests: (a) `sites.toml` with mixed feed + scrape rows loads both correctly; (b) malformed row (both `feed_url` and `article_url_pattern`) is skipped with a log; (c) malformed row (neither set) is skipped with a log; (d) round-trip add via `POST /api/sites` then read via `load_sites` for both kinds. | | |

### Implementation Phase 4 — Scrape ingester + pipeline routing

- GOAL-304: Add a scrape-based ingester that produces `FeedEntry` instances, and route the pipeline by site kind.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-315 | Create `src/loose_feeds/ingest/scrape.py` with `async def fetch_scrape(site: SiteConfig, store: MetadataStore, *, client: httpx.AsyncClient) -> list[FeedEntry]`. Fetch `site.index_url` via plain `client.get` (NOT `_safe_fetch` — that lives in `discover` for registration-time guard; ingest already runs from a trusted config). Parse HTML with `selectolax`. Apply `re.compile(site.article_url_pattern).search` to each in-host `<a href>` path. Construct `FeedEntry(site_id=site.id, url=absolute_url, title=None, summary=None, published_at=None)` for each match. Preserve DOM order. Deduplicate by absolute URL. | | |
| TASK-316 | In [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py), inside `run_ingest`'s site loop, dispatch on `site.kind`: `"feed"` -> existing `fetch_feed`, `"scrape"` -> new `fetch_scrape`. The rest of the loop body (`_process_entry`) is unchanged because both paths yield `FeedEntry`. | | |
| TASK-317 | Change [pipeline.py:117](../src/loose_feeds/ingest/pipeline.py#L117) from `fetched_at = entry.published_at if entry.published_at is not None else int(time.time())` to `fetched_at = int(time.time())` (REQ-309). | | |
| TASK-318 | Add `published_at` persistence: add `published_at INTEGER` (nullable) to the `articles` table inside the `SCHEMA` string in [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py). No `ALTER TABLE` / `PRAGMA table_info` migration is introduced; the project's convention pre-Phase-1 is to require a `data_dir` wipe on schema changes, consistent with the LanceDB `content` column and the Voyage embedder cutover (see CON-305 and CLAUDE.md). Extend `MetadataStore.insert_article` to accept `published_at: int \| None = None` and persist it. Add a startup-time check that raises `RuntimeError` with an actionable message if the `articles` table is opened without the `published_at` column, mirroring the LanceDB pattern (CLAUDE.md "The store raises `RuntimeError` at startup when an older table lacks the `content` column"). | | |
| TASK-319 | In `_process_entry`, pass `published_at=entry.published_at` through to `_safe_insert` -> `meta.insert_article`. For scrape entries this is always `None`; for feed entries it is whatever `feedparser` parsed. | | |
| TASK-320 | Implement the `initial_limit` cap (REQ-305) in `_process_entry` orchestration: before the per-entry loop in `run_ingest`, query `meta.count_articles_for_source(site.id)` (new method; thin wrapper over `SELECT COUNT(1) FROM articles WHERE source_id = ?`). If the count is 0 and `site.initial_limit is not None`, slice `entries[: site.initial_limit]`. Otherwise process all entries. Log the cap when it fires. | | |
| TASK-321 | Add tests in `tests/ingest/test_scrape.py`: (a) `fetch_scrape` returns the expected `FeedEntry` shape from a fixture HTML body; (b) regex anchored to `^/blog/[^/]+/?$` excludes `/blog/category/foo`; (c) DOM order is preserved; (d) duplicates collapse. Add tests in `tests/ingest/test_pipeline.py` for routing and `initial_limit` (e.g., 30 entries available, `initial_limit=20`, first ingest persists 20, second ingest persists the remaining 10 if they are still on the page). | | |

### Implementation Phase 5 — Remove site-management MCP tools

- GOAL-305: Drop `discover_site`, `add_site`, `list_sites`, `delete_site` from the MCP surface.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-322 | In [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py), remove the entire site-management surface. Concretely: (a) the four `@mcp.tool` registrations (`discover_site_tool`, `add_site_tool`, `list_sites_tool`, `delete_site_tool`); (b) the four `*_impl` functions (`discover_site_impl`, `add_site_impl`, `list_sites_impl`, `delete_site_impl`); (c) the `_site_to_dict` helper; (d) all imports that become unused as a result — `discover_site as discover_site_domain`, `SiteAlreadyExistsError`, `SiteEntryInput`, `SiteNotFoundError`, `add_site as add_site_domain`, `delete_site as delete_site_domain`, `list_sites as list_sites_domain`, plus any `SiteConfig` / `UnsafeURLError` / `UnreachableURLError` / `DiscoveryError` / `ValidationError` imports that are referenced only by the removed code (verify by `ruff check` post-edit). The `domain/discover.py` and `domain/sites.py` modules stay — they are still used by HTTP. | | |
| TASK-323 | Remove the four corresponding rows from the table in [docs/prd.md](../docs/prd.md) §5.4 (MCP server). Update the surrounding prose in §5.4 if it references "site management" as part of the MCP surface. | | |
| TASK-324 | Delete the MCP-side tests for the four tools (e.g., entries in `tests/mcp/test_server.py` referencing those tool names). Update any "MCP/HTTP equivalence" test that asserted parallel surfaces — PAT-002 no longer applies to site management. | | |
| TASK-325 | Rewrite the "Site management is shared" bullet in [CLAUDE.md](../CLAUDE.md) (currently at line 42). Specifically: (a) drop the MCP tool names from the opening sentence; (b) drop the closing sentence about updating the MCP mapping in `mcp/server.py` (`map_site_error` parallel) because that mapping no longer exists; (c) keep the description of `domain/discover.py` / `domain/sites.py` / `sites.toml` because those modules are still active. The PAT-002 reference within the bullet should be removed entirely (PAT-002 still holds for `submit_url`, documented elsewhere in CLAUDE.md). | | |
| TASK-325b | Update the "After pulling a change that touches the LanceDB schema" paragraph in [CLAUDE.md](../CLAUDE.md) to also cover SQLite schema changes — add a parallel sentence noting that this plan introduces `published_at` and the same `rm -rf "$LOOSE_FEEDS_DATA_DIR"` step applies (CON-305). | | |

### Implementation Phase 6 — UI + documentation

- GOAL-306: Update the HTMX sites page to surface scrape candidates with samples, and update PRD / plan stubs.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-326 | In the HTMX `/sites` page template ([src/loose_feeds/web/templates/sites.html](../src/loose_feeds/web/templates/sites.html) or equivalent — verify exact path during implementation), render each `DiscoveryCandidate` with: kind label (`RSS` / `Atom` / `Scrape`), `entry_count`, and a collapsible list of `sample_urls` rendered as clickable `<a target="_blank">` links so the user can verify before accepting. | | |
| TASK-327 | When `POST /api/sites/discover` returns a `needs_js_rendering` 422, render an error panel in the HTMX response with the message text from TASK-309. | | |
| TASK-328 | Update [docs/prd.md](../docs/prd.md) §5.1 "Non-RSS 3-stage fallback": replace with a section titled "Discovery layers" listing the four layers from PAT-301 in order. Explicitly state that JS-rendered index pages are deferred to `feature-non-rss-js-rendered-1.md` and that the mechanism (in-house headless rendering vs. delegation to an external agent vs. hybrid) is undecided at the time of this plan. Note that `published_at` is informational and that decay uses `fetched_at` (cross-reference §5.2). | | |
| TASK-329 | Create `plan/feature-non-rss-js-rendered-1.md` as a status=`Planned` stub. Include: (a) the two known JS-rendered sites (cube.dev, pathway.com); (b) the candidate solution shapes — A: in-house headless-browser rendering (e.g., Playwright), B: delegate enumeration to an external agent that posts to `submit_url`, C: hybrid; (c) per-option open design questions; (d) out-of-scope items inherited from this plan. The filename and title MUST NOT presuppose a specific mechanism — the choice is part of what the Phase 2 plan decides. After creating the stub, convert the six forward references to it in this plan from bare-code-span (`` `feature-non-rss-js-rendered-1.md` ``) back to markdown links (`[feature-non-rss-js-rendered-1.md](feature-non-rss-js-rendered-1.md)`) — they were de-linkified at plan-authoring time because rumdl MD057 rejects relative links to untracked files. | | |
| TASK-330 | Run `mise run pre-commit` and confirm green. Run `mise run check:links` (manual, network-bound) to verify PRD cross-references resolve. | | |

## 3. Alternatives

- **ALT-301**: Delegate non-RSS enumeration to an external agent (e.g., Claude Cowork) that POSTs individual URLs to `submit_url`. Rejected because (a) it pushes recurring LLM cost onto every ingest cycle for every site, while internal URL-pattern detection is a one-time inference per site; (b) it loses per-site identity (`source_id` becomes ambiguous, half-life cannot be applied), or it requires extending `submit_url` to carry a logical site id — at which point we have the same schema work as Phase 3 here but split across two systems.
- **ALT-302**: CSS-selector based enumeration (PRD §5.1 stage 2) instead of URL-pattern. Rejected for Phase 1 because the scratch experiment showed URL pattern alone covered 10/10 of the non-JS sites cleanly, and CSS selectors are more brittle under site redesigns. CSS selectors can be added later as a sibling fallback if a real site appears where URL pattern fails but selectors would succeed.
- **ALT-303**: LLM-inferred selectors (PRD §5.1 stage 3) written back to `sites.toml`. Rejected for Phase 1 because none of the surveyed sites needed it; adding an LLM round-trip to discovery for a population we cannot demonstrate slows down the path we *did* validate.
- **ALT-304**: JSON Feed parser for sites like `surrealdb.com/api/feed`. Rejected because the same site's `/blog` HTML enumerates cleanly via URL pattern, so no new format support is needed. Revisit only if a site appears that has JSON Feed but no scrape-able index.
- **ALT-305**: Keep `published_at` as the basis for `fetched_at` (current behavior) and extract `<meta property="article:published_time">` / JSON-LD per article to support scraped sites. Rejected because it adds a fragile extraction step to every article fetch for one downstream use (decay), when changing the decay basis to ingestion time removes the requirement entirely. The information is still preserved when the source format hands it to us (REQ-308).
- **ALT-306**: Multi-cluster URL-pattern detection (emit up to N scrape candidates per site so a site like `vast.ai` with both `/article/<slug>` and `/blog/<slug>` can register both). Rejected for Phase 1 because (a) only 1 of 13 surveyed sites benefits, (b) the operator can register the site twice with different `article_url_pattern` regexes today if both paths matter, (c) it introduces a 1-site-to-N-`SiteConfig` mapping that complicates dedupe accounting (each `SiteConfig` has its own `source_id` and `initial_limit`). Revisit if more sites with this shape appear.
- **ALT-307**: Introduce a SQLite `ALTER TABLE ADD COLUMN` migration pattern for the `published_at` column instead of requiring a `data_dir` wipe. Rejected because (a) no migration pattern exists in the codebase yet — adopting one for a single column is premature; (b) the project's pre-Phase-1 convention is "wipe on schema change" (LanceDB `content` column, Voyage cutover), and consistency with that convention has higher near-term value than zero-downtime upgrades for a single-user PoC.

## 4. Dependencies

- **DEP-301**: `selectolax` (already a runtime dependency, used in `discover.py`). No new dependency for HTML parsing in the scrape path.
- **DEP-302**: `feedparser` (already a runtime dependency). Used by the typical-path probe via the existing `_validate_candidate`.
- **DEP-303**: No new third-party packages.

## 5. Files

- **FILE-301**: [src/loose_feeds/domain/discover.py](../src/loose_feeds/domain/discover.py) — typical-path probing (TASK-301, TASK-302), URL-pattern clustering (TASK-306, TASK-307), `DiscoveryCandidate` extension (TASK-303, TASK-305), rejection class (TASK-308).
- **FILE-302**: [src/loose_feeds/config/sites.py](../src/loose_feeds/config/sites.py) — `SiteConfig` schema extension and loader updates (TASK-311, TASK-312).
- **FILE-303**: `src/loose_feeds/ingest/scrape.py` — new module, scrape ingester (TASK-315).
- **FILE-304**: [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) — routing, `fetched_at` change, `published_at` plumbing, `initial_limit` (TASK-316, TASK-317, TASK-319, TASK-320).
- **FILE-305**: [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py) — `published_at` column migration, `count_articles_for_source` helper (TASK-318, TASK-320).
- **FILE-306**: [src/loose_feeds/api/sites.py](../src/loose_feeds/api/sites.py) — scrape payload accept, rejection mapping (TASK-309, TASK-313).
- **FILE-307**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — drop 4 tools (TASK-322).
- **FILE-308**: HTMX sites template (TASK-326, TASK-327).
- **FILE-309**: [docs/prd.md](../docs/prd.md) — §5.1 rewrite, §5.4 tool table edit (TASK-323, TASK-328).
- **FILE-310**: `plan/feature-non-rss-js-rendered-1.md` — new stub (TASK-329).
- **FILE-311**: [CLAUDE.md](../CLAUDE.md) — site management bullet update (TASK-325).

## 6. Testing

- **TEST-301**: `tests/domain/test_discover.py` — typical-path probe finds RSS when alternate-link is absent (mirrors `lancedb.com/blog/rss.xml`).
- **TEST-302**: `tests/domain/test_discover.py` — typical-path probe does NOT run when alternate-link already produced candidates (no extra requests).
- **TEST-303**: `tests/domain/test_discover.py` — `sample_urls` populated and capped at 5 for both RSS and scrape candidates.
- **TEST-304**: `tests/domain/test_discover.py` — URL-pattern clustering on a fixture body modeled on the `mem0.ai/blog` scratch result (60 `/blog/<slug>` links plus nav).
- **TEST-305**: `tests/domain/test_discover.py` — `DiscoveryRejection(reason="needs_js")` raised when the index page has HTML but no qualifying cluster.
- **TEST-306**: `tests/api/test_sites.py` — `POST /api/sites/discover` returns 422 with `needs_js_rendering` body for the same case.
- **TEST-307**: `tests/config/test_sites.py` — mixed feed + scrape `sites.toml` loads both rows; malformed rows are skipped with logs.
- **TEST-308**: `tests/ingest/test_scrape.py` — `fetch_scrape` returns `FeedEntry` instances in DOM order, deduplicated, regex-filtered.
- **TEST-309**: `tests/ingest/test_pipeline.py` — pipeline routes by `site.kind`; scrape rows produce articles end-to-end with `published_at=NULL`, feed rows preserve `published_at`.
- **TEST-310**: `tests/ingest/test_pipeline.py` — `fetched_at` equals "now" within a tolerance for both kinds (REQ-309).
- **TEST-311**: `tests/ingest/test_pipeline.py` — `initial_limit=20` caps first ingest at 20; second ingest with the same 30 entries persists the remaining 10 (relies on PAT-004 dedupe and `count_articles_for_source`).
- **TEST-312**: `tests/mcp/test_server.py` — the four removed tools are absent from the server's tool listing.
- **TEST-313**: `tests/store/test_sqlite.py` — fresh `MetadataStore` initialization creates the `articles` table with the `published_at` column; opening a database that lacks the column raises `RuntimeError` at startup (TASK-318).
- **TEST-314**: `tests/mcp/test_server.py` — confirm `ruff` post-edit reports no unused-import warnings on `mcp/server.py` (covered by `mise run qa:py:lint` in pre-commit, but listed here as a load-bearing check tied to TASK-322 (d)).

## 7. Risks & Assumptions

- **RISK-301**: URL-pattern detection produces false positives — non-article pages (SEO landing, category indexes) sharing the same path shape get persisted as articles. Mitigation: `sample_urls` displayed at registration time lets the user spot this before accepting; `initial_limit=20` bounds the blast radius. Additional sub-risk: a user who passes a site apex (e.g., `https://mem0.ai`) instead of the blog index will get a cluster dominated by whatever path family is most linked on the homepage (often `/docs/<slug>`), and `sample_urls` is what surfaces the mistake — REQ-303a documents that this is by design.
- **RISK-302**: A site redesign that changes URL structure silently breaks ingest for the affected `SiteConfig`. Mitigation: the ingest job already logs `fetched_entries` per site (existing log line in `run_ingest`); zero-entry runs are visible in logs but not surfaced in the UI. Out of scope; deferred to a future site-health plan.
- **RISK-303**: The switch to `fetched_at = now` shifts the time-decay basis for any future decay implementation. Existing rows already have a `fetched_at` value (their original `published_at` or ingest time fallback) and will not be retroactively updated. Mitigation: this is forward-compatible because Phase 1 of PRD §5.2 specifies no pre-filtering / no decay, so no live decay computation depends on the old basis at the moment of cutover. The required `data_dir` wipe (CON-305) also eliminates the issue in practice because there are no pre-existing rows after upgrade.
- **RISK-304**: Typical-path probing on 12 URLs per discovery call could be perceived as scanning on sites that watch their logs. Mitigation: requests are GETs to well-known feed paths (legitimate behavior for any RSS reader), rate is bounded by user-initiated discovery (not on every ingest), and the cap of 12 paths is conservative.
- **RISK-305**: `selectolax`-parsed `<a href>` attribute resolution may differ subtly from `BeautifulSoup` (used in scratch). Mitigation: TASK-310 includes a fixture-based test re-deriving the same cluster from the same HTML body so any parser-dependent behavior is caught at CI time.
- **RISK-306**: A site whose declared `<link rel="alternate">` RSS validates with `entry_count >= 1` but is effectively stale (e.g., last entry from 2019) short-circuits discovery at layer (b). The user has no recourse to fall through to the scrape branch except by editing `sites.toml` by hand to set `article_url_pattern`. Acceptable for Phase 1: this case is rare, and `sample_urls` in the discovery response makes the staleness visible at registration time so the user can decline and re-add manually.
- **RISK-307**: `initial_limit` semantics: the cap applies on first ingest only ("first ingest" = `count_articles_for_source(site.id) == 0`). If the site's index page re-orders entries between ingest runs such that an entry previously above the cap drops below it, that entry will be ingested on a later pass. Conversely, if an entry that was *below* the cap on first ingest is removed from the index before the second pass, it is never ingested — `initial_limit` is "skip and never come back" for entries that fall off the index. Acceptable: typical blog indexes are stable in DOM order; users who want full backfill set `initial_limit = null`.
- **ASSUMPTION-301**: The 10 Tier-1 sites identified in the scratch experiment remain JS-free at implementation time. If any of them redesigns to CSR before this plan lands, the rejection path correctly identifies them as `needs_js`, but the user will not gain coverage for that site until Phase 2.
- **ASSUMPTION-302**: trafilatura suffices for body extraction on the per-article pages of the Tier-1 sites. Verified in the scratch experiment (V3) for 10/10 sites with extracted lengths ranging 3.3k–18.4k characters.
- **ASSUMPTION-303**: `initial_limit` default of 20 balances "first index does not stall" with "user sees a reasonable backlog". Configurable per site so a user who wants the full archive can override.

## 8. Related Specifications / Further Reading

- [docs/prd.md](../docs/prd.md) §5.1 "Non-RSS 3-stage fallback" — replaced by the four-layer model in PAT-301.
- [plan/feature-mvp-1.md](feature-mvp-1.md) — REQ-001 (RSS auto-discovery), CON-004 (pre-commit gate), PAT-002 (HTTP / MCP equivalence — narrowed by TASK-325).
- [plan/feature-site-management-gui-1.md](feature-site-management-gui-1.md) — origin of `discover.py` and the `/sites` HTMX page; this plan extends both.
- `plan/feature-non-rss-js-rendered-1.md` — Phase 2 stub for the three sites this plan rejects.
- [experiments/probe_non_rss.py](../experiments/probe_non_rss.py) — measurement script used to validate the Tier-1 vs Tier-2 split.

# Loose Feeds — PRD

## 1. Executive Summary

### 1.1 Problem

Manually filtering an RSS / scrape firehose costs reading time, and routing every article through a frontier LLM (HTML parsing, deduplication, scoring) is wasteful — most of that work is deterministic.

### 1.2 Solution

A self-hosted sidecar that ingests web articles, performs deterministic pre-filtering (vector similarity + per-site time decay), exposes a card-stack UI plus HTTP / MCP APIs, and delegates the only judgement-heavy step (recommend / reject + summary) to an external LLM scheduled task.

### 1.3 Success criteria

- Manual triage of incoming articles is fully replaced by the recommend-card UI (binary).
- Sidecar-side LLM calls reduced to one-shot selector inference per new site (Phase 2); ingest, scoring, and decay run with zero LLM calls.
- After Phase 2, the pre-filter cuts the recommender's per-run evaluation count by ≥ 50 % vs. evaluating the full pending pool.
- Recommender daily token cost stays within the user's existing LLM subscription quota (exact bound `TBD`, verified during Phase 1).

## 2. Background

Loose Feeds sits between collection (RSS / scrape / direct add) and downstream readers / agents.
It owns ingestion, embedding, state, and UI for the recommendation step; it does not know about any specific downstream system.
Loose Feeds exposes the recommended list via HTTP and MCP; readers and agents own their own downstream state.

The guiding principle: keep deterministic work out of the LLM, and reserve LLM calls for the one step that genuinely benefits from judgement — recommend / reject with a short rationale and excerpt.

## 3. Architecture

```text
[Loose Feeds server (macOS, launchd-resident)]
  HTTP API + HTMX UI + MCP server (stdio) + async ingest scheduler

[External recommender (scheduled LLM task)]
  Pulls pending via MCP, marks recommended/rejected, writes summaries back

[Access]
  Private network (e.g. Tailscale); not publicly exposed
```

The external recommender is intentionally out-of-process: Loose Feeds owns deterministic work (ingest, embed, pre-filter, state machine) and delegates judgement-heavy steps to whichever scheduled LLM the user already pays for. The recommender is free to delegate body summarization to cheaper sub-models (e.g., a Haiku sub-agent) while keeping user-profile-aware judgement in its main context — sub-agents in current orchestrators do not inherit the main conversation's profile context, so the natural split is "sub-agent summarizes, main judges." The per-item metadata in §5.2 (`cluster_id`, `centroid_distance`, `nearest_interested_distance`, `matched_anchors`, `is_exploration`) is shaped to make that triage cheap: the recommender can prioritize `get_article_content` calls and terminate early without further round trips.

## 4. Scope

### 4.1 In scope

- Recommend-card UI showing only `status=recommended`, with two actions: *Interested* → `interested`, *Not interested* → `rejected`.
- Direct submission of arbitrary URLs as `pending` from share sheets or agents (HTTP and MCP), queued for the next recommender pass.
- Site management surface (`/sites` HTMX page, `POST /api/sites/discover`, `/api/sites` CRUD) for auto-discovering feeds from a site URL and persisting them to `sites.toml` without hand-editing. Phase 2's selector inference will extend the same `/sites` page rather than introduce a new surface.
- Semantic search across all ingested articles regardless of state.
- Hands-off ingest: launchd-resident server with crash recovery and tolerant startup (missing or malformed `sites.toml` does not crash the process).

### 4.2 Out of scope (Non-Goals)

- Reading experience: no in-app reader, no highlighting, no annotation.
- Multi-user / multi-tenant operation, public exposure, or auth.
- Long-term snapshot or full-article archival; extracted text is kept only for embedding and search.
- Pushing items into any specific downstream system; readers / agents subscribe to recommended articles via HTTP / MCP and own their downstream state.
- Tracking user-side post-recommendation state (read, saved, archived); the in-app signal captures only "interested" vs. "rejected" for the recommender.
- Re-ranking after the recommender has decided; once an item is `recommended` or `rejected`, only the user moves it.

## 5. Functional Requirements

### 5.1 Ingest job

Async job inside the server, on a fixed interval and via `POST /api/jobs/ingest`.
Steps: fetch new entries → extract main content → embed → persist to LanceDB (vector + extracted body) + SQLite (relational metadata only) with `status=pending`. Article body text lives in LanceDB alongside its vector; SQLite holds relational metadata, status, feedback signals, summaries, and an `articles_audit` write log only.
Summaries are *not* generated here; the recommender produces them later in the same LLM turn as the recommend / reject decision.

**Discovery layers.** `discover_site` walks the following fallbacks in order, attempting layer N only when layer N-1 produced zero validated candidates:

1. The input URL is itself a parseable RSS / Atom feed.
2. `<link rel="alternate">` advertised in the HTML head.
3. Typical-path probing: `feed.xml`, `rss.xml`, `atom.xml`, `index.xml`, `feed`, `rss` joined against both the host root and the directory portion of the input URL. Catches sites whose RSS lives at a conventional path but is not declared (e.g., `lancedb.com/blog/rss.xml`) and sites whose declared `<link rel="alternate">` is broken (e.g., `influxdata.com/feed.xml` 404).
4. URL-pattern scrape: cluster all in-host `<a href>` paths by path-skeleton (final segment replaced with `<slug>`), emit the dominant cluster as a scrape candidate with a synthesized regex. The site is then ingested by polling `index_url` and applying the regex to extract article URLs on every pass.

Sites whose index page returns no qualifying cluster to plain `httpx` (i.e., the listing is rendered client-side by JavaScript) are rejected at registration with a `needs_js` category. Handling such sites is a future Phase 2 work item (§8) with the mechanism still undecided (§9).

`published_at` from the source feed is preserved on the article record when the RSS / Atom format supplies it, but it is informational metadata only. Time decay (§5.2) reads `fetched_at`, which is set unconditionally to ingestion time. Scrape-backed entries therefore store `published_at = NULL` without affecting decay or recommendation order.

Persistently-failing URLs back off rather than retry on every tick: per-URL failure state lives in a `failed_entries` SQLite table, and the pipeline short-circuits subsequent attempts within an exponential window (30 min → 24 hr cap, doubling per recorded failure). Operators see a `/failures` page where they can issue a forced Retry or move a URL to a separate `excluded_urls` table (permanent exclusion that bypasses the ingest path entirely and blocks the submit endpoint). See [`plan/feature-ingest-failure-policy-1.md`](../plan/feature-ingest-failure-policy-1.md).

Other concerns: ETag / Last-Modified / content-hash diffing; per-feed adaptive scheduling; tracking-parameter stripping (`utm_*`, `fbclid`, `gclid`, …).

### 5.2 Pre-filtering and time decay

Loose Feeds ranks the pending pool before exposing it to the recommender, so evaluation cost stays bounded.

- **Phase 1 (shipped)**: no pre-filtering; all pending items are returned.
- **Pre-operation hardening**: `vector_topk` — top-N items ranked by cosine similarity to the positive ("interested") centroid only. Below a history-size threshold (initial value 20 interactions) the strategy auto-falls back to `none`, so the centroid is not derived from too thin a signal.
- **Phase 2 — multi-modal pre-filter**: extends `vector_topk` along three coordinated axes, shipped as one change so the response schema is touched once.
  - **Multi-modal centroids**: replace the single positive centroid with k centroids (initial `k=3`, range 3–5) over the `interested` vectors so a bimodal interest distribution (e.g., work + hobby) may avoid being collapsed to an uninformative mean. `limit` is allocated proportionally to cluster size; unfilled per-cluster slots redistribute to other clusters. Cold-start fallback is graded: below `k × HISTORY_THRESHOLD` interactions, fall back to the single-centroid pre-operation behaviour; below `HISTORY_THRESHOLD`, fall back to unfiltered. The active path is observable in the `strategy_applied` response field as `vector_topk_clusters` / `vector_topk_single_centroid` / `vector_topk_fallback_history` respectively (a one-shot rename of the pre-operation `vector_topk_centroid` value).
  - **Exploration budget**: reserve 10–20 % of `limit` sampled uniformly from pending items selected by neither any cluster nor any anchor. This slot doubles as the §7 random-bypass for silent recall observation.
  - **Per-item triage metadata**: each item in the `list_pending_articles` response carries `cluster_id`, `centroid_distance`, `nearest_interested_distance`, `matched_anchors`, and `is_exploration` so the recommender can use cheap signals for ordering body fetches and early termination. `nearest_interested_distance` is the cosine distance to the single closest `interested` example per candidate; it complements `centroid_distance` (population view) with an instance-view signal that stays useful when the centroid is unstable (cold-start) or when an item sits near a niche example.
- **Phase 2+ — hybrid**: add the negative ("not interested") centroid and time decay; tune signal weights against the observed user-override rate (§7).

**Anchor floor (pre-operation hardening).** Centroid-based ranking biases toward what the user has already interacted with, so categories the user wants to watch but has not yet acted on (security advisories, major-product release notes) can be silently dropped from top-N. The user therefore registers free-text *anchors* on a `/anchors` page; each anchor is embedded once at registration time, and any pending article whose `max_i sim(anchor_i) > θ` is force-inserted into the top-N return regardless of centroid rank. This is a floor, not a score boost — anchors guarantee inclusion rather than nudge ranking, matching the "must not miss" intent. The Phase 2 multi-modal pre-filter does not change this semantic: the anchor floor remains a union over the cluster top-k allocation, and the per-item `matched_anchors` label lets the recommender treat anchor-match as a strong-positive hint without re-deriving topic affiliation from the body alone.

Per-site bypass (a `must_review` flag on `sites.toml`) was considered and rejected. The natural unit of "must not miss" is a topic, not a site (a single site carries both on-topic and off-topic items), and tagging sites requires revisiting registrations whenever the user notices a new watch-topic, which the user judged operationally unsustainable. Anchors are forward-only: added at the moment the user notices, effective on the next ingest pass, managed independently of `sites.toml`.

Time decay uses a per-site half-life from `sites.toml` (default 14 days), `decay = 0.5 ^ (age / half_life)`. The same decay drives card ordering in the UI but is *not* applied to cross-corpus search, where old hits are intentional.

Decay is computed in the sidecar — deterministic, cheap, and not affected by model changes. The LLM is not asked to reason about elapsed time.

### 5.3 Lifecycle and state machine

| state         | meaning                                                     | written by                                |
|---------------|-------------------------------------------------------------|-------------------------------------------|
| `pending`     | ingested or user-submitted, not yet evaluated               | ingest job, or user submission (HTTP / MCP) |
| `recommended` | recommender decided "worth reading" (shown in UI)           | recommender (MCP)                         |
| `rejected`    | recommender or user decided "skip" (kept as negative signal)| recommender (MCP) or user (HTTP)          |
| `interested`  | user signalled positive interest from the card UI           | user (HTTP)                               |

Allowed transitions:

- `pending → recommended | rejected` — recommender only.
- `recommended → interested | rejected` — user, from the card UI.
- All other transitions are rejected.

### 5.4 MCP server (stdio)

The MCP surface is for the recommender (LLM) and for agent-style URL submission.
User-driven UI transitions go through the HTTP API in §5.5; MCP exposes the recommender toolset plus `submit_url`.

| tool                                                          | purpose                                                          |
|---------------------------------------------------------------|------------------------------------------------------------------|
| `list_pending_articles(limit, since, prefilter_strategy)`     | Read pending pool (`"none"` / `"vector_topk"` / `"hybrid"`). Response envelope carries `current_recommended_count` and `strategy_applied` (which path produced the items); each item carries the Phase 2 per-item metadata (`cluster_id`, `centroid_distance`, `nearest_interested_distance`, `matched_anchors`, `is_exploration`). See §5.2 for the prefilter algorithm, the `strategy_applied` value set, and per-item field semantics. Envelope fields are response-level (not per-item) and bundled to save a round trip. |
| `get_article_content(id)`                                     | Fetch article body.                                              |
| `get_user_history(status, limit)`                             | Past user actions for in-prompt context.                         |
| `mark_recommended(id, summary, reason)`                       | `pending → recommended`; persists summary and reason.            |
| `mark_rejected(id, reason)`                                   | `pending → rejected`.                                            |
| `search_articles(query, status_filter)`                       | Semantic search across all articles.                             |
| `submit_url(url, source_hint)`                                | Add a URL as `pending` for the next recommender pass.            |
| `list_anchors()`                                              | List operator-curated anchor topics (id, text, created_at).      |
| `create_anchor(text)`                                         | Add an anchor topic. Caps at `MAX_ANCHORS = 100` to bound `embed_query` exposure. |
| `delete_anchor(anchor_id)`                                    | Remove an anchor topic by id.                                    |

Site management (`/api/sites/*`, see §5.5) is HTTP-only — site registration is a one-off human curation activity with no LLM utility, so it is not part of the recommender's tool surface. Anchor management is exposed on both HTTP (`/api/anchors`, see §5.5) and MCP: the `embed_query` cost concern that originally motivated the HTTP-only stance is closed by the hard `MAX_ANCHORS = 100` cap enforced inside `MetadataStore.add_anchor`, which bounds the lifetime Voyage exposure regardless of how aggressively the LLM tool surface is exercised. See `plan/feature-anchor-mcp-tools-1.md` for the reasoning.

State transitions are explicit per-tool (no generic `set_status`).
No score parameter — recommend / reject is binary, since absolute scores drift across models.

### 5.5 HTTP API

The HTTP surface serves the card UI (user) and external URL submitters. The recommender does not use it.

| endpoint                              | method | purpose                                                        |
|---------------------------------------|--------|----------------------------------------------------------------|
| `/api/articles`                       | POST   | Submit a URL as `pending` (share sheets, agents).              |
| `/api/articles`                       | GET    | List articles (filter by `status`).                            |
| `/api/articles/<id>/interested`       | POST   | `recommended → interested`; 404 / 409 otherwise.               |
| `/api/articles/<id>/rejected`         | POST   | `recommended → rejected`; 404 / 409 otherwise.                 |
| `/api/jobs/ingest`                    | POST   | Manually trigger the ingest job.                               |
| `/api/sites`                          | GET    | List configured sites.                                         |
| `/api/sites`                          | POST   | Add a site to `sites.toml`.                                    |
| `/api/sites/{id}`                     | DELETE | Remove a site.                                                 |
| `/api/sites/discover`                 | POST   | Discover RSS / Atom feed candidates from a site URL.           |
| `/sites`                              | GET    | HTMX site-management page (discovery + CRUD).                  |
| `/api/anchors`                        | GET    | List registered anchors (text, created_at).                    |
| `/api/anchors`                        | POST   | Register a new anchor; embedding computed at save time.        |
| `/api/anchors/{id}`                   | DELETE | Remove an anchor.                                              |
| `/anchors`                            | GET    | HTMX anchor-management page (list + add + delete).             |

Card-UI actions are *Interested* (`POST /api/articles/<id>/interested`) and *Not interested* (`POST /api/articles/<id>/rejected`); both delegate to the same state-machine entry point as the JSON endpoints.
The same URL submitted twice does not create a duplicate row; deduplication uses the canonical URL produced by the tracking-parameter stripping described in §5.1.

## 6. Non-Functional Requirements

- **Runtime**: macOS (Apple Silicon), launchd-resident; not assumed to be 24/7.
- **Storage**: a few GB locally — LanceDB for vectors, SQLite for metadata, state, write audit, and recommender-written summaries / feedback signals.
- **Access control**: private network only (e.g. Tailscale Personal); not publicly exposed.
- **LLM providers**: OpenAI is excluded.
  - Embeddings: the `Embedder` interface is satisfied by a single backend, [Voyage AI `voyage-3`](https://docs.voyageai.com/docs/embeddings) (1024-dim native, 32k input context). The local `sentence-transformers` path was removed because the in-process model footprint on a 16 GB MacBook Air interfered with desktop use.
  - Selector-inference LLM (Phase 2, one-shot per site): Anthropic Claude / Google Gemini / Ollama, configurable.
- **Language**: Python — best library coverage for the required stack (LanceDB, `feedparser` / `httpx` / [`trafilatura`](https://github.com/adbar/trafilatura) / `selectolax`, FastAPI for HTMX, [FastMCP](https://github.com/PrefectHQ/fastmcp) for stdio).
- **Size estimate**: ~1,500 LOC core, ~2,000 LOC including config, tests, and migrations.

## 7. Quality Monitoring

Lightweight, sufficient for single-owner operation.
Heavier evaluation is out of scope unless a regression forces it.

- Log every `mark_recommended` / `mark_rejected` decision with timestamp and recommender prompt version.
- Track *user-override rate* (the share of `recommended` cards the user immediately moves to `rejected`) as a trend, not against a fixed threshold.
- After enabling pre-filter (pre-operation hardening, §5.2), reserve a small random fraction of `pending` items to bypass it, so silent recall regressions are observable. In Phase 2 the bypass is the same uniformly-sampled slot as the exploration budget (§5.2, applicable only under `prefilter_strategy="vector_topk"`): the recommender sees `is_exploration=true`, and recall-regression observation reads the same trace. Under `prefilter_strategy="none"` no bypass mechanism is needed because every pending item is already returned.
- For selector inference (Phase 2), alarm on empty extractions per source — the sign that a site redesign broke an inferred selector.
- **Site health surface (pre-operation hardening).** The Phase 1 ingest layer logs fetch failures and parse failures at ERROR level but does not persist them, so a feed that has been 404 for a month is invisible without `grep`ing the logs. Promoted from Phase 2 to pre-operation hardening because silently-broken feeds violate the same detect→present→judge→act lifecycle the failure policy already enforces ([`plan/feature-ingest-failure-policy-1.md`](../plan/feature-ingest-failure-policy-1.md)); shipping operation without it leaves a known monitoring gap. Extends `feed_state` with `last_success_at`, `consecutive_failures`, and `last_entry_published_at`, and surfaces threshold breaches as a badge on the `/sites` page. Two failure modes to distinguish: (a) feed is dead (HTTP / DNS / TLS failure persists for N ticks) and (b) feed is up but stale (no new entries for `k × half_life_days`). The selector-inference empty-extraction alarm is a Phase 2 extension of the same surface.

## 8. Phasing

Each phase bullet lists the open questions whose resolution belongs to that phase, so a plan-file author scoping the phase reads the open questions in the same pass.

- **Phase 1 — MVP (shipped).** RSS ingest + minimal direct scrape, embeddings + LanceDB, HTMX card stack with two actions (ingest-order, no decay), user URL submission path (HTTP and MCP), MCP minimal toolset with `prefilter_strategy="none"`, launchd resident.
- **Pre-operation hardening.** Gate to operational use; required before relying on Loose Feeds day-to-day.
  - **Schema migration infrastructure.** Replace the `data_dir` wipe convention (CLAUDE.md `pre-Phase-1`) with versioned migrations for SQLite and LanceDB. Required because every other pre-operation item below touches schema; without it, each schema change forces a wipe.
  - **Site health surface** on `/sites` (`feed_state` extension, see §7). First schema change to land via the migration infrastructure rather than via wipe.
  - **`vector_topk` pre-filter + anchor floor** (§5.2). Bounds recommender token cost before usage volume makes Phase 1's `none` strategy untenable; the anchor floor ships in the same plan so the score logic and storage schema are not touched twice.
- **Phase 2 — Build-out.**
  - Multi-modal pre-filter (cluster centroids + exploration budget + per-item metadata surfacing in `list_pending_articles`, §5.2) shipped as a single change so the response schema is not touched twice. Includes a one-shot breaking rename of the `strategy_applied` MCP response value set; external recommenders consuming the field need a coordinated update.
  - `hybrid` pre-filter (negative centroid + time decay) and signal-weight tuning.
  - Per-site time decay applied to card ordering with optional `urgency_class` from the recommender as a half-life modulator (designed in the same plan as decay so the half-life calculation is not touched twice).
  - JS-rendered index pages for non-RSS sites.
  - Direct-add paths polished (e.g. Apple Shortcuts).
  - Selector inference + empty-extraction alarm (extends the site health surface).
  - *OQ: cluster count `k` and exploration ratio.* Initial values `k=3` and `exploration_ratio=0.15` are pre-operation guesses. Refine from operational signals: cluster reactivation patterns, the rate at which exploration-slot items convert to `interested` (too low → bubble closing; too high → noise), and per-cluster `interested` density. The `k × HISTORY_THRESHOLD` cold-start gate may also need re-tuning if cluster boundaries are noisy at low interaction counts.
  - *OQ: JS-rendered non-RSS sites.* The Phase 1 discovery path rejects sites whose article enumeration is rendered client-side. Currently two such sites are identified (`cube.dev`, `pathway.com`). The handling mechanism is undecided — candidate shapes include in-house headless rendering, delegation to an external enumeration agent feeding `submit_url`, and a hybrid (one-shot rendering at discovery time only).
  - *OQ: half-life defaults.* Starting points: breaking news 1–3 d, product release 7 d, technical explainer 30 d, deep-dive 60–90 d. Refine in operation.
- **Phase 3 — Tuning.** Recommender frequency tuning (how often the external recommender cron fires), observe Mac-off misses, signal-weight refinement against observed user-override rate.

## 9. Risks and Open Questions

Phase-owned open questions are inlined under their owning phase in §8. This section holds standing risks, plus open questions not yet claimed by any phase.

- **Recommender cost.** Daily evaluation may exceed the LLM subscription quota; measure in Phase 1 and activate `hybrid` pre-filter early if needed.
- **Mac off-time misses.** Host is not 24/7; feeds with short retention can drop items between sessions.
- **Selector drift.** A site redesign silently breaks an inferred selector; the empty-extraction alarm and the bypass-sampling rule (§7) are the safety nets.
- **Embedding-model migration.** Switching embedder invalidates the vector store and history centroids; design a rebuild path before swapping. Article body text is colocated with the vector in LanceDB (PAT-101), so a rebuild can [add a new vector column](https://docs.lancedb.com/tables/schema) and [drop the old one](https://lance.org/guide/data_evolution/) without re-fetching content from origin.
- **Recommended-backlog blindness.** If the user stops triaging, recommended cards pile up while the recommender keeps adding more; mitigated by surfacing `current_recommended_count` in the `list_pending_articles` response so the recommender prompt can raise its bar when the backlog is large.
- **Anchor tuning strategy (open).** Intended operating mode is loose category-level anchors ("security news", "release notes for {product}") that act as a recall floor, with the recommender doing the precision step using its own conversational memory of the user's taste. The default `ANCHOR_THRESHOLD_SIMILARITY = 0.5` is expected to be too permissive for category-level anchor text under `voyage-3`; tune upward (0.6–0.65) from operational `forced`-count observation before concluding the strategy is broken. The `matched_anchors` per-item label that lets the recommender treat anchor-match as a deterministic strong-positive hint ships as part of Phase 2 metadata surfacing (§5.2) — no longer deferred behind operational demonstration, since the surface is needed to make threshold tuning observable in the first place (without it, the recommender re-derives anchor affiliation from the body alone and the threshold's effect on recall is invisible).
- **Resolved: embedding model.** The local BGE-M3 / multilingual-e5-base question was closed by migrating to Voyage `voyage-3`; the migration also resolves the RAM-pressure concern that motivated keeping a lighter fallback.

## 10. Rejected Alternatives

- OpenAI for embeddings or LLM — excluded.
- Off-the-shelf read-later services (Karakeep, Raindrop, Refind, …) — none provide both the three-way card UI and arbitrary RSS / scrape sources.
- `claude -p` + launchd for the recommender — replaced by an external scheduled task.
- RSSHub upstream — at this scale, in-process scraping is simpler and lets selector inference and source addition stay local.
- Per-article score from the recommender — drifts across models; binary recommend / reject is sufficient.
- Per-site `must_review` flag on `sites.toml` as the pre-filter bypass mechanism — the natural unit of "must not miss" is a topic, not a site (a single site carries both on-topic and off-topic items), and tagging sites requires revisiting registrations whenever a new watch-topic surfaces. Replaced by the topic-level anchor floor in §5.2.
- Sidecar-side summarization — kept on the recommender side to minimise sidecar LLM usage.
- Hybrid time decay split between sidecar and LLM — the sidecar keeps the deterministic numeric work.

## 11. Implementation Plans

The implementation history is split across the plan files below. The PRD is the upstream spec; the plans are downstream implementation records and are not referenced from the body of this document.

| Plan | Status | Scope |
|------|--------|-------|
| [feature-mvp-1.md](../plan/feature-mvp-1.md) | Superseded in part | Phase 1 MVP foundation (RSS ingest, embedding, LanceDB + SQLite split, HTMX card stack, MCP, scheduler). |
| [refactor-recommendation-only-1.md](../plan/refactor-recommendation-only-1.md) | Completed | Narrowed the product to recommendation-only with a two-choice UI signal and a user URL submission path. |
| [feature-site-management-gui-1.md](../plan/feature-site-management-gui-1.md) | Completed | `/sites` HTMX page, `discover_site`, and CRUD over `sites.toml`. |
| [refactor-content-storage-lancedb-1.md](../plan/refactor-content-storage-lancedb-1.md) | Completed | Moved article body text from SQLite to LanceDB next to its vector. |
| [feature-voyage-embedder-1.md](../plan/feature-voyage-embedder-1.md) | Completed | Replaced the local `sentence-transformers` embedder with Voyage AI `voyage-3` as the sole backend. |
| [feature-non-rss-ingest-1.md](../plan/feature-non-rss-ingest-1.md) | Completed | Typical-path RSS probing, URL-pattern scrape ingest, `fetched_at` decoupling, and MCP site-management tool removal. |
| [feature-ingest-failure-policy-1.md](../plan/feature-ingest-failure-policy-1.md) | Planned | Persistent failure tracking with exponential backoff to bound per-tick retry cost. |

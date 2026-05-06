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

Loose Feeds sits between collection (RSS / scrape / direct add) and consumers.
It owns ingestion, embedding, state, and UI; it does not know about any specific downstream system.
Consumers read the resulting "stocked" list via HTTP API; Loose Feeds itself does not push to any external library.

The guiding principle: keep deterministic work out of the LLM, and reserve LLM calls for the one step that genuinely benefits from judgement — recommend / reject with a short rationale and excerpt.

## 3. Architecture

```text
[Loose Feeds server (macOS, launchd-resident)]
  HTTP API + HTMX UI + MCP server (stdio) + async ingest scheduler

[External recommender (scheduled LLM task)]
  Pulls pending via MCP, marks recommended/rejected, writes summaries back

[External consumers]
  Read stocked list via HTTP API; report completion via status API

[Access]
  Private network (e.g. Tailscale); not publicly exposed
```

## 4. Scope

### 4.1 In scope

- Recommend-card UI showing only `status=recommended`, with three actions: *Not interested* → `rejected`, *Read* → `read`, *Stock* → `stocked`.
- Direct-add of arbitrary URLs into `stocked` from share sheets or agents (HTTP and MCP).
- Semantic search across all ingested articles regardless of state.
- Hands-off ingest: launchd-resident server with crash recovery and tolerant startup (missing or malformed `sites.toml` does not crash the process).

### 4.2 Out of scope (Non-Goals)

- Reading experience: no in-app reader, no highlighting, no annotation.
- Multi-user / multi-tenant operation, public exposure, or auth.
- Long-term snapshot or full-article archival; extracted text is kept only for embedding and search.
- Pushing items into any specific downstream system; that is the consumer's job.
- Re-ranking after the recommender has decided; once an item is `recommended` or `rejected`, only the user moves it.

## 5. Functional Requirements

### 5.1 Ingest job

Async job inside the server, on a fixed interval and via `POST /api/jobs/ingest`.
Steps: fetch new entries → extract main content → embed → persist to LanceDB (vectors) + SQLite (metadata) with `status=pending`.
Summaries are *not* generated here; the recommender produces them later in the same LLM turn as the recommend / reject decision.

**Non-RSS 3-stage fallback** (inspired by [oksskolten](https://github.com/babarot/oksskolten)):

1. RSS auto-discovery (`<link rel="alternate" type="application/rss+xml">`).
2. CSS selectors defined in `sites.toml`.
3. LLM-inferred selectors as a one-shot fallback; the inferred selectors are written back to `sites.toml` so subsequent runs are deterministic.

Other concerns: Playwright fallback for JS-heavy sites; ETag / Last-Modified / content-hash diffing; per-feed adaptive scheduling; tracking-parameter stripping (`utm_*`, `fbclid`, `gclid`, …).

### 5.2 Pre-filtering and time decay

Loose Feeds ranks the pending pool before exposing it to the recommender, so evaluation cost stays bounded.

- **Phase 1**: no pre-filtering; all pending items are returned.
- **Phase 2+**: return top-N items ranked by a hybrid score combining cosine similarity to the "interested" centroid (positive signal), distance from the "not interested" centroid (negative signal), and time decay.

Time decay uses a per-site half-life from `sites.toml` (default 14 days), `decay = 0.5 ^ (age / half_life)`.
The same decay drives card ordering in the UI but is *not* applied to cross-corpus search, where old hits are intentional.

Decay is computed in the sidecar — deterministic, cheap, and not affected by model changes.
The LLM is not asked to reason about elapsed time.

### 5.3 Lifecycle and state machine

| state         | meaning                                                     | written by                                |
|---------------|-------------------------------------------------------------|-------------------------------------------|
| `pending`     | ingested, not yet evaluated                                 | ingest job                                |
| `recommended` | recommender decided "worth reading" (shown in UI)           | recommender (MCP)                         |
| `rejected`    | recommender or user decided "skip" (kept as negative signal)| recommender (MCP) or user (HTTP)          |
| `read`        | user marked read (DB archive only, not forwarded anywhere)  | user (HTTP)                               |
| `stocked`     | user marked to read later, or direct-add                    | user (HTTP) or direct-add (HTTP / MCP)    |
| `archived`    | downstream consumer reported completion                     | consumer (HTTP)                           |

Allowed transitions:

- `pending → recommended | rejected` — recommender only.
- `recommended → rejected | read | stocked` — user, from the card UI.
- `stocked → archived` — consumer, after it has finished processing the item.
- All other transitions are rejected.

### 5.4 MCP server (stdio)

The MCP surface is for the recommender (LLM).
User-driven and consumer-driven transitions go through the HTTP API in §5.5; MCP exposes only what the recommender needs.

| tool                                                          | purpose                                                          |
|---------------------------------------------------------------|------------------------------------------------------------------|
| `list_pending_articles(limit, since, prefilter_strategy)`     | Read pending pool (`"none"` / `"vector_topk"` / `"hybrid"`); response also carries `current_recommended_count` so the recommender can tighten its threshold when the user's backlog is large. |
| `get_article_content(id)`                                     | Fetch article body.                                              |
| `get_user_history(status, limit)`                             | Past user actions for in-prompt context.                         |
| `mark_recommended(id, summary, reason)`                       | `pending → recommended`; persists summary and reason.            |
| `mark_rejected(id, reason)`                                   | `pending → rejected`.                                            |
| `search_articles(query, status_filter)`                       | Semantic search across all articles.                             |
| `stack_url(url, source_hint)`                                 | Add a URL directly as `stocked`.                                 |

State transitions are explicit per-tool (no generic `set_status`).
No score parameter — recommend / reject is binary, since absolute scores drift across models.
Pushing to external systems is HTTP-only.

### 5.5 HTTP API

The HTTP surface serves the card UI (user) and downstream consumers. The recommender does not use it.

| endpoint                       | method | purpose                                                        |
|--------------------------------|--------|----------------------------------------------------------------|
| `/api/stack`                   | POST   | Add a URL directly as `stocked` (share sheets, agents).        |
| `/api/articles`                | GET    | List articles (filter by `status`).                            |
| `/api/articles/<id>/status`    | POST   | Transition state. Allowed transitions per §5.3; others 409.    |
| `/api/jobs/ingest`             | POST   | Manually trigger the ingest job.                               |

Card-UI actions (*Not interested* / *Read* / *Stock*) and consumer completion reports both go through `/api/articles/<id>/status`.
The same URL submitted twice does not create a duplicate row; deduplication uses the canonical URL produced by the tracking-parameter stripping described in §5.1.

## 6. Non-Functional Requirements

- **Runtime**: macOS (Apple Silicon), launchd-resident; not assumed to be 24/7.
- **Storage**: a few GB locally — LanceDB for vectors, SQLite for metadata, state, history, and recommender-written summaries / reasons.
- **Access control**: private network only (e.g. Tailscale Personal); not publicly exposed.
- **LLM providers**: OpenAI is excluded.
  - Embeddings: pluggable `Embedder` interface. Phase 1 ships two local options: [BGE-M3](https://huggingface.co/BAAI/bge-m3) as the default (multilingual, 1024-dim, ~568M params) and [multilingual-e5-base](https://huggingface.co/intfloat/multilingual-e5-base) as a lighter-RAM fallback (768-dim, ~278M params). Cloud providers (Google, Cohere, etc.) are out of scope for Phase 1 — local-first keeps API-key handling, cost, and network dependency out of the runtime, and BGE-M3 is competitive on multilingual benchmarks.
  - Selector-inference LLM (Phase 2, one-shot per site): Anthropic Claude / Google Gemini / Ollama, configurable.
- **Language**: Python — best library coverage for the required stack (`sentence-transformers`, LanceDB, `feedparser` / `httpx` / [`trafilatura`](https://github.com/adbar/trafilatura) / `selectolax`, FastAPI for HTMX, [FastMCP](https://github.com/PrefectHQ/fastmcp) for stdio).
- **Size estimate**: ~1,500 LOC core, ~2,000 LOC including config, tests, and migrations.

## 7. Quality Monitoring

Lightweight, sufficient for single-owner operation.
Heavier evaluation is out of scope unless a regression forces it.

- Log every `mark_recommended` / `mark_rejected` decision with timestamp and recommender prompt version.
- Track *user-override rate* (the share of `recommended` cards the user immediately moves to `rejected`) as a trend, not against a fixed threshold.
- After enabling pre-filter (Phase 2), reserve a small random fraction of `pending` items to bypass it, so silent recall regressions are observable.
- For selector inference, alarm on empty extractions per source — the sign that a site redesign broke an inferred selector.

## 8. Phasing

- **Phase 1 — MVP.** RSS ingest + minimal direct scrape, embeddings + LanceDB, HTMX card stack with three actions (ingest-order, no decay), stocked-list HTTP API, MCP minimal toolset with `prefilter_strategy="none"`, launchd resident.
- **Phase 2 — Build-out.** Non-RSS 3-stage fallback, `vector_topk` / `hybrid` pre-filter, per-site time decay applied to card ordering, direct-add paths polished (e.g. Apple Shortcuts).
- **Phase 3 — Tuning.** Recommender frequency tuning, observe Mac-off misses, signal-weight adjustments; optionally let the recommender return an `urgency_class` to dynamically adjust half-life.

## 9. Risks and Open Questions

- **Recommender cost.** Daily evaluation may exceed the LLM subscription quota; measure in Phase 1 and activate `hybrid` pre-filter early if needed.
- **Mac off-time misses.** Host is not 24/7; feeds with short retention can drop items between sessions.
- **Selector drift.** A site redesign silently breaks an inferred selector; the empty-extraction alarm and the bypass-sampling rule (§7) are the safety nets.
- **Embedding-model migration.** Switching embedder invalidates the vector store and history centroids; design a rebuild path before swapping.
- **Recommended-backlog blindness.** If the user stops triaging, recommended cards pile up while the recommender keeps adding more; mitigated by surfacing `current_recommended_count` in the `list_pending_articles` response so the recommender prompt can raise its bar when the backlog is large.
- **Open: embedding model.** BGE-M3 (default) vs. multilingual-e5-base (lighter fallback) — settle empirically in Phase 1 against the operator's actual feed mix. Cloud embedders are deferred until a concrete quality gap is observed.
- **Open: pre-filter activation.** How many history items before vector pre-filtering becomes useful, and how to set top-N.
- **Open: half-life defaults.** Starting points: breaking news 1–3 d, product release 7 d, technical explainer 30 d, deep-dive 60–90 d. Refine in operation.

## 10. Rejected Alternatives

- OpenAI for embeddings or LLM — excluded.
- Off-the-shelf read-later services (Karakeep, Raindrop, Refind, …) — none provide both the three-way card UI and arbitrary RSS / scrape sources.
- `claude -p` + launchd for the recommender — replaced by an external scheduled task.
- RSSHub upstream — at this scale, in-process scraping is simpler and lets selector inference and source addition stay local.
- Per-article score from the recommender — drifts across models; binary recommend / reject is sufficient.
- Sidecar-side summarization — kept on the recommender side to minimise sidecar LLM usage.
- Hybrid time decay split between sidecar and LLM — the sidecar keeps the deterministic numeric work.

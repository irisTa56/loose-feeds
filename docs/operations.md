# Operations

Practical reference for running Loose Feeds as a launchd-resident service.

For setup and the HTTP / MCP entry points see [`README.md`](../README.md); for the architectural intent see [`docs/prd.md`](prd.md) and [`plan/feature-mvp-1.md`](../plan/feature-mvp-1.md).

## Data layout

Default `data_dir` is `~/Library/Application Support/loose-feeds`, override with `LOOSE_FEEDS_DATA_DIR`.

| Path | Purpose |
| --- | --- |
| `<data_dir>/sites.toml` | Feed list (operator-edited). Override path with `LOOSE_FEEDS_SITES_TOML_PATH`. |
| `<data_dir>/loose-feeds.db` | SQLite metadata: articles, history, feed ETag / Last-Modified state. |
| `<data_dir>/vectors.lance` | LanceDB directory holding embedding vectors. |

Both stores are created on first launch via [`src/loose_feeds/store/migrations.py`](../src/loose_feeds/store/migrations.py), which is also the authoritative location for forward-only schema changes (see [`plan/feature-schema-migration-infra-1.md`](../plan/feature-schema-migration-infra-1.md)).

The rebuild procedure below remains the recovery path for irrecoverable corruption or LanceDB schema changes that cannot be expressed as a SQLite migration; it is no longer how routine schema evolution is performed.

## Logs

[`scripts/install_launchd.py`](../scripts/install_launchd.py) writes:

- `$LOOSE_FEEDS_LOG_DIR/loose-feeds.out.log` (stdout — typically empty; the app does not print to stdout)
- `$LOOSE_FEEDS_LOG_DIR/loose-feeds.err.log` (stderr — Python's `logging.basicConfig` defaults here, so all INFO+ application logs and uvicorn output land in this file)

`LOOSE_FEEDS_LOG_DIR` defaults to `~/Library/Logs/loose-feeds/`.

Tail both files when diagnosing a crash loop:

```sh
tail -F ~/Library/Logs/loose-feeds/loose-feeds.{out,err}.log
```

Two warnings are emitted by the startup checks in [`src/loose_feeds/__main__.py`](../src/loose_feeds/__main__.py) and worth recognizing:

- `sites.toml not found at <path>` — operator has not created the feed list yet. The process keeps running; ingest is a no-op until the file exists (REQ-010).
- `found N pending article(s) with missing content` — a previous ingest crashed between the SQLite insert and content fetch. See "Recovery" below.

## Inspecting `sites.toml` parse errors

`load_sites` swallows TOML errors and logs them at `ERROR` level so a bad edit does not crash the resident process (CON-005).

Look for `failed to parse sites.toml` in the err log; the message includes the parse position.

To validate locally before reloading:

```sh
uv run python -c "from loose_feeds.config.sites import load_sites; \
  print(load_sites('<data_dir>/sites.toml'))"
```

An empty list with no error means the file parsed but contained no `[[site]]` entries.

## Triggering ingest manually

The scheduled job runs every `LOOSE_FEEDS_INGEST_INTERVAL_SEC` seconds (default 1800).

To force a run without waiting:

```sh
curl -XPOST http://127.0.0.1:8765/api/jobs/ingest
```

The endpoint returns `{"started": true}` immediately and runs the job in the background.

## Rebuild procedure

When a LanceDB schema change cannot be migrated in place, or one of the stores is corrupted past the point where the application can boot, rebuild from scratch:

```sh
LABEL="${LOOSE_FEEDS_LABEL:-local.loose-feeds}"
# `bootout` is allowed to fail when the agent is not currently loaded
# (e.g. on a clean machine or after a previous manual bootout).
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist" || true
rm -rf "$HOME/Library/Application Support/loose-feeds/loose-feeds.db" \
       "$HOME/Library/Application Support/loose-feeds/vectors.lance"
launchctl bootstrap "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist"
```

`sites.toml` is preserved.

The next scheduled (or manually triggered) ingest repopulates both stores.

History is lost — only run this when the in-place migration path is not viable.

## Reinstalling / removing the launchd agent

Re-running the installer reloads the agent in place:

```sh
scripts/install_launchd.py
```

To remove it entirely:

```sh
LABEL="${LOOSE_FEEDS_LABEL:-local.loose-feeds}"
launchctl bootout "gui/$(id -u)" "$HOME/Library/LaunchAgents/$LABEL.plist" || true
rm "$HOME/Library/LaunchAgents/$LABEL.plist"
```

## Tuning knobs

These are the operational tuning constants — values measured against observed
data, changed at a roughly weekly cadence per [PRD §8 OQ](prd.md#8-phasing).
They live in source rather than `AppSettings` / `sites.toml` because the
operator is the developer, and `git log -p <file>` is then the tuning history
(see CON-801 in [`plan/feature-prefilter-multimodal-1.md`](../plan/feature-prefilter-multimodal-1.md) and CON-703 in
[`plan/feature-prefilter-anchor-1.md`](../plan/feature-prefilter-anchor-1.md) for the rationale).

The name links to `file:line` for the current value — open the link to read the
authoritative value and the in-source docstring rather than relying on a
duplicated table value here.

Algorithmic safety bounds (k-means convergence parameters, RNG seeds) are NOT
listed here; those are not "observe-and-tune" knobs.

### Pre-filter (`domain/prefilter.py`)

| Knob | Role | When to tune | Observable signal |
|------|------|--------------|-------------------|
| [`HISTORY_THRESHOLD`](../src/loose_feeds/domain/prefilter.py#L37) | Below this many `interested` interactions, fall back to unfiltered pending | Lift if early top-N feels noisy; lower if useful ranking is delayed too long after onboarding | `strategy_applied == "vector_topk_fallback_history"` in `list_pending_articles` responses |
| [`CLUSTER_COUNT`](../src/loose_feeds/domain/prefilter.py#L41) | k for the multi-modal positive centroid (range 3–5 per PRD §8 OQ) | Raise after observing one cluster dominates assignment for ≥1 week | `cluster_id` distribution across returned items; per-cluster hit rate in the recommender |
| [`EXPLORATION_RATIO`](../src/loose_feeds/domain/prefilter.py#L45) | Fraction of `limit` reserved for uniformly-sampled exploration / random-bypass (PRD §7) | Lower if `is_exploration=true` items consistently waste recommender tokens; raise if recall regressions go undetected | Count of `is_exploration=true` items in `list_pending_articles` and their downstream `recommended`-rate |
| [`ANCHOR_THRESHOLD_SIMILARITY`](../src/loose_feeds/domain/prefilter.py#L56) | Cosine-similarity floor for anchor force-insertion | Likely too permissive at 0.5 for category-level anchors under `voyage-3` — raise toward 0.6–0.65 from operational `forced`-count observation (PRD §8 OQ) | Count of items where `matched_anchors` is non-empty; manual judgement of `forced` precision |

### Ingest backoff (`ingest/pipeline.py`)

The per-URL exponential backoff base is **not** a separate knob: it is sourced
from `ingest_interval_sec` at every `run_ingest` call so changing the
scheduler cadence stretches the backoff windows automatically (formula:
`backoff(N) = ingest_interval_sec * 2**N`, capped at the row below). To
shorten or lengthen retries, change `LOOSE_FEEDS_INGEST_INTERVAL_SEC`.

| Knob | Role | When to tune | Observable signal |
|------|------|--------------|-------------------|
| [`_FAILURE_BACKOFF_MAX_SECONDS`](../src/loose_feeds/ingest/pipeline.py#L35) | Ceiling on the backoff schedule (default 24 h, reached at ~6 failures) | Lower if a transient outage starves a high-priority feed for a day; raise if recovery hammers a flaky origin too aggressively | `failure_count` distribution in `failed_entries` |

### `AppSettings`-backed knobs

These knobs read from environment variables (`LOOSE_FEEDS_*`) and propagate
to every consumer through `AppSettings`, so a single override applies
everywhere the value is used.

| Knob | Role | When to tune | Observable signal |
|------|------|--------------|-------------------|
| [`http_timeout_sec`](../src/loose_feeds/config/settings.py#L29) (`LOOSE_FEEDS_HTTP_TIMEOUT_SEC`) | Per-request timeout for every outbound `httpx.AsyncClient` (HTTP API, MCP stdio, ingest fallback) | Raise if slow origins routinely exceed the cap; lower to fail-fast on a flaky network | `httpx.ReadTimeout` / `httpx.ConnectTimeout` lines in `loose-feeds.err.log` |

### Other module-level operational knobs

| Knob | Role | When to tune | Observable signal |
|------|------|--------------|-------------------|
| [`search.py` over-fetch multiplier `k * 4`](../src/loose_feeds/domain/search.py#L38) | Status post-filter requires LanceDB to return more candidates than `k`; multiplier is the heuristic budget | Raise if a status filter on a sparse cohort (e.g., `recommended` in a sea of `pending`) systematically returns short results | Returned `len(hits) < k` despite ample matching candidates |
| [`VoyageEmbedder.batch_size`](../src/loose_feeds/embed/voyage.py#L28) | Per-call batch to the Voyage API | Raise to amortize HTTPS round-trips; lower if hitting rate limits | Embedding RPS in logs / Voyage dashboard |

## Troubleshooting

- **`launchctl bootstrap` complains the service is already loaded.** The installer calls `launchctl bootout` first and ignores its exit code, so this should not occur via the script. If you bootstrapped by hand, run `launchctl bootout "gui/$(id -u)" <plist>` once and retry.
- **The agent exits immediately and `KeepAlive` keeps restarting it.** Check `loose-feeds.err.log` for a Python traceback. The most common causes are a missing `uv` on the launchd-resolved `PATH` (the installer captures the calling shell's `PATH` into the plist) and a corrupt LanceDB directory after an interrupted write (rebuild as above).
- **`uv` path stops working after `mise upgrade`.** The installer resolves `uv` once via `shutil.which("uv")` and bakes the absolute path into the plist. If `uv` lives behind `mise` shims and a regeneration moves it, the agent will fail to spawn. Re-run `scripts/install_launchd.py` to refresh the bundled path.
- **Embedding calls fail at startup or during ingest.** Verify `VOYAGE_API_KEY` (or `LOOSE_FEEDS_VOYAGE_API_KEY`) is exported in the agent's environment — `build_embedder` raises `RuntimeError` mentioning `VOYAGE_API_KEY` when neither is set. A 401 / 403 from the upstream API means the key is wrong or revoked; reissue from the [Voyage AI API keys page](https://docs.voyageai.com/docs/api-key-and-installation). If calls time out, confirm outbound HTTPS to `api.voyageai.com` is allowed by the host's network policy.

# Operations

Practical reference for running Loose Feeds as a launchd-resident service.

For setup and the HTTP / MCP entry points see [`README.md`](../README.md); for the architectural intent see [`docs/prd.md`](prd.md) and [`plan/feature-mvp-1.md`](../plan/feature-mvp-1.md).

## Data layout

Default `data_dir` is `~/Library/Application Support/loose-feeds`, override with `LOOSE_FEEDS_DATA_DIR`.

| Path | Purpose |
| --- | --- |
| `<data_dir>/sites.toml` | Feed list (operator-edited). Override path with `LOOSE_FEEDS_SITES_TOML_PATH`. |
| `<data_dir>/loose-feeds.db` | SQLite metadata: articles, articles_audit (write log, with UPDATE rows carrying per-column diffs (v8+) rather than full snapshots), feed ETag / Last-Modified state. |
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
| [`http_timeout_sec`](../src/loose_feeds/config/settings.py#L29) (`LOOSE_FEEDS_HTTP_TIMEOUT_SEC`) | Per-request timeout for every outbound `httpx.AsyncClient` (HTTP API + MCP mount, ingest fallback) | Raise if slow origins routinely exceed the cap; lower to fail-fast on a flaky network | `httpx.ReadTimeout` / `httpx.ConnectTimeout` lines in `loose-feeds.err.log` |

### Other module-level operational knobs

| Knob | Role | When to tune | Observable signal |
|------|------|--------------|-------------------|
| [`search.py` over-fetch multiplier `k * 4`](../src/loose_feeds/domain/search.py#L38) | Status post-filter requires LanceDB to return more candidates than `k`; multiplier is the heuristic budget | Raise if a status filter on a sparse cohort (e.g., `recommended` in a sea of `pending`) systematically returns short results | Returned `len(hits) < k` despite ample matching candidates |
| [`VoyageEmbedder.batch_size`](../src/loose_feeds/embed/voyage.py#L28) | Per-call batch to the Voyage API | Raise to amortize HTTPS round-trips; lower if hitting rate limits | Embedding RPS in logs / Voyage dashboard |

## Sites requiring a browser

Some sites cannot be ingested through `httpx`:

- **Cloudflare JS challenge** (`cf-mitigated: challenge`): the server expects the client to run Turnstile JS and present a `cf_clearance` cookie. Header tweaks have no effect.
- **JS-rendered SPAs**: the server returns `200 OK` with an empty shell; `trafilatura` extracts nothing.

For these, set `requires_browser = true` on the site's `sites.toml` row. The flag is orthogonal to feed-vs-scrape — set it on either shape.

```toml
[[site]]
id = "example-blog"
name = "Example Blog"
feed_url = "https://blog.example.com/feed/"
requires_browser = true
```

### When to flag

Flag a site after observing one of:

- Repeated `403` rows in `failed_entries` (`last_error = "extract"`) for that host, with no header / cookie tweak helping.
- Successful HTTP fetches but `last_error = "empty"` rows — `trafilatura` sees no body because the article content is JS-injected.

If neither pattern matches, leave the flag off — Playwright is roughly 10× slower per fetch than `httpx`.

### Registering a site that needs the browser

Three paths:

1. **Discover with "Retry with browser"** *(recommended)*. Paste the URL into the `/sites` discover form. If the httpx-path discover fails with `needs_js` or an `UnreachableURLError` (which Cloudflare-challenged sites surface as), the error fragment renders a **Retry with browser** button. Clicking it re-runs the same discover flow through Playwright, with the candidate host transiently widened in the SSRF allowlist for the duration of the call. On success the operator picks a candidate as usual; the resulting `add_site` POST should be sent with `requires_browser=true` so ingest takes the browser path going forward.
2. **Direct `POST /api/sites` with `requires_browser=true`**. Skips discover entirely. You provide `feed_url` or `index_url`+`article_url_pattern` yourself. The endpoint probes the URL via the browser before persisting; a probe failure surfaces as 502.
3. **Hand-edit `sites.toml`** + restart. Always works, no probe.

Discover itself is NOT auto-routed through the browser — operator opt-in is required on every retry so we honor the "no automatic browser cost" invariant.

### Installing the browser extra

The `playwright` package is an optional dependency, and Chromium itself is a ~200 MB binary downloaded separately. Run both:

```sh
uv sync --extra browser
uv run playwright install chromium
```

On startup, if `sites.toml` lists any `requires_browser = true` row but `playwright` is not importable, `loose-feeds` raises `MissingPlaywrightError` with the install command — fail-fast rather than discovering the issue at the first ingest tick.

### What happens at runtime

- Playwright **does not start at process boot**. The first time a flagged site is hit (ingest tick, manual submit of a matching URL, or `POST /api/sites` with `requires_browser=true`), `Components.ensure_browser` launches Chromium and opens a persistent context.
- The persistent context's cookies — including `cf_clearance` — are saved to `data_dir/browser_state.json` on graceful shutdown and loaded back on the next start, so the challenge is not re-solved every tick.
- The browser context is started with a User-Agent override that strips the `Headless` marker from Playwright's default UA (`Mozilla/5.0 (...) Chrome/<bundled-version> Safari/537.36` instead of the default `... HeadlessChrome/<bundled-version> ...`). This is load-bearing for Cloudflare-protected sites: Cloudflare's first-line bot check pattern-matches on the `HeadlessChrome` substring and serves a challenge headless Chromium cannot solve (the challenge JS deliberately stalls, `cf_clearance` is never issued, and ingest stalls until the page load timeout). The version interpolated into the override comes from `browser.version` so it stays in sync with whatever Chromium Playwright bundles — re-running `uv run playwright install chromium` after a `playwright` package upgrade picks up the new version automatically.
- Concurrent browser fetches are capped at 2 (`BROWSER_CONCURRENCY` in [`ingest/browser.py`](../src/loose_feeds/ingest/browser.py)). Raising the cap inflates peak memory without a workload that benefits at this app's scale.
- SSRF is enforced in two layers (REQ-913): an entry-point host check before `page.goto`, and a `context.route("**/*", handler)` interceptor that aborts any in-page subresource / redirect to a host not in the allowlist. The allowlist is the union of `sites.toml`-registered hosts, the Cloudflare challenge subresource hosts (`BROWSER_INFRA_HOSTS`), and the request-time `add_site` candidate host (transient, override-only).

### Verifying state persistence

After a clean shutdown (`SIGTERM` to the FastAPI process, or `Ctrl-C` in foreground):

```sh
$ ls -lh "$LOOSE_FEEDS_DATA_DIR/browser_state.json"
-rw-r--r--  1 you  staff   8.2K Mar 12 02:14 .../browser_state.json
$ jq '.cookies | map(select(.name == "cf_clearance")) | length' "$LOOSE_FEEDS_DATA_DIR/browser_state.json"
1
```

If the file is missing or has zero cookies after a successful navigation, the storage path is not being persisted — check stderr for the `failed to persist browser storage_state to ...` warning. The most common cause is the file's directory not being writable.

### After upgrading Chromium

`uv run playwright install chromium` after a `playwright` package bump replaces the bundled Chromium with a new version, and `ensure_browser` picks up the new version automatically through `browser.version` in the User-Agent override. The persisted `cf_clearance` cookies in `browser_state.json`, however, were issued by Cloudflare bound to the **previous** UA. The next browser-routed fetch will:

1. Send the stale `cf_clearance` with the new UA.
2. Get rejected by Cloudflare → 403 challenge.
3. Solve the challenge using the new UA (still without `HeadlessChrome`, so it passes the first-line check).
4. Receive a fresh `cf_clearance` bound to the new UA, overwrite `browser_state.json` on shutdown.

So the system **self-heals** on the first ingest tick after the upgrade — the only user-visible cost is one extra round-trip per flagged site. If you observe persistent 403s after a Chromium upgrade (the self-heal failed for some reason), delete `browser_state.json` to force a fully cold re-solve.

### Re-extracting an article

`POST /api/articles/{id}/re-extract` re-runs fetch + extract + embed against an existing article and overwrites the body + vector in place. The article's `status`, `summary`, `reject_reason`, and feedback signals are preserved by construction; the `refresh_article_body` write itself is captured by the UPDATE trigger as a diff-format audit row (the row's `new_row` JSON contains the `fetched_at` and `updated_at` keys that advanced; status and feedback-signal keys are absent because they did not change). See [`src/loose_feeds/store/audit.py`](../src/loose_feeds/store/audit.py) for the recipe convention.

Use it to back-apply quality improvements (a new flag, an extractor fix) to existing rows without losing user decisions. The pending UI surfaces a Re-extract button per row.

If the article's `source_id` matches a `requires_browser = true` site, re-extract routes through the browser automatically. Pass `?force_browser=true` to route a submit-origin (`source_id = null`) article through Playwright when you know it needs that transport.

The operation deliberately does NOT consult or update `failed_entries` — the operator's intent is "try again unconditionally"; a new failure surfaces as `422` (empty body) or `502` (transport error) and does not start a backoff cycle. `excluded_urls` is also not consulted: re-extract refreshes an existing article's body and is orthogonal to the "block future ingest of this URL" semantic that exclusion provides.

**Concurrency note**: re-extracts that need the browser-allowlist override (`force_browser=true` on a submit-origin article, or the `add_site` probe path) serialize behind one bundle-level lock. Bouncing through ten submit-origin re-extracts in rapid succession from the pending UI can serialize for up to `LOOSE_FEEDS_HTTP_TIMEOUT_SEC` per row. This is not the hot path — site-registered re-extracts run under the regular `BROWSER_CONCURRENCY` semaphore (default 2) without taking the override lock.

## Troubleshooting

- **`launchctl bootstrap` complains the service is already loaded.** The installer calls `launchctl bootout` first and ignores its exit code, so this should not occur via the script. If you bootstrapped by hand, run `launchctl bootout "gui/$(id -u)" <plist>` once and retry.
- **The agent exits immediately and `KeepAlive` keeps restarting it.** Check `loose-feeds.err.log` for a Python traceback. The most common causes are a missing `uv` on the launchd-resolved `PATH` (the installer captures the calling shell's `PATH` into the plist) and a corrupt LanceDB directory after an interrupted write (rebuild as above).
- **`uv` path stops working after `mise upgrade`.** The installer resolves `uv` once via `shutil.which("uv")` and bakes the absolute path into the plist. If `uv` lives behind `mise` shims and a regeneration moves it, the agent will fail to spawn. Re-run `scripts/install_launchd.py` to refresh the bundled path.
- **Embedding calls fail at startup or during ingest.** Verify `VOYAGE_API_KEY` (or `LOOSE_FEEDS_VOYAGE_API_KEY`) is exported in the agent's environment — `build_embedder` raises `RuntimeError` mentioning `VOYAGE_API_KEY` when neither is set. A 401 / 403 from the upstream API means the key is wrong or revoked; reissue from the [Voyage AI API keys page](https://docs.voyageai.com/docs/api-key-and-installation). If calls time out, confirm outbound HTTPS to `api.voyageai.com` is allowed by the host's network policy.

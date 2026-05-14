---
goal: Persist per-site fetch / ingest health and surface it as badges on the `/sites` page so silently-broken feeds are observable without `grep`ing logs.
version: 1.0
date_created: 2026-05-13
owner: irisTa56
status: 'Completed'
tags: ['feature', 'monitoring', 'observability', 'pre-operation']
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-green)

## Implementation summary

Landed against the as-built migration framework (no parallel `SCHEMA`
constant; `MIGRATIONS` is the source of truth — see
[`store/migrations.py`](../src/loose_feeds/store/migrations.py)'s module
docstring and the deviation note in
[`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md#8-deviations-during-implementation)).
That makes TASK-602 a no-op: there is no `SCHEMA` to extend, and TASK-601's
ALTER statements carry every DB — fresh or pre-existing — to v2 via the
same code path. The PRAGMA-table_info idempotency guard is still in place
because the runner contract mandates SHOULD-level idempotency for
`apply_sqlite`.

One contract change worth flagging for future readers:
`upsert_feed_state(..., etag=None, last_modified=None)` no longer overwrites
those columns to NULL — the new COALESCE semantic treats caller-side `None`
as "do not change." The 304 path in `rss.py` relies on this so it does not
need a special-case branch to read the existing row before writing.

This is the second of the three [`Pre-operation hardening`](../docs/prd.md#8-phasing) plans in PRD §8. It is also the first feature plan to ride on the migration framework from [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md); a migration entry (v2) lands together with this plan to extend the SQLite `feeds` table.

Today, fetch failures (`src/loose_feeds/ingest/rss.py:87`, `rss.py:101`, `rss.py:106`, `src/loose_feeds/ingest/scrape.py:46`, `scrape.py:49`, `scrape.py:56`, `scrape.py:61`) are logged at `ERROR` level and immediately discarded. The pipeline's only persistent state for fetch health is `feeds.last_fetched_at`, which is updated on success only. A feed that has been 404 for a month is therefore invisible without `grep`ing log files — there is no surface where an operator can ask "which of my sites are silently broken?" PRD §7 promotes this from Phase 2 to pre-operation hardening because the existing failure-policy plan ([`plan/feature-ingest-failure-policy-1.md`](feature-ingest-failure-policy-1.md)) established the **detect → suppress → present → judge → act** lifecycle for per-article failures, and shipping operation without the same lifecycle for per-site failures leaves a known monitoring gap.

The plan delivers three things:

1. A v2 schema migration that adds four columns to the `feeds` table: `last_success_at`, `consecutive_failures`, `last_entry_published_at`, `last_new_article_at`.
2. Pipeline integration that updates these columns on every fetch attempt (success or failure) and on every `_Outcome.NEW` outcome.
3. A health column on the existing `/sites` HTMX page rendering one of three badges per site (Healthy / Stale / Dead), with a detail row exposing the underlying counters.

The "no new entries for `k × half_life_days`" staleness signal described in PRD §7 is reframed slightly: the implementation uses `last_new_article_at` (the timestamp of the most recent `_Outcome.NEW` we recorded for the site), not `last_entry_published_at` (the source-supplied timestamp of the most recent entry). Rationale: scrape-backed sites have `published_at = NULL` for every article (PRD §5.1), so `last_entry_published_at` is meaningless for them, while `last_new_article_at` works uniformly. `last_entry_published_at` is still persisted because PRD §7 names it and it carries informational value for feed-backed sites ("the source's freshest post timestamp"), but the badge logic reads `last_new_article_at`. This deviation is called out explicitly so the next reader does not assume the PRD wording is wrong.

The per-site half-life from `sites.toml` is **not** consulted by the staleness threshold in v1 because half-life is Phase 2 (`P-204`). A single module-level constant `STALE_THRESHOLD_SECONDS` (default 14 days, matching the future default half-life from PRD §5.2) is used instead. When half-life lands, the threshold formula gains a `k × half_life_seconds` term and this constant becomes the fallback for sites without an explicit half-life.

**What this plan does NOT detect.** v1's `consecutive_failures` counts **upstream fetch** failures only — the channel between us and the site is broken (HTTP / DNS / TLS error, status `>= 400`, RSS parse failure, scrape index parse failure, invalid `article_url_pattern`). It does NOT count **per-article extraction** failures inside `_process_entry`: a site whose every article 404s on `_safe_extract`, or whose extracted body comes back empty, will stay Healthy in this surface forever even as the failure-policy plan's [`/failures`](feature-ingest-failure-policy-1.md) page fills with rows for that site. Selector-rot detection — the empty-extraction alarm in PRD §7 — is the symmetric per-site signal for that class of failure and is deferred to Phase 2 (ALT-604) because it pairs with the Phase 2 selector-inference work for non-RSS sites. Two consequences are worth restating up front: (a) the Introduction's "silently broken" framing is bounded to upstream fetch in v1; (b) a future contributor reading the plan should not assume `consecutive_failures` will start counting extraction failures retroactively when selector inference lands — the empty-extraction alarm will be a separate counter on the same surface, not a redefinition of this one.

## 1. Requirements & Constraints

- **REQ-601**: The SQLite `feeds` table MUST gain four nullable / defaulted columns: `last_success_at INTEGER`, `consecutive_failures INTEGER NOT NULL DEFAULT 0`, `last_entry_published_at INTEGER`, `last_new_article_at INTEGER`. The migration MUST ship as `Migration(version=2, ...)` in the registry introduced by [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md). It is the proving ground for that framework — if the migration cannot be expressed cleanly within the framework, the framework needs revision.
- **REQ-602**: Every feed-fetch path (`fetch_feed` in `src/loose_feeds/ingest/rss.py`, `fetch_scrape_index` in `src/loose_feeds/ingest/scrape.py`) MUST classify each attempt as success or failure and persist the outcome:
  - **Success** = HTTP 200 with a parseable body, OR HTTP 304 Not Modified, OR (scrape) HTTP 200 with the index page parsed without exception. On success: set `last_success_at = now`, set `consecutive_failures = 0`.
  - **Failure** = `httpx.HTTPError`, HTTP status `>= 400`, RSS parse failure with zero entries, invalid `article_url_pattern`. On failure: increment `consecutive_failures` by 1. `last_success_at` is NOT touched.
  - Both paths MUST also update `last_fetched_at = now` to preserve the existing behavior (this is the only field touched today).
- **REQ-603**: The ingest pipeline (`_process_entry` in `src/loose_feeds/ingest/pipeline.py`) MUST update `last_new_article_at = now` whenever it returns `_Outcome.NEW`. The update keys on `site_id`, which is available on the `FeedEntry`. Updates from `_Outcome.DUPLICATE`, `_Outcome.SKIPPED`, `_Outcome.FAILED` MUST NOT touch this column.
- **REQ-604**: `last_entry_published_at` MUST be updated on every successful RSS fetch where at least one entry carries a `published_at`: set to `max(entry.published_at for entry in parsed_entries if entry.published_at is not None)`. Scrape-backed sites never populate this field. The field is informational (the badge logic does NOT read it), so v1 accepts simple overwrite via TASK-606's `COALESCE` semantic — a feed regression or correction can legitimately deliver a smaller max-of-batch and overwriting is fine. The earlier draft mandated `MAX` semantics; that was withdrawn after review because the only reader of the column is the detail-row display, where one tick's stale value is not operationally meaningful.
- **REQ-605**: The `/sites` HTMX page MUST render a health badge in each site row, computed in the route handler from the `feeds` row for that site:
  - **Dead** (red): `consecutive_failures >= DEAD_THRESHOLD_FAILURES` (default `3`).
  - **Stale** (yellow): `last_new_article_at IS NOT NULL` AND `now - last_new_article_at > STALE_THRESHOLD_SECONDS` (default `14 * 86400`). Mutually exclusive with Dead — Dead wins.
  - **Unfetched** (gray, neutral): no `feeds` row exists for this site (the site was added to `sites.toml` but no ingest pass has touched it yet). This is the only "no signal" state; it is NOT Healthy.
  - **Healthy** (green): everything else.
- **REQ-606**: Each site row on `/sites` MUST be expandable (HTMX `hx-get` to a detail fragment) to display the raw counters: `last_success_at`, `consecutive_failures`, `last_new_article_at`, `last_entry_published_at`. Absolute timestamps formatted as local ISO; the badge view itself is read-at-a-glance.
- **REQ-607**: Health computation MUST live in a single function `compute_health(state: FeedState | None, now: int) -> FeedHealth` in `src/loose_feeds/domain/health.py`. The web route, any future MCP exposure, and any future API endpoint MUST consume this single function — duplicating the threshold logic in templates or routes is a known drift source (PAT-001 spirit). `FeedHealth` is `Literal["healthy", "stale", "dead", "unfetched"]`.
- **REQ-608**: Threshold constants (`DEAD_THRESHOLD_FAILURES`, `STALE_THRESHOLD_SECONDS`) MUST live as module-level constants in `src/loose_feeds/domain/health.py`. Per-site override via `sites.toml` is **out of scope for v1**. When the Phase 2 time-decay plan ships per-site half-life, the staleness formula becomes `k × half_life_seconds`, falling back to `STALE_THRESHOLD_SECONDS` when the site has no explicit half-life. That extension is a follow-on plan, not a hidden requirement here.
- **CON-601**: The `FeedState` dataclass in `src/loose_feeds/store/sqlite.py:81-86` MUST be extended in place. The existing four-field tuple is consumed only by `get_feed_state` callers in `rss.py`; adding optional fields keeps the dataclass frozen and backward-compatible for tests that build `FeedState` directly.
- **CON-602**: `upsert_feed_state` in `src/loose_feeds/store/sqlite.py:436` is currently called from two sites in `rss.py` and zero in `scrape.py`. The signature MUST accept the new fields as keyword-only parameters with default `None` (no update). A failure-only call site passes `consecutive_failures=` and leaves the other new fields at default; a success call site passes `last_success_at=`, `consecutive_failures=0`, and (RSS only) `last_entry_published_at=`. The "no update" semantic uses SQL `COALESCE(?, existing_column)` so partial upserts work cleanly.
- **CON-603**: `consecutive_failures` is an **INTEGER NOT NULL DEFAULT 0** column. The migration MUST set it to 0 for existing `feeds` rows (the DEFAULT handles this for `ALTER TABLE ADD COLUMN` in SQLite). No NULL state is acceptable — the threshold check `>= 3` would behave unexpectedly on NULL.
- **CON-604**: The health column on `/sites` is read-only. Operators cannot manually mark a site Healthy or reset `consecutive_failures` from the UI. The remediation path for a Dead site is the existing site-management surface (delete + re-discover, or remove + re-add). Adding manual reset is a separate decision (likely never warranted — fix the actual fetch failure or remove the site).
- **PAT-601**: Badge rendering and detail-row rendering MUST follow the existing HTMX patterns established by the `/failures` page (`src/loose_feeds/web/routes.py`, around the failure-policy plan's `REQ-407`/`REQ-408` implementation). One inline fragment per row for the badge, an `hx-get` swap for the detail expansion.
- **GUD-601**: The `last_entry_published_at` field is deliberately kept even though `last_new_article_at` drives the badge (see Introduction). Future readers may be tempted to drop it as dead state — DON'T. It is the only field that reflects what the **source** thinks is recent versus what we **observed** to be recent, and the divergence is diagnostic information when investigating a stale-but-not-dead feed.

## 2. Implementation Steps

### Implementation Phase 1 — Schema migration

- GOAL-601: Land the v2 migration in the framework, with the `feeds` table extended and existing rows defaulted correctly.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-601 | In `src/loose_feeds/store/migrations.py` (created by [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md)), append a `Migration(version=2, description="extend feeds with health columns", apply_sqlite=_v2_apply_sqlite, apply_lance=None)` entry. Define `_v2_apply_sqlite(conn)` to execute four `ALTER TABLE feeds ADD COLUMN ...` statements: `last_success_at INTEGER`, `consecutive_failures INTEGER NOT NULL DEFAULT 0`, `last_entry_published_at INTEGER`, `last_new_article_at INTEGER`. Idempotency guard: read `PRAGMA table_info(feeds)` first and skip any column that already exists. Rationale: this is required so a **fresh** DB — where `executescript(SCHEMA)` (TASK-602) has already created the table at the v2 shape — passes through v2's `apply_sqlite` as a no-op (the REQ-511 SCHEMA-as-current convention from Plan A). It is **not** a rehearsal for LanceDB idempotency (no `apply_lance` on this migration); it is direct REQ-511 compliance plus SHOULD-level REQ-510 SQLite idempotency. | ✅ | 2026-05-14 |
| TASK-602 | Update `SCHEMA` in `src/loose_feeds/store/sqlite.py:36-41` to include the four new columns in the `CREATE TABLE IF NOT EXISTS feeds` block. Per Plan A's REQ-511, `SCHEMA` describes the **latest** shape, and Plan A's TEST-507 catches any divergence between this edit and TASK-601's ALTER statements. A fresh `data_dir` constructs the v2 shape directly via `executescript(SCHEMA)`, then migrations 0→2 walk past v2's `apply_sqlite` as a no-op (TASK-601's idempotency guard). An existing `data_dir` at `user_version = 1` (or 0) picks up the columns via TASK-601's ALTER statements. | ✅ | 2026-05-14 |
| TASK-603 | In `tests/store/test_migrations.py`, add a v1→v2 integration test: start with a SQLite DB at `user_version = 1` and the pre-v2 `feeds` shape (created by overriding `SCHEMA` temporarily or via a hand-rolled `CREATE TABLE`); run `run_migrations(data_dir)`; verify `user_version = 2` and `PRAGMA table_info(feeds)` shows all four new columns with correct types and defaults. | ✅ | 2026-05-14 |

### Implementation Phase 2 — Store layer

- GOAL-602: Extend `FeedState` and `upsert_feed_state` to handle the new fields without breaking existing callers.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-604 | In `src/loose_feeds/store/sqlite.py`, extend `FeedState` (currently `site_id`, `etag`, `last_modified`, `last_fetched_at`) with `last_success_at: int \| None = None`, `consecutive_failures: int = 0`, `last_entry_published_at: int \| None = None`, `last_new_article_at: int \| None = None`. All new fields have defaults so existing test code building `FeedState(site_id=..., etag=..., last_modified=..., last_fetched_at=...)` keeps working. | ✅ | 2026-05-14 |
| TASK-605 | Extend `_row_to_feed_state` (the function reading `SELECT * FROM feeds` rows) to populate the new fields from the row. | ✅ | 2026-05-14 |
| TASK-606 | Extend `upsert_feed_state` signature with keyword-only `last_success_at: int \| None = None`, `consecutive_failures: int \| None = None`, `last_entry_published_at: int \| None = None`, `last_new_article_at: int \| None = None`. Rewrite the SQL to use `COALESCE(?, existing_value)` for every nullable field so callers that pass `None` mean "do not update," and callers that pass a value mean "set to this." For `consecutive_failures` specifically, callers can pass `0` (reset on success) or a positive int (set to that value after the failure-side increment). | ✅ | 2026-05-14 |
| TASK-607 | Add `MetadataStore.record_fetch_success(site_id: str, now: int, *, last_entry_published_at: int \| None = None) -> None`. Internally: `upsert_feed_state(site_id, last_fetched_at=now, last_success_at=now, consecutive_failures=0, last_entry_published_at=last_entry_published_at)`. The thin wrapper exists so callers in `rss.py` and `scrape.py` express intent without spelling the upsert arguments — the boundary between "fetch layer" and "store layer" stays narrow. | ✅ | 2026-05-14 |
| TASK-608 | Add `MetadataStore.record_fetch_failure(site_id: str, now: int) -> None`. Internally: read current row via `get_feed_state`, compute `new_count = (state.consecutive_failures + 1) if state else 1`, call `upsert_feed_state(site_id, last_fetched_at=now, consecutive_failures=new_count)`. The read-then-write race is acceptable because only the ingest scheduler writes (no concurrency between sites' fetches for the same site). | ✅ | 2026-05-14 |
| TASK-609 | Add `MetadataStore.record_new_article(site_id: str, now: int) -> None` performing `upsert_feed_state(site_id, last_new_article_at=now)`. The "max not regress" semantic of REQ-604 is enforced by `_process_entry`'s call ordering (ingest is forward-only in time), not by SQL — making this a vanilla upsert keeps it simple. | ✅ | 2026-05-14 |
| TASK-610 | In `tests/store/test_sqlite.py`, add round-trip tests for the three new accessors: success increments `last_success_at` and zeros `consecutive_failures`; failure increments `consecutive_failures` and does NOT touch `last_success_at`; new-article updates `last_new_article_at`. Use `tmp_metadata_store` fixture. | ✅ | 2026-05-14 |

### Implementation Phase 3 — Pipeline integration

- GOAL-603: Wire success / failure / new-article events into the new accessors at every fetch and every `_Outcome.NEW` site.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-611 | In `src/loose_feeds/ingest/rss.py`, replace the three `return []` failure paths (transport error at line 87, HTTP `>= 400` at line 101, parse failure at line 106) with: emit the same `logger.error` line, call `store.record_fetch_failure(site.id, now)`, then `return []`. The two existing `upsert_feed_state` success paths (lines 93-98 for 304, lines 113-118 for 200) are replaced with `store.record_fetch_success(site.id, now, last_entry_published_at=...)`. For the 200-path, `last_entry_published_at` is computed as `max((e.published_at for e in entries if e.published_at), default=None)`. For 304, the call is simply `record_fetch_success(site.id, now)` — `last_entry_published_at` defaults to `None`, and TASK-606's `COALESCE(?, existing_column)` semantic preserves the prior `etag` / `last_modified` automatically. No special 304-only code path is needed. | ✅ | 2026-05-14 |
| TASK-612 | In `src/loose_feeds/ingest/scrape.py`, mirror the same change at all five failure paths: transport error at `:46`, HTTP `>= 400` at `:49`, HTML parse exception at `:56`, regex compile error at `:61`, plus the fifth path the prose under REQ-602 enumerates (verify during implementation that the four explicit `logger.error` sites plus the silent `return []` cover the five failure classes). Add a success-path `record_fetch_success(site.id, now)` call before the function returns the entry list. Today scrape.py has no `upsert_feed_state` call at all on success, so `last_fetched_at` for scrape sites is never updated — this plan fixes that as a side effect. No `last_entry_published_at` for scrape sites per REQ-604. | ✅ | 2026-05-14 |
| TASK-613 | In `src/loose_feeds/ingest/pipeline.py`, in `_process_entry`, immediately before `return _Outcome.NEW` at the end of the success path, call `ctx.meta.record_new_article(entry.site_id, now)`. The `entry.site_id` is already on the `FeedEntry` dataclass. `now` is the same `int(time.time())` already in scope. User-submitted URLs do NOT take this path: `submit_url` in `domain/submit.py` inserts pending rows via a separate code path with no `site_id` binding (the URL is operator-driven, not associated with a `sites.toml` entry), so submitted articles correctly never advance any site's staleness clock. This is a load-bearing design assumption — if `submit_url` ever grows a `site_id` association, this task needs revisiting. | ✅ | 2026-05-14 |
| TASK-614 | In `tests/ingest/test_rss.py` and `tests/ingest/test_pipeline_errors.py`, add: (a) a fetch success scenario where `record_fetch_success` is called with the correct `last_entry_published_at` value; (b) a fetch failure scenario asserting `consecutive_failures` is exactly 1 after one failure from a clean state; (c) a NEW-outcome scenario where `record_new_article` is called; (d) a multi-NEW scenario where `record_new_article` is called once per NEW (verify call count, not just "called"); (e) a fail-fail-fail-success sequence asserting `consecutive_failures` reaches 3 then is reset to 0 (catches the "happy-path-only test" failure mode flagged by the failure-policy plan retrospective in CLAUDE.md); (f) a 304 response scenario asserting `record_fetch_success` is called AND the row's `etag` / `last_modified` are preserved (the TASK-611 COALESCE behavior). | ✅ | 2026-05-14 |

### Implementation Phase 4 — Domain layer

- GOAL-604: Centralize health computation so the web layer is dumb.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-615 | Create `src/loose_feeds/domain/health.py` (new file). Define `FeedHealth = Literal["healthy", "stale", "dead", "unfetched"]`. Define module-level `DEAD_THRESHOLD_FAILURES: int = 3` and `STALE_THRESHOLD_SECONDS: int = 14 * 86400`. Define `def compute_health(state: FeedState \| None, now: int) -> FeedHealth` implementing REQ-605's decision tree exactly: None → `"unfetched"`; `consecutive_failures >= DEAD_THRESHOLD_FAILURES` → `"dead"`; `last_new_article_at is not None and now - last_new_article_at > STALE_THRESHOLD_SECONDS` → `"stale"`; else → `"healthy"`. | ✅ | 2026-05-14 |
| TASK-616 | In `tests/domain/test_health.py` (new file), exhaustively test the decision tree: each of the four return values from at least one constructed `FeedState`. Boundary tests: exactly `consecutive_failures == DEAD_THRESHOLD_FAILURES` returns `"dead"` (not `"healthy"`); `consecutive_failures == DEAD_THRESHOLD_FAILURES - 1` does not; exactly `now - last_new_article_at == STALE_THRESHOLD_SECONDS` does NOT return `"stale"` (strict inequality per REQ-605); one second past does. | ✅ | 2026-05-14 |

### Implementation Phase 5 — UI

- GOAL-605: Surface the badge and detail row on `/sites` so the operator has a one-glance signal.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-617 | In `src/loose_feeds/web/routes.py`, in the `/sites` route handler, for each `SiteConfig` returned by `list_sites`: call `components.meta.get_feed_state(site.id)`, then `compute_health(state, now)`, and pass the result to the template. Adding a per-site SQLite lookup inside the loop is acceptable — the page is operator-only, low-traffic, and the lookup is a primary-key fetch. | ✅ | 2026-05-14 |
| TASK-618 | Update the `/sites` HTMX template (likely `src/loose_feeds/web/templates/sites.html` — verify path during implementation). Add a "Health" column to the existing site list. Render the badge as a span with one of four CSS classes (`badge-healthy`, `badge-stale`, `badge-dead`, `badge-unfetched`). Match the visual style of the existing failure-count badge on the same page (REQ-407 in `feature-ingest-failure-policy-1.md`). | ✅ | 2026-05-14 |
| TASK-619 | Add `hx-get="/sites/{id}/health-detail"` to the badge / row so clicking expands a detail fragment. Implement the route at `GET /sites/{id}/health-detail` returning a small HTML fragment with the four raw timestamps formatted as ISO-local. The route reads via `get_feed_state` and renders without any further logic. 404 if `site_id` is not in `sites.toml`. | ✅ | 2026-05-14 |
| TASK-620 | In `tests/web/test_sites_ui.py`, add tests for each badge state: an unfetched site renders the unfetched badge; a site with `consecutive_failures >= 3` renders dead; a site with old `last_new_article_at` renders stale; a healthy site renders healthy. Use seeded `feeds` rows via the existing `tmp_metadata_store` fixture; assert on the rendered HTML containing the CSS class name. | ✅ | 2026-05-14 |
| TASK-621 | In `tests/web/test_sites_ui.py`, add a test for the health-detail route: seed a `feeds` row, GET `/sites/{id}/health-detail`, assert the response contains the four timestamps (or "—" for None). 404 case: GET for an unknown `site_id` returns 404. | ✅ | 2026-05-14 |

## 3. Alternatives

- **ALT-601**: Compute staleness from `articles` table on the fly (`SELECT MAX(fetched_at) WHERE source_id = ?`) instead of caching `last_new_article_at` in `feeds`. Rejected because it costs one query per site per page render, and the `/sites` page already does per-site work; adding a per-site `articles` scan is cheap individually but multiplies poorly. Caching in `feeds` keeps the page a primary-key fetch per site and concentrates writes at the one site (the NEW outcome in `_process_entry`).
- **ALT-602**: Time-based dead-feed signal (`now - last_success_at > X`) instead of count-based (`consecutive_failures >= N`). Rejected because count-based naturally pauses while the Mac is off (no ticks → no failures → no false-positive dead signal on wake), whereas time-based would flag every site as dead immediately after a long sleep. PRD §7's "N ticks" phrasing matches the count approach.
- **ALT-603**: Per-site threshold overrides in `sites.toml`. Rejected for v1 (CON-604 / REQ-608) — module constants are sufficient until at least one site demonstrates the need; speculative configurability is wasted surface area. Phase 2's half-life integration will revisit the staleness side.
- **ALT-604**: Empty-extraction alarm (when `_safe_extract` returns None on a working fetch) in the same surface. Deferred — PRD §7 calls it out as a Phase 2 extension paired with selector inference. The hooks (per-site failure counts, a structured surface to surface them) are now in place; the extension is one more counter column + one more threshold.
- **ALT-605**: A dedicated `feed_state` table separate from the existing `feeds` table. Rejected because `feeds` is already keyed by `site_id` and already participates in the same upsert path; splitting creates two writes per fetch and a join on every read. The PRD's "feed_state" wording is a conceptual label, not a schema requirement.

## 4. Dependencies

- **DEP-601**: [`plan/feature-schema-migration-infra-1.md`](feature-schema-migration-infra-1.md) MUST be fully merged and migration v1 in place before this plan can land its v2 migration. Hard dependency — landing this plan first would force a wipe regression.
- **DEP-602**: No new Python packages. `Literal` from `typing`, `pathlib.Path`, `time` are all already in use.

## 5. Files

- **FILE-601**: `src/loose_feeds/store/migrations.py` — modified. Append v2 entry per TASK-601.
- **FILE-602**: `src/loose_feeds/store/sqlite.py` — modified. `SCHEMA`, `FeedState`, `_row_to_feed_state`, `upsert_feed_state` extended; three new accessors added.
- **FILE-603**: `src/loose_feeds/ingest/rss.py` — modified. Failure paths and success paths rewritten to call the new accessors.
- **FILE-604**: `src/loose_feeds/ingest/scrape.py` — modified. Same as RSS; also gains a success-path `record_fetch_success` call where today none exists.
- **FILE-605**: `src/loose_feeds/ingest/pipeline.py` — modified. `_process_entry` gains the `record_new_article` call on the NEW path.
- **FILE-606**: `src/loose_feeds/domain/health.py` — **new**. `FeedHealth` literal, threshold constants, `compute_health`.
- **FILE-607**: `src/loose_feeds/web/routes.py` — modified. `/sites` handler computes health per site; new `/sites/{id}/health-detail` route.
- **FILE-608**: `src/loose_feeds/web/templates/sites.html` (path to verify) — modified. Health column rendered; detail row hooked via HTMX.
- **FILE-609**: `tests/store/test_migrations.py` — modified. v1→v2 integration test added.
- **FILE-610**: `tests/store/test_sqlite.py` — modified. Round-trip tests for the three new accessors.
- **FILE-611**: `tests/ingest/test_rss.py`, `tests/ingest/test_pipeline_errors.py` — modified. Fetch-success / fetch-failure / new-article assertions.
- **FILE-612**: `tests/domain/test_health.py` — **new**. Decision-tree tests.
- **FILE-613**: `tests/web/test_sites_ui.py` — modified. Badge rendering and detail-route tests.

## 6. Testing

- **TEST-601**: v1→v2 migration applies cleanly: `feeds` table gains four columns with correct types and defaults; `user_version` reaches 2 (TASK-603).
- **TEST-602**: `record_fetch_success` zeros `consecutive_failures` and updates `last_success_at` and `last_fetched_at`; `record_fetch_failure` increments `consecutive_failures` and updates only `last_fetched_at`; `record_new_article` updates only `last_new_article_at` (TASK-610).
- **TEST-603**: `compute_health` returns the correct `FeedHealth` for all four cases, with boundary conditions verified (TASK-616).
- **TEST-604**: A multi-NEW ingest pass calls `record_new_article` once per NEW, not once per pass (TASK-614d). This is the test that would catch a future refactor batching the call incorrectly.
- **TEST-605**: A 304 Not Modified response on RSS preserves `etag` / `last_modified` AND updates `last_success_at` AND zeros `consecutive_failures` (TASK-614f). This validates that the COALESCE semantic in TASK-606 carries the prior HTTP-cache headers through a 304-only call to `record_fetch_success(site.id, now)`.
- **TEST-607**: A fail-fail-fail-success failure sequence drives `consecutive_failures` to 3 then back to 0 (TASK-614e), guarding against happy-path-only test regression of the kind flagged in CLAUDE.md's testing-policy retrospective on the failure-policy plan.
- **TEST-606**: Each badge state renders the correct CSS class on `/sites`; the detail route returns the four timestamps or 404 (TASK-620, TASK-621).
- Coverage floor 80% must hold. `compute_health` and `health.py` are small and trivially testable; main coverage cost is the new web template fragment.

## 7. Risks & Assumptions

- **RISK-601**: Pre-v2 `feeds` rows have `consecutive_failures = 0` after migration (DEFAULT 0), so a site that was actually failing before the migration appears Healthy until its next ingest attempt. Accepted: the first post-migration tick reclassifies it correctly, and the only alternative (back-fill from log scraping) is disproportionate effort for one missed tick.
- **RISK-602**: A flapping feed (success, fail, success, fail, …) stays Healthy because `consecutive_failures` resets on every success. PRD §7's failure-mode model treats persistent failure as the badge-worthy signal; transient flaps are not. If flapping becomes a real operational concern, add a `cumulative_failures` counter in a follow-on plan — out of scope here.
- **RISK-603**: `last_new_article_at` is a cached projection of `articles.fetched_at` filtered by `source_id`. A bug in `_process_entry` that miscounts NEW outcomes would diverge cache from source of truth. Mitigation: TASK-614d explicitly asserts call count per outcome, and the only producer is `_process_entry`'s `_Outcome.NEW` return path (TASK-613 documents that `submit_url` is not a producer — this is load-bearing for "single producer" to hold).
- **RISK-604**: `DEAD_THRESHOLD_FAILURES = 3` is an absolute count, not a function of fetch frequency. At the current 30-minute ingest interval, 3 failures = ~1.5 hours to flag dead — reasonable. If a per-site ingest interval ever ships (none planned currently), a site polled daily would take 3 days to flag dead, which is probably too lenient. The follow-on plan that introduces per-site half-life (Phase 2 P-204) should consider whether to also introduce per-site dead-threshold scaling — flagged here so it is not forgotten when half-life lands. ASSUMPTION-601's "tuning is purely a constant change — no design open" understates this: per-site scaling, if needed, is a small design change (one column in `sites.toml`, one parameter to `compute_health`).
- **ASSUMPTION-601**: `DEAD_THRESHOLD_FAILURES = 3` and `STALE_THRESHOLD_SECONDS = 14 days` are starting points, not justified by data. The constants live in `health.py` for cheap absolute-value adjustment. The scaling question is in RISK-604.

## 8. Related Specifications / Further Reading

- [docs/prd.md §7 — Quality Monitoring](../docs/prd.md#7-quality-monitoring)
- [docs/prd.md §8 — Pre-operation hardening](../docs/prd.md#8-phasing)
- [plan/feature-schema-migration-infra-1.md](feature-schema-migration-infra-1.md) — provides the migration framework this plan is the first user of.
- [plan/feature-ingest-failure-policy-1.md](feature-ingest-failure-policy-1.md) — established the detect → suppress → present → judge → act lifecycle and the `/failures` UI pattern this plan parallels at the per-site level.
- [src/loose_feeds/ingest/rss.py](../src/loose_feeds/ingest/rss.py) — current failure paths.
- [src/loose_feeds/ingest/scrape.py](../src/loose_feeds/ingest/scrape.py) — current failure paths.

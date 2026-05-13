---
goal: Stop persistently-failing ingest entries from incurring per-tick retry cost by persisting per-URL failure state in a dedicated `failed_entries` SQLite table and suppressing re-attempts with an exponential backoff curve.
version: 1.0
date_created: 2026-05-13
owner: irisTa56
status: 'Planned'
tags: ['feature', 'ingest', 'failure', 'reliability', 'backoff']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

The ingest pipeline ([src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py)) returns `_Outcome.FAILED` from five distinct call sites: `_safe_extract` returning `None`, the empty-text drop in `_process_entry`, `_safe_embed` returning `None`, `_safe_insert` returning `_Outcome.FAILED` on a non-`IntegrityError` sqlite error, and `_safe_vector_upsert` returning `False`. None of these paths persist a SQLite row, so the canonical-URL dedupe at the top of `_process_entry` cannot suppress the same URL on subsequent ticks. The pipeline therefore re-attempts every broken URL on every scheduler tick forever, with no backoff.

Two latent risks make this critical:

1. **Voyage API rate limit and billing exposure.** `_safe_embed` failures cause the same URL to be re-embedded every tick. Voyage is a paid, rate-limited service.
2. **Crawler-class IP ban from target sites.** `_safe_extract` failures cause the same broken URL to be re-fetched from the same IP every tick, which is indistinguishable from crawler abuse to the target's logs.

This plan introduces a `failed_entries` SQLite table that records per-URL failure state and an exponential backoff curve consulted by `_process_entry` before any HTTP / embed / insert work. Five candidate mechanisms were compared during scoping (preserved as `ALT-401` ... `ALT-405` below); OPTION-B (new table) is chosen as the only one that handles both extract-class and infrastructure-class failures uniformly while surviving process restart and leaving REQ-006 (`Status` as public schema) untouched.

**Scope nuance**: v1 addresses *recurring* failures (the same URL failing tick after tick). It does NOT address a *fresh flood* — a newly-registered site whose index page contains many broken URLs still incurs `per_pass_limit` extract + embed attempts on its first ingest tick, recording each as `failure_count = 1`. Subsequent ticks suppress those URLs, but the initial burst is bounded only by `per_pass_limit` (REQ-305 in [feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md)) × failure-record-rate, not by this plan. The complementary site-level cooldown (ALT-404 / OPTION-E) is the right mitigation for fresh-flood scenarios and is explicitly out of scope; see RISK-403.

The failure-retry behavior itself is pre-existing — it predates the scrape work in [feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md). REQ-305 / ASSUMPTION-303 in that plan flagged the gap with a forward reference to this plan; TASK-420 here rewrites those references to point back at this file.

## 1. Requirements & Constraints

- **REQ-401**: `_process_entry` MUST consult `failed_entries` BEFORE invoking `_safe_extract`. When a row exists for the canonical URL and `now - last_failed_at < backoff_seconds(failure_count)`, `_process_entry` MUST return a dedicated `_Outcome.SKIPPED` value immediately, issuing zero HTTP / embed / insert calls.
- **REQ-402**: `_process_entry` MUST call `record_failure(canon, kind)` at each of the five FAILED-return sites. The `last_error` column captures a short kind tag (`"extract"`, `"empty"`, `"embed"`, `"insert"`, `"vector"`) so operators can distinguish failure classes without scraping logs. The `_safe_*` helpers themselves remain ignorant of the failure-policy layer — their narrow signatures are unchanged.
- **REQ-403**: `failed_entries` rows MUST be cleared whenever the canonical URL is observed to be a success (either freshly inserted or already in `articles`). Clearing is the **caller's** responsibility, not `insert_article`'s — concretely, `_process_entry` clears on both DUPLICATE (canonical URL already in `articles`, so any `failed_entries` row is stale from a lost race or a previous-failure-since-recovered) and NEW outcomes; `submit_url` clears after its successful `insert_article` call. The reason for caller-side rather than encapsulated-in-`insert_article`: `IntegrityError` from a duplicate-insert race aborts a `with self._conn:` transaction *before* a colocated DELETE would run, leaving stale failure state behind. Caller-side clearing closes that gap and keeps `MetadataStore.insert_article` ignorant of the failure-policy layer.
- **REQ-404**: The backoff curve MUST be `min(BASE_SECONDS * 2 ** failure_count, MAX_SECONDS)` with `BASE_SECONDS = 300` (5 min) and `MAX_SECONDS = 86400` (24 hr). After ~9 failures the cap pins at 24 hr. Rationale: at the default 30-min scheduler tick, `failure_count = 1` produces a 10-min suppression — i.e., the next scheduled tick retries on a transient infra hiccup. This means the curve's first step is **effectively a no-op at the default tick interval** by design; it becomes load-bearing only when the failure persists (`failure_count ≥ 3` ⇒ 40 min ≥ tick, the first suppression that actually skips a tick). Indexing the curve on `failure_count` rather than `failure_count - 1` keeps the arithmetic readable ("the n-th failure suppresses for `BASE · 2ⁿ` seconds"); the no-op first step is the cost of that readability.
- **REQ-405**: `_Outcome.SKIPPED` outcomes MUST NOT consume the `per_pass_limit` budget defined in REQ-305 of [feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md). The existing cap guard `if outcome is _Outcome.NEW:` in `run_ingest` already satisfies this; TASK-413 is a verification, not a code change.
- **REQ-406**: `failed_entries` MUST be queryable by canonical_url (primary key lookup) and enumerable for operator audit. No new HTTP / MCP endpoint is added in v1; operators query via direct SQLite access (`sqlite3 "$LOOSE_FEEDS_DATA_DIR/loose-feeds.db" "SELECT * FROM failed_entries ORDER BY last_failed_at DESC"`). The CLAUDE.md operations note documents the location.
- **CON-401**: Schema changes follow the pre-Phase-1 convention (CON-305 in [feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md)): bump the SQLite `SCHEMA` string in [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py), add a startup guard that raises if the table is missing, document `rm -rf "$LOOSE_FEEDS_DATA_DIR"` in CLAUDE.md. No `ALTER TABLE` migration.
- **CON-402**: No external service. State stays in the existing SQLite file alongside `articles`, `history`, and `feeds`.
- **CON-403**: Backoff constants live in [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) as module-level constants, not in `sites.toml`. Per-site override is out of scope for v1; revisit if a real site demonstrates a need for site-specific tuning.
- **PAT-401**: The state machine ([src/loose_feeds/domain/state_machine.py](../src/loose_feeds/domain/state_machine.py)) is NOT touched. Failure state is orthogonal to the `Status` field; this is the structural choice that distinguishes OPTION-B from ALT-401 / ALT-402. PAT-001 ("single state-machine entry point") and REQ-006 (Status as public schema) stand unchanged.
- **GUD-401**: `failed_entries.last_error` is a free-form short string, not a typed enum. Five values are used today (`"extract" / "empty" / "embed" / "insert" / "vector"`); finer classification (HTTP status, trafilatura error code) is deferred until a real diagnostic need surfaces.

## 2. Implementation Steps

### Implementation Phase 1 — Store layer

- GOAL-401: Add the `failed_entries` table and its three `MetadataStore` accessors (`get_failure` / `record_failure` / `clear_failure`). `insert_article` is NOT modified; the failure-policy layer is caller-side per REQ-403.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-401 | In [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py), extend the `SCHEMA` string with `CREATE TABLE IF NOT EXISTS failed_entries (canonical_url TEXT PRIMARY KEY, last_failed_at INTEGER NOT NULL, failure_count INTEGER NOT NULL, last_error TEXT NOT NULL);` and `CREATE INDEX IF NOT EXISTS idx_failed_entries_last_failed_at ON failed_entries(last_failed_at);`. The index supports the REQ-406 audit query without a full table scan once the table grows. | | |
| TASK-402 | Extend the `MetadataStore.__init__` startup guard (already checking `articles.published_at` per CON-305) to also verify `failed_entries` exists via `PRAGMA table_info(failed_entries)`. On absence, raise `RuntimeError("failed_entries table missing; wipe LOOSE_FEEDS_DATA_DIR and reingest (see CLAUDE.md)")`. Also assert `sqlite3.sqlite_version_info >= (3, 24, 0)` to guarantee `ON CONFLICT` upsert availability (DEP-401); raise `RuntimeError` with the version found if the assertion fails. | | |
| TASK-403 | Add `MetadataStore.get_failure(canonical_url: str) -> tuple[int, int, str] \| None` returning `(last_failed_at, failure_count, last_error)` or `None`. Used by `_process_entry` for the REQ-401 pre-check. | | |
| TASK-404 | Add `MetadataStore.record_failure(canonical_url: str, error_kind: str) -> None` performing `INSERT INTO failed_entries (canonical_url, last_failed_at, failure_count, last_error) VALUES (?, ?, 1, ?) ON CONFLICT(canonical_url) DO UPDATE SET last_failed_at = excluded.last_failed_at, failure_count = failure_count + 1, last_error = excluded.last_error`. Single-statement upsert; concurrent passes serialize through the existing SQLite connection lock. Matches the syntax already used in `upsert_feed_state`. | | |
| TASK-405 | Add `MetadataStore.clear_failure(canonical_url: str) -> None` performing `DELETE FROM failed_entries WHERE canonical_url = ?`. Idempotent (no row → no-op). `insert_article` is NOT modified — clear is a caller-side responsibility per REQ-403. | | |
| TASK-406 | In `tests/store/test_sqlite.py`, add: (a) `record_failure` + `get_failure` round-trip including the `failure_count += 1` increment on repeated calls for the same URL; (b) `clear_failure` removes the row; idempotent on a missing row; (c) startup guard raises `RuntimeError` matching `failed_entries` on a legacy DB missing the table; (d) startup guard raises on a SQLite version below 3.24 (mock via monkeypatching `sqlite3.sqlite_version_info`). | | |

### Implementation Phase 2 — Pipeline integration

- GOAL-402: Wire `failed_entries` consultation, recording, and clearing into `_process_entry`. `_safe_*` helpers are not modified.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-407 | In [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py), add module-level constants `_FAILURE_BACKOFF_BASE_SECONDS = 300` and `_FAILURE_BACKOFF_MAX_SECONDS = 86400`. Add `def _backoff_seconds(failure_count: int) -> int: return min(_FAILURE_BACKOFF_BASE_SECONDS * (2 ** failure_count), _FAILURE_BACKOFF_MAX_SECONDS)`. | | |
| TASK-408 | Add `SKIPPED = enum.auto()` to the `_Outcome` enum. Extend `IngestReport` with `skipped_recent_failure: int`. Initialize `counts[_Outcome.SKIPPED] = 0` in the dict-fromkeys call. Map the new counter into the report constructor in `run_ingest`. | | |
| TASK-409 | Rewrite the head of `_process_entry` with the following pre-check order: (1) `canon = canonicalize(entry.url)`; (2) if `ctx.meta.get_by_canonical_url(canon) is not None` → call `ctx.meta.clear_failure(canon)` (stale-row hygiene per REQ-403) and return `_Outcome.DUPLICATE`; (3) if `ctx.meta.get_failure(canon)` returns a row AND `int(time.time()) - last_failed_at < _backoff_seconds(failure_count)` → return `_Outcome.SKIPPED`; (4) proceed with extract / embed / insert. Order matters: a URL that is both in `articles` and `failed_entries` (race-loser leftover) MUST resolve as DUPLICATE, not SKIPPED. | | |
| TASK-410 | At each of the five FAILED-return sites inside `_process_entry`, call `ctx.meta.record_failure(canon, kind)` immediately before returning `_Outcome.FAILED`. The `kind` values, in source order: `"extract"` (after `_safe_extract` returned None), `"empty"` (after the empty-text drop), `"embed"` (after `_safe_embed` returned None), `"insert"` (after `_safe_insert` returned `_Outcome.FAILED` from a non-IntegrityError path), `"vector"` (after `_safe_vector_upsert` returned False). `_safe_insert`'s `IntegrityError` branch returns DUPLICATE and goes through TASK-409 (2)'s `clear_failure`, not through `record_failure`. | | |
| TASK-411 | At the end of the success path (after `_safe_vector_upsert` returns True, immediately before `return _Outcome.NEW`), call `ctx.meta.clear_failure(canon)`. This drops any prior failure record for a URL that has now succeeded — including a URL that previously failed at embed/vector but is being retried after backoff. | | |
| TASK-412 | Update the `_safe_*` helpers' docstrings to note that their callers (inside `_process_entry`) record / clear failure state — the helpers themselves remain ignorant of the failure-policy layer. Update `run_ingest`'s docstring to mention `_Outcome.SKIPPED` and link to REQ-401. | | |
| TASK-413 | **Non-action verification**: confirm that `run_ingest`'s existing `per_pass_limit` cap loop guard `if outcome is _Outcome.NEW:` correctly excludes `_Outcome.SKIPPED` (REQ-405). No code change. Pinned by the test in TASK-414. Listed here so an implementer does not search the loop for what to modify. | | |
| TASK-414 | In `tests/ingest/test_pipeline.py`, add: (a) a URL that fails extract is recorded with `last_error="extract"` and returns `_Outcome.SKIPPED` on the next tick within backoff; (b) after the backoff window elapses (set `last_failed_at` directly via SQL on the test store to avoid wall-clock dependence), the URL is retried and the `failed_entries` row is cleared by `_process_entry`'s NEW-path clear; (c) `_Outcome.SKIPPED` does NOT consume `per_pass_limit` budget — interleave SKIPPED and NEW outcomes and verify the cap fires after `per_pass_limit` NEWs; (d) parameterized over the five `error_kind` values, each FAILED-return site records the expected kind (use targeted fakes: FakeEmbedder.embed raises for `"embed"`, a failing vector store for `"vector"`, etc.); (e) a URL that is both in `articles` and `failed_entries` resolves as DUPLICATE and the stale `failed_entries` row is cleared by TASK-409 (2). | | |

### Implementation Phase 3 — Submit path

- GOAL-403: `submit_url` clears `failed_entries` on success so a user-submitted URL escapes a prior failure record.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-415 | In [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py), after the successful `meta.insert_article` call, add `meta.clear_failure(canon)`. Add an inline comment referencing REQ-403 so a future refactor does not silently remove the clear. | | |
| TASK-416 | In `tests/domain/test_submit.py`, add: a URL that has a pre-existing `failed_entries` row (from an extract failure during scheduled ingest) can still be submitted via `submit_url`; after success, the `failed_entries` row is gone. | | |

### Implementation Phase 4 — Documentation

- GOAL-404: Update CLAUDE.md, PRD, and the parent plan's forward references.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-417 | Add a CLAUDE.md "Architecture" bullet describing the failure-policy mechanism: `failed_entries` table, REQ-404 backoff curve constants, caller-side clear contract (REQ-403) including the `IntegrityError` rationale, audit query (REQ-406). Cross-reference REQ-401 ... REQ-406. | | |
| TASK-418 | Restructure the CLAUDE.md "After pulling a change that touches the LanceDB schema" paragraph into a generalized "After pulling a change that touches a store schema (LanceDB or SQLite)" paragraph that covers both data stores under one wipe rule. List the SQLite-side additions to date: `published_at` (Phase 4 of feature-non-rss-ingest-1), `failed_entries` (this plan). | | |
| TASK-419 | Update [docs/prd.md](../docs/prd.md) §5.2 (or wherever ingest behavior is described) with a one-line note that persistently-failing URLs back off rather than retry every tick. | | |
| TASK-420 | Rewrite the FAILED-retry forward-reference notes in [feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md) REQ-305 and ASSUMPTION-303 to point to this plan by name (`feature-ingest-failure-policy-1.md`). Delete-only loses the historical reasoning of why the gap was flagged during the Phase 3-5 work; rewriting preserves traceability. | | |
| TASK-421 | Run `mise run pre-commit` (CON-004 in [feature-mvp-1.md](feature-mvp-1.md)) and confirm `--cov-fail-under=80 --cov-branch` is still green. | | |

## 3. Alternatives

OPTION letters preserved from the design comparison stage; rationale recorded inline so the plan is self-contained.

- **ALT-401** (OPTION-A — tombstone row in `articles` with `Status="failed"`): Rejected. Widens REQ-006 `Status` enum, requiring filtering in MCP `get_user_history`, HTTP `GET /api/articles?status=...`, and the recommender's `list_pending_articles` consumer. Cannot represent infrastructure-class failures because `_safe_insert` failing IS the act of being unable to write a row. Conflates failure state with article lifecycle.
- **ALT-402** (OPTION-C — `last_failed_at` column on `articles` + soft-fail pending row): Rejected. Overloads `status="pending"` to mean both "ready for recommender" and "deferred due to failure"; the filter in `list_pending_articles` is load-bearing because that endpoint is consumed by the recommender pass, not just the UI. Same infrastructure-class limitation as ALT-401.
- **ALT-403** (OPTION-D — in-memory LRU): Rejected. Process restart resets the cache, causing a retry storm immediately after every systemd / launchd cycle. Fails REQ-406 (not enumerable for operator audit after a restart wiped the state).
- **ALT-404** (OPTION-E — per-site failure-rate cooldown): Deferred, not rejected. Useful as a complementary site-level safety net (whole-site cutoff when many entries fail) but does not address per-URL retry cost on mixed-health sites. Belongs in a future site-health plan adjacent to feed-stoppage monitoring; see RISK-403.
- **ALT-405** (per-failure-class backoff curves): Rejected for v1. Classifying failures sharply enough to justify class-specific curves requires structured error metadata that does not yet exist. A single curve (REQ-404) is adequate for both critical risks (Voyage rate limit, crawler ban) because both want "longer than scheduler tick." Tune later if instrumentation suggests it.

## 4. Dependencies

- **DEP-401**: SQLite (already a runtime dependency via the `sqlite3` stdlib module). The `ON CONFLICT` upsert syntax used in TASK-404 requires SQLite 3.24+; the project already uses equivalent syntax in `MetadataStore.upsert_feed_state`. TASK-402 asserts the version at startup so a degraded environment fails fast rather than blowing up on first `record_failure`.
- **DEP-402**: No new third-party packages.

## 5. Files

- **FILE-401**: [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py) — `failed_entries` schema (TASK-401), startup guard extension + SQLite version assertion (TASK-402), `get_failure` / `record_failure` / `clear_failure` accessors (TASK-403 ... TASK-405).
- **FILE-402**: [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) — backoff constants and helper (TASK-407), `_Outcome.SKIPPED` and `IngestReport` extension (TASK-408), pre-check rewrite in `_process_entry` (TASK-409), failure recording at five FAILED sites (TASK-410), success-path clear (TASK-411), docstring updates (TASK-412).
- **FILE-403**: [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py) — `clear_failure` call after successful insert (TASK-415).
- **FILE-404**: [CLAUDE.md](../CLAUDE.md) — failure-policy bullet (TASK-417), store-schema-wipe paragraph restructure (TASK-418).
- **FILE-405**: [plan/feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md) — REQ-305 / ASSUMPTION-303 forward references rewritten (TASK-420).
- **FILE-406**: [docs/prd.md](../docs/prd.md) — ingest behavior note (TASK-419).
- **FILE-407**: `tests/store/test_sqlite.py` (TASK-406), `tests/ingest/test_pipeline.py` (TASK-414), `tests/domain/test_submit.py` (TASK-416).

## 6. Testing

- **TEST-401**: `record_failure` / `get_failure` / `clear_failure` round-trip including `failure_count` increment and idempotent clear (TASK-406 a-b).
- **TEST-402**: Startup guard raises on a legacy DB missing `failed_entries` (TASK-406 c).
- **TEST-403**: Startup guard raises on a SQLite version below 3.24 (TASK-406 d).
- **TEST-404**: Pipeline pre-check returns `_Outcome.SKIPPED` within backoff (TASK-414 a).
- **TEST-405**: Pipeline retries after backoff window elapses; success-path clear removes the row (TASK-414 b). Uses direct SQL on `last_failed_at` rather than mocking `time.time` to avoid wall-clock dependence.
- **TEST-406**: `per_pass_limit` does not count SKIPPED outcomes (TASK-414 c).
- **TEST-407**: Parameterized over the five `error_kind` values, each FAILED-return site records the expected kind (TASK-414 d).
- **TEST-408**: A URL present in both `articles` and `failed_entries` resolves as DUPLICATE and the stale row is cleared by TASK-409 (2) (TASK-414 e). This is the regression test for the `IntegrityError` race-loser scenario that motivated caller-side clearing (REQ-403).
- **TEST-409**: `submit_url` clears a pre-existing `failed_entries` row on success (TASK-416).

## 7. Risks & Assumptions

- **RISK-401**: The chosen backoff curve `min(300 * 2 ** count, 86400)` may not match real failure patterns. After 1 failure, suppression is 10 min (≈ next 30-min tick retries); after 5 failures, 2.7 hr; after 9+, 24 hr (cap). If real failures are predominantly transient (network blips), this is too aggressive. If predominantly permanent (404s), it is too lenient. Mitigation: instrument `failure_count` distribution via the audit query and adjust constants. Out of v1 scope.
- **RISK-402**: `failed_entries` grows unboundedly for URLs seen once and never re-encountered. For RSS-source sites this is bounded by feed-entry lifetime (entries fall off the feed eventually); for scrape sites that retain everything on the index page, rows persist indefinitely. Mitigation deferred: a GC sweep (e.g., `DELETE WHERE last_failed_at < now - 90 days`) is a future addition. Not v1 scope.
- **RISK-403**: A site whose entries fail at high rate continues to consume bandwidth despite per-URL backoff because new URLs (e.g., the next published article) still go through the full extract attempt at `failure_count = 0`. The complementary OPTION-E (per-site cooldown — see ALT-404) is the correct mitigation; its absence in v1 is an acknowledged gap. A site that publishes 5 new entries every 30 min and fails every one of them inflates per-tick cost by 5 extract attempts, regardless of how many older entries this plan has suppressed.
- **RISK-404**: A URL that succeeds once and later fails permanently is recorded with `failure_count = 1` from scratch, ignoring its prior success. This is the intended behavior — the curve starts fresh per failure run — but a misreading could expect "history-aware" semantics. Documented here so a future reviewer does not "fix" it.
- **ASSUMPTION-401**: The ingest scheduler runs at intervals ≥ `_FAILURE_BACKOFF_BASE_SECONDS` (5 min). At the 30-min default this holds easily. If a future change drops the interval below 5 min, `failure_count = 0` URLs are still retried on every tick (correct: the backoff only applies after the first recorded failure).
- **ASSUMPTION-402**: SQLite `ON CONFLICT` is available. The bundled Python 3.13 SQLite is well above 3.24. TASK-402 asserts this at startup so a degraded environment fails fast.
- **ASSUMPTION-403**: Per-failure-class backoff curves are not needed for v1. If Voyage rate-limit incidents prove embed-class failures need faster retry than extract-class, ALT-405 is re-examined as a follow-up.

## 8. Related Specifications / Further Reading

- [plan/feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md) — REQ-305 / ASSUMPTION-303 surfaced this gap; TASK-420 rewrites the forward references to point here.
- [plan/feature-mvp-1.md](feature-mvp-1.md) — REQ-006 (Status as public schema; preserved by PAT-401), CON-004 (pre-commit gate; TASK-421), PAT-001 (state machine; untouched), PAT-004 (canonical URL as dedupe key; the natural primary key for `failed_entries`).
- [CLAUDE.md](../CLAUDE.md) — schema-change wipe convention, testing policy (negative-branch coverage requirement).
- [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) — `_process_entry`, `_safe_extract`, `_safe_embed`, `_safe_insert`, `_safe_vector_upsert` are the five call sites where this plan intervenes.

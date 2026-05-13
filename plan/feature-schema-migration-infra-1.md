---
goal: Replace the `data_dir` wipe convention with an in-place schema migration framework so future schema changes do not destroy user data on pull.
version: 1.0
date_created: 2026-05-13
owner: irisTa56
status: 'Planned'
tags: ['feature', 'infrastructure', 'migration', 'pre-operation']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

This plan is the first of the three [`Pre-operation hardening`](../docs/prd.md#8-phasing) items in PRD §8. It builds the schema migration infrastructure that the two subsequent plans (site health surface, `vector_topk` pre-filter + anchor floor) depend on. No user-visible feature ships with this plan — its sole output is the framework on top of which every future schema change lands.

The motivation is concrete. CLAUDE.md L70-71 currently instructs operators to `rm -rf "$LOOSE_FEEDS_DATA_DIR"` after any schema change. That was acceptable while the project had no production data, but it disqualifies the project from operational use: every pull that touches SQLite or LanceDB schema destroys the operator's history, recommender summaries, and embeddings. The wipe convention was supposed to be temporary (`pre-Phase-1`), but it has been used for four schema changes so far (`published_at` addition, `failed_entries`, `excluded_urls`, LanceDB `content` column) and the convention itself has started to read like a supported workflow rather than a stopgap. PRD §8 promotes migration infrastructure to pre-operation hardening to draw a line: no further schema change is allowed without the framework in place.

The framework is intentionally minimal. SQLite migrations use the [`user_version` PRAGMA](https://sqlite.org/pragma.html#pragma_user_version) as the version counter (no separate `schema_version` table) and hand-written `ALTER TABLE` / `CREATE TABLE` statements in a Python migration registry. LanceDB migrations use the [add / drop column API](https://lancedb.github.io/lancedb/guides/tables/#alter-columns) and share the same version counter as SQLite so the two stores cannot drift. [alembic](https://alembic.sqlalchemy.org/) was considered and rejected (ALT-501) — it does not understand LanceDB, and the expected migration cadence (a handful per year) does not justify its surface area.

The baseline schema (version `1`) is the current state on `main`: all tables defined in [`src/loose_feeds/store/sqlite.py`](../src/loose_feeds/store/sqlite.py) `SCHEMA`, plus the LanceDB `articles` table with `id`, `vector`, `fetched_at`, `content`. A fresh `data_dir` runs migration `0 → 1` (essentially a no-op because `CREATE TABLE IF NOT EXISTS` covers it) and bumps `user_version` to `1`. The existing RuntimeError guards (`published_at` missing in `articles`, `content` missing in LanceDB schema) are removed because pre-baseline data is no longer supported — operators upgrading from before this plan must still wipe once, and that is the last wipe.

## 1. Requirements & Constraints

- **REQ-501**: A single `BASELINE_VERSION = 1` constant MUST define the schema state shipping on `main` at the time this plan lands. A fresh `data_dir` MUST end up with `PRAGMA user_version = 1` after first startup, and a `data_dir` already at the baseline (every contributor's local dev DB today) MUST also reach `user_version = 1` without data loss.
- **REQ-502**: SQLite schema version MUST be stored in `PRAGMA user_version`. No `schema_version` table. Rationale: `user_version` is SQLite-native, atomic with the DB file, and free of bootstrapping concerns (the table-vs-version chicken-and-egg problem).
- **REQ-503**: LanceDB schema version MUST share the SQLite `user_version` counter, NOT a separate counter. Migrations that touch both stores bump the single version once after both stores succeed. Rationale: the two stores form one logical store joined by `article_id`; independent versioning would allow them to drift into combinations the migration runner cannot recover from.
- **REQ-504**: The migration runner MUST execute pending migrations in version order at the first statement of either `MetadataStore.__init__` or `LanceVectorStore.__init__` (whichever is constructed first in the process), before any other store operation. Failure of any migration MUST raise `RuntimeError` and abort startup. No partial progress, no silent skip.
- **REQ-505**: Each migration MUST be expressed as a registered entry `Migration(version: int, description: str, apply_sqlite: Callable[[sqlite3.Connection], None] | None, apply_lance: Callable[[lancedb.DBConnection], None] | None)`. Either callback may be `None` if that store is untouched. The registry MUST be a Python list ordered by `version`. A separate function `_validate_registry(migrations: list[Migration]) -> None` MUST assert (a) versions form a gapless 1..N sequence and (b) the first version equals `1`; this function MUST be called at module import AND MUST be invocable from tests against synthetic registries (TASK-509a relies on this).
- **REQ-506**: Migrations MUST run inside a single SQLite transaction opened with `BEGIN IMMEDIATE` that includes the `PRAGMA user_version = N` bump. LanceDB work MUST execute before the SQLite transaction commits so that a LanceDB failure leaves SQLite at the prior version. Rationale: LanceDB has no transaction primitive, but SQLite does — make the SQLite version bump the single source of truth for "migration N succeeded." `BEGIN IMMEDIATE` is required to serialize the rare two-process race (e.g., test runner + accidentally-running launchd instance).
- **REQ-507**: The existing `published_at` RuntimeError guard ([src/loose_feeds/store/sqlite.py:142-147](../src/loose_feeds/store/sqlite.py#L142-L147)) and the `content` column RuntimeError guard ([src/loose_feeds/store/vector.py:54-62](../src/loose_feeds/store/vector.py#L54-L62)) MUST be removed. The migration runner subsumes their role. The SQLite-version assertion ([src/loose_feeds/store/sqlite.py:148-154](../src/loose_feeds/store/sqlite.py#L148-L154)) MUST stay — it is a runtime dependency check, not a schema check.
- **REQ-508**: Startup MUST log one line per applied migration: `migration <N>: <description> applied`. No log line when no migrations are pending. Rationale: silent success is the desired default; the only operator signal is the negative one (nothing logged means nothing changed).
- **REQ-509**: A future migration MUST be able to ship without any other code change. Concretely: adding a row to the registry list, exporting any new SQLite columns from the `SCHEMA` string, and adjusting the LanceDB `pa.schema(...)` constant must be sufficient. The runner MUST NOT require subclassing or registration calls scattered across modules.
- **REQ-510**: Every `apply_lance` callback MUST be idempotent — it MUST inspect `table.schema` (or equivalent state) and skip work that is already done. Rationale: [`Table.add_columns` raises](https://lancedb.github.io/lancedb/guides/tables/#alter-columns) on a name collision and `drop_columns` raises on a missing column, so a re-run after a LanceDB-succeeded / SQLite-failed crash window (REQ-506) would otherwise abort permanently. This is a hard requirement on migration **authors**, not a defense-in-depth preference. `apply_sqlite` callbacks SHOULD also be idempotent (`CREATE TABLE IF NOT EXISTS`, `ALTER TABLE` guarded by `PRAGMA table_info`) for the same reason, though the SQLite-side window is closed by the transaction so the requirement is weaker.
- **CON-501**: No external migration library. No alembic, no yoyo, no goose-style file conventions. Pure Python registry inside `src/loose_feeds/store/migrations.py`.
- **CON-502**: No down-migrations. v1 ships forward-only. Down-migrations are not blocked at the type level (the registry could accept a `revert` callback later), but no infrastructure is built for them now. Rationale: operator backup is the existing rollback mechanism (CON-503); inventing two-way migrations to cover the same scenario doubles the surface area for no operational benefit.
- **CON-503**: Backup is the operator's responsibility, not the runner's. The startup log MUST emit a single WARNING line before the first migration of a session applies (`applying N migrations to <data_dir>; back up first if not already done`), regardless of how many migrations are pending. Auto-backup is out of scope — picking a backup location, rotation policy, and disk-space check is a separate decision.
- **CON-504**: The CLAUDE.md L70-71 wipe convention block MUST be deleted, not merely struck through. Replacement text describes the migration framework and points operators to `migrations.py` for the registry.
- **PAT-501**: `run_migrations(data_dir: Path) -> list[int]` is a free function in `store/migrations.py`. Both `MetadataStore.__init__` and `LanceVectorStore.__init__` MUST call it at the top of their constructor with `path.parent` (each store's `path` argument lives inside `data_dir`). Rationale: keeping store signatures unchanged means none of the ~15 existing construction sites move. The free function opens its own SQLite + LanceDB connections, runs migrations, closes them. Same-process double-invocation is cheap (the second call sees `user_version == BASELINE_VERSION` and returns immediately); cross-process races are serialized by REQ-506's `BEGIN IMMEDIATE`.

## 2. Implementation Steps

### Implementation Phase 1 — Migration framework

- GOAL-501: Land the registry, runner, and version-tracking code with no behavioral change (baseline migration is a no-op for existing dev DBs).

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-501 | Create `src/loose_feeds/store/migrations.py` (new file). Define `@dataclass(frozen=True) class Migration` with fields `version: int`, `description: str`, `apply_sqlite: Callable[[sqlite3.Connection], None] \| None`, `apply_lance: Callable[[lancedb.DBConnection], None] \| None`. Define `MIGRATIONS: list[Migration] = [Migration(version=1, description="baseline", apply_sqlite=None, apply_lance=None)]`. Define `BASELINE_VERSION: int = max(m.version for m in MIGRATIONS)` so a future contributor adding a migration cannot forget to bump the constant (RISK-502). | | |
| TASK-502 | In the same module, define `def _validate_registry(migrations: list[Migration]) -> None` that raises `AssertionError` if (a) `[m.version for m in migrations] != list(range(1, len(migrations) + 1))` (gap or duplicate) or (b) `migrations[0].version != 1`. Call `_validate_registry(MIGRATIONS)` at module import. Exposing the function separately makes the gap-check testable against a synthetic registry (TASK-509a) — an inline `assert` at import time cannot be exercised by monkeypatching after the fact. | | |
| TASK-503 | Add the public runner `def run_migrations(data_dir: Path) -> list[int]` per PAT-501. The function: (1) opens a private SQLite connection at `data_dir / "loose-feeds.db"` and a private LanceDB connection at `data_dir / "vectors.lance"`; (2) reads `PRAGMA user_version` (0 on fresh DB); (3) for each `Migration` with `version > user_version`, emits the CON-503 backup WARNING on the first apply of the session, then runs `apply_lance(lance_db)` if non-None, then opens `BEGIN IMMEDIATE` (REQ-506) and runs `apply_sqlite(sqlite_conn)` if non-None followed by `PRAGMA user_version = version`, commits; (4) emits the REQ-508 INFO line per applied version; (5) closes both connections and returns the list of applied versions. Raise `RuntimeError("migration <N> failed: …")` chained from the underlying exception on any failure. | | |

### Implementation Phase 2 — Wire into store initialization

- GOAL-502: Both stores self-migrate on construction; legacy `RuntimeError` schema guards are removed.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-504 | In [`MetadataStore.__init__`](../src/loose_feeds/store/sqlite.py#L129), add `from loose_feeds.store.migrations import run_migrations` and call `run_migrations(Path(path).parent)` as the **first** statement of `__init__`, before the `sqlite3.connect` call. Rationale per PAT-501: the migration runner owns its own connections, so it must complete before `MetadataStore` opens the SQLite file (otherwise the store's own connection would observe a pre-migration schema during the brief window between connect and migration). | | |
| TASK-505 | In [`LanceVectorStore.__init__`](../src/loose_feeds/store/vector.py#L36), add the same `run_migrations(Path(path).parent)` call as the first statement of `__init__`, before the `lancedb.connect` call. Same rationale as TASK-504. The store signatures are unchanged — both still accept `path` and (for `LanceVectorStore`) `dim`. None of the ~15 existing construction sites need edits. | | |
| TASK-506 | Delete the `published_at` guard ([src/loose_feeds/store/sqlite.py:139-147](../src/loose_feeds/store/sqlite.py#L139-L147)) including the CON-305 comment. Delete the `content` column guard ([src/loose_feeds/store/vector.py:54-62](../src/loose_feeds/store/vector.py#L54-L62)) including the RISK-103 comment. The migration runner now owns these invariants. The SQLite-version assertion ([src/loose_feeds/store/sqlite.py:148-154](../src/loose_feeds/store/sqlite.py#L148-L154)) STAYS — REQ-507. | | |
| TASK-507 | Verify by running `mise run pre-commit` that no test fixture or test-site needs editing. The free-function design (PAT-501) preserves all existing store signatures; if any test breaks, it indicates the design is wrong and the implementer should escalate before papering over with fixture edits. | | |

### Implementation Phase 3 — Tests

- GOAL-503: Verify the framework on behaviors that matter: fresh DB, already-at-baseline DB, future-migration injection, mid-migration failure, idempotent re-run after partial failure.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-508 | In a new `tests/store/test_migrations.py`, exercise `_validate_registry` directly (not via module-import monkeypatching): (a) call with `[v1, v3]` (synthetic `Migration` objects) → expect `AssertionError`; (b) call with `[v2, v3]` (missing v1) → expect `AssertionError`; (c) call with `[]` → expect `AssertionError`. This is what makes REQ-505's gap-check observable from tests. | | |
| TASK-509 | Behavioral baseline tests: (a) fresh `data_dir` → after `run_migrations(data_dir)`, `PRAGMA user_version` reads `BASELINE_VERSION`; (b) `data_dir` already at baseline (run twice) → second invocation returns `[]` and emits NO log lines (verify via `caplog`); (c) `MetadataStore(path)` and `LanceVectorStore(path, dim)` constructed in either order on the same fresh `data_dir` both succeed (verifies the "both stores self-migrate" pattern from PAT-501). | | |
| TASK-510 | Synthetic v2 migration via `monkeypatch.setattr(migrations, "MIGRATIONS", [v1, v2])` (mutating a *copy*, not the module list). Verify: (a) both callbacks fire; (b) `apply_lance` fires before SQLite commits (use a callback that reads `PRAGMA user_version` from a side connection and asserts it is still 1); (c) `user_version` ends at 2; (d) the INFO log contains the v2 description string; (e) the CON-503 backup WARNING fires exactly once for a 0→2 jump (REQ-508 / CON-503 — not once per migration). | | |
| TASK-511 | Failure-path test: synthetic v2 whose `apply_sqlite` raises mid-execution. Verify: (a) `RuntimeError` propagates from `run_migrations`; (b) `PRAGMA user_version` is unchanged (BEGIN IMMEDIATE transaction rolled back per REQ-506); (c) any LanceDB-side change from `apply_lance` may persist — the test docstring cites this as the REQ-510 idempotency mandate's reason for existing. | | |
| TASK-512 | Idempotency-on-retry test: a synthetic v2 with an `apply_lance` that adds a column and an `apply_sqlite` that raises on first call only. Run `run_migrations` once (expect `RuntimeError`), then again (the second call must succeed: `apply_lance` re-runs against an already-migrated LanceDB table and the REQ-510 idempotency check skips it; `apply_sqlite` succeeds; `user_version` reaches 2). This is the RISK-501 recovery path; without this test, REQ-510's idempotency mandate is unverified. | | |

### Implementation Phase 4 — Documentation

- GOAL-504: Update CLAUDE.md to reflect the new workflow. Other plan files are historical records and are left alone.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-513 | Delete CLAUDE.md L70-71 (the "data_dir wipe" bullet). Replace with a bullet pointing operators at `src/loose_feeds/store/migrations.py`: schema changes ship as new `Migration` entries; startup auto-applies; back up `data_dir` before pulling a change that bumps `BASELINE_VERSION` if data preservation matters. | | |
| TASK-514 | Verify PRD §8 reference to this plan still resolves; no edit expected. Completed plan files (`feature-non-rss-ingest-1.md` CON-305, `feature-voyage-embedder-1.md`, `refactor-content-storage-lancedb-1.md`, `feature-ingest-failure-policy-1.md` CON-401) are historical records of the wipe-era convention and MUST NOT be amended — annotating Completed plans with forward references creates rot and obscures the original decision context. The CLAUDE.md update is the operative replacement; readers following an old plan back to current docs will land on the new convention. | | |

## 3. Alternatives

- **ALT-501**: alembic. Industry-standard SQLAlchemy migration tool. Rejected because (a) the project does not use SQLAlchemy and adding it as a dependency for migrations alone is disproportionate; (b) alembic has no LanceDB understanding, so the LanceDB half would still need custom code, leaving two coordination mechanisms instead of one; (c) the expected migration cadence (single-digit per year) does not justify alembic's surface area.
- **ALT-502**: Separate `schema_version` table instead of `PRAGMA user_version`. Rejected because the table needs its own bootstrapping (CREATE TABLE on first run, then version lookup), which `user_version` avoids entirely. `user_version` is also atomic with the SQLite file (you cannot get a half-written value).
- **ALT-503**: Independent version counters for SQLite and LanceDB. Rejected per REQ-503 rationale — independent counters allow combinations the runner cannot recover from (e.g., SQLite at v3, LanceDB at v2: which migration ran half-way?). The two stores are one logical store; one counter.
- **ALT-504**: Auto-backup of `data_dir` before each migration. Rejected for v1 per CON-503 — picking backup location, rotation, and disk-check is a separate decision that does not block landing the framework. Revisit if a migration ever corrupts a production-equivalent `data_dir`.
- **ALT-505**: File-based migrations (each version is a `.sql` file in `migrations/`). Rejected because LanceDB migrations are not SQL — they are Python calls on the `Table` API. Mixed file types in a single `migrations/` directory adds discoverability cost for no win.

## 4. Dependencies

- **DEP-501**: SQLite 3.24+ (already asserted at startup per DEP-401 in [feature-ingest-failure-policy-1.md](feature-ingest-failure-policy-1.md)). `PRAGMA user_version` itself is available in every supported version; the existing assertion stays in place for the `ON CONFLICT` upsert syntax used elsewhere.
- **DEP-502**: LanceDB Python client must support `Table.add_columns` / `Table.drop_columns` ([data evolution docs](https://lance.org/guide/data_evolution/)). The pinned version in [`pyproject.toml`](../pyproject.toml) already does; confirm during implementation.
- **DEP-503**: `lancedb.DBConnection` and `lancedb.Table` types must be importable for the registry type annotations. Today they are imported in `store/vector.py`.

## 5. Files

- **FILE-501**: `src/loose_feeds/store/migrations.py` — **new**. `Migration` dataclass, registry, `_validate_registry`, `run_migrations` runner, logger setup, `BASELINE_VERSION` derived constant.
- **FILE-502**: [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py) — modified. `__init__` calls `run_migrations(path.parent)` first; `published_at` guard deleted.
- **FILE-503**: [src/loose_feeds/store/vector.py](../src/loose_feeds/store/vector.py) — modified. `__init__` calls `run_migrations(path.parent)` first; `content`-column guard deleted.
- **FILE-504**: `tests/store/test_migrations.py` — **new**. All migration-runner tests.
- **FILE-505**: [CLAUDE.md](../CLAUDE.md) — modified. Replace wipe convention with migration-framework reference.
- Production construction sites ([src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py), [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py)) are NOT modified — PAT-501 preserves store signatures.
- Test construction sites (`tests/conftest.py` and ~13 others identified during plan drafting) are NOT modified for the same reason; if any need editing TASK-507 surfaces the design failure rather than papering over it.

## 6. Testing

- **TEST-501**: `_validate_registry` rejects gap, missing-v1, and empty registries (TASK-508).
- **TEST-502**: Fresh `data_dir` reaches `BASELINE_VERSION` after `run_migrations`; second invocation is silent (TASK-509a, TASK-509b).
- **TEST-503**: Both store constructors self-migrate; either-order construction on a fresh `data_dir` succeeds (TASK-509c).
- **TEST-504**: Synthetic v2 migration: `apply_lance` runs before SQLite commits; `user_version` reaches 2; INFO log carries the description; CON-503 WARNING fires once for a 0→2 jump (TASK-510).
- **TEST-505**: SQLite-side mid-migration failure rolls back the version bump; `RuntimeError` propagates (TASK-511).
- **TEST-506**: Idempotency-on-retry — after a partial failure (`apply_lance` succeeded, `apply_sqlite` raised), a re-run succeeds and reaches the target version (TASK-512). This is the test that makes REQ-510 binding rather than aspirational.
- Coverage floor (`--cov-fail-under=80`, per CLAUDE.md testing policy) must not regress. Module is small; expect coverage well above floor.

## 7. Risks & Assumptions

- **RISK-501**: A LanceDB-applied / SQLite-failed crash leaves LanceDB at a half-migrated state. Resolved-by-design: REQ-510 mandates idempotent `apply_lance` callbacks, and TEST-506 verifies the retry path. The residual risk is a migration author writing a non-idempotent `apply_lance`; this is caught by review (REQ-510 is a hard requirement, not a guideline) and by the test the author must add for their migration.
- **RISK-502**: A migration is registered but `BASELINE_VERSION` is not bumped — a fresh `data_dir` ends up at vN, an existing `data_dir` at v(N-1), and they diverge. Resolved-by-design: TASK-501 defines `BASELINE_VERSION = max(m.version for m in MIGRATIONS)` so the constant is derived, not hand-written.
- **RISK-503**: Two-process startup race (test runner + a stray launchd instance) both observe `user_version < BASELINE_VERSION` and both attempt the same migration. Resolved-by-design: REQ-506's `BEGIN IMMEDIATE` serializes the SQLite transaction. The loser blocks until the winner commits, then sees the bumped `user_version` and skips. LanceDB side: the second writer's `apply_lance` is idempotent per REQ-510, so the duplicate call is safe.
- **ASSUMPTION-501**: The sole active contributor (`irisTa56`, per `git log`) has a `data_dir` at the post-content-migration, post-`failed_entries` state. Verified informally; if anyone else has a stale `data_dir` from before that, they wipe once as the cutover. This is presented as a single-contributor observation, not a discovered fact about the broader project.
- **ASSUMPTION-502**: The migration cadence stays low (a handful per year). If it grows substantially, the registry-as-list pattern may need restructuring (e.g., one file per migration); revisit then.

## 8. Related Specifications / Further Reading

- [docs/prd.md §8 — Pre-operation hardening](../docs/prd.md#8-phasing)
- [SQLite `PRAGMA user_version`](https://sqlite.org/pragma.html#pragma_user_version)
- [LanceDB data evolution guide](https://lance.org/guide/data_evolution/)
- [LanceDB table alter-columns API](https://lancedb.github.io/lancedb/guides/tables/#alter-columns)
- [CLAUDE.md schema-change convention block (to be deleted)](../CLAUDE.md)

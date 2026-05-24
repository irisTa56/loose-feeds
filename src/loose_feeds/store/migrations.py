"""Stack-style schema migrations for the SQLite + LanceDB pair.

Each `Migration` is a delta from the previous version. `MIGRATIONS[0]` is
the baseline (empty -> v1) and contains the full v1 DDL inline. Subsequent
entries are ALTERs / add_columns / etc. The cumulative result of applying
all migrations IS the latest schema — there is no parallel SCHEMA constant
that needs to stay in sync.

This is a deliberate deviation from the original plan (`REQ-511 /
PAT-501 / ALT-506 / ALT-507` in [`plan/feature-schema-migration-infra-1.md`](../../../plan/feature-schema-migration-infra-1.md));
see that plan's `## 8. Deviations` for the rationale.

## Authoring a new migration

1. Append a `Migration(version=N, ...)` entry to `MIGRATIONS`. Versions
   must form a gapless 1..N sequence.
2. Once landed on `main`, the entry's callbacks MUST NOT be edited — they
   are the historical record of that version.
3. Both callbacks MUST be idempotent. `apply_lance` MUST be (REQ-510),
   because LanceDB has no transaction primitive and a crash between
   `apply_lance` and the SQLite commit leaves Lance at the post-migration
   shape with no rollback; the retry re-runs the same callback.
   `apply_sqlite` SHOULD be — although the SQLite transaction rolls back
   on failure, cross-process race losers may re-enter with a stale
   `pending` list. The runner re-reads `user_version` inside
   `BEGIN IMMEDIATE` and skips the apply_sqlite if a peer already
   committed it, but defensive idempotency (`CREATE TABLE IF NOT EXISTS`,
   `PRAGMA table_info` guards, etc.) belt-and-suspenders this.
4. `apply_lance` receives the embedder vector dimension as its second
   argument. Callbacks that don't need it ignore the parameter.

## Runner contract

- `run_migrations(data_dir, *, dim)` MUST be called explicitly at process
  startup before any store is constructed. Stores assume a migrated DB
  and do not bootstrap schema themselves.
- `PRAGMA user_version` is the shared counter for both stores.
- One audit-trail WARNING line fires per call with pending work; the
  runner does not pause. Backup is operator discipline applied
  *before* pulling a change that bumps `BASELINE_VERSION`, not an
  in-flight prompt.
- Migration failure raises `RuntimeError`. The SQLite transaction rolls
  back so `user_version` is unchanged. LanceDB state may be partial; the
  next call re-applies (idempotent).
- Cross-process race (e.g., test runner + a stray daemon): `BEGIN
  IMMEDIATE` serializes the txn, and the re-read of `user_version`
  inside the txn makes the loser a no-op rather than a duplicate apply
  with stale `pending`.

## Audit triggers and migrations

Any `apply_sqlite` callback that adds, drops, or renames columns on
`articles` MUST call `install_articles_audit_triggers(conn)` as its
final step (PAT-1501). The helper re-derives the three audit triggers
from the current `PRAGMA table_info(articles)` so they reference the
post-migration column set. Migrations that do not touch `articles`
(e.g., `feeds`-only) do not need to call it. v6 itself does not add,
drop, or rename `articles` columns — it installs the triggers for the
first time as the audit mechanism's bootstrap.
"""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

import lancedb
import pyarrow as pa

SQLITE_FILENAME = "loose-feeds.db"
LANCE_DIRNAME = "vectors.lance"
LANCE_TABLE = "articles"

logger = logging.getLogger(__name__)


# --- v1 baseline ---


# Each entry is one SQL statement (no trailing `;`). Statements are run via
# `conn.execute` individually rather than via `conn.executescript`, because
# `executescript` auto-commits any open transaction (the runner's
# `BEGIN IMMEDIATE`) and would break the runner's rollback semantics.
# Representing as a tuple instead of a `;`-joined string keeps the splitter
# out of the picture, so future contributors cannot accidentally write a
# statement containing an embedded `;` (in a trigger body, DEFAULT, CHECK,
# etc.) and get silently chopped.
_V1_SQLITE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS articles (
        id TEXT PRIMARY KEY,
        canonical_url TEXT UNIQUE NOT NULL,
        source_id TEXT,
        title TEXT,
        fetched_at INTEGER,
        status TEXT NOT NULL,
        summary TEXT,
        reason TEXT,
        published_at INTEGER,
        created_at INTEGER NOT NULL,
        updated_at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS history (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        article_id TEXT NOT NULL,
        from_status TEXT,
        to_status TEXT NOT NULL,
        actor TEXT NOT NULL,
        at INTEGER NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS feeds (
        site_id TEXT PRIMARY KEY,
        etag TEXT,
        last_modified TEXT,
        last_fetched_at INTEGER
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS failed_entries (
        canonical_url TEXT PRIMARY KEY,
        last_failed_at INTEGER NOT NULL,
        failure_count INTEGER NOT NULL,
        last_error TEXT NOT NULL
    )
    """,
    """
    CREATE TABLE IF NOT EXISTS excluded_urls (
        canonical_url TEXT PRIMARY KEY,
        reason TEXT NOT NULL,
        excluded_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status)",
    "CREATE INDEX IF NOT EXISTS idx_articles_created_at ON articles(created_at)",
    "CREATE INDEX IF NOT EXISTS idx_history_article ON history(article_id)",
    "CREATE INDEX IF NOT EXISTS idx_failed_entries_last_failed_at ON failed_entries(last_failed_at)",
    "CREATE INDEX IF NOT EXISTS idx_excluded_urls_excluded_at ON excluded_urls(excluded_at)",
)


def _apply_v1_sqlite(conn: sqlite3.Connection) -> None:
    """Create the v1 baseline SQLite tables. DO NOT EDIT after landing."""
    for stmt in _V1_SQLITE_STATEMENTS:
        conn.execute(stmt)


def _apply_v1_lance(db: lancedb.DBConnection, dim: int) -> None:
    """Create the v1 baseline LanceDB `articles` table. DO NOT EDIT after landing.

    Idempotent: a table that already exists is left untouched (REQ-510).
    """
    if LANCE_TABLE in list(db.list_tables().tables):
        return
    db.create_table(
        LANCE_TABLE,
        schema=pa.schema(
            [
                pa.field("id", pa.string()),
                pa.field("vector", pa.list_(pa.float32(), dim)),
                pa.field("fetched_at", pa.int64()),
                pa.field("content", pa.string()),
            ]
        ),
    )


# --- v2: per-site fetch / ingest health columns on `feeds` ---


_V2_FEEDS_COLUMNS: tuple[tuple[str, str], ...] = (
    ("last_success_at", "INTEGER"),
    ("consecutive_failures", "INTEGER NOT NULL DEFAULT 0"),
    ("last_entry_published_at", "INTEGER"),
    ("last_new_article_at", "INTEGER"),
)


def _apply_v2_sqlite(conn: sqlite3.Connection) -> None:
    """Extend the `feeds` table with health columns. DO NOT EDIT after landing.

    Idempotent per the runner contract: `PRAGMA table_info` is consulted so an
    `ADD COLUMN` already present (e.g., from a half-finished apply) is skipped.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(feeds)").fetchall()}
    for name, decl in _V2_FEEDS_COLUMNS:
        if name in existing:
            continue
        conn.execute(f"ALTER TABLE feeds ADD COLUMN {name} {decl}")


# --- v3: anchors table for the anchor-floor mechanism ---


_V3_SQLITE_STATEMENTS: tuple[str, ...] = (
    """
    CREATE TABLE IF NOT EXISTS anchors (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        text TEXT NOT NULL UNIQUE,
        embedding BLOB NOT NULL,
        embedding_dim INTEGER NOT NULL,
        created_at INTEGER NOT NULL
    )
    """,
    "CREATE INDEX IF NOT EXISTS idx_anchors_created_at ON anchors(created_at)",
)


def _apply_v3_sqlite(conn: sqlite3.Connection) -> None:
    """Create the v3 `anchors` table. DO NOT EDIT after landing.

    Idempotent via `CREATE TABLE IF NOT EXISTS` / `CREATE INDEX IF NOT
    EXISTS` per the runner contract.
    """
    for stmt in _V3_SQLITE_STATEMENTS:
        conn.execute(stmt)


# --- v4: per-site empty-pass counter for soft-error detection ---


_V4_FEEDS_COLUMNS: tuple[tuple[str, str], ...] = (
    # Number of consecutive 200-with-zero-parsed-entries observations. Reset
    # to 0 on a 200 with one or more parsed entries. NOT touched by 304
    # (the cached body is still authoritative) or by fetch failures (those
    # use `consecutive_failures`). `domain/health.py` derives the `"empty"`
    # badge from this column.
    ("consecutive_empty_passes", "INTEGER NOT NULL DEFAULT 0"),
)


def _apply_v4_sqlite(conn: sqlite3.Connection) -> None:
    """Extend the `feeds` table with the empty-pass soft-error counter. DO NOT
    EDIT after landing.

    Idempotent per the runner contract: `PRAGMA table_info` is consulted so an
    `ADD COLUMN` already present is skipped.
    """
    existing = {row[1] for row in conn.execute("PRAGMA table_info(feeds)").fetchall()}
    for name, decl in _V4_FEEDS_COLUMNS:
        if name in existing:
            continue
        conn.execute(f"ALTER TABLE feeds ADD COLUMN {name} {decl}")


# --- v5: split `articles.reason` into purpose-named feedback signals ---


_V5_NEW_ARTICLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("recommend_category", "TEXT"),
    ("reject_note", "TEXT"),
)


def _apply_v5_sqlite(conn: sqlite3.Connection) -> None:
    """Split the overloaded `articles.reason` column into three feedback signals.

    See `plan/feature-feedback-signal-split-1.md` REQ-1309 for the full
    contract. DO NOT EDIT after landing.

    Idempotent per the runner contract:
      - Step 1 ADD COLUMNs are guarded by `PRAGMA table_info`.
      - Step 2 RENAME is guarded by checking both names against `table_info`.
      - Step 3 back-fill WHERE clauses include precedence guards so a second
        apply matches zero rows.
    """
    cols = {row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if not cols:
        # `articles` table absent — only happens in migration tests that seed
        # a partial schema. Real DBs always have it from v1. No-op so the
        # other test fixtures keep working.
        return

    # Step 1: add the two new columns.
    for name, decl in _V5_NEW_ARTICLE_COLUMNS:
        if name in cols:
            continue
        conn.execute(f"ALTER TABLE articles ADD COLUMN {name} {decl}")

    # Step 2: rename `reason` -> `reject_reason`.
    cols = {row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if "reason" in cols and "reject_reason" not in cols:
        conn.execute("ALTER TABLE articles RENAME COLUMN reason TO reject_reason")

    # Step 3: back-fill. Rule A — recommend-category prefixes inherited from
    # the recommender step into `reject_reason`. Move them to
    # `recommend_category` and NULL out `reject_reason`. Rows that history
    # marks as user-rejected belong to Rule C (which stamps
    # `reject_reason='user:not_interested'`); exclude them here so the rule
    # order is commutative per REQ-1309.
    #
    # The Rule A prefix list (`A-urgent:`, `B-high-regular:`, `deep:`) and the
    # Rule C NOT LIKE list (`learn-triage:`, `anchor-fp:`, `haiku-fp:`) are
    # disjoint by design: Rule A enumerates the recommend-category prefixes;
    # Rule C excludes the recommender-reject-reason prefixes (so Rule C
    # cannot rewrite a row already correctly carrying a recommender-side
    # reject reason). Disambiguation between "A-urgent row that the user
    # later rejected" and "A-urgent row still in the recommender pipeline"
    # is done by the `NOT EXISTS` history subquery on Rule A — without it,
    # Rule A would steal Rule C's input and the user-reject signal would
    # be lost.
    conn.execute(
        """
        UPDATE articles
        SET recommend_category = reject_reason,
            reject_reason = NULL
        WHERE recommend_category IS NULL
          AND reject_reason IS NOT NULL
          AND (
            reject_reason LIKE 'A-urgent:%'
            OR reject_reason LIKE 'B-high-regular:%'
            OR reject_reason LIKE 'deep:%'
          )
          AND NOT EXISTS (
            SELECT 1 FROM history h
            WHERE h.article_id = articles.id
              AND h.actor = 'user'
              AND h.to_status = 'rejected'
          )
        """
    )

    # Rule C — rows where a user-reject preserved an inherited recommend
    # category. Detect via `history` (actor='user', to_status='rejected'), move
    # the category and stamp `reject_reason='user:not_interested'`.
    conn.execute(
        """
        UPDATE articles
        SET recommend_category = reject_reason,
            reject_reason = 'user:not_interested'
        WHERE recommend_category IS NULL
          AND reject_reason IS NOT NULL
          AND reject_reason != 'user:not_interested'
          AND reject_reason NOT LIKE 'learn-triage:%'
          AND reject_reason NOT LIKE 'anchor-fp:%'
          AND reject_reason NOT LIKE 'haiku-fp:%'
          AND EXISTS (
            SELECT 1 FROM history h
            WHERE h.article_id = articles.id
              AND h.actor = 'user'
              AND h.to_status = 'rejected'
          )
        """
    )

    # Rule D — anything not matched by A, B, or C: leave the value in place
    # but log a WARNING per row so the operator can investigate post-hoc.
    unmatched = conn.execute(
        """
        SELECT id, reject_reason FROM articles
        WHERE reject_reason IS NOT NULL
          AND reject_reason != 'user:not_interested'
          AND reject_reason NOT LIKE 'learn-triage:%'
          AND reject_reason NOT LIKE 'anchor-fp:%'
          AND reject_reason NOT LIKE 'haiku-fp:%'
        """
    ).fetchall()
    for row in unmatched:
        logger.warning(
            "v5 migration: unmatched reject_reason value on article %s: %r",
            row[0],
            row[1],
        )


# --- v6: trigger-driven `articles_audit`; drop legacy `history` ---


_V6_AUDIT_TABLE_DDL = """
CREATE TABLE IF NOT EXISTS articles_audit (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id TEXT NOT NULL,
    op TEXT NOT NULL CHECK (op IN ('INSERT','UPDATE','DELETE')),
    at INTEGER NOT NULL,
    old_row TEXT,
    new_row TEXT
)
"""


def _apply_v6_sqlite(conn: sqlite3.Connection) -> None:
    """Install trigger-driven `articles_audit` and drop the legacy `history` table.

    REQ-1500 / REQ-1501 / REQ-1503 / REQ-1504 / REQ-1508. DO NOT EDIT
    after landing.

    Order is load-bearing:

    1. Create `articles_audit` (the trigger target).
    2. Create supporting indices.
    3. Re-derive triggers from the current `articles` column list.
    4. Baseline-snapshot existing `articles` rows into `articles_audit`
       so the audit table starts non-empty and reflects current state
       (REQ-1504). The baseline INSERT writes to `articles_audit`, not
       to `articles`, so it does NOT re-fire the triggers regardless of
       install order. `WHERE NOT EXISTS (SELECT 1 FROM articles_audit)`
       guards against double-baselining on direct re-entry (the runner's
       `user_version` recheck guards the public entry point, so this
       branch is reachable only via direct `_apply_v6_sqlite` calls).
       Each baseline row's `at` is the pre-existing `articles.created_at`
       so forensic queries against the pre-cutover dataset retain
       per-row ingest timing (rather than collapsing every baseline row
       onto the migration-time wall-clock second).
    5. Drop `history`. Last so any earlier failure aborts the v6
       transaction with `history` intact.

    The local import of `audit` avoids a module-load cycle through
    `state_machine` -> `components` -> `store`.
    """
    from loose_feeds.store.audit import (
        articles_column_list,
        install_articles_audit_triggers,
    )

    conn.execute(_V6_AUDIT_TABLE_DDL)
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_articles_audit_article ON articles_audit(article_id)"
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_articles_audit_at ON articles_audit(at)")

    install_articles_audit_triggers(conn)

    columns = articles_column_list(conn)
    if columns:
        new_args = ", ".join(f"'{col}', {col}" for col in columns)
        conn.execute(
            f"""
            INSERT INTO articles_audit (article_id, op, at, old_row, new_row)
            SELECT id, 'INSERT', created_at, NULL, json_object({new_args})
            FROM articles
            WHERE NOT EXISTS (SELECT 1 FROM articles_audit)
            """
        )

    conn.execute("DROP TABLE IF EXISTS history")


# --- v7: interpretation columns (summary / quality / shelf_life_days / interpreted_at) ---


_V7_ARTICLE_COLUMNS: tuple[tuple[str, str], ...] = (
    ("interpretation_summary", "TEXT"),
    ("quality", "TEXT"),
    ("shelf_life_days", "INTEGER"),
    ("interpreted_at", "INTEGER"),
)


def _apply_v7_sqlite(conn: sqlite3.Connection) -> None:
    """Add the four interpretation columns to `articles` and re-derive audit triggers.

    See `plan/feature-interpretation-shelf-life-expiry-1.md` REQ-010..REQ-014.
    DO NOT EDIT after landing — index DDL or trigger derivation can be added
    in a later migration; the v7 entry itself is the historical record of
    "introduce the four interpretation columns."

    The three-state encoding: `interpreted_at IS NULL` is unjudged; non-NULL
    with `shelf_life_days IS NULL` is judged-evergreen; non-NULL with non-NULL
    `shelf_life_days` is judged-finite (expires at `interpreted_at +
    shelf_life_days * 86400`).

    Per PAT-1501, ends with `install_articles_audit_triggers(conn)` so the
    trigger DDL is re-derived against the post-migration column list. The
    helper internally no-ops when `articles` is absent (REQ-1502), so the
    call is safe in every fixture shape.

    Operator note (RISK-005): existing `pending` rows are unjudged after v7
    applies (`interpreted_at IS NULL` is the default). The MCP
    `list_pending_articles(mode="recommendation")` path — which is the
    default `mode` — restricts to judged rows, so it will return zero items
    until the interpretation job drains the unjudged backlog. The
    `mode="interpretation"` path is the drain mechanism.
    """
    from loose_feeds.store.audit import install_articles_audit_triggers

    cols = {row[1] for row in conn.execute("PRAGMA table_info(articles)").fetchall()}
    if cols:
        # Re-apply safety: ALTERs are guarded individually; CREATE INDEX uses
        # IF NOT EXISTS. No state-changing work happens when every column is
        # already present.
        for name, decl in _V7_ARTICLE_COLUMNS:
            if name in cols:
                continue
            conn.execute(f"ALTER TABLE articles ADD COLUMN {name} {decl}")

        # Three indices cover the new read paths:
        # - `idx_articles_interpreted_at` keeps `interpreted_at IS NOT NULL`
        #   scans narrow when a future caller needs the full sorted view.
        # - `idx_articles_unjudged_pending` narrows the interpretation-mode
        #   listing once the backlog drains and the predicate becomes selective.
        # - `idx_articles_judged_pending` narrows BOTH the expiry sweep
        #   predicate and the recommendation-mode listing pool (M3 fix from
        #   review): without it, both reads degrade to a status-prefixed scan
        #   filtered by `interpreted_at IS NOT NULL` once judged rows
        #   accumulate.
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_articles_interpreted_at ON articles(interpreted_at)"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_articles_unjudged_pending "
            "ON articles(created_at, id) WHERE status='pending' AND interpreted_at IS NULL"
        )
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_articles_judged_pending "
            "ON articles(interpreted_at, shelf_life_days, created_at, id) "
            "WHERE status='pending' AND interpreted_at IS NOT NULL"
        )

    # PAT-1501 unconditional call: trigger re-derivation is the contract
    # for any migration that touches `articles` columns. The helper is a
    # no-op when `articles` is absent, so guarding by `cols` is redundant
    # and would inconsistently skip the helper in fixture shapes that
    # legitimately reach v7 without an `articles` table.
    install_articles_audit_triggers(conn)


# --- v8: rewrite articles_audit UPDATE triggers as per-column diffs ---


def _apply_v8_sqlite(conn: sqlite3.Connection) -> None:
    """Rewrite `articles_audit` UPDATE triggers from full-row snapshots to per-column diffs.

    See `plan/refactor-articles-audit-diff-format-1.md` REQ-200..REQ-203.
    DO NOT EDIT after landing.

    Idempotent: the helper itself is idempotent (DROP/CREATE), and the
    v6/v7-shaped triggers are dropped by the same
    `DROP TRIGGER IF EXISTS articles_audit_*` lines that drop v8-shaped
    ones — so the transition from snapshot triggers to diff triggers
    happens atomically within the migration's transaction.

    Pre-v8 `articles_audit` rows are NOT rewritten (REQ-202); they
    remain on disk in snapshot shape and continue to be queryable under
    the REQ-100 recipe convention (NULL-safe `IS` / `IS NOT` between
    `json_extract` results).
    """
    from loose_feeds.store.audit import install_articles_audit_triggers

    install_articles_audit_triggers(conn)


@dataclass(frozen=True)
class Migration:
    version: int
    description: str
    apply_sqlite: Callable[[sqlite3.Connection], None] | None
    # `dim` is the embedder vector dimension. Callbacks that don't need it
    # (most ALTER-style migrations) ignore the argument.
    apply_lance: Callable[[lancedb.DBConnection, int], None] | None


# Registry. Append new migrations as the project's schema evolves; never
# renumber, never reorder, never edit an applied entry's callbacks.
MIGRATIONS: list[Migration] = [
    Migration(
        version=1,
        description="baseline",
        apply_sqlite=_apply_v1_sqlite,
        apply_lance=_apply_v1_lance,
    ),
    Migration(
        version=2,
        description="extend feeds with health columns",
        apply_sqlite=_apply_v2_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=3,
        description="add anchors table",
        apply_sqlite=_apply_v3_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=4,
        description="extend feeds with consecutive_empty_passes",
        apply_sqlite=_apply_v4_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=5,
        description="split articles.reason into recommend_category / reject_reason / reject_note",
        apply_sqlite=_apply_v5_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=6,
        description="install articles_audit (triggers + baseline snapshot); drop history table",
        apply_sqlite=_apply_v6_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=7,
        description=(
            "add interpretation columns to articles "
            "(interpretation_summary / quality / shelf_life_days / interpreted_at)"
        ),
        apply_sqlite=_apply_v7_sqlite,
        apply_lance=None,
    ),
    Migration(
        version=8,
        description="rewrite articles_audit UPDATE triggers from full-row snapshots to per-column diffs",
        apply_sqlite=_apply_v8_sqlite,
        apply_lance=None,
    ),
]


def _validate_registry(migrations: list[Migration]) -> None:
    """Assert the registry is a gapless 1..N sequence starting at 1.

    Exposed as a module function so tests can exercise it against synthetic
    registries. A bare import-time `assert` cannot be monkeypatched after
    the fact.
    """
    versions = [m.version for m in migrations]
    assert versions, "MIGRATIONS registry is empty"
    assert versions[0] == 1, f"first migration must be version 1, got {versions[0]}"
    assert versions == list(range(1, len(migrations) + 1)), (
        f"MIGRATIONS versions must be gapless 1..N, got {versions}"
    )


_validate_registry(MIGRATIONS)

BASELINE_VERSION: int = max(m.version for m in MIGRATIONS)


def run_migrations(data_dir: Path, *, dim: int) -> list[int]:
    """Apply any pending migrations under `data_dir`. Returns the versions applied.

    Idempotent: a fully-migrated `data_dir` returns `[]` and emits no log
    output. One audit-trail WARNING line fires per call that has pending
    work (backup is operator discipline, applied before pulling — the
    runner does not pause).

    `dim` is the embedder vector dimension, passed to LanceDB migration
    callbacks. Required even when SQLite is the only side with pending
    work, because `Migration` callbacks declare their own needs.

    Raises `RuntimeError` (chained) on any migration failure; the SQLite
    transaction is rolled back so `user_version` is unchanged. The LanceDB
    side may have partial work — REQ-510 mandates `apply_lance` callbacks
    be idempotent so re-running the migration is safe.
    """
    data_dir = Path(data_dir)
    sqlite_path = data_dir / SQLITE_FILENAME
    lance_path = data_dir / LANCE_DIRNAME

    data_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(str(sqlite_path))
    try:
        current = int(conn.execute("PRAGMA user_version").fetchone()[0])
        pending = [m for m in MIGRATIONS if m.version > current]
        if not pending:
            return []

        # Audit-trail log only; backup guidance lives in CLAUDE.md / docs
        # because the runner does not pause and the operator cannot act on
        # this line in time.
        logger.warning(
            "applying %d migration(s) to %s",
            len(pending),
            data_dir,
        )

        # Open a LanceDB connection only if some pending migration touches
        # it, so SQLite-only setups don't materialize a `vectors.lance`
        # directory.
        needs_lance = any(m.apply_lance is not None for m in pending)
        lance_db = lancedb.connect(str(lance_path)) if needs_lance else None
        applied: list[int] = []
        for migration in pending:
            try:
                # REQ-506: LanceDB work runs before the SQLite commit so a
                # LanceDB failure leaves SQLite at the prior version. The
                # reverse window (LanceDB succeeded, SQLite failed) is
                # closed by REQ-510 idempotency on retry.
                if migration.apply_lance is not None:
                    assert lance_db is not None  # by construction of needs_lance
                    migration.apply_lance(lance_db, dim)

                conn.execute("BEGIN IMMEDIATE")
                try:
                    # Re-read inside the txn to close the cross-process
                    # race: a concurrent runner that won the lock may have
                    # already applied this version. Without this recheck,
                    # the loser would re-apply with a stale `pending` list.
                    in_txn = int(conn.execute("PRAGMA user_version").fetchone()[0])
                    if in_txn >= migration.version:
                        conn.execute("ROLLBACK")
                        continue
                    if migration.apply_sqlite is not None:
                        migration.apply_sqlite(conn)
                    # `PRAGMA user_version = ?` does not accept parameter
                    # binding; the version is a trusted int from the
                    # registry, so f-string is safe.
                    conn.execute(f"PRAGMA user_version = {migration.version}")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
            except Exception as e:
                raise RuntimeError(
                    f"migration {migration.version} ({migration.description}) failed: {e}"
                ) from e

            logger.info("migration %d: %s applied", migration.version, migration.description)
            applied.append(migration.version)
        return applied
    finally:
        conn.close()

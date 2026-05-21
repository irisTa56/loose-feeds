"""Trigger-driven write audit for the `articles` table (PAT-1500 / PAT-1501).

Every INSERT / UPDATE / DELETE on `articles` fires SQLite triggers that
write a row to `articles_audit` carrying `old_row` / `new_row` JSON
snapshots. The audit log is mechanically complete: state-machine
transitions, migration back-fills, body refreshes, and ad-hoc operator
SQL all surface here without depending on application discipline (PAT-1500).

Trigger DDL is re-derived from `PRAGMA table_info(articles)` on every
`install_articles_audit_triggers` call. Any migration that adds, drops,
or renames a column on `articles` MUST call this helper as the last step
of its `apply_sqlite` callback (PAT-1501 / GUD-1501). `MetadataStore.__init__`
also calls it so a missed in-migration call heals on the next process start.

# Forensic recipe: state-machine intent from `articles_audit` rows

All recipes below assume `op='UPDATE'`. INSERT rows record ingest
(`articles.status` defaults to `'pending'` at INSERT time, never a
state-machine edge). DELETE rows record `delete_pending_article` (the
only article-row delete path).

- `old_row.status='pending' AND new_row.status='recommended'`
  -> **recommender recommended** (the recommender path always writes
  `new_row.recommend_category IS NOT NULL`; state-pair is sufficient
  identification).
- `old_row.status='pending' AND new_row.status='rejected'`
  -> **recommender rejected** (the recommender path writes
  `new_row.reject_reason` from the closed `RecommenderRejectReason`
  Literal in `domain/reject_reason.py`: `learn-triage:off-domain`,
  `learn-triage:off-shape`, `learn-triage:shallow`, `learn-triage:deep`,
  `anchor-fp:marketing`, `anchor-fp:topical-drift`,
  `anchor-fp:incidental-match`, `haiku-fp:overconfident-deep`, `other`;
  state-pair alone identifies the edge, the vocabulary anchors it).
- `old_row.status='recommended' AND new_row.status='interested'`
  -> **user interested** (state-pair only; no column-vocabulary
  signature because the user-interested edge writes only `status` —
  this is the most informative interest signal for centroid feeding,
  PAT-702).
- `old_row.status='recommended' AND new_row.status='rejected'`
  -> **user rejected** (the user path writes
  `new_row.reject_reason='user:not_interested'` from `UserRejectReason`;
  state-pair plus the `user:` prefix identifies the edge).
- `old_row.status='rejected' AND new_row.status='pending'
   AND new_row.reject_reason IS NULL AND new_row.reject_note IS NULL`
  -> **user revive** (the revive edge explicitly clears
  `reject_reason` / `reject_note` per existing state-machine
  semantics).
- **Fallback**: an UPDATE row whose state-pair does NOT match any of
  the above five is by definition a non-`transition` write (migration
  back-fill, `refresh_article_body` body-clock update, ad hoc operator
  SQL). `refresh_article_body` is identifiable by
  `old_row.status == new_row.status AND new_row.fetched_at >
  old_row.fetched_at AND new_row.updated_at > old_row.updated_at` (no
  status flip, body-clock advance only).

The recipe leans on the `Actor` literal and the
`RecommenderRejectReason` / `UserRejectReason` literals in
`domain/reject_reason.py`. Future additions to those literals require
updating this recipe.
"""

from __future__ import annotations

import logging
import re
import sqlite3

logger = logging.getLogger(__name__)

# Column names are interpolated unquoted into the generated CREATE TRIGGER
# DDL (both as bare `NEW.col` / `OLD.col` references and as single-quoted
# `json_object('col', ...)` key literals). Restrict to plain identifiers so
# a future migration that adds a column named with a reserved word or an
# embedded quote fails loudly at install time rather than producing
# malformed DDL or trigger bodies whose JSON keys differ from the source
# column. The shape mirrors SQLite's own bare-identifier rule.
_VALID_COLUMN_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class InvalidColumnNameError(RuntimeError):
    """Raised when an `articles` column name is not a plain identifier.

    The audit-trigger generator builds DDL by string interpolation, so a
    non-trivial column name (reserved word, embedded quote, whitespace)
    would either produce malformed SQL or shift the emitted JSON key off
    the column it represents. This is a hard error rather than a silent
    skip: an unwriteable audit row is worse than no audit row.
    """


def articles_column_list(conn: sqlite3.Connection) -> list[str]:
    """Return the `articles` table column names in declaration order.

    Returns `[]` (not raises) when the table is absent. The helper's job
    is to inform callers of the current shape, not to police whether
    migrations have run.

    Raises `InvalidColumnNameError` when any column name would be unsafe
    to interpolate into the trigger DDL. This deliberately escalates a
    silent-corruption failure mode to startup-time loud failure.
    """
    rows = conn.execute("PRAGMA table_info(articles)").fetchall()
    names = [row[1] for row in rows]
    for name in names:
        if not _VALID_COLUMN_NAME.match(name):
            raise InvalidColumnNameError(
                f"articles column name {name!r} is not a plain identifier; "
                "the audit-trigger generator cannot interpolate it safely"
            )
    return names


def _json_object_args(columns: list[str], prefix: str) -> str:
    """Build the comma-separated argument list for SQLite `json_object(...)`.

    SQLite has no `NEW.*` / `OLD.*` shortcut for `json_object`, so the
    column list is materialised as `'col', PREFIX.col` pairs.
    """
    return ", ".join(f"'{col}', {prefix}.{col}" for col in columns)


def install_articles_audit_triggers(conn: sqlite3.Connection) -> None:
    """Re-derive and install the three `articles_audit` triggers.

    Idempotent: `DROP TRIGGER IF EXISTS` precedes each `CREATE TRIGGER`
    so running the helper twice is equivalent to running it once.

    When `articles` is absent (column list empty), logs at DEBUG and
    returns without raising. This keeps test fixtures that construct
    stores against a partial schema viable; the `MetadataStore`
    docstring already documents the migrations-precondition, so the
    helper does not duplicate that policing.
    """
    columns = articles_column_list(conn)
    if not columns:
        logger.debug("articles table absent — skipping trigger install")
        return

    new_args = _json_object_args(columns, "NEW")
    old_args = _json_object_args(columns, "OLD")

    # Execute statements individually rather than via `executescript`:
    # `executescript` issues a COMMIT before running, which would break
    # the `BEGIN IMMEDIATE` transaction the migration runner holds open
    # around `apply_sqlite` callbacks (see `migrations.py` notes on
    # `_V1_SQLITE_STATEMENTS`).
    statements = (
        "DROP TRIGGER IF EXISTS articles_audit_insert",
        "DROP TRIGGER IF EXISTS articles_audit_update",
        "DROP TRIGGER IF EXISTS articles_audit_delete",
        f"""
        CREATE TRIGGER articles_audit_insert
        AFTER INSERT ON articles
        FOR EACH ROW
        BEGIN
            INSERT INTO articles_audit (article_id, op, at, old_row, new_row)
            VALUES (NEW.id, 'INSERT', strftime('%s','now'),
                    NULL, json_object({new_args}));
        END
        """,
        f"""
        CREATE TRIGGER articles_audit_update
        AFTER UPDATE ON articles
        FOR EACH ROW
        BEGIN
            INSERT INTO articles_audit (article_id, op, at, old_row, new_row)
            VALUES (NEW.id, 'UPDATE', strftime('%s','now'),
                    json_object({old_args}), json_object({new_args}));
        END
        """,
        f"""
        CREATE TRIGGER articles_audit_delete
        AFTER DELETE ON articles
        FOR EACH ROW
        BEGIN
            INSERT INTO articles_audit (article_id, op, at, old_row, new_row)
            VALUES (OLD.id, 'DELETE', strftime('%s','now'),
                    json_object({old_args}), NULL);
        END
        """,
    )
    for stmt in statements:
        conn.execute(stmt)

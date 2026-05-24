"""Trigger-driven write audit for the `articles` table (PAT-1500 / PAT-1501).

Every INSERT / UPDATE / DELETE on `articles` fires SQLite triggers that
write a row to `articles_audit`. INSERT and DELETE rows carry a
full-row JSON snapshot (the only sensible encoding: an INSERT is "the
row appeared, here is its initial value"; a DELETE is "the row is gone,
here is what was lost"). UPDATE rows carry a **per-column diff** from
v8 onward — `old_row` / `new_row` each list only the columns whose
value actually changed in that write. The audit log is mechanically
complete: state-machine transitions, migration back-fills, body
refreshes, expiry sweeps, and ad-hoc operator SQL all surface here
without depending on application discipline (PAT-1500).

Trigger DDL is re-derived from `PRAGMA table_info(articles)` on every
`install_articles_audit_triggers` call. Any migration that adds, drops,
or renames a column on `articles` MUST call this helper as the last step
of its `apply_sqlite` callback (PAT-1501 / GUD-1501).
`MetadataStore.__init__` also calls it so a missed in-migration call
heals on the next process start.

# UPDATE diff encoding (v8+)

The UPDATE trigger emits, for each side, a `json_group_object(col,
value)` aggregated over a `UNION ALL` of one
`SELECT '<col>' AS col, <PREFIX>.<col> AS value WHERE OLD.<col> IS NOT NEW.<col>`
clause per column. Two sub-queries are emitted (one with `PREFIX=OLD`,
one with `NEW`); both share the identical WHERE predicate, so they
aggregate the same key set on each side. SQLite's `IS NOT` is the
NULL-safe inequality — using `!=` would silently miss any transition
involving a NULL value (e.g. setting `interpreted_at` on a previously
unjudged row would be invisible because `NULL != value` is NULL, not
TRUE).

When zero columns changed, both inner sub-queries return zero rows and
`json_group_object` over zero rows returns the empty JSON object
`'{}'` (a SQLite-specific quirk — most aggregates return NULL on zero
rows). The trigger wraps each aggregate in `NULLIF(..., '{}')` so the
empty-object case collapses to SQL NULL. The trigger fires on every
AFTER UPDATE event regardless (no `WHEN` clause), so a no-op UPDATE —
e.g. `UPDATE articles SET title = title WHERE id = ?`, or two
same-second `set_interpretation` calls writing identical values —
produces a distinguishable audit row: `op='UPDATE' AND old_row IS NULL
AND new_row IS NULL`. Preserving these rows is non-negotiable: "an
UPDATE statement was issued and changed nothing observable" is
forensic information distinct from "no UPDATE statement was issued".

Pre-v8 audit rows (INSERT / UPDATE / DELETE in full-snapshot shape)
remain on disk in their original shape and are queryable uniformly
under the recipe convention below.

# Forensic recipe: identifying writers from `articles_audit` rows

## Authoring convention

All recipes below assume `op='UPDATE'`. INSERT rows record ingest
(`articles.status` defaults to `'pending'` at INSERT time, never a
state-machine edge). DELETE rows record `delete_pending_article` (the
only article-row delete path).

Predicates use NULL-safe `IS` / `IS NOT` between `json_extract`
results, NOT `=` / `!=`. The three forms:

- "X changed":   `json_extract(new_row,'$.X') IS NOT json_extract(old_row,'$.X')`
- "X unchanged": `json_extract(new_row,'$.X') IS json_extract(old_row,'$.X')`
- "X has value Y after this write": `json_extract(new_row,'$.X') = Y`

This convention makes recipes uniform across pre-v8 snapshot rows
(where the key is present with the same value when unchanged) and v8+
diff rows (where the key is absent on both sides when unchanged):
`'pending' IS 'pending'` and `NULL IS NULL` both evaluate TRUE. A
recipe written with `=` for "unchanged" would silently return zero
matches against v8 diff rows because `NULL = NULL` is NULL.

The third form (`= Y` for "value equals literal") is safe only when
the column is NOT NULL in the `articles` schema (e.g., `status`); for
nullable columns prefer `IS Y` against the literal so an unchanged-
and-NULL row (key absent under v8) is handled uniformly with a
present-with-NULL row (pre-v8 snapshot).

## Recipes

State-machine edges (5 from `refactor-articles-write-audit-1.md`
REQ-1506 + 1 from `feature-interpretation-shelf-life-expiry-1.md`
REQ-400 for `pending → expired`):

- `json_extract(old_row,'$.status')='pending' AND json_extract(new_row,'$.status')='recommended'`
  -> **recommender recommended** (the recommender path always writes a
  non-NULL `recommend_category`; the state-pair is sufficient
  identification).

- `json_extract(old_row,'$.status')='pending' AND json_extract(new_row,'$.status')='rejected'`
  -> **recommender rejected** (the recommender path writes
  `new_row.reject_reason` from the closed `RecommenderRejectReason`
  Literal in `domain/reject_reason.py`: `learn-triage:off-domain`,
  `learn-triage:off-shape`, `learn-triage:shallow`,
  `learn-triage:deep`, `anchor-fp:marketing`,
  `anchor-fp:topical-drift`, `anchor-fp:incidental-match`,
  `haiku-fp:overconfident-deep`, `other`; state-pair alone identifies
  the edge, the vocabulary anchors it).

- `json_extract(old_row,'$.status')='recommended' AND json_extract(new_row,'$.status')='interested'`
  -> **user interested** (state-pair only).

- `json_extract(old_row,'$.status')='recommended' AND json_extract(new_row,'$.status')='rejected'`
  -> **user rejected** (the user path writes
  `new_row.reject_reason='user:not_interested'`).

- `json_extract(old_row,'$.status')='rejected' AND json_extract(new_row,'$.status')='pending'
   AND json_extract(new_row,'$.reject_reason') IS NULL
   AND json_extract(new_row,'$.reject_note') IS NULL`
  -> **user revive of rejected** (the revive edge explicitly clears
  `reject_reason` / `reject_note`). The NULL assertion is a
  state-machine invariant check — under v8 diff encoding, the columns
  changed from non-NULL to NULL so the keys are present in `new_row`
  with JSON null; `json_extract` extracts to SQL NULL either way.

- `json_extract(old_row,'$.status')='pending' AND json_extract(new_row,'$.status')='expired'`
  -> **expiry sweep** (the only writer of this edge by construction of
  `ALLOWED_TRANSITIONS`; `actor='expiry'` is the unique permitted
  actor).

- `json_extract(old_row,'$.status')='expired' AND json_extract(new_row,'$.status')='pending'
   AND json_extract(new_row,'$.interpretation_summary') IS NULL
   AND json_extract(new_row,'$.quality') IS NULL
   AND json_extract(new_row,'$.shelf_life_days') IS NULL
   AND json_extract(new_row,'$.interpreted_at') IS NULL`
  -> **user revive of expired** (only `user` is permitted by
  `ALLOWED_TRANSITIONS` for this edge; `_attempt_revive` is the only
  caller and always clears the four interpretation columns inside the
  same UPDATE). The four `IS NULL` clauses are a state-machine
  invariant check and accept both shapes uniformly: "column changed
  from non-NULL to NULL" (key present with JSON null) and "column was
  already NULL" (key absent in v8 diff because the column didn't
  actually change), since `json_extract` of either yields SQL NULL.

Non-status writers (the column-vocabulary anchors):

- `json_extract(new_row,'$.interpreted_at') IS NOT json_extract(old_row,'$.interpreted_at')
   AND json_extract(new_row,'$.interpreted_at') IS NOT NULL
   AND json_extract(new_row,'$.status') IS json_extract(old_row,'$.status')`
  -> **`set_interpretation`** (status-preserving, `interpreted_at`
  advances). Under v8 diff encoding the "status unchanged" predicate
  evaluates `NULL IS NULL = TRUE` (both keys absent); under pre-v8
  snapshot encoding it evaluates `'pending' IS 'pending' = TRUE`.

- `json_extract(new_row,'$.fetched_at') > json_extract(old_row,'$.fetched_at')
   AND json_extract(new_row,'$.status') IS json_extract(old_row,'$.status')`
  -> **`refresh_article_body`** (body-clock advance only; status
  unchanged; `updated_at` also advances but the predicate is anchored
  on `fetched_at` because that is the body-clock column that
  semantically distinguishes this writer). The `>` (not `IS NOT`)
  enforces forward advance: a manual `UPDATE` that rewinds
  `fetched_at` is not a `refresh_article_body` write and must not be
  classified as one. `>` is also implicitly NULL-safe for the absent-
  key case (v8 diff with `fetched_at` unchanged extracts to NULL, and
  `NULL > NULL` is NULL → recipe correctly does not match).

Fallback: an UPDATE row matching none of the above is a non-
`transition`, non-`set_interpretation`, non-`refresh_article_body`
write. Future writers MUST add their own recipe here when they
introduce a distinguishable column-set signature. A row with
`old_row IS NULL AND new_row IS NULL` is a no-op UPDATE statement
(zero columns changed) — preserved as forensic evidence that the
writer ran, but not classifiable into any writer because there is no
diff to identify it from.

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
    column list is materialised as `'col', PREFIX.col` pairs. Used by
    the INSERT and DELETE triggers, which carry a full-row snapshot.
    """
    return ", ".join(f"'{col}', {prefix}.{col}" for col in columns)


def _diff_union_all(columns: list[str], value_prefix: str) -> str:
    """Build the `UNION ALL` body for the UPDATE trigger's diff aggregate.

    Returns one
    ``SELECT '<col>' AS col, <value_prefix>.<col> AS value WHERE OLD.<col> IS NOT NEW.<col>``
    per column, joined by ``UNION ALL``. The caller wraps it in
    ``SELECT json_group_object(col, value) FROM (<body>)``.

    Two calls (one with ``value_prefix='OLD'``, one with ``'NEW'``) MUST
    be made for the UPDATE trigger so the two sub-queries share the
    identical WHERE predicate and therefore aggregate the same key set.

    `IS NOT` is the NULL-safe inequality. `!=` would evaluate to NULL
    whenever either side is NULL, silently dropping every column whose
    value crossed a NULL boundary in this UPDATE.

    Columns whose values are equal under `IS` produce zero rows from
    their per-column SELECT and so are absent from the aggregate. When
    every column is equal, the aggregate is over zero rows and
    `json_group_object` returns the empty JSON object `'{}'` (a
    SQLite-specific quirk — most aggregates return NULL on zero rows).
    The caller is responsible for wrapping each aggregate in
    `NULLIF(..., '{}')` to collapse the empty-object case to SQL NULL,
    which is the no-op-UPDATE signal documented in the module
    docstring.
    """
    clauses = [
        f"SELECT '{col}' AS col, {value_prefix}.{col} AS value WHERE OLD.{col} IS NOT NEW.{col}"
        for col in columns
    ]
    return " UNION ALL ".join(clauses)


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
    update_old_diff = _diff_union_all(columns, "OLD")
    update_new_diff = _diff_union_all(columns, "NEW")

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
                    NULLIF((SELECT json_group_object(col, value) FROM ({update_old_diff})), '{{}}'),
                    NULLIF((SELECT json_group_object(col, value) FROM ({update_new_diff})), '{{}}'));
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

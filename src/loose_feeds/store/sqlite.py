import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from loose_feeds.store.audit import install_articles_audit_triggers

# Failure kinds recorded by the ingest pipeline at each of the five
# `_Outcome.FAILED`-return sites. Exported so callers (pipeline) and the
# store agree on the value set without relying on string conventions.
FailureKind = Literal["extract", "empty", "embed", "insert", "vector"]


@dataclass(frozen=True)
class Article:
    id: str
    canonical_url: str
    source_id: str | None
    title: str | None
    fetched_at: int | None
    status: str
    summary: str | None
    recommend_category: str | None
    reject_reason: str | None
    reject_note: str | None
    published_at: int | None
    created_at: int
    updated_at: int
    # Interpretation columns (v7). `interpreted_at` is the judged marker:
    # NULL => unjudged; non-NULL with `shelf_life_days IS NULL` => evergreen;
    # non-NULL with non-NULL `shelf_life_days` => finite (expires at
    # `interpreted_at + shelf_life_days * 86400`).
    interpretation_summary: str | None = None
    quality: str | None = None
    shelf_life_days: int | None = None
    interpreted_at: int | None = None


@dataclass(frozen=True)
class FeedState:
    site_id: str
    etag: str | None
    last_modified: str | None
    last_fetched_at: int | None
    last_success_at: int | None = None
    consecutive_failures: int = 0
    last_entry_published_at: int | None = None
    last_new_article_at: int | None = None
    # Number of consecutive successful-fetch ticks where the latest 200 had
    # zero URL-resolvable entries. Reset to 0 on a 200 with at least one
    # resolvable entry; preserved across 304 (cached body is authoritative)
    # AND across fetch failures (a flake that interrupts the empty streak
    # should not erase it — `dead` takes over before `empty` is hidden, so
    # the operator never loses signal). The `"empty"` health badge in
    # `domain/health.py` derives from this column.
    consecutive_empty_passes: int = 0


@dataclass(frozen=True)
class FailureRecord:
    """One row of `failed_entries`. Returned by `list_failures` for UI / API."""

    canonical_url: str
    last_failed_at: int
    failure_count: int
    last_error: str


@dataclass(frozen=True)
class ExclusionRecord:
    """One row of `excluded_urls`. Returned by `list_exclusions` for UI / API."""

    canonical_url: str
    reason: str
    excluded_at: int


@dataclass(frozen=True)
class Anchor:
    """One row of `anchors`. The embedding is stored as raw float32 bytes."""

    id: int
    text: str
    embedding: bytes
    embedding_dim: int
    created_at: int


class StaleStateError(Exception):
    """Raised when a guarded UPDATE matched zero rows (concurrent transition)."""


class ArticleNotFoundError(Exception):
    """Raised when a SQL primitive observes that no row exists for the given id.

    Lives at the store layer (not the domain layer) because the condition
    is a SQL-row absence, not a state-machine concept; this keeps the store
    self-contained without function-local imports from domain. Re-exported
    from `domain/state_machine.py` for backward compatibility with callers
    that previously imported it from there.
    """


class WrongStatusForDeleteError(Exception):
    """Raised by `delete_pending_article` when the row exists but is not pending.

    A status-mismatch on a delete is structurally different from an
    `IllegalTransitionError` (which describes a forbidden edge in the
    4-edge state-machine table). Surfacing it as its own type keeps the
    state-machine vocabulary unambiguous and lets the route map both
    classes to 409 without conflating them.
    """

    def __init__(self, article_id: str, actual_status: str) -> None:
        super().__init__(
            f"article {article_id!r} is in status {actual_status!r}, "
            "delete-pending requires 'pending'"
        )
        self.article_id = article_id
        self.actual_status = actual_status


class AnchorExistsError(Exception):
    """Raised when `add_anchor` collides with an existing `text` (UNIQUE constraint)."""

    def __init__(self, text: str) -> None:
        super().__init__(f"anchor with text {text!r} already exists")
        self.text = text


class AnchorNotFoundError(Exception):
    """Raised when `delete_anchor` is called with an id that does not exist."""

    def __init__(self, anchor_id: int) -> None:
        super().__init__(f"anchor id {anchor_id} not found")
        self.anchor_id = anchor_id


# Hard upper bound on the number of anchors. Defined here (re-exported from
# `domain/anchors.py`) so `add_anchor`'s keyword-only default can reference it
# without a domain → store import-direction reversal. See
# `plan/feature-anchor-mcp-tools-1.md` REQ-1001 / CON-1001 for the rationale:
# the cap bounds Voyage `embed_query` exposure under LLM-driven curation and
# MUST be enforced at the SQL layer, not by a Python-level pre-check.
MAX_ANCHORS = 100


class IllegalInterpretationStatusError(Exception):
    """Raised by `set_interpretation` when the target row's status != 'pending'.

    Interpretation is a `pending`-only write surface (REQ-016). A status
    mismatch is structurally distinct from `IllegalTransitionError` (which
    describes a state-machine edge) and from `ArticleNotFoundError` (which
    describes a missing row), so it gets its own type.
    """

    def __init__(self, article_id: str, actual_status: str) -> None:
        super().__init__(
            f"article {article_id!r} is in status {actual_status!r}, "
            "set_interpretation requires 'pending'"
        )
        self.article_id = article_id
        self.actual_status = actual_status


class AnchorLimitExceededError(Exception):
    """Raised by `add_anchor` when the row count would exceed `max_anchors`.

    SQL-level enforcement (REQ-1003): the conditional INSERT atomically
    checks `(SELECT COUNT(*) FROM anchors) < max_anchors`, and a `rowcount
    == 0` after execute means the cap blocked the insert. Subclasses bare
    `Exception` (matching `AnchorExistsError` / `AnchorNotFoundError`); the
    MCP layer wraps it in `ValueError(str(exc))` so the wire failure shape
    is uniform across the three create-side errors.
    """

    def __init__(self, max_anchors: int) -> None:
        super().__init__(f"anchor limit reached (max {max_anchors})")
        self.max_anchors = max_anchors


def _row_to_article(row: sqlite3.Row) -> Article:
    keys = row.keys()
    return Article(
        id=row["id"],
        canonical_url=row["canonical_url"],
        source_id=row["source_id"],
        title=row["title"],
        fetched_at=row["fetched_at"],
        status=row["status"],
        summary=row["summary"],
        recommend_category=row["recommend_category"],
        reject_reason=row["reject_reason"],
        reject_note=row["reject_note"],
        published_at=row["published_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
        # `keys` guard makes this resilient to pre-v7 test fixtures whose
        # `articles` table is still on the v6 column set.
        interpretation_summary=row["interpretation_summary"]
        if "interpretation_summary" in keys
        else None,
        quality=row["quality"] if "quality" in keys else None,
        shelf_life_days=row["shelf_life_days"] if "shelf_life_days" in keys else None,
        interpreted_at=row["interpreted_at"] if "interpreted_at" in keys else None,
    )


class MetadataStore:
    """Thin wrapper over the SQLite metadata DB.

    The caller MUST run `loose_feeds.store.migrations.run_migrations` against
    `path.parent` before constructing this store. The store assumes the DB
    file is already at `BASELINE_VERSION` (or later) and does not bootstrap
    schema itself.

    Audit triggers (PAT-1500) are installed on every store instantiation;
    if `articles` is absent (caller forgot migrations), the install is a
    no-op and the next post-migration store will heal it.
    """

    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        # check_same_thread=False: a single store instance is shared between the
        # APScheduler ingest thread and FastAPI request handlers. Writes serialize
        # through SQLite's per-connection lock — do not construct a second
        # MetadataStore pointing at the same DB, since two connections would
        # contend for the file-level lock instead.
        # DEP-401: `ON CONFLICT` upsert (used by `record_failure` and
        # `upsert_feed_state`) requires SQLite 3.24+. Fail fast so a degraded
        # environment errors at startup rather than the first upsert call.
        # Checked before opening so a failure does not leak the underlying
        # sqlite3 connection (Python warns at GC time otherwise).
        if sqlite3.sqlite_version_info < (3, 24, 0):
            raise RuntimeError(
                f"SQLite >= 3.24 required for ON CONFLICT upsert; found {sqlite3.sqlite_version}"
            )
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        # Re-derive `articles_audit` triggers on every store instantiation
        # (PAT-1501). Belt-and-suspenders for future migrations that add
        # columns and forget to call the helper; no-op when `articles` is
        # absent (REQ-1502), so safe against pre-migration test fixtures.
        install_articles_audit_triggers(self._conn)

    def close(self) -> None:
        self._conn.close()

    @property
    def conn(self) -> sqlite3.Connection:
        return self._conn

    def insert_article(
        self,
        *,
        id: str,
        canonical_url: str,
        status: str,
        source_id: str | None = None,
        title: str | None = None,
        fetched_at: int | None = None,
        summary: str | None = None,
        published_at: int | None = None,
    ) -> None:
        now = int(time.time())
        # `recommend_category` / `reject_reason` / `reject_note` are never set
        # at article-creation time — they are written by the state-machine
        # transitions (`recommender` / `user` actor) — so we omit them from
        # the INSERT and let SQLite default them to NULL.
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO articles
                    (id, canonical_url, source_id, title, fetched_at,
                     status, summary, published_at,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id,
                    canonical_url,
                    source_id,
                    title,
                    fetched_at,
                    status,
                    summary,
                    published_at,
                    now,
                    now,
                ),
            )

    def get_article(self, article_id: str) -> Article | None:
        cur = self._conn.execute("SELECT * FROM articles WHERE id = ?", (article_id,))
        row = cur.fetchone()
        return _row_to_article(row) if row else None

    def get_by_canonical_url(self, canonical_url: str) -> Article | None:
        cur = self._conn.execute(
            "SELECT * FROM articles WHERE canonical_url = ?",
            (canonical_url,),
        )
        row = cur.fetchone()
        return _row_to_article(row) if row else None

    def list_by_status(
        self,
        status: str,
        limit: int | None = None,
        *,
        since: int | None = None,
    ) -> list[Article]:
        """List articles with the given status, ordered by ingest order.

        `since`, if provided, is interpreted as an inclusive lower bound on
        `created_at` (epoch seconds, the same unit used everywhere else in
        this store). Rows with `created_at >= since` are returned.
        """
        sql = "SELECT * FROM articles WHERE status = ?"
        params: list[Any] = [status]
        if since is not None:
            sql += " AND created_at >= ?"
            params.append(since)
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        cur = self._conn.execute(sql, params)
        return [_row_to_article(r) for r in cur.fetchall()]

    def count_by_status(self, status: str) -> int:
        cur = self._conn.execute("SELECT COUNT(*) AS n FROM articles WHERE status = ?", (status,))
        row = cur.fetchone()
        return int(row["n"]) if row else 0

    def count_by_status_for_source(self, source_id: str) -> dict[str, int]:
        """Return per-status article counts for `source_id`.

        Only counts rows where `articles.source_id` matches exactly — covers
        feed / scrape ingest (pipeline writes `site.id` into `source_id`) but
        not `submit_url` rows whose `source_hint` is a free-form string.
        """
        cur = self._conn.execute(
            "SELECT status, COUNT(*) AS n FROM articles WHERE source_id = ? GROUP BY status",
            (source_id,),
        )
        return {row["status"]: int(row["n"]) for row in cur.fetchall()}

    def transition_status(
        self,
        article_id: str,
        from_status: str,
        to_status: str,
        *,
        summary: str | None = None,
        recommend_category: str | None = None,
        reject_reason: str | None = None,
        reject_note: str | None = None,
        clear_reject_signals: bool = False,
        clear_interpretation_signals: bool = False,
    ) -> None:
        """Atomically update article status with optimistic concurrency.

        Raises StaleStateError if the row's current status no longer matches
        from_status (concurrent transition). The UPDATE is captured by the
        `articles_audit` trigger (PAT-1500); actor / intent is recoverable
        from the resulting diff per the forensic recipe in `store/audit.py`.

        `summary`, `recommend_category`, `reject_reason`, and `reject_note`
        each follow the "set when provided, leave alone when None" idiom.
        `clear_reject_signals=True` overrides that idiom for `reject_reason`
        / `reject_note`: both columns are set to NULL in the UPDATE. Used by
        `state_machine.transition` on the `rejected → pending` revive edge
        so the row leaves the rejected state without a stale reject reason
        clinging to it. Mutually exclusive with `reject_reason` /
        `reject_note` arguments — passing both would be incoherent (set then
        clear in the same statement) and raises `ValueError`.
        """
        if clear_reject_signals and (reject_reason is not None or reject_note is not None):
            raise ValueError(
                "clear_reject_signals=True is mutually exclusive with "
                "reject_reason / reject_note arguments"
            )
        # `clear_interpretation_signals` parallels `clear_reject_signals`. The
        # interpretation columns are only ever set via `set_interpretation`
        # (not via `transition_status` kwargs), so the mutual-exclusion guard
        # is just a future-proof — today no caller of `transition_status`
        # accepts interpretation kwargs.
        now = int(time.time())
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [to_status, now]
        if summary is not None:
            sets.append("summary = ?")
            params.append(summary)
        if recommend_category is not None:
            sets.append("recommend_category = ?")
            params.append(recommend_category)
        if reject_reason is not None:
            sets.append("reject_reason = ?")
            params.append(reject_reason)
        if reject_note is not None:
            sets.append("reject_note = ?")
            params.append(reject_note)
        if clear_reject_signals:
            sets.append("reject_reason = NULL")
            sets.append("reject_note = NULL")
        if clear_interpretation_signals:
            sets.append("interpretation_summary = NULL")
            sets.append("quality = NULL")
            sets.append("shelf_life_days = NULL")
            sets.append("interpreted_at = NULL")
        params.extend([article_id, from_status])
        with self._conn:
            cur = self._conn.execute(
                f"UPDATE articles SET {', '.join(sets)} WHERE id = ? AND status = ?",
                params,
            )
            if cur.rowcount == 0:
                raise StaleStateError(
                    f"article {article_id!r} not in expected status {from_status!r}"
                )

    def set_interpretation(
        self,
        article_id: str,
        *,
        interpretation_summary: str,
        quality: str,
        shelf_life_days: int | None,
        interpreted_at: int,
    ) -> bool:
        """Atomically write the four interpretation columns on a pending row.

        REQ-015 / REQ-016 / REQ-018. Returns `was_rejudgement` — True iff the
        pre-update row already had `interpreted_at IS NOT NULL`. The pre-check
        SELECT and the UPDATE share one `with self._conn:` block so the
        read/write window cannot drift.

        Raises:
            ArticleNotFoundError: row does not exist.
            IllegalInterpretationStatusError: row exists but status != 'pending'.
        """
        with self._conn:
            cur = self._conn.execute(
                "SELECT status, interpreted_at FROM articles WHERE id = ?",
                (article_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ArticleNotFoundError(article_id)
            if row["status"] != "pending":
                raise IllegalInterpretationStatusError(article_id, row["status"])
            was_rejudgement = row["interpreted_at"] is not None
            now = int(time.time())
            self._conn.execute(
                """
                UPDATE articles
                SET interpretation_summary = ?,
                    quality = ?,
                    shelf_life_days = ?,
                    interpreted_at = ?,
                    updated_at = ?
                WHERE id = ? AND status = 'pending'
                """,
                (
                    interpretation_summary,
                    quality,
                    shelf_life_days,
                    interpreted_at,
                    now,
                    article_id,
                ),
            )
        return was_rejudgement

    def list_expiry_candidates(self, now: int) -> list[Article]:
        """Rows matching the expiry sweep predicate (REQ-104).

        Returns pending rows that are judged-finite and past their deadline:
        `interpreted_at IS NOT NULL AND shelf_life_days IS NOT NULL AND
        interpreted_at + shelf_life_days * 86400 <= now`. Ordering by `id`
        is enough — the sweep visits every candidate.
        """
        cur = self._conn.execute(
            """
            SELECT * FROM articles
            WHERE status = 'pending'
              AND interpreted_at IS NOT NULL
              AND shelf_life_days IS NOT NULL
              AND interpreted_at + shelf_life_days * 86400 <= ?
            ORDER BY id ASC
            """,
            (now,),
        )
        return [_row_to_article(r) for r in cur.fetchall()]

    def list_pending_unjudged(
        self,
        limit: int | None = None,
        *,
        since: int | None = None,
    ) -> list[Article]:
        """Pending rows with `interpreted_at IS NULL` (interpretation-mode listing)."""
        sql = "SELECT * FROM articles WHERE status = 'pending' AND interpreted_at IS NULL"
        params: list[Any] = []
        if since is not None:
            sql += " AND created_at >= ?"
            params.append(since)
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        cur = self._conn.execute(sql, params)
        return [_row_to_article(r) for r in cur.fetchall()]

    def list_pending_judged(
        self,
        limit: int | None = None,
        *,
        since: int | None = None,
    ) -> list[Article]:
        """Pending rows with `interpreted_at IS NOT NULL` (recommendation-mode pool)."""
        sql = "SELECT * FROM articles WHERE status = 'pending' AND interpreted_at IS NOT NULL"
        params: list[Any] = []
        if since is not None:
            sql += " AND created_at >= ?"
            params.append(since)
        sql += " ORDER BY created_at ASC, id ASC"
        if limit is not None:
            sql += " LIMIT ?"
            params.append(limit)
        cur = self._conn.execute(sql, params)
        return [_row_to_article(r) for r in cur.fetchall()]

    def refresh_article_body(self, article_id: str, fetched_at: int) -> None:
        """Update `fetched_at` and `updated_at` only — used by `re_extract`.

        REQ-924 + PAT-902: this writer is deliberately named distinctly
        from `transition_status`, the state-machine writer. The five
        allowed state-machine edges all mutate `status`; a body refresh
        from `domain/re_extract.py::re_extract` deliberately does NOT
        change status (or summary, feedback signals, published_at).
        Routing it through `transition_status` would smuggle a
        status="..." parameter we never want to vary.

        A separate verb keeps that boundary explicit. Future readers
        scanning for status-changing writes can grep `transition_status`
        and trust that re-extract is not hiding under it. The UPDATE
        itself is captured by the `articles_audit` trigger (PAT-1500)
        so the body-clock write is observable, not invisible.

        Raises:
            ArticleNotFoundError: row with `article_id` does not exist.
        """
        with self._conn:
            cur = self._conn.execute(
                "UPDATE articles SET fetched_at = ?, updated_at = ? WHERE id = ?",
                (fetched_at, fetched_at, article_id),
            )
            if cur.rowcount == 0:
                raise ArticleNotFoundError(article_id)

    def delete_pending_article(self, article_id: str, exclusion_reason: str) -> None:
        """Logical delete of a `pending` article (REQ-009 / NFR-002).

        Inside one transaction: verify the row is `pending`, insert an
        `excluded_urls` row, clear any colocated `failed_entries` row, then
        delete the article row. The article DELETE fires the
        `articles_audit` DELETE trigger (PAT-1500), so the forensic trail
        survives the row removal.

        Order is load-bearing — see `plan/feature-pending-delete-ui-1.md`
        TASK-001 and RISK-101. The exclusion insert and the article delete
        share one `with self._conn:` block so an interleaving ingest worker
        cannot observe the gap-state (no article AND no exclusion); the
        single-transaction guarantee is what closes the resurrection window.

        Raises:
            ArticleNotFoundError: row with `article_id` does not exist.
                The exclusion insert is rolled back together with the raise.
            WrongStatusForDeleteError: row exists but `status != 'pending'`.
                A dedicated store-level exception (not `IllegalTransitionError`,
                which describes edges in the 4-edge state-machine table) so
                the two error categories never get conflated.

        Inlining the exclusion / failure SQL rather than calling
        `add_exclusion` / `clear_failure` is deliberate: those methods each
        open their own `with self._conn:`, which commits on context exit and
        would split this transaction into two.
        """
        now = int(time.time())
        with self._conn:
            cur = self._conn.execute(
                "SELECT status, canonical_url FROM articles WHERE id = ?",
                (article_id,),
            )
            row = cur.fetchone()
            if row is None:
                raise ArticleNotFoundError(article_id)
            if row["status"] != "pending":
                raise WrongStatusForDeleteError(article_id, row["status"])
            canonical_url: str = row["canonical_url"]
            self._conn.execute(
                """
                INSERT INTO excluded_urls (canonical_url, reason, excluded_at)
                VALUES (?, ?, ?)
                ON CONFLICT(canonical_url) DO UPDATE SET
                    reason = excluded.reason,
                    excluded_at = excluded.excluded_at
                """,
                (canonical_url, exclusion_reason, now),
            )
            self._conn.execute(
                "DELETE FROM failed_entries WHERE canonical_url = ?",
                (canonical_url,),
            )
            self._conn.execute(
                "DELETE FROM articles WHERE id = ?",
                (article_id,),
            )

    def get_feed_state(self, site_id: str) -> FeedState | None:
        cur = self._conn.execute("SELECT * FROM feeds WHERE site_id = ?", (site_id,))
        row = cur.fetchone()
        if row is None:
            return None
        return FeedState(
            site_id=row["site_id"],
            etag=row["etag"],
            last_modified=row["last_modified"],
            last_fetched_at=row["last_fetched_at"],
            last_success_at=row["last_success_at"],
            consecutive_failures=row["consecutive_failures"],
            last_entry_published_at=row["last_entry_published_at"],
            last_new_article_at=row["last_new_article_at"],
            consecutive_empty_passes=row["consecutive_empty_passes"],
        )

    def get_failure(self, canonical_url: str) -> tuple[int, int, str] | None:
        """Return `(last_failed_at, failure_count, last_error)` or None.

        Used by `_process_entry` for the REQ-401 backoff pre-check.
        """
        cur = self._conn.execute(
            "SELECT last_failed_at, failure_count, last_error "
            "FROM failed_entries WHERE canonical_url = ?",
            (canonical_url,),
        )
        row = cur.fetchone()
        if row is None:
            return None
        return (
            int(row["last_failed_at"]),
            int(row["failure_count"]),
            row["last_error"],
        )

    def record_failure(self, canonical_url: str, error_kind: FailureKind) -> None:
        """Upsert a failure record: insert with count=1 or increment count.

        Atomically refuses to write if the URL is in `excluded_urls` (closes
        the TOCTOU window between the pipeline's pre-check `is_excluded(canon)`
        and an operator-initiated exclude landing during the same pass —
        without this guard, the URL could end up in both tables, which the
        `/failures` UI would render as duplicate listings). The `INSERT ...
        SELECT ... WHERE NOT EXISTS` form is a single statement so the
        exclusion check evaluates atomically with the write.
        """
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO failed_entries
                    (canonical_url, last_failed_at, failure_count, last_error)
                SELECT ?, ?, 1, ?
                WHERE NOT EXISTS (
                    SELECT 1 FROM excluded_urls WHERE canonical_url = ?
                )
                ON CONFLICT(canonical_url) DO UPDATE SET
                    last_failed_at = excluded.last_failed_at,
                    failure_count = failure_count + 1,
                    last_error = excluded.last_error
                """,
                (canonical_url, now, error_kind, canonical_url),
            )

    def clear_failure(self, canonical_url: str) -> None:
        """Remove a failure record. Idempotent (no row -> no-op).

        REQ-403: clearing is the caller's responsibility (not
        `insert_article`'s) because an `IntegrityError` from a duplicate-insert
        race would abort a colocated DELETE inside the same transaction.
        """
        with self._conn:
            self._conn.execute(
                "DELETE FROM failed_entries WHERE canonical_url = ?",
                (canonical_url,),
            )

    def list_failures(self) -> list[FailureRecord]:
        """All `failed_entries` rows ordered by recency (newest first)."""
        cur = self._conn.execute(
            "SELECT canonical_url, last_failed_at, failure_count, last_error "
            "FROM failed_entries ORDER BY last_failed_at DESC, canonical_url ASC"
        )
        return [
            FailureRecord(
                canonical_url=r["canonical_url"],
                last_failed_at=int(r["last_failed_at"]),
                failure_count=int(r["failure_count"]),
                last_error=r["last_error"],
            )
            for r in cur.fetchall()
        ]

    def add_exclusion(self, canonical_url: str, reason: str) -> None:
        """Mark a URL as permanently excluded (REQ-410).

        Idempotent re-exclusion via `ON CONFLICT` — re-excluding refreshes the
        reason and timestamp without raising. Callers should clear any
        `failed_entries` row for the same URL separately (see
        `domain/failures.exclude_url`).
        """
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO excluded_urls (canonical_url, reason, excluded_at)
                VALUES (?, ?, ?)
                ON CONFLICT(canonical_url) DO UPDATE SET
                    reason = excluded.reason,
                    excluded_at = excluded.excluded_at
                """,
                (canonical_url, reason, now),
            )

    def remove_exclusion(self, canonical_url: str) -> None:
        """Lift an exclusion. Idempotent (no row -> no-op)."""
        with self._conn:
            self._conn.execute(
                "DELETE FROM excluded_urls WHERE canonical_url = ?",
                (canonical_url,),
            )

    def is_excluded(self, canonical_url: str) -> bool:
        """REQ-409 pre-check: cheap presence test used in the ingest pipeline."""
        cur = self._conn.execute(
            "SELECT 1 FROM excluded_urls WHERE canonical_url = ?",
            (canonical_url,),
        )
        return cur.fetchone() is not None

    def list_exclusions(self) -> list[ExclusionRecord]:
        """All `excluded_urls` rows ordered by recency (newest first)."""
        cur = self._conn.execute(
            "SELECT canonical_url, reason, excluded_at FROM excluded_urls "
            "ORDER BY excluded_at DESC, canonical_url ASC"
        )
        return [
            ExclusionRecord(
                canonical_url=r["canonical_url"],
                reason=r["reason"],
                excluded_at=int(r["excluded_at"]),
            )
            for r in cur.fetchall()
        ]

    def upsert_feed_state(
        self,
        site_id: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        last_fetched_at: int | None = None,
        last_success_at: int | None = None,
        consecutive_failures: int | None = None,
        last_entry_published_at: int | None = None,
        last_new_article_at: int | None = None,
        consecutive_empty_passes: int | None = None,
    ) -> None:
        """Upsert one `feeds` row using COALESCE-on-update semantics.

        Every keyword argument defaults to `None`, which means "do not change
        this column on UPDATE." Callers that want to clear a value cannot do
        so through this accessor — by design, since none of the current
        callers need to. `consecutive_failures=0` is a valid (and intended)
        success-path payload distinct from `None`; same for
        `consecutive_empty_passes=0`.

        On INSERT the columns adopt the supplied values directly; missing
        values fall through to the column DEFAULTs (`0` for
        `consecutive_failures` / `consecutive_empty_passes`, `NULL` for the
        rest).
        """
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO feeds (
                    site_id, etag, last_modified, last_fetched_at,
                    last_success_at, consecutive_failures,
                    last_entry_published_at, last_new_article_at,
                    consecutive_empty_passes
                )
                VALUES (?, ?, ?, ?, ?, COALESCE(?, 0), ?, ?, COALESCE(?, 0))
                ON CONFLICT(site_id) DO UPDATE SET
                    etag = COALESCE(excluded.etag, feeds.etag),
                    last_modified = COALESCE(excluded.last_modified, feeds.last_modified),
                    last_fetched_at = COALESCE(excluded.last_fetched_at, feeds.last_fetched_at),
                    last_success_at = COALESCE(excluded.last_success_at, feeds.last_success_at),
                    consecutive_failures = COALESCE(?, feeds.consecutive_failures),
                    last_entry_published_at = COALESCE(
                        excluded.last_entry_published_at, feeds.last_entry_published_at
                    ),
                    last_new_article_at = COALESCE(
                        excluded.last_new_article_at, feeds.last_new_article_at
                    ),
                    consecutive_empty_passes = COALESCE(?, feeds.consecutive_empty_passes)
                """,
                (
                    site_id,
                    etag,
                    last_modified,
                    last_fetched_at,
                    last_success_at,
                    consecutive_failures,
                    last_entry_published_at,
                    last_new_article_at,
                    consecutive_empty_passes,
                    consecutive_failures,
                    consecutive_empty_passes,
                ),
            )

    def record_fetch_success(
        self,
        site_id: str,
        now: int,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
        last_entry_published_at: int | None = None,
        entries_observed: bool | None = None,
    ) -> None:
        """Record one successful fetch attempt for `site_id` in a single write.

        Resets `consecutive_failures` to 0 and stamps `last_success_at` /
        `last_fetched_at`. `etag` / `last_modified` / `last_entry_published_at`
        are forwarded with `None`-means-preserve semantics, which is why the
        304 path can call this with neither cache-header set and the prior
        values carry through.

        `entries_observed` drives the `consecutive_empty_passes` soft-error
        counter:

        - `None` (304 path): leave the counter untouched. A 304 says "your
          cached body is still authoritative", which is neither an empty
          observation nor an entry observation.
        - `True` (200 with one or more parsed entries): reset to 0.
        - `False` (200 with zero parsed entries): increment by 1. Two
          consecutive observations trip the `"empty"` health badge — see
          `domain/health.py`.

        Collapsing all per-fetch updates into one upsert avoids leaking an
        intermediate state on the shared SQLite connection used by the
        scheduler thread and the FastAPI request thread.
        """
        if entries_observed is False:
            self._record_empty_fetch(
                site_id,
                now,
                etag=etag,
                last_modified=last_modified,
                last_entry_published_at=last_entry_published_at,
            )
            return
        self.upsert_feed_state(
            site_id,
            etag=etag,
            last_modified=last_modified,
            last_fetched_at=now,
            last_success_at=now,
            consecutive_failures=0,
            last_entry_published_at=last_entry_published_at,
            consecutive_empty_passes=0 if entries_observed is True else None,
        )

    def _record_empty_fetch(
        self,
        site_id: str,
        now: int,
        *,
        etag: str | None,
        last_modified: str | None,
        last_entry_published_at: int | None,
    ) -> None:
        """Atomic 'increment consecutive_empty_passes' upsert.

        Separated from `upsert_feed_state` because the COALESCE-preserve
        pattern there cannot express `feeds.consecutive_empty_passes + 1` —
        the SET clause needs to read the existing row value. Everything else
        the success path does (reset failures, stamp timestamps, forward
        cache headers and `last_entry_published_at`) happens in the same
        statement so concurrent readers see no intermediate state.

        `last_new_article_at` is deliberately not touched here, matching
        `upsert_feed_state`'s success branch: that column is owned by
        `record_new_article` (called when an entry actually persists as an
        article), and an empty fetch is by definition "no new article".
        """
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO feeds (
                    site_id, etag, last_modified, last_fetched_at,
                    last_success_at, consecutive_failures,
                    last_entry_published_at, consecutive_empty_passes
                )
                VALUES (?, ?, ?, ?, ?, 0, ?, 1)
                ON CONFLICT(site_id) DO UPDATE SET
                    etag = COALESCE(excluded.etag, feeds.etag),
                    last_modified = COALESCE(excluded.last_modified, feeds.last_modified),
                    last_fetched_at = excluded.last_fetched_at,
                    last_success_at = excluded.last_success_at,
                    consecutive_failures = 0,
                    last_entry_published_at = COALESCE(
                        excluded.last_entry_published_at, feeds.last_entry_published_at
                    ),
                    consecutive_empty_passes = feeds.consecutive_empty_passes + 1
                """,
                (
                    site_id,
                    etag,
                    last_modified,
                    now,
                    now,
                    last_entry_published_at,
                ),
            )

    def record_fetch_failure(self, site_id: str, now: int) -> None:
        """Record one failed fetch attempt for `site_id`.

        Atomic INSERT-or-increment so `consecutive_failures` cannot lose an
        update if a future change widens the writer set (today the ingest
        scheduler is the sole writer; this hardening makes that invariant
        non-load-bearing). `last_success_at` is intentionally untouched so
        the staleness signal reflects only successful pulls.
        """
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO feeds (site_id, last_fetched_at, consecutive_failures)
                VALUES (?, ?, 1)
                ON CONFLICT(site_id) DO UPDATE SET
                    last_fetched_at = excluded.last_fetched_at,
                    consecutive_failures = feeds.consecutive_failures + 1
                """,
                (site_id, now),
            )

    def delete_feed_state(self, site_id: str) -> None:
        """Drop the `feeds` row for `site_id`. Idempotent (no row -> no-op).

        Called from `delete_site` so that a delete-then-readd with the same
        `id` starts fresh — without this, the new site would inherit the
        previous `consecutive_failures` / `last_new_article_at` and could
        immediately render as dead or stale.
        """
        with self._conn:
            self._conn.execute("DELETE FROM feeds WHERE site_id = ?", (site_id,))

    def list_anchors(self) -> list[Anchor]:
        """All `anchors` rows ordered by insertion order (oldest first)."""
        cur = self._conn.execute(
            "SELECT id, text, embedding, embedding_dim, created_at FROM anchors "
            "ORDER BY created_at ASC, id ASC"
        )
        return [
            Anchor(
                id=int(r["id"]),
                text=r["text"],
                embedding=bytes(r["embedding"]),
                embedding_dim=int(r["embedding_dim"]),
                created_at=int(r["created_at"]),
            )
            for r in cur.fetchall()
        ]

    def add_anchor(
        self,
        *,
        text: str,
        embedding: bytes,
        embedding_dim: int,
        created_at: int,
        max_anchors: int = MAX_ANCHORS,
    ) -> Anchor:
        """Insert a new anchor row, returning the materialized record.

        Raises `AnchorExistsError` on UNIQUE collision with an existing `text`,
        and `AnchorLimitExceededError` when the insert would push the row count
        above `max_anchors`. The cap check is enforced atomically inside the
        INSERT (`SELECT ... WHERE (SELECT COUNT(*) FROM anchors) < ?`) so two
        concurrent writers cannot both observe `count == max_anchors - 1` and
        race past the boundary (CON-1001).

        `max_anchors` is keyword-only and defaults to `MAX_ANCHORS`; production
        callers (`domain/anchors.py::create_anchor`) MUST NOT override it.
        Tests may pass a lower value to exercise cap-boundary behavior without
        creating 100 rows. The embedding is stored as opaque bytes; callers
        produce `numpy.asarray(...).tobytes()` of the right dtype/length so the
        dim assertion on load succeeds.
        """
        try:
            with self._conn:
                cur = self._conn.execute(
                    "INSERT INTO anchors (text, embedding, embedding_dim, created_at) "
                    "SELECT ?, ?, ?, ? "
                    "WHERE (SELECT COUNT(*) FROM anchors) < ?",
                    (text, embedding, embedding_dim, created_at, max_anchors),
                )
                if cur.rowcount == 0:
                    raise AnchorLimitExceededError(max_anchors)
                # `lastrowid` is read ONLY after the rowcount guard. SQLite's
                # `last_insert_rowid()` is sticky per-connection — when this
                # `INSERT ... SELECT` produced zero rows, `lastrowid` retains
                # the previous successful insert's id. Reordering these two
                # lines would silently fabricate a stale id on cap-block.
                new_id = int(cur.lastrowid or 0)
        except sqlite3.IntegrityError as exc:
            raise AnchorExistsError(text) from exc
        return Anchor(
            id=new_id,
            text=text,
            embedding=embedding,
            embedding_dim=embedding_dim,
            created_at=created_at,
        )

    def delete_anchor(self, anchor_id: int) -> None:
        """Delete the anchor with `anchor_id`. Raises `AnchorNotFoundError`
        if no row matched — the caller (HTTP DELETE) maps this to 404.
        """
        with self._conn:
            cur = self._conn.execute("DELETE FROM anchors WHERE id = ?", (anchor_id,))
            if cur.rowcount == 0:
                raise AnchorNotFoundError(anchor_id)

    def record_new_article(self, site_id: str, now: int) -> None:
        """Stamp `last_new_article_at = now` for `site_id`.

        Called once per `_Outcome.NEW` from `_process_entry`. The "must not
        regress" semantic is enforced by call ordering (ingest is
        forward-only in time), not by SQL — keeping this a vanilla upsert.
        """
        self.upsert_feed_state(site_id, last_new_article_at=now)

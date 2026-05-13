import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

# Failure kinds recorded by the ingest pipeline at each of the five
# `_Outcome.FAILED`-return sites. Exported so callers (pipeline) and the
# store agree on the value set without relying on string conventions.
FailureKind = Literal["extract", "empty", "embed", "insert", "vector"]

SCHEMA = """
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
);

CREATE TABLE IF NOT EXISTS history (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    article_id TEXT NOT NULL,
    from_status TEXT,
    to_status TEXT NOT NULL,
    actor TEXT NOT NULL,
    at INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS feeds (
    site_id TEXT PRIMARY KEY,
    etag TEXT,
    last_modified TEXT,
    last_fetched_at INTEGER
);

CREATE TABLE IF NOT EXISTS failed_entries (
    canonical_url TEXT PRIMARY KEY,
    last_failed_at INTEGER NOT NULL,
    failure_count INTEGER NOT NULL,
    last_error TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS excluded_urls (
    canonical_url TEXT PRIMARY KEY,
    reason TEXT NOT NULL,
    excluded_at INTEGER NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_created_at ON articles(created_at);
CREATE INDEX IF NOT EXISTS idx_history_article ON history(article_id);
CREATE INDEX IF NOT EXISTS idx_failed_entries_last_failed_at
    ON failed_entries(last_failed_at);
CREATE INDEX IF NOT EXISTS idx_excluded_urls_excluded_at
    ON excluded_urls(excluded_at);
"""


@dataclass(frozen=True)
class Article:
    id: str
    canonical_url: str
    source_id: str | None
    title: str | None
    fetched_at: int | None
    status: str
    summary: str | None
    reason: str | None
    published_at: int | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class FeedState:
    site_id: str
    etag: str | None
    last_modified: str | None
    last_fetched_at: int | None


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


class StaleStateError(Exception):
    """Raised when a guarded UPDATE matched zero rows (concurrent transition)."""


def _row_to_article(row: sqlite3.Row) -> Article:
    return Article(
        id=row["id"],
        canonical_url=row["canonical_url"],
        source_id=row["source_id"],
        title=row["title"],
        fetched_at=row["fetched_at"],
        status=row["status"],
        summary=row["summary"],
        reason=row["reason"],
        published_at=row["published_at"],
        created_at=row["created_at"],
        updated_at=row["updated_at"],
    )


class MetadataStore:
    def __init__(self, path: str | Path) -> None:
        self._path = str(path)
        # check_same_thread=False: a single store instance is shared between the
        # APScheduler ingest thread and FastAPI request handlers. Callers must
        # serialize writes externally; SQLite itself uses a per-connection lock.
        self._conn = sqlite3.connect(self._path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._conn.executescript(SCHEMA)
        # CON-305: schema migrations are not implemented; an older `articles`
        # table that predates `published_at` is fatal. The CLAUDE.md upgrade
        # note tells operators to wipe `data_dir` after a schema change.
        cols = {r["name"] for r in self._conn.execute("PRAGMA table_info(articles)")}
        if "published_at" not in cols:
            raise RuntimeError(
                "articles table is missing the `published_at` column; "
                "wipe LOOSE_FEEDS_DATA_DIR and reingest (see CLAUDE.md)"
            )
        # DEP-401: `ON CONFLICT` upsert (used by `record_failure` and
        # `upsert_feed_state`) requires SQLite 3.24+. Fail fast so a degraded
        # environment errors at startup rather than the first upsert call.
        if sqlite3.sqlite_version_info < (3, 24, 0):
            raise RuntimeError(
                f"SQLite >= 3.24 required for ON CONFLICT upsert; found {sqlite3.sqlite_version}"
            )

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
        reason: str | None = None,
        published_at: int | None = None,
    ) -> None:
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO articles
                    (id, canonical_url, source_id, title, fetched_at,
                     status, summary, reason, published_at,
                     created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id,
                    canonical_url,
                    source_id,
                    title,
                    fetched_at,
                    status,
                    summary,
                    reason,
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

    def transition_status(
        self,
        article_id: str,
        from_status: str,
        to_status: str,
        actor: str,
        *,
        summary: str | None = None,
        reason: str | None = None,
    ) -> None:
        """Atomically update status and append history.

        Raises StaleStateError if the row's current status no longer matches
        from_status (concurrent transition). History is only appended when the
        UPDATE matched a row.
        """
        now = int(time.time())
        sets = ["status = ?", "updated_at = ?"]
        params: list[Any] = [to_status, now]
        if summary is not None:
            sets.append("summary = ?")
            params.append(summary)
        if reason is not None:
            sets.append("reason = ?")
            params.append(reason)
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
            self._conn.execute(
                """
                INSERT INTO history (article_id, from_status, to_status, actor, at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (article_id, from_status, to_status, actor, now),
            )

    def get_history(self, article_id: str) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT from_status, to_status, actor, at FROM history "
            "WHERE article_id = ? ORDER BY id ASC",
            (article_id,),
        )
        return [dict(r) for r in cur.fetchall()]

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
        etag: str | None,
        last_modified: str | None,
        last_fetched_at: int | None,
    ) -> None:
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO feeds (site_id, etag, last_modified, last_fetched_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(site_id) DO UPDATE SET
                    etag = excluded.etag,
                    last_modified = excluded.last_modified,
                    last_fetched_at = excluded.last_fetched_at
                """,
                (site_id, etag, last_modified, last_fetched_at),
            )

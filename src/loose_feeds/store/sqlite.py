import sqlite3
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS articles (
    id TEXT PRIMARY KEY,
    canonical_url TEXT UNIQUE NOT NULL,
    source_id TEXT,
    title TEXT,
    content TEXT,
    fetched_at INTEGER,
    status TEXT NOT NULL,
    summary TEXT,
    reason TEXT,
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

CREATE INDEX IF NOT EXISTS idx_articles_status ON articles(status);
CREATE INDEX IF NOT EXISTS idx_articles_created_at ON articles(created_at);
CREATE INDEX IF NOT EXISTS idx_history_article ON history(article_id);
"""


@dataclass(frozen=True)
class Article:
    id: str
    canonical_url: str
    source_id: str | None
    title: str | None
    content: str | None
    fetched_at: int | None
    status: str
    summary: str | None
    reason: str | None
    created_at: int
    updated_at: int


@dataclass(frozen=True)
class FeedState:
    site_id: str
    etag: str | None
    last_modified: str | None
    last_fetched_at: int | None


class StaleStateError(Exception):
    """Raised when a guarded UPDATE matched zero rows (concurrent transition)."""


def _row_to_article(row: sqlite3.Row) -> Article:
    return Article(
        id=row["id"],
        canonical_url=row["canonical_url"],
        source_id=row["source_id"],
        title=row["title"],
        content=row["content"],
        fetched_at=row["fetched_at"],
        status=row["status"],
        summary=row["summary"],
        reason=row["reason"],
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
        content: str | None = None,
        fetched_at: int | None = None,
        summary: str | None = None,
        reason: str | None = None,
    ) -> None:
        now = int(time.time())
        with self._conn:
            self._conn.execute(
                """
                INSERT INTO articles
                    (id, canonical_url, source_id, title, content, fetched_at,
                     status, summary, reason, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    id,
                    canonical_url,
                    source_id,
                    title,
                    content,
                    fetched_at,
                    status,
                    summary,
                    reason,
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

    def list_orphan_pending(self, limit: int | None = None) -> list[Article]:
        """Articles in `pending` whose body never landed.

        Indicates a previous ingest crashed between metadata insert and
        content write. Schema knowledge stays here so RISK-007 migrations
        do not leave a stale query in `__main__.py`.
        """
        sql = (
            "SELECT * FROM articles "
            "WHERE status = 'pending' AND (content IS NULL OR content = '') "
            "ORDER BY created_at ASC, id ASC"
        )
        params: list[Any] = []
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

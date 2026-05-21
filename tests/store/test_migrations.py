"""Tests for the stack-style schema migration framework."""

from __future__ import annotations

import logging
import sqlite3
from collections.abc import Callable
from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from loose_feeds.store import migrations as migrations_mod
from loose_feeds.store.migrations import (
    BASELINE_VERSION,
    LANCE_DIRNAME,
    LANCE_TABLE,
    SQLITE_FILENAME,
    Migration,
    _validate_registry,
    run_migrations,
)
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore

DIM = 4


def _seed_user_version(
    sqlite_path: Path, *, version: int, build: Callable[[sqlite3.Connection], None]
) -> None:
    """Materialize a synthetic DB at `user_version`, invoking `build` to lay
    down whichever tables the test cares about.

    Tests that previously set `user_version=N` without creating the prior
    tables broke the moment a later migration ALTER'd one of those tables
    (see the v3 test repair after v4 landed). Centralizing the pattern
    forces every test that fast-forwards to a baseline to be explicit about
    which prior schema bits it owes; a future migration that touches
    `articles` / `failed_entries` / etc. won't silently break this file's
    other tests because each `_seed_user_version` call site has to either
    declare the dependency or accept the breakage at edit time.
    """
    pre = sqlite3.connect(str(sqlite_path))
    try:
        build(pre)
        pre.execute(f"PRAGMA user_version = {int(version)}")
        pre.commit()
    finally:
        pre.close()


def _v1_feeds_table(conn: sqlite3.Connection) -> None:
    """The v1 baseline shape of `feeds`. Use as a building block for tests
    fast-forwarding past v1 when a later migration ALTERs the table."""
    conn.execute(
        """
        CREATE TABLE feeds (
            site_id TEXT PRIMARY KEY,
            etag TEXT,
            last_modified TEXT,
            last_fetched_at INTEGER
        )
        """
    )


def _v2_feeds_health_columns(conn: sqlite3.Connection) -> None:
    """The v2 ALTER additions on top of `_v1_feeds_table`."""
    for stmt in (
        "ALTER TABLE feeds ADD COLUMN last_success_at INTEGER",
        "ALTER TABLE feeds ADD COLUMN consecutive_failures INTEGER NOT NULL DEFAULT 0",
        "ALTER TABLE feeds ADD COLUMN last_entry_published_at INTEGER",
        "ALTER TABLE feeds ADD COLUMN last_new_article_at INTEGER",
    ):
        conn.execute(stmt)


# --- registry validator ---


def _mig(v: int) -> Migration:
    return Migration(version=v, description=f"v{v}", apply_sqlite=None, apply_lance=None)


def test_validate_registry_rejects_gap() -> None:
    with pytest.raises(AssertionError):
        _validate_registry([_mig(1), _mig(3)])


def test_validate_registry_rejects_missing_v1() -> None:
    with pytest.raises(AssertionError):
        _validate_registry([_mig(2), _mig(3)])


def test_validate_registry_rejects_empty() -> None:
    with pytest.raises(AssertionError):
        _validate_registry([])


def test_validate_registry_accepts_gapless() -> None:
    _validate_registry([_mig(1), _mig(2), _mig(3)])


# --- baseline behavior ---


def test_fresh_data_dir_reaches_baseline(tmp_path: Path) -> None:
    applied = run_migrations(tmp_path, dim=DIM)
    assert applied == list(range(1, BASELINE_VERSION + 1))
    conn = sqlite3.connect(str(tmp_path / SQLITE_FILENAME))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == BASELINE_VERSION
        rows = conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table' ORDER BY name"
        ).fetchall()
        names = {r[0] for r in rows}
        assert {
            "articles",
            "articles_audit",
            "feeds",
            "failed_entries",
            "excluded_urls",
        } <= names
        # v6 dropped `history`.
        assert "history" not in names
    finally:
        conn.close()
    db = lancedb.connect(str(tmp_path / LANCE_DIRNAME))
    assert LANCE_TABLE in list(db.list_tables().tables)


def test_second_invocation_is_silent(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    run_migrations(tmp_path, dim=DIM)
    caplog.clear()
    with caplog.at_level(logging.DEBUG, logger=migrations_mod.logger.name):
        applied = run_migrations(tmp_path, dim=DIM)
    assert applied == []
    assert caplog.records == []


def test_metadata_store_opens_after_migration(tmp_path: Path) -> None:
    run_migrations(tmp_path, dim=DIM)
    store = MetadataStore(tmp_path / SQLITE_FILENAME)
    try:
        store.insert_article(
            id="a" * 32,
            canonical_url="https://example.test/a",
            status="pending",
        )
        assert store.get_article("a" * 32) is not None
    finally:
        store.close()


def test_either_order_construction(tmp_path: Path) -> None:
    a = tmp_path / "a"
    a.mkdir()
    run_migrations(a, dim=DIM)
    va = LanceVectorStore(a / LANCE_DIRNAME, dim=DIM)
    ma = MetadataStore(a / SQLITE_FILENAME)
    try:
        conn = sqlite3.connect(str(a / SQLITE_FILENAME))
        try:
            assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == BASELINE_VERSION
        finally:
            conn.close()
    finally:
        ma.close()
        va.close()

    b = tmp_path / "b"
    b.mkdir()
    run_migrations(b, dim=DIM)
    mb = MetadataStore(b / SQLITE_FILENAME)
    vb = LanceVectorStore(b / LANCE_DIRNAME, dim=DIM)
    mb.close()
    vb.close()


# --- synthetic v2 migration ---


def _v2(
    apply_sqlite: Callable[[sqlite3.Connection], None] | None = None,
    apply_lance: Callable[[lancedb.DBConnection, int], None] | None = None,
) -> Migration:
    return Migration(
        version=2,
        description="synthetic v2",
        apply_sqlite=apply_sqlite,
        apply_lance=apply_lance,
    )


def test_v2_runs_lance_before_sqlite_commit(
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sqlite_path = tmp_path / SQLITE_FILENAME
    order: list[str] = []

    def apply_lance(_db: lancedb.DBConnection, _dim: int) -> None:
        side = sqlite3.connect(str(sqlite_path))
        try:
            v = int(side.execute("PRAGMA user_version").fetchone()[0])
        finally:
            side.close()
        order.append(f"lance:user_version={v}")

    def apply_sqlite(conn: sqlite3.Connection) -> None:
        order.append("sqlite")
        conn.execute("CREATE TABLE example (id TEXT PRIMARY KEY)")

    v1 = migrations_mod.MIGRATIONS[0]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", [v1, _v2(apply_sqlite, apply_lance)])

    with caplog.at_level(logging.DEBUG, logger=migrations_mod.logger.name):
        applied = run_migrations(tmp_path, dim=DIM)

    assert applied == [1, 2]
    assert order == ["lance:user_version=1", "sqlite"]

    conn = sqlite3.connect(str(sqlite_path))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
        assert (
            conn.execute("SELECT name FROM sqlite_master WHERE name = 'example'").fetchone()
            is not None
        )
    finally:
        conn.close()

    info = [r for r in caplog.records if r.levelno == logging.INFO]
    assert any("synthetic v2" in r.getMessage() for r in info)
    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert len(warnings) == 1


def test_sqlite_failure_rolls_back_version(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    def apply_sqlite(_: sqlite3.Connection) -> None:
        raise RuntimeError("synthetic failure")

    v1 = migrations_mod.MIGRATIONS[0]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", [v1, _v2(apply_sqlite, None)])

    with pytest.raises(RuntimeError, match="migration 2"):
        run_migrations(tmp_path, dim=DIM)

    conn = sqlite3.connect(str(tmp_path / SQLITE_FILENAME))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 1
    finally:
        conn.close()


def test_idempotent_retry_after_partial_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state = {"sqlite_calls": 0}

    def apply_lance(db: lancedb.DBConnection, _dim: int) -> None:
        if "mig_demo" not in list(db.list_tables().tables):
            db.create_table("mig_demo", schema=pa.schema([pa.field("id", pa.string())]))

    def apply_sqlite(conn: sqlite3.Connection) -> None:
        state["sqlite_calls"] += 1
        if state["sqlite_calls"] == 1:
            raise RuntimeError("synthetic transient")
        conn.execute("CREATE TABLE IF NOT EXISTS example (id TEXT PRIMARY KEY)")

    v1 = migrations_mod.MIGRATIONS[0]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", [v1, _v2(apply_sqlite, apply_lance)])

    with pytest.raises(RuntimeError):
        run_migrations(tmp_path, dim=DIM)

    db = lancedb.connect(str(tmp_path / LANCE_DIRNAME))
    assert "mig_demo" in list(db.list_tables().tables)

    applied = run_migrations(tmp_path, dim=DIM)
    assert applied == [2]
    conn = sqlite3.connect(str(tmp_path / SQLITE_FILENAME))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
    finally:
        conn.close()


def test_v2_extends_feeds_with_health_columns(tmp_path: Path) -> None:
    """A DB at v1 picks up the four health columns via ALTER, with defaults."""
    sqlite_path = tmp_path / SQLITE_FILENAME

    def build(conn: sqlite3.Connection) -> None:
        _v1_feeds_table(conn)
        conn.execute("INSERT INTO feeds (site_id, last_fetched_at) VALUES (?, ?)", ("s1", 1))

    _seed_user_version(sqlite_path, version=1, build=build)

    applied = run_migrations(tmp_path, dim=DIM)
    assert 2 in applied

    conn = sqlite3.connect(str(sqlite_path))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == BASELINE_VERSION
        info = {row[1]: row for row in conn.execute("PRAGMA table_info(feeds)").fetchall()}
        for col in (
            "last_success_at",
            "consecutive_failures",
            "last_entry_published_at",
            "last_new_article_at",
        ):
            assert col in info, f"missing column {col}"
        # consecutive_failures defaults to 0 for the pre-existing row.
        row = conn.execute(
            "SELECT consecutive_failures, last_success_at FROM feeds WHERE site_id = 's1'"
        ).fetchone()
        assert row == (0, None)
    finally:
        conn.close()


def test_v2_apply_sqlite_is_idempotent(tmp_path: Path) -> None:
    """Re-running `_apply_v2_sqlite` against an already-migrated DB is a no-op."""
    run_migrations(tmp_path, dim=DIM)
    conn = sqlite3.connect(str(tmp_path / SQLITE_FILENAME))
    try:
        # Direct re-apply (simulating a cross-process retry where the runner
        # recheck somehow misses) must not raise duplicate-column errors.
        migrations_mod._apply_v2_sqlite(conn)
        info_cols = {row[1] for row in conn.execute("PRAGMA table_info(feeds)").fetchall()}
        assert {
            "last_success_at",
            "consecutive_failures",
            "last_entry_published_at",
            "last_new_article_at",
        } <= info_cols
    finally:
        conn.close()


def test_v3_creates_anchors_table(tmp_path: Path) -> None:
    """A DB at v2 picks up the `anchors` table with the expected columns and unique text.

    Materializes the v1+v2 `feeds` schema because v4 ALTERs that table; a
    fast-forward to `user_version=2` that omits the table would break the
    moment any chained migration touches it. Use the shared
    `_v1_feeds_table` / `_v2_feeds_health_columns` helpers so future
    migration tests stay consistent.
    """
    sqlite_path = tmp_path / SQLITE_FILENAME

    def build(conn: sqlite3.Connection) -> None:
        _v1_feeds_table(conn)
        _v2_feeds_health_columns(conn)

    _seed_user_version(sqlite_path, version=2, build=build)

    applied = run_migrations(tmp_path, dim=DIM)
    assert 3 in applied

    conn = sqlite3.connect(str(sqlite_path))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == BASELINE_VERSION
        cols = {row[1] for row in conn.execute("PRAGMA table_info(anchors)").fetchall()}
        assert {"id", "text", "embedding", "embedding_dim", "created_at"} <= cols
        conn.execute(
            "INSERT INTO anchors (text, embedding, embedding_dim, created_at) VALUES (?, ?, ?, ?)",
            ("topic-a", b"\x00" * 16, DIM, 1),
        )
        conn.commit()
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO anchors (text, embedding, embedding_dim, created_at) "
                "VALUES (?, ?, ?, ?)",
                ("topic-a", b"\x01" * 16, DIM, 2),
            )
    finally:
        conn.close()


def test_concurrent_runner_recheck_skips_applied(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A peer wins the race between our initial `user_version` read and our
    `BEGIN IMMEDIATE`. The in-txn recheck must skip rather than re-run the
    migration with a stale `pending` list.

    We simulate the race by having `apply_lance` (which runs BEFORE the
    runner's `BEGIN IMMEDIATE`) open a side connection and bump
    `user_version` to v2 — i.e., the peer "committed" while we were still
    in our apply_lance step. When the runner then enters its own txn and
    rechecks, it should observe the bumped version and ROLLBACK / continue.
    """
    sqlite_path = tmp_path / SQLITE_FILENAME

    apply_sqlite_calls: list[int] = []

    def apply_lance_pre_bumps(_db: lancedb.DBConnection, _dim: int) -> None:
        side = sqlite3.connect(str(sqlite_path))
        try:
            side.execute("PRAGMA user_version = 2")
            side.commit()
        finally:
            side.close()

    def apply_sqlite(_: sqlite3.Connection) -> None:
        apply_sqlite_calls.append(1)

    v1 = migrations_mod.MIGRATIONS[0]
    # Bring the DB to v1 by patching MIGRATIONS=[v1] for the first run.
    # The real baseline includes v2 and v3, which would otherwise leave the
    # DB at user_version=3 and starve the under-test second run.
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", [v1])
    run_migrations(tmp_path, dim=DIM)
    # Now extend the registry with the synthetic v2 so the second run sees
    # pending=[v2_synth] and exercises the in-txn recheck.
    monkeypatch.setattr(
        migrations_mod, "MIGRATIONS", [v1, _v2(apply_sqlite, apply_lance_pre_bumps)]
    )

    applied = run_migrations(tmp_path, dim=DIM)
    # The initial read saw user_version=1, so pending=[v2] and we entered
    # the loop. apply_lance ran and pre-bumped to 2. Inside BEGIN IMMEDIATE
    # the recheck saw 2 >= 2 and rolled back without calling apply_sqlite.
    assert applied == []
    assert apply_sqlite_calls == []
    # And user_version is still 2 — the recheck did not write.
    conn = sqlite3.connect(str(sqlite_path))
    try:
        assert int(conn.execute("PRAGMA user_version").fetchone()[0]) == 2
    finally:
        conn.close()

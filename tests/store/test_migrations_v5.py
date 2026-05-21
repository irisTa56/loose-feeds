"""Tests for the v5 schema split (`plan/feature-feedback-signal-split-1.md`).

Migration setup follows the realistic path mandated by TASK-1340: apply
migrations 1..4 against a fresh `data_dir` by monkeypatching the registry to
exclude v5, seed synthetic v4-era rows (one per Rule A/B/C/D shape from
REQ-1309), then apply v5 by restoring the full registry and re-running.
Direct `PRAGMA user_version=4` + manual DDL is rejected because it duplicates
the v1..v4 schema and would silently break if those migrations grow corrective
follow-ups.
"""

from __future__ import annotations

import logging
import sqlite3
import time
from pathlib import Path

import pytest

from loose_feeds.store import migrations as migrations_mod
from loose_feeds.store.migrations import (
    SQLITE_FILENAME,
    run_migrations,
)

DIM = 4


def _migrate_to_v4(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Apply migrations 1..4 only by monkeypatching MIGRATIONS to drop v5."""
    full = list(migrations_mod.MIGRATIONS)
    pre_v5 = [m for m in full if m.version < 5]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", pre_v5)
    run_migrations(tmp_path, dim=DIM)
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", full)
    return tmp_path / SQLITE_FILENAME


def _migrate_through_v5_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Apply migrations 1..5 only, stopping short of v6 (which drops `history`).

    Tests that exercise v5's `history`-reading internals re-invoked directly
    cannot tolerate v6 having dropped the table. Stopping at v5 keeps those
    tests focused on v5 semantics.
    """
    full = list(migrations_mod.MIGRATIONS)
    through_v5 = [m for m in full if m.version <= 5]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", through_v5)
    run_migrations(tmp_path, dim=DIM)
    return tmp_path / SQLITE_FILENAME


def _insert_article(
    conn: sqlite3.Connection,
    *,
    aid: str,
    canonical_url: str,
    status: str,
    reason: str | None,
) -> None:
    """Insert a row using the v4 `articles` shape (column `reason`, not
    `reject_reason` / `recommend_category`)."""
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO articles
            (id, canonical_url, source_id, title, fetched_at,
             status, summary, reason, published_at, created_at, updated_at)
        VALUES (?, ?, NULL, NULL, NULL, ?, NULL, ?, NULL, ?, ?)
        """,
        (aid, canonical_url, status, reason, now, now),
    )


def _insert_history(
    conn: sqlite3.Connection,
    *,
    article_id: str,
    actor: str,
    to_status: str,
) -> None:
    now = int(time.time())
    conn.execute(
        """
        INSERT INTO history (article_id, from_status, to_status, actor, at)
        VALUES (?, NULL, ?, ?, ?)
        """,
        (article_id, to_status, actor, now),
    )


def test_v5_back_fill_classifies_each_rule_shape(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """One row per REQ-1309 Rule A / B / C / D shape. Asserts the post-v5
    column values match the requirement table and the unmatched (Rule D) row
    triggers exactly one WARNING log."""
    sqlite_path = _migrate_to_v4(tmp_path, monkeypatch)

    pre = sqlite3.connect(str(sqlite_path))
    try:
        # Rule A — recommend-category prefix in `reason`. Should move to
        # `recommend_category` and NULL the reject_reason.
        _insert_article(
            pre,
            aid="a" * 32,
            canonical_url="https://t/a",
            status="recommended",
            reason="A-urgent:safety",
        )
        # Rule B — recommender reject reason. Should stay in `reject_reason`.
        _insert_article(
            pre,
            aid="b" * 32,
            canonical_url="https://t/b",
            status="rejected",
            reason="learn-triage:off-domain",
        )
        # Rule C — user-rejected with an inherited recommend-category. Needs
        # a matching `history` row.
        #
        # Seeding the row with an `A-urgent:` prefix is load-bearing: it
        # overlaps Rule A's prefix list. The post-migration assertions below
        # (`reject_reason == 'user:not_interested'`, not `NULL`) PROVE that
        # Rule A's `NOT EXISTS (history user-reject)` guard fired — without
        # it, Rule A would steal this row first and set `reject_reason=NULL`,
        # losing the user-reject signal. A regression that drops the guard
        # turns this test red.
        _insert_article(
            pre,
            aid="c" * 32,
            canonical_url="https://t/c",
            status="rejected",
            reason="A-urgent:safety",
        )
        _insert_history(pre, article_id="c" * 32, actor="user", to_status="rejected")
        # Rule D — unmatched value. Stays put; emits one WARNING.
        _insert_article(
            pre,
            aid="d" * 32,
            canonical_url="https://t/d",
            status="rejected",
            reason="some-novel-prefix:weird",
        )
        pre.commit()
    finally:
        pre.close()

    with caplog.at_level(logging.WARNING, logger=migrations_mod.logger.name):
        applied = run_migrations(tmp_path, dim=DIM)
    assert 5 in applied

    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.row_factory = sqlite3.Row
        rows = {
            r["id"]: r
            for r in conn.execute(
                "SELECT id, recommend_category, reject_reason, reject_note FROM articles"
            ).fetchall()
        }
    finally:
        conn.close()

    # Rule A
    a = rows["a" * 32]
    assert a["recommend_category"] == "A-urgent:safety"
    assert a["reject_reason"] is None
    assert a["reject_note"] is None
    # Rule B
    b = rows["b" * 32]
    assert b["recommend_category"] is None
    assert b["reject_reason"] == "learn-triage:off-domain"
    # Rule C
    c = rows["c" * 32]
    assert c["recommend_category"] == "A-urgent:safety"
    assert c["reject_reason"] == "user:not_interested"
    # Rule D
    d = rows["d" * 32]
    assert d["recommend_category"] is None
    assert d["reject_reason"] == "some-novel-prefix:weird"

    unmatched_warnings = [
        rec for rec in caplog.records if "v5 migration: unmatched" in rec.getMessage()
    ]
    assert len(unmatched_warnings) == 1
    assert "some-novel-prefix:weird" in unmatched_warnings[0].getMessage()


def test_v5_is_idempotent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A direct re-invocation of `_apply_v5_sqlite` writes zero rows and logs no
    warnings. Scoped to v5 only because v6 drops the `history` table that
    `_apply_v5_sqlite` reads via its rule subqueries.
    """
    # Apply v1..v5 (stop before v6 so `history` is still present for the
    # direct `_apply_v5_sqlite` re-invocation below).
    sqlite_path = _migrate_to_v4(tmp_path, monkeypatch)
    pre = sqlite3.connect(str(sqlite_path))
    try:
        _insert_article(
            pre,
            aid="a" * 32,
            canonical_url="https://t/a",
            status="recommended",
            reason="A-urgent:safety",
        )
        _insert_article(
            pre,
            aid="c" * 32,
            canonical_url="https://t/c",
            status="rejected",
            reason="B-high-regular:tooling",
        )
        _insert_history(pre, article_id="c" * 32, actor="user", to_status="rejected")
        pre.commit()
    finally:
        pre.close()

    through_v5 = [m for m in migrations_mod.MIGRATIONS if m.version <= 5]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", through_v5)
    run_migrations(tmp_path, dim=DIM)
    assert run_migrations(tmp_path, dim=DIM) == []

    # Direct re-invocation: zero row changes AND every column value identical
    # before/after. `total_changes` alone would not catch a regression that
    # rewrites a row to the same value (SQLite counts that as a row change
    # for `total_changes`, so the existing assertion already catches it; the
    # column snapshot is stronger because it would catch a regression that
    # mutates the value to a different-but-equivalent-looking string).
    conn = sqlite3.connect(str(sqlite_path))
    try:
        conn.row_factory = sqlite3.Row
        before_snapshot = {
            r["id"]: (r["recommend_category"], r["reject_reason"], r["reject_note"])
            for r in conn.execute(
                "SELECT id, recommend_category, reject_reason, reject_note FROM articles"
            )
        }
        before_changes = conn.total_changes
        caplog.clear()
        with caplog.at_level(logging.WARNING, logger=migrations_mod.logger.name):
            migrations_mod._apply_v5_sqlite(conn)
        delta = conn.total_changes - before_changes
        after_snapshot = {
            r["id"]: (r["recommend_category"], r["reject_reason"], r["reject_note"])
            for r in conn.execute(
                "SELECT id, recommend_category, reject_reason, reject_note FROM articles"
            )
        }
    finally:
        conn.close()
    assert delta == 0
    assert after_snapshot == before_snapshot
    assert [r for r in caplog.records if "v5 migration: unmatched" in r.getMessage()] == []

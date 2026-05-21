"""Tests for the trigger-driven `articles_audit` write log.

Covers Phase 4 of `plan/refactor-articles-write-audit-1.md`: install
contract, trigger fan-out across INSERT / UPDATE / DELETE, v6 baseline
idempotency, schema-change re-derivation, and the REQ-1506 forensic
recipe across the five state-machine edges plus the non-`transition`
fallback.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.delete import delete_pending_article
from loose_feeds.domain.state_machine import transition
from loose_feeds.store import migrations as migrations_mod
from loose_feeds.store.audit import (
    articles_column_list,
    install_articles_audit_triggers,
)
from loose_feeds.store.migrations import (
    LANCE_DIRNAME,
    SQLITE_FILENAME,
    run_migrations,
)
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    s = MetadataStore(tmp_path / SQLITE_FILENAME)
    try:
        yield s
    finally:
        s.close()


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / SQLITE_FILENAME)
    vector = LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    c = Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http_client,
    )
    try:
        yield c
    finally:
        import asyncio

        asyncio.run(http_client.aclose())
        meta.close()
        vector.close()


def _trigger_names(conn: sqlite3.Connection) -> set[str]:
    rows = conn.execute(
        "SELECT name FROM sqlite_master WHERE type='trigger' AND name LIKE 'articles_audit_%'"
    ).fetchall()
    return {r[0] for r in rows}


def _audit_rows(conn: sqlite3.Connection, article_id: str) -> list[sqlite3.Row]:
    conn.row_factory = sqlite3.Row
    return conn.execute(
        "SELECT * FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (article_id,),
    ).fetchall()


def _classify_audit_row(old_row: dict[str, Any] | None, new_row: dict[str, Any] | None) -> str:
    """REQ-1506 recipe encoded for tests."""
    if old_row is None or new_row is None:
        return "non_transition"
    o = old_row.get("status")
    n = new_row.get("status")
    if o == "pending" and n == "recommended" and new_row.get("recommend_category") is not None:
        return "recommender_recommended"
    if o == "pending" and n == "rejected" and new_row.get("reject_reason") is not None:
        return "recommender_rejected"
    if o == "recommended" and n == "interested":
        return "user_interested"
    if o == "recommended" and n == "rejected":
        return "user_rejected"
    if (
        o == "rejected"
        and n == "pending"
        and new_row.get("reject_reason") is None
        and new_row.get("reject_note") is None
    ):
        return "user_revive"
    return "non_transition"


# TASK-1530
def test_install_articles_audit_triggers_creates_three_triggers(store: MetadataStore) -> None:
    assert _trigger_names(store.conn) == {
        "articles_audit_insert",
        "articles_audit_update",
        "articles_audit_delete",
    }


# TASK-1531
def test_install_is_noop_on_missing_articles_table(tmp_path: Path) -> None:
    conn = sqlite3.connect(str(tmp_path / "empty.db"))
    try:
        install_articles_audit_triggers(conn)
        assert _trigger_names(conn) == set()
    finally:
        conn.close()


# TASK-1532
def test_insert_into_articles_produces_audit_row(store: MetadataStore) -> None:
    aid = "a" * 32
    store.insert_article(id=aid, canonical_url="https://x.test/a", status="pending")
    rows = _audit_rows(store.conn, aid)
    assert len(rows) == 1
    assert rows[0]["op"] == "INSERT"
    assert rows[0]["old_row"] is None
    new_row = json.loads(rows[0]["new_row"])
    assert isinstance(new_row, dict)
    columns = set(articles_column_list(store.conn))
    assert set(new_row.keys()) == columns
    assert new_row["status"] == "pending"
    assert new_row["canonical_url"] == "https://x.test/a"


# TASK-1533
def test_update_through_transition_produces_audit_row_no_history(
    components: Components,
) -> None:
    store = components.meta
    aid = "b" * 32
    store.insert_article(id=aid, canonical_url="https://x.test/b", status="pending")
    transition(
        components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    rows = _audit_rows(store.conn, aid)
    # 1 INSERT + 1 UPDATE
    assert [r["op"] for r in rows] == ["INSERT", "UPDATE"]
    update = rows[1]
    old_row = json.loads(update["old_row"])
    new_row = json.loads(update["new_row"])
    assert old_row["status"] == "pending"
    assert old_row["reject_reason"] is None
    assert new_row["status"] == "rejected"
    assert new_row["reject_reason"] == "learn-triage:off-domain"

    # `history` table is gone post-v6.
    present = store.conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history'"
    ).fetchone()
    assert present is None


# TASK-1534
def test_recipe_classifies_all_five_state_machine_edges(components: Components) -> None:
    store = components.meta

    def setup(aid: str, status: str, **kwargs: Any) -> None:
        store.insert_article(id=aid, canonical_url=f"https://t/{aid}", status=status, **kwargs)

    def last_update(aid: str) -> tuple[dict[str, Any], dict[str, Any]]:
        rows = [r for r in _audit_rows(store.conn, aid) if r["op"] == "UPDATE"]
        last = rows[-1]
        return json.loads(last["old_row"]), json.loads(last["new_row"])

    # pending -> recommended (recommender)
    a1 = "1" * 32
    setup(a1, "pending")
    transition(components, a1, "recommended", "recommender", recommend_category="A-urgent:safety")
    o, n = last_update(a1)
    assert _classify_audit_row(o, n) == "recommender_recommended"

    # pending -> rejected (recommender)
    a2 = "2" * 32
    setup(a2, "pending")
    transition(components, a2, "rejected", "recommender", reject_reason="learn-triage:off-domain")
    o, n = last_update(a2)
    assert _classify_audit_row(o, n) == "recommender_rejected"

    # recommended -> interested (user)
    a3 = "3" * 32
    setup(a3, "recommended")
    transition(components, a3, "interested", "user")
    o, n = last_update(a3)
    assert _classify_audit_row(o, n) == "user_interested"

    # recommended -> rejected (user)
    a4 = "4" * 32
    setup(a4, "recommended")
    transition(components, a4, "rejected", "user", reject_reason="user:not_interested")
    o, n = last_update(a4)
    assert _classify_audit_row(o, n) == "user_rejected"

    # rejected -> pending (user revive)
    a5 = "5" * 32
    setup(a5, "rejected")
    # ensure the reject signals are populated so revive's clearing is meaningful.
    store.conn.execute(
        "UPDATE articles SET reject_reason = ?, reject_note = ? WHERE id = ?",
        ("user:not_interested", "n", a5),
    )
    store.conn.commit()
    transition(components, a5, "pending", "user")
    o, n = last_update(a5)
    assert _classify_audit_row(o, n) == "user_revive"


# TASK-1535
def test_ad_hoc_update_classified_as_non_transition(components: Components) -> None:
    store = components.meta
    aid = "c" * 32
    store.insert_article(id=aid, canonical_url="https://x.test/c", status="pending")
    transition(components, aid, "rejected", "recommender", reject_reason="learn-triage:off-domain")
    # Ad-hoc operator UPDATE: clear reject_reason directly, no state flip.
    store.conn.execute("UPDATE articles SET reject_reason = NULL WHERE id = ?", (aid,))
    store.conn.commit()

    rows = [r for r in _audit_rows(store.conn, aid) if r["op"] == "UPDATE"]
    last = rows[-1]
    old_row = json.loads(last["old_row"])
    new_row = json.loads(last["new_row"])
    assert old_row["status"] == "rejected"
    assert new_row["status"] == "rejected"
    assert _classify_audit_row(old_row, new_row) == "non_transition"


# TASK-1536
def test_delete_article_produces_audit_row(components: Components) -> None:
    store = components.meta
    aid = "d" * 32
    canon = "https://x.test/d"
    store.insert_article(id=aid, canonical_url=canon, status="pending")
    delete_pending_article(components, aid)

    rows = _audit_rows(store.conn, aid)
    ops = [r["op"] for r in rows]
    assert ops == ["INSERT", "DELETE"]
    delete = rows[-1]
    assert delete["new_row"] is None
    old_row = json.loads(delete["old_row"])
    assert old_row["id"] == aid
    assert old_row["canonical_url"] == canon


# TASK-1537
def test_v6_baseline_idempotency(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Direct re-entry of `_apply_v6_sqlite` MUST NOT double-baseline."""
    sqlite_path = tmp_path / SQLITE_FILENAME

    # Bring DB to v5 (stop short of v6) by trimming MIGRATIONS.
    v1_to_v5 = migrations_mod.MIGRATIONS[:5]
    monkeypatch.setattr(migrations_mod, "MIGRATIONS", v1_to_v5)
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    # Restore full registry for any code that imports it elsewhere.
    monkeypatch.undo()

    # Seed two rows via direct SQL (no audit triggers yet).
    conn = sqlite3.connect(str(sqlite_path))
    conn.row_factory = sqlite3.Row
    try:
        now = 1700000000
        for i, aid in enumerate(("p" * 32, "q" * 32)):
            conn.execute(
                """
                INSERT INTO articles
                    (id, canonical_url, source_id, title, fetched_at,
                     status, summary, published_at, created_at, updated_at)
                VALUES (?, ?, NULL, NULL, ?, 'pending', NULL, NULL, ?, ?)
                """,
                (aid, f"https://x.test/{i}", now, now, now),
            )
        conn.commit()
        # `history` exists at v5.
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history'"
            ).fetchone()
            is not None
        )

        # First direct call.
        migrations_mod._apply_v6_sqlite(conn)
        conn.commit()
        rows = conn.execute(
            "SELECT article_id, op, at, old_row, new_row FROM articles_audit ORDER BY id ASC"
        ).fetchall()
        assert [(r["article_id"], r["op"]) for r in rows] == [
            ("p" * 32, "INSERT"),
            ("q" * 32, "INSERT"),
        ]
        # REQ-1504 load-bearing shape: baseline rows carry op='INSERT',
        # old_row IS NULL, new_row is a populated JSON snapshot, and at
        # is the row's pre-existing created_at (not the migration's
        # wall-clock moment).
        for r in rows:
            assert r["old_row"] is None
            new_row = json.loads(r["new_row"])
            assert new_row["status"] == "pending"
            assert r["at"] == now
        assert (
            conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='history'"
            ).fetchone()
            is None
        )

        # Second direct call must be a no-op.
        migrations_mod._apply_v6_sqlite(conn)
        conn.commit()
        count = conn.execute("SELECT COUNT(*) AS n FROM articles_audit").fetchone()["n"]
        assert count == 2
    finally:
        conn.close()


# TASK-1538
def test_install_is_idempotent(store: MetadataStore) -> None:
    for _ in range(3):
        install_articles_audit_triggers(store.conn)
    assert _trigger_names(store.conn) == {
        "articles_audit_insert",
        "articles_audit_update",
        "articles_audit_delete",
    }


# TASK-1539
def test_install_after_schema_change_picks_up_new_column(store: MetadataStore) -> None:
    store.conn.execute("ALTER TABLE articles ADD COLUMN test_col TEXT")
    install_articles_audit_triggers(store.conn)

    aid = "e" * 32
    store.insert_article(id=aid, canonical_url="https://x.test/e", status="pending")
    rows = _audit_rows(store.conn, aid)
    assert len(rows) == 1
    new_row = json.loads(rows[0]["new_row"])
    assert "test_col" in new_row


def test_audit_rows_roll_back_with_failing_transaction(store: MetadataStore) -> None:
    """A rolled-back write must NOT leave an audit row behind.

    The audit triggers fire inside the same SQLite transaction as the
    triggering write, so a ROLLBACK that discards the write also
    discards the audit row. Pinning this property prevents a future
    "decouple audit to a separate connection / autocommit" refactor
    from silently introducing audit rows for writes that never landed.
    """
    aid = "f" * 32
    # Open an explicit transaction, INSERT, then ROLLBACK.
    store.conn.execute("BEGIN")
    store.conn.execute(
        """
        INSERT INTO articles
            (id, canonical_url, source_id, title, fetched_at,
             status, summary, published_at, created_at, updated_at)
        VALUES (?, ?, NULL, NULL, NULL, 'pending', NULL, NULL, 1, 1)
        """,
        (aid, "https://x.test/f"),
    )
    # The INSERT trigger fires immediately, but the audit row is
    # part of the same uncommitted transaction.
    pre = store.conn.execute(
        "SELECT COUNT(*) AS n FROM articles_audit WHERE article_id = ?", (aid,)
    ).fetchone()["n"]
    assert pre == 1
    store.conn.execute("ROLLBACK")

    # After rollback both the article row and its audit row are gone.
    assert store.get_article(aid) is None
    assert _audit_rows(store.conn, aid) == []


def test_invalid_column_name_raises(store: MetadataStore) -> None:
    """A column name that is not a plain identifier must raise rather
    than produce malformed trigger DDL or a JSON key whose label
    diverges from the source column. This catches the silent-corruption
    failure mode for future migrations adding awkwardly-named columns.
    """
    from loose_feeds.store.audit import InvalidColumnNameError

    store.conn.execute('ALTER TABLE articles ADD COLUMN "weird-col" TEXT')
    with pytest.raises(InvalidColumnNameError, match="weird-col"):
        install_articles_audit_triggers(store.conn)

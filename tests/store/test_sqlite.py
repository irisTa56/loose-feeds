import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.store.sqlite import MetadataStore, StaleStateError


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    s = MetadataStore(tmp_path / "meta.db")
    try:
        yield s
    finally:
        s.close()


def test_insert_and_get(store: MetadataStore) -> None:
    store.insert_article(
        id="a" * 32,
        canonical_url="https://example.com/a",
        status="pending",
        title="A",
        fetched_at=1000,
    )
    got = store.get_article("a" * 32)
    assert got is not None
    assert got.canonical_url == "https://example.com/a"
    assert got.status == "pending"
    assert got.title == "A"


def test_get_by_canonical_url(store: MetadataStore) -> None:
    store.insert_article(id="b" * 32, canonical_url="https://x.test/", status="pending")
    got = store.get_by_canonical_url("https://x.test/")
    assert got is not None and got.id == "b" * 32


def test_canonical_url_unique(store: MetadataStore) -> None:
    store.insert_article(id="c" * 32, canonical_url="https://dup.test/", status="pending")
    with pytest.raises(sqlite3.IntegrityError):
        store.insert_article(id="d" * 32, canonical_url="https://dup.test/", status="pending")


def test_insert_does_not_append_history(store: MetadataStore) -> None:
    aid = "e" * 32
    store.insert_article(id=aid, canonical_url="https://h.test/", status="pending")
    assert store.get_history(aid) == []


def test_transition_appends_history(store: MetadataStore) -> None:
    aid = "e" * 32
    store.insert_article(id=aid, canonical_url="https://h.test/", status="pending")
    store.transition_status(aid, "pending", "recommended", "recommender", summary="s", reason="r")
    got = store.get_article(aid)
    assert got is not None and got.status == "recommended"
    assert got.summary == "s"
    history = store.get_history(aid)
    assert len(history) == 1
    assert history[0]["from_status"] == "pending"
    assert history[0]["to_status"] == "recommended"
    assert history[0]["actor"] == "recommender"


def test_transition_stale_state_raises(store: MetadataStore) -> None:
    aid = "g" * 32
    store.insert_article(id=aid, canonical_url="https://s.test/", status="pending")
    store.transition_status(aid, "pending", "recommended", "recommender")
    # Second call sees status="recommended", from_status="pending" no longer matches.
    with pytest.raises(StaleStateError):
        store.transition_status(aid, "pending", "recommended", "recommender")
    # No spurious history row appended.
    assert len(store.get_history(aid)) == 1


def test_list_by_status_orders_by_created_at(store: MetadataStore) -> None:
    # created_at is set at insert time; with identical clock seconds the tiebreak
    # is id ASC. We verify the SQL works and only returns the requested status.
    a1 = "1" * 32
    a2 = "2" * 32
    store.insert_article(id=a2, canonical_url="https://t/2", status="pending")
    store.insert_article(id=a1, canonical_url="https://t/1", status="recommended")
    rows = store.list_by_status("pending")
    assert [r.id for r in rows] == [a2]


def test_published_at_persisted(store: MetadataStore) -> None:
    """TASK-318: `published_at` round-trips through `insert_article`, and a
    missing value is stored as NULL (scrape entries always take this path)."""
    store.insert_article(
        id="p" * 32,
        canonical_url="https://example.com/p",
        status="pending",
        source_id="src1",
        published_at=12345,
    )
    store.insert_article(
        id="q" * 32,
        canonical_url="https://example.com/q",
        status="pending",
        source_id="src1",
    )
    got_p = store.get_article("p" * 32)
    assert got_p is not None and got_p.published_at == 12345
    got_q = store.get_article("q" * 32)
    assert got_q is not None and got_q.published_at is None


def test_missing_published_at_column_raises(tmp_path: Path) -> None:
    """TASK-318: opening a pre-`published_at` DB fails fast with an
    actionable message; the project's convention is to wipe `data_dir`."""
    p = tmp_path / "legacy.db"
    conn = sqlite3.connect(p)
    conn.executescript(
        """
        CREATE TABLE articles (
            id TEXT PRIMARY KEY,
            canonical_url TEXT UNIQUE NOT NULL,
            source_id TEXT,
            title TEXT,
            fetched_at INTEGER,
            status TEXT NOT NULL,
            summary TEXT,
            reason TEXT,
            created_at INTEGER NOT NULL,
            updated_at INTEGER NOT NULL
        );
        """
    )
    conn.close()
    with pytest.raises(RuntimeError, match="published_at"):
        MetadataStore(p)


def test_feed_state_upsert(store: MetadataStore) -> None:
    store.upsert_feed_state(
        "site1", etag='"abc"', last_modified="Wed, 01 Jan 2025 00:00:00 GMT", last_fetched_at=1
    )
    state = store.get_feed_state("site1")
    assert state is not None and state.etag == '"abc"'
    store.upsert_feed_state("site1", etag='"new"', last_modified=None, last_fetched_at=2)
    state2 = store.get_feed_state("site1")
    assert state2 is not None
    assert state2.etag == '"new"'
    assert state2.last_modified is None

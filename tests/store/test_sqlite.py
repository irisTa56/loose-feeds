import sqlite3
from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import (
    AnchorExistsError,
    AnchorLimitExceededError,
    AnchorNotFoundError,
    MetadataStore,
    StaleStateError,
)
from tests.conftest import FakeEmbedder


@pytest.fixture
def store(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    s = MetadataStore(tmp_path / "loose-feeds.db")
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


def _audit_count(store: MetadataStore, article_id: str) -> int:
    cur = store.conn.execute(
        "SELECT COUNT(*) AS n FROM articles_audit WHERE article_id = ?",
        (article_id,),
    )
    row = cur.fetchone()
    return int(row["n"]) if row else 0


def test_insert_produces_audit_insert_row(store: MetadataStore) -> None:
    aid = "e" * 32
    store.insert_article(id=aid, canonical_url="https://h.test/", status="pending")
    assert _audit_count(store, aid) == 1


def test_transition_produces_audit_update_row(store: MetadataStore) -> None:
    aid = "e" * 32
    store.insert_article(id=aid, canonical_url="https://h.test/", status="pending")
    store.transition_status(
        aid,
        "pending",
        "recommended",
        summary="s",
        recommend_category="A-urgent:safety",
    )
    got = store.get_article(aid)
    assert got is not None and got.status == "recommended"
    assert got.summary == "s"
    # INSERT + UPDATE
    assert _audit_count(store, aid) == 2


def test_transition_stale_state_raises(store: MetadataStore) -> None:
    aid = "g" * 32
    store.insert_article(id=aid, canonical_url="https://s.test/", status="pending")
    store.transition_status(aid, "pending", "recommended")
    # Second call sees status="recommended", from_status="pending" no longer matches.
    with pytest.raises(StaleStateError):
        store.transition_status(aid, "pending", "recommended")
    # No spurious UPDATE audit row appended after the StaleStateError.
    assert _audit_count(store, aid) == 2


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


def test_record_and_get_failure_round_trip(store: MetadataStore) -> None:
    """TASK-406 (a): `record_failure` upserts; subsequent calls increment
    `failure_count` and refresh `last_error` / `last_failed_at`."""
    url = "https://example.com/broken"
    assert store.get_failure(url) is None
    store.record_failure(url, "extract")
    got = store.get_failure(url)
    assert got is not None
    last_failed_at_1, count_1, kind_1 = got
    assert count_1 == 1
    assert kind_1 == "extract"

    store.record_failure(url, "embed")
    got2 = store.get_failure(url)
    assert got2 is not None
    last_failed_at_2, count_2, kind_2 = got2
    assert count_2 == 2
    assert kind_2 == "embed"
    assert last_failed_at_2 >= last_failed_at_1


def test_clear_failure_removes_row_and_is_idempotent(store: MetadataStore) -> None:
    """TASK-406 (b)."""
    url = "https://example.com/x"
    store.record_failure(url, "extract")
    assert store.get_failure(url) is not None
    store.clear_failure(url)
    assert store.get_failure(url) is None
    # Idempotent: clearing a missing row is a no-op, not an error.
    store.clear_failure(url)
    store.clear_failure("https://example.com/never-seen")


def test_startup_guard_raises_on_old_sqlite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """TASK-406 (d): SQLite < 3.24 has no `ON CONFLICT` upsert, so
    `record_failure` would blow up at runtime. The startup guard pins it."""
    monkeypatch.setattr(sqlite3, "sqlite_version_info", (3, 23, 0))
    monkeypatch.setattr(sqlite3, "sqlite_version", "3.23.0")
    with pytest.raises(RuntimeError, match="3.24"):
        run_migrations(tmp_path, dim=FakeEmbedder.dim)
        MetadataStore(tmp_path / "loose-feeds.db")


def test_record_failure_is_no_op_when_url_is_excluded(store: MetadataStore) -> None:
    """RISK-407 (failure side): the operator-mid-pass-exclude race is closed
    at the SQL level — `record_failure` is a single statement with
    `WHERE NOT EXISTS (SELECT 1 FROM excluded_urls ...)` so an excluded URL
    can never end up in `failed_entries` even if the pipeline reaches its
    record site after the operator excluded the URL."""
    url = "https://example.com/x"
    store.add_exclusion(url, "permanent")
    store.record_failure(url, "extract")
    assert store.get_failure(url) is None
    # The exclusion remains untouched.
    assert store.is_excluded(url) is True

    # The guard is conditional, not absolute: an unrelated URL still records.
    other = "https://example.com/y"
    store.record_failure(other, "embed")
    assert store.get_failure(other) is not None


def test_add_exclusion_and_is_excluded(store: MetadataStore) -> None:
    """TASK-429 (a): add_exclusion + is_excluded round-trip."""
    url = "https://example.com/permanent"
    assert store.is_excluded(url) is False
    store.add_exclusion(url, "site decommissioned")
    assert store.is_excluded(url) is True
    rows = store.list_exclusions()
    assert len(rows) == 1
    assert rows[0].canonical_url == url
    assert rows[0].reason == "site decommissioned"


def test_re_exclude_refreshes_reason(store: MetadataStore) -> None:
    """TASK-429 (b): re-excluding the same URL updates reason/timestamp."""
    url = "https://example.com/x"
    store.add_exclusion(url, "first reason")
    store.add_exclusion(url, "second reason")
    rows = store.list_exclusions()
    assert len(rows) == 1
    assert rows[0].reason == "second reason"


def test_remove_exclusion_idempotent(store: MetadataStore) -> None:
    """TASK-429 (c)."""
    url = "https://example.com/x"
    store.add_exclusion(url, "r")
    store.remove_exclusion(url)
    assert store.is_excluded(url) is False
    store.remove_exclusion(url)
    store.remove_exclusion("https://example.com/never-existed")


def test_list_failures_and_exclusions_ordering(store: MetadataStore) -> None:
    """TASK-429 (d): both listings are newest-first.

    Timestamps are rewritten via SQL after insert to keep the test
    sub-second and independent of `time.time()` granularity.
    """
    store.record_failure("https://example.com/older", "extract")
    store.record_failure("https://example.com/newer", "embed")
    store.conn.execute(
        "UPDATE failed_entries SET last_failed_at = ? WHERE canonical_url = ?",
        (1000, "https://example.com/older"),
    )
    store.conn.execute(
        "UPDATE failed_entries SET last_failed_at = ? WHERE canonical_url = ?",
        (2000, "https://example.com/newer"),
    )
    store.conn.commit()
    failures = store.list_failures()
    assert [f.canonical_url for f in failures] == [
        "https://example.com/newer",
        "https://example.com/older",
    ]

    store.add_exclusion("https://example.com/old-ex", "r1")
    store.add_exclusion("https://example.com/new-ex", "r2")
    store.conn.execute(
        "UPDATE excluded_urls SET excluded_at = ? WHERE canonical_url = ?",
        (1000, "https://example.com/old-ex"),
    )
    store.conn.execute(
        "UPDATE excluded_urls SET excluded_at = ? WHERE canonical_url = ?",
        (2000, "https://example.com/new-ex"),
    )
    store.conn.commit()
    exclusions = store.list_exclusions()
    assert [e.canonical_url for e in exclusions] == [
        "https://example.com/new-ex",
        "https://example.com/old-ex",
    ]


def test_feed_state_upsert(store: MetadataStore) -> None:
    store.upsert_feed_state(
        "site1", etag='"abc"', last_modified="Wed, 01 Jan 2025 00:00:00 GMT", last_fetched_at=1
    )
    state = store.get_feed_state("site1")
    assert state is not None and state.etag == '"abc"'
    # The COALESCE contract introduced with the site-health surface treats a
    # caller-supplied None as "do not update this column". `last_modified`
    # therefore retains its prior value here.
    store.upsert_feed_state("site1", etag='"new"', last_fetched_at=2)
    state2 = store.get_feed_state("site1")
    assert state2 is not None
    assert state2.etag == '"new"'
    assert state2.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state2.last_fetched_at == 2


def test_record_fetch_success_zeros_failures(store: MetadataStore) -> None:
    store.record_fetch_failure("site1", now=100)
    store.record_fetch_failure("site1", now=200)
    s_mid = store.get_feed_state("site1")
    assert s_mid is not None
    assert s_mid.consecutive_failures == 2
    assert s_mid.last_success_at is None

    store.record_fetch_success("site1", now=300, last_entry_published_at=250)
    s_ok = store.get_feed_state("site1")
    assert s_ok is not None
    assert s_ok.consecutive_failures == 0
    assert s_ok.last_success_at == 300
    assert s_ok.last_fetched_at == 300
    assert s_ok.last_entry_published_at == 250


def test_record_fetch_failure_leaves_last_success_at_untouched(
    store: MetadataStore,
) -> None:
    store.record_fetch_success("site1", now=100)
    store.record_fetch_failure("site1", now=200)
    state = store.get_feed_state("site1")
    assert state is not None
    assert state.last_success_at == 100
    assert state.last_fetched_at == 200
    assert state.consecutive_failures == 1


def test_record_new_article_only_touches_last_new_article_at(
    store: MetadataStore,
) -> None:
    store.record_fetch_success("site1", now=100)
    store.record_new_article("site1", now=500)
    state = store.get_feed_state("site1")
    assert state is not None
    assert state.last_new_article_at == 500
    assert state.last_success_at == 100
    assert state.last_fetched_at == 100
    assert state.consecutive_failures == 0


def test_delete_feed_state_is_idempotent(store: MetadataStore) -> None:
    """`delete_site` calls this on every removal; a no-op on missing row keeps
    the call site cheap and the contract symmetric with `clear_failure`."""
    store.delete_feed_state("ghost")  # no row -> no error
    store.record_fetch_success("hsite", now=100)
    assert store.get_feed_state("hsite") is not None
    store.delete_feed_state("hsite")
    assert store.get_feed_state("hsite") is None


def test_consecutive_empty_passes_increments_on_empty_observation(
    store: MetadataStore,
) -> None:
    """Two consecutive 200-with-no-entries observations advance the counter
    in lockstep; the third also-empty advances it again. This is the raw
    SQL contract the soft-error badge derives from."""
    store.record_fetch_success("site1", now=100, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 1

    store.record_fetch_success("site1", now=200, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 2

    store.record_fetch_success("site1", now=300, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 3


def test_consecutive_empty_passes_resets_on_non_empty(store: MetadataStore) -> None:
    """A 200 with at least one entry zeros the counter — single recovery
    pulls the feed out of `empty` immediately rather than waiting for the
    counter to decay."""
    store.record_fetch_success("site1", now=100, entries_observed=False)
    store.record_fetch_success("site1", now=200, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 2

    store.record_fetch_success("site1", now=300, entries_observed=True)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 0


def test_consecutive_empty_passes_unchanged_by_304_path(store: MetadataStore) -> None:
    """The 304 path passes `entries_observed=None` (default): a 304 means
    "your cached body is still authoritative", which is neither an empty
    observation nor an entry observation, so the counter must not move.
    A stable feed served via conditional GET would otherwise trip `empty`
    on the second tick."""
    # Seed an empty pass so the counter is non-zero, to make "unchanged"
    # observable in both directions.
    store.record_fetch_success("site1", now=100, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 1

    # 304 path: no `entries_observed` kwarg.
    store.record_fetch_success("site1", now=200)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 1


def test_consecutive_empty_passes_unchanged_by_fetch_failure(
    store: MetadataStore,
) -> None:
    """A network / parse failure uses `consecutive_failures`, not the empty
    counter. Pin so a future refactor that unified them would fail loudly."""
    store.record_fetch_success("site1", now=100, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_empty_passes == 1

    store.record_fetch_failure("site1", now=200)
    s = store.get_feed_state("site1")
    assert s is not None
    assert s.consecutive_failures == 1
    assert s.consecutive_empty_passes == 1


def test_record_fetch_success_empty_path_also_resets_failures(
    store: MetadataStore,
) -> None:
    """The empty path is still a successful fetch: it should reset the
    failure counter just like the entries-observed path. Otherwise a feed
    that was DEAD then recovers to "200 with no entries" would stay DEAD
    forever instead of moving to `empty` after enough passes."""
    store.record_fetch_failure("site1", now=100)
    store.record_fetch_failure("site1", now=200)
    s = store.get_feed_state("site1")
    assert s is not None and s.consecutive_failures == 2

    store.record_fetch_success("site1", now=300, entries_observed=False)
    s = store.get_feed_state("site1")
    assert s is not None
    assert s.consecutive_failures == 0
    assert s.consecutive_empty_passes == 1


def test_record_fetch_success_304_path_preserves_etag(store: MetadataStore) -> None:
    """A 304 path passes neither etag nor last_modified; COALESCE must keep them."""
    store.upsert_feed_state(
        "site1",
        etag='"v1"',
        last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
        last_fetched_at=100,
        last_success_at=100,
    )
    store.record_fetch_success("site1", now=200)
    state = store.get_feed_state("site1")
    assert state is not None
    assert state.etag == '"v1"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state.last_success_at == 200
    assert state.last_fetched_at == 200


# --- anchor accessors ---


def test_anchor_round_trip(store: MetadataStore) -> None:
    a = store.add_anchor(
        text="security advisory", embedding=b"\x01" * 64, embedding_dim=16, created_at=1000
    )
    assert a.id > 0
    rows = store.list_anchors()
    assert len(rows) == 1
    assert rows[0].text == "security advisory"
    assert rows[0].embedding == b"\x01" * 64
    assert rows[0].embedding_dim == 16
    assert rows[0].created_at == 1000


def test_add_anchor_duplicate_text_raises(store: MetadataStore) -> None:
    store.add_anchor(text="topic-a", embedding=b"\x00" * 64, embedding_dim=16, created_at=1)
    with pytest.raises(AnchorExistsError):
        store.add_anchor(text="topic-a", embedding=b"\x02" * 64, embedding_dim=16, created_at=2)


def test_delete_anchor_removes_row(store: MetadataStore) -> None:
    a = store.add_anchor(text="x", embedding=b"\x00" * 64, embedding_dim=16, created_at=1)
    store.delete_anchor(a.id)
    assert store.list_anchors() == []


def test_delete_anchor_unknown_raises(store: MetadataStore) -> None:
    with pytest.raises(AnchorNotFoundError):
        store.delete_anchor(999)


def test_list_anchors_orders_by_created_at(store: MetadataStore) -> None:
    store.add_anchor(text="b", embedding=b"\x00" * 64, embedding_dim=16, created_at=200)
    store.add_anchor(text="a", embedding=b"\x00" * 64, embedding_dim=16, created_at=100)
    rows = store.list_anchors()
    assert [r.text for r in rows] == ["a", "b"]


def test_add_anchor_cap_rejects_over_limit(store: MetadataStore) -> None:
    """REQ-1003: the conditional INSERT raises `AnchorLimitExceededError`
    once the row count hits `max_anchors`. After a delete the cap floor
    drops back and the next insert succeeds — proves the cap is "current
    count", not a monotonic counter."""
    for i in range(3):
        store.add_anchor(
            text=f"t{i}", embedding=b"\x00" * 64, embedding_dim=16, created_at=i, max_anchors=3
        )
    with pytest.raises(AnchorLimitExceededError):
        store.add_anchor(
            text="t3", embedding=b"\x00" * 64, embedding_dim=16, created_at=4, max_anchors=3
        )
    rows = store.list_anchors()
    store.delete_anchor(rows[0].id)
    a = store.add_anchor(
        text="t-new", embedding=b"\x00" * 64, embedding_dim=16, created_at=5, max_anchors=3
    )
    assert a.id > 0


def test_add_anchor_serialization_at_boundary(store: MetadataStore) -> None:
    """REQ-1003 / CON-1001: with the single-connection model, the SQL-level
    conditional INSERT closes the boundary under sequential writes. This is
    not a race test (the connection lock makes Python-level interleaving
    unobservable); it defends the SQL semantics against a "simplification"
    back to a Python-level pre-check."""
    store.add_anchor(
        text="t0", embedding=b"\x00" * 64, embedding_dim=16, created_at=0, max_anchors=2
    )
    store.add_anchor(
        text="t1", embedding=b"\x00" * 64, embedding_dim=16, created_at=1, max_anchors=2
    )
    with pytest.raises(AnchorLimitExceededError):
        store.add_anchor(
            text="t2", embedding=b"\x00" * 64, embedding_dim=16, created_at=2, max_anchors=2
        )


# --- REQ-1502 transition_status clear_reject_signals -----------------------


def test_transition_status_clear_reject_signals_nulls_columns(
    store: MetadataStore,
) -> None:
    """`clear_reject_signals=True` writes NULL to `reject_reason` and
    `reject_note`, overriding the "set when provided" idiom that the
    other column args follow. Used by the revive edge."""
    aid = "r" * 32
    store.insert_article(id=aid, canonical_url="https://t/r", status="rejected")
    # Pre-populate reject signals.
    store.transition_status(
        aid,
        "rejected",
        "rejected",
        reject_reason="learn-triage:off-domain",
        reject_note="stale",
    )
    # Confirm precondition.
    row = store.get_article(aid)
    assert row is not None and row.reject_reason == "learn-triage:off-domain"
    # Clear and transition.
    store.transition_status(aid, "rejected", "pending", clear_reject_signals=True)
    row = store.get_article(aid)
    assert row is not None
    assert row.status == "pending"
    assert row.reject_reason is None
    assert row.reject_note is None


def test_transition_status_clear_reject_signals_with_explicit_args_raises(
    store: MetadataStore,
) -> None:
    """Passing both `clear_reject_signals=True` and an explicit
    `reject_reason` / `reject_note` is incoherent (set-then-clear in
    one statement). The writer must refuse rather than silently apply
    one of the two."""
    aid = "s" * 32
    store.insert_article(id=aid, canonical_url="https://t/s", status="rejected")
    with pytest.raises(ValueError, match="mutually exclusive"):
        store.transition_status(
            aid,
            "rejected",
            "pending",
            reject_reason="anything",
            clear_reject_signals=True,
        )
    with pytest.raises(ValueError, match="mutually exclusive"):
        store.transition_status(
            aid,
            "rejected",
            "pending",
            reject_note="anything",
            clear_reject_signals=True,
        )

from pathlib import Path

import lancedb
import pyarrow as pa
import pytest

from loose_feeds.store.vector import TABLE_NAME, LanceVectorStore

ID_A = "a" * 32
ID_B = "b" * 32
ID_C = "c" * 32


@pytest.fixture
def store(tmp_path: Path) -> LanceVectorStore:
    return LanceVectorStore(tmp_path / "lance", dim=4)


def test_upsert_and_search(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content=None)
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2, content=None)
    store.upsert(ID_C, [0.0, 0.0, 1.0, 0.0], fetched_at=3, content=None)

    res = store.search([1.0, 0.0, 0.0, 0.0], k=2)
    assert len(res) == 2
    assert res[0][0] == ID_A
    assert res[0][1] == pytest.approx(0.0, abs=1e-5)


def test_upsert_idempotent(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content=None)
    store.upsert(ID_A, [0.0, 1.0, 0.0, 0.0], fetched_at=10, content=None)
    assert len(store) == 1
    res = store.search([0.0, 1.0, 0.0, 0.0], k=1)
    assert res[0][0] == ID_A
    assert res[0][1] == pytest.approx(0.0, abs=1e-5)


def test_delete(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content=None)
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2, content=None)
    store.delete(ID_A)
    assert len(store) == 1
    res = store.search([1.0, 0.0, 0.0, 0.0], k=5)
    assert [r[0] for r in res] == [ID_B]


def test_dim_mismatch_raises(store: LanceVectorStore) -> None:
    with pytest.raises(ValueError):
        store.upsert(ID_A, [1.0, 0.0], fetched_at=1, content=None)
    with pytest.raises(ValueError):
        store.search([1.0, 0.0], k=1)


@pytest.mark.parametrize(
    "bad_id",
    [
        "short",
        "A" * 32,  # uppercase
        "g" * 32,  # non-hex
        "a" * 31,  # wrong length
        "'; DROP TABLE x; --",
    ],
)
def test_invalid_id_rejected(store: LanceVectorStore, bad_id: str) -> None:
    with pytest.raises(ValueError):
        store.upsert(bad_id, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content=None)
    with pytest.raises(ValueError):
        store.delete(bad_id)


def test_get_content_round_trip(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content="hello body")
    assert store.get_content(ID_A) == "hello body"


def test_get_content_returns_none_for_unknown_id_or_null_content(
    store: LanceVectorStore,
) -> None:
    # PAT-101: row-absent and row-with-NULL-content intentionally collapse.
    assert store.get_content(ID_A) is None
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2, content=None)
    assert store.get_content(ID_B) is None


def test_list_ids_with_content(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content="body")
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2, content=None)
    # ID_C is absent
    got = store.list_ids_with_content([ID_A, ID_B, ID_C])
    assert got == {ID_A}
    assert store.list_ids_with_content([]) == set()


def test_open_pre_migration_table_raises(tmp_path: Path) -> None:
    """RISK-103: pre-migration LanceDB tables fail loudly with a wipe hint."""
    db_path = tmp_path / "lance"
    db = lancedb.connect(str(db_path))
    old_schema = pa.schema(
        [
            pa.field("id", pa.string()),
            pa.field("vector", pa.list_(pa.float32(), 4)),
            pa.field("fetched_at", pa.int64()),
        ]
    )
    db.create_table(TABLE_NAME, schema=old_schema)
    with pytest.raises(RuntimeError, match="predates the content-column migration"):
        LanceVectorStore(db_path, dim=4)

from pathlib import Path

import pytest

from loose_feeds.store.vector import LanceVectorStore

ID_A = "a" * 32
ID_B = "b" * 32
ID_C = "c" * 32


@pytest.fixture
def store(tmp_path: Path) -> LanceVectorStore:
    return LanceVectorStore(tmp_path / "lance", dim=4)


def test_upsert_and_search(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1)
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2)
    store.upsert(ID_C, [0.0, 0.0, 1.0, 0.0], fetched_at=3)

    res = store.search([1.0, 0.0, 0.0, 0.0], k=2)
    assert len(res) == 2
    assert res[0][0] == ID_A
    assert res[0][1] == pytest.approx(0.0, abs=1e-5)


def test_upsert_idempotent(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1)
    store.upsert(ID_A, [0.0, 1.0, 0.0, 0.0], fetched_at=10)
    assert len(store) == 1
    res = store.search([0.0, 1.0, 0.0, 0.0], k=1)
    assert res[0][0] == ID_A
    assert res[0][1] == pytest.approx(0.0, abs=1e-5)


def test_delete(store: LanceVectorStore) -> None:
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1)
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2)
    store.delete(ID_A)
    assert len(store) == 1
    res = store.search([1.0, 0.0, 0.0, 0.0], k=5)
    assert [r[0] for r in res] == [ID_B]


def test_dim_mismatch_raises(store: LanceVectorStore) -> None:
    with pytest.raises(ValueError):
        store.upsert(ID_A, [1.0, 0.0], fetched_at=1)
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
        store.upsert(bad_id, [1.0, 0.0, 0.0, 0.0], fetched_at=1)
    with pytest.raises(ValueError):
        store.delete(bad_id)

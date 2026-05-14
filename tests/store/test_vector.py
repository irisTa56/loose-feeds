from pathlib import Path

import pytest

from loose_feeds.store.migrations import LANCE_DIRNAME, run_migrations
from loose_feeds.store.vector import LanceVectorStore

ID_A = "a" * 32
ID_B = "b" * 32
ID_C = "c" * 32


@pytest.fixture
def store(tmp_path: Path) -> LanceVectorStore:
    run_migrations(tmp_path, dim=4)
    return LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=4)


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


def test_search_uses_cosine_distance(store: LanceVectorStore) -> None:
    """CON-706: `search` is pinned to cosine. Discriminates from the L2 default:
    two orthogonal unit vectors have L2 distance √2 ≈ 1.414 but cosine
    distance 1 - cos(90°) = 1.0. If the metric pin regressed, the assertion
    range below would fail because 1.414 is outside [0.99, 1.01]."""
    store.upsert(ID_A, [1.0, 0.0, 0.0, 0.0], fetched_at=1, content=None)
    store.upsert(ID_B, [0.0, 1.0, 0.0, 0.0], fetched_at=2, content=None)

    res = store.search([1.0, 0.0, 0.0, 0.0], k=2)
    by_id = {r[0]: r[1] for r in res}
    assert by_id[ID_A] == pytest.approx(0.0, abs=1e-5)
    assert by_id[ID_B] == pytest.approx(1.0, abs=1e-3)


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

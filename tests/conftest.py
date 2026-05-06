import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest


class FakeEmbedder:
    """Deterministic, fixed-dimension embedder for tests.

    Vector is derived from input length so identical inputs produce identical
    vectors without loading any real model.
    """

    dim: int = 16

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            digest = hashlib.sha256(t.encode("utf-8")).digest()
            vec = [b / 255.0 for b in digest[: self.dim]]
            out.append(vec)
        return out

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(texts)


@pytest.fixture
def fake_embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
def tmp_metadata_store(tmp_path: Path) -> Iterator[object]:
    sqlite_mod = pytest.importorskip(
        "loose_feeds.store.sqlite",
        reason="MetadataStore is implemented in Phase 2 (TASK-012)",
    )
    store = sqlite_mod.MetadataStore(tmp_path / "meta.db")
    try:
        yield store
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()


@pytest.fixture
def tmp_vector_store(tmp_path: Path) -> Iterator[object]:
    vector_mod = pytest.importorskip(
        "loose_feeds.store.vector",
        reason="LanceVectorStore is implemented in Phase 2 (TASK-016)",
    )
    store = vector_mod.LanceVectorStore(tmp_path / "lance", dim=FakeEmbedder.dim)
    try:
        yield store
    finally:
        close = getattr(store, "close", None)
        if callable(close):
            close()

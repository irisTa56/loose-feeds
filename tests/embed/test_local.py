"""Prefix-handling and lazy-load contract for `SentenceTransformersEmbedder`.

Loading the real `sentence-transformers` model is too heavy for unit tests,
so we patch in a fake `SentenceTransformer` class on the module that the
embedder imports inside `_load`. This lets us assert that:

- `passage_prefix` is applied to `embed(...)` inputs.
- `query_prefix` is applied to `embed_query(...)` inputs.
- `dim` triggers exactly one model load and is cached afterwards.

The fake records inputs on a *class-level* `calls` list so tests don't have
to reach into `embedder._model` (a private attribute that could be renamed).
"""

import sys
import types
from collections.abc import Iterator
from typing import Any

import pytest

from loose_feeds.embed.local import SentenceTransformersEmbedder


class _FakeSentenceTransformer:
    """Capture inputs and return deterministic vectors of known length.

    Class-level state (`instances`, `calls`) lets tests inspect what happened
    without touching the embedder's private attributes.
    """

    instances: list["_FakeSentenceTransformer"] = []
    calls: list[list[str]] = []

    def __init__(self, model_id: str) -> None:
        self.model_id = model_id
        type(self).instances.append(self)

    def get_embedding_dimension(self) -> int:
        return 4

    def encode(
        self,
        texts: list[str],
        *,
        convert_to_numpy: bool = True,
        normalize_embeddings: bool = True,
    ) -> list[list[float]]:
        type(self).calls.append(list(texts))
        return [[float(len(t)), 0.0, 0.0, 0.0] for t in texts]


@pytest.fixture
def fake_st(monkeypatch: pytest.MonkeyPatch) -> Iterator[type[_FakeSentenceTransformer]]:
    """Insert a stub `sentence_transformers` module so `_load` finds the fake.

    Reset class-level state per test so independent tests don't see each
    other's calls.
    """
    _FakeSentenceTransformer.instances = []
    _FakeSentenceTransformer.calls = []

    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = _FakeSentenceTransformer  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)
    yield _FakeSentenceTransformer


def test_embed_applies_passage_prefix(fake_st: type[_FakeSentenceTransformer]) -> None:
    e = SentenceTransformersEmbedder(
        model_id="fake/model", passage_prefix="passage: ", query_prefix="query: "
    )
    vectors = e.embed(["hello", "world"])
    assert len(vectors) == 2
    assert all(len(v) == 4 for v in vectors)
    assert fake_st.calls[-1] == ["passage: hello", "passage: world"]


def test_embed_query_applies_query_prefix(fake_st: type[_FakeSentenceTransformer]) -> None:
    e = SentenceTransformersEmbedder(
        model_id="fake/model", passage_prefix="passage: ", query_prefix="query: "
    )
    e.embed_query(["needle"])
    assert fake_st.calls[-1] == ["query: needle"]


def test_no_prefix_passes_text_unchanged(fake_st: type[_FakeSentenceTransformer]) -> None:
    """When prefixes are empty (e.g. bge-m3) we must not add an empty prefix."""
    e = SentenceTransformersEmbedder(model_id="fake/model")
    e.embed(["raw"])
    e.embed_query(["raw"])
    assert fake_st.calls == [["raw"], ["raw"]]


def test_dim_triggers_lazy_load_once(fake_st: type[_FakeSentenceTransformer]) -> None:
    """Two `dim` reads must construct the underlying model exactly once."""
    e = SentenceTransformersEmbedder(model_id="fake/model")
    assert fake_st.instances == []
    assert e.dim == 4
    assert e.dim == 4
    assert len(fake_st.instances) == 1


def test_load_raises_when_dim_is_none(monkeypatch: pytest.MonkeyPatch) -> None:
    """Defensive branch: get_embedding_dimension() returning None must raise."""

    class _NoDim:
        def __init__(self, model_id: str) -> None:
            pass

        def get_embedding_dimension(self) -> int | None:
            return None

        def encode(self, texts: list[str], **_: Any) -> list[list[float]]:
            return [[0.0] for _ in texts]

    module = types.ModuleType("sentence_transformers")
    module.SentenceTransformer = _NoDim  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sentence_transformers", module)

    e = SentenceTransformersEmbedder(model_id="fake/model")
    with pytest.raises(RuntimeError, match="failed to determine embedding dim"):
        _ = e.dim

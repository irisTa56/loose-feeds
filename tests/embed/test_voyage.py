import math

import pytest

from loose_feeds.embed.voyage import VoyageEmbedder


class _FakeEmbedResponse:
    def __init__(self, embeddings: list[list[float]]) -> None:
        self.embeddings = embeddings


class _FakeClient:
    instances: list["_FakeClient"] = []

    def __init__(self, *, api_key: str) -> None:
        self.api_key = api_key
        self.calls: list[dict[str, object]] = []
        _FakeClient.instances.append(self)

    def embed(
        self,
        texts: list[str],
        *,
        model: str,
        input_type: str,
        output_dimension: int,
    ) -> _FakeEmbedResponse:
        self.calls.append(
            {
                "texts": list(texts),
                "model": model,
                "input_type": input_type,
                "output_dimension": output_dimension,
            }
        )
        # Return un-normalized vectors distinct per text so order-preservation
        # and normalization are both observable through the public API.
        vectors: list[list[float]] = []
        for t in texts:
            vec = [0.0] * output_dimension
            # Hash bytes of the text into the vector; differs per input text.
            for j, b in enumerate(t.encode("utf-8")):
                vec[j % output_dimension] += float(b)
            vec[0] += 1.0  # avoid zero vector for empty strings
            vectors.append(vec)
        return _FakeEmbedResponse(vectors)


@pytest.fixture(autouse=True)
def _install_fake_client(monkeypatch: pytest.MonkeyPatch) -> None:
    _FakeClient.instances = []
    monkeypatch.setattr("loose_feeds.embed.voyage.voyageai.Client", _FakeClient)


def test_embed_returns_normalized_vectors_at_output_dim() -> None:
    e = VoyageEmbedder(api_key="k", model="voyage-3", output_dim=8)
    out = e.embed(["a", "b"])
    assert len(out) == 2
    for v in out:
        assert len(v) == 8
        assert math.isclose(math.sqrt(sum(x * x for x in v)), 1.0, rel_tol=1e-6)


def test_embed_and_embed_query_pass_input_type() -> None:
    e = VoyageEmbedder(api_key="k", model="voyage-3", output_dim=8)
    e.embed(["a"])
    e.embed_query(["q"])
    client = _FakeClient.instances[0]
    assert client.calls[0]["input_type"] == "document"
    assert client.calls[1]["input_type"] == "query"


def test_batching_splits_and_preserves_order() -> None:
    e = VoyageEmbedder(api_key="k", model="voyage-3", output_dim=4, batch_size=2)
    texts = ["a", "b", "c", "d", "e"]
    out = e.embed(texts)
    client = _FakeClient.instances[0]
    assert len(client.calls) == 3
    assert [c["texts"] for c in client.calls] == [["a", "b"], ["c", "d"], ["e"]]
    assert len(out) == 5
    # Re-embed individually under the same fake to get the expected order;
    # outputs must match what would be produced if each text were embedded alone.
    expected = [
        VoyageEmbedder(api_key="k", model="voyage-3", output_dim=4).embed([t])[0] for t in texts
    ]
    assert out == expected


def test_empty_api_key_raises() -> None:
    with pytest.raises(ValueError):
        VoyageEmbedder(api_key="", model="voyage-3", output_dim=4)


def test_construction_does_not_invoke_client() -> None:
    VoyageEmbedder(api_key="k", model="voyage-3", output_dim=4)
    assert _FakeClient.instances == []


def test_repr_does_not_leak_api_key() -> None:
    e = VoyageEmbedder(api_key="super-secret-key", model="voyage-3", output_dim=4)
    assert "super-secret-key" not in repr(e)
    assert "super-secret-key" not in str(vars(e))


def test_upstream_error_propagates(monkeypatch: pytest.MonkeyPatch) -> None:
    """NFR-201: a failed API call must surface to the caller.

    ``ingest/pipeline.py::_safe_embed`` relies on this to convert per-article
    failure into a per-article skip.
    """

    class _BoomClient:
        def __init__(self, *, api_key: str) -> None:
            pass

        def embed(self, *_args: object, **_kwargs: object) -> object:
            raise RuntimeError("upstream 503")

    monkeypatch.setattr("loose_feeds.embed.voyage.voyageai.Client", _BoomClient)
    e = VoyageEmbedder(api_key="k", model="voyage-3", output_dim=4)
    with pytest.raises(RuntimeError, match="upstream 503"):
        e.embed(["a"])


def test_dim_mismatch_raises(monkeypatch: pytest.MonkeyPatch) -> None:
    """ALT-206: surface upstream dim drift instead of writing the wrong shape to LanceDB."""

    class _WrongDimClient:
        def __init__(self, *, api_key: str) -> None:
            pass

        def embed(self, texts: list[str], **_kwargs: object) -> _FakeEmbedResponse:
            return _FakeEmbedResponse([[1.0, 2.0]] * len(texts))  # 2-dim, requested 4

    monkeypatch.setattr("loose_feeds.embed.voyage.voyageai.Client", _WrongDimClient)
    e = VoyageEmbedder(api_key="k", model="voyage-3", output_dim=4)
    with pytest.raises(RuntimeError, match="dim 2"):
        e.embed(["a"])

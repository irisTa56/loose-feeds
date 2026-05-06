from typing import Any


class SentenceTransformersEmbedder:
    """Lazy-loading local embedder backed by `sentence-transformers`.

    Parameterised by `model_id` and optional `passage_prefix` / `query_prefix`
    (some instruction-tuned models like the multilingual-e5 family expect
    `"passage: "` / `"query: "` prefixes per their model cards). The actual
    model load is deferred to first use so importing this module stays cheap
    (RISK-001).
    """

    def __init__(
        self,
        model_id: str,
        *,
        passage_prefix: str = "",
        query_prefix: str = "",
    ) -> None:
        if not model_id:
            raise ValueError("model_id must be a non-empty string")
        self.model_id = model_id
        self.passage_prefix = passage_prefix
        self.query_prefix = query_prefix
        self._model: Any | None = None
        self._dim: int | None = None

    def _load(self) -> Any:
        if self._model is None:
            from sentence_transformers import SentenceTransformer

            model = SentenceTransformer(self.model_id)
            raw_dim = model.get_sentence_embedding_dimension()
            if raw_dim is None:
                raise RuntimeError(f"failed to determine embedding dim for {self.model_id!r}")
            self._model = model
            self._dim = int(raw_dim)
        return self._model

    @property
    def dim(self) -> int:
        if self._dim is None:
            self._load()
        assert self._dim is not None
        return self._dim

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, self.passage_prefix)

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, self.query_prefix)

    def _encode(self, texts: list[str], prefix: str) -> list[list[float]]:
        model = self._load()
        prefixed = [prefix + t for t in texts] if prefix else texts
        vectors = model.encode(
            prefixed,
            convert_to_numpy=True,
            normalize_embeddings=True,
        )
        return [list(map(float, v)) for v in vectors]

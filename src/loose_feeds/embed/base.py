from typing import Protocol, runtime_checkable

from loose_feeds.config.settings import AppSettings, EmbedderName
from loose_feeds.embed.local import SentenceTransformersEmbedder


@runtime_checkable
class Embedder(Protocol):
    """Embedder Protocol with separate passage / query paths.

    Asymmetric models (e.g. multilingual-e5) require different prefixes for
    documents and search queries, and a single `embed()` would silently apply
    the passage prefix to queries and degrade recall. Symmetric models
    (e.g. BGE-M3) implement `embed_query` as a thin alias.
    """

    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, texts: list[str]) -> list[list[float]]: ...


# Preset table mapping the public `embedder` setting to the model id and
# (where required) the passage/query prefixes the model card prescribes.
_PRESETS: dict[EmbedderName, dict[str, str]] = {
    "bge-m3": {"model_id": "BAAI/bge-m3"},
    "multilingual-e5-base": {
        "model_id": "intfloat/multilingual-e5-base",
        "passage_prefix": "passage: ",
        "query_prefix": "query: ",
    },
}


def build_embedder(settings: AppSettings) -> Embedder:
    name: EmbedderName = settings.embedder
    preset = _PRESETS.get(name)
    if preset is None:
        raise ValueError(f"unknown embedder: {name!r}")
    return SentenceTransformersEmbedder(**preset)

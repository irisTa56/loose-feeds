import os
from typing import Protocol, runtime_checkable

from loose_feeds.config.settings import AppSettings
from loose_feeds.embed.voyage import VoyageEmbedder


@runtime_checkable
class Embedder(Protocol):
    """Embedder Protocol with separate passage / query paths.

    Asymmetric models require different encodings for documents and search
    queries, and a single `embed()` would silently apply the passage encoding
    to queries and degrade recall.
    """

    dim: int

    def embed(self, texts: list[str]) -> list[list[float]]: ...
    def embed_query(self, texts: list[str]) -> list[list[float]]: ...


def build_embedder(settings: AppSettings) -> Embedder:
    api_key = (
        settings.voyage_api_key.get_secret_value()
        if settings.voyage_api_key
        else os.environ.get("VOYAGE_API_KEY")
    )
    if not api_key:
        raise RuntimeError(
            "VOYAGE_API_KEY is required: set LOOSE_FEEDS_VOYAGE_API_KEY or VOYAGE_API_KEY"
        )
    return VoyageEmbedder(
        api_key=api_key,
        model=settings.voyage_embed_model,
        output_dim=settings.voyage_embed_dim,
    )

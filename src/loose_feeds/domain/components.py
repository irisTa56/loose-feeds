from dataclasses import dataclass
from pathlib import Path

import httpx

from loose_feeds.embed.base import Embedder
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore


@dataclass
class Components:
    """Runtime components shared across HTTP, MCP, and scheduled jobs.

    Bundling these into one object avoids repeating four kwargs at every call
    site (HTTP routes, MCP tools, ingest pipeline) and keeps the "what does
    domain logic need" answer in a single place.
    """

    meta: MetadataStore
    vector: VectorStore
    embedder: Embedder
    http_client: httpx.AsyncClient
    sites_toml_path: Path | None = None

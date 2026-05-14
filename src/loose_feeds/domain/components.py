from __future__ import annotations

import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import numpy as np

from loose_feeds.embed.base import Embedder
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore

if TYPE_CHECKING:
    from loose_feeds.store.sqlite import Anchor


@dataclass
class Components:
    """Runtime components shared across HTTP, MCP, and scheduled jobs.

    Bundling these into one object avoids repeating four kwargs at every call
    site (HTTP routes, MCP tools, ingest pipeline) and keeps the "what does
    domain logic need" answer in a single place.

    Also owns two lazy in-memory caches (centroid, anchors) used by
    `domain/prefilter.py`. Both are guarded by `threading.Lock` covering the
    read-check / compute / write-back sequence — `Components` is shared
    across the APScheduler ingest thread and FastAPI request handlers, and a
    state-transition invalidate landing mid-compute would otherwise overwrite
    a stale recomputation. Caches do NOT persist across process restarts
    (CON-704); recomputation on next access is cheap.
    """

    meta: MetadataStore
    vector: VectorStore
    embedder: Embedder
    http_client: httpx.AsyncClient
    sites_toml_path: Path | None = None

    _centroid: list[float] | None = field(default=None, init=False, repr=False)
    _centroid_loaded: bool = field(default=False, init=False, repr=False)
    _anchors: list[tuple[Anchor, list[float]]] | None = field(default=None, init=False, repr=False)
    _centroid_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _anchors_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)

    def get_centroid(self) -> list[float] | None:
        """Return the cached positive-interest centroid, computing on first call.

        `None` means the `interested` history is below `HISTORY_THRESHOLD` —
        the caller (`prefilter_vector_topk`) interprets this as "fall back to
        unfiltered pending."
        """
        # Local import to avoid circular: prefilter imports Components.
        from loose_feeds.domain.prefilter import _compute_centroid

        with self._centroid_lock:
            if not self._centroid_loaded:
                self._centroid = _compute_centroid(self)
                self._centroid_loaded = True
            return self._centroid

    def invalidate_centroid_cache(self) -> None:
        with self._centroid_lock:
            self._centroid = None
            self._centroid_loaded = False

    def get_anchors(self) -> list[tuple[Anchor, list[float]]]:
        """Return the cached `(Anchor, vector)` list, loading on first call.

        Raises `RuntimeError` at load time if any persisted anchor row has
        an `embedding_dim` that disagrees with the live embedder's `dim`
        (RISK-702). The HTTP `create_app` lifespan calls this eagerly so the
        mismatch surfaces at startup rather than the first MCP call.
        """
        with self._anchors_lock:
            if self._anchors is None:
                rows = self.meta.list_anchors()
                loaded: list[tuple[Anchor, list[float]]] = []
                for a in rows:
                    if a.embedding_dim != self.embedder.dim:
                        raise RuntimeError(
                            f"anchor id={a.id} text={a.text!r} embedding_dim="
                            f"{a.embedding_dim} does not match embedder dim="
                            f"{self.embedder.dim}. Re-add anchors after an "
                            f"embedder change (RISK-702)."
                        )
                    vec = np.frombuffer(a.embedding, dtype=np.float32).tolist()
                    loaded.append((a, vec))
                self._anchors = loaded
            return self._anchors

    def invalidate_anchor_cache(self) -> None:
        with self._anchors_lock:
            self._anchors = None

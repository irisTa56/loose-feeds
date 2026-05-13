import math
import threading

import voyageai


class VoyageEmbedder:
    """Voyage AI embedder.

    The API key is captured in a closure rather than stored as an attribute, so
    it does not appear in ``vars(self)``, ``repr(self)``, or pydantic-style
    dumps (RISK-204). Determined attackers can still reach it via
    ``self._make_client.__closure__`` — this is hardening against accidental
    logging, not a security boundary.

    The SDK client is constructed lazily on first encode call so app startup
    and ``dim`` reads stay network-free (REQ-208). ``_load`` is guarded by a
    lock because ``Components.embedder`` is shared across the APScheduler
    ingest thread and FastAPI request threads (see CLAUDE.md).
    """

    def __init__(
        self,
        *,
        api_key: str,
        model: str,
        output_dim: int,
        batch_size: int = 128,
    ) -> None:
        if not api_key:
            raise ValueError("api_key must be a non-empty string")
        self.model = model
        self.output_dim = output_dim
        self.batch_size = batch_size
        self.dim = output_dim
        self._client: voyageai.Client | None = None
        self._client_lock = threading.Lock()

        def _make_client() -> voyageai.Client:
            return voyageai.Client(api_key=api_key)

        self._make_client = _make_client

    def __repr__(self) -> str:
        return f"VoyageEmbedder(model={self.model!r}, dim={self.dim})"

    def _load(self) -> voyageai.Client:
        if self._client is None:
            with self._client_lock:
                if self._client is None:
                    self._client = self._make_client()
        return self._client

    def _encode(self, texts: list[str], input_type: str) -> list[list[float]]:
        client = self._load()
        out: list[list[float]] = []
        for start in range(0, len(texts), self.batch_size):
            chunk = texts[start : start + self.batch_size]
            response = client.embed(
                chunk,
                model=self.model,
                input_type=input_type,
                output_dimension=self.output_dim,
            )
            for vec in response.embeddings:
                # ALT-206: surface upstream dim drift loudly here rather than
                # letting it propagate into LanceDB as a schema mismatch.
                if len(vec) != self.output_dim:
                    raise RuntimeError(
                        f"voyage embed returned dim {len(vec)}, expected {self.output_dim}"
                    )
                norm = math.sqrt(sum(x * x for x in vec))
                scale = 1.0 / max(norm, 1e-12)
                out.append([x * scale for x in vec])
        return out

    def embed(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, "document")

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self._encode(texts, "query")

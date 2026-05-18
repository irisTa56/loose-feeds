"""Anchor curation as domain logic (REQ-707 / REQ-708).

Single entry point for "create an anchor" and "delete an anchor" so the
three curation surfaces — the JSON router (`api/anchors.py`), the HTMX
route (`web/routes.py`), and the MCP tools (`mcp/server.py`,
`list_anchors` / `create_anchor` / `delete_anchor`) — cannot drift on the
load-bearing details: text normalization, one-time embedding, the
SQL-layer count cap, the SQLite insert, and the cache invalidation that
REQ-707 mandates after every successful mutation.

The MCP surface is exposed under the hard `MAX_ANCHORS = 100` cap defined
below; see `plan/feature-anchor-mcp-tools-1.md` for why the REQ-710
"HTTP-only" stance was reversed (bounded Voyage `embed_query` exposure).

The recommender side of the anchor floor lives in `domain/prefilter.py`;
this module is only the curation surface. Mirrors the `domain/sites.py`
pattern (PAT-002 — one domain function shared by HTTP and any other entry
point that needs the behavior).
"""

from __future__ import annotations

import time

import numpy as np

from loose_feeds.domain.components import Components
from loose_feeds.store.sqlite import (
    MAX_ANCHORS,
    Anchor,
    AnchorExistsError,
    AnchorLimitExceededError,
    AnchorNotFoundError,
)

__all__ = [
    "MAX_ANCHORS",
    "Anchor",
    "AnchorExistsError",
    "AnchorLimitExceededError",
    "AnchorNotFoundError",
    "AnchorTextEmptyError",
    "create_anchor",
    "delete_anchor",
]


class AnchorTextEmptyError(ValueError):
    """Raised when the anchor text is empty after whitespace normalization.

    Distinct from Pydantic's schema-level `min_length` rejection because the
    HTMX surface receives a form field that may contain only whitespace —
    those reach the domain layer as a non-empty string and must be rejected
    consistently with the JSON path.
    """


def _normalize(text: str) -> str:
    """Strip surrounding whitespace; reject empties.

    Whitespace normalization is unified across both entry points: leading /
    trailing spaces in the form field are user error, not curatorial intent,
    and leaving them un-stripped would let `"k8s"` and `" k8s"` coexist as
    distinct UNIQUE rows that embed to slightly different vectors and break
    the "one anchor per topic" assumption.
    """
    normalized = text.strip()
    if not normalized:
        raise AnchorTextEmptyError("anchor text must not be empty")
    return normalized


def create_anchor(components: Components, text: str) -> Anchor:
    """Embed, insert, and invalidate the cache. Returns the materialized row.

    Raises `AnchorTextEmptyError` if `text` is whitespace-only and
    `AnchorExistsError` if the normalized text collides with an existing row.
    The cache is invalidated only after a successful insert — a failed insert
    leaves the in-memory anchor list intact.
    """
    normalized = _normalize(text)
    # CON-701: anchors are semantically queries ("articles like this"), so
    # the query-side `embed_query` encoding is correct here. The embedding
    # is computed once at insert time and persisted as raw float32 bytes.
    vector = components.embedder.embed_query([normalized])[0]
    blob = np.asarray(vector, dtype=np.float32).tobytes()
    anchor = components.meta.add_anchor(
        text=normalized,
        embedding=blob,
        embedding_dim=components.embedder.dim,
        created_at=int(time.time()),
        max_anchors=MAX_ANCHORS,
    )
    components.invalidate_anchor_cache()
    return anchor


def delete_anchor(components: Components, anchor_id: int) -> None:
    """Delete the row and invalidate the cache.

    Invalidates only after `MetadataStore.delete_anchor` returns successfully;
    an `AnchorNotFoundError` propagates with the cache untouched.
    """
    components.meta.delete_anchor(anchor_id)
    components.invalidate_anchor_cache()

"""FastAPI router for anchor curation (REQ-708).

Anchors are operator-curated free-text topics ("must not miss" categories).
Each row carries a one-time `embed_query` embedding (CON-701) that the
`vector_topk` prefilter consults as a recall-safety floor (REQ-705).

Anchor curation is exposed on both HTTP and MCP surfaces (see
`plan/feature-anchor-mcp-tools-1.md`). The original REQ-710 "HTTP-only"
stance is superseded by a hard count cap (`MAX_ANCHORS = 100`) enforced
inside `MetadataStore.add_anchor`, which bounds the worst-case Voyage
`embed_query` exposure regardless of how aggressively the LLM tool surface
is exercised. Site management remains HTTP-only — site registration is a
one-off human activity with no LLM utility.

All three surfaces (this JSON router, the HTMX route in `web/routes.py`,
and the MCP tools in `mcp/server.py`) delegate the load-bearing parts
(normalization, embedding, insert, cache invalidation) to
`domain.anchors.create_anchor` / `delete_anchor` so the surfaces cannot
drift on policy.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from loose_feeds.api.state import AppState, get_state
from loose_feeds.domain.anchors import (
    Anchor,
    AnchorExistsError,
    AnchorLimitExceededError,
    AnchorNotFoundError,
    AnchorTextEmptyError,
    create_anchor,
    delete_anchor,
)

router = APIRouter(prefix="/api/anchors")


class AnchorCreate(BaseModel):
    # `min_length=1` rejects the obviously-empty case at schema level; the
    # whitespace-only case ("   ") slips past `min_length` and is rejected by
    # `create_anchor` instead so the JSON and HTMX surfaces agree.
    text: str = Field(min_length=1)


class AnchorOut(BaseModel):
    """JSON projection of `Anchor` — the embedding bytes are NOT exposed."""

    id: int
    text: str
    created_at: int


class AnchorListOut(BaseModel):
    anchors: list[AnchorOut]


def _to_out(a: Anchor) -> AnchorOut:
    return AnchorOut(id=a.id, text=a.text, created_at=a.created_at)


@router.get("", response_model=AnchorListOut)
def get_anchors(
    state: Annotated[AppState, Depends(get_state)],
) -> AnchorListOut:
    return AnchorListOut(anchors=[_to_out(a) for a in state.components.meta.list_anchors()])


@router.post("", response_model=AnchorOut, status_code=201)
def post_anchor(
    body: AnchorCreate,
    state: Annotated[AppState, Depends(get_state)],
) -> AnchorOut:
    try:
        anchor = create_anchor(state.components, body.text)
    except AnchorTextEmptyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except AnchorLimitExceededError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except AnchorExistsError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    return _to_out(anchor)


@router.delete("/{anchor_id}", status_code=204)
def delete_anchor_route(
    anchor_id: int,
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    try:
        delete_anchor(state.components, anchor_id)
    except AnchorNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

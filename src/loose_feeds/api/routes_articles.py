from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from loose_feeds.api.app import AppState, get_state
from loose_feeds.api.transitions import apply_transition
from loose_feeds.domain.state_machine import Status

router = APIRouter(prefix="/api")


class ArticleOut(BaseModel):
    id: str
    canonical_url: str
    title: str | None
    status: str
    summary: str | None
    fetched_at: int | None


@router.get("/articles", response_model=list[ArticleOut])
def list_articles(
    state: Annotated[AppState, Depends(get_state)],
    status: Annotated[Status | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=500)] = 100,
) -> list[ArticleOut]:
    if status is None:
        # status-filtered listing is the only supported read shape; the
        # unfiltered branch stays out of scope rather than hand-rolling
        # unbounded queries.
        raise HTTPException(status_code=400, detail="status query parameter is required")
    rows = state.components.meta.list_by_status(status, limit=limit)
    return [
        ArticleOut(
            id=a.id,
            canonical_url=a.canonical_url,
            title=a.title,
            status=a.status,
            summary=a.summary,
            fetched_at=a.fetched_at,
        )
        for a in rows
    ]


@router.post("/articles/{article_id}/interested")
def record_interest(
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> dict[str, str]:
    apply_transition(state.components.meta, article_id, "interested", "user")
    return {"id": article_id, "to": "interested"}


@router.post("/articles/{article_id}/rejected")
def record_rejection(
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> dict[str, str]:
    apply_transition(state.components.meta, article_id, "rejected", "user")
    return {"id": article_id, "to": "rejected"}

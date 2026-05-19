from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from loose_feeds.api.state import AppState, get_state
from loose_feeds.api.transitions import apply_transition
from loose_feeds.domain.re_extract import (
    ArticleNotFoundError,
    BrowserFetchError,
    ReExtractEmptyError,
    re_extract,
)
from loose_feeds.domain.reject_reason import USER_NOT_INTERESTED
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
    apply_transition(state.components, article_id, "interested", "user")
    return {"id": article_id, "to": "interested"}


@router.post("/articles/{article_id}/rejected")
def record_rejection(
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> dict[str, str]:
    apply_transition(
        state.components,
        article_id,
        "rejected",
        "user",
        reject_reason=USER_NOT_INTERESTED,
    )
    return {"id": article_id, "to": "rejected"}


class ReExtractOut(BaseModel):
    id: str
    fetched_at: int
    content_length: int


@router.post("/articles/{article_id}/re-extract", response_model=ReExtractOut)
async def post_re_extract(
    article_id: str,
    state: Annotated[AppState, Depends(get_state)],
    force_browser: Annotated[bool, Query()] = False,
) -> ReExtractOut:
    """Re-run fetch + extract + embed against an existing article (REQ-921).

    HTTP-only (PAT-902): the MCP surface is not extended on purpose. Error
    mapping mirrors the style of `api/transitions.py::apply_transition` —
    each domain exception class maps to one HTTP status:

      - `ArticleNotFoundError` -> 404
      - `ReExtractEmptyError`  -> 422 (URL fetched OK, no body extracted)
      - `BrowserFetchError`    -> 502 (Playwright / transport failure)
      - `httpx.HTTPError`      -> 502 (httpx-path transport failure;
        symmetric with the browser-path mapping above — both are
        "transport could not deliver a body").
    """
    try:
        result = await re_extract(
            article_id,
            components=state.components,
            force_browser=force_browser,
            http_timeout_sec=state.settings.http_timeout_sec,
        )
    except ArticleNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    except ReExtractEmptyError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except (BrowserFetchError, httpx.HTTPError) as exc:
        raise HTTPException(status_code=502, detail=f"fetch failed: {exc}") from exc
    return ReExtractOut(
        id=result.id,
        fetched_at=result.fetched_at,
        content_length=result.content_length,
    )

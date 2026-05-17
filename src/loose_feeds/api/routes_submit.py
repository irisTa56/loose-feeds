from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from loose_feeds.api.state import AppState, get_state
from loose_feeds.domain.submit import (
    SubmitError,
    SubmitExcludedError,
    SubmitInvalidURLError,
    submit_url,
)

router = APIRouter(prefix="/api")


class ArticleSubmitBody(BaseModel):
    url: HttpUrl
    source_hint: str | None = None


class ArticleSubmitResponse(BaseModel):
    id: str
    canonical_url: str
    created: bool


@router.post("/articles", response_model=ArticleSubmitResponse)
async def post_article(
    body: ArticleSubmitBody,
    state: Annotated[AppState, Depends(get_state)],
) -> ArticleSubmitResponse:
    try:
        result = await submit_url(
            str(body.url),
            state.components,
            source_hint=body.source_hint,
            http_timeout_sec=state.settings.http_timeout_sec,
        )
    except SubmitExcludedError as exc:
        # REQ-410: excluded URLs return 409, distinct from a 502
        # transient-failure submit. Subclass-first so the broader
        # `SubmitError` catch below doesn't shadow this branch.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SubmitInvalidURLError as exc:
        # pydantic `HttpUrl` on `ArticleSubmitBody` is the primary gate
        # for this shape (and produces a 422 with structured detail).
        # The domain-side guard is defense in depth for callers that
        # bypass the model (MCP / HTMX); if it ever fires here it should
        # surface as a 422 too, not as the 502 the generic
        # `SubmitError` catch below would assign.
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except SubmitError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ArticleSubmitResponse(
        id=result.article_id,
        canonical_url=result.canonical_url,
        created=result.created,
    )

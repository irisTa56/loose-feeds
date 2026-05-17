from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from loose_feeds.api.state import AppState, get_state
from loose_feeds.domain.submit import SubmitError, SubmitExcludedError, submit_url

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
    except SubmitError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return ArticleSubmitResponse(
        id=result.article_id,
        canonical_url=result.canonical_url,
        created=result.created,
    )

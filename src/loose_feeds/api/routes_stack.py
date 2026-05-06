from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from loose_feeds.api.app import AppState, get_state
from loose_feeds.domain.stack import StackError, stack_url

router = APIRouter(prefix="/api")


class StackBody(BaseModel):
    url: HttpUrl
    source_hint: str | None = None


class StackResponse(BaseModel):
    id: str
    canonical_url: str
    created: bool


@router.post("/stack", response_model=StackResponse)
async def post_stack(
    body: StackBody,
    state: Annotated[AppState, Depends(get_state)],
) -> StackResponse:
    try:
        result = await stack_url(
            str(body.url),
            state.components,
            source_hint=body.source_hint,
        )
    except StackError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return StackResponse(
        id=result.article_id,
        canonical_url=result.canonical_url,
        created=result.created,
    )

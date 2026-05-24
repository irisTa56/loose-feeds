from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse
from pydantic import BaseModel, HttpUrl

from loose_feeds.api.state import AppState, get_state
from loose_feeds.domain.submit import (
    SubmitError,
    SubmitExcludedError,
    SubmitExpiredError,
    SubmitInvalidURLError,
    SubmitRejectedError,
    submit_url,
)

router = APIRouter(prefix="/api")


class ArticleSubmitBody(BaseModel):
    url: HttpUrl
    source_hint: str | None = None
    # Opt-in revival of a previously-`rejected` row. Default False so an
    # accidental re-paste of a rejected URL surfaces as a 409 — the
    # caller MUST set this explicitly after seeing the error.
    revive_rejected: bool = False
    # Symmetric with `revive_rejected` (REQ-300). Default False so an
    # accidental re-paste of an expired URL surfaces as a 409.
    revive_expired: bool = False


class ArticleSubmitResponse(BaseModel):
    id: str
    canonical_url: str
    created: bool
    revived: bool = False


class ArticleSubmitRejectedResponse(BaseModel):
    """409 body for `SubmitRejectedError`.

    Carries the existing article id and prior reject reason at the
    *top level* of the response body so the client can render a "this
    URL is rejected as X — revive?" prompt without a second round-trip
    or nested-detail unwrapping. Returned via `JSONResponse` rather
    than `HTTPException(detail={...})` because the latter would nest
    the structured fields under a `detail` key, contradicting the
    schema declared here.
    """

    detail: str
    article_id: str
    reject_reason: str | None


@router.post(
    "/articles",
    response_model=ArticleSubmitResponse,
    responses={409: {"model": ArticleSubmitRejectedResponse}},
)
async def post_article(
    body: ArticleSubmitBody,
    state: Annotated[AppState, Depends(get_state)],
) -> ArticleSubmitResponse | JSONResponse:
    try:
        result = await submit_url(
            str(body.url),
            state.components,
            source_hint=body.source_hint,
            http_timeout_sec=state.settings.http_timeout_sec,
            revive_rejected=body.revive_rejected,
            revive_expired=body.revive_expired,
        )
    except SubmitExcludedError as exc:
        # REQ-410: excluded URLs return 409, distinct from a 502
        # transient-failure submit. Subclass-first so the broader
        # `SubmitError` catch below doesn't shadow this branch.
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except SubmitExpiredError as exc:
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "article_id": exc.article_id,
                "expired_at": exc.expired_at,
            },
        )
    except SubmitRejectedError as exc:
        # Flat 409 body matching `ArticleSubmitRejectedResponse`. Using
        # `JSONResponse` rather than `HTTPException(detail={...})`
        # avoids FastAPI wrapping the dict under a `detail` key — the
        # client sees top-level `article_id` / `reject_reason` exactly
        # as the OpenAPI schema advertises.
        return JSONResponse(
            status_code=409,
            content={
                "detail": str(exc),
                "article_id": exc.article_id,
                "reject_reason": exc.reject_reason,
            },
        )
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
        revived=result.revived,
    )

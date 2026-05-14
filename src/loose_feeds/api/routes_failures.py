"""HTTP routes for the operator-facing failure lifecycle (REQ-407 ... REQ-410).

Mirrors the HTMX surface in `web/routes.py`; both call into
`domain/failures.py` so behavior cannot drift. Site-management followed the
same pattern (`api/sites.py` + `web/routes.py` both via `domain/sites.py`).
"""

from typing import Annotated

from fastapi import APIRouter, Depends
from pydantic import BaseModel, Field

from loose_feeds.api.state import AppState, get_state
from loose_feeds.domain.failures import (
    exclude_url,
    list_exclusion_records,
    list_failure_records,
    retry_failure,
    unexclude_url,
)

router = APIRouter(prefix="/api/failures")


class FailureOut(BaseModel):
    # Output field stays `canonical_url` — these rows are already canonical,
    # so the name accurately describes the value.
    canonical_url: str
    last_failed_at: int
    failure_count: int
    last_error: str


class ExclusionOut(BaseModel):
    canonical_url: str
    reason: str
    excluded_at: int


class FailuresListOut(BaseModel):
    failures: list[FailureOut]
    exclusions: list[ExclusionOut]


# Input field is `url` to mirror `POST /api/articles` (the submit body uses
# `url`). The domain layer canonicalizes; accepting non-canonical input is
# consistent with submit and avoids implying the caller must pre-canonicalize.
class UrlBody(BaseModel):
    url: str = Field(min_length=1)


class ExcludeBody(BaseModel):
    url: str = Field(min_length=1)
    # A non-empty reason is the operator's audit trail; an empty string would
    # render as a blank cell on /failures with no recoverable context.
    reason: str = Field(min_length=1)


@router.get("", response_model=FailuresListOut)
def get_failures(
    state: Annotated[AppState, Depends(get_state)],
) -> FailuresListOut:
    failures = list_failure_records(state.components)
    exclusions = list_exclusion_records(state.components)
    return FailuresListOut(
        failures=[
            FailureOut(
                canonical_url=f.canonical_url,
                last_failed_at=f.last_failed_at,
                failure_count=f.failure_count,
                last_error=f.last_error,
            )
            for f in failures
        ],
        exclusions=[
            ExclusionOut(
                canonical_url=e.canonical_url,
                reason=e.reason,
                excluded_at=e.excluded_at,
            )
            for e in exclusions
        ],
    )


# All three mutating endpoints are idempotent by design (DELETE-like REST
# semantics): retry / unexclude clear a row that may or may not exist;
# exclude upserts. 204 is returned regardless of whether the row existed,
# matching standard REST idempotency. The HTMX UI only ever issues these
# against rows it just rendered, so a 404-on-missing variant would only
# fire on direct API misuse.
@router.post("/retry", status_code=204)
def post_retry(
    body: UrlBody,
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    retry_failure(body.url, state.components)


@router.post("/exclude", status_code=204)
def post_exclude(
    body: ExcludeBody,
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    exclude_url(body.url, body.reason, state.components)


@router.post("/unexclude", status_code=204)
def post_unexclude(
    body: UrlBody,
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    unexclude_url(body.url, state.components)

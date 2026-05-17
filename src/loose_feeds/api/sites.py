"""FastAPI router for site management (REQ-005).

Wires the `domain/discover` + `domain/sites` functions to HTTP endpoints.
`map_site_error` centralizes the domain-exception → HTTP-status mapping
(PAT-002) and is reused by the HTMX layer in `web/routes.py` so the two
surfaces cannot drift.
"""

from __future__ import annotations

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, HttpUrl

from loose_feeds.api.state import AppState, get_state
from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.discover import (
    DiscoveryError,
    DiscoveryRejection,
    UnreachableURLError,
    UnsafeURLError,
    discover_site,
)
from loose_feeds.domain.sites import (
    SiteAlreadyExistsError,
    SiteEntryInput,
    SiteNotFoundError,
    SitePatchInput,
    SitePatchShapeError,
    add_site,
    delete_site,
    list_sites,
    update_site,
)
from loose_feeds.ingest.browser import BrowserFetchError, probe_via_browser

router = APIRouter(prefix="/api/sites")

# Shared between the JSON API (`POST /api/sites/discover`) and the HTMX
# discover endpoint (`web/routes.py`). PAT-002 names `map_site_error` as the
# single source of truth for HTMX / JSON parity; `DiscoveryRejection` is
# exempt from that helper because the JSON body is structured rather than a
# plain detail string, but the human-facing message is still load-bearing
# across both surfaces — a copy-edit drift here would silently desync them.
NEEDS_JS_MESSAGE = (
    "This site requires JavaScript rendering to enumerate articles. "
    "Not supported in the current version."
)
NO_ARTICLE_CLUSTERS_MESSAGE = (
    "Every qualifying link cluster on this page looks like site navigation "
    "(top-level menu or same-level siblings of the URL you supplied), not "
    "articles. Try pointing at the actual article-listing page."
)


# Domain exception → HTTP status. Order matters: each entry is checked with
# `isinstance` top-to-bottom, so the most-specific subclasses MUST come first.
# A subclass added later that needs a different status must be inserted above
# its parent — otherwise it silently inherits the parent's mapping.
_SITE_ERROR_STATUS: tuple[tuple[type[Exception], int], ...] = (
    (UnsafeURLError, 400),  # SEC-001: scheme / private-address refusal
    (UnreachableURLError, 502),
    (DiscoveryError, 502),
    (SiteAlreadyExistsError, 409),
    (SiteNotFoundError, 404),
    # REQ-310: feed-target PATCH with `max_index_entries` set is a shape
    # mismatch the model validator cannot catch (no access to target row).
    (SitePatchShapeError, 422),
)


def map_site_error(exc: Exception) -> HTTPException:
    """Translate a domain exception into an `HTTPException` (PAT-002).

    Returns the exception rather than raising — unlike
    `api/transitions.py::apply_transition`, this helper is shared with the
    HTMX layer (TASK-014) which needs the option of rendering an inline error
    fragment instead of letting FastAPI handle the exception. The HTTP-side
    callers wrap the return value in `raise ... from exc`.
    """
    for cls, status in _SITE_ERROR_STATUS:
        if isinstance(exc, cls):
            detail = f"discovery failed: {exc}" if isinstance(exc, DiscoveryError) else str(exc)
            return HTTPException(status_code=status, detail=detail)
    return HTTPException(status_code=500, detail=str(exc))


class DiscoverBody(BaseModel):
    url: HttpUrl
    # Operator-opt-in browser-routed discover (REQ-911 follow-up). False
    # is the cost-free default; `True` widens the SSRF allowlist for the
    # single discover call and routes every fetch through Playwright.
    # Used by the HTMX "Retry with browser" button surfaced on the
    # `/sites` discover failure UI, and available on the JSON API for
    # symmetry.
    use_browser: bool = False


class DiscoveryCandidateOut(BaseModel):
    feed_url: str
    feed_type: str
    title: str
    entry_count: int
    suggested_id: str
    suggested_name: str
    sample_urls: list[str] = []
    index_url: str = ""
    article_url_pattern: str = ""
    dated_entry_count: int = 0


class DiscoveryResultOut(BaseModel):
    source_url: str
    candidates: list[DiscoveryCandidateOut]


class SiteOut(BaseModel):
    id: str
    name: str
    feed_url: str = ""
    index_url: str = ""
    article_url_pattern: str = ""
    half_life_days: int
    # `int | None` mirrors the in-memory `SiteConfig` (REQ-305: `None`
    # disables the cap). The API write path forbids `None` via
    # `SiteEntryInput`, so HTTP-registered sites always carry an int.
    per_pass_limit: int | None = None
    # REQ-310: scrape-side index-page cap. `int` on scrape-backed sites
    # (defaulted to 20 by `SiteEntryInput._validate_shape` on registration);
    # `None` on feed-backed sites, where the field is inert and rejected
    # at the write boundaries (`SiteEntryInput._validate_shape` on POST,
    # `update_site` on PATCH).
    max_index_entries: int | None = None
    # REQ-901 / REQ-902: exposed so the operator can confirm the on-disk
    # flag from the API surface. Default-false rows surface as `False`;
    # the elision in `_render_block` only affects the TOML write, not the
    # JSON response shape.
    requires_browser: bool = False


class SiteListOut(BaseModel):
    sites: list[SiteOut]


def _site_to_out(s: SiteConfig) -> SiteOut:
    return SiteOut(
        id=s.id,
        name=s.name,
        feed_url=s.feed_url,
        index_url=s.index_url,
        article_url_pattern=s.article_url_pattern,
        half_life_days=s.half_life_days,
        per_pass_limit=s.per_pass_limit,
        max_index_entries=s.max_index_entries,
        requires_browser=s.requires_browser,
    )


@router.post("/discover", response_model=DiscoveryResultOut)
async def post_discover(
    body: DiscoverBody,
    state: Annotated[AppState, Depends(get_state)],
) -> DiscoveryResultOut:
    try:
        result = await discover_site(
            str(body.url),
            state.components,
            max_article_age_days=state.settings.max_article_age_days,
            use_browser=body.use_browser,
            http_timeout_sec=state.settings.http_timeout_sec,
        )
    except DiscoveryRejection as exc:
        # `reason` is the machine-readable category; the HTTP code is fixed
        # at 422 because the URL is well-formed but the site is structurally
        # unsupported by the current discovery layers (TASK-309).
        if exc.reason == "needs_js":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "needs_js_rendering",
                    "message": NEEDS_JS_MESSAGE,
                },
            ) from exc
        if exc.reason == "no_article_clusters":
            raise HTTPException(
                status_code=422,
                detail={
                    "error": "no_article_clusters",
                    "message": NO_ARTICLE_CLUSTERS_MESSAGE,
                },
            ) from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except DiscoveryError as exc:
        raise map_site_error(exc) from exc
    return DiscoveryResultOut(
        source_url=result.source_url,
        candidates=[
            DiscoveryCandidateOut(
                feed_url=c.feed_url,
                feed_type=c.feed_type,
                title=c.title,
                entry_count=c.entry_count,
                suggested_id=c.suggested_id,
                suggested_name=c.suggested_name,
                sample_urls=list(c.sample_urls),
                index_url=c.index_url,
                article_url_pattern=c.article_url_pattern,
                dated_entry_count=c.dated_entry_count,
            )
            for c in result.candidates
        ],
    )


@router.get("", response_model=SiteListOut)
def get_sites(
    state: Annotated[AppState, Depends(get_state)],
) -> SiteListOut:
    return SiteListOut(sites=[_site_to_out(s) for s in list_sites(state.components)])


@router.post("", response_model=SiteOut, status_code=201)
async def post_site(
    body: SiteEntryInput,
    state: Annotated[AppState, Depends(get_state)],
) -> SiteOut:
    # `SiteEntryInput` is the domain validator; FastAPI runs it on the request
    # body so a malformed `id` / `feed_url` becomes a standard 422 without a
    # second validation pass here. The model's `feed_url` validator also
    # canonicalizes the URL (PAT-004) so the value reaches `add_site` already
    # normalized.
    if body.requires_browser:
        # REQ-912 / TASK-918: verify the URL is fetchable via the browser
        # path BEFORE persisting. The discover-side SSRF guard
        # (`_safe_fetch` / `_check_safe_host`) does NOT cover Playwright —
        # the route-handler allowlist in `ingest/browser.py` does, and
        # `probe_via_browser` exercises it. A probe failure surfaces as
        # 502 via `BrowserFetchError`-as-mapped-by-domain-discover
        # parallel; persisting a row whose URL the browser cannot reach
        # would leave ingest immediately failing on the next tick.
        probe_url = body.feed_url or body.index_url
        try:
            await probe_via_browser(
                probe_url,
                components=state.components,
                http_timeout_sec=state.settings.http_timeout_sec,
            )
        except BrowserFetchError as exc:
            raise HTTPException(status_code=502, detail=f"browser probe failed: {exc}") from exc
    try:
        site = add_site(body, state.components)
    except SiteAlreadyExistsError as exc:
        raise map_site_error(exc) from exc
    # REQ-913: refresh the browser allowlist so the just-registered host
    # is permitted on the next ingest tick without a process restart.
    # No-op when no browser was ever launched.
    state.components.refresh_browser_allowlist()
    return _site_to_out(site)


@router.patch("/{site_id}", response_model=SiteOut)
def patch_site(
    site_id: str,
    body: SitePatchInput,
    state: Annotated[AppState, Depends(get_state)],
) -> SiteOut:
    try:
        site = update_site(site_id, body, state.components)
    except (SiteNotFoundError, SitePatchShapeError) as exc:
        raise map_site_error(exc) from exc
    return _site_to_out(site)


@router.delete("/{site_id}", status_code=204)
def delete_site_route(
    site_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> None:
    try:
        delete_site(site_id, state.components)
    except SiteNotFoundError as exc:
        raise map_site_error(exc) from exc
    # REQ-913: shrink the browser allowlist so a deleted site's host no
    # longer slips through the route guard. Paired with the add-side
    # refresh in `post_site`. Safe to call unconditionally — no-op when
    # no browser was ever launched.
    state.components.refresh_browser_allowlist()

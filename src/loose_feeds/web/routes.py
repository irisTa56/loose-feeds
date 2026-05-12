from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, Form, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates
from pydantic import ValidationError

from loose_feeds.api.app import AppState, get_state
from loose_feeds.api.sites import map_site_error
from loose_feeds.api.transitions import apply_transition
from loose_feeds.domain.discover import DiscoveryError, discover_site
from loose_feeds.domain.sites import (
    SiteAlreadyExistsError,
    SiteEntryInput,
    SiteNotFoundError,
    add_site,
    delete_site,
    list_sites,
)
from loose_feeds.domain.state_machine import Status

# Resolved relative to this module so the path stays correct under both
# editable installs and wheel installs (templates ship as package data).
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

router = APIRouter()

# UI button label -> target state. Single source of truth so the template and
# the action handler agree, and adding/removing actions is a one-line edit.
ACTIONS: dict[str, Status] = {
    "interested": "interested",
    "rejected": "rejected",
}


@router.get("/", response_class=HTMLResponse)
def index(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    articles = state.components.meta.list_by_status("recommended")
    return templates.TemplateResponse(
        request,
        "cards.html",
        {"articles": articles},
    )


@router.post("/ui/articles/{article_id}/{action}")
def ui_action(
    article_id: str,
    action: str,
    state: Annotated[AppState, Depends(get_state)],
) -> Response:
    target = ACTIONS.get(action)
    if target is None:
        raise HTTPException(status_code=404, detail=f"unknown action {action!r}")
    apply_transition(state.components.meta, article_id, target, "user")
    # HTMX hx-swap="outerHTML" replaces the card with this empty body.
    return Response(status_code=200, content="")


@router.get("/sites", response_class=HTMLResponse)
def sites_page(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
) -> HTMLResponse:
    sites = list_sites(state.components)
    return templates.TemplateResponse(
        request,
        "sites.html",
        {"sites": sites},
    )


def _render_error(request: Request, exc: Exception) -> HTMLResponse:
    # Reuse the HTTP-side mapping so HTMX status codes match the JSON API and
    # the rendered detail string stays consistent across surfaces.
    http_exc = map_site_error(exc)
    return templates.TemplateResponse(
        request,
        "_discovery_error.html",
        {"detail": http_exc.detail},
        status_code=http_exc.status_code,
    )


@router.post("/ui/sites/discover", response_class=HTMLResponse)
async def ui_sites_discover(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    url: Annotated[str, Form()],
) -> HTMLResponse:
    try:
        result = await discover_site(url, state.components)
    except DiscoveryError as exc:
        return _render_error(request, exc)
    return templates.TemplateResponse(
        request,
        "_candidates.html",
        {"source_url": result.source_url, "candidates": result.candidates},
    )


@router.post("/ui/sites", response_class=HTMLResponse)
def ui_sites_add(
    request: Request,
    state: Annotated[AppState, Depends(get_state)],
    site_id: Annotated[str, Form(alias="id")],
    name: Annotated[str, Form()],
    feed_url: Annotated[str, Form()],
) -> HTMLResponse:
    try:
        entry = SiteEntryInput(id=site_id, name=name, feed_url=feed_url)
    except ValidationError as exc:
        # Surface validation errors inline so the operator can correct the
        # editable id / name fields without losing the discovery result.
        return templates.TemplateResponse(
            request,
            "_discovery_error.html",
            {"detail": f"invalid input: {exc.errors()[0]['msg']}"},
            status_code=422,
        )
    try:
        site = add_site(entry, state.components)
    except SiteAlreadyExistsError as exc:
        return _render_error(request, exc)
    return templates.TemplateResponse(
        request,
        "_site_row.html",
        {"s": site},
        status_code=201,
    )


@router.post("/ui/sites/{site_id}/delete")
def ui_sites_delete(
    site_id: str,
    state: Annotated[AppState, Depends(get_state)],
) -> Response:
    try:
        delete_site(site_id, state.components)
    except SiteNotFoundError as exc:
        raise map_site_error(exc) from exc
    # `hx-swap="outerHTML"` on the delete button replaces the row with this
    # empty response, removing it from the DOM.
    return Response(status_code=200, content="")

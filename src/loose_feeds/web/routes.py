from pathlib import Path
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import HTMLResponse, Response
from fastapi.templating import Jinja2Templates

from loose_feeds.api.app import AppState, get_state
from loose_feeds.api.transitions import apply_transition
from loose_feeds.domain.state_machine import Status

# Resolved relative to this module so the path stays correct under both
# editable installs and wheel installs (templates ship as package data).
_TEMPLATES_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(_TEMPLATES_DIR))

router = APIRouter()

# UI button label -> target state. Single source of truth so the template and
# the action handler agree, and adding/removing actions is a one-line edit.
ACTIONS: dict[str, Status] = {
    "reject": "rejected",
    "read": "read",
    "stock": "stocked",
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

"""Shared FastAPI application state.

Lives in its own module so that router modules (`api/anchors.py`,
`api/sites.py`, `api/routes_*`, `web/routes.py`) can import `AppState` and
`get_state` without going through `api/app.py`. `api/app.py` imports both
the routers and this module at module top, so there is no cycle to break
with function-body imports.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from fastapi import Request

if TYPE_CHECKING:
    from loose_feeds.config.settings import AppSettings
    from loose_feeds.domain.components import Components


@dataclass
class AppState:
    """Container exposed via `app.state.app_state`.

    `components` carries the runtime stores/clients shared with the domain
    layer; `settings` carries configuration. Resource ownership (who closes
    `meta` / `http_client`) is decided by `create_app`, not by this struct —
    see the `lifespan` closure for the single owner.
    """

    settings: AppSettings
    components: Components


def get_state(request: Request) -> AppState:
    return request.app.state.app_state  # type: ignore[no-any-return]

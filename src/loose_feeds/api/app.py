import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from pathlib import Path

import httpx
from fastapi import FastAPI, Request
from fastapi.staticfiles import StaticFiles

from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.embed.base import build_embedder
from loose_feeds.scheduler.runner import IngestScheduler
from loose_feeds.startup import run_startup_checks
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore

logger = logging.getLogger(__name__)

# Resolve once at import; works the same in editable installs and from a wheel
# because static/ ships as package data alongside this module.
_STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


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


def _build_default_components(settings: AppSettings) -> Components:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    embedder = build_embedder(settings)
    # Stores assume migrations have already run against `data_dir`.
    run_migrations(settings.data_dir, dim=embedder.dim)
    meta = MetadataStore(settings.data_dir / "loose-feeds.db")
    vector = LanceVectorStore(settings.data_dir / "vectors.lance", dim=embedder.dim)
    http_client = httpx.AsyncClient(timeout=30.0)
    return Components(
        meta=meta,
        vector=vector,
        embedder=embedder,
        http_client=http_client,
        sites_toml_path=settings.resolved_sites_toml_path,
    )


def create_app(
    *,
    settings: AppSettings | None = None,
    state: AppState | None = None,
) -> FastAPI:
    """Construct the FastAPI app.

    Two mutually-exclusive call shapes:

    - Production / scripts: pass `settings` (or nothing). `create_app` builds
      the components and the lifespan owns their cleanup.
    - Tests: pass a pre-built `state` with fakes/tmp resources. The lifespan
      will NOT close those resources — the caller (fixture) owns them.
    """
    if settings is not None and state is not None:
        raise TypeError("pass either `settings` or `state`, not both")

    owns_components = state is None
    if state is None:
        resolved = settings if settings is not None else AppSettings()
        state = AppState(
            settings=resolved,
            components=_build_default_components(resolved),
        )

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        # Run startup checks inside the lifespan so the finally below
        # closes meta / vector / http_client even if a check raises (the
        # checks themselves swallow exceptions per REQ-010, but defense
        # in depth is cheap here).
        run_startup_checks(state.settings, state.components.meta, state.components.vector)
        # RISK-702: load + validate persisted anchor embeddings against the
        # live embedder's `dim` here so a mis-dim anchor table aborts boot
        # rather than the first MCP `vector_topk` call. The return value is
        # discarded; the side effect is the validation and cache prime.
        state.components.get_anchors()
        scheduler: IngestScheduler | None = None
        if state.settings.scheduler_enabled:
            scheduler = IngestScheduler(
                state.settings,
                state.components.meta,
                state.components.vector,
                state.components.embedder,
            )
            scheduler.start()
        try:
            yield
        finally:
            if scheduler is not None:
                scheduler.shutdown()
            if owns_components:
                await state.components.http_client.aclose()
                state.components.meta.close()
                state.components.vector.close()

    app = FastAPI(title="loose-feeds", lifespan=lifespan)
    app.state.app_state = state

    from loose_feeds.api import (
        routes_articles,
        routes_failures,
        routes_jobs,
        routes_submit,
        sites,
    )
    from loose_feeds.web import routes as web_routes

    app.include_router(routes_articles.router)
    app.include_router(routes_submit.router)
    app.include_router(routes_jobs.router)
    app.include_router(routes_failures.router)
    app.include_router(sites.router)
    app.include_router(web_routes.router)

    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    return app


def get_state(request: Request) -> AppState:
    return request.app.state.app_state  # type: ignore[no-any-return]

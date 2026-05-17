import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path

import httpx
from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from loose_feeds.api import (
    anchors,
    routes_articles,
    routes_failures,
    routes_jobs,
    routes_submit,
    sites,
)
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import DEFAULT_HTTP_HEADERS, AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.embed.base import build_embedder
from loose_feeds.ingest.browser import require_playwright_if_needed
from loose_feeds.mcp.server import build_mcp_server
from loose_feeds.scheduler.runner import IngestScheduler
from loose_feeds.startup import run_startup_checks
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from loose_feeds.web import routes as web_routes

logger = logging.getLogger(__name__)

# Resolve once at import; works the same in editable installs and from a wheel
# because static/ ships as package data alongside this module.
_STATIC_DIR = Path(__file__).resolve().parent.parent / "web" / "static"


def _build_default_components(settings: AppSettings) -> Components:
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # TASK-910 / CON-903: fail fast if any sites.toml row sets
    # `requires_browser=true` but the optional `browser` extra is missing.
    # Runs before any resource is opened so a clear startup error reaches
    # the operator with no half-built stores to clean up.
    require_playwright_if_needed(settings.resolved_sites_toml_path)
    embedder = build_embedder(settings)
    # Stores assume migrations have already run against `data_dir`.
    run_migrations(settings.data_dir, dim=embedder.dim)
    meta = MetadataStore(settings.data_dir / "loose-feeds.db")
    vector = LanceVectorStore(settings.data_dir / "vectors.lance", dim=embedder.dim)
    http_client = httpx.AsyncClient(
        timeout=settings.http_timeout_sec,
        headers=DEFAULT_HTTP_HEADERS,
    )
    return Components(
        meta=meta,
        vector=vector,
        embedder=embedder,
        http_client=http_client,
        sites_toml_path=settings.resolved_sites_toml_path,
        data_dir=settings.data_dir,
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

    # REQ-001 / REQ-002: build the FastMCP server once per app instance against
    # the *same* `Components` the HTTP routes see. The `path="/"` argument is
    # load-bearing — `http_app(path="/mcp")` combined with `app.mount("/mcp", ...)`
    # would expose the endpoint at `/mcp/mcp`. FastMCP's default `transport="http"`
    # is the Streamable HTTP variant (REQ-003), so no `transport=` is passed.
    mcp_server = build_mcp_server(state.components)
    mcp_app = mcp_server.http_app(path="/")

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
            scheduler = IngestScheduler(state.settings, state.components)
            scheduler.start()
        try:
            # REQ-005 / CON-003: chain the FastMCP ASGI lifespan unconditionally
            # (it initializes the Streamable HTTP session manager and is
            # unrelated to component ownership). Nested inside the outer try
            # so the existing teardown order — scheduler → browser persist →
            # http_client → meta → vector — is preserved by construction
            # (REQ-006, ALT-005 rejected).
            async with mcp_app.lifespan(app):
                yield
        finally:
            if scheduler is not None:
                scheduler.shutdown()
            if owns_components:
                # REQ-906: persist Playwright storage_state before the
                # other resources go away. `close` is a no-op when no
                # browser was ever launched, so the httpx-only deployment
                # pays nothing here.
                await state.components.close()
                await state.components.http_client.aclose()
                state.components.meta.close()
                state.components.vector.close()

    app = FastAPI(title="loose-feeds", lifespan=lifespan)
    app.state.app_state = state

    app.include_router(routes_articles.router)
    app.include_router(routes_submit.router)
    app.include_router(routes_jobs.router)
    app.include_router(routes_failures.router)
    app.include_router(sites.router)
    app.include_router(anchors.router)
    app.include_router(web_routes.router)

    if _STATIC_DIR.is_dir():
        app.mount("/static", StaticFiles(directory=_STATIC_DIR), name="static")

    # REQ-001 / REQ-004: mount AFTER routers and `/static` so no existing
    # route path can be shadowed by an MCP-side path. The live endpoint is
    # `/mcp/` (Starlette mounts a sub-app whose internal route is `/`).
    app.mount("/mcp", mcp_app)

    return app

"""Integration test for the FastMCP-on-FastAPI mount (TEST-001 / TASK-008).

Boots the real `create_app` with tmp stores, drives the ASGI lifespan
explicitly (httpx.ASGITransport does not run the lifespan protocol), connects
a `fastmcp.Client` through `StreamableHttpTransport` against the in-process
app at `/mcp/`, and calls one tool end-to-end.

Two failure modes this guards against:

- Lifespan chain broken (REQ-005): FastMCP's `StreamableHTTPSessionManager`
  is never initialized and the tool call raises a "task group not initialized"
  RuntimeError.
- Mount URL drift (REQ-001): a regression to `http_app(path="/mcp")` +
  `mount("/mcp", ...)` moves the live endpoint to `/mcp/mcp/`, so the
  request to `/mcp/` returns 404 at the transport layer.
"""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
from fastmcp import Client
from fastmcp.client.transports import StreamableHttpTransport

from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.api.conftest import close_orphan_mcp_streams
from tests.conftest import FakeEmbedder


@pytest.fixture
def app_state(tmp_path: Path) -> Iterator[AppState]:
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "sites.toml",
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    try:
        yield AppState(settings=settings, components=components)
    finally:
        meta.close()
        vector.close()


async def test_get_user_history_through_mcp_mount(app_state: AppState) -> None:
    app = create_app(state=app_state)
    asgi_transport = httpx.ASGITransport(app=app)

    # `StreamableHttpTransport` enters/exits its httpx client itself, so the
    # factory MUST hand out a fresh `AsyncClient` per call rather than a
    # pre-opened one (passing the same instance breaks with
    # "Cannot open a client instance more than once"). The shared
    # `ASGITransport` is safe to reuse — it carries no per-request state.
    def asgi_client_factory(**_: object) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=asgi_transport, base_url="http://test")

    # ASGITransport does not run the ASGI lifespan; drive Starlette's
    # lifespan_context directly so FastMCP's session manager is initialized.
    import gc as _gc

    # See close_orphan_mcp_streams docstring: upstream MCP SSE handlers
    # release `sse_stream_reader` references without calling `.close()`, so
    # any GC cycle between the response finishing and our sweep below
    # finalizes them and emits ResourceWarning. Pausing GC for the
    # duration of the test pins the references in place; we close the
    # orphans by hand and re-enable GC afterwards.
    _gc.disable()
    try:
        async with app.router.lifespan_context(app):
            # Trailing slash is required: Starlette mounts a sub-app whose
            # internal route is `/`, so the live endpoint is `/mcp/`.
            transport = StreamableHttpTransport(
                url="http://test/mcp/",
                httpx_client_factory=asgi_client_factory,
            )
            async with Client(transport) as mcp_client:
                result = await mcp_client.call_tool("get_user_history", {"status": "interested"})
            # Empty fixtures → list_by_status returns []. Assert on shape only.
            assert result.data == []
    finally:
        # `create_app(state=...)` does not own `http_client`; the fixture
        # built it sync, so its async teardown belongs here.
        await app_state.components.http_client.aclose()
        # See tests/api/conftest.py — upstream MCP SSE handlers leave their
        # `sse_stream_reader` end open. Sweep + close here so pytest's
        # `collect_unraisable` hook does not see the resulting ResourceWarning.
        close_orphan_mcp_streams()
        _gc.enable()

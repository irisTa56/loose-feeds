"""HTTP-side tests for the failure / exclusion API (TASK-429 i-j).

Follows the same `app_state` + `client` fixture pattern as
`tests/api/test_routes.py` (own resources, scheduler disabled, ASGI
transport). The fixtures are duplicated rather than shared via conftest
because the suites have different transport needs (this suite never
exercises the submit fetch path with a real mock).
"""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

HTML_BODY = (
    "<!doctype html><html><body><article><h1>Hello</h1>"
    "<p>real article body content for trafilatura to extract</p>"
    "</article></body></html>"
)


def _ok_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=HTML_BODY, headers={"Content-Type": "text/html"})

    return httpx.MockTransport(handler)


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
    http_client = httpx.AsyncClient(transport=_ok_transport())
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    try:
        yield AppState(settings=settings, components=components)
    finally:
        meta.close()
        vector.close()


@pytest.fixture
async def client(app_state: AppState) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(state=app_state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        await app_state.components.http_client.aclose()


async def test_get_failures_lists_both_sections(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """TASK-429 (i): the read endpoint surfaces both failures and exclusions."""
    app_state.components.meta.record_failure("https://example.com/a", "extract")
    app_state.components.meta.add_exclusion("https://example.com/b", "permanent")

    resp = await client.get("/api/failures")
    assert resp.status_code == 200
    data = resp.json()
    assert len(data["failures"]) == 1
    assert data["failures"][0]["canonical_url"] == "https://example.com/a"
    assert data["failures"][0]["last_error"] == "extract"
    assert len(data["exclusions"]) == 1
    assert data["exclusions"][0]["canonical_url"] == "https://example.com/b"
    assert data["exclusions"][0]["reason"] == "permanent"


async def test_post_retry_clears_failure_row(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Retry = clear the row; next tick processes normally."""
    url = "https://example.com/x"
    app_state.components.meta.record_failure(url, "embed")
    resp = await client.post("/api/failures/retry", json={"url": url})
    assert resp.status_code == 204
    assert app_state.components.meta.get_failure(url) is None


async def test_post_exclude_moves_to_exclusion(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Exclude must clear the failure row and add the exclusion row
    (cross-table invariant from `domain/failures.exclude_url`)."""
    url = "https://example.com/x"
    app_state.components.meta.record_failure(url, "embed")
    resp = await client.post(
        "/api/failures/exclude",
        json={"url": url, "reason": "broken redirect"},
    )
    assert resp.status_code == 204
    assert app_state.components.meta.get_failure(url) is None
    assert app_state.components.meta.is_excluded(url) is True


async def test_post_exclude_rejects_empty_reason(client: httpx.AsyncClient) -> None:
    """The audit trail needs a non-empty reason; pydantic rejects with 422."""
    resp = await client.post(
        "/api/failures/exclude",
        json={"url": "https://example.com/x", "reason": ""},
    )
    assert resp.status_code == 422


async def test_post_unexclude_lifts_exclusion(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    url = "https://example.com/x"
    app_state.components.meta.add_exclusion(url, "r")
    resp = await client.post("/api/failures/unexclude", json={"url": url})
    assert resp.status_code == 204
    assert app_state.components.meta.is_excluded(url) is False


async def test_submit_returns_409_for_excluded_url(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """TASK-429 (j) / REQ-410: the existing `POST /api/articles` returns
    409 (not 502) for an excluded URL — distinct from a transient fetch
    failure."""
    from loose_feeds.domain.url import canonicalize

    url = "https://example.com/blocked"
    app_state.components.meta.add_exclusion(canonicalize(url), "operator excluded")

    resp = await client.post("/api/articles", json={"url": url})
    assert resp.status_code == 409
    assert "excluded" in resp.json()["detail"].lower()

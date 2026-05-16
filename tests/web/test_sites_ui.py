"""HTMX UI tests for the /sites page (REQ-007, TASK-024).

Covers the four route handlers (`GET /sites`, `POST /ui/sites/discover`,
`POST /ui/sites`, `POST /ui/sites/{id}/delete`) plus the `_render_error`
helper's reuse of `map_site_error` from `api/sites.py`. The HTMX layer
shares that mapping table with the JSON API (PAT-002), so each domain-
exception branch needs its own end-to-end assertion: if a future change
forks the two mappings, only this file's tests would notice.
"""

from __future__ import annotations

import socket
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
from tests._site_fixtures import (
    discovery_handler,
    patch_dns_to_public_address,
)
from tests.conftest import FakeEmbedder


@pytest.fixture(autouse=True)
def _public_dns(monkeypatch: pytest.MonkeyPatch) -> None:
    patch_dns_to_public_address(monkeypatch)


def _build_state(tmp_path: Path, handler: httpx.MockTransport | None = None) -> AppState:
    sites_toml = tmp_path / "sites.toml"
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    transport = handler or httpx.MockTransport(discovery_handler)
    http_client = httpx.AsyncClient(transport=transport)
    components = Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http_client,
        sites_toml_path=sites_toml,
    )
    return AppState(settings=settings, components=components)


@pytest.fixture
def app_state(tmp_path: Path) -> Iterator[AppState]:
    state = _build_state(tmp_path)
    try:
        yield state
    finally:
        state.components.meta.close()
        state.components.vector.close()


@pytest.fixture
async def client(app_state: AppState) -> AsyncIterator[httpx.AsyncClient]:
    app = create_app(state=app_state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            yield c
    finally:
        await app_state.components.http_client.aclose()


def _error_fragment_rendered(body: str) -> bool:
    """Structural check for the `_discovery_error.html` partial.

    Asserting on the rendered CSS class rather than a free-text message
    keeps the test stable across copy edits to the inline detail string
    (`web/routes.py::ui_sites_add` "invalid input: ..." literal).
    """
    return 'class="error"' in body


async def test_get_sites_page_renders(client: httpx.AsyncClient) -> None:
    resp = await client.get("/sites")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="discovery-result"' in body
    assert 'id="sites-table"' in body
    assert 'name="url"' in body


async def test_ui_discover_renders_candidate_card(client: httpx.AsyncClient) -> None:
    resp = await client.post("/ui/sites/discover", data={"url": "https://example.com/"})
    assert resp.status_code == 200, resp.text
    body = resp.text
    # The candidate card carries an editable id input (REQ-007) and the
    # discovered feed URL.
    assert 'name="id"' in body
    assert "https://example.com/feed.xml" in body


async def test_ui_add_site_returns_row_fragment(client: httpx.AsyncClient) -> None:
    resp = await client.post(
        "/ui/sites",
        data={
            "id": "ex",
            "name": "Example",
            "feed_url": "https://example.com/feed.xml",
        },
    )
    assert resp.status_code == 201, resp.text
    body = resp.text
    assert 'id="site-ex"' in body
    assert "Example" in body


async def test_ui_add_site_invalid_returns_422_fragment(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.post(
        "/ui/sites",
        data={"id": "BAD", "name": "x", "feed_url": "https://example.com/feed.xml"},
    )
    assert resp.status_code == 422
    assert _error_fragment_rendered(resp.text)


async def test_ui_add_site_with_no_url_fields_returns_422_fragment(
    client: httpx.AsyncClient,
) -> None:
    """All three URL form fields (`feed_url`, `index_url`, `article_url_pattern`)
    default to `""` since the candidate template chooses which to populate.
    A POST with none of them populated must be rejected by `SiteEntryInput`'s
    XOR validator, not silently accepted — without this test, a future change
    that drops the validator would surface only as silent zero-URL site rows
    in `sites.toml`.
    """
    resp = await client.post("/ui/sites", data={"id": "naked", "name": "Naked"})
    assert resp.status_code == 422
    assert _error_fragment_rendered(resp.text)


async def test_ui_add_site_duplicate_returns_409_fragment(
    client: httpx.AsyncClient,
) -> None:
    """`SiteAlreadyExistsError` flows through `_render_error` →
    `map_site_error` → 409 + error fragment. This is the HTMX-only side of
    the mapping reuse called out in CLAUDE.md; the JSON API exercises the
    same branch in `tests/api/test_sites_api.py`.
    """
    body = {"id": "dup", "name": "Dup", "feed_url": "https://example.com/feed.xml"}
    await client.post("/ui/sites", data=body)
    resp = await client.post(
        "/ui/sites",
        data={
            "id": "other",
            "name": "Other",
            "feed_url": "https://example.com/feed.xml",
        },
    )
    assert resp.status_code == 409
    assert _error_fragment_rendered(resp.text)


async def test_ui_discover_unreachable_returns_502_fragment(tmp_path: Path) -> None:
    """`UnreachableURLError` from `discover_site` must render the error
    fragment with 502 (the HTMX-side proof that `_render_error` honors
    `map_site_error`'s `DiscoveryError → 502` row)."""

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dead")

    state = _build_state(tmp_path, handler=httpx.MockTransport(boom))
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/ui/sites/discover", data={"url": "https://example.com/"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 502
    assert _error_fragment_rendered(resp.text)


async def test_ui_discover_needs_js_returns_422_fragment(tmp_path: Path) -> None:
    """TASK-327: `DiscoveryRejection(needs_js)` renders the error fragment
    at 422 — NOT the `DiscoveryError → 502` row from `map_site_error`.
    Without the dedicated branch in `ui_sites_discover`, the rejection would
    fall through to `_render_error` and surface as 502, which the operator
    has no way to act on. The JSON-API twin lives in
    `tests/api/test_sites_api.py::test_discover_needs_js_returns_422`.
    """
    html = (
        b"<!doctype html><html><head><title>Empty</title></head>"
        b'<body><a href="/about">About</a></body></html>'
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html, headers={"Content-Type": "text/html"})

    state = _build_state(tmp_path, handler=httpx.MockTransport(handler))
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/ui/sites/discover", data={"url": "https://example.com/"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 422
    assert _error_fragment_rendered(resp.text)
    # Shared `NEEDS_JS_MESSAGE` substring — asserted on both surfaces so a
    # copy-edit drift between the JSON and HTMX rendering paths is caught.
    assert "JavaScript rendering" in resp.text


async def test_ui_discover_no_article_clusters_returns_422_fragment(tmp_path: Path) -> None:
    """HTMX twin of the JSON-API `no_article_clusters` mapping. Without a
    dedicated branch in `ui_sites_discover`, the rejection would fall through
    to `_render_error` and surface as 502, leaving the operator with no
    actionable signal that the URL itself is the problem."""
    nav_links = "".join(
        f'<a href="/{slug}">{slug}</a>'
        for slug in ("developers", "pricing", "hosting", "about", "contact", "careers")
    )
    html = (
        b"<!doctype html><html><head><title>Blog</title></head><body>"
        + nav_links.encode("utf-8")
        + b"</body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html, headers={"Content-Type": "text/html"})

    state = _build_state(tmp_path, handler=httpx.MockTransport(handler))
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/ui/sites/discover", data={"url": "https://example.com/blog"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 422
    assert _error_fragment_rendered(resp.text)
    assert "site navigation" in resp.text


async def test_ui_discover_rejects_private_address(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-001 at the HTMX boundary: `127.0.0.1` → 400 error fragment.
    Pins the `UnsafeURLError → 400` row of `map_site_error` against an
    accidental reorder in `_SITE_ERROR_STATUS`."""

    def real_lookup(host: str, *a: object, **kw: object) -> list:
        if host == "127.0.0.1":
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", real_lookup)
    resp = await client.post("/ui/sites/discover", data={"url": "http://127.0.0.1/feed.xml"})
    assert resp.status_code == 400
    assert _error_fragment_rendered(resp.text)


async def test_ui_delete_site_returns_empty_body(client: httpx.AsyncClient) -> None:
    await client.post(
        "/ui/sites",
        data={
            "id": "tmp",
            "name": "Tmp",
            "feed_url": "https://example.com/feed.xml",
        },
    )
    resp = await client.post("/ui/sites/tmp/delete")
    assert resp.status_code == 200
    assert resp.text == ""


async def test_ui_delete_missing_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.post("/ui/sites/ghost/delete")
    assert resp.status_code == 404


# --- site-health badges (REQ-605, TASK-620 / TASK-621) ---


async def _seed_site(client: httpx.AsyncClient, sid: str = "hsite") -> None:
    resp = await client.post(
        "/ui/sites",
        data={"id": sid, "name": "H", "feed_url": "https://example.com/feed.xml"},
    )
    assert resp.status_code == 201, resp.text


async def test_sites_unfetched_badge_when_no_feed_state(
    client: httpx.AsyncClient,
) -> None:
    await _seed_site(client)
    resp = await client.get("/sites")
    assert resp.status_code == 200
    assert 'class="badge-unfetched"' in resp.text


async def test_sites_dead_badge_at_threshold(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    import time

    now = int(time.time())
    for _ in range(3):
        app_state.components.meta.record_fetch_failure("hsite", now)
    resp = await client.get("/sites")
    # The badge `<span class="badge-…">` carries the state class. The CSS
    # block defines all four class names, so guard against false positives
    # by matching the wrapper, not bare substrings.
    assert 'class="badge-dead"' in resp.text
    assert 'class="badge-healthy"' not in resp.text


async def test_sites_stale_badge_when_last_new_article_old(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    import time

    from loose_feeds.domain.health import STALE_THRESHOLD_SECONDS

    now = int(time.time())
    app_state.components.meta.record_fetch_success("hsite", now)
    app_state.components.meta.record_new_article("hsite", now - STALE_THRESHOLD_SECONDS - 10)
    resp = await client.get("/sites")
    assert 'class="badge-stale"' in resp.text


async def test_sites_healthy_badge_when_fresh(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    import time

    now = int(time.time())
    app_state.components.meta.record_fetch_success("hsite", now)
    app_state.components.meta.record_new_article("hsite", now)
    resp = await client.get("/sites")
    assert 'class="badge-healthy"' in resp.text


async def test_health_detail_returns_fragment(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    app_state.components.meta.record_fetch_success(
        "hsite", now=1_700_000_000, last_entry_published_at=1_699_000_000
    )
    resp = await client.get("/sites/hsite/health-detail")
    assert resp.status_code == 200
    body = resp.text
    assert "last success" in body
    assert "consecutive failures" in body
    assert "last new article" in body
    assert "last entry published" in body


async def test_health_detail_404_for_unknown_site(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.get("/sites/ghost/health-detail")
    assert resp.status_code == 404

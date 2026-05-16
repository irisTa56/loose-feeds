"""HTTP smoke + error-mapping coverage for `/api/sites/*` (REQ-005, TASK-022).

Scope notes:

- Happy-path routes use a single shared `client` fixture wired to the
  `discovery_handler` transport (`tests/_site_fixtures.py`). Failing-transport
  scenarios build a self-contained `AppState` inline — mirroring the
  `tests/api/test_routes.py` convention that fixture-owned HTTP clients are
  not swapped mid-test.
- PAT-004 canonicalization is asserted at this HTTP boundary because the
  `SiteEntryInput.feed_url` validator (where canonicalize is wired) is itself
  the boundary contract; the domain-layer test in
  `tests/domain/test_sites_domain.py` covers the storage side.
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


async def test_get_sites_returns_empty_list(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/sites")
    assert resp.status_code == 200
    assert resp.json() == {"sites": []}


async def test_post_site_creates_and_lists(client: httpx.AsyncClient) -> None:
    body = {"id": "example", "name": "Example", "feed_url": "https://example.com/feed.xml"}
    resp = await client.post("/api/sites", json=body)
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["id"] == "example"
    assert payload["name"] == "Example"
    # `half_life_days` defaults to `SiteEntryInput.half_life_days` (14). The
    # assertion is intentionally exact so an accidental default change in
    # the schema surfaces here as a contract break, not silent drift.
    assert payload["half_life_days"] == 14

    listing = await client.get("/api/sites")
    assert listing.status_code == 200
    assert [s["id"] for s in listing.json()["sites"]] == ["example"]


async def test_post_site_duplicate_id_returns_409(client: httpx.AsyncClient) -> None:
    body = {"id": "dup", "name": "Dup", "feed_url": "https://example.com/feed.xml"}
    r1 = await client.post("/api/sites", json=body)
    assert r1.status_code == 201
    r2 = await client.post(
        "/api/sites",
        json={"id": "dup", "name": "Dup2", "feed_url": "https://example.org/feed.xml"},
    )
    assert r2.status_code == 409


async def test_post_site_canonical_variant_collides(client: httpx.AsyncClient) -> None:
    """PAT-004: a non-canonical `feed_url` variant (trailing slash + `utm_*`)
    must collide with an existing entry at the HTTP boundary.

    The `SiteEntryInput.feed_url` validator runs `canonicalize` before the
    handler reaches `add_site`. If that wiring is ever removed, this test
    fails — the literal-only duplicate test above would not.
    """
    body = {"id": "ex", "name": "Ex", "feed_url": "https://example.com/feed.xml"}
    assert (await client.post("/api/sites", json=body)).status_code == 201
    variant = await client.post(
        "/api/sites",
        json={
            "id": "other",
            "name": "Other",
            "feed_url": "https://example.com/feed.xml/?utm_source=x",
        },
    )
    assert variant.status_code == 409


async def test_post_site_invalid_id_returns_422(client: httpx.AsyncClient) -> None:
    """`SiteEntryInput`'s id regex rejects uppercase — FastAPI surfaces this
    as a 422 without any extra mapping (REQ-005)."""
    resp = await client.post(
        "/api/sites",
        json={"id": "BadID", "name": "x", "feed_url": "https://example.com/feed.xml"},
    )
    assert resp.status_code == 422


async def test_delete_site_round_trip(client: httpx.AsyncClient) -> None:
    await client.post(
        "/api/sites",
        json={"id": "gone", "name": "Gone", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.delete("/api/sites/gone")
    assert resp.status_code == 204
    listing = await client.get("/api/sites")
    assert listing.json() == {"sites": []}


async def test_delete_missing_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.delete("/api/sites/nope")
    assert resp.status_code == 404


async def test_patch_site_updates_editable_fields(client: httpx.AsyncClient) -> None:
    await client.post(
        "/api/sites",
        json={"id": "ed", "name": "Old", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.patch(
        "/api/sites/ed",
        json={"name": "New", "half_life_days": 30, "per_pass_limit": 5},
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["name"] == "New"
    assert body["half_life_days"] == 30
    assert body["per_pass_limit"] == 5


async def test_patch_site_missing_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.patch("/api/sites/ghost", json={"name": "x"})
    assert resp.status_code == 404


async def test_patch_site_rejects_extra_field(client: httpx.AsyncClient) -> None:
    """`SitePatchInput.model_config = extra=forbid` is the contract preventing
    silent drops of url-shaped fields. A typo like `feed_url=...` must surface
    as 422, not be accepted and ignored."""
    await client.post(
        "/api/sites",
        json={"id": "x", "name": "X", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.patch(
        "/api/sites/x",
        json={"feed_url": "https://other.example.com/feed.xml"},
    )
    assert resp.status_code == 422


async def test_patch_site_rejects_invalid_value(client: httpx.AsyncClient) -> None:
    await client.post(
        "/api/sites",
        json={"id": "x", "name": "X", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.patch("/api/sites/x", json={"per_pass_limit": 0})
    assert resp.status_code == 422


async def test_patch_site_rejects_max_index_entries_on_feed_target(
    client: httpx.AsyncClient,
) -> None:
    """REQ-310 PATCH boundary + PAT-002 mapping: `SitePatchShapeError` from
    `update_site` flows through `map_site_error` to HTTP 422. Without the
    mapping entry the exception would land as 500 — pin the wire so a
    refactor of `_SITE_ERROR_STATUS` cannot drop the row silently."""
    await client.post(
        "/api/sites",
        json={"id": "ed", "name": "Ed", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.patch("/api/sites/ed", json={"max_index_entries": 10})
    assert resp.status_code == 422, resp.text
    assert "max_index_entries" in resp.json()["detail"]


async def test_get_site_exposes_max_index_entries_per_shape(
    client: httpx.AsyncClient,
) -> None:
    """REQ-310: `SiteOut.max_index_entries` is `int` on scrape sites
    (defaulted by `_validate_shape`) and `None` on feed sites. This is
    the documented contract; pin it so a future change to the boundary
    cannot silently shift either column."""
    await client.post(
        "/api/sites",
        json={"id": "feedy", "name": "Feedy", "feed_url": "https://example.com/feed.xml"},
    )
    await client.post(
        "/api/sites",
        json={
            "id": "scrapey",
            "name": "Scrapey",
            "index_url": "https://example.com/blog",
            "article_url_pattern": "^/blog/[^/]+/?$",
        },
    )
    sites = (await client.get("/api/sites")).json()["sites"]
    by_id = {s["id"]: s for s in sites}
    assert by_id["feedy"]["max_index_entries"] is None
    assert by_id["scrapey"]["max_index_entries"] == 20


async def test_post_site_scrape_shape_round_trips(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-304 / TASK-314(d): scrape-shape `POST /api/sites` persists all
    three new fields and `load_sites` reads them back as `kind="scrape"`.

    Goes through HTTP all the way to the on-disk `sites.toml` rather than
    asserting in-memory state, because the failure mode this guards against
    (TOML serialization dropping a field) is invisible to in-memory tests.
    """
    from loose_feeds.config.sites import load_sites

    body = {
        "id": "blogsite",
        "name": "Blog Site",
        "index_url": "https://blog.test/posts",
        "article_url_pattern": "^/posts/[^/]+/?$",
        "per_pass_limit": 7,
    }
    resp = await client.post("/api/sites", json=body)
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["index_url"] == "https://blog.test/posts"
    assert payload["article_url_pattern"] == "^/posts/[^/]+/?$"
    assert payload["per_pass_limit"] == 7
    assert payload["feed_url"] == ""

    # Round-trip via the file: a future change to `_render_block` that drops
    # any of these keys must fail here, not silently re-default at next read.
    reloaded = load_sites(app_state.settings.sites_toml_path)
    assert len(reloaded) == 1
    s = reloaded[0]
    assert s.kind == "scrape"
    assert s.index_url == "https://blog.test/posts"
    assert s.article_url_pattern == "^/posts/[^/]+/?$"
    assert s.per_pass_limit == 7
    assert s.feed_url == ""


async def test_post_site_rejects_both_feed_and_scrape(
    client: httpx.AsyncClient,
) -> None:
    """REQ-304: the API must reject ambiguous shapes; the protection lives
    in `SiteEntryInput._validate_shape`, separate from the loader-level
    rejection in `load_sites`."""
    resp = await client.post(
        "/api/sites",
        json={
            "id": "ambig",
            "name": "Ambig",
            "feed_url": "https://x.test/feed.xml",
            "index_url": "https://x.test/blog",
            "article_url_pattern": "^/blog/[^/]+/?$",
        },
    )
    assert resp.status_code == 422


async def test_post_site_rejects_neither_feed_nor_scrape(
    client: httpx.AsyncClient,
) -> None:
    """REQ-304: a payload with neither URL is rejected at the API boundary."""
    resp = await client.post("/api/sites", json={"id": "naked", "name": "Naked"})
    assert resp.status_code == 422


async def test_post_site_rejects_feed_url_with_stray_index_url(
    client: httpx.AsyncClient,
) -> None:
    """A feed-backed payload that also carries `index_url` is rejected: the
    persistence layer (`_render_block`) writes only `feed_url`, so without
    this guard the operator's `index_url` input would round-trip to an
    empty string on the next `load_sites` read — silent data loss masked
    by a 201 response.
    """
    resp = await client.post(
        "/api/sites",
        json={
            "id": "stray",
            "name": "Stray",
            "feed_url": "https://x.test/feed.xml",
            "index_url": "https://x.test/blog",
        },
    )
    assert resp.status_code == 422


async def test_post_site_rejects_invalid_pattern(client: httpx.AsyncClient) -> None:
    """An unparseable `article_url_pattern` fails fast at the API rather
    than at first ingest."""
    resp = await client.post(
        "/api/sites",
        json={
            "id": "badre",
            "name": "BadRE",
            "index_url": "https://x.test/blog",
            "article_url_pattern": "[unclosed",
        },
    )
    assert resp.status_code == 422


async def test_discover_returns_candidates(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/sites/discover", json={"url": "https://example.com/"})
    assert resp.status_code == 200, resp.text
    payload = resp.json()
    assert payload["source_url"].startswith("https://example.com/")
    assert len(payload["candidates"]) == 1
    cand = payload["candidates"][0]
    assert cand["feed_type"] == "rss"
    assert cand["entry_count"] == 1


async def test_discover_unreachable_returns_502(tmp_path: Path) -> None:
    """A connection failure surfaces as 502 via `UnreachableURLError`.

    Self-contained `AppState` rather than mutating `app_state.components.http_client`
    — the existing suite (`tests/api/test_routes.py::test_submit_returns_502_on_submit_error`)
    establishes this as the convention for failing-transport tests.
    """

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dead")

    state = _build_state(tmp_path, handler=httpx.MockTransport(boom))
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/sites/discover", json={"url": "https://example.com/"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 502
    assert "discovery failed" in resp.json()["detail"]


async def test_discover_needs_js_returns_422(tmp_path: Path) -> None:
    """TASK-309: a site whose index returns HTML with no qualifying article
    cluster surfaces as 422 with the `needs_js_rendering` body shape. The
    domain-layer raise is tested in `tests/domain/test_discover.py`; this
    test pins the JSON-API mapping so a future change to `map_site_error`
    or the `DiscoveryRejection` branch cannot silently regress the public
    contract (PAT-002).
    """
    # HTML body with too few in-host `<a>` links — the cluster algorithm
    # rejects it and `discover_site` raises `DiscoveryRejection("needs_js")`.
    html = (
        b"<!doctype html><html><head><title>Empty</title></head>"
        b'<body><a href="/about">About</a><a href="/contact">Contact</a></body></html>'
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=html, headers={"Content-Type": "text/html"})

    state = _build_state(tmp_path, handler=httpx.MockTransport(handler))
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/sites/discover", json={"url": "https://example.com/"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "needs_js_rendering"
    # The message string is the shared `NEEDS_JS_MESSAGE` constant; assert on
    # a stable substring rather than the full string so a copy-edit to the
    # canonical message does not silently break this test — but does still
    # surface in the HTMX twin (`tests/web/test_sites_ui.py`) where the same
    # substring is asserted, catching drift across the two surfaces.
    assert "JavaScript rendering" in detail["message"]


async def test_discover_no_article_clusters_returns_422(tmp_path: Path) -> None:
    """A page whose only qualifying cluster looks navigation-shaped
    (site-wide `/<slug>` nav, sibling of the user's `/blog` URL) surfaces
    as 422 with a distinct `no_article_clusters` body — NOT
    `needs_js_rendering`, which would mislead the operator about the
    cause. Pins the JSON-API contract for the new reason."""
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
            resp = await c.post("/api/sites/discover", json={"url": "https://example.com/blog"})
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()
    assert resp.status_code == 422
    detail = resp.json()["detail"]
    assert detail["error"] == "no_article_clusters"
    assert "site navigation" in detail["message"]


async def test_discover_rejects_private_address(
    client: httpx.AsyncClient,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC-001 at the HTTP boundary: `127.0.0.1` must be refused with 400.

    The autouse `_public_dns` would mask the guard — override locally so
    `127.0.0.1` resolves to itself.
    """

    def real_lookup(host: str, *a: object, **kw: object) -> list:
        if host == "127.0.0.1":
            return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("127.0.0.1", 0))]
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", ("93.184.216.34", 0))]

    monkeypatch.setattr(socket, "getaddrinfo", real_lookup)
    resp = await client.post("/api/sites/discover", json={"url": "http://127.0.0.1/feed.xml"})
    assert resp.status_code == 400

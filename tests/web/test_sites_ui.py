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


async def test_sites_page_omits_exclusions_badge(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Even when the exclusion list is non-empty, the Sites nav must NOT
    surface an `excluded` count badge. Operator-flagged as noise: an
    excluded URL is a permanent operator-decided state, not something to
    re-notify about. Pinning here so a future template edit that copies
    the failures-badge pattern for exclusions is caught."""
    components = app_state.components
    components.meta.add_exclusion("https://example.com/excluded", "noisy")

    resp = await client.get("/sites")
    assert resp.status_code == 200
    body = resp.text
    assert "excluded" not in body.lower()


async def test_discover_form_wires_error_target(client: httpx.AsyncClient) -> None:
    """htmx 1.x skips swap on non-2xx by default, so the server-side error
    fragments emitted by `ui_sites_discover` (502 / 422 / 400) would be
    silently dropped unless the form opts into the response-targets
    extension via `hx-target-error`. The companion candidate (add) form in
    `_candidates.html` already does this with `find .candidate-error`;
    without this attribute on the discover form, every discover-error test
    asserts a server response that the operator never actually sees.
    """
    resp = await client.get("/sites")
    assert resp.status_code == 200
    body = resp.text
    assert 'hx-target-error="#discovery-result"' in body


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
    # REQ-911 follow-up: `needs_js` is the prototype "try the browser"
    # case, so the rendered fragment MUST offer a Retry-with-browser
    # button. Without it the operator is stranded on a useful-looking
    # error message with no in-UI recovery path.
    assert "Retry with browser" in resp.text
    assert 'name="use_browser"' in resp.text
    assert 'value="https://example.com/"' in resp.text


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
    # `no_article_clusters` is NOT retry-worthy with the browser — same
    # cluster analysis would reject identically — so the Retry button
    # must NOT appear. Pins the counterpart of the `needs_js` test
    # above; without this assertion the retry CTA could leak into
    # operator-correctable-URL failures and waste Chromium time.
    assert "Retry with browser" not in resp.text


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
    # SSRF refusal MUST NOT offer a browser retry — switching transports
    # would not make a private-IP target safe. Pins the per-failure-shape
    # retry policy in `_render_discover_error`.
    assert "Retry with browser" not in resp.text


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


async def test_ui_sites_edit_form_renders(client: httpx.AsyncClient) -> None:
    await client.post(
        "/ui/sites",
        data={"id": "e1", "name": "E1", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.get("/sites/e1/edit")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="site-e1"' in body
    assert 'name="name"' in body
    assert 'name="half_life_days"' in body
    assert 'name="per_pass_limit"' in body


async def test_ui_sites_edit_form_404(client: httpx.AsyncClient) -> None:
    resp = await client.get("/sites/ghost/edit")
    assert resp.status_code == 404


async def test_ui_sites_row_renders_for_cancel(client: httpx.AsyncClient) -> None:
    await client.post(
        "/ui/sites",
        data={"id": "e1", "name": "E1", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.get("/sites/e1/row")
    assert resp.status_code == 200
    body = resp.text
    assert 'id="site-e1"' in body
    # Cancel-rendered fragment is the read-only row, not the edit form.
    assert 'name="name"' not in body


async def test_ui_sites_edit_submit_returns_updated_row(
    client: httpx.AsyncClient,
) -> None:
    await client.post(
        "/ui/sites",
        data={"id": "e1", "name": "E1", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.post(
        "/ui/sites/e1/edit",
        data={"name": "Renamed", "half_life_days": "21", "per_pass_limit": "5"},
    )
    assert resp.status_code == 200, resp.text
    body = resp.text
    assert 'id="site-e1"' in body
    assert "Renamed" in body
    assert "half-life 21d" in body


async def test_ui_sites_edit_submit_invalid_preserves_form(
    client: httpx.AsyncClient,
) -> None:
    """A 422 must re-render the edit form itself (with an inline error and
    the operator's in-flight values), NOT replace the row with a bare
    error fragment. The previous implementation returned
    `_discovery_error.html` into the form's own `outerHTML` target, which
    destroyed the form on successful swap and silently dropped on htmx 1.x
    default skip-swap-on-4xx. The structural fix is asserted on three axes
    so a regression to "return error fragment" or "return success template"
    is caught:
    """
    await client.post(
        "/ui/sites",
        data={"id": "e1", "name": "E1", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.post(
        "/ui/sites/e1/edit",
        data={"name": "Renamed", "half_life_days": "14", "per_pass_limit": "0"},
    )
    assert resp.status_code == 422
    body = resp.text
    # 1. The form itself is in the response, not a bare error fragment.
    assert 'name="name"' in body
    assert 'id="site-e1"' in body
    # 2. The operator's in-flight value survives so they can correct it
    # without re-typing every field.
    assert 'value="Renamed"' in body
    # 3. The error message is visible inline.
    assert _error_fragment_rendered(body)
    # 4. `hx-target-422` on the form makes the response-targets extension
    # swap this 422 into the form itself — without it, htmx 1.x silently
    # ignores the response and the operator sees nothing.
    assert "hx-target-422" in body


async def test_ui_sites_edit_blank_input_is_no_change(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Blank `per_pass_limit` input means 'do not change this field' — NOT
    'coerce to whatever the input defaulted to'. Pins the defensive
    behavior added for REQ-305 (None-as-unlimited semantic): if a future
    code path lands an on-disk `per_pass_limit=None`, the edit form must
    not silently round-trip it to an int because the operator clicked Save
    without touching that input. Today the operator-reachable case is just
    'edited name only' — the blank-pass-through contract is what protects
    the future case.
    """
    await client.post(
        "/ui/sites",
        data={
            "id": "k1",
            "name": "K1",
            "feed_url": "https://example.com/feed.xml",
            # per_pass_limit defaults to 20 on the API side
        },
    )
    sites_toml = app_state.settings.sites_toml_path
    assert sites_toml is not None
    before = sites_toml.read_text(encoding="utf-8")
    assert "per_pass_limit = 20" in before

    resp = await client.post(
        "/ui/sites/k1/edit",
        data={"name": "Renamed", "half_life_days": "14", "per_pass_limit": ""},
    )
    assert resp.status_code == 200, resp.text
    after = sites_toml.read_text(encoding="utf-8")
    # The line is still there with its prior value — Save did not omit nor
    # rewrite it.
    assert "per_pass_limit = 20" in after
    # And the field the operator did edit is applied.
    assert 'name = "Renamed"' in after


async def test_ui_sites_edit_form_renders_placeholder_hint(
    client: httpx.AsyncClient,
) -> None:
    """The edit form input for `per_pass_limit` carries the `(unchanged)`
    placeholder — the visible signal to the operator that blank means
    'do not change this field', which pairs with the
    `test_ui_sites_edit_blank_input_is_no_change` server-side contract.
    Without the placeholder, the blank-as-no-change semantic is invisible
    UI and the operator might leave a blank field thinking it means
    'unlimited' or '0'.
    """
    await client.post(
        "/ui/sites",
        data={"id": "p1", "name": "P1", "feed_url": "https://example.com/feed.xml"},
    )
    resp = await client.get("/sites/p1/edit")
    assert resp.status_code == 200
    assert 'placeholder="(unchanged)"' in resp.text


async def test_ui_sites_edit_submit_missing_returns_404(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.post(
        "/ui/sites/ghost/edit",
        data={"name": "x", "half_life_days": "14", "per_pass_limit": "5"},
    )
    assert resp.status_code == 404


async def test_ui_sites_edit_form_shows_max_index_only_for_scrape(
    client: httpx.AsyncClient,
) -> None:
    """REQ-310: the `max_index_entries` cap is meaningful only for scrape
    sites (`fetch_scrape` reads it; the RSS path doesn't). Surfacing it on a
    feed-site edit form would be a UI lie — pin the gating so a refactor of
    `_site_edit_row.html` cannot silently leak the field onto feed rows."""
    await client.post(
        "/ui/sites",
        data={"id": "feed1", "name": "Feed", "feed_url": "https://example.com/feed.xml"},
    )
    await client.post(
        "/ui/sites",
        data={
            "id": "scrape1",
            "name": "Scrape",
            "index_url": "https://example.com/blog",
            "article_url_pattern": "^/blog/[^/]+/?$",
        },
    )

    feed_form = (await client.get("/sites/feed1/edit")).text
    assert 'name="max_index_entries"' not in feed_form

    scrape_form = (await client.get("/sites/scrape1/edit")).text
    assert 'name="max_index_entries"' in scrape_form


async def test_ui_sites_edit_submit_applies_max_index_entries(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """End-to-end: the form value flows through `SitePatchInput` →
    `update_site` → `sites.toml`. Symmetric with the `per_pass_limit`
    submit test so future re-routing of the form fields can't silently
    drop the scrape-side cap."""
    await client.post(
        "/ui/sites",
        data={
            "id": "s1",
            "name": "S1",
            "index_url": "https://example.com/blog",
            "article_url_pattern": "^/blog/[^/]+/?$",
        },
    )
    resp = await client.post(
        "/ui/sites/s1/edit",
        data={
            "name": "S1",
            "half_life_days": "14",
            "per_pass_limit": "",
            "max_index_entries": "7",
        },
    )
    assert resp.status_code == 200, resp.text
    sites_toml = app_state.settings.sites_toml_path
    assert sites_toml is not None
    after = sites_toml.read_text(encoding="utf-8")
    assert "max_index_entries = 7" in after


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
    # State class is the trailing token of `class="badge-health badge-…"`.
    assert 'badge-unfetched"' in resp.text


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
    assert 'badge-dead"' in resp.text
    # Match the class-attr token, not the bare substring — `.badge-healthy`
    # always appears in the inline `<style>` block as a CSS selector.
    assert 'badge-healthy"' not in resp.text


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
    assert 'badge-stale"' in resp.text


async def test_sites_healthy_badge_when_fresh(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    import time

    now = int(time.time())
    app_state.components.meta.record_fetch_success("hsite", now)
    app_state.components.meta.record_new_article("hsite", now)
    resp = await client.get("/sites")
    assert 'badge-healthy"' in resp.text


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


async def test_health_detail_includes_per_status_counts(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await _seed_site(client)
    meta = app_state.components.meta
    # Two pending from this site, one interested from this site, one pending
    # from a different source — only this site's rows must be counted.
    meta.insert_article(
        id="a1", canonical_url="https://example.com/a1", status="pending", source_id="hsite"
    )
    meta.insert_article(
        id="a2", canonical_url="https://example.com/a2", status="pending", source_id="hsite"
    )
    meta.insert_article(
        id="a3", canonical_url="https://example.com/a3", status="interested", source_id="hsite"
    )
    # Diversify foreign-source statuses so every zero-count assertion below
    # is a real boundary check on the WHERE clause, not coincidence: if the
    # source filter regressed, `rejected` and `recommended` would each pick
    # up the stray row.
    meta.insert_article(
        id="a4", canonical_url="https://example.com/a4", status="rejected", source_id="other"
    )
    meta.insert_article(
        id="a5",
        canonical_url="https://example.com/a5",
        status="recommended",
        source_id="other",
    )
    resp = await client.get("/sites/hsite/health-detail")
    assert resp.status_code == 200
    body = resp.text
    # Each status appears with its count in a <dt>/<dd> pair. Asserting on
    # adjacent substrings rather than a regex keeps the failure message
    # readable when the template layout shifts.
    assert "<dt>pending</dt><dd>2</dd>" in body
    assert "<dt>recommended</dt><dd>0</dd>" in body
    assert "<dt>interested</dt><dd>1</dd>" in body
    assert "<dt>rejected</dt><dd>0</dd>" in body


async def test_health_detail_404_for_unknown_site(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.get("/sites/ghost/health-detail")
    assert resp.status_code == 404


async def _seed_three_sites(client: httpx.AsyncClient) -> None:
    """Three sites added in order: zulu, alpha, mike — names chosen so
    'registration order' and 'name order' diverge and the sort assertions
    cannot accidentally pass both ways."""
    for sid, name in (("s1", "Zulu"), ("s2", "alpha"), ("s3", "Mike")):
        resp = await client.post(
            "/ui/sites",
            data={"id": sid, "name": name, "feed_url": f"https://{sid}.example.com/feed.xml"},
        )
        assert resp.status_code == 201, resp.text


def _site_id_order(body: str) -> list[str]:
    """Return ids in DOM order by scanning for `id="site-..."` markers."""
    import re

    return re.findall(r'id="site-([^"]+)"', body)


async def test_sites_sort_default_is_registration_order(
    client: httpx.AsyncClient,
) -> None:
    await _seed_three_sites(client)
    resp = await client.get("/sites")
    assert resp.status_code == 200
    assert _site_id_order(resp.text) == ["s1", "s2", "s3"]


async def test_sites_sort_registered_desc_reverses(client: httpx.AsyncClient) -> None:
    await _seed_three_sites(client)
    resp = await client.get("/sites?sort=registered_desc")
    assert resp.status_code == 200
    assert _site_id_order(resp.text) == ["s3", "s2", "s1"]


async def test_sites_sort_name_asc_is_case_insensitive(
    client: httpx.AsyncClient,
) -> None:
    """`alpha` (lowercase) must precede `Mike` and `Zulu` despite ASCII
    ordering putting uppercase first. Pins the `casefold` choice."""
    await _seed_three_sites(client)
    resp = await client.get("/sites?sort=name_asc")
    assert resp.status_code == 200
    assert _site_id_order(resp.text) == ["s2", "s3", "s1"]


async def test_sites_sort_invalid_value_returns_422(client: httpx.AsyncClient) -> None:
    """`SiteSort` is a `Literal`, so FastAPI must reject unknown values at
    the boundary rather than silently coercing to the default."""
    resp = await client.get("/sites?sort=bogus")
    assert resp.status_code == 422


async def test_sites_sort_selected_option_echoes_current(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.get("/sites?sort=name_asc")
    assert resp.status_code == 200
    # The selected attribute must be on the option matching the request.
    assert 'value="name_asc" selected' in resp.text


async def test_health_badge_is_a_button_with_aria(client: httpx.AsyncClient) -> None:
    """Replacing the htmx-driven `<span>` with a `<button>` is what gives
    the toggle keyboard accessibility — if a future change reverts to a
    span, this test fails before users discover the regression."""
    await _seed_three_sites(client)
    resp = await client.get("/sites")
    body = resp.text
    assert '<button type="button"' in body
    assert 'class="badge-health' in body
    assert 'aria-controls="health-detail-s1"' in body
    assert 'aria-expanded="false"' in body


async def test_health_badge_onclick_attribute_is_well_formed(
    client: httpx.AsyncClient,
) -> None:
    """Regression: interpolating the site id directly into the `onclick`
    JS string (even via `tojson`) breaks the attribute because `tojson`
    emits `"…"` which closes `onclick="…"` early — the click handler then
    silently never fires. The id must flow through `data-site-id` and the
    handler must read it from the element. This test pins both ends.
    """
    await _seed_three_sites(client)
    resp = await client.get("/sites")
    body = resp.text
    # The attribute carries the id, not the JS string.
    assert 'data-site-id="s1"' in body
    # The onclick must be a bare function call — no string literals inside.
    # `"` or `'` between `onclick="` and its closing `"` would be the bug.
    import re

    onclick_attrs = re.findall(r'onclick="([^"]*)"', body)
    assert any(attr == "toggleHealthDetail(this)" for attr in onclick_attrs), onclick_attrs

"""HTMX UI smoke tests for the /failures page (TASK-430).

Pin: (a) the page renders both sections; (b) Retry / Exclude / Unexclude
mutate the underlying store; (c) the /sites badge reflects current counts.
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
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http_client,
        sites_toml_path=tmp_path / "sites.toml",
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


async def test_failures_page_renders_both_sections(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    app_state.components.meta.record_failure("https://example.com/fail", "extract")
    app_state.components.meta.add_exclusion("https://example.com/excl", "permanent")
    resp = await client.get("/failures")
    assert resp.status_code == 200
    body = resp.text
    assert "https://example.com/fail" in body
    assert "https://example.com/excl" in body
    assert "Retry" in body
    assert "Exclude" in body
    assert "Unexclude" in body


async def test_failures_page_shows_empty_state(client: httpx.AsyncClient) -> None:
    resp = await client.get("/failures")
    assert resp.status_code == 200
    assert "No failures." in resp.text
    assert "No exclusions." in resp.text


async def test_ui_retry_clears_failure(client: httpx.AsyncClient, app_state: AppState) -> None:
    url = "https://example.com/x"
    app_state.components.meta.record_failure(url, "embed")
    resp = await client.post(
        "/ui/failures/retry",
        data={"url": url},
    )
    assert resp.status_code == 200
    assert resp.text == ""  # row removed
    assert app_state.components.meta.get_failure(url) is None


async def test_ui_exclude_moves_to_exclusions(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    url = "https://example.com/x"
    app_state.components.meta.record_failure(url, "embed")
    resp = await client.post(
        "/ui/failures/exclude",
        data={"url": url, "reason": "broken"},
    )
    assert resp.status_code == 200
    assert app_state.components.meta.get_failure(url) is None
    assert app_state.components.meta.is_excluded(url) is True


async def test_ui_unexclude_lifts_exclusion(client: httpx.AsyncClient, app_state: AppState) -> None:
    url = "https://example.com/x"
    app_state.components.meta.add_exclusion(url, "r")
    resp = await client.post(
        "/ui/failures/unexclude",
        data={"url": url},
    )
    assert resp.status_code == 200
    assert app_state.components.meta.is_excluded(url) is False


async def test_sites_page_shows_failure_badge(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-407: /sites surfaces a failure-count badge linking to /failures.

    Exclusions are intentionally NOT surfaced here — operator-decided
    permanent exclusions are not a state the operator needs to be
    re-notified about (the badge was flagged as noise). Pinned by the
    sibling `test_sites_page_omits_exclusions_badge` in `test_sites_ui.py`;
    this test only covers the failure side."""
    # Empty state: no badge.
    resp = await client.get("/sites")
    assert resp.status_code == 200
    assert 'class="badge"' not in resp.text
    assert 'href="/failures"' in resp.text

    # Failure rows surface a count badge; exclusion rows do not.
    app_state.components.meta.record_failure("https://example.com/a", "extract")
    app_state.components.meta.add_exclusion("https://example.com/b", "r")
    resp = await client.get("/sites")
    assert 'class="badge"' in resp.text
    assert "1" in resp.text  # failure count
    assert "excluded" not in resp.text.lower()

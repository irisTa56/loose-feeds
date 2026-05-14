"""HTMX UI smoke tests for the /anchors page (TASK-719).

Pins the empty-state ⇔ populated transition both ways: adding the first
anchor must hide "No anchors yet." and deleting the last anchor must
restore it, without a manual reload.
"""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import numpy as np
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


async def test_anchors_page_renders_empty_state(client: httpx.AsyncClient) -> None:
    resp = await client.get("/anchors")
    assert resp.status_code == 200
    body = resp.text
    assert "Anchors" in body
    assert "No anchors yet." in body
    # The add form must carry the htmx attributes the page contract depends on.
    assert 'hx-post="/ui/anchors"' in body
    assert 'hx-target="#anchors-section"' in body


async def test_anchors_page_renders_seeded_rows(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    embedder = app_state.components.embedder
    for text in ("kubernetes CVEs", "rust async runtimes"):
        vec = np.asarray(embedder.embed_query([text])[0], dtype=np.float32).tobytes()
        app_state.components.meta.add_anchor(
            text=text,
            embedding=vec,
            embedding_dim=embedder.dim,
            created_at=1_700_000_000,
        )

    resp = await client.get("/anchors")
    assert resp.status_code == 200
    body = resp.text
    assert "kubernetes CVEs" in body
    assert "rust async runtimes" in body
    # `hx-target="#anchors-section"` is shared by add and delete so the
    # section re-renders as a single fragment in both directions.
    assert 'hx-delete="/ui/anchors/1"' in body
    assert 'hx-delete="/ui/anchors/2"' in body
    assert "No anchors yet." not in body


async def test_ui_anchors_add_replaces_empty_marker(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # Adding the first anchor must NOT leave "No anchors yet." next to the
    # new row. The section re-renders so the empty marker is gone outright.
    resp = await client.post("/ui/anchors", data={"text": "supply-chain advisories"})
    assert resp.status_code == 201, resp.text
    body = resp.text
    assert "supply-chain advisories" in body
    assert "No anchors yet." not in body
    assert 'id="anchors-section"' in body
    assert app_state.components.meta.list_anchors()[0].text == "supply-chain advisories"


async def test_ui_anchors_delete_restores_empty_marker(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # Symmetric to the add case: deleting the last row must restore the
    # empty marker in the same fragment.
    add = await client.post("/ui/anchors", data={"text": "ephemeral"})
    assert add.status_code == 201
    [anchor] = app_state.components.meta.list_anchors()
    resp = await client.delete(f"/ui/anchors/{anchor.id}")
    assert resp.status_code == 200
    body = resp.text
    assert "No anchors yet." in body
    assert "ephemeral" not in body
    assert app_state.components.meta.list_anchors() == []


async def test_ui_anchors_add_strips_whitespace(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # The HTMX-side half of the JSON-vs-HTMX parity: both surfaces normalize
    # before insert, so a padded form post cannot create a row distinct from
    # the un-padded one.
    r1 = await client.post("/ui/anchors", data={"text": "  k8s  "})
    assert r1.status_code == 201
    [stored] = app_state.components.meta.list_anchors()
    assert stored.text == "k8s"
    r2 = await client.post("/ui/anchors", data={"text": "k8s"})
    assert r2.status_code == 409


async def test_ui_anchors_add_whitespace_only_rejected(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    resp = await client.post("/ui/anchors", data={"text": "   "})
    assert resp.status_code == 422
    assert app_state.components.meta.list_anchors() == []


async def test_ui_anchors_add_duplicate_returns_409(client: httpx.AsyncClient) -> None:
    r1 = await client.post("/ui/anchors", data={"text": "dup"})
    assert r1.status_code == 201
    r2 = await client.post("/ui/anchors", data={"text": "dup"})
    assert r2.status_code == 409


async def test_ui_anchors_delete_unknown_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.delete("/ui/anchors/9999")
    assert resp.status_code == 404

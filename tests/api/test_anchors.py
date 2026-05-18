"""HTTP coverage for `/api/anchors` CRUD (REQ-708, TASK-718).

Pins the load-bearing branches the 80% coverage floor would otherwise let
slip: cache-invalidation correctness on success / 404 / 409, the JSON
projection excluding the embedding blob, and the embedding round-trip
fidelity (so a dtype regression cannot silently corrupt the floor's vector
math).
"""

from __future__ import annotations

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


def _build_state(tmp_path: Path) -> AppState:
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
        sites_toml_path=settings.sites_toml_path,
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


async def test_get_anchors_empty(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/anchors")
    assert resp.status_code == 200
    assert resp.json() == {"anchors": []}


async def test_post_anchor_happy_path(client: httpx.AsyncClient, app_state: AppState) -> None:
    resp = await client.post("/api/anchors", json={"text": "kubernetes CVEs"})
    assert resp.status_code == 201, resp.text
    payload = resp.json()
    assert payload["text"] == "kubernetes CVEs"
    assert isinstance(payload["id"], int)
    assert isinstance(payload["created_at"], int)
    # Embedding bytes must not bleed into the JSON projection.
    assert "embedding" not in payload
    assert "embedding_dim" not in payload

    stored = app_state.components.meta.list_anchors()
    assert len(stored) == 1
    assert stored[0].embedding_dim == FakeEmbedder.dim
    assert len(stored[0].embedding) == FakeEmbedder.dim * 4


async def test_post_anchor_embedding_round_trips(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Stored bytes decode back to the same vector `embed_query` produced.

    Guards against a dtype regression (e.g. float64) that would pass the
    length check but silently change the vector the prefilter floor sees.
    """
    text = "rust async runtimes"
    resp = await client.post("/api/anchors", json={"text": text})
    assert resp.status_code == 201
    [stored] = app_state.components.meta.list_anchors()
    decoded = np.frombuffer(stored.embedding, dtype=np.float32)
    expected = np.asarray(app_state.components.embedder.embed_query([text])[0], dtype=np.float32)
    assert decoded.shape == expected.shape
    assert np.allclose(decoded, expected)


async def test_post_anchor_duplicate_returns_409(client: httpx.AsyncClient) -> None:
    r1 = await client.post("/api/anchors", json={"text": "dup"})
    assert r1.status_code == 201
    r2 = await client.post("/api/anchors", json={"text": "dup"})
    assert r2.status_code == 409


async def test_post_anchor_empty_text_rejected(client: httpx.AsyncClient) -> None:
    # Schema-level `min_length=1` catches the truly-empty case.
    resp = await client.post("/api/anchors", json={"text": ""})
    assert resp.status_code == 422


async def test_post_anchor_whitespace_only_rejected(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # Whitespace-only slips past `min_length` and is caught by the domain
    # normalizer; the surface contract is identical to empty.
    resp = await client.post("/api/anchors", json={"text": "   "})
    assert resp.status_code == 422
    assert app_state.components.meta.list_anchors() == []


async def test_post_anchor_strips_surrounding_whitespace(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # Pads should not produce a row distinct from the un-padded form. This is
    # the JSON-side half of the policy parity proved against the HTMX surface.
    r1 = await client.post("/api/anchors", json={"text": "  k8s  "})
    assert r1.status_code == 201
    r2 = await client.post("/api/anchors", json={"text": "k8s"})
    assert r2.status_code == 409
    [stored] = app_state.components.meta.list_anchors()
    assert stored.text == "k8s"


async def test_delete_anchor_removes_row(client: httpx.AsyncClient, app_state: AppState) -> None:
    created = await client.post("/api/anchors", json={"text": "to-delete"})
    anchor_id = created.json()["id"]
    resp = await client.delete(f"/api/anchors/{anchor_id}")
    assert resp.status_code == 204
    assert app_state.components.meta.list_anchors() == []


async def test_delete_anchor_unknown_id_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.delete("/api/anchors/9999")
    assert resp.status_code == 404


async def test_anchor_cache_invalidated_on_add(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # Prime the cache while empty so the POST has something to invalidate.
    assert app_state.components.get_anchors() == []
    resp = await client.post("/api/anchors", json={"text": "fresh"})
    assert resp.status_code == 201
    refreshed = app_state.components.get_anchors()
    assert [a.text for a, _vec in refreshed] == ["fresh"]


async def test_anchor_cache_invalidated_on_delete(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    created = await client.post("/api/anchors", json={"text": "doomed"})
    # Prime the cache so the DELETE has stale state to invalidate.
    assert [a.text for a, _vec in app_state.components.get_anchors()] == ["doomed"]
    resp = await client.delete(f"/api/anchors/{created.json()['id']}")
    assert resp.status_code == 204
    assert app_state.components.get_anchors() == []


async def test_anchor_cache_untouched_on_409(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    # The invariant the implementation depends on: invalidate iff mutation
    # succeeded. A duplicate POST raises before any write — the cache stays.
    await client.post("/api/anchors", json={"text": "stable"})
    cached = app_state.components.get_anchors()
    assert len(cached) == 1
    dup = await client.post("/api/anchors", json={"text": "stable"})
    assert dup.status_code == 409
    # Same object identity proves no invalidate-then-reload happened.
    assert app_state.components.get_anchors() is cached


async def test_anchor_cache_untouched_on_404(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    await client.post("/api/anchors", json={"text": "kept"})
    cached = app_state.components.get_anchors()
    resp = await client.delete("/api/anchors/9999")
    assert resp.status_code == 404
    assert app_state.components.get_anchors() is cached


async def test_post_anchor_at_cap_returns_409(
    client: httpx.AsyncClient, app_state: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-1010: `AnchorLimitExceededError` maps to HTTP 409 with a detail
    string mentioning the limit. Override `MAX_ANCHORS` to a small value so
    the test does not need 100 rows. Patching the symbol at the module
    `domain.anchors` reads its constant at call time (`max_anchors=MAX_ANCHORS`
    is bound inside the function body, not as a default)."""
    from loose_feeds.domain import anchors as anchors_module

    monkeypatch.setattr(anchors_module, "MAX_ANCHORS", 2)
    for i in range(2):
        r = await client.post("/api/anchors", json={"text": f"t{i}"})
        assert r.status_code == 201, r.text
    full = await client.post("/api/anchors", json={"text": "overflow"})
    assert full.status_code == 409
    assert "limit" in full.json()["detail"].lower()
    # Cache should not have been invalidated on the rejected insert.
    assert len(app_state.components.meta.list_anchors()) == 2


async def test_anchor_cache_untouched_on_limit(
    client: httpx.AsyncClient, app_state: AppState, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-1004: `AnchorLimitExceededError` MUST NOT invalidate the anchor
    cache. The store raises before any successful write, so the cached
    snapshot stays identical (same object identity)."""
    from loose_feeds.domain import anchors as anchors_module

    monkeypatch.setattr(anchors_module, "MAX_ANCHORS", 1)
    await client.post("/api/anchors", json={"text": "first"})
    cached = app_state.components.get_anchors()
    rejected = await client.post("/api/anchors", json={"text": "second"})
    assert rejected.status_code == 409
    assert app_state.components.get_anchors() is cached

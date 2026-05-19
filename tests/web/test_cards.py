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


async def test_index_renders_only_recommended(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    app_state.components.meta.insert_article(
        id="a" * 32,
        canonical_url="https://example.com/a",
        status="pending",
        title="Pending Title",
    )
    app_state.components.meta.insert_article(
        id="b" * 32,
        canonical_url="https://example.com/b",
        status="recommended",
        title="Rec Title",
    )
    resp = await client.get("/")
    assert resp.status_code == 200
    body = resp.text
    assert "Rec Title" in body
    assert "Pending Title" not in body
    assert f"card-{'b' * 32}" in body


async def test_index_renders_two_action_buttons(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-004: each recommended card renders exactly the two-button signal
    UI (`Interested` / `Not interested`) and no leftover `Read` / `Stock`
    buttons from the pre-refactor three-button layout."""
    aid = "b" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/b", status="recommended", title="Rec"
    )
    resp = await client.get("/")
    body = resp.text
    assert body.count(f"/ui/articles/{aid}/interested") == 1
    assert body.count(f"/ui/articles/{aid}/rejected") == 1
    assert ">Interested<" in body
    assert ">Not interested<" in body
    assert ">Read<" not in body
    assert ">Stock<" not in body
    assert f"/ui/articles/{aid}/read" not in body
    assert f"/ui/articles/{aid}/stock" not in body


async def test_action_transitions_state(client: httpx.AsyncClient, app_state: AppState) -> None:
    aid = "c" * 32
    app_state.components.meta.insert_article(
        id=aid,
        canonical_url="https://example.com/c",
        status="recommended",
        title="X",
    )
    resp = await client.post(f"/ui/articles/{aid}/interested")
    assert resp.status_code == 200
    art = app_state.components.meta.get_article(aid)
    assert art is not None and art.status == "interested"


async def test_unknown_action_404(client: httpx.AsyncClient, app_state: AppState) -> None:
    aid = "d" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/d", status="recommended"
    )
    resp = await client.post(f"/ui/articles/{aid}/explode")
    assert resp.status_code == 404


async def test_ui_reject_writes_user_not_interested(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-1307 / TASK-1343 (UI mirror): the HTMX reject button writes the
    server-side `USER_NOT_INTERESTED` constant and preserves any pre-set
    `recommend_category`."""
    aid = "f" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/f", status="pending"
    )
    app_state.components.meta.transition_status(
        aid,
        "pending",
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    resp = await client.post(f"/ui/articles/{aid}/rejected")
    assert resp.status_code == 200
    art = app_state.components.meta.get_article(aid)
    assert art is not None
    assert art.status == "rejected"
    assert art.reject_reason == "user:not_interested"
    assert art.recommend_category == "A-urgent:safety"


async def test_action_illegal_returns_409(client: httpx.AsyncClient, app_state: AppState) -> None:
    aid = "e" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/e", status="pending"
    )
    resp = await client.post(f"/ui/articles/{aid}/interested")
    assert resp.status_code == 409

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.domain.url import canonicalize
from loose_feeds.ingest.pipeline import article_id_for
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

HTML_BODY = (
    "<!doctype html><html><body><article><h1>Hello</h1>"
    "<p>some real article body content here that trafilatura can extract</p>"
    "</article></body></html>"
)


def _submit_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=HTML_BODY, headers={"Content-Type": "text/html"})

    return httpx.MockTransport(handler)


@pytest.fixture
def app_state(tmp_path: Path) -> Iterator[AppState]:
    """Build an AppState whose resources the fixture owns end-to-end.

    create_app sees `state` and so its lifespan does NOT close these resources;
    the fixture's teardown is the single owner. This keeps construction and
    destruction symmetrical and avoids cross-test interference.
    """
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "sites.toml",
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=_submit_transport())
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    try:
        yield AppState(settings=settings, components=components)
    finally:
        # AsyncClient.aclose is async; close the sync resources here and let
        # the per-test event loop drive httpx cleanup via the client fixture.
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


async def test_list_articles_filters_by_status(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    app_state.components.meta.insert_article(
        id="a" * 32, canonical_url="https://example.com/a", status="pending"
    )
    app_state.components.meta.insert_article(
        id="b" * 32, canonical_url="https://example.com/b", status="recommended"
    )
    resp = await client.get("/api/articles", params={"status": "recommended"})
    assert resp.status_code == 200
    data = resp.json()
    assert len(data) == 1
    assert data[0]["canonical_url"] == "https://example.com/b"


async def test_list_articles_requires_status(client: httpx.AsyncClient) -> None:
    resp = await client.get("/api/articles")
    assert resp.status_code == 400


@pytest.mark.parametrize("retired", ["stocked", "archived", "read"])
async def test_list_articles_rejects_retired_status(
    client: httpx.AsyncClient, retired: str
) -> None:
    """REQ-008: the `Status` Literal narrowing means retired status strings
    are rejected by FastAPI's query validation as HTTP 422, closing the read
    path even if a pre-refactor row physically lingers in SQLite."""
    resp = await client.get("/api/articles", params={"status": retired})
    assert resp.status_code == 422


async def test_interested_transitions_recommended_to_interested(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    aid = "c" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/c", status="recommended"
    )
    resp = await client.post(f"/api/articles/{aid}/interested")
    assert resp.status_code == 200
    # Pin the response body shape so a future tightening (e.g. moving to 204)
    # is a visible contract change rather than a silent one. Mirrors the
    # `{id, to}` shape that the MCP `mark_*` tools return.
    assert resp.json() == {"id": aid, "to": "interested"}
    art = app_state.components.meta.get_article(aid)
    assert art is not None and art.status == "interested"


async def test_rejected_transitions_recommended_to_rejected(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    aid = "1" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/c2", status="recommended"
    )
    resp = await client.post(f"/api/articles/{aid}/rejected")
    assert resp.status_code == 200
    assert resp.json() == {"id": aid, "to": "rejected"}
    art = app_state.components.meta.get_article(aid)
    assert art is not None and art.status == "rejected"
    # REQ-1307 / TASK-1343: the JSON endpoint writes the server-side
    # `USER_NOT_INTERESTED` constant — without it the endpoint would silently
    # leave `reject_reason=NULL`, masking the user-reject signal.
    assert art.reject_reason == "user:not_interested"
    assert art.reject_note is None


async def test_rejected_preserves_recommend_category(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """TASK-1343: a user-reject must not clobber the recommender's pre-set
    `recommend_category` — the disagreement signal ("recommender said urgent,
    user said no") is exactly the GUD-1300 row shape we want first-class."""
    aid = "2" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/c3", status="pending"
    )
    # Set the recommend category via the recommender edge first.
    app_state.components.meta.transition_status(
        aid,
        "pending",
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    resp = await client.post(f"/api/articles/{aid}/rejected")
    assert resp.status_code == 200
    art = app_state.components.meta.get_article(aid)
    assert art is not None
    assert art.status == "rejected"
    assert art.reject_reason == "user:not_interested"
    assert art.recommend_category == "A-urgent:safety"


async def test_interested_from_pending_returns_409(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    aid = "d" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/d", status="pending"
    )
    resp = await client.post(f"/api/articles/{aid}/interested")
    assert resp.status_code == 409


async def test_interested_unknown_id_returns_404(client: httpx.AsyncClient) -> None:
    resp = await client.post(f"/api/articles/{'e' * 32}/interested")
    assert resp.status_code == 404


async def test_submit_creates_pending_article(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    url = "https://example.com/post"
    resp = await client.post("/api/articles", json={"url": url})
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["created"] is True
    # Compare via the canonicalization pipeline rather than literal strings:
    # HttpUrl + canonicalize() can normalize trailing slashes and host case.
    expected_id = article_id_for(canonicalize(url))
    assert body["id"] == expected_id
    art = app_state.components.meta.get_article(expected_id)
    assert art is not None
    assert art.status == "pending"


async def test_submit_is_idempotent(client: httpx.AsyncClient, app_state: AppState) -> None:
    url = "https://example.com/dup?utm_source=x"
    r1 = await client.post("/api/articles", json={"url": url})
    r2 = await client.post("/api/articles", json={"url": url})
    assert r1.status_code == 200 and r2.status_code == 200
    assert r1.json()["created"] is True
    assert r2.json()["created"] is False
    assert len(app_state.components.meta.list_by_status("pending")) == 1


async def test_create_app_rejects_both_settings_and_state(app_state: AppState) -> None:
    with pytest.raises(TypeError):
        create_app(settings=app_state.settings, state=app_state)


async def test_jobs_ingest_returns_started(client: httpx.AsyncClient) -> None:
    resp = await client.post("/api/jobs/ingest")
    assert resp.status_code == 200
    assert resp.json() == {"started": True}


async def test_jobs_ingest_propagates_ingest_interval_sec(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASSUMPTION-401 guard: the manual-trigger route MUST pass the live
    `state.settings.ingest_interval_sec` into `run_ingest`. Companion to the
    scheduler-side test in tests/scheduler/test_runner.py — a regression that
    dropped the kwarg from `routes_jobs.py` would silently use
    `DEFAULT_INGEST_INTERVAL_SEC` even when the operator configured a
    non-default tick.
    """
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text(
        '[[site]]\nid = "ex"\nname = "Example"\nfeed_url = "https://example.com/feed.xml"\n'
    )
    custom_interval = 7777
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
        ingest_interval_sec=custom_interval,
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=_submit_transport())
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    state = AppState(settings=settings, components=components)

    captured: dict[str, object] = {}

    async def fake_run_ingest(*args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        from loose_feeds.ingest.pipeline import IngestReport

        return IngestReport(
            seen_entries=0,
            new_articles=0,
            skipped_duplicates=0,
            failed=0,
            skipped_recent_failure=0,
            skipped_excluded=0,
        )

    monkeypatch.setattr("loose_feeds.api.routes_jobs.run_ingest", fake_run_ingest)

    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/jobs/ingest")
            assert resp.status_code == 200
    finally:
        await http_client.aclose()
        meta.close()
        vector.close()

    assert captured.get("ingest_interval_sec") == custom_interval


async def test_transition_stale_state_returns_409(
    client: httpx.AsyncClient,
    app_state: AppState,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """`StaleStateError` from the store layer must be mapped to HTTP 409.

    Scope: this is a pure mapping test. The "real" race that *produces*
    StaleStateError lives in `MetadataStore.transition_status`'s guarded
    UPDATE and is exercised in `tests/store/test_sqlite.py`. Here we just
    raise it at the boundary and pin the HTTP code.
    """
    from loose_feeds.store.sqlite import StaleStateError

    aid = "f" * 32
    app_state.components.meta.insert_article(
        id=aid, canonical_url="https://example.com/stale", status="recommended"
    )

    def fake(*args: object, **kwargs: object) -> None:
        raise StaleStateError("simulated concurrent transition")

    monkeypatch.setattr(app_state.components.meta, "transition_status", fake)

    resp = await client.post(f"/api/articles/{aid}/interested")
    assert resp.status_code == 409


async def test_submit_returns_502_on_submit_error(tmp_path: Path) -> None:
    """A SubmitError (e.g. fetch failure) must surface as HTTP 502.

    Builds a self-contained AppState with a transport that refuses
    connections — does NOT mutate the shared `app_state` / `client`
    fixtures, since the fixture owns its http_client's lifetime and a
    cross-test swap would be fragile.
    """

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("dead")

    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "sites.toml",
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    failing_client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    state = AppState(
        settings=settings,
        components=Components(
            meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=failing_client
        ),
    )
    app = create_app(state=state)
    transport = httpx.ASGITransport(app=app)
    try:
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post("/api/articles", json={"url": "https://example.com/dead"})
    finally:
        await failing_client.aclose()
        meta.close()
        vector.close()

    assert resp.status_code == 502
    assert "fetch failed" in resp.json()["detail"]


# --- POST /api/articles/{id}/re-extract (TASK-920) -------------------------


_REX_ID = "abc1230000000000000000000000beef"


async def test_re_extract_route_happy_path(client: httpx.AsyncClient, app_state: AppState) -> None:
    """200 with `id` + `fetched_at` + `content_length`. The transport
    is the same `_submit_transport()` used elsewhere in this file, so
    the response body is non-empty trafilatura output."""
    app_state.components.meta.insert_article(
        id=_REX_ID,
        canonical_url="https://example.com/x",
        status="pending",
        source_id=None,
        fetched_at=1,
    )
    app_state.components.vector.upsert(_REX_ID, [0.0] * FakeEmbedder.dim, 1, content="old")

    resp = await client.post(f"/api/articles/{_REX_ID}/re-extract")

    assert resp.status_code == 200
    body = resp.json()
    assert body["id"] == _REX_ID
    assert body["content_length"] > 0
    assert body["fetched_at"] >= 1


async def test_re_extract_route_missing_id_returns_404(client: httpx.AsyncClient) -> None:
    """`ArticleNotFoundError` -> 404 (REQ-921 error mapping)."""
    resp = await client.post(f"/api/articles/{'f' * 32}/re-extract")
    assert resp.status_code == 404


async def test_re_extract_route_empty_body_returns_422(app_state: AppState, tmp_path: Path) -> None:
    """`ReExtractEmptyError` -> 422 — URL fetched OK but trafilatura
    found no body. Builds a fresh app with an empty-body transport so
    the failure is observable without disturbing the file-scope
    fixture's transport."""
    app_state.components.meta.insert_article(
        id=_REX_ID,
        canonical_url="https://example.com/empty",
        status="pending",
        source_id=None,
        fetched_at=1,
    )
    app_state.components.vector.upsert(_REX_ID, [0.0] * FakeEmbedder.dim, 1, content="old")

    def _empty(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html><body></body></html>", headers={"Content-Type": "text/html"}
        )

    empty_client = httpx.AsyncClient(transport=httpx.MockTransport(_empty))
    # Swap the http_client on the live Components — re_extract reads it
    # through `components.http_client` at call time.
    await app_state.components.http_client.aclose()
    app_state.components.http_client = empty_client
    try:
        app = create_app(state=app_state)
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as c:
            resp = await c.post(f"/api/articles/{_REX_ID}/re-extract")
        assert resp.status_code == 422
    finally:
        await empty_client.aclose()


# --- REQ-1500/1501 submit-revives-rejected (HTTP) --------------------------


async def test_submit_returns_409_on_rejected_without_revive(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """A re-submit of a `rejected` URL without `revive_rejected=True`
    surfaces as 409 with structured fields (article_id + reject_reason)
    so the client can render a confirm prompt."""
    from loose_feeds.domain.state_machine import transition

    url = "https://example.com/rejected-article"
    r = await client.post("/api/articles", json={"url": url})
    assert r.status_code == 200
    aid = r.json()["id"]
    transition(
        app_state.components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    r2 = await client.post("/api/articles", json={"url": url})
    assert r2.status_code == 409, r2.text
    body = r2.json()
    # Flat top-level fields matching `ArticleSubmitRejectedResponse` —
    # NOT nested under `detail`. The client uses these without
    # unwrapping.
    assert body["article_id"] == aid
    assert body["reject_reason"] == "learn-triage:off-domain"
    assert isinstance(body["detail"], str)
    assert "revive_rejected=True" in body["detail"]


async def test_submit_revives_when_opted_in(client: httpx.AsyncClient, app_state: AppState) -> None:
    """`revive_rejected=true` flips the row back to `pending` and
    returns 200 with `revived=True, created=False`."""
    from loose_feeds.domain.state_machine import transition

    url = "https://example.com/revive-me"
    r = await client.post("/api/articles", json={"url": url})
    aid = r.json()["id"]
    transition(
        app_state.components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    r2 = await client.post("/api/articles", json={"url": url, "revive_rejected": True})
    assert r2.status_code == 200, r2.text
    body = r2.json()
    assert body["created"] is False
    assert body["revived"] is True
    art = app_state.components.meta.get_article(aid)
    assert art is not None and art.status == "pending"

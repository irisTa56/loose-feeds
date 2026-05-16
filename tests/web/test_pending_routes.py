"""Routes for the /pending operator UI (TASK-011, TASK-012)."""

from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.domain.delete import DELETED_FROM_PENDING_REASON
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def app_state(tmp_path: Path) -> Iterator[AppState]:
    sites_toml = tmp_path / "sites.toml"
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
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
        sites_toml_path=sites_toml,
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


def _seed_article(
    app_state: AppState,
    *,
    aid: str,
    url: str,
    source_id: str | None,
    fetched_at: int,
) -> None:
    app_state.components.meta.insert_article(
        id=aid,
        canonical_url=url,
        status="pending",
        source_id=source_id,
        fetched_at=fetched_at,
    )
    vec = app_state.components.embedder.embed([url])[0]
    app_state.components.vector.upsert(aid, vec, fetched_at, "body")


def _write_sites_toml(app_state: AppState, *entries: tuple[str, str, str]) -> None:
    """`entries` is a list of (site_id, name, feed_url) — order on disk
    becomes registration order (REQ-005). Using a deliberately
    alphabetically-reversed name pair in some tests pins that
    registration order beats alphabetical sorting."""
    sites_toml = app_state.settings.sites_toml_path
    assert sites_toml is not None
    blocks = []
    for sid, name, feed_url in entries:
        blocks.append(f'[[site]]\nid = "{sid}"\nname = "{name}"\nfeed_url = "{feed_url}"\n')
    sites_toml.write_text("\n".join(blocks), encoding="utf-8")


async def test_pending_page_empty_state(client: httpx.AsyncClient) -> None:
    resp = await client.get("/pending")
    assert resp.status_code == 200
    body = resp.text
    assert "Pending (0)" in body
    assert "No pending articles." in body
    # The /failures recovery hint is present on every render (REQ-009 contract).
    assert 'href="/failures"' in body


async def test_pending_page_groups_match_sites_toml_order_not_alphabetical(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-005: groups render in registration (TOML) order. Pick names where
    alphabetical order disagrees with registration order so the test would
    fail if `list_sites` were ever silently re-sorted."""
    _write_sites_toml(
        app_state,
        ("site_a", "Zeta", "https://a.test/feed"),
        ("site_b", "Alpha", "https://b.test/feed"),
    )
    _seed_article(
        app_state, aid="a" * 32, url="https://x.test/a", source_id="site_a", fetched_at=1000
    )
    _seed_article(
        app_state, aid="b" * 32, url="https://x.test/b", source_id="site_b", fetched_at=2000
    )

    resp = await client.get("/pending")
    assert resp.status_code == 200
    body = resp.text
    # Zeta heading must precede Alpha heading in the body, mirroring TOML order.
    assert body.index("Zeta") < body.index("Alpha")


async def test_pending_page_groups_unknown_source_id_into_catchall(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-003: source_id=None and source_id pointing at a non-existent site
    both fall into the catch-all "(no site)" group."""
    _write_sites_toml(app_state, ("site_a", "Site A", "https://a.test/feed"))
    _seed_article(
        app_state, aid="a" * 32, url="https://x.test/a", source_id="site_a", fetched_at=1000
    )
    _seed_article(
        app_state, aid="b" * 32, url="https://x.test/b", source_id="freeform-hint", fetched_at=2000
    )
    _seed_article(app_state, aid="c" * 32, url="https://x.test/c", source_id=None, fetched_at=3000)

    resp = await client.get("/pending")
    body = resp.text
    assert "Site A" in body
    assert "(no site)" in body
    # The catch-all must appear AFTER all named-site groups (REQ-005).
    assert body.index("Site A") < body.index("(no site)")
    # Both untagged rows live in the catch-all section.
    assert "https://x.test/b" in body
    assert "https://x.test/c" in body


async def test_pending_page_empty_site_group_not_rendered(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-005: a registered site with zero pending rows must not produce an
    empty heading on the page."""
    _write_sites_toml(
        app_state,
        ("site_a", "Site A", "https://a.test/feed"),
        ("site_b", "Site B", "https://b.test/feed"),
    )
    _seed_article(
        app_state, aid="a" * 32, url="https://x.test/a", source_id="site_a", fetched_at=1000
    )

    resp = await client.get("/pending")
    body = resp.text
    assert "Site A" in body
    assert "Site B" not in body


async def test_pending_page_default_sort_is_desc(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-004: default order is `desc` (newest first by created_at)."""
    _write_sites_toml(app_state, ("site_a", "Site A", "https://a.test/feed"))
    # Insert oldest first so `created_at` reflects insertion order.
    _seed_article(
        app_state, aid="a" * 32, url="https://x.test/older", source_id="site_a", fetched_at=1000
    )
    _seed_article(
        app_state, aid="b" * 32, url="https://x.test/newer", source_id="site_a", fetched_at=2000
    )

    resp_default = await client.get("/pending")
    body = resp_default.text
    assert body.index("https://x.test/newer") < body.index("https://x.test/older")

    resp_asc = await client.get("/pending?order=asc")
    body_asc = resp_asc.text
    assert body_asc.index("https://x.test/older") < body_asc.index("https://x.test/newer")


async def test_ui_pending_delete_pending_returns_200_and_removes_row(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    aid = "a" * 32
    url = "https://x.test/a"
    _seed_article(app_state, aid=aid, url=url, source_id=None, fetched_at=1000)

    resp = await client.post(f"/ui/pending/{aid}/delete")
    assert resp.status_code == 200
    assert resp.text == ""
    assert app_state.components.meta.get_article(aid) is None
    assert app_state.components.vector.get_content(aid) is None
    excl = app_state.components.meta.list_exclusions()
    assert len(excl) == 1
    assert excl[0].canonical_url == url
    assert excl[0].reason == DELETED_FROM_PENDING_REASON


async def test_ui_pending_delete_unknown_article_returns_404(
    client: httpx.AsyncClient,
) -> None:
    resp = await client.post(f"/ui/pending/{'c' * 32}/delete")
    assert resp.status_code == 404


async def test_ui_pending_delete_non_pending_returns_409(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    aid = "d" * 32
    _seed_article(app_state, aid=aid, url="https://x.test/d", source_id=None, fetched_at=1000)
    app_state.components.meta.transition_status(aid, "pending", "recommended", "recommender")

    resp = await client.post(f"/ui/pending/{aid}/delete")
    assert resp.status_code == 409
    # The row is still there.
    article = app_state.components.meta.get_article(aid)
    assert article is not None and article.status == "recommended"


async def test_ui_pending_delete_orphan_vector_surfaces_degraded_fragment(
    client: httpx.AsyncClient,
    app_state: AppState,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """NFR-002 contract: when LanceDB delete raises after SQLite committed,
    the route still returns 200 (so hx-swap fires and the row leaves the
    list), but the response body carries a visible "partial failure"
    fragment so the operator sees the degraded state — not just a log
    entry buried on the server (CLAUDE.md "Error handling lifecycle"
    memory)."""
    aid = "e" * 32
    url = "https://x.test/e"
    _seed_article(app_state, aid=aid, url=url, source_id=None, fetched_at=1000)

    def raising_delete(article_id: str) -> None:
        raise RuntimeError("lance broken")

    app_state.components.vector.delete = raising_delete  # type: ignore[assignment]

    with caplog.at_level("WARNING", logger="loose_feeds.domain.delete"):
        resp = await client.post(f"/ui/pending/{aid}/delete")

    assert resp.status_code == 200
    # The body MUST surface the partial-failure state; an empty body would
    # be indistinguishable from a clean delete.
    assert resp.text != ""
    assert "pending-row-degraded" in resp.text
    assert aid in resp.text
    # SQLite side is final.
    assert app_state.components.meta.get_article(aid) is None
    assert app_state.components.meta.is_excluded(url) is True
    # And the log is also written, for the post-hoc reconcile workflow.
    assert any(aid in r.message for r in caplog.records)

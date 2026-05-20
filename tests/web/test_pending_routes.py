"""Routes for the /pending operator UI (TASK-011, TASK-012)."""

from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.domain.delete import DELETED_FROM_PENDING_REASON
from loose_feeds.domain.failures import exclude_url as _exclude
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


def _refuse_outbound(req: httpx.Request) -> httpx.Response:
    # Default transport for the suite: any test that triggers an outbound
    # HTTP call without explicitly opting into a handler is almost
    # certainly a bug. Surfacing it loudly beats silent network attempts
    # against test URLs.
    raise AssertionError(f"unexpected outbound request: {req.method} {req.url}")


@pytest.fixture
def transport_handler(
    request: pytest.FixtureRequest,
) -> Callable[[httpx.Request], httpx.Response]:
    """Override per-test via `@pytest.mark.parametrize("transport_handler",
    [handler], indirect=True)` to inject a `MockTransport` handler.

    Default refuses any outbound request — CLAUDE.md testing-policy:
    "Do not mutate `app_state.components.http_client` mid-test. Build a
    fresh `AppState` / `Components` for failing-transport scenarios."
    Threading the handler through this fixture rebuilds the underlying
    `Components.http_client` cleanly per test instead.
    """
    return getattr(request, "param", _refuse_outbound)


@pytest.fixture
def app_state(
    tmp_path: Path,
    transport_handler: Callable[[httpx.Request], httpx.Response],
) -> Iterator[AppState]:
    sites_toml = tmp_path / "sites.toml"
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(transport_handler))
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


async def test_pending_page_wires_response_targets_extension(
    client: httpx.AsyncClient,
) -> None:
    """Pins the page-level htmx wiring that makes 404 / 409 responses
    visible (rather than silently skipped by htmx 1.x's default
    skip-swap-on-error). Without these, the operator's click on a stale
    row would visually no-op — a silent-failure regression the test
    suite needs to catch at template-edit time."""
    resp = await client.get("/pending")
    body = resp.text
    assert "response-targets.js" in body, "response-targets extension script must load"
    assert 'hx-ext="response-targets"' in body, "<body> must opt into response-targets"


async def test_pending_page_renders_sort_dropdowns(client: httpx.AsyncClient) -> None:
    """Both sort axes are exposed as `<select>` dropdowns inside one GET
    form (consistent with `/sites`'s sort UI). Pin the structure so a
    future template edit cannot accidentally revert to plain links or
    drop one of the two axes."""
    resp = await client.get("/pending")
    body = resp.text
    assert 'name="group_sort"' in body
    assert 'name="order"' in body
    # The current selection must round-trip — default values pre-selected.
    assert 'value="registered_asc" selected' in body
    assert 'value="desc" selected' in body


async def test_pending_page_groups_match_sites_toml_order_not_alphabetical(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-005 default (`group_sort=registered`): groups render in
    registration (TOML) order. Pick names where alphabetical order
    disagrees with registration order so the test would fail if
    `list_sites` were ever silently re-sorted, OR if the default
    `group_sort` value flipped from `registered` to `name_asc`."""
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


async def test_pending_page_group_sort_alternatives_reorder_groups(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-005 alternative axes: `name_asc` sorts groups alphabetically;
    `registered_desc` reverses TOML order. The "(no site)" catch-all
    stays last regardless — it has no comparable site name and is
    structurally the lowest-priority bucket, so its position is stable
    as the operator flips the toggle.

    Vocabulary mirrors `/sites`'s `SiteSort` (registered_asc /
    registered_desc / name_asc) for cross-page consistency."""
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
    # An ungrouped row so the catch-all renders too.
    _seed_article(app_state, aid="c" * 32, url="https://x.test/c", source_id=None, fetched_at=3000)

    # name_asc: alphabetical, Alpha before Zeta, catch-all last.
    resp = await client.get("/pending?group_sort=name_asc")
    body = resp.text
    assert body.index("Alpha") < body.index("Zeta") < body.index("(no site)")

    # registered_desc: TOML order reversed → Alpha (site_b, last in TOML)
    # before Zeta (site_a, first in TOML), catch-all still last.
    resp = await client.get("/pending?group_sort=registered_desc")
    body = resp.text
    assert body.index("Alpha") < body.index("Zeta") < body.index("(no site)")

    # registered_asc (default): TOML order — Zeta before Alpha, catch-all last.
    resp = await client.get("/pending?group_sort=registered_asc")
    body = resp.text
    assert body.index("Zeta") < body.index("Alpha") < body.index("(no site)")


async def test_pending_page_groups_unknown_source_id_into_catchall(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-003: source_id=None and source_id pointing at a non-existent site
    both fall into the catch-all "(no site)" group. Also pins:
    - Each group renders as `<details class="pending-group">` (so future
      flat-list reverts get caught).
    - The catch-all group is `<details ... open>` (default-open) while
      named-site groups are not — operator's dominant workflow targets
      this group, so a mandatory click on it is undesirable friction.
    - The row form carries `hx-target-error` so 404 / 409 fragments can
      swap the stale row in place (the bug Q2 closed)."""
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
    # `<details class="pending-group">` for the named site (default-closed).
    assert '<details class="pending-group">' in body
    # `<details class="pending-group" open>` for the catch-all (default-open).
    assert '<details class="pending-group" open>' in body
    # Per-row form attributes that make 4xx visible.
    assert 'hx-target-error="#pending-' in body
    assert 'hx-swap-error="outerHTML"' in body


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


async def test_ui_pending_delete_unknown_article_surfaces_stale_fragment(
    client: httpx.AsyncClient,
) -> None:
    """404 path returns a `pending-row-stale` (informational, blue)
    fragment — not `pending-row-degraded` (orange, real partial failure).
    Distinguishing the two prevents operators from learning to ignore the
    orange-warning color when it does matter (orphan vector)."""
    resp = await client.post(f"/ui/pending/{'c' * 32}/delete")
    assert resp.status_code == 404
    assert "pending-row-stale" in resp.text
    assert "pending-row-degraded" not in resp.text
    assert "Reload the page" in resp.text


async def test_ui_pending_delete_non_pending_surfaces_stale_fragment(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Stale-UI race surfacing: operator clicked delete on a row that the
    recommender pass has since transitioned to `recommended`. The 409
    response is `pending-row-stale` (not -degraded — nothing is broken,
    just the operator's view) and the visible reason must name the new
    status verbatim so the operator understands why the action failed."""
    aid = "d" * 32
    _seed_article(app_state, aid=aid, url="https://x.test/d", source_id=None, fetched_at=1000)
    app_state.components.meta.transition_status(aid, "pending", "recommended", "recommender")

    resp = await client.post(f"/ui/pending/{aid}/delete")
    assert resp.status_code == 409
    assert "pending-row-stale" in resp.text
    assert "pending-row-degraded" not in resp.text
    assert "recommended" in resp.text
    assert "Reload the page" in resp.text
    # The row is still there in SQLite (no destructive write happened).
    article = app_state.components.meta.get_article(aid)
    assert article is not None and article.status == "recommended"


async def test_ui_pending_delete_wrong_status_escapes_html_chars(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Defense in depth: `articles.status` has no schema-level CHECK
    constraint (`store/migrations.py`), so a tampered DB row could carry
    markup. The route HTML-escapes the value before interpolation; this
    pins the guard so a future refactor that drops the escape (e.g.
    "trusted because Literal") is caught."""
    aid = "f" * 32
    _seed_article(app_state, aid=aid, url="https://x.test/f", source_id=None, fetched_at=1000)
    # Bypass the high-level API to write a status value that would never
    # come from the state machine — exactly the tampered-DB scenario the
    # escape is defending against.
    app_state.components.meta._conn.execute(  # noqa: SLF001
        "UPDATE articles SET status = ? WHERE id = ?",
        ("<script>alert(1)</script>", aid),
    )
    app_state.components.meta._conn.commit()  # noqa: SLF001

    resp = await client.post(f"/ui/pending/{aid}/delete")
    assert resp.status_code == 409
    assert "<script>alert(1)</script>" not in resp.text
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in resp.text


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


# --- /ui/pending/submit ---


async def test_pending_submit_form_renders(client: httpx.AsyncClient) -> None:
    """The form must be visible on /pending so operators have a UI path
    for `submit_url` (PAT-002) without a JSON client."""
    resp = await client.get("/pending")
    assert resp.status_code == 200
    assert 'action="/ui/pending/submit"' in resp.text
    assert 'name="url"' in resp.text


_SUBMIT_HAPPY_BODY = (
    b"<html><body><article>hello body content goes here for extraction "
    b"so trafilatura has something meaty to return.</article></body></html>"
)


def _ok_handler(req: httpx.Request) -> httpx.Response:
    return httpx.Response(200, content=_SUBMIT_HAPPY_BODY)


def _connect_error_handler(req: httpx.Request) -> httpx.Response:
    raise httpx.ConnectError("simulated connection failure", request=req)


@pytest.mark.parametrize("transport_handler", [_ok_handler], indirect=True)
async def test_pending_submit_success_redirects_and_inserts(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """A valid submit creates a pending article via the same `submit_url`
    domain primitive as `POST /api/articles`, and 303-redirects back to
    /pending so a browser refresh doesn't re-POST."""
    url = "https://example.test/post-1"
    resp = await client.post("/ui/pending/submit", data={"url": url}, follow_redirects=False)

    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/pending?submit_ok=Submitted.")
    rows = app_state.components.meta.list_by_status("pending")
    assert any(r.canonical_url == url for r in rows)


async def test_pending_submit_invalid_url_returns_flash_error(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Server-side `HttpUrl`-equivalent check lives in `submit_url`
    (PAT-002: input-shape contract belongs in the domain function so
    every entry point — JSON, MCP, HTMX — inherits it). A garbage
    string flashes "Invalid URL", not "Submit failed" — the operator
    can tell input-shape from network-failure at a glance."""
    resp = await client.post(
        "/ui/pending/submit", data={"url": "not-a-url"}, follow_redirects=False
    )
    assert resp.status_code == 303
    assert "submit_error=" in resp.headers["location"]
    assert "Invalid%20URL" in resp.headers["location"]
    # And no outbound fetch happened — the default transport would have
    # raised an AssertionError if anything tried.
    assert app_state.components.meta.list_by_status("pending") == []


async def test_pending_submit_empty_url_returns_flash_error(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """An empty / whitespace-only POST body is the same shape failure as
    a malformed URL (no scheme, no host) — both flow through
    `SubmitInvalidURLError`. Required-attribute on the input is a
    client-side hint; the server still rejects."""
    resp = await client.post("/ui/pending/submit", data={"url": "   "}, follow_redirects=False)
    assert resp.status_code == 303
    assert "Invalid%20URL" in resp.headers["location"]
    assert app_state.components.meta.list_by_status("pending") == []


async def test_pending_submit_excluded_url_returns_flash_error(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """REQ-410: excluded URLs are refused before any HTTP work. The UI
    surface must report this distinctly from a network failure so the
    operator does not retry an exclusion."""
    url = "https://blocked.test/x"
    _exclude(url, "manual", app_state.components)

    resp = await client.post("/ui/pending/submit", data={"url": url}, follow_redirects=False)

    assert resp.status_code == 303
    assert "submit_error=URL%20is%20excluded" in resp.headers["location"]
    assert app_state.components.meta.list_by_status("pending") == []


@pytest.mark.parametrize("transport_handler", [_connect_error_handler], indirect=True)
async def test_pending_submit_fetch_failure_returns_flash_error(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Generic `SubmitError` (httpx transport failure) maps to a
    "Submit failed" flash — the prefix distinguishes it from invalid /
    excluded so an operator reading the message knows whether the issue
    is on their side (input, exclusion) or on the network / target site
    (this case)."""
    resp = await client.post(
        "/ui/pending/submit",
        data={"url": "https://example.test/post-2"},
        follow_redirects=False,
    )
    assert resp.status_code == 303
    assert "submit_error=Submit%20failed" in resp.headers["location"]
    assert app_state.components.meta.list_by_status("pending") == []


async def test_pending_page_renders_flash_messages(
    client: httpx.AsyncClient,
) -> None:
    """Query-string flash params surface as banners on /pending."""
    resp_ok = await client.get("/pending?submit_ok=Submitted.")
    assert "flash-ok" in resp_ok.text
    assert "Submitted." in resp_ok.text

    resp_err = await client.get("/pending?submit_error=fetch+failed")
    assert "flash-error" in resp_err.text
    assert "fetch failed" in resp_err.text


# --- REQ-1500/1501 submit revive UI flow ----------------------------------


@pytest.mark.parametrize("transport_handler", [_ok_handler], indirect=True)
async def test_pending_submit_rejected_url_renders_revive_confirm(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """A re-submit of a rejected URL via the HTMX form MUST surface a
    confirm prompt (not a flat error flash). The redirect carries the
    URL and prior reject reason so the rendered /pending page can
    present a one-click 'Revive' button."""
    from loose_feeds.domain.state_machine import transition

    url = "https://example.test/post-revive"
    r1 = await client.post("/ui/pending/submit", data={"url": url}, follow_redirects=False)
    assert r1.status_code == 303
    aid = app_state.components.meta.get_by_canonical_url(url).id  # type: ignore[union-attr]
    transition(
        app_state.components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    r2 = await client.post("/ui/pending/submit", data={"url": url}, follow_redirects=False)
    assert r2.status_code == 303
    loc = r2.headers["location"]
    assert "submit_revive_url=" in loc
    assert "submit_revive_reason=" in loc
    # The follow-up GET renders the confirm form.
    follow = await client.get(loc)
    assert "Revive" in follow.text
    assert "learn-triage:off-domain" in follow.text
    assert 'name="revive_rejected"' in follow.text


@pytest.mark.parametrize("transport_handler", [_ok_handler], indirect=True)
async def test_pending_submit_revive_confirm_flips_back_to_pending(
    client: httpx.AsyncClient, app_state: AppState
) -> None:
    """Submitting the confirm form (`revive_rejected=true`) transitions
    the rejected row back to `pending` and flashes the revive success."""
    from loose_feeds.domain.state_machine import transition

    url = "https://example.test/post-confirm"
    await client.post("/ui/pending/submit", data={"url": url}, follow_redirects=False)
    aid = app_state.components.meta.get_by_canonical_url(url).id  # type: ignore[union-attr]
    transition(
        app_state.components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    r2 = await client.post(
        "/ui/pending/submit",
        data={"url": url, "revive_rejected": "true"},
        follow_redirects=False,
    )
    assert r2.status_code == 303
    assert "submit_ok=Revived%20back%20to%20pending." in r2.headers["location"]
    art = app_state.components.meta.get_article(aid)
    assert art is not None and art.status == "pending"

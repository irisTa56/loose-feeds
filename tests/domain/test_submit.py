"""Happy path, failure paths, and idempotency for `submit_url` (PAT-002).

The end-to-end HTTP / MCP happy paths land in Phase 2 (`tests/api`,
`tests/mcp`); this suite owns the domain-level happy path plus the
SubmitError branches and the concurrent-insert race so the user-visible 502
mapping has something to map from.
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.submit import (
    SubmitError,
    SubmitExcludedError,
    SubmitInvalidURLError,
    submit_url,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

PAGE_HTML = (
    "<!doctype html><html><body><article><h1>S</h1>"
    "<p>real article body for submit test of decent length</p>"
    "</article></body></html>"
)


def _ok_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=PAGE_HTML, headers={"Content-Type": "text/html"})

    return httpx.MockTransport(handler)


def _fail_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("no route")

    return httpx.MockTransport(handler)


def _empty_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        # Trafilatura extracts nothing from this and there is no fallback
        # title/summary in the submit flow.
        return httpx.Response(
            200, text="<html><body></body></html>", headers={"Content-Type": "text/html"}
        )

    return httpx.MockTransport(handler)


def _build_components(tmp_path: Path, transport: httpx.MockTransport) -> Components:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=transport)
    return Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client)


@pytest.fixture
async def ok_components(tmp_path: Path) -> AsyncIterator[Components]:
    c = _build_components(tmp_path, _ok_transport())
    try:
        yield c
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_dispatches_to_browser_for_matched_flagged_site(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-910 / TASK-917: when a submitted URL matches a registered
    `requires_browser=true` site by host, the browser fetcher is called
    and the httpx fallback is NOT. Pins the dispatch — without this, a
    Cloudflare-challenged site whose article URL gets pasted into the
    submit form would silently fall through to httpx and 403."""
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text(
        '[[site]]\nid = "ex"\nname = "Ex"\n'
        'feed_url = "https://example.test/feed.xml"\n'
        "requires_browser = true\n",
        encoding="utf-8",
    )
    c = _build_components(tmp_path, _fail_transport())
    c.sites_toml_path = sites_toml
    seen: dict[str, object] = {}

    async def fake_browser_fetch(url: str, **kwargs: object):
        seen["url"] = url
        seen.update(kwargs)
        from loose_feeds.ingest.extract import ExtractedArticle

        return ExtractedArticle("rendered body text long enough for trafilatura passthrough", None)

    monkeypatch.setattr(
        "loose_feeds.domain.submit.fetch_and_extract_via_browser",
        fake_browser_fetch,
    )
    try:
        result = await submit_url(
            "https://example.test/some-article",
            c,
            http_timeout_sec=12.5,
        )
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()
    assert result.created is True
    assert seen["url"] == "https://example.test/some-article"
    assert seen["http_timeout_sec"] == 12.5


async def test_submit_url_unmatched_url_uses_httpx_even_with_flagged_sites(
    tmp_path: Path,
) -> None:
    """PAT-002 untrusted-paste: submit accepts arbitrary URLs. A paste
    for an unregistered host must continue through httpx, not spin up
    Playwright (NFR-901). Without this guarantee the submit endpoint
    becomes a free-Chromium service for arbitrary URLs."""
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text(
        '[[site]]\nid = "ex"\nname = "Ex"\n'
        'feed_url = "https://flagged.test/feed.xml"\n'
        "requires_browser = true\n",
        encoding="utf-8",
    )
    c = _build_components(tmp_path, _ok_transport())
    c.sites_toml_path = sites_toml
    try:
        # Submitted host is `other.example` — not in sites.toml — so the
        # httpx mock handler fires and produces PAGE_HTML.
        result = await submit_url("https://other.example/some-article", c)
        assert result.created is True
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_inserts_as_pending(ok_components: Components) -> None:
    result = await submit_url("https://example.com/x", ok_components)
    assert result.created is True
    article = ok_components.meta.get_article(result.article_id)
    assert article is not None
    assert article.status == "pending"


# --- REQ-1404 title-on-submit (TASK-1443) ---


async def test_submit_url_persists_extracted_title(tmp_path: Path) -> None:
    """REQ-1404: submit has no feed-side title source, so the extracted
    title is the only available value and MUST land on the row."""
    page = (
        "<!doctype html><html><head><title>Submitted Title</title></head>"
        "<body><article><p>real article body for submit test of decent length"
        " with enough words to satisfy trafilatura's boilerplate filter.</p>"
        "</article></body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page, headers={"Content-Type": "text/html"})

    c = _build_components(tmp_path, httpx.MockTransport(handler))
    try:
        result = await submit_url("https://example.com/x", c)
        article = c.meta.get_article(result.article_id)
        assert article is not None
        assert article.title == "Submitted Title"
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_persists_null_when_no_extracted_title(tmp_path: Path) -> None:
    """A page whose body extracts but whose `<title>` is absent MUST
    still insert (with `title=None`) — title absence is independent of
    body presence (REQ-1400)."""
    page = (
        "<!doctype html><html><body><article>"
        "<p>real article body for submit test of decent length with "
        "enough words to satisfy trafilatura's boilerplate filter.</p>"
        "</article></body></html>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=page, headers={"Content-Type": "text/html"})

    c = _build_components(tmp_path, httpx.MockTransport(handler))
    try:
        result = await submit_url("https://example.com/x", c)
        article = c.meta.get_article(result.article_id)
        assert article is not None
        assert article.title is None
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_rejects_empty_body_even_with_title(tmp_path: Path) -> None:
    """REQ-1404: empty body always rejects, even when a title was
    available. The emptiness check runs on the body, not the title.

    Mocked at the extract boundary because trafilatura.bare_extraction's
    couple-body-and-title behavior (REQ-1401) makes "empty body + title"
    impossible at the HTML layer — this test pins the contract at the
    call site directly."""
    from loose_feeds.ingest.extract import ExtractedArticle

    async def fake_extract(url: str, **_: object) -> ExtractedArticle:
        return ExtractedArticle("", "Some Title")

    c = _build_components(tmp_path, _ok_transport())
    try:
        import loose_feeds.domain.submit as submit_mod

        original = submit_mod.fetch_and_extract
        submit_mod.fetch_and_extract = fake_extract  # type: ignore[assignment]
        try:
            with pytest.raises(SubmitError, match="no extractable content"):
                await submit_url("https://example.com/x", c)
        finally:
            submit_mod.fetch_and_extract = original  # type: ignore[assignment]
        # No row inserted.
        assert c.meta.get_by_canonical_url("https://example.com/x") is None
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_duplicate_is_noop(ok_components: Components) -> None:
    first = await submit_url("https://example.com/x", ok_components)
    second = await submit_url("https://example.com/x", ok_components)
    assert first.created is True
    assert second.created is False
    assert second.article_id == first.article_id


async def test_submit_url_raises_when_fetch_fails(tmp_path: Path) -> None:
    """Connect failure must surface as `fetch failed`, not `no extractable
    content`. `fetch_and_extract` propagates `httpx.HTTPError`
    unconditionally (REQ-411), and `submit_url` wraps it into a
    `SubmitError` with a precise reason so the 502 response names the real
    failure rather than the misleading empty-content one.
    """
    c = _build_components(tmp_path, _fail_transport())
    try:
        with pytest.raises(SubmitError, match="fetch failed"):
            await submit_url("https://example.com/x", c)
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_raises_when_no_extractable_content(tmp_path: Path) -> None:
    c = _build_components(tmp_path, _empty_transport())
    try:
        with pytest.raises(SubmitError, match="no extractable content"):
            await submit_url("https://example.com/x", c)
    finally:
        await c.http_client.aclose()
        c.meta.close()
        c.vector.close()


async def test_submit_url_raises_when_embedder_fails(tmp_path: Path) -> None:
    class BadEmbedder:
        dim = FakeEmbedder.dim

        def embed(self, texts: list[str]) -> list[list[float]]:
            raise RuntimeError("embedder offline")

        def embed_query(self, texts: list[str]) -> list[list[float]]:
            return self.embed(texts)

    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=_ok_transport())
    components = Components(
        meta=meta, vector=vector, embedder=BadEmbedder(), http_client=http_client
    )
    try:
        with pytest.raises(SubmitError, match="embed failed"):
            await submit_url("https://example.com/x", components)
    finally:
        await http_client.aclose()
        meta.close()
        vector.close()


@pytest.mark.parametrize(
    "bad_url",
    [
        "",
        "   ",
        "not-a-url",
        "ftp://example.com/x",
        "javascript:alert(1)",
        "https:///nohost",
        "//example.com/scheme-relative",
    ],
)
async def test_submit_url_rejects_invalid_url_shape(
    ok_components: Components, bad_url: str
) -> None:
    """Input-shape validation lives in `submit_url` itself so every
    boundary (FastAPI JSON, FastMCP tool, HTMX form) inherits it —
    PAT-002: submit semantics belong in the domain function. Before
    this, only the JSON route's pydantic `HttpUrl` rejected garbage; an
    operator pasting `not-a-url` into the UI form (or an LLM calling
    the MCP tool with the same) would have made a real outbound HTTP
    attempt and surfaced an opaque `fetch failed` instead.

    The `ok_components` transport raises on any outbound call, so a
    regression that lets a bad URL slip past validation would not just
    return the wrong error class — it would `AssertionError` on the
    transport, making the failure mode unmistakable."""
    with pytest.raises(SubmitInvalidURLError):
        await submit_url(bad_url, ok_components)


async def test_submit_url_rejects_excluded_url(ok_components: Components) -> None:
    """TASK-429 (g) / REQ-410: submit refuses excluded URLs with the
    distinct `SubmitExcludedError` subclass before any HTTP / embed call."""
    from loose_feeds.domain.url import canonicalize

    url = "https://example.com/excluded"
    canon = canonicalize(url)
    ok_components.meta.add_exclusion(canon, "operator excluded")

    with pytest.raises(SubmitExcludedError, match="excluded"):
        await submit_url(url, ok_components)
    # Nothing was inserted.
    assert ok_components.meta.get_by_canonical_url(canon) is None


async def test_submit_url_clears_prior_failure_row(ok_components: Components) -> None:
    """TASK-416 / TEST-409 (REQ-403): a URL that previously failed during
    scheduled ingest can still be submitted; success clears the prior
    `failed_entries` row so the recommender sees a clean slate."""
    from loose_feeds.domain.url import canonicalize

    url = "https://example.com/previously-broken"
    canon = canonicalize(url)
    ok_components.meta.record_failure(canon, "extract")
    assert ok_components.meta.get_failure(canon) is not None

    result = await submit_url(url, ok_components)
    assert result.created is True
    assert ok_components.meta.get_failure(canon) is None


async def test_submit_url_concurrent_insert_returns_existing_id(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Race: dedup-lookup misses, fetch+embed run, INSERT collides with a row
    a parallel writer landed in the meantime — recovery must return the
    winner's id from the *real* SQLite store, not raise.

    We reproduce this against a real `MetadataStore` by:

    1. Pre-seeding the winner row directly (it represents the parallel writer
       who finished while our lookup was in flight).
    2. Forcing `get_by_canonical_url` to return None **only on the first
       call** (the dedup miss). The second call — the recovery path inside
       the IntegrityError handler — runs unmodified against real SQLite and
       must find the winner.
    3. Letting real SQLite raise the real `sqlite3.IntegrityError` from the
       UNIQUE constraint on `canonical_url`. No fake INSERT.

    This way, if a future refactor changes the recovery strategy (e.g. swaps
    the second lookup for an UPSERT or an id-based fetch) the test will fail
    rather than pass for the wrong reason.
    """
    canon = "https://example.com/race"
    winner_id = "f" * 32

    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=_ok_transport())
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    try:
        # (1) Parallel writer's row already exists. Body lives in LanceDB.
        meta.insert_article(id=winner_id, canonical_url=canon, status="pending")
        vector.upsert(winner_id, [0.0] * FakeEmbedder.dim, fetched_at=1, content="winner")

        # (2) First dedup lookup misses; subsequent lookups hit real SQLite.
        real_lookup = meta.get_by_canonical_url
        calls = {"n": 0}

        def first_call_misses(url: str):
            calls["n"] += 1
            if calls["n"] == 1:
                return None
            return real_lookup(url)

        monkeypatch.setattr(meta, "get_by_canonical_url", first_call_misses)

        # (3) Real INSERT raises real IntegrityError; submit_url's recovery
        #     path takes over.
        result = await submit_url(canon, components)
    finally:
        await http_client.aclose()
        meta.close()
        vector.close()

    assert result.created is False
    assert result.article_id == winner_id
    # Both the dedup-miss and the recovery lookup ran.
    assert calls["n"] == 2


# --- REQ-1500/1501 submit-revives-rejected ---------------------------------


async def test_submit_url_raises_on_existing_rejected_without_revive(
    ok_components: Components,
) -> None:
    """Default (no `revive_rejected`): a re-submit of a rejected URL
    MUST raise `SubmitRejectedError` instead of returning a silent
    no-op (REQ-1500). The error carries the existing article id and
    prior reject reason so the boundary layers can render a confirm."""
    from loose_feeds.domain.submit import SubmitRejectedError

    result = await submit_url("https://example.com/x", ok_components)
    assert result.created is True
    # Mark rejected via the real state-machine edge.
    from loose_feeds.domain.state_machine import transition

    transition(
        ok_components,
        result.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    with pytest.raises(SubmitRejectedError) as info:
        await submit_url("https://example.com/x", ok_components)
    assert info.value.article_id == result.article_id
    assert info.value.reject_reason == "learn-triage:off-domain"
    # Status untouched by the failed call.
    row = ok_components.meta.get_article(result.article_id)
    assert row is not None and row.status == "rejected"


async def test_submit_url_revives_when_opted_in(
    ok_components: Components,
) -> None:
    """`revive_rejected=True` transitions the existing row back to
    `pending` and returns `revived=True, created=False`. The reject
    reason / note are cleared by the state-machine writer."""
    from loose_feeds.domain.state_machine import transition

    first = await submit_url("https://example.com/x", ok_components)
    transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    result = await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    assert result.created is False
    assert result.revived is True
    assert result.article_id == first.article_id
    row = ok_components.meta.get_article(first.article_id)
    assert row is not None
    assert row.status == "pending"
    assert row.reject_reason is None
    # `articles_audit` records the revive edge so the operator can audit.
    import json

    rows = ok_components.meta.conn.execute(
        "SELECT op, old_row, new_row FROM articles_audit WHERE article_id = ? ORDER BY id ASC",
        (first.article_id,),
    ).fetchall()
    last = rows[-1]
    assert last["op"] == "UPDATE"
    old = json.loads(last["old_row"])
    new = json.loads(last["new_row"])
    assert old["status"] == "rejected"
    assert new["status"] == "pending"
    # The revive edge clears reject signals — REQ-1506's signature for
    # the user-driven revive (state-pair plus both reject columns
    # nulled).
    assert new["reject_reason"] is None
    # Under v8 diff encoding, `reject_note` is absent because it was None
    # before and after — only `reject_reason` actually changed in this revive.
    assert new.get("reject_note") is None


async def test_submit_url_revive_does_not_refetch_body(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The revive path is a pure state-machine event — no HTTP fetch
    and no embed call. Pinning this guarantee keeps the cost contract
    explicit: a stray refactor that adds a body refresh would surface
    here."""
    from loose_feeds.domain.state_machine import transition

    first = await submit_url("https://example.com/x", ok_components)
    transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )

    # After the rejection: NO fetch path should fire — neither httpx
    # nor the browser dispatch. Patching only one would leave the
    # other unpinned (a future refactor that swaps the dispatch
    # site could silently regress one path). Both are pinned with
    # an AssertionError that fires on any invocation.
    import loose_feeds.domain.submit as submit_mod

    async def fail_fetch(url: str, **_: object):
        raise AssertionError(f"revive path must not fetch {url!r}")

    async def fail_browser_fetch(url: str, **_: object):
        raise AssertionError(f"revive path must not browser-fetch {url!r}")

    monkeypatch.setattr(submit_mod, "fetch_and_extract", fail_fetch)
    monkeypatch.setattr(submit_mod, "fetch_and_extract_via_browser", fail_browser_fetch)
    result = await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    assert result.revived is True


async def test_submit_url_noop_on_pending_recommended_interested(
    ok_components: Components,
) -> None:
    """`revive_rejected` MUST NOT affect non-rejected statuses; the
    re-submit stays a no-op so the user's prior decision is preserved.
    Pinning all three terminal non-rejected statuses."""
    from loose_feeds.domain.state_machine import transition

    # pending → noop
    first = await submit_url("https://example.com/x", ok_components)
    again = await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    assert again.created is False and again.revived is False
    # pending → recommended → still noop
    transition(
        ok_components,
        first.article_id,
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    again2 = await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    assert again2.revived is False
    row = ok_components.meta.get_article(first.article_id)
    assert row is not None and row.status == "recommended"
    # recommended → interested → still noop
    transition(ok_components, first.article_id, "interested", "user")
    again3 = await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    assert again3.revived is False
    row = ok_components.meta.get_article(first.article_id)
    assert row is not None and row.status == "interested"


# --- Revive boundary contract: race + excluded-precedence -----------------


def _make_state_machine_raiser(exc):
    """Return a stub that injects *exc* in place of `state_machine.transition`.

    Tests for `_attempt_revive`'s exception-handler branches need the
    state machine to raise on demand. Setting the DB row's status
    independently lets each test control what the post-exception
    re-read observes — that combination is exactly the boundary
    contract `_attempt_revive` is responsible for.
    """

    def _stub(*_args, **_kwargs):
        raise exc

    return _stub


async def test_attempt_revive_idempotent_when_concurrent_winner_left_row_pending(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Concurrent revive race: `state_machine.transition` raised
    `IllegalTransitionError` because another caller already revived
    the row to `pending`. `_attempt_revive` catches it, observes
    status="pending" on re-read, returns idempotent success
    (`revived=False`) instead of leaking the exception."""
    from loose_feeds.domain import submit as submit_mod
    from loose_feeds.domain.state_machine import IllegalTransitionError
    from loose_feeds.domain.state_machine import transition as real_transition
    from loose_feeds.domain.submit import _attempt_revive

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    real_transition(ok_components, first.article_id, "pending", "user")
    monkeypatch.setattr(
        submit_mod,
        "transition",
        _make_state_machine_raiser(IllegalTransitionError("pending", "pending", "user")),
    )
    result = _attempt_revive(ok_components, first.article_id, "https://example.com/x")
    assert result.revived is False
    assert result.created is False


async def test_attempt_revive_idempotent_on_stale_state_error(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """`StaleStateError` (writer-level race: status changed between
    `state_machine`'s read and `transition_status`'s guarded UPDATE)
    MUST funnel through the same idempotency check as
    `IllegalTransitionError`. Symmetry pin so a future refactor that
    handles one but not the other is caught here."""
    from loose_feeds.domain import submit as submit_mod
    from loose_feeds.domain.state_machine import transition as real_transition
    from loose_feeds.domain.submit import _attempt_revive
    from loose_feeds.store.sqlite import StaleStateError

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    real_transition(ok_components, first.article_id, "pending", "user")
    monkeypatch.setattr(
        submit_mod,
        "transition",
        _make_state_machine_raiser(StaleStateError("simulated writer-level race")),
    )
    result = _attempt_revive(ok_components, first.article_id, "https://example.com/x")
    assert result.revived is False


async def test_attempt_revive_raises_submit_rejected_when_re_read_shows_rejected(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Triple race: state machine raised AND the post-race re-read
    shows the row in `rejected` again (winner revived → recommender
    re-rejected). `_attempt_revive` MUST raise `SubmitRejectedError`
    with the *current* reject_reason so the boundary serves the same
    clean 409 shape as a fresh revive refusal."""
    from loose_feeds.domain import submit as submit_mod
    from loose_feeds.domain.state_machine import IllegalTransitionError
    from loose_feeds.domain.state_machine import transition as real_transition
    from loose_feeds.domain.submit import SubmitRejectedError, _attempt_revive

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    real_transition(ok_components, first.article_id, "pending", "user")
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-shape",
    )
    monkeypatch.setattr(
        submit_mod,
        "transition",
        _make_state_machine_raiser(IllegalTransitionError("rejected", "pending", "user")),
    )
    with pytest.raises(SubmitRejectedError) as info:
        _attempt_revive(ok_components, first.article_id, "https://example.com/x")
    assert info.value.reject_reason == "learn-triage:off-shape"


async def test_attempt_revive_raises_submit_error_when_row_moved_past_pending(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Post-race row in `recommended` (winner revived → recommender
    recommended): revive intent is no longer applicable.
    `_attempt_revive` raises a generic `SubmitError` (not
    `SubmitRejectedError`) so the boundary surfaces a non-revivable
    error class to the caller."""
    from loose_feeds.domain import submit as submit_mod
    from loose_feeds.domain.state_machine import IllegalTransitionError
    from loose_feeds.domain.state_machine import transition as real_transition
    from loose_feeds.domain.submit import SubmitRejectedError, _attempt_revive

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    real_transition(ok_components, first.article_id, "pending", "user")
    real_transition(
        ok_components,
        first.article_id,
        "recommended",
        "recommender",
        recommend_category="A-urgent:safety",
    )
    monkeypatch.setattr(
        submit_mod,
        "transition",
        _make_state_machine_raiser(IllegalTransitionError("recommended", "pending", "user")),
    )
    with pytest.raises(SubmitError) as info:
        _attempt_revive(ok_components, first.article_id, "https://example.com/x")
    assert not isinstance(info.value, SubmitRejectedError)
    assert "recommended" in str(info.value)


async def test_attempt_revive_raises_submit_error_when_row_deleted(
    ok_components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """If the row was concurrently deleted (revived → delete_pending),
    `_attempt_revive` raises a generic `SubmitError` mentioning the
    deletion. Without this, a stale article_id could leak through and
    produce a confusing trace at the boundary."""
    from loose_feeds.domain import submit as submit_mod
    from loose_feeds.domain.state_machine import IllegalTransitionError
    from loose_feeds.domain.state_machine import transition as real_transition
    from loose_feeds.domain.submit import _attempt_revive

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    # Simulate winner revived then operator deleted the pending row.
    real_transition(ok_components, first.article_id, "pending", "user")
    ok_components.meta.delete_pending_article(first.article_id, "operator decision")
    monkeypatch.setattr(
        submit_mod,
        "transition",
        _make_state_machine_raiser(IllegalTransitionError("pending", "pending", "user")),
    )
    with pytest.raises(SubmitError) as info:
        _attempt_revive(ok_components, first.article_id, "https://example.com/x")
    assert "concurrently deleted" in str(info.value)


async def test_submit_url_excluded_supersedes_rejected_revive(
    ok_components: Components,
) -> None:
    """`excluded > rejected` precedence: if a URL is both in
    `excluded_urls` AND has an article row with `status='rejected'`
    (reachable via operator excluding a rejected URL through the
    failures UI), `submit_url` MUST raise `SubmitExcludedError` —
    even with `revive_rejected=True`.

    Rationale: `excluded_urls` represents the operator's "never touch
    this URL" decision and is treated as stronger than revive intent.
    To revive an excluded-and-rejected URL the operator must unexclude
    first. Pinning this so a future refactor that re-orders the
    precedence has to update this test deliberately."""
    from loose_feeds.domain.state_machine import transition as real_transition

    first = await submit_url("https://example.com/x", ok_components)
    real_transition(
        ok_components,
        first.article_id,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    # Exclude the rejected URL (mirrors operator action via failures UI).
    ok_components.meta.add_exclusion("https://example.com/x", "operator decision")

    with pytest.raises(SubmitExcludedError):
        await submit_url("https://example.com/x", ok_components, revive_rejected=True)
    row = ok_components.meta.get_article(first.article_id)
    assert row is not None
    assert row.status == "rejected"  # Untouched by the rejected branch.

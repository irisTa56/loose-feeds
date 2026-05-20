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

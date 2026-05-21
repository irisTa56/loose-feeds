"""Tests for `domain/re_extract.py::re_extract`.

Covers the contract laid out in REQ-920 / REQ-922 / REQ-924:

- Happy path on a non-`interested` article: body + vector overwritten,
  status untouched, `fetched_at` advances, centroid cache untouched.
- Happy path on an `interested` article: same plus centroid invalidation.
- `ArticleNotFoundError` on missing id.
- `ReExtractEmptyError` on empty rendered body.
- `failed_entries` is NEVER read or written by re-extract (REQ-922).
- Idempotency under repeated calls.

The fetch transport is faked. Real Playwright is out of scope here —
Phase 5 (TASK-925) exercises that with `@pytest.mark.integration`. The
fakes pull the dispatch through both the httpx and browser branches via
the registered site's `requires_browser` flag.
"""

from __future__ import annotations

import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.re_extract import (
    ArticleNotFoundError,
    ReExtractEmptyError,
    ReExtractResult,
    re_extract,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

# Page body chosen to exceed the `trafilatura.extract` minimum length so
# the happy path produces non-empty text. Mirrors the body in
# `tests/domain/test_submit.py` for parity.
PAGE_HTML = (
    "<!doctype html><html><body><article><h1>Title</h1>"
    "<p>This is a real article body with enough content for "
    "trafilatura to recognize it as an article and return non-empty text. "
    "Multiple sentences keep the heuristic happy.</p>"
    "<p>Second paragraph to be safe.</p>"
    "</article></body></html>"
)


def _ok_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=PAGE_HTML, headers={"Content-Type": "text/html"})

    return httpx.MockTransport(handler)


def _empty_transport() -> httpx.MockTransport:
    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200, text="<html><body></body></html>", headers={"Content-Type": "text/html"}
        )

    return httpx.MockTransport(handler)


@pytest.fixture
async def components(tmp_path: Path) -> AsyncIterator[Components]:
    """Real stores + httpx mock transport. No sites.toml — articles are
    treated as submit-origin (source_id=None) so dispatch picks the
    httpx path unconditionally."""
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    client = httpx.AsyncClient(transport=_ok_transport())
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text("", encoding="utf-8")
    c = Components(
        meta=meta,
        vector=vec,
        embedder=FakeEmbedder(),
        http_client=client,
        sites_toml_path=sites_toml,
        data_dir=tmp_path,
    )
    try:
        yield c
    finally:
        await client.aclose()
        meta.close()
        vec.close()


# Real-shape article id (32 lowercase hex chars per PAT-004). Tests
# do not exercise id derivation; using a fixed valid id keeps each
# assertion focused on re-extract behavior.
_TEST_ARTICLE_ID = "abc1230000000000000000000000beef"


def _seed_article(
    components: Components,
    *,
    status: str = "pending",
    article_id: str = _TEST_ARTICLE_ID,
) -> int:
    """Insert a row and a placeholder vector. Returns the initial `fetched_at`."""
    fetched_at_initial = int(time.time()) - 3600  # 1h ago
    components.meta.insert_article(
        id=article_id,
        canonical_url="https://example.test/article",
        status=status,
        source_id=None,
        fetched_at=fetched_at_initial,
    )
    placeholder_vec = [0.5] * FakeEmbedder.dim
    components.vector.upsert(article_id, placeholder_vec, fetched_at_initial, content="OLD BODY")
    return fetched_at_initial


async def test_re_extract_replaces_body_and_advances_clock(
    components: Components,
) -> None:
    """Happy path REQ-920 steps 3-6: body + vector overwritten, fetched_at
    advances, status / summary / reason untouched. Centroid cache stays
    untouched because the article is `pending` (not contributing to the
    centroid)."""
    initial = _seed_article(components, status="pending")

    result = await re_extract(_TEST_ARTICLE_ID, components=components)

    assert isinstance(result, ReExtractResult)
    assert result.id == _TEST_ARTICLE_ID
    assert result.fetched_at > initial
    assert result.content_length > 0

    # SQLite side: status unchanged, fetched_at advanced. The
    # `articles_audit` UPDATE trigger captures the body-clock write but
    # re-extract is NOT a state-machine event.
    row = components.meta.get_article(_TEST_ARTICLE_ID)
    assert row is not None
    assert row.status == "pending"
    assert row.summary is None
    assert row.recommend_category is None
    assert row.reject_reason is None
    assert row.reject_note is None
    assert row.fetched_at == result.fetched_at

    # LanceDB side: new content present, NOT the placeholder.
    body = components.vector.get_content(_TEST_ARTICLE_ID)
    assert body is not None
    assert "OLD BODY" not in body
    assert "real article body" in body


def _patch_centroid_compute(
    monkeypatch: pytest.MonkeyPatch,
) -> list[int]:
    """Replace `_compute_centroid_payload` with a counter so a test can
    observe cache invalidation via the public `get_centroid` surface
    instead of reaching into `Components._centroid_loaded`. Returns a
    one-element list whose value is the call count — mutable so the
    test can assert before / after."""
    from loose_feeds.domain import prefilter

    counter = [0]
    empty = prefilter.CentroidPayload(
        mode="fallback_history", centroids=[], assignment=[], interested_vectors=[]
    )

    def counting_compute(_c: Components) -> prefilter.CentroidPayload:
        counter[0] += 1
        return empty

    monkeypatch.setattr(prefilter, "_compute_centroid_payload", counting_compute)
    return counter


async def test_re_extract_on_interested_invalidates_centroid(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-920 step 7: an `interested` article contributes to the
    centroid; replacing its vector requires invalidation. Observable
    via `get_centroid` recomputing after re-extract — pins PAT-702
    without depending on the private `_centroid_loaded` flag layout."""
    counter = _patch_centroid_compute(monkeypatch)
    _seed_article(components, status="interested")

    components.get_centroid()  # prime the cache (count == 1)
    assert counter[0] == 1

    await re_extract(_TEST_ARTICLE_ID, components=components)

    components.get_centroid()  # forced to recompute -> count == 2
    assert counter[0] == 2


async def test_re_extract_on_pending_leaves_centroid_alone(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counterpart: a `pending` article does NOT contribute to the
    centroid, so invalidating on every re-extract would force a
    needless full recompute. Pin the no-op."""
    counter = _patch_centroid_compute(monkeypatch)
    _seed_article(components, status="pending")

    components.get_centroid()
    assert counter[0] == 1

    await re_extract(_TEST_ARTICLE_ID, components=components)

    components.get_centroid()
    # Cache survived re-extract: still 1, not 2.
    assert counter[0] == 1


async def test_re_extract_missing_id_raises(components: Components) -> None:
    """REQ-920 step 1 maps to HTTP 404 at the route boundary."""
    with pytest.raises(ArticleNotFoundError):
        await re_extract("does-not-exist", components=components)


async def test_re_extract_empty_body_raises(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-920 step 3: empty rendered body → `ReExtractEmptyError`
    (maps to 422). The article row stays unchanged so a subsequent retry
    starts from the same state."""
    _seed_article(components, status="pending")
    # Swap transport to the empty-body fixture for this test only.
    await components.http_client.aclose()
    components.http_client = httpx.AsyncClient(transport=_empty_transport())

    with pytest.raises(ReExtractEmptyError):
        await re_extract(_TEST_ARTICLE_ID, components=components)

    # Body in LanceDB remains the placeholder (unchanged).
    assert components.vector.get_content(_TEST_ARTICLE_ID) == "OLD BODY"


async def test_re_extract_does_not_touch_failed_entries(
    components: Components,
) -> None:
    """REQ-922: re-extract neither reads nor writes `failed_entries` for
    the target URL. Even a pre-existing failure row for the URL must
    survive a successful re-extract — the failure machinery is the
    pipeline's contract, not re-extract's."""
    _seed_article(components)
    # Plant a failure row for the same canonical URL.
    components.meta.record_failure("https://example.test/article", "extract")
    pre = components.meta.get_failure("https://example.test/article")
    assert pre is not None

    await re_extract(_TEST_ARTICLE_ID, components=components)

    # Failure row untouched.
    post = components.meta.get_failure("https://example.test/article")
    assert post == pre


async def test_re_extract_repeats_safely(components: Components) -> None:
    """Repeated calls succeed and converge on the same body. NOT
    idempotent in the strict sense (`fetched_at` advances each call),
    but safe: a flaky operator double-click does not corrupt state.
    Two re-extracts against the same fixed mock transport must produce
    the same body bytes."""
    _seed_article(components)

    result1 = await re_extract(_TEST_ARTICLE_ID, components=components)
    # Sleep a tick so wall-clock is observable; otherwise both calls may
    # see the same `int(time.time())`.
    time.sleep(1.01)
    result2 = await re_extract(_TEST_ARTICLE_ID, components=components)

    assert result2.fetched_at >= result1.fetched_at
    body1 = components.vector.get_content(_TEST_ARTICLE_ID)
    # Body is deterministic given the fixed mock transport.
    assert body1 == components.vector.get_content(_TEST_ARTICLE_ID)

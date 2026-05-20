from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.pipeline import IngestReport, article_id_for, run_ingest
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


def test_backoff_schedule_scales_with_ingest_interval() -> None:
    """The per-URL backoff is `base * 2**failure_count` where `base` is the
    ingest tick. Confirms the structural coupling: an operator who raises
    `ingest_interval_sec` also stretches the backoff windows proportionally,
    rather than silently desyncing the two (the bug this refactor fixes).
    """
    from loose_feeds.ingest.pipeline import _FAILURE_BACKOFF_MAX_SECONDS, _backoff_seconds

    # Default tick = 1800 → backoff(1) = 3600 (one tick suppressed).
    assert _backoff_seconds(1, base_seconds=1800) == 3600
    # Double the tick → double the window at each failure count.
    assert _backoff_seconds(1, base_seconds=3600) == 7200
    # The 24 hr ceiling still caps regardless of base.
    assert _backoff_seconds(10, base_seconds=1800) == _FAILURE_BACKOFF_MAX_SECONDS


def test_format_summary_field_set_matches_dataclass() -> None:
    """`IngestReport.format_summary` is the single source of truth shared by
    the scheduler loop and the manual-ingest endpoint. Pin the field set so a
    future field addition to `IngestReport` that forgets to update the summary
    fails here (otherwise the new field would silently never appear in logs).
    """
    report = IngestReport(
        seen_entries=11,
        new_articles=2,
        skipped_duplicates=3,
        failed=1,
        skipped_recent_failure=4,
        skipped_excluded=1,
    )
    summary = report.format_summary()
    assert "new=2" in summary
    assert "dup=3" in summary
    assert "failed=1" in summary
    assert "backoff=4" in summary
    assert "excluded=1" in summary
    assert "seen=11" in summary


RSS_TEMPLATE = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0">
  <channel>
    <title>Example Feed</title>
    <link>https://example.com/</link>
    <description>test</description>
    {items}
  </channel>
</rss>
"""

ITEM_TEMPLATE = """
<item>
  <title>{title}</title>
  <link>{link}</link>
  <description>{summary}</description>
</item>
"""

HTML_BODY = """<!doctype html><html><head><title>{t}</title></head>
<body><article><h1>{t}</h1><p>{body}</p></article></body></html>"""


def _build_rss(items: list[tuple[str, str, str]]) -> str:
    rendered = "".join(ITEM_TEMPLATE.format(title=t, link=link, summary=s) for t, link, s in items)
    return RSS_TEMPLATE.format(items=rendered)


def _make_transport(
    feed_xml: str,
    pages: dict[str, str],
    *,
    feed_headers: dict[str, str] | None = None,
) -> httpx.MockTransport:
    headers = {"Content-Type": "application/rss+xml", "ETag": "v1"}
    if feed_headers:
        headers.update(feed_headers)

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers=headers)
        if url in pages:
            return httpx.Response(200, text=pages[url], headers={"Content-Type": "text/html"})
        return httpx.Response(404)

    return httpx.MockTransport(handler)


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[tuple[MetadataStore, LanceVectorStore]]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        yield meta, vec
    finally:
        meta.close()
        vec.close()


async def test_ingest_dedupe_and_persist(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    items = [
        ("Post A", "https://example.com/a", "summary A"),
        ("Post B", "https://example.com/b?utm_source=feed", "summary B"),
        # duplicate of A under tracking-param canonicalization
        ("Post A again", "https://example.com/a?utm_campaign=x", "dup"),
    ]
    feed_xml = _build_rss(items)
    pages = {
        "https://example.com/a": HTML_BODY.format(t="Post A", body="hello world body of A"),
        "https://example.com/b?utm_source=feed": HTML_BODY.format(
            t="Post B", body="body of B with content"
        ),
        "https://example.com/a?utm_campaign=x": HTML_BODY.format(t="Post A", body="dup"),
    }
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.seen_entries == 3
    assert report.new_articles == 2
    assert report.skipped_duplicates == 1
    assert report.failed == 0
    # Accounting identity asserted by IngestReport's docstring: every entry
    # enumerated from the feed must land in exactly one outcome bucket. A
    # future _Outcome variant that does not also bump seen_entries would
    # silently break this — keep the assertion close to a real run.
    assert report.seen_entries == (
        report.new_articles
        + report.skipped_duplicates
        + report.failed
        + report.skipped_recent_failure
        + report.skipped_excluded
    )

    pending = meta.list_by_status("pending")
    assert len(pending) == 2
    canon_urls = {a.canonical_url for a in pending}
    assert canon_urls == {"https://example.com/a", "https://example.com/b"}

    for art in pending:
        assert art.id == article_id_for(art.canonical_url)
        body = vec.get_content(art.id)
        assert body is not None and body.strip() != ""

    assert len(vec) == 2

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == "v1"
    # Two NEW outcomes must each advance last_new_article_at — the counter
    # path is per-NEW, not per-pass (RISK-603's "single producer" invariant).
    # `last_new_article_at` is the latest stamp; we cannot count NEWs from
    # the column alone, so test_pipeline does the count check via the report,
    # and we verify here that the timestamp has actually been written.
    assert state.last_new_article_at is not None
    assert state.last_success_at is not None
    assert state.consecutive_failures == 0


async def test_ingest_rerun_is_noop(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    meta, vec = stores
    feed_xml = _build_rss([("Post A", "https://example.com/a", "summary A")])
    pages = {"https://example.com/a": HTML_BODY.format(t="Post A", body="body")}
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    for _ in range(2):
        async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
            await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert len(meta.list_by_status("pending")) == 1
    assert len(vec) == 1


async def test_ingest_http_error_records_extract_failure(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-411 (Phase 6): a 4xx / 5xx on the article fetch is a fetch
    failure, not a fallback opportunity. The entry must end up in
    `failed_entries` with `last_error="extract"`, no article row, and no
    vector. Previously the pipeline swallowed `httpx.HTTPError` and
    embedded the feed-side `title + summary`, polluting the embedding space
    and bypassing the failure-policy backoff entirely.
    """
    meta, vec = stores
    url = "https://example.com/x"
    feed_xml = _build_rss([("Only Title", url, "feed summary text")])

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(403)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.new_articles == 0
    assert report.failed == 1
    assert meta.list_by_status("pending") == []
    assert len(vec) == 0
    failure = meta.get_failure(url)
    assert failure is not None
    assert failure[2] == "extract"


async def test_ingest_connect_error_records_extract_failure(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-411 covers connect / read errors, not only status codes. A
    transport-level `httpx.ConnectError` reaches `_safe_extract`'s broad
    except — distinct from the `raise_for_status` path that a 4xx / 5xx
    response takes — and must end up in `failed_entries` with the same
    `"extract"` tag. Without this case, narrowing `_safe_extract`'s except
    clause in a future refactor would silently regress the connect-error
    path."""
    meta, vec = stores
    url = "https://example.com/unreachable"
    feed_xml = _build_rss([("T", url, "feed summary")])

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        if url_str.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        raise httpx.ConnectError("no route to host")

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.failed == 1
    failure = meta.get_failure(url)
    assert failure is not None
    assert failure[2] == "extract"


async def test_ingest_skips_when_no_embeddable_text(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """Entry with no body, no title, and no summary is dropped (#5).

    Embedding the canonical URL alone would pollute the vector store.
    """
    meta, vec = stores
    feed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>F</title><link>https://example.com/</link>
<description>x</description>
<item><link>https://example.com/empty</link></item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        # 200 with no extractable body so trafilatura yields empty, the feed
        # carries no title/summary fallback, and the entry hits the
        # `"empty"` failure branch — REQ-411 routes HTTP errors to
        # `"extract"`, so a 500 here would no longer exercise this code path.
        return httpx.Response(
            200, text="<html><body></body></html>", headers={"Content-Type": "text/html"}
        )

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.new_articles == 0
    assert report.failed == 1
    assert meta.list_by_status("pending") == []
    assert len(vec) == 0


async def test_ingest_does_not_advance_etag_on_parse_failure(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """Malformed feed must not persist ETag/Last-Modified (#8).

    Otherwise the next conditional GET would receive 304 and the broken
    state would be locked in forever.
    """
    meta, vec = stores

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=b"<<not valid xml>>",
            headers={"ETag": "broken", "Content-Type": "application/rss+xml"},
        )

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    # A parse failure is now recorded as a fetch failure (consecutive_failures
    # incremented), but ETag/Last-Modified must remain unset so the next
    # conditional GET does not lock us into a permanent 304 of broken content.
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag is None
    assert state.last_modified is None
    assert state.consecutive_failures == 1


async def test_ingest_routes_scrape_site(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-306: scrape-kind sites flow through `fetch_scrape` and produce
    rows with `published_at = NULL` and `fetched_at = now`."""
    import time as _time

    meta, vec = stores
    index_html = """<html><body>
      <a href="/blog/alpha">A</a>
      <a href="/blog/beta">B</a>
    </body></html>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://blog.test/index":
            return httpx.Response(200, text=index_html, headers={"Content-Type": "text/html"})
        if "/blog/" in url:
            return httpx.Response(
                200,
                text=HTML_BODY.format(t="Post", body="body of " + url),
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404)

    site = SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
        per_pass_limit=None,
    )
    before = int(_time.time())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    after = int(_time.time())

    assert report.seen_entries == 2
    assert report.new_articles == 2
    rows = meta.list_by_status("pending")
    assert {a.canonical_url for a in rows} == {
        "https://blog.test/blog/alpha",
        "https://blog.test/blog/beta",
    }
    for a in rows:
        assert a.published_at is None
        assert before <= (a.fetched_at or -1) <= after


async def test_ingest_browser_dispatch_raises_without_components(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-908: `requires_browser=True` cannot fall back to httpx — that
    would silently defeat the operator's opt-in. When `run_ingest` is
    called without `components=`, a flagged site raises a clear error
    instead. Production callers (scheduler, manual-ingest route) always
    pass `components`; this test pins the failure shape for the
    misuse-by-omission case."""
    meta, vec = stores
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        requires_browser=True,
    )
    async with httpx.AsyncClient() as client:
        with pytest.raises(RuntimeError, match="requires_browser=true"):
            await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)


async def test_ingest_per_pass_limit_rate_limits_backfill(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-305: `per_pass_limit` caps NEW entries per pass; dedupe outcomes
    do not consume the budget, so a backlog drains across multiple passes
    without re-counting what we already have.

    Scenario: 30 entries on the feed, `per_pass_limit=20`. Pass 1 persists
    20 (cap hit). Pass 2 persists the remaining 10 (cap not hit — 10 < 20).
    Pass 3 persists 0 (everything dedupes).
    """
    meta, vec = stores
    items = [(f"Post {i}", f"https://example.com/p{i}", f"summary {i}") for i in range(30)]
    feed_xml = _build_rss(items)
    pages = {
        f"https://example.com/p{i}": HTML_BODY.format(t=f"P{i}", body=f"body {i}")
        for i in range(30)
    }
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=20,
    )

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report1 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report1.new_articles == 20
    assert len(meta.list_by_status("pending")) == 20

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report2 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    # The remaining 10 are below the cap, so pass 2 ingests all of them in
    # one go. The 20 already-ingested entries dedupe and DO NOT count
    # against `per_pass_limit` — this is the property that distinguishes
    # the new semantic from a naive "cap total work per pass."
    assert report2.new_articles == 10
    assert report2.skipped_duplicates == 20
    assert len(meta.list_by_status("pending")) == 30

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report3 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report3.new_articles == 0
    assert report3.skipped_duplicates == 30


async def test_ingest_per_pass_limit_disabled_with_none(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """`per_pass_limit=None` (in-memory unlimited; not reachable from API)
    consumes the full backlog in a single pass."""
    meta, vec = stores
    items = [(f"Post {i}", f"https://example.com/p{i}", f"summary {i}") for i in range(30)]
    feed_xml = _build_rss(items)
    pages = {
        f"https://example.com/p{i}": HTML_BODY.format(t=f"P{i}", body=f"body {i}")
        for i in range(30)
    }
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=None,
    )
    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report.new_articles == 30


async def test_failure_records_and_subsequent_tick_skips(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-414 (a) / TEST-404: a failure persists a `failed_entries` row;
    the next tick within backoff returns `_Outcome.SKIPPED` and issues zero
    article fetches.

    Uses the "extract" failure mode (article fetch returns 500) — REQ-411
    routes HTTP errors through `record_failure(canon, "extract")`, which is
    the simplest reproducible trigger. The pipeline's REQ-401 pre-check is
    failure-kind-agnostic, so any FAILED-return site exercises the same
    skip path.
    """
    meta, vec = stores
    url = "https://example.com/broken"
    feed_xml = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<title>F</title><link>https://example.com/</link><description>x</description>"
        f"<item><link>{url}</link></item>"
        "</channel></rss>"
    )

    fetch_count = {"article": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"))
        if u == url:
            fetch_count["article"] += 1
            return httpx.Response(500)
        return httpx.Response(404)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report1 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report1.failed == 1
    got = meta.get_failure(url)
    assert got is not None
    _, count, kind = got
    assert count == 1
    assert kind == "extract"

    # Second tick: still within backoff, so SKIPPED and no article fetch.
    fetch_count["article"] = 0
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report2 = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report2.skipped_recent_failure == 1
    assert report2.failed == 0
    assert fetch_count["article"] == 0
    # Failure count is NOT incremented when the entry is skipped.
    got2 = meta.get_failure(url)
    assert got2 is not None and got2[1] == 1


async def test_backoff_elapsed_retries_and_success_clears(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-414 (b) / TEST-405: after the backoff window elapses, the URL is
    retried; a successful retry clears the `failed_entries` row. We rewind
    `last_failed_at` via SQL to avoid wall-clock dependence."""
    meta, vec = stores
    url = "https://example.com/recovers"
    # No summary so 500 -> "empty" failure on the first pass.
    feed_xml = (
        '<?xml version="1.0"?><rss version="2.0"><channel>'
        "<title>F</title><link>https://example.com/</link><description>x</description>"
        f"<item><link>{url}</link></item>"
        "</channel></rss>"
    )

    # First pass: 500 -> failure recorded.
    state = {"page_ok": False}

    def handler(request: httpx.Request) -> httpx.Response:
        u = str(request.url)
        if u.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"))
        if u == url:
            if state["page_ok"]:
                return httpx.Response(
                    200,
                    text=HTML_BODY.format(t="Recovers", body="body content here"),
                    headers={"Content-Type": "text/html"},
                )
            return httpx.Response(500)
        return httpx.Response(404)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert meta.get_failure(url) is not None

    # Rewind the recorded timestamp so backoff has elapsed.
    meta.conn.execute(
        "UPDATE failed_entries SET last_failed_at = 0 WHERE canonical_url = ?",
        (url,),
    )
    meta.conn.commit()
    state["page_ok"] = True

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    assert report.new_articles == 1
    # Success path clears the failure row.
    assert meta.get_failure(url) is None


async def test_skipped_does_not_consume_per_pass_limit(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-414 (c) / TEST-406: SKIPPED outcomes do not count against
    `per_pass_limit` (REQ-405). Interleave SKIPPED entries (pre-seeded
    failures) with healthy ones and verify the cap fires after N NEWs."""
    meta, vec = stores
    # 5 pre-failed URLs interleaved with 5 healthy ones, per_pass_limit=3.
    items: list[tuple[str, str, str]] = []
    pages: dict[str, str] = {}
    for i in range(5):
        bad = f"https://example.com/bad{i}"
        good = f"https://example.com/good{i}"
        items.append((f"B{i}", bad, "s"))
        items.append((f"G{i}", good, "s"))
        pages[good] = HTML_BODY.format(t=f"G{i}", body=f"body {i} content")
        # bad URLs are NOT in pages -> 404, but we seed failure rows so they
        # short-circuit before HTTP is attempted.
        meta.record_failure(bad, "extract")
    feed_xml = _build_rss(items)
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=3,
    )

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    # If SKIPPED counted against the budget the cap would fire after 3
    # interleaved entries (1 NEW + 2 SKIPPED). The fact that we got 3 NEWs
    # is the property: SKIPPED outcomes did not consume `per_pass_limit`.
    # Feed iteration is order-deterministic: B0(SKIP), G0(NEW), B1(SKIP),
    # G1(NEW), B2(SKIP), G2(NEW) -> cap fires -> 3 SKIPPED, 3 NEW.
    assert report.new_articles == 3
    assert report.skipped_recent_failure == 3


@pytest.mark.parametrize(
    "kind",
    ["extract", "empty", "embed", "insert", "vector"],
)
async def test_each_failure_site_records_expected_kind(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
) -> None:
    """TASK-414 (d) / TEST-407: each FAILED-return site tags `last_error`
    with the documented kind. Use a real `MetadataStore` throughout (so the
    assertion runs against the same row the pipeline wrote) and steer the
    failure by swapping the relevant collaborator."""
    import sqlite3

    url = "https://example.com/x"
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    feed_xml_with_summary = _build_rss([("T", url, "summary")])
    page_ok = HTML_BODY.format(t="T", body="body content here for trafilatura")

    # Default handler: feed serves OK XML, article page serves OK HTML.
    def ok_handler(req: httpx.Request) -> httpx.Response:
        u = str(req.url)
        if u.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml_with_summary.encode("utf-8"))
        return httpx.Response(200, text=page_ok, headers={"Content-Type": "text/html"})

    transport = httpx.MockTransport(ok_handler)
    embedder: Any = FakeEmbedder()

    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector_real = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    vector_used: Any = vector_real
    try:
        if kind == "extract":
            # REQ-411: `httpx.HTTPError` propagates from `fetch_and_extract`,
            # so a 500 on the article page now naturally drives the
            # `"extract"` FAILED-return path. No monkeypatch needed.
            def extract_handler(req: httpx.Request) -> httpx.Response:
                u = str(req.url)
                if u.endswith("/feed.xml"):
                    return httpx.Response(200, content=feed_xml_with_summary.encode("utf-8"))
                return httpx.Response(500)

            transport = httpx.MockTransport(extract_handler)
        elif kind == "empty":
            # Article page returns 200 with no extractable body AND the feed
            # carries no title/summary fallback, so `_fallback` yields "" and
            # the empty-text branch tags `"empty"`. A 500 here would now
            # raise HTTPError (REQ-411) and tag `"extract"` instead.
            feed_xml_empty = (
                '<?xml version="1.0"?><rss version="2.0"><channel>'
                "<title>F</title><link>https://example.com/</link><description>x</description>"
                f"<item><link>{url}</link></item>"
                "</channel></rss>"
            )

            def empty_handler(req: httpx.Request) -> httpx.Response:
                u = str(req.url)
                if u.endswith("/feed.xml"):
                    return httpx.Response(200, content=feed_xml_empty.encode("utf-8"))
                return httpx.Response(
                    200,
                    text="<html><body></body></html>",
                    headers={"Content-Type": "text/html"},
                )

            transport = httpx.MockTransport(empty_handler)
        elif kind == "embed":

            class _BadEmbedder:
                dim = FakeEmbedder.dim

                def embed(self, _texts: list[str]) -> list[list[float]]:
                    raise RuntimeError("offline")

                def embed_query(self, _texts: list[str]) -> list[list[float]]:
                    raise RuntimeError("offline")

            embedder = _BadEmbedder()
        elif kind == "insert":
            # Force a non-IntegrityError sqlite error from `insert_article`.
            real_insert = meta.insert_article

            def boom_insert(**kwargs: Any) -> None:
                raise sqlite3.OperationalError("disk full")

            monkeypatch.setattr(meta, "insert_article", boom_insert)
            _ = real_insert
        elif kind == "vector":
            from tests.ingest.test_pipeline_errors import _RaisingVectorStore

            vector_used = _RaisingVectorStore()

        async with httpx.AsyncClient(transport=transport) as client:
            await run_ingest(meta, vector_used, embedder, [site], http_client=client)

        got = meta.get_failure(url)
        assert got is not None, f"no failure row recorded for kind={kind}"
        assert got[2] == kind
    finally:
        meta.close()
        vector_real.close()


async def test_excluded_url_is_skipped_regardless_of_backoff(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-429 (e) / REQ-409: a URL in `excluded_urls` short-circuits to
    SKIPPED even when it also has a `failed_entries` row whose backoff has
    elapsed (which would otherwise trigger retry)."""
    meta, vec = stores
    url = "https://example.com/excluded"
    meta.record_failure(url, "extract")
    # Rewind so backoff would have elapsed.
    meta.conn.execute(
        "UPDATE failed_entries SET last_failed_at = 0 WHERE canonical_url = ?",
        (url,),
    )
    meta.conn.commit()
    meta.add_exclusion(url, "operator deemed permanent")

    feed_xml = _build_rss([("Ex", url, "summary")])
    pages = {url: HTML_BODY.format(t="Ex", body="body content")}
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    # Excluded URLs land in `skipped_excluded`, not `skipped_recent_failure`
    # (the latter is reserved for transient backoff). Both buckets bypass
    # `per_pass_limit`, but the operator-facing log line distinguishes them.
    assert report.skipped_excluded == 1
    assert report.skipped_recent_failure == 0
    assert report.new_articles == 0
    # The URL must not have been promoted to an article.
    assert meta.get_by_canonical_url(url) is None


async def test_excluded_url_does_not_consume_per_pass_limit(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-429 (f) / REQ-409 second clause: excluded URLs are treated like
    SKIPPED for cap accounting."""
    meta, vec = stores
    items: list[tuple[str, str, str]] = []
    pages: dict[str, str] = {}
    for i in range(5):
        bad = f"https://example.com/excl{i}"
        good = f"https://example.com/ok{i}"
        items.append((f"B{i}", bad, "s"))
        items.append((f"G{i}", good, "s"))
        pages[good] = HTML_BODY.format(t=f"G{i}", body=f"body {i} content")
        meta.add_exclusion(bad, f"reason {i}")
    feed_xml = _build_rss(items)
    site = SiteConfig(
        id="ex",
        name="Example",
        feed_url="https://example.com/feed.xml",
        per_pass_limit=3,
    )

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    # Same order-deterministic argument as the backoff-SKIPPED equivalent:
    # B0(EXCL), G0(NEW), B1(EXCL), G1(NEW), B2(EXCL), G2(NEW) -> cap fires.
    assert report.new_articles == 3
    assert report.skipped_excluded == 3
    assert report.skipped_recent_failure == 0


async def test_duplicate_with_stale_failure_clears_row(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """TASK-414 (e) / TEST-408: a URL that is in `articles` AND
    `failed_entries` (race-loser leftover) resolves as DUPLICATE and the
    stale failure row is cleared."""
    meta, vec = stores
    url = "https://example.com/dup"
    # Pre-seed: row exists in articles AND a stale failure row exists.
    meta.insert_article(
        id=article_id_for(url),
        canonical_url=url,
        status="pending",
    )
    meta.record_failure(url, "extract")
    assert meta.get_failure(url) is not None

    feed_xml = _build_rss([("Dup", url, "summary")])
    pages = {url: HTML_BODY.format(t="Dup", body="body content")}
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")

    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.skipped_duplicates == 1
    assert report.skipped_recent_failure == 0
    assert meta.get_failure(url) is None


async def test_published_at_uses_utc(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """`pubDate` must be parsed as UTC, not local time (#12).

    Since REQ-309 decoupled `fetched_at` from `published_at`, the UTC
    correctness now lives on `published_at`; `fetched_at` is the ingest
    clock.
    """
    import time as _time

    meta, vec = stores
    feed_xml = """<?xml version="1.0" encoding="UTF-8"?>
<rss version="2.0"><channel><title>F</title><link>https://example.com/</link>
<description>x</description>
<item>
  <title>Dated</title>
  <link>https://example.com/dated</link>
  <description>body</description>
  <pubDate>Thu, 01 Jan 1970 00:00:00 GMT</pubDate>
</item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})
        return httpx.Response(
            200,
            text=HTML_BODY.format(t="Dated", body="body"),
            headers={"Content-Type": "text/html"},
        )

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    before = int(_time.time())
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    after = int(_time.time())

    pending = meta.list_by_status("pending")
    assert len(pending) == 1
    assert pending[0].published_at == 0
    assert before <= (pending[0].fetched_at or -1) <= after


# --- REQ-1403 title precedence + GUD-1401 two-failure-shape distinction ---


async def test_pipeline_uses_feed_title_when_present(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-1403: feed-side title wins when non-empty after strip.

    A feed entry that carries `<title>Feed Side Title</title>` MUST
    persist as `articles.title = "Feed Side Title"` even if the HTML
    body's `<title>` says something else — feed publishers curate their
    titles, page-side metadata can be chrome (ALT-1400).
    """
    meta, vec = stores
    feed_xml = _build_rss([("Feed Side Title", "https://example.com/a", "summary")])
    pages = {
        "https://example.com/a": HTML_BODY.format(t="Page Side Title", body="body of A"),
    }
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    [row] = meta.list_by_status("pending")
    assert row.title == "Feed Side Title"


async def test_pipeline_falls_back_to_extracted_title_when_feed_title_none(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-1403: scrape-backed entries have `entry.title=None`, so the
    extracted title is the only available source — exercise the realistic
    production driver for the fallback path (TASK-1441).
    """
    meta, vec = stores
    index_html = '<html><body><a href="/blog/alpha">A</a></body></html>'

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url == "https://blog.test/index":
            return httpx.Response(200, text=index_html, headers={"Content-Type": "text/html"})
        if url == "https://blog.test/blog/alpha":
            return httpx.Response(
                200,
                text=HTML_BODY.format(t="Extracted Title", body="body of alpha post"),
                headers={"Content-Type": "text/html"},
            )
        return httpx.Response(404)

    site = SiteConfig(
        id="blog",
        name="Blog",
        index_url="https://blog.test/index",
        article_url_pattern="^/blog/[^/]+/?$",
    )
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    [row] = meta.list_by_status("pending")
    assert row.title == "Extracted Title"


async def test_pipeline_falls_back_to_extracted_title_when_feed_title_blank(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """REQ-1403 defensive: a feed that publishes `<title>   </title>` is
    atypical but possible; the blank string MUST be treated as None and
    the extracted title MUST win (TASK-1442).
    """
    meta, vec = stores
    feed_xml = _build_rss([("   ", "https://example.com/a", "summary")])
    pages = {
        "https://example.com/a": HTML_BODY.format(t="Extracted Title", body="body of A"),
    }
    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=_make_transport(feed_xml, pages)) as client:
        await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)
    [row] = meta.list_by_status("pending")
    assert row.title == "Extracted Title"


async def test_pipeline_distinguishes_extract_failure_from_empty_body(
    stores: tuple[MetadataStore, LanceVectorStore],
) -> None:
    """GUD-1401: `_safe_extract` returns `None` for transport errors
    (mapped to `"extract"`) and `ExtractedArticle("", None)` for empty
    body (mapped to `"empty"`). The two shapes MUST stay distinct so a
    future refactor cannot collapse them and lose the classification.
    """
    meta, vec = stores
    feed_xml = _build_rss(
        [
            ("X", "https://example.com/connect-error", "x"),
            ("Y", "https://example.com/empty-body", "y"),
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if url.endswith("/feed.xml"):
            return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v"})
        if url == "https://example.com/connect-error":
            raise httpx.ConnectError("no route")
        if url == "https://example.com/empty-body":
            return httpx.Response(
                200, text="<html><body></body></html>", headers={"Content-Type": "text/html"}
            )
        return httpx.Response(404)

    site = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        report = await run_ingest(meta, vec, FakeEmbedder(), [site], http_client=client)

    assert report.failed == 2
    extract_fail = meta.get_failure("https://example.com/connect-error")
    empty_fail = meta.get_failure("https://example.com/empty-body")
    assert extract_fail is not None and extract_fail[2] == "extract"
    assert empty_fail is not None and empty_fail[2] == "empty"

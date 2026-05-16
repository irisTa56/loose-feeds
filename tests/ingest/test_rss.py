"""Conditional-GET behavior for `fetch_feed` (REQ-001).

Covers the 304/HTTPError/>=400 branches and the contract that feed_state is
only persisted on a successful 2xx parse — a malformed feed must NOT lock
us into a permanent 304 by storing its ETag.
"""

from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.sites import SiteConfig
from loose_feeds.ingest.rss import fetch_feed
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def meta(tmp_path: Path) -> Iterator[MetadataStore]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    store = MetadataStore(tmp_path / "loose-feeds.db")
    try:
        yield store
    finally:
        store.close()


SITE = SiteConfig(id="ex", name="Example", feed_url="https://example.com/feed.xml")


async def test_fetch_feed_returns_empty_on_http_error(meta: MetadataStore) -> None:
    """Transport failure surfaces empty entries and increments consecutive_failures."""

    def handler(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("boom")

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 1
    assert state.last_success_at is None


async def test_fetch_feed_returns_empty_on_4xx(meta: MetadataStore) -> None:
    """A 4xx/5xx response is logged and recorded as a fetch failure."""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 1
    assert state.last_success_at is None


async def test_fetch_feed_failure_sequence_then_recovery(meta: MetadataStore) -> None:
    """Three failures push consecutive_failures to 3; one success zeros it.

    Guards against happy-path-only test regression: the counter must climb
    monotonically and reset on success.
    """
    fail_handler = httpx.MockTransport(lambda _: httpx.Response(503))
    feed_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
        b"<link>https://example.com/</link><description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<description>y</description></item></channel></rss>"
    )
    ok_handler = httpx.MockTransport(
        lambda _: httpx.Response(200, content=feed_xml, headers={"ETag": "v1"})
    )

    async with httpx.AsyncClient(transport=fail_handler) as client:
        await fetch_feed(SITE, meta, client=client)
        await fetch_feed(SITE, meta, client=client)
        await fetch_feed(SITE, meta, client=client)
    state = meta.get_feed_state("ex")
    assert state is not None and state.consecutive_failures == 3

    async with httpx.AsyncClient(transport=ok_handler) as client:
        await fetch_feed(SITE, meta, client=client)
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.consecutive_failures == 0
    assert state.last_success_at is not None


async def test_fetch_feed_304_refreshes_only_last_fetched_at(meta: MetadataStore) -> None:
    """On 304 we keep ETag/Last-Modified untouched and only bump last_fetched_at."""
    meta.upsert_feed_state(
        "ex", etag='W/"abc"', last_modified="Wed, 01 Jan 2025 00:00:00 GMT", last_fetched_at=1
    )

    seen_headers: dict[str, str] = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.update(dict(request.headers))
        return httpx.Response(304)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert entries == []
    # Conditional headers were sent (covers _conditional_headers branches).
    assert seen_headers.get("if-none-match") == 'W/"abc"'
    assert seen_headers.get("if-modified-since") == "Wed, 01 Jan 2025 00:00:00 GMT"

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == 'W/"abc"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state.last_fetched_at is not None and state.last_fetched_at > 1


async def test_fetch_feed_200_without_etag_preserves_prior_etag(
    meta: MetadataStore,
) -> None:
    """A 200 response that omits ETag must not clear a previously-stored ETag.

    Pins the COALESCE("None means preserve") contract on the success path;
    a future regression that drops the COALESCE would silently strip the
    conditional-GET headers and cost a full re-fetch every tick.
    """
    meta.upsert_feed_state(
        "ex",
        etag='W/"old"',
        last_modified="Wed, 01 Jan 2025 00:00:00 GMT",
        last_fetched_at=1,
    )
    feed_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
        b"<link>https://example.com/</link><description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<description>y</description></item></channel></rss>"
    )

    def handler(_: httpx.Request) -> httpx.Response:
        # Deliberately no ETag / Last-Modified on the response.
        return httpx.Response(200, content=feed_xml)

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        await fetch_feed(SITE, meta, client=client)

    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.etag == 'W/"old"'
    assert state.last_modified == "Wed, 01 Jan 2025 00:00:00 GMT"
    assert state.last_success_at is not None
    assert state.consecutive_failures == 0


async def test_fetch_feed_skips_entries_without_link(meta: MetadataStore) -> None:
    """Items missing <link> are silently dropped, others are kept."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>no link here</title><description>x</description></item>
<item><title>has link</title><link>https://example.com/a</link><description>y</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"), headers={"ETag": "v1"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/a"]


async def test_fetch_feed_resolves_relative_entry_links(meta: MetadataStore) -> None:
    """Feeds without `xml:base` sometimes emit relative `<link>` paths even when
    the channel-level `<link>` is absolute (the actual shape behind the original
    bug report). feedparser hands the entry link back verbatim; the ingester
    resolves it against the feed URL so downstream `httpx.get` doesn't raise
    `unknown url type` and the failure UI carries an identifiable host."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>rel</title><link>/blog/2019/09/25/2.7.0/</link><description>y</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/blog/2019/09/25/2.7.0/"]


async def test_fetch_feed_resolves_against_redirected_feed_url(
    meta: MetadataStore,
) -> None:
    """When the feed URL 301s to a different host, relative entry links must
    resolve against the *post-redirect* URL — that is the host that's actually
    serving the entries, and the host the operator needs to see in the failure
    UI. Resolving against `site.feed_url` instead would silently rewrite every
    entry to the stale pre-redirect host."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://new.example.org/</link><description>x</description>
<item><title>rel</title><link>/posts/42</link><description>y</description></item>
</channel></rss>"""

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.host == "example.com":
            return httpx.Response(301, headers={"Location": "https://new.example.org/feed.xml"})
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://new.example.org/posts/42"]


async def test_fetch_feed_preserves_cross_host_entry_links(meta: MetadataStore) -> None:
    """Syndication aggregators legitimately point entries at third-party hosts;
    REQ-002 dedupe handles the resulting overlap across sites. Locks in the
    intentional asymmetry vs. `ingest/scrape.py` (which enforces same-host
    because `sites.toml` binds a single index host)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>off</title><link>https://other.example.net/a</link><description>y</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://other.example.net/a"]


async def test_fetch_feed_drops_non_http_entry_links(meta: MetadataStore) -> None:
    """`javascript:` / `mailto:` and similar non-http(s) links would round-trip
    through `urljoin` unchanged and explode in httpx; drop them at ingest."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>js</title><link>javascript:void(0)</link><description>y</description></item>
<item><title>ok</title><link>https://example.com/a</link><description>z</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/a"]


async def test_fetch_feed_records_entries_observed_advances_empty_counter(
    meta: MetadataStore,
) -> None:
    """A 200 with zero parsed entries advances `consecutive_empty_passes`;
    a 200 with one or more parsed entries resets it. Pin the end-to-end
    wire so a future refactor of `fetch_feed`'s success branch cannot drop
    the `entries_observed` kwarg silently."""
    empty_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"</channel></rss>"
    )
    nonempty_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<description>y</description></item>"
        b"</channel></rss>"
    )

    empty_handler = httpx.MockTransport(lambda _: httpx.Response(200, content=empty_xml))
    nonempty_handler = httpx.MockTransport(lambda _: httpx.Response(200, content=nonempty_xml))

    async with httpx.AsyncClient(transport=empty_handler) as client:
        await fetch_feed(SITE, meta, client=client)
        s = meta.get_feed_state("ex")
        assert s is not None and s.consecutive_empty_passes == 1
        await fetch_feed(SITE, meta, client=client)
        s = meta.get_feed_state("ex")
        assert s is not None and s.consecutive_empty_passes == 2

    async with httpx.AsyncClient(transport=nonempty_handler) as client:
        await fetch_feed(SITE, meta, client=client)
        s = meta.get_feed_state("ex")
        assert s is not None and s.consecutive_empty_passes == 0


async def test_fetch_feed_304_does_not_advance_empty_counter(
    meta: MetadataStore,
) -> None:
    """A 304 from a stable feed must NOT advance `consecutive_empty_passes`.
    Conditional GET on an unchanged feed is the steady state for a healthy
    site; without this carve-out every cache hit after the first would
    trip `empty` on the next tick."""
    # Seed an empty pass so the counter is non-zero — makes "unchanged by 304"
    # observable in both directions.
    empty_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"</channel></rss>"
    )
    empty_handler = httpx.MockTransport(lambda _: httpx.Response(200, content=empty_xml))
    async with httpx.AsyncClient(transport=empty_handler) as client:
        await fetch_feed(SITE, meta, client=client)
    s = meta.get_feed_state("ex")
    assert s is not None and s.consecutive_empty_passes == 1

    not_modified_handler = httpx.MockTransport(lambda _: httpx.Response(304))
    async with httpx.AsyncClient(transport=not_modified_handler) as client:
        await fetch_feed(SITE, meta, client=client)
    s = meta.get_feed_state("ex")
    assert s is not None and s.consecutive_empty_passes == 1


async def test_fetch_feed_age_filter_does_not_advance_empty_counter(
    meta: MetadataStore,
) -> None:
    """A feed that ships 20 year-0001 entries every tick is not in a soft-error
    state — the age filter is doing its job. The empty counter must reflect
    what the FEED delivered, not what the filter let through. Otherwise
    every parquet-shaped site would trip `empty` on its second tick and the
    badge would mean "filter is on" instead of "feed broken"."""
    year_0001_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"<item><title>a</title><link>https://example.com/a</link>"
        b"<pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate>"
        b"<description>y</description></item>"
        b"</channel></rss>"
    )
    handler = httpx.MockTransport(lambda _: httpx.Response(200, content=year_0001_xml))
    async with httpx.AsyncClient(transport=handler) as client:
        await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)
        await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)
    s = meta.get_feed_state("ex")
    assert s is not None and s.consecutive_empty_passes == 0


async def test_fetch_feed_partial_age_filter_does_not_advance_empty_counter(
    meta: MetadataStore,
) -> None:
    """The more realistic case: filter drops SOME entries, raw count stays
    positive. Empty counter still must not advance — the partial-drop path
    is structurally the same as the all-drop path for this signal."""
    mixed_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"<item><title>old</title><link>https://example.com/a</link>"
        b"<pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate>"
        b"<description>y</description></item>"
        b"<item><title>kept</title><link>https://example.com/b</link>"
        b"<pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate>"
        b"<description>z</description></item>"
        b"</channel></rss>"
    )
    handler = httpx.MockTransport(lambda _: httpx.Response(200, content=mixed_xml))
    async with httpx.AsyncClient(transport=handler) as client:
        await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)
        await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)
    s = meta.get_feed_state("ex")
    assert s is not None and s.consecutive_empty_passes == 0


async def test_fetch_feed_unresolvable_links_advance_empty_counter(
    meta: MetadataStore,
) -> None:
    """A feed that emits entries but every `<link>` is `javascript:` /
    fragment-only / similar (post-`resolve_link` count is zero) IS a
    soft-error state, distinct from the age-filter case. The feed is
    delivering DOM nodes but no ingestable URLs — symptom of a broken
    publish pipeline on the source side."""
    js_only_xml = (
        b'<?xml version="1.0"?><rss version="2.0"><channel>'
        b"<title>F</title><link>https://example.com/</link>"
        b"<description>x</description>"
        b"<item><title>js</title><link>javascript:void(0)</link>"
        b"<description>y</description></item>"
        b"<item><title>frag</title><link>#section</link>"
        b"<description>z</description></item>"
        b"</channel></rss>"
    )
    handler = httpx.MockTransport(lambda _: httpx.Response(200, content=js_only_xml))
    async with httpx.AsyncClient(transport=handler) as client:
        await fetch_feed(SITE, meta, client=client)
        s = meta.get_feed_state("ex")
        assert s is not None and s.consecutive_empty_passes == 1
        await fetch_feed(SITE, meta, client=client)
        s = meta.get_feed_state("ex")
        assert s is not None and s.consecutive_empty_passes == 2


async def test_fetch_feed_drops_dated_entries_older_than_max_age(
    meta: MetadataStore,
) -> None:
    """`max_article_age_days` filters dated entries whose `published_at` is
    older than the cutoff. Undated entries pass through. The motivating case
    is Hugo's `index.xml` for an undated docs site emitting
    `pubDate: Mon, 01 Jan 0001 ...` for every page; the year-0001 timestamp
    is a large negative epoch and gets dropped here."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>year-0001</title><link>https://example.com/a</link>
  <pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>
<item><title>recent</title><link>https://example.com/b</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
<item><title>undated</title><link>https://example.com/c</link></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    # Use a 100-year window so year-2025 stays in regardless of when the test
    # actually runs (avoids a system-clock-dependent assertion). The point of
    # the filter is to drop the year-0001 Hugo placeholder, not to enforce a
    # specific recency threshold.
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)

    assert [e.url for e in entries] == [
        "https://example.com/b",
        "https://example.com/c",
    ]


async def test_fetch_feed_records_last_entry_published_from_unfiltered_set(
    meta: MetadataStore,
) -> None:
    """`last_entry_published_at` is the *declared* latest pubDate, computed
    before the age filter runs. Site-health uses `last_new_article_at` for the
    staleness badge — `last_entry_published_at` is informational metadata on
    the detail page. Computing it from the unfiltered set preserves the
    diagnostic signal: a Hugo year-0001 feed shows year-0001 here (telling
    the operator why `max_article_age_days` is doing work), and a feed whose
    newest entry is older than the configured window still shows that age
    (so the operator can see the feed has gone quiet)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>old</title><link>https://example.com/a</link>
  <pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>
<item><title>kept</title><link>https://example.com/b</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        # Window dropping the year-0001 entry but keeping year-2025.
        entries = await fetch_feed(SITE, meta, client=client, max_article_age_days=365 * 100)

    # year-0001 is filtered out of the returned entries...
    assert [e.url for e in entries] == ["https://example.com/b"]
    # ...but the feed-state row records the unfiltered max — in this case the
    # year-2025 entry, which is the actual latest declared pubDate.
    state = meta.get_feed_state("ex")
    assert state is not None
    assert state.last_entry_published_at is not None
    # 2025-01-01 UTC is 1735689600.
    assert state.last_entry_published_at == 1735689600


async def test_fetch_feed_max_age_none_passes_all_entries(meta: MetadataStore) -> None:
    """`max_article_age_days=None` (default) disables the filter; even the
    year-0001 placeholder gets through. Pins the opt-in contract."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>year-0001</title><link>https://example.com/a</link>
  <pubDate>Mon, 01 Jan 0001 00:00:00 +0000</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/a"]


async def test_fetch_feed_drops_fragment_only_entry_links(meta: MetadataStore) -> None:
    """`<link>#section</link>` resolves to `feed_url#section` and then loses
    its fragment via `canonicalize`, leaving a phantom article record keyed at
    the feed URL itself. Drop fragment-only hrefs at the resolver."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>frag</title><link>#section</link><description>y</description></item>
<item><title>ok</title><link>https://example.com/a</link><description>z</description></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == ["https://example.com/a"]


async def test_fetch_feed_sorts_by_published_at_desc(meta: MetadataStore) -> None:
    """Entries with parseable dates are returned newest-first; this guards the
    `per_pass_limit` contract for sources whose source order is not reverse
    chronological (e.g. akash.network/blog.xml is sorted by title)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>old</title><link>https://example.com/old</link>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>newest</title><link>https://example.com/new</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
<item><title>middle</title><link>https://example.com/mid</link>
  <pubDate>Mon, 01 Jul 2024 00:00:00 GMT</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/new",
        "https://example.com/mid",
        "https://example.com/old",
    ]


async def test_fetch_feed_equal_published_at_preserves_source_order(
    meta: MetadataStore,
) -> None:
    """When multiple entries share the exact same `pubDate` (e.g. a bulk
    import stamped at midnight UTC), the stable sort keeps their source
    order — otherwise `per_pass_limit` consumption becomes non-deterministic
    across passes."""
    same_date = "Wed, 01 Jan 2025 00:00:00 GMT"
    feed_xml = f"""<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>first</title><link>https://example.com/a</link>
  <pubDate>{same_date}</pubDate></item>
<item><title>second</title><link>https://example.com/b</link>
  <pubDate>{same_date}</pubDate></item>
<item><title>third</title><link>https://example.com/c</link>
  <pubDate>{same_date}</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/a",
        "https://example.com/b",
        "https://example.com/c",
    ]


async def test_fetch_feed_undated_entries_keep_source_order_at_tail(
    meta: MetadataStore,
) -> None:
    """Mixed: dated entries come first sorted desc, undated entries keep
    their original source order at the tail (stable sort)."""
    feed_xml = """<?xml version="1.0"?><rss version="2.0"><channel>
<title>F</title><link>https://example.com/</link><description>x</description>
<item><title>no-date-first</title><link>https://example.com/u1</link></item>
<item><title>dated-old</title><link>https://example.com/d1</link>
  <pubDate>Mon, 01 Jan 2024 00:00:00 GMT</pubDate></item>
<item><title>no-date-second</title><link>https://example.com/u2</link></item>
<item><title>dated-new</title><link>https://example.com/d2</link>
  <pubDate>Wed, 01 Jan 2025 00:00:00 GMT</pubDate></item>
</channel></rss>"""

    def handler(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=feed_xml.encode("utf-8"))

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        entries = await fetch_feed(SITE, meta, client=client)

    assert [e.url for e in entries] == [
        "https://example.com/d2",
        "https://example.com/d1",
        "https://example.com/u1",
        "https://example.com/u2",
    ]

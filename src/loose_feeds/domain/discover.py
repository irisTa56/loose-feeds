"""RSS / Atom feed auto-discovery from an arbitrary site URL.

Shared by HTTP `POST /api/sites/discover` and the HTMX `/ui/sites/discover`
fragment endpoint. All outbound fetches go through a `_Fetcher` callable
so SSRF mitigation is applied uniformly at every hop — initial URL,
redirect targets, and each candidate feed URL. Two implementations:

- `_safe_fetch` (default): httpx + `_check_safe_host` (private-IP guard).
- `_browser_safe_fetch` (opt-in via `discover_site(..., use_browser=True)`):
  routes through Playwright so Cloudflare-challenged / JS-rendered sites
  can be registered through the same UX (REQ-911 extension). The
  browser path's SSRF is enforced by `AllowlistOverride` + the existing
  `context.route` guard (REQ-913).
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
import time
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import NamedTuple
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from selectolax.parser import HTMLParser

from loose_feeds.domain.components import Components
from loose_feeds.domain.feed_entries import filter_by_age, prepare_feed_entries
from loose_feeds.domain.url import resolve_link

# `ingest/browser.py` imports `UnsafeURLError` from this module at its
# module top, so importing from `ingest.browser` at our module top
# would create a cycle. The browser-path helpers (`AllowlistOverride`,
# `BrowserFetchError`, `_fetch_raw_via_browser`) are therefore imported
# lazily inside the two functions that use them. The cycle is the
# load-bearing reason — the prior reviewer suggestion to consolidate
# at module level cannot apply until `UnsafeURLError` moves to a
# transport-neutral location.

logger = logging.getLogger(__name__)

_DEFAULT_TIMEOUT = httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)
_MAX_BODY_BYTES = 2 * 1024 * 1024  # NFR-001: 2 MiB
_MAX_REDIRECTS = 5
_FEED_TYPES: dict[str, str] = {
    "application/rss+xml": "rss",
    "application/atom+xml": "atom",
    "application/xml": "rss",
    "text/xml": "rss",
}

# REQ-301 / NFR-302: typical RSS / Atom suffixes. Joined against both the host
# root and the directory portion of the input URL. The 12-URL cap on the
# combined list keeps registration latency bounded.
_TYPICAL_FEED_SUFFIXES: tuple[str, ...] = (
    "feed.xml",
    "rss.xml",
    "atom.xml",
    "index.xml",
    "feed",
    "rss",
)
_TYPICAL_PATH_CAP = 12


class DiscoveryError(Exception):
    """Base class for discovery failures."""


class UnreachableURLError(DiscoveryError):
    """The given URL could not be fetched (DNS, timeout, non-2xx, oversize)."""


class UnsafeURLError(DiscoveryError):
    """The given URL targets a non-public address or non-http(s) scheme."""


class DiscoveryRejection(DiscoveryError):  # noqa: N818
    """Discovery cannot produce candidates for an actionable reason.

    Distinct from `UnreachableURLError` (transport failure). Carries a
    machine-readable `reason` so HTTP / MCP boundaries can map it to a
    user-facing error category (TASK-308 / TASK-309).
    """

    def __init__(self, message: str, *, reason: str) -> None:
        super().__init__(message)
        self.reason = reason


@dataclass(frozen=True)
class _FetchedBody:
    """Buffered result of a `_safe_fetch` call.

    Returning this instead of an `httpx.Response` keeps us off `Response`'s
    private `_content` slot — the streaming + size-cap path means we can't
    use `response.content` directly after the `stream` context exits, and
    constructing a fresh `Response` to wrap the buffer would re-introduce the
    same coupling. A small purpose-built record carries exactly what callers
    need.
    """

    url: str
    status_code: int
    headers: httpx.Headers
    content: bytes


@dataclass(frozen=True)
class DiscoveryCandidate:
    feed_url: str
    feed_type: str  # "rss" | "atom" | "scrape"
    title: str
    entry_count: int
    suggested_id: str
    suggested_name: str
    sample_urls: tuple[str, ...] = ()
    # Populated only when `feed_type == "scrape"`. For RSS/Atom both are
    # empty strings; the field carries the URL the scrape ingester polls
    # plus the regex it applies to in-host `<a href>` paths.
    index_url: str = ""
    article_url_pattern: str = ""
    # How many of `entry_count` entries carried a parseable publication
    # date. The ingest pipeline sorts dated entries first (see
    # `domain/feed_entries.py::prepare_feed_entries`), so a value <
    # `entry_count` means `per_pass_limit` will degrade to source order
    # for the undated tail.
    # Always 0 for scrape candidates (URL-pattern enumeration cannot derive
    # a publication date).
    dated_entry_count: int = 0
    # True when the feed parsed with raw entries but ALL of them fell
    # outside the operator's `max_article_age_days` window. `entry_count`
    # is 0 in this case; `sample_urls` is populated from the pre-filter
    # entry list so the operator can still click through and verify the
    # feed matches the section they pointed at (REQ-303 verifiability).
    # The UI surfaces a clear "out-of-window preview" label so these are
    # not mistaken for entries ingest will consume on the next pass.
    out_of_window: bool = False


class _ValidatedFeed(NamedTuple):
    """Result of `_validate_candidate`. Named so adding a field doesn't
    cascade through three tuple signatures in `_gather_validated`."""

    feed_url: str
    feed_type: str
    title: str
    entry_count: int
    sample_urls: tuple[str, ...]
    dated_entry_count: int
    out_of_window: bool


@dataclass(frozen=True)
class DiscoveryResult:
    source_url: str
    candidates: tuple[DiscoveryCandidate, ...]


# --- SSRF-guarded fetch -----------------------------------------------------


def _resolve_addrs(host: str) -> list[str]:
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror as exc:
        raise UnreachableURLError(f"dns lookup failed for {host!r}: {exc}") from exc
    return [str(info[4][0]) for info in infos]


def _check_safe_host(host: str) -> None:
    if not host:
        raise UnsafeURLError("missing host")
    for addr in _resolve_addrs(host):
        try:
            ip = ipaddress.ip_address(addr)
        except ValueError:
            continue
        # Unwrap IPv4-mapped IPv6 (`::ffff:10.0.0.1`) before checking
        # category flags — `IPv6Address.is_private` does not consider the
        # embedded IPv4 address, so without this an attacker can bypass the
        # RFC1918 guard by encoding the target as an IPv6 mapped literal.
        mapped = getattr(ip, "ipv4_mapped", None)
        if mapped is not None:
            ip = mapped
        if (
            ip.is_private
            or ip.is_loopback
            or ip.is_link_local
            or ip.is_multicast
            or ip.is_reserved
            or ip.is_unspecified
        ):
            raise UnsafeURLError(f"refusing to fetch private/loopback address {addr}")


async def _safe_fetch(
    url: str,
    http_client: httpx.AsyncClient,
    *,
    max_hops: int = _MAX_REDIRECTS,
) -> _FetchedBody:
    """Fetch *url* with SSRF guards (SEC-001).

    Every redirect hop re-enters this function so `httpx`'s auto-follow path
    (which would skip the guard) is not used.
    """
    current = url
    for _ in range(max_hops + 1):
        parts = urlsplit(current)
        if parts.scheme not in ("http", "https"):
            raise UnsafeURLError(f"unsupported scheme: {parts.scheme!r}")
        host = parts.hostname or ""
        _check_safe_host(host)

        try:
            async with http_client.stream(
                "GET",
                current,
                follow_redirects=False,
                timeout=_DEFAULT_TIMEOUT,
            ) as response:
                if response.is_redirect:
                    location = response.headers.get("location")
                    if not location:
                        raise UnreachableURLError(f"redirect without Location at {current}")
                    current = urljoin(current, location)
                    continue

                if response.status_code >= 400:
                    raise UnreachableURLError(f"http {response.status_code} for {current}")

                buf = bytearray()
                async for chunk in response.aiter_bytes():
                    buf.extend(chunk)
                    if len(buf) > _MAX_BODY_BYTES:
                        raise UnreachableURLError(
                            f"response body exceeds {_MAX_BODY_BYTES} bytes at {current}"
                        )
                return _FetchedBody(
                    url=str(response.url),
                    status_code=response.status_code,
                    headers=response.headers,
                    content=bytes(buf),
                )
        except httpx.HTTPError as exc:
            raise UnreachableURLError(f"fetch failed for {current}: {exc}") from exc

    raise UnreachableURLError(f"too many redirects starting from {url}")


# `_Fetcher` is the abstraction discover internals consume so the same
# logic runs against either `_safe_fetch` (httpx + private-IP guard) or
# `_browser_safe_fetch` (Playwright + route-guard allowlist). The
# returned `_FetchedBody.url` is the post-redirect URL, the headers
# carry `Content-Type` for downstream feed-type classification, and the
# body is the raw bytes feedparser / HTML parser consume.
_Fetcher = Callable[[str], Awaitable[_FetchedBody]]


async def _browser_safe_fetch(
    url: str,
    *,
    components: Components,
    http_timeout_sec: float,
) -> _FetchedBody:
    """Browser-side analog of `_safe_fetch`.

    The caller is responsible for widening the allowlist via
    `AllowlistOverride` so the entry-point host is permitted; redirect
    targets fall under the same override only if they land on the same
    host. Cross-host redirects abort at the route guard and surface
    here as `BrowserFetchError`, which we translate to
    `UnreachableURLError` so the discover layer's error shape is
    transport-agnostic.

    HTTP errors >= 400 also surface as `BrowserFetchError` (raised by
    `_fetch_raw_via_browser`) and map to `UnreachableURLError` — matches
    the httpx-side semantics where a 4xx / 5xx becomes
    `UnreachableURLError("http {n} for {url}")`."""
    # Lazy import: `ingest/browser.py` imports `UnsafeURLError` from
    # this module at its top, so importing from it at module scope
    # would create a cycle. The cost of two function-level imports is
    # trivial (cached on first call).
    from loose_feeds.ingest.browser import BrowserFetchError, _fetch_raw_via_browser

    bundle = await components.ensure_browser()
    try:
        final_url, body, headers = await _fetch_raw_via_browser(
            url, bundle=bundle, http_timeout_sec=http_timeout_sec
        )
    except BrowserFetchError as exc:
        raise UnreachableURLError(f"browser fetch failed for {url}: {exc}") from exc
    # `UnsafeURLError` from the browser path is raised by
    # `_fetch_raw_via_browser` directly; it already matches the
    # discover-side error type so no translation is needed.
    return _FetchedBody(
        url=final_url,
        # `_fetch_raw_via_browser` raises on status >= 400, so a body
        # we receive here is always 2xx-class. Persisting an explicit
        # 200 keeps `_FetchedBody.status_code` non-optional and
        # symmetric with the httpx path.
        status_code=200,
        headers=httpx.Headers(headers),
        content=body,
    )


# --- Slugify helpers --------------------------------------------------------

_SLUG_NONALNUM = re.compile(r"[^a-z0-9]+")


def _slugify_host(host: str) -> str:
    """Slug rules per REQ-001: lowercase, non-alnum -> '-', strip, max 32."""
    s = _SLUG_NONALNUM.sub("-", host.lower()).strip("-")
    if not s:
        return "site"
    return s[:32].rstrip("-") or "site"


def _unique_id(base: str, existing: set[str]) -> str:
    if base not in existing:
        return base
    n = 2
    while True:
        candidate = f"{base}-{n}"
        if len(candidate) > 32:
            # Trim base to make room for `-{n}` suffix.
            suffix = f"-{n}"
            candidate = base[: 32 - len(suffix)].rstrip("-") + suffix
        if candidate not in existing:
            return candidate
        n += 1


# --- Discovery core ---------------------------------------------------------


def _classify_feed_type(content_type: str, parsed_version: str) -> str:
    ct = content_type.split(";", 1)[0].strip().lower()
    if ct in _FEED_TYPES:
        return _FEED_TYPES[ct]
    if parsed_version.lower().startswith("atom"):
        return "atom"
    return "rss"


def _extract_html_title(html: str) -> str | None:
    try:
        tree = HTMLParser(html)
    except Exception:  # noqa: BLE001
        return None
    node = tree.css_first("title")
    if node is None:
        return None
    text = (node.text() or "").strip()
    return text or None


def _extract_alternate_links(html: str, base_url: str) -> list[tuple[str, str]]:
    """Return (resolved_href, type) for each rel=alternate link with a feed type."""
    try:
        tree = HTMLParser(html)
    except Exception:  # noqa: BLE001
        return []
    found: list[tuple[str, str]] = []
    for link in tree.css('link[rel="alternate"]'):
        href = link.attributes.get("href")
        ltype = (link.attributes.get("type") or "").strip().lower()
        if not href or ltype not in _FEED_TYPES:
            continue
        found.append((urljoin(base_url, href), ltype))
    return found


def _typical_path_candidates(source_url: str) -> list[str]:
    """Return typical RSS / Atom URLs to probe (REQ-301, NFR-302).

    Joins each suffix in `_TYPICAL_FEED_SUFFIXES` against (a) the host root and
    (b) the directory portion of `source_url`. Duplicates are removed while
    preserving order; the result is capped at `_TYPICAL_PATH_CAP`.
    """
    parts = urlsplit(source_url)
    if parts.scheme not in ("http", "https") or not parts.hostname:
        return []
    root = f"{parts.scheme}://{parts.netloc}/"
    path = parts.path or "/"
    # Treat the input path as a directory regardless of trailing slash. The
    # plan's example (`https://www.lancedb.com/blog` → `…/blog/`) means we
    # want the entire path as the directory base, not its parent, so a blog
    # index URL produces `…/blog/rss.xml` rather than `…/rss.xml` only.
    directory = path if path.endswith("/") else path + "/"
    dir_base = f"{parts.scheme}://{parts.netloc}{directory}"

    seen: set[str] = set()
    out: list[str] = []
    for base in (root, dir_base):
        for suffix in _TYPICAL_FEED_SUFFIXES:
            url = urljoin(base, suffix)
            if url in seen:
                continue
            seen.add(url)
            out.append(url)
            if len(out) >= _TYPICAL_PATH_CAP:
                return out
    return out


async def _validate_candidate(
    url: str,
    declared_type: str | None,
    fetcher: _Fetcher,
    *,
    age_cutoff_ts: int | None = None,
) -> _ValidatedFeed | None:
    """Validate `url` as a feed and return a `_ValidatedFeed` or `None`.

    `feed_url` is the response's final URL after redirects. `sample_urls`
    is up to 5 representative entry URLs in the order the ingest pipeline
    will process them — `published_at` DESC with undated entries kept in
    source order at the tail. That order, the URL resolution rules, and
    the age filter all come from `ingest/rss.py::prepare_feed_entries` +
    `filter_by_age`, the same functions `fetch_feed` uses, so the preview
    cannot drift from what ingest will actually consume (REQ-303).
    `dated_entry_count` is how many of the (post-filter) entries had a
    parseable `published_parsed` / `updated_parsed`; surfaced at
    registration time so the operator sees whether ingest can sort by
    date or will fall back to source order.

    `age_cutoff_ts`: dated entries older than the cutoff are excluded from
    `sample_urls`, `entry_count`, and `dated_entry_count` so the preview
    reflects what ingest will actually consume. Undated entries pass
    through. `None` disables the filter.

    Feed detection (is this URL a feed?) is decided up-front by whether
    `feedparser` returned any entries at all; the age filter only shapes
    the preview. A feed whose entries are all outside the operator's
    window still surfaces as a candidate with `entry_count=0` and
    `out_of_window=True` — an infrequently-updated feed (e.g., a personal
    blog that posts every few months) is a real feed, not a non-feed,
    and hiding it would push the operator into the scrape fallback
    instead. In that case `sample_urls` falls back to the pre-filter top
    so the operator still has URLs to click through and verify the feed
    matches the section they pointed at (REQ-303 verifiability).
    """
    try:
        resp = await fetcher(url)
    except DiscoveryError as exc:
        logger.info("candidate fetch dropped %s: %s", url, exc)
        return None
    parsed = feedparser.parse(resp.content)
    raw_entries = getattr(parsed, "entries", []) or []
    if len(raw_entries) < 1:
        return None
    content_type = declared_type or resp.headers.get("Content-Type", "")
    feed_type = _classify_feed_type(content_type, getattr(parsed, "version", "") or "")
    feed_obj = getattr(parsed, "feed", None)
    title = ""
    if feed_obj is not None:
        title = (getattr(feed_obj, "title", None) or "").strip()

    # Same pipeline as `fetch_feed`: resolve URLs + order, then apply the
    # age filter. `prepared` is post-filter; the discover-preview counts
    # below all derive from it so they match exactly what ingest will
    # produce. When the filter empties the list, fall back to pre-filter
    # samples (`unfiltered`) flagged via `out_of_window` so the operator
    # still has URLs to verify against — see REQ-303.
    unfiltered = prepare_feed_entries(parsed, str(resp.url))
    prepared = filter_by_age(unfiltered, age_cutoff_ts)
    out_of_window = not prepared and bool(unfiltered)
    sample_source = unfiltered if out_of_window else prepared
    dated_entry_count = sum(1 for p in prepared if p.published_at is not None)
    return _ValidatedFeed(
        feed_url=resp.url,
        feed_type=feed_type,
        title=title,
        entry_count=len(prepared),
        sample_urls=tuple(p.url for p in sample_source[:5]),
        dated_entry_count=dated_entry_count,
        out_of_window=out_of_window,
    )


_SLUG_TOKEN = "<slug>"
_CLUSTER_MIN_SIZE = 5


def _cluster_link_patterns(html: str, base_url: str) -> list[tuple[str, list[str]]]:
    """Cluster in-host `<a href>` paths by replacing the final non-empty segment
    with `<slug>` (GUD-301).

    Returns clusters sorted by `(len(urls) desc, key asc)`; clusters smaller
    than `_CLUSTER_MIN_SIZE` are dropped. URLs within a cluster preserve DOM
    order and are deduplicated. Query strings and fragments are stripped
    before clustering so `?utm_source=...` does not split a cluster.

    `base_url` is used solely for resolving relative hrefs and for the
    same-host check — its path does not constrain which clusters qualify.
    Navigation-shape filtering is the caller's concern (see
    `_drop_navigation_clusters`) so the "no clusters at all" and "all
    surviving clusters got dropped as navigation" failure modes stay
    distinguishable upstream.
    """
    try:
        tree = HTMLParser(html)
    except Exception:  # noqa: BLE001
        return []
    clusters: dict[str, list[str]] = {}
    seen_urls: set[str] = set()
    for link in tree.css("a"):
        absolute = resolve_link(base_url, link.attributes.get("href"), require_same_host=True)
        if absolute is None:
            continue
        parts = urlsplit(absolute)
        # Drop query and fragment.
        clean = f"{parts.scheme}://{parts.netloc}{parts.path}"
        if clean in seen_urls:
            continue
        seen_urls.add(clean)
        segments = [s for s in parts.path.split("/") if s]
        if not segments:
            continue
        key_segments = segments[:-1] + [_SLUG_TOKEN]
        key = "/" + "/".join(key_segments)
        clusters.setdefault(key, []).append(clean)
    qualified = [(k, urls) for k, urls in clusters.items() if len(urls) >= _CLUSTER_MIN_SIZE]
    qualified.sort(key=lambda kv: (-len(kv[1]), kv[0]))
    return qualified


def _drop_navigation_clusters(
    clusters: list[tuple[str, list[str]]], index_url: str
) -> list[tuple[str, list[str]]]:
    """Drop clusters that look like site navigation relative to `index_url`.

    Two structural drop rules, both keyed on the user-supplied `index_url`'s
    path segments:

    - **Shallower than the index.** A `/<slug>` cluster of top-level pages
      when the operator pointed at `/news/tech` is by definition not
      "articles under this index" — it's a header / footer menu pulled in
      from layout.
    - **Sibling at the same depth.** Same depth as the index URL AND same
      prefix-except-last segments. The page's own nav lives at the same
      level — `/<slug>` for index `/blog`, `/news/<slug>` for index
      `/news/tech`. These almost always include the index page itself as
      one of the URLs (active state, breadcrumb, logo link).

    Clusters that PASS: strict descendants (`/blog/<slug>` for `/blog`),
    cross-path at the same depth (`/article/<slug>` for `/blog` — the
    common pattern of separating listing-path from article-path, vast.ai
    style), and deeper cross-path clusters. The operator verifies via
    `sample_urls` (REQ-303), so a non-article cluster that happens to
    survive both rules is still gate-kept by human review.

    A root `index_url` (no path segments) has neither shallower clusters
    nor siblings, so every cluster passes — there is no narrower meaning
    the operator could have intended.

    The descendant axis is `index_url`, NOT a post-redirect `final_url`:
    canonicalization redirects (`/blog` → `/blog/index.html`) would
    otherwise push the user's declared depth deeper and spuriously reject
    legitimate article clusters.
    """
    index_segments = [s for s in (urlsplit(index_url).path or "").split("/") if s]
    if not index_segments:
        return clusters
    index_depth = len(index_segments)
    index_sibling_prefix = index_segments[:-1]
    kept: list[tuple[str, list[str]]] = []
    for key, urls in clusters:
        key_segments = [s for s in key.split("/") if s]
        if len(key_segments) < index_depth:
            continue
        if len(key_segments) == index_depth and key_segments[:-1] == index_sibling_prefix:
            continue
        kept.append((key, urls))
    return kept


def _regex_for_cluster_key(key: str) -> str:
    """Synthesize a regex that matches paths in the cluster (TASK-307).

    Each non-empty segment becomes either `re.escape(segment)` or `[^/]+`
    (when the segment is the literal `<slug>` token). Result is anchored
    at the start and allows an optional trailing slash.
    """
    parts: list[str] = []
    for segment in key.split("/"):
        if not segment:
            continue
        if segment == _SLUG_TOKEN:
            parts.append("[^/]+")
        else:
            parts.append(re.escape(segment))
    return "^/" + "/".join(parts) + "/?$"


async def _gather_validated(
    seed: list[tuple[str, str | None]],
    fetcher: _Fetcher,
    *,
    age_cutoff_ts: int | None = None,
) -> list[tuple[tuple[str, str | None], _ValidatedFeed]]:
    """Validate each (url, declared_type) seed in parallel; drop failures.

    Returns pairs of (seed, validation_result) for the candidates that
    `_validate_candidate` returned non-`None` for. Exceptions raised
    by the fetcher are absorbed via `return_exceptions=True`, mirroring
    the pre-refactor behavior (NFR-301).
    """
    if not seed:
        return []
    results = await asyncio.gather(
        *(_validate_candidate(u, t, fetcher, age_cutoff_ts=age_cutoff_ts) for u, t in seed),
        return_exceptions=True,
    )
    out: list[tuple[tuple[str, str | None], _ValidatedFeed]] = []
    for entry, result in zip(seed, results, strict=True):
        if isinstance(result, BaseException) or result is None:
            continue
        out.append((entry, result))
    return out


async def discover_site(
    url: str,
    components: Components,
    *,
    max_article_age_days: int | None = None,
    use_browser: bool = False,
    http_timeout_sec: float = 30.0,
) -> DiscoveryResult:
    """Discover RSS / Atom feed candidates for an arbitrary site URL (REQ-001).

    Layers (PAT-301): (a) input URL is itself a feed; (b) `<link rel="alternate">`
    in the fetched HTML; (c) typical-path probing (REQ-301); (d) URL-pattern
    scrape of the index page (REQ-302). Each layer fires only when the previous
    layer produced zero *validated* candidates — a declared-but-broken alternate
    link therefore falls through to typical-path probing rather than swallowing
    discovery.

    If none of the layers produce a candidate AND the index page returned
    non-empty HTML (per Content-Type), raises
    `DiscoveryRejection(reason="needs_js")` so the caller can surface "this
    site needs JS rendering" rather than a silent empty result (TASK-308).
    A non-HTML body (JSON / XML that failed feed parse) returns an empty
    `DiscoveryResult` without raising — `needs_js` would be misleading
    there because the cluster algorithm only meaningfully applies to HTML.

    `use_browser` (default `False`) routes every fetch through Playwright
    instead of httpx so Cloudflare-challenged / JS-rendered sites can be
    discovered from the same UX. Operator-opt-in only (NFR-901 is honored
    because the default stays cost-free). SSRF for the browser path is
    enforced by `AllowlistOverride` widening the candidate host for the
    duration of the call, plus the persistent `context.route` guard.
    """
    age_cutoff_ts = (
        int(time.time()) - max_article_age_days * 86400
        if max_article_age_days is not None
        else None
    )

    if use_browser:
        # Lazy import — see `_browser_safe_fetch` for the cycle rationale.
        from loose_feeds.ingest.browser import AllowlistOverride

        host = (urlsplit(url).hostname or "").lower()
        if not host:
            raise UnsafeURLError(f"missing host in {url!r}")
        bundle = await components.ensure_browser()
        # The override covers the entire discover call so every fetch
        # (initial URL, alternate links, typical-path probes, candidate
        # validation) goes through the route guard with the discover
        # host permitted. Same-host redirects pass; cross-host redirects
        # abort at the route guard and surface as `UnreachableURLError`
        # via `_browser_safe_fetch`. The discover layer's absorption
        # differs by phase:
        #
        #   - **Operator-typed URL** (first `fetcher(url)` call in
        #     `_discover_with_fetcher`): `UnreachableURLError`
        #     propagates up the stack, so a cross-host first-hop
        #     redirect fails the discover call visibly. That is the
        #     intended UX — the operator pointed at a URL that
        #     redirects away from the host they registered with the
        #     allowlist.
        #   - **Candidate hops** (alternate-link / typical-path probes
        #     run via `_gather_validated` → `_validate_candidate`):
        #     these absorb `UnreachableURLError` as "this candidate is
        #     not a feed" and continue with the remaining seeds.
        #
        # Lock contention: `AllowlistOverride` holds
        # `bundle.override_lock` for the entire discover body — 1 to
        # ~12 fetches depending on the layers exercised. Concurrent
        # `add_site` probe / `re_extract --force_browser` / parallel
        # browser-discover serialize behind this lock, each bounded by
        # `http_timeout_sec` × number-of-fetches in the holder. Operator
        # workflows do not stack these in practice; if they ever do,
        # consider per-fetch override scoping (currently rejected
        # because concurrent discovers would race on a single
        # mutable `allowed_hosts_override` slot).
        async with AllowlistOverride(bundle, host):

            async def fetcher(u: str) -> _FetchedBody:
                return await _browser_safe_fetch(
                    u, components=components, http_timeout_sec=http_timeout_sec
                )

            return await _discover_with_fetcher(url, fetcher, age_cutoff_ts=age_cutoff_ts)

    client = components.http_client

    async def fetcher(u: str) -> _FetchedBody:
        return await _safe_fetch(u, client)

    return await _discover_with_fetcher(url, fetcher, age_cutoff_ts=age_cutoff_ts)


async def _discover_with_fetcher(
    url: str,
    fetcher: _Fetcher,
    *,
    age_cutoff_ts: int | None,
) -> DiscoveryResult:
    """Body of `discover_site` factored out so both transports run the
    same logic. `fetcher` is the only place transport choice leaks in;
    SSRF / private-IP gating is the fetcher's responsibility."""
    fetched = await fetcher(url)
    final_url = fetched.url
    body = fetched.content
    content_type = fetched.headers.get("Content-Type", "")

    # Layer (a): the URL itself is a feed.
    self_seed: list[tuple[str, str | None]] = []
    parsed_self = feedparser.parse(body)
    if getattr(parsed_self, "entries", None):
        self_seed.append((final_url, content_type))

    text = body.decode("utf-8", errors="replace") if body else ""
    html_title = _extract_html_title(text) if text else None

    # Layer (b): declared alternate links. Always evaluated separately from (a)
    # so a self-feed short-circuit cannot drop a co-declared canonical feed.
    alt_seed_raw: list[tuple[str, str | None]] = [
        (href, ltype) for href, ltype in _extract_alternate_links(text, final_url)
    ]
    seen: set[str] = {u for u, _ in self_seed}
    alt_seed: list[tuple[str, str | None]] = []
    for u, t in alt_seed_raw:
        if u in seen:
            continue
        seen.add(u)
        alt_seed.append((u, t))

    first_pass = self_seed + alt_seed
    validated = await _gather_validated(first_pass, fetcher, age_cutoff_ts=age_cutoff_ts)

    # Layer (c): typical-path probing. Only fires when no candidate from
    # layers (a) or (b) validated — REQ-301 (b) covers the `influxdata.com`
    # case where a declared alternate link 404s.
    if not validated:
        typical_seed_raw = _typical_path_candidates(final_url)
        typical_seed: list[tuple[str, str | None]] = []
        for u in typical_seed_raw:
            if u in seen:
                continue
            seen.add(u)
            typical_seed.append((u, None))
        validated = await _gather_validated(typical_seed, fetcher, age_cutoff_ts=age_cutoff_ts)

    # Layer (d): URL-pattern scrape of the index page (REQ-302, GUD-301).
    # Only fires when no feed-shaped candidate validated above AND the body
    # is HTML — the cluster algorithm is meaningful only on HTML. A non-HTML
    # body (JSON / failed feed) returning empty here is preferable to a
    # misleading `needs_js` rejection (TASK-308).
    #
    # When the navigation drop yields multiple surviving clusters, ALL of
    # them are emitted as separate scrape candidates (REQ-307a parallel):
    # `/blog/<slug>` for actual articles, `/tag/<slug>` for tag pages,
    # `/article/<slug>` for cross-path articles, etc. A single "winner by
    # size" is misleading because `entry_count` rewards tag clusters (one
    # link per article × many tags). The operator gates which one to
    # persist via `sample_urls`. Descendants of the user URL come first
    # (most likely articles under the section the operator named), then
    # non-descendants by size desc — preserving the original within-tier
    # ordering from `_cluster_link_patterns`.
    scrape_candidates: list[DiscoveryCandidate] = []
    is_html = "html" in content_type.lower()
    if not validated and text and is_html:
        clusters = _cluster_link_patterns(text, final_url)
        article_clusters = _drop_navigation_clusters(clusters, url)
        if article_clusters:
            host = urlsplit(final_url).hostname or ""
            user_segments = [s for s in (urlsplit(url).path or "").split("/") if s]
            descendants: list[tuple[str, list[str]]] = []
            others: list[tuple[str, list[str]]] = []
            for key, cluster_urls in article_clusters:
                key_segments = [s for s in key.split("/") if s]
                is_descendant = (
                    len(key_segments) > len(user_segments)
                    and key_segments[: len(user_segments)] == user_segments
                )
                (descendants if is_descendant else others).append((key, cluster_urls))
            for key, cluster_urls in descendants + others:
                pattern = _regex_for_cluster_key(key)
                base_id = _slugify_host(host)
                sid = _unique_id(base_id, {c.suggested_id for c in scrape_candidates})
                scrape_candidates.append(
                    DiscoveryCandidate(
                        feed_url="",
                        feed_type="scrape",
                        title=html_title or host,
                        entry_count=len(cluster_urls),
                        suggested_id=sid,
                        suggested_name=html_title or host,
                        sample_urls=tuple(cluster_urls[:5]),
                        index_url=final_url,
                        article_url_pattern=pattern,
                        # URL-pattern enumeration can't derive a publish date;
                        # explicit at the construction site rather than relying
                        # on the dataclass default so the contract is local.
                        dated_entry_count=0,
                    )
                )
        elif clusters:
            # Qualifying clusters exist but all look like navigation relative
            # to the user's index URL — shallower than it (top menu for a
            # deep `/news/tech` URL) or its siblings at the same depth
            # (`/<slug>` for `/blog`). `needs_js` would be a lie: the HTML
            # has dense link clusters, just none that point at articles
            # under (or alongside, at greater depth than) the index.
            top_key, top_urls = clusters[0]
            raise DiscoveryRejection(
                f"no article-shaped cluster found for {url} (largest "
                f"navigation-shaped cluster: {top_key} with {len(top_urls)} links). "
                "Every qualifying link cluster on this page is either shallower "
                "than the URL you supplied (top-level menu) or at the same depth "
                "(same-level navigation). Try the actual article-listing page.",
                reason="no_article_clusters",
            )
        else:
            raise DiscoveryRejection(
                f"no qualifying article cluster on {final_url}; site likely requires JS rendering",
                reason="needs_js",
            )

    # `suggested_id` only needs to be unique within this DiscoveryResult; if
    # it also collides with a persisted site, `add_site` returns 409 and the
    # UI prompts the operator to pick another id. Consulting sites.toml here
    # would duplicate that authority and silently mask filesystem errors —
    # we deliberately keep discovery free of sites.toml I/O.
    out: list[DiscoveryCandidate] = []
    for (seed_url, _), result in validated:
        host = urlsplit(result.feed_url).hostname or urlsplit(seed_url).hostname or ""
        base_id = _slugify_host(host)
        sid = _unique_id(base_id, {c.suggested_id for c in out})
        name = result.title or html_title or host or result.feed_url
        out.append(
            DiscoveryCandidate(
                feed_url=result.feed_url,
                feed_type=result.feed_type,
                title=result.title,
                entry_count=result.entry_count,
                suggested_id=sid,
                suggested_name=name,
                sample_urls=result.sample_urls,
                dated_entry_count=result.dated_entry_count,
                out_of_window=result.out_of_window,
            )
        )

    # Scrape candidates only populate when layer (d) fired, which itself
    # gates on `not validated` — so `out` is empty here and the scrape-side
    # `_unique_id` dedup against `scrape_candidates` is sufficient.
    out.extend(scrape_candidates)

    return DiscoveryResult(source_url=final_url, candidates=tuple(out))

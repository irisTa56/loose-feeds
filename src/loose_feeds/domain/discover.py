"""RSS / Atom feed auto-discovery from an arbitrary site URL.

Shared by HTTP `POST /api/sites/discover`, the MCP `discover_site` tool, and
the HTMX `/ui/sites/discover` fragment endpoint (PAT-002). All outbound
fetches go through `_safe_fetch` so SSRF mitigation (SEC-001) is applied
uniformly at every hop — initial URL, redirect targets, and each candidate
feed URL.
"""

from __future__ import annotations

import asyncio
import ipaddress
import logging
import re
import socket
from dataclasses import dataclass
from urllib.parse import urljoin, urlsplit

import feedparser
import httpx
from selectolax.parser import HTMLParser

from loose_feeds.domain.components import Components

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


class DiscoveryError(Exception):
    """Base class for discovery failures."""


class UnreachableURLError(DiscoveryError):
    """The given URL could not be fetched (DNS, timeout, non-2xx, oversize)."""


class UnsafeURLError(DiscoveryError):
    """The given URL targets a non-public address or non-http(s) scheme."""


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
    feed_type: str  # "rss" | "atom"
    title: str
    entry_count: int
    suggested_id: str
    suggested_name: str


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


async def _validate_candidate(
    url: str,
    declared_type: str | None,
    http_client: httpx.AsyncClient,
) -> tuple[str, str, str, int] | None:
    """Return (feed_url, feed_type, title, entry_count) or None if invalid.

    `feed_url` is the response's final URL after redirects.
    """
    try:
        resp = await _safe_fetch(url, http_client)
    except DiscoveryError as exc:
        logger.info("candidate fetch dropped %s: %s", url, exc)
        return None
    parsed = feedparser.parse(resp.content)
    entries = getattr(parsed, "entries", []) or []
    if len(entries) < 1:
        return None
    content_type = declared_type or resp.headers.get("Content-Type", "")
    feed_type = _classify_feed_type(content_type, getattr(parsed, "version", "") or "")
    feed_obj = getattr(parsed, "feed", None)
    title = ""
    if feed_obj is not None:
        title = (getattr(feed_obj, "title", None) or "").strip()
    return (resp.url, feed_type, title, len(entries))


async def discover_site(url: str, components: Components) -> DiscoveryResult:
    """Discover RSS / Atom feed candidates for an arbitrary site URL (REQ-001).

    May return zero candidates without raising — the caller (HTMX UI) renders
    that as "no feed found" rather than an error.
    """
    client = components.http_client
    fetched = await _safe_fetch(url, client)
    final_url = fetched.url
    body = fetched.content
    content_type = fetched.headers.get("Content-Type", "")

    candidates_seed: list[tuple[str, str | None]] = []
    # If the source URL itself is a feed, include it.
    parsed_self = feedparser.parse(body)
    if getattr(parsed_self, "entries", None):
        candidates_seed.append((final_url, content_type))

    # Look for <link rel="alternate"> in the body (treated as HTML).
    text = body.decode("utf-8", errors="replace") if body else ""
    html_title = _extract_html_title(text) if text else None
    for href, ltype in _extract_alternate_links(text, final_url):
        candidates_seed.append((href, ltype))

    # Dedupe by URL while preserving order.
    seen: set[str] = set()
    unique_seed: list[tuple[str, str | None]] = []
    for u, t in candidates_seed:
        if u in seen:
            continue
        seen.add(u)
        unique_seed.append((u, t))

    if not unique_seed:
        return DiscoveryResult(source_url=final_url, candidates=())

    results = await asyncio.gather(
        *(_validate_candidate(u, t, client) for u, t in unique_seed),
        return_exceptions=True,
    )

    # `suggested_id` only needs to be unique within this DiscoveryResult; if
    # it also collides with a persisted site, `add_site` returns 409 and the
    # UI prompts the operator to pick another id. Consulting sites.toml here
    # would duplicate that authority and silently mask filesystem errors —
    # we deliberately keep discovery free of sites.toml I/O.
    out: list[DiscoveryCandidate] = []
    for entry, result in zip(unique_seed, results, strict=True):
        seed_url, _ = entry
        if isinstance(result, BaseException) or result is None:
            continue
        feed_url, feed_type, title, entry_count = result
        host = urlsplit(feed_url).hostname or urlsplit(seed_url).hostname or ""
        base_id = _slugify_host(host)
        sid = _unique_id(base_id, {c.suggested_id for c in out})
        name = title or html_title or host or feed_url
        out.append(
            DiscoveryCandidate(
                feed_url=feed_url,
                feed_type=feed_type,
                title=title,
                entry_count=entry_count,
                suggested_id=sid,
                suggested_name=name,
            )
        )

    return DiscoveryResult(source_url=final_url, candidates=tuple(out))

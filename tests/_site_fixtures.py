"""Shared test fixtures for the site-management surface.

Lives outside `conftest.py` so the helpers are explicit imports rather than
autouse-on-every-test. Each consumer test module wires its own autouse
fixture by calling `patch_dns_to_public_address` from a local monkeypatch
fixture — that keeps the SSRF-bypass scoped to files that actually want it.
"""

from __future__ import annotations

import socket
from typing import Final

import httpx
import pytest

# Minimal feed fixtures. Kept verbatim across api/mcp/web suites so an HTML
# parser regression surfaces identically at every boundary. Hoisted here to
# stop the trio of duplicates that started drifting after TASK-022.
RSS_BODY: Final[bytes] = (
    b'<?xml version="1.0"?><rss version="2.0"><channel>'
    b"<title>Example Feed</title>"
    b"<item><title>Hello</title><link>https://example.com/a</link></item>"
    b"</channel></rss>"
)
HTML_WITH_RSS_LINK: Final[bytes] = (
    b"<!doctype html><html><head><title>Site</title>"
    b'<link rel="alternate" type="application/rss+xml" href="/feed.xml">'
    b"</head><body>hi</body></html>"
)

# A genuine public IPv4 (the historical IANA-published address for
# example.com). The RFC 5737 documentation ranges (192.0.2.0/24,
# 198.51.100.0/24, 203.0.113.0/24) cannot be used here because
# `ipaddress.IPv4Address.is_reserved` flags them and the SSRF guard in
# `domain/discover.py::_check_safe_host` rejects every `is_reserved`
# address — so a doc-range "synthetic public" IP would fail the very
# guard we are trying to bypass.
_PUBLIC_TEST_ADDR: Final[str] = "93.184.216.34"


def discovery_handler(request: httpx.Request) -> httpx.Response:
    """HTML at any non-`/feed.xml` path; RSS XML at exactly `/feed.xml`.

    The path comparison is strict (`==`) — `endswith` would also match an
    href like `https://attacker.example/feed.xml`, exactly the kind of
    false positive the SSRF guard is supposed to defend against.
    """
    if request.url.path == "/feed.xml":
        return httpx.Response(
            200, content=RSS_BODY, headers={"Content-Type": "application/rss+xml"}
        )
    return httpx.Response(200, content=HTML_WITH_RSS_LINK, headers={"Content-Type": "text/html"})


def patch_dns_to_public_address(monkeypatch: pytest.MonkeyPatch) -> None:
    """Stub `socket.getaddrinfo` so every host resolves to a public IP.

    Callers wire this into a local autouse fixture rather than landing it
    in `conftest.py`, so non-discovery tests are not silently coupled to
    the SSRF bypass. Hosts the caller wants to remain SSRF-blocked (e.g.
    `127.0.0.1` in an SEC-001 test) must override this with a more
    specific monkeypatch *after* requesting the fixture.
    """

    def _fake(host: str, *_a: object, **_kw: object) -> list:
        return [(socket.AF_INET, socket.SOCK_STREAM, 0, "", (_PUBLIC_TEST_ADDR, 0))]

    monkeypatch.setattr(socket, "getaddrinfo", _fake)

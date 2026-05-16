import pytest

from loose_feeds.domain.url import canonicalize, resolve_link


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (
            "https://Example.com/path/?utm_source=x&utm_medium=y&id=1",
            "https://example.com/path?id=1",
        ),
        (
            "HTTPS://EXAMPLE.COM/Path?fbclid=abc&gclid=def&keep=1",
            "https://example.com/Path?keep=1",
        ),
        (
            "https://example.com/page#section",
            "https://example.com/page",
        ),
        (
            "https://example.com/already/clean",
            "https://example.com/already/clean",
        ),
        (
            "https://example.com",
            "https://example.com/",
        ),
        (
            "https://example.com/?ref=twitter&ref_src=twsrc&igshid=z&mc_eid=q",
            "https://example.com/",
        ),
    ],
)
def test_canonicalize(raw: str, expected: str) -> None:
    assert canonicalize(raw) == expected


def test_default_port_stripped() -> None:
    assert canonicalize("https://example.com:443/x") == "https://example.com/x"


def test_nonstandard_port_kept() -> None:
    assert canonicalize("http://example.com:8080/x") == "http://example.com:8080/x"


_BASE = "https://example.com/feed.xml"


@pytest.mark.parametrize(
    ("href", "expected"),
    [
        ("/blog/x", "https://example.com/blog/x"),
        ("https://other.example.net/a", "https://other.example.net/a"),
        ("https://example.com/a?utm_source=x", "https://example.com/a?utm_source=x"),
        ("  /padded  ", "https://example.com/padded"),
    ],
)
def test_resolve_link_accepts(href: str, expected: str) -> None:
    assert resolve_link(_BASE, href) == expected


@pytest.mark.parametrize(
    "href",
    [
        None,
        "",
        "   ",
        "#section",
        "javascript:void(0)",
        "mailto:a@example.com",
        "data:text/plain,hi",
        "ftp://example.com/x",
    ],
)
def test_resolve_link_rejects(href: str | None) -> None:
    assert resolve_link(_BASE, href) is None


def test_resolve_link_same_host_guard_drops_cross_host() -> None:
    assert resolve_link(_BASE, "https://other.example.net/a", require_same_host=True) is None


def test_resolve_link_same_host_guard_keeps_same_host() -> None:
    assert (
        resolve_link(_BASE, "https://example.com/a", require_same_host=True)
        == "https://example.com/a"
    )

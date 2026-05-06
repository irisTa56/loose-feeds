import pytest

from loose_feeds.domain.url import canonicalize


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

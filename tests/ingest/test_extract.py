"""TASK-1440: regression coverage for the extract primitive's title shape.

`fetch_and_extract` now returns `ExtractedArticle(text, title)` from a
single `bare_extraction` pass. Tests below pin:

- title extraction from HTML metadata,
- ASCII whitespace normalisation,
- U+3000 (full-width space) preservation — load-bearing for Japanese
  sources (REQ-1402),
- truncation at `MAX_TITLE_CHARS = 500`,
- `title is None` when metadata is absent (body still extracted),
- empty body returns `ExtractedArticle("", None)` (REQ-1401 coupling).
"""

from __future__ import annotations

import httpx
import pytest

from loose_feeds.ingest.extract import (
    MAX_TITLE_CHARS,
    ExtractedArticle,
    _normalise_title,
    fetch_and_extract,
)

_BODY_TEXT = (
    "<p>This is a substantive paragraph with enough text that trafilatura "
    "will pick it up as the article body. It needs to be long enough that "
    "the boilerplate heuristic does not drop it.</p>"
    "<p>And a second paragraph for ballast so the extractor is confident.</p>"
)


def _make_client(html: str) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=html, headers={"Content-Type": "text/html"})

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


async def test_fetch_and_extract_returns_title_from_metadata() -> None:
    html = (
        f"<!doctype html><html><head><title>Foo Bar</title></head>"
        f"<body><article>{_BODY_TEXT}</article></body></html>"
    )
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert isinstance(result, ExtractedArticle)
    assert result.title == "Foo Bar"
    assert result.text.strip() != ""


async def test_fetch_and_extract_normalises_ascii_whitespace() -> None:
    """REQ-1402: tabs / newlines collapse to a single ASCII space."""
    html = (
        f"<!doctype html><html><head><title>Foo\t\n  Bar\r\nBaz</title></head>"
        f"<body><article>{_BODY_TEXT}</article></body></html>"
    )
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert result.title == "Foo Bar Baz"


def test_normalise_title_preserves_full_width_space() -> None:
    """REQ-1402 unit-level: `_normalise_title` MUST NOT collapse U+3000."""
    raw = "foo　bar"
    assert _normalise_title(raw) == raw


async def test_fetch_and_extract_preserves_full_width_space_in_title() -> None:
    """REQ-1402 end-to-end: U+3000 survives through `fetch_and_extract`.

    Trafilatura's own `trim()` collapses U+3000 via `str.split()`. We
    work around that by re-reading the raw `<title>` element with
    selectolax and swapping it in when trafilatura's title differs only
    in whitespace (`_reconcile_title`). Without that helper, titles
    whose authored separator is U+3000 (e.g., `"foo　bar"`) would
    silently become `"foo bar"` in production — the exact failure mode
    REQ-1402 was added to prevent.
    """
    raw_title = "foo　bar"
    html = (
        f"<!doctype html><html><head><title>{raw_title}</title></head>"
        f"<body><article>{_BODY_TEXT}</article></body></html>"
    )
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert result.title == raw_title
    assert "　" in (result.title or "")


async def test_fetch_and_extract_caps_title_at_max_chars() -> None:
    raw = "A" * 600
    html = (
        f"<!doctype html><html><head><title>{raw}</title></head>"
        f"<body><article>{_BODY_TEXT}</article></body></html>"
    )
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert result.title is not None
    assert len(result.title) == MAX_TITLE_CHARS


async def test_fetch_and_extract_returns_none_title_on_missing_metadata() -> None:
    """No `<title>` tag → `title is None`, body still extracted."""
    html = f"<!doctype html><html><body><article>{_BODY_TEXT}</article></body></html>"
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert result.title is None
    assert result.text.strip() != ""


async def test_fetch_and_extract_empty_body_returns_empty_text_and_none_title() -> None:
    """REQ-1401 coupling: when `bare_extraction` cannot find a body, title
    is structurally unreachable too — return `ExtractedArticle("", None)`.
    """
    html = "<!doctype html><html><body></body></html>"
    async with _make_client(html) as client:
        result = await fetch_and_extract("https://example.com/a", client=client)
    assert result == ExtractedArticle("", None)


def test_normalise_title_handles_none_and_empty() -> None:
    assert _normalise_title(None) is None
    assert _normalise_title("") is None
    assert _normalise_title("   \n\t  ") is None


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("  hello  ", "hello"),
        ("foo\t\nbar", "foo bar"),
        ("a" * (MAX_TITLE_CHARS + 50), "a" * MAX_TITLE_CHARS),
    ],
)
def test_normalise_title_shape(raw: str, expected: str) -> None:
    assert _normalise_title(raw) == expected


# --- PAT-1400 / REQ-1401 single-pass invariant -----------------------------


async def test_extract_runs_bare_extraction_exactly_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """PAT-1400: `bare_extraction` MUST be called once per URL. A future
    refactor that re-introduces a second-pass call ("extract for body,
    bare_extraction for title") would silently double trafilatura's
    CPU cost on every ingest tick; this test pins the contract so the
    regression surfaces here before landing.
    """
    import loose_feeds.ingest.extract as extract_mod

    real = extract_mod.trafilatura.bare_extraction
    counter = {"n": 0}

    def counting(*args: object, **kwargs: object):
        counter["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(extract_mod.trafilatura, "bare_extraction", counting)
    html = (
        f"<!doctype html><html><head><title>One</title></head>"
        f"<body><article>{_BODY_TEXT}</article></body></html>"
    )
    async with _make_client(html) as client:
        await fetch_and_extract("https://example.com/a", client=client)
    assert counter["n"] == 1


# --- _reconcile_title content-disagreement symmetry -------------------------


def test_reconcile_title_swaps_when_only_whitespace_differs() -> None:
    """The swap fires when trafilatura's title equals the raw `<title>`
    modulo Unicode whitespace — the U+3000-preservation use case."""
    from loose_feeds.ingest.extract import _reconcile_title

    raw = "foo　bar"
    traf = "foo bar"  # trafilatura collapsed U+3000 to ASCII
    assert _reconcile_title(raw, traf) == raw


def test_reconcile_title_keeps_trafilatura_choice_when_content_disagrees() -> None:
    """When trafilatura's title and the raw `<title>` disagree on
    content — typically because trafilatura selected og:title /
    JSON-LD `headline` over `<title>` — the reconciler MUST keep
    trafilatura's choice. Pins the asymmetry of `_reconcile_title`
    so a future widening of the swap condition cannot silently
    re-introduce non-canonical title sources."""
    from loose_feeds.ingest.extract import _reconcile_title

    raw = "Stray HTML Title"
    traf = "Canonical Headline From og:title"
    assert _reconcile_title(raw, traf) == traf


def test_reconcile_title_falls_back_to_trafilatura_when_no_raw() -> None:
    """Pages without `<head><title>` (raw is None) MUST simply return
    the trafilatura title — not None."""
    from loose_feeds.ingest.extract import _reconcile_title

    assert _reconcile_title(None, "Some Title") == "Some Title"


# --- _raw_title_from_html scoping ------------------------------------------


def test_raw_title_from_html_ignores_in_body_title_elements() -> None:
    """`_raw_title_from_html` MUST be scoped to `head title`. A stray
    `<title>` element living inside `<body>` (or under SVG) MUST NOT
    be the source for a swap, because `bare_extraction` did not see it
    as the document title either."""
    from loose_feeds.ingest.extract import _raw_title_from_html

    # No head title — there is a title element, but it lives inside body.
    html = "<html><body><title>Stray</title><article><p>Body</p></article></body></html>"
    assert _raw_title_from_html(html) is None

    # Head title present — extracted as before.
    html2 = "<html><head><title>Real</title></head><body></body></html>"
    assert _raw_title_from_html(html2) == "Real"


def test_extract_from_html_raises_on_dict_return(monkeypatch: pytest.MonkeyPatch) -> None:
    """If trafilatura's upstream contract drifts and `output_format='python'`
    starts returning a `dict`, we want a hard error, not a silent
    `ExtractedArticle("", None)` that masquerades as empty extraction.
    """
    import loose_feeds.ingest.extract as extract_mod

    monkeypatch.setattr(
        extract_mod.trafilatura,
        "bare_extraction",
        lambda *a, **k: {"text": "body", "title": "T"},
    )
    with pytest.raises(TypeError, match="upstream contract drift"):
        extract_mod.extract_from_html("<html></html>", "https://example.com/a")

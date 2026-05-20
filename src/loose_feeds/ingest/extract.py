import logging
import re
from dataclasses import dataclass

import httpx
import trafilatura
from selectolax.parser import HTMLParser

logger = logging.getLogger(__name__)

# REQ-1402: storage cap on the extracted title. Bounds payload size on
# pathological / adversarial `<title>` content; not an editorial style
# guard. 500 covers the realistic upper bound for long-form headlines.
MAX_TITLE_CHARS = 500

# REQ-1402: ASCII-only whitespace class. Deliberately NOT `\s+` /
# `str.split()` because both collapse U+3000 (full-width space)
# into ASCII space and would silently mutate titles whose authored
# separator is U+3000 — this project ingests sources that rely on it.
_TITLE_WS_RE = re.compile(r"[ \t\n\r\f\v]+")


@dataclass(frozen=True)
class ExtractedArticle:
    """Body + title pair returned by the extract primitives (REQ-1400).

    `text == ""` preserves the REQ-412 "empty extraction" signal; `title`
    is best-effort and `None` is independent of body absence."""

    text: str
    title: str | None


def _normalise_title(raw: str | None) -> str | None:
    """REQ-1402: collapse ASCII whitespace, strip, truncate at MAX_TITLE_CHARS."""
    if raw is None:
        return None
    collapsed = _TITLE_WS_RE.sub(" ", raw).strip()
    if not collapsed:
        return None
    if len(collapsed) > MAX_TITLE_CHARS:
        return collapsed[:MAX_TITLE_CHARS]
    return collapsed


def _raw_title_from_html(html: str) -> str | None:
    """Return the raw `<head><title>` element text via selectolax, or `None`.

    Used to recover Unicode whitespace (U+3000 in particular) that
    trafilatura's internal `trim()` collapses via `str.split()`. We do
    NOT use this as the primary title source — trafilatura's hierarchy
    (`<title>` → og:title → JSON-LD `headline` → etc.) is intentionally
    delegated upstream (ASSUMPTION-1400). The selectolax read is only
    consulted to decide whether the title trafilatura returned came
    from `<title>` and lost full-width whitespace in the process.

    Scoped to `head title` rather than the document-wide first `<title>`
    because selectolax / lxml will happily return an SVG `<title>` or
    a stray in-body `<title>` element, and a `_reconcile_title` swap
    sourced from those would substitute content trafilatura deliberately
    did not pick.
    """
    try:
        node = HTMLParser(html).css_first("head title")
    except Exception:  # noqa: BLE001 — selectolax raises on degenerate HTML
        return None
    if node is None:
        return None
    return node.text()


def _reconcile_title(raw_html_title: str | None, traf_title: str | None) -> str | None:
    """Prefer the raw `<title>` value when trafilatura merely collapsed its whitespace.

    Trafilatura's title pipeline runs `" ".join(s.split())` which
    silently maps U+3000 (full-width space) and other Unicode
    whitespace onto ASCII space. For sources whose `<title>` uses
    U+3000 as the authored separator, this collapses it into ASCII
    space (REQ-1402). We re-read ``<title>`` directly via selectolax and
    swap it back in iff the two values agree on content modulo
    whitespace — i.e., trafilatura picked ``<title>`` (not og:title /
    JSON-LD) and only the spaces differ. If they disagree on content,
    trafilatura chose a different metadata source and we keep its
    choice.

    Returns the chosen value already passed through `_normalise_title`.
    """
    traf_normalised = _normalise_title(traf_title)
    raw_normalised = _normalise_title(raw_html_title)
    if raw_normalised is None:
        return traf_normalised

    # Compare with whitespace fully collapsed (any Unicode whitespace
    # run → single ASCII space) so an authored U+3000 in the raw value
    # compares equal to the ASCII space trafilatura emitted.
    def _flatten(s: str) -> str:
        return re.sub(r"\s+", " ", s, flags=re.UNICODE).strip()

    if traf_normalised is not None and _flatten(raw_normalised) == _flatten(traf_normalised):
        return raw_normalised
    return traf_normalised


def extract_from_html(html: str, url: str) -> ExtractedArticle:
    """Run a single `trafilatura.bare_extraction` pass over *html* and
    return the body + reconciled title.

    Shared between `fetch_and_extract` (httpx transport) and
    `fetch_and_extract_via_browser` (Playwright transport) so the
    extraction contract — single pass (PAT-1400 / REQ-1401), empty-body
    → `ExtractedArticle("", None)` (REQ-412), title-coupled-to-body
    caveat (REQ-1401), `_reconcile_title` over the raw `<title>`
    (REQ-1402) — has exactly one implementation. The two transports
    only own the *fetch* side; the *parse* side is uniform.

    Failure semantics:

    - When `bare_extraction` returns `None` OR raises, returns
      `ExtractedArticle("", None)` — treated as empty extraction at
      the caller. The title is structurally unreachable on that path
      because trafilatura couples both return paths (REQ-1401).
    - `text == ""` is the REQ-412 empty-extraction signal: callers map
      ingest → `record_failure(canon, "empty")`, submit → `SubmitError`.
      A `None` title MUST NOT be elevated into a failure signal
      (REQ-1400); title absence is independent of body absence.

    `url` is used only for diagnostic logging on the
    `bare_extraction`-raises path so the warning message has enough
    context to grep against.
    """
    try:
        result = trafilatura.bare_extraction(
            html,
            include_formatting=False,
            include_comments=False,
            with_metadata=True,
            output_format="python",
        )
    except Exception as exc:  # noqa: BLE001 — trafilatura raises various subclasses
        logger.warning("trafilatura bare_extraction failed for %s: %s", url, exc)
        return ExtractedArticle("", None)

    if result is None:
        return ExtractedArticle("", None)
    # `output_format="python"` is documented to return a
    # `trafilatura.settings.Document`. The library's type stub widens
    # the return to `Document | dict[str, Any]` to cover other output
    # formats; if we ever observe the dict shape under our fixed
    # arguments, the contract has drifted and silent fallback would
    # mask the regression.
    if isinstance(result, dict):
        raise TypeError(
            f"trafilatura.bare_extraction returned dict for {url!r}; "
            "expected Document under output_format='python' (upstream contract drift)"
        )

    text = result.text or ""
    if not text.strip():
        return ExtractedArticle("", None)
    title = _reconcile_title(_raw_title_from_html(html), result.title)
    return ExtractedArticle(text, title)


async def fetch_and_extract(url: str, *, client: httpx.AsyncClient) -> ExtractedArticle:
    """Fetch a URL via httpx and return `ExtractedArticle(text, title)`.

    Transport-side failure: `httpx.HTTPError` (connect / read / 4xx /
    5xx via `raise_for_status`) propagates to the caller. A failed
    fetch is a fetch failure (REQ-411).

    Parse-side handling is delegated to `extract_from_html` so the
    httpx and browser paths share one extraction contract (REQ-1401 /
    PAT-1400 single-pass invariant).
    """
    resp = await client.get(url, follow_redirects=True)
    resp.raise_for_status()
    return extract_from_html(resp.text, url)

from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

DROP_PARAMS_EXACT: frozenset[str] = frozenset(
    {"fbclid", "gclid", "mc_eid", "ref", "ref_src", "igshid"}
)
DROP_PARAM_PREFIXES: tuple[str, ...] = ("utm_",)


def _should_drop(name: str) -> bool:
    if name in DROP_PARAMS_EXACT:
        return True
    return any(name.startswith(p) for p in DROP_PARAM_PREFIXES)


def canonicalize(url: str) -> str:
    """Return a canonical form of *url* used as the deduplication key (REQ-002).

    - lowercases the scheme and host
    - strips fragments
    - removes tracking query parameters (utm_*, fbclid, gclid, mc_eid, ref, ref_src, igshid)
    - normalizes a trailing slash on an empty path to "/"; otherwise leaves the path as-is
    """
    parts = urlsplit(url.strip())
    scheme = parts.scheme.lower()
    host = parts.hostname.lower() if parts.hostname else ""
    netloc = host
    if parts.port is not None:
        default_port = {"http": 80, "https": 443}.get(scheme)
        if parts.port != default_port:
            netloc = f"{host}:{parts.port}"

    path = parts.path or "/"
    if path != "/" and path.endswith("/"):
        path = path.rstrip("/")
        if not path:
            path = "/"

    kept = [
        (k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True) if not _should_drop(k)
    ]
    query = urlencode(kept, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def resolve_link(base_url: str, href: str | None, *, require_same_host: bool = False) -> str | None:
    """Resolve `href` against `base_url` and reject hrefs that have no business
    being treated as article URLs.

    Centralizes the urljoin + scheme guard (+ optional same-host guard) used
    across the three ingest-adjacent paths that turn HTML / feed link values
    into absolute URLs: `ingest/rss.py` (no host guard — cross-host syndication
    is a legitimate REQ-002 case), `ingest/scrape.py` and the discover-side
    cluster builder (host-guarded — sites.toml binds a single index host).
    Keeping the logic in one place prevents the asymmetry from drifting on its
    own and makes the "what counts as an ingestable link" surface auditable.

    Returns `None` (caller skips the link) when any of:

    - `href` is None, empty, or whitespace-only.
    - `href` is fragment-only (`#anchor`) — these resolve to the base URL
      plus a fragment, which `canonicalize` then strips, so the entry would
      land as an article keyed at the feed URL itself rather than at any
      real article.
    - the resolved URL's scheme is not http(s) — `javascript:` / `mailto:` /
      `data:` round-trip through `urljoin` unchanged and would explode in
      `httpx.get`.
    - `require_same_host=True` and the resolved hostname differs from
      `base_url`'s hostname.
    """
    if href is None:
        return None
    stripped = str(href).strip()
    if not stripped or stripped.startswith("#"):
        return None
    absolute = urljoin(base_url, stripped)
    parts = urlsplit(absolute)
    if parts.scheme not in ("http", "https"):
        return None
    if require_same_host:
        base_host = urlsplit(base_url).hostname or ""
        if (parts.hostname or "") != base_host:
            return None
    return absolute

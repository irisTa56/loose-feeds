from __future__ import annotations

from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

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

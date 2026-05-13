"""V1+V3 probe for the 13 non-RSS / broken-RSS sites.

V1: can httpx alone pull article links out of the index page?
V3: does trafilatura extract real content from a sample article?

Run with: uv run python scratch/probe_non_rss.py
"""

from __future__ import annotations

import asyncio
import re
from dataclasses import dataclass
from urllib.parse import urljoin, urlparse

import httpx
import trafilatura
from bs4 import BeautifulSoup

SITES: list[tuple[str, str, str]] = [
    # (label, index_url, article_path_pattern)
    ("cube.dev", "https://cube.dev/blog", r"^/blog/[^/]+/?$"),
    ("mem0.ai", "https://mem0.ai/blog", r"^/blog/[^/]+/?$"),
    ("memvid.com", "https://memvid.com/blog", r"^/blog/[^/]+/?$"),
    ("nosana.com", "https://nosana.com/blog/", r"^/blog/[^/]+/?$"),
    ("pathway.com", "https://pathway.com/blog", r"^/blog/[^/]+/?$"),
    ("surrealdb.com", "https://surrealdb.com/blog", r"^/blog/[^/]+/?$"),
    ("terramate.io", "https://terramate.io/rethinking-iac/", r"^/rethinking-iac/[^/]+/?$"),
    ("vast.ai", "https://vast.ai/blog", r"^/article/|^/blog/[^/]+/?$"),
    ("daft.ai", "https://www.daft.ai/blog", r"^/blog/[^/]+/?$"),
    ("influxdata.com", "https://www.influxdata.com/blog/", r"^/blog/[^/]+/?$"),
    ("meilisearch.com", "https://www.meilisearch.com/blog", r"^/blog/[^/]+/?$"),
    ("thundercompute", "https://www.thundercompute.com/blog", r"^/blog/[^/]+/?$"),
]

UA = "Mozilla/5.0 (Macintosh; Intel Mac OS X 14_0) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0 Safari/537.36"


@dataclass
class Probe:
    label: str
    status: int | None
    raw_html_bytes: int
    total_links: int
    matched_links: int
    sample_articles: list[tuple[str, int, int]]  # (url, status, extracted_chars)
    error: str | None = None


def extract_article_links(html: str, base_url: str, pattern: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    base_host = urlparse(base_url).netloc
    rx = re.compile(pattern)
    seen: set[str] = set()
    out: list[str] = []
    for a in soup.find_all("a", href=True):
        href = a["href"]
        absurl = urljoin(base_url, href)
        parsed = urlparse(absurl)
        if parsed.netloc and parsed.netloc != base_host:
            continue
        path = parsed.path
        if rx.search(path):
            key = absurl.split("#")[0].split("?")[0]
            if key not in seen:
                seen.add(key)
                out.append(key)
    return out


async def probe_one(client: httpx.AsyncClient, label: str, url: str, pattern: str) -> Probe:
    try:
        resp = await client.get(
            url, headers={"User-Agent": UA}, follow_redirects=True, timeout=20.0
        )
    except Exception as exc:  # noqa: BLE001
        return Probe(label, None, 0, 0, 0, [], error=f"index fetch failed: {exc!r}")

    if resp.status_code >= 400:
        return Probe(label, resp.status_code, len(resp.content), 0, 0, [], error="index non-2xx")

    html = resp.text
    soup = BeautifulSoup(html, "html.parser")
    total_links = len(soup.find_all("a", href=True))
    matched = extract_article_links(html, str(resp.url), pattern)

    samples: list[tuple[str, int, int]] = []
    for u in matched[:3]:
        try:
            r2 = await client.get(
                u, headers={"User-Agent": UA}, follow_redirects=True, timeout=20.0
            )
            text = trafilatura.extract(r2.text) or ""
            samples.append((u, r2.status_code, len(text)))
        except Exception as exc:  # noqa: BLE001
            samples.append((u, -1, 0))
            _ = exc

    return Probe(label, resp.status_code, len(resp.content), total_links, len(matched), samples)


async def main() -> None:
    async with httpx.AsyncClient() as client:
        results = await asyncio.gather(
            *(probe_one(client, label, url, pat) for label, url, pat in SITES)
        )

    print(f"{'site':<18}{'http':>6}{'html-KB':>10}{'<a>':>6}{'matched':>10}  V1   V3-ok/3")
    print("-" * 78)
    for r in results:
        v1 = "OK" if r.matched_links >= 10 else ("PARTIAL" if r.matched_links >= 3 else "FAIL")
        v3_ok = sum(1 for _, sc, n in r.sample_articles if sc == 200 and n >= 500)
        kb = r.raw_html_bytes // 1024
        http_str = str(r.status) if r.status else "ERR"
        print(
            f"{r.label:<18}{http_str:>6}{kb:>10}{r.total_links:>6}{r.matched_links:>10}  {v1:<7}{v3_ok}/3"
        )
        if r.error:
            print(f"  ! {r.error}")
        for u, sc, n in r.sample_articles:
            print(f"    - [{sc}] {n:>6}ch  {u}")
    print()


if __name__ == "__main__":
    asyncio.run(main())

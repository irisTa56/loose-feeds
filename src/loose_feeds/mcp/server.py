import asyncio
import logging
from typing import Any, Literal

import httpx
from fastmcp import FastMCP
from pydantic import ValidationError

from loose_feeds.config.settings import AppSettings
from loose_feeds.config.sites import SiteConfig
from loose_feeds.domain.components import Components
from loose_feeds.domain.discover import (
    DiscoveryError,
    DiscoveryRejection,
    UnreachableURLError,
    UnsafeURLError,
)
from loose_feeds.domain.discover import discover_site as discover_site_domain
from loose_feeds.domain.ids import validate_article_id
from loose_feeds.domain.search import search_articles
from loose_feeds.domain.sites import (
    SiteAlreadyExistsError,
    SiteEntryInput,
    SiteNotFoundError,
)
from loose_feeds.domain.sites import (
    add_site as add_site_domain,
)
from loose_feeds.domain.sites import (
    delete_site as delete_site_domain,
)
from loose_feeds.domain.sites import (
    list_sites as list_sites_domain,
)
from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    Status,
    transition,
)
from loose_feeds.domain.submit import SubmitError
from loose_feeds.domain.submit import submit_url as submit_url_domain
from loose_feeds.embed.base import build_embedder
from loose_feeds.store.sqlite import Article, MetadataStore, StaleStateError
from loose_feeds.store.vector import LanceVectorStore

logger = logging.getLogger(__name__)

PrefilterStrategy = Literal["none"]


def _article_summary(article: Article) -> dict[str, Any]:
    return {
        "id": article.id,
        "canonical_url": article.canonical_url,
        "title": article.title,
        "status": article.status,
        "summary": article.summary,
        "fetched_at": article.fetched_at,
        "created_at": article.created_at,
    }


# --- Tool implementations ---------------------------------------------------
#
# Defined at module scope (rather than as closures inside `build_mcp_server`)
# so tests can call them directly with a synthetic `components`, bypassing
# FastMCP's schema validation. That matters specifically for the
# `prefilter_strategy` runtime guard — Pydantic's Literal check rejects
# unsupported values before a `call_tool` body ever runs, so without a direct
# call path the guard is untestable.


def list_pending_articles_impl(
    components: Components,
    limit: int = 50,
    since: int | None = None,
    prefilter_strategy: PrefilterStrategy = "none",
) -> dict[str, Any]:
    # Phase 1 ships only the no-op prefilter. Keep a runtime guard alongside
    # the Literal annotation so out-of-band MCP clients that bypass schema
    # validation cannot silently get the wrong behavior.
    if prefilter_strategy != "none":
        raise ValueError(f"prefilter_strategy={prefilter_strategy!r} is not supported in Phase 1")
    rows = components.meta.list_by_status("pending", limit=limit, since=since)
    return {
        "items": [_article_summary(a) for a in rows],
        "current_recommended_count": components.meta.count_by_status("recommended"),
    }


def get_article_content_impl(components: Components, id: str) -> dict[str, Any]:
    # PAT-101: SQLite is authoritative for *article existence*; LanceDB is
    # authoritative for *body availability*. A `None` content value collapses
    # two underlying states — no LanceDB row at all, or LanceDB row with NULL
    # content — because the recommender LLM treats them identically and falls
    # back to title+summary. Callers MUST NOT translate `None` into a 404.
    validate_article_id(id)
    article = components.meta.get_article(id)
    if article is None:
        raise ValueError(f"article {id!r} not found")
    return {
        "id": article.id,
        "canonical_url": article.canonical_url,
        "title": article.title,
        "content": components.vector.get_content(id),
        "status": article.status,
        "summary": article.summary,
        "fetched_at": article.fetched_at,
    }


def get_user_history_impl(
    components: Components,
    status: Status,
    limit: int = 50,
) -> list[dict[str, Any]]:
    rows = components.meta.list_by_status(status, limit=limit)
    return [_article_summary(a) for a in rows]


def mark_recommended_impl(
    components: Components, id: str, summary: str, reason: str
) -> dict[str, str]:
    validate_article_id(id)
    try:
        transition(
            components.meta,
            id,
            "recommended",
            "recommender",
            summary=summary,
            reason=reason,
        )
    except ArticleNotFoundError as exc:
        raise ValueError(f"article {id!r} not found") from exc
    except (IllegalTransitionError, StaleStateError) as exc:
        raise ValueError(str(exc)) from exc
    return {"id": id, "to": "recommended"}


def mark_rejected_impl(components: Components, id: str, reason: str) -> dict[str, str]:
    validate_article_id(id)
    try:
        transition(components.meta, id, "rejected", "recommender", reason=reason)
    except ArticleNotFoundError as exc:
        raise ValueError(f"article {id!r} not found") from exc
    except (IllegalTransitionError, StaleStateError) as exc:
        raise ValueError(str(exc)) from exc
    return {"id": id, "to": "rejected"}


def search_articles_impl(
    components: Components,
    query: str,
    status_filter: str | None = None,
    k: int = 20,
) -> list[dict[str, Any]]:
    hits = search_articles(query, components, status_filter=status_filter, k=k)
    return [
        {
            "id": h.id,
            "canonical_url": h.canonical_url,
            "title": h.title,
            "status": h.status,
            "summary": h.summary,
            "score": h.score,
        }
        for h in hits
    ]


async def submit_url_impl(
    components: Components, url: str, source_hint: str | None = None
) -> dict[str, Any]:
    try:
        result = await submit_url_domain(url, components, source_hint=source_hint)
    except SubmitError as exc:
        raise ValueError(str(exc)) from exc
    return {
        "id": result.article_id,
        "canonical_url": result.canonical_url,
        "created": result.created,
    }


# --- Site management tools (REQ-006) ---------------------------------------


def _site_to_dict(site: SiteConfig) -> dict[str, Any]:
    return {
        "id": site.id,
        "name": site.name,
        "feed_url": site.feed_url,
        "half_life_days": site.half_life_days,
    }


async def discover_site_impl(components: Components, url: str) -> dict[str, Any]:
    # Discovery exceptions are flattened to `ValueError` (MCP convention) but
    # the message prefix preserves the category that the HTTP side encodes in
    # status codes (PAT-002 — `api/sites.py::map_site_error`): `unsafe url:`
    # is a policy refusal (do not retry); `unreachable:` is transient
    # (retry is reasonable); `<reason>:` mirrors the structured 422 categories
    # used by `DiscoveryRejection` (currently `needs_js`); other discovery
    # errors are generic.
    try:
        result = await discover_site_domain(url, components)
    except UnsafeURLError as exc:
        raise ValueError(f"unsafe url: {exc}") from exc
    except UnreachableURLError as exc:
        raise ValueError(f"unreachable: {exc}") from exc
    except DiscoveryRejection as exc:
        raise ValueError(f"{exc.reason}: {exc}") from exc
    except DiscoveryError as exc:
        raise ValueError(f"discovery failed: {exc}") from exc
    return {
        "source_url": result.source_url,
        "candidates": [
            {
                "feed_url": c.feed_url,
                "feed_type": c.feed_type,
                "title": c.title,
                "entry_count": c.entry_count,
                "suggested_id": c.suggested_id,
                "suggested_name": c.suggested_name,
                "sample_urls": list(c.sample_urls),
                "index_url": c.index_url,
                "article_url_pattern": c.article_url_pattern,
            }
            for c in result.candidates
        ],
    }


def add_site_impl(
    components: Components,
    id: str,
    name: str,
    feed_url: str,
    half_life_days: int = 14,
) -> dict[str, Any]:
    # Catch `ValidationError` specifically (Pydantic v2 raises it as a
    # `ValueError` subclass with a structured `.errors()` payload). Surfacing
    # the structured form lets MCP clients show field-level diagnostics
    # rather than re-parsing a free-text dump.
    try:
        entry = SiteEntryInput(id=id, name=name, feed_url=feed_url, half_life_days=half_life_days)
    except ValidationError as exc:
        raise ValueError(f"invalid site entry: {exc.errors()}") from exc
    try:
        site = add_site_domain(entry, components)
    except SiteAlreadyExistsError as exc:
        raise ValueError(str(exc)) from exc
    return _site_to_dict(site)


def list_sites_impl(components: Components) -> list[dict[str, Any]]:
    return [_site_to_dict(s) for s in list_sites_domain(components)]


def delete_site_impl(components: Components, site_id: str) -> None:
    try:
        delete_site_domain(site_id, components)
    except SiteNotFoundError as exc:
        raise ValueError(str(exc)) from exc


def build_mcp_server(components: Components) -> FastMCP:
    """Construct a FastMCP server bound to the given runtime components.

    Each registered tool is a thin closure that delegates to the matching
    `*_impl` function above; the closure exists only to capture `components`
    so it stays out of the public MCP tool schema (REQ-005).
    """
    mcp: FastMCP = FastMCP("loose-feeds")

    @mcp.tool
    def list_pending_articles(
        limit: int = 50,
        since: int | None = None,
        prefilter_strategy: PrefilterStrategy = "none",
    ) -> dict[str, Any]:
        return list_pending_articles_impl(components, limit, since, prefilter_strategy)

    @mcp.tool
    def get_article_content(id: str) -> dict[str, Any]:
        return get_article_content_impl(components, id)

    @mcp.tool
    def get_user_history(status: Status, limit: int = 50) -> list[dict[str, Any]]:
        return get_user_history_impl(components, status, limit)

    @mcp.tool
    def mark_recommended(id: str, summary: str, reason: str) -> dict[str, str]:
        return mark_recommended_impl(components, id, summary, reason)

    @mcp.tool
    def mark_rejected(id: str, reason: str) -> dict[str, str]:
        return mark_rejected_impl(components, id, reason)

    @mcp.tool(name="search_articles")
    def search_articles_tool(
        query: str,
        status_filter: str | None = None,
        k: int = 20,
    ) -> list[dict[str, Any]]:
        return search_articles_impl(components, query, status_filter, k)

    @mcp.tool(name="submit_url")
    async def submit_url_tool(url: str, source_hint: str | None = None) -> dict[str, Any]:
        return await submit_url_impl(components, url, source_hint)

    @mcp.tool(name="discover_site")
    async def discover_site_tool(url: str) -> dict[str, Any]:
        return await discover_site_impl(components, url)

    @mcp.tool(name="add_site")
    def add_site_tool(
        id: str,
        name: str,
        feed_url: str,
        half_life_days: int = 14,
    ) -> dict[str, Any]:
        return add_site_impl(components, id, name, feed_url, half_life_days)

    @mcp.tool(name="list_sites")
    def list_sites_tool() -> list[dict[str, Any]]:
        return list_sites_impl(components)

    @mcp.tool(name="delete_site")
    def delete_site_tool(site_id: str) -> None:
        delete_site_impl(components, site_id)

    return mcp


def main() -> None:
    """Entry point registered as `loose-feeds-mcp` for stdio transport."""
    logging.basicConfig(level=logging.INFO)
    settings = AppSettings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    meta = MetadataStore(settings.data_dir / "loose-feeds.db")
    embedder = build_embedder(settings)
    vector = LanceVectorStore(settings.data_dir / "vectors.lance", dim=embedder.dim)
    http_client = httpx.AsyncClient(timeout=30.0)
    components = Components(
        meta=meta,
        vector=vector,
        embedder=embedder,
        http_client=http_client,
        sites_toml_path=settings.resolved_sites_toml_path,
    )
    server = build_mcp_server(components)
    try:
        server.run(transport="stdio")
    finally:
        # `server.run` blocks on its own event loop and tears it down before
        # returning, so we are back in sync context. Spin up a fresh loop just
        # to drive `AsyncClient.aclose()` — leaking the client otherwise emits
        # a ResourceWarning on every shutdown.
        try:
            asyncio.run(http_client.aclose())
        except Exception:  # noqa: BLE001
            logger.exception("failed to close http client during shutdown")
        meta.close()
        vector.close()


if __name__ == "__main__":
    main()

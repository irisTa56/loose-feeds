import asyncio
import logging
from typing import Any, Literal

import httpx
from fastmcp import FastMCP

from loose_feeds.config.settings import DEFAULT_HTTP_HEADERS, AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.domain.ids import validate_article_id
from loose_feeds.domain.prefilter import prefilter_vector_topk
from loose_feeds.domain.search import search_articles
from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    Status,
    transition,
)
from loose_feeds.domain.submit import SubmitError
from loose_feeds.domain.submit import submit_url as submit_url_domain
from loose_feeds.embed.base import build_embedder
from loose_feeds.ingest.browser import require_playwright_if_needed
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import Article, MetadataStore, StaleStateError
from loose_feeds.store.vector import LanceVectorStore

logger = logging.getLogger(__name__)

PrefilterStrategy = Literal["none", "vector_topk", "hybrid"]
StrategyApplied = Literal[
    "none",
    "vector_topk_clusters",
    "vector_topk_single_centroid",
    "vector_topk_fallback_history",
]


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


def _empty_prefilter_metadata() -> dict[str, Any]:
    """Per-item triage fields with default values.

    Used by the `prefilter_strategy="none"` branch so the response shape is
    uniform across strategies (REQ-810). The dict-mapping does NOT widen
    `_article_summary` per REQ-811 — `get_user_history` / `search_articles`
    continue to use the bare-article shape.
    """
    return {
        "cluster_id": None,
        "centroid_distance": None,
        "nearest_interested_distance": None,
        "matched_anchors": [],
        "is_exploration": False,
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
    """Dispatch to the configured prefilter strategy.

    `strategy_applied` in the response indicates which path actually produced
    the items — distinct from the requested strategy when `vector_topk` falls
    back to the unfiltered pending list because `interested` history is below
    HISTORY_THRESHOLD (REQ-703 / REQ-709). The recommender uses this to
    detect an unbounded response and adjust prompt budget.
    """
    strategy_applied: StrategyApplied
    items: list[dict[str, Any]]
    if prefilter_strategy == "none":
        rows = components.meta.list_by_status("pending", limit=limit, since=since)
        strategy_applied = "none"
        items = [{**_article_summary(a), **_empty_prefilter_metadata()} for a in rows]
    elif prefilter_strategy == "vector_topk":
        prefilter_items, strategy_applied = prefilter_vector_topk(
            components, limit=limit, since=since
        )
        items = [
            {
                **_article_summary(it.article),
                "cluster_id": it.cluster_id,
                "centroid_distance": it.centroid_distance,
                "nearest_interested_distance": it.nearest_interested_distance,
                "matched_anchors": list(it.matched_anchors),
                "is_exploration": it.is_exploration,
            }
            for it in prefilter_items
        ]
    elif prefilter_strategy == "hybrid":
        # Until the negative centroid + time decay ship, the runtime guard
        # rejects the literal so out-of-band clients can't silently get the
        # wrong behavior.
        raise ValueError("prefilter_strategy='hybrid' is not supported until Phase 2")
    else:  # pragma: no cover — Literal narrows this away at the schema layer
        raise ValueError(f"unknown prefilter_strategy={prefilter_strategy!r}")
    return {
        "items": items,
        "current_recommended_count": components.meta.count_by_status("recommended"),
        "strategy_applied": strategy_applied,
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


def _apply_recommender_transition(
    components: Components,
    id: str,
    to_state: Status,
    *,
    summary: str | None = None,
    reason: str | None = None,
) -> dict[str, str]:
    """MCP analog of `api/transitions.py::apply_transition`.

    Validates the id, runs a `recommender`-actor transition, and translates the
    three domain exceptions into `ValueError` so the FastMCP layer surfaces them
    as tool errors. Both `recommender` edges (`pending → recommended | rejected`)
    flow through here, keeping the error-mapping in one place.
    """
    validate_article_id(id)
    try:
        transition(components, id, to_state, "recommender", summary=summary, reason=reason)
    except ArticleNotFoundError as exc:
        raise ValueError(f"article {id!r} not found") from exc
    except (IllegalTransitionError, StaleStateError) as exc:
        raise ValueError(str(exc)) from exc
    return {"id": id, "to": to_state}


def mark_recommended_impl(
    components: Components, id: str, summary: str, reason: str
) -> dict[str, str]:
    return _apply_recommender_transition(
        components, id, "recommended", summary=summary, reason=reason
    )


def mark_rejected_impl(components: Components, id: str, reason: str) -> dict[str, str]:
    return _apply_recommender_transition(components, id, "rejected", reason=reason)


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

    return mcp


def main() -> None:
    """Entry point registered as `loose-feeds-mcp` for stdio transport."""
    logging.basicConfig(
        level=logging.INFO,
        # See `loose_feeds.__main__` for the ISO 8601 + millisecond rationale.
        format="%(asctime)s.%(msecs)03d %(levelname)s %(name)s: %(message)s",
        datefmt="%Y-%m-%dT%H:%M:%S",
    )
    settings = AppSettings()
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    # TASK-910 / CON-903: same `requires_browser` startup gate as
    # `api/app.py::_build_default_components`. Both entry points must
    # share the check because either can hit `requires_browser=True` on
    # `sites.toml` without the optional extra installed.
    require_playwright_if_needed(settings.resolved_sites_toml_path)
    embedder = build_embedder(settings)
    # Stores assume migrations have already run against `data_dir`.
    run_migrations(settings.data_dir, dim=embedder.dim)
    meta = MetadataStore(settings.data_dir / "loose-feeds.db")
    vector = LanceVectorStore(settings.data_dir / "vectors.lance", dim=embedder.dim)
    http_client = httpx.AsyncClient(
        timeout=settings.http_timeout_sec,
        headers=DEFAULT_HTTP_HEADERS,
    )
    components = Components(
        meta=meta,
        vector=vector,
        embedder=embedder,
        http_client=http_client,
        sites_toml_path=settings.resolved_sites_toml_path,
        data_dir=settings.data_dir,
    )
    # RISK-702: validate persisted anchors against the live embedder dim at
    # startup so a mismatch aborts the process here, not on the first
    # `vector_topk` MCP call. Mirrors the same check in `api/app.py`'s lifespan.
    components.get_anchors()
    server = build_mcp_server(components)
    try:
        server.run(transport="stdio")
    finally:
        # `server.run` blocks on its own event loop and tears it down before
        # returning, so we are back in sync context. Spin up a fresh loop to
        # drive the async closers — both the http client and the Playwright
        # bundle need it — so we coalesce them into one `asyncio.run` rather
        # than booting the loop twice.
        async def _aclose() -> None:
            # REQ-906: persist browser storage_state and tear down the
            # Chromium process. No-op when no browser was ever launched.
            await components.close()
            await http_client.aclose()

        try:
            asyncio.run(_aclose())
        except Exception:  # noqa: BLE001
            logger.exception("failed to close async resources during shutdown")
        meta.close()
        vector.close()


if __name__ == "__main__":
    main()

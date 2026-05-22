import re
from typing import Annotated, Any, Literal

from fastmcp import FastMCP
from pydantic import Field

from loose_feeds.domain.anchors import (
    AnchorExistsError,
    AnchorLimitExceededError,
    AnchorNotFoundError,
    AnchorTextEmptyError,
)
from loose_feeds.domain.anchors import create_anchor as create_anchor_domain
from loose_feeds.domain.anchors import delete_anchor as delete_anchor_domain
from loose_feeds.domain.components import Components
from loose_feeds.domain.ids import validate_article_id
from loose_feeds.domain.pass_registry import PassParameterMismatchError, UnknownPassError
from loose_feeds.domain.prefilter import prefilter_vector_topk
from loose_feeds.domain.reject_reason import (
    RecommenderRejectReason,
    validate_recommender_reject_reason,
)
from loose_feeds.domain.search import search_articles
from loose_feeds.domain.state_machine import (
    ArticleNotFoundError,
    IllegalTransitionError,
    Status,
    transition,
)
from loose_feeds.domain.submit import SubmitError
from loose_feeds.domain.submit import submit_url as submit_url_domain
from loose_feeds.store.sqlite import Article, StaleStateError

PrefilterStrategy = Literal["none", "vector_topk", "hybrid"]
StrategyApplied = Literal[
    "none",
    "vector_topk_clusters",
    "vector_topk_single_centroid",
    "vector_topk_fallback_history",
]


def _history_item(article: Article) -> dict[str, Any]:
    """Article projection for `get_user_history` (REQ-1101).

    Mirrors `_pending_listing_item` plus `summary`. The two helpers are kept
    distinct so the per-tool projection contract (GUD-1100) is visible at
    the call site rather than expressed as an opt-in flag. `search_articles`
    constructs its own dict (it carries `score`) but is the same contract.
    """
    return {
        "id": article.id,
        "canonical_url": article.canonical_url,
        "title": article.title,
        "status": article.status,
        "summary": article.summary,
        "recommend_category": article.recommend_category,
        "reject_reason": article.reject_reason,
        "reject_note": article.reject_note,
        "fetched_at": article.fetched_at,
        "created_at": article.created_at,
    }


def _pending_listing_item(article: Article) -> dict[str, Any]:
    """Listing-only projection for `list_pending_articles` (REQ-1100).

    Identical to `_history_item` minus `summary`. The triage-then-fetch
    workflow (PAT-1100) treats `list_pending_articles` as the high-volume
    triage surface — recommender shortlists on title + triage metadata, then
    calls `get_article_content` for the bodies of items it chose to
    investigate. Sending `summary` up-front pays per-row cost regardless of
    which rows the recommender will act on. Per-tool projection is a
    tool-level contract (GUD-1100); sibling tools keep the richer shape.
    """
    return {
        "id": article.id,
        "canonical_url": article.canonical_url,
        "title": article.title,
        "status": article.status,
        "fetched_at": article.fetched_at,
        "created_at": article.created_at,
    }


def _empty_prefilter_metadata() -> dict[str, Any]:
    """Per-item triage fields with default values.

    Used by the `prefilter_strategy="none"` branch so the response shape is
    uniform across strategies (REQ-810). The dict-mapping does NOT widen
    `_history_item` per REQ-811 — `get_user_history` / `search_articles`
    continue to use the bare-article shape.
    """
    return {
        "cluster_id": None,
        "centroid_distance": None,
        "nearest_interested_distance": None,
        "matched_anchors": [],
        "is_exploration": False,
    }


# REQ-1606 / PAT-1600: `cursor` is server-minted (`uuid4().hex`) and must
# match this shape exactly on subsequent calls. Whitespace, wrong length,
# uppercase hex, and non-hex characters all fall under "malformed" so a
# client-side typo cannot reach the registry-miss path that names "server
# restarted" as the likely cause (REQ-1606 distinguishes the two cases).
# `\A` / `\Z` are explicit even though the only use site is `fullmatch`,
# so a refactor to `match` later cannot silently re-admit a "starts-with-
# 32-hex" prefix.
_CURSOR_SHAPE_RE = re.compile(r"\A[0-9a-f]{32}\Z")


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
    cursor: str = "",
) -> dict[str, Any]:
    """Dispatch to the configured prefilter strategy.

    `strategy_applied` in the response indicates which path actually produced
    the items — distinct from the requested strategy when `vector_topk` falls
    back to the unfiltered pending list because `interested` history is below
    HISTORY_THRESHOLD (REQ-703 / REQ-709). The recommender uses this to
    detect an unbounded response and adjust prompt budget.

    `cursor` (REQ-1600) carries the server-side pass identity. `""` mints a
    fresh pass and registers an empty seen-set; any non-empty value is
    interpreted as an existing `pass_id` and its accumulated seen-set is
    threaded into the prefilter's internal `exclude_ids` plumbing (REQ-1603,
    preserved unchanged). At end of call the returned ids are registered
    back into the seen-set (REQ-1604 — unconditional, including on empty
    responses). The response carries a `cursor` field: `pass_id` if items
    were returned (more may exist), `""` iff `len(items) == 0` (drained,
    REQ-1608). Unknown `pass_id` → `ValueError("cursor: unknown pass_id
    (server restarted?)")` so the SKILL retries with `""`. Malformed
    cursor → `ValueError("cursor: malformed")`.
    """
    if cursor == "":
        pass_id = components.pass_registry.start_pass(
            since=since, prefilter_strategy=prefilter_strategy
        )
        excluded: frozenset[str] = components.pass_registry.seen(
            pass_id, since=since, prefilter_strategy=prefilter_strategy
        )
    else:
        # Shape pre-check before the registry lookup so a client-side typo
        # surfaces as "malformed" rather than "server restarted" (REQ-1606).
        if _CURSOR_SHAPE_RE.fullmatch(cursor) is None:
            raise ValueError("cursor: malformed")
        pass_id = cursor
        try:
            excluded = components.pass_registry.seen(
                pass_id, since=since, prefilter_strategy=prefilter_strategy
            )
        except UnknownPassError as exc:
            raise ValueError("cursor: unknown pass_id (server restarted?)") from exc
        except PassParameterMismatchError as exc:
            # Pinned `since` / `prefilter_strategy` change mid-pass breaks
            # the REQ-1608 drain proof. Naming the recovery (`cursor=""`)
            # makes the SKILL's error-handling path identical to the
            # server-restart case.
            raise ValueError(f'cursor: {exc} — restart the pass with cursor=""') from exc

    strategy_applied: StrategyApplied
    items: list[dict[str, Any]]
    if prefilter_strategy == "none":
        # Overfetch by `len(excluded)` so the filtered prefix still yields
        # `limit` rows whenever the pool is large enough; when the pool is
        # smaller the post-filter list naturally falls below `limit` and
        # the next call's empty response is the drain signal (REQ-1608).
        rows = components.meta.list_by_status("pending", limit=limit + len(excluded), since=since)
        if excluded:
            rows = [a for a in rows if a.id not in excluded]
        rows = rows[:limit]
        strategy_applied = "none"
        items = [{**_pending_listing_item(a), **_empty_prefilter_metadata()} for a in rows]
    elif prefilter_strategy == "vector_topk":
        prefilter_items, strategy_applied = prefilter_vector_topk(
            components, limit=limit, since=since, exclude_ids=excluded
        )
        items = [
            {
                **_pending_listing_item(it.article),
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

    # REQ-1604: register returned ids back into the pass's seen-set. The
    # extend is unconditional — an empty `items` is a legal no-op extend so
    # the registered pass remains valid through a drained response.
    components.pass_registry.extend(pass_id, (it["id"] for it in items))
    # REQ-1608: emit `""` iff drained (len==0), else the pass token. Do
    # NOT use `len(items) < limit` — mid-pass calls legitimately return
    # `0 < len < limit` (e.g., exploration budget partially filled).
    if items:
        next_cursor = pass_id
    else:
        # Drained: drop the pass entry so empty-pool / end-of-pool calls
        # do not leak entries for the lifetime of the process (RISK-1600).
        components.pass_registry.drop(pass_id)
        next_cursor = ""
    return {
        "items": items,
        "current_recommended_count": components.meta.count_by_status("recommended"),
        "strategy_applied": strategy_applied,
        "cursor": next_cursor,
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
    return [_history_item(a) for a in rows]


def _apply_recommender_transition(
    components: Components,
    id: str,
    to_state: Status,
    *,
    summary: str | None = None,
    recommend_category: str | None = None,
    reject_reason: str | None = None,
    reject_note: str | None = None,
) -> dict[str, str]:
    """MCP analog of `api/transitions.py::apply_transition`.

    Validates the id, runs a `recommender`-actor transition, and translates the
    three domain exceptions into `ValueError` so the FastMCP layer surfaces them
    as tool errors. Both `recommender` edges (`pending → recommended | rejected`)
    flow through here, keeping the error-mapping in one place.

    This is the boundary at which the public MCP parameter name `reason`
    translates to the internal / column name `reject_reason` (REQ-1303): the
    MCP tool exposes `reason` for natural reading at the call site
    (`mark_rejected(reason=...)`) while the store / state-machine layer uses
    `reject_reason` so the column-narrowed semantic is visible internally.
    """
    validate_article_id(id)
    try:
        transition(
            components,
            id,
            to_state,
            "recommender",
            summary=summary,
            recommend_category=recommend_category,
            reject_reason=reject_reason,
            reject_note=reject_note,
        )
    except ArticleNotFoundError as exc:
        raise ValueError(f"article {id!r} not found") from exc
    except (IllegalTransitionError, StaleStateError) as exc:
        raise ValueError(str(exc)) from exc
    return {"id": id, "to": to_state}


def mark_recommended_impl(
    components: Components, id: str, summary: str, category: str
) -> dict[str, str]:
    return _apply_recommender_transition(
        components, id, "recommended", summary=summary, recommend_category=category
    )


def mark_rejected_impl(
    components: Components,
    id: str,
    reason: RecommenderRejectReason,
    reason_note: str | None = None,
) -> dict[str, str]:
    # Validate the id first — a bad id is a more fundamental error than a
    # missing reject_note, so it should surface in that order. Mirrors
    # `mark_recommended_impl` (id validation happens inside
    # `_apply_recommender_transition`'s first line).
    validate_article_id(id)
    validate_recommender_reject_reason(reason, reason_note)
    return _apply_recommender_transition(
        components, id, "rejected", reject_reason=reason, reject_note=reason_note
    )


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


def list_anchors_impl(components: Components) -> list[dict[str, Any]]:
    """Return all anchors as `{id, text, created_at}` dicts.

    The raw float32 `embedding` blob is omitted (REQ-1006) — it is bandwidth
    noise to an LLM tool consumer and the projection matches `AnchorOut` in
    the HTTP router.
    """
    return [
        {"id": a.id, "text": a.text, "created_at": a.created_at}
        for a in components.meta.list_anchors()
    ]


def create_anchor_impl(components: Components, text: str) -> dict[str, Any]:
    """Create an anchor and return its `{id, text, created_at}` projection.

    REQ-1007: the three create-side domain errors (`AnchorTextEmptyError`,
    `AnchorExistsError`, `AnchorLimitExceededError`) all map to `ValueError`
    with the exception's stringified message so the wire failure shape is
    uniform — FastMCP surfaces `ValueError` as a tool error.
    """
    try:
        anchor = create_anchor_domain(components, text)
    except (AnchorTextEmptyError, AnchorExistsError, AnchorLimitExceededError) as exc:
        raise ValueError(str(exc)) from exc
    return {"id": anchor.id, "text": anchor.text, "created_at": anchor.created_at}


def delete_anchor_impl(components: Components, anchor_id: int) -> dict[str, int]:
    """Delete an anchor by id, returning `{id: anchor_id}` on success.

    REQ-1008: `AnchorNotFoundError` maps to `ValueError`. The `int` annotation
    matches `MetadataStore.delete_anchor`; FastMCP's schema layer rejects
    non-integers before this body runs.
    """
    try:
        delete_anchor_domain(components, anchor_id)
    except AnchorNotFoundError as exc:
        raise ValueError(str(exc)) from exc
    return {"id": anchor_id}


async def submit_url_impl(
    components: Components,
    url: str,
    source_hint: str | None = None,
    revive_rejected: bool = False,
) -> dict[str, Any]:
    try:
        result = await submit_url_domain(
            url,
            components,
            source_hint=source_hint,
            revive_rejected=revive_rejected,
        )
    except SubmitError as exc:
        # All `SubmitError` subclasses (including `SubmitRejectedError`)
        # map to `ValueError` at the MCP boundary, matching the existing
        # convention. The agent inspects the message to decide whether
        # to retry with `revive_rejected=True`; structured fields are
        # not needed at this layer because the tool author is the agent
        # itself.
        raise ValueError(str(exc)) from exc
    return {
        "id": result.article_id,
        "canonical_url": result.canonical_url,
        "created": result.created,
        "revived": result.revived,
    }


def build_mcp_server(components: Components) -> FastMCP:
    """Construct a FastMCP server bound to the given runtime components.

    Each registered tool is a thin closure that delegates to the matching
    `*_impl` function above; the closure exists only to capture `components`
    so it stays out of the public MCP tool schema (REQ-005).
    """
    mcp: FastMCP = FastMCP("loose-feeds")

    # REQ-1601 / PAT-1400: `cursor` is a flat, non-nullable string with
    # default `""`. `Annotated[str, Field(default="")]` keeps the wire
    # schema flat (no `anyOf`, no `null`) for clients that do not walk
    # `anyOf` (Claude Desktop, Cowork harness). The Python-level default
    # is intentionally omitted — `Field(default=...)` is what FastMCP /
    # pydantic reads for the wire schema, mirroring the prior
    # `exclude_ids: Annotated[list[str], Field(default_factory=list)]`
    # shape so the closure stays consistent across plan generations.
    @mcp.tool
    def list_pending_articles(
        limit: int = 50,
        since: int | None = None,
        prefilter_strategy: PrefilterStrategy = "none",
        *,
        cursor: Annotated[str, Field(default="")],
    ) -> dict[str, Any]:
        """List pending articles for recommender triage.

        `cursor` is a server-issued opaque token threading the recommender's
        per-pass seen-set across pages.

        - Start a pass: pass `cursor=""` (or omit it). The response's
          `cursor` field carries the server-minted `pass_id`.
        - Continue: pass that `pass_id` back verbatim each call.
        - Terminate: when the response's `cursor == ""`, the pool reachable
          under this strategy + `since` is drained for this pass.

        Unknown cursor (server restart in mid-pass) → `ValueError` whose
        message names "server restarted"; retry with `cursor=""` to start
        a fresh pass. Malformed cursor (not exactly 32 lowercase hex) →
        `ValueError("cursor: malformed")`. The per-pass seen-set lives on
        the server (`Components.pass_registry`); clients no longer carry
        an `exclude_ids` array on the wire.
        """
        return list_pending_articles_impl(components, limit, since, prefilter_strategy, cursor)

    @mcp.tool
    def get_article_content(id: str) -> dict[str, Any]:
        return get_article_content_impl(components, id)

    @mcp.tool
    def get_user_history(status: Status, limit: int = 50) -> list[dict[str, Any]]:
        return get_user_history_impl(components, status, limit)

    @mcp.tool
    def mark_recommended(id: str, summary: str, category: str) -> dict[str, str]:
        """Mark an article as recommended.

        `category` is a recommender-prompt-driven free-text tag (e.g.
        `A-urgent:safety`, `B-high-regular:tooling`, `deep:research`). It is
        intentionally open — the recommender chooses the vocabulary — and is
        persisted to `articles.recommend_category`. It is NOT the reject-reason
        vocabulary; see `mark_rejected` for that.
        """
        return mark_recommended_impl(components, id, summary, category)

    @mcp.tool
    def mark_rejected(
        id: str,
        reason: RecommenderRejectReason,
        reason_note: str | None = None,
    ) -> dict[str, str]:
        """Mark an article as rejected by the recommender.

        `reason` is a closed vocabulary covering the empirically-observed
        recommender failure modes:

          - `learn-triage:{off-domain,off-shape,shallow,deep}`
          - `anchor-fp:{marketing,topical-drift,incidental-match}`
          - `haiku-fp:overconfident-deep`
          - `other` — escape hatch for novel failure modes; REQUIRES a
            non-blank `reason_note` describing what does not fit.

        `reason_note` is optional for the closed values and mandatory when
        `reason == "other"`. Persisted to `articles.reject_note`.

        This tool is recommender-only — `user:*` reject reasons are written
        server-side by the HTTP / UI reject path and are rejected here by
        the FastMCP schema layer.
        """
        return mark_rejected_impl(components, id, reason, reason_note)

    @mcp.tool(name="search_articles")
    def search_articles_tool(
        query: str,
        status_filter: str | None = None,
        k: int = 20,
    ) -> list[dict[str, Any]]:
        return search_articles_impl(components, query, status_filter, k)

    @mcp.tool(name="submit_url")
    async def submit_url_tool(
        url: str,
        source_hint: str | None = None,
        revive_rejected: bool = False,
    ) -> dict[str, Any]:
        """Submit a URL into the recommender pipeline as `pending`.

        Re-submitting a known URL is a no-op for `pending` /
        `recommended` / `interested` rows. For `rejected` rows the
        call raises unless `revive_rejected=True` is passed — the
        explicit opt-in prevents a stray re-submit from silently
        un-doing the prior rejection. Use `revive_rejected=True` only
        when the agent has genuine new evidence that the previous
        rejection was wrong (e.g., the title was missing at the time
        and now is present).
        """
        return await submit_url_impl(components, url, source_hint, revive_rejected)

    @mcp.tool
    def list_anchors() -> list[dict[str, Any]]:
        return list_anchors_impl(components)

    @mcp.tool
    def create_anchor(text: str) -> dict[str, Any]:
        return create_anchor_impl(components, text)

    @mcp.tool
    def delete_anchor(anchor_id: int) -> dict[str, int]:
        return delete_anchor_impl(components, anchor_id)

    return mcp

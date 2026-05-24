import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest
from fastmcp import FastMCP
from fastmcp.exceptions import ToolError
from pydantic import ValidationError

from loose_feeds.domain.components import Components
from loose_feeds.ingest.pipeline import article_id_for
from loose_feeds.mcp.server import (
    build_mcp_server,
    create_anchor_impl,
    delete_anchor_impl,
    list_anchors_impl,
    list_pending_articles_impl,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests._vector_fixtures import aid_hex, axis_unit_vector
from tests.conftest import FakeEmbedder

HTML_BODY = (
    "<!doctype html><html><body><article><h1>Submitted</h1>"
    "<p>plenty of submit body content for trafilatura to extract here</p>"
    "</article></body></html>"
)


def _submit_transport() -> httpx.MockTransport:
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, text=HTML_BODY, headers={"Content-Type": "text/html"})

    return httpx.MockTransport(handler)


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=_submit_transport())
    try:
        yield Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client)
    finally:
        meta.close()
        vector.close()


@pytest.fixture
async def server_and_components(
    components: Components,
) -> AsyncIterator[tuple[FastMCP, Components]]:
    mcp = build_mcp_server(components)
    try:
        yield mcp, components
    finally:
        await components.http_client.aclose()


def _seed_pending(
    components: Components,
    url: str,
    text: str = "body content",
    *,
    body_in_vector: bool = True,
    interpret: bool = False,
) -> str:
    """Insert a pending article plus its vector. Optionally stamp interpretation.

    `interpret` is opt-in (default `False`) so the seeded row mirrors a
    fresh-ingest row at the moment before the interpretation job has run.
    Tests that list under `mode="recommendation"` (the default mode) MUST
    pass `interpret=True` so the seed surfaces in the judged-only pool —
    review fix H2: silent default-to-judged hid which tests depended on
    judgement vs. which would also accept unjudged rows.
    """
    aid = article_id_for(url)
    components.meta.insert_article(
        id=aid,
        canonical_url=url,
        status="pending",
        title="t",
        fetched_at=int(time.time()),
    )
    if body_in_vector:
        [vec] = components.embedder.embed([text])
        components.vector.upsert(aid, vec, int(time.time()), content=text)
    if interpret:
        components.meta.set_interpretation(
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=int(time.time()),
        )
    return aid


async def test_list_pending_articles_returns_envelope(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    # Recommendation mode (default) returns only judged pending — seed with
    # judgement stamped so the listing surfaces it.
    _seed_pending(components, "https://example.com/x", interpret=True)
    components.meta.insert_article(
        id="b" * 32, canonical_url="https://example.com/r", status="recommended"
    )
    result = await mcp.call_tool("list_pending_articles", {})
    payload = result.structured_content
    assert payload is not None
    assert len(payload["items"]) == 1
    item = payload["items"][0]
    assert item["status"] == "pending"
    # REQ-810 uniformity: the `none` strategy must still emit the prefilter
    # metadata fields with default values so the response shape is uniform
    # across strategies.
    assert item["cluster_id"] is None
    assert item["centroid_distance"] is None
    assert item["nearest_interested_distance"] is None
    assert item["matched_anchors"] == []
    assert item["is_exploration"] is False
    assert payload["current_recommended_count"] == 1
    assert payload["strategy_applied"] == "none"


async def test_list_pending_articles_schema_rejects_unknown_strategy(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """Pydantic's `Literal[...]` check rejects out-of-spec values at the
    schema layer before the tool body runs."""
    mcp, _ = server_and_components
    with pytest.raises(ValidationError):
        await mcp.call_tool("list_pending_articles", {"prefilter_strategy": "bogus"})


def test_list_pending_articles_runtime_guard_rejects_hybrid(
    components: Components,
) -> None:
    """`hybrid` is reserved for Phase 2; the in-body guard rejects it
    regardless of schema validation."""
    with pytest.raises(ValueError, match="hybrid"):
        list_pending_articles_impl(components, prefilter_strategy="hybrid")


def test_list_pending_articles_vector_topk_fallback_below_threshold(
    components: Components,
) -> None:
    """Below HISTORY_THRESHOLD interested rows → strategy_applied flags the
    fallback so the recommender can detect an unbounded response."""
    components.meta.insert_article(id="a" * 32, canonical_url="https://t/a", status="pending")
    components.meta.set_interpretation(
        "a" * 32,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=int(time.time()),
    )
    result = list_pending_articles_impl(components, prefilter_strategy="vector_topk")
    assert result["strategy_applied"] == "vector_topk_fallback_history"
    assert len(result["items"]) == 1


def test_list_pending_articles_vector_topk_centroid_path(
    components: Components,
) -> None:
    """Above HISTORY_THRESHOLD, the centroid path runs and is observable in
    `strategy_applied`. An anchor matching an off-centroid pending article
    force-inserts it (REQ-705)."""
    import numpy as np

    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    dim = FakeEmbedder.dim

    for i in range(HISTORY_THRESHOLD):
        aid = aid_hex(i)
        components.meta.insert_article(
            id=aid, canonical_url=f"https://t/{aid}", status="interested"
        )
        components.vector.upsert(
            aid, axis_unit_vector(i, axis=0, dim=dim, perturb=0.01 + i * 0.001), 1, content=None
        )

    # One pending article on axis=7, where an anchor sits. The 20 interested
    # rows on axis=0 dominate the centroid over-fetch (limit * 4 = 8), so the
    # post-filter centroid set is empty — the only way `forced` reaches the
    # result is via the anchor floor. This makes anchor-firing observable.
    forced = aid_hex(201)
    components.meta.insert_article(id=forced, canonical_url=f"https://t/{forced}", status="pending")
    components.meta.set_interpretation(
        forced,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=int(time.time()),
    )
    anchor_vec = axis_unit_vector(7, axis=7, dim=dim)
    components.vector.upsert(forced, anchor_vec, 1, content=None)

    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=dim,
        created_at=1,
    )

    result = list_pending_articles_impl(components, limit=2, prefilter_strategy="vector_topk")
    assert result["strategy_applied"] == "vector_topk_single_centroid"
    ids = [it["id"] for it in result["items"]]
    # `forced` is present ONLY because the anchor floor fired — the centroid
    # over-fetch of 8 is filled entirely by interested rows, which the
    # status post-filter drops. If anchor floor regressed (skipped, or used
    # the wrong threshold sign), this assertion would fail.
    assert ids == [forced]
    # Per-item triage metadata (REQ-810): the anchor-forced item must carry
    # its matched anchor text, and the field types must be the right shape.
    item = result["items"][0]
    assert item["matched_anchors"] == ["topic-7"]
    assert item["cluster_id"] is None  # forced items have no cluster_id
    assert item["centroid_distance"] is None
    assert item["nearest_interested_distance"] is not None  # interested non-empty
    assert item["is_exploration"] is False
    # REQ-1100-A/B: interpretation scalars surface on the anchor-forced row.
    # This is the only end-to-end coverage of `_collect_anchor_floor`'s
    # projection — without it, REQ-1100-B's "anchor-forced rows are NOT
    # exempt" guarantee is paper-only.
    assert item["quality"] == "concrete"
    assert item["shelf_life_days"] is None


def test_list_pending_articles_vector_topk_clusters_strategy(
    components: Components,
) -> None:
    """Above MULTIMODAL_HISTORY_THRESHOLD → strategy_applied='vector_topk_clusters'."""
    from loose_feeds.domain.prefilter import MULTIMODAL_HISTORY_THRESHOLD

    dim = FakeEmbedder.dim

    # Seed MULTIMODAL_HISTORY_THRESHOLD interested rows split across two
    # axes so the clusters path is meaningful.
    half = MULTIMODAL_HISTORY_THRESHOLD // 2
    for i in range(half):
        aid = aid_hex(i)
        components.meta.insert_article(
            id=aid, canonical_url=f"https://t/{aid}", status="interested"
        )
        components.vector.upsert(
            aid, axis_unit_vector(i, axis=0, dim=dim, perturb=0.02), 1, content=None
        )
    for i in range(MULTIMODAL_HISTORY_THRESHOLD - half):
        aid = aid_hex(1000 + i)
        components.meta.insert_article(
            id=aid, canonical_url=f"https://t/{aid}", status="interested"
        )
        components.vector.upsert(
            aid, axis_unit_vector(1000 + i, axis=7, dim=dim, perturb=0.02), 1, content=None
        )
    # One pending so the result has something to dispatch on.
    pending_id = aid_hex(9000)
    components.meta.insert_article(
        id=pending_id, canonical_url=f"https://t/{pending_id}", status="pending"
    )
    components.vector.upsert(pending_id, axis_unit_vector(9000, axis=0, dim=dim), 1, content=None)

    result = list_pending_articles_impl(components, limit=5, prefilter_strategy="vector_topk")
    assert result["strategy_applied"] == "vector_topk_clusters"
    # Every returned item carries the five metadata fields.
    for it in result["items"]:
        assert "cluster_id" in it
        assert "centroid_distance" in it
        assert "nearest_interested_distance" in it
        assert "matched_anchors" in it
        assert "is_exploration" in it


async def test_mark_recommended_transitions_state(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/m")
    await mcp.call_tool(
        "mark_recommended", {"id": aid, "summary": "s", "category": "A-urgent:safety"}
    )
    art = components.meta.get_article(aid)
    assert art is not None
    assert art.status == "recommended"


async def test_mark_recommended_rejects_invalid_id(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="invalid article id"):
        await mcp.call_tool(
            "mark_recommended", {"id": "not-hex", "summary": "s", "category": "A-urgent:safety"}
        )


async def test_mark_rejected_transitions_state(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/r")
    await mcp.call_tool("mark_rejected", {"id": aid, "reason": "learn-triage:off-domain"})
    art = components.meta.get_article(aid)
    assert art is not None
    assert art.status == "rejected"


async def test_get_article_content_returns_body(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/g", text="hello body")
    result = await mcp.call_tool("get_article_content", {"id": aid})
    payload = result.structured_content
    assert payload is not None
    assert payload["content"] == "hello body"


async def test_get_article_content_returns_none_when_body_missing(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """PAT-101: SQLite row present, LanceDB row absent — degraded but not error."""
    mcp, components = server_and_components
    aid = _seed_pending(
        components, "https://example.com/missing", text="ignored", body_in_vector=False
    )
    result = await mcp.call_tool("get_article_content", {"id": aid})
    payload = result.structured_content
    assert payload is not None
    assert payload["content"] is None
    assert payload["id"] == aid


async def test_search_articles_filters_by_status(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    _seed_pending(components, "https://example.com/s1", text="alpha bravo")
    components.meta.insert_article(
        id="c" * 32, canonical_url="https://example.com/s2", status="recommended"
    )
    [vec] = components.embedder.embed(["alpha bravo charlie"])
    components.vector.upsert("c" * 32, vec, int(time.time()), content="alpha bravo charlie")

    result = await mcp.call_tool(
        "search_articles", {"query": "alpha bravo", "status_filter": "recommended"}
    )
    # FastMCP wraps non-dict structured returns under {"result": [...]} per
    # its output-schema convention. Pin the exact shape so an upgrade that
    # changes the wrapping fails loudly instead of silently passing an
    # unwrap-or-fallback test.
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert isinstance(items, list)
    assert len(items) == 1
    assert items[0]["status"] == "recommended"


async def test_submit_url_creates_pending(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    result = await mcp.call_tool("submit_url", {"url": "https://example.com/submitted"})
    payload = result.structured_content
    assert payload is not None
    assert payload["created"] is True
    art = components.meta.get_article(payload["id"])
    assert art is not None
    assert art.status == "pending"


async def test_submit_url_rejected_without_revive_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1500: re-submitting a rejected URL via MCP MUST raise
    rather than silently no-op. The agent has to opt in explicitly
    with `revive_rejected=True` after seeing the error."""
    from loose_feeds.domain.state_machine import transition

    mcp, components = server_and_components
    first = await mcp.call_tool("submit_url", {"url": "https://example.com/r"})
    aid = first.structured_content["id"]  # type: ignore[index]
    transition(
        components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    with pytest.raises(ToolError, match="revive_rejected=True"):
        await mcp.call_tool("submit_url", {"url": "https://example.com/r"})


async def test_submit_url_revives_when_opted_in(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1501: with `revive_rejected=True`, the MCP tool transitions
    the row back to `pending` and returns `revived=True`."""
    from loose_feeds.domain.state_machine import transition

    mcp, components = server_and_components
    first = await mcp.call_tool("submit_url", {"url": "https://example.com/v"})
    aid = first.structured_content["id"]  # type: ignore[index]
    transition(
        components,
        aid,
        "rejected",
        "recommender",
        reject_reason="learn-triage:off-domain",
    )
    revived = await mcp.call_tool(
        "submit_url", {"url": "https://example.com/v", "revive_rejected": True}
    )
    payload = revived.structured_content
    assert payload is not None
    assert payload["revived"] is True
    assert payload["created"] is False
    art = components.meta.get_article(aid)
    assert art is not None and art.status == "pending"


async def test_tool_registry_replaces_stack_with_submit(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """`stack_url` must be gone from the public tool surface and `submit_url`
    in its place — guards against a partial rename leaving both registered."""
    mcp, _ = server_and_components
    tools = await mcp.list_tools()
    names = {t.name for t in tools}
    assert "submit_url" in names
    assert "stack_url" not in names


# --- Error-mapping coverage ------------------------------------------------
#
# Every MCP tool maps domain exceptions to ValueError so FastMCP returns a
# clean error to the client. Without these tests the mappings can drift (e.g.
# a refactor swapping `ArticleNotFoundError` for a different exception type)
# without any signal — the happy-path tests above would still pass.


async def test_get_article_content_unknown_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="not found"):
        await mcp.call_tool("get_article_content", {"id": "a" * 32})


async def test_mark_recommended_unknown_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="not found"):
        await mcp.call_tool(
            "mark_recommended",
            {"id": "a" * 32, "summary": "s", "category": "A-urgent:safety"},
        )


async def test_mark_recommended_illegal_transition_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """Already-rejected articles cannot be re-recommended (state machine)."""
    mcp, components = server_and_components
    aid = "b" * 32
    components.meta.insert_article(id=aid, canonical_url="https://example.com/b", status="rejected")
    with pytest.raises(ToolError, match="illegal transition"):
        await mcp.call_tool(
            "mark_recommended",
            {"id": aid, "summary": "s", "category": "A-urgent:safety"},
        )


async def test_mark_rejected_unknown_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="not found"):
        await mcp.call_tool("mark_rejected", {"id": "a" * 32, "reason": "learn-triage:off-domain"})


async def test_mark_rejected_invalid_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="invalid article id"):
        await mcp.call_tool("mark_rejected", {"id": "not-hex", "reason": "learn-triage:off-domain"})


async def test_mark_rejected_illegal_transition_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """The `(IllegalTransitionError, StaleStateError)` mapping must surface as
    a tool error. Parallel to `test_mark_recommended_illegal_transition_raises`
    — without this case the error-mapping branch in `mark_rejected_impl` is
    invisible to coverage and free to drift."""
    mcp, components = server_and_components
    aid = "e" * 32
    # An already-recommended row cannot be recommender-rejected; the only
    # valid recommender->rejected edge is from `pending`.
    components.meta.insert_article(
        id=aid, canonical_url="https://example.com/e", status="recommended"
    )
    with pytest.raises(ToolError, match="illegal transition"):
        await mcp.call_tool("mark_rejected", {"id": aid, "reason": "learn-triage:off-domain"})


async def test_mark_recommended_persists_category(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """TEST-1304: the renamed `category` parameter persists to
    `articles.recommend_category` (not to `reject_reason`)."""
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/cat")
    await mcp.call_tool(
        "mark_recommended",
        {"id": aid, "summary": "s", "category": "A-urgent:safety"},
    )
    art = components.meta.get_article(aid)
    assert art is not None
    assert art.recommend_category == "A-urgent:safety"
    assert art.reject_reason is None


async def test_mark_rejected_other_requires_note(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """TASK-1342 / REQ-1305: `reason='other'` without a note (or with a
    whitespace-only note) surfaces as a tool error from the domain validator.
    A non-empty note succeeds."""
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/other-1")
    with pytest.raises(ToolError, match="reject_note"):
        await mcp.call_tool("mark_rejected", {"id": aid, "reason": "other"})

    aid2 = _seed_pending(components, "https://example.com/other-2")
    with pytest.raises(ToolError, match="reject_note"):
        await mcp.call_tool(
            "mark_rejected",
            {"id": aid2, "reason": "other", "reason_note": "   "},
        )

    aid3 = _seed_pending(components, "https://example.com/other-3")
    await mcp.call_tool(
        "mark_rejected",
        {"id": aid3, "reason": "other", "reason_note": "saw a novel failure"},
    )
    art = components.meta.get_article(aid3)
    assert art is not None
    assert art.status == "rejected"
    assert art.reject_reason == "other"
    assert art.reject_note == "saw a novel failure"


async def test_mark_rejected_rejects_unknown_reason(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """TASK-1342: an unknown string value is rejected at the FastMCP schema
    layer (pydantic Literal validation), not inside the tool body."""
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/unk")
    # Match the `(ValidationError, ToolError)` convention already established
    # by `test_delete_anchor_tool_schema_rejects_non_int` — FastMCP versions
    # differ on whether schema errors surface raw or wrapped.
    with pytest.raises((ValidationError, ToolError)):
        await mcp.call_tool("mark_rejected", {"id": aid, "reason": "noise"})


async def test_mark_rejected_rejects_user_value(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1303: `user:not_interested` is a `UserRejectReason`, not a
    `RecommenderRejectReason` — accepting it over MCP would be actor
    misattribution at the type level. The disjoint-Literal split MUST cause
    the schema layer to reject it."""
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/u")
    with pytest.raises((ValidationError, ToolError)):
        await mcp.call_tool("mark_rejected", {"id": aid, "reason": "user:not_interested"})


async def test_get_user_history_emits_feedback_signals(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """TEST-1306 / REQ-1311: `_history_item` emits the three feedback-signal
    keys. Per REQ-1311 the other tool projections (`search_articles`,
    `get_article_content`, `_pending_listing_item`) are NOT widened — those
    are explicitly out of scope here."""
    mcp, components = server_and_components
    aid = "9" * 32
    components.meta.insert_article(
        id=aid, canonical_url="https://example.com/feedback", status="pending"
    )
    components.meta.transition_status(
        aid,
        "pending",
        "recommended",
        recommend_category="A-urgent:safety",
    )
    result = await mcp.call_tool("get_user_history", {"status": "recommended"})
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert len(items) == 1
    item = items[0]
    assert item["recommend_category"] == "A-urgent:safety"
    assert item["reject_reason"] is None
    assert item["reject_note"] is None


async def test_get_user_history_returns_only_matching_status(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """`get_user_history` was previously uncovered end-to-end."""
    mcp, components = server_and_components
    aid_p = _seed_pending(components, "https://example.com/h-p")
    components.meta.insert_article(
        id="d" * 32, canonical_url="https://example.com/h-r", status="recommended"
    )
    result = await mcp.call_tool("get_user_history", {"status": "pending"})
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert isinstance(items, list)
    assert [i["id"] for i in items] == [aid_p]


async def test_submit_url_propagates_submit_error(tmp_path: Path) -> None:
    """A failing fetch must surface as a tool error with `fetch failed`.

    Builds a self-contained `Components` with a refusing transport — does
    NOT mutate `server_and_components`, since the shared fixture owns its
    http_client and a cross-test swap is fragile.
    """

    def boom(_: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("nope")

    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient(transport=httpx.MockTransport(boom))
    components = Components(
        meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client
    )
    try:
        mcp = build_mcp_server(components)
        with pytest.raises(ToolError, match="fetch failed"):
            await mcp.call_tool("submit_url", {"url": "https://example.com/never"})
    finally:
        await http_client.aclose()
        meta.close()
        vector.close()


# --- anchor tools (REQ-1005 — REQ-1009) ---


def test_create_anchor_impl_empty_text_raises_value_error(components: Components) -> None:
    """REQ-1007: `AnchorTextEmptyError` maps to `ValueError`."""
    with pytest.raises(ValueError, match="empty"):
        create_anchor_impl(components, "   ")


def test_create_anchor_impl_duplicate_raises_value_error(components: Components) -> None:
    """REQ-1007: `AnchorExistsError` maps to `ValueError`."""
    create_anchor_impl(components, "topic-a")
    with pytest.raises(ValueError, match="already exists"):
        create_anchor_impl(components, "topic-a")


def test_create_anchor_impl_at_cap_raises_value_error(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-1007: `AnchorLimitExceededError` maps to `ValueError`."""
    from loose_feeds.domain import anchors as anchors_module

    monkeypatch.setattr(anchors_module, "MAX_ANCHORS", 1)
    create_anchor_impl(components, "first")
    with pytest.raises(ValueError, match="limit"):
        create_anchor_impl(components, "second")


def test_delete_anchor_impl_unknown_id_raises_value_error(components: Components) -> None:
    """REQ-1008: `AnchorNotFoundError` maps to `ValueError`."""
    with pytest.raises(ValueError, match="not found"):
        delete_anchor_impl(components, 999)


def test_list_anchors_impl_excludes_embedding(components: Components) -> None:
    """REQ-1006: the raw embedding bytes MUST NOT be in the response."""
    create_anchor_impl(components, "kubernetes")
    rows = list_anchors_impl(components)
    assert len(rows) == 1
    assert set(rows[0].keys()) == {"id", "text", "created_at"}
    assert rows[0]["text"] == "kubernetes"


async def test_anchor_tools_roundtrip_via_fastmcp_transport(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1005 + REQ-1008 schema layer: drive list → create → list → delete →
    list through the in-process FastMCP transport so the schema-layer `int`
    type on `anchor_id` is exercised end-to-end."""
    mcp, _ = server_and_components

    empty = await mcp.call_tool("list_anchors", {})
    assert empty.structured_content == {"result": []}

    created = await mcp.call_tool("create_anchor", {"text": "ml safety"})
    payload = created.structured_content
    assert payload is not None
    anchor_id = payload["id"]
    assert payload["text"] == "ml safety"
    assert "embedding" not in payload

    listed = await mcp.call_tool("list_anchors", {})
    assert listed.structured_content == {"result": [payload]}

    deleted = await mcp.call_tool("delete_anchor", {"anchor_id": anchor_id})
    assert deleted.structured_content == {"id": anchor_id}

    final = await mcp.call_tool("list_anchors", {})
    assert final.structured_content == {"result": []}


async def test_list_pending_articles_omits_summary(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1100: `list_pending_articles` must drop `summary` from the per-item
    projection across BOTH prefilter strategies, while keeping the five
    triage-metadata fields (REQ-810)."""
    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    mcp, components = server_and_components
    dim = FakeEmbedder.dim

    pending_id = aid_hex(50_000)
    components.meta.insert_article(
        id=pending_id,
        canonical_url=f"https://t/{pending_id}",
        status="pending",
        title="t",
        summary="paragraphs of summary text that must not be emitted",
        fetched_at=int(time.time()),
    )
    components.meta.set_interpretation(
        pending_id,
        interpretation_summary="s",
        quality="concrete",
        # Finite shelf life so the projection's `shelf_life_days` key is
        # exercised on a non-null value — the evergreen-vs-finite branch
        # called out in REQ-014 / REQ-1100-B. The unjudged (NULL) branch is
        # covered by the dedicated interpretation-mode test below; the
        # evergreen (judged, NULL) branch is covered by the anchor-forced
        # row in `test_list_pending_articles_vector_topk_centroid_path`.
        shelf_life_days=7,
        interpreted_at=int(time.time()),
    )
    components.vector.upsert(pending_id, axis_unit_vector(50_000, axis=0, dim=dim), 1, content=None)

    triage_keys = {
        "cluster_id",
        "centroid_distance",
        "nearest_interested_distance",
        "matched_anchors",
        "is_exploration",
    }

    none_result = list_pending_articles_impl(components, prefilter_strategy="none")
    assert none_result["items"]
    for item in none_result["items"]:
        assert "summary" not in item
        assert "interpretation_summary" not in item
        assert triage_keys <= item.keys()
        assert item["quality"] == "concrete"
        assert item["shelf_life_days"] == 7

    # Seed enough interested rows to push `vector_topk` past the fallback path
    # so the centroid branch actually runs.
    for i in range(HISTORY_THRESHOLD):
        aid = aid_hex(i)
        components.meta.insert_article(
            id=aid,
            canonical_url=f"https://t/{aid}",
            status="interested",
            title="t",
            summary="interested-summary should not leak via listing",
        )
        components.vector.upsert(
            aid, axis_unit_vector(i, axis=0, dim=dim, perturb=0.01 + i * 0.001), 1, content=None
        )

    vtopk_result = list_pending_articles_impl(components, limit=5, prefilter_strategy="vector_topk")
    # Pin the sub-strategy so a regression where `prefilter_vector_topk`
    # silently falls back to `_fallback_history` (which also has no `summary`
    # via a different code path) cannot pass this test.
    assert vtopk_result["strategy_applied"] == "vector_topk_single_centroid"
    assert vtopk_result["items"]
    for item in vtopk_result["items"]:
        assert "summary" not in item
        assert "interpretation_summary" not in item
        assert triage_keys <= item.keys()
        assert item["quality"] == "concrete"
        assert item["shelf_life_days"] == 7


async def test_list_pending_articles_interpretation_mode_emits_null_scalars(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1100-B (null branch): in `mode="interpretation"`, the unjudged
    listing path emits `quality is None` and `shelf_life_days is None`. By
    the `set_interpretation` atomic-write invariant, an unjudged row
    (`interpreted_at IS NULL`) has both interpretation scalars NULL."""
    _, components = server_and_components
    pending_id = aid_hex(60_000)
    components.meta.insert_article(
        id=pending_id,
        canonical_url=f"https://t/{pending_id}",
        status="pending",
        title="t",
        fetched_at=int(time.time()),
    )

    result = list_pending_articles_impl(components, mode="interpretation")
    assert result["items"]
    item = result["items"][0]
    assert item["id"] == pending_id
    assert item["quality"] is None
    assert item["shelf_life_days"] is None


async def test_get_user_history_still_emits_summary(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1101 regression guard: `get_user_history` keeps the rich
    `_history_item` shape including `summary`."""
    mcp, components = server_and_components
    components.meta.insert_article(
        id="a" * 32,
        canonical_url="https://example.com/i",
        status="interested",
        title="t",
        summary="kept on interested",
    )
    components.meta.insert_article(
        id="b" * 32,
        canonical_url="https://example.com/j",
        status="rejected",
        title="t",
        summary="kept on rejected",
    )
    for status in ("interested", "rejected"):
        result = await mcp.call_tool("get_user_history", {"status": status})
        assert result.structured_content is not None
        items = result.structured_content["result"]
        assert items
        for item in items:
            assert "summary" in item
            assert item["summary"] is not None


async def test_search_articles_still_emits_summary(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1101 regression guard: `search_articles` has its own dict shape
    but the contract is the same — `summary` is part of the response."""
    mcp, components = server_and_components
    aid = "c" * 32
    components.meta.insert_article(
        id=aid,
        canonical_url="https://example.com/s",
        status="recommended",
        title="t",
        summary="alpha bravo summary preserved",
    )
    [vec] = components.embedder.embed(["alpha bravo charlie"])
    components.vector.upsert(aid, vec, int(time.time()), content="alpha bravo charlie")

    result = await mcp.call_tool("search_articles", {"query": "alpha bravo"})
    assert result.structured_content is not None
    items = result.structured_content["result"]
    assert items
    for item in items:
        assert "summary" in item
        assert item["summary"] is not None


# ---------------------------------------------------------------------------
# cursor — REQ-1600 / REQ-1601 / REQ-1604 / REQ-1605 / REQ-1606 / REQ-1608
# ---------------------------------------------------------------------------


def _seed_pending_at(
    components: Components, n: int, created_at: int, *, interpret: bool = False
) -> str:
    """Pending seed pinned to `created_at`. `interpret` opt-in for the same
    reason as `_seed_pending` — see its docstring (review fix H2)."""
    aid = aid_hex(n)
    components.meta.insert_article(
        id=aid,
        canonical_url=f"https://t/{n}",
        status="pending",
        fetched_at=created_at,
    )
    components.meta.conn.execute(
        "UPDATE articles SET created_at = ? WHERE id = ?", (created_at, aid)
    )
    components.meta.conn.commit()
    if interpret:
        components.meta.set_interpretation(
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=created_at,
        )
    return aid


def _drain_pass(
    components: Components,
    *,
    limit: int,
    prefilter_strategy: str,
) -> tuple[list[set[str]], list[str]]:
    """Iterate `list_pending_articles_impl` to drain. Returns per-page id
    sets and the per-page emitted `cursor` values."""
    page_ids: list[set[str]] = []
    cursors: list[str] = []
    cursor = ""
    for _ in range(200):  # safety
        r = list_pending_articles_impl(
            components, limit=limit, prefilter_strategy=prefilter_strategy, cursor=cursor
        )
        page_ids.append({it["id"] for it in r["items"]})
        cursors.append(r["cursor"])
        if r["cursor"] == "":
            return page_ids, cursors
        cursor = r["cursor"]
    raise AssertionError("drain did not terminate within safety budget")


@pytest.mark.parametrize("prefilter_strategy", ["none", "vector_topk"])
def test_list_pending_articles_cursor_full_pass_no_duplicates(
    components: Components, prefilter_strategy: str
) -> None:
    """REQ-1600 / REQ-1608: cursor iteration drains the pool without
    duplicates and terminates with `cursor == ""`."""
    n = 130
    # Recommendation-mode default → must be judged to surface.
    seeded = {_seed_pending_at(components, i, created_at=10 + i, interpret=True) for i in range(n)}
    page_ids, cursors = _drain_pass(components, limit=50, prefilter_strategy=prefilter_strategy)
    union: set[str] = set()
    total = 0
    for batch in page_ids:
        assert batch & union == set()  # no duplicates across pages
        union |= batch
        total += len(batch)
    assert total == len(union)
    assert union == seeded
    assert cursors[-1] == ""
    # All earlier pages returned a non-empty cursor.
    for c in cursors[:-1]:
        assert c != ""


def test_list_pending_articles_cursor_handles_mid_pass_mutation(
    components: Components,
) -> None:
    """REQ-1605 bullets 1 and 2: mid-pass status transition and new ingest."""
    ids = [_seed_pending_at(components, i, created_at=10 + i, interpret=True) for i in range(8)]
    r1 = list_pending_articles_impl(components, limit=3, prefilter_strategy="none")
    page1 = {it["id"] for it in r1["items"]}
    pass_cursor = r1["cursor"]
    assert pass_cursor != ""

    # Transition one returned id to `interested` (out of pending).
    transitioned = next(iter(page1))
    components.meta.conn.execute(
        "UPDATE articles SET status='interested' WHERE id = ?", (transitioned,)
    )
    components.meta.conn.commit()

    # Ingest a new pending row.
    new_id = _seed_pending_at(components, 9999, created_at=10_000, interpret=True)

    # Track per-page batches so we can verify the transitioned id appears in
    # exactly one page (page 1) — the prior assertion `seen == set(ids) -
    # {x} | {new} | {x}` reduced to `set(ids) | {new}`, which trivially
    # holds because `transitioned ∈ page1`. Counting per-page surfacing is
    # the load-bearing check for REQ-1605 bullet 1.
    page_batches: list[set[str]] = [page1]
    cursor = pass_cursor
    while cursor != "":
        r = list_pending_articles_impl(
            components, limit=3, prefilter_strategy="none", cursor=cursor
        )
        batch = {it["id"] for it in r["items"]}
        page_batches.append(batch)
        cursor = r["cursor"]

    # Transitioned id appears exactly once (page 1 only) — never re-surfaces.
    transition_pages = [i for i, b in enumerate(page_batches) if transitioned in b]
    assert transition_pages == [0], (
        f"transitioned id surfaced on pages {transition_pages}; expected only [0]"
    )
    # New pending row was reachable in the same pass.
    union: set[str] = set()
    for b in page_batches:
        union |= b
    assert new_id in union
    # Every original id surfaced exactly once across the pass.
    counts: dict[str, int] = {}
    for b in page_batches:
        for x in b:
            counts[x] = counts.get(x, 0) + 1
    assert max(counts.values()) == 1, f"some id surfaced twice: {counts}"
    assert set(ids) <= union


def test_list_pending_articles_cursor_handles_phase_change(
    components: Components,
) -> None:
    """REQ-1605 bullet 3: phase flip mid-pass — cursor stays valid, no
    duplicate ids across the flip, and post-flip pending items still
    surface."""
    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    dim = FakeEmbedder.dim

    # Seed HISTORY_THRESHOLD - 1 interested rows (just below threshold).
    interested_ids: list[str] = []
    for i in range(HISTORY_THRESHOLD - 1):
        aid = aid_hex(i)
        components.meta.insert_article(
            id=aid, canonical_url=f"https://t/{aid}", status="interested"
        )
        components.vector.upsert(
            aid, axis_unit_vector(i, axis=0, dim=dim, perturb=0.01 + i * 0.001), 1, content=None
        )
        interested_ids.append(aid)

    # Seed pending rows with vectors.
    pending: list[str] = []
    for i in range(20):
        pid = _seed_pending_at(components, 500 + i, created_at=10 + i, interpret=True)
        components.vector.upsert(pid, axis_unit_vector(500 + i, axis=0, dim=dim), 1, content=None)
        pending.append(pid)

    r1 = list_pending_articles_impl(
        components, limit=5, prefilter_strategy="vector_topk", cursor=""
    )
    assert r1["strategy_applied"] == "vector_topk_fallback_history"
    cursor = r1["cursor"]
    assert cursor != ""
    seen = {it["id"] for it in r1["items"]}

    # Push one pending item to `interested` to cross HISTORY_THRESHOLD.
    promote = pending[-1]
    components.meta.conn.execute("UPDATE articles SET status='interested' WHERE id = ?", (promote,))
    components.meta.conn.commit()
    # Refresh centroid + add vector on the new interested axis (already
    # there from earlier upsert). Invalidate centroid cache.
    components.invalidate_centroid_cache()

    # Continue draining under the new mode.
    saw_post_flip_mode = False
    while cursor != "":
        r = list_pending_articles_impl(
            components, limit=5, prefilter_strategy="vector_topk", cursor=cursor
        )
        batch = {it["id"] for it in r["items"]}
        assert batch & seen == set()  # no duplicates across the flip
        seen |= batch
        if r["strategy_applied"] != "vector_topk_fallback_history":
            saw_post_flip_mode = True
        cursor = r["cursor"]

    assert saw_post_flip_mode, "post-flip mode never surfaced in strategy_applied"
    # Recall preservation: every pending row not promoted to interested
    # surfaced at some point in the pass.
    remaining_pending = set(pending) - {promote}
    assert remaining_pending <= seen


def test_list_pending_articles_cursor_unknown_raises_with_recovery_hint(
    components: Components,
) -> None:
    """REQ-1606: well-formed but unregistered cursor → server-restart hint."""
    _seed_pending_at(components, 1, created_at=10)
    with pytest.raises(ValueError, match="server restarted"):
        list_pending_articles_impl(components, cursor="deadbeef" * 4)


@pytest.mark.parametrize(
    "bad_cursor",
    [
        " ",
        "x" * 32,  # 32 chars, non-hex
        "a" * 16,  # hex but wrong length
        "A" * 32,  # uppercase
        "x" * 100,  # too long
        "abcdef01" * 4 + " ",  # trailing whitespace
    ],
)
def test_list_pending_articles_cursor_malformed_raises(
    components: Components, bad_cursor: str
) -> None:
    """REQ-1606: shape pre-check rejects anything that is not exactly
    32 lowercase hex chars."""
    with pytest.raises(ValueError, match="cursor: malformed"):
        list_pending_articles_impl(components, cursor=bad_cursor)


def test_list_pending_articles_two_concurrent_passes_are_independent(
    components: Components,
) -> None:
    """Two passes minted via separate `cursor=""` calls have disjoint
    seen-sets; an item returned in pass A may still be returned in pass B."""
    for i in range(4):
        _seed_pending_at(components, i, created_at=10 + i, interpret=True)
    a1 = list_pending_articles_impl(components, limit=2, prefilter_strategy="none", cursor="")
    b1 = list_pending_articles_impl(components, limit=2, prefilter_strategy="none", cursor="")
    a_ids = {it["id"] for it in a1["items"]}
    b_ids = {it["id"] for it in b1["items"]}
    # Both passes saw the same first-N rows.
    assert a_ids == b_ids
    # Cursors are distinct.
    assert a1["cursor"] != b1["cursor"]
    # Continue pass A; pass B's seen-set is untouched.
    a2 = list_pending_articles_impl(
        components, limit=2, prefilter_strategy="none", cursor=a1["cursor"]
    )
    a2_ids = {it["id"] for it in a2["items"]}
    assert a2_ids & a_ids == set()
    # Pass B can still re-return pass A's continuation rows because B's
    # seen-set is independent.
    b2 = list_pending_articles_impl(
        components, limit=2, prefilter_strategy="none", cursor=b1["cursor"]
    )
    b2_ids = {it["id"] for it in b2["items"]}
    assert b2_ids == a2_ids


def test_list_pending_articles_zero_item_response_still_advances_pass(
    components: Components,
) -> None:
    """REQ-1604: an empty-pool first call returns `cursor == ""` (drained)
    and the registered pass survives the no-op extend."""
    r = list_pending_articles_impl(components, prefilter_strategy="none", cursor="")
    assert r["items"] == []
    assert r["cursor"] == ""


def test_list_pending_articles_mid_pass_drain_emits_empty_cursor_only_on_zero(
    components: Components,
) -> None:
    """REQ-1608: the drain signal is `len(items) == 0`, NOT `len < limit`.

    Construction: pool of 7 rows, `limit=5`. Page 1 returns 5, page 2 returns
    2 (< limit but > 0 — must NOT emit `""`), page 3 returns 0 (drained,
    emits `""`).
    """
    for i in range(7):
        _seed_pending_at(components, i, created_at=10 + i, interpret=True)

    page_ids, cursors = _drain_pass(components, limit=5, prefilter_strategy="none")
    # Three pages: 5 + 2 + 0.
    assert [len(p) for p in page_ids] == [5, 2, 0]
    # Only the last page (the empty one) emits "".
    assert cursors[-1] == ""
    for c in cursors[:-1]:
        assert c != ""
    # The mid-pass page is the load-bearing case: < limit but > 0 must keep
    # the cursor alive (the diff vs. the prior `< limit` rule).
    assert 0 < len(page_ids[1]) < 5
    assert cursors[1] != ""


async def test_list_pending_articles_cursor_schema_is_flat_string(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1601: rendered FastMCP schema for `cursor` is a flat string with
    `""` default — no `anyOf`, no `null`. The flat-string check is
    asymmetric — `type` may be a list-of-types in some pydantic shapes
    (`["string", "null"]`), so we assert both absence of `anyOf` AND that
    `type` is the scalar string `"string"`, not a list containing it."""
    mcp, _ = server_and_components
    tool = await mcp.get_tool("list_pending_articles")
    schema = tool.parameters["properties"]["cursor"]
    assert "anyOf" not in schema
    assert schema["type"] == "string"
    assert not isinstance(schema["type"], list)
    assert "null" not in repr(schema), f"schema leaked null: {schema!r}"
    assert schema["default"] == ""


def test_list_pending_articles_cursor_rejects_mid_pass_since_change(
    components: Components,
) -> None:
    """`since` change mid-pass breaks the REQ-1608 drain proof — the
    `none`-branch proof depends on the pool being the same `list_by_status`
    window across calls. The registry pins `since` and refuses a continuation
    call with a different value."""
    _seed_pending_at(components, 1, created_at=10, interpret=True)
    r1 = list_pending_articles_impl(components, limit=1, prefilter_strategy="none", since=5)
    cursor = r1["cursor"]
    assert cursor != ""
    with pytest.raises(ValueError, match="since"):
        list_pending_articles_impl(
            components, limit=1, prefilter_strategy="none", since=100, cursor=cursor
        )


def test_list_pending_articles_cursor_rejects_mid_pass_strategy_change(
    components: Components,
) -> None:
    """`prefilter_strategy` change mid-pass mixes incomparable candidate
    pools — the seen-set built under `none` is meaningless against the
    `vector_topk` candidate set. Refuse rather than silently degrade."""
    _seed_pending_at(components, 1, created_at=10, interpret=True)
    r1 = list_pending_articles_impl(components, limit=1, prefilter_strategy="none")
    cursor = r1["cursor"]
    assert cursor != ""
    with pytest.raises(ValueError, match="prefilter_strategy"):
        list_pending_articles_impl(
            components, limit=1, prefilter_strategy="vector_topk", cursor=cursor
        )


def test_list_pending_articles_drops_pass_entry_on_drain(
    components: Components,
) -> None:
    """RISK-1600: when the impl emits `cursor=""` (drained), the pass entry
    is removed from the registry so empty-pool calls or end-of-pool calls
    do not leak entries across the process lifetime."""
    # Empty pool — first call drains immediately.
    r = list_pending_articles_impl(components, prefilter_strategy="none")
    assert r["cursor"] == ""
    assert components.pass_registry.active_pass_count() == 0

    # Non-empty pool, full drain leaves zero entries.
    for i in range(3):
        _seed_pending_at(components, i, created_at=10 + i)
    cursor = ""
    while True:
        r = list_pending_articles_impl(
            components, limit=2, prefilter_strategy="none", cursor=cursor
        )
        if r["cursor"] == "":
            break
        cursor = r["cursor"]
    assert components.pass_registry.active_pass_count() == 0


async def test_list_pending_articles_omit_and_empty_cursor_equivalent(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """Omitting `cursor` and passing `cursor=""` both start a fresh pass.
    The cursor values themselves will differ (each call mints a new
    `pass_id`), but the item lists must match."""
    mcp, components = server_and_components
    for i in range(3):
        _seed_pending_at(components, 500 + i, created_at=10 + i)
    omit = await mcp.call_tool("list_pending_articles", {})
    empty = await mcp.call_tool("list_pending_articles", {"cursor": ""})
    assert omit.structured_content is not None
    assert empty.structured_content is not None
    # `cursor` field differs (different pass_ids); items match.
    assert omit.structured_content["items"] == empty.structured_content["items"]
    assert (
        omit.structured_content["strategy_applied"] == empty.structured_content["strategy_applied"]
    )


async def test_delete_anchor_tool_schema_rejects_non_int(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1008: the `int` annotation lets FastMCP's schema layer reject
    non-integer ids before the impl body runs."""
    mcp, _ = server_and_components
    with pytest.raises((ValidationError, ToolError)):
        await mcp.call_tool("delete_anchor", {"anchor_id": "not-an-int"})

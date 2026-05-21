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
    MAX_EXCLUDE_IDS,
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
) -> str:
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
    return aid


async def test_list_pending_articles_returns_envelope(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    _seed_pending(components, "https://example.com/x")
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
        "recommender",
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
        assert triage_keys <= item.keys()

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
        assert triage_keys <= item.keys()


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
# exclude_ids — REQ-1200 / REQ-1203 / REQ-1204 / REQ-1205 / REQ-1208
# ---------------------------------------------------------------------------


def _seed_pending_at(components: Components, n: int, created_at: int) -> str:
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
    return aid


def test_list_pending_articles_excludes_ids_in_none_strategy(
    components: Components,
) -> None:
    ids = [_seed_pending_at(components, i, created_at=10 + i) for i in range(8)]
    r1 = list_pending_articles_impl(components, limit=3, prefilter_strategy="none")
    seen = {it["id"] for it in r1["items"]}
    assert len(seen) == 3
    r2 = list_pending_articles_impl(
        components,
        limit=3,
        prefilter_strategy="none",
        exclude_ids=list(seen),
    )
    returned2 = {it["id"] for it in r2["items"]}
    assert returned2 & seen == set()
    assert len(r2["items"]) == 3

    # Drain the pool to surface the REQ-1204 termination signal.
    accumulated = set(seen) | returned2
    r3 = list_pending_articles_impl(
        components,
        limit=3,
        prefilter_strategy="none",
        exclude_ids=list(accumulated),
    )
    accumulated |= {it["id"] for it in r3["items"]}
    r4 = list_pending_articles_impl(
        components,
        limit=3,
        prefilter_strategy="none",
        exclude_ids=list(accumulated),
    )
    # Pool of 8 drained over four calls — last call yields < limit (the
    # termination signal). The exact prior-call sizes are not pinned because
    # this loop is the documented termination contract, not a fixed-cadence
    # protocol.
    assert len(r4["items"]) < 3
    # No id appears twice across the whole iteration.
    assert len({it["id"] for it in r1["items"]}) + len({it["id"] for it in r2["items"]}) + len(
        {it["id"] for it in r3["items"]}
    ) + len({it["id"] for it in r4["items"]}) == len(ids)


def test_list_pending_articles_rejects_oversized_exclude_ids(
    components: Components,
) -> None:
    too_many = [aid_hex(i) for i in range(MAX_EXCLUDE_IDS + 1)]
    with pytest.raises(ValueError, match=f"MAX_EXCLUDE_IDS={MAX_EXCLUDE_IDS}"):
        list_pending_articles_impl(components, exclude_ids=too_many)


def test_list_pending_articles_rejects_malformed_exclude_ids(
    components: Components,
) -> None:
    with pytest.raises(ValueError, match="invalid article id"):
        list_pending_articles_impl(components, exclude_ids=["not-a-valid-id"])


def test_list_pending_articles_accepts_duplicate_exclude_ids_under_cap(
    components: Components,
) -> None:
    """REQ-1208: dedupe by set semantics — the cap is on raw length, not unique count."""
    target = _seed_pending_at(components, 1, created_at=10)
    _seed_pending_at(components, 2, created_at=20)
    duped = [target] * (MAX_EXCLUDE_IDS - 1)
    r_dup = list_pending_articles_impl(
        components,
        prefilter_strategy="none",
        exclude_ids=duped,
    )
    r_one = list_pending_articles_impl(
        components,
        prefilter_strategy="none",
        exclude_ids=[target],
    )
    ids_dup = {it["id"] for it in r_dup["items"]}
    ids_one = {it["id"] for it in r_one["items"]}
    assert target not in ids_dup
    assert ids_dup == ids_one


def test_list_pending_articles_termination_signal_with_pool_variation(
    components: Components,
) -> None:
    """REQ-1204 termination under mid-iteration pool mutation."""
    ids = [_seed_pending_at(components, i, created_at=10 + i) for i in range(30)]
    accumulated: set[str] = set()
    iterations = 0
    while True:
        iterations += 1
        assert iterations < 100  # safety
        r = list_pending_articles_impl(
            components,
            limit=10,
            prefilter_strategy="none",
            exclude_ids=list(accumulated),
        )
        batch = {it["id"] for it in r["items"]}
        # No duplicates across iterations.
        assert batch & accumulated == set()
        accumulated |= batch
        if len(r["items"]) < 10:
            if iterations == 1:
                # No termination signal yet — mutate pool and continue.
                mutated_id = ids[0]
                components.meta.conn.execute(
                    "UPDATE articles SET status='interested' WHERE id = ?",
                    (mutated_id,),
                )
                components.meta.conn.commit()
                accumulated.discard(mutated_id)
                _seed_pending_at(components, 9999, created_at=10_000)
                continue
            break
        # Between iterations 1 and 2, transition one excluded id to interested
        # (which should NOT cause it to re-appear because it is in accumulated
        # and its status is no longer pending) and ingest a new pending row.
        if iterations == 1:
            mutated_id = next(iter(accumulated))
            components.meta.conn.execute(
                "UPDATE articles SET status='interested' WHERE id = ?",
                (mutated_id,),
            )
            components.meta.conn.commit()
            new_id = _seed_pending_at(components, 9999, created_at=10_000)
            assert new_id not in accumulated
    # Final iteration's `len(items) < limit` is the only termination signal.
    # New pending row was reachable (it sits in accumulated by now).
    assert aid_hex(9999) in accumulated


async def test_list_pending_articles_exclude_ids_schema_is_flat_array(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1400: the wire schema for `exclude_ids` is a flat array — no
    `anyOf`, no `null`. Clients that do not walk `anyOf` (e.g. Claude
    Desktop, the Cowork harness) require this shape to recognise the
    parameter as an array."""
    mcp, _ = server_and_components
    tool = await mcp.get_tool("list_pending_articles")
    schema = tool.parameters["properties"]["exclude_ids"]
    assert "anyOf" not in schema
    assert schema["type"] == "array"
    assert schema["items"]["type"] == "string"


@pytest.mark.parametrize("prefilter_strategy", ["none", "vector_topk"])
async def test_list_pending_articles_omit_and_empty_exclude_ids_equivalent(
    server_and_components: tuple[FastMCP, Components],
    prefilter_strategy: str,
) -> None:
    """REQ-1404: omitting `exclude_ids` and passing `[]` produce the same
    structured payload across every dispatched `prefilter_strategy`. The
    `hybrid` strategy is intentionally not parametrised because the runtime
    guard rejects it before the equivalence point.

    `vector_topk` seeds `HISTORY_THRESHOLD` `interested` rows so the call
    reaches the centroid + anchor codepath (`vector_topk_single_centroid`)
    rather than silently falling back to `vector_topk_fallback_history` —
    the centroid path is where `exclude_ids` plumbing is most invasive
    (PAT-803) and the equivalence has to hold there too.
    """
    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    mcp, components = server_and_components
    dim = FakeEmbedder.dim
    if prefilter_strategy == "vector_topk":
        for i in range(HISTORY_THRESHOLD):
            aid = aid_hex(i)
            components.meta.insert_article(
                id=aid, canonical_url=f"https://t/{aid}", status="interested"
            )
            components.vector.upsert(
                aid,
                axis_unit_vector(i, axis=0, dim=dim, perturb=0.01 + i * 0.001),
                1,
                content=None,
            )
    for i in range(3):
        pid = _seed_pending_at(components, 500 + i, created_at=10 + i)
        if prefilter_strategy == "vector_topk":
            components.vector.upsert(
                pid, axis_unit_vector(500 + i, axis=0, dim=dim), 1, content=None
            )
    omit = await mcp.call_tool("list_pending_articles", {"prefilter_strategy": prefilter_strategy})
    empty = await mcp.call_tool(
        "list_pending_articles",
        {"prefilter_strategy": prefilter_strategy, "exclude_ids": []},
    )
    assert omit.structured_content == empty.structured_content
    if prefilter_strategy == "vector_topk":
        # Guard against the test silently regressing to the fallback path —
        # the original bug was that the equivalence was only verified at
        # `vector_topk_fallback_history`, leaving the centroid + anchor plumbing
        # untested.
        assert omit.structured_content is not None
        assert omit.structured_content["strategy_applied"] != "vector_topk_fallback_history"


def test_list_pending_articles_impl_empty_list_equivalent_to_none(
    components: Components,
) -> None:
    """REQ-1401: the impl collapses `exclude_ids=[]` and `exclude_ids=None`
    to the same code path. Locks the property so a future refactor that
    adds an `is None` branch must mirror the `[]` path."""
    for i in range(3):
        _seed_pending_at(components, i, created_at=10 + i)
    none_result = list_pending_articles_impl(components, exclude_ids=None)
    empty_result = list_pending_articles_impl(components, exclude_ids=[])
    assert none_result == empty_result


async def test_delete_anchor_tool_schema_rejects_non_int(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """REQ-1008: the `int` annotation lets FastMCP's schema layer reject
    non-integer ids before the impl body runs."""
    mcp, _ = server_and_components
    with pytest.raises((ValidationError, ToolError)):
        await mcp.call_tool("delete_anchor", {"anchor_id": "not-an-int"})

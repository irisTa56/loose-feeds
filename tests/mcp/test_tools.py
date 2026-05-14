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
from loose_feeds.mcp.server import build_mcp_server, list_pending_articles_impl
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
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
    assert payload["items"][0]["status"] == "pending"
    assert payload["current_recommended_count"] == 1


async def test_list_pending_articles_schema_rejects_unsupported_strategy(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    """Pydantic's `Literal["none"]` check rejects out-of-spec values at the
    schema layer before the tool body runs. This is the path real MCP clients
    will hit."""
    mcp, _ = server_and_components
    with pytest.raises(ValidationError, match="vector_topk"):
        await mcp.call_tool("list_pending_articles", {"prefilter_strategy": "vector_topk"})


def test_list_pending_articles_runtime_guard_rejects_unsupported_strategy(
    components: Components,
) -> None:
    """If a client somehow bypasses schema validation, the in-body guard
    must still reject it. Calling the impl directly skips Pydantic so we can
    actually exercise that branch."""
    with pytest.raises(ValueError, match="vector_topk"):
        list_pending_articles_impl(components, prefilter_strategy="vector_topk")  # type: ignore[arg-type]


async def test_mark_recommended_transitions_state(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/m")
    await mcp.call_tool("mark_recommended", {"id": aid, "summary": "s", "reason": "r"})
    art = components.meta.get_article(aid)
    assert art is not None
    assert art.status == "recommended"


async def test_mark_recommended_rejects_invalid_id(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="invalid article id"):
        await mcp.call_tool("mark_recommended", {"id": "not-hex", "summary": "s", "reason": "r"})


async def test_mark_rejected_transitions_state(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, components = server_and_components
    aid = _seed_pending(components, "https://example.com/r")
    await mcp.call_tool("mark_rejected", {"id": aid, "reason": "noise"})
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
            {"id": "a" * 32, "summary": "s", "reason": "r"},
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
            {"id": aid, "summary": "s", "reason": "r"},
        )


async def test_mark_rejected_unknown_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="not found"):
        await mcp.call_tool("mark_rejected", {"id": "a" * 32, "reason": "r"})


async def test_mark_rejected_invalid_id_raises(
    server_and_components: tuple[FastMCP, Components],
) -> None:
    mcp, _ = server_and_components
    with pytest.raises(ToolError, match="invalid article id"):
        await mcp.call_tool("mark_rejected", {"id": "not-hex", "reason": "r"})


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
        await mcp.call_tool("mark_rejected", {"id": aid, "reason": "noise"})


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

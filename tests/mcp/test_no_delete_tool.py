"""MCP non-exposure assertion for the pending-delete domain function (TASK-014, NFR-001).

Site management is HTTP-only by convention (CLAUDE.md "Site management is
HTTP-only"); `delete_pending_article` follows the same rule — operator
deletion is an interactive UI activity, not an LLM tool surface. This test
guards against a future MCP refactor accidentally re-exporting it.

A naive `tool.fn.__module__ != 'loose_feeds.domain.delete'` check is a
tautology in this codebase: every MCP tool is a closure defined inside
`build_mcp_server` in `mcp/server.py`, so every closure's `__module__` is
`loose_feeds.mcp.server` regardless of what the closure body calls. To
actually pin "the pending-delete domain function is unreachable from MCP"
we use two complementary checks:

1. The module source of `mcp/server.py` must not reference the
   `domain.delete` module or `delete_pending_article`. This catches direct
   imports and indirect closure references — the latter is what a `tool.fn`
   `__module__` walk would miss.
2. The registered tool name set is a frozen allowlist. Catches the case
   where someone adds a new tool name; the allowlist must be updated
   deliberately, surfacing the addition in the diff.
"""

import inspect
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest

import loose_feeds.mcp.server as mcp_server
from loose_feeds.domain.components import Components
from loose_feeds.mcp.server import build_mcp_server
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

_EXPECTED_TOOL_NAMES = frozenset(
    {
        "list_pending_articles",
        "get_article_content",
        "get_user_history",
        "mark_recommended",
        "mark_rejected",
        "search_articles",
        "submit_url",
        "list_anchors",
        "create_anchor",
        "delete_anchor",
        "set_interpretation",
    }
)


def test_mcp_server_source_does_not_reference_delete_module() -> None:
    """Pure-source check — no fixtures, no runtime deps. Walks the entire
    source of `loose_feeds.mcp.server` and asserts the forbidden names do
    not appear anywhere (imports, decorators, function bodies, closures)."""
    source = inspect.getsource(mcp_server)
    assert "loose_feeds.domain.delete" not in source
    assert "delete_pending_article" not in source
    assert "OrphanVectorError" not in source


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    try:
        yield Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client)
    finally:
        meta.close()
        vector.close()


async def test_mcp_tool_registry_matches_frozen_allowlist(components: Components) -> None:
    """If this assertion fires because a new tool was added: update the
    allowlist deliberately, and ensure the new tool does NOT delegate to
    `delete_pending_article` (the source-level test above catches that)."""
    mcp = build_mcp_server(components)
    try:
        tools = await mcp.list_tools()
        names = {t.name for t in tools}
        assert names == _EXPECTED_TOOL_NAMES, (
            f"MCP tool surface changed: added={names - _EXPECTED_TOOL_NAMES} "
            f"removed={_EXPECTED_TOOL_NAMES - names}"
        )
    finally:
        await components.http_client.aclose()

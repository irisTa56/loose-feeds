"""MCP boundary tests for `set_interpretation` and `list_pending_articles(mode=...)`.

Covers TASK-301..TASK-308, TASK-616..TASK-620, REQ-200..REQ-204, CON-001.
"""

from __future__ import annotations

import asyncio
import time
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.mcp.server import (
    build_mcp_server,
    list_pending_articles_impl,
    set_interpretation_impl,
)
from loose_feeds.store.migrations import LANCE_DIRNAME, SQLITE_FILENAME, run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


def _aid_hex(n: int) -> str:
    return f"{n:032x}"


@pytest.fixture
def components(tmp_path: Path) -> Iterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / SQLITE_FILENAME)
    vector = LanceVectorStore(tmp_path / LANCE_DIRNAME, dim=FakeEmbedder.dim)
    http_client = httpx.AsyncClient()
    c = Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http_client)
    try:
        yield c
    finally:
        asyncio.run(http_client.aclose())
        meta.close()
        vector.close()


@pytest.fixture
async def mcp_server(components: Components) -> AsyncIterator:
    yield build_mcp_server(components)


def _seed_pending(components: Components, aid: str, url: str) -> None:
    components.meta.insert_article(id=aid, canonical_url=url, status="pending", title="t")
    [vec] = components.embedder.embed([url])
    components.vector.upsert(aid, vec, int(time.time()), content="body")


def _seed_judged_pending(components: Components, aid: str, url: str) -> None:
    _seed_pending(components, aid, url)
    components.meta.set_interpretation(
        aid,
        interpretation_summary="s",
        quality="concrete",
        shelf_life_days=None,
        interpreted_at=int(time.time()),
    )


def test_set_interpretation_impl_happy_path(components: Components) -> None:
    aid = _aid_hex(1)
    _seed_pending(components, aid, "https://t/1")
    out = set_interpretation_impl(
        components,
        aid,
        interpretation_summary="hi",
        quality="concrete",
        shelf_life_days=None,  # evergreen
    )
    assert out["id"] == aid
    assert out["was_rejudgement"] is False
    article = components.meta.get_article(aid)
    assert article is not None
    assert article.shelf_life_days is None


def test_set_interpretation_impl_invalid_shelf_life_raises_value_error(
    components: Components,
) -> None:
    """Defense-in-depth: pydantic `Field(ge=0)` rejects negative values at
    the FastMCP schema layer, AND the domain layer (`set_interpretation`)
    independently rejects `< 0`. This test calls `_impl` directly
    (bypassing the schema layer) to pin the domain-side check — so a future
    boundary refactor that loosens the schema rule cannot silently smuggle
    a negative value through to the store."""
    aid = _aid_hex(1)
    _seed_pending(components, aid, "https://t/1")
    with pytest.raises(ValueError):
        set_interpretation_impl(
            components,
            aid,
            interpretation_summary="hi",
            quality="concrete",
            shelf_life_days=-2,
        )


def test_set_interpretation_impl_missing_article_raises(components: Components) -> None:
    with pytest.raises(ValueError, match="not found"):
        set_interpretation_impl(
            components,
            _aid_hex(99),
            interpretation_summary="hi",
            quality="concrete",
            shelf_life_days=None,
        )


def test_set_interpretation_impl_status_guard_raises(components: Components) -> None:
    aid = _aid_hex(1)
    components.meta.insert_article(id=aid, canonical_url="https://t/1", status="recommended")
    with pytest.raises(ValueError):
        set_interpretation_impl(
            components,
            aid,
            interpretation_summary="hi",
            quality="concrete",
            shelf_life_days=None,
        )


def test_list_pending_interpretation_mode_returns_only_unjudged(
    components: Components,
) -> None:
    """REQ-201: interpretation mode lists only unjudged pending."""
    _seed_pending(components, _aid_hex(1), "https://t/1")  # unjudged
    _seed_judged_pending(components, _aid_hex(2), "https://t/2")
    result = list_pending_articles_impl(components, mode="interpretation")
    ids = {it["id"] for it in result["items"]}
    assert ids == {_aid_hex(1)}


def test_list_pending_recommendation_mode_returns_only_judged(
    components: Components,
) -> None:
    """REQ-202: recommendation mode lists only judged pending (strategy=none)."""
    _seed_pending(components, _aid_hex(1), "https://t/1")  # unjudged
    _seed_judged_pending(components, _aid_hex(2), "https://t/2")
    result = list_pending_articles_impl(components, mode="recommendation")
    ids = {it["id"] for it in result["items"]}
    assert ids == {_aid_hex(2)}


def test_list_pending_mode_pinned_per_pass(components: Components) -> None:
    """REQ-203: mid-pass mode flip raises ValueError."""
    _seed_pending(components, _aid_hex(1), "https://t/1")
    first = list_pending_articles_impl(components, mode="interpretation")
    cursor = first["cursor"]
    assert cursor  # non-drained
    with pytest.raises(ValueError, match="mode"):
        list_pending_articles_impl(components, mode="recommendation", cursor=cursor)


async def test_mcp_set_interpretation_shelf_life_schema_shape(
    components: Components,
) -> None:
    """REQ-014 / CON-001: `shelf_life_days` is `int | None` with default
    `None` (evergreen). The scalar `T | None` `anyOf` shape is the repo's
    established idiom (CON-1401 in `fix-list-pending-exclude-ids-flat-schema-1.md`
    — only `list[T] | None` was flagged as the Cowork-incompatible symptom).

    Test invariants pinned here:

    - `shelf_life_days` MUST render as `anyOf(integer with minimum=0, null)`
      with `default: null` and exactly two variants (catches an accidental
      widening like `int | str | None`).
    - Every other parameter MUST be flat (no `anyOf`). The full property-key
      set is asserted explicitly so adding a new parameter forces the test
      author to classify it as null vs non-null — without this, a future
      `T | None` slip would silently bypass the flatness check.
    """
    mcp = build_mcp_server(components)
    tools = await mcp.list_tools()
    tool = next(t for t in tools if t.name == "set_interpretation")
    schema = tool.parameters
    props = schema["properties"]
    assert set(props.keys()) == {"id", "interpretation_summary", "quality", "shelf_life_days"}, (
        "set_interpretation property set changed — classify the new parameter and update this test"
    )
    for name in ("id", "interpretation_summary", "quality"):
        assert "anyOf" not in props[name], (
            f"non-nullable param {name!r} unexpectedly renders as anyOf"
        )
    shelf = props["shelf_life_days"]
    assert shelf.get("default") is None
    variants = shelf.get("anyOf")
    assert variants is not None, "shelf_life_days should render as anyOf(int, null)"
    assert len(variants) == 2, (
        f"shelf_life_days should have exactly 2 anyOf variants, got {variants}"
    )
    types = {variant.get("type") for variant in variants}
    assert types == {"integer", "null"}
    integer_variant = next(variant for variant in variants if variant.get("type") == "integer")
    assert integer_variant.get("minimum") == 0


async def test_mcp_list_pending_articles_mode_schema_flat(
    components: Components,
) -> None:
    """TASK-620: `mode` renders as a flat string enum."""
    mcp = build_mcp_server(components)
    tools = await mcp.list_tools()
    tool = next(t for t in tools if t.name == "list_pending_articles")
    schema = tool.parameters
    mode = schema["properties"]["mode"]
    assert "anyOf" not in mode


# --- TASK-604 MCP-boundary validation matrix -----------------------------
# Each domain-side validation error must reach the MCP boundary as
# `ValueError` so the FastMCP layer surfaces it as a tool error. The matrix
# pins every translation branch.


def test_set_interpretation_impl_blank_summary_raises_value_error(
    components: Components,
) -> None:
    aid = _aid_hex(1)
    _seed_pending(components, aid, "https://t/1")
    with pytest.raises(ValueError, match="non-blank"):
        set_interpretation_impl(
            components,
            aid,
            interpretation_summary="   ",
            quality="concrete",
            shelf_life_days=None,
        )


def test_set_interpretation_impl_over_length_summary_raises_value_error(
    components: Components,
) -> None:
    from loose_feeds.domain.quality import INTERPRETATION_SUMMARY_MAX_LEN

    aid = _aid_hex(1)
    _seed_pending(components, aid, "https://t/1")
    with pytest.raises(ValueError, match="exceeds"):
        set_interpretation_impl(
            components,
            aid,
            interpretation_summary="x" * (INTERPRETATION_SUMMARY_MAX_LEN + 1),
            quality="concrete",
            shelf_life_days=None,
        )


def test_set_interpretation_impl_invalid_quality_raises_value_error(
    components: Components,
) -> None:
    aid = _aid_hex(1)
    _seed_pending(components, aid, "https://t/1")
    with pytest.raises(ValueError, match="quality"):
        set_interpretation_impl(
            components,
            aid,
            interpretation_summary="hi",
            quality="bogus",  # type: ignore[arg-type]
            shelf_life_days=None,
        )


# --- TASK-617 per-layer judged_only coverage -----------------------------
# REQ-202 / RISK-006: an unjudged pending row must NOT surface through any
# of the four code paths inside `prefilter_vector_topk`. We seed each layer
# with one unjudged row plus enough judged rows to make the layer active,
# then assert the unjudged id is absent from the result.


def _seed_unjudged_with_vector(components: Components, aid: str, axis: int) -> None:
    """Pending + vector + NO `set_interpretation` call."""
    import numpy as np

    dim = 16  # FakeEmbedder.dim
    components.meta.insert_article(id=aid, canonical_url=f"https://t/{aid}", status="pending")
    vec = [0.0] * dim
    vec[axis] = 1.0
    components.vector.upsert(aid, vec, 1, content=None)
    _ = np  # quiet unused import warning if any


def _seed_judged_with_vector(
    components: Components, aid: str, status: str, axis: int, perturb: float = 0.0
) -> None:
    dim = 16
    components.meta.insert_article(id=aid, canonical_url=f"https://t/{aid}", status=status)
    vec = [perturb] * dim
    vec[axis] = 1.0 - perturb
    components.vector.upsert(aid, vec, 1, content=None)
    if status == "pending":
        components.meta.set_interpretation(
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=1,
        )


def test_judged_only_filters_unjudged_from_fallback_history_layer(
    components: Components,
) -> None:
    """Layer (d) — cold-start fallback_history path. Below HISTORY_THRESHOLD
    interested rows, the impl falls back to a direct `list_pending_*` call.
    Without judged_only plumbing on layer (d), an unjudged row surfaces."""
    # No interested rows → fallback_history.
    _seed_unjudged_with_vector(components, _aid_hex(1), axis=0)
    _seed_judged_with_vector(components, _aid_hex(2), "pending", axis=1)
    result = list_pending_articles_impl(components, prefilter_strategy="vector_topk", limit=10)
    assert result["strategy_applied"] == "vector_topk_fallback_history"
    ids = {it["id"] for it in result["items"]}
    assert _aid_hex(1) not in ids, "unjudged row leaked through fallback_history layer"
    assert _aid_hex(2) in ids


def test_judged_only_filters_unjudged_from_centroid_layer(
    components: Components,
) -> None:
    """Layer (a) — `_take_allocated` centroid path. Seed enough interested
    rows to cross HISTORY_THRESHOLD, then check that an unjudged pending
    row near the centroid does NOT surface."""
    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    # Seed interested rows on axis=0 to define the centroid.
    for i in range(HISTORY_THRESHOLD):
        _seed_judged_with_vector(
            components, _aid_hex(100 + i), "interested", axis=0, perturb=0.01 + i * 0.001
        )
    # Unjudged pending row also on axis=0 (closest to centroid).
    _seed_unjudged_with_vector(components, _aid_hex(1), axis=0)
    # Judged pending row on axis=0 as the surface-able alternative.
    _seed_judged_with_vector(components, _aid_hex(2), "pending", axis=0, perturb=0.05)

    result = list_pending_articles_impl(components, prefilter_strategy="vector_topk", limit=5)
    ids = {it["id"] for it in result["items"]}
    assert _aid_hex(1) not in ids, "unjudged row leaked through centroid layer"


def test_judged_only_filters_unjudged_from_anchor_layer(
    components: Components,
) -> None:
    """Layer (b) — `_collect_anchor_floor`. An anchor that matches an
    unjudged pending row must NOT force-insert it. Anchor floor is the
    `recall safety net` — if judged_only is missing here, an unjudged row
    bypasses the entire recommendation pipeline."""
    import numpy as np

    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    dim = 16
    # Cross HISTORY_THRESHOLD with interested rows so we exit the cold-start
    # path and exercise the single/clusters branch's anchor floor.
    for i in range(HISTORY_THRESHOLD):
        _seed_judged_with_vector(
            components, _aid_hex(100 + i), "interested", axis=0, perturb=0.01 + i * 0.001
        )
    # Unjudged pending row sitting on axis=7 where the anchor lives.
    aid_unjudged = _aid_hex(1)
    components.meta.insert_article(id=aid_unjudged, canonical_url="https://t/u", status="pending")
    anchor_vec = [0.0] * dim
    anchor_vec[7] = 1.0
    components.vector.upsert(aid_unjudged, anchor_vec, 1, content=None)
    components.meta.add_anchor(
        text="topic-7",
        embedding=np.asarray(anchor_vec, dtype=np.float32).tobytes(),
        embedding_dim=dim,
        created_at=1,
    )

    result = list_pending_articles_impl(components, prefilter_strategy="vector_topk", limit=5)
    ids = {it["id"] for it in result["items"]}
    assert aid_unjudged not in ids, "unjudged row leaked through anchor layer"


def test_judged_only_filters_unjudged_from_exploration_layer(
    components: Components,
) -> None:
    """Layer (c) — `_sample_exploration`. The exploration pool is the entire
    pending set minus already-taken ids. If judged_only is missing here, an
    unjudged row can surface via the `is_exploration=True` slot."""
    from loose_feeds.domain.prefilter import HISTORY_THRESHOLD

    for i in range(HISTORY_THRESHOLD):
        _seed_judged_with_vector(
            components, _aid_hex(100 + i), "interested", axis=0, perturb=0.01 + i * 0.001
        )
    # Many unjudged pending rows so the exploration sampler has many
    # candidates to choose from — without judged_only, at least one would
    # surface with `is_exploration=True`.
    for i in range(20):
        _seed_unjudged_with_vector(components, _aid_hex(500 + i), axis=i % 16)
    # One judged pending row so the listing isn't empty.
    _seed_judged_with_vector(components, _aid_hex(2), "pending", axis=3)

    # Run multiple times — the exploration sampler uses a random RNG, so
    # one run may miss the unjudged rows by luck.
    for _ in range(10):
        result = list_pending_articles_impl(components, prefilter_strategy="vector_topk", limit=20)
        for it in result["items"]:
            unjudged_ids = {_aid_hex(500 + i) for i in range(20)}
            assert it["id"] not in unjudged_ids, (
                f"unjudged id {it['id']} surfaced — judged_only missing on some layer"
            )


# --- TASK-619 interpretation-mode mid-pass self-mutation -----------------


def test_interpretation_mode_mid_pass_self_mutation_no_duplicates(
    components: Components,
) -> None:
    """REQ-204: while paginating in `mode='interpretation'`, calling
    `set_interpretation` on returned ids removes them from the unjudged
    pool. The cursor's seen-set is identity-keyed, so they MUST NOT
    re-surface (and the previously-returned ids stay drained)."""
    # Seed 6 unjudged rows.
    for i in range(6):
        _seed_pending(components, _aid_hex(i), f"https://t/{i}")

    r1 = list_pending_articles_impl(components, mode="interpretation", limit=3)
    page1_ids = {it["id"] for it in r1["items"]}
    assert len(page1_ids) == 3
    cursor = r1["cursor"]
    assert cursor

    # Judge the returned ids — they now leave the unjudged pool.
    for aid in page1_ids:
        components.meta.set_interpretation(
            aid,
            interpretation_summary="s",
            quality="concrete",
            shelf_life_days=None,
            interpreted_at=1,
        )

    # Continue the pass.
    seen = set(page1_ids)
    while cursor:
        r = list_pending_articles_impl(components, mode="interpretation", limit=3, cursor=cursor)
        batch = {it["id"] for it in r["items"]}
        # Seen-set membership prevents the already-judged ids from
        # re-surfacing (they would NOT match the unjudged predicate now
        # anyway, but the seen-set is the load-bearing mechanism).
        assert batch & seen == set(), f"duplicate ids: {batch & seen}"
        seen |= batch
        cursor = r["cursor"]

    # Every originally-unjudged row appeared exactly once.
    assert seen == {_aid_hex(i) for i in range(6)}

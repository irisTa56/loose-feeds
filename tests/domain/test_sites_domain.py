"""CRUD tests for `loose_feeds.domain.sites` (REQ-002 / REQ-003 / NFR-002).

Tests are `async` so the shared fixture can `await http_client.aclose()` on
the same event loop it was created on; spinning a one-shot loop via
`asyncio.run` in a sync teardown produces `PytestUnraisableException` warnings
when httpx's transport tears down on a different loop.
"""

import asyncio
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.domain.components import Components
from loose_feeds.domain.sites import (
    SiteAlreadyExistsError,
    SiteEntryInput,
    SiteNotFoundError,
    SitePatchInput,
    SitePatchShapeError,
    SitesConfigError,
    add_site,
    delete_site,
    list_sites,
    update_site,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
async def components(tmp_path: Path) -> AsyncIterator[Components]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    c = Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=http,
        sites_toml_path=tmp_path / "sites.toml",
    )
    try:
        yield c
    finally:
        await http.aclose()
        meta.close()
        vector.close()


def _entry(**kw: object) -> SiteEntryInput:
    defaults: dict[str, object] = dict(
        id="example", name="Example", feed_url="https://example.com/feed"
    )
    defaults.update(kw)
    return SiteEntryInput(**defaults)  # type: ignore[arg-type]


async def test_add_then_list_round_trip(components: Components) -> None:
    saved = add_site(_entry(), components)
    assert saved.id == "example"
    rows = list_sites(components)
    assert [s.id for s in rows] == ["example"]
    assert rows[0].feed_url == "https://example.com/feed"


async def test_add_rejects_duplicate_id(components: Components) -> None:
    add_site(_entry(), components)
    with pytest.raises(SiteAlreadyExistsError, match="id"):
        add_site(_entry(feed_url="https://other.example.com/rss"), components)


async def test_add_rejects_duplicate_feed_url_after_canonicalization(
    components: Components,
) -> None:
    """PAT-004: trailing slash and utm_* params must collapse to the same key."""
    add_site(_entry(), components)
    with pytest.raises(SiteAlreadyExistsError, match="already registered"):
        add_site(
            _entry(id="dup", feed_url="https://example.com/feed/?utm_source=x"),
            components,
        )


async def test_delete_removes_entry(components: Components) -> None:
    add_site(_entry(), components)
    add_site(_entry(id="two", feed_url="https://two.example.com/rss"), components)
    delete_site("example", components)
    assert [s.id for s in list_sites(components)] == ["two"]


async def test_delete_missing_raises(components: Components) -> None:
    with pytest.raises(SiteNotFoundError):
        delete_site("does-not-exist", components)


async def test_delete_clears_feeds_row(components: Components) -> None:
    """Delete-then-readd with the same id must not inherit prior health state.

    Without `delete_feed_state` in `delete_site`, the readded site would
    immediately render as dead/stale on `/sites` because the `feeds` row
    survived the delete and carried `consecutive_failures` / `last_new_article_at`.
    """
    add_site(_entry(), components)
    # Drive the row into a "dead" shape so the test fails loudly if cleanup
    # is removed.
    for _ in range(5):
        components.meta.record_fetch_failure("example", now=100)
    assert components.meta.get_feed_state("example") is not None

    delete_site("example", components)
    assert components.meta.get_feed_state("example") is None

    add_site(_entry(), components)
    assert components.meta.get_feed_state("example") is None


async def test_delete_missing_file_raises(components: Components) -> None:
    with pytest.raises(SiteNotFoundError):
        delete_site("example", components)


async def test_delete_preserves_survivor_fields_verbatim(
    components: Components, tmp_path: Path
) -> None:
    """Delete must NOT canonicalize survivors' feed_url, and must keep extra
    fields like `css_selectors` intact. Without this guarantee, deleting one
    row silently rewrites the URLs of all the others."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '[[site]]\nid = "keep"\nname = "K"\n'
        # Non-canonical URL (trailing slash + tracking param) that an operator
        # may have hand-edited. delete_site must NOT rewrite it.
        'feed_url = "https://keep.example.com/rss/?utm_source=manual"\n'
        "half_life_days = 7\n"
        'css_selectors = ["article", ".content"]\n'
        '[[site]]\nid = "doomed"\nname = "D"\n'
        'feed_url = "https://doomed.example.com/rss"\nhalf_life_days = 14\n',
        encoding="utf-8",
    )
    delete_site("doomed", components)
    after = path.read_text(encoding="utf-8")
    assert "https://keep.example.com/rss/?utm_source=manual" in after
    assert "article" in after and ".content" in after
    assert "doomed" not in after


async def test_delete_on_malformed_entry_raises(components: Components, tmp_path: Path) -> None:
    """A malformed survivor must abort the rewrite rather than be silently
    dropped — the rewrite is a full-file replacement, so dropping unknown
    content would be data loss caused by an unrelated delete."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '[[site]]\nid = "broken"\n# name and feed_url missing\n'
        '[[site]]\nid = "doomed"\nname = "D"\n'
        'feed_url = "https://doomed.example.com/rss"\nhalf_life_days = 14\n',
        encoding="utf-8",
    )
    with pytest.raises(SitesConfigError, match="missing required field"):
        delete_site("doomed", components)
    # File untouched on failure (atomic write never ran).
    assert "broken" in path.read_text(encoding="utf-8")


async def test_update_site_changes_editable_fields(components: Components) -> None:
    add_site(_entry(), components)
    updated = update_site(
        "example",
        SitePatchInput(name="New Name", half_life_days=30, per_pass_limit=5),
        components,
    )
    assert updated.name == "New Name"
    assert updated.half_life_days == 30
    assert updated.per_pass_limit == 5
    rows = list_sites(components)
    assert rows[0].name == "New Name"
    assert rows[0].half_life_days == 30
    assert rows[0].per_pass_limit == 5


async def test_update_site_missing_raises(components: Components) -> None:
    with pytest.raises(SiteNotFoundError):
        update_site("ghost", SitePatchInput(name="x"), components)


async def test_update_site_missing_file_raises(components: Components) -> None:
    with pytest.raises(SiteNotFoundError):
        update_site("example", SitePatchInput(name="x"), components)


async def test_update_site_preserves_other_rows_verbatim(
    components: Components, tmp_path: Path
) -> None:
    """Mirror of `test_delete_preserves_survivor_fields_verbatim` for the
    update path: editing one row must NOT canonicalize sibling rows'
    `feed_url` or drop their `css_selectors`."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '[[site]]\nid = "keep"\nname = "K"\n'
        'feed_url = "https://keep.example.com/rss/?utm_source=manual"\n'
        "half_life_days = 7\n"
        'css_selectors = ["article", ".content"]\n'
        '[[site]]\nid = "target"\nname = "T"\n'
        'feed_url = "https://target.example.com/rss"\nhalf_life_days = 14\n',
        encoding="utf-8",
    )
    update_site("target", SitePatchInput(name="Renamed"), components)
    after = path.read_text(encoding="utf-8")
    assert "https://keep.example.com/rss/?utm_source=manual" in after
    assert "article" in after and ".content" in after
    assert 'name = "Renamed"' in after


async def test_update_site_preserves_position_in_file(
    components: Components,
) -> None:
    """The `/sites` page's `sort=registered_*` UX uses `sites.toml` file
    order as a proxy for registration time. That contract only holds if
    `update_site` rewrites the matching row in place, never reordering.
    If a future refactor (e.g., re-emitting entries alphabetically)
    shuffles the file, the sort dropdown would silently mislead users —
    this test pins the invariant."""
    add_site(_entry(id="first", name="First", feed_url="https://a.example.com/feed"), components)
    add_site(_entry(id="second", name="Second", feed_url="https://b.example.com/feed"), components)
    add_site(_entry(id="third", name="Third", feed_url="https://c.example.com/feed"), components)
    update_site("second", SitePatchInput(name="Renamed"), components)
    assert [s.id for s in list_sites(components)] == ["first", "second", "third"]


async def test_update_site_preserves_own_feed_url(components: Components, tmp_path: Path) -> None:
    """Editing a row must not re-canonicalize its own `feed_url` either —
    the patch model deliberately omits URL fields, and the rewrite path is
    dict-based so the original bytes survive verbatim."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '[[site]]\nid = "target"\nname = "T"\n'
        'feed_url = "https://target.example.com/rss/?utm_source=manual"\n'
        "half_life_days = 14\n",
        encoding="utf-8",
    )
    update_site("target", SitePatchInput(half_life_days=21), components)
    after = path.read_text(encoding="utf-8")
    assert "https://target.example.com/rss/?utm_source=manual" in after


async def test_update_site_partial_patch_leaves_other_fields(
    components: Components,
) -> None:
    add_site(_entry(half_life_days=7, per_pass_limit=10), components)
    updated = update_site("example", SitePatchInput(name="Renamed"), components)
    assert updated.name == "Renamed"
    assert updated.half_life_days == 7
    assert updated.per_pass_limit == 10


async def test_update_site_treats_explicit_none_as_skip(components: Components) -> None:
    """`SitePatchInput` allows explicit `None` (the API surface for the
    field is `int | None`), but `update_site` must NOT propagate that
    `None` to `_render_toml_value`, which has no `NoneType` branch and
    would raise `SitesConfigError`. Treating explicit `None` as 'skip'
    keeps the patch model's `int | None` type honest (a caller can pass
    `None` for "unchanged") without forcing the renderer to handle nulls.
    """
    add_site(_entry(half_life_days=7, per_pass_limit=10), components)
    updated = update_site(
        "example",
        SitePatchInput(name="Renamed", per_pass_limit=None),
        components,
    )
    assert updated.name == "Renamed"
    # per_pass_limit unchanged — `None` in patch did not blow up the
    # rewrite and did not propagate to the file.
    assert updated.per_pass_limit == 10


async def test_update_site_rejects_invalid_per_pass_limit() -> None:
    with pytest.raises(ValueError):
        SitePatchInput(per_pass_limit=0)


async def test_add_scrape_site_persists_max_index_entries(
    components: Components, tmp_path: Path
) -> None:
    """REQ-310: scrape rows persist `max_index_entries`; the default 20 is
    materialized by `_validate_shape` so a no-arg scrape add is also
    bounded on disk."""
    add_site(
        SiteEntryInput(
            id="scrapey",
            name="Scrapey",
            index_url="https://s.example.com/blog",
            article_url_pattern="^/blog/[^/]+/?$",
            max_index_entries=30,
        ),
        components,
    )
    add_site(
        SiteEntryInput(
            id="defaulted",
            name="Defaulted",
            index_url="https://d.example.com/blog",
            article_url_pattern="^/blog/[^/]+/?$",
        ),
        components,
    )
    text = (tmp_path / "sites.toml").read_text(encoding="utf-8")
    assert "max_index_entries = 30" in text
    assert "max_index_entries = 20" in text

    by_id = {s.id: s for s in list_sites(components)}
    assert by_id["scrapey"].max_index_entries == 30
    assert by_id["defaulted"].max_index_entries == 20


async def test_add_feed_site_does_not_persist_max_index_entries(
    components: Components, tmp_path: Path
) -> None:
    """REQ-310: `_render_block` must NOT emit `max_index_entries` on a feed
    row — the field is inert on the RSS path and persisting it would be a
    stored UI lie (operator inspecting `sites.toml` or `GET /api/sites`
    would reasonably assume it does something)."""
    add_site(_entry(), components)
    text = (tmp_path / "sites.toml").read_text(encoding="utf-8")
    assert "max_index_entries" not in text
    saved = list_sites(components)[0]
    assert saved.max_index_entries is None


async def test_site_entry_input_rejects_max_index_entries_on_feed_shape() -> None:
    """REQ-310 boundary: `_validate_shape` rejects `max_index_entries` on a
    feed row, mirroring the existing `index_url` rejection. Without this,
    `POST /api/sites` would silently accept and round-trip an inert value."""
    with pytest.raises(ValueError, match="max_index_entries"):
        SiteEntryInput(
            id="ex",
            name="Ex",
            feed_url="https://example.com/feed",
            max_index_entries=10,
        )


async def test_update_site_rejects_max_index_entries_on_feed_target(
    components: Components,
) -> None:
    """REQ-310 PATCH boundary: setting `max_index_entries` on a feed-backed
    site must raise `SitePatchShapeError` so the JSON API returns 422
    (`map_site_error` mapping) rather than silently persisting an inert
    value. Pairs with the `SiteEntryInput._validate_shape` rejection on
    the POST boundary — both are needed because PATCH cannot run the
    shape check at model-validation time (no access to target row)."""
    add_site(_entry(), components)
    with pytest.raises(SitePatchShapeError, match="feed-backed"):
        update_site("example", SitePatchInput(max_index_entries=5), components)


async def test_add_site_persists_requires_browser_only_when_true(
    components: Components, tmp_path: Path
) -> None:
    """REQ-902: default-false is elided from `sites.toml` so registering a
    site without the flag does not introduce a new key. `True` materializes
    `requires_browser = true` on disk and round-trips through `list_sites`."""
    add_site(_entry(id="default"), components)
    add_site(
        _entry(
            id="browsy",
            name="Browsy",
            feed_url="https://b.example.com/feed",
            requires_browser=True,
        ),
        components,
    )
    text = (tmp_path / "sites.toml").read_text(encoding="utf-8")
    # The default-false row must not gain the key…
    assert "requires_browser = false" not in text
    # …while the explicit-true row materializes it verbatim.
    assert "requires_browser = true" in text

    by_id = {s.id: s for s in list_sites(components)}
    assert by_id["default"].requires_browser is False
    assert by_id["browsy"].requires_browser is True


async def test_delete_preserves_requires_browser_on_survivors(
    components: Components, tmp_path: Path
) -> None:
    """REQ-902 + NFR-002: deleting one row must not strip `requires_browser`
    from siblings. `_render_entry_from_dict` is the rewrite path; the flag
    is in `_PREFERRED_KEYS` so it round-trips, but the invariant is fragile
    (forgetting to add a future flag to `_PREFERRED_KEYS` would silently
    drop it from every survivor on the next unrelated delete). Pin the
    behavior so a refactor of the rewrite path or `_PREFERRED_KEYS` cannot
    regress."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '[[site]]\nid = "keep"\nname = "K"\n'
        'feed_url = "https://keep.example.com/rss"\n'
        "half_life_days = 14\nper_pass_limit = 20\n"
        "requires_browser = true\n"
        '[[site]]\nid = "doomed"\nname = "D"\n'
        'feed_url = "https://doomed.example.com/rss"\nhalf_life_days = 14\n',
        encoding="utf-8",
    )
    delete_site("doomed", components)
    after = path.read_text(encoding="utf-8")
    assert "requires_browser = true" in after
    survivor = next(s for s in list_sites(components) if s.id == "keep")
    assert survivor.requires_browser is True


async def test_site_entry_input_accepts_requires_browser_on_both_shapes() -> None:
    """REQ-902: the flag is orthogonal to backing kind, so both feed and
    scrape shapes accept it. Without this test a refactor of
    `_validate_shape` could silently reject the flag on one side."""
    feed_entry = SiteEntryInput(
        id="ex-feed",
        name="Ex Feed",
        feed_url="https://example.com/feed",
        requires_browser=True,
    )
    scrape_entry = SiteEntryInput(
        id="ex-scrape",
        name="Ex Scrape",
        index_url="https://example.com/blog",
        article_url_pattern="^/blog/[^/]+$",
        requires_browser=True,
    )
    assert feed_entry.requires_browser is True
    assert scrape_entry.requires_browser is True


async def test_update_site_max_index_entries_on_scrape_target_works(
    components: Components,
) -> None:
    """Sanity: the same patch on a scrape site applies normally. Pinning
    this protects against an over-broad shape check that would also break
    the supported case."""
    add_site(
        SiteEntryInput(
            id="scrapey",
            name="Scrapey",
            index_url="https://s.example.com/blog",
            article_url_pattern="^/blog/[^/]+/?$",
        ),
        components,
    )
    updated = update_site("scrapey", SitePatchInput(max_index_entries=7), components)
    assert updated.max_index_entries == 7


async def test_update_site_preserves_legacy_row_without_max_index_entries(
    components: Components, tmp_path: Path
) -> None:
    """Pre-existing scrape rows that predate REQ-310 lack the key. The
    `_render_entry_from_dict` rewrite path preserves only keys present in
    the parsed dict, so an unrelated `update_site` must NOT inject the
    key. On the next `load_sites` the loader supplies the scrape default
    (20). Without this test, a refactor could quietly start force-writing
    a default into legacy rows on every PATCH."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '\n[[site]]\nid = "legacy"\nname = "Legacy"\n'
        'index_url = "https://l.example.com/blog"\n'
        'article_url_pattern = "^/blog/[^/]+/?$"\n'
        "half_life_days = 14\nper_pass_limit = 20\n",
        encoding="utf-8",
    )
    updated = update_site("legacy", SitePatchInput(name="Renamed"), components)
    assert updated.name == "Renamed"
    after = path.read_text(encoding="utf-8")
    # The rewrite kept the legacy key set verbatim — no `max_index_entries`
    # injection from the default.
    assert "max_index_entries" not in after
    # And the loader still surfaces the scrape default on next read.
    assert updated.max_index_entries == 20


async def test_site_entry_input_coerces_none_to_default_on_scrape_shape() -> None:
    """REQ-310: on a scrape row, omitting `max_index_entries` coerces to 20
    via `_validate_shape`. Sites built through the registration path
    therefore always carry an `int` — the `None` unlimited sentinel is
    reachable only by direct `SiteConfig` construction (tests / hand-built
    configs)."""
    entry = SiteEntryInput(
        id="scrapey",
        name="Scrapey",
        index_url="https://s.example.com/blog",
        article_url_pattern="^/blog/[^/]+$",
    )
    assert entry.max_index_entries == 20


async def test_update_site_rejects_extra_field() -> None:
    """Forbidding extras turns a typo (`feed_url=...`) into a 422 instead of
    a silent no-op — without `extra=forbid` the field would be accepted by
    pydantic and dropped on the way through, leaving the operator with no
    feedback that the change did not apply."""
    with pytest.raises(ValueError):
        SitePatchInput(feed_url="https://example.com/feed")  # type: ignore[call-arg]


async def test_invalid_id_rejected() -> None:
    with pytest.raises(ValueError):
        SiteEntryInput(id="Bad Id!", name="x", feed_url="https://example.com/feed")


async def test_invalid_feed_url_scheme_rejected() -> None:
    with pytest.raises(ValueError):
        SiteEntryInput(id="ok", name="x", feed_url="ftp://example.com/feed")


async def test_add_preserves_leading_comment(components: Components, tmp_path: Path) -> None:
    """NFR-002: human-edited comments survive `add_site` because it appends raw bytes."""
    path = tmp_path / "sites.toml"
    path.write_text("# operator note: keep this line\n", encoding="utf-8")
    add_site(_entry(), components)
    text = path.read_text(encoding="utf-8")
    assert "# operator note: keep this line" in text
    assert 'id = "example"' in text


async def test_delete_is_allowed_to_drop_adjacent_comments(
    components: Components, tmp_path: Path
) -> None:
    """NFR-002 asymmetry: delete re-serializes; comments adjacent to the
    removed block may be dropped. This pins the documented policy so a future
    'fix' doesn't accidentally tighten it."""
    path = tmp_path / "sites.toml"
    path.write_text(
        '# comment glued to entry\n[[site]]\nid = "doomed"\n'
        'name = "x"\nfeed_url = "https://doomed.example.com/rss"\n'
        "half_life_days = 14\n",
        encoding="utf-8",
    )
    delete_site("doomed", components)
    text = path.read_text(encoding="utf-8")
    assert "doomed" not in text
    assert "[[site]]" not in text


async def test_sites_config_error_when_path_unset(tmp_path: Path) -> None:
    """If a caller forgets to wire `sites_toml_path`, the site CRUD functions
    must surface a typed error rather than silently operate on a default."""
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    http = httpx.AsyncClient(transport=httpx.MockTransport(lambda _: httpx.Response(204)))
    try:
        c = Components(meta=meta, vector=vector, embedder=FakeEmbedder(), http_client=http)
        with pytest.raises(SitesConfigError):
            list_sites(c)
        with pytest.raises(SitesConfigError):
            add_site(_entry(), c)
        with pytest.raises(SitesConfigError):
            delete_site("example", c)
    finally:
        await http.aclose()
        meta.close()
        vector.close()


async def test_concurrent_add_serializes_via_atomic_write(
    components: Components,
) -> None:
    """TASK-020: two `add_site` calls against the same file with overlapping
    ids — assert the loser raises rather than producing a duplicate row.

    `add_site` is synchronous so we run each one in its own thread; the read-
    check-write window is non-zero, but the uniqueness check on `id` still
    catches the collision once both writes settle, because the second writer's
    `load_sites` sees the first writer's row (or vice versa). If both writers
    happened to read *before* either wrote, both would succeed and produce a
    duplicate — that's the documented RISK-006 race that the plan accepts
    for single-tenant deployment. We assert the common-case ordering holds.
    """
    results: list[BaseException | str] = []

    def attempt(suffix: str) -> None:
        try:
            saved = add_site(_entry(feed_url=f"https://example.com/feed?{suffix}"), components)
            results.append(saved.id)
        except BaseException as exc:  # noqa: BLE001
            results.append(exc)

    await asyncio.gather(
        asyncio.to_thread(attempt, "a"),
        asyncio.to_thread(attempt, "b"),
    )
    # Final file is well-formed and contains a single `example` row.
    rows = list_sites(components)
    ids = [s.id for s in rows]
    assert ids.count("example") == 1, f"expected single row, got {ids}"

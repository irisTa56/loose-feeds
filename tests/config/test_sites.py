from pathlib import Path

import pytest

from loose_feeds.config.sites import SiteConfig, load_sites

VALID_TOML = """
[[site]]
id = "example"
name = "Example"
feed_url = "https://example.com/feed.xml"
css_selectors = ["article"]
half_life_days = 7

[[site]]
id = "minimal"
name = "Minimal"
feed_url = "https://minimal.test/rss"
"""


def test_load_sites_valid(tmp_path: Path) -> None:
    p = tmp_path / "sites.toml"
    p.write_text(VALID_TOML, encoding="utf-8")
    sites = load_sites(p)
    assert len(sites) == 2
    assert sites[0] == SiteConfig(
        id="example",
        name="Example",
        feed_url="https://example.com/feed.xml",
        css_selectors=["article"],
        half_life_days=7,
    )
    assert sites[1].half_life_days == 14
    assert sites[1].css_selectors == []


def test_load_sites_missing_file(tmp_path: Path) -> None:
    assert load_sites(tmp_path / "nope.toml") == []


def test_load_sites_malformed(tmp_path: Path) -> None:
    p = tmp_path / "bad.toml"
    p.write_text("this is = not valid = toml ===", encoding="utf-8")
    assert load_sites(p) == []


def test_load_sites_top_level_site_must_be_array(tmp_path: Path) -> None:
    """`[site]` (single table) is a common typo and must be rejected, not crash."""
    p = tmp_path / "bad.toml"
    p.write_text(
        """[site]
id = "x"
name = "X"
feed_url = "https://x.test/feed"
""",
        encoding="utf-8",
    )
    assert load_sites(p) == []


def test_load_sites_skips_non_table_entries(tmp_path: Path) -> None:
    """Mixed list: some valid, some non-table. Valid ones survive."""
    p = tmp_path / "mixed.toml"
    # TOML can't easily express a non-table in an array-of-tables, so use
    # inline-array syntax to inject a string entry alongside a real table.
    p.write_text(
        """site = [
  "not a table",
  { id = "y", name = "Y", feed_url = "https://y.test/feed" }
]
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    assert [s.id for s in sites] == ["y"]


def test_load_sites_skips_entry_missing_required_key(tmp_path: Path) -> None:
    """An entry without `feed_url` is logged and skipped; siblings survive."""
    p = tmp_path / "partial.toml"
    p.write_text(
        """[[site]]
id = "broken"
name = "Broken"
# feed_url missing on purpose

[[site]]
id = "ok"
name = "OK"
feed_url = "https://ok.test/feed"
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    assert [s.id for s in sites] == ["ok"]


def test_load_sites_skips_entry_with_bad_type(tmp_path: Path) -> None:
    """`half_life_days` that cannot be int-coerced is rejected without raising."""
    p = tmp_path / "bad_type.toml"
    p.write_text(
        """[[site]]
id = "weird"
name = "Weird"
feed_url = "https://w.test/feed"
half_life_days = "not-a-number"

[[site]]
id = "fine"
name = "Fine"
feed_url = "https://f.test/feed"
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    assert [s.id for s in sites] == ["fine"]


def test_load_sites_returns_empty_when_path_is_directory(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """OSError path: passing a directory must take the OSError branch, not
    the FileNotFoundError branch. Without the log assertion this test still
    passes if `load_sites` is later refactored to short-circuit on
    `path.is_file()` — and the OSError handler becomes silently dead.
    """
    import logging

    d = tmp_path / "as_dir"
    d.mkdir()
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        assert load_sites(d) == []
    assert any("failed to read sites.toml" in r.message for r in caplog.records), caplog.text


def test_load_sites_mixed_feed_and_scrape(tmp_path: Path) -> None:
    """REQ-304: feed and scrape rows coexist; both load with the right `kind`."""
    p = tmp_path / "mixed.toml"
    p.write_text(
        """
[[site]]
id = "feedy"
name = "Feedy"
feed_url = "https://feedy.test/feed.xml"

[[site]]
id = "scrapey"
name = "Scrapey"
index_url = "https://scrapey.test/blog"
article_url_pattern = "^/blog/[^/]+/?$"
per_pass_limit = 5
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    by_id = {s.id: s for s in sites}
    assert set(by_id) == {"feedy", "scrapey"}
    assert by_id["feedy"].kind == "feed"
    assert by_id["feedy"].per_pass_limit == 20  # default
    assert by_id["scrapey"].kind == "scrape"
    assert by_id["scrapey"].article_url_pattern == "^/blog/[^/]+/?$"
    assert by_id["scrapey"].per_pass_limit == 5


def test_load_sites_rejects_both_feed_and_scrape(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    p = tmp_path / "ambig.toml"
    p.write_text(
        """
[[site]]
id = "ambig"
name = "Ambig"
feed_url = "https://x.test/feed"
index_url = "https://x.test/blog"
article_url_pattern = "^/blog/[^/]+$"

[[site]]
id = "good"
name = "Good"
feed_url = "https://g.test/feed"
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        sites = load_sites(p)
    assert [s.id for s in sites] == ["good"]
    assert any("mutually exclusive" in r.message for r in caplog.records)


def test_load_sites_rejects_neither_feed_nor_scrape(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    import logging

    p = tmp_path / "none.toml"
    p.write_text(
        """
[[site]]
id = "naked"
name = "Naked"
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        sites = load_sites(p)
    assert sites == []
    assert any("feed_url or article_url_pattern" in r.message for r in caplog.records)


def test_load_sites_rejects_non_positive_per_pass_limit(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """A hand-edited TOML with `per_pass_limit = 0` (or negative) must be
    rejected at the loader boundary, mirroring the `Field(ge=1)` guard on
    `SiteEntryInput`. Otherwise the pipeline silently persists 1 NEW per
    pass — a misleading cap, not what an operator typing `0` meant.
    """
    import logging

    p = tmp_path / "bad_limit.toml"
    p.write_text(
        """
[[site]]
id = "zero"
name = "Zero"
feed_url = "https://z.test/feed"
per_pass_limit = 0

[[site]]
id = "neg"
name = "Neg"
feed_url = "https://n.test/feed"
per_pass_limit = -5

[[site]]
id = "ok"
name = "OK"
feed_url = "https://o.test/feed"
per_pass_limit = 1
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        sites = load_sites(p)
    assert [s.id for s in sites] == ["ok"]
    assert sum("per_pass_limit must be >= 1" in r.message for r in caplog.records) == 2


def test_load_sites_max_index_entries_round_trips(tmp_path: Path) -> None:
    """REQ-310: scrape rows can declare `max_index_entries`. Default (missing
    key) is 20 — mirrors `per_pass_limit` so a fresh scrape site is bounded
    out of the box. Feed rows always load as `None` regardless of what the
    TOML says (`fetch_scrape` is the sole reader; persisting an inert value
    would be a stored UI lie)."""
    p = tmp_path / "cap.toml"
    p.write_text(
        """
[[site]]
id = "scrapey"
name = "Scrapey"
index_url = "https://s.test/blog"
article_url_pattern = "^/blog/[^/]+$"
max_index_entries = 25

[[site]]
id = "uncapped"
name = "Uncapped"
index_url = "https://u.test/blog"
article_url_pattern = "^/blog/[^/]+$"

[[site]]
id = "feedy"
name = "Feedy"
feed_url = "https://f.test/feed"
""",
        encoding="utf-8",
    )
    by_id = {s.id: s for s in load_sites(p)}
    assert by_id["scrapey"].max_index_entries == 25
    assert by_id["uncapped"].max_index_entries == 20
    assert by_id["feedy"].max_index_entries is None


def test_load_sites_drops_max_index_entries_on_feed_row(tmp_path: Path) -> None:
    """REQ-310: an operator hand-editing `sites.toml` to add
    `max_index_entries` on a feed row would otherwise see the value
    persist visibly while doing nothing (`fetch_scrape` is the sole
    reader). The loader silently drops it on feed shape, matching the
    treatment of any other key the field-set ignores. Pins the loader-
    side half of the scrape-only boundary so a refactor of `load_sites`
    cannot regress to surfacing the value on feed rows."""
    p = tmp_path / "stray_cap.toml"
    p.write_text(
        """
[[site]]
id = "feedy"
name = "Feedy"
feed_url = "https://f.test/feed"
max_index_entries = 7
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    assert sites[0].max_index_entries is None


def test_load_sites_rejects_non_positive_max_index_entries(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Mirrors the per_pass_limit guard: hand-edited `0` / negative values
    are rejected at the loader boundary so the cap cannot silently mean
    'one entry per pass'."""
    import logging

    p = tmp_path / "bad_cap.toml"
    p.write_text(
        """
[[site]]
id = "zero"
name = "Zero"
index_url = "https://z.test/blog"
article_url_pattern = "^/blog/[^/]+$"
max_index_entries = 0

[[site]]
id = "ok"
name = "OK"
index_url = "https://o.test/blog"
article_url_pattern = "^/blog/[^/]+$"
max_index_entries = 10
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        sites = load_sites(p)
    assert [s.id for s in sites] == ["ok"]
    assert any("max_index_entries must be >= 1" in r.message for r in caplog.records)


def test_load_sites_requires_browser_round_trips(tmp_path: Path) -> None:
    """REQ-901: opt-in flag is loaded as `True` when present, `False` when
    absent. Permitted on both feed and scrape shapes (orthogonal to
    REQ-304)."""
    p = tmp_path / "rb.toml"
    p.write_text(
        """
[[site]]
id = "feedy"
name = "Feedy"
feed_url = "https://f.test/feed"
requires_browser = true

[[site]]
id = "scrapey"
name = "Scrapey"
index_url = "https://s.test/blog"
article_url_pattern = "^/blog/[^/]+$"
requires_browser = true

[[site]]
id = "plain"
name = "Plain"
feed_url = "https://p.test/feed"
""",
        encoding="utf-8",
    )
    by_id = {s.id: s for s in load_sites(p)}
    assert by_id["feedy"].requires_browser is True
    assert by_id["scrapey"].requires_browser is True
    assert by_id["plain"].requires_browser is False


def test_load_sites_rejects_non_bool_requires_browser(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """REQ-901: silent coercion of `"yes"` / `1` is the wrong answer — the
    operator who typed it would never learn why ingest still uses httpx.
    Loader rejects and the row is skipped (matching `per_pass_limit` /
    `max_index_entries` boundary behavior)."""
    import logging

    p = tmp_path / "bad_rb.toml"
    p.write_text(
        """
[[site]]
id = "stringy"
name = "Stringy"
feed_url = "https://x.test/feed"
requires_browser = "yes"

[[site]]
id = "ok"
name = "OK"
feed_url = "https://o.test/feed"
""",
        encoding="utf-8",
    )
    with caplog.at_level(logging.ERROR, logger="loose_feeds.config.sites"):
        sites = load_sites(p)
    assert [s.id for s in sites] == ["ok"]
    assert any("requires_browser must be a bool" in r.message for r in caplog.records)


def test_load_sites_extra_fields_ignored(tmp_path: Path) -> None:
    p = tmp_path / "extra.toml"
    p.write_text(
        """
[[site]]
id = "x"
name = "X"
feed_url = "https://x.test/feed"
unknown_field = 123
nested = { foo = "bar" }
""",
        encoding="utf-8",
    )
    sites = load_sites(p)
    assert len(sites) == 1
    assert sites[0].id == "x"

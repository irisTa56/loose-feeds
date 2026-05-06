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

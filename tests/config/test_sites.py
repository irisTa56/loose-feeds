from pathlib import Path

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

from pathlib import Path

import pytest

from loose_feeds.config.settings import AppSettings


def test_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in list(__import__("os").environ):
        if key.startswith("LOOSE_FEEDS_"):
            monkeypatch.delenv(key, raising=False)
    s = AppSettings()
    assert s.host == "127.0.0.1"
    assert s.port == 8765
    assert s.ingest_interval_sec == 1800
    assert s.voyage_api_key is None
    assert s.voyage_embed_model == "voyage-3"
    assert s.voyage_embed_dim == 1024
    assert s.sites_toml_path is None
    assert s.data_dir == Path.home() / "Library" / "Application Support" / "loose-feeds"
    assert s.resolved_sites_toml_path == s.data_dir / "sites.toml"


def test_env_override(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    monkeypatch.setenv("LOOSE_FEEDS_HOST", "0.0.0.0")
    monkeypatch.setenv("LOOSE_FEEDS_PORT", "9000")
    monkeypatch.setenv("LOOSE_FEEDS_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("LOOSE_FEEDS_VOYAGE_API_KEY", "secret-key")
    s = AppSettings()
    assert s.host == "0.0.0.0"
    assert s.port == 9000
    assert s.data_dir == tmp_path
    assert s.voyage_api_key is not None
    assert s.voyage_api_key.get_secret_value() == "secret-key"


def test_resolved_sites_toml_path_explicit_wins(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    explicit = tmp_path / "custom" / "sites.toml"
    monkeypatch.setenv("LOOSE_FEEDS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("LOOSE_FEEDS_SITES_TOML_PATH", str(explicit))
    s = AppSettings()
    assert s.resolved_sites_toml_path == explicit

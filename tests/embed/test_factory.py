import pytest
from pydantic import SecretStr

from loose_feeds.config.settings import AppSettings
from loose_feeds.embed.base import build_embedder
from loose_feeds.embed.voyage import VoyageEmbedder


def _scrub_env(monkeypatch: pytest.MonkeyPatch) -> None:
    # Otherwise developer shell state silently makes the negative case pass.
    monkeypatch.delenv("VOYAGE_API_KEY", raising=False)
    monkeypatch.delenv("LOOSE_FEEDS_VOYAGE_API_KEY", raising=False)


def test_factory_from_settings(monkeypatch: pytest.MonkeyPatch) -> None:
    _scrub_env(monkeypatch)
    settings = AppSettings(voyage_api_key=SecretStr("k"))
    e = build_embedder(settings)
    assert isinstance(e, VoyageEmbedder)
    assert e.dim == settings.voyage_embed_dim
    assert e.model == settings.voyage_embed_model


def test_factory_falls_back_to_voyage_api_key_env(monkeypatch: pytest.MonkeyPatch) -> None:
    _scrub_env(monkeypatch)
    monkeypatch.setenv("VOYAGE_API_KEY", "k")
    e = build_embedder(AppSettings())
    assert isinstance(e, VoyageEmbedder)


def test_factory_raises_when_no_key(monkeypatch: pytest.MonkeyPatch) -> None:
    _scrub_env(monkeypatch)
    with pytest.raises(RuntimeError, match="VOYAGE_API_KEY"):
        build_embedder(AppSettings())

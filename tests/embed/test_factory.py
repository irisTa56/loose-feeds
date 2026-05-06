import pytest

from loose_feeds.config.settings import AppSettings
from loose_feeds.embed.base import build_embedder
from loose_feeds.embed.local import SentenceTransformersEmbedder


def test_factory_bge_m3() -> None:
    e = build_embedder(AppSettings(embedder="bge-m3"))
    assert isinstance(e, SentenceTransformersEmbedder)
    assert e.model_id == "BAAI/bge-m3"
    assert e.passage_prefix == ""
    assert e.query_prefix == ""


def test_factory_e5_base() -> None:
    e = build_embedder(AppSettings(embedder="multilingual-e5-base"))
    assert isinstance(e, SentenceTransformersEmbedder)
    assert e.model_id == "intfloat/multilingual-e5-base"
    assert e.passage_prefix == "passage: "
    assert e.query_prefix == "query: "


def test_factory_unknown_name_raises() -> None:
    settings = AppSettings.model_construct(embedder="nope")  # bypass Literal validation
    with pytest.raises(ValueError):
        build_embedder(settings)


def test_local_embedder_rejects_empty_model_id() -> None:
    with pytest.raises(ValueError):
        SentenceTransformersEmbedder(model_id="")

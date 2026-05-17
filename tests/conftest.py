import asyncio
import hashlib
from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.config.settings import AppSettings
from loose_feeds.store.migrations import (
    LANCE_DIRNAME,
    SQLITE_FILENAME,
    run_migrations,
)
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore

# Pre-install an event loop on the default policy at conftest *import* time
# (before pytest_asyncio's session-scoped autouse fixtures get a chance to
# run). pytest_asyncio 1.3 enters `_temporary_event_loop_policy` around
# every async fixture/test; on entry it calls `asyncio.get_event_loop()`
# (`pytest_asyncio/plugin.py:618` → `:649`) to record the "old" loop. On
# Python 3.13 that call *creates* a fresh loop in the default policy when
# none is set, and that fresh loop is never closed — it later surfaces as
# `ResourceWarning: unclosed event loop` (plus two unclosed self-pipe
# sockets), GC-attributed to a random later test, and under our
# `filterwarnings = error::…` config becomes a test failure.
#
# Installing a loop here ensures `get_event_loop()` finds ours instead of
# creating one. A session-scoped autouse fixture would also work, but
# pytest_asyncio registers its own session-scoped fixtures (notably
# `event_loop_policy` and `_session_scoped_runner`), and depending on
# resolution order ours could be evaluated *after* the first
# `_temporary_event_loop_policy` call — too late to prevent the leak.
# Module-level setup runs at conftest import, which is before any fixture.
_OWN_LOOP = asyncio.new_event_loop()
asyncio.set_event_loop(_OWN_LOOP)


@pytest.fixture(scope="session", autouse=True)
def _close_pre_installed_event_loop() -> Iterator[None]:
    """Close the loop installed above so it does not warn at interpreter exit."""
    yield
    if not _OWN_LOOP.is_closed():
        _OWN_LOOP.close()
    asyncio.set_event_loop(None)


@pytest.fixture(scope="session", autouse=True)
def _disable_dotenv_for_session() -> Iterator[None]:
    """Disable `.env` reading for the entire test session.

    Production code reads `.env` from CWD (see `AppSettings.model_config`),
    but a developer-local `.env` at the repo root would leak into every
    `AppSettings()` constructed in tests — `test_defaults` would observe
    configured values, the `max_article_age_days` validator tests would
    observe the operator's preferred window, FastAPI lifespan tests would
    pick up the developer's Voyage key, etc.

    Implemented as a session-scoped autouse fixture rather than an
    import-time `model_config` mutation so the change is bracketed by
    pytest's session lifecycle (set up before any test runs, torn down at
    the end) rather than depending on conftest import order. The override
    covers indirect constructions (`api/app.py` lifespan, MCP entry tests)
    that `AppSettings(_env_file=None)` at individual call sites would miss.
    """
    original = AppSettings.model_config.get("env_file")
    AppSettings.model_config["env_file"] = None
    try:
        yield
    finally:
        AppSettings.model_config["env_file"] = original


class FakeEmbedder:
    """Deterministic, fixed-dimension embedder for tests.

    Vector is derived from input length so identical inputs produce identical
    vectors without loading any real model.
    """

    dim: int = 16

    def embed(self, texts: list[str]) -> list[list[float]]:
        out: list[list[float]] = []
        for t in texts:
            digest = hashlib.sha256(t.encode("utf-8")).digest()
            vec = [b / 255.0 for b in digest[: self.dim]]
            out.append(vec)
        return out

    def embed_query(self, texts: list[str]) -> list[list[float]]:
        return self.embed(texts)


@pytest.fixture
def fake_embedder() -> FakeEmbedder:
    return FakeEmbedder()


@pytest.fixture
def migrated_data_dir(tmp_path: Path) -> Path:
    """`tmp_path` with the migration runner already applied at `FakeEmbedder.dim`.

    Use this whenever a test constructs `MetadataStore` and/or `LanceVectorStore`
    directly: the stores assume the DB has been migrated and will fail otherwise.
    """
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    return tmp_path


@pytest.fixture
def tmp_metadata_store(migrated_data_dir: Path) -> Iterator[MetadataStore]:
    store = MetadataStore(migrated_data_dir / SQLITE_FILENAME)
    try:
        yield store
    finally:
        store.close()


@pytest.fixture
def tmp_vector_store(migrated_data_dir: Path) -> Iterator[LanceVectorStore]:
    store = LanceVectorStore(migrated_data_dir / LANCE_DIRNAME, dim=FakeEmbedder.dim)
    try:
        yield store
    finally:
        store.close()

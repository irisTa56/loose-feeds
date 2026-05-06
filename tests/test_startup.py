"""TASK-044: tolerant startup checks (REQ-010)."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.api.app import AppState, create_app
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.startup import (
    run_startup_checks,
    warn_on_missing_sites,
    warn_on_orphan_pending,
)
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore

from .conftest import FakeEmbedder

LOGGER_NAME = "loose_feeds.startup"


def _make_state(tmp_path: Path, *, sites_toml: Path | None) -> AppState:
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
        scheduler_enabled=False,
    )
    meta = MetadataStore(tmp_path / "meta.db")
    vector = LanceVectorStore(tmp_path / "vec.lance", dim=FakeEmbedder.dim)
    components = Components(
        meta=meta,
        vector=vector,
        embedder=FakeEmbedder(),
        http_client=httpx.AsyncClient(),
    )
    return AppState(settings=settings, components=components)


@pytest.fixture
async def app_state(tmp_path: Path) -> AsyncIterator[AppState]:
    # Async fixture so httpx.AsyncClient is created and closed under the
    # same pytest-asyncio loop (closing it via `asyncio.run` leaks the
    # loop's self-pipe sockets). meta/vector closes are sync and only
    # co-located here for teardown convenience.
    state = _make_state(tmp_path, sites_toml=tmp_path / "missing.toml")
    try:
        yield state
    finally:
        await state.components.http_client.aclose()
        state.components.meta.close()
        state.components.vector.close()


async def test_create_app_succeeds_when_sites_toml_missing(app_state: AppState) -> None:
    """REQ-010: create_app must not raise when sites.toml is absent.

    Uses the injection path (`state=`) so the test does not load the real
    sentence-transformers model (RISK-001).
    """
    app = create_app(state=app_state)
    assert app is not None
    bound: AppState = app.state.app_state
    assert not bound.settings.resolved_sites_toml_path.exists()


async def test_warn_on_missing_sites_logs_warning(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        present = warn_on_missing_sites(app_state.settings)
    assert present is False
    record = next(r for r in caplog.records if r.name == LOGGER_NAME)
    assert record.levelno == logging.WARNING
    assert "sites.toml not found" in record.getMessage()


def test_warn_on_missing_sites_quiet_when_present(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    sites = tmp_path / "sites.toml"
    sites.write_text("")
    settings = AppSettings(data_dir=tmp_path, sites_toml_path=sites)
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        present = warn_on_missing_sites(settings)
    assert present is True
    assert not [
        r
        for r in caplog.records
        if r.name == LOGGER_NAME and "sites.toml not found" in r.getMessage()
    ]


async def test_warn_on_orphan_pending_detects_missing_content(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    meta = app_state.components.meta
    meta.insert_article(
        id="a" * 32,
        canonical_url="https://example.com/a",
        status="pending",
        content=None,
        fetched_at=int(time.time()),
    )
    meta.insert_article(
        id="b" * 32,
        canonical_url="https://example.com/b",
        status="pending",
        content="real body",
        fetched_at=int(time.time()),
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        n = warn_on_orphan_pending(meta)

    assert n == 1
    record = next(r for r in caplog.records if r.name == LOGGER_NAME)
    assert record.levelno == logging.WARNING
    assert "missing content" in record.getMessage()
    assert "https://example.com/a" in record.getMessage()


async def test_warn_on_orphan_pending_quiet_when_clean(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    """The common production state: no orphans, no log noise.

    Guards against a future edit that lifts the warning out of the
    `if rows:` branch and starts paging the operator on every boot.
    """
    meta = app_state.components.meta
    meta.insert_article(
        id="c" * 32,
        canonical_url="https://example.com/c",
        status="pending",
        content="real body",
        fetched_at=int(time.time()),
    )

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        n = warn_on_orphan_pending(meta)

    assert n == 0
    assert not [r for r in caplog.records if r.name == LOGGER_NAME]


async def test_run_startup_checks_swallows_exceptions(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    """REQ-010: a broken check must not crash the resident process."""

    class ExplodingMeta:
        def list_orphan_pending(self) -> list[object]:
            raise RuntimeError("simulated schema break")

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        run_startup_checks(app_state.settings, ExplodingMeta())  # type: ignore[arg-type]

    assert any(
        r.name == LOGGER_NAME and "startup check failed" in r.getMessage() for r in caplog.records
    )


async def test_run_startup_checks_combines_both(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        run_startup_checks(app_state.settings, app_state.components.meta)
    assert any("sites.toml not found" in r.getMessage() for r in caplog.records)

"""TASK-044: tolerant startup checks (REQ-010)."""

from __future__ import annotations

import logging
import time
from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds import startup as startup_mod
from loose_feeds.api.app import create_app
from loose_feeds.api.state import AppState
from loose_feeds.config.settings import AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.startup import (
    run_startup_checks,
    warn_on_missing_sites,
    warn_on_orphan_pending,
)
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder

LOGGER_NAME = "loose_feeds.startup"


def _make_state(tmp_path: Path, *, sites_toml: Path | None) -> AppState:
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=sites_toml,
        scheduler_enabled=False,
    )
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vector = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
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

    Uses the injection path (`state=`) so the test does not construct a real
    VoyageEmbedder, which would resolve VOYAGE_API_KEY from the environment.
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


async def test_warn_on_orphan_pending_detects_missing_lance_row(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    """PAT-101: orphan = SQLite pending row whose id is not in LanceDB."""
    meta = app_state.components.meta
    vector = app_state.components.vector
    [vec] = app_state.components.embedder.embed(["seed"])
    # SQLite-only (orphan).
    meta.insert_article(
        id="a" * 32,
        canonical_url="https://example.com/a",
        status="pending",
        fetched_at=int(time.time()),
    )
    # SQLite + LanceDB with content (healthy).
    meta.insert_article(
        id="b" * 32,
        canonical_url="https://example.com/b",
        status="pending",
        fetched_at=int(time.time()),
    )
    vector.upsert("b" * 32, vec, int(time.time()), content="real body")

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        n = warn_on_orphan_pending(meta, vector)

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
    `if orphans:` branch and starts paging the operator on every boot.
    """
    meta = app_state.components.meta
    vector = app_state.components.vector
    [vec] = app_state.components.embedder.embed(["seed"])
    meta.insert_article(
        id="c" * 32,
        canonical_url="https://example.com/c",
        status="pending",
        fetched_at=int(time.time()),
    )
    vector.upsert("c" * 32, vec, int(time.time()), content="real body")

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        n = warn_on_orphan_pending(meta, vector)

    assert n == 0
    assert not [r for r in caplog.records if r.name == LOGGER_NAME]


async def test_warn_on_orphan_pending_logs_when_scan_cap_hit(
    app_state: AppState,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Silent truncation would defeat the advisory check — when the scan
    cap is hit, the log must announce the count is a lower bound.

    The cap is monkeypatched down to 2 to keep the test cheap; the
    production value (1000) would require seeding 1000 rows.
    """
    monkeypatch.setattr(startup_mod, "_ORPHAN_SCAN_LIMIT", 2)
    meta = app_state.components.meta
    vector = app_state.components.vector
    for i, hex_char in enumerate(["a", "b", "c"]):
        meta.insert_article(
            id=hex_char * 32,
            canonical_url=f"https://example.com/{hex_char}",
            status="pending",
            fetched_at=int(time.time()) + i,
        )

    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        warn_on_orphan_pending(meta, vector)

    assert any(
        "scan hit the 2-row cap" in r.getMessage() for r in caplog.records if r.name == LOGGER_NAME
    )


async def test_run_startup_checks_swallows_exceptions(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    """REQ-010: a broken check must not crash the resident process."""

    class ExplodingVector:
        def list_ids_with_content(self, _ids: object) -> set[str]:
            raise RuntimeError("simulated lance break")

    with caplog.at_level(logging.ERROR, logger=LOGGER_NAME):
        # Force the orphan path by seeding a pending row.
        app_state.components.meta.insert_article(
            id="d" * 32,
            canonical_url="https://example.com/d",
            status="pending",
            fetched_at=int(time.time()),
        )
        run_startup_checks(
            app_state.settings,
            app_state.components.meta,
            ExplodingVector(),  # type: ignore[arg-type]
        )

    failed = [
        r
        for r in caplog.records
        if r.name == LOGGER_NAME and "startup check failed" in r.getMessage()
    ]
    assert failed, "expected a swallowed-exception log line"
    # The swallow must preserve the traceback so the operator can diagnose
    # the underlying failure — a future refactor that downgrades the log to
    # `logger.error(...)` without `exc_info` would drop this evidence.
    assert any("simulated lance break" in (r.exc_text or "") for r in failed)


async def test_run_startup_checks_combines_both(
    app_state: AppState, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.WARNING, logger=LOGGER_NAME):
        run_startup_checks(
            app_state.settings, app_state.components.meta, app_state.components.vector
        )
    assert any("sites.toml not found" in r.getMessage() for r in caplog.records)

"""Scheduler tests.

All tests here are `async def` even when they exercise only sync entry
points (`IngestScheduler.__init__` / `.start()` / `.shutdown()`).
Production always constructs the scheduler inside the FastAPI lifespan (an
async context); the `AsyncIOScheduler` underneath calls
`asyncio.get_event_loop()` eagerly and silently leaks the loop when no
running loop exists. Running each test under pytest-asyncio's per-test
loop matches the production calling pattern and avoids the ResourceWarning
chain (socketpair + unclosed event loop).
"""

from collections.abc import AsyncIterator
from pathlib import Path

import httpx
import pytest

from loose_feeds.config.settings import DEFAULT_HTTP_HEADERS, AppSettings
from loose_feeds.domain.components import Components
from loose_feeds.scheduler.runner import IngestScheduler, make_ingest_job
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
async def components(tmp_path: Path) -> AsyncIterator[Components]:
    """`Components` bundle wired to tmp-path-backed stores.

    The scheduler's new contract (Phase 3 / TASK-916) takes `Components`
    directly so the browser-dispatch path can reach `ensure_browser`.
    Building one here also covers the httpx-path tests because every
    field the old fixture exposed is reachable via the bundle."""
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    client = httpx.AsyncClient(headers=DEFAULT_HTTP_HEADERS)
    c = Components(
        meta=meta,
        vector=vec,
        embedder=FakeEmbedder(),
        http_client=client,
        sites_toml_path=tmp_path / "sites.toml",
        data_dir=tmp_path,
    )
    try:
        yield c
    finally:
        await client.aclose()
        meta.close()
        vec.close()


async def test_make_ingest_job_skips_when_no_sites(components: Components, tmp_path: Path) -> None:
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "missing.toml",
    )
    job = make_ingest_job(settings, components)
    # No sites file -> load_sites returns [] -> job logs and returns without raising
    await job()
    assert components.meta.list_by_status("pending") == []


async def test_scheduler_start_and_shutdown(components: Components, tmp_path: Path) -> None:
    settings = AppSettings(
        data_dir=tmp_path,
        ingest_interval_sec=3600,
        sites_toml_path=tmp_path / "missing.toml",
    )
    sched = IngestScheduler(settings, components)
    sched.start()
    try:
        assert sched._scheduler.get_job("ingest") is not None
    finally:
        sched.shutdown()
        # second shutdown is a no-op
        sched.shutdown()


async def test_scheduler_disabled_does_not_start(components: Components, tmp_path: Path) -> None:
    settings = AppSettings(
        data_dir=tmp_path,
        scheduler_enabled=False,
        sites_toml_path=tmp_path / "missing.toml",
    )
    sched = IngestScheduler(settings, components)
    sched.start()
    assert not sched._scheduler.running
    sched.shutdown()


async def test_make_ingest_job_propagates_ingest_interval_sec(
    components: Components,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """ASSUMPTION-401 guard: the scheduled job MUST pass the live
    `settings.ingest_interval_sec` into `run_ingest` so the per-URL
    backoff schedule stays coupled to the actual tick cadence.

    A regression that drops the kwarg from the production call falls
    through to `DEFAULT_INGEST_INTERVAL_SEC` and silently desyncs backoff
    from a non-default scheduler interval. Captures the kwargs at the
    `run_ingest` boundary so the propagation is observable.
    """
    sites_toml = tmp_path / "sites.toml"
    sites_toml.write_text(
        '[[site]]\nid = "ex"\nname = "Example"\nfeed_url = "https://example.com/feed.xml"\n'
    )
    custom_interval = 7777
    settings = AppSettings(
        data_dir=tmp_path,
        ingest_interval_sec=custom_interval,
        sites_toml_path=sites_toml,
    )

    captured: dict[str, object] = {}

    async def fake_run_ingest(*args: object, **kwargs: object) -> object:
        captured.update(kwargs)
        # Return a stub IngestReport-shaped object so the job's logging
        # statement does not crash.
        from loose_feeds.ingest.pipeline import IngestReport

        return IngestReport(
            seen_entries=0,
            new_articles=0,
            skipped_duplicates=0,
            failed=0,
            skipped_recent_failure=0,
            skipped_excluded=0,
        )

    monkeypatch.setattr("loose_feeds.scheduler.runner.run_ingest", fake_run_ingest)

    job = make_ingest_job(settings, components)
    await job()

    assert captured.get("ingest_interval_sec") == custom_interval

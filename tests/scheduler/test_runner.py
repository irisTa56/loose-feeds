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

from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.config.settings import AppSettings
from loose_feeds.scheduler.runner import IngestScheduler, make_ingest_job
from loose_feeds.store.migrations import run_migrations
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[tuple[MetadataStore, LanceVectorStore]]:
    run_migrations(tmp_path, dim=FakeEmbedder.dim)
    meta = MetadataStore(tmp_path / "loose-feeds.db")
    vec = LanceVectorStore(tmp_path / "vectors.lance", dim=FakeEmbedder.dim)
    try:
        yield meta, vec
    finally:
        meta.close()
        vec.close()


async def test_make_ingest_job_skips_when_no_sites(
    stores: tuple[MetadataStore, LanceVectorStore], tmp_path: Path
) -> None:
    meta, vec = stores
    settings = AppSettings(
        data_dir=tmp_path,
        sites_toml_path=tmp_path / "missing.toml",
    )
    job = make_ingest_job(settings, meta, vec, FakeEmbedder())
    # No sites file -> load_sites returns [] -> job logs and returns without raising
    await job()
    assert meta.list_by_status("pending") == []


async def test_scheduler_start_and_shutdown(
    stores: tuple[MetadataStore, LanceVectorStore], tmp_path: Path
) -> None:
    meta, vec = stores
    settings = AppSettings(
        data_dir=tmp_path,
        ingest_interval_sec=3600,
        sites_toml_path=tmp_path / "missing.toml",
    )
    sched = IngestScheduler(settings, meta, vec, FakeEmbedder())
    sched.start()
    try:
        assert sched._scheduler.get_job("ingest") is not None
    finally:
        sched.shutdown()
        # second shutdown is a no-op
        sched.shutdown()


async def test_scheduler_disabled_does_not_start(
    stores: tuple[MetadataStore, LanceVectorStore], tmp_path: Path
) -> None:
    meta, vec = stores
    settings = AppSettings(
        data_dir=tmp_path,
        scheduler_enabled=False,
        sites_toml_path=tmp_path / "missing.toml",
    )
    sched = IngestScheduler(settings, meta, vec, FakeEmbedder())
    sched.start()
    assert not sched._scheduler.running
    sched.shutdown()


async def test_make_ingest_job_propagates_ingest_interval_sec(
    stores: tuple[MetadataStore, LanceVectorStore],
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
    meta, vec = stores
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
            fetched_entries=0,
            new_articles=0,
            skipped_duplicates=0,
            failed=0,
            skipped_recent_failure=0,
            skipped_excluded=0,
        )

    monkeypatch.setattr("loose_feeds.scheduler.runner.run_ingest", fake_run_ingest)

    job = make_ingest_job(settings, meta, vec, FakeEmbedder())
    await job()

    assert captured.get("ingest_interval_sec") == custom_interval

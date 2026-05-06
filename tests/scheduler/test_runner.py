import asyncio
from collections.abc import Iterator
from pathlib import Path

import pytest

from loose_feeds.config.settings import AppSettings
from loose_feeds.scheduler.runner import IngestScheduler, make_ingest_job
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import LanceVectorStore
from tests.conftest import FakeEmbedder


@pytest.fixture
def stores(tmp_path: Path) -> Iterator[tuple[MetadataStore, LanceVectorStore]]:
    meta = MetadataStore(tmp_path / "meta.db")
    vec = LanceVectorStore(tmp_path / "lance", dim=FakeEmbedder.dim)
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


def test_scheduler_start_and_shutdown(
    stores: tuple[MetadataStore, LanceVectorStore], tmp_path: Path
) -> None:
    meta, vec = stores
    settings = AppSettings(
        data_dir=tmp_path,
        ingest_interval_sec=3600,
        sites_toml_path=tmp_path / "missing.toml",
    )

    async def run() -> None:
        sched = IngestScheduler(settings, meta, vec, FakeEmbedder())
        sched.start()
        try:
            assert sched._scheduler.get_job("ingest") is not None
        finally:
            sched.shutdown()
            # second shutdown is a no-op
            sched.shutdown()

    asyncio.run(run())


def test_scheduler_disabled_does_not_start(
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

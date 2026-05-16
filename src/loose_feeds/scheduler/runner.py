import logging
from collections.abc import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from loose_feeds.config.settings import AppSettings
from loose_feeds.config.sites import load_sites
from loose_feeds.embed.base import Embedder
from loose_feeds.ingest.pipeline import run_ingest
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore

logger = logging.getLogger(__name__)

JOB_ID = "ingest"


def make_ingest_job(
    settings: AppSettings,
    meta: MetadataStore,
    vector: VectorStore,
    embedder: Embedder,
) -> Callable[[], Awaitable[None]]:
    # Closure-local memo of the previous tick's site id set so the runner can
    # log when operators add/remove entries between ticks (REQ-008). No
    # caching of the parsed `sites.toml` itself — `load_sites` re-reads on
    # every tick so the next ingest pass always picks up new entries.
    previous_ids: set[str] = set()

    async def _job() -> None:
        nonlocal previous_ids
        sites = load_sites(settings.resolved_sites_toml_path)
        current_ids = {s.id for s in sites}
        if current_ids != previous_ids:
            logger.info("sites reloaded: %d entries", len(current_ids))
            previous_ids = current_ids
        if not sites:
            logger.warning("ingest skipped: no sites configured")
            return
        report = await run_ingest(
            meta,
            vector,
            embedder,
            sites,
            ingest_interval_sec=settings.ingest_interval_sec,
            max_article_age_days=settings.max_article_age_days,
        )
        logger.info(
            "ingest complete: fetched=%d new=%d dup=%d failed=%d "
            "skipped_backoff=%d skipped_excluded=%d",
            report.fetched_entries,
            report.new_articles,
            report.skipped_duplicates,
            report.failed,
            report.skipped_recent_failure,
            report.skipped_excluded,
        )

    return _job


class IngestScheduler:
    """APScheduler wrapper started/stopped within the FastAPI lifespan."""

    def __init__(
        self,
        settings: AppSettings,
        meta: MetadataStore,
        vector: VectorStore,
        embedder: Embedder,
    ) -> None:
        self._settings = settings
        self._scheduler = AsyncIOScheduler()
        self._job = make_ingest_job(settings, meta, vector, embedder)

    def start(self) -> None:
        if not self._settings.scheduler_enabled:
            logger.info("scheduler disabled by settings; not starting")
            return
        self._scheduler.add_job(
            self._job,
            trigger="interval",
            seconds=self._settings.ingest_interval_sec,
            id=JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

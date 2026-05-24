import logging
from collections.abc import Awaitable, Callable

from apscheduler.schedulers.asyncio import AsyncIOScheduler

from loose_feeds.config.settings import AppSettings
from loose_feeds.config.sites import load_sites
from loose_feeds.domain.components import Components
from loose_feeds.ingest.pipeline import run_ingest
from loose_feeds.scheduler.expiry import make_expiry_job

logger = logging.getLogger(__name__)

JOB_ID = "ingest"
EXPIRY_JOB_ID = "expiry_sweep"


def make_ingest_job(
    settings: AppSettings,
    components: Components,
) -> Callable[[], Awaitable[None]]:
    """Build the per-tick scheduler callable.

    Takes `Components` rather than `(meta, vector, embedder)` so the
    browser-dispatch path (REQ-908) can reach `Components.ensure_browser`
    without threading a separate kwarg through the pipeline. The httpx
    path uses only `components.meta` / `.vector` / `.embedder`, so this
    is a strict superset of the old signature."""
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
            components.meta,
            components.vector,
            components.embedder,
            sites,
            ingest_interval_sec=settings.ingest_interval_sec,
            max_article_age_days=settings.max_article_age_days,
            http_timeout_sec=settings.http_timeout_sec,
            http_client=components.http_client,
            components=components,
        )
        logger.info("ingest complete: %s", report.format_summary())

    return _job


class IngestScheduler:
    """APScheduler wrapper started/stopped within the FastAPI lifespan."""

    def __init__(self, settings: AppSettings, components: Components) -> None:
        self._settings = settings
        self._scheduler = AsyncIOScheduler()
        self._job = make_ingest_job(settings, components)
        self._expiry_job = make_expiry_job(components)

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
        # `replace_existing=True` matches the ingest job above so test
        # fixtures that re-init `IngestScheduler` against the same APScheduler
        # don't trip APScheduler's `ConflictingIdError`.
        self._scheduler.add_job(
            self._expiry_job,
            trigger="interval",
            seconds=self._settings.expiry_sweep_interval_sec,
            id=EXPIRY_JOB_ID,
            replace_existing=True,
            max_instances=1,
            coalesce=True,
        )
        self._scheduler.start()

    def shutdown(self) -> None:
        if self._scheduler.running:
            self._scheduler.shutdown(wait=False)

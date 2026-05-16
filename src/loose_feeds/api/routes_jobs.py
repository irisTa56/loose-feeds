import logging
from typing import Annotated

from fastapi import APIRouter, BackgroundTasks, Depends

from loose_feeds.api.state import AppState, get_state
from loose_feeds.config.sites import load_sites
from loose_feeds.ingest.pipeline import run_ingest

logger = logging.getLogger(__name__)
router = APIRouter(prefix="/api")


@router.post("/jobs/ingest")
async def trigger_ingest(
    background: BackgroundTasks,
    state: Annotated[AppState, Depends(get_state)],
) -> dict[str, bool]:
    async def _run() -> None:
        sites = load_sites(state.settings.resolved_sites_toml_path)
        if not sites:
            logger.warning("manual ingest skipped: no sites configured")
            return
        report = await run_ingest(
            state.components.meta,
            state.components.vector,
            state.components.embedder,
            sites,
            ingest_interval_sec=state.settings.ingest_interval_sec,
            max_article_age_days=state.settings.max_article_age_days,
            http_client=state.components.http_client,
        )
        logger.info(
            "manual ingest complete: fetched=%d new=%d dup=%d failed=%d "
            "skipped_backoff=%d skipped_excluded=%d",
            report.fetched_entries,
            report.new_articles,
            report.skipped_duplicates,
            report.failed,
            report.skipped_recent_failure,
            report.skipped_excluded,
        )

    background.add_task(_run)
    return {"started": True}

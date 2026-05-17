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
            http_timeout_sec=state.settings.http_timeout_sec,
            http_client=state.components.http_client,
            components=state.components,
        )
        logger.info("manual ingest complete: %s", report.format_summary())

    background.add_task(_run)
    return {"started": True}

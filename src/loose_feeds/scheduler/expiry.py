"""Periodic expiry sweep job (REQ-104..REQ-107).

Selects pending rows whose `interpreted_at + shelf_life_days * 86400 <= now`
and routes each through `state_machine.transition(..., "expired", "expiry")`
so the transition is captured by `articles_audit` (PAT-1500) and constrained
by `ALLOWED_TRANSITIONS` (PAT-001). Concurrent state-machine writes that
leave the row out of `pending` between the SELECT and the UPDATE are caught
as `StaleStateError` / `IllegalTransitionError` and logged — the sweep
moves on to the next candidate.
"""

from __future__ import annotations

import logging
import time
from collections.abc import Awaitable, Callable

from loose_feeds.domain.components import Components
from loose_feeds.domain.state_machine import IllegalTransitionError, transition
from loose_feeds.store.sqlite import StaleStateError

logger = logging.getLogger(__name__)


def make_expiry_job(components: Components) -> Callable[[], Awaitable[None]]:
    """Build the per-tick expiry callable for APScheduler."""

    async def _job() -> None:
        now = int(time.time())
        candidates = components.meta.list_expiry_candidates(now)
        if not candidates:
            return
        transitioned = 0
        skipped = 0
        for article in candidates:
            try:
                transition(components, article.id, "expired", "expiry")
            except (StaleStateError, IllegalTransitionError):
                # Row left `pending` between the SELECT and the UPDATE —
                # benign (RISK-002). Next tick will re-evaluate.
                skipped += 1
                continue
            transitioned += 1
        logger.info(
            "expiry sweep: %d transitioned, %d skipped (concurrent)",
            transitioned,
            skipped,
        )

    return _job

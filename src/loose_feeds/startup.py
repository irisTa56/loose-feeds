"""Startup-time advisory checks (REQ-010).

Pure functions over `AppSettings` / `MetadataStore`. Live in their own
module so the FastAPI lifespan can run them inside the same context that
owns store cleanup — a `__main__`-level placement would let an unexpected
exception leak the lifespan's resources before its `finally` block ever
ran.
"""

from __future__ import annotations

import logging

from loose_feeds.config.settings import AppSettings
from loose_feeds.store.sqlite import MetadataStore

logger = logging.getLogger(__name__)


def warn_on_missing_sites(settings: AppSettings) -> bool:
    """Warn (not error) when sites.toml is absent at startup.

    REQ-010: the process must not exit when `sites.toml` is missing or
    malformed. Parse failures are already tolerated inside `load_sites`;
    this function only surfaces the most common operator mistake (file
    not yet created) so the log makes the cause obvious.

    Returns True when the file is present, False when it is missing.
    """
    path = settings.resolved_sites_toml_path
    if not path.exists():
        logger.warning(
            "sites.toml not found at %s; ingest will be a no-op until it is created",
            path,
        )
        return False
    return True


def warn_on_orphan_pending(meta: MetadataStore) -> int:
    """Log articles in `pending` whose body never landed.

    Indicates a previous ingest crashed between metadata insert and
    content write. Phase 1 only surfaces a warning — repair (re-fetch /
    delete) is left to the operator and the rebuild script flagged by
    RISK-002.

    Returns the orphan count so callers can aggregate (a future
    `/health` route, a metric exporter) without re-running the query.
    """
    rows = meta.list_orphan_pending()
    if rows:
        logger.warning(
            "found %d pending article(s) with missing content (likely crashed mid-ingest); "
            "first=%s",
            len(rows),
            rows[0].canonical_url,
        )
    return len(rows)


def run_startup_checks(settings: AppSettings, meta: MetadataStore) -> None:
    """Run all advisory checks. Never raises by design.

    Wrapped in a single try/except so a future schema change that breaks
    one check (e.g. RISK-007 migration breaking the orphan query) does
    not crash the resident process. The lifespan's resource teardown
    runs regardless.
    """
    try:
        warn_on_missing_sites(settings)
        warn_on_orphan_pending(meta)
    except Exception:
        # Intentional broad except: REQ-010 mandates the process keeps
        # running. The traceback is captured for the operator.
        logger.exception("startup check failed; continuing without it")

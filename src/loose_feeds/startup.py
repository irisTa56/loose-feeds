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
from loose_feeds.store.vector import VectorStore

_ORPHAN_SCAN_LIMIT = 1000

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


def warn_on_orphan_pending(meta: MetadataStore, vector: VectorStore) -> int:
    """Log articles in `pending` whose body never landed in LanceDB.

    Cross-store invariant (PAT-101): every SQLite article row must have a
    corresponding LanceDB row carrying its body. A mismatch indicates a
    previous ingest crashed between the SQLite insert and the LanceDB
    upsert. Phase 1 only surfaces a warning — repair is left to the
    operator and a future rebuild script.

    Scans up to `_ORPHAN_SCAN_LIMIT` pending rows, then asks LanceDB which
    ids carry content in a single batch query (RISK-101 / RISK-102).
    """
    rows = meta.list_by_status("pending", limit=_ORPHAN_SCAN_LIMIT)
    if not rows:
        return 0
    if len(rows) == _ORPHAN_SCAN_LIMIT:
        # Silent truncation would defeat the point of an advisory check —
        # surface the cap so the operator knows the count is a floor, not
        # the truth.
        logger.warning(
            "orphan-pending scan hit the %d-row cap; counts below are a lower bound",
            _ORPHAN_SCAN_LIMIT,
        )
    pending_ids = [r.id for r in rows]
    resolved = vector.list_ids_with_content(pending_ids)
    orphans = [r for r in rows if r.id not in resolved]
    if orphans:
        logger.warning(
            "found %d pending article(s) with missing content (likely crashed mid-ingest); "
            "first=%s",
            len(orphans),
            orphans[0].canonical_url,
        )
    return len(orphans)


def run_startup_checks(settings: AppSettings, meta: MetadataStore, vector: VectorStore) -> None:
    """Run all advisory checks. Never raises by design.

    Wrapped in a single try/except so a future schema change that breaks
    one check (e.g. RISK-007 migration breaking the orphan query) does
    not crash the resident process. The lifespan's resource teardown
    runs regardless.
    """
    try:
        warn_on_missing_sites(settings)
        warn_on_orphan_pending(meta, vector)
    except Exception:
        # Intentional broad except: REQ-010 mandates the process keeps
        # running. The traceback is captured for the operator.
        logger.exception("startup check failed; continuing without it")

"""Operator-initiated logical delete of pending articles (REQ-009).

Reachable from the HTMX UI (`web/routes.py`) only — there is no MCP surface
for this operation (NFR-001). The function does **not** route through
`state_machine.transition` because a delete is not a status transition; see
ALT-001 in `plan/feature-pending-delete-ui-1.md`.
"""

from __future__ import annotations

import logging

from loose_feeds.domain.components import Components
from loose_feeds.store.sqlite import (
    ArticleNotFoundError as ArticleNotFoundError,
)
from loose_feeds.store.sqlite import (
    WrongStatusForDeleteError as WrongStatusForDeleteError,
)

DELETED_FROM_PENDING_REASON = "deleted from /pending UI"
"""Fixed exclusion reason written by the delete path (REQ-010).

Public so tests can assert on it without string-duplication. English-keyed
so it is greppable in logs and DB dumps.
"""

logger = logging.getLogger(__name__)


class OrphanVectorError(Exception):
    """Raised when `vector.delete` fails after the SQLite transaction committed.

    Surfaces the NFR-002 partial-failure contract: from the operator's view
    the row is deleted (SQLite is authoritative for article existence per
    PAT-101), but a LanceDB row with no SQLite counterpart now exists.

    The startup orphan check ([`startup.warn_on_orphan_pending`]) walks the
    *reverse* direction (SQLite pending row with no LanceDB content); it does
    NOT detect the orphan this exception describes. A bidirectional sweep is
    a deferred follow-up (RISK-002 in the plan), so until that ships, the
    route handler must surface the partial failure to the operator at click
    time — the log alone is not a sufficient signal.
    """

    def __init__(self, article_id: str) -> None:
        super().__init__(f"orphan vector left for article {article_id!r}")
        self.article_id = article_id


def delete_pending_article(components: Components, article_id: str) -> None:
    """Logically delete a `pending` article and exclude its canonical URL.

    Order of operations (NFR-002):
    1. One atomic SQLite transaction inside `MetadataStore.delete_pending_article`
       does the status check, the `excluded_urls` upsert, the
       `failed_entries` cleanup, the `history` delete, and the `articles`
       delete. Raises `ArticleNotFoundError` / `IllegalTransitionError`
       before any destructive write — both with the exclusion insert rolled
       back.
    2. LanceDB row delete. If this raises, the SQLite delete already
       committed: the operator's "row is deleted" contract holds, the URL
       is excluded going forward, and we surface `OrphanVectorError` so the
       caller can map it to 200 with a WARNING log (RISK-002).

    The single-transaction property of step 1 is what closes the
    resurrection window (RISK-101) — an ingest worker reading concurrently
    either sees the pre-state (article exists -> DUPLICATE) or the
    post-state (article gone, URL excluded -> EXCLUDED), never the
    gap-state in between.
    """
    components.meta.delete_pending_article(article_id, DELETED_FROM_PENDING_REASON)
    try:
        components.vector.delete(article_id)
    except Exception as exc:
        logger.warning(
            "vector delete failed after SQLite delete committed; orphan vector for %s: %s",
            article_id,
            exc,
        )
        raise OrphanVectorError(article_id) from exc

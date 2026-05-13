"""Operator-facing domain functions for the ingest failure lifecycle.

Shared by the HTTP API (`api/routes_failures.py`) and the HTMX UI
(`web/routes.py`) so both surfaces stay free of duplication (GUD-001, PAT-002).
These functions own the cross-table invariants — most importantly,
`exclude_url` clears any `failed_entries` row for the same canonical URL so
the two tables never both reference the same URL (excluded supersedes
failed).
"""

from loose_feeds.domain.components import Components
from loose_feeds.domain.url import canonicalize
from loose_feeds.store.sqlite import ExclusionRecord, FailureRecord


def list_failure_records(components: Components) -> list[FailureRecord]:
    return components.meta.list_failures()


def list_exclusion_records(components: Components) -> list[ExclusionRecord]:
    return components.meta.list_exclusions()


def retry_failure(canonical_url: str, components: Components) -> None:
    """Operator-initiated retry: clear the `failed_entries` row so the next
    scheduler tick processes the URL normally. Idempotent — clearing a row
    that does not exist is a no-op.
    """
    components.meta.clear_failure(canonicalize(canonical_url))


def exclude_url(canonical_url: str, reason: str, components: Components) -> None:
    """Mark a URL as permanently excluded (REQ-410).

    Clears any colocated `failed_entries` row so the two tables are mutually
    exclusive — `is_excluded` short-circuits before the backoff check anyway,
    but leaving a stale failed-entries row would only confuse the audit
    surface.
    """
    canon = canonicalize(canonical_url)
    components.meta.add_exclusion(canon, reason)
    components.meta.clear_failure(canon)


def unexclude_url(canonical_url: str, components: Components) -> None:
    """Lift an exclusion. Idempotent."""
    components.meta.remove_exclusion(canonicalize(canonical_url))

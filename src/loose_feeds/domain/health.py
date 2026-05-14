"""Per-site fetch / ingest health computation.

Centralized so the web route, any future MCP exposure, and any future API
endpoint consume one function rather than duplicating the threshold logic
in templates or per-surface handlers (PAT-001 spirit).

Threshold constants live here as module-level values. Per-site override via
`sites.toml` is out of scope for v1; when Phase 2 time-decay lands, the
staleness formula gains a `k * half_life_seconds` term with
`STALE_THRESHOLD_SECONDS` as the fallback.

`consecutive_failures` counts upstream fetch failures only (HTTP / DNS /
TLS / parse). Per-article extraction failures are tracked separately in
`failed_entries` and surfaced on `/failures`; the empty-extraction alarm
(ALT-604) is a deferred, symmetric per-site signal — when it lands it
will add a counter column, not redefine this one.
"""

from __future__ import annotations

from typing import Literal

from loose_feeds.store.sqlite import FeedState

FeedHealth = Literal["healthy", "stale", "dead", "unfetched"]

DEAD_THRESHOLD_FAILURES: int = 3
STALE_THRESHOLD_SECONDS: int = 14 * 86400


def compute_health(state: FeedState | None, now: int) -> FeedHealth:
    """Map a `feeds` row to a single badge state.

    Priority order (REQ-605): unfetched > dead > stale > healthy. `Dead`
    wins over `stale` because a feed in dead-fetch state cannot deliver
    new articles by definition; surfacing both is noise.
    """
    if state is None:
        return "unfetched"
    if state.consecutive_failures >= DEAD_THRESHOLD_FAILURES:
        return "dead"
    if (
        state.last_new_article_at is not None
        and now - state.last_new_article_at > STALE_THRESHOLD_SECONDS
    ):
        return "stale"
    return "healthy"

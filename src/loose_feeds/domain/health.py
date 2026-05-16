"""Per-site fetch / ingest health computation.

Centralized so the web route, any future MCP exposure, and any future API
endpoint consume one function rather than duplicating the threshold logic
in templates or per-surface handlers (PAT-001 spirit).

Threshold constants live here as module-level values. Per-site override via
`sites.toml` is out of scope for v1; when Phase 2 time-decay lands, the
staleness formula gains a `k * half_life_seconds` term with
`STALE_THRESHOLD_SECONDS` as the fallback.

Two counters feed this function:

- `consecutive_failures` counts upstream fetch failures (HTTP / DNS / TLS /
  parse). `dead` derives from it.
- `consecutive_empty_passes` counts 200-with-zero-parsed-entries
  observations. `empty` derives from it. This is the soft-error signal for
  feeds that respond cleanly but deliver no items — e.g., a Hugo / Jekyll
  template change that empties `index.xml`. A 304 does NOT advance the
  counter (the cached body is still authoritative).

Per-article extraction failures are tracked separately in `failed_entries`
and surfaced on `/failures`; they do not influence this badge.
"""

from __future__ import annotations

from typing import Literal

from loose_feeds.store.sqlite import FeedState

FeedHealth = Literal["healthy", "stale", "dead", "empty", "unfetched"]

DEAD_THRESHOLD_FAILURES: int = 3
# Two consecutive empty observations, not three. The debounce only needs to
# absorb a single mid-deploy fetch that lands on a transiently-empty index
# (a known Hugo / Jekyll publish-pipeline pattern). A third tick of latency
# before the badge lights up costs the operator a full ingest interval of
# signal without buying meaningful additional certainty.
EMPTY_THRESHOLD_PASSES: int = 2
STALE_THRESHOLD_SECONDS: int = 14 * 86400


def compute_health(state: FeedState | None, now: int) -> FeedHealth:
    """Map a `feeds` row to a single badge state.

    Priority order: unfetched > dead > empty > stale > healthy. `dead`
    outranks `empty` because a feed in dead-fetch state cannot deliver new
    articles regardless of what the previous body looked like. `empty`
    outranks `stale` because "the source is returning zero items right now"
    is a sharper, faster-to-act signal than "no new article in N days" —
    and a feed that's empty for long enough will also be stale, so
    showing the stricter category first is more actionable.
    """
    if state is None:
        return "unfetched"
    if state.consecutive_failures >= DEAD_THRESHOLD_FAILURES:
        return "dead"
    if state.consecutive_empty_passes >= EMPTY_THRESHOLD_PASSES:
        return "empty"
    if (
        state.last_new_article_at is not None
        and now - state.last_new_article_at > STALE_THRESHOLD_SECONDS
    ):
        return "stale"
    return "healthy"

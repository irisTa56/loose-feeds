"""Tests for the site-health decision tree."""

from __future__ import annotations

from loose_feeds.domain.health import (
    DEAD_THRESHOLD_FAILURES,
    EMPTY_THRESHOLD_PASSES,
    STALE_THRESHOLD_SECONDS,
    compute_health,
)
from loose_feeds.store.sqlite import FeedState


def _state(**overrides: object) -> FeedState:
    base: dict[str, object] = {
        "site_id": "s1",
        "etag": None,
        "last_modified": None,
        "last_fetched_at": None,
        "last_success_at": None,
        "consecutive_failures": 0,
        "last_entry_published_at": None,
        "last_new_article_at": None,
    }
    base.update(overrides)
    return FeedState(**base)  # type: ignore[arg-type]


def test_unfetched_when_no_row() -> None:
    assert compute_health(None, now=1000) == "unfetched"


def test_healthy_default_state() -> None:
    assert compute_health(_state(), now=1000) == "healthy"


def test_dead_at_threshold() -> None:
    assert compute_health(_state(consecutive_failures=DEAD_THRESHOLD_FAILURES), now=1000) == "dead"


def test_not_dead_just_below_threshold() -> None:
    assert (
        compute_health(_state(consecutive_failures=DEAD_THRESHOLD_FAILURES - 1), now=1000)
        == "healthy"
    )


def test_stale_when_just_past_threshold() -> None:
    now = 10_000_000
    state = _state(last_new_article_at=now - STALE_THRESHOLD_SECONDS - 1)
    assert compute_health(state, now=now) == "stale"


def test_not_stale_at_exact_threshold() -> None:
    """REQ-605 uses strict inequality: equal is still healthy."""
    now = 10_000_000
    state = _state(last_new_article_at=now - STALE_THRESHOLD_SECONDS)
    assert compute_health(state, now=now) == "healthy"


def test_dead_wins_over_stale() -> None:
    now = 10_000_000
    state = _state(
        consecutive_failures=DEAD_THRESHOLD_FAILURES,
        last_new_article_at=now - STALE_THRESHOLD_SECONDS - 1,
    )
    assert compute_health(state, now=now) == "dead"


def test_no_new_article_timestamp_is_healthy_not_stale() -> None:
    """A row with success but no NEW yet should not flag stale."""
    assert compute_health(_state(last_success_at=100), now=200) == "healthy"


def test_empty_at_threshold() -> None:
    """At `EMPTY_THRESHOLD_PASSES` consecutive 200-with-no-entries the badge
    flips to `empty`. This is the soft-error mode (server says fine, feed
    body says no items)."""
    assert (
        compute_health(_state(consecutive_empty_passes=EMPTY_THRESHOLD_PASSES), now=1000) == "empty"
    )


def test_not_empty_just_below_threshold() -> None:
    """One empty pass is debounce, not alarm."""
    assert (
        compute_health(_state(consecutive_empty_passes=EMPTY_THRESHOLD_PASSES - 1), now=1000)
        == "healthy"
    )


def test_dead_wins_over_empty() -> None:
    """A feed in dead-fetch state cannot deliver entries regardless of the
    previous body's shape — surfacing both badges would be noise."""
    state = _state(
        consecutive_failures=DEAD_THRESHOLD_FAILURES,
        consecutive_empty_passes=EMPTY_THRESHOLD_PASSES,
    )
    assert compute_health(state, now=1000) == "dead"


def test_empty_fires_for_brand_new_feed_with_no_articles_yet() -> None:
    """A freshly-registered feed (`last_success_at` set, `last_new_article_at
    is None`) that returns empty twice in a row should trip `empty`. Without
    this signal a feed that has been broken from day one would sit as
    `healthy` indefinitely — the staleness branch is guarded by
    `last_new_article_at is not None` and never fires."""
    now = 10_000_000
    state = _state(
        last_success_at=now,
        last_new_article_at=None,
        consecutive_empty_passes=EMPTY_THRESHOLD_PASSES,
    )
    assert compute_health(state, now=now) == "empty"


def test_empty_wins_over_stale() -> None:
    """`empty` is sharper than `stale`: it says "the source is returning zero
    items right now", which the operator can act on faster than the 14-day
    no-new-article signal. A feed empty for long enough also goes stale, so
    showing the stricter category first is more actionable."""
    now = 10_000_000
    state = _state(
        consecutive_empty_passes=EMPTY_THRESHOLD_PASSES,
        last_new_article_at=now - STALE_THRESHOLD_SECONDS - 1,
    )
    assert compute_health(state, now=now) == "empty"

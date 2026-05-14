"""Tests for the site-health decision tree."""

from __future__ import annotations

from loose_feeds.domain.health import (
    DEAD_THRESHOLD_FAILURES,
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

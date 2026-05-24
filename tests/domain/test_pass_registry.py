import threading
from unittest.mock import patch

import pytest

from loose_feeds.domain.pass_registry import (
    PassParameterMismatchError,
    PassRegistry,
    UnknownPassError,
)


def _start(
    registry: PassRegistry,
    *,
    since: int | None = None,
    strategy: str = "none",
    mode: str = "recommendation",
) -> str:
    return registry.start_pass(since=since, prefilter_strategy=strategy, mode=mode)


def _seen(
    registry: PassRegistry,
    pid: str,
    *,
    since: int | None = None,
    strategy: str = "none",
    mode: str = "recommendation",
) -> frozenset[str]:
    return registry.seen(pid, since=since, prefilter_strategy=strategy, mode=mode)


def test_start_pass_returns_unique_lowercase_hex_ids() -> None:
    registry = PassRegistry()
    a = _start(registry)
    b = _start(registry)
    assert a != b
    assert len(a) == 32 and len(b) == 32
    # `uuid4().hex` is lowercase by construction; the MCP boundary's regex
    # is `[0-9a-f]{32}` so any drift toward uppercase here would break
    # cursor round-trips silently.
    assert a.islower() and b.islower()
    assert all(c in "0123456789abcdef" for c in a + b)


def test_seen_on_fresh_pass_is_empty_frozenset() -> None:
    registry = PassRegistry()
    pid = _start(registry)
    snap = _seen(registry, pid)
    assert snap == frozenset()
    assert isinstance(snap, frozenset)  # snapshot, not the live set


def test_seen_returns_snapshot_not_live_set() -> None:
    """Mutating the post-`extend` snapshot must not affect a later read."""
    registry = PassRegistry()
    pid = _start(registry)
    registry.extend(pid, ["a" * 32])
    snap = _seen(registry, pid)
    # Snapshot is immutable (frozenset), but more importantly a *separate*
    # registry mutation must not be visible in the previously taken snap.
    registry.extend(pid, ["b" * 32])
    assert snap == frozenset({"a" * 32})
    assert _seen(registry, pid) == frozenset({"a" * 32, "b" * 32})


def test_extend_accumulates_idempotently() -> None:
    registry = PassRegistry()
    pid = _start(registry)
    registry.extend(pid, ["a" * 32, "b" * 32])
    registry.extend(pid, ["b" * 32, "c" * 32])
    registry.extend(pid, [])  # no-op extend is legal (REQ-1604)
    assert _seen(registry, pid) == {"a" * 32, "b" * 32, "c" * 32}


def test_seen_unknown_pass_raises_unknown_error() -> None:
    registry = PassRegistry()
    with pytest.raises(UnknownPassError):
        _seen(registry, "deadbeef" * 4)


def test_extend_unknown_pass_raises_unknown_error() -> None:
    registry = PassRegistry()
    with pytest.raises(UnknownPassError):
        registry.extend("deadbeef" * 4, ["a" * 32])


def test_unknown_pass_error_is_value_error() -> None:
    """The MCP boundary's `except ValueError` mapping relies on this."""
    assert issubclass(UnknownPassError, ValueError)
    assert issubclass(PassParameterMismatchError, ValueError)


def test_seen_with_mismatched_since_raises() -> None:
    """REQ-1608 drain proof requires pinned `since` across pages."""
    registry = PassRegistry()
    pid = registry.start_pass(since=100, prefilter_strategy="none", mode="recommendation")
    with pytest.raises(PassParameterMismatchError, match="since"):
        registry.seen(pid, since=200, prefilter_strategy="none", mode="recommendation")


def test_seen_with_mismatched_strategy_raises() -> None:
    """Switching strategies mid-pass mixes incomparable candidate pools."""
    registry = PassRegistry()
    pid = registry.start_pass(since=None, prefilter_strategy="none", mode="recommendation")
    with pytest.raises(PassParameterMismatchError, match="prefilter_strategy"):
        registry.seen(pid, since=None, prefilter_strategy="vector_topk", mode="recommendation")


def test_seen_with_mismatched_mode_raises() -> None:
    """REQ-203: `mode` is pinned per pass alongside `since` / strategy."""
    registry = PassRegistry()
    pid = registry.start_pass(since=None, prefilter_strategy="none", mode="recommendation")
    with pytest.raises(PassParameterMismatchError, match="mode"):
        registry.seen(pid, since=None, prefilter_strategy="none", mode="interpretation")


def test_drop_removes_entry_and_subsequent_seen_raises_unknown() -> None:
    registry = PassRegistry()
    pid = _start(registry)
    registry.extend(pid, ["a" * 32])
    assert registry.active_pass_count() == 1
    registry.drop(pid)
    assert registry.active_pass_count() == 0
    with pytest.raises(UnknownPassError):
        _seen(registry, pid)


def test_drop_unknown_id_is_noop() -> None:
    """`drop` is called on the drain path even for empty / never-extended
    passes, so it must tolerate a stale id without raising."""
    registry = PassRegistry()
    registry.drop("deadbeef" * 4)  # no raise
    assert registry.active_pass_count() == 0


def test_fork_detection_raises_runtime_error_on_pid_change() -> None:
    """CON-1604: a forked child must fail loud on first registry touch.

    We simulate fork by mutating the recorded owner pid — the real fork
    cannot run inside the test harness without disrupting pytest.
    """
    registry = PassRegistry()
    pid = _start(registry)
    # Simulate a fork: `os.getpid()` now returns a value other than the
    # one stamped at construction.
    with patch("loose_feeds.domain.pass_registry.os.getpid", return_value=registry._owner_pid + 1):
        for op in (
            lambda: registry.start_pass(
                since=None, prefilter_strategy="none", mode="recommendation"
            ),
            lambda: registry.seen(
                pid, since=None, prefilter_strategy="none", mode="recommendation"
            ),
            lambda: registry.extend(pid, ["a" * 32]),
            lambda: registry.drop(pid),
        ):
            with pytest.raises(RuntimeError, match="CON-1604"):
                op()


def test_concurrent_extend_does_not_raise_or_drop_ids() -> None:
    """Threading lock must serialize `extend` so no `set changed size
    during iteration` or lost-update fires under concurrent calls.

    FastMCP dispatches sync `@mcp.tool` defs on Starlette's threadpool, so
    two overlapping `list_pending_articles` calls can hit `extend` and
    `seen` concurrently on the same `pass_id`. The existing centroid /
    anchors caches in `Components` are guarded by `threading.Lock` for
    the same reason; PassRegistry must match that contract.
    """
    registry = PassRegistry()
    pid = _start(registry)

    # 8 threads × 200 extends with disjoint id ranges. After all threads
    # finish the union must be exactly the expected 1600 ids — any lost
    # update or iteration-collision exception would surface here.
    def worker(start: int) -> None:
        for i in range(start, start + 200):
            registry.extend(pid, [f"{i:032x}"])
            # Read concurrently with other writers via the snapshot path.
            snap = registry.seen(pid, since=None, prefilter_strategy="none", mode="recommendation")
            assert f"{i:032x}" in snap

    threads = [threading.Thread(target=worker, args=(t * 1000,)) for t in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    snap = registry.seen(pid, since=None, prefilter_strategy="none", mode="recommendation")
    assert len(snap) == 8 * 200

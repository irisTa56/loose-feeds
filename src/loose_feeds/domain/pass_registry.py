"""In-process per-pass seen-id registry for `list_pending_articles` (REQ-1602).

The recommender's pagination loop relies on a server-issued opaque `cursor`
(`pass_id`) so it does not have to carry a growing hex-id array across calls.
Each cursor names an entry here whose value is `(since, prefilter_strategy,
seen_ids)`. The MCP `list_pending_articles_impl` translates `cursor` to a
seen-set snapshot, threads it into `prefilter_vector_topk(exclude_ids=...)`
(the internal primitive is preserved unchanged — REQ-1603), then registers
the call's returned ids back into the live set before responding. On drain
(`response["cursor"] == ""`) the entry is dropped so a long-running process
does not leak `pass_id`s.

State lifetime is the `Components` instance lifetime — in production this
equals the process lifetime (CON-1600). There is no TTL or LRU cap
(CON-1601); empty-drain `drop` plus process restart bound the footprint.

## Concurrency

`Components` is shared across the FastAPI request thread, the APScheduler
ingest thread, and (because sync `@mcp.tool` defs are dispatched to
Starlette's thread-pool) one thread per concurrent MCP call. Two overlapping
calls on the same `pass_id` could race on `set.update` / iteration without
guarding, mirroring the rationale for the existing `centroid_lock` /
`_anchors_lock` in `Components`. All registry operations are therefore
guarded by `self._lock` and `seen()` returns a `frozenset` snapshot so the
prefilter's `for aid in exclude_ids` loop cannot collide with a concurrent
`extend`.

## Fork detection (CON-1604)

`PassRegistry` records `os.getpid()` at construction and refuses every
operation if the current PID differs. This catches the `gunicorn --preload`
and `uvicorn --workers N` fork-based deploys regardless of how the app was
launched — the env-var check at the console-script entrypoint cannot, since
`uvicorn.run(app, ...)` ignores `WEB_CONCURRENCY` when given an app object
rather than an import string. The check fires loud on the first call after
fork, which is the correctness boundary CON-1604 actually cares about.
"""

from __future__ import annotations

import os
import threading
import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field


class UnknownPassError(ValueError):
    """Raised when a cursor names a `pass_id` not registered in this process.

    Subclasses `ValueError` so the MCP boundary's existing `ValueError`
    mapping (recommender translates to a retry with `cursor=""`) catches it
    without a separate `except` clause.
    """


class PassParameterMismatchError(ValueError):
    """Raised when a cursor's pinned `since` / `prefilter_strategy` differ
    from the values supplied on a continuation call.

    The drain-signal proof (REQ-1608) assumes both parameters stay constant
    across pages of a pass — a shrinking `since` could surface
    `len(items) == 0` while items outside the new window still exist; a
    changed `prefilter_strategy` mixes incomparable candidate pools. We
    refuse rather than silently continue so the recommender restarts the
    pass with `cursor=""`.
    """


@dataclass
class _PassEntry:
    # `mode` has no default — callers MUST pass it explicitly so a buggy
    # caller-side default cannot spuriously match against the impl-side
    # `"recommendation"` default (REQ-203).
    mode: str
    seen: set[str] = field(default_factory=set)
    since: int | None = None
    prefilter_strategy: str = ""


class PassRegistry:
    def __init__(self) -> None:
        self._entries: dict[str, _PassEntry] = {}
        self._lock = threading.Lock()
        self._owner_pid = os.getpid()

    def _check_owner_pid(self) -> None:
        """Fail loud if a fork-based deploy split this registry across PIDs.

        Each forked child inherits the parent's `_entries` (CoW) and `_lock`
        (broken under fork on POSIX), so silently continuing would corrupt
        state on the first concurrent call. The `RuntimeError` carries
        CON-1604 so an operator finds the architectural constraint in the
        message rather than chasing a generic "pagination broken" symptom.
        """
        if os.getpid() != self._owner_pid:
            raise RuntimeError(
                "PassRegistry detected fork across process boundary "
                "(CON-1604: loose-feeds requires single-process operation; "
                "multi-worker deploys silently break list_pending_articles "
                "pagination)."
            )

    def start_pass(self, *, since: int | None, prefilter_strategy: str, mode: str) -> str:
        """Mint a fresh `pass_id` pinned to the call's `since` / strategy / mode."""
        with self._lock:
            self._check_owner_pid()
            pass_id = uuid.uuid4().hex
            self._entries[pass_id] = _PassEntry(
                mode=mode, since=since, prefilter_strategy=prefilter_strategy
            )
            return pass_id

    def seen(
        self,
        pass_id: str,
        *,
        since: int | None,
        prefilter_strategy: str,
        mode: str,
    ) -> frozenset[str]:
        """Return a snapshot of the seen-set after verifying pinned params.

        Snapshot (frozenset) rather than live set so the prefilter's
        iteration cannot collide with a concurrent `extend` on the same
        pass.
        """
        with self._lock:
            self._check_owner_pid()
            try:
                entry = self._entries[pass_id]
            except KeyError as exc:
                raise UnknownPassError(f"unknown pass_id={pass_id!r}") from exc
            if entry.since != since:
                raise PassParameterMismatchError(
                    f"cursor pinned `since`={entry.since!r}, got {since!r}"
                )
            if entry.prefilter_strategy != prefilter_strategy:
                raise PassParameterMismatchError(
                    f"cursor pinned `prefilter_strategy`="
                    f"{entry.prefilter_strategy!r}, got {prefilter_strategy!r}"
                )
            if entry.mode != mode:
                raise PassParameterMismatchError(
                    f"cursor pinned `mode`={entry.mode!r}, got {mode!r}"
                )
            return frozenset(entry.seen)

    def extend(self, pass_id: str, ids: Iterable[str]) -> None:
        """Add `ids` to the seen-set for `pass_id`.

        A zero-element `ids` is accepted (no-op extend) so the registered
        pass stays valid through an empty-response call (REQ-1604).
        """
        with self._lock:
            self._check_owner_pid()
            try:
                self._entries[pass_id].seen.update(ids)
            except KeyError as exc:
                raise UnknownPassError(f"unknown pass_id={pass_id!r}") from exc

    def drop(self, pass_id: str) -> None:
        """Remove a finished pass entry. No-op on unknown id.

        Called when the impl emits `cursor=""` (drained). Without this every
        empty-pool start-call would leak one entry for the lifetime of the
        process — bounded but unbounded over uptime (RISK-1600).
        """
        with self._lock:
            self._check_owner_pid()
            self._entries.pop(pass_id, None)

    def active_pass_count(self) -> int:
        """Diagnostic helper. Used in tests to assert `drop` actually runs."""
        with self._lock:
            return len(self._entries)

from __future__ import annotations

import asyncio
import logging
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING

import httpx
import numpy as np

from loose_feeds.domain.pass_registry import PassRegistry
from loose_feeds.embed.base import Embedder
from loose_feeds.store.sqlite import MetadataStore
from loose_feeds.store.vector import VectorStore

if TYPE_CHECKING:
    from loose_feeds.domain.prefilter import CentroidPayload
    from loose_feeds.ingest.browser import BrowserBundle
    from loose_feeds.store.sqlite import Anchor

logger = logging.getLogger(__name__)

# Filename for the persisted Playwright `storage_state` blob inside
# `data_dir`. Centralized here so `ensure_browser` and `close` cannot drift
# from each other or from the ops-doc reference (NFR-903 / TASK-926).
_BROWSER_STATE_FILENAME = "browser_state.json"


def _is_driver_already_closed(exc: BaseException) -> bool:
    """True iff *exc* indicates the Playwright driver / browser is already gone.

    Two shapes seen in practice during signal-triggered shutdown:

    - `Exception("Connection closed while reading from the driver")`
      raised by `playwright._impl._transport` when the driver
      subprocess died before our cleanup ran.
    - `TargetClosedError("Target page, context or browser has been
      closed")` when the resource we are addressing is already torn
      down.

    Matched by message substring rather than `isinstance` against
    `TargetClosedError` because the transport-layer case is a bare
    `Exception`, and importing `TargetClosedError` here would defeat
    the lazy-Playwright-import contract maintained by `ensure_browser`.
    """
    msg = str(exc)
    return "Connection closed" in msg or "Target page, context or browser has been closed" in msg


async def _safe_browser_cleanup(coro, *, action: str) -> None:  # noqa: ANN001
    """Await *coro* swallowing exceptions; log driver-closed at DEBUG, other failures at WARNING.

    Each cleanup step in `Components.close` runs through this helper so
    one failure never skips the others, and so signal-shutdown noise
    (the driver receiving the same SIGTERM we did via the process
    group and dying before us) doesn't masquerade as an actionable
    error in stderr. Genuine cleanup failures (disk full, permission
    denied) still surface at WARNING — never ERROR, because there is
    no caller-side action that could recover.
    """
    try:
        await coro
    except Exception as exc:  # noqa: BLE001
        if _is_driver_already_closed(exc):
            logger.debug("browser cleanup: skipped %s (driver already closed)", action)
        else:
            logger.warning(
                "browser cleanup: failed to %s: %s: %s",
                action,
                type(exc).__name__,
                exc,
            )


@dataclass
class Components:
    """Runtime components shared across HTTP, MCP, and scheduled jobs.

    Bundling these into one object avoids repeating four kwargs at every call
    site (HTTP routes, MCP tools, ingest pipeline) and keeps the "what does
    domain logic need" answer in a single place.

    Also owns two lazy in-memory caches (centroid, anchors) used by
    `domain/prefilter.py`. Both are guarded by `threading.Lock` covering the
    read-check / compute / write-back sequence — `Components` is shared
    across the APScheduler ingest thread and FastAPI request handlers, and a
    state-transition invalidate landing mid-compute would otherwise overwrite
    a stale recomputation. Caches do NOT persist across process restarts
    (CON-704); recomputation on next access is cheap.
    """

    meta: MetadataStore
    vector: VectorStore
    embedder: Embedder
    http_client: httpx.AsyncClient
    sites_toml_path: Path | None = None
    # `data_dir` is the same Path the surrounding stores were built against
    # (`meta` lives at `data_dir / loose-feeds.db`, etc.). Captured here so
    # `ensure_browser` can locate `browser_state.json` without needing the
    # full `AppSettings`. Optional because tests routinely build a
    # `Components` from fakes that have no on-disk home — `ensure_browser`
    # raises if it is unset, so the only path that needs it is the live
    # browser launch.
    data_dir: Path | None = None

    _centroid_payload: CentroidPayload | None = field(default=None, init=False, repr=False)
    _centroid_loaded: bool = field(default=False, init=False, repr=False)
    _anchors: list[tuple[Anchor, list[float]]] | None = field(default=None, init=False, repr=False)
    _centroid_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    _anchors_lock: threading.Lock = field(default_factory=threading.Lock, init=False, repr=False)
    # REQ-1602: per-pass seen-id registry for the `list_pending_articles`
    # cursor model. Shares lifetime with the rest of `Components` (CON-1600);
    # process restart drops it, the recommender retries with `cursor=""`.
    pass_registry: PassRegistry = field(default_factory=PassRegistry, repr=False)
    # REQ-905: lazy Playwright bundle. `None` until `ensure_browser` is
    # called the first time. Stays `None` for the lifetime of the process
    # if no `requires_browser=True` site ever fires (NFR-901).
    _browser: BrowserBundle | None = field(default=None, init=False, repr=False)
    # `asyncio.Lock` rather than `threading.Lock` because every caller of
    # `ensure_browser` is on the FastAPI / scheduler event loop — the
    # ingest pipeline is fully async and the dispatch points all `await`.
    # The centroid / anchors locks above are `threading.Lock` only because
    # the prefilter is called synchronously from MCP tools that run on a
    # different thread; the browser path has no such caller.
    _browser_lock: asyncio.Lock = field(default_factory=asyncio.Lock, init=False, repr=False)

    def get_centroid(self) -> CentroidPayload:
        """Return the cached centroid payload, computing on first call.

        The payload's `mode` field communicates cold-start gradation:
        `fallback_history` (below `HISTORY_THRESHOLD` — caller treats as
        unfiltered pending), `single` (single-mean centroid), or `clusters`
        (multi-modal k-means).
        """
        # Local import to avoid circular: prefilter imports Components.
        from loose_feeds.domain.prefilter import _compute_centroid_payload

        with self._centroid_lock:
            if not self._centroid_loaded:
                self._centroid_payload = _compute_centroid_payload(self)
                self._centroid_loaded = True
            # `_compute_centroid_payload` always returns a CentroidPayload;
            # the `| None` covers only the pre-load state, which the
            # `_centroid_loaded` flag has just cleared.
            assert self._centroid_payload is not None
            return self._centroid_payload

    def invalidate_centroid_cache(self) -> None:
        with self._centroid_lock:
            self._centroid_payload = None
            self._centroid_loaded = False

    def get_anchors(self) -> list[tuple[Anchor, list[float]]]:
        """Return the cached `(Anchor, vector)` list, loading on first call.

        Raises `RuntimeError` at load time if any persisted anchor row has
        an `embedding_dim` that disagrees with the live embedder's `dim`
        (RISK-702). The HTTP `create_app` lifespan calls this eagerly so the
        mismatch surfaces at startup rather than the first MCP call.
        """
        with self._anchors_lock:
            if self._anchors is None:
                rows = self.meta.list_anchors()
                loaded: list[tuple[Anchor, list[float]]] = []
                for a in rows:
                    if a.embedding_dim != self.embedder.dim:
                        raise RuntimeError(
                            f"anchor id={a.id} text={a.text!r} embedding_dim="
                            f"{a.embedding_dim} does not match embedder dim="
                            f"{self.embedder.dim}. Re-add anchors after an "
                            f"embedder change (RISK-702)."
                        )
                    vec = np.frombuffer(a.embedding, dtype=np.float32).tolist()
                    loaded.append((a, vec))
                self._anchors = loaded
            return self._anchors

    def invalidate_anchor_cache(self) -> None:
        with self._anchors_lock:
            self._anchors = None

    async def ensure_browser(self) -> BrowserBundle:
        """Return the live `BrowserBundle`, launching Playwright on first call.

        Implements REQ-905. The double-checked pattern (no-lock fast path,
        then lock + re-check) avoids the cost of acquiring the lock on
        every dispatch while still preventing two concurrent first-calls
        from launching two Chromium processes. The second check inside
        the lock is load-bearing — without it the second waiter would
        overwrite the bundle the first waiter just built.

        Layering note: this method is the one place where `domain/`
        imports from `ingest/` at runtime (the lazy import below). The
        usual rule is the reverse (ingest depends on domain primitives).
        The exception is acceptable here because (a) the import is
        lazy, so the module-level dependency graph stays domain →
        nothing; (b) `BrowserBundle` is a passive data container with
        no framework coupling — the kind of object that could live in
        either layer; (c) REQ-905 explicitly puts the lifecycle hook
        on `Components` so a future refactor that moves `BrowserBundle`
        into `domain/` is fine but not required to satisfy the
        architectural rule today.
        """
        if self._browser is not None:
            return self._browser
        async with self._browser_lock:
            if self._browser is not None:
                return self._browser
            if self.data_dir is None:
                raise RuntimeError(
                    "Components.ensure_browser requires data_dir to be set "
                    "(needed for browser_state.json persistence per NFR-903)"
                )
            # Local import: keeps the Playwright dependency strictly
            # opt-in. A `Components` instance whose `requires_browser`
            # sites all stay unflagged never executes this import, so
            # `mise run pre-commit` on a machine without the `browser`
            # extra installed still passes (CON-903 / NFR-901).
            from playwright.async_api import async_playwright

            from loose_feeds.ingest.browser import (
                BrowserBundle,
                _install_route_guard,
                compute_allowed_hosts,
            )

            state_path = self.data_dir / _BROWSER_STATE_FILENAME
            playwright = await async_playwright().start()
            browser = await playwright.chromium.launch()
            # `storage_state=` accepts a path that may not exist on first
            # run — Playwright treats absence as "start with empty state",
            # which is exactly the cold-boot semantics we want. On
            # subsequent boots the persisted cf_clearance cookies are
            # loaded automatically (NFR-903).
            #
            # `user_agent=` is load-bearing for the Cloudflare-challenged
            # case. Playwright's default UA contains `HeadlessChrome/<ver>`
            # which Cloudflare's first-line bot check pattern-matches on
            # to serve a challenge that headless Chromium cannot solve
            # (no `cf_clearance` cookie is ever set, ingest stalls at the
            # page load timeout). Stripping the `Headless` marker makes
            # Cloudflare skip the challenge entirely. We construct the UA
            # from `browser.version` so it stays in sync with whatever
            # Chromium Playwright bundles; hard-coding would silently
            # drift toward re-detection as the version ages. macOS
            # platform string is fixed per CON-902 (Linux deployment is
            # out of scope). See REQ-901 for the motivating site class.
            context = await browser.new_context(
                storage_state=str(state_path) if state_path.exists() else None,
                user_agent=(
                    f"Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                    f"AppleWebKit/537.36 (KHTML, like Gecko) "
                    f"Chrome/{browser.version} Safari/537.36"
                ),
            )
            bundle = BrowserBundle(
                playwright=playwright,
                browser=browser,
                context=context,
                storage_state_path=state_path,
                allowed_hosts=compute_allowed_hosts(self.sites_toml_path),
            )
            # REQ-913 layer 2: install the per-request route guard before
            # the bundle is published, so the first `fetch_via_browser`
            # call cannot race ahead of the SSRF wiring.
            await _install_route_guard(bundle)
            self._browser = bundle
            return self._browser

    def refresh_browser_allowlist(self) -> None:
        """Re-derive `bundle.allowed_hosts` from the current `sites.toml`.

        Called after `add_site` / `delete_site` so a freshly registered
        `requires_browser=True` site is allowed by the route guard on the
        next ingest tick without a process restart. A no-op when no
        browser has been launched.
        """
        if self._browser is None:
            return
        from loose_feeds.ingest.browser import compute_allowed_hosts

        self._browser.allowed_hosts = compute_allowed_hosts(self.sites_toml_path)

    async def close(self) -> None:
        """Tear down the Playwright bundle if one was started.

        REQ-906: persists `storage_state` back to disk via
        `context.storage_state(path=...)` so anti-bot cookies survive
        across process restarts. Idempotent — calling `close` when no
        bundle was ever built (the common case for an `httpx`-only
        deployment) is a no-op.

        Only owns the browser bundle, not the other resources. The
        lifespan handler in `api/app.py` and the `main` block in
        `mcp/server.py` continue to close `http_client` / `meta` /
        `vector` directly, because those have always been closed there
        and the failure modes differ (a Playwright tear-down hang must
        not stall a sqlite close).

        Cleanup is best-effort: each step (persist state, close
        browser, stop playwright) is independently guarded. A common
        failure shape is "Connection closed while reading from the
        driver" — the Playwright driver subprocess receives the same
        SIGTERM / SIGINT we did via process-group propagation and
        terminates before our cleanup runs, so every subsequent
        method call on the bundle fails. That's benign (the resources
        we wanted to release are gone anyway) and logs at DEBUG.
        Other failures (disk full on `storage_state`, etc.) are
        actionable and log at WARNING — never let cleanup errors
        propagate, because the lifespan caller has nothing to do with
        them.
        """
        if self._browser is None:
            return
        bundle = self._browser
        # Clear the slot before awaiting so a re-entrant call (e.g. a
        # shutdown hook firing twice) cannot try to close the same
        # context twice. Pairs with the `is None` short-circuit above.
        self._browser = None

        await _safe_browser_cleanup(
            bundle.context.storage_state(path=str(bundle.storage_state_path)),
            action=f"persist browser storage_state to {bundle.storage_state_path}",
        )
        await _safe_browser_cleanup(
            bundle.browser.close(),
            action="close browser",
        )
        await _safe_browser_cleanup(
            bundle.playwright.stop(),
            action="stop playwright driver",
        )

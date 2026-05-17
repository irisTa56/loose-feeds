"""Phase 2 coverage for `ingest/browser.py` and `Components` browser lifecycle.

What is tested here:

- `require_playwright_if_needed`: matrix of (sites.toml absent / present /
  flagged) × (playwright present / missing).
- `Components.ensure_browser` / `close`: lazy init, double-checked
  idempotency under concurrent first-callers, storage_state persistence,
  no-op close when no browser was ever launched.

Real Chromium is intentionally NOT exercised — those tests are Phase 5
(TASK-925) under `@pytest.mark.integration`. The pieces touched here are
the lifecycle scaffolding, which can be driven entirely through fakes.
"""

from __future__ import annotations

import asyncio
import sys
import types
from pathlib import Path
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest

from loose_feeds.domain.components import Components
from loose_feeds.ingest.browser import (
    BROWSER_CONCURRENCY,
    MissingPlaywrightError,
    require_playwright_if_needed,
)

# --- require_playwright_if_needed -----------------------------------------


def test_require_playwright_no_sites_file(tmp_path: Path) -> None:
    """Missing `sites.toml` is the freshly-cloned-repo case (REQ-010 keeps
    the process running). The gate must short-circuit before even trying
    `import playwright`, otherwise a brand-new install would error before
    the operator has a chance to write `sites.toml`."""
    require_playwright_if_needed(tmp_path / "absent.toml")
    # `None` is the test-config code path (settings without a resolved
    # path) — must also no-op.
    require_playwright_if_needed(None)


def test_require_playwright_no_flagged_sites(tmp_path: Path) -> None:
    """A `sites.toml` that registers only httpx-routed sites must not
    require the optional extra (CON-903). Pins the cost-free path for the
    common case so a refactor cannot accidentally force every user to
    install Chromium."""
    p = tmp_path / "sites.toml"
    p.write_text(
        '[[site]]\nid = "ex"\nname = "Ex"\nfeed_url = "https://e.test/feed"\n',
        encoding="utf-8",
    )
    require_playwright_if_needed(p)


def test_require_playwright_flagged_but_missing_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-901 + CON-903: when a flagged row exists but the extra is not
    installed, the operator gets a startup error citing the install
    command rather than a confusing AttributeError at the first ingest
    tick. Simulates a missing install by patching `find_spec`."""
    p = tmp_path / "sites.toml"
    p.write_text(
        '[[site]]\nid = "ex"\nname = "Ex"\nfeed_url = "https://e.test/feed"\n'
        "requires_browser = true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "loose_feeds.ingest.browser.importlib.util.find_spec",
        lambda name: None if name == "playwright" else MagicMock(),
    )
    with pytest.raises(MissingPlaywrightError, match="ex"):
        require_playwright_if_needed(p)


def test_require_playwright_flagged_and_present_passes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counterpart to the missing-install test: when `find_spec` resolves,
    the gate is silent. Without this test the negative-only assertion
    above could regress to "always raise" and stay green."""
    p = tmp_path / "sites.toml"
    p.write_text(
        '[[site]]\nid = "ex"\nname = "Ex"\nfeed_url = "https://e.test/feed"\n'
        "requires_browser = true\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(
        "loose_feeds.ingest.browser.importlib.util.find_spec",
        lambda _name: MagicMock(),
    )
    require_playwright_if_needed(p)


# --- Components.ensure_browser / close ------------------------------------


@pytest.fixture
def components(tmp_path: Path) -> Components:
    """Components wired with MagicMock for the non-browser slots.

    The lifecycle SUT (`ensure_browser` / `close`) touches none of the
    stores or the http client, so substituting `MagicMock` keeps the test
    focused on the browser path. `data_dir` is the only field that needs
    to be real — `ensure_browser` reads `data_dir / browser_state.json`.
    """
    return Components(
        meta=MagicMock(),
        vector=MagicMock(),
        embedder=MagicMock(),
        http_client=MagicMock(),
        data_dir=tmp_path,
    )


class _FakeContext:
    """Fake `BrowserContext` capturing `storage_state(path=...)` writes
    and route-handler installations.

    Phase 3 adds the SSRF route guard, installed at `ensure_browser`
    time via `context.route("**/*", handler)`. The fake records the
    handler so a test can later invoke it to verify allowlist behavior
    without booting Chromium."""

    def __init__(self) -> None:
        self.storage_state_calls: list[str] = []
        self.routes: list[tuple[str, Any]] = []

    async def storage_state(self, *, path: str) -> dict[str, Any]:
        # Mirror the real signature: returns a dict, but `Components.close`
        # discards the value when `path=` is passed (Playwright also
        # writes to disk in that mode). Recording the call is enough.
        self.storage_state_calls.append(path)
        Path(path).write_text('{"cookies": []}', encoding="utf-8")
        return {"cookies": []}

    async def route(self, pattern: str, handler: Any) -> None:
        self.routes.append((pattern, handler))


class _FakeBrowser:
    # Mirrors `playwright.async_api.Browser.version` — a property real
    # Playwright exposes as `<chromium-version>` (e.g. "147.0.7727.15").
    # `ensure_browser` interpolates this into the User-Agent override so
    # the UA's Chrome version stays in sync with the bundled Chromium.
    version = "147.0.7727.15"

    def __init__(self, context: _FakeContext) -> None:
        self._context = context
        self.closed = False

    async def new_context(self, **kwargs: Any) -> _FakeContext:
        # The kwargs are inspected by ensure_browser's storage_state /
        # user_agent args — surfacing them lets one test assert "no
        # path passed on cold boot" vs "path passed on warm boot", and
        # the UA-strip test asserts `Headless` is absent.
        self.last_new_context_kwargs = kwargs
        return self._context

    async def close(self) -> None:
        self.closed = True


class _FakeChromium:
    def __init__(self, browser: _FakeBrowser) -> None:
        self._browser = browser
        self.launch_count = 0

    async def launch(self, **_: Any) -> _FakeBrowser:
        self.launch_count += 1
        return self._browser


class _FakePlaywright:
    def __init__(self, chromium: _FakeChromium) -> None:
        self.chromium = chromium
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[_FakePlaywright, _FakeChromium, _FakeBrowser, _FakeContext, MagicMock]:
    """Inject a fake `playwright.async_api` so `ensure_browser`'s lazy
    import resolves without a real install. Returns the handles tests
    assert against."""
    context = _FakeContext()
    browser = _FakeBrowser(context)
    chromium = _FakeChromium(browser)
    playwright = _FakePlaywright(chromium)

    pw_starter = MagicMock()
    pw_starter.start = AsyncMock(return_value=playwright)
    factory = MagicMock(return_value=pw_starter)

    fake_module = types.ModuleType("playwright.async_api")
    fake_module.async_playwright = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_module)
    # Parent package must also resolve for `from playwright.async_api ...`.
    if "playwright" not in sys.modules:
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))
    return playwright, chromium, browser, context, factory


async def test_browser_concurrency_constant_is_two() -> None:
    """REQ-907: pin the value so a refactor cannot quietly raise the
    cap. The semaphore enforcement itself is covered by Phase 5's real-
    browser test (TASK-925); here we just guard the constant."""
    assert BROWSER_CONCURRENCY == 2


async def test_close_is_no_op_when_browser_never_launched(components: Components) -> None:
    """REQ-906 idempotency: the common case (no `requires_browser` site
    ever flagged) must pay nothing on shutdown. Calling `close` twice
    must also be safe — the api/app.py lifespan and the mcp/server.py
    shutdown each call it once, but a future hook could double-invoke."""
    await components.close()
    await components.close()


async def test_ensure_browser_requires_data_dir() -> None:
    """`storage_state` lives at `data_dir/browser_state.json` (NFR-903).
    A `Components` with no `data_dir` (test fakes, mostly) cannot honor
    the persistence contract — fail explicitly rather than silently
    routing state into the cwd."""
    c = Components(
        meta=MagicMock(),
        vector=MagicMock(),
        embedder=MagicMock(),
        http_client=MagicMock(),
        data_dir=None,
    )
    with pytest.raises(RuntimeError, match="data_dir"):
        await c.ensure_browser()


async def test_ensure_browser_launches_once_under_concurrent_callers(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-905 double-checked init: two concurrent first-fetches must NOT
    launch two Chromium processes. Reproduces the race by gather()-ing
    five concurrent `ensure_browser` calls and asserting `chromium.launch`
    is called exactly once."""
    _, chromium, _, _, factory = _install_fake_playwright(monkeypatch)

    results = await asyncio.gather(*[components.ensure_browser() for _ in range(5)])

    assert factory.call_count == 1
    assert chromium.launch_count == 1
    # All callers must observe the same bundle instance, not different
    # `BrowserBundle` objects that happened to wrap the same Chromium.
    assert all(b is results[0] for b in results)


async def test_close_persists_storage_state_then_tears_down(
    components: Components, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """REQ-906: `close` must call `context.storage_state(path=...)` so
    cf_clearance cookies survive across process restarts (NFR-903), and
    must then close the browser and stop the Playwright instance. Pins
    the ordering so a future refactor that reverses it (tearing down
    before persisting) fails here."""
    playwright, _, browser, context, _ = _install_fake_playwright(monkeypatch)

    await components.ensure_browser()
    await components.close()

    expected_path = str(tmp_path / "browser_state.json")
    assert context.storage_state_calls == [expected_path]
    assert browser.closed is True
    assert playwright.stopped is True
    # Storage file actually exists on disk so the next boot's
    # `state_path.exists()` check sees it.
    assert (tmp_path / "browser_state.json").exists()


async def test_ensure_browser_loads_existing_storage_state(
    components: Components, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """NFR-903: when `browser_state.json` already exists on disk, the
    bundle must be initialized with `storage_state=<path>` so persisted
    cookies are restored. Cold boot (no file) must pass `None` instead —
    Playwright treats absence as 'start with empty state', which is the
    correct semantics for a fresh install."""
    (tmp_path / "browser_state.json").write_text('{"cookies": []}', encoding="utf-8")
    _, _, browser, _, _ = _install_fake_playwright(monkeypatch)

    await components.ensure_browser()

    assert browser.last_new_context_kwargs["storage_state"] == str(tmp_path / "browser_state.json")


async def test_ensure_browser_cold_boot_passes_no_storage_state(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Counterpart to the warm-boot test: missing `browser_state.json`
    must pass `storage_state=None`, not the path. A path that doesn't
    exist would make Playwright raise (or warn, depending on version);
    either way the cold-boot semantics live in `ensure_browser`."""
    _, _, browser, _, _ = _install_fake_playwright(monkeypatch)

    await components.ensure_browser()

    assert browser.last_new_context_kwargs["storage_state"] is None


async def test_ensure_browser_strips_headless_marker_from_ua(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """REQ-901-investigation: Playwright's default UA contains
    `HeadlessChrome/<version>`, which Cloudflare's first-line bot check
    pattern-matches on to serve an unsolvable challenge. The fix is to
    override the UA at `new_context` time so the `Headless` marker is
    gone. Verified live against `lab-brains.as-1.co.jp` — without this
    override, headless Playwright deadlocks at the 30 s `networkidle`
    timeout because `cf_clearance` is never issued.

    Pin two properties:

    1. `Headless` is NOT in the UA string (the load-bearing detail).
    2. The Chromium version from `browser.version` IS in the UA
       string. Hard-coding a version would silently drift toward
       re-detection as the bundled Chromium ages; this assertion
       catches a regression that replaces the dynamic version with a
       string literal."""
    _, _, browser, _, _ = _install_fake_playwright(monkeypatch)

    await components.ensure_browser()

    ua = browser.last_new_context_kwargs["user_agent"]
    assert "Headless" not in ua, f"UA must not contain 'Headless', got {ua!r}"
    assert browser.version in ua, (
        f"UA must include the live Chromium version {browser.version!r}, got {ua!r}"
    )


async def test_close_swallows_driver_closed_errors(
    components: Components, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Signal-triggered shutdown often kills the Playwright driver
    subprocess before our cleanup runs (uvicorn / launchd propagate
    SIGTERM through the process group). Every subsequent method call
    on the bundle then fails with `Connection closed while reading
    from the driver`. `close` must:

      1. Run all three steps (`storage_state` / `browser.close` /
         `playwright.stop`) independently — one failure cannot skip
         the others.
      2. NOT propagate the exception, since the lifespan caller has
         no recovery action.
      3. Log at DEBUG (not ERROR), so a normal shutdown does not
         leave a scary traceback in stderr.

    Reproduce by making each fake API call raise the exact transport
    exception Playwright raises in this scenario, then assert close
    returns cleanly and no WARNING/ERROR log was emitted."""
    import logging

    _, _, browser, context, _ = _install_fake_playwright(monkeypatch)
    await components.ensure_browser()

    closed_msg = "Connection closed while reading from the driver"

    async def raise_closed(*_: Any, **__: Any) -> None:
        raise Exception(f"BrowserContext.storage_state: {closed_msg}")

    async def raise_closed_browser() -> None:
        raise Exception(f"Browser.close: {closed_msg}")

    async def raise_closed_pw() -> None:
        raise Exception(f"Playwright.stop: {closed_msg}")

    context.storage_state = raise_closed  # type: ignore[method-assign]
    browser.close = raise_closed_browser  # type: ignore[method-assign]
    # `_FakePlaywright` is what ensure_browser stores as bundle.playwright.
    bundle = components._browser
    assert bundle is not None
    bundle.playwright.stop = raise_closed_pw  # type: ignore[method-assign]

    with caplog.at_level(logging.DEBUG, logger="loose_feeds.domain.components"):
        await components.close()

    # No WARNING or ERROR records — the driver-closed shape is
    # demoted to DEBUG and shutdown completes silently.
    elevated = [r for r in caplog.records if r.levelno >= logging.WARNING]
    assert not elevated, f"expected no WARNING/ERROR; got {[r.message for r in elevated]}"
    # All three steps ran (each one's DEBUG message appeared).
    debug_msgs = [r.message for r in caplog.records if r.levelno == logging.DEBUG]
    assert any("persist browser storage_state" in m for m in debug_msgs)
    assert any("close browser" in m for m in debug_msgs)
    assert any("stop playwright" in m for m in debug_msgs)


async def test_close_logs_non_driver_failures_at_warning(
    components: Components, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    """Cleanup failures that are NOT the driver-already-closed shape
    (e.g., disk full while persisting storage_state) are actionable —
    log at WARNING so the operator notices, but still do not propagate
    so the rest of cleanup runs and the lifespan returns cleanly."""
    import logging

    _, _, browser, context, _ = _install_fake_playwright(monkeypatch)
    await components.ensure_browser()

    async def raise_disk_full(*_: Any, **__: Any) -> None:
        raise OSError("No space left on device")

    context.storage_state = raise_disk_full  # type: ignore[method-assign]

    with caplog.at_level(logging.DEBUG, logger="loose_feeds.domain.components"):
        await components.close()  # must NOT raise

    warnings = [r for r in caplog.records if r.levelno == logging.WARNING]
    assert any("persist browser storage_state" in r.message for r in warnings), (
        f"expected a WARNING about storage_state persistence, got {[r.message for r in caplog.records]}"
    )
    # `browser.close` and `playwright.stop` still ran successfully
    # because each step is independently guarded.
    assert browser.closed is True


async def test_close_clears_browser_slot_before_awaiting(
    components: Components, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A re-entrant `close` (e.g., shutdown hook firing twice) must not
    tear down the same context twice. Pins the "clear slot first" ordering
    in `Components.close` by triggering a second close mid-first-close
    via a slow `storage_state`."""
    _, _, browser, _, _ = _install_fake_playwright(monkeypatch)
    await components.ensure_browser()

    original_storage_state = browser._context.storage_state
    in_storage_state = asyncio.Event()
    release = asyncio.Event()

    async def slow_storage_state(*, path: str) -> dict[str, Any]:
        in_storage_state.set()
        await release.wait()
        return await original_storage_state(path=path)

    browser._context.storage_state = slow_storage_state  # type: ignore[method-assign]

    first = asyncio.create_task(components.close())
    await in_storage_state.wait()
    # Second close must see the slot already None and short-circuit.
    await components.close()
    release.set()
    await first
    # browser.close was called exactly once by the first close path.
    assert browser.closed is True

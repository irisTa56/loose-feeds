"""Shared Playwright fake for tests that exercise `Components.ensure_browser`
without booting real Chromium.

Two test suites need this:

- `tests/ingest/test_browser_lifecycle.py` and `tests/ingest/test_browser_fetch.py`
  exercise `BrowserBundle` lifecycle and the per-shape fetchers.
- `tests/domain/test_discover.py` exercises discover-via-browser
  (REQ-911 follow-up).

Both wrap a per-test `_FakeContext` (which differs in shape between the
suites — one carries pre-stuffed body bytes, the other dispatches via a
handler callable) but the install boilerplate — wrapping the context
in a fake Browser / Chromium / Playwright module and injecting into
`sys.modules` — is identical. Centralizing it here prevents drift
between the two helpers.

Tests build their own `_FakeContext` shape and pass it to
`install_fake_playwright_module`. The function is responsible for the
fake Browser / Chromium / Playwright glue and the `sys.modules`
injection; the context is the test-specific surface."""

from __future__ import annotations

import sys
import types
from typing import Any
from unittest.mock import AsyncMock, MagicMock

import pytest


class _FakeBrowser:
    """Fake Playwright `Browser` that hands out the test-supplied context."""

    # Mirrors `playwright.async_api.Browser.version`. `ensure_browser`
    # interpolates this into the User-Agent override at `new_context`
    # time so the UA's Chrome version stays in sync with the bundled
    # Chromium — see `domain/components.py::ensure_browser`. The
    # specific value here is irrelevant; what matters is that the
    # attribute exists at all so `ensure_browser` does not AttributeError
    # in tests that run against the fake.
    version = "147.0.7727.15"

    def __init__(self, context: Any) -> None:
        self._context = context
        self.closed = False

    async def new_context(self, **_: Any) -> Any:
        return self._context

    async def close(self) -> None:
        self.closed = True


class _FakePlaywright:
    """Fake top-level Playwright instance."""

    def __init__(self, chromium: Any) -> None:
        self.chromium = chromium
        self.stopped = False

    async def stop(self) -> None:
        self.stopped = True


def install_fake_playwright_module(
    monkeypatch: pytest.MonkeyPatch,
    *,
    context: Any,
) -> None:
    """Inject a fake `playwright.async_api` into `sys.modules` so the
    lazy `from playwright.async_api import async_playwright` inside
    `Components.ensure_browser` resolves to this fake.

    `context` is the test-defined fake `BrowserContext`. It must expose
    the surface `Components.ensure_browser` + the fetchers under test
    consume — typically `async route(pattern, handler)`,
    `async new_page()`, and `async storage_state(path=...)`. See the
    `_FakeContext` classes in `tests/ingest/test_browser_fetch.py` and
    `tests/domain/test_discover.py` for the two extant shapes."""
    browser = _FakeBrowser(context)
    chromium = MagicMock()
    chromium.launch = AsyncMock(return_value=browser)
    playwright = _FakePlaywright(chromium)

    pw_starter = MagicMock()
    pw_starter.start = AsyncMock(return_value=playwright)
    factory = MagicMock(return_value=pw_starter)

    fake_module = types.ModuleType("playwright.async_api")
    fake_module.async_playwright = factory  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "playwright.async_api", fake_module)
    if "playwright" not in sys.modules:
        monkeypatch.setitem(sys.modules, "playwright", types.ModuleType("playwright"))

---
goal: Mount the FastMCP server as an ASGI sub-app inside the existing FastAPI process so loose-feeds runs as a single server, expose `/mcp` for the Claude Desktop Custom Connectors transport, and retire the standalone `loose-feeds-mcp` stdio entry point.
version: 1.0
date_created: 2026-05-17
owner: irisTa56
status: 'Completed'
tags: ['refactor', 'mcp', 'api', 'process-topology']
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

Today loose-feeds ships two console scripts ([pyproject.toml](../pyproject.toml)): `loose-feeds` (FastAPI + APScheduler on `127.0.0.1:8765`) and `loose-feeds-mcp` (FastMCP stdio). Both entry points build their own `Components` bundle ([_build_default_components](../src/loose_feeds/api/app.py) vs. [mcp/server.py::main](../src/loose_feeds/mcp/server.py)) and therefore open their own SQLite connection, their own LanceDB table handle, and, when `sites.toml` flags a site, their own Chromium process. Running both at once produces a real cross-process race against `failed_entries` writes (the in-process closure described in [feature-ingest-failure-policy-1.md](feature-ingest-failure-policy-1.md) RISK-407 only covers same-process concurrency) and duplicates the Voyage API initialization.

Claude Max plan exposes **Custom Connectors**, which speak the FastMCP-default Streamable HTTP transport directly — no stdio bridge required. FastMCP supports rendering the server as an ASGI app via `mcp_server.http_app(path="/mcp")`, with the caveat that the FastMCP lifespan must be chained into the host app's lifespan. Mounting on the existing FastAPI process therefore folds both surfaces into a single `uv run loose-feeds`, sharing one `Components` instance, one set of store handles, and one Playwright bundle. The stdio `loose-feeds-mcp` script and its duplicated bootstrap in `mcp/server.py::main` are removed; `build_mcp_server(components)` stays untouched and is now called from `api/app.py`'s lifespan.

This is a topology refactor only. Tool surface, schemas, error mappings, and domain logic are all out of scope — every test under `tests/mcp/` that exercises `build_mcp_server` against fake `Components` continues to run unchanged.

## 1. Requirements & Constraints

### Mount topology

- **REQ-001**: [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) MUST construct the FastMCP server via `build_mcp_server(state.components)` exactly once per app instance, build its ASGI app via `mcp_server.http_app(path="/")`, and `app.mount("/mcp", mcp_app)` before `return app`. The pairing is load-bearing: `http_app(path=X)` sets the route path **inside** the sub-app (verified empirically — `FastMCP("t").http_app(path="/mcp").routes` is a single `Route(path='/mcp', ...)`), and `app.mount("/mcp", ...)` prepends `/mcp` as a Starlette mount prefix. Passing `path="/mcp"` together with `mount("/mcp", ...)` produces the URL `/mcp/mcp`, which the Claude Desktop Custom Connector pointed at `http://127.0.0.1:8765/mcp` cannot reach. The combination `path="/"` + `mount("/mcp", ...)` is the one that exposes the endpoint at `/mcp`.
- **REQ-002**: The FastMCP server MUST share the **same** `Components` instance with the HTTP routes. `build_mcp_server(state.components)` MUST be called with the bundle already on `state.components`, not a freshly built one. This is what eliminates the double-open of SQLite / LanceDB and the cross-process `failed_entries` race.
- **REQ-003**: The transport MUST be FastMCP's default Streamable HTTP. `FastMCP.http_app`'s `transport=` parameter defaults to `"http"`, which is the Streamable HTTP variant — no explicit `transport=` argument is needed and SSE MUST NOT be opted into. The URL path stays `/mcp` (not `/sse`).
- **REQ-004**: The HTMX `/sites` page, every `/api/*` route, and the `/static` mount MUST continue to serve from the same FastAPI app. Route ordering: include all existing routers first, then `app.mount("/mcp", ...)`, so that no existing route path can be shadowed by an MCP-side path.

### Lifespan chaining

- **REQ-005**: The FastMCP ASGI app exposes its own lifespan (initialization of the Streamable HTTP session manager — `mcp_app.lifespan` is the Starlette lifespan callable, invoked as `mcp_app.lifespan(app)` to get the async context manager). The FastAPI app's `lifespan` ([src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py)) MUST enter that context manager as a nested `async with mcp_app.lifespan(app):` block placed **inside** the existing `try:` / before `yield`. The existing `try` / `finally` (scheduler shutdown, `components.close()`, store closes) MUST remain the outermost layer so the explicit teardown ordering scheduler → browser persist → http_client → meta → vector is preserved by construction. The MCP lifespan MUST be entered unconditionally — it is the Streamable HTTP session manager init and is unrelated to component ownership (CON-003 below).
- **REQ-006**: If the FastMCP lifespan raises during startup, the FastAPI `finally` MUST still run so `meta` / `vector` / `http_client` / `browser` are not leaked. The nested `async with` pattern in REQ-005 satisfies this automatically: an exception inside the `async with` propagates out through the outer `try`, the outer `finally` executes, and then the exception continues. An `AsyncExitStack`-based alternative was considered and rejected (ALT-005) because registration order inverts to teardown order silently and a future regression that adds a new finalizer in the wrong slot would not surface in tests.
- **REQ-007**: The lifespan MUST NOT call `build_mcp_server` — the FastMCP server is fully built at `create_app` time (REQ-001) so request handlers can bind to it. Only the lifespan call into `mcp_app.lifespan(app)` happens inside the async context.

### Entry-point removal

- **REQ-008**: [pyproject.toml](../pyproject.toml) MUST remove the `loose-feeds-mcp = "loose_feeds.mcp.server:main"` entry under `[project.scripts]`. The `loose-feeds` entry stays.
- **REQ-009**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py)::`main` and every import it owns exclusively MUST be deleted: `asyncio`, `logging`, `httpx`, `AppSettings`, `build_embedder`, `run_migrations`, `MetadataStore`, `LanceVectorStore`, `require_playwright_if_needed`, `DEFAULT_HTTP_HEADERS`, the module-level `logger` instance (only referenced inside `main`'s exception handler), and the `if __name__ == "__main__"` guard. `build_mcp_server` and its module-scope tool helpers (the functions defined for closure-free reuse, see [src/loose_feeds/mcp/server.py:69](../src/loose_feeds/mcp/server.py#L69)) MUST remain unchanged. After deletion, `ruff` MUST NOT flag any F401 unused-import warnings in the file.
- **REQ-010**: No fallback stdio mode is added. If a future operator wants stdio, they re-add a thin entry point that calls `build_mcp_server(...).run(transport="stdio")` with a freshly built `Components`. This plan does not pre-emptively keep one.

### Authentication / binding

- **CON-001**: The FastAPI app continues to bind to `127.0.0.1:8765`. No OAuth, bearer token, or other auth layer is added to the `/mcp` route. Custom Connectors connecting to `http://127.0.0.1:8765/mcp` are localhost-only, and exposing the mount to a non-loopback interface is explicitly out of scope.
- **CON-002**: CORS configuration MUST NOT be added. The Custom Connector is not a browser; it speaks Streamable HTTP from the Claude Desktop process. Adding CORS would only widen the attack surface without enabling any documented client.
- **CON-003**: The MCP mount and its lifespan MUST be wired into `create_app` regardless of which construction path produced `state.components`. The `owns_components` flag ([src/loose_feeds/api/app.py:80](../src/loose_feeds/api/app.py#L80)) gates only the **teardown** of `meta` / `vector` / `http_client` / `browser` — it does NOT gate any startup behavior. Because the test path injects a pre-built `state` with fixture-owned stores precisely so it can exercise the real `create_app`, gating the MCP lifespan on `owns_components` would silently disable the Streamable HTTP session manager during TEST-001 and any future ASGI-transport test, leaving the failure mode "tool calls 500 with a session-manager-not-initialized error" undetectable by the very test designed to catch it.

### Test infrastructure

- **REQ-011**: Existing tests under `tests/mcp/` that build a `FastMCP` from a fake `Components` and call tools in-process MUST keep passing without modification. `build_mcp_server` is the test seam and stays untouched. Confirmed: both [tests/mcp/test_tools.py](../tests/mcp/test_tools.py) and [tests/mcp/test_no_delete_tool.py](../tests/mcp/test_no_delete_tool.py) import `build_mcp_server` and never reference `main`.
- **REQ-012**: A new integration test MUST boot the real FastAPI app (via `create_app(state=...)` with tmp stores), connect a `fastmcp.Client` over an in-process ASGI transport, and call one tool to prove the mount + lifespan chain end-to-end. Specifics:
  - Drive the ASGI lifespan explicitly via `async with app.router.lifespan_context(app):` — this is the established convention in [tests/api/test_app.py:38](../tests/api/test_app.py#L38) and is required because `httpx.ASGITransport` does NOT run the ASGI lifespan protocol on its own. Without this wrap, FastMCP's `StreamableHTTPSessionManager` is never initialized and every tool call raises `RuntimeError: ... task group was not initialized` — empirically verified against the installed package. Skipping this wrap would mean the test fails identically whether the implementation is correct or broken, defeating its regression-gate purpose.
  - Inside the lifespan context, construct `client = httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")`. Build `fastmcp.client.transports.http.StreamableHttpTransport(url="http://test/mcp/", httpx_client_factory=lambda **_: client)` — `httpx_client_factory` exists for exactly this ASGI-in-process case — and wrap it in `fastmcp.Client`.
  - The mount URL is `/mcp/` with trailing slash (Starlette mounts a sub-app whose internal route is `/`, so the live endpoint is mount-prefix + `/`). A request to `/mcp` (no slash) returns 307 redirect, also empirically verified. The Custom Connector convention `http://127.0.0.1:8765/mcp` works because Claude Desktop's HTTP client follows the 307; the in-process test SHOULD hit `/mcp/` directly to avoid coupling the test to redirect-follow behavior.
  - Call `get_user_history` with the required `status` Literal argument (the tool signature is `get_user_history(status: Status, limit: int = 50)` — Pydantic rejects the call if `status` is omitted, so the test MUST pass e.g. `{"status": "interested"}`). With empty fixtures `MetadataStore.list_by_status` returns `[]`, so the assertion is on shape (success, empty list), not contents.
  - A regression to `http_app(path="/mcp")` + `mount("/mcp", ...)` (live endpoint moves to `/mcp/mcp/`) makes the tool call against `/mcp/` return 404 at the transport layer. The single tool-call assertion therefore covers both the lifespan-chain symptom (session manager not initialized) and the mount-URL symptom (path-vs-mount-prefix drift).

### Guidelines / patterns

- **GUD-001**: Follow the existing [api/app.py](../src/loose_feeds/api/app.py) split between `_build_default_components` (production) and the `state` injection path (tests). The FastMCP mount lives in `create_app` regardless of which path built `Components`, because both paths produce an identical `Components` shape.
- **PAT-001**: Single state-machine entry point (CLAUDE.md) is unaffected. After the mount, `domain/state_machine.py::transition` is still the only writer of status edges; the MCP and HTTP error mappings around it (`api/transitions.py` 404/409/409 vs. `mcp/server.py` `ValueError`) keep their independent translation layers because the in-process call paths differ even though the process is shared.

## 2. Implementation Steps

### Implementation Phase 1: Mount FastMCP into FastAPI

- GOAL-001: Single-process operation: `uv run loose-feeds` serves both `/api/*` + HTMX and `/mcp`, sharing one `Components` instance.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Add `from loose_feeds.mcp.server import build_mcp_server` to [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py). In `create_app`, after the `state` is resolved and before the `lifespan` definition, construct `mcp_server = build_mcp_server(state.components)` and `mcp_app = mcp_server.http_app(path="/")`. The `path="/"` argument is load-bearing per REQ-001; do NOT pass `path="/mcp"` here. No `transport=` argument is needed — the FastMCP default `"http"` is Streamable HTTP (REQ-003). | ✅ | 2026-05-17 |
| TASK-002 | Modify the `lifespan` async context manager in [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) to nest `async with mcp_app.lifespan(app):` inside the existing `try:` block, immediately before `yield`. The MCP context manager wraps the `yield` only; the existing scheduler start / shutdown and the `owns_components`-gated finalizers in the outer `try` / `finally` stay structurally as they are today. Entry is unconditional regardless of `owns_components` (CON-003). | ✅ | 2026-05-17 |
| TASK-003 | After all `app.include_router(...)` calls in [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) and the `/static` mount, add `app.mount("/mcp", mcp_app)`. Confirm by reading the final ordering that no route prefix conflicts with `/mcp`. | ✅ | 2026-05-17 |
| TASK-004 | Manually verify against a running `uv run loose-feeds`: `curl -sI http://127.0.0.1:8765/mcp` returns a Streamable-HTTP-compatible response (NOT 404 — if the response is 404, REQ-001's pairing has regressed), the HTMX `/sites` page still renders, and `GET /api/sites` still returns the registered sites. | ✅ | 2026-05-17 |

### Implementation Phase 2: Retire the stdio entry point

- GOAL-002: Remove the duplicated bootstrap in `mcp/server.py::main` and the `loose-feeds-mcp` console script; keep `build_mcp_server` and its tool helpers intact.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-005 | Delete the `loose-feeds-mcp = "loose_feeds.mcp.server:main"` line from `[project.scripts]` in [pyproject.toml](../pyproject.toml). Leave the `loose-feeds` entry (actual string: `loose-feeds = "loose_feeds.__main__:main"`) alone. | ✅ | 2026-05-17 |
| TASK-006 | In [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py), delete the `main` function (lines 275–end), the `if __name__ == "__main__"` guard, and the imports used only by `main`: `asyncio`, `logging`, `httpx`, `AppSettings`, `DEFAULT_HTTP_HEADERS`, `build_embedder`, `require_playwright_if_needed`, `run_migrations`, `MetadataStore`, `LanceVectorStore`, plus the module-level `logger = logging.getLogger(__name__)` line (only referenced by `main`'s exception handler). `build_mcp_server`, the `Components` import, and the module-scope tool helper functions (from line 69) MUST remain. Run `uv run ruff check src/loose_feeds/mcp/server.py` and confirm zero F401 warnings before moving on (the lint step in TASK-011 will otherwise fail here). | ✅ | 2026-05-17 |
| TASK-007 | Run `uv sync` to refresh the installed console script set so `loose-feeds-mcp` is no longer on `$PATH`. Confirm `which loose-feeds-mcp` returns nothing and `which loose-feeds` still resolves inside the project venv. | ✅ | 2026-05-17 |

### Implementation Phase 3: Tests and docs

- GOAL-003: Lock in the lifespan chain with one integration test and update CLAUDE.md so the topology change is documented.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-008 | Add `tests/api/test_mcp_mount.py` per REQ-012. Build a `Components` from existing fixtures, wrap in `AppState`, call `create_app(state=...)`. Open `async with app.router.lifespan_context(app):` (drives the lifespan because ASGITransport does not — convention from [tests/api/test_app.py:38](../tests/api/test_app.py#L38)). Inside it, open the ASGI HTTP client `httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")`. Construct `fastmcp.client.transports.http.StreamableHttpTransport(url="http://test/mcp/", httpx_client_factory=lambda **_: client)` (trailing slash required — see REQ-012) and wrap it in `fastmcp.Client`. Invoke `await mcp_client.call_tool("get_user_history", {"status": "interested"})` and assert success + empty list shape. Test fails loudly on broken lifespan chain or wrong mount URL. | ✅ | 2026-05-17 |
| TASK-009 | Run `mise run qa:py:test` and confirm `tests/mcp/*` passes unchanged. Per REQ-011 confirmed by grep, no existing MCP test imports `main`, so TASK-006 should not break any of them — this task is the regression gate, not a migration task. | ✅ | 2026-05-17 |
| TASK-010 | Update [CLAUDE.md](../CLAUDE.md) for the topology change. Specific edits, not a single callout: (a) in the "Commands" section, replace the "Two console scripts ship ... `uv run loose-feeds-mcp` (MCP stdio server)" sentence with the single-script reality and a note that the MCP surface is reachable at `http://127.0.0.1:8765/mcp` for Claude Desktop Custom Connectors; (b) in the "Architecture" opening paragraph, the sentence about `domain` being callable from "the HTTP and MCP entry points" remains accurate but the framing now refers to two surfaces in one process, so adjust wording to "two surfaces" rather than "entry points"; (c) add a new architecture bullet (alongside the existing `Components` bullet) stating that the MCP surface is mounted under `/mcp` inside the FastAPI app, that `build_mcp_server` is constructed once from the same `Components` the HTTP routes see, and that the cross-process `failed_entries` race described in [feature-ingest-failure-policy-1.md](feature-ingest-failure-policy-1.md) RISK-407 is closed by construction in this topology. Cross-link this plan from the new bullet. The bullets about `submit_url` sharing (PAT-002), state-machine error mapping (PAT-001), and `re_extract` being HTTP-only remain accurate as-is and require no edit — surface-level distinctions hold whether the process is one or two. | ✅ | 2026-05-17 |
| TASK-011 | Run `mise run pre-commit` and confirm it passes (CON-004 from [feature-mvp-1.md](feature-mvp-1.md)). | ✅ | 2026-05-17 |

## 3. Alternatives

- **ALT-001**: Keep both processes and accept the race. Rejected — the cross-process `failed_entries` window is real (not covered by RISK-407's in-process closure), the double Voyage init wastes a startup, and the double Chromium process can blow past the single-user Playwright memory budget when both happen to fetch a flagged site simultaneously. The "two servers" friction also blocks the Custom Connectors story the user explicitly wants.
- **ALT-002**: Keep `loose-feeds-mcp` as a thin stdio wrapper that reads from / writes to the FastAPI process over the network (so still one Components owner). Rejected — adds a hop with no benefit on Max plan, where Custom Connectors removes the stdio requirement entirely. If a future user needs stdio (no Custom Connectors plan, or a sandboxed client), it is a one-screen module to re-add and is not worth pre-emptively maintaining (REQ-010).
- **ALT-003**: Use the SSE transport and mount at `/sse`. Rejected — Streamable HTTP is FastMCP's current default, and the documented Custom Connector URL convention is `/mcp`. SSE would work but adds a long-lived connection per client with no functional gain for this single-user app.
- **ALT-004**: Add bearer-token auth on `/mcp` "while we're at it". Rejected — out of scope per CON-001. Loopback binding already restricts access to local processes; adding auth without a non-localhost deployment plan is solution-without-problem.
- **ALT-005**: Use `contextlib.AsyncExitStack` to register `mcp_app.lifespan(app)` alongside the existing teardown finalizers. Rejected — `AsyncExitStack` unwinds in LIFO registration order, which means a future regression that adds a new finalizer in the wrong registration slot silently flips teardown order with no test signal (TEST-001 covers startup only). The nested `async with` form (REQ-005 / REQ-006) makes the ordering structural — the FastMCP context wraps the `yield`, the outer `try` / `finally` wraps everything, and reordering requires a deliberate structural edit rather than a one-line registration swap.
- **ALT-006**: Mount FastMCP at `/` and put HTMX routes elsewhere, so `http_app(path="/mcp")` could be used as-is (matching FastMCP's documented example pattern). Rejected — the HTMX index lives at `/`, moving it would break existing bookmarks and the user-facing entry point of the app for a purely cosmetic alignment with FastMCP examples. `http_app(path="/")` + `mount("/mcp", ...)` achieves the same `/mcp` URL without disturbing the web surface.

## 4. Dependencies

- **DEP-001**: `fastmcp` (already a direct dependency per [pyproject.toml](../pyproject.toml)). The mount API used is `FastMCP.http_app(path=...)`, available in the installed FastMCP line; confirm during TASK-001 via `python -c "from fastmcp import FastMCP; help(FastMCP.http_app)"` if uncertain.
- **DEP-002**: `fastapi` / `starlette` (already direct). `app.mount` and `lifespan` are the standard ASGI primitives used.
- **DEP-003**: No new runtime dependency is added. No `extras` group is touched.

## 5. Files

- **FILE-001**: [src/loose_feeds/api/app.py](../src/loose_feeds/api/app.py) — add FastMCP build + mount + lifespan chaining (TASK-001..003).
- **FILE-002**: [src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py) — delete `main` and its main-only imports; keep `build_mcp_server` and tool helpers (TASK-006).
- **FILE-003**: [pyproject.toml](../pyproject.toml) — remove the `loose-feeds-mcp` console script entry (TASK-005).
- **FILE-004**: `tests/api/test_mcp_mount.py` (new) — integration test that boots the app and calls one MCP tool through the mount (TASK-008).
- **FILE-005**: [CLAUDE.md](../CLAUDE.md) — update Commands section and add the mount-topology callout (TASK-010).

## 6. Testing

- **TEST-001**: `tests/api/test_mcp_mount.py` (TASK-008). Boots `create_app` against tmp stores, connects a `fastmcp.Client` against the in-process ASGI app at `/mcp`, calls `get_user_history`, asserts success. Fails if FastMCP's session manager is not initialized (lifespan chain wrong) or if the mount path is shadowed by a route.
- **TEST-002**: Existing `tests/mcp/*` continues to pass unchanged (REQ-011). Treated as a regression gate, not new work.
- **TEST-003**: Manual smoke (TASK-004): `curl -sI http://127.0.0.1:8765/mcp`, `GET /api/sites`, `GET /sites` (HTMX) all respond with the expected status / content type. Document the three commands in the PR description but not in the test suite — the in-process integration test (TEST-001) is the automated cover.
- **TEST-004**: Manual smoke against Claude Desktop: register `http://127.0.0.1:8765/mcp` under Settings → Connectors, confirm the tool list appears, call `get_user_history` from within Claude Desktop and confirm a non-error response. Not automatable; goes in the PR test plan.

## 7. Risks & Assumptions

- **RISK-001**: FastMCP's lifespan and mount API has been verified empirically against the installed package: `FastMCP.http_app(path=..., transport="http")` returns a `StarletteWithLifespan` whose `lifespan` attribute is invoked as `mcp_app.lifespan(app)` to obtain the async context manager; `path=` is the inner sub-app route path, not a mount-prefix hint (the source of B1-style confusion in FastMCP's own canonical example). A FastMCP upgrade that changes either of these is a breaking change visible in the changelog and caught by TEST-001 on first run.
- **RISK-002**: Mounting an ASGI sub-app under FastAPI can interact awkwardly with FastAPI's per-route exception handlers. The MCP surface has its own error-to-response mapping inside FastMCP, so this is unlikely to surface, but a `try: / except: return JSONResponse(...)` at the FastAPI middleware layer could swallow an MCP-side error. Mitigation: review middleware registration in [api/app.py](../src/loose_feeds/api/app.py) (currently none beyond routers / static / lifespan) and keep it that way. If middleware is later added, exclude the `/mcp` path.
- **RISK-003**: The single-process topology consolidates two scheduling contexts that already share `Components`: the APScheduler thread and the FastAPI / FastMCP event loop. Honest current state — [Components](../src/loose_feeds/domain/components.py) holds `threading.Lock` only around the centroid and anchor caches; `meta` and `vector` access is not lock-guarded. The `MetadataStore` opens SQLite with `check_same_thread=False` ([store/sqlite.py:160](../src/loose_feeds/store/sqlite.py#L160)) and relies on SQLite's per-connection write serialization; `LanceVectorStore` relies on LanceDB's internal handling of concurrent calls. This sharing model already exists between APScheduler and FastAPI handlers, and the MCP mount adds **only event-loop-side** call sites (FastMCP tools run on the same event loop as FastAPI handlers, not on a new thread), so the cross-thread contention surface does not grow. What the mount **does** change is blast radius: a future regression that removed one of the cache locks, or a Lance corruption mode triggered by concurrent writes, would now manifest through both the HTTP and MCP surfaces in a single process. Mitigation: no code change required; tracked here so a future lock-removal PR sees the elevated blast radius and so the introduction's "race goes away by construction" claim is not over-read as "everything is now thread-safe."
- **RISK-004**: Removing the `loose-feeds-mcp` script is a breaking change for anyone (including the user's own shell history, launchd plists, or Claude Desktop config) who currently invokes it. Mitigation: TASK-010's CLAUDE.md update calls this out; the PR description must include the Custom Connector setup snippet.
- **ASSUMPTION-001**: Claude Desktop on Max plan accepts `http://127.0.0.1:8765/mcp` (plain HTTP, no auth) as a Custom Connector URL. Documented behavior, but unverified for this specific URL pattern until TEST-004.

## 8. Related Specifications / Further Reading

- [plan/feature-mvp-1.md](feature-mvp-1.md) — original two-entry-point topology, PAT-002 (shared `submit_url`), CON-004 (`mise run pre-commit` as completion gate).
- [plan/feature-headless-browser-ingest-1.md](feature-headless-browser-ingest-1.md) — REQ-905 / REQ-906, the lazy browser bundle on `Components` that this refactor now means is shared across HTTP and MCP traffic in the same process.
- [plan/feature-ingest-failure-policy-1.md](feature-ingest-failure-policy-1.md) — RISK-407, the in-process `failed_entries` race closure that this refactor extends to "process race goes away by construction".
- [FastMCP HTTP transport](https://gofastmcp.com/) — `FastMCP.http_app` and lifespan chaining (verify against the installed version, RISK-001).
- [Claude Custom Connectors — build remote MCP servers](https://support.claude.com/en/articles/11503834-build-custom-connectors-via-remote-mcp-servers) — the client-side configuration this refactor enables.

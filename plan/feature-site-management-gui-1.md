---
goal: Add a GUI-driven site management surface (auto-discover feed from a site URL, list, add, delete) shared across HTTP / MCP, with sites.toml as the storage backend
version: 1.0
date_created: 2026-05-12
last_updated: 2026-05-12
owner: irisTa56
status: 'Completed'
tags: [feature, ui, ingest, configuration]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-green)

Adding RSS sources currently requires hand-editing `sites.toml` and restarting the process. This plan introduces a site management surface so an operator can paste a site URL, have the system auto-discover the feed, and persist it without touching files.

The surface is intentionally GUI-first because Phase 2 (non-RSS 3-stage fallback + selector inference) needs interactive affordances — feed candidate selection, selector preview, half-life suggestions, empty-extraction recovery — that do not fit a one-shot CLI. By standing up the HTMX page now with `sites.toml` as the backend, the user-facing route stays stable while the backend can later migrate to a SQLite `sites` table without UI churn.

The discovery flow follows PAT-002: a single domain function is shared by HTTP, MCP, and the HTMX UI, the same way `submit_url` is shared today. RSS / Atom auto-discovery uses dependencies already in the project (`httpx`, `selectolax`, `feedparser`); no new runtime dependency is added in this plan.

## 1. Requirements & Constraints

### Functional

- **REQ-001**: Provide a domain function `discover_site(url, components) -> DiscoveryResult` in `src/loose_feeds/domain/discover.py` that, given an arbitrary site URL, returns one or more feed candidates with metadata (`feed_url`, `feed_type` ∈ `{"rss", "atom"}`, `title`, `entry_count`, `suggested_id`, `suggested_name`). The function must:
  - Fetch the given URL via `components.http_client` (`httpx.AsyncClient`).
  - Parse `<link rel="alternate" type="application/rss+xml">` and `application/atom+xml` from the HTML head using `selectolax`.
  - If the given URL itself parses as a feed (`feedparser` produces a non-bozo result with `>= 1` entry), include it as a candidate.
  - For each candidate, validate with `feedparser` and require `entries >= 1`. Drop bozo results unless `feedparser` still yielded `>= 1` valid entry.
  - Derive `suggested_id` by slugifying the feed host (lowercase, replace non-`[a-z0-9]` with `-`, strip leading / trailing `-`, truncate to 32 chars). Append `-2`, `-3`, … if an existing site already uses that id.
  - Derive `suggested_name` from the feed's `feed.title` if present, else from the HTML `<title>`, else from the host.
- **REQ-002**: Provide a domain function `add_site(entry, components) -> SiteConfig` in `src/loose_feeds/domain/sites.py` that:
  - Validates `id` (regex `^[a-z0-9][a-z0-9-]{0,31}$`), `name` (1..120 chars), `feed_url` (valid HTTP[S] URL).
  - Canonicalizes `feed_url` through `src/loose_feeds/domain/url.py::canonicalize` before any uniqueness check or persistence, so `https://x.com/feed` and `https://x.com/feed/` (and tracking-parameter variants) collapse to one entry. This mirrors how article dedupe uses the same helper (PAT-004 family).
  - Rejects (`SiteAlreadyExistsError`) when `id` or the canonicalized `feed_url` matches an existing entry.
  - Persists the new entry by reading `sites.toml`, appending one `[[site]]` table, and writing atomically (write to `<path>.tmp` then `os.replace`).
  - Returns the persisted `SiteConfig`.
- **REQ-003**: Provide a domain function `delete_site(site_id, components) -> None` in `src/loose_feeds/domain/sites.py` that removes the matching entry from `sites.toml` (atomic write). Raises `SiteNotFoundError` if absent. Does NOT cascade-delete articles already ingested from that site (out of scope; deletion only affects future ingest passes).
- **REQ-004**: Provide a domain function `list_sites(components) -> list[SiteConfig]` that re-reads `sites.toml` on every call (do not cache; cheap; lets the UI reflect file edits made out-of-band).
- **REQ-005**: HTTP surface (under existing FastAPI app):
  - `POST /api/sites/discover` body `{"url": "..."}` → `200 {"candidates": [DiscoveryCandidate, ...]}`. Empty `candidates` is a valid `200` (not 404); the UI distinguishes "no feed found" from "site unreachable".
  - `POST /api/sites` body `{"id", "name", "feed_url", "half_life_days?"}` → `201 SiteConfig`. `409` on duplicate id / feed_url. `422` on validation failure.
  - `GET /api/sites` → `200 {"sites": [SiteConfig, ...]}`.
  - `DELETE /api/sites/{id}` → `204` on success, `404` if absent.
  - All discover / fetch HTTP errors (timeout, DNS failure, non-2xx) surface as `502 {"detail": "discovery failed: <reason>"}`.
- **REQ-006**: MCP surface (parallel set in `src/loose_feeds/mcp/server.py`):
  - `discover_site(url)` returns the same `DiscoveryResult` payload.
  - `add_site(id, name, feed_url, half_life_days=14)` returns the persisted `SiteConfig`.
  - `list_sites()` returns the same list as `GET /api/sites`.
  - `delete_site(site_id)` returns `None`; raises `ValueError` mapped from `SiteNotFoundError`.
- **REQ-007**: HTMX UI:
  - New page `GET /sites` rendered from `src/loose_feeds/web/templates/sites.html`.
  - Top section: a single-input form `<input name="url">` posting to `/ui/sites/discover` and swapping a `#discovery-result` container with rendered candidate cards.
  - Each candidate card shows `feed_url`, `feed_type`, `entry_count`, `suggested_id` (editable), `suggested_name` (editable), with an "Add" button posting to `/ui/sites` and on success appending the new row to a `#sites-table` while clearing `#discovery-result`.
  - Bottom section: `#sites-table` listing existing sites with a per-row delete button posting to `/ui/sites/{id}/delete` and removing the row on success.
  - Add a navigation link from `/` (the cards page) to `/sites` and back.
- **REQ-008**: The new ingest pass automatically picks up sites added at runtime. The scheduler already calls `load_sites(settings.resolved_sites_toml_path)` inside the per-tick job ([`src/loose_feeds/scheduler/runner.py:25`](../src/loose_feeds/scheduler/runner.py#L25)), so no caching layer needs to be added; this plan only adds a single log line when the configured set of ids changes between ticks.

### Non-functional

- **NFR-001**: All discovery HTTP calls use a 10-second total timeout via `httpx.Timeout(connect=5.0, read=10.0, write=5.0, pool=5.0)`. Discovery failures must not crash the page — they render as an error banner in `#discovery-result`.
- **NFR-002**: `sites.toml` writes are atomic (temp file + `os.replace`). `add_site` preserves human-edited comments and entry ordering by appending raw bytes (`\n[[site]]\n` plus the four key/value lines) rather than re-serializing — `tomli_w` would round-trip the whole structure and discard comments. `delete_site` is permitted to drop comments adjacent to the removed entry, because preserving them would require column-accurate AST surgery on TOML; document this asymmetry in the function docstrings. This is the only place the asymmetry is stated; TASK-007 implements it without re-stating the policy.
- **NFR-003**: Cov gate `--cov-fail-under=80` (branch) is preserved. New modules in `domain/` must reach line + branch coverage parity with `domain/submit.py`.
- **NFR-004**: `filterwarnings = ["error::ResourceWarning"]` remains. Any new test fixtures that allocate an `httpx.AsyncClient` or sqlite connection must `aclose()` / `close()` explicitly.

### Security

- **SEC-001**: The discover endpoint accepts arbitrary user-provided URLs and performs server-side fetches. To mitigate SSRF in a single-tenant 127.0.0.1 deployment, route every outbound HTTP call (initial URL, each redirect hop, every discovered candidate URL — TASK-003 and TASK-004 are not exempt) through a single `_safe_fetch(url, http_client)` helper that:
  - Rejects non-`http`/`https` schemes (`UnsafeURLError`).
  - Resolves the hostname via `socket.getaddrinfo`, then rejects when any resolved address satisfies `ipaddress.ip_address(...).is_private | is_loopback | is_link_local | is_multicast | is_reserved`.
  - Issues the request with `follow_redirects=False` and, on `30x`, re-enters `_safe_fetch` with the `Location` (capped at 5 hops). Auto-follow is disabled because `httpx`'s redirect path bypasses the guard.
  - Caps response bodies at 2 MiB via streamed `aiter_bytes` with running byte count; abort and raise on overshoot.
  - Documented residual risk in RISK-005: a DNS rebinding attack can return a public IP at `getaddrinfo` time and a private IP at the kernel's connect-time resolve. Closing this requires pinning the resolved IP into the `httpx` transport, which is deferred — the 127.0.0.1 / Tailscale deployment model makes the residual exposure acceptable for now.
- **SEC-002**: Site `id`, `name`, and `feed_url` rendered into the HTMX template must use Jinja2's autoescape (already on for `.html`) — never use `| safe`. The same applies to candidate fields shown in `#discovery-result`.

### Constraints

- **CON-001**: `mise run pre-commit` must pass at the end of every phase.
- **CON-002**: No new runtime dependency. `httpx`, `selectolax`, `feedparser` are already in `pyproject.toml`.
- **CON-003**: Backend storage stays as `sites.toml` for this plan. Migration to a SQLite `sites` table is explicitly deferred to the Phase-2 selector-inference plan, where dynamic per-site state (inferred selectors, last empty-extraction timestamp) makes a relational schema worthwhile.
- **CON-004**: PAT-001 (single state-machine entry point) is unaffected. No new article transitions.

### Guidelines / patterns

- **PAT-002**: Site discovery, add, list, delete each share a single `domain/` function across HTTP, MCP, and HTMX. Mirrors `submit_url`. The HTTP and MCP error mappings must be updated together when adding a new domain exception.
- **PAT-004 (extended)**: `domain/url.py::canonicalize` is reused for `feed_url` uniqueness — same helper that produces article ids. Feed URLs are normalized once at `add_site` time, so `https://x.com/feed` and `https://x.com/feed/` cannot both coexist as separate sites.
- **GUD-001**: Feature boundary respected. New code lands under `domain/`, `api/`, `mcp/`, `web/` only.

## 2. Implementation Steps

### Implementation Phase 1: Domain — discovery + persistence

- GOAL-001: Lock the discovery and CRUD contract in the domain layer so API / MCP / UI work in later phases compiles against a stable target. All domain code is independently testable against fakes + a real `sites.toml` tempfile.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | Create `src/loose_feeds/domain/discover.py` with `@dataclass(frozen=True) DiscoveryCandidate` (fields: `feed_url`, `feed_type`, `title`, `entry_count`, `suggested_id`, `suggested_name`) and `DiscoveryResult` (fields: `source_url`, `candidates: tuple[DiscoveryCandidate, ...]`). Define exceptions: `DiscoveryError(Exception)`, `UnreachableURLError(DiscoveryError)`, `UnsafeURLError(DiscoveryError)`. | ✅ | 2026-05-12 |
| TASK-002 | Implement `async def _safe_fetch(url, http_client, *, max_hops=5) -> httpx.Response` in `domain/discover.py` per SEC-001. Every outbound fetch in this module — initial URL, redirect hops, candidate validation — goes through this helper. No call site uses `http_client` directly. | ✅ | 2026-05-12 |
| TASK-003 | Implement HTML feed-link extraction inside `discover_site`: fetch the source URL via `_safe_fetch`, parse with `selectolax.parser.HTMLParser(html).css('link[rel="alternate"]')`, filter by `type` attribute. Resolve relative `href` against the response's final URL. The resolved URL is re-validated by `_safe_fetch` on candidate fetch (not skipped because it came from "our own" HTML). | ✅ | 2026-05-12 |
| TASK-004 | Implement candidate validation: for each candidate URL, `_safe_fetch` the body and pass to `feedparser.parse`. Run candidates concurrently with `asyncio.gather(..., return_exceptions=True)` so worst-case latency is one fetch deep, not N. Keep only candidates with `entries >= 1`. Populate `feed_type` from the response `Content-Type` (`application/rss+xml` → `rss`, `application/atom+xml` → `atom`; fall back to `feedparser`-detected version: `atom*` → `atom`, else `rss`). | ✅ | 2026-05-12 |
| TASK-005 | Implement `_slugify_host(host: str) -> str` and `_unique_id(base: str, existing: set[str]) -> str` helpers in `domain/discover.py`. Slug rules: lowercase, replace non-`[a-z0-9]` with `-`, collapse repeats, strip leading / trailing `-`, truncate to 32 chars. | ✅ | 2026-05-12 |
| TASK-006 | Create `src/loose_feeds/domain/sites.py` with `SiteAlreadyExistsError`, `SiteNotFoundError`, and pure functions `list_sites(components) -> list[SiteConfig]`, `add_site(entry: SiteEntryInput, components) -> SiteConfig`, `delete_site(site_id: str, components) -> None`. `SiteEntryInput` is a Pydantic model with the validators in REQ-002. Its `feed_url` validator runs `domain/url.py::canonicalize` so the stored value is already normalized when uniqueness is checked. | ✅ | 2026-05-12 |
| TASK-007 | Implement atomic `sites.toml` rewrite per NFR-002: `add_site` reads existing bytes and appends a new `[[site]]` block built with a small string builder (escape `"` and backslashes in `name`; `id` / `feed_url` are already constrained by validators), writes to `<path>.tmp`, then `os.replace` to target. `delete_site` re-serializes via `tomllib` parse + the same string builder; the asymmetry on adjacent comments is owned by NFR-002. | ✅ | 2026-05-12 |
| TASK-008 | Expose `discover_site`, `add_site`, `delete_site`, `list_sites`, and all new exceptions in `src/loose_feeds/domain/__init__.py` (if it has an `__all__` — otherwise leave the import path as-is). | ✅ | 2026-05-12 |

### Implementation Phase 2: HTTP API + MCP tools

- GOAL-002: Wire the domain functions to both entry points (PAT-002), with consistent error mapping.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-009 | Create `src/loose_feeds/api/sites.py` with an `APIRouter(prefix="/api/sites")`. Routes per REQ-005. Centralize the domain-exception → HTTP-status mapping in a single module-level helper `map_site_error(exc) -> HTTPException` and expose it for reuse by the HTMX layer (TASK-014). Mapping: `UnsafeURLError` → 400, `UnreachableURLError` → 502, generic `DiscoveryError` → 502, `SiteAlreadyExistsError` → 409, `SiteNotFoundError` → 404, Pydantic validation → 422 (FastAPI default). | ✅ | 2026-05-12 |
| TASK-010 | Register the new router in `src/loose_feeds/api/app.py::create_app` next to the existing routers. Confirm `state` / `settings` modes both wire the dependency correctly. | ✅ | 2026-05-12 |
| TASK-011 | Add the four MCP tools in `src/loose_feeds/mcp/server.py` per REQ-006. Map every new domain exception to `ValueError` (matches existing `mcp/server.py` mapping convention for `ArticleNotFoundError` etc). | ✅ | 2026-05-12 |
| TASK-012 | Update `CLAUDE.md` "Architecture" section: add a bullet on the shared discover / sites domain functions referencing PAT-002, and a note that `sites.toml` is the backend with atomic-replace writes. Update the bullet listing MCP tools to include `discover_site` / `add_site` / `list_sites` / `delete_site`. | ✅ | 2026-05-12 |

### Implementation Phase 3: HTMX UI

- GOAL-003: Stand up the `/sites` page with discovery + add + list + delete, and link it from the existing cards page.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-013 | Create `src/loose_feeds/web/templates/sites.html` per REQ-007. Reuse the inline CSS conventions from `cards.html` for visual continuity. Reference the same htmx CDN pin used by `cards.html` so a future version bump is one edit, not two. | ✅ | 2026-05-12 |
| TASK-014 | Add UI routes to `src/loose_feeds/web/routes.py`: `GET /sites` (full page), `POST /ui/sites/discover` (returns an HTML fragment of candidate cards), `POST /ui/sites` (returns an HTML fragment of one site row to append), `POST /ui/sites/{id}/delete` (returns empty 200 to trigger `hx-swap="outerHTML"` row removal). Each handler calls the `domain/` function directly and converts domain exceptions via the shared `map_site_error` helper from `api/sites.py` (TASK-009). Note that `api/transitions.py` is reserved for PAT-001 state-machine transitions and is not reused here. Add fragments `_candidates.html`, `_site_row.html`, `_discovery_error.html` as partials. | ✅ | 2026-05-12 |
| TASK-015 | Edit `cards.html`: add a header nav `<nav>` linking to `/sites`. Edit `sites.html` to link back to `/`. Keep the nav inline (no shared layout template yet — premature abstraction for two pages). | ✅ | 2026-05-12 |
| TASK-016 | Confirmed: [`src/loose_feeds/scheduler/runner.py:25`](../src/loose_feeds/scheduler/runner.py#L25) already calls `load_sites(...)` per tick, so REQ-008 needs no caching change. Only add one info-level log line `"sites reloaded: %d entries"` emitted by the runner when the set of site ids differs from the previous tick. | ✅ | 2026-05-12 |

### Implementation Phase 4: Tests and quality gates

- GOAL-004: Cover REQ / SEC / PAT-tagged behavior and error-mapping boundaries; verify `mise run pre-commit` is green.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-017 | `tests/domain/test_discover.py`: golden path (HTML with one `<link rel="alternate">` → one candidate); two candidates (RSS + Atom) → both returned; the URL itself is a feed → returned as a candidate; redirected response → `feed_url` resolved against the final URL; bozo feed with `entries=0` → dropped; HTML with no alternates and not a feed → empty `candidates`. Use a `respx` mock or a hand-rolled `httpx.MockTransport` (already used in repo? confirm; if not, add `respx` to dev deps — but prefer `MockTransport` to avoid a new dep). | ✅ | 2026-05-12 |
| TASK-018 | `tests/domain/test_discover.py` SEC-001 cases: `file://` URL → `UnsafeURLError`; `http://127.0.0.1/...` → `UnsafeURLError`; `http://10.0.0.1/...` → `UnsafeURLError`; `http://[::1]/...` → `UnsafeURLError`. Patch `socket.getaddrinfo` for the RFC1918 case so the test does not depend on DNS. | ✅ | 2026-05-12 |
| TASK-019 | `tests/domain/test_discover.py` NFR-001: a 2.1 MiB response is truncated and the candidate is dropped (or surfaced as `UnreachableURLError`, pick one and document); a `httpx.ConnectTimeout` raises `UnreachableURLError`. | ✅ | 2026-05-12 |
| TASK-020 | `tests/domain/test_sites.py`: round-trip add → list → delete; `SiteAlreadyExistsError` on duplicate id; `SiteAlreadyExistsError` on duplicate `feed_url` **and** on a non-canonical variant of an existing `feed_url` (trailing slash, `utm_*` parameters) — proves PAT-004 canonicalization is wired in; `SiteNotFoundError` on delete-missing; concurrent writers — start two `add_site` calls against the same file with overlapping ids and assert the loser raises (use `asyncio.gather` with a fake `os.replace` race or run sequentially and assert atomicity from the on-disk content). | ✅ | 2026-05-12 |
| TASK-021 | `tests/domain/test_sites.py` NFR-002: a `sites.toml` containing a leading `# comment` line keeps the comment after `add_site` appends. Asserted by reading the file back and grepping the comment. A second case asserts `delete_site` is allowed to drop a comment placed immediately above the deleted block — pins the documented asymmetry so a future "fix" doesn't accidentally tighten it. | ✅ | 2026-05-12 |
| TASK-022 | `tests/api/test_sites_api.py`: smoke each REQ-005 endpoint via `httpx.AsyncClient(transport=ASGITransport(app))` against a `create_app(state=...)` instance with a tmp `sites.toml`. Assert status code and JSON shape per route. Include a 409 case (duplicate add), a 404 case (delete missing), a 422 case (invalid id regex). File basename is `test_sites_api.py` rather than `test_sites.py` because pytest collects test modules by basename and `tests/config/test_sites.py` already exists. | ✅ | 2026-05-12 |
| TASK-023 | `tests/mcp/test_sites_tools.py`: invoke each new MCP tool through the in-process FastMCP harness used by existing MCP tests; assert payload shape parity with HTTP; assert `ValueError` mapping for `SiteAlreadyExistsError` and `SiteNotFoundError`. | ✅ | 2026-05-12 |
| TASK-024 | `tests/web/test_sites_ui.py`: `GET /sites` returns 200 and the template includes the discovery form and an empty `#sites-table`; `POST /ui/sites/discover` with a mocked HTTP backend renders a candidate card containing the editable id input; `POST /ui/sites` returns the new row HTML; `POST /ui/sites/{id}/delete` returns 200 empty body. | ✅ | 2026-05-12 |
| TASK-025 | Run `mise run pre-commit` and resolve any lint / type / format / coverage / secrets issues. Verify cov delta does not lower the floor. Result: 197 passed, total coverage 92.58% (floor 80%). | ✅ | 2026-05-12 |

### Implementation Phase 5: Documentation

- GOAL-005: Keep docs consistent with the new surface.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-026 | Update `README.md` "Configuration": document that sites can now be added via `/sites` UI / `POST /api/sites` / MCP `add_site`, and that `sites.toml` is still the on-disk backend. Show the `/sites` URL alongside `/`. | ✅ | 2026-05-12 |
| TASK-027 | Update `docs/prd.md` §4.1 / §5.5 to list the new HTTP routes and MCP tools. Note that selector inference (Phase 2) will extend the same `/sites` page rather than introduce a new surface. | ✅ | 2026-05-12 |
| TASK-028 | This plan: flip the front-matter `status` to `Completed` and mark each TASK row's checkbox + date as the phases land. | ✅ | 2026-05-12 |

## 3. Alternatives

- **ALT-001**: **CLI-only (`scripts/add_site.py <URL>`)**. Smaller diff (~50 lines) but adds a second input surface that Phase 2 selector-inference will need to either replicate or replace. Rejected: the migration cost outweighs the line count saving.
- **ALT-002**: **Migrate to a SQLite `sites` table in this plan**. Cleaner long-term home for dynamic per-site state. Rejected for now: no per-site dynamic state exists in Phase 1; introducing a table and a migration path here adds risk without enabling new functionality. Will be re-evaluated at the start of the Phase-2 selector-inference plan, at which point the GUI route paths remain unchanged.
- **ALT-003**: **Have `add_site` re-serialize the whole `sites.toml` via `tomli_w`**. Simpler code but discards human-added comments. Rejected per NFR-002.
- **ALT-004**: **Skip SSRF guards** on the assumption of 127.0.0.1 binding. Rejected: the same process is reachable over Tailscale (NFR-005), and `discover` is the one endpoint that fetches arbitrary user-controlled URLs. Cost of guarding is low.
- **ALT-005**: **Auto-add the first discovered candidate without confirmation**. Rejected: sites commonly expose both a category-specific feed and a firehose; the operator should pick.

## 4. Dependencies

- **DEP-001**: `httpx` (existing) — used for the discovery fetch via `components.http_client`.
- **DEP-002**: `selectolax` (existing) — used to parse `<link rel="alternate">` from HTML heads.
- **DEP-003**: `feedparser` (existing) — used to validate candidate feeds (`entries >= 1`, bozo check).
- **DEP-004**: `tomllib` (stdlib, already used in `config/sites.py`) — read side of `sites.toml`.
- **DEP-005**: `pydantic` (existing) — `SiteEntryInput` validators.
- **DEP-006**: `fastapi` / `fastmcp` / `jinja2` (existing) — HTTP, MCP, and HTMX surfaces.

## 5. Files

- **FILE-001**: `src/loose_feeds/domain/discover.py` (new) — `discover_site`, `DiscoveryCandidate`, `DiscoveryResult`, discovery exceptions, slugify helpers.
- **FILE-002**: `src/loose_feeds/domain/sites.py` (new) — `list_sites`, `add_site`, `delete_site`, `SiteEntryInput`, site exceptions, atomic TOML writer.
- **FILE-003**: `src/loose_feeds/api/sites.py` (new) — FastAPI router for `/api/sites/*` and `/api/sites/discover`.
- **FILE-004**: `src/loose_feeds/api/app.py` (edit) — register the new router.
- **FILE-005**: `src/loose_feeds/mcp/server.py` (edit) — register `discover_site` / `add_site` / `list_sites` / `delete_site` tools and error mappings.
- **FILE-006**: `src/loose_feeds/web/routes.py` (edit) — add `/sites` and `/ui/sites/*` routes.
- **FILE-007**: `src/loose_feeds/web/templates/sites.html` (new) — main page.
- **FILE-008**: `src/loose_feeds/web/templates/_candidates.html` / `_site_row.html` / `_discovery_error.html` (new) — HTMX fragments.
- **FILE-009**: `src/loose_feeds/web/templates/cards.html` (edit) — nav link to `/sites`.
- **FILE-010**: `src/loose_feeds/scheduler/` and / or `src/loose_feeds/ingest/pipeline.py` (edit if TASK-016 finds caching) — reload `sites.toml` per ingest tick.
- **FILE-011**: `tests/domain/test_discover.py` (new), `tests/domain/test_sites.py` (new), `tests/api/test_sites.py` (new), `tests/mcp/test_sites_tools.py` (new), `tests/web/test_sites_ui.py` (new), `tests/scheduler/test_runner_sites_reload.py` (new — owns TEST-015).
- **FILE-012**: `CLAUDE.md`, `README.md`, `docs/prd.md` (edits per TASK-012, TASK-026, TASK-027).

## 6. Testing

- **TEST-001**: REQ-001 happy path — `discover_site` against fixture HTML with one `<link rel="alternate">` returns one validated candidate (TASK-017).
- **TEST-002**: REQ-001 multi-candidate — RSS + Atom both surfaced (TASK-017).
- **TEST-003**: REQ-001 redirect handling — relative `href` resolves against final response URL (TASK-017).
- **TEST-004**: REQ-001 the URL is itself a feed → candidate returned (TASK-017).
- **TEST-005**: REQ-001 bozo / zero-entry feeds are dropped (TASK-017).
- **TEST-006**: SEC-001 scheme rejection (`file://`) → `UnsafeURLError` (TASK-018).
- **TEST-007**: SEC-001 private-IP rejection (`127.0.0.1`, `10.x`, `::1`) → `UnsafeURLError` (TASK-018).
- **TEST-008**: NFR-001 timeout / oversized body handling (TASK-019).
- **TEST-009**: REQ-002 add → list round-trip; duplicate id → 409; duplicate feed_url → 409 (TASK-020).
- **TEST-010**: REQ-003 delete missing → 404 (TASK-020).
- **TEST-011**: NFR-002 comments preserved after add (TASK-021).
- **TEST-012**: REQ-005 HTTP endpoints — status + JSON shape parity (TASK-022).
- **TEST-013**: REQ-006 MCP tools — payload parity with HTTP, `ValueError` mapping for both site exceptions (TASK-023).
- **TEST-014**: REQ-007 HTMX UI — page render, discovery fragment, add fragment, delete fragment (TASK-024).
- **TEST-015**: REQ-008 ingest reload — write a new entry, trigger one ingest tick, assert the new feed was fetched (uses an in-memory HTTP mock for the feed) (TASK-016 test).

## 7. Risks & Assumptions

- **RISK-001**: Sites that gate HTML behind a JS-rendered shell will not expose `<link rel="alternate">` on the raw HTML response. Mitigation: in this plan, accept that such sites return zero candidates and the operator falls back to pasting the feed URL directly. Phase 2 selector inference is the proper remedy.
- **RISK-002**: `feedparser` is permissive enough to accept partial / malformed feeds (bozo = True with entries present). The TASK-017 test pins the policy "keep iff `entries >= 1` even if bozo". If a future feed is added that surfaces bozo entries we do not want, tighten there.
- **RISK-003**: Atomic write on macOS APFS works for the same-volume `<path>.tmp` → `<path>` flow used here, but operators who symlink `sites.toml` across volumes will get `EXDEV`. Mitigation: log and surface a clear error if `os.replace` fails; do not attempt cross-volume copy.
- **RISK-004**: The HTMX UI is unauthenticated and bound to 127.0.0.1 (NFR-005). An operator who reverse-proxies the port without adding auth would expose `add_site` / `delete_site` to the network. Mitigation: explicit warning in the README "Configuration" section update (TASK-026).
- **RISK-005**: SEC-001's `_safe_fetch` performs `getaddrinfo` before each request, leaving a TOCTOU window vs. the kernel's connect-time resolve (DNS rebinding). Closing this requires IP-pinning the resolved address into the `httpx` transport. Deferred while the deployment model is loopback / Tailscale; revisit if the surface is ever exposed to untrusted networks.
- **RISK-006**: Discover and add are not transactional. Between an operator reading discover candidates and submitting one, another operator (or the same one in a second tab) may add an entry that collides on `id` or canonical `feed_url`. Mitigation: rely on `SiteAlreadyExistsError` at `add_site` time (REQ-002) and surface the resulting 409 in the HTMX fragment. The plan does not introduce a reservation step — the race window is small in a single-tenant deployment.
- **ASSUMPTION-001**: `components.http_client` is an `httpx.AsyncClient` configured with reasonable defaults. Verified by reading `Components` in `src/loose_feeds/domain/components.py` before TASK-002.
- **ASSUMPTION-002**: `respx` is acceptable as a dev-only dep if `MockTransport` proves too verbose for the discovery tests. Prefer `MockTransport` first.

## 8. Related Specifications / Further Reading

- [`docs/prd.md`](../docs/prd.md) §4.1 (direct URL add), §5.1 (ingest), §8 (phasing) — the recommendation-only architecture and phase boundaries this plan extends.
- [`plan/feature-mvp-1.md`](feature-mvp-1.md) — REQ-001 / REQ-002 / REQ-010 / PAT-002 / PAT-004 / NFR-005 are inherited from this plan.
- [`plan/refactor-recommendation-only-1.md`](refactor-recommendation-only-1.md) — establishes the PAT-002 shared-domain-function pattern (`submit_url`) that this plan mirrors for `discover_site` / `add_site` / `delete_site`.
- [`src/loose_feeds/domain/submit.py`](../src/loose_feeds/domain/submit.py) — reference implementation for the PAT-002 pattern.
- [`src/loose_feeds/config/sites.py`](../src/loose_feeds/config/sites.py) — current read path for `sites.toml`; the new write path must produce files this loader accepts.
- [RSS / Atom autodiscovery — RFC 5023 §8.1 and the original feed autodiscovery spec](https://www.rssboard.org/rss-autodiscovery) — the contract this plan's discovery layer targets.

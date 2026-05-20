---
goal: Refit Loose Feeds to a recommendation-only layer, retaining a two-choice signal UI and adding a user URL submission path
version: 1.3
date_created: 2026-05-11
last_updated: 2026-05-11
owner: irisTa56
status: 'Completed'
tags: [refactor, scope-reduction, feature]
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

This plan narrows Loose Feeds to a recommendation-only layer. The MVP shipped a six-state lifecycle (`pending → recommended → {rejected, read, stocked} → archived`) on the premise that Loose Feeds would also act as a reading queue handed off to an external knowledge tool. That handoff is being dropped: downstream readers can subscribe to recommended articles through the existing HTTP / MCP surfaces and own their own reading state, so Loose Feeds no longer needs to model `read`, `stocked`, or `archived` internally.

What stays:

- RSS / direct-scrape ingest and the ingest scheduler.
- The recommendation pipeline driven by an external recommender via MCP (`list_pending_articles`, `mark_recommended`, `mark_rejected`, `search_articles`, ...).
- The HTMX card UI on `status=recommended`, narrowed to two actions (`Interested` / `Not interested`) so the recommender keeps a clean positive / negative feedback channel.

What changes:

- The state machine collapses to `pending → {recommended, rejected, interested}`.
- The user-side write surface narrows to two explicit endpoints per action (no more `to`-keyed transition body).
- `POST /api/stack` and the MCP `stack_url` tool — which inserted as `stocked` to bypass recommendation — are replaced by a user submission path that inserts as `pending`, so user-submitted URLs flow through the same recommender pass as RSS-ingested ones.

Loose Feeds has no production deployment and no documented external clients of `/api/stack` or the consumer-driven `archived` transition, so removals are clean (no deprecation shims, no migration script).

## 1. Requirements & Constraints

### Functional

- **REQ-001**: Collapse the state machine to `Status = Literal["pending", "recommended", "rejected", "interested"]` and `Actor = Literal["recommender", "user"]`. `ALLOWED_TRANSITIONS` is exactly four entries:
  - `("pending", "recommended"): "recommender"`
  - `("pending", "rejected"): "recommender"`
  - `("recommended", "interested"): "user"`
  - `("recommended", "rejected"): "user"`
- **REQ-002**: Drop `stocked`, `archived`, `read` from the type union, the SQLite enum-like usage, and every reference in code / tests / docs. The `consumer` actor is removed.
- **REQ-003**: Delete `POST /api/stack` (which inserted as `stocked`) and the `stack_url` MCP tool. Replace with a user-submission path that inserts as `pending`:
  - HTTP: `POST /api/articles` with body `{"url": "...", "source_hint": "..."}` returning `{"id", "canonical_url", "created"}`.
  - MCP: `submit_url(url, source_hint=None)` with the same payload shape.
  - Both delegate to a single domain function `submit_url(url, components, source_hint=None) -> SubmitResult` in `src/loose_feeds/domain/submit.py`. PAT-002 (single shared entry point for the user-submission flow) is preserved.
- **REQ-004**: Keep the HTMX triage UI, narrowed to two actions:
  - `Interested` → `POST /ui/articles/{id}/interested` → state-machine `recommended → interested` (actor=`user`).
  - `Not interested` → `POST /ui/articles/{id}/rejected` → state-machine `recommended → rejected` (actor=`user`).
  - `Read` and `Stock` buttons are removed from `cards.html`. The action handler's `ACTIONS` dict is reduced to these two entries.
- **REQ-005**: Replace `POST /api/articles/{id}/status` with a narrowed JSON surface for user actions: `POST /api/articles/{id}/interested` and `POST /api/articles/{id}/rejected`. The HTMX UI and these JSON endpoints both delegate to `apply_transition` in [`api/transitions.py`](../src/loose_feeds/api/transitions.py), so error mapping (404 / 409) stays consistent across HTTP and HTMX.
- **REQ-006**: Keep MCP tools `list_pending_articles`, `get_article_content`, `get_user_history`, `mark_recommended`, `mark_rejected`, `search_articles`. Replace `stack_url` with `submit_url` (REQ-003). Optionally add `mark_interested(id)` / `mark_user_rejected(id)` MCP tools so an agent context can drive the same user-actor transitions the HTMX UI does — included as TASK-009b but flagged optional. Note: `get_user_history`'s `status` parameter is typed `Status`, so narrowing `Status` per REQ-001 narrows the tool's accepted schema. This is intentional (callers should not be asking for `stocked` / `archived` / `read` anyway) but is a public-schema change worth noting in CLAUDE.md.
- **REQ-007**: Keep `POST /api/jobs/ingest` and the APScheduler ingest job. RSS / direct-scrape ingest is in scope.
- **REQ-008**: Narrow `GET /api/articles?status=<state>` to validate `status` against the new `Status` Literal (`pending` / `recommended` / `rejected` / `interested`). Unknown values return HTTP 422 via FastAPI's standard query validation. This closes the loophole where lingering rows with retired status strings (`stocked` / `archived` / `read`) could be retrieved via `?status=stocked` even after the write surface dropped them, and keeps the API contract aligned with the new state machine.
- **REQ-009**: Update [`docs/prd.md`](../docs/prd.md), [`README.md`](../README.md), and [`CLAUDE.md`](../CLAUDE.md) to reflect the new state machine, the user-submission feature, and the two-button UI. `docs/prd.md` is the canonical public spec and currently documents the six-state lifecycle, the `stack_url` MCP tool, `POST /api/stack`, and the three-action UI in detail — every one of those sections needs to be brought in line with the new contract.

### Non-functional

- **NFR-001**: No production data, no compatibility surface. Operators of pre-refactor deployments wipe the local SQLite database and LanceDB directory before the first run after this refactor lands (TASK-014), so no `stocked` / `archived` / `read` rows can survive into the new state machine. No migration script is needed and no dead-row cleanup is needed.
- **NFR-002**: LanceDB schema unchanged. PAT-005 (status lives only in SQLite) holds.
- **NFR-003**: Test coverage gate (`--cov-fail-under=80` with branch coverage) is preserved. Coverage runs against the post-refactor module set.

### Constraints

- **CON-001**: `mise run pre-commit` must pass at the end of every phase.
- **CON-002**: No backwards-compatibility shims. There are no documented external clients of the removed endpoints.
- **CON-003**: `filterwarnings = ["error::ResourceWarning"]` remains. Async fixtures touched by this refactor must continue to `aclose()` their clients.

### Guidelines / patterns

- **PAT-001**: Single state-machine entry point (`domain/state_machine.py::transition`). Allow-table shrinks to four entries; the function and its error classes are unchanged.
- **PAT-002**: User submission shares a single domain function across HTTP and MCP (`domain/submit.py::submit_url`). Same pattern the previous `stack_url` followed; we are renaming the function and changing the inserted status, not the pattern.
- **PAT-004**: Article id remains `SHA-256(canonical_url)[:32]`. Unchanged.
- **PAT-005**: Status lives only in SQLite. Unchanged.
- **GUD-001**: Feature-boundary package split. `web/` is retained for the narrowed UI. `domain/`, `api/`, `mcp/`, `ingest/`, `embed/`, `store/`, `config/`, `scheduler/` are retained.

## 2. Implementation Steps

### Implementation Phase 1: Domain — state machine and `submit_url`

- GOAL-001: Lock the new contract in the domain layer so the API / MCP / UI work in Phase 2 compiles against a stable target.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-001 | In [`src/loose_feeds/domain/state_machine.py`](../src/loose_feeds/domain/state_machine.py) set `Status = Literal["pending", "recommended", "rejected", "interested"]` and `Actor = Literal["recommender", "user"]`. Rewrite `ALLOWED_TRANSITIONS` to the four entries in REQ-001. Keep `IllegalTransitionError`, `ArticleNotFoundError`, and `transition()` signatures byte-identical. | ✅ | 2026-05-11 |
| TASK-002 | Create `src/loose_feeds/domain/submit.py` (new file) with `async def submit_url(url, components, *, source_hint=None) -> SubmitResult` and a `SubmitError` exception. Body is the old `stack_url` flow with one line changed: the `insert_article` call uses `status="pending"` instead of `status="stocked"`. Move the RISK-005 SSRF comment over. Re-export from `domain/__init__.py` if other modules use the indirect import path. | ✅ | 2026-05-11 |
| TASK-003 | Delete `src/loose_feeds/domain/stack.py` and `tests/domain/test_stack.py`. The shared logic now lives in `domain/submit.py`. | ✅ | 2026-05-11 |
| TASK-004 | Add `tests/domain/test_submit.py` (new file) mirroring the old stack tests: happy path inserts as `pending`, re-submission of the same canonical URL is a no-op (`created=False`), `httpx.HTTPError` surfaces as `SubmitError("fetch failed for ...")`, the `IntegrityError` race test (pre-seed the winning row, force `get_by_canonical_url` to miss once, let real SQLite raise — same recipe `tests/domain/test_stack.py` used for PAT-002). | ✅ | 2026-05-11 |
| TASK-005 | Update [`tests/domain/test_state_machine.py`](../tests/domain/test_state_machine.py) to (a) exercise all four allowed transitions, (b) assert previously-allowed transitions (`recommended → read`, `recommended → stocked`, `stocked → archived`) raise `IllegalTransitionError`, (c) assert `consumer` actor is rejected, (d) assert `user` actor is rejected on the recommender-only edges (the two `pending → recommended` and `pending → rejected` rows). | ✅ | 2026-05-11 |

Completion criterion: `mise run qa:py:test -- tests/domain/` passes. `mise run qa:py:type` may still fail at the still-un-refactored API / MCP / UI layers — that is expected and unblocks Phase 2.

### Implementation Phase 2: API, MCP, and UI surface

- GOAL-002: Wire the new submission path, the narrowed transition endpoints, and the two-button UI to the domain contract from Phase 1.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-006 | Replace `src/loose_feeds/api/routes_stack.py` with `src/loose_feeds/api/routes_submit.py`: a `POST /api/articles` handler taking `{"url", "source_hint"}`, delegating to `submit_url`, mapping `SubmitError → HTTP 502`. Rename the response model fields to match (`ArticleSubmitResponse{id, canonical_url, created}`). Update `api/app.py` to include the new router and drop the old stack router. | ✅ | 2026-05-11 |
| TASK-007 | In [`src/loose_feeds/api/routes_articles.py`](../src/loose_feeds/api/routes_articles.py) replace `POST /api/articles/{id}/status` with two handlers: `POST /api/articles/{id}/interested` and `POST /api/articles/{id}/rejected`. Both call `apply_transition(meta, id, target, "user")` with the appropriate target state and an empty body. Per REQ-008, change `list_articles`' `status` parameter type from `str` to `Status` (imported from `domain.state_machine`) so the Literal narrowing is enforced by FastAPI's query validation. The `status is None` 400 branch stays; unknown statuses now produce 422 instead of returning empty results. Delete the `TransitionBody` model. Implementation: handler functions named `record_interest` / `record_rejection` rather than `mark_*` to avoid grep / refactor collision with the MCP `mark_recommended` / `mark_rejected` tools, which carry recommender-actor semantics on `pending` rows; the user-actor distinction is encoded by the verb. | ✅ | 2026-05-11 |
| TASK-008 | In [`src/loose_feeds/api/transitions.py`](../src/loose_feeds/api/transitions.py) keep `apply_transition` exactly as-is. It now sees only `interested` / `rejected` as user-driven targets; no signature change. | ✅ | 2026-05-11 |
| TASK-009 | In [`src/loose_feeds/mcp/server.py`](../src/loose_feeds/mcp/server.py) remove `stack_url_impl` / `stack_url_tool` / the `StackError` import. Add `submit_url_impl` and a `submit_url` tool registration that mirrors the old `stack_url` shape but delegates to `domain.submit.submit_url`. | ✅ | 2026-05-11 |
| ~~TASK-009b~~ | **Withdrawn 2026-05-11.** Originally optional: add `mark_interested_impl` and `mark_user_rejected_impl` plus their MCP tool registrations so an agent context can drive the same user-actor transitions the HTMX UI does. The plan let this be skipped if user signals only flow through the UI; that is the path taken — no MCP user-actor tools shipped. | — | — |
| TASK-010 | In [`src/loose_feeds/web/routes.py`](../src/loose_feeds/web/routes.py) reduce the `ACTIONS` dict to `{"interested": "interested", "rejected": "rejected"}` and update the route shape to `POST /ui/articles/{id}/{action}` accordingly. The handler still calls `apply_transition`; no other change. Update [`src/loose_feeds/web/templates/cards.html`](../src/loose_feeds/web/templates/cards.html) to render two buttons (`Interested` / `Not interested`) pointing at the new action paths. Delete the `Read` and `Stock` buttons. | ✅ | 2026-05-11 |
| TASK-010b | Update [`src/loose_feeds/ingest/extract.py`](../src/loose_feeds/ingest/extract.py) docstring at line 22 to replace the `notably stack_url` reference with `notably submit_url`. The `propagate_http_error=True` mode is still used (now by `submit_url`); only the prose reference changes. | ✅ | 2026-05-11 |
| TASK-011a | Update [`tests/api/test_routes.py`](../tests/api/test_routes.py) (the single flat file that today holds both stack and transition cases): rename / rewrite the `test_stack_*` cases (currently asserting `status == "stocked"`) as `test_submit_*` cases asserting `status == "pending"` against `POST /api/articles`; rewrite the transition cases that today post `{"to": "read", "actor": "user"}` to instead `POST /api/articles/{id}/interested` and assert `status == "interested"` (and an analogous case for `/rejected`); add a 422 case for `GET /api/articles?status=stocked` (REQ-008 narrowing). Delete cases that exercised the deleted `to: "stocked"` / `to: "archived"` / consumer-actor paths. | ✅ | 2026-05-11 |
| TASK-011b | Update [`tests/mcp/test_tools.py`](../tests/mcp/test_tools.py): `submit_url` tool present in `mcp.list_tools()`, `stack_url` absent; rewrite the `stack_url`-tool happy path (currently asserts `status == "stocked"`, line 183) as a `submit_url` happy path asserting `status == "pending"`; rewrite or remove any test that calls `get_user_history` with `status="stocked"` / `"archived"` / `"read"`. If TASK-009b is included, exercise `mark_interested` and `mark_user_rejected` against the same fakes used for `mark_recommended`. Implementation: also added `test_mark_rejected_illegal_transition_raises` to close a pre-existing error-mapping symmetry gap — the `(IllegalTransitionError, StaleStateError)` branch in `mark_rejected_impl` (mcp/server.py:120-121) was uncovered while the parallel branch in `mark_recommended_impl` was tested, exactly the asymmetry CLAUDE.md's testing policy warns against. | ✅ | 2026-05-11 |
| TASK-011c | Update [`tests/web/test_cards.py`](../tests/web/test_cards.py): the assertion that an action button transitions an article to `read` (line 80) becomes an assertion of `interested`; ensure the test fixture renders exactly two buttons (`Interested` / `Not interested`). Drop any case exercising the deleted `Stock` button. | ✅ | 2026-05-11 |

Completion criterion: `mise run pre-commit` passes. The following greps over `src/` and `tests/` return zero hits (CLAUDE.md / README.md hits are fixed in Phase 3 and excluded):

- `rg 'stack_url|/api/stack|StackError' src tests`
- `rg '"stocked"|"archived"' src tests`
- `rg '"read"' src/loose_feeds/web tests/api tests/mcp tests/web`
- `rg 'TransitionBody|"consumer"' src tests`

Implementation note: [`tests/domain/test_search.py`](../tests/domain/test_search.py) seeded a row with `status="stocked"` as a third distinct state for the multi-status search case. The plan's grep allowlist excluded `tests/domain/` (TASK-005 needs retired-status literals there), so this row would have slipped through. Swapped to `status="interested"` as broken-window cleanup so no test fixture seeds a status that the new `Status` Literal no longer admits.

### Implementation Phase 3: Documentation alignment

- GOAL-003: Bring repo docs and the prior MVP plan in line with the new surface.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-012 | Update [`CLAUDE.md`](../CLAUDE.md) end-to-end. Concrete edits: (a) rewrite the PAT-002 bullet (`stack_url is shared` paragraph, line ~41) to describe `submit_url` (HTTP `POST /api/articles` + MCP `submit_url`, inserts as `pending`); (b) update the state-machine bullet's allowed-transitions and error-mapping description for both HTTP (the two new `POST /api/articles/{id}/interested` and `.../rejected` endpoints) and MCP; (c) edit the `fetch_and_extract has two modes` paragraph (line ~45) so the stack-flow example becomes a submit-flow example and `StackError` becomes `SubmitError`; (d) edit the example command `uv run pytest -k stack -q` (line ~23) to use a current keyword (`-k submit` or `-k transition`); (e) update the Testing-policy section's PAT-002 / PAT-005 examples (lines ~60, ~62) so `tests/domain/test_stack.py` becomes `tests/domain/test_submit.py` and the prose matches the new race-test location. Note the `get_user_history` schema narrowing called out in REQ-006. | ✅ | 2026-05-11 |
| TASK-012b | Update [`docs/prd.md`](../docs/prd.md). Concrete edits, all keeping the document's structure intact:  (a) §2 Background — drop "Consumers read the resulting 'stocked' list" and "Loose Feeds itself does not push to any external library" → reframe as "Loose Feeds exposes the recommended list via HTTP / MCP; readers / agents own their downstream state." (b) §3 architecture block — remove the "External consumers ... Read stocked list" line; the only external actor besides the user is the recommender. (c) §4.1 — "three actions" → "two actions: *Interested* → `interested`, *Not interested* → `rejected`"; "Direct-add of arbitrary URLs into `stocked`" → "Direct submission of arbitrary URLs as `pending`, queued for the next recommender pass." (d) §5.3 state-machine table and "Allowed transitions" list — collapse to the four states / four edges of REQ-001 (`pending`, `recommended`, `rejected`, `interested`; `consumer` actor removed). (e) §5.4 MCP table — replace the `stack_url` row with `submit_url(url, source_hint)` "Add a URL as `pending` for the next recommender pass." Optionally list `mark_interested` / `mark_user_rejected` if TASK-009b is taken. (f) §5.5 HTTP API table — replace `/api/stack` (POST) with `POST /api/articles` (submit as `pending`); replace `POST /api/articles/<id>/status` with the two narrowed endpoints. Fix the "Card-UI actions" paragraph to enumerate the two new actions. (g) §8 Phase 1 description — "card stack with three actions" → "card stack with two actions"; drop "stocked-list HTTP API"; mention the user-submission path. (h) §10 Rejected Alternatives — no change needed unless an alternative becomes inapplicable. | ✅ | 2026-05-11 |
| TASK-013 | Update [`README.md`](../README.md) to describe Loose Feeds as a recommendation layer with (a) RSS / scrape ingest, (b) recommender-driven scoring via MCP, (c) a two-button signal UI on recommended cards, (d) a user URL submission path. Link to `docs/prd.md` as the authoritative spec rather than restating it. | ✅ | 2026-05-11 |
| TASK-014 | Add a `## Resetting local state` heading to [`README.md`](../README.md) with a one-line operator note: pre-refactor deployments must drop the local SQLite DB and LanceDB directory before first run (no migration). Provide the `rm` command resolved against `AppSettings().data_dir`. NFR-001 is the rationale. | ✅ | 2026-05-11 |
| TASK-015 | Mark [`plan/feature-mvp-1.md`](feature-mvp-1.md) status as `Superseded in part` in its front-matter, and add a one-line banner under the H1 pointing to this plan. The MVP plan's stack / triage-UI / state-machine entries no longer reflect reality. | ✅ | 2026-05-11 |

Completion criterion: `mise run pre-commit` passes including `mise run qa:md` (rumdl). `mise run check:links` (manual, network-bound) passes against any new links.

## 3. Alternatives

- **ALT-001**: Drop the in-app signal UI entirely and rely on out-of-band signals (downstream readers' clip / save events). Rejected: such events live in the downstream system and have no direct mapping back to a Loose Feeds article id without an integration that this plan does not specify, and a save-or-not non-event is too sparse to serve as the negative signal. A two-button UI is the minimum surface that still produces both halves of the signal.
- **ALT-002**: Keep `read` and `stocked` as distinct user-end states and let the UI offer three buttons. Rejected: both encode the same "interested" signal for the recommender, and the original three-way distinction was tied to an external reading-queue handoff that is no longer Loose Feeds' responsibility. A single `interested` state is cheaper and equally expressive.
- **ALT-003**: Reuse `recommended → rejected` for the user-driven negative path with `actor="user"` (so `rejected` covers both recommender-rejected-from-pending and user-rejected-from-recommended). Adopted (REQ-001's fourth allow-table entry). A distinct `user_rejected` state was rejected because the recommender does not need to disambiguate the two for prompt construction; if it ever does, a `from_status` lookup against `history` is enough.
- **ALT-004**: Soft-deprecate `/api/stack` and the `stack_url` MCP tool (return 410 Gone, keep the symbols around). Rejected: there are no documented external clients, so the deprecation surface would only add maintenance cost.

## 4. Dependencies

- **DEP-001**: [plan/feature-mvp-1.md](feature-mvp-1.md) — the MVP plan this refactor partially supersedes; the patterns it established (PAT-001 / PAT-002 / PAT-004 / PAT-005) are reused unchanged.

## 5. Files

- **FILE-001**: [`src/loose_feeds/domain/state_machine.py`](../src/loose_feeds/domain/state_machine.py) — new `Status` / `Actor` / `ALLOWED_TRANSITIONS`.
- **FILE-002**: `src/loose_feeds/domain/submit.py` — new file, replaces `domain/stack.py`. Inserts as `pending`.
- **FILE-003**: `src/loose_feeds/domain/stack.py` — delete.
- **FILE-004**: `src/loose_feeds/api/routes_submit.py` — new, `POST /api/articles`.
- **FILE-005**: `src/loose_feeds/api/routes_stack.py` — delete.
- **FILE-006**: [`src/loose_feeds/api/routes_articles.py`](../src/loose_feeds/api/routes_articles.py) — replace status endpoint with two narrowed action endpoints; keep `GET /api/articles`.
- **FILE-007**: [`src/loose_feeds/api/transitions.py`](../src/loose_feeds/api/transitions.py) — unchanged.
- **FILE-008**: [`src/loose_feeds/api/app.py`](../src/loose_feeds/api/app.py) — both the `from loose_feeds.api import ... routes_stack` import (line 114) and the `app.include_router(routes_stack.router)` line (118) swap to `routes_submit`.
- **FILE-009**: [`src/loose_feeds/web/routes.py`](../src/loose_feeds/web/routes.py) — reduce `ACTIONS` to two entries; route paths use `interested` / `rejected`.
- **FILE-010**: [`src/loose_feeds/web/templates/cards.html`](../src/loose_feeds/web/templates/cards.html) — two buttons (`Interested` / `Not interested`), drop `Read` and `Stock`.
- **FILE-011**: [`src/loose_feeds/mcp/server.py`](../src/loose_feeds/mcp/server.py) — replace `stack_url` tool with `submit_url`; optionally add `mark_interested` / `mark_user_rejected` (TASK-009b).
- **FILE-012**: [`docs/prd.md`](../docs/prd.md), [`CLAUDE.md`](../CLAUDE.md), [`README.md`](../README.md) — documentation alignment. `docs/prd.md` carries the canonical spec edits (state-machine table, MCP / HTTP API tables, §4.1 UI, §8 phasing). README adds a `## Resetting local state` operator note and links out to `docs/prd.md`.
- **FILE-013**: [`plan/feature-mvp-1.md`](feature-mvp-1.md) — front-matter status update + banner.
- **FILE-014**: Tests:
  - `tests/domain/test_stack.py` → renamed and rewritten as `tests/domain/test_submit.py`.
  - `tests/api/test_routes.py` updated in place (single flat file holding both stack and transition cases — TASK-011a).
  - `tests/mcp/test_tools.py` updated in place (TASK-011b).
  - `tests/web/test_cards.py` updated in place (TASK-011c).
- **FILE-015**: [`src/loose_feeds/ingest/extract.py`](../src/loose_feeds/ingest/extract.py) — docstring reference to `stack_url` updated to `submit_url` (TASK-010b). No behavior change.

## 6. Testing

- **TEST-001**: State-machine allow-table — four positive cases, plus negative cases for each previously-allowed transition (`recommended → read|stocked`, `stocked → archived`) and for actor-mismatch (`recommender` on user edges, `user` on recommender edges, `consumer` anywhere).
- **TEST-002**: `submit_url` domain — happy path inserts `pending`, duplicate URL is a no-op (`created=False`), `httpx.HTTPError` raises `SubmitError`, real-SQLite IntegrityError race path (PAT-002 contract retained, just renamed).
- **TEST-003**: HTTP `POST /api/articles` — happy path returns `{id, canonical_url, created=True}`, fetch failure returns 502, duplicate returns 200 with `created=False`.
- **TEST-004**: HTTP user actions — `POST /api/articles/{id}/interested` and `.../rejected` succeed against `recommended` rows, return 409 against `pending` / terminal rows, return 404 on unknown id. `GET /api/articles?status=<state>` returns 422 for retired values (`stocked` / `archived` / `read`) per REQ-008.
- **TEST-005**: MCP surface — `submit_url` tool present in `mcp.list_tools()`, `stack_url` absent; happy path mirrors TEST-003. If TASK-009b is included, `mark_interested` / `mark_user_rejected` are exercised too.
- **TEST-006**: HTMX UI — `cards.html` renders exactly two buttons per recommended card pointing at `/ui/articles/{id}/interested` and `/ui/articles/{id}/rejected`. Action handler returns empty `outerHTML` body, matching the existing HTMX swap contract.
- **TEST-007**: Coverage floor — `mise run qa:py:test` keeps passing under `--cov-fail-under=80` with branch coverage on the new module set. The `propagate_http_error=True` branch of `ingest/extract.py` is now exercised via the `submit_url` tests instead of the `stack_url` tests.

## 7. Risks & Assumptions

- **RISK-001**: Coverage regression in [`src/loose_feeds/domain/state_machine.py`](../src/loose_feeds/domain/state_machine.py) due to the smaller allow-table. **Mitigation**: TEST-001 covers all four positive edges plus representative actor-mismatch negatives, matching the shape of the current test.
- **RISK-002**: The optional MCP user-action tools (TASK-009b) are easy to forget. **Mitigation**: TASK-009b explicitly flags the decision as a precondition for Phase 2 start.
- **RISK-003**: `submit_url`'s SSRF surface is identical to the old `stack_url`'s. **Mitigation**: Carry RISK-005's TODO comment from `domain/stack.py` to `domain/submit.py` verbatim. SSRF mitigation is still deferred per the MVP plan; this refactor does not regress the posture but also does not improve it.
- **RISK-004**: An operator forgets to wipe the local DB (TASK-014) before first run, leaving rows with `status` in (`read`, `stocked`, `archived`) under the new schema. **Mitigation**: REQ-008 narrows `GET /api/articles?status=<state>` to validate against the new `Status` Literal, so retired status strings return HTTP 422 and the lingering rows become unreachable through every supported write **and** read path. TASK-014 still documents the wipe as the cleaner remedy. The remaining risk surface (direct SQLite queries against the file) is out of scope for the API contract.
- **ASSUMPTION-001**: External recommenders read recommended articles via `GET /api/articles?status=recommended` and the `get_user_history` MCP tool. No push-side notification is added in this refactor.
- **ASSUMPTION-002**: Two buttons (`Interested` / `Not interested`) are sufficient signal granularity for the recommender. If a future requirement distinguishes finer-grained positive signals (for example "interested-and-read" vs. "interested-but-deferred"), the allow-table can grow without breaking this plan's contract.

## 8. Related Specifications / Further Reading

- [plan/feature-mvp-1.md](feature-mvp-1.md) — MVP plan whose stack / UI / state-machine portions this refactor supersedes.

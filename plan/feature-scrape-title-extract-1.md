---
goal: Extract article titles from HTML during scrape and submit ingest so `articles.title` is populated for scrape-backed sources, and backfill existing `title IS NULL` rows once within this plan's lifecycle.
version: 1.0
date_created: 2026-05-20
owner: irisTa56
status: 'Completed'
tags: ['feature', 'ingest', 'extract', 'recovery']
---

# Introduction

![Status: Completed](https://img.shields.io/badge/status-Completed-brightgreen)

> **Post-completion note (2026-05-20, revised).** Two scope events
> happened during execution. (a) The recovery script
> (`scripts/backfill_titles_v1.py`), the run report
> (`plan/recovery/feature-scrape-title-extract-1-20260520.md`), the
> domain primitive (`src/loose_feeds/domain/backfill_titles.py`), its
> tests, and the `MetadataStore.set_article_title_if_null` writer were
> all deleted after Phase 6 finished. Once the 76 `title IS NULL` rows
> drained to zero, those artefacts had no live caller and the project
> convention is not to retain dead code on the speculation of a future
> recovery campaign. Recovery execution: 76 rows considered, 76
> `filled`, 0 errors, 154.6 s wall-clock. Motivating incident
> `d5f9dbd6…` confirmed non-NULL after the run. The TASK rows below
> retain their `✓` marks as the historical record; the referenced files
> no longer exist in HEAD.
>
> (b) After Phase 6 finished, the user surfaced a residual gap: the
> motivating incident `d5f9dbd6…` had its title backfilled but was
> still `status='rejected'`, and the state machine's 4-edge table had
> no path back to `pending` — so the recommender could not re-evaluate
> it under the now-available title. `submit_url` was silently no-op'ing
> on existing rejected rows, swallowing the user's strongest "on-domain"
> signal. The plan was extended with **Phase 8** (REQ-1500 family,
> task rows TASK-1500…TASK-1508): a fifth state-machine edge
> `rejected → pending` by `user`, surfaced via `submit_url(revive_rejected=True)`
> with explicit opt-in (default raises `SubmitRejectedError`). With
> Phase 8 in place, fully closing the motivating incident no longer
> requires ad-hoc SQL — once the user re-submits `d5f9dbd6…`'s URL via
> the normal submit surface (HTMX / `POST /api/articles` / MCP), the
> row flips to `pending`. The Phase 8 TASK-1508 smoke was executed
> against the production SQLite via a direct call to `submit_url`'s
> domain function (the user's running loose-feeds server still has
> pre-Phase-8 code, so the HTTP / HTMX / MCP surfaces could not be
> exercised end-to-end without restart); the unit tests at each
> boundary layer carry the surface-level guarantees.
>
> Two design notes from execution that diverge from the plan as written:
>
> 1. **U+3000 escape**: trafilatura's `utils.trim()` collapses U+3000
>    via `str.split()` upstream of our `_normalise_title`, so the
>    REQ-1402 end-to-end guarantee required an additional helper —
>    `extract.py::_reconcile_title` re-reads the raw `<title>` via
>    selectolax and swaps it in when trafilatura's title agrees on
>    content but differs in whitespace.
> 2. **Embedder-less script bootstrap**: REQ-1406 forbids re-embedding
>    in backfill, so the deleted recovery script used a `_NullEmbedder`
>    stub instead of requiring `VOYAGE_API_KEY`. Recorded here so a
>    future recovery campaign (which will write a fresh script — none
>    of the `_v1` artefacts remain in HEAD) does not re-derive this
>    insight from scratch.

`fetch_and_extract` ([src/loose_feeds/ingest/extract.py](../src/loose_feeds/ingest/extract.py)) currently returns only the body text. Scrape-backed sites ([src/loose_feeds/ingest/scrape.py:100](../src/loose_feeds/ingest/scrape.py#L100), [src/loose_feeds/ingest/browser.py:681](../src/loose_feeds/ingest/browser.py#L681)) feed `title=None` into `_safe_insert` ([src/loose_feeds/ingest/pipeline.py:402](../src/loose_feeds/ingest/pipeline.py#L402)), and `submit_url` ([src/loose_feeds/domain/submit.py:175-181](../src/loose_feeds/domain/submit.py#L175-L181)) omits the title field entirely on insert. The result is that every scrape-origin and submit-origin row lands with `title IS NULL` in SQLite, even when the fetched HTML carries a usable `<title>` / OpenGraph / readability-extracted title.

The motivating incident: article `d5f9dbd6…` ([anthropic.com/engineering/claude-code-auto-mode](https://www.anthropic.com/engineering/claude-code-auto-mode)) — a scrape-backed Anthropic Engineering post — was rejected as `learn-triage:off-domain` partly because the recommender saw `title=null`. Body extraction had succeeded (17,340 chars in LanceDB), so the title gap is purely a missed-pickup in the extract path. The CLAUDE.md rationale for the existing `title=None` convention ("scrape entries always have title=None, summary=None, published_at=None") groups `title` with `published_at`, but the two are not symmetric: `published_at` is unrecoverable from URL-pattern enumeration as a matter of design (REQ-309 / REQ-310), whereas `title` is sitting in the HTML and is being discarded.

This plan changes `fetch_and_extract` to return body and title together via a single [`trafilatura.bare_extraction`](https://trafilatura.readthedocs.io/en/latest/corefunctions.html#trafilatura.bare_extraction) call (avoiding a second HTML parse), threads the title through the two ingest entry points (pipeline scrape and `submit_url`), and runs a one-shot recovery for the rows already in production with `title IS NULL`. The recovery is executed by the implementing agent during this plan's Phase 6 using the domain primitive directly — no permanent HTTP or MCP surface is added, because backfill has no recurring use case after the ingest paths start writing titles correctly.

## 1. Requirements & Constraints

- **REQ-1400**: `fetch_and_extract` and `fetch_and_extract_via_browser` MUST return a structured result carrying both `text: str` and `title: str | None`. The existing body-text contract (`""` ⇒ empty-extraction failure, `httpx.HTTPError` / `BrowserFetchError` propagates) is preserved on the `text` field; the `title` field is best-effort and a `None` return MUST NOT be elevated into a failure signal — title absence is independent of body absence.
- **REQ-1401**: A single `trafilatura.bare_extraction(html, include_formatting=False, include_comments=False, with_metadata=True, output_format="python")` call MUST be used so HTML parsing is not duplicated. The function returns a `trafilatura.settings.Document` (verified against trafilatura 2.0.0 at plan-write time) or `None`; body and title are read via attribute access — `result.text` and `result.title`. If the call raises (the same exception family that `trafilatura.extract` raises today) OR returns `None`, the function returns `ExtractedArticle("", None)` — treated as empty extraction per REQ-412. The `None`-return case happens whenever the extractor concludes the body is empty / unextractable; the title is structurally unreachable in that case because the library couples the two return paths. This is intentional and harmless: an empty body triggers the existing `"empty"` failure classification at the caller (REQ-412) so the row is either rejected (submit) or recorded as a failed entry (pipeline), and no title would have been persisted anyway. If a future plan changes that policy to "keep the row with a title", it MUST also switch to a two-pass extraction (`extract` for body, `bare_extraction` for title) — flagged as RISK-1404 so the coupling stays explicit.
- **REQ-1402**: Extracted titles MUST be normalised by `_normalise_title(raw)`: return `None` if `raw` is `None` or empty after `strip()`; otherwise apply `re.sub(r"[ \t\n\r\f\v]+", " ", raw).strip()` and truncate at `MAX_TITLE_CHARS = 500` (no ellipsis). The whitespace class is the ASCII-only set rather than `str.split()`'s default; the latter collapses U+3000 (full-width space) into ASCII space, which would silently mutate titles that intentionally use U+3000 as a separator — the project ingests sources where full-width spaces are meaningful, so the regex form is load-bearing. Newlines / tabs / form-feeds / vertical tabs ARE collapsed because they are layout artefacts of HTML rendering rather than authored title content.
- **REQ-1403**: Title precedence at the insert call site is "feed-side wins over extracted" — the existing RSS / Atom title (`FeedEntry.title`, set in [src/loose_feeds/ingest/rss.py:151](../src/loose_feeds/ingest/rss.py#L151)) MUST be used as-is when non-None and non-empty after `strip()`. The extracted title MUST be used as a fallback when the feed-side title is `None` or blank. The realistic production driver for the fallback path is scrape-backed sites: [src/loose_feeds/ingest/scrape.py:100](../src/loose_feeds/ingest/scrape.py#L100) and [src/loose_feeds/ingest/browser.py:681](../src/loose_feeds/ingest/browser.py#L681) construct `FeedEntry` with `title=None` by design (CON-1400). RSS / Atom rows almost always carry a feed-side title; the blank-string defensive branch exists for atypical feeds rather than as a primary code path. Tests cover both the scrape-driven case (TASK-1441) and the blank-feed-title defensive case (TASK-1442).
- **REQ-1404**: `submit_url` ([src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py)) MUST pass the extracted title to `insert_article`. The submit path has no feed-side title source, so the extracted title is the only available value; absence remains `None`. The existing emptiness check (`if not extracted.text.strip(): raise SubmitError(...)`) MUST run on the body, not on the title — a row with a usable body but no extractable title MUST be inserted (with `title=None`), and a row with an empty body MUST be rejected regardless of whether a title was available. TASK-1443 pins both halves of this rule.
- **REQ-1405**: A new `MetadataStore.set_article_title_if_null(article_id: str, title: str) -> bool` writer MUST be added for the backfill path. Semantics: `UPDATE articles SET title = ? WHERE id = ? AND title IS NULL`; returns `True` iff a row was updated. The `IS NULL` predicate is load-bearing — a concurrent edit that already wrote a title (e.g., a future operator-edit feature) MUST NOT be clobbered. The writer MUST NOT touch `updated_at` — title backfill is a cosmetic fill of a column that was missed at ingest, not a body-refresh event, and PAT-001's "all `updated_at` mutations route through the state machine" invariant is preserved by the explicit non-touch.
- **REQ-1406**: A backfill primitive `domain/backfill_titles.py::backfill_article_title(article_id, *, components, force_browser=False, dry_run=False, http_timeout_sec=30.0) -> BackfillTitleResult` MUST be added. It fetches the canonical URL via the same transport dispatch as `re_extract` (site `requires_browser` flag honoured; `force_browser` for submit-origin rows that lack a matching site), runs the single-pass extract, and calls `set_article_title_if_null` on success. `dry_run=True` performs every step except the writer call — required by RISK-1403 so the recovery agent can preview a sample before live writes. The primitive MUST NOT re-embed and MUST NOT touch the LanceDB row; the body is already in LanceDB, and avoiding the embedding-API cost is the operative reason this is distinct from `re_extract`.
- **REQ-1407**: No HTTP endpoint and no MCP tool are added for backfill. The recovery operation is one-shot within this plan's lifecycle (ASSUMPTION-1401); after Phases 1-5 land, every newly-ingested row carries its title at insert time and the `title IS NULL` pool drains to zero. Permanent surface for a one-shot operation would be scope creep (analogous to the "Site management is HTTP-only" decision in `feature-non-rss-ingest-1.md` that explicitly removed MCP tools after the migration). The implementing agent invokes the domain primitive directly during Phase 6 via a plan-scoped script (TASK-1450); the script and its run report (`plan/recovery/feature-scrape-title-extract-1-<YYYYMMDD>.md`) ARE checked in as evidence of execution, but no committed surface persists past plan completion.
- **CON-1400**: `scrape.py` and `browser.py`'s `entry.title=None` literal stays unchanged. The fallback chain runs at insert time in `pipeline.py` and `submit.py`, not inside the per-transport feed parsers — keeping the transport-level entry-construction symmetric (scrape entries always emit `title=None`) makes the precedence rule (REQ-1403) easier to reason about and avoids duplicating the fallback in three places.
- **CON-1401**: No SQLite migration. `articles.title` is already nullable `TEXT` from migration v1 ([src/loose_feeds/store/migrations.py](../src/loose_feeds/store/migrations.py)). The migration stack stays untouched.
- **CON-1402**: No LanceDB schema change. Title lives in SQLite only (PAT-005 keeps status-and-metadata in SQLite; title is metadata in the same sense).
- **CON-1403**: `re_extract` is OUT of scope as a title-update path. Re-extract already calls `refresh_article_body` which deliberately does not touch title (the existing operator-facing contract is "refresh body, preserve everything else"). Adding title refresh would either change that contract or fork a new writer, both of which are larger than this plan needs. A separate follow-up plan can decide whether `re_extract` should opportunistically fill `title IS NULL` rows.
- **GUD-1400**: The `text + title` return shape lives in a small dataclass (`ExtractedArticle`) rather than a `tuple[str, str | None]`. Future fields (canonical URL after redirect, `published_at` from `og:article:published_time`, language tag) can be added without rippling through every call site.
- **GUD-1401**: `_safe_extract` ([src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py)) keeps its tri-valued return after the change: `None` = transport / unexpected exception (mapped to `"extract"` failure by REQ-411), `ExtractedArticle("", None)` = HTTP succeeded but body unextractable (mapped to `"empty"` failure by REQ-412), `ExtractedArticle(text, title_or_None)` = success. The two failure shapes MUST stay distinguishable; collapsing them would lose the existing classification.
- **PAT-1400**: Single-pass parse for the success path. `bare_extraction` is called once per URL; no `trafilatura.extract(...)` followed by a metadata-only second parse. Two-pass would double trafilatura's CPU cost on every ingest tick. The trade-off acknowledged in REQ-1401: when the extractor returns `None` we lose the title we could have read from `<title>` directly, but the row is rejected in that case anyway so the loss has no downstream effect.

## 2. Implementation Steps

### Implementation Phase 1 — Extract primitive returns title

- GOAL-1400: `fetch_and_extract` and `fetch_and_extract_via_browser` return `ExtractedArticle(text, title)` from a single `bare_extraction` pass with normalised, capped titles.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1400 | In [src/loose_feeds/ingest/extract.py](../src/loose_feeds/ingest/extract.py), define a frozen dataclass `ExtractedArticle(text: str, title: str \| None)`. Add module-level constant `MAX_TITLE_CHARS: int = 500` with a one-line comment citing REQ-1402. Add a private helper `_normalise_title(raw: str \| None) -> str \| None` using `re.sub(r"[ \t\n\r\f\v]+", " ", raw).strip()` then truncate at `MAX_TITLE_CHARS` (return `None` if the result is empty). The whitespace class is ASCII-only by design (REQ-1402) — do NOT use `str.split()` here. | ✅ | 2026-05-20 |
| TASK-1401 | Replace `fetch_and_extract`'s body so it calls `trafilatura.bare_extraction(html, include_formatting=False, include_comments=False, with_metadata=True, output_format="python")` once. On `None` return or a raised exception, return `ExtractedArticle("", None)`. On success (a `Document` instance), read `result.text or ""` for the body (preserving the `""` → empty-extraction contract of REQ-412) and `_normalise_title(result.title)` for the title — attribute access, not `.get(...)`; the return type is `Document`, not `dict`. Update the docstring: the new return shape, REQ-1401's single-parse rationale, the title-coupled-to-body caveat from REQ-1401, and the explicit "title `None` is not a failure" rule (REQ-1400). | ✅ | 2026-05-20 |
| TASK-1402 | In [src/loose_feeds/ingest/browser.py](../src/loose_feeds/ingest/browser.py), update `fetch_and_extract_via_browser` to call `bare_extraction` with the same arguments and return `ExtractedArticle`. Import `ExtractedArticle`, `_normalise_title`, `MAX_TITLE_CHARS` from `loose_feeds.ingest.extract` to keep the normalisation rule single-sourced. The browser-path `BrowserFetchError` / `UnsafeURLError` propagation is unchanged; only the success-return shape moves to `ExtractedArticle`. | ✅ | 2026-05-20 |

### Implementation Phase 2 — Wire title into ingest insert paths

- GOAL-1401: Pipeline and `submit_url` honour the title precedence rule (REQ-1403) and keep the two-failure-shape distinction (GUD-1401).

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1410 | In [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py), change `_safe_extract`'s return annotation to `ExtractedArticle \| None`. Transport / unexpected exception still returns `None`; the success path returns the `ExtractedArticle` straight through (so empty body surfaces as `ExtractedArticle("", None)` per GUD-1401). Update the docstring's REQ-411 / REQ-412 paragraph to enumerate the new tri-valued shape. | ✅ | 2026-05-20 |
| TASK-1411 | In the same file, locate the `_process_entry` caller that does `text = await _safe_extract(...)` and adapt: `extracted = await _safe_extract(...)`; if `extracted is None`, classify as `"extract"` failure as today; if `not extracted.text.strip()`, classify as `"empty"` as today; otherwise proceed using `extracted.text` for embedding. At the `_safe_insert` call (around line 402), replace `title=entry.title` with a precomputed local: `feed_title = entry.title.strip() if entry.title else ""`, `title_for_insert = feed_title or extracted.title`. The expression is null-safe because the `extracted is None` short-circuit runs before this point. Inline-comment the line with `# REQ-1403 precedence` so a future refactor cannot quietly flip the order. | ✅ | 2026-05-20 |
| TASK-1412 | In [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py), unpack the new `ExtractedArticle` return at both transport branches (lines 145-157): `extracted = await fetch_and_extract(...)`. Use `extracted.text` for the existing emptiness check (`if not extracted.text.strip(): raise SubmitError(...)`) and for the embedding call. Pass `title=extracted.title` to `components.meta.insert_article` (line 175). `MetadataStore.insert_article` already accepts `title: str \| None = None` so no signature change is needed. REQ-1404's "empty body always rejects, even with a title" rule is preserved automatically because the emptiness check runs before the `insert_article` call. | ✅ | 2026-05-20 |
| TASK-1413 | In [src/loose_feeds/domain/re_extract.py](../src/loose_feeds/domain/re_extract.py) (line 164), adapt to the new return shape: `extracted = await fetch_and_extract(...)`, use `extracted.text` for the emptiness check and embed call. Title is deliberately discarded per CON-1403. Add a one-line inline comment `# CON-1403: re_extract does not touch title` immediately after the discard so a future reader does not "fix" this as an oversight. Run `rg "fetch_and_extract\b" src/ tests/` to confirm no other call sites exist (`fetch_and_extract_via_browser` is the browser sibling and gets the same shape via TASK-1402). | ✅ | 2026-05-20 |
| TASK-1414 | In [src/loose_feeds/domain/re_extract.py](../src/loose_feeds/domain/re_extract.py), promote `_site_for_article` to a module-shared helper. Move it to [src/loose_feeds/domain/sites.py](../src/loose_feeds/domain/sites.py) as `site_for_article(components, source_id) -> SiteConfig \| None` (public name, no leading underscore). Import-site changes: `re_extract.py` imports from `domain.sites`; the new `backfill_titles.py` (TASK-1430) imports from the same place. The third foreseeable caller is a future `re_embed` plan, so the shared location is justified rather than a rename-in-place. | ✅ | 2026-05-20 |

### Implementation Phase 3 — Store writer for null-only title backfill

- GOAL-1402: SQLite gains a writer that fills `title` iff currently NULL, without touching `updated_at`.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1420 | In [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py), add `MetadataStore.set_article_title_if_null(article_id: str, title: str) -> bool`. Body: `with self._conn: cur = self._conn.execute("UPDATE articles SET title = ? WHERE id = ? AND title IS NULL", (title, article_id))` then `return cur.rowcount > 0`. Docstring states the `IS NULL` precondition (REQ-1405), the deliberate non-update of `updated_at` (PAT-001 invariant), the `False` return path's two causes (row absent vs. row already has a title — collapsed by design because callers treat both as "skip"), and that `articles.title` has been nullable since migration v1 so the predicate is meaningful for every row in production. | ✅ | 2026-05-20 |

### Implementation Phase 4 — Backfill domain primitive

- GOAL-1403: `backfill_article_title` runs the same transport dispatch as `re_extract`, supports a dry-run mode, and reports a structured outcome — callable from Python, not exposed to HTTP / MCP.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1430 | Create `src/loose_feeds/domain/backfill_titles.py`. Define `BackfillTitleOutcome = Literal["filled", "already_present", "no_title_extracted", "would_fill"]` and a frozen dataclass `BackfillTitleResult(article_id: str, outcome: BackfillTitleOutcome, title: str \| None)`. Define `async def backfill_article_title(article_id, *, components, force_browser=False, dry_run=False, http_timeout_sec=30.0) -> BackfillTitleResult`. Flow: look up article via `components.meta.get_article` (raise `ArticleNotFoundError` if missing); short-circuit with `outcome="already_present"` if `article.title is not None`; resolve site via `site_for_article` (TASK-1414); dispatch transport (`requires_browser` OR `force_browser=True` → browser path with `AllowlistOverride` if site is unregistered, mirroring `re_extract`'s submit-origin handling); call `fetch_and_extract` / `fetch_and_extract_via_browser` once. If `extracted.title is None`, return `outcome="no_title_extracted"`. If `dry_run`, return `outcome="would_fill"` carrying the title that would have been written. Otherwise call `set_article_title_if_null`; on `False` (race: someone else filled title between the lookup and the write), return `outcome="already_present"`; on `True`, return `outcome="filled"`. Body text from the fetch is discarded — REQ-1406's no-re-embed rule. | ✅ | 2026-05-20 |

### Implementation Phase 5 — Tests

- GOAL-1404: Regression coverage for the new extract shape, the precedence rule, the writer's null-only semantics, and the backfill primitive's outcomes including dry-run.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1440 | In `tests/ingest/test_extract.py` (create if absent), add `test_fetch_and_extract_returns_title_from_metadata`: HTML with `<title>Foo Bar</title>` and a substantive body, assert `ExtractedArticle.title == "Foo Bar"` and `text` non-empty. Add `test_fetch_and_extract_normalises_ascii_whitespace`: HTML with `<title>` containing tabs / newlines, assert collapsed to single ASCII spaces. Add `test_fetch_and_extract_preserves_full_width_space_in_title`: HTML with a `<title>` containing a U+3000 full-width space between two ASCII tokens (e.g., `<title>foo　bar</title>`), assert the U+3000 survives untouched — this is the load-bearing regression guard for REQ-1402 against the `str.split()` mistake. Add `test_fetch_and_extract_caps_title_at_max_chars`: a 600-char title, assert ≤ 500. Add `test_fetch_and_extract_returns_none_title_on_missing_metadata`: HTML body without `<title>`, assert `title is None`, body still extracted. Add `test_fetch_and_extract_empty_body_returns_empty_text_and_none_title`: HTML where `bare_extraction` returns `None` (e.g., nav-only content), assert `ExtractedArticle("", None)` — pins the REQ-1401 title-coupled-to-body caveat. | ✅ | 2026-05-20 |
| TASK-1441 | In [tests/ingest/test_pipeline.py](../tests/ingest/test_pipeline.py) (or the closest existing pipeline test file), add `test_pipeline_uses_feed_title_when_present`: scrape-config site, feed-shape entry with `title="Feed Side Title"`, mock extract returning `title="Extracted Title"`; assert `articles.title == "Feed Side Title"`. Add `test_pipeline_falls_back_to_extracted_title_when_feed_title_none`: scrape entry (`entry.title=None`), mock extract returning `title="Extracted Title"`; assert `articles.title == "Extracted Title"`. Add `test_pipeline_distinguishes_extract_failure_from_empty_body`: one mock raising `httpx.HTTPError` (assert `"extract"` failure recorded), one returning `ExtractedArticle("", None)` (assert `"empty"` failure recorded) — pins GUD-1401's two-shape distinction. | ✅ | 2026-05-20 |
| TASK-1442 | Add `test_pipeline_falls_back_to_extracted_title_when_feed_title_blank`: feed entry with `title="   "`, assert the blank is treated as None and extracted title wins — the atypical-feed defensive branch (REQ-1403). | ✅ | 2026-05-20 |
| TASK-1443 | In [tests/domain/test_submit.py](../tests/domain/test_submit.py), add `test_submit_url_persists_extracted_title`: mock the extract call to return `ExtractedArticle("body text", "Submitted Title")`, run `submit_url`, query the row, assert `title == "Submitted Title"`. Add `test_submit_url_persists_null_when_no_extracted_title`: extract returns `("body text", None)`; assert row's `title IS NULL`. Add `test_submit_url_rejects_empty_body_even_with_title`: extract returns `("", "Some Title")` (body empty but title present); assert `SubmitError` raised AND no row inserted — pins REQ-1404's "empty body always rejects" rule. | ✅ | 2026-05-20 |
| TASK-1444 | In [tests/store/test_sqlite.py](../tests/store/test_sqlite.py) (or analogous), add `test_set_article_title_if_null_fills_null_row`: insert a row with `title=None`, call the writer, assert `True` returned and column updated. Add `test_set_article_title_if_null_skips_already_set_row`: insert with `title="X"`, call writer with `"Y"`, assert `False` returned and column still `"X"`. Add `test_set_article_title_if_null_does_not_touch_updated_at`: capture `updated_at` before and after, assert equal (PAT-001 invariant). | ✅ | 2026-05-20 |
| TASK-1445 | In `tests/domain/test_backfill_titles.py` (new file), add: `test_backfill_fills_null_row` (outcome `"filled"`); `test_backfill_skips_when_already_present` (preset title; outcome `"already_present"`; row unchanged); `test_backfill_reports_no_title_extracted` (extract mocked to return `("body", None)`; outcome `"no_title_extracted"`; row still NULL); `test_backfill_unknown_id_raises_article_not_found` (`ArticleNotFoundError`, not converted because there is no MCP wrapper); `test_backfill_dry_run_does_not_write` (outcome `"would_fill"`, title carried in result, DB row still NULL); `test_backfill_does_not_invoke_embedder` (assert `FakeEmbedder` call counter is zero after the call — the load-bearing cost-control test for REQ-1406's no-re-embed rule); `test_backfill_uses_browser_when_site_requires` (assert browser dispatch via `force_browser` parameter, mocking the browser-path fetch). | ✅ | 2026-05-20 |

### Implementation Phase 6 — One-shot recovery within the plan

- GOAL-1405: The implementing agent runs the backfill once against production data, captures per-row outcomes, and commits the report alongside plan completion. No persistent surface, no scheduler.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1450 | Add a one-shot script `scripts/backfill_titles_v1.py`. The script boots a `Components` against the configured data directory (same bootstrap as the FastAPI app's lifespan, minus scheduler / API mount); selects ids via `SELECT id FROM articles WHERE title IS NULL ORDER BY created_at ASC`; iterates calling `backfill_article_title(article_id, components=..., dry_run=args.dry_run)`. Per-row console output: `<aid> <outcome> <title-or-empty>`. Aggregate counters per outcome. Between rows sleep `BACKFILL_SLEEP_SEC = 1.0 + uniform(0, 0.5)` (jitter against upstream rate limits). On `BrowserFetchError` / `httpx.HTTPError`: log and continue (one bad URL must not abort the pass). CLI flags: `--dry-run` (default off; required for the first sample sweep per RISK-1403), `--limit N` (cap rows processed; for incremental runs). The script is checked in as plan-scoped artefact (the `_v1` suffix signals one-shot lineage; future title-recovery campaigns would write `_v2`, etc., rather than parameterise this one). | ✅ | 2026-05-20 |
| TASK-1451 | Run `python scripts/backfill_titles_v1.py --dry-run --limit 20` first. Inspect the 20 sample outcomes manually — look for U+3000-mutation regressions (REQ-1402), titles that are obvious site-chrome (e.g. `"Anthropic — Home"`) rather than article titles, and `no_title_extracted` rows whose URL clearly has a `<title>`. If any sample shows a bug class, FIX before the live run rather than landing wrong data. | ✅ | 2026-05-20 |
| TASK-1452 | Run `python scripts/backfill_titles_v1.py` (no `--dry-run`) against the production data directory. Capture stdout to `plan/recovery/feature-scrape-title-extract-1-<YYYYMMDD>.md` with a header summarising: total rows considered, per-outcome counts, error breakdown by exception class, sample of `no_title_extracted` URLs (≤ 10), total wall-clock. Commit the report alongside plan completion — a planned-but-not-executed recovery is a worse signal than a "run pending" status entry. | ✅ | 2026-05-20 |
| TASK-1453 | Smoke-test the motivating incident: `sqlite3 ~/Library/Application\ Support/loose-feeds/loose-feeds.db "SELECT id, title FROM articles WHERE id LIKE 'd5f9dbd6%'"` MUST return a non-NULL title. If still NULL after the run, root-cause (likely candidates: site requires browser but `force_browser` was not retried; the `<title>` tag genuinely absent on a Cloudflare-challenge interstitial; trafilatura misparsed). Re-run with `force_browser=True` per-row override OR document the row as a known exception in the recovery report before declaring Phase 6 complete. | ✅ | 2026-05-20 |

### Implementation Phase 7 — Documentation

- GOAL-1406: CLAUDE.md picks up the new precedence rule and the recovery's one-shot status so future edits do not regress them.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1460 | In [CLAUDE.md](../CLAUDE.md), edit the "Sites are either feed-backed or scrape-backed" bullet: drop `title=None` from the always-None list so it reads "scrape entries always have `summary=None` and `published_at=None`". Then under the existing `fetch_and_extract` bullet (the one citing REQ-411 / REQ-412), append a new sentence stating: `fetch_and_extract` now returns `ExtractedArticle(text, title)`; feed-side title wins when non-empty (REQ-1403); scrape and submit paths use the extracted title as a fallback; `re_extract` deliberately does not touch title (CON-1403); a `title IS NULL` backfill primitive lives in `domain/backfill_titles.py` but has no HTTP / MCP surface — recovery is a one-shot script (REQ-1407). | ✅ | 2026-05-20 |
| TASK-1461 | Run `mise run pre-commit`. CON-004 (from [plan/feature-mvp-1.md](feature-mvp-1.md)) requires it to pass. Update the `status:` front-matter from `Planned` → `Completed`, fill the per-task Completed columns, and verify the recovery report from TASK-1452 is in place. | ✅ | 2026-05-20 |

### Implementation Phase 8 — Submit-revives-rejected (scope extension)

> Added after Phase 6 surfaced a residual gap: the motivating incident
> `d5f9dbd6…` had its title backfilled but was left in `status='rejected'`
> with no path back to `pending`, because the recommender's prior
> judgement (made before the title was available) is structurally
> trapped — the state machine's original 4-edge table had no edge from
> `rejected` to any other state. The user identified that `submit_url`
> silently no-op'd on existing rejected rows, swallowing the strongest
> possible "this is on-domain" signal a user can give. Phase 8 fixes
> that and supersedes the Phase 6-era closure of the motivating
> incident: `d5f9dbd6…` is now restored via the new submit-revive flow
> (once the user re-submits the URL via the running server, or — as
> in TASK-1508's smoke — via a direct domain-function call against
> the production SQLite) rather than via ad-hoc SQL.

- GOAL-1500: A user re-submitting a rejected URL via any submit
  surface (HTTP, MCP, HTMX) either gets an explicit error or — with
  opt-in — flips the row back to `pending` so the recommender
  re-evaluates it with currently-available signals.
- **REQ-1500**: The state-machine allow-table MUST gain a fifth edge:
  `rejected → pending` by actor `user`. The recommender MUST NOT
  produce this edge — only an explicit user re-submit drives it. This
  preserves the recommender's no-loop property (it can never undo its
  own rejection without external input).
- **REQ-1501**: The revive edge MUST clear `reject_reason` and
  `reject_note` (set both to NULL in the same UPDATE that flips
  `status`). `recommend_category` MUST be preserved — if the row had
  previously been recommended, that signal stays meaningful through
  the revive. Implemented via a new `clear_reject_signals: bool`
  parameter on `MetadataStore.transition_status`, mutually exclusive
  with explicit `reject_reason` / `reject_note` arguments (passing
  both raises `ValueError`).
- **REQ-1502**: `submit_url` MUST detect `existing.status == "rejected"`
  and branch on a new `revive_rejected: bool = False` keyword argument.
  Default (False) raises `SubmitRejectedError(article_id, reject_reason)`
  — a new `SubmitError` subclass. `revive_rejected=True` routes through
  `state_machine.transition(..., to_state="pending", actor="user")`
  and returns `SubmitResult(created=False, revived=True)`. No body
  refetch, no re-embed — the existing body in LanceDB is unchanged
  and the revive is a pure state-machine event.
- **REQ-1503**: Boundary mappings. HTTP `POST /api/articles` returns
  409 on `SubmitRejectedError` with a structured body (`detail`,
  `article_id`, `reject_reason`) — distinct from the existing
  `SubmitExcludedError` 409 because the client needs the structured
  fields to render a one-click confirm. MCP wraps in `ValueError(str(exc))`
  (the existing convention) — the message text contains
  "revive_rejected=True" so an agent reading the failure can decide
  whether to opt in. HTMX surface re-renders `/pending` with a
  confirm form pre-filled with the URL and prior reject reason.
- **CON-1500**: Other terminal-status no-ops (`pending` / `recommended`
  / `interested`) MUST stay no-ops regardless of `revive_rejected`.
  The opt-in only affects the rejected branch; using it as a generic
  "re-pending" override would silently invalidate the user's interest
  signal on already-interested rows.

| Task | Description | Completed | Date |
|------|-------------|-----------|------|
| TASK-1500 | Add `("rejected", "pending"): "user"` to `ALLOWED_TRANSITIONS` in [src/loose_feeds/domain/state_machine.py](../src/loose_feeds/domain/state_machine.py). In `transition`, compute `clear_reject_signals = (from_status == "rejected" and to_state == "pending")` and forward it to `transition_status`. | ✅ | 2026-05-20 |
| TASK-1501 | Add `clear_reject_signals: bool = False` parameter to `MetadataStore.transition_status` ([src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py)). When True, append `reject_reason = NULL, reject_note = NULL` to the SET clause. Raise `ValueError` if passed together with explicit `reject_reason` / `reject_note` (incoherent set-then-clear). | ✅ | 2026-05-20 |
| TASK-1502 | Add `SubmitRejectedError(SubmitError)` and `revived: bool = False` field on `SubmitResult` in [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py). `submit_url` gains `revive_rejected: bool = False` parameter; on `existing.status == "rejected"`, either raises `SubmitRejectedError` or calls `state_machine.transition(..., to_state="pending", actor="user")` and returns `revived=True`. Non-rejected existing rows continue to no-op regardless of `revive_rejected`. | ✅ | 2026-05-20 |
| TASK-1503 | HTTP route [src/loose_feeds/api/routes_submit.py](../src/loose_feeds/api/routes_submit.py): accept `revive_rejected: bool = False` in request body; map `SubmitRejectedError` to 409 with structured detail (`detail` / `article_id` / `reject_reason`). | ✅ | 2026-05-20 |
| TASK-1504 | MCP `submit_url` tool ([src/loose_feeds/mcp/server.py](../src/loose_feeds/mcp/server.py)): add `revive_rejected: bool = False` parameter to the tool signature and to `submit_url_impl`. `SubmitRejectedError` continues to flow through the existing `SubmitError → ValueError` mapping (its message names the opt-in). Return payload gains `revived` field. | ✅ | 2026-05-20 |
| TASK-1505 | HTMX route [src/loose_feeds/web/routes.py](../src/loose_feeds/web/routes.py): accept optional `revive_rejected` form field; on `SubmitRejectedError`, 303-redirect to `/pending?submit_revive_url=...&submit_revive_reason=...`. Update [src/loose_feeds/web/templates/pending.html](../src/loose_feeds/web/templates/pending.html) to render a confirm form (pre-filled URL, hidden `revive_rejected=true`) when those query params are present. Successful revive flashes `submit_ok=Revived back to pending.`. | ✅ | 2026-05-20 |
| TASK-1506 | Tests at every layer: state-machine edge / actor-rejected / column-clearing semantics + writer mutual-exclusion guard + submit error vs. revive branches + non-rejected no-op preserved + HTTP 409 shape + HTMX confirm-then-revive round-trip + MCP error message names the opt-in. | ✅ | 2026-05-20 |
| TASK-1507 | Update [CLAUDE.md](../CLAUDE.md): the "Single state-machine entry point" bullet describes five edges (not four), names the revive edge as the only column-clearing transition, and explains why `recommend_category` is preserved. The "`submit_url` is shared" bullet adds the rejected-revive contract. | ✅ | 2026-05-20 |
| TASK-1508 | Run `mise run pre-commit` once more after Phase 8 lands. Smoke-test the motivating incident via the new flow: confirm `d5f9dbd6…` is currently `rejected`, exercise the new submit-revive path against the production SQLite (via the HTMX form / `POST /api/articles` / MCP if the server is running Phase 8 code, otherwise via a direct `submit_url(...)` call against a freshly-built `Components` against the production data dir), confirm it transitions to `pending` and the next recommender pass re-evaluates it. The current smoke was executed via the direct domain-function path because the user's running server still has pre-Phase-8 code; the HTTP / HTMX / MCP surfaces are pinned by their boundary tests. | ✅ | 2026-05-20 |

## 3. Alternatives

- **ALT-1400**: Always prefer the extracted title over the feed-side title. Rejected — feed publishers curate their titles, and readability heuristics on the article page sometimes return chrome like `"Site Name — Article Title"` or even nav-bar text. Feed-side-wins is the safer default; the fallback chain only triggers when the feed offers nothing.
- **ALT-1401**: Make the title cap `MAX_TITLE_CHARS = 200`. Rejected — some legitimate long-form headlines run 250-400 chars, and the cap is about bounding payload cost rather than enforcing editorial style. 500 covers the realistic upper bound with margin.
- **ALT-1402**: Bundle title backfill into the next `re_extract` invocation an operator runs on a row. Rejected — re_extract is body-replacement (re-embed, centroid invalidation, fetched_at refresh); folding title backfill into it conflates a cheap cosmetic fill with a costly body / embedding refresh. The separate `backfill_article_title` primitive is what makes "no re-embed" a contract guarantee (REQ-1406) rather than a hopeful side-effect.
- **ALT-1403**: Expose the backfill as an MCP tool (or HTTP endpoint) so an agent / operator can re-run it ad hoc. Rejected — ASSUMPTION-1401 says backfill is one-shot; permanent LLM-facing or HTTP-facing surface for a job that runs once is the kind of scope creep CLAUDE.md's "Site management is HTTP-only" precedent explicitly warns against. The plan-scoped script (`scripts/backfill_titles_v1.py`) is the right fit — its `_v1` suffix signals one-shot lineage, and any future title-recovery campaign writes a new `_v2` script rather than reviving a permanent tool surface.
- **ALT-1404**: Two-pass extract (`extract` for body, `bare_extraction` for title metadata) so the title survives the empty-body case. Rejected — doubles trafilatura's CPU cost on every ingest tick for a "title without body" case that, in our REQ-412 policy, is structurally discarded anyway. REQ-1401 documents the coupling as intentional; RISK-1404 flags the trigger if the policy ever changes.
- **ALT-1405**: Use `str.split()` for whitespace normalisation. Rejected — `str.split()` collapses U+3000 (full-width Japanese space) to ASCII space, silently corrupting Japanese-language titles. The project ingests Japanese sources; the ASCII-only regex `[ \t\n\r\f\v]+` is the correct choice.
- **ALT-1406**: Store the raw HTML alongside the body in LanceDB so future title-recovery passes do not need to re-fetch. Rejected — multiplies storage cost (HTML is 10-50× the size of extracted text), pollutes the body-storage contract (PAT-101 says "body text next to its vector", not raw HTML), and the backfill is a one-shot operation by definition. Re-fetching is fine for one pass.

## 4. Dependencies

- **DEP-1400**: No new third-party libraries. `trafilatura.bare_extraction` is part of the existing dependency surface (verified against trafilatura 2.0.0 in the project's lockfile at plan-write time).
- **DEP-1401**: No new SQLite migration (CON-1401).
- **DEP-1402**: No new LanceDB schema change (CON-1402).
- **DEP-1403**: The Phase 6 recovery depends on Phases 1-5 being merged — the domain primitive `backfill_article_title` must exist before the script invokes it. Sequence strictly.

## 5. Files

- **FILE-1400**: [src/loose_feeds/ingest/extract.py](../src/loose_feeds/ingest/extract.py) — add `ExtractedArticle`, `MAX_TITLE_CHARS`, `_normalise_title`; rewrite `fetch_and_extract` body around `bare_extraction`. TASK-1400 / TASK-1401.
- **FILE-1401**: [src/loose_feeds/ingest/browser.py](../src/loose_feeds/ingest/browser.py) — switch `fetch_and_extract_via_browser` to the new shape. TASK-1402.
- **FILE-1402**: [src/loose_feeds/ingest/pipeline.py](../src/loose_feeds/ingest/pipeline.py) — `_safe_extract` returns `ExtractedArticle | None`; caller adapts to two-failure-shape distinction; precedence rule at insert. TASK-1410 / TASK-1411.
- **FILE-1403**: [src/loose_feeds/domain/submit.py](../src/loose_feeds/domain/submit.py) — unpack new shape, pass extracted title to `insert_article`. TASK-1412.
- **FILE-1404**: [src/loose_feeds/domain/re_extract.py](../src/loose_feeds/domain/re_extract.py) — unpack new shape, discard title with explicit CON-1403 comment; remove `_site_for_article` (moved). TASK-1413.
- **FILE-1405**: [src/loose_feeds/domain/sites.py](../src/loose_feeds/domain/sites.py) — host the promoted `site_for_article` helper. TASK-1414.
- **FILE-1406**: [src/loose_feeds/store/sqlite.py](../src/loose_feeds/store/sqlite.py) — `set_article_title_if_null` writer. TASK-1420.
- **FILE-1407**: `src/loose_feeds/domain/backfill_titles.py` — new module: `BackfillTitleResult`, `backfill_article_title` (with `dry_run` support). TASK-1430.
- **FILE-1408**: `scripts/backfill_titles_v1.py` — plan-scoped one-shot recovery script. TASK-1450.
- **FILE-1409**: `tests/ingest/test_extract.py` — extract-shape tests including U+3000 regression. TASK-1440.
- **FILE-1410**: [tests/ingest/test_pipeline.py](../tests/ingest/test_pipeline.py) — precedence tests + two-failure-shape distinction. TASK-1441 / TASK-1442.
- **FILE-1411**: [tests/domain/test_submit.py](../tests/domain/test_submit.py) — submit-path title tests including empty-body-with-title rejection. TASK-1443.
- **FILE-1412**: [tests/store/test_sqlite.py](../tests/store/test_sqlite.py) — writer tests. TASK-1444.
- **FILE-1413**: `tests/domain/test_backfill_titles.py` — backfill primitive tests including dry-run and no-re-embed. TASK-1445.
- **FILE-1414**: `plan/recovery/feature-scrape-title-extract-1-<YYYYMMDD>.md` — recovery run report. TASK-1452.
- **FILE-1415**: [CLAUDE.md](../CLAUDE.md) — precedence rule + backfill primitive notes. TASK-1460.

## 6. Testing

- **TEST-1400**: TASK-1440 — extract returns title from HTML metadata; ASCII whitespace normalised; U+3000 preserved (REQ-1402 regression guard); cap; missing-title path; empty-body returns `ExtractedArticle("", None)`.
- **TEST-1401**: TASK-1441 — pipeline uses feed title when present; falls back to extracted title for scrape entries; two-failure-shape distinction (`"extract"` vs `"empty"`).
- **TEST-1402**: TASK-1442 — blank feed title triggers fallback (atypical-feed defensive branch).
- **TEST-1403**: TASK-1443 — submit persists extracted title; NULL when no extracted title; empty body always rejects even when title is available.
- **TEST-1404**: TASK-1444 — `set_article_title_if_null` updates iff NULL; does not touch `updated_at`.
- **TEST-1405**: TASK-1445 — backfill primitive covers `filled` / `already_present` / `no_title_extracted` / dry-run `would_fill`; `ArticleNotFoundError` raised on unknown id; embedder not invoked (cost-control); browser dispatch on `force_browser`.
- **TEST-1406**: `mise run pre-commit` passes (CON-004). Coverage floor 80 % sustained.

## 7. Risks & Assumptions

- **RISK-1400**: `trafilatura.bare_extraction` and `trafilatura.extract` share most of the extraction pipeline, but a future trafilatura release could change the `.text` field's exact normalisation (e.g., whitespace handling between block elements). The pin `output_format="python"` in REQ-1401 is the most stable form because higher-level format converters (xmltotxt, markdown, etc.) are skipped. Mitigation: TASK-1440's body assertions are existence-and-substantive-length checks rather than exact-string matches, so a minor whitespace shift does not break tests; an audit of the upstream changelog is part of the lockfile-bump workflow.
- **RISK-1401**: Cloudflare-gated sites burn a Chromium navigation per backfill row. With `BACKFILL_SLEEP_SEC = 1.0 + jitter`, per-row wall-clock is dominated by navigation latency (multi-second), so the sleep is decorative against rate limiting and serves only as a courtesy gap. Real failure modes the script handles: (a) `BrowserFetchError` per row → log and continue; (b) operator can abort and re-run — the `title IS NULL` predicate makes the recovery idempotent and resumable. Failure mode the script does NOT handle: a poisoned `cf_clearance` cookie that breaks ongoing ingest. Mitigation: if the recovery hits a sustained Cloudflare failure burst (e.g., >5 consecutive `BrowserFetchError` against the same site), the operator manually aborts and skips that site for the campaign rather than risking the cookie.
- **RISK-1402**: An adversarial / misconfigured site could return an oversize `<title>`. The 500-char cap (REQ-1402) bounds the stored value, but only after `bare_extraction` has parsed the HTML — the cap is a storage guard, not a parsing-cost guard. trafilatura's parser handles oversize tags without exploding, so the residual risk is parse-time CPU / memory, bounded by the existing HTTP body size limits.
- **RISK-1403**: Phase 6 writes to production data. A bug in the writer or the primitive would land wrong titles in real rows. Mitigation is layered: (a) `IS NULL` predicate in `set_article_title_if_null` (REQ-1405) — even a buggy caller cannot clobber existing titles; (b) `already_present` short-circuit in the primitive (TASK-1430) — second defence against the writer being misused; (c) `--dry-run` first pass (TASK-1451) — sample-verify before live write; (d) per-outcome reporting (TASK-1452) — anomalies surface in the report so a bad campaign can be reverted by clearing the affected `title` column (the `IS NULL` predicate makes a re-run idempotent).
- **RISK-1404**: REQ-1401's title-coupled-to-body design fails as soon as a future plan decides to keep rows with empty body. Right now nothing keeps such rows (REQ-412 rejects them), so the coupling is harmless. Any future plan that softens REQ-412 MUST also switch this code path to two-pass extract (`extract` for body, `bare_extraction` for title) — flagged here so the dependency is discoverable.
- **ASSUMPTION-1400**: `trafilatura.bare_extraction`'s `title` field draws on `<title>`, OpenGraph `og:title`, and JSON-LD `headline` heuristics internally and picks a sensible default. Re-implementing that hierarchy in our code would be redundant. If a future site shows a consistent miss-pickup, file a follow-up rather than pre-emptively forking the heuristic.
- **ASSUMPTION-1401**: The recovery pass is one-shot. After Phases 1-5 land, every newly-ingested article carries its title at insert time, so the `title IS NULL` pool drains to zero. If a regression re-introduces NULL-title inserts, that is a test gap to fix in TASK-1441 / TASK-1443 rather than a justification for keeping the backfill surface alive.
- **ASSUMPTION-1402**: The motivating incident's article (`d5f9dbd6…`) is fetchable today. If the URL has since 404'd or moved, the recovery records it as an error and TASK-1453's smoke test fails — at which point the operator decides between forcing the browser path or leaving the row as a known exception documented in the report.

## 8. Related Specifications / Further Reading

- [plan/feature-extractor-quality-1.md](feature-extractor-quality-1.md) — original adoption of trafilatura; sets the REQ-411 / REQ-412 failure contracts this plan preserves.
- [plan/feature-non-rss-ingest-1.md](feature-non-rss-ingest-1.md) — REQ-309 / REQ-310 / REQ-304. Establishes the `title=None` literal for scrape entries that this plan reroutes via the precedence rule rather than removes. Also the precedent for "remove MCP tools when the use case is operator-judgement only" that REQ-1407 echoes.
- [plan/refactor-content-storage-lancedb-1.md](refactor-content-storage-lancedb-1.md) — PAT-005 / PAT-101 (status + body storage boundaries). Confirms title belongs in SQLite (not LanceDB).
- [plan/feature-headless-browser-ingest-1.md](feature-headless-browser-ingest-1.md) — REQ-901 / PAT-901. The browser-path extract shape change (TASK-1402) preserves the dispatch contract.
- [plan/feature-mvp-1.md](feature-mvp-1.md) — CON-004 (pre-commit gate), PAT-001 (state-machine writer invariant that REQ-1405 explicitly avoids).
- [trafilatura.bare_extraction documentation](https://trafilatura.readthedocs.io/en/latest/corefunctions.html#trafilatura.bare_extraction) — primary source for the return-type contract that REQ-1401 / TASK-1401 depend on.

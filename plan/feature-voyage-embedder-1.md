---
goal: Replace the local `sentence-transformers` embedder (BGE-M3 / multilingual-e5-base) with Voyage AI `voyage-3` as the sole embedding backend for PoC
version: 1.0
date_created: 2026-05-12
last_updated: 2026-05-12
owner: irisTa56
status: 'Planned'
tags: ['feature', 'migration', 'embedding', 'infrastructure']
---

# Introduction

![Status: Planned](https://img.shields.io/badge/status-Planned-blue)

The current embedder loads a `sentence-transformers` model (BGE-M3 ~560M params or multilingual-e5-base ~278M params) in-process. On the target dev machine (MacBook Air M3, 16 GB), the resident footprint plus activations interferes with normal desktop use. For a PoC personal deployment the right tradeoff is to push embedding compute out of the process and onto a managed API.

This plan migrates the sole embedding path to Voyage AI's `voyage-3` model via the official `voyageai` Python SDK. Voyage was chosen over Gemini after the latter's 2,048-token per-input cap proved too tight for full-article RSS bodies (median ~1.5–3k tokens, long-form items routinely exceeding 5k); Voyage `voyage-3` offers a 32k-token context, so the existing ingest input shape (trafilatura-extracted body) is preserved verbatim and no truncation policy is needed.

The migration is intentionally one-way: the local backend is removed, no fallback is retained, and no provider abstraction is introduced. Because the vector space changes (dim and model both differ), the existing LanceDB table is invalid and must be rebuilt from a wiped `data_dir` — acceptable under Phase-1 MVP scope (no production data).

## 1. Requirements & Constraints

- **REQ-201**: All embedding calls (ingest, submit, search query) MUST go through `voyage-3`. No local model code path may remain in the dependency tree or in `src/`.
- **REQ-202**: The `Embedder` Protocol surface (`dim: int`, `embed(texts)`, `embed_query(texts)`) MUST be preserved unchanged so call sites in `ingest/pipeline.py`, `scheduler/runner.py`, `domain/search.py`, `domain/submit.py`, and `mcp/server.py` need no edits.
- **REQ-203**: `embed()` (passage path) MUST pass `input_type="document"`. `embed_query()` MUST pass `input_type="query"`. This preserves the asymmetric-encoding contract that motivated the dual-method Protocol ([src/loose_feeds/embed/base.py:9-15](../src/loose_feeds/embed/base.py#L9-L15)).
- **REQ-204**: Output vectors MUST be L2-normalized before being returned, matching the current `normalize_embeddings=True` contract that LanceDB cosine search relies on ([src/loose_feeds/embed/local.py:60](../src/loose_feeds/embed/local.py#L60)). Voyage embeddings are documented as already normalized; the step is retained defensively (idempotent) and as an explicit invariant.
- **REQ-205**: Embedding dimensionality MUST be fixed at module-construction time and exposed via the `dim` property *without* an API round-trip, so `LanceVectorStore` initialization at app startup remains synchronous and offline-safe.
- **REQ-206**: API key MUST be resolvable from either `AppSettings.voyage_api_key` (env: `LOOSE_FEEDS_VOYAGE_API_KEY`) or the SDK-standard `VOYAGE_API_KEY` env var. Absence MUST raise at `build_embedder()` time with an actionable error message, not deferred to first encode.
- **REQ-207**: Batching: a single `embed()` / `embed_query()` call MUST internally chunk inputs to respect Voyage API per-request limits — [128 inputs per `embed` call and a per-request token budget for `voyage-3`](https://docs.voyageai.com/docs/rate-limits). The public method signature stays list-in / list-out with order preserved. Chunk size is fixed at `128` inputs; per-token-budget chunking is out of scope (PoC ingest batches are small).
- **REQ-208**: `VoyageEmbedder.__init__` MUST NOT perform network I/O, and the SDK client (or any other resource that would touch the network on construction) MUST be lazily initialized on first `_encode` call. This preserves the existing lazy-load rationale of `SentenceTransformersEmbedder` ([RISK-001 in feature-mvp-1.md](feature-mvp-1.md)) so app startup, test collection, and offline `dim` reads remain network-free.
- **NFR-201**: A single failed API call (network, 5xx, 429) MUST surface as an exception to the caller. The existing `ingest/pipeline.py::_safe_embed` wrapper already converts that to a per-article skip ([src/loose_feeds/ingest/pipeline.py:145](../src/loose_feeds/ingest/pipeline.py#L145)); no new retry/backoff logic is added in this PoC.
- **CON-201**: No second embedding provider is added. No `EmbedderName` Literal, no preset table, no factory branching. `build_embedder()` collapses to a single concrete construction.
- **CON-202**: `sentence-transformers` MUST be removed from `[project.dependencies]` in [pyproject.toml](../pyproject.toml). No transitive retention via `[dependency-groups].dev`.
- **CON-203**: The full `mise run pre-commit` gate MUST pass (CON-004 in [plan/feature-mvp-1.md](feature-mvp-1.md)), including `--cov-fail-under=80` and `--cov-branch`.
- **GUD-201**: Tests MUST NOT hit the live Voyage API. The SDK client is monkeypatched following the duck-typed-fake convention from `tests/ingest/test_pipeline_errors.py::_MetaFake`. Note that `voyageai` is a runtime dependency (TASK-201) and is therefore importable at test-collection time — fakes replace the `Client` symbol, not the package.
- **PAT-201**: Domain code keeps consuming `Components.embedder` ([src/loose_feeds/domain/components.py:22](../src/loose_feeds/domain/components.py#L22)); only the construction site (`build_embedder`) and the concrete class change.

## 2. Implementation Steps

### Implementation Phase 1 — Dependencies & configuration

- GOAL-201: Replace the embedding dependency and reshape `AppSettings` to expose only Voyage-relevant knobs.

| Task     | Description                                                                                                                                                                                                                                                                                                                                                                                                                                  | Completed | Date |
| -------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- | ---- |
| TASK-201 | In [pyproject.toml](../pyproject.toml) `[project.dependencies]`: remove `"sentence-transformers"`, add `"voyageai"`. Run `uv lock` to refresh the lockfile.                                                                                                                                                                                                                                                                                       |           |      |
| TASK-202 | In [src/loose_feeds/config/settings.py](../src/loose_feeds/config/settings.py): delete the `EmbedderName` Literal (line 7) and the now-unused `Literal` import (line 2 — no other `Literal[...]` usage remains in the file). Replace the `embedder` field with three new fields — `voyage_api_key: SecretStr \| None = None`, `voyage_embed_model: str = "voyage-3"`, `voyage_embed_dim: int = 1024`. Add `from pydantic import Field, SecretStr` (extend the existing `Field` import). Env prefix `LOOSE_FEEDS_` continues to apply (so `LOOSE_FEEDS_VOYAGE_API_KEY` etc).                  |           |      |
| TASK-203 | Document the dim choice (`1024`) inline in [settings.py](../src/loose_feeds/config/settings.py): voyage-3 returns 1024-dim vectors natively; the model is Matryoshka-trained to also serve 256/512/2048 via truncation, but 1024 is the native untruncated dim and the default the SDK returns when `output_dimension` is omitted.                                                                                                              |           |      |

### Implementation Phase 2 — Embedder implementation

- GOAL-202: Land a `VoyageEmbedder` that satisfies the `Embedder` Protocol and rewrite `build_embedder()` to construct it.

| Task     | Description                                                                                                                                                                                                                                                                                                                                                                                                            | Completed | Date |
| -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- | ---- |
| TASK-204 | Create `src/loose_feeds/embed/voyage.py` with `class VoyageEmbedder`. Constructor signature: `__init__(self, *, api_key: str, model: str, output_dim: int, batch_size: int = 128)`. Reject empty `api_key` with `ValueError`. The `api_key` MUST be captured as a private local closure for the lazy `_load` (TASK-205) and MUST NOT be assigned to `self` as a public attribute (RISK-204). Store only `model`, `output_dim`, `batch_size`, `self.dim = output_dim`, and a private `self._client: voyageai.Client \| None = None`. Override `__repr__` to render only `model` and `dim`, never `_client` or the key. |           |      |
| TASK-205 | Implement `def _load(self) -> voyageai.Client` that lazily constructs `voyageai.Client(api_key=<captured key>)` on first call, caches it on `self._client`, and returns it (REQ-208). Mirrors the lazy pattern of `SentenceTransformersEmbedder._load`. `self.dim` is set in `__init__` from `output_dim` so the `Embedder` Protocol stays synchronous (REQ-205). |           |      |
| TASK-206 | Implement private `_encode(self, texts: list[str], input_type: str) -> list[list[float]]`. Resolve the SDK client via `self._load()`. Chunk `texts` into slices of `self.batch_size`. For each chunk, call `client.embed(chunk, model=self.model, input_type=input_type, output_dimension=self.output_dim)`. Concatenate `response.embeddings` (each already a `list[float]`) in input order. L2-normalize each vector (REQ-204) via `v / max(math.sqrt(sum(x*x for x in v)), 1e-12)`. Return `list[list[float]]`. |           |      |
| TASK-207 | Implement `embed(self, texts)` → `self._encode(texts, "document")` and `embed_query(self, texts)` → `self._encode(texts, "query")` (REQ-203).                                                                                                                                                                                                                                                                          |           |      |
| TASK-208 | Rewrite [src/loose_feeds/embed/base.py](../src/loose_feeds/embed/base.py). Imports after rewrite: `import os`, `from typing import Protocol, runtime_checkable`, `from loose_feeds.config.settings import AppSettings`, `from loose_feeds.embed.voyage import VoyageEmbedder` (drop `EmbedderName` and `SentenceTransformersEmbedder`). Keep the `Embedder` Protocol verbatim, delete `_PRESETS`. New `build_embedder(settings: AppSettings) -> Embedder` resolves the api key as `settings.voyage_api_key.get_secret_value() if settings.voyage_api_key else os.environ.get("VOYAGE_API_KEY")`. Raise `RuntimeError("VOYAGE_API_KEY is required …")` if `None` (REQ-206). Construct and return `VoyageEmbedder(api_key=..., model=settings.voyage_embed_model, output_dim=settings.voyage_embed_dim)`. |           |      |
| TASK-209 | Delete [src/loose_feeds/embed/local.py](../src/loose_feeds/embed/local.py) (CON-202 follow-through).                                                                                                                                                                                                                                                                                                                       |           |      |

### Implementation Phase 3 — Tests

- GOAL-203: Bring test coverage back to ≥80 % under the new module set without making network calls.

| Task     | Description                                                                                                                                                                                                                                                                                                                                                                                                                                                                                          | Completed | Date |
| -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- | ---- |
| TASK-210 | Delete [tests/embed/test_local.py](../tests/embed/test_local.py) (covers the deleted module).                                                                                                                                                                                                                                                                                                                                                                                                           |           |      |
| TASK-211 | Rewrite [tests/embed/test_factory.py](../tests/embed/test_factory.py). Every case MUST start with `monkeypatch.delenv("VOYAGE_API_KEY", raising=False)` and `monkeypatch.delenv("LOOSE_FEEDS_VOYAGE_API_KEY", raising=False)` to neutralize developer shell state — otherwise the negative case silently passes when a real key is exported (mirrors the existing scrub in [tests/config/test_settings.py:9-11](../tests/config/test_settings.py#L9-L11)). Cases: (a) `build_embedder` with `voyage_api_key=SecretStr("k")` returns a `VoyageEmbedder` whose `dim == settings.voyage_embed_dim`; (b) `build_embedder` falls back to `monkeypatch.setenv("VOYAGE_API_KEY", "k")`; (c) absent in both → `RuntimeError` with a message mentioning `VOYAGE_API_KEY`.                                                                                                                   |           |      |
| TASK-212 | Add `tests/embed/test_voyage.py`. Inject a duck-typed fake `voyageai.Client` via `monkeypatch.setattr("loose_feeds.embed.voyage.voyageai.Client", FakeClient)` so the fake is installed before any `_load()` call. Cases: (1) `embed(["a","b"])` returns 2 vectors of length `output_dim`, each L2-norm ≈ 1.0 (REQ-204); (2) `input_type` passed to the fake is `"document"` for `embed` and `"query"` for `embed_query` (REQ-203); (3) input length > `batch_size` is split into multiple fake calls and concatenated in order (REQ-207); (4) empty `api_key` → `ValueError`; (5) constructing `VoyageEmbedder(api_key="k", …)` alone (no `embed*` call) does NOT invoke the fake `Client` (REQ-208 lazy contract); (6) `repr(embedder)` does not contain the api key (RISK-204). |           |      |
| TASK-213 | Update [tests/config/test_settings.py](../tests/config/test_settings.py): remove the `assert s.embedder == "bge-m3"` default check (line 16) and the `LOOSE_FEEDS_EMBEDDER` / `multilingual-e5-base` override case (lines 26, 31). Add positive cases — default `voyage_embed_model == "voyage-3"`, default `voyage_embed_dim == 1024`, default `voyage_api_key is None`, plus an env override case asserting `LOOSE_FEEDS_VOYAGE_API_KEY` populates `voyage_api_key.get_secret_value()`. **Do NOT** touch `Components(embedder=FakeEmbedder())` call sites elsewhere in [tests/](../tests/) — those are `Components` constructor kwargs, unrelated to the settings rename (PAT-201 / REQ-202). Grep `embedder=` returns ~18 hits but `tests/config/test_settings.py` is the only one targeting the settings field.                                                                                                                                            |           |      |
| TASK-214 | Update the docstring in `test_create_app_succeeds_when_sites_toml_missing` at [tests/test_startup.py:62-68](../tests/test_startup.py#L62-L68). The injection-via-`state=` rationale survives the migration — it now exists to avoid constructing a real `VoyageEmbedder` (which would resolve `VOYAGE_API_KEY` from the environment, unwanted in CI). Replace the "sentence-transformers model (RISK-001)" wording with that justification; do not drop the rationale.                                                                                                                                                                                                                                                                                              |           |      |

### Implementation Phase 4 — Docs & gate

- GOAL-204: Surface the new operational requirement (API key + data_dir wipe) and prove the gate passes.

| Task     | Description                                                                                                                                                                                                                                                                                                                                                                                          | Completed | Date |
| -------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------- | ---- |
| TASK-215 | Update [CLAUDE.md](../CLAUDE.md): replace the BGE-M3 / multilingual-e5-base description with the Voyage API requirement (env var, default model id, default dim). Add a "Migration note" under the existing LanceDB-wipe paragraph stating that the vector-space change requires `rm -rf "$LOOSE_FEEDS_DATA_DIR"` on first upgrade.                                                                       |           |      |
| TASK-216 | Update [README.md](../README.md) "running locally" section to document the `VOYAGE_API_KEY` requirement (one paragraph + an `export` example). Link to the [Voyage AI API key docs](https://docs.voyageai.com/docs/api-key-and-installation) for key issuance. Mention free-tier credit so the user knows PoC cost is effectively zero. Add a one-paragraph privacy note (RISK-205): article bodies extracted by ingest are sent to Voyage as embedding inputs; the corpus is public-web RSS so no PII concern, but the user-submitted URL path (`POST /api/articles` / MCP `submit_url`) sends user-chosen content the same way and should be considered before submitting private URLs. |           |      |
| TASK-217 | Update [docs/prd.md](../docs/prd.md) to reflect the Voyage migration. Specifically: rewrite the embeddings paragraph at [docs/prd.md:152](../docs/prd.md) (replace "Phase 1 ships two local options … BGE-M3 default / multilingual-e5-base fallback. Cloud providers … out of scope" with a Voyage `voyage-3` description and a pointer to this plan); update the language line [docs/prd.md:154](../docs/prd.md) to drop `sentence-transformers` from the listed deps; rewrite the "Open: embedding model" entry at [docs/prd.md:181](../docs/prd.md) to record that the question was resolved in favor of Voyage. Leave the embedder-migration risk note at [docs/prd.md:179](../docs/prd.md) intact (it still describes the LanceDB rebuild path, which now applies as the migration path). |           |      |
| TASK-218 | Update [docs/operations.md:109](../docs/operations.md): replace the "Embedding model fails to download on first run … sentence-transformers cache lives under ~/.cache/huggingface/" troubleshooting bullet with a Voyage-API-key troubleshooting bullet (missing `VOYAGE_API_KEY`, 401/403 from upstream, network egress to `api.voyageai.com`). |           |      |
| TASK-219 | Update [plan/feature-mvp-1.md](feature-mvp-1.md) to record supersession (consistent with the precedent at [feature-mvp-1.md:13](feature-mvp-1.md)). Add a one-line "Superseded by [feature-voyage-embedder-1.md](feature-voyage-embedder-1.md)" pointer next to each of: NFR-003 ([line 45](feature-mvp-1.md)), TASK-009 ([line 91](feature-mvp-1.md)), TASK-021 ([line 113](feature-mvp-1.md)), TASK-022 ([line 114](feature-mvp-1.md)), DEP-004 ([line 182](feature-mvp-1.md)), FILE-006 ([line 196](feature-mvp-1.md)), RISK-001 ([line 228](feature-mvp-1.md)). Do not edit the historical task content; just append the pointer. |           |      |
| TASK-220 | Run `mise run pre-commit` and verify all sub-tasks pass: `qa:py:lint`, `qa:py:fmt`, `qa:py:type`, `qa:py:test` (≥80 % coverage), `qa:md`, `qa:secrets`. Fix any UP037 / B / SIM lint findings introduced by the new module without `# noqa`.                                                                                                                                                          |           |      |

## 3. Alternatives

- **ALT-201**: Keep a `Literal["voyage", "local"]` factory switch for fallback. Rejected — explicitly out of PoC scope, dead branches age into rot.
- **ALT-202**: Host BGE-M3 on DeepInfra / SiliconFlow to preserve the existing LanceDB vector space (no data wipe needed). Rejected — locks in a second-tier provider, more operational surface, and the user accepted a one-time rebuild.
- **ALT-203**: Use Google Gemini `gemini-embedding-001`. Rejected after token-limit analysis — Gemini's 2,048-input-token cap forces a truncation policy or chunk-and-pool for full-article RSS bodies; Voyage's 32k context preserves the current input shape unchanged.
- **ALT-204**: Voyage `voyage-3-large` (higher quality, $0.18 / 1M tok). Rejected — `voyage-3` already exceeds the local BGE-M3 quality envelope at one-third the price; large can be opted into later by setting `voyage_embed_model` (TASK-202 left the field user-configurable).
- **ALT-205**: Keep `sentence-transformers` as a `[dependency-groups].optional` extra. Rejected — CON-202; partial removal still pulls torch into resolution graphs and leaves dead imports.
- **ALT-206**: Default `voyage_embed_dim=2048` (Matryoshka max for voyage-3). Rejected — doubles LanceDB row size with marginal retrieval gain at personal corpus scale; per the [Voyage embeddings docs](https://docs.voyageai.com/docs/embeddings), `voyage-3` is natively 1024-dim and supports Matryoshka truncation to 256/512 (smaller) or 2048 (recomputed). Passing `output_dimension=1024` is therefore a documented no-op confirming the native dim, retained for explicitness and to surface upstream-default changes loudly via the runtime length assertion in `_encode`.

## 4. Dependencies

- **DEP-201**: `voyageai` Python SDK (PyPI). Provides `voyageai.Client.embed(...)`.
- **DEP-202**: A Voyage API key from the [Voyage AI API key docs](https://docs.voyageai.com/docs/api-key-and-installation), exported as `VOYAGE_API_KEY` (or set as `LOOSE_FEEDS_VOYAGE_API_KEY`).
- **DEP-203**: Outbound HTTPS to `api.voyageai.com` from the host running `loose-feeds` / `loose-feeds-mcp`.

## 5. Files

- **FILE-201**: [pyproject.toml](../pyproject.toml) — swap `sentence-transformers` → `voyageai` in `[project.dependencies]`.
- **FILE-202**: [src/loose_feeds/config/settings.py](../src/loose_feeds/config/settings.py) — remove `EmbedderName`/`embedder`; add `voyage_api_key` / `voyage_embed_model` / `voyage_embed_dim`.
- **FILE-203**: [src/loose_feeds/embed/base.py](../src/loose_feeds/embed/base.py) — drop `_PRESETS`, rewrite `build_embedder` for the single Voyage path.
- **FILE-204**: [src/loose_feeds/embed/local.py](../src/loose_feeds/embed/local.py) — **delete**.
- **FILE-205**: `src/loose_feeds/embed/voyage.py` — **new**; `VoyageEmbedder` class.
- **FILE-206**: [tests/embed/test_local.py](../tests/embed/test_local.py) — **delete**.
- **FILE-207**: [tests/embed/test_factory.py](../tests/embed/test_factory.py) — rewrite for new factory contract.
- **FILE-208**: `tests/embed/test_voyage.py` — **new**; stubs `voyageai.Client`, verifies dim / normalization / input_type / batching / key validation.
- **FILE-209**: [tests/test_startup.py](../tests/test_startup.py) — comment cleanup at line 66.
- **FILE-210**: [CLAUDE.md](../CLAUDE.md) — docs: API-key requirement, default model/dim, data_dir wipe call-out.
- **FILE-211**: [README.md](../README.md) — local-run docs: `VOYAGE_API_KEY` setup + privacy note (TASK-216).
- **FILE-212**: `uv.lock` — regenerated by `uv lock` after TASK-201.
- **FILE-213**: [docs/prd.md](../docs/prd.md) — embeddings paragraph at line 152, language line 154, and "Open: embedding model" line 181 (TASK-217).
- **FILE-214**: [docs/operations.md](../docs/operations.md) — troubleshooting bullet at line 109 (TASK-218).
- **FILE-215**: [plan/feature-mvp-1.md](feature-mvp-1.md) — supersession pointers next to embedder-related IDs (TASK-219).
- **FILE-216**: [tests/config/test_settings.py](../tests/config/test_settings.py) — settings-defaults and env-override cases (TASK-213).

## 6. Testing

- **TEST-201**: `build_embedder` constructs a `VoyageEmbedder` when `voyage_api_key` is provided via `AppSettings`. (TASK-211 case a)
- **TEST-202**: `build_embedder` falls back to `os.environ["VOYAGE_API_KEY"]`. (TASK-211 case b — requires explicit `delenv` of both `VOYAGE_API_KEY` and `LOOSE_FEEDS_VOYAGE_API_KEY` first, otherwise developer shell state pollutes the test)
- **TEST-203**: `build_embedder` raises `RuntimeError` mentioning `VOYAGE_API_KEY` when neither source provides a key. (TASK-211 case c, REQ-206 — same env-scrub precondition as TEST-202)
- **TEST-210**: `tests/config/test_settings.py` covers the new defaults (`voyage_embed_model`, `voyage_embed_dim`, `voyage_api_key is None`) and the `LOOSE_FEEDS_VOYAGE_API_KEY` env override. (TASK-213)
- **TEST-211**: `VoyageEmbedder` construction does NOT invoke `voyageai.Client` until first `embed*` call. (TASK-212 case 5, REQ-208)
- **TEST-212**: `repr(VoyageEmbedder(...))` does not leak the api key. (TASK-212 case 6, RISK-204)
- **TEST-204**: `VoyageEmbedder.embed(["a","b"])` returns vectors of length `output_dim`, all L2-norm ≈ 1.0. (REQ-204)
- **TEST-205**: `embed` passes `input_type="document"`, `embed_query` passes `input_type="query"` to the underlying client (REQ-203) — assert against captured kwargs on the fake client.
- **TEST-206**: Input list of length `batch_size + 3` produces 2 fake-client calls; output preserves input order. (REQ-207)
- **TEST-207**: `VoyageEmbedder(api_key="")` raises `ValueError`. (TASK-204)
- **TEST-208**: Existing pipeline / scheduler / domain / api / mcp / web tests continue to pass against `FakeEmbedder` ([tests/conftest.py](../tests/conftest.py)) unchanged (PAT-201 sanity).
- **TEST-209**: `qa:py:test` line + branch coverage ≥ 80 % over `src/loose_feeds/embed/` (CON-203).

## 7. Risks & Assumptions

- **RISK-201**: Voyage API quota / rate limits during burst ingest. Mitigation deferred — `_safe_embed` already turns per-call failure into a per-article skip; if 429s become routine, add backoff in a follow-up (out of PoC scope, NFR-201).
- **RISK-202**: `voyage-3` deprecation / model rename. Mitigation: model id is a config field (`voyage_embed_model`), so swapping requires only an env-var or settings change.
- **RISK-203**: API outage produces a hard ingest stop with no local fallback. Acceptable for PoC — user is the only consumer and prefers fresh items over stale ones.
- **RISK-204**: API key leakage via logs. `pydantic.SecretStr` is used in settings; the embedder must NOT log `api_key` or the SDK client representation.
- **RISK-205**: Sending article bodies to a third party. Articles are public-web RSS content; no PII concern, but call this out in `README.md` privacy note.
- **RISK-206**: Voyage is a smaller vendor than Google/OpenAI; provider lock-in risk and longevity risk are non-zero. Mitigation: the `Embedder` Protocol boundary is unchanged, so swapping providers later is a single-file change.
- **ASSUMPTION-201**: `voyageai.Client.embed(...)` accepts `input_type` ∈ {`"document"`, `"query"`} and `output_dimension` ∈ {256, 512, 1024, 2048} for `voyage-3`, returning an object with `.embeddings: list[list[float]]`. (Verify against installed SDK version at TASK-206 time; adjust call shape if upstream API differs.)
- **ASSUMPTION-202**: Embeddings returned by Voyage are normalized per docs; explicit L2-normalization in `_encode` is therefore idempotent but retained for invariant clarity (REQ-204).
- **ASSUMPTION-203**: No live production users exist, so a one-shot LanceDB rebuild (`rm -rf "$LOOSE_FEEDS_DATA_DIR"`) is acceptable; no migration script is needed.

## 8. Related Specifications / Further Reading

- [plan/feature-mvp-1.md](feature-mvp-1.md) — Phase-1 MVP scope and the CON-004 completion gate.
- [plan/refactor-content-storage-lancedb-1.md](refactor-content-storage-lancedb-1.md) — prior LanceDB-schema-change precedent for `data_dir` wipes.
- [CLAUDE.md](../CLAUDE.md) — `Components` bundle, `Embedder` Protocol consumer sites, data_dir wipe policy.
- [Voyage AI Text embeddings docs](https://docs.voyageai.com/docs/embeddings)
- [`voyageai` Python SDK](https://github.com/voyage-ai/voyageai-python)

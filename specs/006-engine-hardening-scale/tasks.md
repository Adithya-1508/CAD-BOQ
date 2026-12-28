# Tasks: Engine Hardening & Scale

**Feature ID:** `006-engine-hardening-scale`  
**Status:** Approved — Implementing  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Clarification Lock & Setup
- [x] `T001` Lock engineering defaults in `spec.md`, `plan.md`, `data-model.md`, and `contracts/hardening-and-import.md`.
- [x] `T002` Add `RateImportRow` and `RateImportReport` Pydantic v2 models (`extra="forbid"`) to `schemas.py`.

## Phase 2: US1 — Zero-Truncation Phase A Deep Agent (`boq_agent.py`)
- [x] `T003` [US1] Implement `_SlimPhaseAMiddleware(AgentMiddleware)` (`wrap_model_call` + `awrap_model_call`) stripping unused `FilesystemMiddleware`/`SubAgentMiddleware` tools (`read_file`, `task`, etc.) and trimming redundant injected prompt text while keeping `create_deep_agent()`, `StateBackend()`, and slim `TodoListMiddleware(...)` (`deepagents==0.7.56`).
- [x] `T004` [US1] Configure `FilesystemMiddleware(backend=StateBackend(), tools=["read_file"], system_prompt="", custom_tool_descriptions={"read_file": "Read virtual file."})` and slim `TodoListMiddleware(system_prompt=..., tool_description=...)` inside `create_boq_deep_agent()`.
- [x] `T005` [US1] Add `tests/test_phase_a_budget.py` asserting exact outbound Phase A tool list (`batch_search_rate_catalog`, `lookup_rate_assembly`, `write_todos` only), serialized schema + prompt + 12-element batch `4,152` chars (`1,038` est. tokens < `2,048`), `write_todos` present, and zero `torch` import.

## Phase 3: US2 — Bulk CPWD/SOR Importer & 1,000-Item FTS5 Benchmark (`rates_db.py`, `evals.py`)
- [x] `T006` [P] [US2] Implement `import_rate_book(...)` (CSV `utf-8-sig` & JSON, full pre-validation, `--dry-run`, atomic `BEGIN IMMEDIATE` transaction + rollback, FTS5 rebuild) and `argparse` `import-rates` CLI subcommand in `rates_db.py` (preserving bare `python rates_db.py` behavior).
- [x] `T007` [P] [US2] Add deterministic 1,000-item synthetic Indian CPWD/DSR generator + benchmark runner (`evals.py --benchmark-fts1000` in temp dir) reporting p50/p95 query latency, top-3 recall, and `CATALOG_MISS_REVIEW` false-positive rate.
- [x] `T008` [US2] Add `tests/test_rates_scale_1000.py` verifying CSV/JSON bulk import happy path, UTF-8 BOM handling, `--dry-run`, atomic rollback on bad row (`IN-BASE-2026` untouched), and 1,000-row FTS5 gates (`p95 = 4.58 ms < 50 ms`, `top-3 recall = 1.00`, `0%` out-of-catalog false positives).

## Phase 4: US3 — Messy DXF Hardening (`intake_chain.py`, `sample_generator.py`)
- [x] `T009` [US3] Add recursive nested `INSERT` expansion (`MAX_BLOCK_RECURSION_DEPTH=4` + `visited_blocks` cycle detection + `virtual_entities()` transform propagation), `HATCH` boundary area fallback with island/hole subtraction, `XREF` warning detection, and `PAPERSPACE` exclusion warnings in `intake_chain.py`.
- [x] `T010` [P] [US3] Add `adv_13_nested_blocks.dxf`, `adv_14_hatched_rooms.dxf`, and `adv_15_xref_paperspace.dxf` plus ground-truth entries to `sample_generator.py` (20 fixtures total; `case_01..05` untouched).
- [x] `T011` [US3] Add `tests/test_messy_dxf_hardening.py` covering nested block transforms, cycle detection, depth cap, `HATCH` islands/holes (no double-count), `XREF` unresolved warnings, `PAPERSPACE` filtering, and `adv_13..15` deterministic parsing with zero `torch` import.

## Phase 5: Verification Gate
- [x] `T012` Run full zero-GPU CI suite (`68/68` passed), `evals.py --offline --deterministic --subset all` (`20` cases, `17/17` vector `f1=1.00`, `5/5` Go/No-Go `true`), `pip check` clean, zero new pip deps, and zero churn in `rates.db` / `samples/case_01..05`.
- [x] `T013` Live GTX 1650 `T013` sweep verified **5/5** (`case_03`: `28.3s, f1=1.00`; `adv_12`: `409.0s, f1=1.00, fb=False`; `adv_13`: `20.6s, f1=1.00`; `adv_14`: `12.5s, f1=1.00`; `adv_15`: `13.7s, f1=1.00`; all 5/5 at `fb=False, rate=1.00, peak=2243MiB <= 2300MiB`, `truncated=0`). Milestone **M6** marked `COMPLETE` in `specs/ROADMAP.md`.

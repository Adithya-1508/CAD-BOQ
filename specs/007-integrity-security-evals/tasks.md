# Tasks: Costing Integrity, Export Security & Honest Evals

**Feature ID:** `007-integrity-security-evals`  
**Milestone:** `M7`  
**Prerequisite:** `C1`–`C6` locked `2026-12-28` in [spec.md](./spec.md).

---

## Phase 1 — Setup & Pre-Implementation Verification
- [x] `T001` Audit `tests/test_deterministic_costing.py` and `tests/test_validator_and_routing.py` for any direct duplicate `element_id` construction on `RawCADInventory` and confirm `C1`–`C6` resolutions in [spec.md](./spec.md). *(Found `test_duplicate_element_ids_deduped_in_costing_and_partition` constructs duplicate `W-001` directly; will switch to `model_construct`.)*

## Phase 2 — Foundational Schema & Dependency Alignment
- [x] `T002` `[P]` Tighten Pydantic v2 validators in `schemas.py` (`allow_inf_nan=False`, non-negative bounds, `net_area_m2 <= gross_area_m2`, unique `item_no`, `HumanDecision` `override_items` requires `override_boq`, expanded `final_status` literal).
- [x] `T003` `[P]` Create `requirements-cpu.txt` with `opencv-python-headless==5.1.0.95` (`C4`) and exact locked CPU pins from `requirements.lock.txt` (do NOT modify local `.venv`), update `requirements.txt` to include `-r requirements-cpu.txt`, and update `.github/workflows/ci-cpu.yml` to run `pip install -r requirements-cpu.txt`.

## Phase 3 — User Story 1: Deterministic Validator Truth & Atomic Assemblies
- [x] `T004` Make `boq_agent.compute_boq_from_selections()` reject non-INR currency mismatches (`C1`), validate assembly category match, and stage composite assembly children atomically (rollback all partial children if any member is missing/invalid).
- [x] `T005` Upgrade `validator.py` with `ELEMENT_FABRICATED`, `DUPLICATE_ELEMENT_BILLING`, `CATEGORY_MISMATCH`, `INVENTORY_QTY_MISMATCH`, `WASTAGE_MISMATCH`, `GST_MODE_MISMATCH`, `GST_PCT_MISMATCH`, `CURRENCY_MISMATCH`, `ASSEMBLY_CATEGORY_MISMATCH`, `ASSEMBLY_INCOMPLETE`, `ASSEMBLY_MULTIPLIER_MISMATCH`, and pass `enable_wastage` from `master_graph._run_validator_node()`.
- [x] `T006` Change `validator.run_llm_semantic_audit()` exception handler to fail closed (`llm_audit_passed=False`, `severity="error"`, `AUDIT_LLM_ERROR`), including init/`with_structured_output` failures.

## Phase 4 — User Story 2: Money, Cache & HITL Integrity
- [x] `T007` Expand `state_store.compute_cache_key()` with `currency`, `project_name`, `run_vision`, `skip_llm_audit`, `model_name`, and `code_version` (`ENGINE_CODE_VERSION` constant per `C6`).
- [x] `T008` Update `master_graph.py` (`run_boq_workflow`, `_run_human_approval_node`, `_run_finalize_node`, `_route_after_human`) to enforce currency check, label unvalidated HITL approves distinctly (`approved_with_override` per `C2`), exclude override approvals from `run_cache`, prevent `None` override loops, and pass all expanded fields to `compute_cache_key()`. *(Cache write uses `state.get("project_name")` to match lookup key.)*

## Phase 5 — User Story 3: Export Security, Worker Resilience & Upload Hardening
- [x] `T009` `[P]` Add `_safe_excel_text()` to `export_xlsx.py` and sanitize every untrusted string cell across all 4 workbook tabs while preserving intentional openpyxl formulas.
- [x] `T010` `[P]` Harden `gpu_guard.py`: wrap per-job setup inside `try/except`, enforce `JOB_TIMEOUT_SECONDS=600` via `asyncio.wait_for`, and drain/resolve pending queued futures cleanly in `stop()`.
- [x] `T011` `[P]` Harden `server.py`: enforce `MAX_UPLOAD_BYTES=50 MiB` (`HTTP 413`) with async chunked reads + temp-file cleanup on failure, validate currency (`HTTP 400`), pass expanded cache-key fields, and add optional env-gated `BOQ_API_KEY` guard (`C3`) with non-localhost security warning.

## Phase 6 — User Story 4: Honest Evals & WDDM VRAM Fix
- [x] `T012` Update `evals.py`: fix WDDM `compute_mb == 0` → `None` + `vram_source` tracking, unique per-run `thread_id` in `_run_live_case()`, remove synthetic `1.0` scores on HITL cases, isolate `hitl_summary` & `alias_assisted_summary` from headline vector F1 / rate / first-pass metrics, and eliminate vacuous-pass gates (adding `steady_vram_within_budget` and `agent_fallback_rate_ok` per `C5`).

## Phase 7 — Negative/Adversarial Tests & Existing-Test Alignment
- [x] `T013` Create `tests/test_integrity_invariants.py` proving every Critical/High defect fails fast (`0.01 m²` for `100 m²` wall, fabricated ID, duplicate direct & direct+assembly billing, wrong category, wastage/GST/currency mismatch, partial assembly atomic rollback, cross-category assembly hint, `NaN`/`Inf`/negative/`net > gross`, semantic audit fail-closed, cache key isolation across all new fields, HITL force-approve excluded from cache, `override_items` w/ `None` rejected, `=HYPERLINK`/`+`/`-`/`@` Excel sanitization preserving formulas, `GPUGuard` setup exception/timeout/`stop()` future drain, `50 MB` upload `HTTP 413` + optional `BOQ_API_KEY`, WDDM `0 MiB` fallback, honest HITL/alias eval isolation, empty-pool/missing-VRAM gate failures).
- [x] `T014` Update affected assertions in `tests/test_validator_and_routing.py` (`approved_with_override`), `tests/test_evals_metrics.py` (new gate keys/modes), `tests/test_deterministic_costing.py` (`model_construct` for duplicate `element_id` dedup test), `tests/test_state_store.py` (`approved_with_override`), and `tests/test_workbench_ui.py` (`approved_with_override` badge), plus update `static/app.js` / `static/styles.css` for the warning override badge.

## Phase 8 — Verification Gate
- [x] `T015` Run `.\.venv\Scripts\python.exe -m pytest -m "not gpu" -v` (`78 passed`), `.\.venv\Scripts\python.exe evals.py --offline --deterministic --subset baseline` (`exit 0`, 7/7 gates), `.\.venv\Scripts\python.exe evals.py --offline --deterministic --subset all` (`exit 0`, 7/7 gates), and `.\.venv\Scripts\python.exe -m pip check` (`No broken requirements found.`); zero churn in `rates.db` / `samples/` / `boq_state.db` / `outputs/`.
- [x] `T016` Live GTX 1650 baseline check verified (`eval_reports\eval_20261229_064326.json`: `case_01`–`03` all `approved, f1=1.00, rate=1.00, fp=1, dev=2243 MiB`; `case_04` `approved, f1=0.75, dev=2292 MiB`; `case_05` `interrupted, hitl_acc=1.0, f1=0.00`; `agent_fallback_rate=0.00%`; `vram_within_budget=true` at `2292 ≤ 2300 MiB`), Ollama `/api/ps` `ollama_ps_fallback` added for WDDM steady VRAM, `specs/ROADMAP.md` updated to **M7 COMPLETE**, and committed locally (never moving `v1.0.0` or `v1.0.1`).

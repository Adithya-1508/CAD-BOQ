# Feature Specification: Costing Integrity, Export Security & Honest Evals

**Feature ID:** `007-integrity-security-evals`  
**Milestone:** `M7`  
**Priority:** `P0` (blocks Feature `008` real-world parser upgrades so parser fixes are measured against trustworthy math, security, and eval gates)  
**Status:** Approved — Implementing (`C1`–`C6` locked `2026-12-28`)  
**Target Modules:** `validator.py`, `schemas.py`, `boq_agent.py`, `master_graph.py`, `state_store.py`, `export_xlsx.py`, `gpu_guard.py`, `server.py`, `evals.py`, `requirements.txt`, `.github/workflows/ci-cpu.yml`, `tests/test_integrity_invariants.py`

---

## Overview & User Value

Features `001`–`006` delivered the full local-first engine, workbench UI, and messy-DXF hardening (`68/68` zero-GPU tests, `5/5` live M4 & M6 gates). However, a full codebase audit paired with the 8-file real-world blueprint audit (`real_world_audit/AUDIT_REPORT.md`) uncovered structural defects in **validator truth, currency/cache/HITL integrity, Excel/upload security, worker fault handling, WDDM VRAM sampling, and evaluation honesty**.

Fixing those invariants **before** Feature `008` (real-world parser & OCR crash fixes) ensures that:
- Every billed BOQ line is provably grounded in `RawCADInventory` quantities, categories, wastage, GST slabs, and complete atomic assemblies.
- Untrusted CAD/LLM text can never execute formulas in Excel deliverables, oversized uploads cannot exhaust disk or stall the event loop, and hung GPU jobs cannot deadlock the single-worker queue.
- Evaluation scores never disguise HITL pauses, pre-loaded aliases, empty pools, or Windows WDDM `0 MiB` process readings as synthetic passes.

---

## User Scenarios & Testing

### User Story 1 — Deterministic Validator Truth & Atomic Assemblies (Priority: P0)
As a Quantity Surveyor relying on the Validator Gate, I want pure Python to reject any BOQ line whose quantity, element ID, category, wastage, GST slab, or assembly membership diverges from `RawCADInventory` and `rates.db`, and I want semantic audit outages to fail closed rather than silently approving unverified estimates.

**Acceptance Scenarios:**
1. **Given** an extracted wall element (`W-001`, `100.0 m²`, `category="wall"`), **When** a draft bills `0.01 m²` for `W-001`, **Then** `validate_boq()` emits an error (`INVENTORY_QTY_MISMATCH`) and sets `math_passed=False`.
2. **Given** a draft containing a fabricated `element_id` absent from `RawCADInventory`, or billing the same `element_id` twice (direct+direct or direct+assembly), **Then** `validate_boq()` emits `ELEMENT_FABRICATED` or `DUPLICATE_ELEMENT_BILLING` and fails validation.
3. **Given** a draft pairing a `wall` element with a `door` rate code (even if units happen to match), **When** `validate_boq()` runs, **Then** it emits `CATEGORY_MISMATCH` and fails validation.
4. **Given** a rate book with `gst_mode="category_slab"` or `enable_wastage=True`, **When** a line item carries the wrong `wastage_qty`, `wastage_pct`, `gst_pct`, or `boq.gst_mode`, **Then** `validate_boq()` emits `WASTAGE_MISMATCH`, `GST_PCT_MISMATCH`, or `GST_MODE_MISMATCH` and fails validation.
5. **Given** a composite assembly (`ASM-*`) where member 2 of 3 is missing in `rates.db` or whose category conflicts with `src_el.category`, **When** `compute_boq_from_selections()` runs with `expand_assemblies=True`, **Then** zero partial child lines are emitted for that element, the element is cleanly escalated via `unresolved_elements`, and any manually constructed incomplete assembly draft fails `validate_boq()` with `ASSEMBLY_INCOMPLETE` / `ASSEMBLY_CATEGORY_MISMATCH` / `ASSEMBLY_MULTIPLIER_MISMATCH`.
6. **Given** an `ExtractedElement`, `BOQLineItem`, or `BOQEstimate` carrying `NaN`, `Inf`, negative numeric values, duplicate IDs, or `net_area_m2 > gross_area_m2`, **When** Pydantic validates the payload, **Then** `ValidationError` is raised immediately.
7. **Given** `run_llm_semantic_audit()` encounters an Ollama exception or malformed response, **When** `validate_boq(..., run_llm_audit=True)` runs, **Then** `llm_audit_passed=False`, `passed=False`, and an error-severity `AUDIT_LLM_ERROR` issue is recorded (fail closed).

### User Story 2 — Money, Cache & HITL Integrity (Priority: P0)
As an estimator and auditor reviewing persisted jobs, I want monetary totals never relabeled into another currency without conversion, cache hits strictly keyed to every output-affecting input, and force-approved HITL overrides clearly labeled and excluded from clean cache entries.

**Acceptance Scenarios:**
1. **Given** a request with `currency="USD"` or `"AED"` against an INR rate book (`IN-BASE-2026`), **When** `run_boq_workflow()` / `POST /generate-boq` / `compute_boq_from_selections()` executes, **Then** it rejects the request cleanly with `ValueError` / `HTTP 400` (`currency == rate_book.currency`) rather than relabeling INR figures as USD/AED.
2. **Given** two runs on the same file differing only in `currency`, `project_name`, `run_vision`, `skip_llm_audit`, `model_name`, or `code_version`/`OVERLAY_VERSION`, **When** `compute_cache_key()` runs, **Then** the keys differ and no cross-parameter cache collision occurs.
3. **Given** a paused HITL job where an operator chooses `action="approve"` while validation has NOT passed, **When** the graph finalizes, **Then** `final_status` is set to `"approved_with_override"`, the deliverable records the override, the UI renders a warning badge while still exposing exports, and `run_cache` is NOT written.
4. **Given** a `HumanDecision(action="override_items", override_boq=None)` payload, **When** parsed by Pydantic or routed in `master_graph.py`, **Then** it is rejected immediately (`HTTP 422` / `ValidationError`) and can never loop between `human_approval` and `validator_node`.

### User Story 3 — Export Security, Worker Resilience & Upload Hardening (Priority: P1)
As a deployment operator running the FastAPI server on Windows, I want Excel exports safe against formula injection, oversized or slow uploads bounded without blocking the event loop, and the single-worker GPU queue resilient against setup exceptions, hung jobs, and shutdown deadlocks.

**Acceptance Scenarios:**
1. **Given** CAD notes, `project_name`, element IDs, descriptions, warnings, or reviewer notes starting with `=`, `+`, `-`, or `@` (e.g., `=HYPERLINK("http://evil")`), **When** `build_boq_workbook()` generates `.xlsx`, **Then** every untrusted text cell is prefixed with `'` while intentional pricing/summary formulas (`=ROUND(...)`, `=SUM(...)`, `=SUMIF(...)`, `=IF(...)`, cross-sheet `='Detailed BOQ'!K...`) remain unescaped and live.
2. **Given** a queued job whose setup raises an unexpected exception (e.g., malformed env `int()` parse) or whose execution exceeds `JOB_TIMEOUT_SECONDS` (default `600s`), **When** `GPUGuard._worker_loop()` processes it, **Then** the job transitions cleanly to `status="failed"` with error details, CUDA cache is flushed, the future resolves, and subsequent queued jobs execute normally.
3. **Given** pending futures sitting in `GPUGuard._queue` when `stop()` executes, **When** shutdown finishes, **Then** every pending future is resolved/cancelled cleanly (zero hanging awaits).
4. **Given** an uploaded file larger than `50 MB` (`MAX_UPLOAD_BYTES`), **When** `POST /generate-boq/upload` streams the body asynchronously in chunks, **Then** streaming aborts immediately, partial temp files are deleted, and `HTTP 413` is returned without blocking the event loop.
5. **Given** a non-localhost deployment setting `BOQ_API_KEY`, **When** protected endpoints are called without a matching `X-API-Key` or `Authorization: Bearer` header (constant-time `hmac.compare_digest`), **Then** `HTTP 401` is returned; `GET /health` and `/ui` static assets remain accessible, and when unset on `127.0.0.1`, local workbench access remains frictionless.

### User Story 4 — Honest Evals, WDDM VRAM Fix & Dependency Single Source of Truth (Priority: P1)
As a maintainer evaluating changes on Windows GTX 1650 and GitHub Actions CPU CI, I want headline eval metrics unpolluted by HITL-pause or pre-loaded alias cases, zero cross-run SQLite contamination, accurate WDDM VRAM gating, and a single source of truth for pip dependencies.

**Acceptance Scenarios:**
1. **Given** an eval run covering `adv_04`, `adv_11` (HITL-pause) and `adv_06` (pre-loaded alias), **When** `build_summary_report()` computes headline scores, **Then** vector F1 / rate-mapping / first-pass gates exclude HITL-pause and alias-assisted fixtures, reporting them in dedicated `hitl_summary` and `alias_assisted_summary` blocks instead.
2. **Given** two consecutive live eval runs against the same `checkpoints.db`, **When** `_run_live_case()` invokes `run_boq_workflow()`, **Then** each run uses a unique `thread_id` so prior checkpoints never leak into later runs.
3. **Given** an eval run with an empty evaluation pool, missing VRAM readings in live GPU mode (`offline_live_llm` / `live_llm`), `agent_fallback_rate > 0.0` on clean vector non-HITL cases, or `steady_vram_mb > steady_vram_mb_limit`, **When** `compute_go_no_go_checks()` runs, **Then** the corresponding gate evaluates to `False` (no vacuous passes; `--subset baseline` stays green with no HITL fixtures).
4. **Given** Windows WDDM returns `procs=[...]` with `usedGpuMemory == 0` from `nvmlDeviceGetComputeRunningProcesses()`, **When** `_sample_vram_pair_mb()` runs, **Then** `compute_mb` is reported as `None` (unavailable) and gating falls back to `device_peak_mb` rather than falsely passing `0 MiB`.
5. **Given** `requirements.txt` and `.github/workflows/ci-cpu.yml`, **When** inspected or executed in CI, **Then** both derive CPU dependencies (`shapely`, `openpyxl`, `langchain-text-splitters`, `opencv-python-headless`, `nvidia-ml-py`) from `requirements-cpu.txt` with zero duplicated inline package lists.

---

## Functional Requirements

- **FR-001 (Inventory & Category Truth):** `validator.py` MUST verify every line item's `element_id` exists in `RawCADInventory`, reject duplicate billing of any element (direct-direct or direct+assembly), compare `quantity` against `src_el.quantity` (or IS 1200 `net_area_m2` × `qty_multiplier` for `PLS-*`/`PNT-*` assembly children, within rounding tolerance), and enforce `category` + `unit` match against both `src_el` and `rates.db`.
- **FR-002 (Wastage, GST & Contingency Truth):** `validator.py` MUST validate `wastage_pct`, `wastage_qty`, `gst_pct`, `boq.gst_mode`, and `contingency_amount` against the active rate book and `enable_wastage` flag.
- **FR-003 (Complete & Atomic Assemblies):** `boq_agent.py` MUST stage assembly child lines and commit atomically (zero partial children on missing member or category mismatch). `validator.py` MUST validate assembly category match, completeness of all members, and exact `qty_multiplier` ratios.
- **FR-004 (Finite & Bounded Schemas):** `schemas.py` MUST reject `NaN`/`Inf`, negative quantities/rates/totals, `net_area_m2 > gross_area_m2`, duplicate `element_id` in `RawCADInventory`, and duplicate `item_no` in `BOQEstimate`, plus `override_items` without `override_boq`.
- **FR-005 (Fail-Closed Semantic Audit):** `validator.run_llm_semantic_audit()` MUST set `audit_passed=False` and emit error-severity `AUDIT_LLM_ERROR` on any runtime/parsing exception.
- **FR-006 (Currency Guard):** Reject non-INR currency requests lacking an explicit conversion rate before pricing or caching.
- **FR-007 (Expanded Cache Key & Override Exclusion):** `state_store.compute_cache_key()` MUST include `currency`, `project_name`, `run_vision`, `skip_llm_audit`, `model_name`, `code_version`/`OVERLAY_VERSION`, and `rate_book_version`. Force-approved HITL runs MUST use a distinct override `final_status` and MUST NOT populate `run_cache`.
- **FR-008 (Excel Formula-Injection Sanitization):** `export_xlsx.py` MUST prefix leading `=`, `+`, `-`, `@` on all untrusted string cells with `'` while keeping generated pricing/summary formulas live.
- **FR-009 (GPUGuard Timeout & Shutdown Safety):** `gpu_guard.py` MUST wrap worker setup inside `try/except`, enforce `JOB_TIMEOUT_SECONDS` (default `600s`), and resolve/fail all queued futures on `stop()`.
- **FR-010 (Upload Cap, Async Chunked I/O & Auth Note):** `server.py` MUST enforce `MAX_UPLOAD_BYTES = 50 MiB` (`HTTP 413`), write uploads via async chunked reads without blocking the event loop, clean up partial files on error, and document/support optional `BOQ_API_KEY` for non-localhost deployments.
- **FR-011 (Honest Eval Metrics, Unique `thread_id`, WDDM Fix & Deps Reconciliation):** `evals.py` MUST isolate HITL/alias cases into sub-metrics, generate unique per-run `thread_id`s, eliminate vacuous-pass gates, treat WDDM `compute_mb == 0` as `None`, and unify `requirements.txt` / `.github/workflows/ci-cpu.yml`.
- **FR-012 (Negative/Adversarial Test Suite):** `tests/test_integrity_invariants.py` MUST deterministically exercise every Critical/High invariant above with zero GPU and `"torch" not in sys.modules`.

---

## Edge Cases

- **Negative literal CAD numbers vs. formula strings:** Numeric cells (`float`/`int`) in `export_xlsx.py` (e.g., `-5.0` if ever displayed) MUST stay typed numbers, never prefixed with `'`; sanitization applies strictly to `str` values whose leading character (after optional leading whitespace/tabs/CR? — check raw `startswith(("=", "+", "-", "@"))` plus trimmed check for `=`, `+`, `@` so `- ` labels are safe) triggers Excel formula evaluation.
- **Valid `other` category fallback rate (`OTHER-MISC`):** When an element itself has `category="other"`, its matched rate code may have `category="other"` (or explicit human override when `allow_rate_override=True` — confirm exact override scoping so `CATEGORY_MISMATCH` still passes legitimate operator-approved overrides in `override_items` without disabling `element_id` / `quantity` truth).
- **WDDM `compute_peak_mb` vs. transient desktop spike:** When `nvmlDeviceGetComputeRunningProcesses` returns `0` under Windows WDDM, falling back to `device_peak_mb` may include desktop/browser VRAM; operators should minimize GPU-accelerated browser tabs during live Go/No-Go sweeps, and `vram_source` (`"compute"` vs. `"device_fallback"` vs. `"unavailable"`) MUST be recorded explicitly in `EvalSummaryReport`.
- **Existing `test_validator_and_routing.py` & `test_evals_metrics.py`:** Planned breaking-change updates are enumerated explicitly in `plan.md`.
- **Zero-regression floor:** `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`) MUST remain at `0.00%` error under default `IN-BASE-2026`.

---

## Non-Goals

- Fixing real-world CAD/PDF parser or PaddleOCR native crash issues (`07`/`08` crash, `model_1to1_metres.dxf`, double-line walls, Portuguese/layer-`0` conventions, `01_home_floor_plan.dwg` nested-block timeout, un-partitioned `REPAIR-R*` overflow) — reserved for **Feature `008` (Milestone M8)**.
- Adding live online FX rate fetching APIs or new pip dependencies.
- Changing the single local LLM (`qwen2.5:3b`) or raising `num_ctx` above `4096`.
- Rewriting `boq_agent.py` Phase A/B architecture or modifying `v1.0.0`/`v1.0.1` tags.

---

## Resolved Decisions (`C1`–`C6`, Locked `2026-12-28`)

1. **`C1` Currency:** Reject currency mismatches outright (`HTTP 400` / `ValueError`) by enforcing `currency == rate_book.currency` (`INR` for all current books) — no silent relabeling, no unverified FX conversion.
2. **`C2` Override Status:** Use `"approved_with_override"` when `HumanDecision(action="approve")` bypasses a failed `validation_report`. Never write `"approved_with_override"` jobs into `run_cache`, and render a warning badge in `static/app.js` / `static/styles.css` while preserving exports.
3. **`C3` Optional `BOQ_API_KEY`:** Env-gated `X-API-Key` / `Authorization: Bearer` middleware checked with `hmac.compare_digest` when `BOQ_API_KEY` is non-empty (open on `127.0.0.1` when unset). `GET /health`, `GET /`, and `/ui` static assets remain accessible.
4. **`C4` OpenCV in `requirements-cpu.txt`:** Pin `opencv-python-headless==5.1.0.95` in `requirements-cpu.txt` so `ubuntu-latest` CI never fails on missing `libGL.so.1`. Do **not** modify or reinstall packages in the local Windows `.venv`.
5. **`C5` Honest Eval Gates:** `vram_within_budget` and `steady_vram_within_budget` fail (`False`) when VRAM telemetry is `None` in live GPU modes (skip/pass only in `offline_deterministic`); enforce live `agent_fallback_rate == 0.0` on clean vector non-HITL cases; require non-empty HITL pool on `hitl_escalation_recall_eq_1_00` only when the evaluated subset manifest includes HITL fixtures (`adversarial` / `all`).
6. **`C6` Cache Version:** Use an explicit `ENGINE_CODE_VERSION` constant alongside `OVERLAY_VERSION` in `state_store.compute_cache_key()`.

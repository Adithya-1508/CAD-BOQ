# Implementation Plan: Costing Integrity, Export Security & Honest Evals

**Feature ID:** `007-integrity-security-evals`  
**Milestone:** `M7`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [contracts/integrity-and-evals.md](./contracts/integrity-and-evals.md)  
**Tasks:** [tasks.md](./tasks.md)

---

## Constitution Check (Articles I–VI)

| Article | Requirement | Compliance Plan | Status |
| :--- | :--- | :--- | :---: |
| **I — Deterministic First, AI Second** | Pure Python owns 100% of arithmetic, catalog integrity, and coverage checks; zero LLM fabrication | Strengthens `validator.py` (qty, category, ID, dedup, wastage, GST, assembly completeness) and makes `boq_agent.py` assembly expansion atomic; zero new LLM responsibilities | PASS |
| **II — Strict Schema Enforcement** | Pydantic v2 (`extra="forbid"`), `method="json_schema"`, additive `BOQWorkflowState` | Adds finite/bounds/uniqueness validators in `schemas.py` and `HumanDecision` `override_items` invariant; additive `EvalSummaryReport` fields; keeps `BOQLineItem.round_numeric_fields` intentionally NOT auto-fixing `total_price` | PASS |
| **III — Single-Model 4 GB VRAM Ceiling** | `qwen2.5:3b`, `num_ctx=4096`, `steady ≤ 2200 MiB`, `peak ≤ 2300 MiB`, serialized `GPUGuard` | Hardens `GPUGuard` (`try/except`, `600s` timeout, clean `stop()`), fixes WDDM `compute_peak_mb == 0` fallback, gates steady VRAM and fallback rate in `evals.py` | PASS |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector** | No eager `torch` import on vector/CI paths; `PaddleOCR(device="cpu")` | Zero `torch` imports added anywhere; all new negative tests run pure CPU with `"torch" not in sys.modules` | PASS |
| **V — Dual Validator Gate & Fail-Fast HITL** | Pure Python runs before semantic audit; `MAX_RETRIES=2`; immediate HITL on non-retryable codes | Semantic audit now fails closed (`AUDIT_LLM_ERROR`, `severity="error"`); force-approved HITL gets distinct status and cannot pollute `run_cache`; `None` override loops eliminated | PASS |
| **VI — Brownfield Preservation & 5-Layer Separation** | Preserve working stack, zero new pip deps, `case_01`/`case_02` at `0.00%` error | Surgical edits in existing modules only; reconciles `requirements.txt` & `ci-cpu.yml` strictly from already-locked `requirements.lock.txt` packages (zero new deps) | PASS |

---

## Module-by-Module Design (Grounded in Exact Symbols & Lines)

### 1. `schemas.py`
- **`ExtractedElement` (lines 64-88):**
  - Add `@field_validator` / `Field(allow_inf_nan=False)` (or a shared `_require_finite` helper) on `quantity`, `confidence`, `gross_area_m2`, `opening_deduction_m2`, `net_area_m2`, `width_m`, `height_m` with non-negative bounds (`ge=0.0` on `opening_deduction_m2`, `gross_area_m2`, `net_area_m2`; `gt=0` on `quantity`, `width_m`, `height_m`).
  - Add `@model_validator(mode="after")` rejecting `net_area_m2 > gross_area_m2 + 1e-6` when both are non-null.
- **`RawCADInventory` (lines 91-110):**
  - Enforce `allow_inf_nan=False` on `scale_factor_to_m`.
  - Add `@model_validator(mode="after")` rejecting duplicate `element_id` values in `elements` (note: check existing dedup tests in `tests/test_deterministic_costing.py` before enabling — see Breaking-Change Risk #2 below!).
- **`BOQLineItem` (lines 185-221) & `BOQEstimate` (lines 224-245):**
  - Add `allow_inf_nan=False` across numeric fields (`quantity`, `unit_rate`, `total_price`, `wastage_pct`, `wastage_qty`, `gst_pct`, `gst_amount`, `subtotal`, `contingency_pct`, `contingency_amount`, `tax_pct`, `tax_amount`, `grand_total`).
  - Reject duplicate `item_no` in `BOQEstimate.items`.
  - Keep `round_numeric_fields` NOT auto-recomputing `total_price` (Constitution Article II.4).
- **`HumanDecision` (lines 354-362):**
  - Add `@model_validator(mode="after")`: if `self.action == "override_items"` and `self.override_boq is None`, raise `ValueError("override_boq is required when action='override_items'")`.
- **`BOQWorkflowState` (line 449):**
  - Expand `final_status` literal: `Literal["pending", "approved", "approved_with_override", "rejected", "failed"]` (`C2`).

### 2. `boq_agent.py`
- **Atomic assembly expansion in `compute_boq_from_selections()` (lines 360-440):**
  - Validate `currency`: reject non-matching currencies (`effective_currency.upper() != book["currency"].upper()`) with `ValueError` (`C1`).
  - Before expanding `asm`, verify `asm["category"].lower() == el.category.lower()` (or reject cross-category assembly hints like door + wall assembly with explicit warning/escalation, never falling through into a wrong-category expansion).
  - Stage generated child items in `staged_children: list[BOQLineItem] = []` with sequential preview item numbers. Check every member in `asm["members"]` exists in `rates.db` AND satisfies `child_row["unit"] == (mem.get("unit_override") or child_row["unit"])` (if `unit_override` differs, reject/escalate rather than silently mismatching).
  - **Only if all members succeed**, extend `items` with `staged_children` (setting `any_assembly_expanded = True`). If any member fails, discard `staged_children`, append `el.element_id` to `unresolved_elements`, and attach `catalog_miss_hints[el.element_id]`.
- **`_price_single_rate()` / direct-line category safety (lines 455-470):**
  - Keep strict `candidate["category"] == el.category` check (no silent cross-category override unless `el.category == "other"` and `candidate["category"] == "other"`).

### 3. `validator.py`
- **New signature parameters (backward-compatible defaults):**
  - `enable_wastage: bool | None = None` (when `None`, falls back to `boq.wastage_enabled`; note `master_graph._run_validator_node` MUST pass `bool(state.get("enable_wastage", False))` so a BOQ cannot silently flip wastage off when requested on, or on when book says off).
- **Deterministic checks in `validate_deterministic()` (lines 75-295):**
  1. **Fabricated & duplicate element checks:**
     - Maintain `seen_direct_ids: set[str]`, `seen_assembly_parent_ids: set[str]`, and `billed_children_by_parent: dict[str, list[BOQLineItem]]`.
     - If `item.parent_element_id is None`: reject `item.element_id not in inventory_by_id` (`ELEMENT_FABRICATED`), reject `item.element_id in seen_direct_ids` or `item.element_id in seen_assembly_parent_ids` (`DUPLICATE_ELEMENT_BILLING`).
     - If `item.parent_element_id is not None`: reject `item.parent_element_id not in inventory_by_id` (`ELEMENT_FABRICATED`), reject `item.parent_element_id in seen_direct_ids` (`DUPLICATE_ELEMENT_BILLING`), reject duplicate `(parent_element_id, rate_code)` (`DUPLICATE_ELEMENT_BILLING`).
  2. **Category + unit + quantity alignment:**
     - Direct items: enforce `db_row["category"].lower() == item.category.lower()` (unless `allow_rate_override=True` for human-approved misc overrides — exact rule documented in contracts) and `item.category == src_el.category` (`CATEGORY_MISMATCH`); enforce `abs(item.quantity - src_el.quantity) <= QTY_TOLERANCE` (`INVENTORY_QTY_MISMATCH`, tolerance `1e-3`).
     - Expanded assembly children: check `item.category == db_row["category"]` (`CATEGORY_MISMATCH`); defer per-child quantity multiplier validation to assembly block below.
  3. **Wastage & GST truth (scoped to `book = get_rate_book(rb_id)`):**
     - `effective_wastage_on = bool((enable_wastage if enable_wastage is not None else boq.wastage_enabled) or (book["wastage_enabled"] if book else False))`.
     - Expected `wastage_pct = float(db_row["wastage_pct"]) if effective_wastage_on else 0.0` (emit `WASTAGE_MISMATCH` if `abs(item.wastage_pct - expected) > 1e-4` or `abs(item.wastage_qty - _q4(qty * expected / 100)) > 1e-3`).
     - When `book is not None`: validate `boq.gst_mode == book["gst_mode"]` (`GST_MODE_MISMATCH`), validate `item.gst_pct` against `db_row["gst_pct"]` (when `category_slab`) or `book["default_gst_pct"]` (when `flat`) (`GST_PCT_MISMATCH`), and validate `boq.tax_pct == book["default_gst_pct"]` in `flat` mode (`MATH_TAX_MISMATCH`).
     - Validate `boq.currency.upper() == book["currency"].upper()` (`CURRENCY_MISMATCH`) *(pending C1)*.
  4. **Assembly completeness & multiplier check:**
     - Group all child lines by `parent_element_id`. For each parent, fetch `asm = get_assembly(asm_code, rate_book_id=rb_id)`:
       - Check `asm["category"].lower() == src_el.category.lower()` (`ASSEMBLY_CATEGORY_MISMATCH`).
       - Check exact set of `child_rate_code`s matches `{m["child_rate_code"] for m in asm["members"]}` (`ASSEMBLY_INCOMPLETE` for missing or unexpected children).
       - For each member, compute expected `base_qty = src_el.net_area_m2` if `child_code_u.startswith(("PLS-", "PNT-"))` and `src_el.net_area_m2 is not None` else `src_el.quantity`; check `abs(child.quantity - _q4(base_qty * m["qty_multiplier"])) <= 1e-3` (`ASSEMBLY_MULTIPLIER_MISMATCH`).
- **Fail-closed `run_llm_semantic_audit()` (lines 363-373):**
  - On `except Exception as exc`: set `overall_ok = False`, append `ValidationIssue(severity="error", code="AUDIT_LLM_ERROR", ...)`, record summary `"B{idx}: error"`.

### 4. `master_graph.py` & `state_store.py`
- **`master_graph.py`:**
  - `run_boq_workflow()` (lines 506-530): reject unsupported non-INR `currency` (not matching `book["currency"]`) with `ValueError` *(pending C1)*.
  - `_run_validator_node()` (lines 130-150): pass `enable_wastage=bool(state.get("enable_wastage", False))` into `validate_boq()`.
  - `_run_human_approval_node()` (lines 184-245): double-guard `action == "override_items"` with `override_boq is None` (record `ValueError` / refuse loop; note Pydantic already prevents it via `HumanDecision`).
  - `_run_finalize_node()` (lines 246-408):
    - Determine `vrep = state.get("validation_report")`; `validation_ok = isinstance(vrep, dict) and vrep.get("passed") is True`.
    - Set `final_status = "approved" if validation_ok else "approved_with_override"` *(pending C2)* and write that same value into JSON deliverable, execution log, and return dict.
    - Keep `can_cache` requiring `validation_ok is True` AND `final_status == "approved"` AND `not unresolved` AND `bool(boq.items)` AND `not force_math_fault_once` AND `not requires_human_approval`.
    - Pass expanded cache key fields to `compute_cache_key()`.
  - `_route_after_human()` (lines 428-440): guard `override_items` without `override_boq` to route to `END` with error/log rather than cycling back to `validator_node`.
- **`state_store.py`:**
  - Add `ENGINE_CODE_VERSION = "007.1"` *(pending C6)* alongside `OVERLAY_VERSION = "2"`.
  - Expand `compute_cache_key()` (lines 170-198) with additive optional keyword arguments (`currency="INR"`, `project_name=""`, `run_vision=True`, `skip_llm_audit=False`, `model_name=""`, `code_version=ENGINE_CODE_VERSION`) so every output-affecting input participates in the SHA-256 digest. *(Zero destructive changes to `run_cache` SQLite table — `cache_key` is already the opaque SHA-256 TEXT PK!)*

### 5. `export_xlsx.py`
- Add helper `_safe_excel_text(value: Any) -> Any`:
  - If `isinstance(value, str)` and value starts with `"="`, `"+"`, `"-"`, `"@"` (or `value.lstrip(" \t\r").startswith(("=", "+", "@"))` for whitespace-prefixed formulas): return `f"'{value}"`.
  - Leave `int`, `float`, `bool`, `None` untouched.
- Apply `_safe_excel_text()` to **every** untrusted string cell:
  - `Executive Summary`: `boq.project_name`, `thread_id`, `boq.rate_book_id`, `boq.gst_mode`, `file_sha256`.
  - `Detailed BOQ`: `it.element_id`, `it.rate_code`, `it.description`, `it.category`, `it.unit`, `it.source_note`.
  - `Assumptions & Deductions`: `boq.assumptions`, `inventory.units_detected`, `inventory.scale_source`, `inventory.deduction_policy`, `el.element_id`, `el.dimensions_note`, `inventory.warnings`.
  - `Audit Trail`: `validation_report["audit_summary"]`, `iss["code"]`, `iss["severity"]`, `iss["message"]`, `todo["status"]`, `todo["content"]`, `human_decision["action"]`, `reviewer`, `notes`, `execution_log`.
- **Never** wrap formula strings generated inside `export_xlsx.py` (`=ROUND(...)`, `=SUM(...)`, `=SUMIF(...)`, `=IF(...)`, `='Detailed BOQ'!K...`, `='Executive Summary'!$B$...`).

### 6. `gpu_guard.py` & `server.py`
- **`gpu_guard.py`:**
  - Read `self.job_timeout_sec = float(os.getenv("JOB_TIMEOUT_SECONDS", "600"))` inside `_worker_loop` / helper with safe `try/except ValueError` fallback to `600.0` (note: wrap all per-job setup — `time.time()`, `timeout` parsing, `_persist_job()`, `semaphore` acquire — inside `try/except` in `_worker_loop()` lines 302-329).
  - Execute `await asyncio.wait_for(item.coro_factory(), timeout=timeout_sec)`; catch `asyncio.TimeoutError` cleanly (`rec.status = "failed"`, `rec.error = f"JobTimeoutError: exceeded {timeout_sec:.0f}s"`).
  - In `stop()` (lines 176-184): after worker stops (or is cancelled), drain any remaining items from `self._queue` and set `RuntimeError("GPUGuard stopped before job started")` (or `cancel()`) on every unfinished `item.future` so no awaiting caller hangs.
- **`server.py`:**
  - Add `MAX_UPLOAD_BYTES = int(os.getenv("MAX_UPLOAD_BYTES", str(50 * 1024 * 1024)))` (`50 MiB`).
  - Replace blocking `shutil.copyfileobj(file.file, out)` in `generate_boq_upload()` (lines 331-334) with async chunked reads (`1 MiB` chunks via `await file.read(CHUNK_SIZE)`) writing via `asyncio.to_thread` (or writing to buffer/fh off-loop), enforcing cumulative byte count `<= MAX_UPLOAD_BYTES`; on overflow, unlink partial `saved_path` and raise `HTTPException(status_code=413, ...)`. Also unlink `saved_path` on `.dwg` conversion or write failure.
  - Validate non-INR `currency` in `generate_boq()` (lines 215-232) → `HTTP 400` *(pending C1)* and pass `currency`, `project_name`, `run_vision`, `skip_llm_audit`, `model_name=os.getenv("OLLAMA_MODEL", "qwen2.5:3b")` into `compute_cache_key()`.
  - Add optional env-gated `BOQ_API_KEY` check (`_require_api_key` dependency on mutating/artifact/state endpoints, skipped when `BOQ_API_KEY` is unset; `/health` and static `/ui` remain open) + README/doc note warning operators to set `BOQ_API_KEY` if binding beyond `127.0.0.1` *(pending C3)*.

### 7. `evals.py`, `requirements.txt`, `.github/workflows/ci-cpu.yml`
- **`evals.py`:**
  - `_sample_vram_pair_mb()` (lines 103-112): change `if procs or total_bytes > 0:` → `if total_bytes > 0:` so WDDM `procs` reporting `usedGpuMemory == 0` yields `compute_mb = None` and cleanly falls back to `device_peak_mb`. Record `vram_source: Literal["compute", "device_fallback", "unavailable"]` on `EvalSummaryReport`.
  - `_run_live_case()` (line 554): change `thread_id` to `f"eval-{inputs['case_name'].replace('.', '-')}-{uuid.uuid4().hex[:8]}"` so `checkpoints.db` never leaks across runs.
  - `evaluate_case_scores()` (lines 313-329): stop returning synthetic `1.0` for `line_item_precision/recall/f1`, `rate_mapping_accuracy`, and `total_mape_score` on `expects_hitl_interrupt=True` cases (omit those keys or record `hitl_escalation_accuracy` + `first_pass_validator_ok` + `schema_validity` only so aggregates never blend synthetic `1.0`s!).
  - `build_summary_report()` (lines 566-637):
    - Separate `hitl_summary` (cases with `expects_hitl_interrupt=True`) and `alias_assisted_summary` (cases with non-empty `suggested_aliases`, e.g. `adv_06_nonstandard_layers.dxf`).
    - Exclude both `expects_hitl_interrupt` and alias-assisted cases from `vec_non_hitl` headline vector F1 / rate-mapping / first-pass gates.
    - Track `overall_steady_vram_mb` (max `vram_steady_mb` or `compute_steady_mb` when non-zero).
  - `compute_go_no_go_checks()` (lines 362-395):
    - Empty `vec_non_hitl`, empty `fp_pool`, or empty `hitl_cases` (when `subset == "all"`) evaluate to `False` (no vacuous `1.0` pass; note for `subset == "baseline"` with zero HITL cases, document exact behavior so unit tests and baseline runs stay coherent — recommend checking `if expect_hitl_present` or separating per-subset expectations!).
    - In live modes (`mode in ("live_llm", "offline_live_llm")`), `overall_vram_peak_mb is None` evaluates to `False` (`vram_within_budget=False`).
    - Add `steady_vram_within_budget` and `agent_fallback_rate_ok` (`fallback_rate == 0.0` on non-HITL vector cases or configurable ceiling) *(pending C5)*.
- **`requirements.txt` & `.github/workflows/ci-cpu.yml`:**
  - Update `requirements-cpu.txt` using `opencv-python-headless==5.1.0.95` (preventing missing `libGL.so.1` on `ubuntu-latest` CI) alongside the other exact locked CPU pins from `requirements.lock.txt`. Do **not** modify or reinstall packages in the local Windows `.venv`.
  - Update `requirements.txt` to `-r requirements-cpu.txt` + CUDA/vision/OCR packages (`ultralytics==8.4.260`, `paddlepaddle==3.3.1`, `paddleocr==3.1.1`).
  - Update `.github/workflows/ci-cpu.yml` to run `pip install -r requirements-cpu.txt` (eliminating the duplicated inline pip command).

---

## Breaking-Change Risk Matrix Against Existing Tests

| Existing Test / Caller | Risk | Why It Triggers | Mitigation |
| :--- | :---: | :--- | :--- |
| `tests/test_validator_and_routing.py::test_graph_hitl_interrupt_and_resume` (line 244) | **HIGH** | Asserts `resumed["final_status"] == "approved"` after `action="approve"` bypassing `SCALE_UNKNOWN_REVIEW` | Update assertion to `"approved_with_override"` *(once C2 confirmed)* and verify `run_cache` stays empty |
| `tests/test_evals_metrics.py::test_go_no_go_flags_vram_breach` (lines 125-166) | **HIGH** | Passes `eval_case` without `steady_vram_mb` / `mode` and checks exact dict keys; `adv_11` expects `hitl_escalation_recall_eq_1_00` while new empty-pool/steady-VRAM/fallback gates add keys | Pass explicit `mode`/`steady_vram_mb` or keep optional backward-compatible defaults on helper signature; update assertions cleanly for new gate keys |
| `tests/test_evals_metrics.py::test_peak_vram_sampler_and_cpu_only_fallback` (lines 72-123) | **MED** | Tests `dual = (4088, 2002)` without a `0` case | Keep passing as-is; add WDDM `(2243, 0)` → `compute_peak_mb is None` test in `test_integrity_invariants.py` |
| `tests/test_state_store.py` & callers of `compute_cache_key()` | **MED** | Additional keyword args on `compute_cache_key()` | All new kwargs carry backward-compatible defaults (`currency="INR"`, `project_name=""`, `run_vision=True`, `skip_llm_audit=False`, `model_name=""`, `code_version=ENGINE_CODE_VERSION`), so existing positional/keyword callers stay valid while production callers (`server.py`, `master_graph.py`) pass every field explicitly |
| `tests/test_deterministic_costing.py` (duplicate `element_id` dedup test) | **MED** | If a unit test constructs `RawCADInventory(elements=[el_dup_1, el_dup_2])` directly to test `_dedupe_elements()`, adding a strict Pydantic uniqueness validator on `RawCADInventory` would break that test! | **Verify exact test before coding T003!** Options: (a) keep `_dedupe_elements()` testing helper in `boq_agent.py` via `model_construct`, OR (b) enforce uniqueness in `validator.py` (plus `RawCADInventory` strictness if no test relies on duplicate construction). |
| `tests/test_cad_fidelity.py` / `tests/test_deliverables_and_overlay.py` | **LOW** | `ExtractedElement` `net_area_m2 > gross_area_m2` check & Excel `_safe_excel_text()` | Only affects malformed values; legitimate descriptions/formulas pass unchanged |
| `tests/test_workbench_ui.py` / `static/app.js` | **LOW** | `final_status == "approved_with_override"` badge rendering in UI | Ensure UI treats `"approved_with_override"` gracefully (displays amber/override badge text if present, falls back to job `status`) |
| `requirements.lock.txt` / local `ultralytics` | **LOW** | `opencv-python-headless==5.1.0.95` in `requirements-cpu.txt` (`C4`) | Do **not** modify or reinstall packages inside local Windows `.venv`; CI uses `requirements-cpu.txt` |
| `evals.py --subset baseline` (`0` HITL cases) | **MED** | Naive `hitl_recall = 0.0` on `subset="baseline"` would fail baseline runs that intentionally contain zero HITL cases | Require `hitl_cases` non-empty when `subset in ("adversarial", "all")` (or when reference manifest filtered for `subset` contains HITL cases) |

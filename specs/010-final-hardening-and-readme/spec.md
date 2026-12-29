# Feature Specification: Final Pre-Release Hardening & Honest README Refresh

**Feature ID:** `010-final-hardening-and-readme`  
**Milestone:** `M10`  
**Priority:** `P0`  
**Status:** Complete (`C1`–`C4` locked Option A, `T001`–`T018` verified `2026-12-29`)  
**Baseline Commit:** `7f47c7f`  
**Target Modules:** `samples/ground_truth.json`, `sample_generator.py`, `evals.py`, `validator.py`, `master_graph.py`, `state_store.py`, `schemas.py`, `intake_chain.py`, `export_xlsx.py`, `boq_agent.py`, `rates_db.py`, `gpu_guard.py`, `server.py`, `static/app.js`, `static/hitl_drawer.js`, `static/svg_viewer.js`, `README.md`, `tests/test_final_hardening.py` *(plus targeted updates to impacted tests in `tests/test_real_world_hardening.py`, `tests/test_workbench_ui.py`, and if `C2` Option A is approved, 3 hand-built test helpers in `tests/test_validator_and_routing.py`, `tests/test_state_store.py`, `tests/test_real_world_hardening.py`)*

---

## Overview & Grounding

Feature `010-final-hardening-and-readme` is the final pre-release hardening pass closing the remaining cross-platform CI, correctness, intake-precision, security, concurrency, fallback-honesty, and documentation gaps surfaced across the M1–M9 audits:

1. **Cross-Platform CI Path Fix (Immediate Linux CI Blocker):** Hardcoded Windows backslashes in `samples/ground_truth.json` and `sample_generator.py`, plus unnormalized paths in `evals.py`.
2. **Override & Cache Laundering Closure (`H1`, `H2`, `H5`, `#5`, `#9`, `#10`):** Globally scoped override relaxation, assembly child ID collision/coverage spoofing, mislabeled `approved` override runs entering `run_cache`, leaked override flags across retry loops, unconditional pre-revalidation clearing of `unresolved_elements`, stale cache keys missing `ENGINE_CODE_VERSION` bump and `partition_max_items`, and missing per-line GST / `category_slab` `tax_pct` checks.
3. **Intake Undercount, Scale & Opening Guards (`H3`, `H4`, `H7`, `H8`, `#3`, `#7`):** Empty PDFs bypassing `NO_ELEMENTS_REVIEW`, false double-line wall merges on distinct `0.30 m` walls and `>=3`-line parallel clusters, missing legacy `POLYLINE` support and silent `CIRCLE`/`ELLIPSE` drops on wall layers, `_dim_to_meters()` cliff (`"20"` → `20.0 m` vs `"21"` → `0.021 m`), area-label unit false positives (`"AREA 45 M2"`), LLM mutation of deterministic `units_detected`/`scale_verified`, silent `[:4000]` re-truncation of `pdf_text_char_budget=8000`, and single/radial/angular `DIMENSION` scale overrides.
4. **Security, Export, Worker Timeout & Fallback Honesty (`H6`, `H9`, `#12`, `#13`, `#14`, `#15`):** CSV formula injection, Workbench UI support for optional `BOQ_API_KEY` (`HTTP 401`), unsafe env `int()`/`float()` parsing and `future` resolution ordering, `asyncio.wait_for` timeout zombie-thread semaphore/`resume_claim` hazard on 4 GB VRAM, UTF-8 BOM DXF and `>255`-byte upload filename handling + DWG failure cleanup, honest `bridge_substitutions` / `agent_fallback_used` tracking, and `AMBIGUOUS_RATE_MATCH` propagation into BOQ/validation warnings.
5. **Honest `README.md` Refresh:** Replace stale pre-007 metrics (`55 passed`, `F1 0.962`, `first-pass 1.00`, `num_batch=256`, `5 synthetic blueprints`) with verified post-010 counts, clearly framed synthetic regression-harness results, the 8-file real-world audit delta from `real_world_audit/AUDIT_REPORT_008.md` (+ M9 `07_bit_mesra` timeout fix), explicit DXF/DWG vs PDF scope boundaries, and single-tenant localhost / `BOQ_API_KEY` deployment guidance.

All changes honor `.specify/memory/constitution.md` (`v1.0.1`, Articles I–VI, **zero new pip dependencies**, **`<= 2200 MiB` steady / `<= 2300 MiB` peak VRAM** on `qwen2.5:3b`, and zero eager `torch` import on vector/CI paths).

---

## User Scenarios & Testing

### User Story 1 — Cross-Platform CI Path Fix (Priority: P0)
As a maintainer running zero-GPU CI on both `ubuntu-latest` and Windows, I want POSIX forward slashes across benchmark manifests and evaluation loaders so `evals.py --offline --deterministic --subset all` passes identically on both OSes.

**Acceptance Scenarios:**
1. **Given** `samples/ground_truth.json` and `sample_generator.py`, **When** all `file_path` entries are inspected or regenerated via `generate_all_samples()`, **Then** every `file_path` uses POSIX forward slashes (`/`, zero `\\`).
2. **Given** a manifest entry containing Windows backslashes (`samples\\case_01_studio.dxf`), **When** `evals.py` loads or executes it, **Then** path separators are normalized via `replace("\\", "/")` before opening `Path(...)` so Linux and Windows resolve the exact same file.

### User Story 2 — Override & Cache Laundering Closure (Priority: P0 — `H1`, `H2`, `H5`, `#5`, `#9`, `#10`)
As a Quantity Surveyor auditing BOQ integrity and cache isolation, I want HITL override relaxation tightly scoped to overridden lines, assembly child IDs prevented from spoofing real inventory coverage, override-validated runs explicitly labeled and excluded from cache, and per-line GST math strictly verified.

**Acceptance Scenarios:**
1. **Given** `allow_rate_override=True` with `overridden_element_ids=["OTH-001"]`, **When** sibling non-overridden line `W-001` has `RATE_DRIFT`, `CATEGORY_MISMATCH`, or a provisional `PROV-MISC-*` code, **Then** `validator.py` rejects `W-001` strictly instead of masking it globally (`H1`).
2. **Given** an assembly child line with `parent_element_id="W-001"` whose `element_id` collides with real room `"RM-001"` (or does not start with `"W-001:"`), **When** `validator.py` runs, **Then** it emits `ASSEMBLY_CHILD_ID_INVALID` and does NOT mark real `"RM-001"` as covered (so `"RM-001"` also emits `ELEMENT_MISSING`) (`H2`).
3. **Given** a BOQ that passes only under HITL `override_items` relaxation (or failed-validation `approve`), **When** `master_graph.py` finalizes it, **Then** `final_status="approved_with_override"` (never `"approved"`), `can_cache=False`, override relaxation does not leak into subsequent agent retry loops, and `unresolved_elements` clears only element IDs actually present in `decision.override_boq.items` (`H5`, `#5`, `#9`).
4. **Given** an upgraded engine or different `partition_max_items` value, **When** `state_store.compute_cache_key()` runs, **Then** `ENGINE_CODE_VERSION == "010.0"` and `partition_max_items` are hashed into the key so stale cache entries cannot survive upgrades (`#10`).
5. **Given** a BOQ line with tampered `gst_amount` (`> 0.02` deviation) or a `category_slab` BOQ with mismatched effective `boq.tax_pct`, **When** `validator.py` runs, **Then** it emits `MATH_LINE_GST_MISMATCH` or `GST_PCT_MISMATCH` respectively (basis governed by `C2`).

### User Story 3 — Intake Undercount, Scale & Opening Guards (Priority: P0 — `H3`, `H4`, `H7`, `H8`, `#3`, `#7`)
As a Quantity Surveyor ingesting messy real-world DXF/DWG and PDF blueprints, I want empty PDFs rejected cleanly, parallel wall clusters protected from false collapse, legacy `POLYLINE` walls extracted and unsupported curve entities reported, opening dimensions bounded monotonically, and drawing scale/PDF units strictly verified.

**Acceptance Scenarios:**
1. **Given** a blank or unreadable PDF with `elements=[]`, `units_detected != "unknown"`, and an empty BOQ, **When** `validator.py` runs, **Then** it fails with `NO_ELEMENTS_REVIEW` identically to empty DXFs (`H8`).
2. **Given** 3 parallel wall lines at `0.0 / 0.2 / 0.4 m` (`15 m` total) or 2 distinct walls `0.30 m` apart (`10 m` total), **When** `_collapse_double_line_walls()` runs, **Then** neither collapses falsely (full `15.0 m` / `10.0 m` preserved) and ambiguous `>=3`-line clusters emit `WALL_COLLAPSE_REVIEW`, while `02_architectural_example-imperial.dwg` (`0.1524 m` pairs) continues collapsing cleanly (`H3`, threshold governed by `C3`).
3. **Given** a DXF with a legacy `POLYLINE` on a wall layer alongside `CIRCLE` or `ELLIPSE` entities on wall layers, **When** `_parse_dxf_cpu()` runs, **Then** the legacy `POLYLINE` wall is extracted accurately and the dropped `CIRCLE`/`ELLIPSE` entities emit `UNSUPPORTED_WALL_ENTITIES_DROPPED` with counts and layer names (`H4`).
4. **Given** opening attributes `"20"`, `"21"`, `"90"`, or `"50m"` (and drawing scale passed instead of hardcoded `1.0`), **When** `_dim_to_meters()` and opening extraction run, **Then** there is no `20.0 m` vs `0.021 m` cliff, unlabeled `"90"` parses as `0.90 m`, and any out-of-bounds opening dimension outside `[0.3, 6.0] m` emits `OPENING_DIM_OUT_OF_BOUNDS` and falls back safely to default opening dimensions (`H7`).
5. **Given** PDF text `"AREA 45 M2"` or `"45 m²"`, **When** `_detect_pdf_units_strict()` runs, **Then** it returns `"unknown"` (never stamps `scale_verified=True`). `_normalize_inventory()` locks deterministic `units_detected` and `scale_verified` against LLM mutation and passes the full `pdf_text_char_budget` (`8000` chars) without re-truncating at `4000` (`#3`).
6. **Given** a single linear `DIMENSION` (on `$INSUNITS=0` or disagreeing with `$INSUNITS=6`), radial/diameter/angular dims (`R3000`, `Ø1200`, `45°`, `%%c`, `%%d`), or unlabeled `3000` on a metre drawing, **When** `_verify_dxf_scale()` runs, **Then** it ignores non-linear dimensions, requires `>= 2` agreeing linear dimensions to override/verify scale, treats a single disagreeing/unknown-header dimension as provisional (`SCALE_PROVISIONAL_SINGLE_DIM` → `SCALE_UNKNOWN_REVIEW`), and never silently rescales unlabeled `3000` by `1000×` (`#7`).

### User Story 4 — Security, Export, Worker Timeout & Fallback Honesty (Priority: P0 — `H6`, `H9`, `#12`, `#13`, `#14`, `#15`)
As an operator running the server locally with optional `BOQ_API_KEY`, I want safe CSV/XLSX exports, seamless UI auth prompting, crash-proof env parsing, race-free timeout handling on 4 GB VRAM, resilient uploads, and transparent reporting of FTS5 substitutions and ambiguous rate matches.

**Acceptance Scenarios:**
1. **Given** untrusted strings starting with `=`, `+`, `-`, `@` (including after leading whitespace/tabs/CR/LF), **When** CSV and XLSX deliverables are exported, **Then** both reuse `_safe_excel_text()` to prefix them with `'` while leaving numeric cells untouched (`H9`).
2. **Given** `BOQ_API_KEY` is configured and an API call returns `HTTP 401`, **When** the Workbench UI (`static/app.js`) receives `401`, **Then** it prompts once for the key, stores it in `sessionStorage`, retries with `X-API-Key`, and Blob-downloads artifacts when active; when `BOQ_API_KEY` is unset it is a complete no-op (`H9`).
3. **Given** malformed env vars such as `MAX_VRAM_MB_WARN="abc"` or a flush/cleanup error, **When** `gpu_guard.py` runs, **Then** safe env helpers fall back to defaults without crashing and `item.future.set_result()` resolves before cleanup/VRAM flush (`#15`).
4. **Given** a blocking worker job exceeds `JOB_TIMEOUT_SECONDS`, **When** `asyncio.wait_for()` fires, **Then** the caller receives `JobTimeoutError` promptly while `gpu_guard.semaphore` and `resume_claim` remain held inside the worker thread's `finally:` block until the thread actually exits, preventing VRAM overlap and double-resume (`H6`).
5. **Given** a UTF-8 BOM ASCII DXF, a `>255`-byte upload filename, or a failing `.dwg` conversion, **When** `POST /generate-boq/upload` runs, **Then** BOM DXFs are accepted, filenames are sanitized/truncated to `< 120` chars with a 64-bit (`16`-hex) random prefix (never `HTTP 500`), and temp `.dwg` + `conv_*` dirs are cleaned up on conversion error (`#13`).
6. **Given** an invalid LLM `rate_code` rescued by deterministic FTS5 top-1 or an ambiguous tie from `find_best_rate()`, **When** estimation and validation run, **Then** `bridge_substitutions` is recorded and `agent_fallback_used=True` (per `C4`), and `AMBIGUOUS_RATE_MATCH` warnings propagate into `boq.assumptions` and `ValidationReport.issues` (`severity="warning"`) (`#12`, `#14`).

### User Story 5 — Honest `README.md` Refresh (Priority: P1)
As a developer or evaluator reading the repository for the first time, I want `README.md` to reflect verified post-010 test counts, honestly frame synthetic regression benchmarks vs real-world audit outcomes, document DXF/DWG vs PDF scope boundaries, and state localhost/`BOQ_API_KEY` security expectations plainly.

**Acceptance Scenarios:**
1. **Given** `README.md` currently displays stale pre-007 figures (`55 passed`, `F1 0.962`, `first-pass 1.00`, `num_batch=256`, `5 synthetic blueprints`), **When** refreshed post-implementation, **Then** it shows exact verified post-010 zero-GPU test counts, clearly labels regression-harness metrics as **not** independent field accuracy proof, summarizes the 8-file real-world audit delta from `real_world_audit/AUDIT_REPORT_008.md` (+ M9 `07_bit_mesra` timeout fix), defines DXF/DWG vs PDF (OCR + LLM + HITL) scope boundaries, and documents single-tenant localhost / `BOQ_API_KEY` guidance.

---

## Functional Requirements

- **FR-001 (Cross-Platform POSIX Paths):** Emit `fp.as_posix()` in `sample_generator.py`, replace `\\` with `/` in all 20 entries of `samples/ground_truth.json`, and normalize `str(...).replace("\\", "/")` in `evals._load_examples()`, `_run_deterministic_case()`, and `_run_live_case()`.
- **FR-002 (Scoped Override Relaxation — `H1`):** Compute per-line `is_item_overridden` against `override_set` in `validator.py` and restrict `include_provisional`, `RATE_DRIFT`, DB `CATEGORY_MISMATCH`, and `allow_unit_override` strictly to overridden elements.
- **FR-003 (Assembly Child Coverage Integrity — `H2`):** In `validator.py`, never add assembly child `item.element_id` to `covered_element_ids`; emit `ASSEMBLY_CHILD_ID_INVALID` if a child `element_id` collides with any real `RawCADInventory` `element_id` or does not start with `f"{parent_id}:"`.
- **FR-004 (Strict Override Labeling & Retry/Unresolved Hygiene — `H5`, `#5`, `#9`):** Add optional `BOQWorkflowState` keys `override_validation_pending`, `validated_with_override`, and `bridge_substitutions` in `schemas.py`. Consume `override_validation_pending` single-pass in `_run_validator_node()`; reset override keys inside `_run_boq_estimator_node()` and on `reestimate`; include `unit_rate` (`> 1e-2`) and `category` diffs in `overridden_ids`; remove only actually resolved IDs from `unresolved_elements`; set `final_status="approved_with_override"` and `can_cache=False` per `C1`.
- **FR-005 (Cache Version & Partition Isolation — `#10`):** Bump `ENGINE_CODE_VERSION = "010.0"` and add `partition_max_items: int = 12` to `state_store.compute_cache_key()`, passing `req.partition_max_items` from `server.generate_boq()` and `master_graph._run_finalize_node()`.
- **FR-006 (Per-Line GST Math & `category_slab` `tax_pct` Check):** Validate each line's `gst_amount` against `line_taxable_d * gst_pct / 100` (`<= 0.02` tol, `MATH_LINE_GST_MISMATCH`, basis per `C2`) and validate `boq.tax_pct` against effective slab rate (`<= 0.05` tol, `GST_PCT_MISMATCH`) in `category_slab` mode.
- **FR-007 (Empty PDF Guard — `H8`):** Apply `NO_ELEMENTS_REVIEW` to empty PDFs (`pdf_vector`, `pdf_raster`) as well as empty DXFs whenever `not inventory.elements and inventory.units_detected != "unknown"` (and emit `NO_ARCHITECTURAL_ELEMENTS` from `_normalize_inventory()` when a PDF finishes with `elements=[]` and `units_detected != "unknown"`).
- **FR-008 (Double-Line Wall Collapse Guard — `H3`):** Lower default `max_sep_m` to `0.25 m`, tighten `abs(d_q1 - d_q2) <= 0.05`, pre-detect and skip ambiguous `>=3`-track overlapping parallel clusters (emitting `WALL_COLLAPSE_REVIEW`), select nearest valid neighbor, prevent chaining on merged centerlines (`merged=True`) while keeping unmerged original overhangs eligible for disjoint collinear opposite faces, and enforce `saved_fraction` warning guard per `C3`.
- **FR-009 (Legacy `POLYLINE` & Dropped-Entity Warnings — `H4`):** Factor `_process_polyline_geometry()` shared by `LWPOLYLINE` and legacy `POLYLINE`; count `CIRCLE`/`ELLIPSE` entities on wall layers and emit `UNSUPPORTED_WALL_ENTITIES_DROPPED`.
- **FR-010 (Opening-Dimension Bounds & Cliff Fix — `H7`):** Pass drawing `scale` (not hardcoded `1.0`) to `_dim_to_meters()` on door/window ATTRIBs; replace `val > 20` cliff with monotonic unit-aware logic; enforce `[0.3, 6.0] m` architectural opening bounds emitting `OPENING_DIM_OUT_OF_BOUNDS` with safe default fallback.
- **FR-011 (Strict PDF Unit Detection, Lock & Full Char Budget — `#3`):** Remove `m2`/`m²`/`sq. m` matching from `_detect_pdf_units_strict()`; pass full `pdf_text_char_budget` (`8000`) through `_normalize_inventory()` without `[:4000]` re-truncation; unconditionally lock `units_detected`, `scale_factor_to_m`, `scale_verified`, and `scale_source` to deterministic payload values.
- **FR-012 (Linear `DIMENSION` Consensus Scale Verification — `#7`):** Filter `DIMENSION` entities to linear/aligned (`dimtype & 7 in {0, 1}`); reject radial/diameter/angular text (`R<digit>`, `Ø`/`∅`/`Φ`, `DIA`, `°`, `DEG`, `%%c`, `%%d`) before stripping formatting codes; remove silent `val >= 500 -> *0.001` rescale on metre drawings; require `>= 2` agreeing linear dimensions to verify unknown units or override `$INSUNITS` (single unknown/disagreeing dim → `SCALE_PROVISIONAL_SINGLE_DIM` / `SCALE_UNKNOWN_REVIEW`).
- **FR-013 (Shared CSV/XLSX Formula Sanitization — `H9`):** Update `export_xlsx._safe_excel_text()` to neutralize `=`, `+`, `-`, `@` including after leading `" \t\r\n"`, and apply it to every string cell in `master_graph.py` CSV export.
- **FR-014 (Workbench UI `BOQ_API_KEY` Support — `H9`):** Add `apiFetch()` in `static/app.js` reading/writing `sessionStorage["boq_api_key"]`, handling `HTTP 401` with single-flight prompt + one retry + clear on repeat `401`, sending `X-API-Key`, and Blob-downloading artifacts when key is set. Thread `fetcher` into `HitlDrawer`, `AliasModal`, and `SvgOverlayViewer` (defaulting to `fetch`). Complete no-op when `BOQ_API_KEY` unset; zero `innerHTML` or external URLs.
- **FR-015 (Safe Env Parsing, Future Order & Timeout Semaphore Safety — `#15`, `H6`):** Add `safe_env_int()` / `safe_env_float()` in `gpu_guard.py` and replace unsafe `int(os.getenv(...))` / `float(os.getenv(...))` calls across `gpu_guard.py`, `boq_agent.py`, `intake_chain.py`, `master_graph.py`, and `server.py`. Resolve `item.future.set_result(rec)` before cleanup/VRAM flush inside isolated `try/except` blocks. Add `GPUGuard.run_blocking()` holding `semaphore` and `resume_claim` until the worker thread's `finally:` runs via `loop.call_soon_threadsafe(...)`.
- **FR-016 (Upload BOM, Filename Truncation & DWG Cleanup — `#13`):** Decode ASCII DXF headers with `utf-8-sig` in `_validate_upload_magic()`; sanitize/truncate upload filenames to `< 120` chars with a 64-bit (`uuid.uuid4().hex[:16]`) random prefix; delete uploaded `.dwg` and `conv_*` temp directory on `DWGConversionError` or unexpected error.
- **FR-017 (Honest Bridge Substitutions & Ambiguity Propagation — `#12`, `#14`):** Track deterministic FTS5 bridge substitutions via optional `diagnostics` dict on `compute_boq_from_selections()` / `patch_boq_items()`, flip `agent_fallback_used = True` when non-empty (per `C4`), preserve ambiguity metadata in `rates_db.prefetch_shortlist()`, and propagate `AMBIGUOUS_RATE_MATCH` warnings into `boq.assumptions` and `ValidationReport.issues` (`severity="warning"`).
- **FR-018 (Honest `README.md` Refresh):** Update `README.md` with verified post-010 test counts, clearly framed synthetic regression-harness metrics, 8-file real-world audit delta (`AUDIT_REPORT_008.md` + M9 `07_bit_mesra`), DXF/DWG vs PDF scope boundaries, and single-tenant localhost / `BOQ_API_KEY` deployment guidance.

---

## Edge Cases & Zero-Regression Floor

- **Baseline fixtures:** `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`) MUST remain at `0.00%` error.
- **Real-world non-regression:** `real_world_inputs/02_architectural_example-imperial.dwg` (`0.1524 m` pairs, `14` linear dims) and `model_1to1_metres.dxf` (`25` linear dims) MUST remain cleanly parsed without regressions.
- **Existing test floor:** All zero-GPU tests pass after applying the targeted expectation updates documented in [plan.md](./plan.md).
- **Zero new pip dependencies:** Strictly Python stdlib + existing locked packages.
- **Zero eager `torch` import:** `"torch" not in sys.modules` on all vector, export, overlay, and CPU CI paths.
- **Single-model 4 GB VRAM ceiling:** `qwen2.5:3b`, `num_ctx=4096`, `steady ≤ 2200 MiB`, `peak ≤ 2300 MiB`.

---

## Non-Goals

- Adding multi-tenant auth, OAuth, RBAC, or remote TLS deployment automation beyond optional `BOQ_API_KEY`.
- Adding a second LLM, raising `num_ctx` above `4096`, or modifying/upgrading any pip dependency.
- Implementing deterministic PDF schedule/table pre-extraction for dense vector PDFs.
- Re-running or altering historical `real_world_audit/AUDIT_REPORT.md` or `AUDIT_REPORT_008.md` archives.

---

## Resolved Decisions (`C1`–`C4`, Locked Option A `2026-12-29`)

1. **`C1` — `H5` Override Status Scope (Option A Locked):** Every `action="override_items"` completion (and any failed-validation `approve`) terminates as `final_status="approved_with_override"` with `can_cache=False`, and override relaxation never leaks into subsequent retry loops. *(Updates `tests/test_workbench_ui.py:338` from `"approved"` to `"approved_with_override"`.)*
2. **`C2` — Per-Line `gst_amount` Formula Basis & Legacy Flat-Mode Test Fixtures (Option A Locked):** Validate every line's `gst_amount` unconditionally against `round(total_price * (1 + contingency_pct / 100) * gst_pct / 100, 2)` (`<= 0.02` tol, `MATH_LINE_GST_MISMATCH`) across both `flat` and `category_slab` modes, and populate `gst_amount` in the 3 hand-built test helpers (`tests/test_validator_and_routing.py`, `tests/test_state_store.py`, `tests/test_real_world_hardening.py`).
3. **`C3` — `H3` Double-Line Wall Separation Cap & `WALL_COLLAPSE_REVIEW` Threshold (Option A Locked):** Default `max_sep_m = 0.25 m`, skip ambiguous `>=3`-track parallel clusters with `WALL_COLLAPSE_REVIEW`, block chaining on merged centerlines (`merged=True`) while keeping unmerged original overhangs (`merged=False`) eligible for disjoint collinear opposite faces, and emit `WALL_COLLAPSE_REVIEW` when an ambiguous cluster is skipped or `saved_fraction > 0.50`.
4. **`C4` — `#12` Deterministic Bridge Substitution Flag Wiring (Option A Locked):** Keep 3-tuple return signatures on `compute_boq_from_selections()` / `patch_boq_items()`, add optional `diagnostics` dict recording `bridge_substitutions` and `ambiguity_warnings`, and flip `agent_fallback_used = True` whenever an invalid/omitted LLM selection is rescued by FTS5 top-1 (leaving `--offline --deterministic` at `0.00%` fallback).

# Tasks: Final Pre-Release Hardening & Honest README Refresh

**Feature ID:** `010-final-hardening-and-readme`  
**Milestone:** `M10`  
**Prerequisite:** Owner resolves `[NEEDS CLARIFICATION]` `C1`–`C4` in [spec.md](./spec.md) before starting `T001`.

---

## Phase 1 — Setup & Clarifications
- [x] `T001` Lock `C1`–`C4` decisions (Option A for all) in [spec.md](./spec.md), [plan.md](./plan.md), [data-model.md](./data-model.md), and [contracts/final-hardening.md](./contracts/final-hardening.md).

## Phase 2 — User Story 1: Cross-Platform CI Path Fix (P0)
- [x] `T002` `[P]` Switch `sample_generator.py` manifest writes (`lines 846, 878`) to `fp.as_posix()`, convert all 20 `file_path` entries in `samples/ground_truth.json` from `\\` to `/`, and normalize path separators (`replace("\\", "/")`) inside `evals._load_examples()`, `_run_deterministic_case()`, and `_run_live_case()`.

## Phase 3 — User Story 2: Override & Cache Laundering Closure (P0)
- [x] `T003` Update `validator.py`: restrict `allow_rate_override` (`include_provisional`, `RATE_DRIFT`, DB `CATEGORY_MISMATCH`, `allow_unit_override`) strictly to `override_set` (`H1`); stop assembly child `element_id` from covering real inventory elements and emit `ASSEMBLY_CHILD_ID_INVALID` on collision or missing `f"{parent_id}:"` prefix (`H2`); add per-line `MATH_LINE_GST_MISMATCH` (`<= 0.02` tol per `C2`) and `category_slab` `boq.tax_pct` check.
- [x] `T004` Update `schemas.py`, `master_graph.py`, `state_store.py`, and `server.py`: add additive `BOQWorkflowState` keys (`override_validation_pending`, `validated_with_override`, `bridge_substitutions`), enforce single-pass override consumption and reset on retry/`reestimate`, include `unit_rate`/`category` diffs in `overridden_ids`, selectively clear only resolved IDs from `unresolved_elements`, label override runs `final_status="approved_with_override"` with `can_cache=False` (`H5`, `#5`, `#9`, `C1`), bump `ENGINE_CODE_VERSION = "010.0"`, and add `partition_max_items` to `compute_cache_key()` (`#10`).

## Phase 4 — User Story 3: Intake Undercount, Scale & Opening Guards (P0)
- [x] `T005` Extend `NO_ELEMENTS_REVIEW` in `validator.py` (and `NO_ARCHITECTURAL_ELEMENTS` warning in `intake_chain._normalize_inventory()`) to empty PDFs as well as DXFs (`H8`).
- [x] `T006` Harden `intake_chain._collapse_double_line_walls()` (`H3`, `C3`): default `max_sep_m=0.25`, `abs(d_q1 - d_q2) <= 0.05`, skip ambiguous `>=3`-track clusters with `WALL_COLLAPSE_REVIEW`, nearest-neighbor pairing, non-chaining `merged=True` centerlines (preserving unmerged original overhangs for `02_architectural_example-imperial.dwg`), and `saved_fraction` warning threshold.
- [x] `T007` Factor shared `_process_polyline_geometry()` in `intake_chain._parse_dxf_cpu()` for `LWPOLYLINE` + legacy `POLYLINE`, and count/warn `UNSUPPORTED_WALL_ENTITIES_DROPPED` for `CIRCLE`/`ELLIPSE` on wall layers (`H4`).
- [x] `T008` Fix `intake_chain._dim_to_meters()` cliff (`H7`): pass drawing `scale` (not hardcoded `1.0`) on door/window ATTRIBs, apply monotonic unit-aware heuristics (`"90"` → `0.90`, `"20"`/`"21"` → `None`), and clamp/fallback out-of-bounds `[0.3, 6.0] m` opening dims with `OPENING_DIM_OUT_OF_BOUNDS`.
- [x] `T009` Harden strict PDF/scale trust (`#3`, `#7`) in `intake_chain.py`: remove `m2`/`m²`/`sq. m` matching from `_detect_pdf_units_strict()`, pass full `pdf_text_char_budget` (`8000`) through `_normalize_inventory()` without `[:4000]` truncation, unconditionally lock deterministic `units_detected`/`scale_factor_to_m`/`scale_verified`/`scale_source`, filter `DIMENSION` to linear/aligned (`dimtype & 7 in {0, 1}`), reject radial/diameter/angular strings (`R<digit>`, `Ø`/`∅`/`Φ`, `DIA`, `°`, `DEG`, `%%c`, `%%d`), remove silent `>= 500 -> *0.001` rescale, and require `>= 2` agreeing linear dimensions to override/verify scale (`SCALE_PROVISIONAL_SINGLE_DIM` → `SCALE_UNKNOWN_REVIEW`).

## Phase 5 — User Story 4: Security, Export, Worker Timeout & Fallback Honesty (P0)
- [x] `T010` `[P]` Expand `export_xlsx._safe_excel_text()` to neutralize `=`, `+`, `-`, `@` including after leading `" \t\r\n"`, and apply it to every string cell written to CSV in `master_graph._run_finalize_node()` (`H9`).
- [x] `T011` `[P]` Add `apiFetch()` in `static/app.js` with `sessionStorage["boq_api_key"]`, single-flight `401` prompt + one retry + clear on second `401`, `X-API-Key` header injection, and Blob artifact downloads when key is active; thread optional `fetcher` through `static/hitl_drawer.js` and `static/svg_viewer.js` (`H9`; zero `innerHTML`/external URLs; complete no-op when `BOQ_API_KEY` unset).
- [x] `T012` Add `safe_env_int()` / `safe_env_float()` in `gpu_guard.py` and replace unsafe `int(os.getenv(...))` / `float(os.getenv(...))` parses across `gpu_guard.py`, `boq_agent.py`, `intake_chain.py`, `master_graph.py`, and `server.py`; resolve `item.future.set_result(rec)` before cleanup/VRAM flush inside isolated `try/except`; add `GPUGuard.run_blocking()` keeping `semaphore` and `resume_claim` held until the worker thread's `finally:` exits (`#15`, `H6`).
- [x] `T013` `[P]` Update `server.py` upload handling (`#13`): decode ASCII DXF with `utf-8-sig` (accept BOM), add `_sanitize_upload_filename()` (`< 120` chars with 16-hex 64-bit random prefix), and unlink uploaded `.dwg` + `conv_*` dir on `DWGConversionError` or unexpected failure.
- [x] `T014` Wire optional `diagnostics` dict on `boq_agent.compute_boq_from_selections()` / `patch_boq_items()` (preserving 3-tuple returns) to record `bridge_substitutions` and set `agent_fallback_used=True` per `C4` (`#12`); preserve ambiguity metadata in `rates_db.prefetch_shortlist()` and propagate `AMBIGUOUS_RATE_MATCH` warnings into `boq.assumptions` and `validator.py` (`ValidationIssue(severity="warning")`) (`#14`).

## Phase 6 — Tests, Honest `README.md` & Final Verification Gate
- [x] `T015` Update impacted existing tests per [plan.md](./plan.md): `tests/test_real_world_hardening.py` (`lines 130, 535`), `tests/test_workbench_ui.py` (`line 338`), and (per `C2` Option A) populate `gst_amount` in hand-built `BOQLineItem` helpers in `tests/test_validator_and_routing.py`, `tests/test_state_store.py`, and `tests/test_real_world_hardening.py`.
- [x] `T016` Create `tests/test_final_hardening.py` implementing every deterministic vector specified in [contracts/final-hardening.md](./contracts/final-hardening.md).
- [x] `T017` Refresh `README.md` with verified post-010 test counts, honestly framed synthetic regression-harness metrics (explicitly not field accuracy proof), 8-file real-world audit delta from `real_world_audit/AUDIT_REPORT_008.md` (+ M9 `07_bit_mesra` timeout fix), clear DXF/DWG vs PDF (OCR + LLM + HITL) scope boundaries, and single-tenant localhost / `BOQ_API_KEY` deployment guidance.
- [x] `T018` Execute full verification gate:
  - `python -m pytest -m "not gpu" -v` (138 passed, `"torch" not in sys.modules`).
  - `python -m pip check` (`No broken requirements found.`).
  - `python evals.py --offline --deterministic --subset all` (`exit 0`, `7/7` Go/No-Go `true`, `0.00%` fallback).
  - Read-only non-regression probe on `real_world_inputs/02_architectural_example-imperial.dwg` (`14` `0.1524 m` pairs, `L=90.68m`) and `model_1to1_metres.dxf` (`L=178.07m`, `0` false merges).
  - Live GTX 1650 baseline check (`eval_reports/eval_20261229_131052.json`): `7/7` Go/No-Go `true`, `0.00%` unmasked agent fallback rate on vector cases (`case_01`–`03` `approved`, `f1=1.00`, `rate=1.00`, `fp=1`, `25.05–51.32s`), `case_05` `interrupted` (`hitl_escalation_accuracy=1.00`), `case_04` failed closed cleanly to `interrupted` after `90s` CPU `OCR_SUBPROCESS_TIMEOUT` (`100.04s`, aggregate clean `f1=0.75`), VRAM `1995 MiB` steady / `2243 MiB` peak.
  - Zero untracked DB/sample/output churn.

# Tasks: Real-World CAD/PDF Parser Fixes, OCR Isolation & HITL Unit Overrides

**Feature ID:** `008-real-world-parser-fixes`  
**Milestone:** `M8`  
**Prerequisite:** Owner resolves `[NEEDS CLARIFICATION]` `C1`–`C5` in [spec.md](./spec.md) before starting `T001`.

---

## Phase 1 — Setup & Clarifications
- [x] `T001` Lock `C1`–`C5` decisions in [spec.md](./spec.md), [plan.md](./plan.md), [data-model.md](./data-model.md), and [contracts/real-world-intake.md](./contracts/real-world-intake.md).

## Phase 2 — User Story 1: Subprocess-Isolated `PaddleOCR` & PDF Intake Hardening (P0)
- [x] `T002` Create standalone CPU-only `ocr_worker.py` (`CUDA_VISIBLE_DEVICES=""`, `enable_mkldnn=False`, `OCR_MAX_IMAGE_DIM=2400`, minimal PaddleX compat shim, JSON stdin/stdout, zero `torch`/`langchain_ollama` imports).
- [x] `T003` Update `intake_chain._run_tiled_paddleocr_cpu()` to execute `ocr_worker.py` via `subprocess.run(..., timeout=90)` returning structured `OCR_SUBPROCESS_CRASHED` / `OCR_SUBPROCESS_TIMEOUT` warnings without crashing `uvicorn` (preserving existing test-imported helpers).
- [x] `T004` Update `intake_chain._parse_pdf_cpu()` & `run_sequential_vision_and_ocr()`: add `pdf_text_char_budget=8000` (fixing `2,500`-char truncation on `07_bit_mesra`), apply detected `SCALE 1:N` (`C1`), and replace loose `"M2"` substring checks with strict unit regexes.

## Phase 3 — User Story 2: Partitioned `REPAIR-R*` & Huge/Empty DXF Guardrails (P0)
- [x] `T005` `[P]` Partition diff-only retry batches in `boq_agent.run_boq_estimator()` at `partition_max_items=12` (`REPAIR-R{n}-P{k:02d}` when `> max_items`, keeping `REPAIR-R{n}` when `<= max_items`), merging repaired selections before calling `patch_boq_items()`.
- [x] `T006` Add `MAX_EXPANDED_ENTITIES=5000`, `MAX_EXTRACTED_ELEMENTS=250`, `*D*`/`*X*` internal block skips, and per-layer `anonymous_cad_block` aggregation (`C5`) in `intake_chain._parse_dxf_cpu()`.
- [x] `T007` Short-circuit zero-geometry DXF inventories in `intake_chain._normalize_inventory()` (skip `qwen2.5:3b`, emit `NO_ARCHITECTURAL_ELEMENTS`) and add non-retryable `NO_ELEMENTS_REVIEW` escalation (`C4`) in `validator.py`.

## Phase 4 — User Story 3: DXF Units, Dimensions, Walls & Multilingual Layers (P1)
- [x] `T008` Default missing/unmapped `$INSUNITS` in `intake_chain.py` to `("unknown", 1.0)` (`scale_verified=False` → `SCALE_UNKNOWN_REVIEW` unless consensus dimensions resolve scale).
- [x] `T009` Upgrade `_parse_dim_text_to_meters()` & `_verify_dxf_scale()` in `intake_chain.py`: compound feet-inches (`10'-6"`), comma numbers (`12,500 mm`), skip count multipliers (`2 x 3000mm`) & parametric equations (`C2`), apply `DIMLFAC`, and enforce `>= 60%` median consensus for `N >= 3`.
- [x] `T010` Add layer exclusions (`-PATT`, `_PATT`, `ANNO`, `TTLB`, `NPLT`, `DEFPOINTS`), closed `LWPOLYLINE` MRR centerline wall extraction, `_collapse_double_line_walls()`, exact `ARC`/`LWPOLYLINE` bulge lengths, `A-GLAZ` glazing lines, `A-AREA-IDEN` room area texts, `A-DOOR` swing arcs, and multilingual keywords (`PAREDES`, `PISOS`, `APISO`, `ATETO`, `ABERTURAS`, `MURO`, `PUERTA`, `JANELA`, `VENTANA`) in `intake_chain.py`.

## Phase 5 — User Story 4: HITL Unit Overrides & Provisional Allowances (P1)
- [x] `T011` `[P]` Add optional `overridden_element_ids` (`BOQWorkflowState`), `allow_unit_override` (`HumanDecision`), and `pdf_text_char_budget` (`IntakeRequest`) in `schemas.py`.
- [x] `T012` `[P]` Implement provisional allowances (`PROV-MISC-NOS`, `PROV-MISC-M`, `PROV-MISC-M2`, `PROV-MISC-M3`) in `rates_db.py` per `C3` (Option A2 recommended: isolated `provisional_rates` table, keeping `IN-BASE-2026` at `27` rows).
- [x] `T013` Wire `overridden_element_ids` and `allow_unit_override` through `master_graph.py`, `validator.py` (strict checks preserved on non-overridden lines and `db_row["unit"] == item.unit`), and `server.py` (`GET /rates/search?include_provisional=true`).
- [x] `T014` Update `static/hitl_drawer.js` to fetch provisional allowances, surface unit-change warnings when selected rate unit differs from `srcEl.unit`, and expose inline editable override quantity.

## Phase 6 — User Story 5: SVG Payload Cap (P2)
- [x] `T015` `[P]` Implement 3-stage deterministic `< 120 KB` (`122,880 bytes`) SVG simplification in `overlay_renderer.py` preserving valid XML and all `BOQ-###` badges (emitting `SVG_SIMPLIFIED` when activated).

## Phase 7 — Deterministic Test Suite & Verification Gate
- [x] `T016` Create `tests/test_real_world_hardening.py` covering every contract vector in [contracts/real-world-intake.md](./contracts/real-world-intake.md):
  - Mocked `ocr_worker.py` subprocess `exit code 1`, `TimeoutExpired`, malformed JSON stdout, and valid JSON stdout.
  - PDF `5,055`-char text budget preservation, `SCALE 1:100` application, and strict unit regex (`"Room M2"` / `"M20 concrete"` → `unknown`).
  - `DIMENSION` parsing (`10'-6"` → `3.2004`, `10'-6 1/2"` → `3.2131`, `12,500 mm` → `12.5`, `2 x 3000mm` → `None`, `Wall2=bldWALL` → `None`, `DIMLFAC`, outlier vs. consensus median).
  - Double-line wall collapsing (`5.0 m` pair → `5.0 m`, `4.0 m` room walls unchanged, offset overhang retention), closed `LWPOLYLINE` MRR prism (`5.0×0.30` → `5.0 m`), `ARC` (`90°, r=2` → `3.1416 m`), bulge semicircle (`c=4, b=1` → `6.2832 m`).
  - `A-WALL-PATT` exclusion, `A-GLAZ`, `A-AREA-IDEN` text fallback, `A-DOOR` swing arcs, multilingual layers (`PAREDES`, `PISOS`, `ABERTURAS`, `MURO`, `PUERTA`).
  - Partitioned `REPAIR-R1-P01..P06` for `62` failing items and `P01..P09` for `104` failing items.
  - Block expansion cap, anonymous block aggregation, cover-sheet zero-LLM short-circuit (`NO_ELEMENTS_REVIEW`), unset `$INSUNITS` → `SCALE_UNKNOWN_REVIEW`.
  - HITL `override_items` unit override passing `validator.py` in one pass with `PROV-MISC-*` while non-overridden lines stay strict.
  - Complex DXF SVG simplification `<= 122,880 bytes` + valid XML + `BOQ-###` tags intact.
- [x] `T017` Run `.\.venv\Scripts\python.exe -m pytest -m "not gpu" -v`, `.\.venv\Scripts\python.exe evals.py --offline --deterministic --subset all`, `.\.venv\Scripts\python.exe -m pip check` (`"torch" not in sys.modules`, `0.00%` error on `case_01`/`case_02`), and re-run read-only audit against `real_world_inputs/` before updating `specs/ROADMAP.md` and committing. *(Verified: `112 passed`, `pip check` clean, offline `7/7` Go/No-Go `true`; live 8-file re-audit `2 → 0` server crashes, `6/8` approved/overridden + `1` clean `NO_ELEMENTS_REVIEW`, `01_home_floor_plan.dwg` `228.43s approved`, `model_1to1_metres.dxf` `8` elements / `18.6 KB` SVG, `stale_interrupted_cards=0`, `0.00%` fallback; live baseline `eval_20261229_075254.json` `7/7` Go/No-Go `true` at `1995 MiB` steady / `2243 MiB` peak.)*

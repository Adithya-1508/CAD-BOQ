# Feature Specification: Real-World CAD/PDF Parser Fixes, OCR Isolation & HITL Unit Overrides

**Feature ID:** `008-real-world-parser-fixes`  
**Milestone:** `M8`  
**Priority:** `P0`  
**Status:** Approved — Implementing (`C1`–`C5` locked `2026-12-29`)  
**Target Modules:** `ocr_worker.py` (new standalone CPU worker), `intake_chain.py`, `boq_agent.py`, `validator.py`, `master_graph.py`, `schemas.py`, `rates_db.py`, `server.py`, `overlay_renderer.py`, `static/hitl_drawer.js`, `tests/test_real_world_hardening.py`

---

## Overview & Grounding

The read-only 8-file real-world blueprint audit (`real_world_audit/AUDIT_REPORT.md` & `real_world_audit/summary.json`) showed that **`14 / 16` (`87.5%`)** real-world failures are deterministic/systems engineering defects versus **`2 / 16` (`12.5%`)** LLM mapping defects. Fine-tuning `qwen2.5:3b` is explicitly **not** warranted.

With costing integrity, Excel/API security, worker resilience, and honest evals locked in Feature `007` (`ab0c0b9`), Feature `008` resolves every real-world defect observed across the 8 audit blueprints:

1. **`07_bit_mesra_brickwork_2pages.pdf` & `08_cubicasa_150dpi.pdf`:** Hard-crashed `uvicorn` (`exit 1`) inside `PaddleOCR` (`PP-OCRv4_mobile_det`/`en_PP-OCRv4_mobile_rec`), plus `07_bit_mesra`'s `5,055`-char text exceeded the `2,500`-char cap and `SCALE 1:100` was detected without being applied.
2. **`01_home_floor_plan.dwg` (`2.4 MB` → `14.87 MB` DXF, 17 nested blocks, Japanese XREFs, layer `0`):** Exploded into `50+` Ollama calls and timed out at `600s`.
3. **`03_planta.dwg` (`62` items) & `06_cad_blocks_layer0.dwg` (`104` items):** Un-partitioned `REPAIR-R1`/`R2` diff retries overflowed `num_ctx=4096` (`missing OTH-001..OTH-032`, `fb=True`, `437–489s`); anonymous `*o#` blocks and Portuguese layers (`PAREDES`, `PISOS`, `APISO`, `ATETO`, `ABERTURAS`) went unclassified; HITL `override_items` hit `INVENTORY_UNIT_MISMATCH` loops (`stale_int=1`).
4. **`A-000_cover.dxf` (`193` ents, all `A-ANNO-*`):** Zero architectural geometry fell through to `qwen2.5:3b`, hallucinating `4` bogus `W-001..W-004` (`1.0 m`, `source="pdf_vector"`) walls.
5. **`02_architectural_example-imperial.dwg`:** Parametric AutoCAD `*ADSK_CONSTRAINTS` dimensions (`bldWALL=6"`, `Wall2=bldWALL`, `Room1=12'-0"`) triggered `397.1%` scale divergence, and `14` close parallel double-line wall pairs overcounted walls (`₹13,40,591.44`).
6. **`model_1to1_metres.dxf` (`724` ents: `A-WALL:95`, `A-WALL-PATT:94`, `A-GLAZ:76`, `A-AREA-IDEN:72`, `HATCH:113`, `A-DOOR:27 LINE + 12 ARC`):** Extracted only `1` element (`W-001`, `24.09 m²`) and emitted a `471 KB` SVG overlay.

---

## User Scenarios & Testing

### User Story 1 — Subprocess-Isolated `PaddleOCR` & PDF Intake Hardening (Priority: P0)
As an operator uploading real scanned or vector PDFs, I want native `PaddleOCR` C++ crashes or hangs isolated in a disposable CPU child process, full PDF text preserved within a sane budget, and printed `SCALE 1:N` notations applied accurately so `uvicorn` never dies.

**Acceptance Scenarios:**
1. **Given** a raster or mixed PDF (`07_bit_mesra_brickwork_2pages.pdf`, `08_cubicasa_150dpi.pdf`) whose OCR run aborts with native `exit code 1` or exceeds `OCR_SUBPROCESS_TIMEOUT_SEC` (`90s`), **When** `intake_chain.py` invokes `ocr_worker.py` (`CUDA_VISIBLE_DEVICES=""`, `enable_mkldnn=False`, `OCR_MAX_IMAGE_DIM=2400`), **Then** the parent `uvicorn` process remains healthy, emits structured warning `OCR_SUBPROCESS_CRASHED` or `OCR_SUBPROCESS_TIMEOUT`, and escalates unverified raster sheets cleanly to `SCALE_UNKNOWN_REVIEW`.
2. **Given** a multi-page vector PDF with `5,055` text characters (`07_bit_mesra_brickwork_2pages.pdf`), **When** `_parse_pdf_cpu()` runs with `PDF_TEXT_CHAR_BUDGET=8000`, **Then** all `5,055` characters are preserved in chunked extraction without hard truncation at `2,500` chars.
3. **Given** a PDF containing `SCALE 1:100` annotation, **When** `_parse_pdf_cpu()` detects the scale ratio, **Then** it applies the PDF-point-to-meter scale factor `(0.0254 / 72.0) * 100 = 0.035278` to `scale_factor_to_m` with `scale_source="pdf_scale_annotation"` instead of leaving `scale_factor_to_m=1.0`.
4. **Given** a PDF containing `"Room M2"` or `"M20 concrete"` without explicit unit declarations, **When** `_parse_pdf_cpu()` or OCR post-processing runs, **Then** it does **not** treat bare `"M2"` substrings as verified metres and keeps `units_detected="unknown"` (`scale_verified=False`).

### User Story 2 — Partitioned `REPAIR-R*` Retries & Huge/Empty DXF Guardrails (Priority: P0)
As a Quantity Surveyor processing large 60–120+ element DWGs, nested-block exports, or cover sheets, I want retry batches partitioned inside `num_ctx=4096`, runaway block expansions capped/aggregated, and zero-geometry cover sheets short-circuited without LLM wall hallucination.

**Acceptance Scenarios:**
1. **Given** `62` (`03_planta.dwg`) or `104` (`06_cad_blocks_layer0.dwg`) items simultaneously fail validation, **When** `boq_agent.run_boq_estimator()` executes the diff-only retry path, **Then** failing elements are split into sequential chunks of at most `partition_max_items` (`12`), named `REPAIR-R{n}-P{k:02d}` (keeping `REPAIR-R{n}` when `<= partition_max_items`), preventing `num_ctx=4096` overflow and `missing OTH-*` fallbacks.
2. **Given** a massive DXF with deep nested `INSERT` blocks or anonymous `*o#` / `A$C*` leaf blocks on layer `'0'` (`01_home_floor_plan.dwg`, `14.87 MB`), **When** `_parse_dxf_cpu()` expands blocks, **Then** expansion stops at `MAX_EXPANDED_ENTITIES=5000` (`BLOCK_ENTITY_BUDGET_CAPPED`), anonymous unclassifiable leaf blocks aggregate per layer under `subtype="anonymous_cad_block"` (skipping internal `*D*`/`*X*` blocks), and total extracted elements are capped at `MAX_EXTRACTED_ELEMENTS=250` (`ELEMENT_COUNT_CAPPED`), completing well within the `600s` worker timeout.
3. **Given** a cover-sheet DXF whose entities live exclusively on annotation/title-block/non-plot layers (`A-000_cover.dxf`: `A-ANNO-TEXT:151`, `A-ANNO-TTLB:33`, `A-ANNO-NPLT:9`) yielding `0` architectural elements, **When** `_normalize_inventory()` runs, **Then** it short-circuits without invoking `qwen2.5:3b` (zero hallucinated walls), emits `NO_ARCHITECTURAL_ELEMENTS`, and escalates fail-fast to HITL (`NO_ELEMENTS_REVIEW`).

### User Story 3 — Real-World DXF Units, Dimensions, Walls & Multilingual Layers (Priority: P1)
As a CAD Estimator ingesting third-party imperial, metric, AIA/NCS, and non-English drawings, I want accurate dimension parsing with outlier resistance, proper closed-polyline & double-line wall measurement, glazing/room/arc extraction, and multilingual layer recognition.

**Acceptance Scenarios:**
1. **Given** a DXF with missing or unmapped `$INSUNITS` code (e.g., absent or `99`), **When** `_parse_dxf_cpu()` runs without consensus `DIMENSION` entities, **Then** it defaults to `("unknown", 1.0)` with `scale_verified=False` and escalates to `SCALE_UNKNOWN_REVIEW` instead of silently assuming metres.
2. **Given** `DIMENSION` strings containing feet-inches (`10'-6"` → `3.2004 m`), comma-separated millimetres (`12,500 mm` → `12.5 m`), count multipliers (`2 x 3000mm` → skipped), parametric equations (`Wall2=bldWALL` → skipped), or non-unit `DIMLFAC`, **When** `_verify_dxf_scale()` runs, **Then** invalid/equation strings are ignored, `DIMLFAC` is applied to measured spans, and consensus median (`>= 60%` inliers within `±5%` for `N >= 3`) prevents one outlier from poisoning the entire drawing.
3. **Given** an AIA/NCS DXF (`model_1to1_metres.dxf`) containing closed `LWPOLYLINE` wall prisms on `A-WALL` (excluding `A-WALL-PATT` hatches), `A-GLAZ` glazing lines, `A-AREA-IDEN` room area texts (`4.9 m²`, `13.0 m²`, `2.5 m²`), and `A-DOOR` quarter-circle swing `ARC`s (no door `INSERT` blocks), **When** `_parse_dxf_cpu()` runs, **Then** walls measure centerline length (not doubled perimeter), glazing and rooms are extracted, door swing arcs are counted, and `A-WALL-PATT` hatches are ignored.
4. **Given** an imperial floor plan with parallel double-line walls (`02_architectural_example-imperial.dwg`: `14` close parallel pairs, `0.05 <= d_perp <= 0.50 m`), **When** `_collapse_double_line_walls()` runs, **Then** parallel pairs collapse into single centerline segments with warning `DOUBLE_LINE_WALLS_MERGED` (cutting wall overcounting ~2×) without affecting room walls (`>= 2.0 m` apart) on `case_01`–`03` or `adv_01`–`15`.
5. **Given** curved wall `ARC`s or `LWPOLYLINE` bulge segments, **When** `_parse_dxf_cpu()` measures wall lengths, **Then** exact arc lengths (`L = r·Δθ`, bulge formula) replace chord approximations.
6. **Given** Portuguese/Spanish architectural layers (`PAREDES`, `PISOS`, `APISO`, `ARRETO`, `ATETO`, `ABERTURAS`, `MURO`, `PUERTA`, `JANELA`, `VENTANA`), **When** no higher-priority firm alias exists, **Then** built-in multilingual keyword heuristics classify walls, floors, ceilings, and openings deterministically (firm aliases in `boq_state.db` retain strict precedence).

### User Story 4 — HITL Unit Overrides & Unit-Compatible Provisional Allowances (Priority: P1)
As a Quantity Surveyor resolving `CATALOG_MISS_REVIEW` in the Workbench UI, I want to assign unit-compatible provisional allowances (`nos`, `m`, `m2`, `m3`, `ls`) or explicitly override an element's `unit` in a single `/resume-boq` pass without hitting `INVENTORY_UNIT_MISMATCH` loops.

**Acceptance Scenarios:**
1. **Given** a paused job with unresolved elements (`03_planta.dwg`, `06_cad_blocks_layer0.dwg`), **When** the operator submits `HumanDecision(action="override_items", override_boq=..., allow_unit_override=True)`, **Then** `master_graph.py` records `overridden_element_ids`, `validator.py` allows unit/category/quantity override strictly for those element IDs (while still enforcing `db_row["unit"] == item.unit`, exact arithmetic, no fabricated IDs, and no duplicate billing), and the job finishes in one resume pass with zero `INVENTORY_UNIT_MISMATCH` loops or `stale_int=1`.
2. **Given** an operator selects a provisional allowance rate (`PROV-MISC-NOS`, `PROV-MISC-M`, `PROV-MISC-M2`, `PROV-MISC-M3`, or `OTHER-MISC` `ls`) matching the unresolved element's unit in the HITL drawer, **When** `POST /resume-boq` runs, **Then** the BOQ resolves cleanly with zero unit mismatch while keeping `IN-BASE-2026` at `27` rows (isolated `provisional_rates` table, Option A2).
3. **Given** an operator picks a rate whose `unit` differs from `srcEl.unit` in `static/hitl_drawer.js`, **When** the drawer renders the selection, **Then** it displays an explicit unit-change warning pill and editable quantity input so the operator consciously confirms the converted quantity before submitting.

### User Story 5 — SVG Overlay Payload Cap (`< 120 KB`) (Priority: P2)
As a user opening complex AIA DXF jobs (`model_1to1_metres.dxf`) in the Workbench UI, I want generated `.svg` overlays capped below `120 KB` (down from `471 KB`) with valid XML and all `BOQ-###` callout badges intact so the viewport stays crisp and snappy.

**Acceptance Scenarios:**
1. **Given** a complex DXF producing `> 120 KB` raw SVG (`model_1to1_metres.dxf`: `471 KB`), **When** `render_traceability_overlay()` runs its 3-stage deterministic simplification pipeline, **Then** the saved `.svg` is `<= 122,880 bytes`, parses as valid XML (`ET.fromstring`), emits `SVG_SIMPLIFIED` warning in logs/metadata when simplified, and retains every `data-boq-tag="BOQ-###"` badge and dark-slate legend panel.

---

## Functional Requirements

- **FR-001 (OCR Subprocess Isolation):** Execute `PaddleOCR(device="cpu", enable_mkldnn=False)` exclusively inside `ocr_worker.py` via `subprocess.run(..., timeout=90, env={..., "CUDA_VISIBLE_DEVICES": "", "FLAGS_use_mkldnn": "0"})` with image downscale cap `OCR_MAX_IMAGE_DIM=2400`. Native crash (`rc != 0`) or timeout never crashes `uvicorn` and emits `OCR_SUBPROCESS_CRASHED` / `OCR_SUBPROCESS_TIMEOUT`.
- **FR-002 (PDF Text Budget, `SCALE 1:N` & Strict Units):** Replace hard `2,500`-char cap with `PDF_TEXT_CHAR_BUDGET=8000` chunked preservation; apply printed `SCALE 1:N` notation (`(0.0254 / 72.0) * N`, `scale_source="pdf_scale_annotation"`); forbid bare `"M2"` substring matches from certifying `units_detected="m"`.
- **FR-003 (Partitioned `REPAIR-R*` Diff Retries):** Chunk `failing_elements` inside `boq_agent.run_boq_estimator()` at `partition_max_items=12` (`REPAIR-R{n}` for 1 chunk, `REPAIR-R{n}-P{k:02d}` for `>1` chunks), running sequentially through `gpu_guard.py`.
- **FR-004 (Block Explosion & Element Caps):** Cap recursive `INSERT` expansion at `MAX_EXPANDED_ENTITIES=5000`, aggregate unclassifiable anonymous `*`/`A$C*` leaf blocks per layer (`anonymous_cad_block`, skipping `*D*`/`*X*`), and cap total extracted elements at `MAX_EXTRACTED_ELEMENTS=250`.
- **FR-005 (Zero-Geometry Cover-Sheet Short-Circuit):** When DXF intake yields `0` architectural elements, skip `qwen2.5:3b` in `_normalize_inventory()`, emit `NO_ARCHITECTURAL_ELEMENTS`, and escalate fail-fast to HITL (`NO_ELEMENTS_REVIEW`).
- **FR-006 (Unknown `$INSUNITS` → HITL):** Missing or unmapped `$INSUNITS` values MUST default to `("unknown", 1.0)` with `scale_verified=False`, escalating to `SCALE_UNKNOWN_REVIEW` unless consensus dimensions resolve scale.
- **FR-007 (Hardened `DIMENSION` Parsing & Consensus):** Parse `10'-6"`, `12,500 mm`, `6000mm`, `4.5 m`; skip count multipliers (`2 x 3000mm`), all `=` parametric equations, and `*ADSK_CONSTRAINTS` layer dims; apply `DIMLFAC`; enforce median consensus (`>= 60%` inliers within `±5%` for `N >= 3`).
- **FR-008 (Closed `LWPOLYLINE` Walls, Exclusions & Double-Line Collapse):** Exclude `*-PATT`, `ANNO`, `TTLB`, `NPLT`, `DEFPOINTS`; extract closed `LWPOLYLINE` wall prisms (`0.05 <= w_min <= 0.60 m`) via MRR centerline; collapse parallel double-line wall pairs (`angle <= 3°`, `0.05 <= d_perp <= 0.50 m`, overlap `>= max(0.30 m, 0.5 * min(len_a, len_b))`) to single centerlines.
- **FR-009 (`ARC`/Bulge Lengths & AIA Layer Coverage):** Compute exact `ARC` and `LWPOLYLINE` bulge arc lengths; extract `A-GLAZ` glazing lines, `A-AREA-IDEN` room area texts (when room polylines/hatches are absent), and `A-DOOR` quarter-circle swing arcs (when door `INSERT`s are absent).
- **FR-010 (Multilingual Layer Support):** Classify `PAREDES`, `MURO`, `PISOS`, `APISO`, `ARRETO`, `ATETO`, `ABERTURAS`, `PUERTA`, `JANELA`, `VENTANA` below firm-alias precedence.
- **FR-011 (HITL Unit Overrides):** Support `overridden_element_ids` on `BOQWorkflowState` + `allow_unit_override` on `HumanDecision(action="override_items")` so `validator.py` accepts operator-approved unit/category/qty overrides strictly for overridden IDs without weakening checks on non-overridden lines, plus unit-change warning/qty UI in `static/hitl_drawer.js`.
- **FR-012 (Unit-Compatible Provisional Allowances):** Provide `PROV-MISC-NOS`, `PROV-MISC-M`, `PROV-MISC-M2`, `PROV-MISC-M3` in an isolated `provisional_rates` table alongside `OTHER-MISC` (`ls`) for HITL resolution (`IN-BASE-2026` stays at `27` rows).
- **FR-013 (SVG Payload Cap):** Enforce 3-stage deterministic simplification in `overlay_renderer.py` keeping DXF SVG overlays `<= 122,880 bytes` (`< 120 KB`) with valid XML and intact `BOQ-###` badges.

---

## Edge Cases & Zero-Regression Floor

- **Baseline fixtures:** `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`) MUST remain at `0.00%` error; `case_01`–`03` and `adv_01`–`15` MUST keep `100%` zero-GPU pass rate.
- **Room walls vs. double-line walls:** Minimum room width (`>= 2.0 m`) exceeds `0.50 m` double-line threshold, so single-line room walls on `case_01`–`03` and `adv_01`–`15` are never collapsed.
- **Non-English RTL/BIDI room texts (`model_1to1_metres.dxf`):** Parse ASCII/Unicode numeric area tokens (`4.9 m²`, `13.0 m²`, `2.5 m²`) without failing on Persian/Arabic/Portuguese labels.
- **Anonymous `*` / `A$C*` block names:** Never treat `*D1` (dimension block) or `*X` (hatch block) as billable `INSERT` elements; skip dimension/model-internal anonymous blocks cleanly.
- **Zero-element validation interaction with Feature `007`:** `NO_ELEMENTS_REVIEW` fails fast before invoking `boq_agent` retries or emitting fabricated `EMPTY_BOQ` repair loops.
- **Zero new pip dependencies:** Strictly stdlib (`subprocess`, `json`, `math`, `re`), existing `ezdxf`, `shapely`, `pymupdf`, `PIL`, `paddleocr`, `sqlite3`.

---

## Non-Goals

- Fine-tuning or replacing `qwen2.5:3b`, or raising `num_ctx` above `4096`.
- Installing new pip dependencies or modifying local `.venv` packages (including PaddlePaddle/PaddleOCR versions).
- Fetching external Japanese/remote XREF `.dwg` files over network or disk paths outside the DXF.
- Adding full multi-language LLM translation for Persian/Japanese/Portuguese text notes.
- Moving tags `v1.0.0` or `v1.0.1`, or modifying `real_world_inputs/`.

---

## Resolved Decisions (`C1`–`C5`, Locked `2026-12-29`)

1. **`C1` — PDF `SCALE 1:N`:** PDF-point-to-meter `(0.0254 / 72.0) * N`.
2. **`C2` — Parametric `=` Constraints:** Skip all `=` parametric expressions and `*ADSK_CONSTRAINTS` layer dimensions.
3. **`C3` — Provisional Allowances:** Option A2 — isolated `provisional_rates` table (`PROV-MISC-NOS`, `PROV-MISC-M`, `PROV-MISC-M2`, `PROV-MISC-M3`), exposed only via HITL `/rates/search?include_provisional=true` and `override_items`, keeping `IN-BASE-2026` at `27` rows.
4. **`C4` — Cover-Sheet Escalation:** Dedicated non-retryable `NO_ELEMENTS_REVIEW` escalation code (when `units_detected != "unknown"`).
5. **`C5` — Anonymous Blocks & Caps:** Aggregate unclassifiable `*`-prefixed / `A$C*` leaf blocks per layer under `subtype="anonymous_cad_block"` (skipping internal `*D*`/`*X*` blocks), `MAX_EXPANDED_ENTITIES=5000`, `MAX_EXTRACTED_ELEMENTS=250`.

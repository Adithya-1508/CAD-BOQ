# Implementation Plan: Real-World CAD/PDF Parser Fixes, OCR Isolation & HITL Unit Overrides

**Feature ID:** `008-real-world-parser-fixes`  
**Milestone:** `M8`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [contracts/real-world-intake.md](./contracts/real-world-intake.md)  
**Tasks:** [tasks.md](./tasks.md)

---

## Constitution Check (Articles I–VI)

| Article | Requirement | Compliance Plan | Status |
| :--- | :--- | :--- | :---: |
| **I — Deterministic First, AI Second** | Pure Python handles ~80% parsing, geometry cleanup, and 100% of arithmetic; no LLM fabrication | Moves double-line wall collapse, closed `LWPOLYLINE` MRR prisms, `A-GLAZ`/`A-AREA-IDEN`/`A-DOOR` arcs, `DIMENSION` consensus, multilingual layers, and cover-sheet short-circuit into pure Python; stops `qwen2.5:3b` from fabricating walls on empty DXFs | PASS |
| **II — Strict Schema Enforcement** | Pydantic v2 (`extra="forbid"`), `method="json_schema"`, additive `BOQWorkflowState` | Only additive optional fields on `BOQWorkflowState` (`overridden_element_ids`), `HumanDecision` (`allow_unit_override`), and `IntakeRequest` (`pdf_text_char_budget`); JSON contract for `ocr_worker.py` | PASS |
| **III — Single-Model 4 GB VRAM Ceiling** | `qwen2.5:3b`, `num_ctx=4096`, `steady ≤ 2200 MiB`, `peak ≤ 2300 MiB`, serialized `GPUGuard` | Partitioning `REPAIR-R*` at `partition_max_items=12` eliminates `num_ctx=4096` overflow; capping expanded entities/elements prevents 50+ Ollama call storms; `ocr_worker.py` runs strictly on CPU (`CUDA_VISIBLE_DEVICES=""`) | PASS |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector** | `PaddleOCR(device="cpu")`, no eager `torch` import on vector/CI paths | `ocr_worker.py` isolates PaddleOCR in a CPU-only child subprocess (`CUDA_VISIBLE_DEVICES=""`, `enable_mkldnn=False`, `timeout=90s`); zero `torch` imports added anywhere in vector, DXF, overlay, or test paths | PASS |
| **V — Dual Validator Gate & Fail-Fast HITL** | Pure Python runs before semantic audit; `MAX_RETRIES=2`; immediate HITL on non-retryable codes | `NO_ELEMENTS_REVIEW` and unknown `$INSUNITS` fail fast to HITL; `overridden_element_ids` relaxes unit/category/qty checks **strictly** for human-approved overrides while keeping `db_row["unit"] == item.unit`, arithmetic, fabricated-ID, and duplicate-billing checks strict | PASS |
| **VI — Brownfield Preservation & 5-Layer Separation** | Preserve working stack, zero new pip deps, `case_01`/`case_02` at `0.00%` error | Zero new dependencies (stdlib + existing locked packages); Option A2 keeps `IN-BASE-2026` at `27` rows; preserves helper names imported by existing unit tests; `v1.0.0`/`v1.0.1` untouched | PASS |

---

## Module-by-Module Design (Grounded in Exact Symbols & Lines)

### 1. New Standalone CPU Worker — `ocr_worker.py`
- Standalone Python script invoked by `intake_chain._run_tiled_paddleocr_cpu()` via `[sys.executable, str(WORKER_PATH)]`.
- Reads JSON payload from `stdin`: `{"images": [...], "tile_enabled": bool, "max_dim": int, "lang": "en", "ocr_version": "PP-OCRv4"}`.
- Forces CPU environment (`CUDA_VISIBLE_DEVICES=""`, `FLAGS_use_mkldnn="0"`, `PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True"`).
- Installs minimal PaddleX/LangChain compat shims (`langchain.docstore`, `langchain.text_splitter`, `PaddlePredictorOption.__init__` patch) without importing `torch` or `langchain_ollama`.
- Downscales images exceeding `max_dim` (`2400 px`) using `PIL.Image.Resampling.LANCZOS` before optional 2×2 overlapping tiling (15% overlap).
- Runs `PaddleOCR(device="cpu", lang=..., ocr_version=..., enable_mkldnn=False, use_doc_orientation_classify=False, use_doc_unwarping=False, use_textline_orientation=False)`.
- Writes single JSON object to `stdout`: `{"lines": [...], "warnings": [...]}` (all diagnostics go to `stderr` so `stdout` stays clean JSON).
- Exits `0` on success; native C++ aborts terminate only the child process with non-zero exit code, leaving `uvicorn` completely unaffected.

### 2. `intake_chain.py`
- **Subprocess wrapper `_run_tiled_paddleocr_cpu()` (lines 1455–1487):**
  - Replace in-process `_get_cpu_paddleocr()` call with `subprocess.run([sys.executable, str(_OCR_WORKER_PATH)], input=json.dumps(payload), capture_output=True, text=True, timeout=timeout_sec, env=cpu_env, check=False)`.
  - Keep `_install_paddlex_compat_shims`, `_patch_paddlex_predictor_option`, `_slice_image_tiles`, `_dedupe_ocr_lines` importable for existing unit tests (`test_cad_fidelity.py`).
  - On `TimeoutExpired` → return `([], [f"OCR_SUBPROCESS_TIMEOUT: exceeded {timeout_sec}s"])`.
  - On `returncode != 0` or invalid JSON stdout → return `([], [f"OCR_SUBPROCESS_CRASHED: rc={proc.returncode} ..."])`.
  - Surface returned warnings into `data["warnings"]` inside `run_sequential_vision_and_ocr()` (lines 1524–1570).
- **PDF intake hardening `_parse_pdf_cpu()` (lines 1105–1192) & `run_sequential_vision_and_ocr()` (lines 1555–1566):**
  - Replace hard `joined_text[:2500]` with `pdf_text_char_budget` (`PDF_TEXT_CHAR_BUDGET=8000` default; preserves `07_bit_mesra_brickwork_2pages.pdf` `5,055` chars cleanly).
  - Replace loose `"M2" in text_u` / `"M2" in ocr_u` checks with strict regex unit detection (`\bUNITS?\s*[:=]\s*(?:MET(?:ER|RE)S?|M)\b`, `\bIN\s+MET(?:ER|RE)S?\b`, `\b\d+(?:\.\d+)?\s*(?:m2|m²|sq\.?\s*m)\b` only when explicit scale/unit context exists — see `contracts/real-world-intake.md` §2).
  - Apply detected `SCALE 1:N` annotation factor `(0.0254 / 72.0) * N` to `scale_factor_to_m` with `scale_source="pdf_scale_annotation"` (`C1` locked).
  - Keep explicit `"UNKNOWN UNITS"` / `"UNSCALED"` / `"MISSING"` overriding to `units_detected="unknown"`.
- **Unknown `$INSUNITS` defaulting (line 631):**
  - Change `INSUNITS_MAP.get(insunits_code, ("m", 1.0))` → `INSUNITS_MAP.get(insunits_code, ("unknown", 1.0))` so missing/unmapped `$INSUNITS` routes to `SCALE_UNKNOWN_REVIEW` unless verified by consensus dimensions.
- **Hardened `DIMENSION` parsing & consensus `_parse_dim_text_to_meters()` / `_verify_dxf_scale()` (lines 329–419):**
  - Reject multiplier/count callouts (`^\d+\s*[xX×]\s*\d+`), all parametric constraint equations containing `=` (`C2` locked), and `*ADSK_CONSTRAINTS` layer entities.
  - Parse compound feet-inches (`10'-6"`, `10'-6 1/2"`, `50'-0"`), comma-grouped numbers (`12,500 mm`), and standard metric/imperial suffixes.
  - Respect entity/header `DIMLFAC` (`dimlfac = float(ent.get_dxf_attrib("dimlfac", doc.header.get("$DIMLFAC", 1.0)) or 1.0)`).
  - Require median consensus: for `N >= 3`, count inliers within `±5%` of median; accept if `len(inliers) / N >= 0.60` (logging `SCALE_DIM_OUTLIERS_IGNORED` for rejected outliers), else escalate `SCALE_CONFLICT` → `units_detected="unknown"`. Preserve `N == 1` and `N == 2` behavior cleanly (`test_dimension_scale_auto_normalize_and_conflict`).
- **Real-world DXF geometry & layer upgrades `_parse_dxf_cpu()` (lines 620–1055):**
  - **Layer exclusions:** Skip `-PATT`, `_PATT`, `A-ANNO-TEXT`, `A-ANNO-TTLB`, `A-ANNO-NPLT`, `DEFPOINTS` for geometry extraction.
  - **Multilingual layer keywords:** Extend wall/room/floor/ceiling/door/window keyword matching with `PAREDES`, `MURO`, `PISOS`, `APISO`, `ARRETO`, `ATETO`, `ABERTURAS`, `PUERTA`, `JANELA`, `VENTANA`, `A-GLAZ` (glazing), `A-AREA-IDEN` (room area text fallback). Firm aliases in `boq_state.db` retain strict precedence.
  - **Block explosion & anonymous block caps:** Track `expanded_entities_count` against `MAX_EXPANDED_ENTITIES=5000` (`BLOCK_ENTITY_BUDGET_CAPPED`); skip `*D*`/`*X*` internal blocks; aggregate unclassifiable `*`-prefixed / `A$C*` leaf blocks per layer under `subtype="anonymous_cad_block"` (`C5` locked); cap final extracted element count at `MAX_EXTRACTED_ELEMENTS=250` (`ELEMENT_COUNT_CAPPED`).
  - **Closed `LWPOLYLINE` walls:** For closed `LWPOLYLINE` on wall layers (not `*-PATT`), compute `Poly.minimum_rotated_rectangle` side lengths `(w_min, l_max)`. If `0.05 <= w_min <= 0.60 m`, extract **single centerline segment** of length `l_max` (`model_1to1_metres.dxf` prisms); otherwise extract boundary segments.
  - **`ARC` & `LWPOLYLINE` bulge lengths:** Add `_bulge_arc_length(p1, p2, bulge)` and handle `ARC` entities on wall layers (`L = r * Δθ`).
  - **Parallel double-line wall collapse `_collapse_double_line_walls()`:** Pure-Python geometric merger before wall summation — pairs parallel wall segments (`angle <= 3.0°`, `0.05 <= d_perp <= 0.50 m`, longitudinal overlap `>= max(0.30 m, 0.5 * min(len_a, len_b))`), replaces overlapped spans with a single centerline segment, retains non-overlapping overhangs `> 0.05 m`, and logs `DOUBLE_LINE_WALLS_MERGED`.
  - **`A-GLAZ`, `A-AREA-IDEN`, `A-DOOR` arcs:** Cluster collinear `A-GLAZ` glazing segments into window elements (when window `INSERT`s absent); parse numeric `(\d+(?:\.\d+)?)\s*(?:m2|m²)` from `A-AREA-IDEN` TEXT/MTEXT (when closed room polylines and hatch rooms are absent, emitting `ROOM_AREA_FROM_IDEN_TEXT`); count quarter-circle `A-DOOR` `ARC`s (`0.55 <= r <= 1.50 m`, `65° <= Δθ <= 115°`) when door `INSERT`s are absent.
- **Cover-sheet short-circuit `_normalize_inventory()` (lines 1630–1736):**
  - If `payload["drawing_type"] == "dxf"` and `not raw_cpu_els`: return `RawCADInventory(..., elements=[], warnings=[..., "NO_ARCHITECTURAL_ELEMENTS: zero billable geometry extracted; skipped LLM normalization."])` immediately without calling `build_chat_ollama()`.

### 3. `boq_agent.py`
- **Partitioned `REPAIR-R*` retries in `run_boq_estimator()` (lines 1098–1152):**
  - Replace single `_invoke_deep_agent_for_selections(partition_id=f"REPAIR-R{retry_count}", elements=failing_elements, ...)` call with chunked loop of size `max(1, int(partition_max_items))`:
    - When `len(failing_elements) <= chunk_size`: preserve `part_id = f"REPAIR-R{retry_count}"` (zero change for small diffs & existing test).
    - When `len(failing_elements) > chunk_size`: split into chunks `REPAIR-R{retry_count}-P{k:02d}` (`k = 1, 2, ...`), filter `prior_errors` relevant to each chunk's item numbers/element IDs, execute sequentially through `gpu_guard.py`, collect selections/todos/vfs_keys/telemetry, and call `patch_boq_items()` once with the merged repaired selections.

### 4. `schemas.py`, `master_graph.py`, `validator.py`, `rates_db.py`, `server.py`, `static/hitl_drawer.js`
- **`schemas.py`:** Add optional `overridden_element_ids: list[str]` to `BOQWorkflowState`, optional `allow_unit_override: bool = True` to `HumanDecision`, and optional `pdf_text_char_budget: int = Field(default=8000, ge=1000, le=32000)` to `IntakeRequest`.
- **`master_graph.py`:**
  - In `_run_human_approval_node()` (lines 195–238): when `decision.action == "override_items"`, compute `overridden_element_ids` from changed/newly-mapped elements (or all `override_boq.items` elements matching prior unresolved/changed entries) and persist into state.
  - In `_run_validator_node()` (lines 130–160): pass `overridden_element_ids=state.get("overridden_element_ids") or []` and `allow_unit_override=bool(decision.get("allow_unit_override", True))` into `validate_boq()`.
  - If `inv.drawing_type == "dxf"` and `not inv.elements` and `inv.units_detected != "unknown"`: `validator.py` emits non-retryable `NO_ELEMENTS_REVIEW` (`C4` locked) so `master_graph` routes straight to `human_approval` at `retry_count=0`.
- **`validator.py`:**
  - Add `NO_ELEMENTS_REVIEW` to `NON_RETRYABLE_ERROR_CODES` (`C4` locked).
  - Add optional kwargs `overridden_element_ids: list[str] | None = None` and `allow_unit_override: bool = False`.
  - Lookup rate rows via `get_rate_by_code(..., include_provisional=allow_rate_override)` (Option A2) so `PROV-MISC-*` resolve during HITL overrides without entering `IN-BASE-2026` baseline lookups.
  - For direct lines (`item.parent_element_id is None`): when `allow_rate_override and allow_unit_override and item.element_id in override_set`, skip `INVENTORY_UNIT_MISMATCH`, `CATEGORY_MISMATCH` vs. `src_el`, and `INVENTORY_QTY_MISMATCH` vs. `src_el` — while **still strictly enforcing** `db_row["unit"] == item.unit`, exact line/subtotal/contingency/GST/grand-total arithmetic, no `ELEMENT_FABRICATED`, no `DUPLICATE_ELEMENT_BILLING`, and `CURRENCY_MISMATCH`.
- **`rates_db.py` (Option A2 locked — `C3`):**
  - Add isolated `provisional_rates` table seeded with `PROV-MISC-NOS` (`nos`), `PROV-MISC-M` (`m`), `PROV-MISC-M2` (`m2`), `PROV-MISC-M3` (`m3`).
  - Add `list_provisional_rates(unit=None, rate_book_id=...)` and optional `include_provisional: bool = False` on `get_rate_by_code()`.
  - Leave `material_rates_v2` / `material_rates_fts` at exact `27` rows per rate book.
- **`server.py`:** Add optional `include_provisional: bool = Query(default=False)` to `GET /rates/search` so the Workbench HITL drawer can surface unit-compatible `PROV-MISC-*` allowances alongside catalog rates.
- **`static/hitl_drawer.js`:**
  - Request `include_provisional=true` on HITL FTS5 searches.
  - When selected rate's `unit !== srcEl.unit`, display an amber unit-override warning badge and expose an inline editable `Override Qty` input defaulting to `srcEl.quantity` (passing `allow_unit_override: true` in `POST /resume-boq`).

### 5. `overlay_renderer.py`
- Implement 3-stage deterministic payload budget (`MAX_SVG_BYTES = 122_880` / `120 KB`) in `_render_dxf_svg()` (lines 125–158):
  1. **Stage 1 — Full filtered render:** Omit `HATCH`, `*-PATT`, `A-ANNO-TEXT`, `MTEXT`, `TEXT` layers if entity count `> 250`, round SVG numeric coordinates/stroke-widths to 1 decimal place (`_compact_svg_numbers()`).
  2. **Stage 2 — Geometry cap & simplification:** If bytes `> 122_880`, keep top `<= 600` architectural primitives (`LINE`, `LWPOLYLINE`, `ARC`, `CIRCLE`) prioritized by trade layer (`WALL`, `DOOR`, `WINDOW`, `GLAZ`, `ROOM`), dropping furniture/site/anno clutter and adding `SVG_SIMPLIFIED` title note.
  3. **Stage 3 — Wireframe fallback:** If still `> 122_880`, emit compact bounding-box + trade-outline schematic `<svg>` with full `BOQ-###` badges and legend so payload is guaranteed `<= 122_880 bytes` and valid XML.

---

## Existing-Test Impact Analysis

| Test / File | Impact | Reason & Verification |
| :--- | :---: | :--- |
| All `tests/` `ezdxf.new()` calls (`test_cad_fidelity.py`, `test_feedback_aliases.py`, `test_messy_dxf_hardening.py`) & `sample_generator.py` | **NONE** | Every single `ezdxf.new()` in `tests/` and `sample_generator.py` explicitly sets `doc.header["$INSUNITS"] = 6` (or `1`/`2`). Changing default for *unset/unmapped* `$INSUNITS` to `("unknown", 1.0)` breaks zero existing tests. |
| `tests/test_rates_fts5.py` lines 45 & 97 (`== 27`, `== 27 * 3`) | **NONE** (A2) / **2 edits** (A1) | Under recommended Option A2 (`provisional_rates` table), `material_rates_v2` stays at `27` rows (`27 * 3` FTS rows). Under Option A1, lines 45 & 97 update to `31` and `31 * 3`. |
| `tests/test_cad_fidelity.py::test_dimension_scale_auto_normalize_and_conflict` | **NONE** | Tests `N=2` agreeing (`[0.001, 0.001]`) and `N=2` conflicting (`[1.0, 2.0]`) — both preserved identically. |
| `tests/test_cad_fidelity.py::test_paddlex_compat_shims_and_no_repeated_reinit` & `test_tiled_ocr_slicing_dedupe_and_pdf_anchors` | **NONE** | Keep `_install_paddlex_compat_shims`, `_patch_paddlex_predictor_option`, `_slice_image_tiles`, `_dedupe_ocr_lines` exported in `intake_chain.py`. |
| `tests/test_partition_and_diff_retry.py::test_diff_only_retry_patches_only_2_of_40_items` | **NONE** | `2 <= 12` failing items keeps single chunk named `REPAIR-R1`. |
| `tests/test_integrity_invariants.py` | **NONE** | Non-overridden lines keep strict `INVENTORY_UNIT_MISMATCH` / `CATEGORY_MISMATCH` / `INVENTORY_QTY_MISMATCH`; `allow_rate_override=True` only relaxes checks for explicit `overridden_element_ids` (never `db_row["unit"] == item.unit`, arithmetic, fabricated ID, or duplicate billing). |
| `case_01`–`03` & `adv_01`–`15` (`0.00%` error on `case_01` `₹1,79,754.12`, `case_02` `₹484,263.15`) | **NONE** | Room walls are `>= 2.0 m` apart (never match `0.05 <= d_perp <= 0.50 m` double-line collapse); single-line wall segments are unaffected by closed-prism MRR logic. |

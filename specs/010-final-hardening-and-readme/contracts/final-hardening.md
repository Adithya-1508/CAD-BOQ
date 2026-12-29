# Contracts & Deterministic Test Vectors: Feature `010-final-hardening-and-readme`

**Feature ID:** `010-final-hardening-and-readme`  
**Milestone:** `M10`

This contract specifies exact negative and edge-case test vectors for `tests/test_final_hardening.py` before `/speckit.implement`.

---

## 1. Cross-Platform CI Path Contract (`samples/ground_truth.json`, `sample_generator.py`, `evals.py`)

| Vector | Input / Action | Expected Result |
| :--- | :--- | :--- |
| Tracked manifest POSIX paths | Load `samples/ground_truth.json` | All 20 entries have `"\\"` **absent** from `file_path` and start with `"samples/"` |
| Generator emits POSIX paths | `generate_all_samples(tmp_path, include_adversarial=True, overwrite_baseline=True)` | Every `meta["file_path"]` contains `"/"` and zero `"\\"` |
| Eval backslash normalization | Pass manifest entry with `file_path="samples\\case_01_studio.dxf"` to `evals._load_examples()` / `_run_deterministic_case()` | Normalized to `"samples/case_01_studio.dxf"` and runs cleanly without `FileNotFoundError` on Linux or Windows |

---

## 2. Override & Cache Laundering Contract (`H1`, `H2`, `H5`, `#5`, `#9`, `#10`)

### 2.1 Scoped Override Relaxation (`H1`, `validator.py`)
- Inventory: `OTH-001` (`other`, `1 nos`) + `W-001` (`wall`, `brick_wall_200mm`, `10 m2`).
- `allow_rate_override=True`, `allow_unit_override=True`, `overridden_element_ids=["OTH-001"]`.

| Sibling `W-001` Mutation | Expected `passed` | Expected Issue Code |
| :--- | :---: | :--- |
| `unit_rate=1350.0` (DB is `1450.0`) | `False` | `RATE_DRIFT` on `W-001` |
| `category="door"` (DB is `"wall"`) | `False` | `CATEGORY_MISMATCH` on `W-001` |
| `rate_code="PROV-MISC-M2"` (provisional on non-overridden line) | `False` | `RATE_CODE_NOT_FOUND` on `W-001` |
| Valid `W-001` + `OTH-001` overridden to `PROV-MISC-NOS` | `True` | Zero errors |

### 2.2 Assembly Child Coverage Integrity (`H2`, `validator.py`)
- Inventory: `W-001` (`wall`, `10 m2`) + `RM-001` (`room`, `24 m2`).

| Assembly Child Mutation | Expected `passed` | Expected Issue Code(s) |
| :--- | :---: | :--- |
| `parent_element_id="W-001"`, `element_id="RM-001"` | `False` | `ASSEMBLY_CHILD_ID_INVALID` AND `ELEMENT_MISSING` for real `RM-001` |
| `parent_element_id="W-001"`, `element_id="CHILD-1"` | `False` | `ASSEMBLY_CHILD_ID_INVALID` |

### 2.3 Override Labeling, Retry Isolation, Selective Unresolved & Cache Key (`H5`, `#5`, `#9`, `#10`)
- Override-validated BOQ (`override_items` resumes and passes validation) → `final_status == "approved_with_override"` and `SELECT COUNT(*) FROM run_cache == 0` (per `C1` Option A).
- Failed override routing back to `_run_boq_estimator_node` → `override_validation_pending` is `False` and `overridden_element_ids == []` (no leak into retry loop).
- Partial override resolving `"CH-001"` out of `unresolved_elements=["CH-001", "CH-002"]` → `"CH-002"` remains in `unresolved_elements`.
- `state_store.ENGINE_CODE_VERSION == "010.0"`.
- `compute_cache_key(..., partition_max_items=12) != compute_cache_key(..., partition_max_items=6)`.

### 2.4 Per-Line GST Math & `category_slab` `tax_pct` (`C2`)
- Tampered `item.gst_amount` (`+0.50`, exceeding `0.02` tol vs `round(total_price * (1 + cont_pct/100) * gst_pct/100, 2)`) → `MATH_LINE_GST_MISMATCH`.
- `category_slab` mode (`IN-MUM-PREM-2026`) with tampered `boq.tax_pct` (`+1.0%`) → `GST_PCT_MISMATCH`.

---

## 3. Intake Undercount, Scale & Opening Guards Contract (`H3`, `H4`, `H7`, `H8`, `#3`, `#7`)

### 3.1 Empty PDF Guard (`H8`)
- `RawCADInventory(file_path="blank.pdf", drawing_type="pdf_vector", units_detected="m", elements=[])` + empty `BOQEstimate(items=[])` → `passed=False`, `NO_ELEMENTS_REVIEW`.
- Same for `drawing_type="pdf_raster"`.
- `units_detected="unknown"` with `elements=[]` → keeps `SCALE_UNKNOWN_REVIEW`.

### 3.2 Double-Line Wall Collapse Guard (`H3`, `C3`)
| Wall Geometry | Input Total Length | Expected Output Length | Expected Warning |
| :--- | :---: | :---: | :--- |
| 3 parallel lines at `y = 0.0, 0.2, 0.4` (`5 m` each) | `15.0 m` | `15.0 m` (NOT `5.0 m`) | `WALL_COLLAPSE_REVIEW` |
| 2 distinct walls `0.30 m` apart (`5 m` each) | `10.0 m` | `10.0 m` (NOT `5.0 m`) | none |
| 1 continuous `10 m` outer face + 2 segmented `4 m` inner faces at `0.1524 m` (`02_architectural_example-imperial.dwg` pattern) | `18.0 m` | `10.0 m` (zero chaining collapse) | `DOUBLE_LINE_WALLS_MERGED` |

### 3.3 Legacy `POLYLINE` & Dropped Entities (`H4`)
- DXF with legacy `POLYLINE` on `A-WALL-BRK` (`6 m` open or closed prism) → extracted into wall element (`quantity ≈ 18.0 m2`).
- DXF with `CIRCLE` (`r=1.0`) and `ELLIPSE` on `A-WALL-BRK` → warning contains `UNSUPPORTED_WALL_ENTITIES_DROPPED`, `CIRCLE=1`, `ELLIPSE=1`, and `A-WALL-BRK`.

### 3.4 Opening Dimensions Cliff & Bounds (`H7`)
| Input `raw_val` | `scale_hint` | Expected `_dim_to_meters` |
| :--- | :---: | :---: |
| `"90"` | `1.0` | `0.90` |
| `"20"` | `1.0` | `None` (NOT `20.0`) |
| `"21"` | `1.0` | `None` (NOT `0.021`) |
| `"36"` | `0.0254` | `0.9144` (`±1e-4`) |
| `"90cm"` | `1.0` | `0.90` |
| `"900mm"` | `1.0` | `0.90` |
| `"3'-0\""` | `1.0` | `0.9144` (`±1e-4`) |

- Door `INSERT` with ATTRIB `WIDTH="20"`, `WIDTH="21"`, or `WIDTH="50m"` → emits `OPENING_DIM_OUT_OF_BOUNDS` warning and falls back to default `0.90 m` width (stays within `[0.3, 6.0] m`).

### 3.5 Strict PDF Units, LLM Lock, Char Budget & `DIMENSION` Consensus (`#3`, `#7`)
| Check | Input | Expected Result |
| :--- | :--- | :--- |
| Area label rejected | `_detect_pdf_units_strict("AREA 45 M2")` | `"unknown"` |
| Superscript area rejected | `_detect_pdf_units_strict("45 m²")` | `"unknown"` |
| Explicit linear unit accepted | `_detect_pdf_units_strict("UNITS: METERS")` | `"m"` |
| LLM cannot flip `scale_verified` | Payload has `scale_verified=False, units_detected="unknown"`; mock LLM returns `scale_verified=True, units_detected="m"` | Output keeps `scale_verified=False, units_detected="unknown"` |
| LLM cannot relabel units | Payload has `units_detected="mm", scale_factor_to_m=0.001`; mock LLM returns `units_detected="m"` | Output keeps `units_detected="mm"` |
| Full `8000`-char PDF text budget | `6000`-char `pdf_text` with `pdf_text_char_budget=8000` | Prompt JSON sent to LLM retains full `6000` chars (NOT truncated at `4000`) |
| Single `DIMENSION` on `$INSUNITS=0` | 1 linear dim `6000mm` over `6000` units | `units_detected="unknown"`, `scale_verified=False`, warning `SCALE_PROVISIONAL_SINGLE_DIM` |
| Single disagreeing `DIMENSION` on `$INSUNITS=6` | 1 linear dim `6000mm` over `6000` units (`ratio=0.001` vs header `1.0`) | `units_detected="unknown"`, `scale_verified=False`, warning `SCALE_PROVISIONAL_SINGLE_DIM` |
| Radial/diameter/angular dims ignored | `R3000`, `Ø1200`, `%%c1200`, `45°`, `45%%d`, plus `dimtype=3`/`dimtype=4` | Ignored completely; do NOT override or verify scale |
| Unlabeled `3000` on metre drawing | `$INSUNITS=6`, `text="3000"` over `3` units | Does NOT silently rescale by `1000×` |

---

## 4. Security, Export, Worker Timeout & Fallback Honesty Contract (`H6`, `H9`, `#12`–`#15`)

| Check | Test Vector | Expected Result |
| :--- | :--- | :--- |
| CSV & XLSX formula injection (`H9`) | `=HYPERLINK("http://x","y")`, `+CMD`, `\t=SUM(1,2)`, `\r-2+3`, `@SUM(1,2)` | All prefixed with `'` in **both** `.csv` and `.xlsx`; numeric columns stay numeric |
| UI `BOQ_API_KEY` support (`H9`) | Static inspection of `static/app.js` | Contains `sessionStorage`, `X-API-Key`, `401`, Blob download handling; zero `innerHTML`/`outerHTML`/`insertAdjacentHTML`; zero `http://`/`https://` |
| UTF-8 BOM DXF upload (`#13`) | `b"\xef\xbb\xbf0\r\nSECTION\r\n2\r\nHEADER\r\n0\r\nEOF\r\n"` as `bom.dxf` | Passes `_validate_upload_magic()` (no `HTTP 400`) |
| `>255`-byte upload filename (`#13`) | `("a" * 300) + ".dxf"` with valid DXF header | Saved filename length `< 120` with 16-hex random prefix; zero `HTTP 500` |
| DWG failure temp cleanup (`#13`) | Mock `convert_dwg_to_dxf_cpu` raising `DWGConversionError` | Uploaded `.dwg` file and `conv_*` temp directory deleted before returning `HTTP 422` |
| Bad env parsing (`#15`) | `MAX_VRAM_MB_WARN="abc"`, `JOB_TIMEOUT_SECONDS="oops"` | `safe_env_int` / `safe_env_float` return defaults (`3584` / `600.0`) without crashing |
| Future before cleanup (`#15`) | Mock `flush_cuda_cache` raising `RuntimeError` | `item.future` is already resolved before cleanup runs |
| Timeout zombie-thread lock (`H6`) | Blocking `run_blocking` job exceeds `JOB_TIMEOUT_SECONDS=0.15` while holding a `threading.Event` gate | Job 1 returns `failed` (`JobTimeoutError`) promptly; Job 2 does **not** begin executing and duplicate resume returns `HTTP 409` until the event gate releases and the worker thread's `finally:` runs |
| Bridge substitution honesty (`#12`, `C4`) | LLM returns wrong-unit/invalid `rate_code` (or omits element) rescued by FTS5 top-1 | `bridge_substitutions` populated AND `agent_fallback_used is True` |
| Ambiguity propagation (`#14`) | Ambiguous tie or empty-subtype lookup via `find_best_rate()` | `"AMBIGUOUS_RATE_MATCH"` appears in `boq.assumptions` AND `ValidationReport.issues` (`severity="warning"`) |

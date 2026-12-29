# Contracts & Deterministic Test Vectors: Real-World Intake & Hardening

**Feature ID:** `008-real-world-parser-fixes`  
**Milestone:** `M8`

This contract defines exact algorithmic rules, thresholds, and deterministic input→output test vectors for `tests/test_real_world_hardening.py` prior to `/speckit.implement`.

---

## 1. Subprocess-Isolated `PaddleOCR` Contract (`ocr_worker.py`, `intake_chain.py`)

- **Command:** `[sys.executable, str(Path(__file__).resolve().parent / "ocr_worker.py")]`
- **Env overrides:** `CUDA_VISIBLE_DEVICES=""`, `FLAGS_use_mkldnn="0"`, `PADDLE_PDX_DISABLE_MODEL_SOURCE_CHECK="True"`, `PYTHONIOENCODING="utf-8"`.
- **Timeout:** `int(os.getenv("OCR_SUBPROCESS_TIMEOUT_SEC", "90"))` seconds.
- **Image cap:** `int(os.getenv("OCR_MAX_IMAGE_DIM", "2400"))` px (if `max(w, h) > max_dim`, downscale proportionally with `LANCZOS` before tiling).
- **Failure contract (parent process MUST stay alive):**
  | Mocked Subprocess Outcome | Expected `_run_tiled_paddleocr_cpu` Result | Expected Downstream Status |
  | :--- | :--- | :--- |
  | `CompletedProcess(returncode=1, stdout="", stderr="segfault")` | `lines=[]`, warning contains `OCR_SUBPROCESS_CRASHED` | Raster sheet keeps `units_detected="unknown"` → `SCALE_UNKNOWN_REVIEW` HITL |
  | `subprocess.TimeoutExpired(cmd=..., timeout=90)` | `lines=[]`, warning contains `OCR_SUBPROCESS_TIMEOUT` | Raster sheet keeps `units_detected="unknown"` → `SCALE_UNKNOWN_REVIEW` HITL |
  | `CompletedProcess(returncode=0, stdout="not-json")` | `lines=[]`, warning contains `OCR_SUBPROCESS_CRASHED` | Non-fatal warning; parent stays healthy |
  | `CompletedProcess(returncode=0, stdout='{"lines":["SCALE 1:100"],"warnings":[]}')` | `lines=["SCALE 1:100"]`, `warnings=[]` | Processed normally |

---

## 2. PDF Text Budget, `SCALE 1:N` & Strict Metric Unit Contract

- **Text budget:** `PDF_TEXT_CHAR_BUDGET` (default `8000` chars). `07_bit_mesra_brickwork_2pages.pdf` (`5,055` chars) MUST retain all `5,055` chars (no `2,500`-char truncation).
- **`SCALE 1:N` regex:** `r"\bSCALE\s*[:=]?\s*1\s*:\s*(\d{2,4})\b"` (`re.IGNORECASE`):
  - Locked `C1` (PDF point → real-world meter): `scale_factor_to_m = round((0.0254 / 72.0) * N, 6)` (`1:100 → 0.035278`).
  - Sets `scale_source = "pdf_scale_annotation"` and appends candidate to `candidate_scale_ratios`.
- **Strict unit detection test vectors:**
  | Input PDF / OCR Text | Expected `units_detected` | Expected `scale_verified` |
  | :--- | :---: | :---: |
  | `"Room M2"` | `"unknown"` | `False` |
  | `"Grade M20 concrete mix"` | `"unknown"` | `False` |
  | `"UNITS: METERS"` | `"m"` | `True` |
  | `"ALL DIMENSIONS IN MM"` | `"mm"` | `True` |
  | `"Brick wall area: 60 m2"` | `"m"` | `True` |
  | `"SCALE 1:100 — UNSCALED"` | `"unknown"` | `False` |

---

## 3. `DIMENSION` Parsing & Consensus Scale Verification Contract

### 3.1 `_parse_dim_text_to_meters(text, default_unit_ratio)` Test Vectors
| Raw `DIMENSION` Text | `default_unit_ratio` | Expected Return (m) | Rule |
| :--- | :---: | :---: | :--- |
| `"10'-6\""` | `1.0` | `3.2004` | `(10 * 12 + 6) * 0.0254 = 3.2004` |
| `"50'-0\""` | `1.0` | `15.24` | `50 * 0.3048` |
| `"10'-6 1/2\""` | `1.0` | `3.2131` | `(10 * 12 + 6.5) * 0.0254` |
| `"12,500 mm"` | `1.0` | `12.5` | Strip thousands comma before float parse |
| `"6000mm"` | `1.0` | `6.0` | Explicit `mm` suffix |
| `"4.5 m"` | `1.0` | `4.5` | Explicit `m` suffix |
| `"2 x 3000mm"` | `1.0` | `None` | Count/multiplier callout skipped |
| `"4x900mm"` | `1.0` | `None` | Count/multiplier callout skipped |
| `"Wall2=bldWALL"` | `0.0254` | `None` | Parametric equation skipped |
| `"iWALL2=iWALL1"` | `0.0254` | `None` | Parametric equation skipped |
| `"bldWALL=6\""` | `0.0254` | `None` | Locked `C2`: skip all `=` parametric expressions |
| `"<>"` | `1.0` | `None` | Empty template text skipped (scale header/consensus applies) |
| `"\A1;3,600 mm"` | `1.0` | `3.6` | Strip DXF `\A1;` prefix + comma |

### 3.2 `DIMLFAC` & Consensus Median Rule
- Geometric span: `geom_span = raw_span * abs(dimlfac)` when `dimlfac != 0` (entity override `dimlfac`, else DXF header `$DIMLFAC`, default `1.0`).
- **Consensus rules:**
  | `dim_ratios` | `header_units` | Expected Output |
  | :--- | :---: | :--- |
  | `[0.001, 0.001]` (`N=2`) | `"m"` | `units="mm"`, `scale=0.001`, `verified=True`, `SCALE_AUTO_NORMALIZED` |
  | `[1.0, 2.0]` (`N=2`) | `"m"` | `units="unknown"`, `verified=False`, `SCALE_CONFLICT` |
  | `[0.0254, 0.0254, 0.0254, 0.0254, 0.3333]` (`N=5`, `80% >= 60%`) | `"in"` | `units="in"`, `scale=0.0254`, `verified=True`, `SCALE_DIM_OUTLIERS_IGNORED` (1 outlier) |
  | `[0.001, 0.001, 1.0, 1.0]` (`N=4`, `50% < 60%`) | `"m"` | `units="unknown"`, `verified=False`, `SCALE_CONFLICT` |
  | `[]` (`N=0`) | `"unknown"` (unset/unmapped `$INSUNITS`) | `units="unknown"`, `verified=False` → `SCALE_UNKNOWN_REVIEW` |

---

## 4. Real-World DXF Geometry, Double-Line Collapse, `ARC`/Bulge & Layers Contract

### 4.1 Parallel Double-Line Wall Collapsing (`_collapse_double_line_walls`)
- Two wall segments `A`, `B` (same layer/subtype) qualify as a double-line wall pair **iff ALL hold**:
  1. Acute angle between direction vectors `<= 3.0°`.
  2. Perpendicular centerline distance `0.05 m <= d_perp <= 0.50 m`.
  3. Projected longitudinal overlap `L_ov >= max(0.30 m, 0.50 * min(len_A, len_B))`.
- Replacement: emit **one** centerline segment across the overlapped span `[t_start, t_end]` at the midpoint normal offset; retain any non-overlapping overhang segment longer than `0.05 m`. Log `DOUBLE_LINE_WALLS_MERGED`.
- **Test vectors:**
  - Two `5.0 m` horizontal walls at `y=0.0` and `y=0.20` → collapsed to **one** `5.0 m` segment (`15.0 m²` at `3.0 m` height, NOT `30.0 m²`).
  - Two `5.0 m` parallel room walls at `y=0.0` and `y=4.0` (`d_perp=4.0 > 0.50`) → **unchanged** (`10.0 m` total).
  - Offset pair: `A: (0,0)-(6,0)` and `B: (1,0.2)-(5,0.2)` → centerline `(1,0.1)-(5,0.1)` (`4.0 m`) + overhangs `(0,0)-(1,0)` (`1.0 m`) and `(5,0)-(6,0)` (`1.0 m`) = `6.0 m` total (NOT `10.0 m`).

### 4.2 Closed `LWPOLYLINE` Wall Prism MRR Rule
- For a closed `LWPOLYLINE` on a wall layer (excluding `*-PATT` hatches), compute `Polygon(pts).minimum_rotated_rectangle` side lengths `(w_min, l_max)`:
  - If `0.05 m <= w_min <= 0.60 m`: emit **one centerline segment** of length `l_max` (`5.0 m × 0.30 m` → `5.0 m`, NOT `10.6 m`).
  - If `w_min > 0.60 m`: emit outer boundary segments (room-enclosing wall loop).

### 4.3 `ARC` & `LWPOLYLINE` Bulge Exact Length Formulas
- **`ARC`:** `Δθ = (end_angle - start_angle) % 360` (degrees; if `Δθ == 0` full circle `360°`); `L = radius * math.radians(Δθ)`.
  - Vector: `radius=2.0 m, start=0°, end=90°` → `3.1416 m`.
- **`LWPOLYLINE` bulge `b != 0` between `p1`, `p2`:** chord `c = hypot(p2-p1)`; `θ = 4.0 * math.atan(abs(b))`; `L = c * θ / (2.0 * math.sin(θ / 2.0))`.
  - Vector: `p1=(0,0), p2=(4,0), bulge=1.0` (semicircle, `r=2.0 m`) → `6.2832 m`.

### 4.4 Exclusions & Multilingual Layer Keywords
- **Excluded geometry layers:** any layer containing `-PATT`, `_PATT`, `ANNO`, `TTLB`, `NPLT`, or equal to `DEFPOINTS`.
- **Multilingual built-in keywords** (strictly below firm alias precedence in `boq_state.db`):
  | Trade Category | Added Keywords (case-insensitive substring) |
  | :--- | :--- |
  | `wall` | `PAREDE`, `PAREDES`, `MURO`, `MUROS`, `A-WALL` |
  | `room` / `flooring` | `PISO`, `PISOS`, `APISO`, `SUELO`, `A-AREA-IDEN` *(text fallback only)* |
  | `ceiling` | `ATETO`, `TETO`, `TECHO`, `FORRO` |
  | `door` | `ABERTURA`, `ABERTURAS`, `PUERTA`, `PORTA`, `A-DOOR` *(swing arc fallback)* |
  | `window` | `JANELA`, `VENTANA`, `A-GLAZ` |

---

## 5. Partitioned `REPAIR-R*`, Block Caps & Cover-Sheet Contract

- **Diff repair chunking:** `chunk_sz = max(1, int(partition_max_items))` (default `12`).
  - `len(failing_elements) <= chunk_sz` → single call `REPAIR-R{retry_count}`.
  - `len(failing_elements) > chunk_sz` → `ceil(N / chunk_sz)` sequential calls `REPAIR-R{retry_count}-P01`, `-P02`, ...; e.g., `62` failing items → `6` chunks (`12,12,12,12,12,2`); `104` failing items → `9` chunks (`12×8 + 8`).
- **Caps:** `MAX_EXPANDED_ENTITIES=5000`, `MAX_EXTRACTED_ELEMENTS=250`. Skip `*D*`/`*X*` internal anonymous blocks; aggregate unclassifiable `*`/`A$C*` leaf blocks per layer under `anonymous_cad_block` (`C5` locked).
- **Zero-geometry DXF:** `drawing_type == "dxf"` and `len(cpu_elements) == 0` → skip `qwen2.5:3b`, emit `NO_ARCHITECTURAL_ELEMENTS`, validator emits non-retryable `NO_ELEMENTS_REVIEW` (`C4` locked, when `units_detected != "unknown"`).

---

## 6. HITL Unit Override Validator Scoping Matrix

| Validator Check | Normal Run (`allow_rate_override=False`) | Override Element (`el_id in overridden_element_ids`, `allow_rate_override=True`, `allow_unit_override=True`) |
| :--- | :---: | :---: |
| Exact line & total math | STRICT | STRICT |
| `db_row` exists & `db_row["unit"] == item.unit` | STRICT | STRICT |
| `ELEMENT_FABRICATED` / `DUPLICATE_ELEMENT_BILLING` | STRICT | STRICT |
| `CURRENCY_MISMATCH` | STRICT | STRICT |
| `RATE_DRIFT` / `CATEGORY_MISMATCH` (vs. `db_row`) | STRICT | Relaxed |
| `INVENTORY_UNIT_MISMATCH` / `CATEGORY_MISMATCH` / `INVENTORY_QTY_MISMATCH` (vs. `src_el`) | STRICT | Relaxed |

---

## 7. SVG Payload Cap Contract (`overlay_renderer.py`)

- Target ceiling: **`MAX_SVG_BYTES = 122_880` (`120 KiB`)**.
- Stage 1: prune `HATCH`/`*-PATT`/`TEXT`/`MTEXT`/`ANNO` when DXF entities `> 250` + round coordinates to 1 decimal.
- Stage 2: keep top `<= 600` trade-priority vector primitives (`LINE`, `LWPOLYLINE`, `ARC`, `CIRCLE`).
- Stage 3: compact bounding-box wireframe fallback + full `BOQ-###` badges & dark legend panel.
- Guarantee: valid XML (`ET.fromstring`), `len(svg.encode("utf-8")) <= 122_880`, all `data-boq-tag="BOQ-###"` badges preserved, `SVG_SIMPLIFIED` warning emitted when Stage 2 or 3 activates.

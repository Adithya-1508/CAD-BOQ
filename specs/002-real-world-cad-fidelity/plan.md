# Implementation Plan: Real-World CAD Fidelity & Geometry Cleanup

**Feature ID:** `002-real-world-cad-fidelity`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [intake-and-upload.md](./contracts/intake-and-upload.md)

---

## Summary

Harden `intake_chain.py` with CPU-only real-world CAD preprocessing: a pluggable `.dwg → .dxf` CLI adapter, `shapely` endpoint snapping/polygonization and opening-area deductions (preserving gross masonry quantities for baseline compatibility), `$INSUNITS` vs. `DIMENSION` scale reconciliation, DXF `INSERT` `ATTRIB` and `TABLE` schedule extraction, and overlapping high-DPI tiled CPU `PaddleOCR` with deterministic architectural anchor scale proposals.

---

## Constitution Check

| Article | Status | Evidence / Design Control |
| :--- | :--- | :--- |
| **I — Deterministic First, AI Second** | PASS | All `.dwg` conversion, `shapely` snapping/polygonization, opening deduction math, `DIMENSION` ratio checks, `ATTRIB`/`TABLE` parsing, tile slicing, and scale-bar/door-arc heuristics are 100% deterministic CPU Python. |
| **II — Strict Schema Enforcement** | PASS | All new fields (`ScaleCandidate`, `ScheduleEntry`, `gross_area_m2`, `opening_deduction_m2`, `net_area_m2`, `candidate_scale_ratios`, `schedule_entries`) use Pydantic v2 (`extra="forbid"`) in `schemas.py`. |
| **III — Single-Model 4 GB VRAM Ceiling** | PASS | Zero LLM changes; `qwen2.5:3b` remains the single loaded model via `gpu_guard.py`. |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector Path** | PASS | `shapely==2.2.0` is pure CPU (already installed). `PaddleOCR` remains strictly `device="cpu"` on tiled crops. No eager `torch` import. |
| **V — Dual Validator Gate & Fail-Fast HITL** | PASS | Conflicting/missing scale attaches `candidate_scale_ratios` and sets `units_detected="unknown"`, triggering immediate `SCALE_UNKNOWN_REVIEW` fail-fast HITL pause. |
| **VI — Brownfield Preservation & 5-Layer Separation** | PASS | Keeps `intake_chain` LCEL runnable compatible with LangServe `/parse/playground` & `/parse/invoke`. Tracks `gross_area_m2` and `net_area_m2` separately so `case_01`/`case_02` baseline masonry (`60 m2`, `147 m2`) keeps `0.00%` error. |

---

## Dependencies (Windows Python 3.11.6, CPU-Only)

- **Python packages:**
  - `shapely==2.2.0` — **already installed** in `requirements.lock.txt` (verified via `importlib.util.find_spec("shapely") == True`).
  - `ezdxf==1.4.5`, `pymupdf==2.1`, `paddleocr==3.1.1`, `pillow==13.0.0` — **already installed**.
  - **No new pip packages required.**
- **Optional external host CLI binaries (CPU-only, not auto-installed):**
  - **ODA File Converter** (`ODAFileConverter.exe`) — primary adapter (recommended for R2018+ `.dwg`)
  - **LibreCAD CLI** (`librecad.exe` / `dwg2dxf`) — fallback adapter
  - Verified on this host: neither is currently installed; adapter cleanly returns `DWG_CONVERTER_MISSING`.

---

## Module-by-Module Changes

### 1. `schemas.py`
- Add `ScaleCandidate` (`source`, `ratio_to_m`, `confidence`, `evidence`).
- Add `ScheduleEntry` (`tag`, `category`, `width_m`, `height_m`, `area_m2`, `subtype`, `raw_attrs`).
- Add optional fields to `ExtractedElement`: `gross_area_m2: float | None = None`, `opening_deduction_m2: float = 0.0`, `net_area_m2: float | None = None`, `width_m: float | None = None`, `height_m: float | None = None`, `schedule_tag: str | None = None`.
- Add optional fields to `RawCADInventory`: `scale_verified: bool = False`, `scale_source: str = "header"`, `candidate_scale_ratios: list[ScaleCandidate] = []`, `schedule_entries: list[ScheduleEntry] = []`, `deduction_policy: str = "separate_net_for_finishes"`.
- Add optional fields to `IntakeRequest`: `snap_tolerance_mm: float = 3.0`, `deduct_openings_from_walls: bool = False` (baseline-safe default), `ocr_tile_dpi: int = 250`.

### 2. `intake_chain.py`
- **`.dwg` Conversion Adapter (`convert_dwg_to_dxf_cpu`):**
  - Checks `DWG_CONVERTER_PATH` env var, then `shutil.which("ODAFileConverter")` / standard Windows `Program Files\ODA` paths, then `librecad` / `dwg2dxf`.
  - Runs with `subprocess.run(..., timeout=30, check=True)` into a temp directory; raises custom `DWGConversionError(code="DWG_CONVERTER_MISSING" | "DWG_CONVERSION_FAILED", message=...)`.
  - Cleans up temp `.dxf` in `finally` after parsing.
- **CPU `shapely` Geometry Cleanup (`_cleanup_and_polygonize_walls`):**
  - Snaps wall endpoints within `snap_tolerance_mm * 0.001` meters (using `shapely.ops.snap` / union-find grid bucketing on endpoints).
  - Applies `shapely.ops.polygonize()` on wall segments when explicit closed `A-ROOM` polylines are absent or incomplete; repairs invalid rings via `shapely.make_valid()`.
  - Tracks per-wall `gross_area_m2`, associates nearby door/window inserts (distance ≤ `0.5 m` from segment), applies **IS 1200 `< 0.5 m²` rule** (ignoring openings `< 0.5 m²` and deducting openings `≥ 0.5 m²` into `opening_deduction_m2`), and stores `net_area_m2 = max(0.0, gross_area_m2 - opening_deduction_m2)` (warning if clamped).
  - Keeps `ExtractedElement.quantity = gross_area_m2` by default for masonry compatibility (`case_01`/`case_02` at `0.00%` error) unless `deduct_openings_from_walls=True`; exposes `net_area_m2` for plastering/painting items.
  - Processes PDF pages sequentially up to `MAX_PDF_PAGES` (default **`10`**, env-configurable).
- **Scale & Unit Cross-Verification (`_verify_dxf_scale`):**
  - Inspects `DIMENSION` entities (reading explicit override `text` or `get_measurement()`), extracts numeric values + embedded unit tokens (`mm`, `cm`, `m`, `'`, `"`), compares to geometric span between `defpoint2` and `defpoint3`.
  - If ≥ 2 valid `DIMENSION` entities agree within `±5%` on a ratio differing from `$INSUNITS`, auto-normalizes `scale_factor_to_m` and appends warning `SCALE_AUTO_NORMALIZED`.
  - If ratios diverge > `5%`, sets `units_detected="unknown"`, populates `candidate_scale_ratios`, and flags `SCALE_UNKNOWN_REVIEW`.
- **Schedule Extraction (`_extract_dxf_schedules`):**
  - Parses `INSERT` `attribs` (e.g., `TAG`, `WIDTH`, `HEIGHT`, `TYPE`, `SPEC`) and `TABLE` rows (via `ezdxf` virtual entities / cell text fallback).
  - Produces `ScheduleEntry` records and enriches matching door/window elements with real `width_m`, `height_m`, `area_m2`, and `subtype`.
- **Tiled High-DPI CPU `PaddleOCR` (`_run_tiled_paddleocr_cpu`):**
  - Renders raster PDF pages at `ocr_tile_dpi` (default `250`, capped safely per tile pixel budget), slices into overlapping `2×2` grid (`15%` overlap), runs `PaddleOCR(device="cpu")` sequentially per tile, releases each tile array immediately, and deduplicates lines by normalized text + bounding-box IoU/proximity.
- **Architectural Anchor Scale Detection (`_detect_pdf_scale_anchors`):**
  - Vector PDF drawings / rasterized Hough-free geometric scan (using `pymupdf` drawings or `cv2` CPU arc/line detection — `opencv-python` is already installed in `requirements.lock.txt`): detects printed graphic scale bars (`0  1  2  5 m`) and quarter-circle `90°` door-swing arcs (proposing `0.9 m / radius_px` candidate ratios with confidence tags) and attaches `ScaleCandidate` entries to `RawCADInventory`.

### 3. `server.py`
- Update `POST /generate-boq/upload` to accept `.dwg` in addition to `.dxf` and `.pdf` (`allowed = {".dxf", ".pdf", ".dwg"}`).
- Map `DWGConversionError` to structured `HTTP 422` JSON response (`{"error_code": ..., "detail": ..., "install_hint": ...}`).

---

## Risks & Rollback

| Risk | Mitigation |
| :--- | :--- |
| Opening deduction breaks `case_01`/`case_02` baseline (`60 m2`, `147 m2`) | Keep `deduct_openings_from_walls=False` default; track `gross_area_m2` and `net_area_m2` side by side |
| Snapping collapses legitimate short wall stubs (`< 5 mm`) | Restrict default snap tolerance to `3 mm` (`0.003 m`) and guard minimum segment length (`> 0.02 m`) |
| `PaddleOCR` CPU runtime rises on dense multi-page scans | Trigger tiling **only** for `pdf_raster` pages (never vector PDFs), process sequentially, reuse cached `PaddleOCR(device="cpu")` instance inside worker |
| `ODAFileConverter` absent on Windows dev machines | Clear `DWG_CONVERTER_MISSING` `HTTP 422` response + subprocess-mocked unit tests |

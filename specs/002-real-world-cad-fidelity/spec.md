# Feature Specification: Real-World CAD Fidelity & Geometry Cleanup

**Feature ID:** `002-real-world-cad-fidelity`  
**Priority:** `P1`  
**Status:** Draft (Planning Only)  
**Target Modules:** `intake_chain.py`, `schemas.py`, `server.py`

---

## Overview & User Value

Real-world architectural submissions arrive as proprietary `.dwg` files, imperfect `.dxf` drafts with tiny drafting gaps (`2–5 mm`), unclosed room boundaries, conflicting unit headers, block attributes carrying door/window schedule heights, and dense scanned PDF sheets where low-DPI whole-page OCR drops small dimension labels. This feature upgrades the intake layer to handle messy real-world drawings **deterministically on CPU**, accurately reconcile scale and deductions, and surface candidate scale ratios for human confirmation whenever ambiguity remains — without altering verified baseline totals on `case_01_studio.dxf` or `case_02_2bhk.dxf`.

---

## User Scenarios & Testing

### User Story 1 — `.dwg` Pre-Conversion Upload Support (Priority: P1)
As a site engineer receiving `.dwg` files directly from architects, I want to upload `.dwg` files to the estimation service and have them converted automatically to `.dxf` on CPU when a supported converter is installed — or receive a clear actionable error if no converter binary is available — so that proprietary drawings work seamlessly without manual pre-conversion or silent crashes.

**Acceptance Scenarios:**
1. **Given** a supported `.dwg` converter binary (ODA File Converter or LibreCAD CLI) is installed and configured, **When** a user uploads `floorplan.dwg`, **Then** the file converts cleanly to a temporary `.dxf` on CPU, runs through normal DXF extraction, and removes temporary conversion artifacts afterward.
2. **Given** no `.dwg` converter binary is available on the host, **When** a user uploads `floorplan.dwg`, **Then** the API returns a structured client error explaining the missing converter binary and supported installation paths (HTTP `422` / `DWG_CONVERTER_MISSING`) instead of crashing with an unhandled subprocess error.

### User Story 2 — Geometry Snapping, Room Polygonization & Opening Deductions (Priority: P1)
As a Quantity Surveyor auditing imperfect CAD drawings, I want near-coincident wall endpoints (`2–5 mm` gaps) snapped cleanly, unclosed room boundaries closed into measurable room polygons, and door/window opening areas tracked and deducted for plastering/painting surfaces, so that takeoff quantities reflect real net finish areas rather than drafting noise.

**Acceptance Scenarios:**
1. **Given** a room enclosed by 4 wall segments with `3 mm` corner gaps, **When** geometry cleanup runs, **Then** endpoints snap within the configured tolerance (`2–5 mm`), producing a closed room polygon whose computed area matches the true geometric area within `±0.5%`.
2. **Given** a wall with 1 door (`0.9 m × 2.1 m = 1.89 m²`) and 1 window (`1.2 m × 1.2 m = 1.44 m²`), **When** opening reconciliation runs, **Then** the extracted element records `gross_area_m2`, `opening_deduction_m2`, and `net_area_m2` transparently for downstream plastering/painting calculations.
3. **Given** existing baseline drawings `case_01_studio.dxf` and `case_02_2bhk.dxf`, **When** baseline masonry estimation runs, **Then** gross masonry totals continue matching baseline ground truth with **`0.00%` error** (`179,754.12 INR` and `484,263.15 INR`).

### User Story 3 — Scale & Unit Cross-Verification (Priority: P1)
As a Lead Estimator, I want drawing header units (`$INSUNITS`) cross-checked against actual annotated dimension strings and measured geometric lengths, so that mis-scaled CAD exports (e.g., millimeter drawings labeled as meters) are caught automatically or escalated immediately for human confirmation with concrete candidate scale ratios.

**Acceptance Scenarios:**
1. **Given** a DXF whose header claims meters (`$INSUNITS=6`) but whose `DIMENSION` entity says `"6000"` across a geometric span of `6000.0`, **When** scale verification runs across all consistent dimension entities, **Then** the detected ratio (`0.001`, i.e., `mm → m`) is auto-normalized deterministically with a warning recorded.
2. **Given** conflicting or inconsistent dimension-to-geometry ratios (spread > `5%`) or zero reliable annotations on an unscaled draft, **When** verification runs, **Then** `units_detected` is set to `"unknown"`, candidate scale ratios are attached to the inventory payload, and the workflow escalates immediately to `human_approval` (`SCALE_UNKNOWN_REVIEW`) without wasting retries.

### User Story 4 — Door/Window Schedule Attributes & Tables (Priority: P2)
As a CAD Estimator, I want opening heights, widths, and material specs read directly from block attributes (`ATTRIB`) and DXF schedule tables (`TABLE`), so that non-standard openings (e.g., `2400 mm` lobby doors or `1800 × 1500 mm` bay windows) use their real dimensions instead of hard-coded defaults.

**Acceptance Scenarios:**
1. **Given** a door block insert containing `ATTRIB` tags `TAG=D1`, `WIDTH=1000`, `HEIGHT=2400`, `SPEC=teak_panel`, **When** extraction runs, **Then** the resulting element carries `width_m=1.0`, `height_m=2.4`, `area_m2=2.4`, and the resolved subtype specification.
2. **Given** a DXF schedule `TABLE` mapping door tag `D2` → `0.9 m × 2.1 m flush_door`, **When** `D2` block inserts reference that tag, **Then** the schedule dimensions enrich those elements deterministically.

### User Story 5 — Tiled High-DPI OCR & Anchor-Based Scale Proposal for Scanned PDFs (Priority: P2)
As an estimator working from scanned PDF drawings, I want dense pages sliced into overlapping high-DPI tiles for CPU OCR plus deterministic detection of architectural scale anchors (e.g., standard `900 mm` door swing arcs or printed graphic scale bars), so that small dimension callouts are readable and unscaled scans propose concrete pixel-to-meter ratios for human approval.

**Acceptance Scenarios:**
1. **Given** a rasterized floorplan PDF (`case_04`-style) with fine `10–12 pt` labels, **When** tiled CPU OCR runs, **Then** overlapping tiles preserve complete text lines at boundaries (deduplicated) with `≥ 95%` recovery of dimension/room labels.
2. **Given** a scanned PDF without explicit unit metadata that contains a graphic scale bar or `900 mm` door-swing arc anchor, **When** anchor detection runs, **Then** candidate pixel-to-meter scale ratios (with anchor label and confidence) are attached to the inventory for operator confirmation during human approval.

---

## Edge Cases

- **`.dwg` conversion timeout or corrupt file:** Subprocess timeout (`30s`) cleanly kills converter and returns structured `DWG_CONVERSION_FAILED`.
- **Self-intersecting or bowtie polygons during snapping:** Geometry repair validates polygons (`buffer(0)` / `make_valid`) and logs a warning instead of crashing.
- **Rotated or mirrored door/window blocks:** Compute bounding dimensions in world coordinates (accounting for block `xscale`/`yscale` and `rotation`).
- **Over-deducted wall area (opening area ≥ gross wall area):** Clamp `net_area_m2` safely and emit an `OPENING_EXCEEDS_WALL` warning for human inspection.
- **Multi-page PDF with mixed vector and raster pages:** Classify and process each page independently (vector extraction on vector pages, tiled CPU OCR on raster pages).
- **Large scanned sheet memory spike:** Process tiles sequentially (`2×2` or `3×3` grid with `15%` overlap) and release each tile image buffer immediately after OCR.

---

## Non-Goals

- GPU-based OCR or deep learning layout segmentation models (strictly forbidden by the CPU-only OCR invariant).
- Proprietary CAD SDK licensing (uses external user-installed ODA/LibreCAD CLI only).
- Full 3D BIM (`.rvt`/`.ifc`) parsing.
- Auto-approving conflicting scale ratios without human review.

---

## Functional Requirements

- **FR-001:** Support `.dwg` ingestion via a pluggable CPU CLI converter adapter (ODA File Converter / LibreCAD) with graceful `DWG_CONVERTER_MISSING` / `DWG_CONVERSION_FAILED` errors.
- **FR-002:** Snap near-coincident DXF wall endpoints within configurable tolerance (`2–5 mm`, default `3 mm`), polygonize closed rooms on CPU, and compute `gross_area_m2`, `opening_deduction_m2`, and `net_area_m2`.
- **FR-003:** Cross-verify `$INSUNITS` against DXF `DIMENSION` text values vs. geometric span; auto-normalize consistent ratios or attach `candidate_scale_ratios` and trigger `SCALE_UNKNOWN_REVIEW`.
- **FR-004:** Parse DXF `INSERT` `ATTRIB`s and `TABLE` entities into structured door/window/room schedules and attach dimensions to matching elements.
- **FR-005:** Slice raster PDF pages into overlapping high-DPI tiles (default `250 DPI`, `2×2` grid with `15%` overlap, configurable), deduplicate overlapping OCR text deterministically, and keep OCR strictly on CPU.
- **FR-006:** Detect deterministic architectural anchors (graphic scale bar, `900 mm` door-swing quarter-arc heuristic) in raster/vector PDFs and attach `candidate_scale_ratios` for HITL review.

---

## Clarifications Needed

- `[NEEDS CLARIFICATION: Opening-deduction standard — for plastering/painting vs. brick masonry, should deductions follow IS 1200 rules (e.g., ignore openings < 0.5 m2 for masonry, deduct full face area for plaster/paint over 0.5 m2, apply jambs/soffits), or deduct 100% of every opening area strictly on plaster/paint while leaving gross masonry untouched for baseline compatibility?]`
- `[NEEDS CLARIFICATION: Default DXF snap tolerance — confirm 3 mm (0.003 m) default within the 2–5 mm band, and whether snap tolerance should be configurable via .env (SNAP_TOLERANCE_MM=3.0).]`
- `[NEEDS CLARIFICATION: Preferred .dwg converter priority when both ODA File Converter and LibreCAD CLI are installed on Windows (proposed: ODA File Converter first for best R2018+ fidelity, LibreCAD fallback).]`
- `[NEEDS CLARIFICATION: PDF page cap — current intake_chain.py caps PDF processing at 3 pages for memory safety. Should Feature 002 raise this cap (e.g., 10 pages, still strictly sequential on CPU) or keep it configurable via MAX_PDF_PAGES?]`

---

## Success Criteria

- **SC-001:** `.dwg` upload returns deterministic `HTTP 422` (`DWG_CONVERTER_MISSING`) when no converter is installed, and converts cleanly end-to-end when mocked/installed.
- **SC-002:** Unclosed synthetic room drawings with `3–5 mm` endpoint gaps polygonize to within **`±0.5%`** of true area, and opening deductions compute `net_area_m2` accurately to `±0.01 m²`.
- **SC-003:** Mis-labeled DXF scale fixtures (`$INSUNITS=6` with `mm` geometry + `DIMENSION` strings) auto-normalize with **100% accuracy**; conflicting-scale fixtures escalate immediately with candidate ratios populated.
- **SC-004:** Tiled CPU `PaddleOCR` recovers **`≥ 95%`** of labeled callouts on dense `case_04`-style raster PDFs with **`0 MiB` GPU VRAM** allocated to OCR.
- **SC-005:** `case_01_studio.dxf` and `case_02_2bhk.dxf` retain **`0.00%` baseline grand-total error** and zero eager `torch` import.

# Tasks: Real-World CAD Fidelity & Geometry Cleanup

**Feature ID:** `002-real-world-cad-fidelity`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [x] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/002-real-world-cad-fidelity/spec.md` (IS 1200 `< 0.5 m²` net plaster/paint rule + gross masonry preserved, `SNAP_TOLERANCE_MM=3.0`, ODA → LibreCAD priority, `MAX_PDF_PAGES=10`).
- [x] `T002` Verify `shapely==2.2.0` and `opencv-python` CPU imports inside `.venv` without importing `torch`.

## Phase 2: Foundational Schemas
- [x] `T003` Add `ScaleCandidate`, `ScheduleEntry`, and optional additive fields on `IntakeRequest`, `ExtractedElement`, and `RawCADInventory` in `schemas.py`.
- **Verification:** `pytest tests\test_validator_and_routing.py -v`

## Phase 3: User Story 1 — `.dwg` Pre-Conversion Adapter (P1)
- [x] `T004` [US1] Implement `DWGConversionError` and `convert_dwg_to_dxf_cpu()` (ODA File Converter primary, LibreCAD CLI fallback, `30s` timeout, temp dir cleanup) in `intake_chain.py`.
- [x] `T005` [US1] Extend `POST /generate-boq/upload` in `server.py` to accept `.dwg` and return structured `HTTP 422` (`DWG_CONVERTER_MISSING` / `DWG_CONVERSION_FAILED`).
- [x] `T006` [P] [US1] Add mocked subprocess tests in `tests/test_cad_fidelity.py` covering converter absent, timeout, corrupt exit code, and happy-path `.dwg → .dxf` conversion.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "dwg" -v`

## Phase 4: User Story 2 — `shapely` Cleanup & Opening Deductions (P1)
- [x] `T007` [US2] Implement `_cleanup_and_polygonize_walls()` / `_snap_endpoints_and_segments()` + `_polygonize_rooms_cpu()` using `shapely` (`make_valid`, `polygonize`, IEEE 754 `tol_m + 1e-9`) and IS 1200 `< 0.5 m²` opening deductions computing `gross_area_m2`, `opening_deduction_m2`, and `net_area_m2` in `intake_chain.py` (preserving gross masonry default).
- [x] `T008` [P] [US2] Add tests in `tests/test_cad_fidelity.py` with `<=3.0mm` corner gaps, unclosed room polylines, bowtie repair, IS 1200 `<0.5 m²` vs `>=0.5 m²` rules, and over-deduction clamping warning.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "shapely or deduction" -v`

## Phase 5: User Story 3 — Scale & Unit Cross-Verification (P1)
- [x] `T009` [US3] Implement `_verify_dxf_scale()` comparing `$INSUNITS` against DXF `DIMENSION` text values vs. geometric span; auto-normalize consistent ratios or attach `candidate_scale_ratios` and set `units_detected="unknown"`.
- [x] `T010` [P] [US3] Add tests covering mis-labeled mm-as-m auto-normalization and conflicting-dimension fail-fast `SCALE_UNKNOWN_REVIEW` escalation.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "scale" -v`

## Phase 6: User Story 4 — Door/Window Schedule Attributes & Tables (P2)
- [x] `T011` [US4] Implement `_extract_dxf_table_schedules()` + `INSERT` `ATTRIB` parsing (accounting for block `xscale`/`rotation`) in `intake_chain.py`.
- [x] `T012` [P] [US4] Add DXF fixture tests verifying custom `WIDTH`/`HEIGHT`/`SPEC` attributes enrich elements accurately.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "schedule" -v`

## Phase 7: User Story 5 — Tiled High-DPI CPU OCR & Anchor Scale Proposals (P2)
- [x] `T013` [US5] Implement `_run_tiled_paddleocr_cpu()` (`250 DPI`, `2×2` grid, `15%` overlap, line deduplication, strict `device="cpu"`) and cached CPU OCR handle in `intake_chain.py` (`MAX_PDF_PAGES=10`).
- [x] `T014` [US5] Implement `_detect_pdf_scale_anchors()` (printed scale bar + CPU OpenCV `900 mm` door-swing quarter-arc heuristic) attaching `ScaleCandidate` proposals.
- [x] `T015` [P] [US5] Add raster PDF tiling, deduplication & anchor proposal tests in `tests/test_cad_fidelity.py` (OCR mocked for deterministic CI).
- **Verification:** `pytest tests\test_cad_fidelity.py -k "ocr or anchor" -v`

## Phase 8: Final Verification Gate
- [x] `T016` Full CPU suite: **`34 passed in 16.39s`**. Verified `case_01` (`179754.12 INR`, `0.00%` err, `gross=60.0 / ded=3.33 / net=56.67`), `case_02` (`484263.15 INR`, `0.00%` err, `gross=147.0 / ded=13.32 / net=133.68`), `case_04` (`pdf_raster`, `raster_pages=[0]`), `case_05` (`pdf_vector`, `units=unknown`), and **`torch in sys.modules: False`**. Note: `case_04` live `PaddleOCR(device="cpu")` weights download was skipped in offline CPU verification (unit-tested with mocked OCR).

# Tasks: Real-World CAD Fidelity & Geometry Cleanup

**Feature ID:** `002-real-world-cad-fidelity`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [ ] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/002-real-world-cad-fidelity/spec.md` (IS 1200 opening-deduction rule, snap tolerance default, converter priority, `MAX_PDF_PAGES`).
- [ ] `T002` Verify `shapely==2.2.0` and `opencv-python` CPU imports inside `.venv` without importing `torch`.

## Phase 2: Foundational Schemas
- [ ] `T003` Add `ScaleCandidate`, `ScheduleEntry`, and optional additive fields on `IntakeRequest`, `ExtractedElement`, and `RawCADInventory` in `schemas.py`.
- **Verification:** `pytest tests\test_validator_and_routing.py -v`

## Phase 3: User Story 1 — `.dwg` Pre-Conversion Adapter (P1)
- [ ] `T004` [US1] Implement `DWGConversionError` and `convert_dwg_to_dxf_cpu()` (ODA File Converter primary, LibreCAD CLI fallback, `30s` timeout, temp dir cleanup) in `intake_chain.py`.
- [ ] `T005` [US1] Extend `POST /generate-boq/upload` in `server.py` to accept `.dwg` and return structured `HTTP 422` (`DWG_CONVERTER_MISSING` / `DWG_CONVERSION_FAILED`).
- [ ] `T006` [P] [US1] Add mocked subprocess tests in `tests/test_cad_fidelity.py` covering converter absent, timeout, corrupt exit code, and happy-path `.dwg → .dxf` conversion.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "dwg" -v`

## Phase 4: User Story 2 — `shapely` Cleanup & Opening Deductions (P1)
- [ ] `T007` [US2] Implement `_cleanup_and_polygonize_walls()` using `shapely` (`snap`, `polygonize`, `make_valid`) and door/window opening association computing `gross_area_m2`, `opening_deduction_m2`, and `net_area_m2` in `intake_chain.py` (preserving gross masonry default).
- [ ] `T008` [P] [US2] Add tests in `tests/test_cad_fidelity.py` with `3–5 mm` corner gaps, unclosed room polylines, bowtie repair, and over-deduction clamping warning.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "shapely or deduction" -v`

## Phase 5: User Story 3 — Scale & Unit Cross-Verification (P1)
- [ ] `T009` [US3] Implement `_verify_dxf_scale()` comparing `$INSUNITS` against DXF `DIMENSION` text values vs. geometric span; auto-normalize consistent ratios or attach `candidate_scale_ratios` and set `units_detected="unknown"`.
- [ ] `T010` [P] [US3] Add tests covering mis-labeled mm-as-m auto-normalization and conflicting-dimension fail-fast `SCALE_UNKNOWN_REVIEW` escalation.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "scale" -v`

## Phase 6: User Story 4 — Door/Window Schedule Attributes & Tables (P2)
- [ ] `T011` [US4] Implement `_extract_dxf_schedules()` reading `INSERT` `ATTRIB`s and `TABLE` rows (accounting for block scale & rotation) in `intake_chain.py`.
- [ ] `T012` [P] [US4] Add DXF fixture tests verifying custom `WIDTH`/`HEIGHT`/`SPEC` attributes enrich elements accurately.
- **Verification:** `pytest tests\test_cad_fidelity.py -k "schedule" -v`

## Phase 7: User Story 5 — Tiled High-DPI CPU OCR & Anchor Scale Proposals (P2)
- [ ] `T013` [US5] Implement `_run_tiled_paddleocr_cpu()` (`250 DPI`, `2×2` grid, `15%` overlap, line deduplication, strict `device="cpu"`) and cached CPU OCR handle in `intake_chain.py`.
- [ ] `T014` [US5] Implement `_detect_pdf_scale_anchors()` (graphic scale bar + `900 mm` door-swing arc heuristic) attaching `ScaleCandidate` proposals on unscaled PDFs.
- [ ] `T015` [P] [US5] Add raster PDF tiling & anchor proposal tests (with OCR mocked for CI + 1 real CPU smoke check on `case_04_scanned_plan.pdf`).
- **Verification:** `pytest tests\test_cad_fidelity.py -k "ocr or anchor" -v`

## Phase 8: Final Verification Gate
- [ ] `T016` Run `pytest tests\test_validator_and_routing.py tests\test_cad_fidelity.py -v` and confirm zero eager `torch` import on `.dxf` parsing (`"torch" not in sys.modules`) and `0.00%` error on `case_01`/`case_02`.

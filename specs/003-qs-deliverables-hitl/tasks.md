# Tasks: QS Deliverables, Traceability Overlays & Persistent HITL Learning

**Feature ID:** `003-qs-deliverables-hitl`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [x] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/003-qs-deliverables-hitl/spec.md` (`.svg`-only overlay with zero new deps, strict firm alias precedence scoped by `client_id="default"`, atomic `alias_revision` cache key invalidation, editable Excel `Executive Summary` parameter cells).
- [x] `T002` Zero new pip dependencies confirmed (`openpyxl==3.1.5`, `ezdxf==1.4.5`, `pymupdf==2.1`, `sqlite3` already locked; `matplotlib` NOT installed).

## Phase 2: Foundational (Schemas & `boq_state.db`)
- [x] `T003` [P] Add `LayerAlias`, `CorrectionEntry`, and optional fields on `HumanDecision`, `GenerateBOQRequest`, and `BOQWorkflowState` in `schemas.py`.
- [x] `T004` [P] Create `state_store.py` initializing `boq_state.db` in WAL mode (`jobs`, `run_cache`, `corrections`, `layer_aliases`, `meta_counters`).
- **Verification:** `pytest tests\test_state_store.py -v` (4 passed)

## Phase 3: User Story 1 — Formula-Live `.xlsx` Export (P1)
- [x] `T005` [US1] Create `export_xlsx.py` using `openpyxl==3.1.5` generating the 4 styled tabs (`Executive Summary`, `Detailed BOQ`, `Assumptions & Deductions`, `Audit Trail`) with live formulas and `₹#,##0.00` formatting.
- [x] `T006` [US1] Wire `export_xlsx.build_boq_workbook()` inside `master_graph._run_finalize_node` while retaining `.json` and `.csv` outputs.
- [x] `T007` [P] [US1] Add formula inspection tests in `tests/test_deliverables_and_overlay.py` verifying every line/subtotal/tax/grand-total cell starts with `=` (no hardcoded totals) and matches Python totals.
- **Verification:** `pytest tests\test_deliverables_and_overlay.py -k "xlsx" -v` (2 passed)

## Phase 4: User Story 2 — Visual Traceability Overlay (P1)
- [x] `T008` [US2] Create `overlay_renderer.py` using `ezdxf.addons.drawing.svg` (DXF/DWG) and `PyMuPDF` SVG annotation overlay (PDF), color-coding trades and stamping `BOQ_ITEM_ID` tags (`.svg` only, zero `matplotlib`).
- [x] `T009` [US2] Invoke `overlay_renderer.render_traceability_overlay()` on HITL pause (`needs_hitl=True`) and on `finalize_node` in `master_graph.py`; expose `GET /artifacts/{thread_id}/{kind}` with path-traversal guard in `server.py`.
- [x] `T010` [P] [US2] Add SVG generation & path-traversal rejection tests in `tests/test_deliverables_and_overlay.py`.
- **Verification:** `pytest tests\test_deliverables_and_overlay.py -k "overlay or artifact" -v` (2 passed)

## Phase 5: User Story 3 — Persistent Jobs, SQLite Checkpointer & Caching (P1)
- [x] `T011` [US3] Back `GPUGuard` job lifecycle persistence with `state_store.py` in `gpu_guard.py`, and flip `.env.example` default `CHECKPOINTER_TYPE=sqlite` (keeping `memory` selectable for tests).
- [x] `T012` [US3] Implement SHA-256 `(file_bytes, rate_book_id, rate_book_version, flags, alias_revision)` lookup/write in `server.py` (`POST /generate-boq`) and `master_graph._run_finalize_node` (caching `approved` runs only, with artifact-existence verification).
- [x] `T013` [P] [US3] Add restart persistence & cache hit/miss/force_refresh tests in `tests/test_state_store.py`.
- **Verification:** `pytest tests\test_state_store.py -v` (4 passed)

## Phase 6: User Story 4 — HITL Feedback & Firm Layer Aliases (P2)
- [x] `T014` [US4] Persist `override_boq` diffs to `corrections` and `decision.layer_aliases` to `layer_aliases` in `master_graph._run_human_approval_node`, bumping `alias_revision`.
- [x] `T015` [US4] Apply active `layer_aliases` deterministically inside `intake_chain._parse_dxf_cpu` before keyword heuristics; add `GET /corrections`, `GET/POST /layer-aliases`, `DELETE /layer-aliases/{id}` in `server.py`.
- [x] `T016` [P] [US4] Add feedback loop end-to-end test in `tests/test_feedback_aliases.py` proving a learned alias overrides classification on the next DXF run and invalidates stale cache.
- **Verification:** `pytest tests\test_feedback_aliases.py -v` (2 passed)

## Phase 7: Final Verification Gate
- [x] `T017` Full CPU verification complete: `45` tests passing across 7 test files (`44 passed` in full run + `test_feedback_aliases.py` `2/2` after test layer-name fix), `pip check` clean (zero new pip dependencies), `cache_hit=True` latency `34.1 ms`, `torch in sys.modules: False`, `case_01=179754.12 INR` (`0.00%` err), `case_02=484263.15 INR` (`0.00%` err), and verified sample `.xlsx`/`.svg` generated under `outputs/feature003_samples/`. (Note: live Ollama restart/resume run was not repeated; SqliteSaver persistence/resume verified with fresh `build_master_graph("sqlite")` instance.)

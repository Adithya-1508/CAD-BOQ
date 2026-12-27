# Tasks: QS Deliverables, Traceability Overlays & Persistent HITL Learning

**Feature ID:** `003-qs-deliverables-hitl`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [ ] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/003-qs-deliverables-hitl/spec.md` (`.png` default vs opt-in, alias precedence, cache invalidation on alias bump, editable Excel summary cells).
- [ ] `T002` Install CPU-only `matplotlib>=3.9,<3.11` (if PNG overlay enabled by default), pin exact version in `requirements.txt`, refresh `requirements.lock.txt`, and verify `pip check`.

## Phase 2: Foundational (Schemas & `boq_state.db`)
- [ ] `T003` [P] Add `LayerAlias`, `CorrectionEntry`, and optional fields on `HumanDecision`, `GenerateBOQRequest`, and `BOQWorkflowState` in `schemas.py`.
- [ ] `T004` [P] Create `state_store.py` initializing `boq_state.db` in WAL mode (`jobs`, `run_cache`, `corrections`, `layer_aliases`, `meta_counters`).
- **Verification:** `pytest tests\test_state_store.py -v`

## Phase 3: User Story 1 — Formula-Live `.xlsx` Export (P1)
- [ ] `T005` [US1] Create `export_xlsx.py` using `openpyxl==3.1.5` generating the 4 styled tabs (`Executive Summary`, `Detailed BOQ`, `Assumptions & Deductions`, `Audit Trail`) with live formulas and `₹#,##0.00` formatting.
- [ ] `T006` [US1] Wire `export_xlsx.build_boq_workbook()` inside `master_graph._run_finalize_node` while retaining `.json` and `.csv` outputs.
- [ ] `T007` [P] [US1] Add formula inspection tests in `tests/test_deliverables_and_overlay.py` verifying every line/subtotal/tax/grand-total cell starts with `=` (no hardcoded totals) and matches Python totals.
- **Verification:** `pytest tests\test_deliverables_and_overlay.py -k "xlsx" -v`

## Phase 4: User Story 2 — Visual Traceability Overlay (P1)
- [ ] `T008` [US2] Create `overlay_renderer.py` using `ezdxf.addons.drawing.svg` (always) and `matplotlib` `Agg` CPU backend (PNG), color-coding trades and stamping `BOQ_ITEM_ID` tags.
- [ ] `T009` [US2] Invoke `overlay_renderer.render_traceability_overlay()` on HITL pause (`needs_hitl=True`) and on `finalize_node` in `master_graph.py`; expose `GET /artifacts/{thread_id}/{kind}` with path-traversal guard in `server.py`.
- [ ] `T010` [P] [US2] Add SVG/PNG generation & path-traversal rejection tests in `tests/test_deliverables_and_overlay.py`.
- **Verification:** `pytest tests\test_deliverables_and_overlay.py -k "overlay or artifact" -v`

## Phase 5: User Story 3 — Persistent Jobs, SQLite Checkpointer & Caching (P1)
- [ ] `T011` [US3] Back `GPUGuard` job lifecycle persistence with `state_store.py` in `gpu_guard.py`, and flip `.env.example` default `CHECKPOINTER_TYPE=sqlite` (keeping `memory` selectable for tests).
- [ ] `T012` [US3] Implement SHA-256 `(file_bytes, rate_book_id, rate_book_version, flags, alias_revision)` lookup/write in `server.py` (`POST /generate-boq`) and `master_graph._run_finalize_node` (caching `approved` runs only, with artifact-existence verification).
- [ ] `T013` [P] [US3] Add restart persistence & cache hit/miss/force_refresh tests in `tests/test_state_store.py`.
- **Verification:** `pytest tests\test_state_store.py -v`

## Phase 6: User Story 4 — HITL Feedback & Firm Layer Aliases (P2)
- [ ] `T014` [US4] Persist `override_boq` diffs to `corrections` and `decision.layer_aliases` to `layer_aliases` in `master_graph._run_human_approval_node`, bumping `alias_revision`.
- [ ] `T015` [US4] Apply active `layer_aliases` deterministically inside `intake_chain._parse_dxf_cpu` before keyword heuristics; add `GET /corrections`, `GET/POST /layer-aliases`, `DELETE /layer-aliases/{id}` in `server.py`.
- [ ] `T016` [P] [US4] Add feedback loop end-to-end test in `tests/test_feedback_aliases.py` proving a learned alias overrides classification on the next DXF run and invalidates stale cache.
- **Verification:** `pytest tests\test_feedback_aliases.py -v`

## Phase 7: Final Verification Gate
- [ ] `T017` Run full CPU unit test suite + live restart/resume check confirming `< 200 ms` cache hit, zero `torch` import on vector runs, and `0.00%` error on `case_01`/`case_02`.

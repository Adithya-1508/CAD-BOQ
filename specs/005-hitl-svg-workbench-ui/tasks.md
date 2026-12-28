# Tasks: HITL SVG Workbench UI

**Feature ID:** `005-hitl-svg-workbench-ui`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Spec & Grounding
- [x] `T001` Read `server.py`, `state_store.py`, `schemas.py`, `overlay_renderer.py`, `rates_db.py`, `specs/ROADMAP.md`, and `.specify/memory/constitution.md`.
- [x] `T002` Create `specs/005-hitl-svg-workbench-ui/` (`spec.md`, `plan.md`, `data-model.md`, `contracts/workbench-api.md`, `tasks.md`) and append Milestone M5 to `specs/ROADMAP.md`.

## Phase 2: Backend Endpoints & Additive Store Fields
- [x] `T003` [P] Add `project_name` and `grand_total` additive columns (with idempotent `ALTER TABLE` migration) and `filename` projection in `state_store.py`, and persist them in `gpu_guard.py`.
- [x] `T004` [P] Wrap SVG callout badges in `<g class="boq-tag" data-item-no="..." data-boq-tag="BOQ-###" data-category="...">` in `overlay_renderer.py`.
- [x] `T005` Add `GET /` redirect, `/ui` static mount, `client_id` form field on `/generate-boq/upload`, `GET /jobs`, `GET /jobs/{job_id}/artifacts/{kind}`, `GET /rates/search`, `GET /aliases`, and `DELETE /aliases/{alias_id}` in `server.py`.

## Phase 3: Zero-Build Static Workbench UI (`static/`)
- [x] `T006` [P] Create `static/index.html` and `static/styles.css` (dark blueprint canvas, responsive split-pane, tabular numerals, zero external CDNs).
- [x] `T007` [P] Create `static/svg_viewer.js` (`DOMParser` sanitized inline SVG, wheel zoom, drag pan, `+ / - / Fit`, trade filter chips, bidirectional `BOQ-###` highlight/scroll).
- [x] `T008` [P] Create `static/hitl_drawer.js` (`SCALE_UNKNOWN_REVIEW` candidate cards + custom scale, `CATALOG_MISS_REVIEW` hints + live `/rates/search` + layer-alias save option, Firm Aliases modal).
- [x] `T009` Create `static/app.js` tying together upload (`422` `install_hint` banner), rate-book dropdown, job polling + `CACHE HIT` badge, BOQ table (strict `textContent`), telemetry strip, and artifact downloads.

## Phase 4: Verification Gate
- [x] `T010` Add `tests/test_workbench_ui.py` covering static routes, `/jobs`, `/rates/search`, `/aliases` + `DELETE` revision bump, `/jobs/{id}/artifacts/{kind}` (paused SVG, approved exports, invalid `kind`, path traversal), and full mocked upload → `CATALOG_MISS_REVIEW` → override + alias → approved → `.xlsx` flow.
- [x] `T011` Full zero-GPU CI suite verified (**61/61** passed after final HITL lifecycle, cache-write guard, embedded PDF PNG, dark-slate SVG panels, viewport centering, and BOQ table wrap fixes), `pip check` clean (`No broken requirements found.`), zero churn in `rates.db` / `samples/`, `"torch" not in sys.modules` on vector & UI paths. Live browser verification confirmed green (`IN-BLR-STD-2026` + wastage `₹2,57,480.19`, `FALLBACK USED: NO`, `VRAM: 2123/4096 MiB`).
- [x] `T012` Include `OVERLAY_VERSION = "2"` in `state_store.compute_cache_key()` so future SVG overlay renderer updates automatically invalidate stale cached overlays.

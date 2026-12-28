# Feature Specification: HITL SVG Workbench UI

**Feature ID:** `005-hitl-svg-workbench-ui`  
**Priority:** `P1` (Milestone M5)  
**Status:** Approved for Implementation (Zero `[NEEDS CLARIFICATION]` markers)  
**Target Modules:** `server.py`, `state_store.py`, `gpu_guard.py`, `overlay_renderer.py`, `static/`

---

## Overview & User Value

Quantity surveyors and engineers running the local-first CAD-to-BOQ engine currently interact through raw JSON/Swagger calls (`POST /generate-boq/upload`, `POST /resume-boq`, `GET /artifacts/{thread_id}/{kind}`). Milestone M5 delivers a **zero-build, zero-VRAM, offline-capable HITL SVG Workbench UI** mounted directly at `/ui` by `server.py`, enabling drag-and-drop blueprint upload, live queue/history tracking, interactive SVG zoom/pan/trade filtering with bidirectional BOQ row cross-highlighting, guided resolution for `SCALE_UNKNOWN_REVIEW` and `CATALOG_MISS_REVIEW` interrupts, live FTS5 rate-override autocomplete, and firm layer-alias management — with **zero external CDN dependencies** and **zero new pip packages**.

---

## User Scenarios & Testing

### User Story 1 — Zero-Build Offline Blueprint Upload & Job History (Priority: P1)
As a Quantity Surveyor working on an offline workstation, I want to open `http://127.0.0.1:8000/ui` (redirected from `/`), pick a `.dxf`/`.dwg`/`.pdf` blueprint, choose a rate book and costing toggles (`expand_assemblies`, `enable_wastage`, `client_id`), and monitor queued/running/interrupted/approved/failed runs in a live history sidebar.

**Acceptance Scenarios:**
1. **Given** the server is running, **When** I visit `/`, **Then** I am redirected to `/ui` and all HTML/CSS/JS assets load with `HTTP 200` and zero external CDN requests.
2. **Given** I upload a `.dwg` file on a host without ODA/LibreCAD, **When** `POST /generate-boq/upload` returns `HTTP 422`, **Then** the UI displays an actionable inline error banner containing the returned `detail` and `install_hint`.
3. **Given** a blueprint matches an approved SHA-256 cached run, **When** it completes, **Then** the history sidebar shows a `CACHE HIT` badge and renders the BOQ and SVG immediately without touching the GPU.

### User Story 2 — Interactive SVG Traceability & Bidirectional BOQ Highlighting (Priority: P1)
As an Estimator auditing extracted quantities, I want to zoom, pan, fit, and trade-filter the rendered SVG overlay alongside the Detailed BOQ table, clicking a `BOQ-###` tag in the SVG to scroll/highlight the table row and clicking a table row to highlight its SVG tag.

**Acceptance Scenarios:**
1. **Given** a job is `interrupted` or `approved`, **When** I select it, **Then** `/jobs/{job_id}/artifacts/svg` loads inline into a dark blueprint viewport with wheel zoom, click-drag pan, `+ / - / Fit` controls, and trade filter chips.
2. **Given** an approved BOQ table is displayed, **When** I click a row (or its `BOQ-###` tag in the SVG), **Then** the matching counterpart highlights and scrolls into view, and download buttons fetch `.xlsx`, `.csv`, `.json`, and `.svg` via `/jobs/{job_id}/artifacts/{kind}`.

### User Story 3 — Guided HITL Resolution & Firm Layer Aliases (Priority: P1)
As a Senior QS resolving escalated runs, I want a guided drawer to open automatically for `interrupted` jobs so I can pick candidate scale ratios (`SCALE_UNKNOWN_REVIEW`) or search live FTS5 rates and optionally persist a firm layer alias (`CATALOG_MISS_REVIEW`) before resuming via `POST /resume-boq`.

**Acceptance Scenarios:**
1. **Given** a job pauses with `CATALOG_MISS_REVIEW`, **When** I select it, **Then** the drawer displays each unresolved element alongside its `catalog_miss_hints`, a live FTS5 search input backed by `GET /rates/search`, and a checkbox to save a firm layer alias for future drawings.
2. **Given** I inspect or delete a firm alias in the **Firm Aliases** modal (`GET /aliases`, `DELETE /aliases/{alias_id}`), **When** deletion completes, **Then** `alias_revision` increments atomically so stale SHA-256 cache entries invalidate cleanly.

---

## Security & Operational Requirements

- **FR-001 (No Path Traversal):** `GET /jobs/{job_id}/artifacts/{kind}` strictly constrains `kind` to `Literal["xlsx", "csv", "json", "svg"]`, looks up the persisted artifact path from server state / `boq_state.db` (never accepting filesystem paths from query params), and verifies `resolved.is_relative_to(outputs_dir.resolve())`.
- **FR-002 (XSS Safety):** All API-sourced text in `static/*.js` is rendered strictly via `textContent` / `createElement` (never concatenated into `innerHTML`). Inline SVGs are parsed with `DOMParser` and stripped of `<script>` / `on*` handlers prior to DOM adoption.
- **FR-003 (Zero External Assets / Zero Build):** Pure vanilla HTML/CSS/ES modules served from `static/` with zero npm/Node toolchain and zero CDN requests.
- **FR-004 (Zero GPU / Zero New Deps):** All added endpoints (`GET /jobs`, `GET /jobs/{id}/artifacts/{kind}`, `GET /rates/search`, `GET /aliases`, `DELETE /aliases/{id}`) execute strictly on CPU SQLite with zero `torch` import and zero new pip packages.

---

## Non-Goals

- Multi-user authentication / RBAC (local single-operator workbench).
- Direct CAD geometry editing inside the browser SVG canvas.
- Bundled frontend frameworks (React/Vite/Webpack) or cloud CDN fonts/icons.

---

## Success Criteria

- **SC-001:** `GET /` redirects to `/ui`, and `/ui` plus all static assets return `200` with zero external requests.
- **SC-002:** `GET /jobs/{job_id}/artifacts/svg` returns valid `image/svg+xml` both while `status == "interrupted"` and after approval; `.xlsx`/`.csv`/`.json` return cleanly after approval; invalid `kind` or traversal attempts are blocked.
- **SC-003:** End-to-end UI-backed API lifecycle (`upload → interrupted CATALOG_MISS_REVIEW → SVG inspect + /rates/search → POST /resume-boq with override + alias → approved → .xlsx download`) passes in zero-GPU CI (`tests/test_workbench_ui.py`).
- **SC-004:** Full `pytest -m "not gpu" -v` passes 100% with `"torch" not in sys.modules` on vector paths and `pip check` clean.

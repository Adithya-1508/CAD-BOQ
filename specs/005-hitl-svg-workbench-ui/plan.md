# Implementation Plan: HITL SVG Workbench UI

**Feature ID:** `005-hitl-svg-workbench-ui`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [workbench-api.md](./contracts/workbench-api.md)

---

## Summary

Add a zero-build, zero-VRAM, offline **HITL SVG Workbench UI** under `static/` (`index.html`, `styles.css`, `app.js`, `svg_viewer.js`, `hitl_drawer.js`) served directly at `/ui` by `server.py` (with `GET /` redirecting to `/ui`), backed by 4 lightweight CPU-only SQLite endpoints (`GET /jobs`, `GET /jobs/{job_id}/artifacts/{kind}`, `GET /rates/search`, `GET /aliases` + `DELETE /aliases/{alias_id}`) and small additive metadata fields on `jobs` (`project_name`, `grand_total`) plus `data-boq-tag` / `data-category` attributes on SVG callout groups in `overlay_renderer.py`.

---

## Constitution Check

| Article | Status | Evidence / Design Control |
| :--- | :---: | :--- |
| **I — Deterministic First, AI Second** | PASS | All new endpoints (`GET /jobs`, artifact lookup, FTS5 search, alias CRUD) and UI interactions are 100% deterministic CPU Python/SQLite/JS. |
| **II — Strict Schema Enforcement** | PASS | Path params strictly typed (`kind: Literal["xlsx", "csv", "json", "svg"]`), existing Pydantic v2 models preserved; `BOQWorkflowState` untouched. |
| **III — Single-Model 4 GB VRAM Ceiling** | PASS | Workbench UI executes zero GPU/Ollama work; resume/upload continue routing through `gpu_guard.py` (`asyncio.Queue` + `Semaphore(1)`). |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector Path** | PASS | Zero new pip dependencies; `static/` served via FastAPI `StaticFiles`; `GET /rates/search` runs pure SQLite FTS5; `"torch" not in sys.modules` preserved. |
| **V — Dual Validator Gate & Fail-Fast HITL** | PASS | UI drawer accelerates resolving `SCALE_UNKNOWN_REVIEW` and `CATALOG_MISS_REVIEW` paused runs via `POST /resume-boq` without bypassing validator gates. |
| **VI — Brownfield Preservation & 5-Layer Separation** | PASS | All existing routes (`/parse/*`, `/generate-boq*`, `/resume-boq`, `/jobs/{id}`, `/status/{thread_id}`, `/artifacts/{thread_id}/{kind}`, `/layer-aliases`, `/corrections`, `/rate-books`, `/health`) and test seams remain 100% backward-compatible. |

---

## Dependencies

- **Zero new pip dependencies** (`fastapi.staticfiles.StaticFiles`, `fastapi.responses.RedirectResponse`, `sqlite3`, and `rates_db.search_rate_catalog_fts` are already installed).
- **Zero Node/npm build tools, zero external CDNs.**

---

## Module-by-Module Changes

1. **`state_store.py`:**
   - Add additive columns `project_name TEXT NOT NULL DEFAULT ''` and `grand_total REAL` to `jobs` (plus safe `ALTER TABLE` migration for existing `boq_state.db` files).
   - Extend `upsert_job()` with optional `project_name` and `grand_total`, and include derived `filename` (`Path(file_path).name`) in `get_job()` / `list_jobs()`.
2. **`gpu_guard.py`:**
   - Store `project_name` on `JobRecord` / `submit()`, and persist `project_name` + `boq_draft.grand_total` inside `_persist_job()`.
3. **`overlay_renderer.py`:**
   - Wrap each `BOQ-###` callout badge in `<g class="boq-tag" data-item-no="..." data-boq-tag="BOQ-###" data-category="...">` so `svg_viewer.js` can highlight, filter by trade, and cross-link cleanly with zero layout regressions.
4. **`server.py`:**
   - Mount `static/` at `/ui` (`StaticFiles(..., html=True)`) and add `GET /` → `RedirectResponse("/ui")`.
   - Add `client_id: str = Form("default")` to `POST /generate-boq/upload`.
   - Include `project_name`, `client_id`, `raw_inventory`, and `grand_total` (additive) in `_format_job_response()` and persisted `GET /jobs/{job_id}` fallback.
   - Add `GET /jobs?limit=25`, `GET /jobs/{job_id}/artifacts/{kind}`, `GET /rates/search`, `GET /aliases`, and `DELETE /aliases/{alias_id}`.
5. **`static/`:**
   - `index.html`: Split-pane layout (top header + telemetry strip, left sidebar for upload/config + job queue/history, center interactive SVG viewport + bottom BOQ table, slide-over HITL resolution drawer, Firm Aliases modal).
   - `styles.css`: Dark blueprint engineering aesthetic (`#0d1520` canvas, subtle blueprint grid, crisp monospace/tabular numerals, accessible contrast, zero external font fetches).
   - `svg_viewer.js`: Safe `DOMParser` SVG loader (`<script>` / `on*` stripped), wheel zoom, drag pan, `+ / - / Fit`, trade filter chips, bidirectional `BOQ-###` highlight/scroll.
   - `hitl_drawer.js`: Guided `SCALE_UNKNOWN_REVIEW` & `CATALOG_MISS_REVIEW` resolution forms, debounced FTS5 `GET /rates/search` autocomplete, firm alias persistence option, Firm Aliases modal (`GET /aliases`, `DELETE /aliases/{alias_id}`).
   - `app.js`: Bootstraps rate books, polls `queued`/`running` jobs, coordinates upload (with `422` `install_hint` banner), BOQ table rendering (pure `createElement`/`textContent`), artifact downloads, and cross-module selection sync.
6. **`tests/test_workbench_ui.py`:** FastAPI `TestClient` suite verifying all endpoints, security guards, HITL lifecycle, and zero `torch` import.

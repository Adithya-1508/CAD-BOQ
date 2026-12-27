# Feature Specification: QS Deliverables, Traceability Overlays & Persistent HITL Learning

**Feature ID:** `003-qs-deliverables-hitl`  
**Priority:** `P2`  
**Status:** Approved — Implementing  
**Target Modules:** `master_graph.py`, `server.py`, `validator.py`, `intake_chain.py`, `schemas.py`

---

## Overview & User Value

Quantity Surveyors cannot sign off on raw JSON or flat CSV exports alone — they need **audit-ready formula-live Excel workbooks**, **color-coded visual drawing overlays** linking every BOQ line item back to its blueprint location during human review, **crash-resilient persistent job history and content-hash caching** so re-running identical blueprints is instant, and a **firm-specific HITL feedback loop** so operator overrides (rate mappings, units, layer aliases) improve every future drawing deterministically.

---

## User Scenarios & Testing

### User Story 1 — Formula-Live Multi-Tab Excel (`.xlsx`) Deliverable (Priority: P1)
As a Quantity Surveyor delivering a tender package, I want every approved BOQ exported as a formatted multi-tab `.xlsx` workbook containing live spreadsheet formulas (`=E2*F2`, `=SUM(...)`, contingency, GST, and grand total) formatted in Indian Rupees (`₹#,##0.00`), so that I can adjust quantities or rates in Excel and see totals recalculate immediately alongside complete assumptions and audit history.

**Acceptance Scenarios:**
1. **Given** an approved BOQ with `N` line items, **When** finalization completes, **Then** a multi-tab `.xlsx` workbook is generated containing 4 sheets: **Executive Summary**, **Detailed BOQ**, **Assumptions & Deductions**, and **Audit Trail**.
2. **Given** the **Detailed BOQ** sheet is opened in Excel / LibreOffice Calc, **When** formulas are inspected, **Then** every line total uses a live multiplication formula (e.g., `=E2*F2` adjusted to exact column layout), subtotal uses `=SUM(...)`, contingency/GST/grand total use live formulas referencing cells on the sheet, and monetary cells use format `₹#,##0.00`.
3. **Given** an existing approved run, **When** JSON and CSV exports are checked, **Then** both existing `.json` and `.csv` artifacts remain generated alongside the new `.xlsx` file (zero breaking change).

### User Story 2 — Visual Traceability Overlay During HITL & Final Review (Priority: P1)
As a reviewer evaluating a paused or completed estimate, I want a color-coded annotated SVG/PNG overlay of the CAD drawing stamped with `BOQ_ITEM_ID` tags grouped by trade (walls, doors, windows, rooms, ceilings, fixtures), so that I can visually verify in seconds that nothing was double-counted or missed before approving.

**Acceptance Scenarios:**
1. **Given** a `.dxf` blueprint enters human approval pause (`human_approval`), **When** the reviewer requests the overlay artifact via the API, **Then** an annotated SVG (and PNG when raster export is enabled) color-coded by trade with legible `BOQ_ITEM_ID` callout badges is returned cleanly without resuming the paused workflow.
2. **Given** an estimate finishes approval, **When** deliverables are listed, **Then** the overlay path is included in `output_artifacts` alongside JSON, CSV, and `.xlsx`.

### User Story 3 — Persistent Job Store, SQLite Checkpointing & Content-Hash Caching (Priority: P1)
As an operator restarting the local server between review sessions, I want job records, paused HITL threads, and completed runs persisted durably in SQLite — plus SHA-256 content-hash caching keyed by `(file_bytes, rate_book_id, rate_book_version)` — so that restarts never lose work and re-submitting an unchanged blueprint against the same rate book returns the cached result instantly without touching the GPU.

**Acceptance Scenarios:**
1. **Given** a job pauses at `human_approval` and the server process restarts, **When** the operator calls `/jobs/{job_id}`, `/status/{thread_id}`, or `/resume-boq`, **Then** the exact paused job and checkpoint state load cleanly from SQLite and resume to completion.
2. **Given** a blueprint matching the SHA-256 hash of a previously completed run under the same `rate_book_id` and `rate_book_version`, **When** submitted again without `force_refresh=true`, **Then** the cached BOQ is returned in `< 200 ms` with `cache_hit=true` and zero GPU inference calls.
3. **Given** the same blueprint is submitted against a **different** `rate_book_id` (or with `force_refresh=true`), **When** submitted, **Then** the cache misses cleanly and runs fresh estimation.

### User Story 4 — Persistent HITL Feedback & Firm Layer-Alias Learning (Priority: P2)
As a Senior QS at a firm with non-standard CAD layer naming (e.g., `ARCH_MASONRY_INT`, `DR_TIMBER_900`), I want my manual corrections during `/resume-boq` (rate overrides, unit overrides, and layer-to-trade aliases) stored durably in a local corrections database and applied deterministically on future intake runs, so that the engine never repeats the same mapping mistake twice.

**Acceptance Scenarios:**
1. **Given** an operator resumes a paused thread with `action="override_items"` and supplies a corrected rate mapping plus a layer alias (`ARCH_MASONRY_INT` → `wall / brick_wall_200mm`), **When** approval succeeds, **Then** the correction and layer alias are persisted with reviewer, timestamp, and project metadata.
2. **Given** a subsequent `.dxf` contains entities on layer `ARCH_MASONRY_INT`, **When** intake runs, **Then** the deterministic alias table resolves that layer to `wall / brick_wall_200mm` automatically with the alias source logged in the element provenance.

---

## Edge Cases

- **Locked `.xlsx` file open in Excel on Windows:** Write to a unique `<thread_id>_boq.xlsx` filename (or atomic temp file + rename with clear error if locked).
- **Large DXF visual overlay crowding:** Cap callout badge font scaling dynamically to drawing extents and group identical nearby fixture symbols to keep labels legible.
- **Cache hit on a blueprint previously rejected or failed:** Never serve `failed` or `rejected` runs from cache — cache **only** `approved` runs.
- **Conflicting layer aliases edited by two reviewers:** Latest timestamp wins deterministically; retain full history rows with `active` flag for audit rollback.
- **Corrupted/missing artifact file referenced by cache row:** Verify artifact existence on disk before returning `cache_hit=true`; gracefully re-run if missing.

---

## Non-Goals

- Building a full web frontend UI / React viewer (API artifact endpoints + SVG/PNG/.xlsx outputs only).
- Multi-user authentication, RBAC, or cloud object storage (strictly local-first SQLite + filesystem).
- Automated fine-tuning or LoRA retraining of `qwen2.5:3b` (feedback learning is strictly deterministic SQLite aliases/overrides).

---

## Functional Requirements

- **FR-001:** Generate a formatted 4-tab formula-live `.xlsx` workbook (`Executive Summary`, `Detailed BOQ`, `Assumptions & Deductions`, `Audit Trail`) in `INR` (`₹#,##0.00`) during `finalize_node`, retaining existing JSON/CSV outputs.
- **FR-002:** Render a CPU-only trade-color-coded visual overlay (`.svg` always available, `.png` via optional CPU `matplotlib`) stamped with `BOQ_ITEM_ID` tags, generated before/on `human_approval` pause as well as finalization.
- **FR-003:** Persist `/jobs/{id}` metadata in SQLite, switch default `CHECKPOINTER_TYPE` recommendation to `sqlite`, and support SHA-256 content-hash caching keyed on `(file_sha256, rate_book_id, rate_book_version)`.
- **FR-004:** Persist human overrides and firm layer-to-trade aliases submitted via `/resume-boq` into SQLite (`corrections` and `layer_aliases` tables) and deterministically apply active aliases in `intake_chain.py`.
- **FR-005:** Expose artifact download endpoints (`GET /artifacts/{thread_id}/{kind}` for `xlsx`, `json`, `csv`, `svg`, `png`) with path-traversal protection.

---

## Status & Resolved Clarifications

All 4 planning clarifications are **resolved and locked** (`2026-12-27`):
1. **Overlay Default:** Generate **`.svg` only** (zero new pip dependencies — do **not** install `matplotlib`). Use `ezdxf.addons.drawing.svg` for DXF/DWG plans and a lightweight CPU SVG annotation overlay (via `PyMuPDF`) for PDF plans, color-coded by trade and stamped with `BOQ_ITEM_ID` tags, served during `human_approval` pauses as well as in finalized outputs.
2. **Firm Layer-Alias Precedence:** Human-approved firm layer aliases in SQLite (`layer_aliases` / `corrections`, scoped by `client_id="default"`) take **strict precedence** over built-in keyword/layer heuristics in `intake_chain.py`, recording the applied alias in element provenance / audit trail.
3. **Cache Key Invalidation:** Include an atomically incremented `alias_revision` counter (bumped on every new correction/alias via `/resume-boq` or alias endpoints) plus `(file_bytes, rate_book_id, rate_book_version, expand_assemblies, enable_wastage)` in the SHA-256 cache key so new HITL corrections immediately invalidate stale cached BOQs.
4. **Editable Excel Executive Summary Parameter Cells:** Place `Contingency %` (and `Flat GST %` when `gst_mode="flat"`) in clearly styled editable input cells on `Executive Summary`, linked by live Excel formulas to `Detailed BOQ`. In `category_slab` mode, keep per-line `GST %` editable on `Detailed BOQ` and roll up via `=SUM(...)`.

---

## Success Criteria

- **SC-001:** Opening the generated `.xlsx` workbook in Excel / LibreOffice / formula parser confirms **100% live formulas** (zero hardcoded line totals, subtotals, contingency, GST, or grand total) matching the deterministic Python calculation to `±₹0.01`.
- **SC-002:** Visual overlay renders in **`< 3s` on CPU** for `case_01`–`case_03` with zero VRAM usage and legible `BOQ_ITEM_ID` tags for every mapped item.
- **SC-003:** Server restart preserves **100%** of paused HITL jobs and threads, and `/resume-boq` completes cleanly after restart.
- **SC-004:** Re-submitting an unchanged approved blueprint returns `cache_hit=true` in **`< 200 ms`** with **`0` Ollama calls**.
- **SC-005:** A firm layer alias saved via `/resume-boq` automatically classifies matching layers on the next DXF intake with **100% hit rate** and recorded provenance.

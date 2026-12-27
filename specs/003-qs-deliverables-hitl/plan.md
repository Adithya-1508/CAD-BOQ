# Implementation Plan: QS Deliverables, Traceability Overlays & Persistent HITL Learning

**Feature ID:** `003-qs-deliverables-hitl`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [deliverables-and-hitl.md](./contracts/deliverables-and-hitl.md)

---

## Summary

Add audit-ready **4-tab formula-live `.xlsx` exports** (`openpyxl`), **CPU trade-color-coded visual overlays** (`ezdxf.addons.drawing.svg` + `matplotlib` PNG), **persistent SQLite job storage + SHA-256 content-hash caching**, default **`CHECKPOINTER_TYPE=sqlite`**, and a **deterministic HITL feedback/layer-alias store** (`boq_state.db`) wired into `/resume-boq` and `intake_chain.py`. Keeping `boq_state.db` separate from `rates.db` and `checkpoints.db` eliminates SQLite write-lock contention.

---

## Constitution Check

| Article | Status | Evidence / Design Control |
| :--- | :--- | :--- |
| **I — Deterministic First, AI Second** | PASS | `.xlsx` formula generation, SVG/PNG overlay rendering, SHA-256 hashing, caching, and alias substitution are 100% deterministic Python. Zero LLM involvement. |
| **II — Strict Schema Enforcement** | PASS | New models (`CorrectionEntry`, `LayerAlias`, `JobMetadata`, `OverlayManifest`) added as Pydantic v2 (`extra="forbid"`) in `schemas.py`; `BOQWorkflowState` additions are optional (`total=False`). |
| **III — Single-Model 4 GB VRAM Ceiling** | PASS | Zero LLM/VRAM changes; content-hash cache actually *reduces* GPU invocations to 0 on repeat files. |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector Path** | PASS | `openpyxl`, `ezdxf.addons.drawing.svg`, `matplotlib` (`Agg` headless CPU backend), and `sqlite3` are strictly CPU-only with zero `torch` dependency. |
| **V — Dual Validator Gate & Fail-Fast HITL** | PASS | Visual overlay renders cleanly when `human_approval` pauses, improving reviewer sign-off speed; `override_items` still re-validates through `validator_node`. |
| **VI — Brownfield Preservation & 5-Layer Separation** | PASS | JSON/CSV outputs remain alongside `.xlsx`; `gpu_guard.jobs` preserves its Python dict interface backed by SQLite; `build_master_graph(checkpointer_type="memory")` stays supported for unit tests. |

---

## Dependencies (Windows Python 3.11.6, CPU-Only)

| Package | Status | Purpose |
| :--- | :--- | :--- |
| `openpyxl==3.1.5` | **Already installed** (`requirements.lock.txt`) | 4-tab formula-live `.xlsx` export |
| `ezdxf==1.4.5` (`addons.drawing.svg`) | **Already installed** | Zero-dependency CPU SVG traceability overlay |
| `matplotlib>=3.9,<3.11` | **NEW (CPU-only)** — not yet in `requirements.lock.txt` (verified `find_spec("matplotlib") == False`) | Headless `Agg` PNG overlay export via `ezdxf.addons.drawing.matplotlib` |
| `sqlite3`, `hashlib` | Python 3.11 stdlib | Persistent jobs, SHA-256 cache, `corrections`, `layer_aliases` |

> **Dependency Freeze Rule:** Pin exact resolved `matplotlib` version in `requirements.txt` and refresh `requirements.lock.txt` only during Feature `003` implementation — do **not** touch `torch`, `pydantic`, `langchain*`, `langgraph*`, `deepagents`, or `langserve`.

---

## Module-by-Module Changes

### 1. New Focused Helpers (Minimal Diffs to Existing Modules)
- `state_store.py` *(new small module)*: SQLite repository managing `boq_state.db` (`jobs`, `run_cache`, `corrections`, `layer_aliases`) with WAL mode (`PRAGMA journal_mode=WAL`) for safe concurrent reads during FastAPI polling.
- `export_xlsx.py` *(new small module)*: `build_boq_workbook(boq, inventory, validation_report, human_decision, execution_log, out_path) -> Path` creating 4 styled sheets:
  1. **Executive Summary** (project meta, active `rate_book_id`, editable Contingency % / GST % assumption cells, live cross-sheet summary totals in `₹#,##0.00`).
  2. **Detailed BOQ** (line items with live `=QTY*RATE` or `=QTY*(1+WASTAGE_PCT)*RATE` formulas, `=SUM(...)` subtotal, linked contingency/GST/grand total, trade styling, frozen header, auto-filter, column widths).
  3. **Assumptions & Deductions** (`gross_area_m2`, `opening_deduction_m2`, `net_area_m2` schedule from Feature `002`, active scale source, firm aliases applied, warnings).
  4. **Audit Trail** (validator pass/fail codes, retry count, agent `write_todos`, human reviewer decisions, execution log timestamps).
- `overlay_renderer.py` *(new small module)*: `render_traceability_overlay(file_path, inventory, boq, out_dir, thread_id, fmt="svg")` using `ezdxf.addons.drawing` (CPU `Agg` backend for PNG, native SVG backend for SVG), color-coded per trade (`wall=#E53935`, `door=#1E88E5`, `window=#00ACC1`, `room=#43A047`, `ceiling=#8E24AA`, `fixture=#FB8C00`), stamping `BOQ_ITEM_ID` badges at element centroids/anchors.

### 2. `schemas.py`
- Add `LayerAlias`, `CorrectionEntry`, `CacheLookupResult`.
- Add optional `layer_aliases: list[LayerAlias] = []` field to `HumanDecision` (so `/resume-boq` can teach new firm aliases directly!).
- Add optional `force_refresh: bool = False` to `GenerateBOQRequest`.
- Add optional `cache_hit: bool`, `file_sha256: str`, `overlay_artifacts: dict[str, str]` to `BOQWorkflowState`.

### 3. `intake_chain.py`
- Load active `layer_aliases` from `state_store.py` (graceful no-op if `boq_state.db` is empty/absent) inside `_parse_dxf_cpu` **before** built-in keyword rules; record `source="firm_alias"` / provenance note in `dimensions_note` or `warnings` when applied.

### 4. `validator.py`
- Include `boq_item_id` / `element_id` cross-reference summary helper used by `overlay_renderer.py` and `export_xlsx.py` Audit Trail sheet.

### 5. `master_graph.py`
- Change default `CHECKPOINTER_TYPE` in `.env.example` (and fallback comment) to `sqlite`, while keeping `build_master_graph(checkpointer_type="memory")` intact for unit tests.
- In `_run_validator_node` (when `needs_hitl=True`) and `_run_finalize_node`: generate traceability overlay via `overlay_renderer.py` so paused HITL reviewers immediately see the annotated drawing.
- In `_run_finalize_node`: generate `.xlsx` via `export_xlsx.py`, keep `.json` and `.csv` generation intact, record all paths in `output_artifacts`, and write approved cache entry into `run_cache` in `boq_state.db`.
- In `_run_human_approval_node`: persist `override_boq` diffs into `corrections` and any supplied `decision.layer_aliases` into `layer_aliases`.

### 6. `gpu_guard.py` & `server.py`
- Back `GPUGuard` job lifecycle transitions (`queued` → `running` → `interrupted`/`completed`/`failed`) in `state_store.py` while keeping `gpu_guard.jobs` fallback synced.
- In `POST /generate-boq`: compute SHA-256 of blueprint bytes + `(rate_book_id, rate_book_version, expand_assemblies, enable_wastage, catalog_revision)`. On cache hit (when `force_refresh=False` and artifact files exist on disk), return cached approved response in `< 200 ms` with `cache_hit=True` without queuing GPU work.
- Add `GET /artifacts/{thread_id}/{kind}` (`kind` in `{"json", "csv", "xlsx", "svg", "png"}`) with strict path-resolution containment inside `OUTPUTS_DIR`.
- Add `GET /corrections` & `GET /layer-aliases` read endpoints (plus `POST /layer-aliases` / `DELETE /layer-aliases/{alias_id}`) for inspecting and managing learned firm mappings.

---

## Risks & Rollback

| Risk | Mitigation |
| :--- | :--- |
| SQLite `database is locked` under polling | Enable WAL mode + `busy_timeout=5000`; isolate `boq_state.db` from `rates.db` and `checkpoints.db` |
| `matplotlib` fails or slows headless Windows server | Force `matplotlib.use("Agg")` before import; `.svg` backend works independently with zero `matplotlib` dependency |
| Path traversal on `GET /artifacts/{thread_id}/{kind}` | Reject non-alphanumeric/`-`/`_` `thread_id`, resolve real path, verify `resolved.is_relative_to(outputs_dir.resolve())` |
| Stale cache after alias/rate update | Include `(rate_book_version, alias_revision)` in SHA-256 cache key; allow `force_refresh=true` bypass |

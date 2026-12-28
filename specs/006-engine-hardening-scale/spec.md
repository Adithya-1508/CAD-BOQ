# Feature Specification: Engine Hardening & Scale

**Feature ID:** `006-engine-hardening-scale`  
**Priority:** `P1`  
**Status:** Approved — Implementing  
**Target Modules:** `boq_agent.py`, `rates_db.py`, `evals.py`, `intake_chain.py`, `sample_generator.py`, `tests/`

---

## Overview & User Value

Features `001`–`005` established a verified local-first CAD-to-BOQ engine and zero-VRAM HITL Workbench UI (`61/61` zero-GPU tests, `5/5` M4 live Go/No-Go gates). However, three production-scale gaps remain before deploying against real-world Indian CPWD/SOR rate catalogs and third-party AutoCAD exports:

1. **Phase A context truncation (`adv_12` `P-006` fallback):** The default Deep Agents tool/prompt wrapper sends `~5,048` input tokens to `qwen2.5:3b` (`num_ctx=4096`), triggering Ollama truncation and leaving `agent_fallback_rate` at `5.88%` instead of `0.00%`.
2. **Catalog scale readiness:** `rates.db` currently seeds 27 baseline items per rate book. Production estimators need a transactional bulk importer for real CPWD/DSR/SOR CSV and JSON schedules (1,000+ items) with verified FTS5 BM25 latency and zero catalog-miss false positives.
3. **Messy third-party DXF resilience:** Real AutoCAD exports frequently contain nested `INSERT` block definitions, `HATCH`-only room finishes (missing closed `LWPOLYLINE` rooms), unresolved external references (`XREF`), and `PAPERSPACE` title blocks/viewports that must not pollute `MODELSPACE` quantity takeoffs.

---

## User Scenarios & Testing

### User Story 1 — Zero-Truncation Phase A Deep Agent (Priority: P1)
As an operator running large 120+ element floorplans on a 4 GB GTX 1650, I want every Phase A Deep Agent partition prompt to fit comfortably inside the 4,096-token context window with zero truncation, so that every benchmark drawing completes natively without falling back to the Python bridge.

**Acceptance Scenarios:**
1. **Given** a 12-element partition under `num_ctx=4096`, **When** Phase A constructs its outbound model request, **Then** the total serialized prompt + tool schemas stay strictly below `2,048` estimated tokens (`< 50%` of `num_ctx=4096`, `truncated=0` in Ollama logs) and leave `> 2,000` tokens headroom for response and tool turns.
2. **Given** the full 17-case benchmark suite including `adv_12_large_120_elements.dxf`, **When** live GTX 1650 evaluation completes, **Then** `agent_fallback_rate` drops from `5.88%` to **`0.00%`** with steady-state VRAM `≤ 2200 MiB` and active peak `≤ 2300 MiB`.
3. **Given** the trimmed agent configuration, **When** a genuinely ambiguous element has no shortlist match, **Then** `write_todos` planning and `batch_search_rate_catalog` lookup remain functional and intact.

### User Story 2 — Bulk CPWD/SOR Rate-Book Importer & 1,000-Item FTS5 Benchmark (Priority: P1)
As a Quantity Surveyor onboarding a regional CPWD/DSR or firm SOR schedule, I want to import hundreds or thousands of rates from CSV or JSON in a single validated, atomic transaction, so that bad rows never leave the catalog partially corrupted and search remains fast at scale.

**Acceptance Scenarios:**
1. **Given** a valid CSV or JSON file containing 1,000 Indian CPWD/SOR line items, **When** `import-rates` runs for a new or existing `rate_book_id`, **Then** all valid rows are stored, the full-text search index is rebuilt consistently, and a concise summary (inserted, updated, skipped, duration) is reported.
2. **Given** an import file with a bad row (e.g., negative `unit_rate`, missing `rate_code`, invalid `unit`, or invalid `gst_pct`), **When** `import-rates` executes, **Then** the entire transaction rolls back cleanly, leaving the prior `rates.db` contents and FTS5 index completely untouched, and reports the exact failing row number and reason.
3. **Given** a 1,000-row synthetic CPWD/DSR rate book, **When** the deterministic benchmark runs, **Then** median/p95 FTS5 BM25 query latency is **`< 50 ms`/query**, top-3 recall is **`≥ 0.95`**, and out-of-catalog specialty items trigger **`0%`** false-positive rate matches (all escalate to `CATALOG_MISS_REVIEW`).

### User Story 3 — Messy Third-Party DXF Hardening (Priority: P2)
As a CAD Estimator ingesting drawings from external architects and consultants, I want nested block assemblies, hatched room finishes, XREF notices, and paperspace layouts handled deterministically without crashes or double-counted quantities.

**Acceptance Scenarios:**
1. **Given** a DXF with nested `INSERT` block references (e.g., a suite or unit block containing doors, windows, and fixtures up to multiple levels deep with translation, rotation, and scale transforms), **When** intake runs, **Then** nested leaf blocks are expanded deterministically up to the recursion cap (preventing circular-reference hangs), transformed into modelspace coordinates, and counted accurately.
2. **Given** a DXF whose room finishes are represented as `HATCH` boundaries without closed `A-ROOM`/`LWPOLYLINE` room polylines, **When** intake runs, **Then** room areas are extracted deterministically from valid `HATCH` boundary loops (respecting island/hole subtraction when present).
3. **Given** a DXF containing external reference (`XREF`) block records or `PAPERSPACE` layout entities (title blocks, duplicate viewport labels, legend lines), **When** intake runs, **Then** XREFs emit explicit structured warnings without crashing, and `PAPERSPACE` entities are strictly excluded from `MODELSPACE` quantity extraction.
4. **Given** adversarial fixtures `adv_13`–`adv_15`, **When** zero-GPU CI executes, **Then** all three parse deterministically with zero `torch` import and pass expected element counts and warning checks.

---

## Edge Cases

- **Circular block definitions (`BLK_A` inserts `BLK_B` inserts `BLK_A`):** Detect cycles per recursion stack and stop cleanly with a structured warning instead of infinite recursion.
- **Zero-area, self-intersecting, or degenerate `HATCH` loops:** Repair or skip safely via `shapely` `make_valid` / area threshold with a warning rather than crashing intake.
- **Unresolved/relative XREF paths missing from disk:** Surface an `XREF_UNRESOLVED` warning with the referenced filename/block name; continue parsing resident modelspace geometry.
- **Multiple `PAPERSPACE` layouts:** Only `MODELSPACE` contributes quantities; emit a summary info warning if `PAPERSPACE` contains ignored architectural entities.
- **Malformed CSV/JSON encoding (UTF-8 BOM from Excel exports):** Support `utf-8-sig` reading so Windows Excel-exported CPWD CSVs import cleanly.
- **Mixed valid and invalid rows in bulk import:** Fail atomically (zero partial commits); validate schema before committing and rebuild FTS5 strictly inside the transaction.
- **Zero-regression floor:** Default `IN-BASE-2026` baseline rows (`27` seeded rates) and `case_01_studio.dxf` (`179,754.12 INR`) / `case_02_2bhk.dxf` (`484,263.15 INR`) MUST remain unchanged (`0.00%` error).

---

## Non-Goals

- Changing the single local LLM (`qwen2.5:3b`) or raising `num_ctx` above `4096`.
- Adding any new pip dependencies (use stdlib `csv`/`json`/`argparse`, built-in SQLite FTS5, existing `ezdxf`, `shapely`, `deepagents`, `langchain`).
- Building a web UI upload screen for CPWD CSV imports (CLI + library API only in Feature `006`; Workbench UI integration can follow later if desired).
- Attempting to fetch external XREF files over network shares or HTTP.
- Modifying `case_01`–`case_05` or `adv_01`–`adv_12` ground-truth expectations.

---

## Functional Requirements

- **FR-001:** Reduce Phase A Deep Agent outbound prompt + tool schema footprint below `num_ctx=4096` (target `≤ 2,500` tokens for a 12-element batch, `0` truncation events) while keeping `create_deep_agent()` and explicit `TodoListMiddleware`.
- **FR-002:** Provide `python rates_db.py import-rates --file <csv|json> --rate-book-id <id> ...` and Python API `import_rate_book(...)` with strict row validation, atomic SQLite transaction + rollback, and FTS5 index consistency.
- **FR-003:** Provide a deterministic 1,000-item synthetic Indian CPWD/DSR benchmark measuring FTS5 BM25 query latency (`< 50 ms`/query), top-3 recall (`≥ 0.95`), and `CATALOG_MISS_REVIEW` false-positive rate (`0%`).
- **FR-004:** Support recursive nested `INSERT` block expansion in `intake_chain.py` with cycle detection, configurable depth cap, and full affine transform (`insert`, `rotation`, `xscale`, `yscale`) propagation.
- **FR-005:** Support `HATCH` boundary loop area extraction (including hole/island deduction) when closed room polylines are unavailable.
- **FR-006:** Detect DXF `XREF` definitions/inserts (emitting warnings without crashing) and strictly isolate `MODELSPACE` from `PAPERSPACE` layouts.
- **FR-007:** Expand `sample_generator.py` with `adv_13_nested_blocks.dxf`, `adv_14_hatched_rooms.dxf`, and `adv_15_xref_paperspace.dxf` and integrate them into zero-GPU CI tests and `evals.py`.

---

## Status & Resolved Clarifications

All 4 planning clarifications are **resolved and locked** (`2026-12-28`):
1. **Import CLI, Validation & Isolation Policy:** `python rates_db.py import-rates --file <path.csv|path.json> --rate-book-id <ID> [--region ...] [--tier standard] [--gst-mode flat|category_slab] [--dry-run]`. Enforces all-or-nothing transactional rollback (`unit ∈ {m, m2, m3, nos, ls}`, `unit_rate >= 0`, `gst_pct ∈ [0, 28]`, `wastage_pct ∈ [0, 50]`), atomic upsert, `material_rates_fts` rebuild, and zero writes to `IN-BASE-2026` when targeting another `rate_book_id`. The 1,000-item synthetic CPWD/DSR benchmark runs inside `tmp_path` only (never bloating tracked `rates.db`).
2. **Phase A Trimming:** Preserve `create_deep_agent()` + explicit `TodoListMiddleware(...)` (`deepagents==0.7.56`), strip unused filesystem/subagent/shell tools (`read_file`, `task`, etc.) via `wrap_model_call` + minimal `RATE_TOOLS` (`batch_search_rate_catalog`, `lookup_rate_assembly`), and keep total Phase A prompt tokens strictly `< 2048` (`truncated=0`, target `agent_fallback_rate = 0.00%`).
3. **`HATCH` vs. Room Polyline Precedence:** Extract closed `HATCH` boundary areas (`m2`) on flooring/room layers **only** when closed `LWPOLYLINE`/snapped room polygons are absent for that zone/layer (zero double-counting on `case_01`–`case_03`).
4. **Nested `INSERT` Depth Cap & Layout Filtering:** Use `MAX_BLOCK_RECURSION_DEPTH = 4` with `visited_blocks` cycle detection and `virtual_entities()`/transform matrix expansion; parse `MODELSPACE` exclusively for geometry (ignoring `PAPERSPACE` title-block geometry) and emit structured warnings for unresolved `XREF`s without crashing.

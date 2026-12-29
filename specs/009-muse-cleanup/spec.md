# Feature Specification: PDF Timeouts, CAD Geometry Precision, Rate Integrity & Server Hardening

**Feature ID:** `009-muse-cleanup`  
**Milestone:** `M9`  
**Priority:** `P0`  
**Status:** Complete (`C1`–`C4` locked, `T001`–`T016` + live `07_bit_mesra` smoke test verified `2026-12-29`)  
**Target Modules:** `intake_chain.py`, `gpu_guard.py`, `rates_db.py`, `server.py`, `state_store.py`, `export_xlsx.py`, `overlay_renderer.py`, `master_graph.py`, `requirements.lock.txt`, `.github/workflows/ci-cpu.yml`, `tests/test_muse_cleanup.py`

---

## Overview & Grounding

The M8 post-audit backlog surfaced dense vector PDF intake stalls (`07_bit_mesra_brickwork_2pages.pdf` hanging on its single structured-output `ChatOllama` call until `gpu_guard`'s `600s` wall-clock timeout fired). A companion audit across `intake_chain.py`, `rates_db.py`, `server.py`, `gpu_guard.py`, `state_store.py`, `export_xlsx.py`, `overlay_renderer.py`, `requirements.lock.txt`, and `.github/workflows/ci-cpu.yml` identified focused hardening, geometry-precision, security, durability, and CI-gate gaps.

Feature `009-muse-cleanup` addresses all five workstreams with **zero new pip dependencies**, **zero schema-breaking renames**, and strict adherence to `.specify/memory/constitution.md` (`v1.0.1`, Articles I–VI, `<= 2200 MiB` steady / `<= 2300 MiB` peak VRAM on `qwen2.5:3b`):

1. **PDF Intake Read Timeout & Page-Cap Transparency (`intake_chain.py`, `gpu_guard.py`)**
2. **CAD Geometry & Block-Matching Precision (`intake_chain.py`)**
3. **Rate Catalog Integrity (`rates_db.py`, `server.py`, `master_graph.py`)**
4. **Server Security, Upload Validation & Durability (`server.py`, `gpu_guard.py`, `state_store.py`, `export_xlsx.py`, `overlay_renderer.py`)**
5. **Lockfile & CI Gate Polish (`requirements.lock.txt`, `.github/workflows/ci-cpu.yml`)**

---

## User Scenarios & Testing

### User Story 1 — PDF Intake Read Timeout & Page-Cap Transparency (Priority: P0)
As an operator processing dense multi-sheet PDFs (`07_bit_mesra_brickwork_2pages.pdf`), I want `ChatOllama` intake calls bounded by a configurable HTTP read timeout and page-cap truncations surfaced explicitly so jobs fail fast to HITL review instead of stalling until `gpu_guard`'s `600s` ceiling.

**Acceptance Scenarios:**
1. **Given** a PDF intake call whose `ChatOllama` request raises `httpx.ReadTimeout` (or `httpx.TimeoutException` / `TimeoutError`) after `OLLAMA_INTAKE_TIMEOUT_SEC` (default `120s`), **When** `_normalize_inventory()` runs, **Then** it catches the timeout cleanly without hanging, emits structured warning `PDF_LLM_TIMEOUT`, and escalates to HITL (`SCALE_UNKNOWN_REVIEW` when `units_detected == "unknown"`, or `NO_ELEMENTS_REVIEW` when `units_detected != "unknown"` per `C1`).
2. **Given** a PDF containing more pages than `MAX_PDF_PAGES` (e.g., 4 pages with `MAX_PDF_PAGES=2`), **When** `_parse_pdf_cpu()` runs, **Then** it processes only the capped page count and emits structured warning `PDF_PAGE_CAP_EXCEEDED` stating both total pages and omitted trailing pages instead of silently dropping them.

### User Story 2 — CAD Geometry & Block-Matching Precision (Priority: P0)
As a Quantity Surveyor ingesting real-world DXFs with curved walls, scaled/attributed opening blocks, overlapping rooms with inner shafts/courtyards, firm aliases, and non-billable annotation blocks, I want deterministic geometry and token-boundary classification so quantities are accurate and false door/wall matches never leak into the BOQ.

**Acceptance Scenarios:**
1. **Given** a DXF containing a `SPLINE` entity on a wall layer (or alias-mapped wall layer), **When** `_parse_dxf_cpu()` runs, **Then** it flattens the spline via `ezdxf` `spline.flattening(distance=...)`, scales segments to meters, and adds the resulting arc length to `curved_wall_len_by_subtype` (preserving firm-alias provenance).
2. **Given** a door or window `INSERT` block with `xscale`/`yscale` scaling (e.g., `xscale=2.0`, `yscale=1.0`, or mirrored `xscale=-1.0`) and no explicit `WIDTH`/`HEIGHT` ATTRIB, **When** `_parse_dxf_cpu()` computes opening dimensions, **Then** it multiplies the default opening width by `abs(xscale)` and height by `abs(yscale)` (treating negative mirror scale as positive magnitude).
3. **Given** CAD block attributes containing explicit unit suffixes or compound feet-inches (`WIDTH=90cm`, `WIDTH=900mm`, `WIDTH=3'-0"`), **When** `_dim_to_meters()` parses them, **Then** it returns `0.90 m`, `0.90 m`, and `0.9144 m` respectively (never misparsing `90cm` as `0.09 m` via the `> 20` mm heuristic).
4. **Given** overlapping room polygons, an outer room containing an inner courtyard/shaft hole, identical duplicate room polygons, or room/flooring/ceiling layers matched by a firm alias, **When** `_parse_dxf_cpu()` computes room and ceiling areas, **Then** inner holes are subtracted (`ROOM_HOLE_SUBTRACTED`), overlaps are deduplicated via Shapely `unary_union` (`ROOM_OVERLAP_DEDUPLICATED`), identical duplicates do not cancel to `0 m²`, and matched firm-alias subtypes are preserved instead of overwritten by defaults.
5. **Given** block `INSERT` names such as `DOMAIN_MARKER` or `FIX-LED-PNL`, **When** `_infer_block_meta()` runs using token/word-boundary matching, **Then** `DOMAIN_MARKER` NEVER classifies as `door` (it becomes `("other", "domain_marker")` with `UNMAPPED_BLOCK_INSERT` warning per `C3`), `FIX-LED-PNL` classifies as `("fixture", "led_panel_18w")`, and unmapped unknown `INSERT`s cannot silently become billable without a firm alias or HITL assignment.

### User Story 3 — Rate Catalog Integrity (Priority: P1)
As a Quantity Surveyor managing regional and customized rate books in `rates.db`, I want case-insensitive `rate_book_id` handling, deterministic ambiguity reporting, and non-destructive seeding so custom rates are never wiped and ambiguous matches are never silently hidden.

**Acceptance Scenarios:**
1. **Given** lowercase or whitespace-padded `rate_book_id` values (e.g., `"in-base-2026"`, `" in-blr-std-2026 "`), **When** any read or write helper in `rates_db.py` (or API/graph entry point) is called, **Then** `rate_book_id` is normalized via `strip().upper()` consistently so retrieval and writes never miss due to casing.
2. **Given** an ambiguous lookup (e.g., empty subtype with multiple matching category rows, or tied top BM25 FTS5 scores), **When** `find_best_rate()` / `find_exact_rate()` runs, **Then** it selects a deterministic tie-break winner (`ORDER BY rate_code ASC`) and attaches explicit ambiguity metadata (`ambiguous=True`, `ambiguity_warning`, `candidate_rate_codes`) plus an `AMBIGUOUS_RATE_MATCH` log warning instead of a silent alphabetical `LIMIT 1` (per `C4`).
3. **Given** an existing `rates.db` where a user has customized `WALL-BRK-200` to `1999.0` and deleted `WIN-FIX-900`, **When** `init_rates_db(force_reseed=False)` runs, **Then** missing seed row `WIN-FIX-900` is restored idempotently while customized `WALL-BRK-200` stays `1999.0` (overwriting occurs only when `force_reseed=True`). Already fully seeded databases remain a zero-write no-op (`mtime_ns` unchanged).

### User Story 4 — Server Security, Upload Validation & Durability (Priority: P0)
As an operator running the FastAPI server locally or behind an API key, I want path-traversal protection on `/generate-boq`, full-entropy `thread_id`s with double-resume locking, upload magic-byte verification, non-blocking DWG conversion, stale upload cleanup, atomic artifact writes, and crash-orphan recovery.

**Acceptance Scenarios:**
1. **Given** `POST /generate-boq` receives an out-of-root `file_path` (e.g., `"/etc/passwd"`, `"C:\\Windows\\win.ini"`, `"../server.py"`), **When** `_validate_blueprint_path()` resolves it against allowed roots (`samples/`, `UPLOADS_DIR`, plus comma-separated `BOQ_ALLOWED_ROOTS`) via `Path.resolve().is_relative_to(...)` BEFORE calling `exists()`, **Then** the request is rejected with `HTTP 403`. Valid paths within allowed roots proceed (missing in-root paths return `HTTP 404`).
2. **Given** a new workflow run via `/generate-boq` or `run_boq_workflow()`, **When** a `thread_id` is generated, **Then** it uses full 128-bit UUIDv4 hex entropy (`boq-<32hex>` per `C2`).
3. **Given** two concurrent `POST /resume-boq` requests targeting the same paused `thread_id`, **When** the first claims the resume lock via `gpu_guard.try_claim_resume(thread_id)`, **Then** the second is immediately rejected with `HTTP 409`.
4. **Given** `POST /generate-boq/upload` receives a spoofed file (`.pdf` without `%PDF-`, `.dwg` without `AC10`, or `.dxf` lacking binary/ASCII DXF signatures), **When** streaming finishes within `MAX_UPLOAD_BYTES` (so oversized uploads still return `HTTP 413`), **Then** magic-byte validation rejects the spoofed file with `HTTP 400` and deletes the temporary upload file.
5. **Given** a valid `.dwg` upload, **When** `server.py` runs ODA/LibreCAD conversion, **Then** `convert_dwg_to_dxf_cpu` runs off the event loop via `await asyncio.to_thread(...)`.
6. **Given** stale files or `conv_*` directories older than `UPLOAD_TTL_HOURS` (default `24.0`) in `UPLOADS_DIR`, **When** `cleanup_stale_uploads()` runs (including at server startup), **Then** expired entries are removed while fresh files remain untouched.
7. **Given** `.xlsx` or `.svg` artifact generation where writing or `os.replace()` fails mid-way, **When** `build_boq_workbook()` or `render_traceability_overlay()` runs, **Then** writes go through a same-directory temp file + `os.replace()`, leaving any pre-existing target file intact with zero leaked temp files.
8. **Given** `boq_state.db` contains crash-orphaned `queued` or `running` rows (alongside `interrupted` and `completed` rows), **When** the FastAPI server starts (`lifespan()`), **Then** `reconcile_orphaned_jobs()` transitions only `queued`/`running` rows to `failed` with a recovery error and `finished_at` timestamp, leaving `interrupted` and `completed` untouched.

### User Story 5 — Lockfile & CI Gate Polish (Priority: P2)
As a maintainer running zero-GPU CI on Windows runners, I want `requirements.lock.txt` readable as clean UTF-8 and CI to verify both dependency consistency and deterministic eval gates automatically.

**Acceptance Scenarios:**
1. **Given** `requirements.lock.txt` is currently UTF-16LE with BOM (`6,886` bytes, `177` lines), **When** converted to UTF-8 (no BOM, LF) with `--extra-index-url https://download.pytorch.org/whl/cu124` and a brief header comment documenting CUDA-only pins (`torch==2.6.0+cu124`, `torchvision==0.21.0+cu124`) vs. CPU CI (`requirements-cpu.txt`), **Then** tools and CI scripts decode it cleanly as UTF-8 and the CUDA lockfile is directly installable as-is.
2. **Given** `.github/workflows/ci-cpu.yml` runs on push/PR, **When** the `cpu-tests` job executes, **Then** it additionally runs `python -m pip check` and `python evals.py --offline --deterministic --subset all` after `pytest -m "not gpu" -v`.

---

## Functional Requirements

- **FR-001 (PDF Read Timeout):** Add `timeout_sec: float | None = None` to `gpu_guard.build_chat_ollama()` wiring `client_kwargs={"timeout": httpx.Timeout(connect=10.0, read=float(timeout_sec), write=30.0, pool=10.0)}`. Pass `OLLAMA_INTAKE_TIMEOUT_SEC` (default `120.0`) inside `intake_chain._normalize_inventory()`. Catch `(httpx.TimeoutException, TimeoutError)`, emit `PDF_LLM_TIMEOUT`, and escalate to HITL (`SCALE_UNKNOWN_REVIEW` / `NO_ELEMENTS_REVIEW`).
- **FR-002 (PDF Page-Cap Warning):** In `intake_chain._parse_pdf_cpu()`, whenever `len(doc) > page_count`, emit structured warning `PDF_PAGE_CAP_EXCEEDED` reporting total pages, processed pages, and omitted trailing pages.
- **FR-003 (`SPLINE` Wall Length Extraction):** Handle `etype == "SPLINE"` on wall/alias-wall layers in `_parse_dxf_cpu()` using `ent.flattening(distance=max(1e-4, 0.01 / max(scale, 1e-6)))`, accumulating metric length into `curved_wall_len_by_subtype` with alias provenance.
- **FR-004 (Block `xscale`/`yscale` & Attribute Unit Parsing):** Upgrade `_dim_to_meters()` to parse compound feet-inches (`3'-0"`, `3'-6 1/2"`), explicit `mm`/`cm`/`m`/`ft`/`'`/`in`/`"` suffixes (never invoking the `val > 20 -> mm` heuristic when an explicit unit suffix is present), thousands commas (`1,200 mm`), and optional leading `KEY=` prefixes. Apply `abs(xscale)` to width (when `"WIDTH" not in attrs`) and `abs(yscale)` to height (when `"HEIGHT" not in attrs`) including default opening widths/heights.
- **FR-005 (Room Deduplication, Hole Subtraction & Alias Subtype Preservation):** In `_parse_dxf_cpu()` / `_polygonize_rooms_cpu()`, subtract contained inner courtyard/shaft holes (`outer.covers(inner)` and `inner.area < outer.area * 0.999` → `ROOM_HOLE_SUBTRACTED`), deduplicate overlaps with Shapely `unary_union` (`ROOM_OVERLAP_DEDUPLICATED`), ensure identical duplicate polygons do not cancel to `0 m²`, and preserve matched firm-alias subtypes for room/flooring/ceiling elements.
- **FR-006 (Token/Word-Boundary Block Matching):** Add `_tokenize_cad_name()` and refactor `_infer_block_meta(block_name, layer)` to match whole tokens (splitting separators, CamelCase, and alpha/digit boundaries), require a door token (`DOOR`, `DOORS`, `PUERTA`, `PORTA`, `ABERTURA`, `ABERTURAS`) for `GLS`/`GLASS`/`FIRE`/`PNL`/`MAIN`, evaluate `LED` fixture before door fallbacks (`FIX-LED-PNL` → `fixture/led_panel_18w`), and emit `UNMAPPED_BLOCK_INSERT` for unknown non-anonymous `INSERT`s keeping them as `category="other"` (per `C3`).
- **FR-007 (Normalized `rate_book_id`):** Add `_normalize_rate_book_id()` (`strip().upper()`) and apply it consistently across all read/write helpers, `@tool` wrappers, `prefetch_shortlist`, and `import_rate_book` in `rates_db.py`, plus propagate canonical `book["rate_book_id"]` in `server.py` and `master_graph.py`.
- **FR-008 (Deterministic Tie-Break & Ambiguity Metadata):** Replace silent `LIMIT 1` tie-breaking in `find_exact_rate()` and `find_best_rate()` with deterministic `ORDER BY rate_code ASC`, attaching `ambiguous`, `ambiguity_warning`, and `candidate_rate_codes` metadata and emitting `AMBIGUOUS_RATE_MATCH` log warning on ties/multi-match category-only lookups (per `C4`).
- **FR-009 (Non-Destructive `init_rates_db()`):** Extend fast-path check to verify `provisional_rates` row count (preserving `mtime_ns` no-op). When seeding with `force_reseed=False`, use `INSERT OR IGNORE` across all 5 seed tables so user-customized rows survive while missing seed rows/books are inserted; reserve `ON CONFLICT DO UPDATE` for `force_reseed=True`.
- **FR-010 (Path Allowlist on `/generate-boq`):** Validate `file_path` against resolved allowed roots (`samples/`, `UPLOADS_DIR`, comma-separated `BOQ_ALLOWED_ROOTS`) using `Path.resolve().is_relative_to(...)` BEFORE `exists()`; return `HTTP 403` for out-of-root paths and `HTTP 404` for missing in-root paths.
- **FR-011 (Full-Entropy `thread_id` & Double-Resume Guard):** Generate full 128-bit UUIDv4 hex `thread_id` (`boq-<32hex>` per `C2`) in `server.py` and `master_graph.py`. Add synchronous `try_claim_resume()` / `release_resume()` on `GPUGuard` so concurrent double-resumes on the same `thread_id` immediately return `HTTP 409`.
- **FR-012 (Upload Magic Bytes, Async DWG & TTL Cleanup):** Validate uploaded file headers after chunked size-cap streaming (`413` preserved) and before DWG conversion (`.pdf` → `b"%PDF-"`, `.dwg` → `b"AC10"`, `.dxf` → binary sentinel or valid ASCII DXF signature; reject spoofed files with `HTTP 400` and delete temp file). Run `convert_dwg_to_dxf_cpu` via `await asyncio.to_thread(...)`. Add `cleanup_stale_uploads(uploads_dir=None, max_age_hours=None)` (`UPLOAD_TTL_HOURS`, default `24.0`) invoked via `asyncio.to_thread` at startup.
- **FR-013 (Atomic `.xlsx` & `.svg` Writes):** Write `.xlsx` (`export_xlsx.py`) and `.svg` (`overlay_renderer.py`) to a temp file in the target directory (closing the handle before Windows `wb.save()` / `os.replace()`), `flush()` + `fsync()` for `.svg`, then atomically swap via `os.replace()`, cleaning up the temp file on any error.
- **FR-014 (Orphaned Job Startup Reconciliation):** Add `reconcile_orphaned_jobs(db_path=None, *, reason=...) -> int` in `state_store.py` marking `queued`/`running` rows as `failed` inside `BEGIN IMMEDIATE`, invoked during `server.py` `lifespan()` right after `init_state_store()`.
- **FR-015 (Lockfile UTF-8 & CI Gates):** Convert `requirements.lock.txt` from UTF-16LE BOM to UTF-8 (no BOM, LF) with `--extra-index-url https://download.pytorch.org/whl/cu124` and CUDA-only pin documentation header. Add `python -m pip check` and `python evals.py --offline --deterministic --subset all` steps to `.github/workflows/ci-cpu.yml`.

---

## Edge Cases & Zero-Regression Floor

- **Baseline fixtures:** `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`) MUST remain at `0.00%` error; all `112` existing zero-GPU tests MUST continue passing.
- **Upload error precedence:** Extension check (`400`) → chunked size-cap streaming (`413`, preserving `test_integrity_invariants.py:478`) → magic-byte validation (`400`, deleting temp file) → async DWG conversion (`422`).
- **Existing `test_zero_gpu_guard.py`:** Already-seeded `rates.db` + `rates_fallback.json` MUST remain untouched (`mtime_ns` unchanged) when `init_rates_db()` is called.
- **Unmapped `INSERT` compatibility:** `tests/test_feedback_aliases.py` (`CUSTOM_OPENING`), `tests/test_real_world_hardening.py` (`*o1`/`A$C123`), and `samples/adv_11_out_of_catalog_specialty.dxf` (`FIX-CHILLER-50TR`) expect `category="other"` flowing to `CATALOG_MISS_REVIEW` HITL unless overridden by firm alias.
- **Zero new pip dependencies:** Strictly stdlib (`asyncio`, `os`, `re`, `shutil`, `tempfile`, `time`, `uuid`, `pathlib`) + already-locked `httpx`, `ezdxf`, `shapely`, `pymupdf`, `openpyxl`.
- **Zero eager `torch` import:** `"torch" not in sys.modules` on all vector, export, overlay, and CPU test paths.

---

## Non-Goals

- Changing or swapping `qwen2.5:3b`, or raising `num_ctx` above `4096`.
- Adding deterministic PDF schedule/table pre-extraction (deferred past `009` to keep scope tight).
- Installing or upgrading any pip dependency in `.venv` or `requirements-cpu.txt`.
- Changing SQLite schema tables/columns or breaking `schemas.py` public models.
- Implementing user authentication/RBAC beyond the existing optional `BOQ_API_KEY` guard.

---

## Resolved Decisions (`C1`–`C4`, Locked `2026-12-29`)

1. **`C1` — Behavior on `PDF_LLM_TIMEOUT` (Option A Locked):** Fail closed to HITL with `elements=[]` and `PDF_LLM_TIMEOUT` (plus `NO_ARCHITECTURAL_ELEMENTS` when `units_detected != "unknown"` so `validator.py` routes to `NO_ELEMENTS_REVIEW` / `SCALE_UNKNOWN_REVIEW` without touching `validator.py`).
2. **`C2` — Full-Entropy `thread_id` Format (Option A Locked):** `boq-<32hex>` (`f"boq-{uuid.uuid4().hex}"`) — full 128-bit UUIDv4 entropy while preserving the human-readable `boq-` prefix.
3. **`C3` — Unmapped Unknown `INSERT` Handling (Option A Locked):** Emit as `category="other"` with structured warning `UNMAPPED_BLOCK_INSERT` so it escalates to `CATALOG_MISS_REVIEW` HITL without silent pricing (preserves `test_feedback_aliases.py`, `test_real_world_hardening.py`, and `adv_11`).
4. **`C4` — Ambiguous `find_best_rate()` Return Semantics (Option A Locked):** Return deterministic `ORDER BY rate_code ASC` winner annotated with `ambiguous=True`, `ambiguity_warning`, and `candidate_rate_codes` (plus `AMBIGUOUS_RATE_MATCH` log warning).

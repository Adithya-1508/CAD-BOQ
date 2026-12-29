# Tasks: PDF Timeouts, CAD Geometry Precision, Rate Integrity & Server Hardening

**Feature ID:** `009-muse-cleanup`  
**Milestone:** `M9`  
**Prerequisite:** Owner resolves `[NEEDS CLARIFICATION]` `C1`–`C4` in [spec.md](./spec.md) before starting `T001`.

---

## Phase 1 — Setup & Clarifications
- [x] `T001` Lock `C1`–`C4` decisions (Option A for all) in [spec.md](./spec.md), [plan.md](./plan.md), [data-model.md](./data-model.md), and [contracts/muse-cleanup.md](./contracts/muse-cleanup.md).

## Phase 2 — User Story 1: PDF Intake Read Timeout & Page-Cap Transparency (P0)
- [x] `T002` Add `timeout_sec: float | None = None` to `gpu_guard.build_chat_ollama()` wiring `client_kwargs={"timeout": httpx.Timeout(connect=10.0, read=float(timeout_sec), write=30.0, pool=10.0)}`.
- [x] `T003` In `intake_chain.py`, pass `OLLAMA_INTAKE_TIMEOUT_SEC` (default `120`) in `_normalize_inventory()` with a hard `concurrent.futures.ThreadPoolExecutor` wall-clock timeout + streaming `httpx` socket close on timeout (because `ChatOllama` streams NDJSON chunks), catch `(httpx.TimeoutException, TimeoutError)` cleanly emitting `PDF_LLM_TIMEOUT` and failing closed to HITL (`SCALE_UNKNOWN_REVIEW` / `NO_ELEMENTS_REVIEW` per `C1`), and emit `PDF_PAGE_CAP_EXCEEDED` in `_parse_pdf_cpu()` when `len(doc) > MAX_PDF_PAGES`.

## Phase 3 — User Story 2: CAD Geometry & Block-Matching Precision (P0)
- [x] `T004` Add `SPLINE` wall length extraction via `ent.flattening(distance=...)` in `intake_chain._parse_dxf_cpu()`, accumulating scaled metric length into `curved_wall_len_by_subtype` with firm-alias provenance.
- [x] `T005` Upgrade `intake_chain._dim_to_meters()` for compound feet-inches (`3'-0"`, `3'-6 1/2"`), explicit `mm`/`cm`/`m`/`ft`/`'`/`in`/`"` suffixes (suppressing `val > 20 -> mm` heuristic when explicit suffix present), thousands commas, and optional `KEY=` prefix; apply `abs(xscale)`/`abs(yscale)` to opening `width_m`/`height_m` (including default opening dims) when `WIDTH`/`HEIGHT` ATTRIB absent.
- [x] `T006` Update room/ceiling handling in `intake_chain._parse_dxf_cpu()` / `_polygonize_rooms_cpu()` to subtract contained inner courtyard/shaft holes (`ROOM_HOLE_SUBTRACTED`, guarding identical duplicates), deduplicate overlaps with Shapely `unary_union` (`ROOM_OVERLAP_DEDUPLICATED`), and preserve matched firm-alias subtypes verbatim.
- [x] `T007` Add `_tokenize_cad_name()` and refactor `intake_chain._infer_block_meta()` for token/word-boundary matching (door modifiers require door token; `LED` fixture checked before door fallbacks so `FIX-LED-PNL` → `fixture/led_panel_18w`; `DOMAIN_MARKER` → `("other", "domain_marker")` + `UNMAPPED_BLOCK_INSERT` warning per `C3`).

## Phase 4 — User Story 3: Rate Catalog Integrity (P1)
- [x] `T008` `[P]` Add `_normalize_rate_book_id()` (`strip().upper()`) across all reads/writes, `@tool` wrappers, `prefetch_shortlist`, and `import_rate_book` in `rates_db.py` (and propagate canonical `book["rate_book_id"]` in `server.py` and `master_graph.py`).
- [x] `T009` Update `rates_db.py`: deterministic `ORDER BY rate_code ASC` tie-breaking with `ambiguous`/`candidate_rate_codes`/`ambiguity_warning` metadata + `AMBIGUOUS_RATE_MATCH` log warning in `find_exact_rate()`/`find_best_rate()` (per `C4`), and non-destructive `init_rates_db()` (`INSERT OR IGNORE` by default, `ON CONFLICT DO UPDATE` only when `force_reseed=True`, scoping fast-path counts strictly to seed books while preserving zero-write `mtime_ns` no-op on tracked `rates.db`).

## Phase 5 — User Story 4: Server Security, Upload Validation & Durability (P0)
- [x] `T010` Add `_get_allowed_roots()` (`samples/`, `UPLOADS_DIR`, comma-separated `BOQ_ALLOWED_ROOTS`) and `_validate_blueprint_path()` (`is_relative_to()` before `exists()`, `HTTP 403` out-of-root / `404` missing in-root) to `server.py`.
- [x] `T011` Switch `thread_id` generation to full 128-bit UUIDv4 hex (`boq-<32hex>` per `C2`) in `server.py` and `master_graph.py`; add synchronous `try_claim_resume()` / `release_resume()` on `GPUGuard` (`gpu_guard.py`) and enforce `HTTP 409` on concurrent double-resumes in `server.py`.
- [x] `T012` Add `_validate_upload_magic()` (`%PDF-`, `AC10`, binary/ASCII DXF; `HTTP 400` + unlink temp file **after** `413` size check), run DWG conversion via `await asyncio.to_thread(convert_dwg_to_dxf_cpu, ...)`, and add `cleanup_stale_uploads()` (`UPLOAD_TTL_HOURS=24`, invoked via `asyncio.to_thread` at startup) in `server.py`.
- [x] `T013` `[P]` Implement same-directory temp file + `os.replace()` atomic writes in `export_xlsx.build_boq_workbook()` and `overlay_renderer.render_traceability_overlay()` (`fsync` for `.svg`, close handle before save/replace on Windows, clean temp file on error); add `state_store.reconcile_orphaned_jobs()` and call it in `server.py` `lifespan()`.

## Phase 6 — User Story 5: Lockfile & CI Gate Polish (P2)
- [x] `T014` `[P]` Convert `requirements.lock.txt` from UTF-16LE BOM to clean UTF-8 (no BOM, LF) with `--extra-index-url https://download.pytorch.org/whl/cu124` and CUDA-only pin header comment, and add `python -m pip check` + `python evals.py --offline --deterministic --subset all` steps to `.github/workflows/ci-cpu.yml`.

## Phase 7 — Verification & Test Suite
- [x] `T015` Create `tests/test_muse_cleanup.py` implementing all 12 contract test functions covering every vector in [contracts/muse-cleanup.md](./contracts/muse-cleanup.md).
- [x] `T016` Run full zero-GPU verification gate & live smoke test:
  - `pytest -m "not gpu" -q`: **`124 passed`** (112 existing + 12 `test_muse_cleanup.py`, incl. streaming wall-clock abort check).
  - `pip check`: **`No broken requirements found.`**
  - `evals.py --offline --deterministic --subset all`: **`exit 0`, `7/7` Go/No-Go `true`, `0.00%` agent fallback rate**.
  - Live `real_world_inputs/07_bit_mesra_brickwork_2pages.pdf` smoke test: **`219.76s` → `interrupted`** (`retry_count=0`, `agent_fallback_used=false`, `thread_id=boq-89ffa8e9120f45d586cd3a6affc99423` `len=36`, warnings `OCR_SUBPROCESS_TIMEOUT` + `PDF_LLM_TIMEOUT` + `NO_ARCHITECTURAL_ELEMENTS`, issue `NO_ELEMENTS_REVIEW`, `GET /health` `200`, VRAM `2075/4096 MiB`).
  - `"torch" not in sys.modules` verified; zero churn in `rates.db`, `rates_fallback.json`, `samples/`, `boq_state.db`, or `outputs/`.

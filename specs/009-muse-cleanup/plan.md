# Implementation Plan: PDF Timeouts, CAD Geometry Precision, Rate Integrity & Server Hardening

**Feature ID:** `009-muse-cleanup`  
**Milestone:** `M9`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [contracts/muse-cleanup.md](./contracts/muse-cleanup.md)  
**Tasks:** [tasks.md](./tasks.md)

---

## Constitution Check (Articles I–VI)

| Article | Requirement | Compliance Plan | Status |
| :--- | :--- | :--- | :---: |
| **I — Deterministic First, AI Second** | Pure Python handles ~80% parsing, geometry cleanup, and 100% of arithmetic; no LLM fabrication | `SPLINE` flattening, `xscale`/`yscale` opening math, explicit attribute unit parsing, Shapely room `unary_union`/hole subtraction, token-boundary block matching, and rate normalization/ambiguity flags are 100% pure Python; `PDF_LLM_TIMEOUT` fails closed without fabricating quantities | PASS |
| **II — Strict Schema Enforcement** | Pydantic v2 (`extra="forbid"`), `method="json_schema"`, additive `BOQWorkflowState` | Zero breaking changes to `schemas.py`, `BOQWorkflowState`, or SQLite tables; all LLM structured outputs retain `method="json_schema"` and `temperature=0.0` | PASS |
| **III — Single-Model 4 GB VRAM Ceiling** | `qwen2.5:3b`, `num_ctx=4096`, `steady ≤ 2200 MiB`, `peak ≤ 2300 MiB`, serialized `GPUGuard` | `OLLAMA_INTAKE_TIMEOUT_SEC=120` prevents single dense PDF calls from pinning the single-worker `GPUGuard` queue for `600s`; no second model; `asyncio.Semaphore(1)` preserved | PASS |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector** | `PaddleOCR(device="cpu")`, no eager `torch` import on vector/CI paths | All geometry, magic-byte, TTL, atomic-write, and rate changes are pure CPU stdlib / existing locked libs (`httpx`, `ezdxf`, `shapely`, `openpyxl`); `"torch" not in sys.modules` preserved | PASS |
| **V — Dual Validator Gate & Fail-Fast HITL** | Pure Python runs before semantic audit; `MAX_RETRIES=2`; immediate HITL on non-retryable codes | `PDF_LLM_TIMEOUT` escalates cleanly to `SCALE_UNKNOWN_REVIEW` / `NO_ELEMENTS_REVIEW` at `retry_count=0`; unmapped `INSERT`s escalate to `CATALOG_MISS_REVIEW` without silent pricing | PASS |
| **VI — Brownfield Preservation & 5-Layer Separation** | Preserve working stack, zero new pip deps, `case_01`/`case_02` at `0.00%` error | Zero new pip deps; preserves all public symbols, monkeypatch seams, `test_zero_gpu_guard.py` mtime no-op, `test_integrity_invariants.py` `413` behavior, and `0.00%` error on `case_01`/`case_02` | PASS |

---

## Module-by-Module Design (Grounded in Exact Symbols & Verified Facts)

### 1. `gpu_guard.py`
- **`build_chat_ollama(..., timeout_sec: float | None = None)`:**
  - Verified against `.venv`: `langchain_ollama.ChatOllama` accepts `client_kwargs={"timeout": httpx.Timeout(connect=10.0, read=float(timeout_sec), write=30.0, pool=10.0)}` and propagates it directly to `llm._client._client.timeout`.
  - Only attach `client_kwargs` when `timeout_sec is not None` and `timeout_sec > 0` so existing callers retain defaults unchanged.
- **Atomic resume claim on `GPUGuard`:**
  - Add `self.active_resumes: set[str] = set()`.
  - Add synchronous helpers `try_claim_resume(thread_id: str) -> bool` (returns `False` if already present, else adds and returns `True`) and `release_resume(thread_id: str) -> None` (`discard`).
  - Release claimed resume IDs inside `_worker_loop()` `finally:` block and in `stop()` queue drain so no thread remains permanently locked on error, timeout, or shutdown.

### 2. `intake_chain.py`
- **PDF read timeout (`OLLAMA_INTAKE_TIMEOUT_SEC`, default `120.0`):**
  - Import `httpx` (already pinned in `requirements-cpu.txt`: `httpx==0.29.0`).
  - In `_normalize_inventory()`, resolve `timeout_sec = float(os.getenv("OLLAMA_INTAKE_TIMEOUT_SEC", "120"))` and call `build_chat_ollama(temperature=0.0, timeout_sec=timeout_sec)`.
  - Catch `except (httpx.TimeoutException, TimeoutError) as exc:` BEFORE the generic `Exception` fallback:
    - Append `f"PDF_LLM_TIMEOUT: intake structured output timed out after {timeout_sec:.0f}s ({type(exc).__name__}); escalating to HITL."`.
    - Per `C1` Option A (recommended): return `RawCADInventory(..., elements=[], warnings=...)` with `NO_ARCHITECTURAL_ELEMENTS` appended when `payload["units_detected"] != "unknown"`, ensuring `validator.py` routes cleanly to `SCALE_UNKNOWN_REVIEW` or `NO_ELEMENTS_REVIEW` with **zero change to `validator.py`**.
- **PDF page-cap warning (`_parse_pdf_cpu()`):**
  - Record `total_pages = len(doc)` before slicing `page_count = min(total_pages, max(1, max_pages))`.
  - Whenever `total_pages > page_count`, append:
    `f"PDF_PAGE_CAP_EXCEEDED: processed {page_count} of {total_pages} pages (omitted {total_pages - page_count} trailing page(s); MAX_PDF_PAGES={max_pages})."`.
- **`SPLINE` wall length extraction (`_parse_dxf_cpu()`):**
  - Add `elif etype == "SPLINE":` inside `_process_entity()`.
  - When `(alias_hit is not None and alias_hit["category"] == "wall") or (alias_hit is None and _is_wall_layer(layer_u))`:
    - Determine `subtype` and record `wall_alias_provenance[subtype]` + `FIRM_ALIAS_APPLIED` warning if aliased.
    - Flatten with `tol = max(1e-4, 0.01 / max(scale, 1e-6))` via `pts = [(float(p.x) * scale, float(p.y) * scale) for p in ent.flattening(distance=tol)]`.
    - Sum Euclidean segment lengths `math.hypot(p2[0] - p1[0], p2[1] - p1[1])` and accumulate into `curved_wall_len_by_subtype[subtype]` when `> 0.02 m`.
- **Attribute unit parsing (`_dim_to_meters(raw_val, scale_hint)`):**
  - Strip optional leading `KEY=` prefix (e.g., `"WIDTH=90cm"` → `"90cm"`).
  - Parse compound feet-inches (`3'-0"`, `3'-6 1/2"`) before scalar parsing.
  - Strip thousands commas between digits (`1,200 mm` → `1200 mm`).
  - Match explicit unit suffix (`mm`, `cm`, `m`, `ft`, `'`, `in`, `"`) via regex:
    - Apply exact multiplier (`mm: 0.001`, `cm: 0.01`, `m: 1.0`, `ft/' : 0.3048`, `in/" : 0.0254`).
    - **Only** apply the `val > 20 and unit_mult == 1.0 -> val * 0.001` heuristic when **no** explicit unit suffix was supplied (`"90cm"` → `0.90 m`, NEVER `0.09 m`).
- **Block `xscale`/`yscale` opening dimensions (`_process_entity()`, `INSERT` branch):**
  - Compute `xscale = abs(float(getattr(ent.dxf, "xscale", 1.0) or 1.0))` and `yscale = abs(float(getattr(ent.dxf, "yscale", 1.0) or 1.0))`.
  - When `"WIDTH" not in attrs` and `xscale not in (0.0, 1.0)`: scale resolved `width_m` (or default `dw` for `door`/`window`) by `xscale`.
  - When `"HEIGHT" not in attrs` and `yscale not in (0.0, 1.0)`: scale resolved `height_m` (or default `dh` for `door`/`window`) by `yscale`.
  - Mirrored inserts (`xscale=-1.0`, `yscale=1.0`) yield `abs(-1.0) == 1.0` (unscaled magnitude).
- **Room `unary_union`, inner hole subtraction & firm-alias subtype preservation:**
  - Extend `explicit_rooms` entries to carry `(layer, pts, alias_category, alias_subtype)` and track ceiling alias subtype (`ceiling_alias_subtype`) instead of hardcoding `"vitrified_tile_flooring"` / `"acoustic_grid_ceiling"`.
  - Group explicit room polygons by `(effective_category, effective_subtype)`:
    - Repair invalid rings with `make_valid()`.
    - Sort polygons descending by area; subtract strictly smaller contained polygons (`outer.covers(inner)` and `inner.area < outer.area * 0.999`) so courtyard/shaft holes deduct cleanly (`ROOM_HOLE_SUBTRACTED`) while identical-area duplicates never cancel to `0 m²`.
    - Apply `shapely.ops.unary_union()` across remaining polygons in each group; if union area `< sum(individual_areas) - 1e-3`, emit `ROOM_OVERLAP_DEDUPLICATED`.
  - Emit one `ExtractedElement` per distinct `(category, subtype)` group (preserving `RM-001` when a single default group exists for full backward compatibility on `case_01`–`03` and `adv_01`–`15`).
- **Token/word-boundary block matching (`_tokenize_cad_name()` + `_infer_block_meta()`):**
  - `_tokenize_cad_name(text)`: insert spaces at CamelCase and alpha/digit boundaries, split on non-alphanumeric separators (`_`, `-`, spaces, punctuation), uppercase tokens into a `set[str]`.
  - Example: `"DOMAIN_MARKER"` → `{"DOMAIN", "MARKER"}` (contains neither `"MAIN"` nor `"DOOR"`). `"FIX-LED-PNL"` → `{"FIX", "LED", "PNL"}`.
  - Precedence rules:
    1. Fixture tokens (`WC`, `BASIN`, `SINK`, `LED`) evaluated **before** door modifiers so `FIX-LED-PNL` → `("fixture", "led_panel_18w")`.
    2. Door modifiers (`GLS`/`GLASS`, `FIRE`, `PNL`/`MAIN`) require an explicit door token (`DOOR`, `DOORS`, `PUERTA`, `PORTA`, `ABERTURA`, `ABERTURAS`) in the token set.
    3. Window tokens (`WIN`, `WINDOW`, `WINDOWS`, `GLAZ`, `JANELA`, `VENTANA`) with `UPVC` / `FIX` modifiers.
    4. Unmapped non-anonymous blocks return `("other", normalized_name)` and emit `UNMAPPED_BLOCK_INSERT` warning (per `C3` Option A, preserving `test_feedback_aliases.py`, `test_real_world_hardening.py`, and `adv_11`).

### 3. `rates_db.py`
- **`_normalize_rate_book_id(rate_book_id: str) -> str`:** `(rate_book_id or DEFAULT_RATE_BOOK_ID).strip().upper()`.
  - Applied consistently in `get_rate_book`, `get_all_rates`, `list_provisional_rates`, `get_provisional_rate_by_code`, `get_rate_by_code`, `get_assembly`, `find_assembly_for_element`, `search_rate_catalog_fts`, `get_catalog_hints`, `find_exact_rate`, `find_best_rate`, `lookup_material_rate`, `search_rate_catalog`, `list_rate_categories`, `batch_search_rate_catalog`, `lookup_rate_assembly`, `prefetch_shortlist`, and `import_rate_book`.
- **Ambiguity metadata & deterministic tie-breaking (`find_exact_rate()`, `find_best_rate()`):**
  - Remove silent `LIMIT 1` in `find_exact_rate()` and category-only branch of `find_best_rate()`; query with `ORDER BY rate_code ASC` and inspect all matching rows.
  - For FTS5 hits in `find_best_rate()`, detect ties where the top hit and subsequent hit(s) share identical `(non_cat_overlap, token_overlap)` and `abs(relevance - top_relevance) <= 1e-4`.
  - When `len(candidates) > 1` (per `C4` Option A):
    - Return winner `candidates[0]` enriched with `"ambiguous": True`, `"candidate_rate_codes": [r["rate_code"] for r in candidates]`, and `"ambiguity_warning": f"AMBIGUOUS_RATE_MATCH: ..."`.
    - Log `logger.warning("AMBIGUOUS_RATE_MATCH: ...")`.
- **Non-destructive `init_rates_db()`:**
  - Keep existing fast-path check (`rb_cnt`, `r_cnt`, `a_cnt`) **without** requiring `provisional_rates` in the fast-path so the tracked `rates.db` (which does not yet physically contain `provisional_rates`) remains a zero-write no-op (`test_zero_gpu_guard.py` passes and zero git churn on `rates.db`).
  - When `force_reseed=False`: replace `ON CONFLICT(...) DO UPDATE SET ...` with `INSERT OR IGNORE INTO ...` across all 5 seed tables (`rate_books`, `material_rates_v2`, `rate_assemblies`, `rate_assembly_members`, `provisional_rates`) so customized rows survive while missing seed rows/books are added idempotently.
  - When `force_reseed=True`: retain `ON CONFLICT(...) DO UPDATE SET ...` for explicit full reset.

### 4. `server.py` & `master_graph.py`
- **Allowed-root path check (`_get_allowed_roots()`, `_validate_blueprint_path(raw_path)`):**
  - Roots: `Path("samples").resolve()`, `Path(os.getenv("UPLOADS_DIR", "uploads")).resolve()`, plus comma-separated entries from `os.getenv("BOQ_ALLOWED_ROOTS", "")`.
  - Resolve `candidate = Path(raw_path).resolve()` and check `any(candidate.is_relative_to(root) for root in roots)` **BEFORE** checking `candidate.exists()`.
  - Raise `HTTPException(status_code=403, detail=...)` if out-of-root; `HTTPException(status_code=404, detail=...)` if missing inside an allowed root.
- **Full-entropy `thread_id` (`C2` Option A):**
  - Replace `f"boq-{uuid.uuid4().hex[:10]}"` in `server.py` (`/generate-boq`) and `master_graph.py` (`run_boq_workflow`) with `f"boq-{uuid.uuid4().hex}"` (`boq-` + 32 lowercase hex chars = 128-bit UUIDv4).
- **Atomic double-resume guard (`/resume-boq`):**
  - Before `gpu_guard.submit(...)`, call `if not gpu_guard.try_claim_resume(req.thread_id): raise HTTPException(status_code=409, ...)`.
  - Also retain existing in-memory (`queued`/`running`) check, releasing the claim if `submit()` raises before enqueueing.
- **Upload magic-byte validation (`_validate_upload_magic(path: Path, suffix: str)`):**
  - Executed **after** chunked `MAX_UPLOAD_BYTES` streaming (`413` preserved) and **before** DWG conversion:
    - `.pdf`: first 5 bytes must equal `b"%PDF-"`.
    - `.dwg`: first 4 bytes must equal `b"AC10"`.
    - `.dxf`: either starts with `b"AutoCAD Binary DXF\r\n\x1a\x00"` OR (ASCII DXF) contains no NUL bytes in first 4096 bytes and leading non-empty token is a valid integer group code (`0` or `999`) followed by a recognized DXF header marker (`SECTION`, `COMMENT`, or standard ASCII comment text on `999`).
  - On mismatch: unlink `saved_path` and raise `HTTPException(status_code=400, detail=f"Invalid or spoofed {suffix} file header.")`.
- **Async DWG conversion:**
  - Change `target_path = convert_dwg_to_dxf_cpu(saved_path, out_dir)` to `target_path = await asyncio.to_thread(convert_dwg_to_dxf_cpu, saved_path, out_dir)`.
- **Stale upload TTL cleanup (`cleanup_stale_uploads(uploads_dir=None, max_age_hours=None)`):**
  - Read `UPLOAD_TTL_HOURS` env var (default `24.0`). Delete files and `conv_*` directories whose `mtime` is older than `time.time() - max_age_hours * 3600`. Ignore individual `OSError`s gracefully.
  - Call via `await asyncio.to_thread(cleanup_stale_uploads)` inside `lifespan()` startup.
- **Canonical `rate_book_id` propagation:**
  - Use `book["rate_book_id"]` (normalized uppercase) in `/generate-boq`, `/rates/search`, and `run_boq_workflow`.

### 5. `state_store.py`
- **`reconcile_orphaned_jobs(db_path=None, *, reason="Server restarted before job completed") -> int`:**
  - Inside `_connect(db_path)` with `BEGIN IMMEDIATE`:
    `UPDATE jobs SET status='failed', error=?, finished_at=? WHERE status IN ('queued', 'running')`.
  - Commit and return `int(cur.rowcount)`.
  - Invoked in `server.py` `lifespan()` immediately after `init_state_store()`.

### 6. `export_xlsx.py` & `overlay_renderer.py`
- **Atomic temp-file + `os.replace()` writes:**
  - `export_xlsx.build_boq_workbook()`: create temp path via `tempfile.NamedTemporaryFile(dir=target.parent, prefix=f".{target.stem}_", suffix=".tmp.xlsx", delete=False)`, close handle immediately (Windows file-lock safety), call `wb.save(tmp_path)`, then `os.replace(tmp_path, target)`. On any exception, unlink `tmp_path` (`missing_ok=True`) and re-raise.
  - `overlay_renderer.render_traceability_overlay()`: write UTF-8 text to same-directory temp file via `tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=target_dir, prefix=f".{thread_id}_", suffix=".tmp.svg", delete=False)`, call `fh.flush()` and `os.fsync(fh.fileno())`, close handle, then `os.replace(tmp_path, svg_path)`. On any exception, unlink `tmp_path` (`missing_ok=True`) and re-raise.

### 7. `requirements.lock.txt` & `.github/workflows/ci-cpu.yml`
- **`requirements.lock.txt`:** Decode UTF-16LE BOM (`b'\xff\xfe'`) cleanly, normalize CRLF → LF, prepend `--extra-index-url https://download.pytorch.org/whl/cu124` and a brief UTF-8 header comment noting CUDA-only pins (`torch==2.6.0+cu124`, `torchvision==0.21.0+cu124`) vs. CPU CI (`requirements-cpu.txt`), and write back as UTF-8 (no BOM).
- **`.github/workflows/ci-cpu.yml`:** Append two steps after `Verify zero-GPU CPU suite`:
  1. `Verify dependency consistency`: `python -m pip check`
  2. `Verify offline deterministic eval gates`: `python evals.py --offline --deterministic --subset all`

---

## Existing-Test Impact Analysis

| Test File | Impact | Reason & Verification |
| :--- | :---: | :--- |
| `tests/test_integrity_invariants.py:478` | **NONE** | Uploads `b"0" * 2048` as `big.dxf` with `MAX_UPLOAD_BYTES=1024` expecting `HTTP 413`. Size check stays **before** magic-byte validation. |
| `tests/test_cad_fidelity.py:25` | **NONE** | Uploads `("sample.dwg", b"AC1032FAKE", ...)` which passes `b"AC10"` DWG magic-byte check. |
| `tests/test_workbench_ui.py:252` | **NONE** | Uploads real `samples/case_01_studio.dxf` bytes which pass ASCII DXF magic check. |
| `tests/test_zero_gpu_guard.py:57` | **NONE** | Preserves `init_rates_db()` fast-path no-op (`mtime_ns` unchanged) when already fully seeded (extended to check `provisional_rates`). |
| `tests/test_feedback_aliases.py:70` | **NONE** | Expects unmapped `CUSTOM_OPENING` on `FIRM_OPN_X01` to return `category="other"` until aliased (`C3` Option A). |
| `tests/test_real_world_hardening.py:438` | **NONE** | Expects anonymous `*o1`/`A$C123` blocks to aggregate as `category="other"` / `anonymous_cad_block` (`C3` Option A). |
| `tests/test_rates_fts5.py` | **NONE** | All existing rates keep exact values; `IN-BASE-2026` stays at `27` rows; `test_rates_fts5` queries are unique/exact. |
| `tests/test_state_store.py` | **NONE** | All `/generate-boq` calls use `samples/case_01_studio.dxf` or `samples/case_05_corrupted_edge.pdf` (inside allowed `samples/` root). |
| `tests/test_deliverables_and_overlay.py` | **NONE** | Atomic temp + `os.replace()` produces identical `.xlsx` and `.svg` outputs. |
| `samples/adv_11_out_of_catalog_specialty.dxf` | **NONE** | `FIX-CHILLER-50TR` remains `category="other"` → `CATALOG_MISS_REVIEW` HITL (`C3` Option A). |

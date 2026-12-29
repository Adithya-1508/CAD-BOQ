# Implementation Plan: Final Pre-Release Hardening & Honest README Refresh

**Feature ID:** `010-final-hardening-and-readme`  
**Milestone:** `M10`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [contracts/final-hardening.md](./contracts/final-hardening.md)  
**Tasks:** [tasks.md](./tasks.md)

---

## Constitution Check (Articles I–VI)

| Article | Requirement | Compliance Plan | Status |
| :--- | :--- | :--- | :---: |
| **I — Deterministic First, AI Second** | Pure Python handles ~80% parsing, geometry cleanup, and 100% of arithmetic; no LLM fabrication | Scoped overrides, assembly child ID validation, per-line GST math, wall collapse guards, legacy `POLYLINE`, opening bounds, strict PDF units, linear `DIMENSION` consensus, and deterministic `units_detected`/`scale_verified` locking are 100% pure Python; `bridge_substitutions` explicitly surfaces any FTS5 rescue | PASS |
| **II — Strict Schema Enforcement** | Pydantic v2 (`extra="forbid"`), `method="json_schema"`, additive `BOQWorkflowState` | `BOQWorkflowState` edits strictly additive (`override_validation_pending`, `validated_with_override`, `bridge_substitutions`, `total=False`); zero breaking changes to Pydantic models or SQLite tables | PASS |
| **III — Single-Model 4 GB VRAM Ceiling** | `qwen2.5:3b`, `num_ctx=4096`, `steady ≤ 2200 MiB`, `peak ≤ 2300 MiB`, serialized `GPUGuard` | `H6` fix holds `gpu_guard.semaphore` and `resume_claim` until the worker thread's `finally:` runs, preventing timed-out zombie threads from overlapping GPU work on 4 GB VRAM; no second model | PASS |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector** | `PaddleOCR(device="cpu")`, no eager `torch` import on vector/CI paths | Zero new pip deps; all hardening, sanitization, POSIX normalization, and UI auth code is pure CPU stdlib/JS/existing libs; `"torch" not in sys.modules` preserved | PASS |
| **V — Dual Validator Gate & Fail-Fast HITL** | Pure Python runs before semantic audit; `MAX_RETRIES=2`; immediate HITL on non-retryable codes | Empty PDFs (`H8`), ambiguous `>=3`-line wall clusters (`H3`), and single/unverified `DIMENSION` scale (`#7`) escalate cleanly without wasting retries; `AMBIGUOUS_RATE_MATCH` surfaced visibly | PASS |
| **VI — Brownfield Preservation & 5-Layer Separation** | Preserve working stack, zero new pip deps, `case_01`/`case_02` at `0.00%` error | Preserves all 5-layer boundaries, monkeypatch seams (`_run_*_node`, `compute_boq_from_selections` 3-tuple signature, `validate_boq`), `02_architectural_example-imperial.dwg` (`0.1524 m` pairs, `14` linear dims), `model_1to1_metres.dxf` (`25` linear dims), and `0.00%` error on `case_01`/`case_02` | PASS |

---

## Verified Real-World Geometry Facts (Read-Only Probe on `7f47c7f`)

- `real_world_inputs/02_architectural_example-imperial.dwg`: `$INSUNITS=1` (`in`), `14` linear `DIMENSION`s (`dimtype & 7 == 0: 14`), **all 14 candidate wall pairs sit at exactly `0.1524 m` (`6"`)**, with segmented collinear inner faces against a continuous outer face (`saved_fraction = 47.3%`).
- `real_world_inputs/model_1to1_metres.dxf`: `$INSUNITS=6` (`m`), `25` linear `DIMENSION`s (`dimtype & 7 == 0: 25`), `4` wall pairs (`1.20 m` saved).
- `real_world_inputs/06_cad_blocks_layer0.dwg`: `$INSUNITS=4` (`mm`), `93` `DIMENSION`s (`dimtype & 7 == 0: 90`, `dimtype & 7 == 3: 3` — 3 diameter dims that `#7` now filters cleanly).
- `real_world_inputs/01_home_floor_plan.dwg`, `03_planta.dwg`, `A-000_cover.dxf`: `0` `DIMENSION` entities.

---

## Module-by-Module Design

### 1. Cross-Platform CI Path Fix (`sample_generator.py`, `samples/ground_truth.json`, `evals.py`)
- **`sample_generator.py`:** Replace `str(fp)` with `fp.as_posix()` at manifest write sites (lines `846` and `878`).
- **`samples/ground_truth.json`:** Replace all Windows backslashes (`\\`) with POSIX forward slashes (`/`) across all 20 entries (`samples/case_01_studio.dxf`, ..., `samples/adv_15_xref_paperspace.dxf`).
- **`evals.py`:** Normalize `str(path).replace("\\", "/")` in `_load_examples()`, `_run_deterministic_case()`, and `_run_live_case()` so manifests generated on Windows still run cleanly on `ubuntu-latest`.

### 2. `validator.py` (`H1`, `H2`, `H8`, Per-Line GST, `#14`)
- **Scoped override relaxation (`H1`):**
  ```python
  is_item_overridden = bool(
      allow_rate_override
      and (
          item.element_id in override_set
          or (item.parent_element_id is not None and item.parent_element_id in override_set)
      )
  )
  ```
  - Pass `include_provisional=is_item_overridden` to `get_rate_by_code()`.
  - Check `RATE_DRIFT` and DB `CATEGORY_MISMATCH` whenever `not is_item_overridden`.
  - Keep `is_unit_overridden = bool(item.parent_element_id is None and is_item_overridden and allow_unit_override)`.
- **Assembly child coverage integrity (`H2`):**
  - Inside the `else:` (`item.parent_element_id is not None`) branch: **remove** `covered_element_ids.add(item.element_id)`.
  - Emit `ASSEMBLY_CHILD_ID_INVALID` if `item.element_id in inventory_by_id` OR `not item.element_id.startswith(f"{parent_id}:")`.
- **Empty PDF guard (`H8`):**
  - Simplify the `NO_ELEMENTS_REVIEW` check to:
    `if not inventory.elements and inventory.units_detected != "unknown":`
    (covers `dxf`, `pdf_vector`, and `pdf_raster`; preserves `SCALE_UNKNOWN_REVIEW` when `units_detected == "unknown"`).
- **Per-line GST math & `category_slab` `tax_pct` check (`C2`):**
  - For each item, compute `expected_line_gst = _q2(line_taxable_d * Decimal(str(item.gst_pct)) / Decimal("100"))` where `line_taxable_d = Decimal(str(item.total_price)) * (Decimal("1") + cont_pct_d / Decimal("100"))`.
  - Per `C2` (Option A locked): unconditionally across both `flat` and `category_slab` modes, if `abs(expected_line_gst - item.gst_amount) > 0.02`, emit `MATH_LINE_GST_MISMATCH`.
  - In `category_slab` mode, compute `expected_effective_tax_pct = _q2(recomputed_slab_tax_d * Decimal("100") / Decimal(str(taxable_base)))` (when `taxable_base > 0`, else `0.0`); if `abs(boq.tax_pct - expected_effective_tax_pct) > 0.05`, emit `GST_PCT_MISMATCH`.
- **`AMBIGUOUS_RATE_MATCH` warning propagation (`#14`):**
  - Propagate any `AMBIGUOUS_RATE_MATCH` entries present in `boq.assumptions` and run deduplicated ambiguity checks on direct lines via `find_best_rate()` (only when `item.rate_code` matches an ambiguous lookup), emitting `ValidationIssue(severity="warning", code="AMBIGUOUS_RATE_MATCH", item_no=..., message=...)`.

### 3. `schemas.py`, `master_graph.py`, `state_store.py`, `server.py` (`H5`, `#5`, `#9`, `#10`, `H9` CSV)
- **`schemas.py` (`BOQWorkflowState`, additive `total=False`):**
  - `override_validation_pending: bool`
  - `validated_with_override: bool`
  - `bridge_substitutions: list[dict[str, Any]]`
- **`master_graph.py`:**
  - `_run_human_approval_node()`:
    - Expand `overridden_ids` detection to include `unit_rate` (`abs(old - new) > 1e-2`) and `category` diffs alongside `rate_code`, `unit`, and `quantity`.
    - Selectively remove from `unresolved_elements` **only** IDs actually present as `element_id` or `parent_element_id` in `decision.override_boq.items` (preserve any remaining unresolved elements).
    - Set `override_validation_pending = True` only on `override_items`; reset `overridden_element_ids = []`, `override_validation_pending = False`, `validated_with_override = False` on `reestimate`.
  - `_run_boq_estimator_node()`: reset `override_validation_pending = False`, `overridden_element_ids = []`, `validated_with_override = False` so subsequent agent retry loops never inherit override relaxation.
  - `_run_validator_node()`: read `allow_override = bool(state.get("override_validation_pending", False))` (NOT raw `human_decision.action == "override_items"`), return `"override_validation_pending": False` (single-pass consumption) and `"validated_with_override": bool(allow_override and report.passed)`.
  - `_run_finalize_node()`:
    - Per `C1` Option A: `final_status = "approved"` ONLY when `validation_ok and not bool(state.get("validated_with_override", False)) and decision.get("action") != "override_items"`; otherwise `"approved_with_override"`.
    - `can_cache` requires `final_status == "approved"` and `not bool(state.get("validated_with_override", False))`.
    - Pass `partition_max_items=int(state.get("partition_max_items", 12))` into `compute_cache_key()`.
    - Import `_safe_excel_text` from `export_xlsx` and sanitize **every** string cell written by `csv.writer` (data rows + summary labels/currency).
- **`state_store.py` & `server.py`:**
  - Bump `ENGINE_CODE_VERSION = "010.0"`.
  - Add `partition_max_items: int = 12` to `compute_cache_key()` signature and canonical JSON payload.
  - Pass `partition_max_items=req.partition_max_items` in `server.generate_boq()`.

### 4. `intake_chain.py` (`H3`, `H4`, `H7`, `H8`, `#3`, `#7`)
- **Double-line wall collapse guard (`H3`, `C3`):**
  - Default `max_sep_m=0.25`, tighten parallelism offset tolerance `abs(d_q1 - d_q2) <= 0.05`.
  - Pre-detect ambiguous clusters: group overlapping parallel segments within `max_sep_m`; if a connected cluster spans `>= 3` distinct perpendicular tracks (e.g., `0.0 / 0.2 / 0.4 m`), exclude that cluster from collapse and increment `ambiguous_clusters` (caller emits `WALL_COLLAPSE_REVIEW`).
  - Pick nearest valid opposite-face neighbor (by perpendicular distance `d_perp`, breaking ties deterministically by overlap length descending then index), not greedy first `break`.
  - Track a `merged: bool` flag per segment: synthetic merged centerlines (`merged=True`) MUST NOT chain into further pairs in subsequent passes, while unmerged original overhangs (`merged=False`) remain eligible to pair with disjoint collinear opposite-face segments (preserving `02_architectural_example-imperial.dwg` at `0.1524 m` separation).
  - Compute `saved_fraction = total_saved / max(raw_total_len, 1e-6)` and emit `WALL_COLLAPSE_REVIEW` whenever `ambiguous_clusters > 0` or `saved_fraction > 0.50` (`C3` Option A locked).
- **Legacy `POLYLINE` & dropped-entity warnings (`H4`):**
  - Factor `_process_polyline_geometry(pts, bulges, is_closed, layer, layer_u, alias_hit)` shared by `LWPOLYLINE` and legacy `POLYLINE` (reading `(float(v.dxf.location.x) * scale, float(v.dxf.location.y) * scale)`, `v.dxf.bulge`, `bool(ent.is_closed)`).
  - Track counts of `CIRCLE` and `ELLIPSE` entities encountered on wall/alias-wall layers; emit `UNSUPPORTED_WALL_ENTITIES_DROPPED: dropped N entity(ies) (CIRCLE=..., ELLIPSE=...) on layer(s) [...]` warning when non-zero.
- **Opening-dimension plausibility & cliff fix (`H7`):**
  - Pass drawing `scale` (not hardcoded `1.0`) to `_dim_to_meters()` on door/window `WIDTH`/`HEIGHT` ATTRIBs.
  - Replace `if val > 20 and scale_hint == 1.0: return val * 0.001` with monotonic unit-aware rules:
    1. Explicit suffix (`mm`, `cm`, `m`, `ft`, `'`, `in`, `"`) or compound feet-inches → exact conversion (unchanged from M9).
    2. Unlabeled scalar → if `0.3 <= val * scale_hint <= 6.0`, return `round(val * scale_hint, 6)`; else if `300.0 <= val <= 6000.0`, return `round(val * 0.001, 6)`; else if `30.0 <= val < 300.0`, return `round(val * 0.01, 6)`; else return `None`.
  - Validate final opening `width_m` and `height_m` (including `xscale`/`yscale` and explicit-unit outliers) against `[0.3, 6.0] m`; if out of bounds, emit `OPENING_DIM_OUT_OF_BOUNDS` warning and fall back to `_default_opening_dims(cat, sub)`.
- **Strict PDF units, full char budget & locked deterministic metadata (`#3`):**
  - `_detect_pdf_units_strict()`: remove `or re.search(r"\b\d+(?:\.\d+)?\s*(?:m2|m²|sq\.?\s*m)\b", ...)` so area labels (`"AREA 45 M2"`, `"45 m²"`, `"60 m2"`) return `"unknown"`; require explicit linear unit declarations.
  - `_parse_pdf_cpu()`: include `"pdf_text_char_budget": budget` in return dict; `_normalize_inventory()` slices `payload.get("pdf_text", "")[:budget]` (default `8000`) instead of hardcoded `[:4000]`.
  - `_normalize_inventory()`: unconditionally overwrite `inv.units_detected = payload["units_detected"]`, `inv.scale_factor_to_m = payload["scale_factor_to_m"]`, `inv.scale_verified = bool(payload.get("scale_verified", False))`, `inv.scale_source = str(payload.get("scale_source", "header"))` after LLM output. When a PDF completes with `inv.elements == []` and `inv.units_detected != "unknown"`, ensure `NO_ARCHITECTURAL_ELEMENTS` is in `inv.warnings`.
- **Linear `DIMENSION` consensus scale verification (`#7`):**
  - Filter `msp.query("DIMENSION")` strictly to linear/aligned dimensions: `(int(getattr(ent.dxf, "dimtype", 0) or 0) & 7) in {0, 1}`.
  - In `_parse_dim_text_to_meters()`, reject radial/diameter/angular strings **before** stripping formatting codes (`re.search(r"%%[cd]", raw, re.I)`, `Ø`/`∅`/`Φ`/`°`, `\b(?:DIA|DEG)\b`, `^\s*R\s*\d`).
  - Remove silent unlabeled `if val >= 500 and default_unit_ratio == 1.0: return val * 0.001` rescale; skip unlabeled dimensions when `header_units == "unknown"` (cannot verify unknown unit without unit suffix).
  - Require `>= 2` agreeing linear dimensions to verify unknown units or override `$INSUNITS`:
    - When `len(dim_ratios) == 1`: if `header_units == "unknown"` or single ratio diverges from `header_scale` by `> 10%`, return `("unknown", header_scale, False, "provisional_single_dim", candidates, warnings)` with `SCALE_PROVISIONAL_SINGLE_DIM` warning (retaining `ScaleCandidate` for HITL); if `header_units != "unknown"` and single ratio agrees within `10%`, retain verified header.

### 5. `export_xlsx.py` (`H9` CSV/XLSX)
- Update `_safe_excel_text(value)` to:
  ```python
  if not isinstance(value, str):
      return value
  if value.startswith(("=", "+", "-", "@")) or value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
      return f"'{value}"
  return value
  ```
- Exported/imported directly by `master_graph.py` for CSV sanitization.

### 6. `static/app.js`, `static/hitl_drawer.js`, `static/svg_viewer.js` (`H9` UI)
- Add `apiFetch(url, options)` in `static/app.js`:
  - Reads `sessionStorage.getItem("boq_api_key")`; attaches `X-API-Key` header when present.
  - On `HTTP 401`, prompts once via single-flight `window.prompt(...)` (deduplicated across parallel boot calls), saves trimmed key to `sessionStorage`, and retries once; clears key if the retry also returns `401`.
  - Complete no-op when `BOQ_API_KEY` is unset (zero prompt, zero extra header).
  - When a key is stored, intercept `#dlXlsx`/`#dlCsv`/`#dlJson`/`#dlSvg` clicks to fetch via `apiFetch()` and trigger a Blob download.
- Accept optional `fetcher = fetch` parameter in `SvgOverlayViewer`, `HitlDrawer`, and `AliasModal`, passed as `apiFetch` from `static/app.js`.
- Keep zero `innerHTML`/`outerHTML`/`insertAdjacentHTML` and zero external `http://`/`https://` URLs (preserving `tests/test_workbench_ui.py`).

### 7. `gpu_guard.py` & `server.py` (`#15`, `H6`, `#13`)
- **`safe_env_int(name, default, *, min_val=None)` & `safe_env_float(name, default, *, min_val=None)`** in `gpu_guard.py`:
  - Parse safely with warning log + default fallback on `ValueError`/`TypeError`/out-of-range.
  - Replace unsafe `int(os.getenv(...))` / `float(os.getenv(...))` parses in `gpu_guard.py`, `boq_agent.py`, `intake_chain.py`, `master_graph.py`, and `server.py`.
- **`GPUGuard` timeout & zombie-thread safety (`H6`, `#15`):**
  - Add `run_blocking(fn, *args, **kwargs)` (daemon thread + `loop.create_future()` + `threading.Lock`-protected semaphore/resume release scheduled on the event loop strictly from the worker thread's `finally:` block via `loop.call_soon_threadsafe(...)`).
  - Attach active `thread_id` resume claim transfer so `release_resume(rec.thread_id)` only fires when the worker thread has exited (never prematurely on `asyncio.TimeoutError`).
  - Use `gpu_guard.run_blocking(...)` in `server.py`'s `/generate-boq` (`_run`) and `/resume-boq` (`_resume`).
  - In `_worker_loop()` `finally:`:
    1. Set `rec.finished_at = time.time()`.
    2. Resolve `item.future.set_result(rec)` **before** cleanup/VRAM flush so callers never stall on cleanup errors.
    3. Wrap `_persist_job(rec)` and `flush_cuda_cache(...)` in isolated `try/except Exception` blocks.
    4. Release `semaphore` and `resume_claim` immediately only when no blocking worker thread is still alive.
- **`server.py` upload edge cases (`#13`):**
  - In `_validate_upload_magic()`, decode ASCII DXF headers with `utf-8-sig` (accepts `\xef\xbb\xbf` UTF-8 BOM).
  - Add `_sanitize_upload_filename(raw_name: str, suffix: str) -> str`: strip directory components, replace unsafe chars with `_`, truncate stem so `f"{uuid.uuid4().hex[:16]}_{safe_stem}{suffix}"` stays strictly `< 120` chars (`>= 64`-bit random prefix).
  - On `DWGConversionError` or unexpected exception during `.dwg` conversion, call `saved_path.unlink(missing_ok=True)` and `shutil.rmtree(out_dir, ignore_errors=True)`.

### 8. `boq_agent.py` & `rates_db.py` (`#12`, `#14`)
- Add optional `diagnostics: dict[str, Any] | None = None` parameter to `compute_boq_from_selections()` and `patch_boq_items()` (preserving 3-tuple return signatures for full backward compatibility).
- Record `bridge_substitutions` entry (`element_id`, `requested_rate_code`, `substituted_rate_code`, `reason`) whenever an LLM selection is missing, incompatible, or invalid and rescued by `find_best_rate()` fallback.
- Record `ambiguity_warnings` whenever `find_best_rate()` / `find_exact_rate()` returns `ambiguous=True` and append deduplicated `AMBIGUOUS_RATE_MATCH` notes to `boq.assumptions`.
- In `run_boq_estimator()`, per `C4` Option A, if `bridge_substitutions` is non-empty, set `agent_fallback_used = True`, append `DETERMINISTIC_BRIDGE_SUBSTITUTION` assumption note, and return `"bridge_substitutions": bridge_substitutions` in workflow output.
- In `rates_db.prefetch_shortlist()`, copy `ambiguous` / `ambiguity_warning` metadata onto the top shortlist candidate dict when present.

### 9. `README.md` (Honest Refresh)
- Replace stale pre-007 numbers (`55 passed`, `F1 0.962`, `first-pass 1.00`, `num_batch=256`, `5 synthetic blueprints`).
- Present verified post-010 zero-GPU test count (`pytest -m "not gpu"`), `pip check`, and offline deterministic eval gate.
- Frame benchmark eval metrics explicitly as a **synthetic regression harness** (not independent real-world accuracy proof).
- Summarize the 8-file real-world blueprint audit before/after table from `real_world_audit/AUDIT_REPORT_008.md` (+ M9 `07_bit_mesra_brickwork_2pages.pdf` `PDF_LLM_TIMEOUT` fix).
- Document clear scope boundaries: DXF/DWG deterministic geometry path vs PDF (OCR + LLM + HITL) best-effort path.
- Document single-tenant localhost deployment assumption and `BOQ_API_KEY` protection (plus Workbench UI `401` prompt).

---

## Existing-Test Impact Analysis

| Test File & Line | Impact | Action |
| :--- | :---: | :--- |
| `tests/test_real_world_hardening.py:130` | **Expected update** | `("Brick wall area: 60 m2", "m")` changes to `"unknown"` under `#3` (area labels must not stamp linear units). |
| `tests/test_real_world_hardening.py:535` | **Expected update** | Non-overridden `W-001` has `unit_rate=1350.0` (vs DB `1450.0`), which previously passed only due to `H1` global override relaxation; update to `1450.0` + matching totals & `gst_amount`. |
| `tests/test_workbench_ui.py:338` | **Expected update** | `assert done["final_status"] == "approved"` updates to `"approved_with_override"` under `H5`/`C1`. |
| `tests/test_validator_and_routing.py:84-105` | Expected update (`C2` Option A) | Populate `gst_amount` in `_sample_boq()` helper. |
| `tests/test_state_store.py:67-90` | Expected update (`C2` Option A) | Populate `gst_amount` in `_make_boq()` helper. |
| `tests/test_real_world_hardening.py:516-540, 627-645` | Expected update (`C2` Option A) | Populate `gst_amount` in hand-built `BOQLineItem` fixtures. |
| `tests/test_real_world_hardening.py:199` | **NONE** | Single `DIMLFAC=0.5` `10 m` dimension agrees with `$INSUNITS=6` header within `10%`, so verified header is preserved. |
| `tests/test_cad_fidelity.py` | **NONE** | Uses 2 agreeing `mm` dims, opening dims `500`/`800`/`1000`/`2400` stay exact, DWG `422` stays exact. |
| `tests/test_integrity_invariants.py` | **NONE** | All existing negative invariants preserved; pure-async timeout test stays fast because thread-held semaphore applies strictly to `run_blocking()`. |
| `tests/test_muse_cleanup.py` | **NONE** | All 12 Feature `009` checks remain green (`"90cm"`, `"900mm"`, `"3'-0\""`, `"900"` unchanged). |
| `tests/test_deterministic_costing.py` | **NONE** | `compute_boq_from_selections` keeps 3-tuple return signature. |
| `tests/test_partition_and_diff_retry.py` | **NONE** | Partitioning and diff-only retry unchanged. |
| `tests/test_adversarial_suite.py` | **NONE** | POSIX `file_path` works identically on Windows and Linux. |
| `tests/test_zero_gpu_guard.py` | **NONE** | `"torch" not in sys.modules` and `rates.db` mtime no-op preserved. |
| Live `agent_fallback_rate_ok` eval gate | **Stricter (honest)** | Still passes when Phase B `Literal` enum emits valid `rate_code`s; now honestly fails if an invalid LLM selection is silently rescued by FTS5. |

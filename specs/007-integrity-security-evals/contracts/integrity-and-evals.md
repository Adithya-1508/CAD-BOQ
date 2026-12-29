# Contracts: Integrity, Export Security, Worker Resilience & Honest Evals

**Feature ID:** `007-integrity-security-evals`  
**Milestone:** `M7`

---

## 1. Validator Error Codes (`validator.py`)

All codes below carry `severity="error"` and set `math_passed=False` (or `llm_audit_passed=False` for `AUDIT_LLM_ERROR`), forcing retry or HITL escalation.

| Code | Trigger Condition | Retryable? |
| :--- | :--- | :---: |
| `ELEMENT_FABRICATED` | `item.element_id` (direct) or `item.parent_element_id` (assembly child) is absent from `RawCADInventory.elements` | Yes |
| `DUPLICATE_ELEMENT_BILLING` | Same `element_id` billed twice directly, billed both directly and via assembly, or duplicate `(parent_element_id, rate_code)` | Yes |
| `CATEGORY_MISMATCH` | `item.category != src_el.category` (direct) or `item.category != db_row["category"]` (unless `allow_rate_override=True` for an approved override) | Yes |
| `INVENTORY_QTY_MISMATCH` | Direct line `abs(item.quantity - src_el.quantity) > 1e-3` | Yes |
| `WASTAGE_MISMATCH` | `item.wastage_pct` or `item.wastage_qty` disagrees with `enable_wastage` + rate book `wastage_enabled` + `db_row["wastage_pct"]` | Yes |
| `GST_MODE_MISMATCH` | `boq.gst_mode != book["gst_mode"]` | Yes |
| `GST_PCT_MISMATCH` | `item.gst_pct` disagrees with `db_row["gst_pct"]` (`category_slab`) or `book["default_gst_pct"]` (`flat`) | Yes |
| `CURRENCY_MISMATCH` | `boq.currency.upper() != book["currency"].upper()` (`C1` locked) | No (fail fast) |
| `ASSEMBLY_CATEGORY_MISMATCH` | `asm["category"].lower() != src_el.category.lower()` | Yes |
| `ASSEMBLY_INCOMPLETE` | Missing or extra child `rate_code`s relative to `asm["members"]` for a `parent_element_id` | Yes |
| `ASSEMBLY_MULTIPLIER_MISMATCH` | Child `quantity` deviates by `> 1e-3` from `base_qty * qty_multiplier` (`net_area_m2` for `PLS-*`/`PNT-*` when present, else `src_el.quantity`) | Yes |
| `AUDIT_LLM_ERROR` | Runtime or parsing exception inside `run_llm_semantic_audit()` (fail closed: `llm_audit_passed=False`) | Yes |

Existing codes preserved verbatim: `MATH_LINE_MISMATCH`, `MATH_SUBTOTAL_MISMATCH`, `MATH_CONTINGENCY_MISMATCH`, `MATH_TAX_MISMATCH`, `MATH_GRAND_TOTAL_MISMATCH`, `RATE_CODE_NOT_FOUND`, `RATE_DRIFT`, `UNIT_MISMATCH`, `INVENTORY_UNIT_MISMATCH`, `ASSEMBLY_MEMBER_MISSING`, `ELEMENT_MISSING`, `SCALE_UNKNOWN_REVIEW`, `CATALOG_MISS_REVIEW`.

---

## 2. Excel Formula-Injection Sanitization (`export_xlsx.py`)

- Helper: `_safe_excel_text(value: Any) -> Any`.
- Rule:
  - Non-`str` values (`int`, `float`, `bool`, `None`) pass through untouched.
  - Any `str` where `value.startswith(("=", "+", "-", "@"))` OR `value.lstrip(" \t\r").startswith(("=", "+", "@"))` is returned as `f"'{value}"`.
- Scope: applied to ALL untrusted text cells across all 4 tabs (`Executive Summary`, `Detailed BOQ`, `Assumptions & Deductions`, `Audit Trail`).
- Exclusion: NEVER applied to openpyxl formula literals emitted by `export_xlsx.py` (`=ROUND(...)`, `=SUM(...)`, `=SUMIF(...)`, `=IF(...)`, `='Detailed BOQ'!K...`, `='Executive Summary'!$B$...`, `=0`).

---

## 3. `GPUGuard` Fault Isolation, Timeout & Shutdown Contract (`gpu_guard.py`)

- Env var: `JOB_TIMEOUT_SECONDS` (default `600`; invalid values fall back to `600.0` with warning, never crash the worker).
- Worker setup (`rec.started_at`, `rec.status="running"`, `_persist_job()`, timeout parse, semaphore acquisition) MUST live inside the `try/except` block so a setup error fails **only** that job.
- Execution: `await asyncio.wait_for(item.coro_factory(), timeout=timeout_sec)`; on `asyncio.TimeoutError`, set `rec.status="failed"`, `rec.error=f"JobTimeoutError: exceeded {timeout_sec:.0f}s"`, flush CUDA cache, resolve `item.future`, and call `task_done()`.
- Shutdown (`stop()`): after terminating/cancelling `_worker_task`, drain every remaining item from `_queue` and resolve any unfinished `item.future` with `RuntimeError("GPUGuard stopped before job execution.")` + `task_done()`.

---

## 4. Upload Security & Optional Auth Contract (`server.py`)

- `MAX_UPLOAD_BYTES` env var default: `52428800` (`50 MiB`).
- `POST /generate-boq/upload` streams in `1 MiB` async chunks (`await file.read(1048576)`), writing off the event loop (`asyncio.to_thread` on open/write handle).
- If cumulative bytes exceed `MAX_UPLOAD_BYTES`: delete partial file immediately and return `HTTP 413`:
  ```json
  {"detail": "Uploaded file exceeds maximum allowed size of 50 MB."}
  ```
- Non-INR currency mismatch on `POST /generate-boq` or `POST /generate-boq/upload`: return `HTTP 400` *(pending C1)*.
- Optional `BOQ_API_KEY` (`C3` locked): HTTP middleware checks header `X-API-Key: <key>` or `Authorization: Bearer <key>` (`hmac.compare_digest`) whenever `BOQ_API_KEY` is non-empty, returning `HTTP 401` on mismatch. `GET /health`, `GET /`, and `/ui` static assets remain accessible. When unset on `127.0.0.1`, open local access is preserved. Always document in README/notes that binding `--host 0.0.0.0` requires `BOQ_API_KEY`.

---

## 5. Honest Evaluation & WDDM VRAM Contract (`evals.py`)

- **Unique `thread_id`:** `f"eval-{case_slug}-{uuid.uuid4().hex[:8]}"` per `_run_live_case()` invocation.
- **WDDM `0 MiB` rule:** `compute_mb = int(round(total_bytes / 1048576))` **only if `total_bytes > 0`**, else `None`.
- **`vram_source`:**
  - `"compute"` when `overall_compute_peak_mb is not None` (`overall_vram_peak_mb = overall_compute_peak_mb`).
  - `"device_fallback"` when `overall_compute_peak_mb is None` and `overall_device_peak_mb is not None` (`overall_vram_peak_mb = overall_device_peak_mb`).
  - `"unavailable"` when both are `None` (`overall_vram_peak_mb = None`).
- **Go/No-Go Gates (`compute_go_no_go_checks()`):**
  - `vector_line_item_f1_ge_0_90`: mean `line_item_f1 >= 0.90` over clean non-HITL, non-alias-assisted vector cases (`False` if empty).
  - `vector_rate_mapping_ge_0_90`: mean `rate_mapping_accuracy >= 0.90` over clean non-HITL, non-alias-assisted vector cases (`False` if empty).
  - `first_pass_validator_ge_0_95`: fraction `first_pass_validator_ok` over clean non-HITL, non-alias-assisted pool (`False` if empty).
  - `hitl_escalation_recall_eq_1_00`: mean `hitl_escalation_accuracy == 1.0` over HITL cases (`False` if empty when subset expects HITL cases, i.e., `adversarial`/`all`).
  - `agent_fallback_rate_ok`: `== 0.0` on clean vector non-HITL cases (in live modes; `True` in deterministic CPU mode) (`C5` locked).
  - `steady_vram_within_budget`: `overall_steady_vram_mb <= steady_vram_mb_limit` (`False` if `None` in live modes; `True` in `offline_deterministic`) (`C5` locked).
  - `vram_within_budget`: `overall_vram_peak_mb <= max_vram_mb` (`False` if `None` in live modes; `True` in `offline_deterministic`) (`C5` locked).

---

## 6. Dependency Single-Source-of-Truth Contract

- `requirements-cpu.txt`: exact locked CPU/test/geometry/export/telemetry pins from `requirements.lock.txt` (zero new packages).
- `requirements.txt`: starts with `-r requirements-cpu.txt`, followed by GPU/vision/OCR packages (`ultralytics`, `paddlepaddle`, `paddleocr`, CUDA `torch` install header).
- `.github/workflows/ci-cpu.yml`: executes `pip install -r requirements-cpu.txt` (no duplicated inline package list).

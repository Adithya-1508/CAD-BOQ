# Data Model & Config Changes: Final Pre-Release Hardening

**Feature ID:** `010-final-hardening-and-readme`  
**Milestone:** `M10`  
**Schema Policy:** Strictly additive optional `BOQWorkflowState` fields (`total=False`). Zero breaking changes to Pydantic public models or SQLite tables.

---

## 1. Additive `BOQWorkflowState` Keys (`schemas.py`)

| Field | Type | Default / Lifecycle | Purpose |
| :--- | :--- | :--- | :--- |
| `override_validation_pending` | `bool` | `False`; set `True` only by `_run_human_approval_node` on `override_items`; consumed and reset to `False` in `_run_validator_node` and `_run_boq_estimator_node` | Ensures override relaxation is strictly single-pass and never leaks into retries (`H5`, `#5`) |
| `validated_with_override` | `bool` | `False`; set `True` in `_run_validator_node` when `allow_override and report.passed`; reset on retry/`reestimate` | Guarantees override-passed BOQs terminate as `approved_with_override` with `can_cache=False` (`H5`) |
| `bridge_substitutions` | `list[dict[str, Any]]` | `[]`; populated by `boq_agent.run_boq_estimator()` with `{element_id, requested_rate_code, substituted_rate_code, reason}` | Exposes deterministic FTS5 rescues honestly (`#12`, `C4`) |

---

## 2. Cache Key Contract (`state_store.py`)

| Field | Value / Change | Purpose |
| :--- | :--- | :--- |
| `ENGINE_CODE_VERSION` | `"007.1"` → **`"010.0"`** | Invalidates pre-010 cached runs created before intake/validator hardening (`#10`) |
| `partition_max_items` | **New** (`int = 12`) | Ensures runs with different partitioning configs never collide in `run_cache` (`#10`) |

---

## 3. New & Expanded Validation Issue Codes (`validator.py`)

| Code | Severity | Trigger Condition |
| :--- | :---: | :--- |
| `ASSEMBLY_CHILD_ID_INVALID` | `error` | Assembly child `element_id` collides with any real `RawCADInventory` `element_id` or does not start with `f"{parent_element_id}:"` (`H2`) |
| `MATH_LINE_GST_MISMATCH` | `error` | Line `gst_amount` deviates from `round(total_price * (1 + contingency_pct / 100) * gst_pct / 100, 2)` by `> 0.02` unconditionally in both `flat` and `category_slab` modes (`C2` Option A locked) |
| `GST_PCT_MISMATCH` *(expanded)* | `error` | `category_slab` mode `boq.tax_pct` deviates from effective slab tax % by `> 0.05` |
| `NO_ELEMENTS_REVIEW` *(expanded)* | `error` | Empty `inventory.elements` with `units_detected != "unknown"` on **PDF** (`pdf_vector`, `pdf_raster`) as well as DXF (`H8`) |
| `AMBIGUOUS_RATE_MATCH` *(propagated)* | `warning` | Ambiguous tie or category-only multi-match from `find_best_rate()` / `find_exact_rate()` surfaced into `boq.assumptions` and `ValidationReport.issues` (`#14`) |

---

## 4. New Structured Intake & Agent Warning Codes

| Prefix | Emitter | Trigger Condition |
| :--- | :--- | :--- |
| `WALL_COLLAPSE_REVIEW` | `intake_chain.py` | Ambiguous `>=3`-track parallel wall cluster skipped from collapse, or collapse `saved_fraction` exceeds threshold (`C3`) |
| `UNSUPPORTED_WALL_ENTITIES_DROPPED` | `intake_chain.py` | `CIRCLE` or `ELLIPSE` entities encountered on wall/alias-wall layers (`H4`) |
| `OPENING_DIM_OUT_OF_BOUNDS` | `intake_chain.py` | Parsed/scaled opening `width_m` or `height_m` falls outside `[0.3, 6.0] m`; safe default restored (`H7`) |
| `SCALE_PROVISIONAL_SINGLE_DIM` | `intake_chain.py` | Single linear `DIMENSION` on unknown header or disagreeing with `$INSUNITS`; treated as provisional (`units_detected="unknown"`, `scale_verified=False`) (`#7`) |
| `DETERMINISTIC_BRIDGE_SUBSTITUTION` | `boq_agent.py` | Invalid/omitted LLM selection replaced by deterministic FTS5 top-1 match (`#12`) |

---

## 5. Safe Environment Parsing Defaults (`gpu_guard.py`)

All numeric env reads route through `safe_env_int()` / `safe_env_float()`, logging a warning and falling back cleanly on malformed or out-of-range values (`#15`):

| Env Var | Helper | Default | Minimum | Consumer(s) |
| :--- | :--- | :---: | :---: | :--- |
| `MAX_VRAM_MB_WARN` | `safe_env_int` | `3584` | `1` | `gpu_guard.py` |
| `OLLAMA_NUM_CTX` | `safe_env_int` | `4096` | `512` | `gpu_guard.py` |
| `OLLAMA_NUM_BATCH` | `safe_env_int` | `128` | `1` | `gpu_guard.py` |
| `JOB_TIMEOUT_SECONDS` | `safe_env_float` | `600.0` | `> 0` | `gpu_guard.py` |
| `DEEPAGENT_RECURSION_LIMIT` | `safe_env_int` | `24` | `1` | `boq_agent.py` |
| `DEFAULT_WALL_HEIGHT_M` | `safe_env_float` | `3.0` | `> 0` | `intake_chain.py` |
| `DEFAULT_SNAP_TOLERANCE_MM` | `safe_env_float` | `3.0` | `0.0` | `intake_chain.py` |
| `MAX_PDF_PAGES` | `safe_env_int` | `10` | `1` | `intake_chain.py` |
| `OCR_TILE_DPI` | `safe_env_int` | `250` | `150` | `intake_chain.py` |
| `PDF_TEXT_CHAR_BUDGET` | `safe_env_int` | `8000` | `1000` | `intake_chain.py` |
| `OLLAMA_INTAKE_TIMEOUT_SEC` | `safe_env_float` | `120.0` | `> 0` | `intake_chain.py` |
| `OCR_SUBPROCESS_TIMEOUT_SEC` | `safe_env_int` | `90` | `1` | `intake_chain.py` |
| `OCR_MAX_IMAGE_DIM` | `safe_env_int` | `2400` | `256` | `intake_chain.py` |
| `DWG_CONVERT_TIMEOUT_SEC` | `safe_env_int` | `30` | `1` | `intake_chain.py` |
| `MAX_BLOCK_RECURSION_DEPTH` | `safe_env_int` | `4` | `1` | `intake_chain.py` |
| `MAX_EXPANDED_ENTITIES` | `safe_env_int` | `5000` | `100` | `intake_chain.py` |
| `MAX_EXTRACTED_ELEMENTS` | `safe_env_int` | `250` | `1` | `intake_chain.py` |
| `MAX_RETRIES` | `safe_env_int` | `2` | `0` | `master_graph.py` |
| `MAX_UPLOAD_BYTES` | `safe_env_int` | `52428800` | `1` | `server.py` |
| `UPLOAD_TTL_HOURS` | `safe_env_float` | `24.0` | `0.0` | `server.py` |

---

## 6. Browser Auth Storage Contract (`static/app.js`)

| Key / Header | Location | Lifecycle |
| :--- | :--- | :--- |
| `boq_api_key` | `window.sessionStorage` | Written only after `HTTP 401` user prompt; cleared if retry also returns `HTTP 401`; never written to `localStorage` |
| `X-API-Key` | HTTP Request Header | Sent on `apiFetch()` requests and Blob artifact downloads only when `sessionStorage.getItem("boq_api_key")` is non-empty |

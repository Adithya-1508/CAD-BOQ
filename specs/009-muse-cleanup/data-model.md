# Data Model & Config Changes: PDF Timeouts, CAD Precision, Rate Integrity & Server Hardening

**Feature ID:** `009-muse-cleanup`  
**Milestone:** `M9`  
**Schema Policy:** Zero breaking changes to `schemas.py` or SQLite tables. Strictly additive environment variables, dict metadata, state transitions, and structured warning codes.

---

## 1. Environment Variables (Additive, All Optional with Safe Defaults)

| Variable | Default | Module(s) | Purpose |
| :--- | :--- | :--- | :--- |
| `OLLAMA_INTAKE_TIMEOUT_SEC` | `120` | `intake_chain.py`, `gpu_guard.py` | HTTP read timeout (seconds) on `ChatOllama` structured-output calls inside PDF intake |
| `BOQ_ALLOWED_ROOTS` | `""` | `server.py` | Optional comma-separated extra directory roots allowed for `POST /generate-boq` `file_path` (always unioned with `samples/` and `UPLOADS_DIR`) |
| `UPLOAD_TTL_HOURS` | `24` | `server.py` | Age threshold (hours) for `cleanup_stale_uploads()` removing expired upload files and `conv_*` temp dirs |

---

## 2. Rate Lookup Ambiguity Metadata (`rates_db.py`, Additive Dict Keys)

Returned on the winner dict from `find_best_rate()` and `find_exact_rate()` **only** when `len(candidates) > 1` (preserving existing keys and callers verbatim):

| Key | Type | Example | Purpose |
| :--- | :--- | :--- | :--- |
| `ambiguous` | `bool` | `True` | Explicit flag indicating multiple candidates tied or matched without subtype |
| `candidate_rate_codes` | `list[str]` | `["WALL-BLK-150", "WALL-BRK-115", ...]` | Sorted deterministic list of competing `rate_code`s |
| `ambiguity_warning` | `str` | `"AMBIGUOUS_RATE_MATCH: ..."` | Human-readable warning naming the selected tie-break winner and competing codes |

---

## 3. `thread_id` Entropy Contract (`server.py`, `master_graph.py`)

| Before (`008`) | After (`009`, `C2` Option A) | Entropy | Regex |
| :--- | :--- | :---: | :--- |
| `boq-<10hex>` | `boq-<32hex>` (`f"boq-{uuid.uuid4().hex}"`) | 40-bit → **128-bit** | `^boq-[0-9a-f]{32}$` |

---

## 4. SQLite Job Startup Reconciliation Transition (`state_store.py`)

No column or table changes to `boq_state.db::jobs`. On server startup (`lifespan()`), `reconcile_orphaned_jobs()` runs atomically inside `BEGIN IMMEDIATE`:

```sql
UPDATE jobs
SET status = 'failed',
    error = 'JobRecoveryError: Server restarted before job completed.',
    finished_at = ?
WHERE status IN ('queued', 'running');
```

| Prior `status` | New `status` | Touched? |
| :--- | :--- | :---: |
| `queued` | `failed` | Yes (`error` & `finished_at` set) |
| `running` | `failed` | Yes (`error` & `finished_at` set) |
| `interrupted` | `interrupted` | **No** (paused HITL thread preserved) |
| `completed` | `completed` | **No** |
| `failed` | `failed` | **No** |

---

## 5. New Structured Warning Codes

| Prefix | Emitter | Trigger Condition |
| :--- | :--- | :--- |
| `PDF_LLM_TIMEOUT` | `intake_chain.py` | `ChatOllama` PDF intake raised `httpx.TimeoutException` / `TimeoutError` after `OLLAMA_INTAKE_TIMEOUT_SEC` |
| `PDF_PAGE_CAP_EXCEEDED` | `intake_chain.py` | `len(doc) > MAX_PDF_PAGES`; trailing pages omitted from extraction |
| `ROOM_HOLE_SUBTRACTED` | `intake_chain.py` | Contained inner courtyard/shaft polygon subtracted from enclosing room polygon |
| `ROOM_OVERLAP_DEDUPLICATED` | `intake_chain.py` | Overlapping room polygons merged via Shapely `unary_union` to prevent double counting |
| `UNMAPPED_BLOCK_INSERT` | `intake_chain.py` | Non-anonymous DXF `INSERT` did not match any token rule or firm alias; emitted as `category="other"` for HITL/alias |
| `AMBIGUOUS_RATE_MATCH` | `rates_db.py` | `find_best_rate()` / `find_exact_rate()` encountered multiple tied or category-only candidates; deterministic `rate_code ASC` winner returned with metadata |

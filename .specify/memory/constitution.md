# CAD-to-BOQ Extraction & Audit Engine — Project Constitution

**Version:** `1.0.1`  
**Ratified:** `2026-12-27`  
**Agent / Shell Profile:** Antigravity (`agy`) / Windows PowerShell 5.1 (`ps`)  
**Repository Root:** `c:\Users\adith\OneDrive\Documents\workflow\`  
**Baseline Commit:** `c656c26` (`main` — 5/5 CPU unit tests passing, `0.00%` error on `case_01_studio.dxf` & `case_02_2bhk.dxf`)

This constitution defines **non-negotiable architectural, hardware, correctness, and brownfield-preservation invariants**. Every feature `plan.md` under `specs/` MUST include a **Constitution Check** table verifying compliance against Articles I–VI before `/speckit.implement` begins. Any violation requires an explicit amendment approved by the Principal Engineer / repo owner.

---

## Article I — Deterministic First, AI Second

1. **Division of Labor:** Maintain **~80% deterministic Python** execution for geometry parsing (`ezdxf`, `pymupdf`, and CPU `shapely` in Feature `002`), unit normalization, catalog indexing (SQLite FTS5), and **100% of arithmetic verification and cost computation** (`line_total`, wastage, GST/tax slabs, contingency, subtotals, grand totals).
2. **Restricted LLM Scope:** Restrict **`qwen2.5:3b`** strictly to:
   - Structured inventory normalization (`intake_chain.py` → `RawCADInventory`)
   - Ambiguous element-to-rate catalog mapping & tool planning (`boq_agent.py` → draft mapping selections)
   - Domain plausibility / semantic auditing (`validator.py` → `SemanticAuditResult`)
3. **No LLM Arithmetic (Target Invariant from Feature `001`):** From Feature `001` onward, `qwen2.5:3b` MUST emit mapping selections only (`element_id`, `rate_code`, `quantity`, `unit`, `notes`); pure Python MUST deterministically compute all monetary values, wastage factors, GST slabs, subtotals, and grand totals.
4. **No Silent Fabrication:** Never invent `rate_code` values absent from `rates.db`, and never silently fabricate quantities for unscaled/ambiguous drafts.

---

## Article II — Strict Schema Enforcement

1. **Pydantic v2 Everywhere:** Every LLM boundary, LangServe route, FastAPI endpoint, and internal graph handoff MUST be typed via Pydantic v2 models (`ConfigDict(extra="forbid")`) in `schemas.py` (`pydantic==2.14.4`).
2. **Grammar-Constrained Structured Output:** Every `ChatOllama` call returning structured data MUST invoke `llm.with_structured_output(<Model>, method="json_schema")` (`temperature=0.0`) so Ollama enforces grammar-constrained JSON output rather than fragile free-form text parsing.
3. **Typed Workflow State:** Master orchestration state MUST stay defined in `BOQWorkflowState(TypedDict, total=False)` in `schemas.py`. New state keys MUST be additive and optional (`total=False`) so existing checkpoints remain readable.
4. **Explicit Error Preservation:** Never silently auto-correct mismatched totals inside Pydantic `model_validator` hooks when validating externally produced drafts; `BOQLineItem.round_numeric_fields` intentionally preserves `total_price` so `validator.py` can detect `MATH_LINE_MISMATCH`.

---

## Article III — Single-Model 4 GB VRAM Ceiling

1. **Reference Hardware & Runtime Baseline:**
   - OS: Windows (PowerShell 5.1)
   - Python: `3.11.6` (64-bit)
   - GPU: **NVIDIA GeForce GTX 1650 (`4096 MiB` total VRAM, Turing `sm_75`)**
   - CUDA Torch: `torch==2.6.0+cu124`, `torchvision==0.21.0+cu124`
   - Verified baseline VRAM: **`2139 MiB` used / `1797 MiB` free** (`100% GPU`, `4096` ctx)
2. **Zero Model Swapping:** Never load a second LLM in Ollama. A single **`qwen2.5:3b`** (`Q4_K_M`) instance serves intake, Deep Agent BOQ estimation, and semantic validation.
3. **Mandatory Ollama & Inference Flags:**
   - `OLLAMA_MODEL=qwen2.5:3b`
   - `num_ctx=4096`, `num_batch=128`, `temperature=0.0` (via `gpu_guard.build_chat_ollama()`; `OLLAMA_NUM_BATCH=128`)
   - `OLLAMA_MAX_LOADED_MODELS=1`
   - `OLLAMA_NUM_PARALLEL=1`
   - `OLLAMA_FLASH_ATTENTION=1`
   - `OLLAMA_KV_CACHE_TYPE=q8_0`
4. **Serialized GPU Access:** ALL GPU work (FastAPI `/generate-boq`, `/generate-boq/upload`, `/resume-boq`, LangServe `/parse/*`, and `evals.py`) MUST flow through `gpu_guard.py` (`asyncio.Queue` single worker + shared `asyncio.Semaphore(1)`). Server MUST run with **`uvicorn --workers 1`**. Evaluation runs MUST use **`max_concurrency=1`**.
5. **Peak VRAM Budget:** Steady-state VRAM with `qwen2.5:3b` loaded MUST stay **≤ `2200 MiB`** (verified baseline: `2083 MiB` used / `1853 MiB` free with `q8_0` + Flash Attention). Continuous `pynvml` active-inference peak (including transient CUDA compute scratch) MUST stay **≤ `2300 MiB`** (verified: `2243 MiB`). Hard Windows DWM headroom alert remains `MAX_VRAM_MB_WARN=3584` on the `4096 MiB` card.

---

## Article IV — CPU-Only OCR & Zero-Cold-Start Vector Path

1. **CPU-Only `PaddleOCR`:** Pin `PaddleOCR` (`paddleocr==3.1.1`, `paddlepaddle==3.3.1`) strictly to **`device="cpu"`** (`OCR_DEVICE=cpu`). PaddlePaddle maintains a separate CUDA allocator pool that `torch.cuda.empty_cache()` cannot release.
2. **Zero Eager `torch` Import on Vector Paths:** Pure vector `.dxf` and text-vector `.pdf` jobs (and CPU unit tests / CI) MUST NOT eagerly import `torch`. `gpu_guard.flush_cuda_cache()` MUST guard PyTorch calls strictly behind `if "torch" in sys.modules:`.
3. **Sequential Vision Teardown (Optional YOLO):** If `ENABLE_YOLO_GPU=true` is enabled for raster plans, YOLOv11n (`ultralytics==8.4.260`, `batch=1`, `imgsz=640`) MUST execute sequentially, delete the model reference (`del model`), and call `flush_cuda_cache()` **before** invoking Ollama.
4. **CPU-Only Feature Additions:** All new dependencies introduced by Features `001`–`004` (SQLite FTS5, `shapely`, `openpyxl`, `matplotlib` / `ezdxf.addons.drawing`, `nvidia-ml-py`/`pynvml`, ODA/LibreCAD CLI wrapper) MUST execute strictly on CPU with zero VRAM footprint.

---

## Article V — Dual Validator Gate & Fail-Fast HITL

1. **Deterministic Gate Before LLM Audit:** `validator.py` MUST execute pure Python checks (arithmetic, rate-DB existence & drift, unit alignment, inventory unit alignment, element coverage, scale verification) **before** calling `run_llm_semantic_audit()`. If deterministic validation fails, skip the LLM audit pass to save GTX 1650 latency and keep retry feedback razor-focused.
2. **Bounded Cyclic Retries:** Self-correction loops (`validator_node` → `boq_estimator_node`) MUST be capped at **`MAX_RETRIES=2`** (maximum 3 total attempts: `retry_count` = `0`, `1`, `2`).
3. **Fail-Fast HITL Escalation:** Non-retryable ambiguities (e.g., `SCALE_UNKNOWN_REVIEW`, unresolvable `CATALOG_MISS_REVIEW` / out-of-catalog specialty items introduced in Feature `001`/`004`) MUST set `requires_human_approval=True` and route **immediately** to `human_approval` (`interrupt_before=["human_approval"]`) without burning retry cycles.
4. **No Silent Fallback Pricing on Specialty Items:** When an item has no credible match in `rates.db` (below FTS5/matching confidence threshold), the estimator MUST escalate it for human rate assignment rather than silently pricing it as `OTHER-MISC` or inventing a `rate_code`.

---

## Article VI — Brownfield Preservation & 5-Layer Separation

1. **Preserve the 5-Layer Architecture:** Maintain clear, non-redundant responsibilities across all 5 integrated libraries:
   - **LangChain (`intake_chain.py`, `rates_db.py`):** Linear LCEL intake pipeline + compact `@tool` rate-catalog bindings
   - **Deep Agents (`boq_agent.py`):** Autonomous BOQ Estimator subagent (`create_deep_agent` + `StateBackend()` + **explicit** `middleware=[TodoListMiddleware()]`, verified absent by default in `deepagents==0.7.56`)
   - **LangGraph (`master_graph.py`):** Master stateful `StateGraph(BOQWorkflowState)` with cyclic retry edges, `MemorySaver`/`SqliteSaver`, and `interrupt_before=["human_approval"]`
   - **LangSmith (`evals.py`):** Nested `LANGCHAIN_TRACING_V2` tracing + offline/online `evaluate()` benchmark (`max_concurrency=1`)
   - **LangServe + FastAPI (`server.py`):** Stateless `/parse/playground` & `/parse/invoke` + stateful queued `/generate-boq`, `/generate-boq/upload`, `/resume-boq`, `/jobs/{id}`, `/status/{thread_id}`, `/health`
2. **Incremental Evolution, Zero Destructive Rewrites:** Preserve existing public symbols and monkeypatch seams used by `tests/test_validator_and_routing.py`:
   - `master_graph._run_intake_node`, `_run_boq_estimator_node`, `_run_validator_node`, `_run_human_approval_node`, `_run_finalize_node`
   - `master_graph.build_master_graph(checkpointer_type=...)`, `run_boq_workflow(...)`, `resume_boq_workflow(...)`
   - `rates_db.init_rates_db(...)`, `get_rate_by_code(...)`, `find_best_rate(...)`, `RATE_TOOLS`
   - `validator.validate_boq(...)`, `format_validation_errors(...)`
   - `boq_agent.run_boq_estimator(..., force_math_fault_once=...)`
3. **Regression Floor:** Every feature merge MUST preserve:
   - **100% pass rate** on existing `tests/test_validator_and_routing.py` (5/5 tests)
   - **`0.00%` grand-total error** on `samples/case_01_studio.dxf` (`179,754.12 INR`) and `samples/case_02_2bhk.dxf` (`484,263.15 INR`) under the default gross-masonry baseline rate book
   - Clean `pip check` on Python `3.11.6` Windows with zero upgrades to `torch`, `pydantic`, `langchain*`, `langgraph*`, `deepagents`, or `langserve` unless explicitly amended.
4. **Backward Compatibility for `rate_code`:** Existing column and field name `rate_code` in `rates.db` and `schemas.py` MUST remain supported (with `rate_id` accepted only as a documented alias where needed, avoiding breaking renames).

---

## Constitution Check Rubric (Required in Every Feature `plan.md`)

| Article | Gate Question | Pass Criteria |
| :--- | :--- | :--- |
| **I** | Are geometry, indexing, and all arithmetic executed in pure Python? | Zero LLM arithmetic; LLM limited to normalization, mapping, semantic audit |
| **II** | Are all new LLM/API/state contracts Pydantic v2 (`extra="forbid"`) + `method="json_schema"`? | All boundaries validated; `BOQWorkflowState` edits additive (`total=False`) |
| **III** | Does VRAM stay ≤ `2200 MiB` on single `qwen2.5:3b` via `gpu_guard.py`? | No second LLM; `num_ctx=4096`; `Semaphore(1)` / `--workers 1` / `max_concurrency=1` |
| **IV** | Are OCR and all new dependencies CPU-only with zero eager `torch` import? | `PaddleOCR(device="cpu")`; `"torch" in sys.modules` guard preserved |
| **V** | Does pure Python validation precede LLM audit, with `MAX_RETRIES=2` and fail-fast HITL? | Non-retryable codes bypass retries directly to `human_approval` |
| **VI** | Are 5-layer boundaries, test seams, `TodoListMiddleware()`, and `case_01`/`case_02` preserved? | Existing 5 tests + `0.00%` error on default baseline intact |

---

## Governance & Amendments

- **Precedence:** This constitution supersedes ad-hoc implementation choices in any feature `tasks.md` or PR.
- **Amendment Process:** Increment version (`MAJOR.MINOR.PATCH`), record rationale and impacted specs in a short changelog section below, and re-run Constitution Checks on all unmerged features.

### Changelog
- `1.0.1` (`2026-12-27`): Amended Article III to distinguish **≤ `2200 MiB` steady-state VRAM** (`2083 MiB` verified) and **≤ `2300 MiB` active `pynvml` inference peak** (`2243 MiB` verified) with `OLLAMA_NUM_BATCH=128`, `OLLAMA_FLASH_ATTENTION=1`, and `OLLAMA_KV_CACHE_TYPE=q8_0`.
- `1.0.0` (`2026-12-27`): Initial ratification covering baseline commit `c656c26` and sequential roadmap Features `001`–`004`.

# Implementation Plan: Context-Scale Resilience & Deterministic Pricing

**Feature ID:** `001-context-scale-resilience`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [api-and-state.md](./contracts/api-and-state.md), [rate-tools.md](./contracts/rate-tools.md)

---

## Summary

Upgrade the core estimation, catalog, validation, and orchestration layers incrementally so large CAD floorplans never overflow `num_ctx=4096`, `qwen2.5:3b` never performs arithmetic, retries patch only failing line items, and `rates.db` supports native SQLite **FTS5 (BM25)** search, **composite `rate_assemblies`**, and **versioned regional/tiered `rate_book_id`** selection — all while preserving existing baseline behavior (`case_01`/`case_02` at `0.00%` error) and all monkeypatch test seams.

---

## Constitution Check

| Article | Status | Evidence / Design Control |
| :--- | :--- | :--- |
| **I — Deterministic First, AI Second** | PASS | Python computes 100% of `line_total`, wastage, GST slabs, contingency, subtotal, grand total (`compute_boq_from_selections()`). `qwen2.5:3b` emits `BOQLineSelection` mapping records only. Partitioning, FTS5 indexing, assembly expansion, and diff-patching are pure Python. |
| **II — Strict Schema Enforcement** | PASS | New Pydantic v2 models (`ConfigDict(extra="forbid")`) added to `schemas.py` (`BOQLineSelection`, `BOQSelectionDraft`, `BOQPartition`, `RateAssemblyItem`, `RateBookMeta`). Structured LLM calls use `method="json_schema"`. All new `BOQWorkflowState` keys are optional (`total=False`). |
| **III — Single-Model 4 GB VRAM Ceiling** | PASS | Single `qwen2.5:3b` (`num_ctx=4096`, `num_batch=256`, `temperature=0.0`). Map-reduce partitions execute **sequentially** (never in parallel threads) through `gpu_guard.py`. Peak VRAM budget remains ≤ `2200 MiB`. |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector Path** | PASS | SQLite `3.42.0` ships native `FTS5: True` (verified directly in `.venv`). Zero new GPU or heavy Python dependencies. `"torch" in sys.modules` guard untouched. |
| **V — Dual Validator Gate & Fail-Fast HITL** | PASS | Pure Python validation runs first; skips LLM audit if math/DB fails. `MAX_RETRIES=2` preserved. New non-retryable code `CATALOG_MISS_REVIEW` joins `SCALE_UNKNOWN_REVIEW` for immediate fail-fast HITL escalation to `human_approval`. |
| **VI — Brownfield Preservation & 5-Layer Separation** | PASS | `intake_chain.py` untouched; `boq_agent.py` retains `create_deep_agent` + `StateBackend()` + explicit `TodoListMiddleware()`; `master_graph.py` retains `_run_intake_node`, `_run_boq_estimator_node`, `build_master_graph`, `run_boq_workflow`, `resume_boq_workflow`; `rate_code` preserved as canonical key (`rate_id` accepted as alias on `BOQLineSelection`). Baseline rate book `IN-BASE-2026` preserves exact `case_01`/`case_02` totals (`0.00%` error). |

---

## Dependencies (Windows Python 3.11.6, CPU-Only)

- **No new pip packages required.**
  - Verified local runtime: Python `3.11.6`, SQLite `3.42.0` with **`FTS5: True`**, `pydantic==2.14.4`, `langchain==1.7.1`, `langgraph==1.3.6`, `deepagents==0.7.56`.
- Existing `requirements.txt` and `requirements.lock.txt` remain completely unmodified.

---

## Module-by-Module Changes

### 1. `schemas.py`
- Add `BOQLineSelection` (mapping-only LLM output: `element_id`, `rate_code` with `AliasChoices("rate_code", "rate_id")`, `quantity`, `unit`, `notes`, `confidence`, `unresolved: bool`).
- Add `BOQSelectionDraft` (collection of `BOQLineSelection`s emitted per partition or repair pass).
- Add `RateBookMeta`, `RateAssemblyMember`, `BOQPartition`, `PartitionResult`.
- Add optional additive fields to `BOQLineItem` (`wastage_pct=0.0`, `wastage_qty=0.0`, `gst_pct=18.0`, `gst_amount=0.0`, `parent_element_id=None`, `assembly_code=None`, `rate_book_id="IN-BASE-2026"`, `zone="DEFAULT"`) with defaults keeping all existing callers and unit tests working unchanged.
- Add optional additive fields to `ExtractedElement` (`zone="DEFAULT"`, `assembly_hint=None`).
- Add optional additive fields to `GenerateBOQRequest` (`rate_book_id="IN-BASE-2026"`, `expand_assemblies=False`, `enable_wastage=False`, `partition_max_items=12`).
- Add additive keys to `BOQWorkflowState` (`rate_book_id`, `expand_assemblies`, `enable_wastage`, `partition_max_items`, `partitions`, `partition_results`, `repair_target_item_nos`, `unresolved_elements`, `catalog_miss_hints`, `selection_draft`).

### 2. `rates_db.py`
- Add idempotent migration inside `init_rates_db()` creating:
  - Add `rate_books` table (`rate_book_id` PK, `region`, `tier`, `version`, `currency`, `gst_mode`, `default_gst_pct`, `wastage_enabled`, `effective_date`, `is_default`).
  - `material_rates` columns (`rate_book_id`, `gst_pct`, `wastage_pct`, `keywords`) — composite PK `(rate_book_id, rate_code)` **or** backward-compatible single-book view/default when `rate_book_id="IN-BASE-2026"`.
  - `material_rates_fts` FTS5 virtual table (`porter unicode61` tokenizer) synchronized via `AFTER INSERT/UPDATE/DELETE` SQLite triggers + one-time rebuild helper.
  - `rate_assemblies` & `rate_assembly_members` tables (e.g., `ASM-WALL-BRK-115` → brickwork `1.0x`, internal plaster `1.0x`, external plaster `1.0x`, interior primer/emulsion `2.0x`).
- Sanitize FTS5 queries (strip operators, wrap tokens safely in double quotes joined with `OR` / prefix `*`) and rank using `bm25(material_rates_fts, 3.0, 2.5, 2.0, 1.5, 1.0)`.
- Seed default `IN-BASE-2026` (`gst_mode="flat"`, `wastage_enabled=False`) with **exact existing 25 INR rates** + `WALL-BRK-115` & `PLS-INT-12MM` (`ASM-WALL-BRK-115`), plus `IN-BLR-STD-2026` (Bengaluru Standard, `gst_mode="flat"`, `wastage_enabled=False`, ~+8% regional rates) and `IN-MUM-PREM-2026` (Mumbai Premium, `gst_mode="category_slab"`, `wastage_enabled=True`, ~+22% premium finish rates, `12%`/`18%`/`28%` GST slabs).
- Store per-item canonical `wastage_pct` in `material_rates_v2`; apply `0.0%` whenever `not (enable_wastage or book.wastage_enabled)` so `IN-BASE-2026` preserves exact `case_01`/`case_02` totals.
- Attach `catalog_miss_hints: dict[str, list[dict[str, Any]]]` whenever `CATALOG_MISS_REVIEW` escalates so HITL reviewers see the closest catalog candidates.
- Upgrade `find_best_rate(..., rate_book_id=..., min_score=...)` to return `None` when no credible match meets threshold (removing silent fallback to `OTHER-MISC`), keeping legacy positional signature backward-compatible.
- Update `@tool` definitions (`RATE_TOOLS`) to stay compact for `qwen2.5:3b` (≤ 5 results, optional `rate_book_id` argument). Add `lookup_rate_assembly(assembly_code, rate_book_id="IN-BASE-2026")`.
- Re-generate `rates_fallback.json` containing the baseline rate book plus metadata.

### 3. `boq_agent.py`
- Add `partition_inventory(inventory, max_items=12) -> list[BOQPartition]`:
  - Groups deterministically by `(trade_order[category], zone)` and splits any group exceeding `max_items` into fixed slices sorted by `element_id`.
- Add `compute_boq_from_selections(selections, inventory, *, rate_book_id, project_name, currency, expand_assemblies, enable_wastage, contingency_pct=5.0, tax_pct=18.0) -> tuple[BOQEstimate, list[str]]`:
  - Looks up authoritative `unit_rate`, `unit`, `gst_pct`, `wastage_pct` from `rates.db`.
  - Optionally expands composite assemblies via `rate_assembly_members`.
  - Computes `billable_qty = round(qty * (1 + wastage_pct / 100), 4)`, `total_price = round(billable_qty * unit_rate, 2)`, `subtotal`, `contingency_amount`, `tax_amount`, `grand_total` in pure Python using `Decimal(ROUND_HALF_UP)` converted to 2-dp floats to eliminate binary float drift.
  - Flags any element with `unresolved=True` or missing rate as `unresolved_elements` (never silently assigns `OTHER-MISC`).
- Add `patch_boq_items(existing_boq, repaired_selections, repair_item_nos, ...) -> BOQEstimate`:
  - Replaces **only** items in `repair_item_nos`, preserves all passing `BOQLineItem`s unchanged, and re-runs deterministic cross-footing (`subtotal`, `contingency`, `tax`, `grand_total`).
- Update `BOQ_ESTIMATOR_PROMPT` to forbid arithmetic and emit `BOQSelectionDraft` JSON only.
- Keep `create_boq_deep_agent()` with `StateBackend()` + explicit `TodoListMiddleware()`.
- Preserve `force_math_fault_once=True` hook (perturbs `items[0].total_price + 50.0` *after* Python computation on `retry_count==0` so retry-loop tests continue passing verbatim).
- Preserve `run_boq_estimator(...)` signature with new optional keyword parameters (`rate_book_id`, `expand_assemblies`, `enable_wastage`, `partition_max_items`, `existing_boq`, `repair_item_nos`).

### 4. `validator.py`
- Keep all existing deterministic error codes (`EMPTY_BOQ`, `MATH_LINE_MISMATCH`, `RATE_CODE_NOT_FOUND`, `RATE_DRIFT`, `UNIT_MISMATCH`, `INVENTORY_UNIT_MISMATCH`, `MATH_SUBTOTAL_MISMATCH`, `MATH_CONTINGENCY_MISMATCH`, `MATH_TAX_MISMATCH`, `MATH_GRAND_TOTAL_MISMATCH`, `ELEMENT_MISSING`, `SCALE_UNKNOWN_REVIEW`, `LOW_CONFIDENCE_ELEMENTS`).
- Add `CATALOG_MISS_REVIEW` (severity `error`, **non-retryable**) when `unresolved_elements` is non-empty or an item is flagged unresolvable.
- Add `ASSEMBLY_MEMBER_MISSING` (severity `error`) when an assembly references a child `rate_code` absent from `rate_book_id`.
- Add `rate_book_id` parameter (default `"IN-BASE-2026"`) to `run_deterministic_validation()` and `validate_boq()`.
- Add `extract_failing_item_nos(report) -> list[int]` helper for diff-only retry routing.
- Partition `run_llm_semantic_audit()` into sequential batches of `<= 20` items (removing the silent `[:25]` truncation) and merge issues cleanly.

### 5. `master_graph.py`
- Add `partition_count` logging in `_run_boq_estimator_node` while keeping its exact function name and test-patch seam.
- On retry (`validation_errors` non-empty): extract `repair_item_nos = extract_failing_item_nos(prev_report)`; if non-empty and `existing_boq` exists, run diff-only repair and patch only those items.
- In `_run_validator_node`: treat both `SCALE_UNKNOWN_REVIEW` and `CATALOG_MISS_REVIEW` as `non_retryable=True` → immediate `requires_human_approval=True` fail-fast HITL escalation.
- Record active `rate_book_id`, `expand_assemblies`, `enable_wastage`, and `partition_count` in finalized JSON artifact metadata.
- Note: Do NOT add a breaking extra graph node between `intake_node` and `boq_estimator_node` unless optional — keeping the existing 5-node topology (`intake_node` → `boq_estimator_node` → `validator_node` → `human_approval` / `finalize_node`) preserves compatibility with `tests/test_validator_and_routing.py`. Map-reduce partitioning runs deterministically inside `_run_boq_estimator_node` (or via a dedicated pure-Python helper called by it).

---

## Risks & Rollback

| Risk | Mitigation |
| :--- | :--- |
| Composite PK migration breaks old `rates.db` readers | Keep `rate_code` indexed and default `rate_book_id="IN-BASE-2026"` in all helpers; test fresh DB init + existing DB upgrade path |
| `qwen2.5:3b` emits `rate_id` instead of `rate_code` | Accept `AliasChoices("rate_code", "rate_id")` on `BOQLineSelection` and normalize to `rate_code` |
| FTS5 returns irrelevant match for specialty items | Pair BM25 rank with category/unit compatibility + minimum score gate; escalate below threshold (`CATALOG_MISS_REVIEW`) |
| Partition loop adds latency on small DXFs | Single-partition fast path when `len(elements) <= partition_max_items` (default `12`) |
| Feature rollout regression | Feature flags `expand_assemblies=False`, `enable_wastage=False`, `rate_book_id="IN-BASE-2026"` preserve exact baseline behavior |

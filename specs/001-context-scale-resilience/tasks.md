# Tasks: Context-Scale Resilience & Deterministic Pricing

**Feature ID:** `001-context-scale-resilience`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [x] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/001-context-scale-resilience/spec.md` (`gst_mode="flat"|"category_slab"`, wastage opt-in on `IN-BASE-2026`, fail-fast `CATALOG_MISS_REVIEW` with candidate hints, 3 seeded books: `IN-BASE-2026`, `IN-BLR-STD-2026`, `IN-MUM-PREM-2026`).
- [x] `T002` Create snapshot fixture confirming baseline `rates.db` (`25` rows) and `samples/ground_truth.json` (`case_01=179754.12`, `case_02=484263.15`).

## Phase 2: Foundational (Schemas & SQLite FTS5 Migration)
- [x] `T003` [P] Add `BOQLineSelection`, `BOQSelectionDraft`, `BOQPartition`, `RateBookMeta`, `RateAssemblyMember`, and additive optional fields on `ExtractedElement`, `BOQLineItem`, `BOQEstimate`, `GenerateBOQRequest`, and `BOQWorkflowState` in `schemas.py`.
- [x] `T004` [P] Implement idempotent `001_fts5_assemblies_ratebooks` migration in `rates_db.py` (`rate_books`, `material_rates_v2`, `material_rates` compatibility view/sync, `material_rates_fts` + triggers, `rate_assemblies`, `rate_assembly_members`).
- [x] `T005` Seed `IN-BASE-2026` (exact 25 legacy rates, `gst_pct=18.0`, `wastage_pct=0.0`), new composite recipe ingredients (`WALL-BRK-115`, `PLS-INT-12MM`, `ASM-WALL-BRK-115`), and approved regional/tiered books in `rates_db.py`; regenerate `rates_fallback.json`.
- **Verification:** `pytest tests\test_rates_fts5.py -v`

## Phase 3: User Story 4 — FTS5 BM25, Assemblies & Rate Books (P2)
- [x] `T006` [US4] Implement query sanitizer + BM25-ranked `search_rate_catalog`, `lookup_material_rate(..., rate_book_id)`, `list_rate_books()`, `lookup_rate_assembly()`, and thresholded `find_best_rate(..., min_score=...)` in `rates_db.py`.
- [x] `T007` [US4] Add `GET /rate-books` and `rate_book_id` validation (`HTTP 400` on unknown book) in `server.py`.
- [x] `T008` [P] [US4] Add unit tests in `tests/test_rates_fts5.py` covering 20 natural-language phrasing variants, special-character queries (`115mm-brick`, quotes), unknown `rate_book_id`, and `ASM-WALL-BRK-115` expansion lookup.
- **Verification:** `pytest tests\test_rates_fts5.py -v`

## Phase 4: User Story 1 — Zero-Arithmetic Deterministic Costing (P1)
- [x] `T009` [US1] Implement `compute_boq_from_selections()` using `Decimal(ROUND_HALF_UP)` (line totals, wastage, category/default GST slabs, contingency, subtotal, grand total, optional composite assembly expansion, and `unresolved_elements` capture) in `boq_agent.py`.
- [x] `T010` [US1] Update `BOQ_ESTIMATOR_PROMPT` and Deep Agent extraction bridge in `boq_agent.py` to emit `BOQSelectionDraft` only (keeping `StateBackend()` + explicit `TodoListMiddleware()`).
- [x] `T011` [US1] Add `CATALOG_MISS_REVIEW` (non-retryable) and `ASSEMBLY_MEMBER_MISSING` checks in `validator.py`, and treat `CATALOG_MISS_REVIEW` as immediate HITL escalation in `master_graph.py`.
- [x] `T012` [P] [US1] Add tests in `tests/test_deterministic_costing.py` verifying zero-math LLM outputs, `rate_id` alias handling, assembly expansion arithmetic, wastage + GST slab math, and out-of-catalog HITL escalation.
- **Verification:** `pytest tests\test_deterministic_costing.py -v`

## Phase 5: User Story 2 — Map-Reduce Partitioning & Full Semantic Audit (P1)
- [x] `T013` [US2] Implement `partition_inventory()` (deterministic `(trade_order, zone, element_id)` grouping + max batch slicing) and sequential per-partition Deep Agent invocation + merge in `boq_agent.py` (with single-partition fast path for small drawings).
- [x] `T014` [US2] Partition `run_llm_semantic_audit()` in `validator.py` into sequential chunks (`<= 20` items) so drafts with >25 items are audited in full.
- [x] `T015` [P] [US2] Add synthetic 120-element inventory test in `tests/test_partition_and_diff_retry.py` proving 100% element coverage, deterministic ordering, and exact cross-footed totals.
- **Verification:** `pytest tests\test_partition_and_diff_retry.py -k "partition" -v`

## Phase 6: User Story 3 — Diff-Only Repair Loops (P1)
- [x] `T016` [US3] Add `extract_failing_item_nos(report)` helper in `validator.py`.
- [x] `T017` [US3] Add `patch_boq_items()` in `boq_agent.py` and wire diff-only retry arguments (`existing_boq`, `repair_item_nos`) in `master_graph._run_boq_estimator_node` and `_run_validator_node`.
- [x] `T018` [P] [US3] Add 40-item draft test with 2 faulty items in `tests/test_partition_and_diff_retry.py` verifying only 2 items are sent to the estimator on retry and the 38 passing items remain byte-for-byte unchanged.
- **Verification:** `pytest tests\test_partition_and_diff_retry.py -v`

## Phase 7: Final Verification Gate
- [x] `T019` Run full CPU unit test suite: `20 passed in 9.99s` (`pytest tests\test_validator_and_routing.py tests\test_rates_fts5.py tests\test_deterministic_costing.py tests\test_partition_and_diff_retry.py -v`), zero `torch` import.
- [x] `T020` Final live GTX 1650 verification (FTS5 pre-fetch shortlist + `batch_search_rate_catalog` + 2-phase `deepagent_plus_json_schema`, `DEEPAGENT_RECURSION_LIMIT=24`, `OLLAMA_NUM_BATCH=128`, `q8_0` KV cache + Flash Attention daemon):
  - `case_01` (`IN-BASE-2026`): `179754.12 INR` (`0.00%` err), `agent_fallback_used=False`, `agent_steps=2`, `44.8s` (was `314.7s`).
  - `case_02` (`IN-BASE-2026`): `484263.15 INR` (`0.00%` err), `agent_fallback_used=False`, `agent_steps=2`, `54.6s` (was `185.7s`).
  - `case_01` (`force_math_fault_once=True`): `179754.12 INR` (`0.00%` err), `diff_items=[1]`, `retry=1`, `agent_fallback_used=False` on both attempts (`steps=2` / `2`), `72.6s` (was `240.7s`).
  - `case_01` (`IN-MUM-PREM-2026`): `234458.75 INR` (`category_slab` GST `20.86%`, `wastage=True`), `agent_fallback_used=False`, `steps=3` (`tool_calls=1`), `64.4s` (was `174.1s`).
  - Zero `GraphRecursionError`s across all 4 runs; `torch in sys.modules = False`.
  - VRAM (`ollama ps` = `2.1 GB`, `100% GPU`, `4096` ctx): steady-state **`2083 MiB / 4096 MiB`** (`1853 MiB` free, down from `2139 MiB`); continuous 200ms `pynvml` active-inference peak **`2243 MiB`** (down from `2299 MiB`; `+43 MiB` transient CUDA compute scratch over `2200 MiB`).

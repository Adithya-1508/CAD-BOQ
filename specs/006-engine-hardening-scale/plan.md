# Implementation Plan: Engine Hardening & Scale

**Feature ID:** `006-engine-hardening-scale`  
**Spec:** [spec.md](./spec.md)  
**Constitution:** [constitution.md](../../.specify/memory/constitution.md) (`v1.0.1`)

---

## 1. Grounded Root-Cause Findings (Inspected Live Before Editing)

### Phase A `5,048`-Token Overflow (`boq_agent.py` + `deepagents==0.7.56`)
Direct inspection of `create_boq_deep_agent()` against installed `deepagents==0.7.56` revealed:

| Component | Registered Count | Schema / Prompt Size | Approx Tokens (`chars/4`) | Needed by Phase A? |
| :--- | :---: | :---: | :---: | :---: |
| `TodoListMiddleware` default `write_todos` docstring | 1 | `4,377` chars | `~1,094` | Trim docstring (`→ 462` chars) |
| Unused `FilesystemMiddleware` tools (`grep`, `glob`, `read_file`, `edit_file`, `execute`, `write_file`, `delete`, `ls`) | 8 | `9,762` chars | `~2,440` | **No** (batch inline in prompt) |
| Unused `SubAgentMiddleware` tool (`task`) | 1 | `1,957` chars | `~489` | **No** (single-model 4 GB budget) |
| `RATE_TOOLS` (`lookup_material_rate`, `search_rate_catalog`, `batch_search_rate_catalog`, `list_rate_categories`, `lookup_rate_assembly`) | 5 | `1,788` chars | `~447` | **Yes** |
| `BOQ_ESTIMATOR_PROMPT` | — | `1,350` chars | `~338` | **Yes** (tighten slightly if desired) |
| `TodoListMiddleware.system_prompt` default | — | `1,370` chars | `~342` | Trim (`→ 68` chars) |
| `deepagents` base/legacy prompt | — | `2,258` chars | `~564` | Bypass/slim |
| 12-element pre-fetched shortlist user message | — | `1,991` chars | `~498` | **Yes** |
| **Current Total (estimated)** | **15 tools** | **`~24,853` chars** | **`~6,213` est. / `5,048` Ollama tok** | **Overflows `num_ctx=4096`** |
| **Projected Slimmed Phase A** | **6 tools** (`RATE_TOOLS` + slim `write_todos`) | **`~5,659` chars** | **`~1,415` tok (`-77%`)** | **Fits with `~2,680` tok headroom** |

### Verified `deepagents==0.7.56` API Constraints
- `FilesystemMiddleware(tools=[])` raises `ValueError: read_file must be included in tools; it is required by FilesystemMiddleware`.
- `SubAgentMiddleware(subagents=[])` raises `ValueError: At least one subagent must be specified`, and subagent specs require `'model'`.
- `AgentMiddleware` exposes `wrap_model_call` / `awrap_model_call`, allowing a lightweight `_PhaseAToolFilterMiddleware` passed into `create_deep_agent(..., middleware=[_PhaseAToolFilterMiddleware(), TodoListMiddleware(...), FilesystemMiddleware(tools=["read_file"], ...)])` to drop `read_file` and `task` (and trim redundant injected middleware prompt blocks) right before invoking `qwen2.5:3b` — while preserving `create_deep_agent()`, `StateBackend()`, and explicit `TodoListMiddleware()` compliance!

---

## 2. Target Architecture by Module

### 2.1 `boq_agent.py` — Slim Phase A Middleware
- Add `_SlimPhaseAMiddleware(AgentMiddleware)`:
  - In `wrap_model_call` / `awrap_model_call`, filter `request.tools` to allow only `write_todos` plus `RATE_TOOLS` tool names (`lookup_material_rate`, `search_rate_catalog`, `batch_search_rate_catalog`, `list_rate_categories`, `lookup_rate_assembly`), and replace bloated default system prompt segments injected by `FilesystemMiddleware`/`SubAgentMiddleware` with empty/concise text.
- Replace bare `TodoListMiddleware()` with:
  ```python
  TodoListMiddleware(
      system_prompt="Call write_todos ONCE with a short 2-step plan before emitting JSON.",
      tool_description="Record a 2-step plan (call once).",
  )
  ```
- Pass `FilesystemMiddleware(backend=StateBackend(), tools=["read_file"], system_prompt="", custom_tool_descriptions={"read_file": "Read virtual file."})` (by name, replacing default `FilesystemMiddleware` cleanly via `_apply_custom_middleware`).
- Add a pure-CPU helper `estimate_phase_a_prompt_chars(...)` (or expose middleware/tool schema inspector) asserted by unit tests to stay strictly `< 10,000` chars (`< 2,500` approx tokens) for a 12-element batch.
- Preserve `agent_fallback_used`, `agent_steps`, and `recursion_limit=24` telemetry unchanged.

### 2.2 `rates_db.py` + `evals.py` — Bulk CPWD/SOR Importer & 1,000-Item Benchmark
- Add `import_rate_book(...)` in `rates_db.py`:
  - Accepts CSV (`.csv`, `utf-8-sig`) or JSON (`.json`), validates every row via a strict Pydantic v2 `RateImportRow` model (defined in `schemas.py` or imported cleanly — see `data-model.md`).
  - Runs inside a single `BEGIN IMMEDIATE` transaction via existing `@contextmanager _connect()` (`PRAGMA foreign_keys = ON`, guaranteed `conn.close()`):
    - Ensures target `rate_books` metadata row exists (creates if `--region/--tier/--gst-mode` supplied, or validates existing book).
    - Bulk upserts/inserts into `material_rates_v2` (and updates `rate_books.version` per resolved clarification).
    - Rebuilds `material_rates_fts` strictly for the target `rate_book_id` (or full atomic rebuild) inside the same transaction.
    - Rolls back on ANY validation or SQLite constraint error with structured row-indexed error list.
- Add `argparse` subcommand `import-rates` in `rates_db.py`'s `__main__` entrypoint (retaining bare `python rates_db.py` initialization behavior for full backward compatibility).
- Add a deterministic 1,000-item synthetic CPWD/DSR generator helper & benchmark mode (`evals.py --benchmark-fts1000` and dedicated unit test `tests/test_rates_scale_1000.py`) measuring p50/p95 query latency (`< 50 ms`/query), top-3 recall (`≥ 0.95`), and `CATALOG_MISS_REVIEW` false-positive rate (`0%`).

### 2.3 `intake_chain.py` + `sample_generator.py` — Messy DXF Hardening
- **Recursive nested `INSERT` expansion (`_iter_block_inserts`):**
  - Walk `ent.virtual_entities()` (built into `ezdxf`!) or recursive `doc.blocks.get(name)` with explicit `depth <= MAX_BLOCK_DEPTH` (default `4`, env-configurable) and `active_stack: frozenset[str]` cycle detection.
  - Propagate cumulative `insert`, `rotation`, `xscale`, `yscale` transforms (note: `ezdxf`'s `Insert.virtual_entities()` applies full OCS/affine matrix transforms on child `LINE`/`LWPOLYLINE`/`INSERT`/`TEXT`/`HATCH` entities automatically!).
  - Emit structured warnings `BLOCK_DEPTH_CAPPED` or `BLOCK_CYCLE_DETECTED` when limits trip.
- **`HATCH` room area fallback (`_extract_hatch_room_areas`):**
  - Extract boundary paths (`ent.paths.polyline_paths` and `ent.paths.edge_paths`) into `shapely` polygons; subtract internal island/hole loops (even-odd / outer vs. inner containment), repair self-intersections with `make_valid`, ignore slivers `< 0.5 m²`, and apply scale².
  - Default precedence (pending clarification): use `HATCH` room areas when explicit/polygonized rooms are absent, recording `source="dxf_vector"` and `dimensions_note="HATCH boundary area"`!
- **`XREF` detection & `PAPERSPACE` isolation:**
  - Scan `doc.blocks` for `blk.is_xref` / `ent.dxf.flags & 4` and detect referenced paths missing on disk; append `XREF_DETECTED` / `XREF_UNRESOLVED` warnings without raising.
  - Explicitly iterate `doc.modelspace()` only (already done!) and log `PAPERSPACE_IGNORED` summary warning if non-modelspace layouts contain drawing entities (`LINE`/`LWPOLYLINE`/`INSERT`/`HATCH`).
- **New Adversarial Fixtures (`sample_generator.py`):**
  - `adv_13_nested_blocks.dxf`: Apartment unit block containing nested door + window + fixture blocks inserted twice (once rotated 90°), plus a harmless circular block warning test case (or separate unit test for cycle).
  - `adv_14_hatched_rooms.dxf`: Two hatched room polygons (one with an internal column/shaft island hole) and NO closed `A-ROOM` polylines.
  - `adv_15_xref_paperspace.dxf`: Valid modelspace studio + unresolved `XREF` block record + `PAPERSPACE` layout containing fake duplicate walls/doors that MUST be ignored.

---

## 3. Dependencies

- **Zero new pip dependencies.** Everything uses Python stdlib (`argparse`, `csv`, `json`, `time`), SQLite FTS5, and already-locked `deepagents==0.7.56`, `ezdxf`, `shapely`, `pydantic==2.14.4`, `pytest`.
- `requirements.txt` and `requirements.lock.txt` remain untouched.

---

## 4. Constitution Check (Articles I–VI)

| Article | Gate Question | Compliance Verification |
| :--- | :--- | :--- |
| **I** | Geometry, indexing, and arithmetic in pure Python? | ✅ Nested block transforms, `HATCH` polygonization, XREF/paperspace filtering, CSV import validation, and FTS5 indexing are 100% pure Python. Zero LLM arithmetic. |
| **II** | Pydantic v2 (`extra="forbid"`) + `method="json_schema"`? | ✅ `RateImportRow` and `ImportReport` use Pydantic v2 (`extra="forbid"`). Existing `json_schema` Phase B synthesis untouched. |
| **III** | Single `qwen2.5:3b`, `num_ctx=4096`, `≤ 2200/2300 MiB` VRAM? | ✅ Phase A trimming **reduces** KV/compute pressure inside `num_ctx=4096` (`~5,048 → ~1,415` tokens), keeping single-model `gpu_guard.py` serialization intact. |
| **IV** | CPU-only additions, zero eager `torch` import? | ✅ `ezdxf`, `shapely`, SQLite FTS5, CSV importer, and `deepagents` middleware filter are 100% CPU-only; `"torch" not in sys.modules` stays enforced in CI. |
| **V** | Deterministic validator first, `MAX_RETRIES=2`, fail-fast HITL? | ✅ Unchanged; 1,000-row FTS5 benchmark explicitly asserts `0%` false-positive matches on out-of-catalog specialty items (`CATALOG_MISS_REVIEW`). |
| **VI** | Preserve 5-layer separation, `TodoListMiddleware`, test seams & `case_01`/`case_02`? | ✅ Keeps `create_deep_agent()`, `StateBackend()`, and explicit `TodoListMiddleware(...)`; preserves `init_rates_db()`, `RATE_TOOLS`, `master_graph` seams, and `0.00%` baseline error (`179,754.12` / `484,263.15 INR`). |

---

## 5. Backward Compatibility & Rollout Risk

- Existing `rates.db` (`27` rows/book across `IN-BASE-2026`, `IN-BLR-STD-2026`, `IN-MUM-PREM-2026`) is untouched unless `import-rates` is explicitly invoked.
- Existing `samples/case_01..05` and `adv_01..12` fixtures and `ground_truth.json` baseline keys remain byte-for-byte compatible (`adv_13..15` are strictly additive).
- If `deepagents` internal middleware wrapping behavior differs in a future upgrade, a unit test directly inspecting the filtered tool list & prompt token count catches regressions in zero-GPU CI immediately.

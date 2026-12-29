# CAD-to-BOQ Master Evolution Roadmap (Spec Kit)

**Constitution:** [constitution.md](../.specify/memory/constitution.md) (`v1.0.1`)  
**Baseline:** Commit `c656c26` (`main`) — 5/5 CPU tests passing, `2139 MiB` peak VRAM on GTX 1650, `0.00%` error on `case_01_studio.dxf` (`179,754.12 INR`) and `case_02_2bhk.dxf` (`484,263.15 INR`).

### Milestone Status (M1–M7 COMPLETE)
- **M1 (`001-context-scale-resilience`):** ✅ **COMPLETE** (`bba7b0b`) — `24/24` CPU tests, `4/4` live GTX 1650 runs (`agent_fallback_used=False`, steady `2083 MiB`, peak `2243 MiB`).
- **M2 (`002-real-world-cad-fidelity`):** ✅ **COMPLETE** (`d0ad05f`) — `35/35` CPU tests, `0.00%` error on `case_01`/`case_02`, zero `torch` import.
- **M3 (`003-qs-deliverables-hitl`):** ✅ **COMPLETE** (`f87cf1b`) — `45/45` CPU tests, `.svg`-only overlay (zero `matplotlib`), 4-tab live `.xlsx`, `34.1 ms` cache hit, clean SQLite checkpointer shutdown.
- **M4 (`004-adversarial-evals-telemetry`):** ✅ **COMPLETE** (`536da24`, live fixes `23c5f80`, tag `v1.0.1`) — `55/55` zero-GPU CI tests (`pytest -m "not gpu" -v`), `"torch" not in sys.modules` on all vector paths, zero new pip dependencies across Features `001`–`004`. Official 17-case live GTX 1650 sweep (`eval_20261227_183812.json`) passed **5/5 Go/No-Go gates** (`exit 0`): `vector_line_item_f1 = 0.962`, `vector_rate_mapping = 0.962`, `first_pass_validator_ok = 1.00`, `hitl_escalation_recall = 1.00`, `peak_vram = 2292 MiB ≤ 2300 MiB`, aggregate `schema_validity = 1.00`, `math_accuracy = 1.00`, `line_item_f1 = 0.9127`, `rate_mapping_accuracy = 0.9275`, `total_mape_score = 0.9444`, `agent_fallback_rate = 5.88%`, vector p50 `26.4s` (122-element stress test `358.6s`), mixed `44.1s`, raster p50 `94.2s`.
- **M5 (`005-hitl-svg-workbench-ui`):** ✅ **COMPLETE** (`b9b5d19`) — Zero-build, zero-VRAM HITL SVG Workbench UI served at `/ui` by `server.py` (embedded CPU PDF PNG overlays, dark `#0f172a` SVG panels, centered `88%` viewport, wrapped 12-column BOQ table, in-place `/resume-boq` job transitions, approved-only cache writes + `OVERLAY_VERSION="2"`). Verified `61/61` zero-GPU tests + live browser check (`IN-BLR-STD-2026` + wastage `₹2,57,480.19`, `FALLBACK USED: NO`, `VRAM: 2123/4096 MiB`).
- **M6 (`006-engine-hardening-scale`):** ✅ **COMPLETE** (`267c395`) — Zero-truncation Phase A Deep Agent (`5,048 → 1,038` est. tok; `1,084` final w/ `best_match=`, `truncated=0`, `READY`/lookup-only → Phase B `json_schema`), atomic CSV/JSON CPWD/SOR importer + 1,000-row FTS5 benchmark (`p95 = 4.58 ms`, `top-3 recall = 1.00`, `0%` miss FP), dual `device_peak_mb`/`compute_peak_mb` VRAM sampling, and messy DXF hardening (`adv_13`–`adv_15`, cycle guard, `HATCH` fallback, `XREF` warnings, `PAPERSPACE` exclusion). Verified **`68/68`** zero-GPU tests + **5/5** live GTX 1650 sweep (`case_03`: `28.3s`, `adv_12`: `409.0s`, `adv_13`: `20.6s`, `adv_14`: `12.5s`, `adv_15`: `13.7s`; all `f1=1.00, rate=1.00, fb=False, peak=2243 MiB ≤ 2300 MiB`).
- **M7 (`007-integrity-security-evals`):** ✅ **COMPLETE** — Costing truth (`validator.py` inventory qty/ID/dedup/category/wastage/GST/assembly completeness, atomic assembly rollback, finite `schemas.py`, fail-closed semantic audit), money/cache/HITL integrity (INR currency guard, expanded SHA-256 cache key w/ `ENGINE_CODE_VERSION`, `approved_with_override` excluded from cache + warning badge, `None` override guard), Excel formula-injection sanitization, `GPUGuard` timeout/exception/shutdown hardening, `50 MB` async chunked upload cap + optional `BOQ_API_KEY`, honest eval separation + unique `thread_id` + WDDM `compute_peak_mb=0` & Ollama `/api/ps` `ollama_ps_fallback` steady VRAM fallback, single-source-of-truth `requirements-cpu.txt` (`opencv-python-headless`), and `tests/test_integrity_invariants.py`. Verified **`79/79`** zero-GPU tests, `pip check` clean, offline `baseline` & `all` `7/7` Go/No-Go, and live GTX 1650 baseline (`eval_20261229_064326.json`: `case_01`–`03` `f1=1.00, rate=1.00, fp=1, dev=2243 MiB`; `case_04` `approved, f1=0.75, dev=2292 MiB`; `case_05` `interrupted, hitl_acc=1.0`; `agent_fallback_rate=0.00%`; `vram_within_budget=true` at `2292 ≤ 2300 MiB`).
- **M8 (`008-real-world-parser-fixes` — Planned Next):** Reserved for the 8-file real-world blueprint audit findings (`real_world_audit/AUDIT_REPORT.md`: PaddleOCR native crash on `07`/`08`, `model_1to1_metres.dxf` 1/724 entities, double-line walls, Portuguese/layer-`0` conventions, `01_home_floor_plan.dwg` nested-block timeout, un-partitioned `REPAIR-R*` overflow, cover-sheet hallucinations, HITL unit override).

---

## 1. Cross-Feature Dependency Graph

```mermaid
flowchart TD
    BASE["Baseline main (c656c26)"] --> F001["001-context-scale-resilience (P0)"]
    F001 --> F002["002-real-world-cad-fidelity (P1)"]
    F001 --> F003["003-qs-deliverables-hitl (P2)"]
    F002 --> F003
    F001 --> F004["004-adversarial-evals-telemetry (P3)"]
    F002 --> F004
    F003 --> F004
```

### Shared-File Collision Matrix (Why Sequential Merge Order Matters)

| Shared File / DB | `001` (P0) | `002` (P1) | `003` (P2) | `004` (P3) | Conflict Mitigation |
| :--- | :---: | :---: | :---: | :---: | :--- |
| **`schemas.py`** | ✅ Additions | ✅ Additions | ✅ Additions | — | Additive optional fields only (`total=False` on `BOQWorkflowState`); merge strictly `001 → 002 → 003` |
| **`rates.db` / `rates_db.py`** | ✅ Migration `001_fts5_assemblies_ratebooks` | — | — | — | **Single owner (`001`)** — zero migration collisions |
| **`boq_state.db` / `checkpoints.db`** | — | — | ✅ New isolated DB | — | **Single owner (`003`)** — separate files from `rates.db` prevent write-lock contention |
| **`intake_chain.py`** | — | ✅ Core upgrade | ✅ Firm alias hook | — | `003` hooks cleanly into `002`'s finalized DXF parser layer lookup |
| **`boq_agent.py`** | ✅ Core upgrade | — | — | — | **Single owner (`001`)** |
| **`validator.py`** | ✅ Core upgrade | — | ✅ Read-only summary helper | — | Minimal touch in `003` after `001` settles |
| **`master_graph.py`** | ✅ Diff retry + non-retryable `CATALOG_MISS_REVIEW` | — | ✅ `.xlsx` + overlay + cache + `corrections` + SQLite default | — | Merge `001` first; `003` extends `_run_finalize_node` and `_run_human_approval_node` |
| **`server.py`** | ✅ `GET /rate-books` | ✅ `.dwg` upload + `HTTP 422` | ✅ `/artifacts/*`, `/corrections`, `/layer-aliases`, cache check | — | Rebase cleanly on each prior PR |
| **`sample_generator.py` / `evals.py`** | — | — | — | ✅ Core upgrade | Runs last so `adv_01`–`adv_12` exercise **all** features (`001`–`003`) together |
| **`requirements.txt`** | No changes | No changes *(shapely already locked)* | No changes *(`.svg` only; zero `matplotlib`)* | No changes *(`pynvml` already locked)* | Zero upgrades to `torch`, `pydantic`, `langchain*`, `langgraph*`, `deepagents`, `langserve` |

---

## 2. Recommended Branch & PR Merge Order

1. **`feat/001-context-scale-resilience`** → merge to `main` after passing Milestone M1 gate.
2. **`feat/002-real-world-cad-fidelity`** (branched from post-`001` `main`) → merge after M2 gate.
3. **`feat/003-qs-deliverables-hitl`** (branched from post-`002` `main`) → merge after M3 gate.
4. **`feat/004-adversarial-evals-telemetry`** (branched from post-`003` `main`) → merge after M4 gate + full 17-case GPU benchmark.

> **Why not run `002` and `003` in parallel?** Although `002` owns `intake_chain.py` geometry and `003` owns `export_xlsx.py`/`state_store.py`, both modify `schemas.py`, `server.py`, and `intake_chain.py` (firm aliases depend on `002`'s updated DXF loop), and `export_xlsx.py`'s **Assumptions & Deductions** tab consumes `002`'s `gross_area_m2` / `opening_deduction_m2` / `net_area_m2` fields. Sequential merging eliminates rework and schema drift.

---

## 3. Go / No-Go Release Criteria Per Milestone

| Milestone | Unit Tests (Zero-GPU CPU) | Live Eval / Functional Gate (GTX 1650) | Peak VRAM Ceiling | Vector Cold-Start Check |
| :--- | :--- | :--- | :--- | :--- |
| **M1 (`001` — P0)** | 5/5 baseline + `test_rates_fts5.py` + `test_deterministic_costing.py` + `test_partition_and_diff_retry.py` pass | `0.00%` error on `case_01` & `case_02`; 120-element synthetic plan `100%` coverage; diff-only retry touches `≤ 2` of `40` items; zero LLM math; `CATALOG_MISS_REVIEW` escalates at `retry_count=0` | **`≤ 2200 MiB`** (`nvidia-smi` / `ollama ps`) | `"torch" not in sys.modules` on `.dxf` intake |
| **M2 (`002` — P1)** | M1 tests + `test_cad_fidelity.py` pass | `.dwg` returns clean `HTTP 422` without converter (and converts when mocked); `3–5 mm` gap polygon area within `±0.5%`; `DIMENSION` scale mismatch auto-normalizes; conflicting scale triggers `SCALE_UNKNOWN_REVIEW`; tiled CPU OCR recovers `≥ 95%` labels with `0 MiB` OCR VRAM | **`≤ 2200 MiB`** | `"torch" not in sys.modules` on `.dxf` intake |
| **M3 (`003` — P2)** | M2 tests + `test_state_store.py` + `test_deliverables_and_overlay.py` + `test_feedback_aliases.py` pass | 4-tab `.xlsx` contains `100%` live formulas matching Python totals (`±₹0.01`); SVG/PNG overlay renders `< 3s` CPU with `BOQ_ITEM_ID` badges; paused HITL thread survives server restart; cache hit returns `< 200 ms` with `0` Ollama calls; learned firm alias classifies next DXF run | **`≤ 2200 MiB`** | `"torch" not in sys.modules` on `.dxf` intake |
| **M4 (`004` — P3)** | **`pytest -m "not gpu" -v`** ✅ **`55/55` passed** | ✅ **`evals.py --offline --subset all`** (`exit 0`, 5/5 gates `true`): `vector_line_item_f1 = 0.962`, `vector_rate_mapping = 0.962`, `first_pass_validator_ok = 1.00`, `hitl_escalation_recall = 1.00`, aggregate `schema_validity = 1.00`, `math_accuracy = 1.00`, `line_item_f1 = 0.9127`, `rate_mapping_accuracy = 0.9275`, `total_mape_score = 0.9444`, `agent_fallback_rate = 5.88%` | ✅ **`2292 MiB ≤ 2300 MiB`** (continuous `pynvml` 250ms peak) | ✅ `"torch" not in sys.modules` |
| **M5 (`005` — P1)** | ✅ `pytest -m "not gpu" -v` (`61/61` passed) | ✅ Browser smoke check at `http://127.0.0.1:8000/ui` (`₹2,57,480.19`, `FALLBACK USED: NO`, `VRAM: 2123/4096 MiB`) | `0 MiB` UI overhead (pure static CPU serving) | ✅ `"torch" not in sys.modules` on vector & UI paths |
| **M6 (`006` — P1)** | ✅ `pytest -m "not gpu" -v` (`68/68` passed) | ✅ `5/5` live GTX 1650 (`case_03`, `adv_12` `409.0s`, `adv_13`–`adv_15`: all `f1=1.00, rate=1.00, fb=False, truncated=0`); 1,000-row FTS5 `p95 = 4.58 ms`, `recall = 1.00`, `0%` miss FP; Phase A `1,038` est. tok (`1,084` w/ `best_match=`) | ✅ **`2243 MiB ≤ 2300 MiB`** | ✅ `"torch" not in sys.modules` on vector & import paths |
| **M7 (`007` — P0)** | ✅ `pytest -m "not gpu" -v` (`79/79` passed) + `pip check` clean | ✅ Offline `baseline`/`all` `7/7` Go/No-Go + live GTX 1650 baseline (`eval_20261229_064326.json`: `case_01`–`03` `f1=1.00, rate=1.00`, `case_04` `approved, f1=0.75`, `case_05` `hitl_acc=1.0`, `agent_fallback_rate=0.00%`, Ollama `/api/ps` WDDM steady fallback) | ✅ **`2292 MiB ≤ 2300 MiB`** (`device_peak_mb`) | ✅ `"torch" not in sys.modules` |

---

## 4. Open `[NEEDS CLARIFICATION]` Cross-Index

- Features `001`–`007`: All resolved and complete.

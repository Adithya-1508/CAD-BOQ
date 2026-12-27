# Implementation Plan: Adversarial Evaluations, Telemetry & Zero-GPU CI Gate

**Feature ID:** `004-adversarial-evals-telemetry`  
**Spec:** [spec.md](./spec.md)  
**Data Model:** [data-model.md](./data-model.md)  
**Contracts:** [evals-and-ci.md](./contracts/evals-and-ci.md)

---

## Summary

Expand `sample_generator.py` with **12 adversarial synthetic fixtures** (keeping `case_01`–`case_05` untouched), upgrade `evals.py` with **line-item Precision/Recall/F1**, **rate-mapping accuracy**, **first-pass validator pass rate**, **HITL escalation recall**, **`agent_fallback_used` rate**, **vector vs. raster latency**, and continuous **`pynvml` peak-VRAM sampling (`≤ 2200 MiB` steady-state, `≤ 2300 MiB` active peak)**, stop pytest fixture churn in `tests/test_validator_and_routing.py`, and establish a **zero-GPU CI test gate** (`pytest -m "not gpu"` + `.github/workflows/ci-cpu.yml`).

---

## Constitution Check

| Article | Status | Evidence / Design Control |
| :--- | :--- | :--- |
| **I — Deterministic First, AI Second** | PASS | Fixture synthesis, Precision/Recall/F1 math, latency aggregation, and `pynvml` polling are 100% deterministic Python. |
| **II — Strict Schema Enforcement** | PASS | Eval report and fixture manifest schemas defined as Pydantic v2 models (`EvalCaseReport`, `EvalSummaryReport`) in `evals.py` / `schemas.py`. |
| **III — Single-Model 4 GB VRAM Ceiling** | PASS | Enforces `max_concurrency=1` in `evals.py` and actively verifies steady-state VRAM **`≤ 2200 MiB`** and active `pynvml` peak **`≤ 2300 MiB`** via 250ms sampler thread. |
| **IV — CPU-Only OCR & Zero-Cold-Start Vector Path** | PASS | `nvidia-ml-py==13.620.70` (`pynvml`) is pure C-bindings telemetry (zero CUDA allocation). CI gate runs `pytest -m "not gpu"` asserting `"torch" not in sys.modules`. |
| **V — Dual Validator Gate & Fail-Fast HITL** | PASS | Adversarial out-of-catalog and conflicting-scale cases explicitly assert `status == "interrupted"` with `retry_count == 0` (`CATALOG_MISS_REVIEW` / `SCALE_UNKNOWN_REVIEW`). |
| **VI — Brownfield Preservation & 5-Layer Separation** | PASS | Retains existing `case_01`–`case_05` keys and LangSmith `evaluate()` integration (`DATASET_NAME` upgraded with backward-compatible CLI flag). Existing 5 tests stay intact. |

---

## Dependencies (Windows Python 3.11.6, CPU-Only)

- **`nvidia-ml-py==13.620.70` (`pynvml`)** — **already installed** in `requirements.lock.txt` (verified `find_spec("pynvml") == True`).
- **`pytest==9.2.0`** — **already installed**.
- **No new pip packages required.**

---

## Module-by-Module Changes

### 1. `sample_generator.py`
Keep `_generate_case_01_studio` through `_generate_case_05_corrupted_edge_pdf` byte-for-byte faithful, and add 12 adversarial generators (`adv_01`–`adv_12`):
1. `adv_01_imperial_ft.dxf` — `$INSUNITS=2` (feet) floorplan expecting metric conversion accuracy.
2. `adv_02_imperial_in.dxf` — `$INSUNITS=1` (inches) studio with door/window blocks.
3. `adv_03_mislabeled_mm_as_m.dxf` — `$INSUNITS=6` (m) with `mm` geometry + consistent `DIMENSION` strings (auto-normalize test).
4. `adv_04_conflicting_scale.dxf` — conflicting `DIMENSION` ratios (>5% divergence) → expects immediate `SCALE_UNKNOWN_REVIEW`.
5. `adv_05_unclosed_gaps_3mm.dxf` — 4 walls with `3–4 mm` corner gaps (tests `shapely` snapping + polygonization).
6. `adv_06_nonstandard_layers.dxf` — custom firm layers (`ARCH_MASONRY_INT`, `DR_TIMBER_900`) exercising Feature `003` layer-alias feedback.
7. `adv_07_rotated_viewport.dxf` — rotated building wing (`30°`) + scaled/rotated door blocks.
8. `adv_08_door_schedule_attribs.dxf` — `INSERT` `ATTRIB`s + DXF `TABLE` with custom `2400 mm` doors and `1800×1500 mm` windows.
9. `adv_09_multipage_mixed.pdf` — 3-page PDF (page 1 vector text, page 2 raster scan, page 3 door schedule).
10. `adv_10_dense_raster_labels.pdf` — high-density small-font scanned plan (tiled CPU OCR stress test).
11. `adv_11_out_of_catalog_specialty.dxf` — DXF block INSERT `FIX-CHILLER-50TR` (`centrifugal_chiller_50tr`, no match in `rates.db`) → expects immediate `CATALOG_MISS_REVIEW` HITL pause (`retry_count=0`), NOT `OTHER-MISC`.
12. `adv_12_large_120_elements.dxf` — multi-wing commercial floorplan (`120` elements across all trades) exercising Feature `001` map-reduce partitioning & context-overflow immunity.

### 2. `evals.py`
- Add `PeakVRAMSampler` context manager using `pynvml` (`250 ms` daemon thread polling `nvmlDeviceGetMemoryInfo`), falling back gracefully to `nvidia-smi` or `None` on CPU-only machines.
- Add CLI flags: `--offline`, `--subset baseline|adversarial|all` (default `all`), `--max-vram-mb 2300`, `--steady-vram-mb 2200`, `--skip-vision`, `--output-dir eval_reports`.
- Keep `eval_reports/*.json` gitignored (already in `.gitignore`).
- Track `agent_fallback_used` rate (`0%` target on live vector benchmarks) and `go_no_go` threshold checks (vector F1 `≥ 0.90`, rate-mapping accuracy `≥ 0.90`, first-pass pass rate `≥ 0.95`, HITL escalation recall `= 100%`).
- Upgrade evaluators:
  - Keep `schema_validity`, `math_accuracy`, `total_mape_score`, `retry_efficiency`.
  - Replace category-only `element_recall` with true line-item **`line_item_precision`**, **`line_item_recall`**, **`line_item_f1`** (matching `(category, rate_code, qty within ±2%)`).
  - Add **`rate_mapping_accuracy`** (fraction of matched elements assigned exact expected `rate_code`).
  - Add **`first_pass_validator_ok`** (`1.0` if `retry_count == 0` and passed, or `1.0` on expected immediate HITL pause with `retry_count == 0`).
  - Add **`hitl_escalation_accuracy`** (`1.0` iff `expects_hitl_interrupt` matches actual pause + expected issue code `SCALE_UNKNOWN_REVIEW` / `CATALOG_MISS_REVIEW`).
  - Add **`latency_sec`** segmented into `vector` vs. `raster` summary averages (`p50`, `p95`, `max`).
  - Add **`vram_peak_mb`** and **`vram_budget_ok`** (`<= max_vram_mb`).
- Use separate LangSmith dataset name `cad-to-boq-benchmark-17` for `all` while keeping `cad-to-boq-benchmark-5` for `--subset baseline`.

### 3. `pytest.ini` & `.github/workflows/ci-cpu.yml`
- Define markers `cpu`, `gpu`, `slow` in `pytest.ini` (zero edits to existing Python test files required, plus new `tests/test_zero_gpu_guard.py` asserting `"torch" not in sys.modules` across vector intake & validator runs and verifying adversarial fixture integrity!).
- Draft `.github/workflows/ci-cpu.yml` installing CPU-only core packages (excluding CUDA `torch`, `ultralytics`, `paddlepaddle`) and running `pytest -m "not gpu" -v` on push/PR.

---

## Risks & Rollback

| Risk | Mitigation |
| :--- | :--- |
| Full 17-case live GPU sweep takes 10–15 min on GTX 1650 | `--subset baseline|adversarial|all` and `--skip-vision` allow targeted runs |
| `pynvml` throws `NVMLError` on driver sleep/Optimus | Catch cleanly, fall back to `nvidia-smi`, or record `None` without aborting evals |
| CI tries to download 2.5 GB CUDA PyTorch wheel | Zero-GPU workflow installs a minimal CPU test requirement subset (`requirements-ci-cpu.txt` or inline list) |

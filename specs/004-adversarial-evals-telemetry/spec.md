# Feature Specification: Adversarial Evaluations, Telemetry & Zero-GPU CI Gate

**Feature ID:** `004-adversarial-evals-telemetry`  
**Priority:** `P3`  
**Status:** Approved for Implementation (`004` Clarifications Locked)  
**Target Modules:** `evals.py`, `sample_generator.py`, `tests/`

---

## Overview & User Value

The initial 5-case benchmark verifies happy-path metric DXFs, one scanned PDF, and one sparse draft, but real production readiness demands adversarial regression coverage (imperial drawings, drafting gaps, rotated viewports, non-standard layer names, multi-page PDFs, out-of-catalog specialty items, and large 100+ element plans), true line-item precision/recall/F1 scoring, continuous peak-VRAM sampling (not single point-in-time snapshots), and a fast **zero-GPU CI gate** so every commit is verified automatically without requiring a GTX 1650 runner.

---

## User Scenarios & Testing

### User Story 1 — Adversarial 15+ Case Synthetic Blueprint Suite (Priority: P1)
As a QA Engineer validating real-world resilience, I want the synthetic generator to produce 10–15 adversarial blueprints alongside the original 5 baseline cases (while keeping baseline cases untouched), covering imperial units, unclosed wall polylines, non-standard layer names, rotated viewports/blocks, multi-page PDFs, mis-labeled/conflicting scales, large 120-element plans, and out-of-catalog specialty items, so that regressions surface immediately before production use.

**Acceptance Scenarios:**
1. **Given** the fixture generator runs, **When** `samples/` is inspected, **Then** all 5 original baseline cases (`case_01`–`case_05`) produce identical ground truth totals, and 10–12 new adversarial cases (`case_06`–`case_17` or `adv_01`–`adv_12`) are generated cleanly with complete ground-truth expectations.
2. **Given** an adversarial fixture containing an out-of-catalog specialty item (e.g., `chiller_unit_50tr`), **When** the workflow runs, **Then** the expected ground truth asserts immediate HITL escalation (`CATALOG_MISS_REVIEW`) rather than accepting a fabricated or silently substituted `rate_code`.

### User Story 2 — Rich Line-Item Metrics & Continuous Peak-VRAM Telemetry (Priority: P1)
As a Principal AI Systems Engineer benchmarking local model updates, I want evaluations to report exact **line-item Precision, Recall, and F1**, **rate-mapping accuracy**, **first-pass validator pass rate**, **wall-clock latency segmented by drawing type (vector vs. raster)**, and **continuous peak VRAM sampled throughout each run**, so that accuracy and hardware-budget regressions are caught with hard numbers both offline and in LangSmith.

**Acceptance Scenarios:**
1. **Given** an evaluation run executes offline (`--offline`) with `max_concurrency=1`, **When** it completes, **Then** it outputs a structured JSON summary report containing per-case and aggregate Precision, Recall, F1, rate-mapping accuracy, first-pass validator pass rate, vector vs. raster latency (`p50`/`p95`), and peak VRAM (`MiB`) sampled at sub-second intervals.
2. **Given** peak VRAM during any case exceeds `2200 MiB`, **When** the benchmark finishes, **Then** the summary clearly flags the VRAM budget breach (`vram_budget_ok=false`).
3. **Given** a valid `LANGCHAIN_API_KEY` is configured and `--offline` is omitted, **When** the evaluation runs, **Then** the expanded dataset and all evaluator scores upload cleanly to LangSmith.

### User Story 3 — Zero-GPU CI Gate vs. Local GPU Pre-Release Gate (Priority: P2)
As a maintainer pushing pull requests to GitHub, I want deterministic geometry, validator, schema, caching, overlay, and routing tests clearly separated from GPU-requiring model benchmarks via explicit test markers, so that CI runs cleanly in seconds on standard CPU runners while pre-release validation runs the full GPU evaluation suite locally on the GTX 1650.

**Acceptance Scenarios:**
1. **Given** a standard CPU-only runner with no GPU and no Ollama service running, **When** the CI test command executes (`pytest -m "not gpu"`), **Then** 100% of deterministic tests pass in `< 30s` and `torch` is never imported.
2. **Given** a developer runs the local pre-release GPU command on a GTX 1650 workstation, **When** `evals.py --offline` executes, **Then** every case runs sequentially (`max_concurrency=1`), enforces peak VRAM `≤ 2200 MiB`, and writes a timestamped benchmark report for release sign-off.

---

## Edge Cases

- **No NVIDIA GPU present when sampling VRAM (`pynvml` unavailable):** Gracefully degrade to `vram_peak_mb = None` and log `"CPU-only environment"` instead of failing the test run.
- **Rotated/scaled DXF viewports & UCS transforms:** Adversarial fixtures must specify unambiguous expected metric dimensions so false negatives reflect parser gaps, not ambiguous fixtures.
- **Multi-page mixed PDFs:** Verify page-level latency accounting distinguishes vector pages from raster-OCR pages.
- **Existing `case_01`–`case_05` drift:** Baseline fixture seeds must stay deterministic so `ground_truth.json` diffs remain strictly additive.
- **Large benchmark runtime on GTX 1650:** Support `--subset baseline|adversarial|all` and `--skip-vision` CLI flags in `evals.py` for fast iteration vs. full pre-release sweeps.

---

## Non-Goals

- Hosting a dedicated GPU CI runner or automated cloud LLM judge.
- Changing production model weights (`qwen2.5:3b` stays pinned).
- Automated PR blocking on external LangSmith API outages (offline mode must always succeed).

---

## Functional Requirements

- **FR-001:** Extend `sample_generator.py` to generate 10–12 adversarial synthetic fixtures alongside unchanged `case_01`–`case_05`, emitting additive metadata in `samples/ground_truth.json`.
- **FR-002:** Implement continuous background GPU VRAM sampling (`pynvml`, `250 ms` interval, `nvidia-smi` fallback) recording `vram_peak_mb` per case and asserting amended Constitution Article III limits (`≤ 2200 MiB` steady-state, `≤ 2300 MiB` active `pynvml` inference peak).
- **FR-003:** Upgrade `evals.py` evaluators to compute true line-item Precision/Recall/F1 (matching `(category, rate_code, qty±tol)`), rate-mapping accuracy, first-pass validator pass rate, HITL escalation recall, `agent_fallback_used` rate (`0%` target on live vector benchmarks), wall-clock latency segmented by `vector` vs. `raster`, and existing `schema_validity`, `math_accuracy`, `total_mape_score`, `retry_efficiency`.
- **FR-004:** Persist offline JSON benchmark reports under `eval_reports/` (gitignored via `eval_reports/*.json`) and support `--subset baseline|adversarial|all` + `--max-vram-mb 2300` (with `2200 MiB` steady-state check).
- **FR-005:** Configure `pytest` markers (`cpu` / `gpu` / `slow`) via `pytest.ini`, fix `tests/test_validator_and_routing.py` autouse fixture churn so `pytest tests\ -v` leaves `git status` clean, add a zero-GPU CI check workflow file (`.github/workflows/ci-cpu.yml`), and verify `torch` is never imported during `pytest -m "not gpu"`.

---

## Clarifications Resolved

1. **Adversarial Go/No-Go Thresholds:** Vector line-item F1 `≥ 0.90`, rate-mapping accuracy `≥ 0.90`, first-pass validator pass rate `≥ 0.95`, HITL escalation recall `= 100%` (both `SCALE_UNKNOWN_REVIEW` and `CATALOG_MISS_REVIEW`), VRAM per amended Constitution Article III (`≤ 2200 MiB` steady-state, `≤ 2300 MiB` active `pynvml` peak), and `agent_fallback_used` rate tracked (`0%` target on live vector benchmarks).
2. **Benchmark Report Tracking:** Keep `eval_reports/*.json` gitignored (do not track run outputs in git).
3. **Out-of-Catalog Fixture Format:** Primary `CATALOG_MISS_REVIEW` test case uses a DXF block/element fixture (`FIX-CHILLER-50TR` / `centrifugal_chiller_50tr`) so it runs deterministically in both zero-GPU CI and live GPU evals without OCR noise.
4. **Stop Pytest Fixture Churn:** Update `tests/test_validator_and_routing.py`'s `autouse` fixture so it does not overwrite tracked `samples/case_01..05` or `rates.db` in place when they already exist (ensuring `pytest tests\ -v` leaves `git status` clean).

---

## Success Criteria

- **SC-001:** `sample_generator.py` deterministically creates **17 total cases** (5 baseline unchanged + 12 adversarial), including imperial (`ft`, `in`), mislabeled `mm`-as-`m`, conflicting-scale, 3mm unclosed-gap, non-standard-layer, rotated-viewport, `ATTRIB`/`TABLE` schedule, multi-page PDF, dense raster OCR, out-of-catalog DXF `FIX-CHILLER-50TR` (`centrifugal_chiller_50tr`), and 120-element scale test.
- **SC-002:** `evals.py --offline --subset all` outputs Precision, Recall, F1, rate-mapping accuracy, first-pass pass rate, HITL escalation recall, `agent_fallback_used` rate, vector vs. raster latency, and `pynvml` peak VRAM (`MiB`) for every case, enforcing `max_concurrency=1`.
- **SC-003:** Zero-GPU CI suite (`pytest -m "not gpu"`) passes **100%** in **`< 30s`** (local/CI target; note Windows test startup overhead) with **`"torch" not in sys.modules`** and leaves `git status` clean.
- **SC-004:** Pre-release local GTX 1650 run keeps VRAM within amended Constitution Article III (`≤ 2200 MiB` steady-state, **`≤ 2300 MiB`** active `pynvml` peak) across all single-model cases.

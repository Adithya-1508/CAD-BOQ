# Tasks: Adversarial Evaluations, Telemetry & Zero-GPU CI Gate

**Feature ID:** `004-adversarial-evals-telemetry`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [ ] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/004-adversarial-evals-telemetry/spec.md` (go/no-go F1/accuracy targets, `eval_reports/` git tracking, out-of-catalog fixture format).
- [ ] `T002` Verify `pynvml` import works via `nvidia-ml-py==13.620.70` and reports GTX 1650 `4096 MiB` memory info.

## Phase 2: User Story 1 — Adversarial Synthetic Suite (P1)
- [ ] `T003` [US1] Add `adv_01`–`adv_08` (DXF imperial ft/in, mislabeled mm-as-m, conflicting scale, 3mm unclosed gaps, non-standard firm layers, rotated viewport, `ATTRIB`/`TABLE` schedules) to `sample_generator.py`.
- [ ] `T004` [US1] Add `adv_09`–`adv_12` (multi-page mixed PDF, dense raster labels, out-of-catalog `FIX-CHILLER-50TR`, 120-element commercial floorplan) to `sample_generator.py` and emit additive metadata in `samples/ground_truth.json`.
- [ ] `T005` [P] [US1] Add fixture integrity test in `tests/test_adversarial_suite.py` verifying all 17 fixtures generate reproducibly and baseline `case_01`/`case_02` totals stay unchanged (`179754.12`, `484263.15`).
- **Verification:** `pytest tests\test_adversarial_suite.py -v`

## Phase 3: User Story 2 — Precision/Recall/F1 & `pynvml` Peak VRAM (P1)
- [ ] `T006` [US2] Implement `PeakVRAMSampler` (`pynvml` `250 ms` thread + `nvidia-smi` fallback + CPU-only `None` fallback) in `evals.py`.
- [ ] `T007` [US2] Implement `line_item_precision`, `line_item_recall`, `line_item_f1`, `rate_mapping_accuracy`, `first_pass_validator_ok`, `hitl_escalation_accuracy`, and vector vs. raster latency (`p50`/`p95`/`max`) in `evals.py`.
- [ ] `T008` [US2] Add CLI flags (`--offline`, `--subset`, `--max-vram-mb`, `--skip-vision`, `--output-dir`), exit-code gating on VRAM breach, and `EvalCaseReport`/`EvalSummaryReport` JSON output.
- [ ] `T009` [P] [US2] Add unit tests in `tests/test_evals_metrics.py` verifying F1/precision/recall math, latency bucketing, VRAM budget breach exit behavior, and CPU-only graceful fallback.
- **Verification:** `pytest tests\test_evals_metrics.py -v`

## Phase 4: User Story 3 — Zero-GPU CI Gate (P2)
- [ ] `T010` [P] [US3] Create `pytest.ini` defining `cpu`, `gpu`, and `slow` markers and `tests/test_zero_gpu_guard.py` asserting `"torch" not in sys.modules` after vector DXF intake & validation.
- [ ] `T011` [P] [US3] Create `.github/workflows/ci-cpu.yml` (Windows Python `3.11`, CPU-only deps, `pytest -m "not gpu" -v`) and document pre-release local GPU run in `README.md`.
- **Verification:** `pytest -m "not gpu" -v`

## Phase 5: Final Pre-Release Verification Gate
- [ ] `T012` Run local GTX 1650 sweep: `python evals.py --offline --subset all --max-vram-mb 2200`, confirming peak VRAM `≤ 2200 MiB`, baseline `0.00%` error, and approved F1/HITL thresholds.

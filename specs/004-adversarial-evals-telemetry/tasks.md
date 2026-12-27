# Tasks: Adversarial Evaluations, Telemetry & Zero-GPU CI Gate

**Feature ID:** `004-adversarial-evals-telemetry`  
**Legend:** `[P]` = parallelizable (independent files), `[US#]` = linked user story

---

## Phase 1: Setup & Clarifications Gate
- [x] `T001` Resolve `[NEEDS CLARIFICATION]` decisions in `specs/004-adversarial-evals-telemetry/spec.md` (go/no-go thresholds, `eval_reports/*.json` gitignored, DXF `FIX-CHILLER-50TR` / `centrifugal_chiller_50tr` fixture, stop pytest fixture churn).
- [x] `T002` Verify `pynvml` import works via `nvidia-ml-py==13.620.70` and reports GTX 1650 `4096 MiB` memory info (`NVIDIA GeForce GTX 1650 4096 MiB total, 161 MiB used`).

## Phase 2: User Story 1 — Adversarial Synthetic Suite (P1)
- [x] `T003` [US1] Add `adv_01`–`adv_08` (DXF imperial ft/in, mislabeled mm-as-m, conflicting scale, `<= 2.83 mm` unclosed gaps, non-standard firm layers, rotated viewport, `ATTRIB`/`TABLE` schedules) to `sample_generator.py`.
- [x] `T004` [US1] Add `adv_09`–`adv_12` (multi-page mixed PDF, dense raster labels, out-of-catalog `FIX-CHILLER-50TR` / `centrifugal_chiller_50tr`, 122-element commercial floorplan) to `sample_generator.py` and emit additive metadata in `samples/ground_truth.json`.
- [x] `T005` [P] [US1] Add fixture integrity test in `tests/test_adversarial_suite.py` verifying all 17 fixtures generate reproducibly and baseline `case_01`/`case_02` totals stay unchanged (`179754.12`, `484263.15`).
- **Verification:** `pytest tests\test_adversarial_suite.py -v` (2 passed)

## Phase 3: User Story 2 — Precision/Recall/F1 & `pynvml` Peak VRAM (P1)
- [x] `T006` [US2] Implement `PeakVRAMSampler` (`pynvml` `250 ms` thread + `nvidia-smi` fallback + CPU-only `None` fallback) in `evals.py`.
- [x] `T007` [US2] Implement `line_item_precision`, `line_item_recall`, `line_item_f1`, `rate_mapping_accuracy`, `first_pass_validator_ok`, `hitl_escalation_accuracy`, `agent_fallback_used` rate, and vector vs. raster latency (`p50`/`p95`/`max`) in `evals.py`.
- [x] `T008` [US2] Add CLI flags (`--offline`, `--deterministic`, `--subset`, `--steady-vram-mb`, `--max-vram-mb`, `--skip-vision`, `--output-dir`), exit-code gating on Go/No-Go or VRAM breach, and `EvalCaseReport`/`EvalSummaryReport` JSON output.
- [x] `T009` [P] [US2] Add unit tests in `tests/test_evals_metrics.py` verifying F1/precision/recall math, latency bucketing, VRAM budget breach exit behavior, and CPU-only graceful fallback.
- **Verification:** `pytest tests\test_evals_metrics.py -v` (4 passed)

## Phase 4: User Story 3 — Zero-GPU CI Gate (P2)
- [x] `T010` [P] [US3] Create `pytest.ini` defining `cpu`, `gpu`, and `slow` markers, stop `tests/test_validator_and_routing.py` autouse fixture churn on tracked `samples/` & `rates.db` (plus no-op fast path in `rates_db.init_rates_db`), and add `tests/test_zero_gpu_guard.py` asserting `"torch" not in sys.modules` after vector DXF intake & validation.
- [x] `T011` [P] [US3] Create `.github/workflows/ci-cpu.yml` (Windows Python `3.11`, CPU-only deps, `pytest -m "not gpu" -v`) and document pre-release local GPU run in `README.md`.
- **Verification:** `pytest -m "not gpu" -v` (**53 passed in 46.89s**, zero churn in `rates.db` / `samples/case_01..05`)

## Phase 5: Final Pre-Release Verification Gate
- [ ] `T012` Offline deterministic eval passed (`python evals.py --offline --deterministic --subset all`, exit `0`, 14/14 vector cases `f1=1.00 rate=1.00 fp=1`, HITL recall `100%`, Go/No-Go all `true`). **Live GTX 1650 Ollama sweep pending** (`OLLAMA_REACHABLE=False`): run `.\.venv\Scripts\python.exe evals.py --offline --subset all --steady-vram-mb 2200 --max-vram-mb 2300` once Ollama is launched from the tray.

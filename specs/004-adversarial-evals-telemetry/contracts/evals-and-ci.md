# Evaluation CLI & Zero-GPU CI Contracts — Feature `004-adversarial-evals-telemetry`

## 1. CLI Contract: `evals.py`

```powershell
# Fast baseline regression check (5 cases, offline, amended Article III VRAM gate)
python evals.py --offline --subset baseline --steady-vram-mb 2200 --max-vram-mb 2300

# Full 17-case adversarial pre-release sweep (uploads to LangSmith if key set)
python evals.py --subset all --steady-vram-mb 2200 --max-vram-mb 2300 --output-dir eval_reports

# Vector-only rapid iteration
python evals.py --offline --subset adversarial --skip-vision

# Deterministic CPU-only offline check (zero Ollama / zero GPU required)
python evals.py --offline --deterministic --subset all
```

**Exit Codes:**
- `0`: All cases completed, VRAM peak `≤ --max-vram-mb` (or no GPU detected), and baseline accuracy floor met.
- `1`: Exception, accuracy floor failure, or VRAM ceiling breach (`overall_vram_peak_mb > max_vram_mb`).

## 2. Pytest Marker Contract (`pytest.ini`)

| Marker | Meaning | Runs in CI? |
| :--- | :--- | :--- |
| *(default / `cpu`)* | Deterministic Python unit tests (`ezdxf`, `shapely`, `openpyxl`, SQLite FTS5, mocked LLM/graph) | **YES** (`pytest -m "not gpu"`) |
| `gpu` | Requires live Ollama `qwen2.5:3b` and/or GTX 1650 VRAM | **NO** (local pre-release only) |
| `slow` | Heavy raster OCR or 120-element live LLM integration sweeps | **NO** (local pre-release only) |

## 3. CI Workflow Contract (`.github/workflows/ci-cpu.yml`)
- Trigger: `push` and `pull_request` on `main`.
- Runner: `windows-latest` (Python `3.11`) matching target OS, **zero GPU**, **zero CUDA PyTorch wheel**, **zero Ollama install**.
- Steps: install CPU core test deps → `python rates_db.py` → `python sample_generator.py` → `pytest -m "not gpu" -v`.

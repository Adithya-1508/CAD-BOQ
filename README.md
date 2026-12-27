# CAD-to-BOQ Extraction & Audit Engine

Local-first **CAD-to-BOQ (Bill of Quantities) Extraction & Audit Engine** optimized for Windows + **NVIDIA GTX 1650 (4GB VRAM)** using **`qwen2.5:3b`** via Ollama.

## Architecture (5-Layer Stack)

1. **LangChain (`intake_chain.py`, `rates_db.py`):** Linear LCEL intake pipeline (`ezdxf`/`PyMuPDF` CPU parsing → optional sequential YOLOv11n → CUDA flush → `PaddleOCR` on CPU → `qwen2.5:3b` `json_schema` structured output) plus compact `@tool` definitions for querying `rates.db`.
2. **Deep Agents (`boq_agent.py`):** Autonomous BOQ Estimator subagent (`create_deep_agent` with `StateBackend` virtual filesystem and explicit `TodoListMiddleware` for `write_todos` planning).
3. **LangGraph (`master_graph.py`):** Master `StateGraph` orchestrating intake, BOQ estimation, deterministic + LLM validation, bounded cyclic retries (up to 2), `MemorySaver` (optional `SqliteSaver` via `CHECKPOINTER_TYPE=sqlite`), and `interrupt_before=["human_approval"]`.
4. **LangSmith (`evals.py`):** Nested tracing (`LANGCHAIN_TRACING_V2`) and `evaluate()` benchmark across 5 synthetic DXF/PDF blueprints (`max_concurrency=1`).
5. **LangServe + FastAPI (`server.py`):** Exposes `/parse/playground` and `/parse/invoke` alongside stateful queued endpoints (`/generate-boq`, `/generate-boq/upload`, `/resume-boq`, `/jobs/{id}`, `/status/{thread_id}`, `/health`), serialized behind a single-worker `asyncio.Queue` and shared `Semaphore(1)` in `gpu_guard.py`.

## Hardware Safety (GTX 1650 4GB VRAM)

- Single loaded Ollama model (`qwen2.5:3b`, `Q4_K_M`, `num_ctx=4096`, `num_batch=256`).
- `PaddleOCR` runs strictly on CPU (`device="cpu"`) to avoid PaddlePaddle's separate CUDA allocator retaining VRAM.
- Verified peak GPU usage: **~2139 MiB / 4096 MiB** (`100% GPU`, `~1797 MiB` free).

## Quickstart (Windows PowerShell)

```powershell
# 1. Configure Ollama for 4GB VRAM and pull model
$env:OLLAMA_MAX_LOADED_MODELS = "1"
$env:OLLAMA_NUM_PARALLEL = "1"
$env:OLLAMA_FLASH_ATTENTION = "1"
$env:OLLAMA_KV_CACHE_TYPE = "q8_0"
ollama pull qwen2.5:3b

# 2. Create Python 3.11 venv, install CUDA PyTorch FIRST, then pinned requirements
py -3.11 -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install torch==2.6.0+cu124 torchvision==0.21.0+cu124 --index-url https://download.pytorch.org/whl/cu124
pip install -r requirements.txt

# 3. Configure environment
Copy-Item .env.example .env
# Optional: add LANGCHAIN_API_KEY and set LANGCHAIN_TRACING_V2=true for LangSmith

# 4. Seed rates.db (INR / metric) & generate 5 synthetic blueprints
python rates_db.py
python sample_generator.py

# 5. Run unit tests
pytest tests\test_validator_and_routing.py -v

# 6. Start single-worker server
uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1
```

## Endpoints

- `GET  /parse/playground` — Interactive LangServe UI for stateless CAD/PDF intake
- `POST /parse/invoke` — Stateless extraction returning `RawCADInventory`
- `POST /generate-boq` — Enqueues a stateful LangGraph BOQ estimation run (`wait=true` supported)
- `POST /generate-boq/upload` — Multipart `.dxf`/`.pdf` upload + enqueue
- `POST /resume-boq` — Resumes a paused thread at `human_approval` (`approve`, `override_items`, `reestimate`, `reject`)
- `GET  /jobs/{job_id}` / `GET /status/{thread_id}` — Job & checkpoint state inspection
- `GET  /health` — Live `nvidia-smi` VRAM telemetry, queue depth, active model & tracing status

## Benchmark, Evals & CI Gate

```powershell
# Zero-GPU CI gate (runs on standard CPU runners, no torch import, no Ollama required)
pytest -m "not gpu" -v

# Deterministic CPU-only 17-case benchmark (zero Ollama / zero GPU)
python evals.py --offline --deterministic --subset all

# Pre-release local GTX 1650 sweep (amended Article III: steady <= 2200 MiB, peak <= 2300 MiB)
python evals.py --offline --subset all --steady-vram-mb 2200 --max-vram-mb 2300

# Full 17-case run uploading dataset & experiment to LangSmith when LANGCHAIN_API_KEY is set
python evals.py --subset all --steady-vram-mb 2200 --max-vram-mb 2300 --output-dir eval_reports
```

Benchmark JSON reports are written to `eval_reports/*.json` (gitignored).

### Verified Local Benchmark (GTX 1650, `qwen2.5:3b`)

| Check / Metric | Result | Target / Gate |
| :--- | :--- | :--- |
| Zero-GPU CI Suite (`pytest -m "not gpu" -v`) | **`55 passed`** (`"torch" not in sys.modules` on vector paths) | 100% pass, zero new pip deps (`001`–`004`) |
| Live 17-Case Go/No-Go (`evals.py --offline --subset all`) | **`5/5 true`** (`exit 0`) | All 5 gates pass |
| Vector Line-Item F1 / Rate-Mapping Accuracy | **`0.962`** / **`0.962`** | `≥ 0.90` / `≥ 0.90` |
| First-Pass Validator Pass Rate / HITL Escalation Recall | **`1.00`** / **`1.00`** | `≥ 0.95` / `= 1.00` |
| Peak VRAM (`pynvml` 250ms sampling) | **`2292 MiB`** | `≤ 2300 MiB` active peak |
| Aggregate (all 17 incl. raster & mixed PDFs) | `schema_validity = 1.00`, `math_accuracy = 1.00`, `line_item_f1 = 0.9127`, `rate_mapping_accuracy = 0.9275`, `total_mape_score = 0.9444`, `agent_fallback_rate = 5.88%` | — |
| Latency by Modality | Vector p50 **`26.4s`** (122-element stress test **`358.6s`**), Mixed **`44.1s`**, Raster p50 **`94.2s`** | — |

# CAD-to-BOQ Extraction & Audit Engine

Local-first **CAD-to-BOQ (Bill of Quantities) Extraction & Audit Engine** optimized for Windows + **NVIDIA GTX 1650 (4 GB VRAM)** using a single **`qwen2.5:3b`** model via Ollama.

## Architecture (5-Layer Stack)

1. **LangChain (`intake_chain.py`, `rates_db.py`):** Linear LCEL intake pipeline (`ezdxf` + CPU `shapely` parsing, `PyMuPDF` PDF parsing, optional sequential YOLOv11n, CUDA flush, crash-isolated CPU `PaddleOCR` subprocess `ocr_worker.py`, `qwen2.5:3b` `json_schema` structured output bounded by `OLLAMA_INTAKE_TIMEOUT_SEC=120`) plus SQLite FTS5 BM25 catalog search and compact `@tool` definitions for `rates.db`.
2. **Deep Agents (`boq_agent.py`):** Autonomous BOQ Estimator subagent (`create_deep_agent` with `StateBackend` virtual filesystem and explicit `TodoListMiddleware`), trade/zone map-reduce partitioning (`partition_max_items=12`), diff-only repair loops, explicit `bridge_substitutions` honesty tracking, and **100% deterministic Python arithmetic** (`Decimal` `ROUND_HALF_UP`).
3. **LangGraph (`master_graph.py`):** Master `StateGraph` orchestrating intake, BOQ estimation, deterministic + batched LLM validation (`validator.py`), bounded cyclic retries (`MAX_RETRIES=2`), persistent SQLite checkpointer (`CHECKPOINTER_TYPE=sqlite`, `checkpoints.db`), `interrupt_before=["human_approval"]`, single-pass HITL override validation (`approved_with_override`, `can_cache=False`), formula-live 4-tab `.xlsx` / sanitized `.csv` / `.json` / `.svg` exports, and SHA-256 caching (`boq_state.db`, `ENGINE_CODE_VERSION="010.0"`).
4. **LangSmith (`evals.py`):** Nested tracing (`LANGCHAIN_TRACING_V2`) and `evaluate()` regression harness across **20 synthetic DXF/PDF blueprints** (5 baseline + 15 adversarial; `max_concurrency=1`, POSIX `/` manifest paths).
5. **LangServe + FastAPI (`server.py`, `static/`):** Serves the zero-build, zero-VRAM **HITL SVG Workbench UI** at `/ui`, stateless `/parse/playground` & `/parse/invoke`, and stateful queued endpoints serialized behind a single-worker `asyncio.Queue` and thread-safe `Semaphore(1)` in `gpu_guard.py`.

## Hardware Safety (GTX 1650 4 GB VRAM)

- Single loaded Ollama model (`qwen2.5:3b`, `Q4_K_M`, `num_ctx=4096`, `num_batch=128`, `temperature=0.0`, `OLLAMA_FLASH_ATTENTION=1`, `OLLAMA_KV_CACHE_TYPE=q8_0`).
- `PaddleOCR` runs strictly on CPU inside a crash-isolated subprocess (`ocr_worker.py`, `device="cpu"`, `timeout=90s`) so PaddlePaddle's allocator cannot consume VRAM or crash `uvicorn`.
- Zero eager `torch` import on pure vector DXF, export, UI, and CPU CI paths (`"torch" not in sys.modules`).
- Verified GTX 1650 budget: **`≤ 2200 MiB` steady-state** (M10 baseline: `1995 MiB` via Ollama `/api/ps` fallback; M9 smoke: `2075 MiB`) and **`≤ 2300 MiB` active `pynvml` peak** (M10 baseline: `2243 MiB`).
- Timed-out blocking worker jobs keep the GPU semaphore and `resume_claim` held inside the worker thread's `finally:` block so a zombie thread cannot overlap GPU execution on 4 GB VRAM.

## Scope & Modality Boundaries

| Input Modality | Extraction Path | Expected Reliability & Limits |
| :--- | :--- | :--- |
| **Vector `.dxf` / `.dwg`** *(via ODA/LibreCAD CPU adapter)* | Deterministic `ezdxf` + CPU `shapely` (`LINE`, `ARC`, `SPLINE`, `LWPOLYLINE`, legacy `POLYLINE`, closed wall prisms, `HATCH` fallback, nested `INSERT`s, `ATTRIB`/`TABLE` schedules, firm layer aliases) | **Primary production path.** Skips redundant LLM intake on verified DXFs. Unsupported `CIRCLE`/`ELLIPSE` wall entities emit `UNSUPPORTED_WALL_ENTITIES_DROPPED`; ambiguous `>=3`-track parallel wall clusters skip collapse with `WALL_COLLAPSE_REVIEW`; `>= 2` agreeing linear `DIMENSION`s required to verify/override scale. |
| **Vector / Scanned `.pdf`** | `PyMuPDF` text + crash-isolated CPU `PaddleOCR` (`ocr_worker.py`, `90s` timeout) + `qwen2.5:3b` `json_schema` intake (`120s` wall-clock timeout) | **Best-effort / HITL-assisted path.** Area labels (`"AREA 45 M2"`, `"45 m²"`) do **not** verify linear units. LLM cannot mutate deterministic `units_detected` or `scale_verified`. Blank/unextracted PDFs escalate via `NO_ELEMENTS_REVIEW` or `SCALE_UNKNOWN_REVIEW`. Dense multi-page PDFs may time out cleanly to HITL (`PDF_LLM_TIMEOUT`). |

## Deployment & Security Posture (Single-Tenant Localhost)

- **Intended deployment:** Single-tenant **localhost** (`127.0.0.1`) workstation. The app does **not** implement multi-user accounts, OAuth, RBAC, or TLS termination.
- **Optional API Key (`BOQ_API_KEY`):** Leave unset for pure localhost use (the Workbench UI makes zero auth prompts and sends no extra header). If binding beyond loopback or sharing on a trusted LAN, set `BOQ_API_KEY` in `.env` and put a TLS reverse proxy in front of `uvicorn`:
  - Protected routes accept `X-API-Key` or `Authorization: Bearer <key>` (`GET /health`, `/`, and `/ui/*` remain public so the UI shell loads).
  - When a protected API call returns `HTTP 401`, the Workbench UI prompts once, stores the key in `sessionStorage` (never `localStorage`), attaches `X-API-Key`, and Blob-downloads artifacts transparently.
- **Built-in hardening:**
  - `POST /generate-boq` enforces allowed blueprint roots (`samples/`, `UPLOADS_DIR`, and optional comma-separated `BOQ_ALLOWED_ROOTS`) via `Path.resolve().is_relative_to(...)` (`HTTP 403` out-of-root).
  - `POST /generate-boq/upload` enforces `50 MB` async chunked cap (`HTTP 413`), magic-byte validation (`HTTP 400`, accepting UTF-8 BOM ASCII DXFs), `< 120`-char sanitized filenames with 64-bit random prefixes, DWG conversion temp cleanup, and startup TTL cleanup (`UPLOAD_TTL_HOURS=24`).
  - Both `.xlsx` and `.csv` exports share `_safe_excel_text()` to neutralize formula injection (`=`, `+`, `-`, `@`, including after leading whitespace/tabs/CR/LF).
  - Override-validated BOQs (`action="override_items"` or failed-validation `approve`) always terminate as `final_status="approved_with_override"` with `can_cache=False`.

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
# (For CPU-only CI/dev without CUDA torch: pip install -r requirements-cpu.txt)

# 3. Configure environment
Copy-Item .env.example .env
# Optional: set LANGCHAIN_API_KEY + LANGCHAIN_TRACING_V2=true for LangSmith
# Optional: set BOQ_API_KEY before exposing beyond 127.0.0.1

# 4. Seed rates.db (INR / metric) & generate 20 synthetic blueprints (5 baseline + 15 adversarial)
python rates_db.py
python sample_generator.py

# 5. Run zero-GPU unit & hardening tests
pytest -m "not gpu" -v

# 6. Start single-worker server (Workbench UI at http://127.0.0.1:8000/ui)
uvicorn server:app --host 127.0.0.1 --port 8000 --workers 1
```

## Endpoints

- `GET  /ui` — Zero-build, zero-VRAM HITL SVG Workbench UI (`/` redirects here)
- `GET  /parse/playground` / `POST /parse/invoke` — LangServe stateless CAD/PDF intake
- `GET  /rate-books` / `GET /rates/search` — Versioned regional/tiered INR rate books & live FTS5 search (`include_provisional=true` for HITL)
- `POST /generate-boq` — Enqueues a stateful LangGraph BOQ run (`BOQ_ALLOWED_ROOTS` enforced; `wait=true` supported)
- `POST /generate-boq/upload` — Multipart `.dxf`/`.dwg`/`.pdf` upload (`50 MB` cap + magic bytes + async DWG conversion)
- `POST /resume-boq` — Resumes a paused thread at `human_approval` (`approve`, `override_items`, `reestimate`, `reject`; concurrent double-resume returns `HTTP 409`)
- `GET  /jobs` / `GET /jobs/{job_id}` / `GET /jobs/{job_id}/artifacts/{kind}` — Job history, checkpoint state & deliverable downloads (`xlsx`, `csv`, `json`, `svg`)
- `GET  /status/{thread_id}` / `GET /artifacts/{thread_id}/{kind}` — Checkpoint inspection & artifact download
- `GET  /aliases` / `DELETE /aliases/{alias_id}` / `GET /layer-aliases` / `POST /layer-aliases` / `GET /corrections` — Firm layer-alias learning & HITL override audit log
- `GET  /health` — Live VRAM telemetry, queue depth, `alias_revision`, active model & tracing status

## Benchmark, Regression Harness & Verification

```powershell
# Zero-GPU CI gate (dual-OS ubuntu-latest + windows-latest + ruff lint job in .github/workflows/ci-cpu.yml)
python -m pytest -m "not gpu" -v
python -m pip check

# Deterministic CPU-only 20-case regression harness (zero Ollama / zero GPU)
python evals.py --offline --deterministic --subset all

# Pre-release local GTX 1650 sweep (steady <= 2200 MiB, peak <= 2300 MiB)
python evals.py --offline --subset baseline --steady-vram-mb 2200 --max-vram-mb 2300
```

Benchmark JSON reports are written to `eval_reports/*.json` (gitignored).

> **Important framing:** The 20-case benchmark (`samples/ground_truth.json`) is a **synthetic regression harness** designed to catch regressions in geometry parsing, scale checks, costing arithmetic, validator gates, and HITL routing. It is **not** independent proof of field accuracy on arbitrary real-world blueprints.

### Post-010 Zero-GPU Verification & Offline Regression Harness

| Check / Metric | Verified Result | Notes |
| :--- | :--- | :--- |
| Zero-GPU CI Suite (`pytest -m "not gpu" -v`) | **`158 passed`** | Includes `test_final_hardening.py` (14), `test_real_world_ui_fixes.py` (15), and `test_v1_1_hardening.py` (5); `"torch" not in sys.modules` verified |
| Dependency Consistency (`pip check`) | **`No broken requirements found.`** | Zero new pip deps added across Features `001`–`010` |
| Offline 20-Case Regression (`evals.py --offline --deterministic --subset all`) | **`7/7 Go/No-Go true` (`exit 0`)** | POSIX `/` paths; zero `\` backslashes in `samples/ground_truth.json` |
| Clean Vector DXF Cases (`13` cases, no LLM) | `f1 = 1.00`, `rate = 1.00`, `first_pass = 1.00` | Includes `case_01` (`₹1,79,754.12`) & `case_02` (`₹4,84,263.15`) at `0.00%` error |
| HITL Escalation Sub-Metric (`3` DXF/PDF cases) | `hitl_escalation_accuracy = 1.00`, `first_pass = 1.00` | `case_05`, `adv_04`, `adv_11` escalate cleanly at `retry_count = 0` |
| Alias-Assisted Sub-Metric (`adv_06`) | `f1 = 1.00`, `rate = 1.00`, `first_pass = 1.00` | Evaluated in isolated temp `boq_state.db` |
| Clean Aggregate incl. 3 Deterministic PDFs (no LLM) | `schema_validity = 1.00`, `math_accuracy = 0.8125`, `f1 = 0.8125`, `rate = 0.8125`, `first_pass = 0.8125` | `case_04`, `adv_09`, `adv_10` fail closed to `interrupted` (`NO_ELEMENTS_REVIEW` / `SCALE_UNKNOWN_REVIEW`) when run with `--deterministic` (zero LLM/OCR) |
| Agent Fallback Rate (offline deterministic) | **`0.00%`** | Zero LLM calls invoked |

### Post-010 Live GTX 1650 Baseline Eval (Feature `010` — `eval_20261229_131052.json`)

- **Go/No-Go:** **`7/7 true`** (`exit 0`), **`0.00%` agent fallback rate** (verified under strict `C4` bridge-substitution tracking)
- **VRAM:** **`1995 MiB` steady** (`ollama_ps_fallback`, limit `2200 MiB`) / **`2243 MiB` device peak** (limit `2300 MiB`)
- **Clean Vector DXFs (`case_01`–`03`):** all `approved`, `f1 = 1.00`, `rate = 1.00`, `first_pass = 1.00` (`25.05s`–`51.32s`, `agent_fallback_used = false`)
- **Unscaled PDF (`case_05_corrupted_edge.pdf`):** `interrupted` (`SCALE_UNKNOWN_REVIEW`), `43.88s`, `hitl_escalation_accuracy = 1.00`, `first_pass = 1.00`
- **Scanned PDF (`case_04_scanned_plan.pdf`, raster):** CPU `PaddleOCR` hit the `90s` `OCR_SUBPROCESS_TIMEOUT` cap (`100.04s`) and failed closed cleanly to `interrupted` (`SCALE_UNKNOWN_REVIEW` / `H8` empty-PDF guard), bringing aggregate clean `f1`/`rate`/`first_pass` across all 4 non-HITL baseline cases to `0.75` (`schema_validity = 1.00`) while all vector headline gates remained `true`.

### Real-World Blueprint Audit Summary (8 Files — `real_world_audit/AUDIT_REPORT_008.md` + M9 Smoke)

| File | Pre-008 Outcome | Post-008 Outcome (`AUDIT_REPORT_008.md`) | Key Note |
| :--- | :--- | :--- | :--- |
| `A-000_cover.dxf` | `4` halluc. els, loop (`107.04s`) | **`0` els, `NO_ELEMENTS_REVIEW` (`5.24s`)** | Zero LLM calls on cover sheet |
| `02_architectural_example-imperial.dwg` | `interrupted` (`SCALE_UNKNOWN_REVIEW`) | **`approved` direct (`38.77s`, `₹8,84,734.84`)** | Post-010 probe: `14` `0.1524 m` pairs collapsed cleanly (`L=90.68m`), `14` linear dims verified |
| `06_cad_blocks_layer0.dwg` | `104` els, loop, `fallback=True` (`437.58s`) | **`approved` HITL (`26.82s`, `fallback=False`)** | `3` anon. agg. els, `4.0 KB` SVG |
| `03_planta.dwg` | `62` els, loop, `fallback=True` (`489.43s`) | **`approved` HITL (`124.38s`, `fallback=False`)** | `30` PT-layer els, `34.0 KB` SVG |
| `model_1to1_metres.dxf` | `1` el, `471 KB` SVG (`20.96s`) | **`approved` (`33.17s`, `18.6 KB` SVG)** | Post-010 probe: `L=178.07m` (`0` false merges on `0.30–0.50m` walls) |
| `08_cubicasa_150dpi.pdf` | **`uvicorn` crash (exit 1)** | **`approved_with_override` (`103.12s`)** | `90s` OCR subprocess timeout caught cleanly; `0` els → `SCALE_UNKNOWN_REVIEW` |
| `07_bit_mesra_brickwork_2pages.pdf` | **`uvicorn` crash (exit 1)** | `603.20s` `gpu_guard` timeout (008) → **M9: `219.76s` `interrupted`** | M9 added `120s` wall-clock `PDF_LLM_TIMEOUT` → `NO_ELEMENTS_REVIEW` (`health=200`) |
| `01_home_floor_plan.dwg` *(14.87 MB DXF)* | `timeout_600s` | **`approved` HITL (`228.43s`, `44` items)** | `₹18,83,651.70`, `12.1 KB` SVG, `fallback=False` |

**Headline real-world delta (pre-008 → 008/009):** `uvicorn` crashes `2 → 0`; completed (incl. HITL) `2/8 → 6/8` (+ `1` clean cover sheet + `1` M9 fast-failing `PDF_LLM_TIMEOUT`); stale duplicate `INTERRUPTED` cards `1 → 0/8`; `agent_fallback_used` `2 → 0/7` non-timeout files; DXF SVG sizes `4.0–34.0 KB` (`≤ 120 KB`).

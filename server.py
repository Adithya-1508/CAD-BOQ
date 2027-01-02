"""FastAPI + LangServe server exposing the CAD-to-BOQ engine behind a single-worker GPU queue.

Endpoints:
  - /parse/playground         (LangServe UI for stateless LangChain intake pipeline)
  - /parse/invoke             (LangServe REST endpoint, serialized via shared GPU semaphore)
  - GET  /rate-books          (List versioned regional/tiered INR rate books)
  - POST /generate-boq        (Enqueues full stateful LangGraph BOQ run onto asyncio.Queue)
  - POST /generate-boq/upload (Multipart blueprint upload + enqueue)
  - POST /resume-boq          (Resumes HITL thread paused before human_approval)
  - GET  /jobs/{job_id}       (Inspect queued/running/interrupted/completed job state)
  - GET  /status/{thread_id}  (Inspect latest LangGraph checkpoint state)
  - GET  /health              (VRAM telemetry, queue depth, model & tracing status)
"""

from __future__ import annotations

import asyncio
import hmac
import json
import logging
import os
import re
import shutil
import sys
import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.runnables import RunnableLambda
from langserve import add_routes

from gpu_guard import get_vram_snapshot, gpu_guard, safe_env_float, safe_env_int
from intake_chain import DWGConversionError, convert_dwg_to_dxf_cpu, intake_chain
from master_graph import close_master_graph, get_master_graph, resume_boq_workflow, run_boq_workflow
from rates_db import (
    DEFAULT_RATE_BOOK_ID,
    get_all_rates,
    get_rate_book,
    init_rates_db,
    list_provisional_rates,
    list_rate_books,
    search_rate_catalog_fts,
)
from schemas import GenerateBOQRequest, IntakeRequest, LayerAlias, RawCADInventory, ResumeBOQRequest
from state_store import (
    add_layer_alias,
    compute_cache_key,
    compute_file_sha256,
    deactivate_layer_alias,
    find_job_by_thread,
    get_alias_revision,
    get_cached_run,
    get_job as get_persisted_job,
    init_state_store,
    list_corrections,
    list_jobs,
    list_layer_aliases,
    reconcile_orphaned_jobs,
    upsert_job,
)

load_dotenv()
logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(name)s: %(message)s")
logger = logging.getLogger(__name__)


def _rebuild_langserve_models(fastapi_app: FastAPI) -> None:
    """Pydantic v2 safeguard for dynamically generated LangServe body schemas."""
    for route in fastapi_app.routes:
        dependant = getattr(route, "dependant", None)
        body_params = getattr(dependant, "body_params", None) if dependant else None
        if not body_params:
            continue
        for param in body_params:
            type_cls = getattr(param, "type_", None)
            if type_cls is not None and hasattr(type_cls, "model_rebuild"):
                try:
                    type_cls.model_rebuild()
                except Exception:
                    pass


_LOOPBACK_HOSTS = {"127.0.0.1", "::1", "[::1]", "localhost"}


def _argv_bind_host(argv: list[str] | None = None) -> str | None:
    """Return the last ``--host`` value in argv (uvicorn CLI), or None.

    Handles both ``--host 0.0.0.0`` and ``--host=0.0.0.0``; like argparse,
    the last occurrence wins. A trailing ``--host`` with no value (or a
    following flag) is ignored -- uvicorn itself rejects that invocation.
    """
    args = sys.argv[1:] if argv is None else argv
    found: str | None = None
    for idx, arg in enumerate(args):
        if arg == "--host":
            if idx + 1 < len(args) and not args[idx + 1].startswith("-"):
                found = args[idx + 1]
        elif arg.startswith("--host="):
            found = arg[len("--host=") :]
    return found


def check_bind_safety(host: str | None = None) -> None:
    """Fail closed: non-loopback bind without API key is refused (011).

    Bind resolution, most authoritative first: explicit ``host`` argument,
    then the uvicorn CLI ``--host`` in ``sys.argv`` (so
    ``uvicorn server:app --host 0.0.0.0`` cannot slip past a loopback
    env default -- the CLI is what actually binds, and it likewise
    overrides ``UVICORN_HOST`` in uvicorn itself), then ``BOQ_BIND_HOST`` /
    ``UVICORN_HOST`` env, then loopback.

    Limitation: argv only reflects this process's command line. A
    programmatic ``uvicorn.run(host=...)`` embed or a reverse proxy in
    front of a loopback bind is invisible here; set ``BOQ_BIND_HOST`` to
    the externally reachable host (and ``BOQ_API_KEY``) in those setups.
    """
    if host is not None:
        bind = host.strip()
    else:
        argv_host = _argv_bind_host()
        if argv_host is not None:
            bind = argv_host.strip()
        else:
            bind = (
                os.getenv("BOQ_BIND_HOST") or os.getenv("UVICORN_HOST") or "127.0.0.1"
            ).strip()
    # An empty host binds all interfaces (INADDR_ANY); only the explicit
    # loopback names pass, everything else fails closed below.
    if bind.lower() in _LOOPBACK_HOSTS:
        return
    if os.getenv("BOQ_API_KEY", "").strip():
        return
    if os.getenv("BOQ_ALLOW_INSECURE_BIND", "").strip() == "1":
        logger.warning("Insecure non-loopback bind %s without BOQ_API_KEY (override set).", bind)
        return
    raise RuntimeError(
        f"Refusing non-loopback bind {bind!r} without BOQ_API_KEY; "
        "set BOQ_API_KEY or BOQ_ALLOW_INSECURE_BIND=1 to override."
    )


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    os.environ.setdefault("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    init_state_store()
    reconciled = reconcile_orphaned_jobs()
    if reconciled > 0:
        logger.warning("Reconciled %d orphaned queued/running job(s) to failed on startup.", reconciled)
    removed_uploads = await asyncio.to_thread(cleanup_stale_uploads)
    if removed_uploads > 0:
        logger.info("Cleaned up %d stale upload entry(ies) exceeding TTL.", removed_uploads)
    get_master_graph()
    await gpu_guard.start()
    _rebuild_langserve_models(fastapi_app)
    check_bind_safety()
    if not os.getenv("BOQ_API_KEY", "").strip():
        logger.warning(
            "BOQ_API_KEY is unset (safe for 127.0.0.1 local use only). "
            "Set BOQ_API_KEY before binding to a non-localhost interface."
        )
    logger.info(
        "CAD-to-BOQ server ready | model=%s | currency=%s | checkpointer=%s",
        os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        os.getenv("DEFAULT_CURRENCY", "INR"),
        os.getenv("CHECKPOINTER_TYPE", "sqlite"),
    )
    try:
        yield
    finally:
        await gpu_guard.stop()
        close_master_graph()


app = FastAPI(
    title="CAD-to-BOQ Extraction & Audit Engine",
    version="1.2.0",
    description="Local-first GTX 1650 (4GB VRAM) CAD-to-BOQ engine built with LangChain, Deep Agents, LangGraph, LangSmith, LangServe, and zero-build HITL SVG Workbench UI.",
    lifespan=lifespan,
)

STATIC_DIR = Path(__file__).resolve().parent / "static"
STATIC_DIR.mkdir(parents=True, exist_ok=True)
app.mount("/ui", StaticFiles(directory=str(STATIC_DIR), html=True), name="ui")

UPLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB async streaming chunks
_ASCII_DXF_GROUP0_MARKERS = frozenset(
    {"SECTION", "HEADER", "CLASSES", "TABLES", "BLOCKS", "ENTITIES", "OBJECTS", "EOF"}
)


def _get_allowed_roots() -> list[Path]:
    """Return resolved directory roots permitted for /generate-boq file_path."""
    candidates: list[Path] = [
        (Path(__file__).resolve().parent / "samples").resolve(),
        Path("samples").resolve(),
        Path(os.getenv("UPLOADS_DIR", "uploads")).resolve(),
    ]
    extra = os.getenv("BOQ_ALLOWED_ROOTS", "")
    for item in extra.split(","):
        cleaned = item.strip()
        if cleaned:
            candidates.append(Path(cleaned).resolve())
    deduped: list[Path] = []
    for root in candidates:
        if root not in deduped:
            deduped.append(root)
    return deduped


def _validate_blueprint_path(raw_path: str) -> Path:
    """Validate file_path against allowed roots BEFORE checking existence (HTTP 403 out-of-root)."""
    candidate = Path(raw_path).resolve()
    allowed_roots = _get_allowed_roots()
    if not any(candidate.is_relative_to(root) for root in allowed_roots):
        raise HTTPException(
            status_code=403,
            detail="Access denied: file_path is outside allowed blueprint roots.",
        )
    if not candidate.exists() or not candidate.is_file():
        raise HTTPException(status_code=404, detail=f"Blueprint file not found: {raw_path}")
    return candidate


def _validate_upload_magic(path: Path, suffix: str) -> None:
    """Validate magic bytes / header signature for .pdf, .dwg, and .dxf uploads."""
    with path.open("rb") as fh:
        head = fh.read(4096)

    if suffix == ".pdf":
        if not head.startswith(b"%PDF-"):
            raise HTTPException(status_code=400, detail="Invalid or spoofed .pdf file header (expected %PDF-).")
        return

    if suffix == ".dwg":
        if not head.startswith(b"AC10"):
            raise HTTPException(status_code=400, detail="Invalid or spoofed .dwg file header (expected AC10).")
        return

    if suffix == ".dxf":
        if head.startswith(b"AutoCAD Binary DXF\r\n\x1a\x00"):
            return
        if b"\x00" in head:
            raise HTTPException(status_code=400, detail="Invalid or spoofed .dxf file header (unexpected binary data).")
        try:
            text = head.decode("utf-8-sig")
        except UnicodeDecodeError:
            text = head.decode("latin-1", errors="ignore")
        lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
        if len(lines) >= 2:
            if lines[0] == "0" and lines[1].upper() in _ASCII_DXF_GROUP0_MARKERS:
                return
            if lines[0] == "999":
                for idx in range(2, len(lines) - 1):
                    if lines[idx] == "0" and lines[idx + 1].upper() in _ASCII_DXF_GROUP0_MARKERS:
                        return
        raise HTTPException(status_code=400, detail="Invalid or spoofed .dxf file header.")


def _sanitize_upload_filename(raw_name: str | None, suffix: str) -> str:
    """Sanitize and truncate upload filenames (< 120 chars) with a 64-bit random hex prefix."""
    stem = Path(raw_name or "plan").stem
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", stem)
    cleaned = re.sub(r"_+", "_", cleaned).strip("._-") or "plan"
    prefix = uuid.uuid4().hex[:16]  # 64-bit random prefix
    max_stem = max(8, 119 - len(prefix) - 1 - len(suffix))
    return f"{prefix}_{cleaned[:max_stem]}{suffix}"


def cleanup_stale_uploads(
    uploads_dir: Path | str | None = None,
    max_age_hours: float | None = None,
) -> int:
    """Remove stale upload files and conv_* directories older than UPLOAD_TTL_HOURS."""
    root = Path(uploads_dir or os.getenv("UPLOADS_DIR", "uploads"))
    if max_age_hours is None:
        ttl_hours = safe_env_float("UPLOAD_TTL_HOURS", 24.0, min_val=0.0)
    else:
        ttl_hours = float(max_age_hours)

    if ttl_hours <= 0 or not root.exists():
        return 0

    cutoff = time.time() - ttl_hours * 3600.0
    removed = 0
    for entry in list(root.iterdir()):
        try:
            if entry.stat().st_mtime >= cutoff:
                continue
            if entry.is_file() or entry.is_symlink():
                entry.unlink(missing_ok=True)
                removed += 1
            elif entry.is_dir() and entry.name.startswith("conv_"):
                shutil.rmtree(entry, ignore_errors=True)
                removed += 1
        except OSError:
            continue
    return removed


def _get_max_upload_bytes() -> int:
    return safe_env_int("MAX_UPLOAD_BYTES", 50 * 1024 * 1024, min_val=1)


@app.middleware("http")
async def optional_api_key_middleware(request: Request, call_next):
    expected = os.getenv("BOQ_API_KEY", "").strip()
    if expected:
        path = request.url.path
        is_public = (
            (request.method == "GET" and path in {"/health", "/"})
            or path == "/ui"
            or path.startswith("/ui/")
        )
        if not is_public:
            provided = request.headers.get("X-API-Key", "").strip()
            if not provided:
                auth = request.headers.get("Authorization", "").strip()
                if auth.lower().startswith("bearer "):
                    provided = auth[7:].strip()
            if not provided or not hmac.compare_digest(
                provided.encode("utf-8"), expected.encode("utf-8")
            ):
                return JSONResponse(
                    status_code=401,
                    content={"detail": "Invalid or missing API key."},
                    headers={"WWW-Authenticate": "Bearer"},
                )
    return await call_next(request)


@app.get("/", include_in_schema=False)
async def root_redirect() -> RedirectResponse:
    return RedirectResponse(url="/ui", status_code=307)


# Unified GPU exclusion: parse intake shares gpu_guard's thread semaphore
# with queued BOQ jobs (held for the whole workflow) and the workflow
# intake node, so parse-vs-job GPU work can never overlap. Held by the
# worker thread itself, so cancel/timeout can never release it while
# intake runs.
_intake_sem = gpu_guard.thread_semaphore
_intake_state = {"zombies": 0}
_intake_state_lock = threading.Lock()


def _zombie_count() -> int:
    """Read the zombie-thread count under its lock (writers hold it too)."""
    with _intake_state_lock:
        return _intake_state["zombies"]


def _intake_timeout() -> float:
    return safe_env_float("PARSE_INVOKE_TIMEOUT_SEC", 180.0, min_val=1.0)


def _run_intake_holding_sem(
    parsed: IntakeRequest, owner_key: Any = None
) -> RawCADInventory:
    try:
        return intake_chain.invoke(parsed)
    finally:
        _intake_sem.release(owner_key=owner_key)


def _guarded_intake_sync(req: IntakeRequest | dict[str, Any]) -> RawCADInventory:
    parsed = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    if not _intake_sem.acquire(timeout=_intake_timeout()):
        raise TimeoutError("Intake busy: GPU semaphore not acquired within timeout")
    return _run_intake_holding_sem(parsed)


async def _guarded_intake_async(req: IntakeRequest | dict[str, Any]) -> RawCADInventory:
    parsed = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    timeout = _intake_timeout()
    # Poll-acquire under an explicit owner token: a cancelled waiter holds
    # nothing and leaves no thread blocked in acquire() that could later
    # seize the semaphore unreleased (verifier HIGH: cancellation leak).
    owner_key = ("parse-async", uuid.uuid4().hex)
    deadline = asyncio.get_running_loop().time() + timeout
    while not _intake_sem.try_acquire(owner_key=owner_key):
        if asyncio.get_running_loop().time() >= deadline:
            raise TimeoutError("Intake busy: GPU semaphore not acquired within timeout")
        await asyncio.sleep(0.01)
    task = asyncio.ensure_future(
        asyncio.to_thread(_run_intake_holding_sem, parsed, owner_key)
    )
    # HIGH5(a): one budget for acquire + run. Time spent waiting for the
    # semaphore counts against the timeout; wait_for only gets what is
    # left of the deadline, not a fresh full timeout.
    loop = asyncio.get_running_loop()
    remaining = max(0.01, deadline - loop.time())
    try:
        return await asyncio.wait_for(asyncio.shield(task), timeout=remaining)
    except BaseException:
        # HIGH5(c): only a still-running thread is a zombie. A normal
        # intake exception (or a cancel landing after completion) means
        # the thread already exited and released the semaphore, so do
        # not inflate the count or attach a callback that would later
        # decrement someone else's zombie.
        if not task.done():
            with _intake_state_lock:
                _intake_state["zombies"] += 1

            def _done(_t: Any) -> None:
                # HIGH5(b): consume the abandoned task's exception so it
                # is not reported as "never retrieved" at GC time. Done
                # before the decrement so observers seeing the count drop
                # know the exception has been retrieved.
                try:
                    if not _t.cancelled():
                        _t.exception()
                finally:
                    with _intake_state_lock:
                        _intake_state["zombies"] = max(
                            0, _intake_state["zombies"] - 1
                        )

            task.add_done_callback(_done)
        raise


guarded_intake_chain = RunnableLambda(
    func=_guarded_intake_sync,
    afunc=_guarded_intake_async,
).with_types(input_type=IntakeRequest, output_type=RawCADInventory)

# Expose stateless LangChain intake pipeline via LangServe (/parse/playground, /parse/invoke, etc.)
add_routes(
    app,
    guarded_intake_chain,
    path="/parse",
    enable_feedback_endpoint=True,
)


def _format_job_response(rec) -> dict[str, Any]:
    payload = rec.result or {}
    state = payload.get("state") or {}
    boq_draft = state.get("boq_draft")
    grand_total = boq_draft.get("grand_total") if isinstance(boq_draft, dict) else None
    return {
        "job_id": rec.job_id,
        "thread_id": rec.thread_id,
        "client_id": rec.client_id,
        "project_name": rec.project_name or state.get("project_name", ""),
        "filename": Path(rec.file_path).name if rec.file_path else "",
        "rate_book_id": rec.rate_book_id or state.get("rate_book_id", DEFAULT_RATE_BOOK_ID),
        "grand_total": grand_total,
        "status": rec.status,
        "next": rec.next_nodes,
        "error": rec.error,
        "final_status": state.get("final_status"),
        "retry_count": state.get("retry_count"),
        "agent_mode": state.get("agent_mode"),
        "agent_fallback_used": state.get("agent_fallback_used"),
        "bridge_substitutions": state.get("bridge_substitutions", []),
        "agent_steps": state.get("agent_steps"),
        "partition_telemetry": state.get("partition_telemetry", []),
        "agent_todos": state.get("agent_todos", []),
        "virtual_fs_snapshot": state.get("virtual_fs_snapshot", []),
        "partitions": state.get("partitions", []),
        "unresolved_elements": state.get("unresolved_elements", []),
        "catalog_miss_hints": state.get("catalog_miss_hints", {}),
        "raw_inventory": state.get("raw_inventory"),
        "intake_warnings": state.get("intake_warnings") or ((state.get("raw_inventory") or {}).get("warnings") if isinstance(state.get("raw_inventory"), dict) else []) or [],
        "validation_report": state.get("validation_report"),
        "boq_draft": boq_draft,
        "cache_hit": bool(rec.cache_hit or state.get("cache_hit", False)),
        "file_sha256": rec.file_sha256 or state.get("file_sha256", ""),
        "output_artifacts": state.get("output_artifacts", {}),
        "overlay_artifacts": state.get("overlay_artifacts", {}),
        "vram_peaks_mb": state.get("vram_peaks_mb", []),
        "execution_log": state.get("execution_log", []),
    }


@app.get("/health")
async def health(request: Request) -> dict[str, Any]:
    expected = os.getenv("BOQ_API_KEY", "").strip()
    if expected:
        provided = request.headers.get("X-API-Key", "").strip()
        auth = request.headers.get("Authorization", "").strip()
        if not provided and auth.lower().startswith("bearer "):
            provided = auth[7:].strip()
        if not provided or not hmac.compare_digest(provided.encode(), expected.encode()):
            return {"status": "ok"}
    tracing_enabled = (
        os.getenv("LANGCHAIN_TRACING_V2", "false").lower() == "true"
        and bool(os.getenv("LANGCHAIN_API_KEY") or os.getenv("LANGSMITH_API_KEY"))
    )
    return {
        "status": "ok",
        "ollama_model": os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        "currency": os.getenv("DEFAULT_CURRENCY", "INR"),
        "default_rate_book_id": DEFAULT_RATE_BOOK_ID,
        "checkpointer_type": os.getenv("CHECKPOINTER_TYPE", "sqlite"),
        "alias_revision": get_alias_revision(),
        "ocr_device": os.getenv("OCR_DEVICE", "cpu"),
        "queue_depth": gpu_guard.queue_depth,
        "live_worker_threads": gpu_guard.live_worker_threads,
        "intake_zombie_threads": _zombie_count(),
        "vram": get_vram_snapshot(stage="health"),
        "langsmith_tracing_active": tracing_enabled,
    }


@app.get("/rate-books")
async def get_rate_books() -> dict[str, Any]:
    books = list_rate_books()
    return {
        "default_rate_book_id": DEFAULT_RATE_BOOK_ID,
        "rate_books": books,
    }


@app.post("/generate-boq")
async def generate_boq(req: GenerateBOQRequest) -> dict[str, Any]:
    target = _validate_blueprint_path(req.file_path)
    book = get_rate_book(req.rate_book_id)
    if book is None:
        available = [b["rate_book_id"] for b in list_rate_books()]
        raise HTTPException(
            status_code=400,
            detail=f"Unknown rate_book_id '{req.rate_book_id}'. Available: {available}",
        )
    canonical_rb = str(book["rate_book_id"])
    effective_currency = (req.currency or book["currency"]).strip().upper()
    book_currency = str(book["currency"]).strip().upper()
    if effective_currency != book_currency:
        raise HTTPException(
            status_code=400,
            detail=(
                f"Currency mismatch: requested '{effective_currency}' but rate book "
                f"'{canonical_rb}' is denominated in '{book_currency}'. "
                "FX conversion is not supported."
            ),
        )

    # Feature 003/007: Expanded SHA-256 content-hash cache lookup (bypasses GPU entirely on hit).
    file_sha = compute_file_sha256(target)
    if not req.force_refresh and not req.force_math_fault_once:
        alias_rev = get_alias_revision()
        cache_key = compute_cache_key(
            file_sha256=file_sha,
            rate_book_id=canonical_rb,
            rate_book_version=book["version"],
            expand_assemblies=req.expand_assemblies,
            enable_wastage=req.enable_wastage,
            alias_revision=alias_rev,
            client_id=req.client_id,
            currency=effective_currency,
            project_name=req.project_name,
            run_vision=req.run_vision,
            skip_llm_audit=req.skip_llm_audit,
            model_name=os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
            partition_max_items=req.partition_max_items,
        )
        cached = get_cached_run(cache_key)
        if cached is not None:
            saved_json = json.loads(Path(cached["boq_json_path"]).read_text(encoding="utf-8"))
            job_id = str(uuid.uuid4())[:12]
            now_ts = time.time()
            boq_data = saved_json.get("boq") or {}
            upsert_job(
                job_id=job_id,
                thread_id=cached["thread_id"],
                client_id=req.client_id,
                project_name=req.project_name or str(saved_json.get("project_name") or ""),
                grand_total=boq_data.get("grand_total"),
                status="completed",
                final_status=saved_json.get("final_status", "approved"),
                file_path=str(target),
                file_sha256=file_sha,
                rate_book_id=canonical_rb,
                cache_hit=True,
                artifacts=cached["artifacts"],
                created_at=now_ts,
                started_at=now_ts,
                finished_at=now_ts,
            )
            return {
                "job_id": job_id,
                "thread_id": cached["thread_id"],
                "client_id": req.client_id,
                "project_name": req.project_name or str(saved_json.get("project_name") or ""),
                "filename": target.name,
                "rate_book_id": canonical_rb,
                "grand_total": boq_data.get("grand_total"),
                "status": "completed",
                "next": [],
                "cache_hit": True,
                "file_sha256": file_sha,
                "final_status": saved_json.get("final_status", "approved"),
                "retry_count": saved_json.get("retry_count", 0),
                "agent_fallback_used": saved_json.get("agent_fallback_used", False),
                "agent_steps": saved_json.get("agent_steps", 0),
                "partition_telemetry": saved_json.get("partition_telemetry", []),
                "boq_draft": boq_data,
                "validation_report": saved_json.get("validation_report"),
                "output_artifacts": cached["artifacts"],
                "overlay_artifacts": {"svg": cached["artifacts"]["svg"]} if "svg" in cached["artifacts"] else {},
            }

    thread_id = f"boq-{uuid.uuid4().hex}"

    async def _run() -> dict[str, Any]:
        return await gpu_guard.run_blocking(
            run_boq_workflow,
            file_path=str(target),
            project_name=req.project_name,
            currency=req.currency,
            thread_id=thread_id,
            run_vision=req.run_vision,
            force_math_fault_once=req.force_math_fault_once,
            skip_llm_audit=req.skip_llm_audit,
            rate_book_id=canonical_rb,
            expand_assemblies=req.expand_assemblies,
            enable_wastage=req.enable_wastage,
            partition_max_items=req.partition_max_items,
            client_id=req.client_id,
            file_sha256=file_sha,
        )

    rec, fut = await gpu_guard.submit(
        thread_id=thread_id,
        coro_factory=_run,
        file_path=str(target),
        file_sha256=file_sha,
        rate_book_id=canonical_rb,
        project_name=req.project_name,
        client_id=req.client_id,
    )
    if req.wait:
        completed = await fut
        return _format_job_response(completed)
    return {
        "job_id": rec.job_id,
        "thread_id": rec.thread_id,
        "status": rec.status,
        "queue_depth": gpu_guard.queue_depth,
        "live_worker_threads": gpu_guard.live_worker_threads,
        "intake_zombie_threads": _zombie_count(),
    }


@app.post("/generate-boq/upload")
async def generate_boq_upload(
    file: UploadFile = File(...),
    project_name: str = Form("Uploaded CAD Project"),
    client_id: str = Form("default"),
    rate_book_id: str = Form(DEFAULT_RATE_BOOK_ID),
    expand_assemblies: bool = Form(False),
    enable_wastage: bool = Form(False),
    wait: bool = Form(False),
) -> Any:
    uploads_dir = Path(os.getenv("UPLOADS_DIR", "uploads"))
    uploads_dir.mkdir(parents=True, exist_ok=True)
    suffix = Path(file.filename or "blueprint.dxf").suffix.lower()
    if suffix not in {".dxf", ".dwg", ".pdf"}:
        raise HTTPException(
            status_code=400,
            detail="Only .dxf, .dwg, and .pdf blueprints are supported.",
        )

    max_bytes = _get_max_upload_bytes()
    saved_path = uploads_dir / _sanitize_upload_filename(file.filename, suffix)
    total_written = 0

    def _write_chunk(path: Path, data: bytes, append: bool) -> None:
        mode = "ab" if append else "wb"
        with path.open(mode) as fh:
            fh.write(data)

    try:
        append_mode = False
        while True:
            chunk = await file.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            total_written += len(chunk)
            if total_written > max_bytes:
                raise HTTPException(
                    status_code=413,
                    detail=f"Uploaded file exceeds maximum allowed size of {max_bytes // (1024 * 1024)} MB.",
                )
            await asyncio.to_thread(_write_chunk, saved_path, chunk, append_mode)
            append_mode = True
        if not append_mode:
            await asyncio.to_thread(_write_chunk, saved_path, b"", False)
        await asyncio.to_thread(_validate_upload_magic, saved_path, suffix)
    except HTTPException:
        saved_path.unlink(missing_ok=True)
        raise
    except Exception:
        saved_path.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    target_path = saved_path
    if suffix == ".dwg":
        out_dir = uploads_dir / f"conv_{uuid.uuid4().hex[:16]}"
        try:
            target_path = await asyncio.to_thread(convert_dwg_to_dxf_cpu, saved_path, out_dir)
        except DWGConversionError as exc:
            saved_path.unlink(missing_ok=True)
            shutil.rmtree(out_dir, ignore_errors=True)
            return JSONResponse(
                status_code=422,
                content={
                    "error_code": exc.code,
                    "detail": exc.message,
                    "install_hint": exc.install_hint,
                },
            )
        except Exception:
            saved_path.unlink(missing_ok=True)
            shutil.rmtree(out_dir, ignore_errors=True)
            raise

    req = GenerateBOQRequest(
        file_path=str(target_path),
        project_name=project_name,
        client_id=client_id.strip() or "default",
        rate_book_id=rate_book_id,
        expand_assemblies=expand_assemblies,
        enable_wastage=enable_wastage,
        wait=wait,
    )
    return await generate_boq(req)


@app.post("/resume-boq")
async def resume_boq(req: ResumeBOQRequest) -> dict[str, Any]:
    graph = get_master_graph()
    snap = graph.get_state({"configurable": {"thread_id": req.thread_id}})
    if not snap.values:
        raise HTTPException(status_code=404, detail=f"Unknown thread_id: {req.thread_id}")
    if "human_approval" not in snap.next:
        raise HTTPException(
            status_code=409,
            detail=f"Thread '{req.thread_id}' is not paused at human_approval (next={list(snap.next)}).",
        )

    existing_job_id = gpu_guard.thread_to_job.get(req.thread_id)
    persisted_job = None
    if existing_job_id is None:
        persisted_job = find_job_by_thread(req.thread_id, statuses=("interrupted",)) or find_job_by_thread(
            req.thread_id
        )
        if persisted_job is not None:
            existing_job_id = persisted_job["job_id"]
    if existing_job_id is not None:
        in_mem = gpu_guard.jobs.get(existing_job_id)
        if in_mem is not None and in_mem.status in {"queued", "running"}:
            raise HTTPException(
                status_code=409,
                detail=f"Thread '{req.thread_id}' is already resuming (job_id={existing_job_id}, status={in_mem.status}).",
            )
    if persisted_job is not None and persisted_job.get("status") in {"queued", "running"}:
        raise HTTPException(
            status_code=409,
            detail=f"Thread '{req.thread_id}' is already resuming (job_id={persisted_job['job_id']}, status={persisted_job['status']}).",
        )
    if not gpu_guard.try_claim_resume(req.thread_id):
        raise HTTPException(
            status_code=409,
            detail=f"Thread '{req.thread_id}' is already resuming.",
        )

    async def _resume() -> dict[str, Any]:
        return await gpu_guard.run_blocking(resume_boq_workflow, req.thread_id, req.decision)

    prev_vals = snap.values or {}
    try:
        rec, fut = await gpu_guard.submit(
            thread_id=req.thread_id,
            coro_factory=_resume,
            job_id=existing_job_id,
            file_path=str(prev_vals.get("file_path") or ""),
            file_sha256=str(prev_vals.get("file_sha256") or "") or None,
            rate_book_id=str(prev_vals.get("rate_book_id") or DEFAULT_RATE_BOOK_ID),
            project_name=str(prev_vals.get("project_name") or ""),
            client_id=str(prev_vals.get("client_id") or "default"),
        )
    except Exception:
        gpu_guard.release_resume(req.thread_id)
        raise
    if req.wait:
        completed = await fut
        return _format_job_response(completed)
    return {
        "job_id": rec.job_id,
        "thread_id": rec.thread_id,
        "status": rec.status,
    }


@app.get("/jobs")
async def list_jobs_route(limit: int = Query(default=25, ge=1, le=100)) -> dict[str, Any]:
    rows = list_jobs(limit=limit)
    summaries: list[dict[str, Any]] = []
    for r in rows:
        fs = r.get("final_status")
        if fs is None and r.get("status") == "completed":
            json_art = (r.get("artifacts") or {}).get("json")
            if json_art:
                jp = Path(json_art)
                if jp.exists():
                    try:
                        fs = json.loads(jp.read_text(encoding="utf-8")).get("final_status")
                    except (OSError, json.JSONDecodeError):
                        fs = None
        summaries.append(
            {
                "job_id": r["job_id"],
                "thread_id": r["thread_id"],
                "client_id": r.get("client_id", "default"),
                "project_name": r.get("project_name", ""),
                "filename": r.get("filename", ""),
                "status": r["status"],
                "final_status": fs,
                "rate_book_id": r.get("rate_book_id", DEFAULT_RATE_BOOK_ID),
                "grand_total": r.get("grand_total"),
                "cache_hit": bool(r.get("cache_hit", False)),
                "created_at": r["created_at"],
            }
        )
    return {"jobs": summaries}


@app.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    rec = gpu_guard.jobs.get(job_id)
    if rec is not None:
        return _format_job_response(rec)
    persisted = get_persisted_job(job_id)
    if persisted is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")

    # Enrich persisted metadata from cached JSON or LangGraph checkpoint when available.
    boq_draft = None
    validation_report = None
    raw_inventory = None
    unresolved_elements: list[str] = []
    catalog_miss_hints: dict[str, list[dict[str, Any]]] = {}
    partitions: list[dict[str, Any]] = []
    partition_telemetry: list[dict[str, Any]] = []
    retry_count: int | None = None
    agent_fallback_used: bool | None = None
    final_status: str | None = None

    artifacts = persisted["artifacts"]
    if "json" in artifacts:
        jp = Path(artifacts["json"])
        if jp.exists():
            try:
                saved = json.loads(jp.read_text(encoding="utf-8"))
                boq_draft = saved.get("boq")
                validation_report = saved.get("validation_report")
                retry_count = saved.get("retry_count")
                agent_fallback_used = saved.get("agent_fallback_used")
                partition_telemetry = saved.get("partition_telemetry", [])
                final_status = saved.get("final_status")
            except OSError:
                pass
    if boq_draft is None or raw_inventory is None:
        try:
            snap = get_master_graph().get_state({"configurable": {"thread_id": persisted["thread_id"]}})
            if snap.values:
                boq_draft = boq_draft or snap.values.get("boq_draft")
                validation_report = validation_report or snap.values.get("validation_report")
                raw_inventory = snap.values.get("raw_inventory")
                unresolved_elements = snap.values.get("unresolved_elements", [])
                catalog_miss_hints = snap.values.get("catalog_miss_hints", {})
                partitions = snap.values.get("partitions", [])
                partition_telemetry = partition_telemetry or snap.values.get("partition_telemetry", [])
                retry_count = snap.values.get("retry_count") if retry_count is None else retry_count
                if agent_fallback_used is None:
                    agent_fallback_used = snap.values.get("agent_fallback_used")
                final_status = final_status or snap.values.get("final_status")
        except Exception:
            pass

    return {
        "job_id": persisted["job_id"],
        "thread_id": persisted["thread_id"],
        "client_id": persisted.get("client_id", "default"),
        "project_name": persisted.get("project_name", ""),
        "filename": persisted.get("filename", ""),
        "rate_book_id": persisted.get("rate_book_id", DEFAULT_RATE_BOOK_ID),
        "grand_total": persisted.get("grand_total")
        if persisted.get("grand_total") is not None
        else (boq_draft.get("grand_total") if isinstance(boq_draft, dict) else None),
        "status": persisted["status"],
        "next": persisted["next_nodes"],
        "error": persisted["error"],
        "final_status": final_status,
        "retry_count": retry_count,
        "agent_fallback_used": agent_fallback_used,
        "partitions": partitions,
        "partition_telemetry": partition_telemetry,
        "unresolved_elements": unresolved_elements,
        "catalog_miss_hints": catalog_miss_hints,
        "raw_inventory": raw_inventory,
        "validation_report": validation_report,
        "boq_draft": boq_draft,
        "cache_hit": persisted["cache_hit"],
        "file_sha256": persisted["file_sha256"],
        "output_artifacts": artifacts,
        "overlay_artifacts": {"svg": artifacts["svg"]} if "svg" in artifacts else {},
    }


@app.get("/jobs/{job_id}/artifacts/{kind}")
async def download_job_artifact(
    job_id: str,
    kind: Literal["xlsx", "csv", "json", "svg"],
) -> FileResponse:
    media_map = {
        "json": "application/json",
        "csv": "text/csv",
        "xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        "svg": "image/svg+xml",
    }
    raw_path: str | None = None
    rec = gpu_guard.jobs.get(job_id)
    if rec is not None:
        state = (rec.result or {}).get("state") or {}
        combined = {
            **(state.get("overlay_artifacts") or {}),
            **(state.get("output_artifacts") or {}),
        }
        raw_path = combined.get(kind)
    if raw_path is None:
        persisted = get_persisted_job(job_id)
        if persisted is None:
            raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
        raw_path = (persisted.get("artifacts") or {}).get(kind)
    if not raw_path:
        raise HTTPException(status_code=404, detail=f"Artifact '{kind}' not available yet for job '{job_id}'.")

    out_dir = Path(os.getenv("OUTPUTS_DIR", "outputs")).resolve()
    candidate = Path(raw_path).resolve()
    if not candidate.is_relative_to(out_dir):
        raise HTTPException(status_code=400, detail="Invalid artifact path.")
    if not candidate.exists():
        raise HTTPException(status_code=404, detail=f"Artifact file '{kind}' missing on disk for job '{job_id}'.")
    return FileResponse(path=str(candidate), media_type=media_map[kind], filename=candidate.name)


@app.get("/rates/search")
async def search_rates_route(
    q: str = Query(default=""),
    rate_book_id: str = Query(default=DEFAULT_RATE_BOOK_ID),
    category: str = Query(default=""),
    unit: str = Query(default=""),
    include_provisional: bool = Query(default=False),
    limit: int = Query(default=8, ge=1, le=25),
) -> dict[str, Any]:
    book = get_rate_book(rate_book_id)
    if book is None:
        available = [b["rate_book_id"] for b in list_rate_books()]
        raise HTTPException(
            status_code=400,
            detail=f"Unknown rate_book_id '{rate_book_id}'. Available: {available}",
        )
    canonical_rb = str(book["rate_book_id"])
    query_clean = q.strip()
    cat_clean = category.strip()
    unit_clean = unit.strip() or None
    if not query_clean:
        rows = get_all_rates(rate_book_id=canonical_rb)
        if cat_clean:
            rows = [r for r in rows if str(r.get("category", "")).lower() == cat_clean.lower()]
        if unit_clean:
            rows = [r for r in rows if str(r.get("unit", "")).lower() == unit_clean.lower()]
        results = rows[:limit]
    else:
        results = search_rate_catalog_fts(
            query_clean,
            category=cat_clean,
            unit=unit_clean,
            rate_book_id=canonical_rb,
            limit=limit,
            min_relevance=0.0,
        )
    if include_provisional:
        prov_rows = list_provisional_rates(unit=unit_clean, rate_book_id=canonical_rb)
        if query_clean:
            ql = query_clean.lower()
            matched_prov = [
                p
                for p in prov_rows
                if ql in p["rate_code"].lower()
                or ql in p["description"].lower()
                or ql in p.get("keywords", "").lower()
                or ql in p["unit"].lower()
            ]
            prov_rows = matched_prov or prov_rows
        existing_codes = {str(r.get("rate_code", "")).upper() for r in results}
        for p in prov_rows:
            if p["rate_code"].upper() not in existing_codes and len(results) < limit:
                results.append(p)
                existing_codes.add(p["rate_code"].upper())
    return {
        "rate_book_id": canonical_rb,
        "query": query_clean,
        "include_provisional": include_provisional,
        "results": results,
    }


@app.get("/aliases")
async def get_aliases_route(client_id: str = "default") -> dict[str, Any]:
    return {
        "client_id": client_id,
        "alias_revision": get_alias_revision(),
        "aliases": list_layer_aliases(client_id=client_id, active_only=True),
    }


@app.delete("/aliases/{alias_id}")
async def delete_alias_route(alias_id: int) -> dict[str, Any]:
    changed, rev = deactivate_layer_alias(alias_id)
    if not changed:
        raise HTTPException(status_code=404, detail=f"Active layer alias {alias_id} not found.")
    return {"alias_id": alias_id, "deactivated": True, "alias_revision": rev}


@app.get("/artifacts/{thread_id}/{kind}")
async def download_artifact(thread_id: str, kind: str) -> FileResponse:
    if not re.fullmatch(r"[a-zA-Z0-9_-]+", thread_id):
        raise HTTPException(status_code=400, detail="Invalid thread_id format.")
    ext_map = {
        "json": ("_boq.json", "application/json"),
        "csv": ("_boq.csv", "text/csv"),
        "xlsx": ("_boq.xlsx", "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
        "svg": ("_overlay.svg", "image/svg+xml"),
    }
    if kind not in ext_map:
        raise HTTPException(status_code=400, detail=f"Unsupported artifact kind '{kind}'. Allowed: {list(ext_map)}")
    suffix, media_type = ext_map[kind]
    out_dir = Path(os.getenv("OUTPUTS_DIR", "outputs")).resolve()
    candidate = (out_dir / f"{thread_id}{suffix}").resolve()
    if not candidate.is_relative_to(out_dir):
        raise HTTPException(status_code=400, detail="Invalid artifact path.")
    if not candidate.exists():
        raise HTTPException(status_code=404, detail=f"Artifact '{kind}' not found for thread '{thread_id}'.")
    return FileResponse(path=str(candidate), media_type=media_type, filename=candidate.name)


@app.get("/corrections")
async def get_corrections(limit: int = 50, client_id: str | None = None) -> dict[str, Any]:
    return {
        "alias_revision": get_alias_revision(),
        "corrections": list_corrections(limit=limit, client_id=client_id),
    }


@app.get("/layer-aliases")
async def get_layer_aliases_route(client_id: str = "default") -> dict[str, Any]:
    return {
        "client_id": client_id,
        "alias_revision": get_alias_revision(),
        "aliases": list_layer_aliases(client_id=client_id, active_only=True),
    }


@app.post("/layer-aliases")
async def create_layer_alias_route(alias: LayerAlias) -> dict[str, Any]:
    alias_id, rev = add_layer_alias(
        layer_pattern=alias.layer_pattern,
        category=alias.category,
        subtype=alias.subtype,
        default_rate_code=alias.default_rate_code,
        client_id=alias.client_id,
        notes=alias.notes,
    )
    return {"alias_id": alias_id, "alias_revision": rev, "alias": alias.model_dump()}


@app.delete("/layer-aliases/{alias_id}")
async def delete_layer_alias_route(alias_id: int) -> dict[str, Any]:
    changed, rev = deactivate_layer_alias(alias_id)
    if not changed:
        raise HTTPException(status_code=404, detail=f"Active layer alias {alias_id} not found.")
    return {"alias_id": alias_id, "deactivated": True, "alias_revision": rev}


@app.get("/status/{thread_id}")
async def get_thread_status(thread_id: str) -> dict[str, Any]:
    graph = get_master_graph()
    snap = graph.get_state({"configurable": {"thread_id": thread_id}})
    if not snap.values:
        raise HTTPException(status_code=404, detail=f"Unknown thread_id: {thread_id}")
    return {
        "thread_id": thread_id,
        "next": list(snap.next),
        "final_status": snap.values.get("final_status"),
        "retry_count": snap.values.get("retry_count"),
        "agent_fallback_used": snap.values.get("agent_fallback_used"),
        "agent_steps": snap.values.get("agent_steps"),
        "partition_telemetry": snap.values.get("partition_telemetry", []),
        "unresolved_elements": snap.values.get("unresolved_elements", []),
        "catalog_miss_hints": snap.values.get("catalog_miss_hints", {}),
        "validation_report": snap.values.get("validation_report"),
        "boq_draft": snap.values.get("boq_draft"),
        "output_artifacts": snap.values.get("output_artifacts", {}),
        "overlay_artifacts": snap.values.get("overlay_artifacts", {}),
        "execution_log": snap.values.get("execution_log", []),
    }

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
import json
import logging
import os
import re
import shutil
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from langchain_core.runnables import RunnableLambda
from langserve import add_routes

from gpu_guard import get_vram_snapshot, gpu_guard
from intake_chain import DWGConversionError, convert_dwg_to_dxf_cpu, intake_chain
from master_graph import close_master_graph, get_master_graph, resume_boq_workflow, run_boq_workflow
from rates_db import DEFAULT_RATE_BOOK_ID, get_rate_book, init_rates_db, list_rate_books
from schemas import GenerateBOQRequest, IntakeRequest, LayerAlias, RawCADInventory, ResumeBOQRequest
from state_store import (
    add_layer_alias,
    compute_cache_key,
    compute_file_sha256,
    deactivate_layer_alias,
    get_alias_revision,
    get_cached_run,
    get_job as get_persisted_job,
    init_state_store,
    list_corrections,
    list_layer_aliases,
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


@asynccontextmanager
async def lifespan(fastapi_app: FastAPI):
    os.environ.setdefault("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    init_state_store()
    get_master_graph()
    await gpu_guard.start()
    _rebuild_langserve_models(fastapi_app)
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
    version="1.1.0",
    description="Local-first GTX 1650 (4GB VRAM) CAD-to-BOQ engine built with LangChain, Deep Agents, LangGraph, LangSmith, and LangServe.",
    lifespan=lifespan,
)


def _guarded_intake_sync(req: IntakeRequest | dict[str, Any]) -> RawCADInventory:
    parsed = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    return intake_chain.invoke(parsed)


async def _guarded_intake_async(req: IntakeRequest | dict[str, Any]) -> RawCADInventory:
    parsed = IntakeRequest.model_validate(req) if isinstance(req, dict) else req
    async with gpu_guard.semaphore:
        return await asyncio.to_thread(intake_chain.invoke, parsed)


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
    return {
        "job_id": rec.job_id,
        "thread_id": rec.thread_id,
        "status": rec.status,
        "next": rec.next_nodes,
        "error": rec.error,
        "final_status": state.get("final_status"),
        "retry_count": state.get("retry_count"),
        "agent_mode": state.get("agent_mode"),
        "agent_fallback_used": state.get("agent_fallback_used"),
        "agent_steps": state.get("agent_steps"),
        "partition_telemetry": state.get("partition_telemetry", []),
        "agent_todos": state.get("agent_todos", []),
        "virtual_fs_snapshot": state.get("virtual_fs_snapshot", []),
        "partitions": state.get("partitions", []),
        "unresolved_elements": state.get("unresolved_elements", []),
        "catalog_miss_hints": state.get("catalog_miss_hints", {}),
        "validation_report": state.get("validation_report"),
        "boq_draft": state.get("boq_draft"),
        "cache_hit": bool(rec.cache_hit or state.get("cache_hit", False)),
        "file_sha256": rec.file_sha256 or state.get("file_sha256", ""),
        "output_artifacts": state.get("output_artifacts", {}),
        "overlay_artifacts": state.get("overlay_artifacts", {}),
        "vram_peaks_mb": state.get("vram_peaks_mb", []),
        "execution_log": state.get("execution_log", []),
    }


@app.get("/health")
async def health() -> dict[str, Any]:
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
    target = Path(req.file_path)
    if not target.exists():
        raise HTTPException(status_code=404, detail=f"Blueprint file not found: {req.file_path}")
    book = get_rate_book(req.rate_book_id)
    if book is None:
        available = [b["rate_book_id"] for b in list_rate_books()]
        raise HTTPException(
            status_code=400,
            detail=f"Unknown rate_book_id '{req.rate_book_id}'. Available: {available}",
        )

    # Feature 003: SHA-256 content-hash cache lookup (bypasses GPU entirely on hit).
    file_sha = compute_file_sha256(target)
    if not req.force_refresh and not req.force_math_fault_once:
        alias_rev = get_alias_revision()
        cache_key = compute_cache_key(
            file_sha256=file_sha,
            rate_book_id=req.rate_book_id,
            rate_book_version=book["version"],
            expand_assemblies=req.expand_assemblies,
            enable_wastage=req.enable_wastage,
            alias_revision=alias_rev,
            client_id=req.client_id,
        )
        cached = get_cached_run(cache_key)
        if cached is not None:
            saved_json = json.loads(Path(cached["boq_json_path"]).read_text(encoding="utf-8"))
            job_id = str(uuid.uuid4())[:12]
            now_ts = time.time()
            upsert_job(
                job_id=job_id,
                thread_id=cached["thread_id"],
                client_id=req.client_id,
                status="completed",
                file_path=str(target),
                file_sha256=file_sha,
                rate_book_id=req.rate_book_id,
                cache_hit=True,
                artifacts=cached["artifacts"],
                created_at=now_ts,
                started_at=now_ts,
                finished_at=now_ts,
            )
            return {
                "job_id": job_id,
                "thread_id": cached["thread_id"],
                "status": "completed",
                "next": [],
                "cache_hit": True,
                "file_sha256": file_sha,
                "final_status": saved_json.get("final_status", "approved"),
                "retry_count": saved_json.get("retry_count", 0),
                "boq_draft": saved_json.get("boq"),
                "validation_report": saved_json.get("validation_report"),
                "output_artifacts": cached["artifacts"],
                "overlay_artifacts": {"svg": cached["artifacts"]["svg"]} if "svg" in cached["artifacts"] else {},
            }

    thread_id = f"boq-{uuid.uuid4().hex[:10]}"

    async def _run() -> dict[str, Any]:
        return await asyncio.to_thread(
            run_boq_workflow,
            file_path=str(target),
            project_name=req.project_name,
            currency=req.currency,
            thread_id=thread_id,
            run_vision=req.run_vision,
            force_math_fault_once=req.force_math_fault_once,
            skip_llm_audit=req.skip_llm_audit,
            rate_book_id=req.rate_book_id,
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
        rate_book_id=req.rate_book_id,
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
    }


@app.post("/generate-boq/upload")
async def generate_boq_upload(
    file: UploadFile = File(...),
    project_name: str = Form("Uploaded CAD Project"),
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

    saved_path = uploads_dir / f"{uuid.uuid4().hex[:8]}_{Path(file.filename or 'plan').name}"
    with saved_path.open("wb") as out:
        shutil.copyfileobj(file.file, out)

    target_path = saved_path
    if suffix == ".dwg":
        try:
            out_dir = uploads_dir / f"conv_{uuid.uuid4().hex[:8]}"
            target_path = convert_dwg_to_dxf_cpu(saved_path, out_dir)
        except DWGConversionError as exc:
            return JSONResponse(
                status_code=422,
                content={
                    "error_code": exc.code,
                    "detail": exc.message,
                    "install_hint": exc.install_hint,
                },
            )

    req = GenerateBOQRequest(
        file_path=str(target_path),
        project_name=project_name,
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

    async def _resume() -> dict[str, Any]:
        return await asyncio.to_thread(resume_boq_workflow, req.thread_id, req.decision)

    rec, fut = await gpu_guard.submit(thread_id=req.thread_id, coro_factory=_resume)
    if req.wait:
        completed = await fut
        return _format_job_response(completed)
    return {
        "job_id": rec.job_id,
        "thread_id": rec.thread_id,
        "status": rec.status,
    }


@app.get("/jobs/{job_id}")
async def get_job(job_id: str) -> dict[str, Any]:
    rec = gpu_guard.jobs.get(job_id)
    if rec is not None:
        return _format_job_response(rec)
    persisted = get_persisted_job(job_id)
    if persisted is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
    return {
        "job_id": persisted["job_id"],
        "thread_id": persisted["thread_id"],
        "status": persisted["status"],
        "next": persisted["next_nodes"],
        "error": persisted["error"],
        "cache_hit": persisted["cache_hit"],
        "file_sha256": persisted["file_sha256"],
        "output_artifacts": persisted["artifacts"],
        "overlay_artifacts": {"svg": persisted["artifacts"]["svg"]} if "svg" in persisted["artifacts"] else {},
    }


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

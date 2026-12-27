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
import logging
import os
import shutil
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from fastapi import FastAPI, File, Form, HTTPException, UploadFile
from fastapi.responses import JSONResponse
from langchain_core.runnables import RunnableLambda
from langserve import add_routes

from gpu_guard import get_vram_snapshot, gpu_guard
from intake_chain import DWGConversionError, convert_dwg_to_dxf_cpu, intake_chain
from master_graph import get_master_graph, resume_boq_workflow, run_boq_workflow
from rates_db import DEFAULT_RATE_BOOK_ID, get_rate_book, init_rates_db, list_rate_books
from schemas import GenerateBOQRequest, IntakeRequest, RawCADInventory, ResumeBOQRequest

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
    init_rates_db()
    get_master_graph()
    await gpu_guard.start()
    _rebuild_langserve_models(fastapi_app)
    logger.info(
        "CAD-to-BOQ server ready | model=%s | currency=%s | checkpointer=%s",
        os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        os.getenv("DEFAULT_CURRENCY", "INR"),
        os.getenv("CHECKPOINTER_TYPE", "memory"),
    )
    try:
        yield
    finally:
        await gpu_guard.stop()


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
        "output_artifacts": state.get("output_artifacts", {}),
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
        "checkpointer_type": os.getenv("CHECKPOINTER_TYPE", "memory"),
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
    if get_rate_book(req.rate_book_id) is None:
        available = [b["rate_book_id"] for b in list_rate_books()]
        raise HTTPException(
            status_code=400,
            detail=f"Unknown rate_book_id '{req.rate_book_id}'. Available: {available}",
        )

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
        )

    rec, fut = await gpu_guard.submit(thread_id=thread_id, coro_factory=_run)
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
    if rec is None:
        raise HTTPException(status_code=404, detail=f"Unknown job_id: {job_id}")
    return _format_job_response(rec)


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
        "execution_log": snap.values.get("execution_log", []),
    }

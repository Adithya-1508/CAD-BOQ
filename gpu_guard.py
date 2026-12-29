"""GPU memory guard, VRAM telemetry, ChatOllama factory, and single-worker asyncio.Queue.

Ensures strict sequential GPU access across both FastAPI endpoints (/generate-boq,
/resume-boq) and LangServe routes (/parse/*) on a 4GB VRAM NVIDIA GTX 1650.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import os
import subprocess
import sys
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable

import httpx
from dotenv import load_dotenv
from langchain_ollama import ChatOllama

load_dotenv()
logger = logging.getLogger(__name__)


def flush_cuda_cache(stage: str = "unspecified") -> dict[str, Any]:
    """Release Python garbage and PyTorch CUDA allocator cache before calling Ollama."""
    gc.collect()
    torch_flushed = False
    try:
        # Avoid cold-importing PyTorch (~9s on Windows) when no GPU vision model ran.
        if "torch" in sys.modules:
            torch = sys.modules["torch"]
            if torch.cuda.is_available():
                torch.cuda.synchronize()
                torch.cuda.empty_cache()
                if hasattr(torch.cuda, "ipc_collect"):
                    torch.cuda.ipc_collect()
                torch_flushed = True
    except Exception as exc:  # pragma: no cover - optional runtime edge
        logger.debug("CUDA flush skipped at %s: %s", stage, exc)

    snap = get_vram_snapshot(stage=stage)
    snap["torch_flushed"] = torch_flushed
    return snap


def get_vram_snapshot(stage: str = "check") -> dict[str, Any]:
    """Query nvidia-smi for current GTX 1650 VRAM usage in MiB."""
    warn_mb = int(os.getenv("MAX_VRAM_MB_WARN", "3584"))
    try:
        proc = subprocess.run(
            [
                "nvidia-smi",
                "--query-gpu=memory.used,memory.free,memory.total,utilization.gpu",
                "--format=csv,noheader,nounits",
            ],
            capture_output=True,
            text=True,
            timeout=3,
            check=True,
        )
        line = proc.stdout.strip().splitlines()[0]
        used_s, free_s, total_s, util_s = [part.strip() for part in line.split(",")[:4]]
        used_mb = int(float(used_s))
        free_mb = int(float(free_s))
        total_mb = int(float(total_s))
        util_pct = int(float(util_s))
        if used_mb > warn_mb:
            logger.warning(
                "VRAM usage %d MiB exceeded safety threshold %d MiB at stage '%s'",
                used_mb,
                warn_mb,
                stage,
            )
        return {
            "stage": stage,
            "timestamp": round(time.time(), 2),
            "used_mb": used_mb,
            "free_mb": free_mb,
            "total_mb": total_mb,
            "util_pct": util_pct,
            "within_budget": used_mb <= warn_mb,
        }
    except Exception as exc:
        return {
            "stage": stage,
            "timestamp": round(time.time(), 2),
            "used_mb": None,
            "free_mb": None,
            "total_mb": None,
            "util_pct": None,
            "within_budget": None,
            "error": str(exc),
        }


def build_chat_ollama(
    *,
    temperature: float = 0.0,
    num_ctx: int | None = None,
    num_batch: int | None = None,
    model: str | None = None,
    timeout_sec: float | None = None,
) -> ChatOllama:
    """Create a GTX 1650-safe ChatOllama instance pinned to a single model."""
    kwargs: dict[str, Any] = {}
    if timeout_sec is not None and timeout_sec > 0:
        kwargs["client_kwargs"] = {
            "timeout": httpx.Timeout(connect=10.0, read=float(timeout_sec), write=30.0, pool=10.0)
        }
    return ChatOllama(
        model=model or os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
        temperature=temperature,
        num_ctx=num_ctx if num_ctx is not None else int(os.getenv("OLLAMA_NUM_CTX", "4096")),
        num_batch=(
            num_batch if num_batch is not None else int(os.getenv("OLLAMA_NUM_BATCH", "128"))
        ),
        keep_alive=os.getenv("OLLAMA_KEEP_ALIVE", "5m"),
        **kwargs,
    )


@dataclass
class JobRecord:
    job_id: str
    thread_id: str
    status: str = "queued"  # queued | running | interrupted | completed | failed
    created_at: float = field(default_factory=time.time)
    started_at: float | None = None
    finished_at: float | None = None
    result: dict[str, Any] | None = None
    error: str | None = None
    next_nodes: list[str] = field(default_factory=list)
    file_path: str = ""
    file_sha256: str | None = None
    rate_book_id: str = "IN-BASE-2026"
    project_name: str = ""
    cache_hit: bool = False
    client_id: str = "default"


@dataclass
class _QueueItem:
    record: JobRecord
    coro_factory: Callable[[], Awaitable[dict[str, Any]]]
    future: asyncio.Future[JobRecord]


class GPUGuard:
    """Process-wide single-worker asyncio.Queue + Semaphore(1) protecting the GTX 1650."""

    def __init__(self) -> None:
        self._semaphore: asyncio.Semaphore | None = None
        self._queue: asyncio.Queue[_QueueItem | None] | None = None
        self._worker_task: asyncio.Task[None] | None = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self.jobs: dict[str, JobRecord] = {}
        self.thread_to_job: dict[str, str] = {}
        self.active_resumes: set[str] = set()

    def try_claim_resume(self, thread_id: str) -> bool:
        """Synchronously claim a thread_id for /resume-boq to prevent concurrent double-resumes."""
        if thread_id in self.active_resumes:
            return False
        self.active_resumes.add(thread_id)
        return True

    def release_resume(self, thread_id: str) -> None:
        """Release a previously claimed resume lock for thread_id."""
        self.active_resumes.discard(thread_id)

    def _ensure_loop_primitives(self) -> None:
        loop = asyncio.get_running_loop()
        if self._loop is not loop or self._semaphore is None or self._queue is None:
            self._loop = loop
            self._semaphore = asyncio.Semaphore(1)
            self._queue = asyncio.Queue()

    @property
    def semaphore(self) -> asyncio.Semaphore:
        self._ensure_loop_primitives()
        assert self._semaphore is not None
        return self._semaphore

    @property
    def queue_depth(self) -> int:
        if self._queue is None:
            return 0
        return self._queue.qsize()

    async def start(self) -> None:
        self._ensure_loop_primitives()
        if self._worker_task is None or self._worker_task.done():
            self._worker_task = asyncio.create_task(self._worker_loop(), name="gpu-single-worker")
            logger.info("GPUGuard single-worker asyncio.Queue started.")

    async def stop(self) -> None:
        if self._queue is not None and self._worker_task is not None and not self._worker_task.done():
            await self._queue.put(None)
            try:
                await asyncio.wait_for(self._worker_task, timeout=10.0)
            except asyncio.TimeoutError:
                self._worker_task.cancel()
                try:
                    await self._worker_task
                except asyncio.CancelledError:
                    pass
        # Drain any queued items so awaiting callers never hang after shutdown.
        if self._queue is not None:
            while True:
                try:
                    pending = self._queue.get_nowait()
                except asyncio.QueueEmpty:
                    break
                if pending is not None:
                    pending.record.status = "failed"
                    pending.record.error = "RuntimeError: GPUGuard stopped before job execution."
                    pending.record.finished_at = time.time()
                    self.release_resume(pending.record.thread_id)
                    if not pending.future.done():
                        pending.future.set_result(pending.record)
                self._queue.task_done()
        self.active_resumes.clear()
        self._worker_task = None
        logger.info("GPUGuard single-worker stopped.")

    def _persist_job(self, rec: JobRecord) -> None:
        try:
            from state_store import upsert_job

            state = (rec.result or {}).get("state") or {}
            artifacts = {
                **(state.get("overlay_artifacts") or {}),
                **(state.get("output_artifacts") or {}),
            }
            boq_draft = state.get("boq_draft") or {}
            grand_total = boq_draft.get("grand_total") if isinstance(boq_draft, dict) else None
            upsert_job(
                job_id=rec.job_id,
                thread_id=rec.thread_id,
                client_id=rec.client_id,
                project_name=rec.project_name or str(state.get("project_name") or ""),
                grand_total=grand_total,
                status=rec.status,
                file_path=rec.file_path,
                file_sha256=rec.file_sha256 or state.get("file_sha256"),
                rate_book_id=rec.rate_book_id,
                cache_hit=rec.cache_hit,
                next_nodes=rec.next_nodes,
                error=rec.error,
                artifacts=artifacts,
                created_at=rec.created_at,
                started_at=rec.started_at,
                finished_at=rec.finished_at,
            )
        except Exception as exc:  # pragma: no cover - defensive persistence guard
            logger.debug("Job persistence skipped for %s: %s", rec.job_id, exc)

    async def submit(
        self,
        thread_id: str,
        coro_factory: Callable[[], Awaitable[dict[str, Any]]],
        *,
        job_id: str | None = None,
        file_path: str = "",
        file_sha256: str | None = None,
        rate_book_id: str = "IN-BASE-2026",
        project_name: str = "",
        client_id: str = "default",
    ) -> tuple[JobRecord, asyncio.Future[JobRecord]]:
        await self.start()
        assert self._queue is not None
        loop = asyncio.get_running_loop()
        target_job_id = job_id or str(uuid.uuid4())[:12]
        existing = self.jobs.get(target_job_id)
        if existing is not None:
            existing.status = "queued"
            existing.error = None
            existing.next_nodes = []
            existing.finished_at = None
            if file_path:
                existing.file_path = file_path
            if file_sha256:
                existing.file_sha256 = file_sha256
            if rate_book_id:
                existing.rate_book_id = rate_book_id
            if project_name:
                existing.project_name = project_name
            if client_id:
                existing.client_id = client_id
            record = existing
        else:
            created_at = time.time()
            if job_id is not None:
                try:
                    from state_store import get_job

                    persisted = get_job(target_job_id)
                    if persisted is not None:
                        created_at = float(persisted["created_at"])
                        file_path = file_path or persisted.get("file_path", "")
                        file_sha256 = file_sha256 or persisted.get("file_sha256")
                        rate_book_id = rate_book_id or persisted.get("rate_book_id", "IN-BASE-2026")
                        project_name = project_name or persisted.get("project_name", "")
                        client_id = client_id or persisted.get("client_id", "default")
                except Exception as exc:  # pragma: no cover - defensive persistence guard
                    logger.debug("Existing job lookup skipped for %s: %s", target_job_id, exc)
            record = JobRecord(
                job_id=target_job_id,
                thread_id=thread_id,
                status="queued",
                created_at=created_at,
                file_path=file_path,
                file_sha256=file_sha256,
                rate_book_id=rate_book_id,
                project_name=project_name,
                client_id=client_id,
            )
            self.jobs[target_job_id] = record
        self.thread_to_job[thread_id] = target_job_id
        self._persist_job(record)
        if job_id is not None:
            try:
                from state_store import supersede_thread_interrupted_jobs

                supersede_thread_interrupted_jobs(thread_id, target_job_id)
            except Exception as exc:  # pragma: no cover - defensive persistence guard
                logger.debug("Supersede interrupted rows skipped for %s: %s", thread_id, exc)
        fut: asyncio.Future[JobRecord] = loop.create_future()
        await self._queue.put(_QueueItem(record=record, coro_factory=coro_factory, future=fut))
        return record, fut

    @staticmethod
    def _resolve_timeout_sec() -> float:
        raw = os.getenv("JOB_TIMEOUT_SECONDS", "600")
        try:
            val = float(raw)
            if val <= 0:
                raise ValueError("must be > 0")
            return val
        except ValueError:
            logger.warning("Invalid JOB_TIMEOUT_SECONDS=%r; falling back to 600s.", raw)
            return 600.0

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                break

            rec = item.record
            try:
                rec.status = "running"
                rec.started_at = time.time()
                self._persist_job(rec)
                timeout_sec = self._resolve_timeout_sec()
                async with self.semaphore:
                    payload = await asyncio.wait_for(item.coro_factory(), timeout=timeout_sec)
                rec.result = payload
                next_nodes = list(payload.get("next", []))
                rec.next_nodes = next_nodes
                if next_nodes:
                    rec.status = "interrupted"
                else:
                    rec.status = "completed"
            except asyncio.TimeoutError:
                timeout_sec = self._resolve_timeout_sec()
                logger.error("GPU job %s (thread %s) timed out after %.1fs", rec.job_id, rec.thread_id, timeout_sec)
                rec.status = "failed"
                rec.error = f"JobTimeoutError: exceeded {timeout_sec:.0f}s wall-clock limit"
            except Exception as exc:
                logger.exception("GPU job %s (thread %s) failed: %s", rec.job_id, rec.thread_id, exc)
                rec.status = "failed"
                rec.error = f"{type(exc).__name__}: {exc}"
            finally:
                rec.finished_at = time.time()
                self.release_resume(rec.thread_id)
                self._persist_job(rec)
                flush_cuda_cache(stage=f"job_done:{rec.job_id}")
                if not item.future.done():
                    item.future.set_result(rec)
                self._queue.task_done()


gpu_guard = GPUGuard()

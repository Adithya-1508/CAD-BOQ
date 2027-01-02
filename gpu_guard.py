"""GPU memory guard, VRAM telemetry, ChatOllama factory, and single-worker asyncio.Queue.

Ensures strict sequential GPU access across both FastAPI endpoints (/generate-boq,
/resume-boq) and LangServe routes (/parse/*) on a 4GB VRAM NVIDIA GTX 1650.
"""

from __future__ import annotations

import asyncio
import gc
import logging
import math
import os
import subprocess
import sys
import threading
import time
import uuid
from contextlib import contextmanager
from dataclasses import dataclass, field
from typing import Any, Awaitable, Callable, Iterator

import httpx
from dotenv import load_dotenv
from langchain_ollama import ChatOllama

load_dotenv()
logger = logging.getLogger(__name__)


def safe_env_int(name: str, default: int, *, min_val: int | None = None) -> int:
    """Safely parse an integer environment variable with fallback default and optional lower bound."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = int(raw.strip())
        if min_val is not None and val < min_val:
            raise ValueError(f"must be >= {min_val}")
        return val
    except (TypeError, ValueError):
        logger.warning("Invalid integer env %s=%r; falling back to %d.", name, raw, default)
        return default


def safe_env_float(name: str, default: float, *, min_val: float | None = None) -> float:
    """Safely parse a finite float environment variable with fallback default and optional lower bound."""
    raw = os.getenv(name)
    if raw is None or raw.strip() == "":
        return default
    try:
        val = float(raw.strip())
        if not math.isfinite(val):
            raise ValueError("must be finite")
        if min_val is not None and val < min_val:
            raise ValueError(f"must be >= {min_val}")
        return val
    except (TypeError, ValueError):
        logger.warning("Invalid float env %s=%r; falling back to %s.", name, raw, default)
        return default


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
    warn_mb = safe_env_int("MAX_VRAM_MB_WARN", 3584, min_val=1)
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
    num_predict: int | None = None,
    model: str | None = None,
    timeout_sec: float | None = None,
) -> ChatOllama:
    """Create a GTX 1650-safe ChatOllama instance pinned to a single model."""
    kwargs: dict[str, Any] = {}
    if timeout_sec is not None and timeout_sec > 0:
        kwargs["client_kwargs"] = {
            "timeout": httpx.Timeout(connect=10.0, read=float(timeout_sec), write=30.0, pool=10.0)
        }
    if num_predict is not None and num_predict > 0:
        kwargs["num_predict"] = int(num_predict)
    return ChatOllama(
        model=model or os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        base_url=os.getenv("OLLAMA_BASE_URL", "http://127.0.0.1:11434"),
        temperature=temperature,
        num_ctx=num_ctx if num_ctx is not None else safe_env_int("OLLAMA_NUM_CTX", 4096, min_val=512),
        num_batch=(
            num_batch if num_batch is not None else safe_env_int("OLLAMA_NUM_BATCH", 128, min_val=1)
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


class GPUThreadSemaphore:
    """Reentrant single-owner thread semaphore unifying ALL GPU work.

    One instance (``gpu_guard.thread_semaphore``) is shared by LangServe
    parse intake, queued BOQ jobs (held for the whole workflow thread) and
    the workflow intake node, so parse-vs-job GPU work can never overlap on
    the 4 GB card. Reentrant for the owning thread (job thread -> intake
    node); async callers acquire under an explicit ``owner_key`` token and
    the worker thread releases that token, so cancellation while *waiting*
    holds nothing and cancellation while *running* leaves ownership with
    the zombie thread until it exits.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._owner: Any = None
        self._depth = 0

    @staticmethod
    def _key(owner_key: Any) -> Any:
        return owner_key if owner_key is not None else ("thread", threading.get_ident())

    def acquire(
        self,
        blocking: bool = True,
        timeout: float | None = None,
        *,
        owner_key: Any = None,
    ) -> bool:
        key = self._key(owner_key)
        deadline = None if timeout is None else time.monotonic() + max(0.0, timeout)
        with self._cond:
            while self._owner is not None and self._owner != key:
                if not blocking:
                    return False
                if deadline is None:
                    self._cond.wait()
                else:
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return False
                    self._cond.wait(remaining)
            self._owner = key
            self._depth += 1
            return True

    def try_acquire(self, *, owner_key: Any = None) -> bool:
        return self.acquire(blocking=False, owner_key=owner_key)

    def release(self, *, owner_key: Any = None) -> bool:
        key = self._key(owner_key)
        with self._cond:
            if self._owner != key or self._depth <= 0:
                return False
            self._depth -= 1
            if self._depth == 0:
                self._owner = None
                self._cond.notify_all()
            return True

    def locked(self) -> bool:
        with self._cond:
            return self._owner is not None

    @contextmanager
    def hold(self, timeout: float | None = None, *, owner_key: Any = None) -> Iterator[None]:
        if not self.acquire(timeout=timeout, owner_key=owner_key):
            raise TimeoutError("GPU semaphore not acquired within timeout")
        try:
            yield
        finally:
            self.release(owner_key=owner_key)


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
        self._active_release: tuple[dict[str, bool], Callable[[], None]] | None = None
        # Unified GPU exclusion across parse intake + jobs + intake node.
        self.thread_semaphore = GPUThreadSemaphore()
        self._live_worker_threads: int = 0
        self._thread_lock = threading.Lock()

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
    def live_worker_threads(self) -> int:
        with self._thread_lock:
            return self._live_worker_threads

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
                final_status=state.get("final_status"),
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

    async def run_blocking(
        self,
        fn: Callable[..., Any],
        *args: Any,
        **kwargs: Any,
    ) -> Any:
        """Execute a blocking callable in a daemon thread while keeping GPU semaphore & resume claim
        held until the thread actually exits (prevents H6 timeout overlap on 4 GB VRAM).
        """
        loop = asyncio.get_running_loop()
        fut: asyncio.Future[Any] = loop.create_future()
        release_cb: Callable[[], None] | None = None
        if self._active_release is not None:
            release_state, cb = self._active_release
            release_state["handed_off"] = True
            release_cb = cb

        with self._thread_lock:
            self._live_worker_threads += 1

        def _runner() -> None:
            # Hold the unified GPU thread semaphore for the whole job so a
            # concurrent /parse intake can never overlap job GPU work. The
            # workflow intake node re-enters on this same thread.
            if not self.thread_semaphore.acquire(timeout=self._resolve_timeout_sec()):
                exc = TimeoutError("GPU semaphore not acquired within job timeout")
                if not fut.done():
                    try:
                        loop.call_soon_threadsafe(
                            lambda e=exc: fut.set_exception(e) if not fut.done() else None
                        )
                    except RuntimeError:
                        pass
                with self._thread_lock:
                    self._live_worker_threads = max(0, self._live_worker_threads - 1)
                if release_cb is not None:
                    try:
                        loop.call_soon_threadsafe(release_cb)
                    except RuntimeError:
                        pass
                return
            try:
                # HIGH4: the caller may have been cancelled/timed out while
                # this thread waited for the semaphore. Never start fn for
                # an already-done future; returning here still runs the
                # finally below (semaphore release, live-thread decrement,
                # release_cb) so handed-off resources are not leaked.
                if fut.done():
                    return
                res = fn(*args, **kwargs)
            except BaseException as exc:
                if not fut.done():
                    try:
                        loop.call_soon_threadsafe(
                            lambda e=exc: fut.set_exception(e) if not fut.done() else None
                        )
                    except RuntimeError:
                        pass
            else:
                if not fut.done():
                    try:
                        loop.call_soon_threadsafe(
                            lambda r=res: fut.set_result(r) if not fut.done() else None
                        )
                    except RuntimeError:
                        pass
            finally:
                self.thread_semaphore.release()
                with self._thread_lock:
                    self._live_worker_threads = max(0, self._live_worker_threads - 1)
                if release_cb is not None:
                    try:
                        loop.call_soon_threadsafe(release_cb)
                    except RuntimeError:
                        pass

        t = threading.Thread(target=_runner, name="gpu-blocking-worker", daemon=True)
        t.start()
        return await fut

    @staticmethod
    def _resolve_timeout_sec() -> float:
        val = safe_env_float("JOB_TIMEOUT_SECONDS", 600.0, min_val=0.01)
        return val

    async def _worker_loop(self) -> None:
        assert self._queue is not None
        while True:
            item = await self._queue.get()
            if item is None:
                self._queue.task_done()
                break

            rec = item.record
            release_state = {"handed_off": False, "released": False, "sem_acquired": False}
            sem_ref = self.semaphore
            tid_ref = rec.thread_id

            def _release_resources(
                _rs: dict[str, bool] = release_state,
                _tid: str = tid_ref,
                _sem: asyncio.Semaphore = sem_ref,
            ) -> None:
                if _rs["released"]:
                    return
                _rs["released"] = True
                self.release_resume(_tid)
                if _rs["sem_acquired"]:
                    _sem.release()

            try:
                rec.status = "running"
                rec.started_at = time.time()
                try:
                    self._persist_job(rec)
                except Exception as exc:
                    raise exc
                timeout_sec = self._resolve_timeout_sec()
                await sem_ref.acquire()
                release_state["sem_acquired"] = True
                self._active_release = (release_state, _release_resources)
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
                rec.error = f"JobTimeoutError: exceeded {timeout_sec:.2f}s wall-clock limit"
            except Exception as exc:
                logger.exception("GPU job %s (thread %s) failed: %s", rec.job_id, rec.thread_id, exc)
                rec.status = "failed"
                rec.error = f"{type(exc).__name__}: {exc}"
            finally:
                self._active_release = None
                rec.finished_at = time.time()
                try:
                    self._persist_job(rec)
                except Exception as exc:
                    logger.debug("Final job persist skipped for %s: %s", rec.job_id, exc)
                # Feature 010 (#15): Resolve caller future BEFORE cleanup / VRAM flush.
                if not item.future.done():
                    item.future.set_result(rec)
                try:
                    flush_cuda_cache(stage=f"job_done:{rec.job_id}")
                except Exception as exc:
                    logger.debug("Post-job CUDA flush failed for %s: %s", rec.job_id, exc)
                # Feature 010 (H6): Only release semaphore & resume claim here if no blocking
                # worker thread took ownership (zombie threads release inside their own finally).
                if not release_state["handed_off"]:
                    _release_resources()
                self._queue.task_done()


gpu_guard = GPUGuard()

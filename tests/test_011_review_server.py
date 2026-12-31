"""011 review repairs: HIGH4/HIGH5, bind-safety argv fallback, health auth.

Seeded regressions for the PR #2 review findings on server.py/gpu_guard.py:
- HIGH4: run_blocking must not start fn if the caller was cancelled/timed
  out while the worker thread waited for the GPU semaphore.
- HIGH5: _guarded_intake_async single timeout budget, zombie exception
  retrieval, no false zombie on normal exceptions.
- MEDIUM: check_bind_safety sees uvicorn CLI --host.
- MINOR: zombie count read under lock; /health full telemetry when
  authenticated via X-API-Key or Authorization: Bearer.
"""
import asyncio
import gc
import inspect
import sys
import threading
import time

import pytest

import server
from gpu_guard import GPUGuard


def _assert_intake_sem_free():
    for _ in range(100):
        if server._intake_sem.acquire(blocking=False):
            server._intake_sem.release()
            return
        time.sleep(0.02)
    raise AssertionError("intake semaphore still held after test")


# ---------------------------------------------------------------- HIGH4


@pytest.mark.parametrize("mode", ["cancel", "timeout"])
def test_run_blocking_skips_fn_when_caller_done_while_waiting(monkeypatch, mode):
    monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "5")
    guard = GPUGuard()
    called = threading.Event()
    release_cb_calls = []
    state = {"handed_off": False, "released": False, "sem_acquired": True}
    guard._active_release = (state, lambda: release_cb_calls.append(True))
    # Hold the semaphore so the worker thread blocks in acquire().
    assert guard.thread_semaphore.acquire(blocking=False)

    async def run():
        task = asyncio.ensure_future(guard.run_blocking(lambda: called.set()))
        await asyncio.sleep(0.2)
        assert guard.live_worker_threads == 1
        if mode == "cancel":
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        else:
            # wait_for timeout cancels the inner future the same way.
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(asyncio.shield(task), timeout=0.05)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task
        # Caller is done; only now let the worker acquire the semaphore.
        guard.thread_semaphore.release()
        for _ in range(100):
            if guard.live_worker_threads == 0 and release_cb_calls:
                break
            await asyncio.sleep(0.02)

    asyncio.run(run())
    assert not called.is_set(), "fn started for an already-cancelled/timed-out job"
    assert state["handed_off"] is True
    assert release_cb_calls == [True], "release_cb must still run via finally"
    assert guard.live_worker_threads == 0
    assert guard.thread_semaphore.acquire(blocking=False)
    guard.thread_semaphore.release()


# ---------------------------------------------------------------- HIGH5


def test_async_intake_single_timeout_budget(monkeypatch):
    """HIGH5(a): acquire wait counts against the timeout, no second budget."""
    baseline = server._zombie_count()

    class FakeChain:
        def invoke(self, parsed):
            time.sleep(0.6)
            return "done"

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setattr(server, "_intake_timeout", lambda: 1.0)
    assert server._intake_sem.acquire(blocking=False)

    async def run():
        loop = asyncio.get_running_loop()
        start = loop.time()
        task = asyncio.ensure_future(
            server._guarded_intake_async({"file_path": "x.dxf"})
        )
        await asyncio.sleep(0.7)  # most of the budget spent waiting
        server._intake_sem.release()
        # Remaining budget is ~0.3s but intake needs 0.6s: must time out
        # at ~1.0s total, not succeed at ~1.3s on a fresh timeout.
        with pytest.raises(TimeoutError):
            await task
        elapsed = loop.time() - start
        assert 0.9 <= elapsed < 1.2, f"elapsed {elapsed:.2f}s"
        assert server._zombie_count() == baseline + 1
        for _ in range(100):
            if server._zombie_count() == baseline:
                break
            await asyncio.sleep(0.02)
        assert server._zombie_count() == baseline

    try:
        asyncio.run(run())
    finally:
        _assert_intake_sem_free()


def test_async_intake_zombie_exception_is_retrieved(monkeypatch):
    """HIGH5(b): abandoned task's exception must not be 'never retrieved'."""
    baseline = server._zombie_count()

    class FakeChain:
        def invoke(self, parsed):
            time.sleep(0.5)
            raise RuntimeError("boom-zombie")

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setattr(server, "_intake_timeout", lambda: 0.2)

    async def run():
        contexts = []
        asyncio.get_running_loop().set_exception_handler(
            lambda _loop, ctx: contexts.append(ctx)
        )
        with pytest.raises(TimeoutError):
            await server._guarded_intake_async({"file_path": "x.dxf"})
        assert server._zombie_count() == baseline + 1
        for _ in range(150):
            if server._zombie_count() == baseline:
                break
            await asyncio.sleep(0.02)
        assert server._zombie_count() == baseline
        gc.collect()
        await asyncio.sleep(0.05)
        gc.collect()
        unretrieved = [
            c
            for c in contexts
            if "never retrieved" in str(c.get("message", ""))
            or "boom-zombie" in str(c.get("exception", ""))
        ]
        assert unretrieved == []

    try:
        asyncio.run(run())
    finally:
        _assert_intake_sem_free()


def test_async_intake_normal_exception_is_not_zombie(monkeypatch):
    """HIGH5(c): a plain intake error leaves no zombie behind."""
    baseline = server._zombie_count()

    class FakeChain:
        def invoke(self, parsed):
            raise ValueError("bad dxf")

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setattr(server, "_intake_timeout", lambda: 2.0)

    async def run():
        with pytest.raises(ValueError, match="bad dxf"):
            await server._guarded_intake_async({"file_path": "x.dxf"})
        # Immediately (no loop turn for a stray callback to paper over it)
        # and after settling: count must never have moved.
        assert server._zombie_count() == baseline
        await asyncio.sleep(0.05)
        assert server._zombie_count() == baseline

    try:
        asyncio.run(run())
    finally:
        _assert_intake_sem_free()


def test_async_intake_success_is_not_zombie(monkeypatch):
    baseline = server._zombie_count()

    class FakeChain:
        def invoke(self, parsed):
            return "done"

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setattr(server, "_intake_timeout", lambda: 2.0)

    async def run():
        assert await server._guarded_intake_async({"file_path": "x.dxf"}) == "done"
        assert server._zombie_count() == baseline

    try:
        asyncio.run(run())
    finally:
        _assert_intake_sem_free()


# --------------------------------------------------------------- MEDIUM


def _clear_bind_env(monkeypatch):
    for name in (
        "BOQ_API_KEY",
        "BOQ_ALLOW_INSECURE_BIND",
        "BOQ_BIND_HOST",
        "UVICORN_HOST",
    ):
        monkeypatch.delenv(name, raising=False)


@pytest.mark.parametrize(
    "argv",
    [
        ["uvicorn", "server:app", "--host", "0.0.0.0", "--port", "8000"],
        ["uvicorn", "server:app", "--host=0.0.0.0"],
        ["uvicorn", "server:app", "--host", "::"],
        ["uvicorn", "server:app", "--host=192.168.1.10"],
    ],
)
def test_bind_safety_sees_uvicorn_cli_host(monkeypatch, argv):
    _clear_bind_env(monkeypatch)
    monkeypatch.setattr(sys, "argv", argv)
    with pytest.raises(RuntimeError, match="non-loopback"):
        server.check_bind_safety()


@pytest.mark.parametrize(
    "argv",
    [
        ["uvicorn", "server:app", "--host", "127.0.0.1"],
        ["uvicorn", "server:app", "--host=localhost"],
        ["uvicorn", "server:app", "--host", "::1"],
        ["uvicorn", "server:app"],  # uvicorn default is loopback
        # Last --host wins, as in argparse.
        ["uvicorn", "server:app", "--host", "0.0.0.0", "--host", "127.0.0.1"],
    ],
)
def test_bind_safety_cli_loopback_ok(monkeypatch, argv):
    _clear_bind_env(monkeypatch)
    monkeypatch.setattr(sys, "argv", argv)
    server.check_bind_safety()


def test_bind_safety_cli_host_not_masked_by_env(monkeypatch):
    """CLI --host is what actually binds; a loopback env must not hide it."""
    _clear_bind_env(monkeypatch)
    monkeypatch.setenv("BOQ_BIND_HOST", "127.0.0.1")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "server:app", "--host", "0.0.0.0"])
    with pytest.raises(RuntimeError, match="non-loopback"):
        server.check_bind_safety()
    # ...but an API key or the explicit override still allows it.
    monkeypatch.setenv("BOQ_API_KEY", "k")
    server.check_bind_safety()
    monkeypatch.delenv("BOQ_API_KEY")
    monkeypatch.setenv("BOQ_ALLOW_INSECURE_BIND", "1")
    server.check_bind_safety()


def test_bind_safety_explicit_host_overrides_argv(monkeypatch):
    _clear_bind_env(monkeypatch)
    monkeypatch.setattr(sys, "argv", ["uvicorn", "server:app", "--host", "0.0.0.0"])
    server.check_bind_safety("127.0.0.1")
    monkeypatch.setattr(sys, "argv", ["uvicorn", "server:app", "--host", "127.0.0.1"])
    with pytest.raises(RuntimeError, match="non-loopback"):
        server.check_bind_safety("0.0.0.0")


# ---------------------------------------------------------------- MINOR


class _Req:
    def __init__(self, headers):
        self.headers = headers


@pytest.mark.parametrize(
    "headers",
    [{"X-API-Key": "secret"}, {"Authorization": "Bearer secret"}],
)
def test_health_full_telemetry_when_authenticated(monkeypatch, headers):
    monkeypatch.setenv("BOQ_API_KEY", "secret")
    monkeypatch.setattr(
        server, "get_vram_snapshot", lambda stage="health": {"used_mb": 123}
    )
    monkeypatch.setattr(server, "get_alias_revision", lambda: 7)
    with server._intake_state_lock:
        old = server._intake_state["zombies"]
        server._intake_state["zombies"] = 3
    try:
        out = asyncio.run(server.health(_Req(headers)))
    finally:
        with server._intake_state_lock:
            server._intake_state["zombies"] = old
    assert out["status"] == "ok"
    assert out["intake_zombie_threads"] == 3
    assert out["alias_revision"] == 7
    assert out["vram"] == {"used_mb": 123}
    for key in (
        "ollama_model",
        "queue_depth",
        "live_worker_threads",
        "langsmith_tracing_active",
    ):
        assert key in out


@pytest.mark.parametrize(
    "headers",
    [{"X-API-Key": "wrong"}, {"Authorization": "Bearer wrong"}, {}],
)
def test_health_minimal_when_unauthenticated(monkeypatch, headers):
    monkeypatch.setenv("BOQ_API_KEY", "secret")
    out = asyncio.run(server.health(_Req(headers)))
    assert out == {"status": "ok"}


def test_zombie_count_read_under_lock_at_call_sites():
    for fn in (server.health, server.generate_boq):
        src = inspect.getsource(fn)
        assert "_zombie_count()" in src, fn.__name__
        assert '_intake_state["zombies"]' not in src, fn.__name__

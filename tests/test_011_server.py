"""011 item 7: parse/invoke semaphore, bind check, health, badge, drawer."""
import asyncio
import threading
from pathlib import Path

import pytest

import server


def test_bind_check_fail_closed(monkeypatch):
    monkeypatch.delenv("BOQ_API_KEY", raising=False)
    monkeypatch.delenv("BOQ_ALLOW_INSECURE_BIND", raising=False)
    server.check_bind_safety("127.0.0.1")
    with pytest.raises(RuntimeError):
        server.check_bind_safety("0.0.0.0")
    monkeypatch.setenv("BOQ_ALLOW_INSECURE_BIND", "1")
    server.check_bind_safety("0.0.0.0")
    monkeypatch.delenv("BOQ_ALLOW_INSECURE_BIND")
    monkeypatch.setenv("BOQ_API_KEY", "k")
    server.check_bind_safety("0.0.0.0")


def test_sync_intake_holds_semaphore(monkeypatch):
    started = threading.Event()
    release = threading.Event()

    class FakeChain:
        def invoke(self, parsed):
            started.set()
            release.wait(5)
            return "done"

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setenv("PARSE_INVOKE_TIMEOUT_SEC", "1")
    t = threading.Thread(
        target=lambda: server._guarded_intake_sync({"file_path": "x.dxf"}), daemon=True
    )
    t.start()
    assert started.wait(5)
    with pytest.raises(TimeoutError):
        server._guarded_intake_sync({"file_path": "y.dxf"})
    release.set()
    t.join(5)


def test_async_cancel_keeps_semaphore_until_thread_exits(monkeypatch):
    release = threading.Event()
    started = threading.Event()

    class FakeChain:
        def invoke(self, parsed):
            started.set()
            release.wait(5)
            return "done"

    monkeypatch.setattr(server, "intake_chain", FakeChain())
    monkeypatch.setenv("PARSE_INVOKE_TIMEOUT_SEC", "1")

    async def run():
        task = asyncio.ensure_future(server._guarded_intake_async({"file_path": "x.dxf"}))
        await asyncio.to_thread(started.wait, 5)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        # Semaphore still held by zombie thread
        assert not server._intake_sem.acquire(blocking=False)
        assert server._intake_state["zombies"] >= 1
        release.set()
        for _ in range(50):
            if server._intake_sem.acquire(blocking=False):
                server._intake_sem.release()
                break
            await asyncio.sleep(0.1)
        else:
            raise AssertionError("semaphore never released after thread exit")

    asyncio.run(run())


def test_health_minimal_when_key_set(monkeypatch):
    monkeypatch.setenv("BOQ_API_KEY", "secret")

    class Req:
        headers = {}

    out = asyncio.run(server.health(Req()))
    assert out == {"status": "ok"}


def test_badge_and_drawer_sources():
    app = Path("static/app.js").read_text()
    assert 'job.final_status || "approved"' in app
    drawer = Path("static/hitl_drawer.js").read_text()
    assert "Intake Warnings" in drawer
    assert "intake_warnings" in drawer

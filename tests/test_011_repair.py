"""011 verifier-repair seeded probes: default-deny telemetry gate, async
semaphore cancellation leak, unified parse/job GPU exclusion, vector-PDF
OCR-skip benignity, and lows (fingerprint paths, scale tolerance, soft
token override telemetry)."""

from __future__ import annotations

import asyncio
import threading

import pytest

import master_graph
import server
import state_store
from gpu_guard import gpu_guard
from intake_chain import _parse_dxf_cpu, _standard_unit_for_ratio
from validator import intake_drop_warnings

UNGATED_BEFORE = [
    "POLYLINE_PARSE_FAILED: layer='A-WALL' skipped",
    "SPLINE_FLATTEN_FAILED: layer='A-WALL' skipped",
    "BLOCK_EXPAND_FAILED: 'FOO' skipped",
    "BLOCK_CYCLE_DETECTED: circular reference to 'FOO' skipped",
    "OCR_CRASHED: worker died",
    "OCR_TARGET_MISSING: no rendered image for page(s) [2]",
    "HYBRID_OCR_FAILED_DOWNGRADED: scale downgraded",
    "XREF_DETECTED: block='X' path='x.dxf' (external ref skipped)",
    "SCALE_CONFLICT: DIMENSION ratios diverge by 40.0%",
    "OPENING_DIM_OUT_OF_BOUNDS: block='D1' WIDTH='9m' resolved to 9.0m",
]


@pytest.mark.parametrize("warning", UNGATED_BEFORE)
def test_previously_ungated_warnings_gate(warning: str) -> None:
    assert intake_drop_warnings([warning]) == [warning]


def test_unknown_warning_code_gates_default_deny() -> None:
    assert intake_drop_warnings(["SOME_FUTURE_CODE: whatever"]) == [
        "SOME_FUTURE_CODE: whatever"
    ]
    assert intake_drop_warnings(["free text with no code"]) == [
        "free text with no code"
    ]


@pytest.mark.parametrize(
    "warning",
    [
        "DOUBLE_LINE_WALLS_MERGED: 2",
        "HYBRID_PDF_OCR_TRIGGERED: page 1",
        "FIRM_ALIAS_APPLIED: A-WALL",
        "SCALE_CONFIRMED_BY_HUMAN: reviewer='x'",
        "SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN: layer='A-WALL-GRID'",
        "IS 1200: ignored 1 opening(s) < 0.5 m2 for deduction.",
    ],
)
def test_benign_allowlist_does_not_gate(warning: str) -> None:
    assert intake_drop_warnings([warning]) == []


def test_vector_pdf_ocr_skipped_benign_only_without_images() -> None:
    zero = (
        "VECTOR_PDF_OCR_SKIPPED: skipped CPU PaddleOCR on vector PDF "
        "(500 embedded text chars, 0 image(s), union_coverage=0.00 < 0.25)."
    )
    with_images = (
        "VECTOR_PDF_OCR_SKIPPED: skipped CPU PaddleOCR on vector PDF "
        "(500 embedded text chars, 2 image(s), union_coverage=0.10 < 0.25)."
    )
    assert intake_drop_warnings([zero]) == []
    assert intake_drop_warnings([with_images]) == [with_images]


def test_async_cancelled_waiter_does_not_leak_semaphore(monkeypatch) -> None:
    monkeypatch.setenv("PARSE_INVOKE_TIMEOUT_SEC", "5")
    assert gpu_guard.thread_semaphore.acquire(timeout=1)

    async def run() -> None:
        waiter = asyncio.ensure_future(
            server._guarded_intake_async({"file_path": "x.dxf"})
        )
        await asyncio.sleep(0.2)  # waiter is polling for the semaphore
        waiter.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiter
        gpu_guard.thread_semaphore.release()
        # Cancelled waiter must not later seize the semaphore unreleased.
        await asyncio.sleep(0.2)
        assert gpu_guard.thread_semaphore.acquire(blocking=False)
        gpu_guard.thread_semaphore.release()

    try:
        asyncio.run(run())
    finally:
        gpu_guard.thread_semaphore.release()


def test_parse_and_job_gpu_exclusion_unified(monkeypatch) -> None:
    """Job thread (run_blocking) and parse intake share one semaphore."""
    assert server._intake_sem is gpu_guard.thread_semaphore
    job_started = threading.Event()
    job_release = threading.Event()

    def fake_job() -> str:
        job_started.set()
        job_release.wait(5)
        return "job-done"

    monkeypatch.setenv("PARSE_INVOKE_TIMEOUT_SEC", "1")

    async def run() -> None:
        task = asyncio.ensure_future(gpu_guard.run_blocking(fake_job))
        await asyncio.to_thread(job_started.wait, 5)
        # Parse intake cannot overlap the running job.
        with pytest.raises(TimeoutError):
            await server._guarded_intake_async({"file_path": "x.dxf"})
        job_release.set()
        assert await task == "job-done"

    asyncio.run(run())
    assert gpu_guard.thread_semaphore.acquire(blocking=False)
    gpu_guard.thread_semaphore.release()


def test_workflow_intake_node_excluded_by_parse_holder(monkeypatch) -> None:
    monkeypatch.setenv("GPU_EXCLUSION_TIMEOUT_SEC", "0.3")
    # Hold from another thread (same-thread hold is reentrant by design).
    held = threading.Event()
    release = threading.Event()

    def holder() -> None:
        assert gpu_guard.thread_semaphore.acquire(timeout=1)
        held.set()
        release.wait(5)
        gpu_guard.thread_semaphore.release()

    t = threading.Thread(target=holder, daemon=True)
    t.start()
    assert held.wait(5)
    try:
        with pytest.raises(TimeoutError):
            master_graph._run_intake_node(
                {"file_path": "samples/case_01_studio.dxf", "run_vision": False}
            )
    finally:
        release.set()
        t.join(5)


def test_fingerprint_includes_model_and_converter_paths() -> None:
    fp = state_store.engine_env_fingerprint(
        {"YOLO_MODEL_PATH": "custom.pt", "DWG_CONVERTER_PATH": "/opt/oda"}
    )
    assert fp["YOLO_MODEL_PATH"] == "custom.pt"
    assert fp["DWG_CONVERTER_PATH"] == "/opt/oda"


def test_standard_unit_tolerance_tightened() -> None:
    assert _standard_unit_for_ratio(0.001005) == ("mm", 0.001)
    assert _standard_unit_for_ratio(0.00103) is None  # 3% off: provisional
    assert _standard_unit_for_ratio(0.00105) is None  # 5% off: provisional


def test_soft_token_override_warns(tmp_path) -> None:
    import ezdxf

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # metres
    doc.layers.add("A-WALL-GRID")
    msp = doc.modelspace()
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "A-WALL-GRID"})
    path = tmp_path / "soft.dxf"
    doc.saveas(str(path))
    out = _parse_dxf_cpu(path)
    assert any(
        w.startswith("SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN") for w in out["warnings"]
    ), out["warnings"]
    # Benign telemetry: extracted geometry does not gate on this warning.
    assert intake_drop_warnings(
        [w for w in out["warnings"] if "SOFT_NON_BILLABLE" in w]
    ) == []

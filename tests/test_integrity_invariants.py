"""Feature 007 adversarial & negative tests for costing truth, security, resilience, and honest evals."""

from __future__ import annotations

import asyncio
import math
import sqlite3
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from pydantic import ValidationError

import boq_agent
import evals
import master_graph
import server
import state_store
import validator
from export_xlsx import build_boq_workbook
from gpu_guard import GPUGuard
from rates_db import get_rate_by_code, init_rates_db
from schemas import (
    BOQEstimate,
    BOQLineItem,
    BOQLineSelection,
    ExtractedElement,
    HumanDecision,
    RawCADInventory,
)


def _wall_inv(qty: float = 100.0, *, net_area_m2: float | None = None, assembly_hint: str | None = None) -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/synthetic.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        scale_verified=True,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=qty,
                unit="m2",
                gross_area_m2=qty if net_area_m2 is not None else None,
                net_area_m2=net_area_m2,
                assembly_hint=assembly_hint,
            )
        ],
    )


def _build_valid_wall_boq(inv: RawCADInventory, *, rate_book_id: str = "IN-BASE-2026", enable_wastage: bool = False) -> BOQEstimate:
    init_rates_db()
    sels = [
        BOQLineSelection(element_id=el.element_id, rate_code="WALL-BRK-200", quantity=el.quantity, unit=el.unit)
        for el in inv.elements
    ]
    boq, unres, _ = boq_agent.compute_boq_from_selections(
        sels,
        inv,
        project_name="Invariant Test",
        rate_book_id=rate_book_id,
        enable_wastage=enable_wastage,
    )
    assert unres == []
    return boq


# ---------------------------------------------------------------------------
# 1. Pydantic v2 finite / bounds / uniqueness / override_boq invariants
# ---------------------------------------------------------------------------


def test_schemas_reject_nan_inf_negative_net_gt_gross_dups_and_none_override() -> None:
    with pytest.raises(ValidationError):
        ExtractedElement(element_id="W-1", category="wall", subtype="brick", quantity=math.nan, unit="m2")
    with pytest.raises(ValidationError):
        ExtractedElement(element_id="W-1", category="wall", subtype="brick", quantity=math.inf, unit="m2")
    with pytest.raises(ValidationError):
        ExtractedElement(element_id="W-1", category="wall", subtype="brick", quantity=-5.0, unit="m2")
    with pytest.raises(ValidationError):
        ExtractedElement(
            element_id="W-1",
            category="wall",
            subtype="brick",
            quantity=10.0,
            unit="m2",
            gross_area_m2=10.0,
            net_area_m2=12.0,
        )

    el = ExtractedElement(element_id="W-1", category="wall", subtype="brick", quantity=10.0, unit="m2")
    with pytest.raises(ValidationError):
        RawCADInventory(file_path="a.dxf", drawing_type="dxf", elements=[el, el.model_copy()])

    with pytest.raises(ValidationError):
        BOQLineItem(
            item_no=1,
            element_id="W-1",
            rate_code="WALL-BRK-200",
            description="wall",
            category="wall",
            unit="m2",
            quantity=10.0,
            unit_rate=math.inf,
            total_price=0.0,
        )

    it1 = BOQLineItem(
        item_no=1,
        element_id="W-1",
        rate_code="WALL-BRK-200",
        description="wall",
        category="wall",
        unit="m2",
        quantity=1.0,
        unit_rate=100.0,
        total_price=100.0,
    )
    with pytest.raises(ValidationError):
        BOQEstimate(
            items=[it1, it1.model_copy(update={"element_id": "W-2"})],
            subtotal=200.0,
            contingency_amount=10.0,
            tax_amount=37.8,
            grand_total=247.8,
        )

    with pytest.raises(ValidationError):
        HumanDecision(action="override_items", reviewer="qa", override_boq=None)

    # Bypass Pydantic to confirm _run_human_approval_node raises ValidationError and _route_after_human cannot loop.
    bad_decision = HumanDecision.model_construct(action="override_items", reviewer="qa", notes="", override_boq=None, layer_aliases=[])
    assert master_graph._route_after_human({"human_decision": {"action": "override_items", "override_boq": None}}) == master_graph.END
    with pytest.raises(ValidationError):
        master_graph._run_human_approval_node({"human_decision": bad_decision.model_dump(), "client_id": "default", "thread_id": "t"})


# ---------------------------------------------------------------------------
# 2. Deterministic Validator Truth (qty, fabricated ID, dedup, category, wastage, GST, currency, assemblies)
# ---------------------------------------------------------------------------


def test_validator_rejects_qty_tamper_fabricated_id_duplicate_and_category_mismatch() -> None:
    inv = _wall_inv(100.0)
    base = _build_valid_wall_boq(inv)

    # 0.01 m2 billed for 100 m2 wall (even if line arithmetic 0.01 * rate == total_price passes!)
    w_rate = base.items[0].unit_rate
    tampered_qty_item = base.items[0].model_copy(update={"quantity": 0.01, "total_price": round(0.01 * w_rate, 2)})
    sub = tampered_qty_item.total_price
    cont = round(sub * 0.05, 2)
    tax = round((sub + cont) * 0.18, 2)
    qty_boq = base.model_copy(
        update={
            "items": [tampered_qty_item],
            "subtotal": sub,
            "contingency_amount": cont,
            "tax_amount": tax,
            "grand_total": round(sub + cont + tax, 2),
        }
    )
    rep_qty = validator.validate_boq(inv, qty_boq, run_llm_audit=False)
    assert rep_qty.math_passed is False
    assert "INVENTORY_QTY_MISMATCH" in {i.code for i in rep_qty.issues}

    # Fabricated element_id absent from RawCADInventory
    fab_item = base.items[0].model_copy(update={"item_no": 2, "element_id": "W-GHOST"})
    fab_boq = base.model_copy(update={"items": [base.items[0], fab_item]})
    rep_fab = validator.validate_boq(inv, fab_boq, run_llm_audit=False)
    assert "ELEMENT_FABRICATED" in {i.code for i in rep_fab.issues}

    # Duplicate direct billing
    dup_item = base.items[0].model_copy(update={"item_no": 2})
    dup_boq = base.model_copy(update={"items": [base.items[0], dup_item]})
    rep_dup = validator.validate_boq(inv, dup_boq, run_llm_audit=False)
    assert "DUPLICATE_ELEMENT_BILLING" in {i.code for i in rep_dup.issues}

    # Wrong category (door rate on wall element)
    door_row = get_rate_by_code("DOOR-FLS-900")
    assert door_row is not None
    wrong_cat_item = base.items[0].model_copy(
        update={"rate_code": "DOOR-FLS-900", "unit": "nos", "unit_rate": float(door_row["unit_rate"])}
    )
    rep_cat = validator.validate_boq(inv, base.model_copy(update={"items": [wrong_cat_item]}), run_llm_audit=False)
    assert "CATEGORY_MISMATCH" in {i.code for i in rep_cat.issues}


def test_validator_rejects_wastage_gst_mode_gst_pct_and_currency_mismatch() -> None:
    inv = _wall_inv(10.0)
    boq_wast = _build_valid_wall_boq(inv, rate_book_id="IN-BASE-2026", enable_wastage=True)
    rep_w_mismatch = validator.validate_boq(inv, boq_wast, run_llm_audit=False, enable_wastage=False)
    assert "WASTAGE_MISMATCH" in {i.code for i in rep_w_mismatch.issues}

    # Corrupt line gst_pct on flat book
    boq_base = _build_valid_wall_boq(inv, rate_book_id="IN-BASE-2026")
    bad_gst_item = boq_base.items[0].model_copy(update={"gst_pct": 12.0})
    rep_gst = validator.validate_boq(inv, boq_base.model_copy(update={"items": [bad_gst_item]}), run_llm_audit=False)
    assert "GST_PCT_MISMATCH" in {i.code for i in rep_gst.issues}

    # Wrong gst_mode relative to IN-BASE-2026 (flat)
    rep_mode = validator.validate_boq(inv, boq_base.model_copy(update={"gst_mode": "category_slab"}), run_llm_audit=False)
    assert "GST_MODE_MISMATCH" in {i.code for i in rep_mode.issues}

    # Currency relabeling blocked across validator, boq_agent, and master_graph
    rep_cur = validator.validate_boq(inv, boq_base.model_copy(update={"currency": "USD"}), run_llm_audit=False)
    assert "CURRENCY_MISMATCH" in {i.code for i in rep_cur.issues}
    assert validator.has_non_retryable_error(rep_cur) is True
    with pytest.raises(ValueError, match="Currency mismatch"):
        boq_agent.compute_boq_from_selections([], inv, project_name="Bad FX", currency="USD")
    with pytest.raises(ValueError, match="Currency mismatch"):
        master_graph.run_boq_workflow(file_path="samples/case_01_studio.dxf", currency="AED")


def test_atomic_assembly_rollback_and_completeness_validation() -> None:
    init_rates_db()
    inv = _wall_inv(20.0, net_area_m2=16.67, assembly_hint="ASM-WALL-BRK-115")

    # Simulate member #2 missing in rates.db -> MUST rollback member #1 (zero partial items!).
    real_get_rate = boq_agent.get_rate_by_code

    def _missing_plaster(code: str, *args, **kwargs):
        if code == "PLS-INT-12MM":
            return None
        return real_get_rate(code, *args, **kwargs)

    with patch.object(boq_agent, "get_rate_by_code", side_effect=_missing_plaster):
        boq_rb, unres, hints = boq_agent.compute_boq_from_selections(
            [], inv, project_name="Rollback", expand_assemblies=True
        )
    assert boq_rb.items == []
    assert boq_rb.assemblies_expanded is False
    assert unres == ["W-001"]
    assert "W-001" in hints

    # Cross-category assembly hint (wall assembly hinted on a door element) must be rejected.
    door_inv = RawCADInventory(
        file_path="samples/synthetic.dxf",
        drawing_type="dxf",
        units_detected="m",
        elements=[
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                quantity=2.0,
                unit="nos",
                assembly_hint="ASM-WALL-BRK-115",
            )
        ],
    )
    door_boq, _, _ = boq_agent.compute_boq_from_selections(
        [BOQLineSelection(element_id="D-001", rate_code="ASM-WALL-BRK-115", quantity=2.0, unit="nos")],
        door_inv,
        project_name="CrossCat",
        expand_assemblies=True,
    )
    assert all(it.assembly_code is None for it in door_boq.items)

    # Incomplete assembly + wrong multiplier caught by validator.py
    full_asm, _, _ = boq_agent.compute_boq_from_selections(
        [], inv, project_name="Full Asm", expand_assemblies=True
    )
    assert len(full_asm.items) == 3
    truncated = full_asm.model_copy(update={"items": full_asm.items[:2]})
    rep_inc = validator.validate_boq(inv, truncated, run_llm_audit=False)
    assert "ASSEMBLY_INCOMPLETE" in {i.code for i in rep_inc.issues}

    bad_mult_items = list(full_asm.items)
    bad_mult_items[1] = bad_mult_items[1].model_copy(update={"quantity": 1.0})
    rep_mult = validator.validate_boq(inv, full_asm.model_copy(update={"items": bad_mult_items}), run_llm_audit=False)
    assert "ASSEMBLY_MULTIPLIER_MISMATCH" in {i.code for i in rep_mult.issues}

    # Direct + assembly double billing caught
    direct_item = _build_valid_wall_boq(_wall_inv(20.0)).items[0].model_copy(item_no=99) if False else (
        _build_valid_wall_boq(_wall_inv(20.0)).items[0].model_copy(update={"item_no": 99})
    )
    rep_dbl = validator.validate_boq(inv, full_asm.model_copy(update={"items": [direct_item, *full_asm.items]}), run_llm_audit=False)
    assert "DUPLICATE_ELEMENT_BILLING" in {i.code for i in rep_dbl.issues}


def test_semantic_audit_fails_closed_on_runtime_error() -> None:
    inv = _wall_inv(10.0)
    boq = _build_valid_wall_boq(inv)
    broken_llm = MagicMock()
    broken_llm.with_structured_output.side_effect = RuntimeError("Ollama connection reset")
    with patch.object(validator, "build_chat_ollama", return_value=broken_llm):
        rep = validator.validate_boq(inv, boq, run_llm_audit=True)
    assert rep.math_passed is True
    assert rep.llm_audit_passed is False
    assert rep.passed is False
    assert any(i.code == "AUDIT_LLM_ERROR" and i.severity == "error" for i in rep.issues)


# ---------------------------------------------------------------------------
# 3. Expanded Cache Key Isolation
# ---------------------------------------------------------------------------


def test_cache_key_isolates_every_output_affecting_field() -> None:
    base = dict(
        file_sha256="abc123",
        rate_book_id="IN-BASE-2026",
        rate_book_version="1.0.0",
        expand_assemblies=False,
        enable_wastage=False,
        alias_revision=0,
        client_id="default",
        currency="INR",
        project_name="Proj A",
        run_vision=True,
        skip_llm_audit=False,
        model_name="qwen2.5:3b",
        code_version=state_store.ENGINE_CODE_VERSION,
    )
    k0 = state_store.compute_cache_key(**base)
    mutations = [
        {"currency": "USD"},
        {"project_name": "Proj B"},
        {"run_vision": False},
        {"skip_llm_audit": True},
        {"model_name": "qwen2.5:7b"},
        {"code_version": "007.2"},
        {"overlay_version": "3"},
        {"rate_book_version": "2.0.0"},
    ]
    for m in mutations:
        assert state_store.compute_cache_key(**{**base, **m}) != k0, f"Collision for {m}"


# ---------------------------------------------------------------------------
# 4. Excel Formula-Injection Sanitization (preserving live formulas)
# ---------------------------------------------------------------------------


def test_export_xlsx_sanitizes_formula_injection_and_preserves_formulas(tmp_path: Path) -> None:
    inv = _wall_inv(10.0)
    boq = _build_valid_wall_boq(inv).model_copy(
        update={
            "project_name": '=HYPERLINK("http://evil.example","Click")',
            "assumptions": ["+CMD|' /C calc'!A0", " =SUM(A1:A2)"],
        }
    )
    boq.items[0] = boq.items[0].model_copy(
        update={
            "description": "@SUM(1,2)",
            "source_note": "-2+3+cmd",
        }
    )
    out = tmp_path / "safe.xlsx"
    build_boq_workbook(
        boq=boq,
        inventory=inv.model_copy(update={"warnings": ["=1+1"]}),
        validation_report={"passed": True, "audit_summary": "+evil", "issues": []},
        human_decision={"action": "approve", "reviewer": "@admin", "notes": "-drop"},
        agent_todos=[{"status": "done", "content": "=WEBSERVICE()"}],
        execution_log=["+log"],
        out_path=out,
    )
    wb = load_workbook(out, data_only=False)
    ws_exec = wb["Executive Summary"]
    ws_det = wb["Detailed BOQ"]
    ws_assump = wb["Assumptions & Deductions"]
    ws_audit = wb["Audit Trail"]

    assert ws_exec["B2"].value == '\'=HYPERLINK("http://evil.example","Click")'
    assert ws_det["D2"].value == "'@SUM(1,2)"
    assert ws_det["N2"].value == "'-2+3+cmd"
    # Intentional live formulas remain untouched!
    assert ws_det["I2"].value == "=ROUND(G2*(1+H2),4)"
    assert ws_det["K2"].value == "=ROUND(I2*J2,2)"
    assert ws_det["K3"].value == "=SUM(K2:K2)"
    assert ws_exec["B15"].value == "='Detailed BOQ'!K6"
    # Numeric cells remain real numbers
    assert isinstance(ws_det["G2"].value, (int, float))
    assert ws_assump["F2"].value == "'+CMD|' /C calc'!A0"
    assert ws_assump["F3"].value == "' =SUM(A1:A2)"
    assert ws_assump["F7"].value == "'=1+1"
    assert ws_audit["D3"].value == "'+evil"


# ---------------------------------------------------------------------------
# 5. GPUGuard Fault Isolation, Timeout & Shutdown Drain
# ---------------------------------------------------------------------------


def test_gpu_guard_setup_error_timeout_and_stop_drain(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))

    async def _run() -> None:
        guard = GPUGuard()
        persist_calls = {"n": 0}

        def _flaky_persist(rec):
            persist_calls["n"] += 1
            if rec.job_id == "boom-job" and rec.status == "running":
                raise RuntimeError("simulated persist failure")

        monkeypatch.setattr(guard, "_persist_job", _flaky_persist)
        monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "0.15")

        async def _ok_job():
            return {"next": [], "state": {}}

        async def _slow_job():
            await asyncio.sleep(1.0)
            return {"next": [], "state": {}}

        _, f_boom = await guard.submit("th-1", _ok_job, job_id="boom-job")
        _, f_timeout = await guard.submit("th-2", _slow_job, job_id="slow-job")
        _, f_ok = await guard.submit("th-3", _ok_job, job_id="ok-job")

        r_boom, r_timeout, r_ok = await asyncio.wait_for(
            asyncio.gather(f_boom, f_timeout, f_ok), timeout=10.0
        )
        assert r_boom.status == "failed" and "simulated persist failure" in (r_boom.error or "")
        assert r_timeout.status == "failed" and "JobTimeoutError" in (r_timeout.error or "")
        assert r_ok.status == "completed"

        # Stop drains any queued pending job futures cleanly without hanging.
        monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "5")
        gate = asyncio.Event()

        async def _blocking():
            await gate.wait()
            return {"next": [], "state": {}}

        _, f_a = await guard.submit("th-a", _blocking, job_id="job-a")
        _, f_b = await guard.submit("th-b", _ok_job, job_id="job-b")
        await asyncio.sleep(0.05)
        gate.set()
        if guard._worker_task is not None:
            guard._worker_task.cancel()
            try:
                await guard._worker_task
            except asyncio.CancelledError:
                pass
        await asyncio.wait_for(guard.stop(), timeout=10.0)
        assert f_a.done()
        assert f_b.done()

    asyncio.run(asyncio.wait_for(_run(), timeout=15.0))


# ---------------------------------------------------------------------------
# 6. Upload 50 MB Cap (HTTP 413), Non-INR Reject (HTTP 400) & Optional BOQ_API_KEY
# ---------------------------------------------------------------------------


def test_server_upload_cap_currency_reject_and_optional_api_key(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(tmp_path / "outputs"))
    monkeypatch.setenv("UPLOADS_DIR", str(tmp_path / "uploads"))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "memory")
    monkeypatch.setenv("MAX_UPLOAD_BYTES", "1024")
    init_rates_db()
    state_store.init_state_store(tmp_path / "boq_state.db")

    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("memory")
        with TestClient(server.app) as client:
            # Oversized upload returns 413 and deletes partial temp file
            big_resp = client.post(
                "/generate-boq/upload",
                data={"project_name": "Too Big"},
                files={"file": ("big.dxf", b"0" * 2048, "application/octet-stream")},
            )
            assert big_resp.status_code == 413
            assert list((tmp_path / "uploads").glob("*.dxf")) == []

            # Currency mismatch rejected cleanly with HTTP 400
            bad_cur = client.post(
                "/generate-boq",
                json={
                    "file_path": "samples/case_01_studio.dxf",
                    "currency": "USD",
                    "rate_book_id": "IN-BASE-2026",
                },
            )
            assert bad_cur.status_code == 400
            assert "Currency mismatch" in bad_cur.json()["detail"]

            # Optional BOQ_API_KEY guard
            monkeypatch.setenv("BOQ_API_KEY", "super-secret-key")
            assert client.get("/health").status_code == 200
            assert client.get("/ui/").status_code == 200
            assert client.get("/jobs").status_code == 401
            assert client.get("/jobs", headers={"X-API-Key": "wrong"}).status_code == 401
            assert client.get("/jobs", headers={"X-API-Key": "super-secret-key"}).status_code == 200
            assert client.get("/jobs", headers={"Authorization": "Bearer super-secret-key"}).status_code == 200
    finally:
        master_graph._MASTER_GRAPH = old_graph


# ---------------------------------------------------------------------------
# 7. Honest Evals, Unique thread_id & Windows WDDM compute_peak_mb=0 Fallback
# ---------------------------------------------------------------------------


def test_evals_wddm_zero_fallback_honest_separation_and_unique_threads(monkeypatch: pytest.MonkeyPatch) -> None:
    # Simulate pynvml returning a WDDM process row with usedGpuMemory == 0
    fake_proc = types.SimpleNamespace(usedGpuMemory=0)
    fake_mem = types.SimpleNamespace(used=2243 * 1024 * 1024)
    fake_pynvml = types.SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlShutdown=lambda: None,
        nvmlDeviceGetHandleByIndex=lambda _i: "h0",
        nvmlDeviceGetMemoryInfo=lambda _h: fake_mem,
        nvmlDeviceGetComputeRunningProcesses=lambda _h: [fake_proc],
    )
    monkeypatch.setitem(sys.modules, "pynvml", fake_pynvml)
    with patch("evals.subprocess.run", side_effect=RuntimeError("no nvidia-smi")):
        dev_mb, cmp_mb = evals._sample_vram_pair_mb()
    assert dev_mb == 2243
    assert cmp_mb is None

    # HITL-pause cases MUST NOT emit synthetic 1.0 F1/rate/MAPE scores.
    hitl_scores = evals.evaluate_case_scores(
        {"status": "interrupted", "retry_count": 0, "validation_report": {"issues": [{"code": "CATALOG_MISS_REVIEW"}]}},
        {"expects_hitl_interrupt": True, "expected_hitl_codes": ["CATALOG_MISS_REVIEW"]},
    )
    assert "line_item_f1" not in hitl_scores
    assert "rate_mapping_accuracy" not in hitl_scores
    assert hitl_scores["hitl_escalation_accuracy"] == 1.0

    # Summary isolates HITL + alias-assisted cases and falls back from WDDM compute=0 to device_peak_mb.
    ref = {
        "case_01.dxf": {"expects_hitl_interrupt": False},
        "adv_06.dxf": {"expects_hitl_interrupt": False, "suggested_aliases": [{"layer_pattern": "X"}]},
        "adv_11.dxf": {"expects_hitl_interrupt": True, "expected_hitl_codes": ["CATALOG_MISS_REVIEW"]},
    }
    summary = evals.build_summary_report(
        case_reports=[
            evals.EvalCaseReport(
                case_name="case_01.dxf",
                suite="baseline",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                agent_fallback_used=True,
                latency_sec=0.1,
                vram_steady_mb=2100,
                vram_peak_mb=2243,
                device_peak_mb=2243,
                compute_peak_mb=0,
                scores={"line_item_f1": 0.5, "rate_mapping_accuracy": 0.5},
            ),
            evals.EvalCaseReport(
                case_name="adv_06.dxf",
                suite="adversarial",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                is_alias_assisted=True,
                latency_sec=0.1,
                scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
            ),
            evals.EvalCaseReport(
                case_name="adv_11.dxf",
                suite="adversarial",
                modality="vector",
                status="interrupted",
                retry_count=0,
                first_pass_validator_ok=True,
                is_hitl_case=True,
                hitl_codes=["CATALOG_MISS_REVIEW"],
                latency_sec=0.1,
                scores=hitl_scores,
            ),
        ],
        ref_by_name=ref,
        subset="all",
        mode="offline_live_llm",
        steady_vram_mb_limit=2200,
        max_vram_mb=2300,
    )
    assert summary.headline_vector_count == 1
    assert summary.aggregate_scores["line_item_f1"] == 0.5
    assert summary.alias_assisted_summary["line_item_f1"] == 1.0
    assert summary.hitl_summary["hitl_escalation_accuracy"] == 1.0
    assert summary.vram_source == "device_fallback"
    assert summary.overall_vram_peak_mb == 2243
    assert summary.go_no_go_checks["vector_line_item_f1_ge_0_90"] is False
    assert summary.go_no_go_checks["agent_fallback_rate_ok"] is False

    # Empty pool & missing live VRAM MUST fail (no vacuous passes).
    empty_checks = evals.compute_go_no_go_checks(
        [],
        overall_vram_peak_mb=None,
        max_vram_mb=2300,
        ref_by_name={},
        mode="live_llm",
        overall_steady_vram_mb=None,
        steady_vram_mb_limit=2200,
        subset="all",
    )
    assert all(v is False for v in empty_checks.values())

    # Unique thread_id per live eval run
    seen_tids: list[str] = []
    with patch("master_graph.run_boq_workflow", side_effect=lambda **kw: (seen_tids.append(kw["thread_id"]) or {"next": [], "state": {"final_status": "approved"}})):
        inp = {"case_name": "case_01_studio.dxf", "file_path": "samples/case_01_studio.dxf"}
        evals._run_live_case(inp, run_vision=False)
        evals._run_live_case(inp, run_vision=False)
    assert len(seen_tids) == 2 and seen_tids[0] != seen_tids[1]

    # Zero eager torch import on vector/invariant test suite
    assert "torch" not in sys.modules


def test_evals_wddm_ollama_ps_steady_fallback_and_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import json

    fake_proc = types.SimpleNamespace(usedGpuMemory=0)
    fake_mem = types.SimpleNamespace(used=2292 * 1024 * 1024)
    fake_pynvml = types.SimpleNamespace(
        nvmlInit=lambda: None,
        nvmlShutdown=lambda: None,
        nvmlDeviceGetHandleByIndex=lambda _i: "h0",
        nvmlDeviceGetMemoryInfo=lambda _h: fake_mem,
        nvmlDeviceGetComputeRunningProcesses=lambda _h: [fake_proc],
    )
    monkeypatch.setitem(sys.modules, "pynvml", fake_pynvml)

    class _FakeResp:
        def __init__(self, body: dict) -> None:
            self._data = json.dumps(body).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> "_FakeResp":
            return self

        def __exit__(self, *_exc) -> None:
            return None

    ps_body = {"models": [{"name": "qwen2.5:3b", "size_vram": 2002 * 1024 * 1024}]}
    ref = {"case_01.dxf": {"expects_hitl_interrupt": False}}

    # 1. WDDM 0 MiB + /api/ps returning 2002 MiB -> steady_vram_within_budget == True, peak stays device_peak_mb
    with (
        patch("evals.subprocess.run", side_effect=RuntimeError("no nvidia-smi")),
        patch("evals.urllib.request.urlopen", return_value=_FakeResp(ps_body)),
    ):
        assert evals._query_ollama_ps_vram_mb() == 2002
        with evals.PeakVRAMSampler(interval_sec=0.05) as sampler:
            pass
    assert sampler.device_peak_mb == 2292
    assert sampler.compute_peak_mb is None
    assert sampler.compute_steady_mb == 2002
    assert sampler.steady_vram_source == "ollama_ps_fallback"

    rep = evals.build_summary_report(
        case_reports=[
            evals.EvalCaseReport(
                case_name="case_01.dxf",
                suite="baseline",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                latency_sec=0.1,
                vram_steady_mb=sampler.steady_mb,
                compute_steady_mb=sampler.compute_steady_mb,
                steady_vram_source=sampler.steady_vram_source,
                vram_peak_mb=sampler.peak_mb,
                device_peak_mb=sampler.device_peak_mb,
                compute_peak_mb=sampler.compute_peak_mb,
                scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
            )
        ],
        ref_by_name=ref,
        subset="baseline",
        mode="offline_live_llm",
        steady_vram_mb_limit=2200,
        max_vram_mb=2300,
    )
    assert rep.steady_vram_source == "ollama_ps_fallback"
    assert rep.overall_steady_vram_mb == 2002
    assert rep.overall_vram_peak_mb == 2292
    assert rep.vram_source == "device_fallback"
    assert rep.go_no_go_checks["steady_vram_within_budget"] is True
    assert rep.go_no_go_checks["vram_within_budget"] is True

    # Card-wide peak safety is NOT relaxed by /api/ps steady fallback.
    rep_peak_breach = evals.build_summary_report(
        case_reports=[
            evals.EvalCaseReport(
                case_name="case_01.dxf",
                suite="baseline",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                latency_sec=0.1,
                vram_steady_mb=2292,
                compute_steady_mb=2002,
                steady_vram_source="ollama_ps_fallback",
                vram_peak_mb=2350,
                device_peak_mb=2350,
                compute_peak_mb=None,
                scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
            )
        ],
        ref_by_name=ref,
        subset="baseline",
        mode="offline_live_llm",
        steady_vram_mb_limit=2200,
        max_vram_mb=2300,
    )
    assert rep_peak_breach.go_no_go_checks["steady_vram_within_budget"] is True
    assert rep_peak_breach.go_no_go_checks["vram_within_budget"] is False

    # 2. /api/ps unreachable or empty -> falls back to device_mb (steady 2292 > 2200 fails)
    with (
        patch("evals.subprocess.run", side_effect=RuntimeError("no nvidia-smi")),
        patch("evals.urllib.request.urlopen", side_effect=OSError("connection refused")),
    ):
        assert evals._query_ollama_ps_vram_mb() is None
        with evals.PeakVRAMSampler(interval_sec=0.05) as sampler_fb:
            pass
    assert sampler_fb.compute_steady_mb is None
    assert sampler_fb.steady_vram_source == "device_fallback"

    with patch("evals.urllib.request.urlopen", return_value=_FakeResp({"models": []})):
        assert evals._query_ollama_ps_vram_mb() is None

    rep_fb = evals.build_summary_report(
        case_reports=[
            evals.EvalCaseReport(
                case_name="case_01.dxf",
                suite="baseline",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                latency_sec=0.1,
                vram_steady_mb=sampler_fb.steady_mb,
                compute_steady_mb=sampler_fb.compute_steady_mb,
                steady_vram_source=sampler_fb.steady_vram_source,
                vram_peak_mb=sampler_fb.peak_mb,
                device_peak_mb=sampler_fb.device_peak_mb,
                compute_peak_mb=sampler_fb.compute_peak_mb,
                scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
            )
        ],
        ref_by_name=ref,
        subset="baseline",
        mode="offline_live_llm",
        steady_vram_mb_limit=2200,
        max_vram_mb=2300,
    )
    assert rep_fb.steady_vram_source == "device_fallback"
    assert rep_fb.overall_steady_vram_mb == 2292
    assert rep_fb.go_no_go_checks["steady_vram_within_budget"] is False
    assert rep_fb.go_no_go_checks["vram_within_budget"] is True

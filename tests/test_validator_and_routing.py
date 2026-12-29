"""Fast deterministic CPU unit tests for math validation, retry routing, HITL interrupt & resume."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

import master_graph
from rates_db import get_rate_by_code, init_rates_db
from sample_generator import generate_all_samples
from schemas import BOQEstimate, BOQLineItem, ExtractedElement, HumanDecision, RawCADInventory
from validator import format_validation_errors, validate_boq


@pytest.fixture(scope="session", autouse=True)
def setup_db_and_samples() -> None:
    if not Path("rates.db").exists():
        init_rates_db()
    if not Path("samples/ground_truth.json").exists():
        generate_all_samples()


@pytest.fixture(autouse=True)
def isolate_runtime_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep unit tests from polluting workspace boq_state.db, checkpoints.db, or outputs/."""
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))


def _sample_inventory(units_detected: str = "m") -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected=units_detected,  # type: ignore[arg-type]
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
                confidence=0.95,
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                layer="A-DOOR",
                quantity=1.0,
                unit="nos",
                confidence=0.95,
                source="dxf_vector",
            ),
        ],
    )


def _sample_boq(*, corrupt_item1_total: float = 0.0, wrong_rate: bool = False) -> BOQEstimate:
    w_row = get_rate_by_code("WALL-BRK-200")
    d_row = get_rate_by_code("DOOR-FLS-900")
    assert w_row and d_row

    w_rate = float(w_row["unit_rate"]) + (100.0 if wrong_rate else 0.0)
    d_rate = float(d_row["unit_rate"])
    w_total = round(60.0 * w_rate, 2) + corrupt_item1_total
    d_total = round(1.0 * d_rate, 2)
    subtotal = round(w_total + d_total, 2)
    contingency = round(subtotal * 0.05, 2)
    tax = round((subtotal + contingency) * 0.18, 2)
    grand = round(subtotal + contingency + tax, 2)

    return BOQEstimate(
        project_name="Unit Test Studio",
        currency="INR",
        items=[
            BOQLineItem(
                item_no=1,
                element_id="W-001",
                rate_code="WALL-BRK-200",
                description=w_row["description"],
                category="wall",
                unit="m2",
                quantity=60.0,
                unit_rate=w_rate,
                total_price=w_total,
                gst_pct=18.0,
                gst_amount=round(w_total * 1.05 * 0.18, 2),
            ),
            BOQLineItem(
                item_no=2,
                element_id="D-001",
                rate_code="DOOR-FLS-900",
                description=d_row["description"],
                category="door",
                unit="nos",
                quantity=1.0,
                unit_rate=d_rate,
                total_price=d_total,
                gst_pct=18.0,
                gst_amount=round(d_total * 1.05 * 0.18, 2),
            ),
        ],
        subtotal=subtotal,
        contingency_pct=5.0,
        contingency_amount=contingency,
        tax_pct=18.0,
        tax_amount=tax,
        grand_total=grand,
    )


def test_deterministic_validator_passes_valid_boq() -> None:
    report = validate_boq(_sample_inventory(), _sample_boq(), run_llm_audit=False)
    assert report.math_passed is True
    assert report.passed is True
    assert format_validation_errors(report) == []


def test_deterministic_validator_catches_math_and_rate_errors() -> None:
    bad_math = _sample_boq(corrupt_item1_total=50.0)
    r1 = validate_boq(_sample_inventory(), bad_math, run_llm_audit=False)
    assert r1.math_passed is False
    codes1 = {i.code for i in r1.issues}
    assert "MATH_LINE_MISMATCH" in codes1

    bad_rate = _sample_boq(wrong_rate=True)
    r2 = validate_boq(_sample_inventory(), bad_rate, run_llm_audit=False)
    assert r2.math_passed is False
    assert "RATE_DRIFT" in {i.code for i in r2.issues}


def test_graph_retry_self_correction_and_finalize(tmp_path: Path) -> None:
    """Verify cyclic retry edge: attempt 0 fails math -> attempt 1 fixes -> finalize."""
    attempts = {"count": 0}

    def fake_intake(_state):
        return {
            "raw_inventory": _sample_inventory().model_dump(),
            "execution_log": ["fake_intake ok"],
        }

    def fake_estimator(state):
        attempts["count"] += 1
        prior_errors = state.get("validation_errors", [])
        retry_count = int(state.get("retry_count", 0))
        if prior_errors:
            retry_count += 1
        # Inject math error on first call, fix on retry!
        fault = 50.0 if attempts["count"] == 1 else 0.0
        return {
            "boq_draft": _sample_boq(corrupt_item1_total=fault).model_dump(),
            "retry_count": retry_count,
            "agent_todos": [{"content": "Map elements", "status": "completed"}],
            "agent_mode": "mock",
            "execution_log": [f"fake_estimator attempt={attempts['count']} retry={retry_count}"],
        }

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
    ):
        graph = master_graph.build_master_graph(checkpointer_type="memory")
        config = {"configurable": {"thread_id": "test-retry-1"}}
        out = graph.invoke(
            {
                "thread_id": "test-retry-1",
                "file_path": "samples/case_01_studio.dxf",
                "project_name": "Retry Test",
                "currency": "INR",
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )
        snap = graph.get_state(config)
        assert snap.next == ()
        assert attempts["count"] == 2
        assert out["retry_count"] == 1
        assert out["final_status"] == "approved"
        assert Path(out["output_artifacts"]["json"]).exists()


def test_graph_hitl_interrupt_and_resume() -> None:
    """Verify immediate HITL pause on non-retryable SCALE_UNKNOWN_REVIEW, then resume."""
    def fake_intake(_state):
        return {
            "raw_inventory": _sample_inventory(units_detected="unknown").model_dump(),
            "execution_log": ["fake_intake unknown units"],
        }

    def fake_estimator(state):
        retry_count = int(state.get("retry_count", 0))
        if state.get("validation_errors"):
            retry_count += 1
        return {
            "boq_draft": _sample_boq().model_dump(),
            "retry_count": retry_count,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": [f"fake_estimator retry={retry_count}"],
        }

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
    ):
        graph = master_graph.build_master_graph(checkpointer_type="memory")
        config = {"configurable": {"thread_id": "test-hitl-1"}}
        graph.invoke(
            {
                "thread_id": "test-hitl-1",
                "file_path": "samples/case_05_corrupted_edge.pdf",
                "project_name": "HITL Test",
                "currency": "INR",
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )
        paused = graph.get_state(config)
        assert paused.next == ("human_approval",)
        assert paused.values["retry_count"] == 0
        assert paused.values["requires_human_approval"] is True

        # Resume with operator approval
        decision = HumanDecision(action="approve", reviewer="qa-lead", notes="Confirmed scale manually.")
        graph.update_state(config, {"human_decision": decision.model_dump()})
        resumed = graph.invoke(None, config=config)
        final_snap = graph.get_state(config)
        assert final_snap.next == ()
        assert resumed["final_status"] == "approved_with_override"
        # Ensure override approval never pollutes run_cache.
        import os
        import sqlite3
        from state_store import init_state_store

        sdb = Path(os.environ["BOQ_STATE_DB_PATH"])
        if sdb.exists():
            init_state_store(sdb)
            conn = sqlite3.connect(sdb)
            try:
                assert conn.execute("SELECT COUNT(*) FROM run_cache").fetchone()[0] == 0
            finally:
                conn.close()


def test_graph_retry_exhaustion_triggers_hitl() -> None:
    """Verify cyclic retries exhaust at max_retries=2 before interrupting at human_approval."""
    def fake_intake(_state):
        return {
            "raw_inventory": _sample_inventory(units_detected="m").model_dump(),
            "execution_log": ["fake_intake ok"],
        }

    def fake_always_bad_estimator(state):
        retry_count = int(state.get("retry_count", 0))
        if state.get("validation_errors"):
            retry_count += 1
        return {
            "boq_draft": _sample_boq(corrupt_item1_total=99.0).model_dump(),
            "retry_count": retry_count,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": [f"fake_bad retry={retry_count}"],
        }

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_always_bad_estimator),
    ):
        graph = master_graph.build_master_graph(checkpointer_type="memory")
        config = {"configurable": {"thread_id": "test-hitl-exhaust"}}
        graph.invoke(
            {
                "thread_id": "test-hitl-exhaust",
                "file_path": "samples/case_01_studio.dxf",
                "project_name": "Retry Exhaust Test",
                "currency": "INR",
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )
        paused = graph.get_state(config)
        assert paused.next == ("human_approval",)
        assert paused.values["retry_count"] == 2
        assert paused.values["requires_human_approval"] is True

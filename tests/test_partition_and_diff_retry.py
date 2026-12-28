"""Feature 001 tests: 120-element map-reduce partitioning, diff-only retries, batched audit & zero torch."""

from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

import master_graph
import validator
from boq_agent import compute_boq_from_selections, partition_inventory
from rates_db import init_rates_db
from schemas import (
    BOQLineSelection,
    ExtractedElement,
    RawCADInventory,
    SemanticAuditResult,
)


def _make_120_element_inventory() -> RawCADInventory:
    elements: list[ExtractedElement] = []
    # 60 walls across 3 zones + 30 doors + 20 windows + 10 rooms = 120 elements
    for i in range(60):
        zone = f"Z{(i // 20) + 1}"
        elements.append(
            ExtractedElement(
                element_id=f"W-{i + 1:03d}",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=10.0,
                unit="m2",
                zone=zone,
            )
        )
    for i in range(30):
        elements.append(
            ExtractedElement(
                element_id=f"D-{i + 1:03d}",
                category="door",
                subtype="flush_door_900mm",
                layer="A-DOOR",
                quantity=1.0,
                unit="nos",
                zone="Z1",
            )
        )
    for i in range(20):
        elements.append(
            ExtractedElement(
                element_id=f"WIN-{i + 1:03d}",
                category="window",
                subtype="aluminum_sliding_1200mm",
                layer="A-WINDOW",
                quantity=1.0,
                unit="nos",
                zone="Z2",
            )
        )
    for i in range(10):
        elements.append(
            ExtractedElement(
                element_id=f"RM-{i + 1:03d}",
                category="room",
                subtype="vitrified_tile_flooring",
                layer="A-ROOM",
                quantity=15.0,
                unit="m2",
                zone="Z1",
            )
        )
    assert len(elements) == 120
    return RawCADInventory(
        file_path="samples/synthetic_120.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=elements,
    )


def test_partition_120_elements_and_cross_footing() -> None:
    init_rates_db()
    inv = _make_120_element_inventory()
    parts = partition_inventory(inv, max_items=12)

    assert len(parts) >= 10
    assert all(p.element_count <= 12 for p, _ in parts)
    seen = [eid for p, _ in parts for eid in p.element_ids]
    assert len(seen) == 120
    assert len(set(seen)) == 120

    # Deterministic repeatability check
    parts_again = partition_inventory(inv, max_items=12)
    assert [p.model_dump() for p, _ in parts] == [p.model_dump() for p, _ in parts_again]

    # Sequential full pricing matches validator 100%
    boq, unresolved, _ = compute_boq_from_selections(
        [],
        inv,
        project_name="120-Element Commercial Plan",
        rate_book_id="IN-BASE-2026",
        partition_count=len(parts),
    )
    assert unresolved == []
    assert len(boq.items) == 120
    assert boq.partition_count == len(parts)
    report = validator.validate_boq(inv, boq, run_llm_audit=False, rate_book_id="IN-BASE-2026")
    assert report.passed is True


def test_diff_only_retry_patches_only_2_of_40_items(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    init_rates_db()
    elements = [
        ExtractedElement(
            element_id=f"W-{i + 1:03d}",
            category="wall",
            subtype="brick_wall_200mm",
            layer="A-WALL-BRK",
            quantity=float(10 + i),
            unit="m2",
            zone="Z1",
        )
        for i in range(40)
    ]
    inv = RawCADInventory(
        file_path="samples/synthetic_40.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=elements,
    )
    calls: list[dict] = []

    def spy_deep_agent(**kwargs):
        calls.append(kwargs)
        els = kwargs["elements"]
        sels = [
            BOQLineSelection(element_id=e.element_id, rate_code="WALL-BRK-200", quantity=e.quantity, unit=e.unit)
            for e in els
        ]
        return sels, [{"content": "Mapped batch", "status": "completed"}], ["/workspace/batch_inventory.json"], "mock_spy"

    def fake_intake(_state):
        return {"raw_inventory": inv.model_dump(), "execution_log": ["intake 40"]}

    def corrupt_items_12_and_27_once(state):
        out = master_graph.run_boq_estimator(
            inv,
            project_name=state["project_name"],
            rate_book_id="IN-BASE-2026",
            validation_errors=state.get("validation_errors", []),
            retry_count=int(state.get("retry_count", 0)) + (1 if state.get("validation_errors") else 0),
            existing_boq=state.get("boq_draft") if state.get("validation_errors") else None,
            repair_item_nos=state.get("repair_target_item_nos", []) if state.get("validation_errors") else [],
            partition_max_items=20,
        )
        retry_count = int(state.get("retry_count", 0)) + (1 if state.get("validation_errors") else 0)
        if retry_count == 0:
            draft = out["boq_draft"]
            # Corrupt strictly item_no 12 and item_no 27
            draft["items"][11]["total_price"] = round(draft["items"][11]["total_price"] + 123.45, 2)
            draft["items"][26]["total_price"] = round(draft["items"][26]["total_price"] + 67.89, 2)
            out["boq_draft"] = draft
        return {**out, "retry_count": retry_count, "execution_log": [f"est retry={retry_count}"]}

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch.object(master_graph, "_run_boq_estimator_node", side_effect=corrupt_items_12_and_27_once),
        patch("boq_agent._invoke_deep_agent_for_selections", side_effect=spy_deep_agent),
    ):
        graph = master_graph.build_master_graph(checkpointer_type="memory")
        config = {"configurable": {"thread_id": "test-diff-retry-40"}}
        out = graph.invoke(
            {
                "thread_id": "test-diff-retry-40",
                "file_path": "samples/synthetic_40.dxf",
                "project_name": "Diff Retry 40",
                "currency": "INR",
                "rate_book_id": "IN-BASE-2026",
                "partition_max_items": 20,
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )

    assert out["final_status"] == "approved"
    assert out["retry_count"] == 1
    # Initial pass: 2 partitions (20 + 20). Retry pass: STRICTLY 1 diff-repair call with ONLY 2 items!
    assert len(calls) == 3
    retry_call = calls[-1]
    assert retry_call["partition_id"] == "REPAIR-R1"
    assert [e.element_id for e in retry_call["elements"]] == ["W-012", "W-027"]
    assert "diff_repair:" in out["agent_mode"]
    assert out["agent_fallback_used"] is False
    assert isinstance(out["partition_telemetry"], list) and len(out["partition_telemetry"]) == 1
    assert len(out["boq_draft"]["items"]) == 40


def test_semantic_audit_batches_all_items_over_25() -> None:
    init_rates_db()
    elements = [
        ExtractedElement(
            element_id=f"W-{i + 1:03d}",
            category="wall",
            subtype="brick_wall_200mm",
            layer="A-WALL-BRK",
            quantity=10.0,
            unit="m2",
        )
        for i in range(45)
    ]
    inv = RawCADInventory(
        file_path="samples/synthetic_45.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=elements,
    )
    boq, _, _ = compute_boq_from_selections([], inv, project_name="Audit Batch", rate_book_id="IN-BASE-2026")

    fake_llm = MagicMock()
    invoked_batches: list[int] = []

    def fake_invoke(payload):
        invoked_batches.append(int(payload["batch_idx"]))
        return SemanticAuditResult(audit_passed=True, summary="ok")

    fake_structured = MagicMock()
    fake_structured.invoke.side_effect = fake_invoke
    fake_llm.with_structured_output.return_value = fake_structured

    with patch("validator.build_chat_ollama", return_value=fake_llm), patch(
        "validator.AUDIT_PROMPT",
        new=MagicMock(__or__=lambda self, other: other),
    ):
        res = validator.run_llm_semantic_audit(inv, boq, batch_size=20)
        assert res.audit_passed is True
        # 45 items / 20 per batch => 3 batches (20, 20, 5) — ZERO truncation!
        assert invoked_batches == [1, 2, 3]


def test_zero_eager_torch_import_in_cpu_path() -> None:
    # Confirm Feature 001 CPU modules never eagerly import torch.
    assert "torch" not in sys.modules

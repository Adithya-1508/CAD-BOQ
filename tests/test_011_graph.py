"""Feature 011 seeded probes: telemetry gate (N-H4), action semantics (N-H5/N-H6),
second-round override union, bounded rescale, cache version/env hashing (N-H7)."""

from __future__ import annotations

import json
import math
from pathlib import Path
from unittest.mock import patch

import pytest
from pydantic import ValidationError

import master_graph
import state_store
from rates_db import get_rate_by_code, init_rates_db
from schemas import BOQEstimate, BOQLineItem, ExtractedElement, HumanDecision, RawCADInventory
from validator import has_non_retryable_error, intake_drop_warnings, validate_boq


@pytest.fixture(scope="session", autouse=True)
def setup_db() -> None:
    if not Path("rates.db").exists():
        init_rates_db()


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(tmp_path / "outputs"))


def _inv(warnings: list[str] | None = None, scale: float = 1.0) -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=scale,
        warnings=warnings or [],
        elements=[
            ExtractedElement(
                element_id="W-001", category="wall", subtype="brick_wall_200mm",
                layer="A-WALL", quantity=60.0, unit="m2", confidence=0.95,
            ),
            ExtractedElement(
                element_id="D-001", category="door", subtype="flush_door_900mm",
                layer="A-DOOR", quantity=1.0, unit="nos", confidence=0.95,
            ),
        ],
    )


def _boq(w_rate_delta: float = 0.0, include_door: bool = True) -> BOQEstimate:
    w = get_rate_by_code("WALL-BRK-200")
    d = get_rate_by_code("DOOR-FLS-900")
    assert w and d
    w_rate = float(w["unit_rate"]) + w_rate_delta
    items = [
        BOQLineItem(
            item_no=1, element_id="W-001", rate_code="WALL-BRK-200",
            description=w["description"], category="wall", unit="m2", quantity=60.0,
            unit_rate=w_rate, total_price=round(60.0 * w_rate, 2), gst_pct=18.0,
            gst_amount=round(60.0 * w_rate * 1.05 * 0.18, 2),
        )
    ]
    if include_door:
        d_rate = float(d["unit_rate"])
        items.append(
            BOQLineItem(
                item_no=2, element_id="D-001", rate_code="DOOR-FLS-900",
                description=d["description"], category="door", unit="nos", quantity=1.0,
                unit_rate=d_rate, total_price=d_rate, gst_pct=18.0,
                gst_amount=round(d_rate * 1.05 * 0.18, 2),
            )
        )
    subtotal = round(sum(i.total_price for i in items), 2)
    contingency = round(subtotal * 0.05, 2)
    tax = round((subtotal + contingency) * 0.18, 2)
    return BOQEstimate(
        project_name="011", currency="INR", items=items, subtotal=subtotal,
        contingency_pct=5.0, contingency_amount=contingency, tax_pct=18.0,
        tax_amount=tax, grand_total=round(subtotal + contingency + tax, 2),
    )


def _state(**over) -> dict:
    state = {
        "thread_id": "t-011", "client_id": "default", "file_path": "x.dxf",
        "project_name": "011", "currency": "INR", "rate_book_id": "IN-BASE-2026",
        "raw_inventory": _inv().model_dump(), "boq_draft": _boq().model_dump(),
        "excluded_element_ids": [], "overridden_element_ids": [],
        "unresolved_elements": [], "execution_log": [], "vram_peaks_mb": [],
    }
    state.update(over)
    return state


# --- 1. Telemetry gate (N-H4) ---

@pytest.mark.parametrize(
    "warning",
    [
        "UNSUPPORTED_WALL_ENTITIES_DROPPED: 3 CIRCLE on A-WALL",
        # Above the benign magnitude thresholds (geom 50 / inserts 20);
        # at/below-threshold behaviour is seeded in test_011_skip_thresholds.
        "NON_BILLABLE_GEOM_SKIPPED: skipped 51 non-billable geometry entities",
        "NON_BILLABLE_INSERTS_SKIPPED: skipped 21 non-architectural INSERT(s)",
        "VECTOR_PDF_OCR_SKIPPED: embedded text present",
        "HYBRID_OCR_SKIPPED: raster coverage below threshold",
        "WALL_COLLAPSE_REVIEW: ambiguous 3-track cluster",
        "ELEMENT_COUNT_CAPPED: truncated",
        "PDF_PAGE_CAP_EXCEEDED: 60 pages",
        "UNMAPPED_BLOCK_INSERT: FOO",
    ],
)
def test_drop_warnings_gate_to_hitl(warning: str) -> None:
    report = validate_boq(_inv([warning]), _boq(), run_llm_audit=False)
    assert report.passed is False
    assert "INTAKE_DROPS_REVIEW" in {i.code for i in report.issues}
    assert has_non_retryable_error(report) is True
    # Warnings propagated for HITL drawer rendering.
    assert report.intake_warnings == [warning]


@pytest.mark.parametrize(
    "warning",
    ["DOUBLE_LINE_WALLS_MERGED: 2", "HYBRID_PDF_OCR_TRIGGERED: page 1", "FIRM_ALIAS_APPLIED: A-WALL"],
)
def test_benign_warnings_do_not_gate(warning: str) -> None:
    assert intake_drop_warnings([warning]) == []
    report = validate_boq(_inv([warning]), _boq(), run_llm_audit=False)
    assert report.passed is True


def test_acknowledged_drops_pass_validator() -> None:
    inv = _inv(["UNSUPPORTED_WALL_ENTITIES_DROPPED: 1"])
    report = validate_boq(inv, _boq(), run_llm_audit=False, intake_drops_acknowledged=True)
    assert report.passed is True
    assert report.intake_warnings == inv.warnings


def test_validator_node_propagates_warnings_and_gates() -> None:
    warn = "WALL_COLLAPSE_REVIEW: cluster"
    state = _state(raw_inventory=_inv([warn]).model_dump(), skip_llm_audit=True)
    out = master_graph._run_validator_node(state)
    assert out["intake_warnings"] == [warn]
    assert out["requires_human_approval"] is True
    assert "INTAKE_DROPS_REVIEW" in {
        i["code"] for i in out["validation_report"]["issues"]
    }


# --- 5. Action semantics (N-H5/N-H6) ---

@pytest.mark.parametrize(
    "payload",
    [
        {"action": "reject", "custom_scale_factor": 0.001},
        {"action": "reject", "unit_override": "mm"},
        {"action": "reject", "excluded_element_ids": ["D-001"]},
        {"action": "override_items", "override_boq": None, "custom_scale_factor": 0.001},
        {"action": "approve", "custom_scale_factor": 0.001},
        {"action": "reestimate", "unit_override": "mm"},
        {"action": "approve", "override_boq": _boq().model_dump()},
        {"action": "confirm_scale", "override_boq": _boq().model_dump(), "custom_scale_factor": 0.001},
        {"action": "confirm_scale", "custom_scale_factor": 0.001, "unit_override": "m"},
    ],
)
def test_schema_forbids_mixed_payloads(payload: dict) -> None:
    with pytest.raises(ValidationError):
        HumanDecision.model_validate(payload)


def test_schema_allows_consistent_factor_and_unit() -> None:
    d = HumanDecision(action="confirm_scale", custom_scale_factor=0.001, unit_override="mm")
    assert d.custom_scale_factor == 0.001


@pytest.mark.parametrize("factor", [math.inf, -math.inf, math.nan, 0.0, -1.0, 1e308, 101.0, 1e-9])
def test_custom_scale_factor_bounded(factor: float) -> None:
    with pytest.raises(ValidationError):
        HumanDecision(action="confirm_scale", custom_scale_factor=factor)


def test_route_after_human_never_hijacked_by_scale_fields() -> None:
    # Defence in depth even if a raw dict bypasses schema validation.
    assert master_graph._route_after_human(
        {"human_decision": {"action": "reject", "custom_scale_factor": 0.001}}
    ) == master_graph.END
    assert master_graph._route_after_human(
        {"human_decision": {"action": "confirm_scale", "custom_scale_factor": 0.001}}
    ) == "boq_estimator_node"
    assert master_graph._route_after_human(
        {"human_decision": {"action": "failed"}, "final_status": "failed"}
    ) == master_graph.END


def test_approve_with_exclusions_applied_not_ignored() -> None:
    state = _state(human_decision={"action": "approve", "excluded_element_ids": ["D-001"]})
    out = master_graph._run_human_approval_node(state)
    boq = BOQEstimate.model_validate(out["boq_draft"])
    assert [i.element_id for i in boq.items] == ["W-001"]
    assert boq.grand_total == _boq(include_door=False).grand_total
    assert out["excluded_element_ids"] == ["D-001"]


def test_reestimate_retains_exclusions() -> None:
    state = _state(
        excluded_element_ids=["D-001"],
        human_decision={"action": "reestimate"},
    )
    out = master_graph._run_human_approval_node(state)
    assert out["excluded_element_ids"] == ["D-001"]
    assert out["intake_drops_acknowledged"] is False


def test_confirm_scale_retains_exclusions() -> None:
    state = _state(
        excluded_element_ids=["D-001"],
        human_decision={"action": "confirm_scale", "custom_scale_factor": 0.001},
    )
    out = master_graph._run_human_approval_node(state)
    assert out["excluded_element_ids"] == ["D-001"]
    assert out["intake_drops_acknowledged"] is False
    assert master_graph._route_after_human({**state, **out}) == "boq_estimator_node"


def test_confirm_scale_out_of_range_ratio_fails_closed() -> None:
    state = _state(
        raw_inventory=_inv(scale=1e-9).model_dump(),
        human_decision={"action": "confirm_scale", "custom_scale_factor": 100.0},
    )
    out = master_graph._run_human_approval_node(state)
    assert out["final_status"] == "failed"
    assert master_graph._route_after_human({**state, **out}) == master_graph.END


def test_estimator_never_sees_or_rebills_excluded() -> None:
    seen: dict = {}

    def fake_estimator(inv, **kwargs):
        seen["element_ids"] = [el.element_id for el in inv.elements]
        # Even a misbehaving estimator resurrecting the excluded item is stripped.
        return {
            "boq_draft": _boq().model_dump(), "agent_todos": [], "agent_mode": "mock",
            "agent_fallback_used": False, "agent_steps": 0, "partitions": [],
            "unresolved_elements": ["D-001"], "catalog_miss_hints": {},
        }

    state = _state(excluded_element_ids=["D-001"], validation_errors=[])
    with patch.object(master_graph, "run_boq_estimator", side_effect=fake_estimator):
        out = master_graph._run_boq_estimator_node(state)
    assert seen["element_ids"] == ["W-001"]
    assert [i["element_id"] for i in out["boq_draft"]["items"]] == ["W-001"]
    assert out["unresolved_elements"] == []
    assert out["excluded_element_ids"] == ["D-001"]


def test_validator_rejects_billed_excluded_element() -> None:
    report = validate_boq(
        _inv(), _boq(), run_llm_audit=False, excluded_element_ids=["D-001"]
    )
    assert report.passed is False
    assert "EXCLUDED_ELEMENT_BILLED" in {i.code for i in report.issues}


def test_override_strips_excluded_and_unions_prior_overrides() -> None:
    # Round 1: override W-001 rate, exclude D-001 (still present in override_boq).
    override = _boq(w_rate_delta=100.0)
    state = _state(
        human_decision={
            "action": "override_items", "override_boq": override.model_dump(),
            "excluded_element_ids": ["D-001"],
        }
    )
    with patch.object(master_graph, "record_corrections"):
        out1 = master_graph._run_human_approval_node(state)
    assert [i["element_id"] for i in out1["boq_draft"]["items"]] == ["W-001"]
    assert out1["overridden_element_ids"] == ["W-001"]
    assert out1["excluded_element_ids"] == ["D-001"]

    # Round 2 (trap): resubmit the SAME approved BOQ -- no diff vs boq_draft,
    # so only the union keeps W-001 overridden for validator relaxation.
    state2 = _state(
        boq_draft=out1["boq_draft"],
        excluded_element_ids=out1["excluded_element_ids"],
        overridden_element_ids=out1["overridden_element_ids"],
        human_decision={
            "action": "override_items", "override_boq": out1["boq_draft"],
        },
    )
    with patch.object(master_graph, "record_corrections"):
        out2 = master_graph._run_human_approval_node(state2)
    assert out2["overridden_element_ids"] == ["W-001"]
    report = validate_boq(
        _inv(), BOQEstimate.model_validate(out2["boq_draft"]), run_llm_audit=False,
        allow_rate_override=True, overridden_element_ids=out2["overridden_element_ids"],
        excluded_element_ids=out2["excluded_element_ids"],
        intake_drops_acknowledged=True,
    )
    assert report.passed is True, report.issues


def test_finalize_label_reflects_exclusions_and_drops(tmp_path: Path) -> None:
    warn = "UNSUPPORTED_WALL_ENTITIES_DROPPED: 2"
    state = _state(
        raw_inventory=_inv([warn]).model_dump(),
        boq_draft=_boq(include_door=False).model_dump(),
        excluded_element_ids=["D-001"],
        intake_warnings=[warn],
        validation_report={"passed": True, "issues": []},
        human_decision={"action": "approve"},
    )
    out = master_graph._run_finalize_node(state)
    assert out["final_status"] == "approved_with_override"
    assert out["intake_warnings"] == [warn]
    assert out["excluded_element_ids"] == ["D-001"]
    payload = json.loads(Path(out["output_artifacts"]["json"]).read_text())
    assert payload["intake_warnings"] == [warn]
    assert payload["excluded_element_ids"] == ["D-001"]
    assert payload["final_status"] == "approved_with_override"


# --- 6. Cache (N-H7) ---

def _cache_key(**over) -> str:
    base = dict(
        file_sha256="a" * 64, rate_book_id="IN-BASE-2026", rate_book_version="1",
        expand_assemblies=False, enable_wastage=False, alias_revision=0,
    )
    base.update(over)
    return state_store.compute_cache_key(**base)


def test_engine_code_version_bumped() -> None:
    assert state_store.ENGINE_CODE_VERSION == "011.0"
    assert _cache_key() != _cache_key(code_version="010.0")


def test_cache_key_hashes_engine_env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("MAX_PDF_PAGES", raising=False)
    monkeypatch.delenv("OCR_TILE_DPI", raising=False)
    k_unset = _cache_key()
    monkeypatch.setenv("MAX_PDF_PAGES", "5")
    assert _cache_key() != k_unset
    monkeypatch.setenv("MAX_PDF_PAGES", "50")
    k_pages = _cache_key()
    assert k_pages != k_unset
    monkeypatch.setenv("OCR_TILE_DPI", "150")
    assert _cache_key() != k_pages
    # Explicit fingerprint is honoured and deterministic.
    fp = state_store.engine_env_fingerprint({"MAX_PDF_PAGES": "5"})
    assert fp["MAX_PDF_PAGES"] == "5" and fp["OCR_TILE_DPI"] is None
    assert _cache_key(engine_env=fp) == _cache_key(engine_env=dict(fp))
    assert _cache_key(engine_env=fp) != _cache_key(engine_env=state_store.engine_env_fingerprint({}))

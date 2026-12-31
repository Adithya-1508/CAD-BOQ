"""Feature 011 review-repair probes (PR #2): HITL warning dedupe (HIGH3),
alias commit ordering, execution_log append, approve+exclusion validation,
and final_status badge CSS."""

from __future__ import annotations

import math
import re
from pathlib import Path
from unittest.mock import patch

import pytest

import master_graph
import state_store
from rates_db import get_rate_by_code, init_rates_db
from schemas import BOQEstimate, BOQLineItem, ExtractedElement, RawCADInventory


@pytest.fixture(scope="session", autouse=True)
def setup_db() -> None:
    if not Path("rates.db").exists():
        init_rates_db()


@pytest.fixture(autouse=True)
def isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(tmp_path / "outputs"))


def _inv(scale: float = 1.0) -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=scale,
        warnings=[],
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


def _boq(include_door: bool = True) -> BOQEstimate:
    w = get_rate_by_code("WALL-BRK-200")
    d = get_rate_by_code("DOOR-FLS-900")
    assert w and d
    w_rate = float(w["unit_rate"])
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
        project_name="011-review", currency="INR", items=items, subtotal=subtotal,
        contingency_pct=5.0, contingency_amount=contingency, tax_pct=18.0,
        tax_amount=tax, grand_total=round(subtotal + contingency + tax, 2),
    )


def _state(**over) -> dict:
    state = {
        "thread_id": "t-011-review", "client_id": "default", "file_path": "x.dxf",
        "project_name": "011-review", "currency": "INR", "rate_book_id": "IN-BASE-2026",
        "raw_inventory": _inv().model_dump(), "boq_draft": _boq().model_dump(),
        "excluded_element_ids": [], "overridden_element_ids": [],
        "unresolved_elements": [], "execution_log": [], "vram_peaks_mb": [],
        "skip_llm_audit": True, "retry_count": 2, "max_retries": 2,
        "validation_report": {"passed": False, "issues": []},
    }
    state.update(over)
    return state


def _alias() -> dict:
    return {
        "layer_pattern": "A-WALL", "category": "wall",
        "subtype": "brick_wall_200mm", "default_rate_code": "WALL-BRK-200",
    }


def _assert_log_head(out: dict, action: str) -> None:
    log = out["execution_log"]
    assert len(log) >= 2, log
    assert f"action={action}" in log[0]
    assert "reviewer=reviewer-1" in log[0]
    assert "notes=checked" in log[0]


# --- HIGH3: warnings rendered twice in the HITL drawer ---

def test_hitl_drawer_dedupes_inv_warnings() -> None:
    drawer = Path("static/hitl_drawer.js").read_text(encoding="utf-8")
    # raw_inventory.warnings + intake_warnings + warnings are the same list
    # propagated three ways; they must collapse to one render per warning.
    assert "const invWarnings = Array.from(new Set([" in drawer
    assert "].map(String)))" in drawer


# --- MINOR: badge classes for final_status values used by app.js badgeKey ---

def test_badge_css_defines_final_status_classes() -> None:
    app = Path("static/app.js").read_text(encoding="utf-8")
    assert "badgeKey" in app and "job.final_status" in app
    css = Path("static/styles.css").read_text(encoding="utf-8")
    for cls in ("badge-approved", "badge-rejected", "badge-failed"):
        assert re.search(rf"\.{cls}(?=[\s,{{])", css), cls


# --- MEDIUM (a): alias commit only after confirm_scale validation ---

def test_rejected_confirm_scale_ratio_writes_no_alias() -> None:
    state = _state(
        raw_inventory=_inv(scale=1e-9).model_dump(),
        human_decision={
            "action": "confirm_scale", "custom_scale_factor": 100.0,
            "reviewer": "reviewer-1", "notes": "checked",
            "layer_aliases": [_alias()],
        },
    )
    out = master_graph._run_human_approval_node(state)
    assert out["final_status"] == "failed"
    assert master_graph._route_after_human({**state, **out}) == master_graph.END
    assert state_store.get_alias_revision() == 0
    assert state_store.list_layer_aliases(client_id="default") == []
    _assert_log_head(out, "confirm_scale")
    assert "rejected out-of-range rescale" in out["execution_log"][-1]


def test_invalid_rescaled_inventory_writes_no_alias() -> None:
    inv = _inv()
    bad_el = inv.elements[0].model_copy(update={"quantity": math.inf})
    bad_inv = inv.model_copy(update={"elements": [bad_el, inv.elements[1]]})
    state = _state(
        human_decision={
            "action": "confirm_scale", "custom_scale_factor": 0.001,
            "reviewer": "reviewer-1", "notes": "checked",
            "layer_aliases": [_alias()],
        },
    )
    with patch.object(master_graph, "rescale_raw_inventory", return_value=bad_inv):
        out = master_graph._run_human_approval_node(state)
    assert out["final_status"] == "failed"
    assert state_store.get_alias_revision() == 0
    assert state_store.list_layer_aliases(client_id="default") == []
    _assert_log_head(out, "confirm_scale")
    assert "rejected invalid rescaled inventory" in out["execution_log"][-1]


def test_valid_confirm_scale_commits_alias_after_validation() -> None:
    state = _state(
        human_decision={
            "action": "confirm_scale", "custom_scale_factor": 0.001,
            "reviewer": "reviewer-1", "notes": "checked",
            "layer_aliases": [_alias()],
        },
    )
    out = master_graph._run_human_approval_node(state)
    assert out.get("final_status") != "failed"
    assert state_store.get_alias_revision() == 1
    aliases = state_store.list_layer_aliases(client_id="default")
    assert [a["layer_pattern"] for a in aliases] == ["A-WALL"]
    # (b) initial action/reviewer/notes entry survives the branch entry.
    _assert_log_head(out, "confirm_scale")
    assert "rescaled inventory" in out["execution_log"][-1]


# --- MEDIUM (b): execution_log append in override / approve branches ---

def test_override_items_log_appends_to_initial_entry() -> None:
    state = _state(
        human_decision={
            "action": "override_items", "override_boq": _boq().model_dump(),
            "excluded_element_ids": ["D-001"],
            "reviewer": "reviewer-1", "notes": "checked",
        },
    )
    with patch.object(master_graph, "record_corrections"):
        out = master_graph._run_human_approval_node(state)
    _assert_log_head(out, "override_items")
    assert "excluded 1 non-billable" in out["execution_log"][-1]


def test_approve_log_appends_to_initial_entry() -> None:
    state = _state(
        human_decision={
            "action": "approve", "excluded_element_ids": ["D-001"],
            "reviewer": "reviewer-1", "notes": "checked",
        },
    )
    out = master_graph._run_human_approval_node(state)
    _assert_log_head(out, "approve")
    assert "approve with exclusions applied" in out["execution_log"][-1]


# --- MEDIUM (c): approve+exclusions routes through validator ---

def test_approve_with_exclusions_revalidates_stripped_boq() -> None:
    state = _state(
        unresolved_elements=["D-001"],
        human_decision={
            "action": "approve", "excluded_element_ids": ["D-001"],
            "reviewer": "reviewer-1", "notes": "checked",
        },
    )
    out = master_graph._run_human_approval_node(state)
    boq = BOQEstimate.model_validate(out["boq_draft"])
    assert [i.element_id for i in boq.items] == ["W-001"]
    assert boq.grand_total == _boq(include_door=False).grand_total
    # Excluded unresolved id is cleared, stale report dropped, and routing
    # goes to the validator instead of straight to finalize.
    assert out["unresolved_elements"] == []
    assert out["validation_report"] == {}
    merged = {**state, **out}
    assert master_graph._route_after_human(merged) == "validator_node"

    validated = master_graph._run_validator_node(merged)
    assert validated["validation_report"]["passed"] is True, validated["validation_report"]
    assert validated["excluded_element_ids"] == ["D-001"]
    assert master_graph._route_after_validator({**merged, **validated}) == "finalize_node"


def test_approve_excluding_everything_fails_not_finalizes() -> None:
    state = _state(
        human_decision={
            "action": "approve", "excluded_element_ids": ["W-001", "D-001"],
            "reviewer": "reviewer-1", "notes": "checked",
            "layer_aliases": [_alias()],
        },
    )
    out = master_graph._run_human_approval_node(state)
    assert out["final_status"] == "failed"
    assert any("EMPTY_BOQ" in e for e in out["validation_errors"])
    assert master_graph._route_after_human({**state, **out}) == master_graph.END
    # A rejected approve commits no aliases either.
    assert state_store.get_alias_revision() == 0
    assert state_store.list_layer_aliases(client_id="default") == []
    _assert_log_head(out, "approve")


def test_plain_reapprove_after_exclusion_validation_finalizes() -> None:
    # Second HITL round: exclusions already in state, fresh (failing)
    # report present, decision carries no new exclusions. This must
    # finalize as the human override, not loop back through the validator.
    state = _state(
        boq_draft=_boq(include_door=False).model_dump(),
        excluded_element_ids=["D-001"],
        validation_report={"passed": False, "issues": [{"code": "X"}]},
        human_decision={"action": "approve", "reviewer": "reviewer-1", "notes": "checked"},
    )
    out = master_graph._run_human_approval_node(state)
    assert master_graph._route_after_human({**state, **out}) == "finalize_node"

    # But state exclusions with no fresh report (just applied / stale)
    # still route through the validator.
    stale = {**state, "validation_report": {}}
    assert master_graph._route_after_human(stale) == "validator_node"
    # And a decision carrying exclusions always re-validates.
    direct = {
        "human_decision": {"action": "approve", "excluded_element_ids": ["D-001"]},
        "excluded_element_ids": ["D-001"],
        "validation_report": {"passed": True, "issues": []},
    }
    assert master_graph._route_after_human(direct) == "validator_node"

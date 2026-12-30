"""Targeted CPU-only regression tests for real-world Indian GFC blueprint & Workbench UI fixes.

Covers:
  - rescale_raw_inventory math (m, linear-height wall m2, planar area m2, volume m3, nos/ls)
  - /resume-boq action="confirm_scale" rescaling & re-costing workflow (no stale 1.0 totals)
  - Non-billable annotation/drafting/furniture/*U* INSERT filtering preserving fixtures & aliases
  - HITL excluded_element_ids (Exclude Non-Billable) end-to-end validation & cache exclusion
  - _detect_pdf_units_strict ("milli meter", "milli-meter", "millimetre", "centi meter") & area rejection
  - _detect_pdf_scale_anchors multiline Scale ... 1:100
  - _compact_pdf_text_for_llm deduplication & bare-number removal while preserving long non-duplicate text
  - NO_ELEMENTS_REVIEW timeout-aware messages (PDF_LLM_TIMEOUT, OCR_SUBPROCESS_TIMEOUT)
  - approved_with_override persisted in jobs.final_status, exposed on GET /jobs, rendered in app.js
  - overlay_renderer PermissionError retry & fallback on Windows/OneDrive
"""

from __future__ import annotations

import json
import math
import sys
import time
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pytest
from fastapi.testclient import TestClient

import intake_chain
import master_graph
import overlay_renderer
import rates_db
import server
import state_store
import validator
from boq_agent import compute_boq_from_selections
from gpu_guard import gpu_guard
from schemas import (
    BOQEstimate,
    BOQLineSelection,
    ExtractedElement,
    HumanDecision,
    RawCADInventory,
    SemanticAuditResult,
)


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path]:
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    out_dir = tmp_path / "outputs"
    up_dir = tmp_path / "uploads"
    out_dir.mkdir(parents=True, exist_ok=True)
    up_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    monkeypatch.setenv("UPLOADS_DIR", str(up_dir))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    rates_db.init_rates_db()
    state_store.init_state_store(state_db)
    return state_db, ckpt_db, out_dir, up_dir


def test_rescale_raw_inventory_dimensional_math() -> None:
    inv = RawCADInventory(
        file_path="unscaled_mm.dxf",
        drawing_type="dxf",
        units_detected="unknown",
        scale_factor_to_m=1.0,
        scale_verified=False,
        scale_source="header",
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="WALL",
                quantity=15867189.19,
                unit="m2",
                gross_area_m2=15867189.19,
                opening_deduction_m2=224.02,
                net_area_m2=15866965.17,
                dimensions_note="L=5289063.06m x H=3.00m | gross=15867189.19m2, ded=224.02m2, net=15866965.17m2",
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="RM-001",
                category="room",
                subtype="vitrified_tile_flooring",
                layer="POLYGONIZED-WALLS",
                quantity=329615939.76,
                unit="m2",
                gross_area_m2=329615939.76,
                net_area_m2=329615939.76,
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="SLB-001",
                category="slab",
                subtype="rcc_slab",
                layer="SLAB",
                quantity=125000000.0,
                unit="m3",
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="LN-001",
                category="other",
                subtype="skirting",
                layer="SKIRT",
                quantity=12000.0,
                unit="m",
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                layer="_DOOR - A",
                quantity=14.0,
                unit="nos",
                width_m=0.9,
                height_m=2.1,
                source="dxf_vector",
            ),
        ],
    )

    out = intake_chain.rescale_raw_inventory(inv, custom_scale_factor=0.001, reviewer="qs-user")
    assert out.units_detected == "mm"
    assert out.scale_factor_to_m == 0.001
    assert out.scale_verified is True
    assert out.scale_source == "human_override:qs-user"
    assert any("SCALE_CONFIRMED_BY_HUMAN" in w for w in out.warnings)

    by_id = {e.element_id: e for e in out.elements}
    # Linear x fixed 3m height wall scales by ratio (0.001), opening deduction remains in m2.
    assert math.isclose(by_id["W-001"].quantity, 15867.19, abs_tol=0.01)
    assert math.isclose(by_id["W-001"].gross_area_m2, 15867.19, abs_tol=0.01)
    assert math.isclose(by_id["W-001"].opening_deduction_m2, 224.02, abs_tol=0.01)
    assert math.isclose(by_id["W-001"].net_area_m2, 15643.17, abs_tol=0.01)
    assert "L=5289.06m" in by_id["W-001"].dimensions_note
    # Planar 2D room area scales by ratio^2 (1e-6).
    assert math.isclose(by_id["RM-001"].quantity, 329.62, abs_tol=0.01)
    # Volume scales by ratio^3 (1e-9).
    assert math.isclose(by_id["SLB-001"].quantity, 0.125, abs_tol=0.001)
    # Linear scales by ratio (0.001).
    assert math.isclose(by_id["LN-001"].quantity, 12.0, abs_tol=0.01)
    # Door count and already-metric dims remain unchanged.
    assert by_id["D-001"].quantity == 14.0
    assert by_id["D-001"].width_m == 0.9
    assert by_id["D-001"].height_m == 2.1

    # Validation requires custom_scale_factor or unit_override on confirm_scale
    with pytest.raises(ValueError, match="custom_scale_factor"):
        HumanDecision(action="confirm_scale")


def test_non_billable_inserts_filtered_preserving_fixtures_and_aliases(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    for bn in ("_BED QUEEN", "_GYM 01", "*U23", "A1 NVA Title-MM", "_SINK SMALL", "NOTES", "CUSTOM_BLK"):
        b = doc.blocks.new(bn)
        b.add_line((0, 0), (1, 0))
    msp = doc.modelspace()
    msp.add_blockref("_BED QUEEN", (0, 0), dxfattribs={"layer": "_FURNITURE - A"})
    msp.add_blockref("_GYM 01", (1, 0), dxfattribs={"layer": "_FURNITURE - A"})
    msp.add_blockref("*U23", (2, 0), dxfattribs={"layer": "_TOILET - FIXTURES - A"})
    msp.add_blockref("A1 NVA Title-MM", (3, 0), dxfattribs={"layer": "_Wall-Sect-A"})
    msp.add_blockref("NOTES", (4, 0), dxfattribs={"layer": "AR-ELE HATCH"})
    msp.add_blockref("CUSTOM_BLK", (5, 0), dxfattribs={"layer": "DIM"})
    # Real fixture on furniture layer MUST be preserved
    msp.add_blockref("_SINK SMALL", (6, 0), dxfattribs={"layer": "_KITCHEN - FURN - A"})
    # Wall hatch layer must NOT be treated as wall geometry
    msp.add_line((0, 10), (5, 10), dxfattribs={"layer": "wall-hatch 100"})
    fp = tmp_path / "noisy_inserts.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    assert len(parsed["cpu_elements"]) == 1
    assert parsed["cpu_elements"][0]["category"] == "fixture"
    assert parsed["cpu_elements"][0]["subtype"] == "kitchen_sink_ss"
    # 5 INSERTs hit the INSERT non-billable skip counter; NOTES@AR-ELE HATCH is dropped earlier by _EXCLUDED_GEOM_TOKENS ("HATCH")
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 5" in w for w in parsed["warnings"])


def test_confirm_scale_and_exclude_non_billable_lifecycle(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db, _ckpt_db, _out_dir, _up_dir = _isolate(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH

    unscaled_inv = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="unknown",
        scale_factor_to_m=1.0,
        scale_verified=False,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="WALL",
                quantity=10000.0,
                unit="m2",
                gross_area_m2=10000.0,
                net_area_m2=10000.0,
                dimensions_note="L=3333.33m x H=3.00m | gross=10000.00m2, ded=0.00m2, net=10000.00m2",
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="RM-001",
                category="room",
                subtype="vitrified_tile_flooring",
                layer="POLYGONIZED-WALLS",
                quantity=50000000.0,
                unit="m2",
                gross_area_m2=50000000.0,
                net_area_m2=50000000.0,
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="OTH-001",
                category="other",
                subtype="accc_unit",
                layer="AC UNITS",
                quantity=2.0,
                unit="nos",
                source="dxf_vector",
            ),
        ],
    )

    def fake_intake(state):
        return {
            "raw_inventory": unscaled_inv.model_copy(update={"file_path": state["file_path"]}).model_dump(),
            "execution_log": ["fake_intake"],
        }

    def fake_estimator(state):
        cur_inv = RawCADInventory.model_validate(state["raw_inventory"])
        sels = [
            BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=cur_inv.elements[0].quantity, unit="m2"),
            BOQLineSelection(element_id="RM-001", rate_code="FLR-TILE-600", quantity=cur_inv.elements[1].quantity, unit="m2"),
            BOQLineSelection(element_id="OTH-001", rate_code="UNRESOLVED", quantity=2.0, unit="nos", unresolved=True),
        ]
        boq, unresolved, hints = compute_boq_from_selections(
            sels, cur_inv, project_name=state["project_name"], rate_book_id=state["rate_book_id"]
        )
        return {
            "boq_draft": boq.model_dump(),
            "unresolved_elements": unresolved,
            "catalog_miss_hints": hints,
            "partitions": [{"partition_id": "P-001", "trade": "mixed", "zone": "ALL", "element_ids": ["W-001", "RM-001", "OTH-001"], "element_count": 3}],
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "agent_fallback_used": False,
            "execution_log": ["fake_estimator"],
        }

    try:
        gpu_guard.jobs.clear()
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
            patch.object(
                validator,
                "run_llm_semantic_audit",
                return_value=SemanticAuditResult(audit_passed=True, summary="ok", issues=[]),
            ),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                dxf_bytes = Path("samples/case_01_studio.dxf").read_bytes()
                up = client.post(
                    "/generate-boq/upload",
                    data={"project_name": "Scale + Exclude", "rate_book_id": "IN-BASE-2026", "wait": "true"},
                    files={"file": ("unscaled.dxf", dxf_bytes, "application/octet-stream")},
                )
                assert up.status_code == 200
                p1 = up.json()
                assert p1["status"] == "interrupted"
                tid = p1["thread_id"]
                assert "SCALE_UNKNOWN_REVIEW" in {i["code"] for i in p1["validation_report"]["issues"]}

                # 1. Confirm scale 0.001 -> rescales RM-001 to 50.0 m2 and W-001 to 10.0 m2, then pauses on CATALOG_MISS_REVIEW only
                r_scale = client.post(
                    "/resume-boq",
                    json={
                        "thread_id": tid,
                        "wait": True,
                        "decision": {
                            "action": "confirm_scale",
                            "custom_scale_factor": 0.001,
                            "reviewer": "qs-lead",
                            "notes": "Confirmed mm",
                        },
                    },
                )
                assert r_scale.status_code == 200, r_scale.text
                p2 = r_scale.json()
                assert p2["status"] == "interrupted"
                items_by_el = {it["element_id"]: it for it in p2["boq_draft"]["items"]}
                assert math.isclose(items_by_el["W-001"]["quantity"], 10.0, abs_tol=0.01)
                assert math.isclose(items_by_el["RM-001"]["quantity"], 50.0, abs_tol=0.01)
                codes2 = {i["code"] for i in p2["validation_report"]["issues"]}
                assert "SCALE_UNKNOWN_REVIEW" not in codes2
                assert "CATALOG_MISS_REVIEW" in codes2

                # 2. Exclude OTH-001 as non-billable and finish cleanly
                rescaled_inv = RawCADInventory.model_validate(p2["raw_inventory"])
                override_boq, _, _ = compute_boq_from_selections(
                    [
                        BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=10.0, unit="m2"),
                        BOQLineSelection(element_id="RM-001", rate_code="FLR-TILE-600", quantity=50.0, unit="m2"),
                    ],
                    rescaled_inv.model_copy(update={"elements": [e for e in rescaled_inv.elements if e.element_id != "OTH-001"]}),
                    project_name="Scale + Exclude",
                    rate_book_id="IN-BASE-2026",
                )
                r_excl = client.post(
                    "/resume-boq",
                    json={
                        "thread_id": tid,
                        "wait": True,
                        "decision": {
                            "action": "override_items",
                            "reviewer": "qs-lead",
                            "notes": "Dropped AC unit non-civil item",
                            "override_boq": override_boq.model_dump(),
                            "excluded_element_ids": ["OTH-001"],
                        },
                    },
                )
                assert r_excl.status_code == 200, r_excl.text
                done = r_excl.json()
                assert done["status"] == "completed"
                assert done["final_status"] == "approved_with_override"
                assert any(i["code"] == "HITL_EXCLUDED_NON_BILLABLE" for i in done["validation_report"]["issues"])

                # Excluded + override run MUST NOT be cached
                with state_store._connect(state_db) as conn:
                    assert conn.execute("SELECT COUNT(*) FROM run_cache").fetchone()[0] == 0

                # GET /jobs returns final_status for left-hand queue badge parity
                jobs = client.get("/jobs?limit=10").json()["jobs"]
                matching = [j for j in jobs if j["job_id"] == done["job_id"]]
                assert len(matching) == 1
                assert matching[0]["final_status"] == "approved_with_override"
    finally:
        master_graph._MASTER_GRAPH = old_graph


@pytest.mark.parametrize(
    "text, expected",
    [
        ("All dimensions are in milli meter unless noted", "mm"),
        ("All dimensions are in milli-meter", "mm"),
        ("All dimensions in millimetre", "mm"),
        ("All dimensions in centi meter", "cm"),
        ("All dimensions in centi-meter", "cm"),
        ("All dimensions in centimetre", "cm"),
        ("AREA 45 M2", "unknown"),
        ("45 m²", "unknown"),
        ("Room M2", "unknown"),
    ],
)
def test_pdf_units_spaced_hyphen_and_area_rejection(text: str, expected: str) -> None:
    assert intake_chain._detect_pdf_units_strict(text) == expected


def test_pdf_scale_anchor_multiline_and_compaction() -> None:
    sample = (
        "Scale\nDate\n1:100\n"
        "3850\n2250\n|\n-\n"
        "O.T.S\nO.T.S\nOPEN TERRACE\nOPEN TERRACE\n"
        "Schedule Of Joinery\nD1 Flush Door 900 X 2100\n"
    )
    anchors = intake_chain._detect_pdf_scale_anchors(sample, [])
    assert any(a.source == "pdf_scale_bar" and math.isclose(a.ratio_to_m, 0.035278, abs_tol=1e-5) for a in anchors)

    comp = intake_chain._compact_pdf_text_for_llm(sample, 8000)
    assert "3850" not in comp
    assert "2250" not in comp
    assert "O.T.S (x2)" in comp
    assert "OPEN TERRACE (x2)" in comp
    assert "Schedule Of Joinery" in comp

    # Long non-duplicate text stays untouched
    long_text = "UNITS: MM\n" + ("A" * 6000)
    assert len(intake_chain._compact_pdf_text_for_llm(long_text, 8000)) == len(long_text)


def test_no_elements_review_timeout_messages_and_ui_contracts() -> None:
    empty_boq = BOQEstimate(
        project_name="Timeout",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_amount=0.0,
        tax_amount=0.0,
        grand_total=0.0,
    )
    inv_llm = RawCADInventory(
        file_path="p.pdf",
        drawing_type="pdf_vector",
        units_detected="mm",
        elements=[],
        warnings=["PDF_LLM_TIMEOUT: Ollama structured intake exceeded 120s wall-clock timeout"],
    )
    ok1, iss1, _, _ = validator.run_deterministic_validation(inv_llm, empty_boq)
    assert ok1 is False
    msg1 = [i.message for i in iss1 if i.code == "NO_ELEMENTS_REVIEW"][0]
    assert "PDF_LLM_TIMEOUT" in msg1
    assert "blank/cover/annotation-only" not in msg1

    inv_ocr = RawCADInventory(
        file_path="p.pdf",
        drawing_type="pdf_raster",
        units_detected="m",
        elements=[],
        warnings=["OCR_SUBPROCESS_TIMEOUT: PaddleOCR child exceeded 90s"],
    )
    ok2, iss2, _, _ = validator.run_deterministic_validation(inv_ocr, empty_boq)
    assert ok2 is False
    msg2 = [i.message for i in iss2 if i.code == "NO_ELEMENTS_REVIEW"][0]
    assert "OCR_SUBPROCESS_TIMEOUT" in msg2
    assert "blank/cover/annotation-only" not in msg2

    # UI static contract checks
    drawer_js = Path("static/hitl_drawer.js").read_text(encoding="utf-8")
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    assert "PDF_LLM_TIMEOUT" in drawer_js
    assert "OCR_SUBPROCESS_TIMEOUT" in drawer_js
    assert "Exclude (Non-Billable)" in drawer_js
    assert 'action: "confirm_scale"' in drawer_js
    assert "excluded_element_ids" in drawer_js
    assert "APPROVED WITH OVERRIDE" in app_js
    assert "approved_with_override" in app_js
    assert "torch" not in sys.modules


def test_overlay_renderer_retries_on_permission_error(tmp_path: Path) -> None:
    boq = BOQEstimate(
        project_name="Retry",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_amount=0.0,
        tax_amount=0.0,
        grand_total=0.0,
    )
    calls = {"n": 0}
    real_replace = overlay_renderer.os.replace

    def flaky_replace(src, dst):
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("[WinError 5] Access is denied")
        return real_replace(src, dst)

    with (
        patch.object(overlay_renderer.os, "replace", side_effect=flaky_replace),
        patch.object(overlay_renderer.time, "sleep", return_value=None),
    ):
        svg_path = overlay_renderer.render_traceability_overlay(
            file_path=tmp_path / "missing.dxf",
            inventory=None,
            boq=boq,
            out_dir=tmp_path,
            thread_id="perm_retry",
        )
    assert calls["n"] == 3
    assert svg_path.exists()
    assert svg_path.read_text(encoding="utf-8").startswith("<svg")

    # Persistent PermissionError falls back cleanly to direct write
    with (
        patch.object(overlay_renderer.os, "replace", side_effect=PermissionError("[WinError 5] Access is denied")),
        patch.object(overlay_renderer.time, "sleep", return_value=None),
    ):
        svg_path2 = overlay_renderer.render_traceability_overlay(
            file_path=tmp_path / "missing.dxf",
            inventory=None,
            boq=boq,
            out_dir=tmp_path,
            thread_id="perm_fallback",
        )
    assert svg_path2.exists()
    assert svg_path2.read_text(encoding="utf-8").startswith("<svg")

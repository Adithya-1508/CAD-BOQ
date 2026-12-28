"""Feature 003 tests: formula-live 4-tab .xlsx export, .svg overlays, and /artifacts endpoint."""

from __future__ import annotations

import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

import master_graph
import server
import state_store
from boq_agent import compute_boq_from_selections
from export_xlsx import INR_FMT, build_boq_workbook
from overlay_renderer import TRADE_COLORS, render_traceability_overlay
from rates_db import init_rates_db
from schemas import BOQEstimate, BOQLineSelection, ExtractedElement, RawCADInventory


def _sample_inventory() -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        scale_verified=True,
        scale_source="header",
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
                gross_area_m2=60.0,
                opening_deduction_m2=3.33,
                net_area_m2=56.67,
                dimensions_note="L=20.00m x H=3.00m",
            ),
            ExtractedElement(
                element_id="RM-001",
                category="room",
                subtype="vitrified_tile_flooring",
                layer="A-ROOM",
                quantity=24.0,
                unit="m2",
                gross_area_m2=24.0,
                net_area_m2=24.0,
            ),
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                layer="A-DOOR",
                quantity=1.0,
                unit="nos",
            ),
        ],
    )


def _sample_selections() -> list[BOQLineSelection]:
    return [
        BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=60.0, unit="m2"),
        BOQLineSelection(element_id="RM-001", rate_code="FLR-TILE-600", quantity=24.0, unit="m2"),
        BOQLineSelection(element_id="D-001", rate_code="DOOR-FLS-900", quantity=1.0, unit="nos"),
    ]


def test_xlsx_four_tabs_flat_mode_formulas_and_editable_cells(tmp_path: Path) -> None:
    init_rates_db()
    inv = _sample_inventory()
    boq, unresolved, _hints = compute_boq_from_selections(
        _sample_selections(),
        inv,
        project_name="Flat Mode Studio",
        rate_book_id="IN-BASE-2026",
        expand_assemblies=False,
        enable_wastage=False,
    )
    assert not unresolved

    xlsx_path = tmp_path / "flat_boq.xlsx"
    build_boq_workbook(
        boq=boq,
        inventory=inv,
        validation_report={"passed": True, "audit_summary": "OK", "issues": []},
        human_decision=None,
        agent_todos=[{"content": "Verify rates", "status": "completed"}],
        execution_log=["step 1"],
        file_sha256="abcdef1234567890",
        retry_count=0,
        out_path=xlsx_path,
        thread_id="flat-1",
    )
    assert xlsx_path.exists()

    wb = load_workbook(xlsx_path, data_only=False)
    assert wb.sheetnames == [
        "Executive Summary",
        "Detailed BOQ",
        "Assumptions & Deductions",
        "Audit Trail",
    ]

    ws_exec = wb["Executive Summary"]
    # Editable parameter input cells in flat mode
    assert isinstance(ws_exec["B8"].value, (int, float))
    assert ws_exec["B8"].value == pytest.approx(0.05)
    assert isinstance(ws_exec["B9"].value, (int, float))
    assert ws_exec["B9"].value == pytest.approx(0.18)
    for cell_ref in ("B12", "B13", "B14", "B15"):
        assert isinstance(ws_exec[cell_ref].value, str) and ws_exec[cell_ref].value.startswith("=")
        assert ws_exec[cell_ref].number_format == INR_FMT
    assert str(ws_exec["B19"].value).startswith("=SUMIF(")

    ws_det = wb["Detailed BOQ"]
    for r in range(2, 2 + len(boq.items)):
        assert str(ws_det.cell(r, 9).value).startswith("=ROUND(")  # Billable Qty
        assert str(ws_det.cell(r, 11).value).startswith("=ROUND(")  # Total (INR)
        assert str(ws_det.cell(r, 12).value) == "='Executive Summary'!$B$9"
        assert str(ws_det.cell(r, 13).value).startswith("=ROUND(")  # Line GST (INR)
        assert ws_det.cell(r, 10).number_format == INR_FMT
        assert ws_det.cell(r, 11).number_format == INR_FMT

    sub_r = 2 + len(boq.items)
    assert str(ws_det.cell(sub_r, 11).value).startswith("=SUM(")
    assert str(ws_det.cell(sub_r + 1, 11).value).startswith("=ROUND(")
    assert str(ws_det.cell(sub_r + 2, 11).value).startswith("=ROUND(")
    assert str(ws_det.cell(sub_r + 3, 11).value).startswith("=ROUND(")

    ws_assump = wb["Assumptions & Deductions"]
    assump_vals = [row[1] for row in ws_assump.iter_rows(values_only=True)]
    assert "W-001" in assump_vals
    assert "deduction_policy" in assump_vals


def test_xlsx_category_slab_mode_editable_line_gst_and_sum_rollup(tmp_path: Path) -> None:
    init_rates_db()
    inv = _sample_inventory()
    boq, unresolved, _hints = compute_boq_from_selections(
        _sample_selections(),
        inv,
        project_name="Mumbai Slab Studio",
        rate_book_id="IN-MUM-PREM-2026",
        expand_assemblies=False,
        enable_wastage=True,
    )
    assert not unresolved
    assert boq.gst_mode == "category_slab"

    xlsx_path = tmp_path / "slab_boq.xlsx"
    build_boq_workbook(
        boq=boq,
        inventory=inv,
        validation_report={"passed": True, "audit_summary": "OK", "issues": []},
        human_decision=None,
        agent_todos=[],
        execution_log=[],
        out_path=xlsx_path,
        thread_id="slab-1",
    )
    wb = load_workbook(xlsx_path, data_only=False)
    ws_exec = wb["Executive Summary"]
    # Effective GST % is formula-driven in category_slab mode
    assert str(ws_exec["B9"].value).startswith("=IF(")

    ws_det = wb["Detailed BOQ"]
    line_gst_rates = []
    for r in range(2, 2 + len(boq.items)):
        cell_val = ws_det.cell(r, 12).value
        assert isinstance(cell_val, (int, float))
        line_gst_rates.append(round(float(cell_val), 2))
    # Mumbai premium uses 18% walls and 28% vitrified tiles
    assert 0.18 in line_gst_rates
    assert 0.28 in line_gst_rates

    sub_r = 2 + len(boq.items)
    assert str(ws_det.cell(sub_r + 2, 11).value).startswith("=SUM(M2:")


def test_svg_overlay_dxf_pdf_and_hitl_empty_draft(tmp_path: Path) -> None:
    init_rates_db()
    inv = _sample_inventory()
    boq, _, _ = compute_boq_from_selections(
        _sample_selections(),
        inv,
        project_name="Overlay Test Studio",
        rate_book_id="IN-BASE-2026",
    )

    dxf_svg = render_traceability_overlay(
        file_path="samples/case_01_studio.dxf",
        inventory=inv,
        boq=boq,
        out_dir=tmp_path,
        thread_id="ov-dxf",
    )
    dxf_text = dxf_svg.read_text(encoding="utf-8")
    root_dxf = ET.fromstring(dxf_text)
    assert root_dxf.tag.endswith("svg")
    assert "BOQ-001" in dxf_text
    assert "W-001" in dxf_text
    assert TRADE_COLORS["wall"] in dxf_text
    # Dark blueprint theme panels (#0f172a fill, #334155 border, #e2e8f0 text)
    assert 'fill="#0f172a" fill-opacity="0.96" stroke="#334155"' in dxf_text
    assert 'fill="#e2e8f0"' in dxf_text

    pdf_svg = render_traceability_overlay(
        file_path="samples/case_04_scanned_plan.pdf",
        inventory=inv,
        boq=boq,
        out_dir=tmp_path,
        thread_id="ov-pdf",
    )
    pdf_text = pdf_svg.read_text(encoding="utf-8")
    root_pdf = ET.fromstring(pdf_text)
    assert root_pdf.tag.endswith("svg")
    assert "PDF Sheet:" in pdf_text
    assert 'href="data:image/png;base64,' in pdf_text
    assert 'fill="#0f172a" fill-opacity="0.96" stroke="#334155"' in pdf_text
    assert "BOQ-001" in pdf_text
    assert TRADE_COLORS["door"] in pdf_text

    empty_boq = BOQEstimate(
        project_name="Empty HITL",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_pct=5.0,
        contingency_amount=0.0,
        tax_pct=18.0,
        tax_amount=0.0,
        grand_total=0.0,
    )
    empty_inv = RawCADInventory(
        file_path="samples/case_05_corrupted_edge.pdf",
        drawing_type="pdf_vector",
        units_detected="unknown",
        warnings=["Scale missing on sheet"],
    )
    hitl_svg = render_traceability_overlay(
        file_path="samples/case_05_corrupted_edge.pdf",
        inventory=empty_inv,
        boq=empty_boq,
        out_dir=tmp_path,
        thread_id="ov-hitl",
    )
    hitl_text = hitl_svg.read_text(encoding="utf-8")
    ET.fromstring(hitl_text)
    assert "HITL REVIEW REQUIRED" in hitl_text
    assert "Scale missing on sheet" in hitl_text
    assert "torch" not in sys.modules


def test_hitl_pause_svg_and_artifact_endpoint_traversal_guard(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    state_store.init_state_store(state_db)

    inv = _sample_inventory()
    inv_unknown = inv.model_copy(update={"units_detected": "unknown"})
    boq, _, _ = compute_boq_from_selections(
        _sample_selections(),
        inv,
        project_name="Overlay Test Studio",
        rate_book_id="IN-BASE-2026",
    )
    old_graph = master_graph._MASTER_GRAPH

    def fake_intake(_state):
        return {"raw_inventory": inv_unknown.model_dump(), "execution_log": ["unknown"]}

    def fake_estimator(_state):
        return {
            "boq_draft": boq.model_dump(),
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": ["mock"],
        }

    try:
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                r = client.post(
                    "/generate-boq",
                    json={
                        "file_path": "samples/case_05_corrupted_edge.pdf",
                        "project_name": "Artifact Endpoint Test",
                        "skip_llm_audit": True,
                        "wait": True,
                    },
                )
                assert r.status_code == 200, r.text
                body = r.json()
                assert body["status"] == "interrupted"
                tid = body["thread_id"]
                assert Path(body["overlay_artifacts"]["svg"]).exists()

                svg_resp = client.get(f"/artifacts/{tid}/svg")
                assert svg_resp.status_code == 200
                assert "image/svg+xml" in svg_resp.headers["content-type"]
                ET.fromstring(svg_resp.text)

                assert client.get("/artifacts/bad!thread/svg").status_code == 400
                assert client.get("/artifacts/..evil/svg").status_code == 400
                assert client.get(f"/artifacts/{tid}/pdf").status_code == 400
                assert client.get("/artifacts/nonexistent_tid/svg").status_code == 404
    finally:
        master_graph._MASTER_GRAPH = old_graph

"""Feature 008 tests: real-world CAD/PDF parser fixes, OCR subprocess isolation,
partitioned REPAIR-R* retries, HITL unit overrides, provisional rates & SVG payload cap.

All tests are strictly CPU-only, zero-network, and never import torch.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pymupdf
import pytest
from fastapi.testclient import TestClient

import boq_agent
import intake_chain
import master_graph
import overlay_renderer
import rates_db
import server
import state_store
from schemas import (
    BOQEstimate,
    BOQLineItem,
    BOQLineSelection,
    ExtractedElement,
    HumanDecision,
    IntakeRequest,
    RawCADInventory,
)
from validator import run_deterministic_validation


# ---------------------------------------------------------------------------
# 1. Subprocess-isolated PaddleOCR contract
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "mock_behavior, expected_lines, expected_warn_token",
    [
        (
            subprocess.CompletedProcess(args=["ocr_worker"], returncode=1, stdout="", stderr="segfault"),
            [],
            "OCR_SUBPROCESS_CRASHED",
        ),
        (
            subprocess.TimeoutExpired(cmd=["ocr_worker"], timeout=90),
            [],
            "OCR_SUBPROCESS_TIMEOUT",
        ),
        (
            subprocess.CompletedProcess(args=["ocr_worker"], returncode=0, stdout="not-json", stderr=""),
            [],
            "OCR_SUBPROCESS_CRASHED",
        ),
        (
            subprocess.CompletedProcess(
                args=["ocr_worker"],
                returncode=0,
                stdout=json.dumps({"lines": ["SCALE 1:100"], "warnings": []}),
                stderr="",
            ),
            ["SCALE 1:100"],
            None,
        ),
    ],
)
def test_ocr_subprocess_isolation_contract(
    tmp_path: Path,
    mock_behavior: object,
    expected_lines: list[str],
    expected_warn_token: str | None,
) -> None:
    fake_img = tmp_path / "sheet.png"
    fake_img.write_bytes(b"PNG")

    kwargs = {"side_effect": mock_behavior} if isinstance(mock_behavior, Exception) else {"return_value": mock_behavior}
    with patch("intake_chain.subprocess.run", **kwargs):
        lines = intake_chain._run_tiled_paddleocr_cpu([str(fake_img)], tile_enabled=True)

    assert lines == expected_lines
    if expected_warn_token is not None:
        assert any(expected_warn_token in w for w in intake_chain._LAST_OCR_WARNINGS)
    else:
        assert intake_chain._LAST_OCR_WARNINGS == []

    # When raster OCR crashes/times out, run_sequential_vision_and_ocr escalates cleanly.
    if expected_warn_token in {"OCR_SUBPROCESS_CRASHED", "OCR_SUBPROCESS_TIMEOUT"}:
        with patch("intake_chain.subprocess.run", **kwargs):
            out = intake_chain.run_sequential_vision_and_ocr(
                {
                    "drawing_type": "pdf_raster",
                    "rendered_images": [str(fake_img)],
                    "raster_page_indices": [0],
                    "run_vision": True,
                    "units_detected": "m",
                    "scale_verified": True,
                    "scale_source": "header",
                    "warnings": [],
                }
            )
        assert out["units_detected"] == "unknown"
        assert out["scale_verified"] is False
        assert out["scale_source"] == "ocr_failed"
        assert any(expected_warn_token in w for w in out["warnings"])


# ---------------------------------------------------------------------------
# 2. PDF text budget, SCALE 1:N & strict metric unit detection
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text, expected_unit",
    [
        ("Room M2", "unknown"),
        ("Grade M20 concrete mix", "unknown"),
        ("UNITS: METERS", "m"),
        ("ALL DIMENSIONS IN MM", "mm"),
        ("Brick wall area: 60 m2", "unknown"),
        ("SCALE 1:100 — UNSCALED", "unknown"),
    ],
)
def test_strict_pdf_unit_detection_vectors(text: str, expected_unit: str) -> None:
    assert intake_chain._detect_pdf_units_strict(text) == expected_unit


def test_pdf_text_budget_5055_and_scale_1_100(tmp_path: Path) -> None:
    pdf_path = tmp_path / "brickwork_2pages.pdf"
    doc = pymupdf.open()
    p1 = doc.new_page()
    line1 = "Wall spec brickwork schedule item A1234567890.\n"
    p1_text = "UNITS: METERS\nSCALE 1:100\n" + (line1 * 55)
    p1.insert_textbox(pymupdf.Rect(30, 30, 565, 810), p1_text, fontsize=8)
    p2 = doc.new_page()
    p2_text = "Page 2 continuation schedule detail B123456.\n" * 55
    p2.insert_textbox(pymupdf.Rect(30, 30, 565, 810), p2_text, fontsize=8)
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=False, pdf_text_char_budget=8000)
    assert len(parsed["pdf_text"]) >= 4500
    assert parsed["units_detected"] == "m"
    assert parsed["scale_verified"] is True
    assert parsed["scale_source"] == "pdf_scale_annotation"
    assert math.isclose(parsed["scale_factor_to_m"], round((0.0254 / 72.0) * 100, 6), abs_tol=1e-6)
    assert not any("PDF_TEXT_BUDGET_CAPPED" in w for w in parsed["warnings"])


# ---------------------------------------------------------------------------
# 3. DIMENSION parsing, DIMLFAC & median consensus scale verification
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw_text, default_ratio, expected_m",
    [
        ("10'-6\"", 1.0, 3.2004),
        ("50'-0\"", 1.0, 15.24),
        ("10'-6 1/2\"", 1.0, 3.2131),
        ("12,500 mm", 1.0, 12.5),
        ("6000mm", 1.0, 6.0),
        ("4.5 m", 1.0, 4.5),
        ("2 x 3000mm", 1.0, None),
        ("4x900mm", 1.0, None),
        ("Wall2=bldWALL", 0.0254, None),
        ("iWALL2=iWALL1", 0.0254, None),
        ("bldWALL=6\"", 0.0254, None),
        ("<>", 1.0, None),
        (r"\A1;3,600 mm", 1.0, 3.6),
    ],
)
def test_parse_dim_text_to_meters_vectors(
    raw_text: str, default_ratio: float, expected_m: float | None
) -> None:
    got = intake_chain._parse_dim_text_to_meters(raw_text, default_ratio)
    if expected_m is None:
        assert got is None
    else:
        assert got is not None
        assert math.isclose(got, expected_m, abs_tol=1e-4)


def test_verify_dxf_scale_dimlfac_and_consensus_median() -> None:
    # 1. DIMLFAC=0.5: raw span 20.0 -> geom_span 10.0; text "10 m" -> ratio 1.0 (matches meters).
    doc_lfac = ezdxf.new("R2010")
    doc_lfac.header["$INSUNITS"] = 6
    doc_lfac.header["$DIMLFAC"] = 0.5
    msp_l = doc_lfac.modelspace()
    msp_l.add_linear_dim(base=(0, 2), p1=(0, 0), p2=(20, 0), text="10 m").render()
    units, ratio, verified, src, _, _ = intake_chain._verify_dxf_scale(msp_l, "m", 1.0, doc=doc_lfac)
    assert (units, ratio, verified) == ("m", 1.0, True)
    assert src == "header"

    # 2. 4-of-5 consensus inliers (80% >= 60%) ignore 1 outlier.
    doc_ok = ezdxf.new("R2010")
    doc_ok.header["$INSUNITS"] = 1  # in (0.0254)
    msp_ok = doc_ok.modelspace()
    for i in range(4):
        msp_ok.add_linear_dim(base=(0, 2 + i), p1=(0, 0), p2=(120, 0), text="10'-0\"").render()
    msp_ok.add_linear_dim(base=(0, 10), p1=(0, 0), p2=(120, 0), text="40 m").render()  # outlier
    units_ok, ratio_ok, ver_ok, _, _, warns_ok = intake_chain._verify_dxf_scale(msp_ok, "in", 0.0254, doc=doc_ok)
    assert ver_ok is True
    assert units_ok == "in"
    assert math.isclose(ratio_ok, 0.0254, abs_tol=1e-5)
    assert any("SCALE_DIM_OUTLIERS_IGNORED" in w for w in warns_ok)

    # 3. 2-of-4 split (50% < 60%) triggers SCALE_CONFLICT.
    doc_bad = ezdxf.new("R2010")
    doc_bad.header["$INSUNITS"] = 6
    msp_bad = doc_bad.modelspace()
    for i in range(2):
        msp_bad.add_linear_dim(base=(0, i), p1=(0, 0), p2=(1000, 0), text="1000 mm").render()
    for i in range(2):
        msp_bad.add_linear_dim(base=(0, 5 + i), p1=(0, 0), p2=(10, 0), text="10 m").render()
    units_bad, _, ver_bad, src_bad, _, warns_bad = intake_chain._verify_dxf_scale(msp_bad, "m", 1.0, doc=doc_bad)
    assert (units_bad, ver_bad, src_bad) == ("unknown", False, "conflict")
    assert any("SCALE_CONFLICT" in w for w in warns_bad)

    # 4. *ADSK_CONSTRAINTS layer dimensions skipped (locked C2).
    doc_c2 = ezdxf.new("R2010")
    doc_c2.header["$INSUNITS"] = 6
    doc_c2.layers.add("*ADSK_CONSTRAINTS")
    msp_c2 = doc_c2.modelspace()
    msp_c2.add_linear_dim(
        base=(0, 2), p1=(0, 0), p2=(10, 0), text="500 m", dxfattribs={"layer": "*ADSK_CONSTRAINTS"}
    ).render()
    u_c2, r_c2, v_c2, _, _, _ = intake_chain._verify_dxf_scale(msp_c2, "m", 1.0, doc=doc_c2)
    assert (u_c2, r_c2, v_c2) == ("m", 1.0, True)


# ---------------------------------------------------------------------------
# 4. Double-line wall collapse, MRR prism, ARC/bulge & multilingual layers
# ---------------------------------------------------------------------------


def test_double_line_wall_collapse_and_mrr_and_curves() -> None:
    # 5.0m double-line pair at 0.20m separation -> single 5.0m centerline.
    segs_pair = [
        ((0.0, 0.0), (5.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((0.0, 0.20), (5.0, 0.20), "brick_wall_200mm", "A-WALL"),
    ]
    merged, pairs, saved = intake_chain._collapse_double_line_walls(segs_pair)
    assert pairs == 1
    assert math.isclose(saved, 5.0, abs_tol=1e-3)
    total_len = sum(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) for p1, p2, _, _ in merged)
    assert math.isclose(total_len, 5.0, abs_tol=1e-3)

    # Parallel room walls 4.0m apart -> unchanged (10.0m total).
    segs_room = [
        ((0.0, 0.0), (5.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((0.0, 4.0), (5.0, 4.0), "brick_wall_200mm", "A-WALL"),
    ]
    merged_r, pairs_r, _ = intake_chain._collapse_double_line_walls(segs_room)
    assert pairs_r == 0
    assert len(merged_r) == 2

    # Offset overhangs: A=(0..6, 0), B=(1..5, 0.2) -> centerline 4.0m + 2x1.0m overhangs = 6.0m.
    segs_ov = [
        ((0.0, 0.0), (6.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((1.0, 0.2), (5.0, 0.2), "brick_wall_200mm", "A-WALL"),
    ]
    merged_ov, pairs_ov, _ = intake_chain._collapse_double_line_walls(segs_ov)
    assert pairs_ov == 1
    total_ov = sum(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) for p1, p2, _, _ in merged_ov)
    assert math.isclose(total_ov, 6.0, abs_tol=1e-3)

    # Closed LWPOLYLINE MRR wall prism 5.0 x 0.30 -> 5.0m centerline.
    cl = intake_chain._extract_closed_wall_prism_centerline([(0, 0), (5, 0), (5, 0.30), (0, 0.30)])
    assert cl is not None
    assert math.isclose(math.hypot(cl[1][0] - cl[0][0], cl[1][1] - cl[0][1]), 5.0, abs_tol=1e-4)

    # Bulge semicircle: chord=4, bulge=1 -> 2*pi*2/2 = 6.2832m.
    blen = intake_chain._bulge_arc_length((0.0, 0.0), (4.0, 0.0), 1.0)
    assert math.isclose(blen, 2.0 * math.pi, abs_tol=1e-3)

    # ARC entity: r=2.0m, 0->90 deg -> 3.1416m.
    doc = ezdxf.new("R2010")
    arc = doc.modelspace().add_arc(center=(0, 0), radius=2.0, start_angle=0.0, end_angle=90.0)
    alen, rad, ddeg = intake_chain._arc_entity_length(arc, 1.0)
    assert math.isclose(alen, math.pi, abs_tol=1e-3)
    assert math.isclose(rad, 2.0, abs_tol=1e-4)
    assert math.isclose(ddeg, 90.0, abs_tol=1e-4)


def test_real_world_layers_glaz_iden_swing_and_multilingual(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    for lyr in ("A-WALL", "A-WALL-PATT", "A-GLAZ", "A-AREA-IDEN", "A-DOOR", "PAREDES", "PISOS", "ABERTURAS", "MURO", "PUERTA"):
        doc.layers.add(lyr)

    # Closed wall prism on A-WALL (5.0 x 0.30 -> 5.0m x 3.0m = 15.0m2)
    msp.add_lwpolyline([(0, 0), (5, 0), (5, 0.3), (0, 0.3)], close=True, dxfattribs={"layer": "A-WALL"})
    # Hatch on A-WALL-PATT MUST be excluded
    h = msp.add_hatch(color=1, dxfattribs={"layer": "A-WALL-PATT"})
    h.paths.add_polyline_path([(0, 0), (5, 0), (5, 0.3), (0, 0.3)], is_closed=True)
    # Glazing cluster on A-GLAZ
    msp.add_line((1, 0), (2, 0), dxfattribs={"layer": "A-GLAZ"})
    msp.add_line((1, 0.05), (2, 0.05), dxfattribs={"layer": "A-GLAZ"})
    # A-AREA-IDEN room label fallback
    msp.add_text("Hall 4.9 m²", dxfattribs={"layer": "A-AREA-IDEN", "insert": (2, 2)})
    # Door quarter-circle swing arc on A-DOOR (r=0.9m, 90 deg)
    msp.add_arc(center=(0.5, 0.5), radius=0.9, start_angle=0, end_angle=90, dxfattribs={"layer": "A-DOOR"})
    # Multilingual wall line on PAREDES & MURO
    msp.add_line((0, 5), (4, 5), dxfattribs={"layer": "PAREDES"})
    msp.add_line((0, 6), (3, 6), dxfattribs={"layer": "MURO"})

    fp = tmp_path / "real_layers.dxf"
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    els = parsed["cpu_elements"]

    # Wall total = (5.0 + 4.0 + 3.0) * 3.0 = 36.0 m2 (A-WALL-PATT excluded, prism centerline = 5.0m)
    wall = [e for e in els if e["category"] == "wall"]
    assert len(wall) == 1
    assert math.isclose(wall[0]["quantity"], 36.0, abs_tol=0.1)
    assert any(e["category"] == "window" and e["quantity"] == 1.0 for e in els)
    assert any(e["category"] == "door" and e["quantity"] == 1.0 for e in els)
    rm = [e for e in els if e["category"] == "room"]
    assert len(rm) == 1 and math.isclose(rm[0]["quantity"], 4.9, abs_tol=0.05)
    assert any("ROOM_AREA_FROM_IDEN_TEXT" in w for w in parsed["warnings"])


# ---------------------------------------------------------------------------
# 5. Partitioned REPAIR-R*, block caps, anonymous aggregation, cover sheet & unset $INSUNITS
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "n_items, expected_ids",
    [
        (8, ["REPAIR-R1"]),
        (62, [f"REPAIR-R1-P{i:02d}" for i in range(1, 7)]),
        (104, [f"REPAIR-R1-P{i:02d}" for i in range(1, 10)]),
    ],
)
def test_partitioned_repair_r_chunking(n_items: int, expected_ids: list[str]) -> None:
    elements = [
        ExtractedElement(
            element_id=f"W-{i:03d}",
            category="wall",
            subtype="brick_wall_200mm",
            layer="A-WALL",
            quantity=10.0,
            unit="m2",
        )
        for i in range(1, n_items + 1)
    ]
    inv = RawCADInventory(
        file_path="big.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=elements,
    )
    items = [
        BOQLineItem(
            item_no=i,
            element_id=f"W-{i:03d}",
            category="wall",
            description="Brick wall",
            rate_code="WALL-BRK-200",
            quantity=10.0,
            unit="m2",
            unit_rate=1000.0,
            total_price=10000.0,
        )
        for i in range(1, n_items + 1)
    ]
    prev_boq = BOQEstimate(
        project_name="Big",
        currency="INR",
        items=items,
        subtotal=10000.0 * n_items,
        contingency_pct=5.0,
        contingency_amount=0.0,
        tax_pct=18.0,
        tax_amount=0.0,
        grand_total=10000.0 * n_items,
        rate_book_id="IN-BASE-2026",
    )

    seen_part_ids: list[str] = []

    def _fake_agent(**kwargs):
        seen_part_ids.append(kwargs["partition_id"])
        sels = [
            BOQLineSelection(
                element_id=el.element_id,
                rate_code="WALL-BRK-200",
                quantity=el.quantity,
                unit=el.unit,
                confidence=0.95,
            )
            for el in kwargs["elements"]
        ]
        return sels, [], [], "mock_agent", {"partition_id": kwargs["partition_id"], "fallback_used": False, "agent_steps": 1, "tool_calls": 0}

    with patch.object(boq_agent, "_invoke_deep_agent_for_selections", side_effect=_fake_agent):
        res = boq_agent.run_boq_estimator(
            inv,
            project_name="Big",
            validation_errors=[f"Item {i} error" for i in range(1, n_items + 1)],
            retry_count=1,
            partition_max_items=12,
            existing_boq=prev_boq,
            repair_item_nos=list(range(1, n_items + 1)),
        )

    assert seen_part_ids == expected_ids
    assert [p["partition_id"] for p in res["partitions"]] == expected_ids


def test_block_caps_anonymous_agg_cover_sheet_and_unknown_insunits(tmp_path: Path) -> None:
    # 1. Anonymous *o# / A$C* aggregation + skip *D*/*X*/*T*
    doc_anon = ezdxf.new("R2010")
    doc_anon.header["$INSUNITS"] = 6
    for bn in ("*o1", "*o2", "A$C123", "*D99", "*X5", "*T2"):
        blk = doc_anon.blocks.new(bn)
        blk.add_line((0, 0), (1, 0))
    msp = doc_anon.modelspace()
    for bn in ("*o1", "*o2", "A$C123", "*D99", "*X5", "*T2"):
        msp.add_blockref(bn, (0, 0), dxfattribs={"layer": "0"})
    fp_anon = tmp_path / "anon.dxf"
    doc_anon.saveas(fp_anon)

    p_anon = intake_chain._parse_dxf_cpu(fp_anon)
    oth = [e for e in p_anon["cpu_elements"] if e["category"] == "other"]
    assert len(oth) == 1
    assert oth[0]["subtype"] == "anonymous_cad_block"
    assert oth[0]["quantity"] == 3.0

    # 2. Cover sheet (zero geometry) -> short-circuit without LLM, NO_ELEMENTS_REVIEW
    doc_cov = ezdxf.new("R2010")
    doc_cov.header["$INSUNITS"] = 6
    doc_cov.layers.add("A-ANNO-TTLB")
    doc_cov.modelspace().add_text("COVER SHEET", dxfattribs={"layer": "A-ANNO-TTLB", "insert": (0, 0)})
    fp_cov = tmp_path / "cover.dxf"
    doc_cov.saveas(fp_cov)

    p_cov = intake_chain._parse_dxf_cpu(fp_cov)
    assert p_cov["cpu_elements"] == []
    with patch("intake_chain.build_chat_ollama", side_effect=AssertionError("LLM must not run on cover sheet")):
        inv_cov = intake_chain._normalize_inventory(p_cov)
    assert any("NO_ARCHITECTURAL_ELEMENTS" in w for w in inv_cov.warnings)
    empty_boq = BOQEstimate(
        project_name="Cover",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_amount=0.0,
        tax_amount=0.0,
        grand_total=0.0,
        rate_book_id="IN-BASE-2026",
    )
    ok, issues, _, _ = run_deterministic_validation(inv_cov, empty_boq)
    assert ok is False
    assert any(i.code == "NO_ELEMENTS_REVIEW" for i in issues)

    # 3. Unset/unmapped $INSUNITS (99) -> units_detected="unknown", scale_verified=False
    doc_unk = ezdxf.new("R2010")
    doc_unk.header["$INSUNITS"] = 99
    doc_unk.layers.add("A-WALL")
    doc_unk.modelspace().add_line((0, 0), (5, 0), dxfattribs={"layer": "A-WALL"})
    fp_unk = tmp_path / "unknown_insunits.dxf"
    doc_unk.saveas(fp_unk)

    p_unk = intake_chain._parse_dxf_cpu(fp_unk)
    assert p_unk["units_detected"] == "unknown"
    assert p_unk["scale_verified"] is False


# ---------------------------------------------------------------------------
# 6. Provisional allowances (Option A2) & HITL unit overrides
# ---------------------------------------------------------------------------


def test_provisional_rates_isolated_and_hitl_unit_override(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rates_db.init_rates_db()
    # Locked C3: IN-BASE-2026 stays at exactly 27 rows.
    base_rows = rates_db.get_all_rates(rate_book_id="IN-BASE-2026")
    assert len(base_rows) == 27
    prov_rows = rates_db.list_provisional_rates()
    prov_codes = {r["rate_code"] for r in prov_rows}
    assert {"PROV-MISC-NOS", "PROV-MISC-M", "PROV-MISC-M2", "PROV-MISC-M3"}.issubset(prov_codes)
    assert rates_db.get_rate_by_code("PROV-MISC-NOS", rate_book_id="IN-BASE-2026", include_provisional=False) is None
    assert rates_db.get_rate_by_code("PROV-MISC-NOS", rate_book_id="IN-BASE-2026", include_provisional=True) is not None

    # Validator allows unit override strictly for overridden_element_ids while keeping non-overridden strict.
    inv = RawCADInventory(
        file_path="hitl.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(element_id="OTH-001", category="other", subtype="misc_block", layer="0", quantity=3.0, unit="nos"),
            ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", layer="A-WALL", quantity=10.0, unit="m2"),
        ],
    )
    boq_ok = BOQEstimate(
        project_name="HITL",
        currency="INR",
        rate_book_id="IN-BASE-2026",
        items=[
            BOQLineItem(
                item_no=1,
                element_id="OTH-001",
                category="other",
                description="Provisional allowance",
                rate_code="OTHER-MISC",
                quantity=1.0,
                unit="ls",
                unit_rate=5000.0,
                total_price=5000.0,
                gst_pct=18.0,
                gst_amount=945.0,
            ),
            BOQLineItem(
                item_no=2,
                element_id="W-001",
                category="wall",
                description="200mm brick wall",
                rate_code="WALL-BRK-200",
                quantity=10.0,
                unit="m2",
                unit_rate=1450.0,
                total_price=14500.0,
                gst_pct=18.0,
                gst_amount=2740.5,
            ),
        ],
        subtotal=19500.0,
        contingency_pct=5.0,
        contingency_amount=975.0,
        tax_pct=18.0,
        tax_amount=3685.5,
        grand_total=24160.5,
    )
    ok, issues, _, _ = run_deterministic_validation(
        inv,
        boq_ok,
        allow_rate_override=True,
        allow_unit_override=True,
        overridden_element_ids=["OTH-001"],
    )
    assert ok is True, f"Unexpected issues: {issues}"

    # Non-overridden W-001 with mismatched unit MUST still fail strictly.
    boq_bad = boq_ok.model_copy(
        update={
            "items": [
                boq_ok.items[0],
                boq_ok.items[1].model_copy(update={"rate_code": "OTHER-MISC", "unit": "ls", "unit_rate": 5000.0, "total_price": 50000.0}),
            ]
        }
    )
    ok_bad, bad_issues, _, _ = run_deterministic_validation(
        inv,
        boq_bad,
        allow_rate_override=True,
        allow_unit_override=True,
        overridden_element_ids=["OTH-001"],
    )
    assert ok_bad is False
    assert any(i.code == "INVENTORY_UNIT_MISMATCH" for i in bad_issues)

    # /rates/search?include_provisional=true returns PROV-MISC-*
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    state_store.init_state_store(state_db)
    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            r_no = client.get("/rates/search?q=PROV-MISC&rate_book_id=IN-BASE-2026")
            assert r_no.status_code == 200
            assert not any(row["rate_code"].startswith("PROV-MISC-") for row in r_no.json()["results"])
            r_yes = client.get("/rates/search?q=PROV-MISC&rate_book_id=IN-BASE-2026&include_provisional=true")
            assert r_yes.status_code == 200
            assert any(row["rate_code"].startswith("PROV-MISC-") for row in r_yes.json()["results"])
    finally:
        master_graph._MASTER_GRAPH = old_graph


# ---------------------------------------------------------------------------
# 7. SVG payload cap <= 122,880 bytes & zero eager torch import
# ---------------------------------------------------------------------------


def test_complex_dxf_svg_payload_cap_and_zero_torch(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-WALL")
    doc.layers.add("A-WALL-PATT")
    msp = doc.modelspace()
    # Create dense DXF geometry forcing simplification (>120KB unsimplified).
    for i in range(1800):
        x = (i % 60) * 1.123456
        y = (i // 60) * 1.654321
        msp.add_line((x, y), (x + 0.876543, y + 0.432109), dxfattribs={"layer": "A-WALL"})
        h = msp.add_hatch(color=1, dxfattribs={"layer": "A-WALL-PATT"})
        h.paths.add_polyline_path([(x, y), (x + 0.5, y), (x + 0.5, y + 0.5), (x, y + 0.5)], is_closed=True)
    fp = tmp_path / "dense_complex.dxf"
    doc.saveas(fp)

    boq = BOQEstimate(
        project_name="Dense",
        currency="INR",
        rate_book_id="IN-BASE-2026",
        subtotal=140000.0,
        contingency_pct=5.0,
        contingency_amount=7000.0,
        tax_pct=18.0,
        tax_amount=26460.0,
        grand_total=173460.0,
        items=[
            BOQLineItem(
                item_no=1,
                element_id="W-001",
                category="wall",
                description="Brick wall",
                rate_code="WALL-BRK-200",
                quantity=100.0,
                unit="m2",
                unit_rate=1350.0,
                total_price=135000.0,
            ),
            BOQLineItem(
                item_no=2,
                element_id="OTH-001",
                category="other",
                description="Misc",
                rate_code="OTHER-MISC",
                quantity=1.0,
                unit="ls",
                unit_rate=5000.0,
                total_price=5000.0,
            ),
        ],
    )
    svg_path = overlay_renderer.render_traceability_overlay(
        file_path=fp, inventory=None, boq=boq, out_dir=tmp_path, thread_id="dense_t1"
    )
    svg_bytes = svg_path.read_bytes()
    assert len(svg_bytes) <= overlay_renderer.MAX_SVG_BYTES == 122_880
    svg_text = svg_bytes.decode("utf-8")
    root = ET.fromstring(svg_text)
    assert root.tag.endswith("svg")
    assert 'data-boq-tag="BOQ-001"' in svg_text
    assert 'data-boq-tag="BOQ-002"' in svg_text
    assert "SVG_SIMPLIFIED" in svg_text
    assert "torch" not in sys.modules

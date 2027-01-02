"""PR #2 review repairs (intake/validator/evals): seeded regressions.

HIGH1 hard-excluded annotation entities, HIGH2 soft-token telemetry order,
MEDIUM partial OCR crash / short-text no-render / gate wording, EVALS
drops-only allowance flag, MINOR wall-hatch + geometry snapshot branches.
"""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pytest

import intake_chain
from evals import _load_examples, evaluate_case_scores
from rates_db import get_rate_by_code
from schemas import BOQEstimate, BOQLineItem, ExtractedElement, RawCADInventory
from validator import intake_drop_warnings, run_deterministic_validation


def _dxf(tmp_path: Path, name: str = "probe.dxf") -> tuple[ezdxf.document.Drawing, Path]:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # metres
    return doc, tmp_path / name


def _cats(parsed: dict) -> list[str]:
    return [e["category"] for e in parsed["cpu_elements"]]


def _warns(parsed: dict, code: str) -> list[str]:
    return [w for w in parsed["warnings"] if code in w]


# ---------------------------------------------------------------------------
# HIGH1: POINT/LEADER/INSERT on DEFPOINTS/ANNO/NPLT
# ---------------------------------------------------------------------------


def test_point_leader_on_hard_excluded_layers_not_unhandled_or_gating(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    msp = doc.modelspace()
    msp.add_point((1, 1), dxfattribs={"layer": "DEFPOINTS"})
    msp.add_leader([(0, 0), (1, 1), (2, 1)], dxfattribs={"layer": "A-ANNO"})
    msp.add_point((2, 2), dxfattribs={"layer": "A-NPLT"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []
    # Annotation entities on hard-excluded layers drop silently: a valid DXF
    # must not gate to HITL for its DEFPOINTS/ANNO/NPLT annotation.
    assert intake_drop_warnings(parsed["warnings"]) == []


def test_insert_on_hard_excluded_layer_counts_skipped_after_anonymous_skip(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    for anon in ("*D1", "*X2", "*T3"):
        doc.blocks.new(anon).add_line((0, 0), (1, 0))
    doc.blocks.new("CUSTOM_BLK").add_line((0, 0), (1, 0))
    msp = doc.modelspace()
    # Internal AutoCAD anonymous blocks: silently skipped wherever they sit.
    msp.add_blockref("*D1", (0, 0), dxfattribs={"layer": "DEFPOINTS"})
    msp.add_blockref("*X2", (1, 0), dxfattribs={"layer": "A-ANNO"})
    msp.add_blockref("*T3", (2, 0), dxfattribs={"layer": "A-NPLT"})
    # A real block on a hard-excluded layer: skipped-non-billable bucket.
    msp.add_blockref("CUSTOM_BLK", (3, 3), dxfattribs={"layer": "A-ANNO"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []
    assert _warns(parsed, "NON_BILLABLE_GEOM_SKIPPED") == []
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 1" in w for w in parsed["warnings"])


# ---------------------------------------------------------------------------
# HIGH2: soft-token override telemetry only when geometry actually extracts
# ---------------------------------------------------------------------------


def test_soft_token_override_not_emitted_for_hard_excluded_layer(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    msp = doc.modelspace()
    # GRID is soft + WALL is architectural evidence, but ANNO hard-excludes:
    # nothing extracts, so "overridden ... extracted as billable" is false.
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "A-WALL-ANNO-GRID"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]  # only the real wall
    assert _warns(parsed, "SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN") == []


def test_soft_token_override_not_emitted_for_title_insert(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    doc.blocks.new("DOOR-900").add_line((0, 0), (0.9, 0))
    msp = doc.modelspace()
    # GRID soft + DOOR block evidence, but TITLE never yields.
    msp.add_blockref("DOOR-900", (1, 1), dxfattribs={"layer": "A-TITLE-GRID"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert _warns(parsed, "SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN") == []
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 1" in w for w in parsed["warnings"])


def test_soft_token_override_still_emitted_when_extracted(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    doc.modelspace().add_line((0, 0), (5, 0), dxfattribs={"layer": "A-WALL-GRID"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert len(_warns(parsed, "SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN")) == 1


# ---------------------------------------------------------------------------
# MEDIUM: partial OCR crash + short-text no-render
# ---------------------------------------------------------------------------


def _run_ocr(parsed: dict, fake_ocr) -> dict:
    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(intake_chain, "_run_tiled_paddleocr_cpu", side_effect=fake_ocr),
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        return intake_chain.run_sequential_vision_and_ocr({**parsed, "run_vision": True})


def test_partial_ocr_crash_downgrades_despite_page1_text() -> None:
    """Page 1 OCR text + page 2 crash: crash check must not hide behind elif."""

    def _partial_ocr(imgs: list[str], tile_enabled: bool = True) -> list[str]:
        intake_chain._LAST_OCR_WARNINGS.append("OCR_SUBPROCESS_CRASHED: page 2 segfault")
        return ["ZONE A 24 m2"]

    out = _run_ocr(
        {
            "drawing_type": "pdf_vector",
            "pdf_text": "TITLE BLOCK " + "x" * 80,
            "rendered_images": ["p1.png", "p2.png"],
            "page_rendered_images": {0: "p1.png", 1: "p2.png"},
            "raster_page_indices": [],
            "hybrid_page_indices": [0, 1],
            "embedded_image_count": 2,
            "union_image_coverage": 0.6,
            "units_detected": "mm",
            "scale_verified": True,
            "scale_source": "header",
            "warnings": [],
        },
        _partial_ocr,
    )
    assert out["ocr_notes"] == ["ZONE A 24 m2"]  # page-1 text kept
    assert out["scale_verified"] is False  # ...but crash still downgrades
    assert out["scale_source"] == "ocr_failed_hybrid"
    assert any("HYBRID_OCR_FAILED_DOWNGRADED" in w for w in out["warnings"])


def test_partial_ocr_crash_wins_over_ocr_units_upgrade() -> None:
    def _partial_ocr(imgs: list[str], tile_enabled: bool = True) -> list[str]:
        intake_chain._LAST_OCR_WARNINGS.append("OCR_CRASHED: page 2 died")
        return ["ALL DIMENSIONS IN MM"]

    out = _run_ocr(
        {
            "drawing_type": "pdf_raster",
            "pdf_text": "",
            "rendered_images": ["p1.png", "p2.png"],
            "page_rendered_images": {0: "p1.png", 1: "p2.png"},
            "raster_page_indices": [0, 1],
            "hybrid_page_indices": [],
            "embedded_image_count": 2,
            "union_image_coverage": 0.9,
            "units_detected": "unknown",
            "scale_verified": False,
            "scale_source": "missing",
            "warnings": [],
        },
        _partial_ocr,
    )
    assert out["scale_verified"] is False
    assert out["units_detected"] == "unknown"
    assert out["scale_source"] == "ocr_failed"


def test_short_text_pdf_no_render_gates_with_distinct_code() -> None:
    seen: list[str] = []
    out = _run_ocr(
        {
            "drawing_type": "pdf_vector",
            "pdf_text": "UNITS MM",  # < 25 chars: OCR is the only evidence path
            "rendered_images": [],
            "page_rendered_images": {},
            "raster_page_indices": [],
            "hybrid_page_indices": [],
            "embedded_image_count": 0,
            "union_image_coverage": 0.0,
            "units_detected": "mm",
            "scale_verified": True,
            "scale_source": "header",
            "warnings": [],
        },
        lambda imgs, tile_enabled=True: seen.extend(imgs) or [],
    )
    assert seen == []
    assert any(w.startswith("OCR_SKIPPED_NO_RENDER") for w in out["warnings"])
    # Not the benign zero-image vector skip: this must gate to HITL.
    assert not any("VECTOR_PDF_OCR_SKIPPED" in w for w in out["warnings"])
    assert intake_drop_warnings(out["warnings"]) != []
    assert out["scale_verified"] is False


# ---------------------------------------------------------------------------
# MEDIUM: INTAKE_DROPS_REVIEW wording + SCALE_AUTO_NORMALIZED gating/message
# ---------------------------------------------------------------------------


def test_scale_auto_normalized_gates_and_gate_wording_covers_scale() -> None:
    warning = (
        "SCALE_AUTO_NORMALIZED: DIMENSION consensus ratio=0.001000 m/unit matches "
        "standard unit mm (ratio=0.001); $INSUNITS=m disagrees, so the "
        "dimension-derived scale was applied pending human review."
    )
    assert intake_drop_warnings([warning]) == [warning]  # keep gating

    inv = RawCADInventory(
        file_path="samples/adv_03_mislabeled_mm_as_m.dxf",
        drawing_type="dxf",
        units_detected="mm",
        scale_factor_to_m=0.001,
        warnings=[warning],
        elements=[
            ExtractedElement(
                element_id="W-001", category="wall", subtype="brick_wall_200mm",
                layer="A-WALL", quantity=60.0, unit="m2", confidence=0.95,
            )
        ],
    )
    rate = get_rate_by_code("WALL-BRK-200")
    assert rate
    unit_rate = float(rate["unit_rate"])
    subtotal = round(60.0 * unit_rate, 2)
    contingency = round(subtotal * 0.05, 2)
    tax = round((subtotal + contingency) * 0.18, 2)
    boq = BOQEstimate(
        project_name="011-review", currency="INR",
        items=[
            BOQLineItem(
                item_no=1, element_id="W-001", rate_code="WALL-BRK-200",
                description=rate["description"], category="wall", unit="m2",
                quantity=60.0, unit_rate=unit_rate, total_price=subtotal,
                gst_pct=18.0, gst_amount=round(subtotal * 1.05 * 0.18, 2),
            )
        ],
        subtotal=subtotal, contingency_pct=5.0, contingency_amount=contingency,
        tax_pct=18.0, tax_amount=tax,
        grand_total=round(subtotal + contingency + tax, 2),
    )
    _passed, issues, _sub, _grand = run_deterministic_validation(inv, boq)
    drops = [i for i in issues if i.code == "INTAKE_DROPS_REVIEW"]
    assert len(drops) == 1
    assert "scale/dimension" in drops[0].message
    assert "mis-scaled" in drops[0].message


def test_scale_auto_normalized_message_accurate_for_unknown_insunits(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    doc.header["$INSUNITS"] = 0  # unset -> unknown, nothing to "override"
    msp = doc.modelspace()
    msp.add_linear_dim(base=(0, 5000), p1=(0, 0), p2=(3000, 0), text="3000mm").render()
    msp.add_linear_dim(base=(0, 6000), p1=(0, 0), p2=(4000, 0), text="4000mm").render()
    msp.add_line((0, 0), (5000, 0), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    warns = _warns(parsed, "SCALE_AUTO_NORMALIZED")
    assert len(warns) == 1
    assert "overriding $INSUNITS=unknown" not in warns[0]
    assert "pending human review" in warns[0]
    assert intake_drop_warnings(warns) == warns


# ---------------------------------------------------------------------------
# EVALS: drops-only allowance gated on allows_intake_drops_review
# ---------------------------------------------------------------------------


def _drops_outputs() -> dict:
    return {
        "status": "interrupted",
        "retry_count": 0,
        "boq_draft": {
            "items": [{"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 10.0}],
            "grand_total": 1000.0,
        },
        "validation_report": {
            "passed": False,
            "math_passed": False,
            "issues": [{"severity": "error", "code": "INTAKE_DROPS_REVIEW"}],
        },
    }


def _drops_ref(**over) -> dict:
    ref = {
        "expects_hitl_interrupt": False,
        "expected_elements": [
            {"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 10.0}
        ],
        "expected_grand_total": 1000.0,
    }
    ref.update(over)
    return ref


def test_drops_only_allowance_requires_ground_truth_flag() -> None:
    # Without the flag, a solely-drops escalation is NOT excused.
    sc = evaluate_case_scores(_drops_outputs(), _drops_ref())
    assert sc["first_pass_validator_ok"] == 0.0
    assert sc["math_accuracy"] == 0.0
    assert sc["hitl_escalation_accuracy"] == 0.0
    # With the flag (case legitimately escalates), it is the gate working.
    sc = evaluate_case_scores(
        _drops_outputs(), _drops_ref(allows_intake_drops_review=True)
    )
    assert sc["first_pass_validator_ok"] == 1.0
    assert sc["math_accuracy"] == 1.0
    assert sc["hitl_escalation_accuracy"] == 1.0


def test_mape_ref_total_nonpositive_accepts_flagged_drops_only() -> None:
    sc = evaluate_case_scores(
        _drops_outputs(),
        _drops_ref(expected_grand_total=0.0, allows_intake_drops_review=True),
    )
    assert sc["total_mape_score"] == 1.0
    sc = evaluate_case_scores(
        _drops_outputs(), _drops_ref(expected_grand_total=0.0)
    )
    assert sc["total_mape_score"] == 0.0


def test_ground_truth_flag_only_on_legitimately_escalating_cases() -> None:
    gt = json.loads(Path("samples/ground_truth.json").read_text(encoding="utf-8"))
    flagged = {k for k, v in gt.items() if v.get("allows_intake_drops_review")}
    assert flagged == {
        "adv_03_mislabeled_mm_as_m.dxf",
        "adv_14_hatched_rooms.dxf",
        "adv_15_xref_paperspace.dxf",
    }
    # The flag must survive _load_examples' outputs whitelist into scoring.
    loaded = {
        ex["inputs"]["case_name"]
        for ex in _load_examples("all")
        if ex["outputs"].get("allows_intake_drops_review")
    }
    assert loaded == flagged


# ---------------------------------------------------------------------------
# MINOR: wall-fill hatch + ceiling hatch + snapshot-covered polyline branches
# ---------------------------------------------------------------------------


def test_wall_fill_hatch_not_unhandled(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    msp = doc.modelspace()
    hatch = msp.add_hatch(dxfattribs={"layer": "A-WALL-HATCH"})
    hatch.paths.add_polyline_path([(0, 0), (4, 0), (4, 0.2), (0, 0.2)], is_closed=True)
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []
    assert any("NON_BILLABLE_GEOM_SKIPPED: skipped 1" in w for w in parsed["warnings"])


def test_ceiling_hatch_extracts_ceiling_area(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    hatch = doc.modelspace().add_hatch(dxfattribs={"layer": "A-CEIL-HATCH"})
    hatch.paths.add_polyline_path([(0, 0), (4, 0), (4, 3), (0, 3)], is_closed=True)
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    ceilings = [e for e in parsed["cpu_elements"] if e["category"] == "ceiling"]
    assert len(ceilings) == 1
    assert ceilings[0]["quantity"] == pytest.approx(12.0)
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []


@pytest.mark.parametrize(
    ("layer", "closed", "expected_cat"),
    [
        ("A-CEIL", True, "ceiling"),
        ("A-ROOM", True, "room"),
        ("A-GLAZ", True, "window"),
        ("A-WALL", False, "wall"),
    ],
)
def test_polyline_geometry_branches_not_unhandled(
    tmp_path: Path, layer: str, closed: bool, expected_cat: str
) -> None:
    """Every _process_polyline_geometry mutation is snapshot-visible."""
    doc, fp = _dxf(tmp_path)
    pts = [(0, 0), (4, 0), (4, 3), (0, 3)] if closed else [(0, 0), (5, 0), (5, 3)]
    doc.modelspace().add_lwpolyline(pts, close=closed, dxfattribs={"layer": layer})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert expected_cat in _cats(parsed)
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []


def test_door_swing_arc_not_unhandled(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path)
    doc.modelspace().add_arc(
        (0, 0), radius=0.9, start_angle=0, end_angle=90,
        dxfattribs={"layer": "A-DOOR"},
    )
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert "door" in _cats(parsed)
    assert _warns(parsed, "UNHANDLED_ENTITIES_DROPPED") == []

"""Feature 011 intake regressions: N-H1 dimension scale, N-H2 hybrid OCR,
N-H3 non-billable false-drops, H4 unhandled-entity telemetry.

Seeded probes from CAD-BOQ-review-e493136.md.
"""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import ezdxf
import pymupdf
import pytest
from PIL import Image

import intake_chain


def _dxf(tmp_path: Path, name: str, insunits: int = 6) -> tuple[ezdxf.document.Drawing, Path]:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = insunits
    return doc, tmp_path / name


def _cats(parsed: dict) -> list[str]:
    return [e["category"] for e in parsed["cpu_elements"]]


# ---------------------------------------------------------------------------
# N-H3: architectural evidence beats soft annotation tokens
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("layer", ["A-WALL-GRID", "DIM-WALL", "A-WALL-NOTES", "A-WALL-SYMBOL"])
def test_wall_on_annotation_suffixed_layer_extracts(tmp_path: Path, layer: str) -> None:
    doc, fp = _dxf(tmp_path, "wall.dxf")
    doc.modelspace().add_line((0, 0), (5, 0), dxfattribs={"layer": layer})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    walls = [e for e in parsed["cpu_elements"] if e["category"] == "wall"]
    assert len(walls) == 1
    assert walls[0]["quantity"] == pytest.approx(15.0)  # 5 m x 3 m height


@pytest.mark.parametrize("layer", ["A-GRID", "A-NOTES", "DIM", "A-SYMBOL", "A-TEXT"])
def test_pure_annotation_layer_geometry_still_excluded(tmp_path: Path, layer: str) -> None:
    doc, fp = _dxf(tmp_path, "anno.dxf")
    msp = doc.modelspace()
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": layer})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]  # only the real wall, billed once
    assert any("NON_BILLABLE_GEOM_SKIPPED: skipped 1" in w for w in parsed["warnings"])


def test_room_hatch_on_a_room_hatch_extracts(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "room_hatch.dxf")
    hatch = doc.modelspace().add_hatch(dxfattribs={"layer": "A-ROOM-HATCH"})
    hatch.paths.add_polyline_path([(0, 0), (4, 0), (4, 3), (0, 3)], is_closed=True)
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    rooms = [e for e in parsed["cpu_elements"] if e["category"] == "room"]
    assert len(rooms) == 1
    assert rooms[0]["quantity"] == pytest.approx(12.0)


def test_hatch_pattern_lines_still_excluded(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "pattern.dxf")
    msp = doc.modelspace()
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "wall-hatch 100"})
    hatch = msp.add_hatch(dxfattribs={"layer": "A-HATCH"})
    hatch.paths.add_polyline_path([(0, 0), (4, 0), (4, 3), (0, 3)], is_closed=True)
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert any("NON_BILLABLE_GEOM_SKIPPED: skipped 2" in w for w in parsed["warnings"])


def test_door_insert_on_a_symbol_extracts(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "door_symbol.dxf")
    doc.blocks.new("DOOR-900").add_line((0, 0), (0.9, 0))
    doc.modelspace().add_blockref("DOOR-900", (1, 1), dxfattribs={"layer": "A-SYMBOL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    doors = [e for e in parsed["cpu_elements"] if e["category"] == "door"]
    assert len(doors) == 1
    assert doors[0]["quantity"] == 1.0


def test_generic_insert_on_annotation_and_door_on_title_still_skipped(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "skipped_inserts.dxf")
    doc.blocks.new("CUSTOM_BLK").add_line((0, 0), (1, 0))
    doc.blocks.new("DOOR-900").add_line((0, 0), (0.9, 0))
    msp = doc.modelspace()
    msp.add_blockref("CUSTOM_BLK", (0, 0), dxfattribs={"layer": "A-SYMBOL"})
    msp.add_blockref("DOOR-900", (2, 0), dxfattribs={"layer": "A-TITLE"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 2" in w for w in parsed["warnings"])


# ---------------------------------------------------------------------------
# H4 residual: unhandled entity types counted on any layer
# ---------------------------------------------------------------------------


def test_unhandled_entities_counted_with_types(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "unhandled.dxf")
    msp = doc.modelspace()
    msp.add_circle((1, 1), radius=1.0, dxfattribs={"layer": "A-ROOM"})
    msp.add_mline([(0, 0), (4, 0)], dxfattribs={"layer": "A-WALL"})
    msp.add_solid([(0, 0), (1, 0), (1, 1), (0, 1)], dxfattribs={"layer": "A-WALL"})
    msp.add_mline([(0, 2), (4, 2)], dxfattribs={"layer": "A-GRID"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    assert _cats(parsed) == ["wall"]
    warns = [w for w in parsed["warnings"] if "UNHANDLED_ENTITIES_DROPPED" in w]
    assert len(warns) == 1
    assert "CIRCLE=1" in warns[0]
    assert "MLINE=2" in warns[0]
    assert "SOLID=1" in warns[0]
    assert "A-ROOM" in warns[0] and "A-WALL" in warns[0]


# ---------------------------------------------------------------------------
# N-H1: projected dimension measurement + non-standard ratio rejection
# ---------------------------------------------------------------------------


def test_rotated_defpoints_projected_measurement_verifies_mm() -> None:
    # Horizontal dim, defpoints (0,0)->(3000,4000): projected span is 3000,
    # not Euclidean 5000. Two agreeing dims verify mm, quantities correct.
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # mm
    msp = doc.modelspace()
    for base_y in (5000, 6000):
        msp.add_linear_dim(base=(0, base_y), p1=(0, 0), p2=(3000, 4000), text="3000mm").render()
    units, scale, verified, _src, _cands, _warns = intake_chain._verify_dxf_scale(
        msp, "mm", 0.001, doc=doc
    )
    assert (units, verified) == ("mm", True)
    assert scale == pytest.approx(0.001)


def test_aligned_wrong_dims_do_not_override_insunits() -> None:
    # Aligned dims truly measure 5000; text 3000mm -> ratio 0.0006, which is
    # no standard unit. Two copies must not override $INSUNITS=mm as verified.
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 4  # mm
    msp = doc.modelspace()
    for dist in (1000, 2000):
        msp.add_aligned_dim(p1=(0, 0), p2=(3000, 4000), distance=dist, text="3000mm").render()
    units, _scale, verified, src, _cands, warns = intake_chain._verify_dxf_scale(
        msp, "mm", 0.001, doc=doc
    )
    assert verified is False
    assert units == "unknown"
    assert src == "provisional_nonstandard_dim"
    assert any("SCALE_PROVISIONAL_NONSTANDARD_DIM" in w for w in warns)


def test_exact_duplicate_dims_are_not_a_consensus() -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # m, dims claim mm
    msp = doc.modelspace()
    for _ in range(2):
        msp.add_linear_dim(base=(0, 2), p1=(0, 0), p2=(6000, 0), text="6000mm").render()
    units, _scale, verified, src, _cands, warns = intake_chain._verify_dxf_scale(
        msp, "m", 1.0, doc=doc
    )
    assert (units, verified, src) == ("unknown", False, "provisional_single_dim")
    assert any("SCALE_DIM_DUPLICATES_IGNORED" in w for w in warns)


# ---------------------------------------------------------------------------
# N-H2: hybrid OCR guard
# ---------------------------------------------------------------------------


def _make_png(path: Path, size: tuple[int, int] = (400, 400)) -> Path:
    Image.new("RGB", size, color="lightgray").save(path)
    return path


def _run_ocr(parsed: dict, fake_ocr) -> dict:
    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(intake_chain, "_run_tiled_paddleocr_cpu", side_effect=fake_ocr),
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        return intake_chain.run_sequential_vision_and_ocr({**parsed, "run_vision": True})


def test_hybrid_25_to_99_char_gap_triggers_ocr(tmp_path: Path) -> None:
    scan = _make_png(tmp_path / "scan.png", size=(500, 500))
    pdf_path = tmp_path / "gap.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_textbox(
        pymupdf.Rect(20, 680, 580, 790),
        "TITLE BLOCK SHEET A-101 SCALE 1:100 UNITS MM",
        fontsize=10,
    )
    page.insert_image(pymupdf.Rect(30, 30, 570, 630), filename=str(scan))  # 0.675 coverage
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert 25 <= len(parsed["pdf_text"].strip()) < 100
    assert parsed["hybrid_page_indices"] == [0]
    assert len(parsed["rendered_images"]) == 1

    seen: list[str] = []
    out = _run_ocr(parsed, lambda imgs, tile_enabled=True: seen.extend(imgs) or ["ZONE A 24 m2"])
    assert len(seen) == 1
    assert any("HYBRID_PDF_OCR_TRIGGERED" in w for w in out["warnings"])


def test_union_raster_coverage_two_tiles_trigger_hybrid(tmp_path: Path) -> None:
    tile = _make_png(tmp_path / "tile.png")
    pdf_path = tmp_path / "tiles.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)  # 480_000 pt2
    page.insert_textbox(
        pymupdf.Rect(20, 740, 580, 790),
        "TITLE BLOCK SHEET A-102 SCALE 1:100 UNITS MM PLAN",
        fontsize=10,
    )
    # Two disjoint 360x400 tiles: 0.30 each, 0.60 union (>= 0.35 threshold).
    page.insert_image(pymupdf.Rect(0, 0, 360, 400), filename=str(tile), keep_proportion=False)
    page.insert_image(pymupdf.Rect(240, 400, 600, 800), filename=str(tile), keep_proportion=False)
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["union_image_coverage"] == pytest.approx(0.60, abs=0.01)
    assert parsed["max_image_coverage"] == parsed["union_image_coverage"]
    assert parsed["hybrid_page_indices"] == [0]


def test_overlapping_tiles_union_not_double_counted_and_skip_warns(tmp_path: Path) -> None:
    tile = _make_png(tmp_path / "tile.png")
    pdf_path = tmp_path / "overlap.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_textbox(
        pymupdf.Rect(20, 740, 580, 790),
        "TITLE BLOCK SHEET A-103 SCALE 1:100 UNITS MM PLAN",
        fontsize=10,
    )
    # Same 360x400 rect twice: union stays 0.30 (< 0.35), OCR skipped + warned.
    page.insert_image(pymupdf.Rect(0, 0, 360, 400), filename=str(tile), keep_proportion=False)
    page.insert_image(pymupdf.Rect(0, 0, 360, 400), filename=str(tile), keep_proportion=False)
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["union_image_coverage"] == pytest.approx(0.30, abs=0.01)
    assert parsed["hybrid_page_indices"] == []
    assert any("PDF_OCR_SKIPPED_PAGE" in w for w in parsed["warnings"])

    seen: list[str] = []
    out = _run_ocr(parsed, lambda imgs, tile_enabled=True: seen.extend(imgs) or [])
    assert seen == []
    assert any("VECTOR_PDF_OCR_SKIPPED" in w for w in out["warnings"])


def test_hybrid_ocr_crash_downgrades_scale(tmp_path: Path) -> None:
    scan = _make_png(tmp_path / "scan.png", size=(500, 500))
    pdf_path = tmp_path / "hybrid_crash.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    page.insert_textbox(
        pymupdf.Rect(20, 680, 580, 790),
        "TITLE BLOCK - RESIDENTIAL FLOOR PLAN SHEET A-101.\n"
        "All dimensions in millimeter unless noted otherwise. Scale 1:100.\n"
        "Good For Construction - Architect Stamp Verified.\n",
        fontsize=10,
    )
    page.insert_image(pymupdf.Rect(30, 30, 570, 630), filename=str(scan))
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["hybrid_page_indices"] == [0]
    assert parsed["scale_verified"] is True

    def _crashing_ocr(imgs: list[str], tile_enabled: bool = True) -> list[str]:
        intake_chain._LAST_OCR_WARNINGS.append("OCR_SUBPROCESS_CRASHED: segfault")
        return []

    out = _run_ocr(parsed, _crashing_ocr)
    assert out["scale_verified"] is False
    assert out["scale_source"] == "ocr_failed_hybrid"
    assert any("HYBRID_OCR_FAILED_DOWNGRADED" in w for w in out["warnings"])


def test_hybrid_exact_page_target_with_string_keys() -> None:
    seen: list[str] = []
    out = _run_ocr(
        {
            "drawing_type": "pdf_vector",
            "pdf_text": "x" * 120,
            "rendered_images": ["p1.png", "p2.png"],
            "page_rendered_images": {"1": "p2.png"},
            "raster_page_indices": [],
            "hybrid_page_indices": [1],
            "embedded_image_count": 1,
            "union_image_coverage": 0.6,
            "units_detected": "mm",
            "scale_verified": True,
            "scale_source": "header",
            "warnings": [],
        },
        lambda imgs, tile_enabled=True: seen.extend(imgs) or ["ZONE A 24 m2"],
    )
    assert seen == ["p2.png"]  # never the wrong page
    assert any("HYBRID_PDF_OCR_TRIGGERED" in w for w in out["warnings"])


def test_hybrid_missing_render_warns_and_downgrades() -> None:
    seen: list[str] = []
    out = _run_ocr(
        {
            "drawing_type": "pdf_vector",
            "pdf_text": "x" * 50,
            "rendered_images": ["p1.png"],
            "page_rendered_images": {"0": "p1.png"},
            "raster_page_indices": [],
            "hybrid_page_indices": [1],
            "embedded_image_count": 1,
            "union_image_coverage": 0.6,
            "units_detected": "mm",
            "scale_verified": True,
            "scale_source": "header",
            "warnings": [],
        },
        lambda imgs, tile_enabled=True: seen.extend(imgs) or [],
    )
    assert seen == []
    assert out["scale_verified"] is False
    assert any("OCR_TARGET_MISSING" in w for w in out["warnings"])

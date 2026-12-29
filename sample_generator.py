"""Synthetic CAD blueprint generator producing 17 benchmark test cases (5 baseline + 12 adversarial).

Baseline (unchanged totals):
  1. samples/case_01_studio.dxf           - 1-room studio apartment
  2. samples/case_02_2bhk.dxf             - 2BHK residential floor plan
  3. samples/case_03_office.dxf           - Small office suite with drywall & glass doors
  4. samples/case_04_scanned_plan.pdf     - Rasterized floor plan PDF (OCR + vision path)
  5. samples/case_05_corrupted_edge.pdf   - Sparse/unscaled ambiguous PDF (HITL edge case)

Adversarial (Feature 004):
  6.  adv_01_imperial_ft.dxf              - $INSUNITS=2 (feet) metric conversion
  7.  adv_02_imperial_in.dxf              - $INSUNITS=1 (inches) metric conversion
  8.  adv_03_mislabeled_mm_as_m.dxf       - $INSUNITS=6 (m) with mm geometry + consistent DIMENSIONs
  9.  adv_04_conflicting_scale.dxf        - Conflicting DIMENSIONs -> SCALE_UNKNOWN_REVIEW HITL
  10. adv_05_unclosed_gaps_3mm.dxf        - 3mm corner gaps -> shapely snap & polygonization
  11. adv_06_nonstandard_layers.dxf       - Custom firm layers (ARCH_MASONRY_INT, DR_TIMBER_900)
  12. adv_07_rotated_viewport.dxf         - 30-degree rotated floor plan & blocks
  13. adv_08_door_schedule_attribs.dxf    - INSERT ATTRIBs + schedule specs (2400mm / 1800x1500mm)
  14. adv_09_multipage_mixed.pdf          - 3-page mixed vector + raster + schedule PDF
  15. adv_10_dense_raster_labels.pdf      - High-density small-font scanned PDF (tiled CPU OCR)
  16. adv_11_out_of_catalog_specialty.dxf - DXF FIX-CHILLER-50TR -> CATALOG_MISS_REVIEW HITL
  17. adv_12_large_120_elements.dxf       - 120+ distinct elements exercising partitioning
"""

from __future__ import annotations

import json
import math
import os
from pathlib import Path

import ezdxf
import pymupdf
from dotenv import load_dotenv

from rates_db import find_best_rate, init_rates_db

load_dotenv()

SAMPLES_DIR = Path("samples")
WALL_HEIGHT_M = 3.0


def _ensure_layers(doc: ezdxf.document.Drawing) -> None:
    layers = [
        ("A-WALL-BRK", 1),
        ("A-WALL-DRY", 3),
        ("A-DOOR", 2),
        ("A-WINDOW", 4),
        ("A-ROOM", 5),
        ("A-CEILING", 6),
        ("A-FIXTURE", 7),
        ("A-TEXT", 7),
    ]
    for name, color in layers:
        if name not in doc.layers:
            doc.layers.add(name, color=color)


def _ensure_block(doc: ezdxf.document.Drawing, name: str, width: float, depth: float) -> None:
    if name not in doc.blocks:
        blk = doc.blocks.new(name=name)
        blk.add_lwpolyline(
            [(0, 0), (width, 0), (width, depth), (0, depth)],
            close=True,
        )


def _new_metric_dxf() -> ezdxf.document.Drawing:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # Meters
    _ensure_layers(doc)
    _ensure_block(doc, "DOOR-FLS-900", 0.9, 0.2)
    _ensure_block(doc, "DOOR-GLS-1200", 1.2, 0.2)
    _ensure_block(doc, "WIN-ALU-1200", 1.2, 0.15)
    _ensure_block(doc, "FIX-WC-STD", 0.5, 0.6)
    _ensure_block(doc, "FIX-BASIN", 0.55, 0.45)
    return doc


def _ref_total(items: list[tuple[str, str, float, str]]) -> dict:
    """Compute reference INR BOQ total with 5% contingency and 18% GST."""
    subtotal = 0.0
    detailed = []
    for cat, sub, qty, unit in items:
        rate_row = find_best_rate(cat, sub, unit)
        assert rate_row is not None, f"Missing rate for {cat}/{sub}/{unit}"
        line = round(qty * float(rate_row["unit_rate"]), 2)
        subtotal += line
        detailed.append(
            {
                "category": cat,
                "subtype": sub,
                "quantity": round(qty, 4),
                "unit": unit,
                "rate_code": rate_row["rate_code"],
                "unit_rate": float(rate_row["unit_rate"]),
                "line_total": line,
            }
        )
    subtotal = round(subtotal, 2)
    contingency = round(subtotal * 0.05, 2)
    tax = round((subtotal + contingency) * 0.18, 2)
    grand = round(subtotal + contingency + tax, 2)
    return {
        "currency": os.getenv("DEFAULT_CURRENCY", "INR"),
        "expected_elements": detailed,
        "expected_subtotal": subtotal,
        "expected_grand_total": grand,
    }


def _generate_case_01_studio(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    msp = doc.modelspace()

    # 6m x 4m studio room (area = 24 m2, perimeter = 20 m -> wall area = 60 m2)
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_line((0, 0), (6, 0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6, 0), (6, 4), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6, 4), (0, 4), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((0, 4), (0, 0), dxfattribs={"layer": "A-WALL-BRK"})

    msp.add_blockref("DOOR-FLS-900", (2.5, 0), dxfattribs={"layer": "A-DOOR"})
    msp.add_blockref("WIN-ALU-1200", (2.4, 4), dxfattribs={"layer": "A-WINDOW"})
    msp.add_blockref("FIX-WC-STD", (0.5, 0.5), dxfattribs={"layer": "A-FIXTURE"})
    msp.add_text("STUDIO ROOM 24m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((1.8, 2.0))
    doc.saveas(out_path)

    return _ref_total(
        [
            ("wall", "brick_wall_200mm", 20.0 * WALL_HEIGHT_M, "m2"),
            ("room", "vitrified_tile_flooring", 24.0, "m2"),
            ("door", "flush_door_900mm", 1.0, "nos"),
            ("window", "aluminum_sliding_1200mm", 1.0, "nos"),
            ("fixture", "wc_wall_hung", 1.0, "nos"),
        ]
    )


def _generate_case_02_2bhk(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    msp = doc.modelspace()

    # Outer shell 10m x 8m + 3 room polygons (Living 40m2, Bed1 20m2, Bed2 20m2)
    msp.add_lwpolyline([(0, 0), (5, 0), (5, 8), (0, 8)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_lwpolyline([(5, 0), (10, 0), (10, 4), (5, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_lwpolyline([(5, 4), (10, 4), (10, 8), (5, 8)], close=True, dxfattribs={"layer": "A-ROOM"})

    wall_segments = [
        ((0, 0), (10, 0)),
        ((10, 0), (10, 8)),
        ((10, 8), (0, 8)),
        ((0, 8), (0, 0)),
        ((5, 0), (5, 8)),
        ((5, 4), (10, 4)),
    ]
    total_len = 0.0
    for p1, p2 in wall_segments:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
        total_len += ((p2[0] - p1[0]) ** 2 + (p2[1] - p1[1]) ** 2) ** 0.5

    for pos in [(1.5, 0), (5, 1.5), (5, 5.5), (7, 4)]:
        msp.add_blockref("DOOR-FLS-900", pos, dxfattribs={"layer": "A-DOOR"})
    for pos in [(2.0, 8), (7.0, 0), (7.0, 8), (10, 2.0)]:
        msp.add_blockref("WIN-ALU-1200", pos, dxfattribs={"layer": "A-WINDOW"})
    msp.add_blockref("FIX-WC-STD", (9.0, 0.5), dxfattribs={"layer": "A-FIXTURE"})
    msp.add_blockref("FIX-BASIN", (9.0, 1.3), dxfattribs={"layer": "A-FIXTURE"})

    msp.add_text("LIVING 40m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((1.5, 4.0))
    msp.add_text("BEDROOM-1 20m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((6.2, 2.0))
    msp.add_text("BEDROOM-2 20m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((6.2, 6.0))
    doc.saveas(out_path)

    return _ref_total(
        [
            ("wall", "brick_wall_200mm", total_len * WALL_HEIGHT_M, "m2"),
            ("room", "vitrified_tile_flooring", 80.0, "m2"),
            ("door", "flush_door_900mm", 4.0, "nos"),
            ("window", "aluminum_sliding_1200mm", 4.0, "nos"),
            ("fixture", "wc_wall_hung", 1.0, "nos"),
            ("fixture", "wash_basin", 1.0, "nos"),
        ]
    )


def _generate_case_03_office(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    msp = doc.modelspace()

    # Open office 8m x 6m (48 m2) + Meeting room 4m x 6m (24 m2)
    msp.add_lwpolyline([(0, 0), (8, 0), (8, 6), (0, 6)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_lwpolyline([(8, 0), (12, 0), (12, 6), (8, 6)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_lwpolyline([(0, 0), (12, 0), (12, 6), (0, 6)], close=True, dxfattribs={"layer": "A-CEILING"})

    ext_walls = [((0, 0), (12, 0)), ((12, 0), (12, 6)), ((12, 6), (0, 6)), ((0, 6), (0, 0))]
    ext_len = 0.0
    for p1, p2 in ext_walls:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
        ext_len += ((p2[0] - p1[0]) ** 2 + (p2[1] - p1[1]) ** 2) ** 0.5

    msp.add_line((8, 0), (8, 6), dxfattribs={"layer": "A-WALL-DRY"})
    dry_len = 6.0

    msp.add_blockref("DOOR-GLS-1200", (8, 2.5), dxfattribs={"layer": "A-DOOR"})
    msp.add_blockref("DOOR-GLS-1200", (2.0, 0), dxfattribs={"layer": "A-DOOR"})
    for pos in [(3.0, 6), (6.0, 6), (9.5, 6)]:
        msp.add_blockref("WIN-ALU-1200", pos, dxfattribs={"layer": "A-WINDOW"})

    msp.add_text("OPEN BAY 48m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((2.5, 3.0))
    msp.add_text("MEETING ROOM 24m2", height=0.25, dxfattribs={"layer": "A-TEXT"}).set_placement((8.5, 3.0))
    doc.saveas(out_path)

    return _ref_total(
        [
            ("wall", "brick_wall_200mm", ext_len * WALL_HEIGHT_M, "m2"),
            ("wall", "drywall_partition_100mm", dry_len * WALL_HEIGHT_M, "m2"),
            ("room", "vitrified_tile_flooring", 72.0, "m2"),
            ("ceiling", "acoustic_grid_ceiling", 72.0, "m2"),
            ("door", "glass_door_1200mm", 2.0, "nos"),
            ("window", "aluminum_sliding_1200mm", 3.0, "nos"),
        ]
    )


def _generate_case_04_scanned_pdf(out_path: Path) -> dict:
    """Create a rasterized architectural plan PDF to test PDF rendering + OCR path."""
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)  # A4 landscape points

    # Draw clean floor plan onto a temporary page and rasterize it so it behaves like a scanned sheet.
    tmp = pymupdf.open()
    tpage = tmp.new_page(width=842, height=595)
    tpage.draw_rect(pymupdf.Rect(100, 120, 620, 440), color=(0, 0, 0), width=4)
    tpage.draw_line((360, 120), (360, 440), color=(0, 0, 0), width=3)
    tpage.draw_rect(pymupdf.Rect(200, 434, 260, 446), color=(0.8, 0.2, 0.1), width=2)
    tpage.draw_rect(pymupdf.Rect(460, 114, 520, 126), color=(0.1, 0.4, 0.8), width=2)
    tpage.insert_text((110, 80), "PROJECT: RETAIL KIOSK  |  UNITS: METERS  |  SCALE 1:50", fontsize=14)
    tpage.insert_text((160, 270), "ZONE A - 20 m2", fontsize=13)
    tpage.insert_text((420, 270), "ZONE B - 20 m2", fontsize=13)
    tpage.insert_text((110, 490), "WALL: 200mm brick_wall_200mm, total 84 m2", fontsize=11)
    tpage.insert_text((110, 512), "DOOR: 2 nos flush_door_900mm  |  WINDOW: 1 nos aluminum_sliding_1200mm", fontsize=11)
    pix = tpage.get_pixmap(dpi=150)
    tmp.close()

    page.insert_image(page.rect, pixmap=pix)
    doc.save(out_path)
    doc.close()

    return _ref_total(
        [
            ("wall", "brick_wall_200mm", 84.0, "m2"),
            ("room", "vitrified_tile_flooring", 40.0, "m2"),
            ("door", "flush_door_900mm", 2.0, "nos"),
            ("window", "aluminum_sliding_1200mm", 1.0, "nos"),
        ]
    )


def _generate_case_05_corrupted_edge_pdf(out_path: Path) -> dict:
    """Create an intentionally ambiguous/unscaled PDF to exercise HITL interrupt escalation."""
    doc = pymupdf.open()
    page = doc.new_page(width=612, height=400)
    page.insert_text((40, 60), "SKETCH NOTE - UNSCALED DRAFT", fontsize=16)
    page.insert_text((40, 100), "SCALE: MISSING / UNKNOWN UNITS", fontsize=12)
    page.insert_text((40, 140), "Unlabeled opening near east wall; confirm width manually.", fontsize=11)
    page.draw_line((80, 220), (420, 220), color=(0.3, 0.3, 0.3), width=2)
    page.draw_line((420, 220), (420, 320), color=(0.3, 0.3, 0.3), width=1)
    doc.save(out_path)
    doc.close()

    return {
        "currency": os.getenv("DEFAULT_CURRENCY", "INR"),
        "expected_elements": [],
        "expected_subtotal": 0.0,
        "expected_grand_total": 0.0,
        "expects_hitl_interrupt": True,
        "expected_hitl_codes": ["SCALE_UNKNOWN_REVIEW"],
        "expected_max_retries": 0,
    }


def _rot(x: float, y: float, deg: float) -> tuple[float, float]:
    rad = math.radians(deg)
    c, s = math.cos(rad), math.sin(rad)
    return (round(x * c - y * s, 6), round(x * s + y * c, 6))


def _add_block_with_attribs(
    doc: ezdxf.document.Drawing,
    msp,
    block_name: str,
    insert_pt: tuple[float, float],
    *,
    layer: str,
    attribs: dict[str, str],
    rotation: float = 0.0,
) -> None:
    if block_name not in doc.blocks:
        _ensure_block(doc, block_name, 0.9, 0.2)
    bref = msp.add_blockref(block_name, insert_pt, dxfattribs={"layer": layer, "rotation": rotation})
    for idx, (tag, val) in enumerate(attribs.items()):
        att = bref.add_attrib(tag, val, insert=(insert_pt[0], insert_pt[1] + 0.1 * idx))
        att.dxf.height = 0.12


def _generate_adv_01_imperial_ft(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    doc.header["$INSUNITS"] = 2  # Feet
    msp = doc.modelspace()
    # 20 ft x 15 ft studio -> 6.096 m x 4.572 m = 27.87 m2, perim 70 ft = 21.336 m -> 64.01 m2 wall
    msp.add_lwpolyline([(0, 0), (20, 0), (20, 15), (0, 15)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (20, 0)), ((20, 0), (20, 15)), ((20, 15), (0, 15)), ((0, 15), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", (8, 0), dxfattribs={"layer": "A-DOOR"})
    msp.add_blockref("WIN-ALU-1200", (8, 15), dxfattribs={"layer": "A-WINDOW"})
    doc.saveas(out_path)
    ft = 0.3048
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", round(70.0 * ft * WALL_HEIGHT_M, 2), "m2"),
                ("room", "vitrified_tile_flooring", round(20.0 * ft * 15.0 * ft, 2), "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["imperial", "feet"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_02_imperial_in(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    doc.header["$INSUNITS"] = 1  # Inches
    msp = doc.modelspace()
    # 240 in x 160 in -> 6.096 m x 4.064 m = 24.77 m2, perim 800 in = 20.32 m -> 60.96 m2 wall
    msp.add_lwpolyline([(0, 0), (240, 0), (240, 160), (0, 160)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (240, 0)), ((240, 0), (240, 160)), ((240, 160), (0, 160)), ((0, 160), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", (100, 0), dxfattribs={"layer": "A-DOOR"})
    msp.add_blockref("WIN-ALU-1200", (100, 160), dxfattribs={"layer": "A-WINDOW"})
    doc.saveas(out_path)
    inch = 0.0254
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", round(800.0 * inch * WALL_HEIGHT_M, 2), "m2"),
                ("room", "vitrified_tile_flooring", round(240.0 * inch * 160.0 * inch, 2), "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["imperial", "inches"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_03_mislabeled_mm_as_m(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    doc.header["$INSUNITS"] = 6  # Intentionally mislabeled as meters while geometry is mm!
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (6000, 0), (6000, 4000), (0, 4000)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (6000, 0)), ((6000, 0), (6000, 4000)), ((6000, 4000), (0, 4000)), ((0, 4000), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    dim1 = msp.add_linear_dim(base=(3000, -500), p1=(0, 0), p2=(6000, 0), text="6000mm")
    dim1.render()
    dim2 = msp.add_linear_dim(base=(-500, 2000), p1=(0, 0), p2=(0, 4000), angle=90, text="4000mm")
    dim2.render()
    msp.add_blockref("DOOR-FLS-900", (2500, 0), dxfattribs={"layer": "A-DOOR"})
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 20.0 * WALL_HEIGHT_M, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["scale_mismatch", "auto_normalize"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_04_conflicting_scale(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    doc.header["$INSUNITS"] = 6
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (6, 0)), ((6, 0), (6, 4)), ((6, 4), (0, 4)), ((0, 4), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    # Deliberately contradictory DIMENSION labels (ratio 1.0 vs 2.0) -> SCALE_UNKNOWN_REVIEW
    msp.add_linear_dim(base=(3, -0.5), p1=(0, 0), p2=(6, 0), text="6000mm").render()
    msp.add_linear_dim(base=(3, 4.5), p1=(0, 4), p2=(6, 4), text="12000mm").render()
    doc.saveas(out_path)
    return {
        "currency": os.getenv("DEFAULT_CURRENCY", "INR"),
        "expected_elements": [],
        "expected_subtotal": 0.0,
        "expected_grand_total": 0.0,
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["scale_conflict", "hitl"],
        "expects_hitl_interrupt": True,
        "expected_hitl_codes": ["SCALE_UNKNOWN_REVIEW"],
        "expected_max_retries": 0,
    }


def _generate_adv_05_unclosed_gaps_3mm(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    msp = doc.modelspace()
    # 6m x 4m walls with <= 2.83mm Euclidean corner gaps (snaps cleanly at SNAP_TOLERANCE_MM=3.0).
    msp.add_line((0.0, 0.0), (6.0, 0.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6.002, 0.0), (6.002, 4.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6.0, 4.002), (0.0, 4.002), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((0.002, 4.0), (0.002, 0.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", (2.5, 0.0), dxfattribs={"layer": "A-DOOR"})
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 60.0, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["shapely", "unclosed_gaps"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_06_nonstandard_layers(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    doc.layers.add("ARCH_MASONRY_INT", color=1)
    doc.layers.add("DR_TIMBER_900", color=2)
    doc.layers.add("Z_SLAB_AREA", color=5)
    msp = doc.modelspace()
    msp.add_line((0, 0), (6, 0), dxfattribs={"layer": "ARCH_MASONRY_INT"})
    msp.add_line((6, 0), (6, 4), dxfattribs={"layer": "ARCH_MASONRY_INT"})
    msp.add_line((6, 4), (0, 4), dxfattribs={"layer": "ARCH_MASONRY_INT"})
    msp.add_line((0, 4), (0, 0), dxfattribs={"layer": "ARCH_MASONRY_INT"})
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "Z_SLAB_AREA"})
    _ensure_block(doc, "BLK_TIMBER_01", 0.9, 0.2)
    msp.add_blockref("BLK_TIMBER_01", (2.5, 0), dxfattribs={"layer": "DR_TIMBER_900"})
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 60.0, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["nonstandard_layers", "layer_alias"],
        "suggested_aliases": [
            {"layer_pattern": "ARCH_MASONRY_INT", "category": "wall", "subtype": "brick_wall_200mm"},
            {"layer_pattern": "Z_SLAB_AREA", "category": "room", "subtype": "vitrified_tile_flooring"},
            {"layer_pattern": "DR_TIMBER_900", "category": "door", "subtype": "flush_door_900mm"},
        ],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_07_rotated_viewport(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    msp = doc.modelspace()
    deg = 30.0
    corners = [_rot(x, y, deg) for x, y in [(0, 0), (6, 0), (6, 4), (0, 4)]]
    msp.add_lwpolyline(corners, close=True, dxfattribs={"layer": "A-ROOM"})
    for i in range(4):
        msp.add_line(corners[i], corners[(i + 1) % 4], dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", _rot(2.5, 0.0, deg), dxfattribs={"layer": "A-DOOR", "rotation": deg})
    msp.add_blockref("WIN-ALU-1200", _rot(2.4, 4.0, deg), dxfattribs={"layer": "A-WINDOW", "rotation": deg})
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 60.0, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["rotated_geometry"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_08_door_schedule_attribs(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    _ensure_block(doc, "DOOR-PNL-1000", 1.0, 0.2)
    _ensure_block(doc, "WIN-UPVC-1500", 1.5, 0.2)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (6, 0)), ((6, 0), (6, 4)), ((6, 4), (0, 4)), ((0, 4), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    _add_block_with_attribs(
        doc, msp, "DOOR-PNL-1000", (2.0, 0.0), layer="A-DOOR",
        attribs={"TAG": "D1", "WIDTH": "2400mm", "HEIGHT": "2100mm", "SPEC": "teak_panel_door_1000mm"},
    )
    _add_block_with_attribs(
        doc, msp, "WIN-UPVC-1500", (2.0, 4.0), layer="A-WINDOW",
        attribs={"TAG": "W1", "WIDTH": "1800mm", "HEIGHT": "1500mm", "SPEC": "upvc_dgu_1500mm"},
    )
    msp.add_text("DOOR SCHEDULE: D1 2400x2100 teak_panel_door_1000mm", height=0.2, dxfattribs={"layer": "A-TEXT"}).set_placement((0.5, 5.2))
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 60.0, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "teak_panel_door_1000mm", 1.0, "nos"),
                ("window", "upvc_dgu_1500mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["attribs", "schedule"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_09_multipage_mixed_pdf(out_path: Path) -> dict:
    doc = pymupdf.open()
    # Page 1: vector annotations
    p1 = doc.new_page(width=842, height=595)
    p1.insert_text((60, 70), "MULTIPAGE FLOORPLAN - UNITS: METERS | SCALE 1:50", fontsize=14)
    p1.draw_rect(pymupdf.Rect(80, 110, 560, 410), color=(0, 0, 0), width=3)
    p1.insert_text((100, 260), "OFFICE HALL 48 m2", fontsize=12)
    p1.insert_text((80, 450), "WALL: 72 m2 brick_wall_200mm | FLOOR: 48 m2 vitrified_tile_flooring", fontsize=11)

    # Page 2: rasterized wing plan
    tmp = pymupdf.open()
    tp = tmp.new_page(width=842, height=595)
    tp.draw_rect(pymupdf.Rect(100, 120, 420, 360), color=(0, 0, 0), width=3)
    tp.insert_text((110, 90), "SHEET 2 - ANNEX (RASTER SCAN) UNITS: METERS", fontsize=13)
    tp.insert_text((110, 400), "DOOR: 2 nos flush_door_900mm | WINDOW: 2 nos aluminum_sliding_1200mm", fontsize=11)
    pix = tp.get_pixmap(dpi=150)
    tmp.close()
    p2 = doc.new_page(width=842, height=595)
    p2.insert_image(p2.rect, pixmap=pix)

    # Page 3: door schedule table
    p3 = doc.new_page(width=842, height=595)
    p3.insert_text((60, 70), "SHEET 3 - DOOR & WINDOW SCHEDULE", fontsize=14)
    p3.insert_text((60, 120), "D1 | 900x2100mm | flush_door_900mm | Qty: 2", fontsize=11)
    p3.insert_text((60, 150), "W1 | 1200x1200mm | aluminum_sliding_1200mm | Qty: 2", fontsize=11)
    doc.save(out_path)
    doc.close()

    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 72.0, "m2"),
                ("room", "vitrified_tile_flooring", 48.0, "m2"),
                ("door", "flush_door_900mm", 2.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 2.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "mixed",
        "tags": ["multipage", "mixed_pdf"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_10_dense_raster_labels_pdf(out_path: Path) -> dict:
    doc = pymupdf.open()
    page = doc.new_page(width=842, height=595)
    tmp = pymupdf.open()
    tp = tmp.new_page(width=842, height=595)
    tp.draw_rect(pymupdf.Rect(50, 60, 790, 520), color=(0, 0, 0), width=2)
    tp.insert_text((60, 42), "DENSE ANNOTATION SCAN - UNITS: METERS - SCALE 1:100", fontsize=10)
    labels = [
        (70, 110, "W-101 200mm brick_wall_200mm 45.0 m2"),
        (450, 110, "W-102 200mm brick_wall_200mm 45.0 m2"),
        (70, 260, "RM-101 vitrified_tile_flooring 36.0 m2"),
        (450, 260, "D-101 2 nos flush_door_900mm"),
        (70, 410, "WIN-101 2 nos aluminum_sliding_1200mm"),
        (450, 410, "FIX-101 1 nos wc_wall_hung"),
    ]
    for x, y, txt in labels:
        tp.insert_text((x, y), txt, fontsize=8.5)
    pix = tp.get_pixmap(dpi=200)
    tmp.close()
    page.insert_image(page.rect, pixmap=pix)
    doc.save(out_path)
    doc.close()
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 90.0, "m2"),
                ("room", "vitrified_tile_flooring", 36.0, "m2"),
                ("door", "flush_door_900mm", 2.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 2.0, "nos"),
                ("fixture", "wc_wall_hung", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "raster",
        "tags": ["raster", "ocr_stress"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_11_out_of_catalog_specialty(out_path: Path) -> dict:
    doc = _new_metric_dxf()
    _ensure_block(doc, "FIX-CHILLER-50TR", 2.5, 1.5)
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (6, 0)), ((6, 0), (6, 4)), ((6, 4), (0, 4)), ((0, 4), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    _add_block_with_attribs(
        doc, msp, "FIX-CHILLER-50TR", (1.5, 1.5), layer="A-FIXTURE",
        attribs={"TAG": "CH1", "SPEC": "centrifugal_chiller_50tr"},
    )
    doc.saveas(out_path)
    return {
        "currency": os.getenv("DEFAULT_CURRENCY", "INR"),
        "expected_elements": [
            {"category": "wall", "subtype": "brick_wall_200mm", "quantity": 60.0, "unit": "m2", "rate_code": "WALL-BRK-200"},
            {"category": "room", "subtype": "vitrified_tile_flooring", "quantity": 24.0, "unit": "m2", "rate_code": "FLR-TILE-600"},
            {"category": "other", "subtype": "centrifugal_chiller_50tr", "quantity": 1.0, "unit": "nos", "rate_code": "UNRESOLVED"},
        ],
        "expected_subtotal": 0.0,
        "expected_grand_total": 0.0,
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["catalog_miss", "hitl", "specialty_item"],
        "expects_hitl_interrupt": True,
        "expected_hitl_codes": ["CATALOG_MISS_REVIEW"],
        "expected_max_retries": 0,
    }


def _generate_adv_12_large_120_elements(out_path: Path) -> dict:
    """Multi-wing commercial plan with 122 distinct extracted elements (unique TAG ATTRIBs)."""
    doc = _new_metric_dxf()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (40, 0), (40, 20), (0, 20)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (40, 0)), ((40, 0), (40, 20)), ((40, 20), (0, 20)), ((0, 20), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})

    # 40 distinct doors + 40 distinct windows + 40 distinct WC fixtures + 1 wall + 1 room = 122 elements
    for i in range(40):
        x = 1.0 + (i % 20) * 1.8
        y = 0.0 if i < 20 else 10.0
        _add_block_with_attribs(
            doc, msp, "DOOR-FLS-900", (x, y), layer="A-DOOR",
            attribs={"TAG": f"D-{i+1:03d}"},
        )
        _add_block_with_attribs(
            doc, msp, "WIN-ALU-1200", (x, 20.0 if i < 20 else 15.0), layer="A-WINDOW",
            attribs={"TAG": f"W-{i+1:03d}"},
        )
        _add_block_with_attribs(
            doc, msp, "FIX-WC-STD", (x, 4.0 if i < 20 else 12.0), layer="A-FIXTURE",
            attribs={"TAG": f"F-{i+1:03d}"},
        )
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 120.0 * WALL_HEIGHT_M, "m2"),
                ("room", "vitrified_tile_flooring", 800.0, "m2"),
                ("door", "flush_door_900mm", 40.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 40.0, "nos"),
                ("fixture", "wc_wall_hung", 40.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["scale_120", "partitioning"],
        "expected_min_elements": 120,
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_13_nested_blocks(out_path: Path) -> dict:
    """Composite apartment unit block containing nested doors, windows, and fixtures (2x incl. 90 deg rotation)."""
    doc = _new_metric_dxf()
    if "APT_SUITE_BLK" not in doc.blocks:
        suite = doc.blocks.new(name="APT_SUITE_BLK")
        suite.add_blockref("DOOR-FLS-900", (1.0, 0.0), dxfattribs={"layer": "A-DOOR"})
        suite.add_blockref("WIN-ALU-1200", (2.0, 4.0), dxfattribs={"layer": "A-WINDOW"})
        suite.add_blockref("FIX-WC-STD", (0.5, 3.0), dxfattribs={"layer": "A-FIXTURE"})
        suite.add_blockref("FIX-BASIN", (1.5, 3.0), dxfattribs={"layer": "A-FIXTURE"})
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (12, 0), (12, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (12, 0)), ((12, 0), (12, 4)), ((12, 4), (0, 4)), ((0, 4), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("APT_SUITE_BLK", (0.0, 0.0), dxfattribs={"layer": "A-UNIT"})
    msp.add_blockref("APT_SUITE_BLK", (10.0, 0.0), dxfattribs={"layer": "A-UNIT", "rotation": 90.0})
    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 32.0 * WALL_HEIGHT_M, "m2"),
                ("room", "vitrified_tile_flooring", 48.0, "m2"),
                ("door", "flush_door_900mm", 2.0, "nos"),
                ("window", "aluminum_sliding_1200mm", 2.0, "nos"),
                ("fixture", "wc_wall_hung", 2.0, "nos"),
                ("fixture", "wash_basin", 2.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["nested_blocks", "rotation"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_14_hatched_rooms(out_path: Path) -> dict:
    """HATCH-only room boundaries (30 m2 with 1 m2 column island = 29 m2, plus 12 m2 => 41 m2); zero A-ROOM polylines."""
    doc = _new_metric_dxf()
    msp = doc.modelspace()
    # Non-enclosing wall lines (no closed wall ring, so HATCH fallback handles room area cleanly).
    msp.add_line((0, 0), (6, 0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6, 0), (6, 5), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((7, 0), (11, 0), dxfattribs={"layer": "A-WALL-BRK"})

    h1 = msp.add_hatch(color=5, dxfattribs={"layer": "A-ROOM"})
    h1.paths.add_polyline_path([(0, 0), (6, 0), (6, 5), (0, 5)], is_closed=True)
    h1.paths.add_polyline_path([(2, 2), (3, 2), (3, 3), (2, 3)], is_closed=True)

    h2 = msp.add_hatch(color=5, dxfattribs={"layer": "A-ROOM"})
    h2.paths.add_polyline_path([(7, 0), (11, 0), (11, 3), (7, 3)], is_closed=True)

    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 15.0 * WALL_HEIGHT_M, "m2"),
                ("room", "vitrified_tile_flooring", 41.0, "m2"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["hatch_fallback", "island_hole"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def _generate_adv_15_xref_paperspace(out_path: Path) -> dict:
    """Valid MODELSPACE studio + unresolved XREF block + PAPERSPACE fake duplicate geometry (must be ignored)."""
    doc = _new_metric_dxf()
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (6, 0), (6, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    for p1, p2 in [((0, 0), (6, 0)), ((6, 0), (6, 4)), ((6, 4), (0, 4)), ((0, 4), (0, 0))]:
        msp.add_line(p1, p2, dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", (2.0, 0.0), dxfattribs={"layer": "A-DOOR"})

    # Add unresolved external reference block record (DXF group 70 bit 4 = XREF on BLOCK entity).
    xref_blk = doc.blocks.new(name="EXT_GRID_XREF")
    xref_blk.block.dxf.flags = int(xref_blk.block.dxf.flags or 0) | 4
    xref_blk.block.dxf.xref_path = "missing_refs/site_grid.dwg"

    # Add PAPERSPACE layout with fake title-block walls & doors that MUST be excluded from BOQ.
    psp = doc.paperspace()
    psp.add_line((0, 0), (100, 0), dxfattribs={"layer": "A-WALL-BRK"})
    psp.add_line((0, 0), (0, 70), dxfattribs={"layer": "A-WALL-BRK"})
    psp.add_blockref("DOOR-FLS-900", (10.0, 10.0), dxfattribs={"layer": "A-DOOR"})
    psp.add_blockref("DOOR-FLS-900", (20.0, 10.0), dxfattribs={"layer": "A-DOOR"})
    psp.add_text("TITLE BLOCK: SHEET A-101", dxfattribs={"layer": "A-TEXT"})

    doc.saveas(out_path)
    return {
        **_ref_total(
            [
                ("wall", "brick_wall_200mm", 20.0 * WALL_HEIGHT_M, "m2"),
                ("room", "vitrified_tile_flooring", 24.0, "m2"),
                ("door", "flush_door_900mm", 1.0, "nos"),
            ]
        ),
        "suite": "adversarial",
        "modality": "vector",
        "tags": ["xref_warning", "paperspace_filter"],
        "expects_hitl_interrupt": False,
        "expected_hitl_codes": [],
        "expected_max_retries": 2,
    }


def generate_all_samples(
    out_dir: Path = SAMPLES_DIR,
    *,
    include_adversarial: bool = True,
    overwrite_baseline: bool = False,
) -> dict:
    init_rates_db()
    out_dir.mkdir(parents=True, exist_ok=True)

    baseline_specs = [
        ("case_01_studio.dxf", "1-room studio apartment (DXF metric)", "vector", _generate_case_01_studio),
        ("case_02_2bhk.dxf", "2BHK residential floor plan (DXF metric)", "vector", _generate_case_02_2bhk),
        ("case_03_office.dxf", "Small office suite with drywall & glass doors (DXF metric)", "vector", _generate_case_03_office),
        ("case_04_scanned_plan.pdf", "Rasterized retail kiosk plan (PDF OCR/vision path)", "raster", _generate_case_04_scanned_pdf),
        ("case_05_corrupted_edge.pdf", "Unscaled/ambiguous draft PDF (HITL interrupt edge case)", "vector", _generate_case_05_corrupted_edge_pdf),
    ]

    manifest: dict[str, dict] = {}
    for fname, desc, modality, fn in baseline_specs:
        fp = out_dir / fname
        if fp.exists() and not overwrite_baseline:
            # Compute ground truth deterministically without churning existing tracked binary/DXF timestamps.
            meta = fn(out_dir / f".tmp_{fname}")
            (out_dir / f".tmp_{fname}").unlink(missing_ok=True)
        else:
            meta = fn(fp)
        manifest[fname] = {
            "file_path": fp.as_posix(),
            "description": desc,
            "suite": "baseline",
            "modality": modality,
            "tags": ["baseline"],
            "expects_hitl_interrupt": bool(meta.get("expects_hitl_interrupt", False)),
            "expected_hitl_codes": meta.get("expected_hitl_codes", []),
            "expected_max_retries": meta.get("expected_max_retries", 2),
            **meta,
        }

    if include_adversarial:
        adv_specs = [
            ("adv_01_imperial_ft.dxf", "Imperial feet DXF ($INSUNITS=2)", _generate_adv_01_imperial_ft),
            ("adv_02_imperial_in.dxf", "Imperial inches DXF ($INSUNITS=1)", _generate_adv_02_imperial_in),
            ("adv_03_mislabeled_mm_as_m.dxf", "Mislabeled mm-as-m DXF with consistent DIMENSIONs", _generate_adv_03_mislabeled_mm_as_m),
            ("adv_04_conflicting_scale.dxf", "Conflicting DIMENSIONs -> SCALE_UNKNOWN_REVIEW", _generate_adv_04_conflicting_scale),
            ("adv_05_unclosed_gaps_3mm.dxf", "Unclosed 3mm gaps -> shapely snap & polygonize", _generate_adv_05_unclosed_gaps_3mm),
            ("adv_06_nonstandard_layers.dxf", "Non-standard firm CAD layers for alias override", _generate_adv_06_nonstandard_layers),
            ("adv_07_rotated_viewport.dxf", "30-degree rotated floor plan & blocks", _generate_adv_07_rotated_viewport),
            ("adv_08_door_schedule_attribs.dxf", "INSERT ATTRIBs & door/window schedule specs", _generate_adv_08_door_schedule_attribs),
            ("adv_09_multipage_mixed.pdf", "3-page mixed vector/raster/schedule PDF", _generate_adv_09_multipage_mixed_pdf),
            ("adv_10_dense_raster_labels.pdf", "High-density small-font scanned PDF (tiled OCR)", _generate_adv_10_dense_raster_labels_pdf),
            ("adv_11_out_of_catalog_specialty.dxf", "Out-of-catalog DXF FIX-CHILLER-50TR -> CATALOG_MISS_REVIEW", _generate_adv_11_out_of_catalog_specialty),
            ("adv_12_large_120_elements.dxf", "122-element commercial plan exercising partitioning", _generate_adv_12_large_120_elements),
            ("adv_13_nested_blocks.dxf", "Nested composite INSERT blocks with rotation", _generate_adv_13_nested_blocks),
            ("adv_14_hatched_rooms.dxf", "HATCH-only room boundaries with column island hole", _generate_adv_14_hatched_rooms),
            ("adv_15_xref_paperspace.dxf", "Unresolved XREF warning + ignored PAPERSPACE title block", _generate_adv_15_xref_paperspace),
        ]
        for fname, desc, fn in adv_specs:
            fp = out_dir / fname
            meta = fn(fp)
            manifest[fname] = {
                "file_path": fp.as_posix(),
                "description": desc,
                **meta,
            }

    gt_path = out_dir / "ground_truth.json"
    gt_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    data = generate_all_samples()
    for name, meta in data.items():
        print(
            f"Generated {name} [{meta.get('suite', 'baseline')}/{meta.get('modality', 'vector')}]: "
            f"subtotal={meta['expected_subtotal']:.2f} {meta['currency']}, "
            f"grand_total={meta['expected_grand_total']:.2f}, "
            f"hitl={meta.get('expects_hitl_interrupt', False)}"
        )

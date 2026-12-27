"""Synthetic CAD blueprint generator producing 5 benchmark test cases (3 .dxf + 2 .pdf).

Generates:
  1. samples/case_01_studio.dxf        - 1-room studio apartment
  2. samples/case_02_2bhk.dxf          - 2BHK residential floor plan
  3. samples/case_03_office.dxf        - Small office suite with drywall & glass doors
  4. samples/case_04_scanned_plan.pdf  - Rasterized floor plan PDF (OCR + vision path)
  5. samples/case_05_corrupted_edge.pdf- Sparse/unscaled ambiguous PDF (HITL edge case)
  6. samples/ground_truth.json         - Expected categories, counts, & reference totals
"""

from __future__ import annotations

import json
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
    }


def generate_all_samples(out_dir: Path = SAMPLES_DIR) -> dict:
    init_rates_db()
    out_dir.mkdir(parents=True, exist_ok=True)

    manifest = {
        "case_01_studio.dxf": {
            "file_path": str(out_dir / "case_01_studio.dxf"),
            "description": "1-room studio apartment (DXF metric)",
            **_generate_case_01_studio(out_dir / "case_01_studio.dxf"),
        },
        "case_02_2bhk.dxf": {
            "file_path": str(out_dir / "case_02_2bhk.dxf"),
            "description": "2BHK residential floor plan (DXF metric)",
            **_generate_case_02_2bhk(out_dir / "case_02_2bhk.dxf"),
        },
        "case_03_office.dxf": {
            "file_path": str(out_dir / "case_03_office.dxf"),
            "description": "Small office suite with drywall & glass doors (DXF metric)",
            **_generate_case_03_office(out_dir / "case_03_office.dxf"),
        },
        "case_04_scanned_plan.pdf": {
            "file_path": str(out_dir / "case_04_scanned_plan.pdf"),
            "description": "Rasterized retail kiosk plan (PDF OCR/vision path)",
            **_generate_case_04_scanned_pdf(out_dir / "case_04_scanned_plan.pdf"),
        },
        "case_05_corrupted_edge.pdf": {
            "file_path": str(out_dir / "case_05_corrupted_edge.pdf"),
            "description": "Unscaled/ambiguous draft PDF (HITL interrupt edge case)",
            **_generate_case_05_corrupted_edge_pdf(out_dir / "case_05_corrupted_edge.pdf"),
        },
    }

    gt_path = out_dir / "ground_truth.json"
    gt_path.write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return manifest


if __name__ == "__main__":
    data = generate_all_samples()
    for name, meta in data.items():
        print(
            f"Generated {name}: subtotal={meta['expected_subtotal']:.2f} {meta['currency']}, "
            f"grand_total={meta['expected_grand_total']:.2f}, "
            f"hitl={meta.get('expects_hitl_interrupt', False)}"
        )

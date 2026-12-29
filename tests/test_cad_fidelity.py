"""Feature 002 CPU tests: .dwg adapter, shapely snapping/IS 1200, scale checks, schedules, tiled OCR & anchors."""

from __future__ import annotations

import math
import subprocess
import sys
from pathlib import Path
from unittest.mock import MagicMock, patch

import ezdxf
import pymupdf
import pytest
from fastapi.testclient import TestClient
from PIL import Image

import intake_chain
from server import app


def test_dwg_upload_returns_422_when_converter_missing(tmp_path: Path) -> None:
    client = TestClient(app)
    with patch.object(intake_chain, "locate_dwg_converter", return_value=None):
        resp = client.post(
            "/generate-boq/upload",
            files={"file": ("sample.dwg", b"AC1032FAKE", "application/acad")},
        )
    assert resp.status_code == 422
    body = resp.json()
    assert body["error_code"] == "DWG_CONVERTER_MISSING"
    assert "ODA File Converter" in body["install_hint"]


def test_dwg_converter_timeout_and_failure(tmp_path: Path) -> None:
    dwg = tmp_path / "plan.dwg"
    dwg.write_bytes(b"AC1032FAKE")

    with (
        patch.object(intake_chain, "locate_dwg_converter", return_value=("oda", "ODAFileConverter.exe")),
        patch("intake_chain.subprocess.run", side_effect=subprocess.TimeoutExpired(cmd="oda", timeout=30)),
    ):
        with pytest.raises(intake_chain.DWGConversionError) as exc_info:
            intake_chain.convert_dwg_to_dxf_cpu(dwg, tmp_path / "out_to")
        assert exc_info.value.code == "DWG_CONVERSION_FAILED"

    bad_proc = MagicMock(returncode=2, stdout="", stderr="corrupt dwg")
    with (
        patch.object(intake_chain, "locate_dwg_converter", return_value=("librecad", "dwg2dxf")),
        patch("intake_chain.subprocess.run", return_value=bad_proc),
    ):
        with pytest.raises(intake_chain.DWGConversionError) as exc_info:
            intake_chain.convert_dwg_to_dxf_cpu(dwg, tmp_path / "out_bad")
        assert exc_info.value.code == "DWG_CONVERSION_FAILED"


def test_dwg_converter_happy_path_oda(tmp_path: Path) -> None:
    dwg = tmp_path / "happy.dwg"
    dwg.write_bytes(b"AC1032FAKE")
    out_dir = tmp_path / "conv"

    def fake_run(cmd, **_kwargs):
        # Write a tiny valid DXF at ODA's expected output location (<out_dir>/out/happy.dxf)
        dxf_out = Path(cmd[2]) / "happy.dxf"
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = 6
        doc.layers.add("A-WALL-BRK")
        doc.modelspace().add_line((0, 0), (5, 0), dxfattribs={"layer": "A-WALL-BRK"})
        doc.saveas(dxf_out)
        return MagicMock(returncode=0, stdout="", stderr="")

    with (
        patch.object(intake_chain, "locate_dwg_converter", return_value=("oda", "ODAFileConverter.exe")),
        patch("intake_chain.subprocess.run", side_effect=fake_run),
    ):
        parsed = intake_chain.parse_geometry_cpu({"file_path": str(dwg), "run_vision": False})
    assert parsed["drawing_type"] == "dxf"
    assert len(parsed["cpu_elements"]) == 1
    assert parsed["cpu_elements"][0]["quantity"] == 15.0  # 5m * 3m height
    assert any("Converted from .dwg" in w for w in parsed["warnings"])


def test_shapely_snaps_3mm_gaps_and_polygonizes_room(tmp_path: Path) -> None:
    dxf_path = tmp_path / "gapped_room.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-WALL-BRK")
    msp = doc.modelspace()
    # 6m x 4m room with intentional <=3.0mm Euclidean gaps at corners, NO closed A-ROOM polyline
    msp.add_line((0.0, 0.0), (6.0, 0.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6.003, 0.0), (6.0, 4.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((6.0, 4.003), (0.0, 4.0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_line((0.0, 4.002), (0.0, 0.002), dxfattribs={"layer": "A-WALL-BRK"})
    doc.saveas(dxf_path)

    res = intake_chain.parse_geometry_cpu(
        {"file_path": str(dxf_path), "run_vision": False, "snap_tolerance_mm": 3.0}
    )
    rooms = [e for e in res["cpu_elements"] if e["category"] == "room"]
    assert len(rooms) == 1
    assert abs(rooms[0]["quantity"] - 24.0) / 24.0 <= 0.005


def test_bowtie_room_polygon_repaired_via_make_valid(tmp_path: Path) -> None:
    dxf_path = tmp_path / "bowtie.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-ROOM")
    # Self-intersecting bowtie polyline
    doc.modelspace().add_lwpolyline(
        [(0, 0), (4, 4), (4, 0), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"}
    )
    doc.saveas(dxf_path)
    res = intake_chain.parse_geometry_cpu({"file_path": str(dxf_path), "run_vision": False})
    assert any("Repaired" in w for w in res["warnings"])
    rooms = [e for e in res["cpu_elements"] if e["category"] == "room"]
    assert rooms and rooms[0]["quantity"] > 0


def test_is1200_opening_deduction_rules_and_clamp(tmp_path: Path) -> None:
    dxf_path = tmp_path / "deductions.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-WALL-BRK")
    doc.layers.add("A-DOOR")
    doc.layers.add("A-WINDOW")
    doc.blocks.new("DOOR-FLS-900")
    doc.blocks.new("WIN-ALU-1200")
    doc.blocks.new("WIN-SMALL")
    msp = doc.modelspace()
    # Single 4m wall => gross_area_m2 = 12.0 m2 (4 * 3)
    msp.add_line((0, 0), (4, 0), dxfattribs={"layer": "A-WALL-BRK"})
    # Door 0.9 x 2.1 = 1.89 m2 (>= 0.5 -> deducted)
    msp.add_blockref("DOOR-FLS-900", (1.0, 0.0), dxfattribs={"layer": "A-DOOR"})
    # Window 1.2 x 1.2 = 1.44 m2 (>= 0.5 -> deducted)
    msp.add_blockref("WIN-ALU-1200", (2.5, 0.0), dxfattribs={"layer": "A-WINDOW"})
    # Small ventilator 0.5 x 0.8 = 0.40 m2 (< 0.5 -> IGNORED per IS 1200!)
    small = msp.add_blockref("WIN-SMALL", (3.5, 0.0), dxfattribs={"layer": "A-WINDOW"})
    small.add_attrib("WIDTH", "500")
    small.add_attrib("HEIGHT", "800")
    doc.saveas(dxf_path)

    res = intake_chain.parse_geometry_cpu({"file_path": str(dxf_path), "run_vision": False})
    wall = [e for e in res["cpu_elements"] if e["category"] == "wall"][0]
    assert wall["gross_area_m2"] == 12.0
    assert wall["opening_deduction_m2"] == pytest.approx(3.33, abs=0.01)
    assert wall["net_area_m2"] == pytest.approx(8.67, abs=0.01)
    # Gross masonry quantity MUST be preserved by default (baseline invariant!)
    assert wall["quantity"] == 12.0
    assert any("IS 1200: ignored 1 opening" in w for w in res["warnings"])

    # Verify over-deduction clamping warning on short 0.5m wall (gross = 1.5 m2 < 1.89 m2 door)
    clamp_dxf = tmp_path / "clamp.dxf"
    cdoc = ezdxf.new("R2010")
    cdoc.header["$INSUNITS"] = 6
    cdoc.layers.add("A-WALL-BRK")
    cdoc.layers.add("A-DOOR")
    cdoc.blocks.new("DOOR-FLS-900")
    cmsp = cdoc.modelspace()
    cmsp.add_line((0, 0), (0.5, 0), dxfattribs={"layer": "A-WALL-BRK"})
    cmsp.add_blockref("DOOR-FLS-900", (0.2, 0.0), dxfattribs={"layer": "A-DOOR"})
    cdoc.saveas(clamp_dxf)
    cres = intake_chain.parse_geometry_cpu({"file_path": str(clamp_dxf), "run_vision": False})
    cwall = [e for e in cres["cpu_elements"] if e["category"] == "wall"][0]
    assert cwall["net_area_m2"] == 0.0
    assert any("OPENING_EXCEEDS_WALL" in w for w in cres["warnings"])


def test_dimension_scale_auto_normalize_and_conflict(tmp_path: Path) -> None:
    # 1. Consistent mm geometry mis-labeled as meters ($INSUNITS=6) -> auto-normalize to mm (0.001)
    mm_dxf = tmp_path / "mislabeled_mm.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # Wrong header (claims meters)
    doc.layers.add("A-WALL-BRK")
    msp = doc.modelspace()
    msp.add_line((0, 0), (6000, 0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_linear_dim(base=(0, -500), p1=(0, 0), p2=(6000, 0), text="6000mm").render()
    msp.add_linear_dim(base=(0, -900), p1=(0, 0), p2=(4000, 0), text="4000mm").render()
    doc.saveas(mm_dxf)

    res = intake_chain.parse_geometry_cpu({"file_path": str(mm_dxf), "run_vision": False})
    assert res["units_detected"] == "mm"
    assert res["scale_factor_to_m"] == pytest.approx(0.001, rel=1e-3)
    assert res["scale_source"] == "dxf_dimension"
    assert any("SCALE_AUTO_NORMALIZED" in w for w in res["warnings"])
    wall = [e for e in res["cpu_elements"] if e["category"] == "wall"][0]
    assert wall["gross_area_m2"] == 18.0  # 6m * 3m

    # 2. Conflicting DIMENSION ratios (>5% divergence) -> escalate units='unknown' + candidates
    conf_dxf = tmp_path / "conflict.dxf"
    cdoc = ezdxf.new("R2010")
    cdoc.header["$INSUNITS"] = 6
    cmsp = cdoc.modelspace()
    cmsp.add_linear_dim(base=(0, -2), p1=(0, 0), p2=(6, 0), text="6m").render()
    cmsp.add_linear_dim(base=(0, -4), p1=(0, 0), p2=(6, 0), text="12m").render()
    cdoc.saveas(conf_dxf)

    cres = intake_chain.parse_geometry_cpu({"file_path": str(conf_dxf), "run_vision": False})
    assert cres["units_detected"] == "unknown"
    assert len(cres["candidate_scale_ratios"]) >= 2
    assert any("SCALE_CONFLICT" in w for w in cres["warnings"])


def test_insert_attrib_schedule_extraction(tmp_path: Path) -> None:
    dxf_path = tmp_path / "schedule.dxf"
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-DOOR")
    doc.blocks.new("DOOR-CUSTOM")
    ins = doc.modelspace().add_blockref("DOOR-CUSTOM", (1.0, 0.0), dxfattribs={"layer": "A-DOOR"})
    ins.add_attrib("TAG", "D1")
    ins.add_attrib("WIDTH", "1000")
    ins.add_attrib("HEIGHT", "2400")
    ins.add_attrib("SPEC", "teak_panel_door_1000mm")
    doc.saveas(dxf_path)

    res = intake_chain.parse_geometry_cpu({"file_path": str(dxf_path), "run_vision": False})
    assert len(res["schedule_entries"]) == 1
    assert res["schedule_entries"][0]["tag"] == "D1"
    door = res["cpu_elements"][0]
    assert door["schedule_tag"] == "D1"
    assert door["width_m"] == 1.0
    assert door["height_m"] == 2.4
    assert door["subtype"] == "teak_panel_door_1000mm"


def test_tiled_ocr_slicing_dedupe_and_pdf_anchors(tmp_path: Path) -> None:
    assert intake_chain.DEFAULT_MAX_PDF_PAGES == 10

    img_path = tmp_path / "dense_sheet.png"
    Image.new("RGB", (800, 600), color="white").save(img_path)
    tiles = intake_chain._slice_image_tiles(str(img_path), grid=2, overlap_frac=0.15)
    assert len(tiles) == 4
    for _, tp in tiles:
        assert tp.exists()
        tp.unlink()

    deduped = intake_chain._dedupe_ocr_lines(["ZONE A - 20 m2", "zone a - 20 m2", "DOOR: 2 nos"])
    assert deduped == ["ZONE A - 20 m2", "DOOR: 2 nos"]

    fake_ocr = MagicMock()
    fake_ocr.predict.side_effect = [
        [{"rec_texts": ["SCALE 1:50", "ZONE A 20 m2"]}],
        [{"rec_texts": ["ZONE A 20 m2", "DOOR: 2 nos"]}],
        [{"rec_texts": ["WALL: 84 m2"]}],
        [{"rec_texts": ["WINDOW: 1 nos"]}],
    ]
    with patch.object(intake_chain, "_get_cpu_paddleocr", return_value=fake_ocr):
        lines = intake_chain._run_tiled_paddleocr_cpu([str(img_path)], tile_enabled=True)
    assert fake_ocr.predict.call_count == 4
    assert lines == ["SCALE 1:50", "ZONE A 20 m2", "DOOR: 2 nos", "WALL: 84 m2", "WINDOW: 1 nos"]

    # Anchor scale proposal from printed scale bar text (locked C1: PDF-pt-to-meter = (0.0254/72)*N)
    anchors = intake_chain._detect_pdf_scale_anchors("PROJECT X | SCALE 1:50", [])
    assert any(a.source == "pdf_scale_bar" and a.ratio_to_m == 0.017639 for a in anchors)


def test_zero_torch_import_on_dxf_intake() -> None:
    assert "torch" not in sys.modules
    intake_chain.parse_geometry_cpu({"file_path": "samples/case_01_studio.dxf", "run_vision": False})
    assert "torch" not in sys.modules


def test_paddlex_compat_shims_and_no_repeated_reinit(monkeypatch: pytest.MonkeyPatch) -> None:
    """Ensure legacy langchain shims register cleanly and init failures are memoized (no PDX reinit loop)."""
    intake_chain._install_paddlex_compat_shims()
    from langchain.docstore.document import Document  # type: ignore[import-not-found]
    from langchain.text_splitter import RecursiveCharacterTextSplitter  # type: ignore[import-not-found]
    from langchain_core.documents import Document as CoreDocument

    assert Document is CoreDocument
    assert RecursiveCharacterTextSplitter is not None
    assert "torch" not in sys.modules

    monkeypatch.setattr(intake_chain, "_CACHED_CPU_OCR", None)
    monkeypatch.setattr(intake_chain, "_CACHED_CPU_OCR_ERROR", "SyntheticInitFailure: boom")
    with pytest.raises(RuntimeError, match="SyntheticInitFailure"):
        intake_chain._get_cpu_paddleocr()

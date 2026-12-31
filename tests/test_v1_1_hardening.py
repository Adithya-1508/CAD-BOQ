"""v1.1.0 hardening tests: hybrid-PDF OCR guard, non-billable geometry observability, pyproject & CI matrix."""

from __future__ import annotations

import sys
import tomllib
from pathlib import Path
from unittest.mock import patch

import ezdxf
import pymupdf
from PIL import Image

import intake_chain


def _make_png(path: Path, size: tuple[int, int] = (400, 400), color: str = "white") -> Path:
    Image.new("RGB", size, color=color).save(path)
    return path


def test_pure_vector_pdf_skips_ocr_and_emits_warning(tmp_path: Path) -> None:
    pdf_path = tmp_path / "pure_vector.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=595, height=842)
    text = (
        "All dimensions are in millimeter unless stated otherwise.\n"
        "Scale 1:100\n"
        "Schedule of Joinery: D1 Flush Door 900 x 2100, W1 Window 1200 x 1350.\n"
        "OPEN TERRACE PLAN - GOOD FOR CONSTRUCTION DRAWING SHEET 01.\n"
    )
    page.insert_textbox(pymupdf.Rect(40, 40, 550, 400), text, fontsize=11)
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["drawing_type"] == "pdf_vector"
    assert parsed["embedded_image_count"] == 0
    assert parsed["max_image_coverage"] == 0.0
    assert parsed["hybrid_page_indices"] == []

    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(intake_chain, "_run_tiled_paddleocr_cpu") as mock_ocr,
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        out = intake_chain.run_sequential_vision_and_ocr({**parsed, "run_vision": True})

    mock_ocr.assert_not_called()
    assert any("VECTOR_PDF_OCR_SKIPPED" in w for w in out["warnings"])
    assert not any("HYBRID_PDF_OCR_TRIGGERED" in w for w in out["warnings"])


def test_vector_pdf_with_small_logo_skips_ocr(tmp_path: Path) -> None:
    logo_path = _make_png(tmp_path / "logo.png", size=(80, 80), color="navy")
    pdf_path = tmp_path / "vector_with_logo.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    text = (
        "General Notes: All dimensions in mm. Scale 1:50.\n"
        "Client: ACME Housing Pvt Ltd. Residential Apartment Floor Plan.\n"
        "Door D1 900x2100mm, Window W1 1200x1200mm, Flooring Vitrified Tile.\n"
    )
    page.insert_textbox(pymupdf.Rect(30, 30, 560, 300), text, fontsize=11)
    # Small title-block logo: 80x80 pt = 6,400 / 480,000 = 0.0133 (< 0.35)
    page.insert_image(pymupdf.Rect(480, 700, 560, 780), filename=str(logo_path))
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["drawing_type"] == "pdf_vector"
    assert parsed["embedded_image_count"] == 1
    assert parsed["max_image_coverage"] < 0.35
    assert parsed["hybrid_page_indices"] == []

    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(intake_chain, "_run_tiled_paddleocr_cpu") as mock_ocr,
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        out = intake_chain.run_sequential_vision_and_ocr({**parsed, "run_vision": True})

    mock_ocr.assert_not_called()
    assert any("VECTOR_PDF_OCR_SKIPPED" in w for w in out["warnings"])
    assert not any("HYBRID_PDF_OCR_TRIGGERED" in w for w in out["warnings"])


def test_hybrid_scanned_pdf_triggers_ocr_and_emits_warning(tmp_path: Path) -> None:
    scan_path = _make_png(tmp_path / "scan.png", size=(500, 500), color="lightgray")
    pdf_path = tmp_path / "hybrid_scan.pdf"
    doc = pymupdf.open()
    page = doc.new_page(width=600, height=800)
    # Vector title-block text (>= 100 chars)
    text = (
        "TITLE BLOCK - RESIDENTIAL FLOOR PLAN SHEET A-101.\n"
        "All dimensions in millimeter unless noted otherwise. Scale 1:100.\n"
        "Good For Construction - Architect Stamp Verified.\n"
    )
    page.insert_textbox(pymupdf.Rect(20, 680, 580, 790), text, fontsize=10)
    # Large scanned raster plan: 540x600 pt = 324,000 / 480,000 = 0.675 (>= 0.35)
    page.insert_image(pymupdf.Rect(30, 30, 570, 630), filename=str(scan_path))
    doc.save(str(pdf_path))
    doc.close()

    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=True)
    assert parsed["drawing_type"] == "pdf_vector"
    assert parsed["embedded_image_count"] == 1
    assert parsed["max_image_coverage"] >= 0.35
    assert parsed["hybrid_page_indices"] == [0]
    assert len(parsed["rendered_images"]) == 1

    seen_targets: list[str] = []

    def _fake_ocr(imgs: list[str], tile_enabled: bool = True) -> list[str]:
        seen_targets.extend(imgs)
        return ["ZONE A 24 m2"]

    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(intake_chain, "_run_tiled_paddleocr_cpu", side_effect=_fake_ocr),
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        out = intake_chain.run_sequential_vision_and_ocr({**parsed, "run_vision": True})

    assert len(seen_targets) == 1
    assert any("HYBRID_PDF_OCR_TRIGGERED" in w for w in out["warnings"])
    assert not any("VECTOR_PDF_OCR_SKIPPED" in w for w in out["warnings"])
    assert "ZONE A 24 m2" in out["ocr_notes"]


def test_non_billable_geom_skipped_preserves_insert_warning_counts(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    b = doc.blocks.new("DIM_SYM")
    b.add_line((0, 0), (1, 0))
    msp = doc.modelspace()
    # 3 non-billable geometry entities on excluded layers (HATCH, DIM, TEXT1)
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "wall-hatch 100"})
    msp.add_lwpolyline([(0, 1), (4, 1)], dxfattribs={"layer": "DIM"})
    msp.add_line((0, 2), (3, 2), dxfattribs={"layer": "TEXT1"})
    # 1 INSERT on HATCH layer (dropped by _EXCLUDED_GEOM_TOKENS) -> counted in NON_BILLABLE_GEOM_SKIPPED
    msp.add_blockref("DIM_SYM", (1, 1), dxfattribs={"layer": "AR-ELE HATCH"})
    # 1 INSERT on DIM layer -> still counted in NON_BILLABLE_INSERTS_SKIPPED (unchanged!)
    msp.add_blockref("DIM_SYM", (2, 2), dxfattribs={"layer": "DIM"})
    # 1 real wall line on WALL -> kept
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})

    fp = tmp_path / "geom_obs.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    assert len(parsed["cpu_elements"]) == 1
    assert parsed["cpu_elements"][0]["category"] == "wall"
    assert any("NON_BILLABLE_GEOM_SKIPPED: skipped 4" in w for w in parsed["warnings"])
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 1" in w for w in parsed["warnings"])


def test_pyproject_and_ci_dual_os_matrix_and_ruff_job() -> None:
    pyproject_path = Path("pyproject.toml")
    assert pyproject_path.exists()
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    ruff_cfg = data["tool"]["ruff"]
    assert ruff_cfg["target-version"] == "py311"
    assert ruff_cfg["line-length"] == 120
    assert set(ruff_cfg["lint"]["select"]) == {"E4", "E7", "E9", "F", "B"}

    ci_text = Path(".github/workflows/ci-cpu.yml").read_text(encoding="utf-8")
    assert "lint:" in ci_text
    assert "astral-sh/ruff-action@v3" in ci_text
    assert "ubuntu-latest" in ci_text
    assert "windows-latest" in ci_text
    assert "fail-fast: false" in ci_text
    assert "matrix.os" in ci_text
    assert "torch" not in sys.modules

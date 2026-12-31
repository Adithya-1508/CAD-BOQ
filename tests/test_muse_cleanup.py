"""Feature 009 tests: PDF read timeouts & page-cap warnings, CAD geometry & token block precision,
rate catalog integrity, server security/uploads/durability, UTF-8 lockfile & CI gates.

All tests are strictly CPU-only, zero-network, and never import torch.
"""

from __future__ import annotations

import asyncio
import math
import os
import re
import sqlite3
import sys
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import ezdxf
import httpx
import pymupdf
import pytest
from fastapi.testclient import TestClient

import export_xlsx
import gpu_guard
import intake_chain
import master_graph
import overlay_renderer
import rates_db
import server
import state_store
from boq_agent import compute_boq_from_selections
from schemas import (
    BOQEstimate,
    BOQLineSelection,
    ExtractedElement,
    RawCADInventory,
)
from validator import run_deterministic_validation


def _isolate_server(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path]:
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


# ---------------------------------------------------------------------------
# 1. PDF Intake Read Timeout & Page-Cap Transparency
# ---------------------------------------------------------------------------


def test_pdf_intake_read_timeout_and_page_cap_warning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # build_chat_ollama wires httpx read timeout cleanly.
    llm = gpu_guard.build_chat_ollama(temperature=0.0, timeout_sec=120.0)
    assert llm._client._client.timeout.read == 120.0

    # Mocked ReadTimeout with units="unknown" -> fails closed + SCALE_UNKNOWN_REVIEW
    fake_llm = MagicMock()
    fake_runnable = MagicMock()
    fake_runnable.invoke.side_effect = httpx.ReadTimeout("timed out")
    fake_llm.with_structured_output.return_value = fake_runnable

    # Also verify INTAKE_PROMPT | fake_runnable triggers timeout cleanly
    def _timeout_pipe(_prompt, _llm):
        raise httpx.ReadTimeout("timed out")

    monkeypatch.setenv("OLLAMA_INTAKE_TIMEOUT_SEC", "15")
    with patch.object(intake_chain, "build_chat_ollama", return_value=fake_llm):
        with patch.object(intake_chain, "INTAKE_PROMPT") as mock_prompt:
            chain_mock = MagicMock()
            chain_mock.invoke.side_effect = httpx.ReadTimeout("timed out")
            mock_prompt.__or__.return_value = chain_mock

            inv_unk = intake_chain._normalize_inventory(
                {
                    "file_path": "dense.pdf",
                    "drawing_type": "pdf_vector",
                    "units_detected": "unknown",
                    "scale_factor_to_m": 1.0,
                    "scale_verified": False,
                    "scale_source": "missing",
                    "cpu_elements": [],
                    "pdf_text": "Dense sheet text",
                    "warnings": [],
                }
            )
            inv_m = intake_chain._normalize_inventory(
                {
                    "file_path": "dense_metric.pdf",
                    "drawing_type": "pdf_vector",
                    "units_detected": "m",
                    "scale_factor_to_m": 1.0,
                    "scale_verified": True,
                    "scale_source": "header",
                    "cpu_elements": [],
                    "pdf_text": "UNITS: METERS\nWALL 40 m2",
                    "warnings": [],
                }
            )

    assert inv_unk.elements == []
    assert any("PDF_LLM_TIMEOUT" in w for w in inv_unk.warnings)
    empty_boq = BOQEstimate(
        project_name="Timeout",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_amount=0.0,
        tax_amount=0.0,
        grand_total=0.0,
        rate_book_id="IN-BASE-2026",
    )
    ok_unk, iss_unk, _, _ = run_deterministic_validation(inv_unk, empty_boq)
    assert ok_unk is False
    assert any(i.code == "SCALE_UNKNOWN_REVIEW" for i in iss_unk)

    # Locked C1 Option A: units="m" fails closed -> NO_ARCHITECTURAL_ELEMENTS -> NO_ELEMENTS_REVIEW
    assert inv_m.elements == []
    assert any("PDF_LLM_TIMEOUT" in w for w in inv_m.warnings)
    assert any("NO_ARCHITECTURAL_ELEMENTS" in w for w in inv_m.warnings)
    ok_m, iss_m, _, _ = run_deterministic_validation(inv_m, empty_boq)
    assert ok_m is False
    assert any(i.code == "NO_ELEMENTS_REVIEW" for i in iss_m)

    # Streaming wall-clock timeout: slow invoke exceeds OLLAMA_INTAKE_TIMEOUT_SEC=0.2s -> aborts & closes HTTP client
    close_spy = MagicMock()
    slow_llm = MagicMock()
    slow_llm._client._client.close = close_spy
    monkeypatch.setenv("OLLAMA_INTAKE_TIMEOUT_SEC", "0.2")
    with patch.object(intake_chain, "build_chat_ollama", return_value=slow_llm):
        with patch.object(intake_chain, "INTAKE_PROMPT") as mock_prompt:
            slow_chain = MagicMock()
            slow_chain.invoke.side_effect = lambda _arg: time.sleep(1.5)
            mock_prompt.__or__.return_value = slow_chain
            t_start = time.perf_counter()
            inv_wall = intake_chain._normalize_inventory(
                {
                    "file_path": "streaming_hang.pdf",
                    "drawing_type": "pdf_vector",
                    "units_detected": "m",
                    "scale_factor_to_m": 1.0,
                    "scale_verified": True,
                    "scale_source": "header",
                    "cpu_elements": [],
                    "pdf_text": "UNITS: METERS\nWALL 40 m2",
                    "warnings": [],
                }
            )
            dt_wall = time.perf_counter() - t_start
    assert dt_wall < 1.0, f"Expected wall-clock abort < 1.0s, took {dt_wall:.2f}s"
    assert inv_wall.elements == []
    assert any("PDF_LLM_TIMEOUT" in w for w in inv_wall.warnings)
    assert close_spy.called

    # 4-page PDF with MAX_PDF_PAGES=2 emits PDF_PAGE_CAP_EXCEEDED
    pdf_path = tmp_path / "four_pages.pdf"
    doc = pymupdf.open()
    for i in range(4):
        page = doc.new_page()
        page.insert_text((72, 72), f"UNITS: METERS Page {i + 1}")
    doc.save(str(pdf_path))
    doc.close()

    monkeypatch.setenv("MAX_PDF_PAGES", "2")
    parsed = intake_chain._parse_pdf_cpu(pdf_path, run_vision=False)
    cap_warnings = [w for w in parsed["warnings"] if "PDF_PAGE_CAP_EXCEEDED" in w]
    assert cap_warnings, f"Expected PDF_PAGE_CAP_EXCEEDED in {parsed['warnings']}"
    assert "4" in cap_warnings[0] and "2" in cap_warnings[0]


# ---------------------------------------------------------------------------
# 2. CAD Attribute Units, Scaled/Mirrored Blocks, SPLINE, Rooms & Token Match
# ---------------------------------------------------------------------------


def test_cad_attribute_units_and_scaled_blocks(tmp_path: Path) -> None:
    assert intake_chain._dim_to_meters("90cm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("WIDTH=90cm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("900mm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("WIDTH=900mm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("3'-0\"", 1.0) == pytest.approx(0.9144, abs=1e-4)
    assert intake_chain._dim_to_meters("3'-6 1/2\"", 1.0) == pytest.approx(1.0795, abs=1e-4)
    assert intake_chain._dim_to_meters("1,200 mm", 1.0) == pytest.approx(1.20)
    assert intake_chain._dim_to_meters("1.5m", 1.0) == pytest.approx(1.50)
    assert intake_chain._dim_to_meters("900", 1.0) == pytest.approx(0.90)
    # Explicit cm MUST NOT misparse as 0.09m
    assert intake_chain._dim_to_meters("90cm", 1.0) != pytest.approx(0.09)

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-WALL-BRK")
    doc.layers.add("A-DOOR")
    doc.layers.add("A-WINDOW")
    doc.blocks.new("DOOR-FLS-900")
    doc.blocks.new("WIN-ALU-1200")
    msp = doc.modelspace()
    msp.add_line((0, 0), (10, 0), dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_blockref("DOOR-FLS-900", (1, 0), dxfattribs={"layer": "A-DOOR", "xscale": 2.0, "yscale": 1.0})
    msp.add_blockref("DOOR-FLS-900", (5, 0), dxfattribs={"layer": "A-DOOR", "xscale": -1.0, "yscale": 1.0})
    msp.add_blockref("WIN-ALU-1200", (10, 10), dxfattribs={"layer": "A-WINDOW", "xscale": 1.5, "yscale": 1.25})
    fp = tmp_path / "scaled_blocks.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    doors = [e for e in parsed["cpu_elements"] if e["category"] == "door"]
    assert len(doors) == 2
    mirrored = [d for d in doors if d["width_m"] is None]
    scaled = [d for d in doors if d["width_m"] is not None]
    assert len(mirrored) == 1
    assert len(scaled) == 1
    # Scaled xscale=2.0 -> 1.80 x 2.10 (3.78 m2); mirrored xscale=-1.0 -> default 0.90 x 2.10 (1.89 m2)
    assert scaled[0]["width_m"] == pytest.approx(1.80)
    assert scaled[0]["height_m"] == pytest.approx(2.10)
    wall = [e for e in parsed["cpu_elements"] if e["category"] == "wall"][0]
    assert wall["opening_deduction_m2"] == pytest.approx(3.78 + 1.89, abs=0.01)

    wins = [e for e in parsed["cpu_elements"] if e["category"] == "window"]
    assert len(wins) == 1
    assert wins[0]["width_m"] == pytest.approx(1.80)
    assert wins[0]["height_m"] == pytest.approx(1.50)


def test_spline_wall_extraction_metres_and_mm(tmp_path: Path) -> None:
    for insunits, mult, label in ((6, 1.0, "m"), (4, 1000.0, "mm")):
        doc = ezdxf.new("R2010")
        doc.header["$INSUNITS"] = insunits
        doc.layers.add("A-WALL-BRK")
        fit_pts = [(0.0 * mult, 0.0 * mult), (2.0 * mult, 1.0 * mult), (4.0 * mult, 0.0 * mult)]
        sp = doc.modelspace().add_spline(fit_pts, dxfattribs={"layer": "A-WALL-BRK"})
        expected_len_m = sum(
            math.hypot((p2.x - p1.x) / mult, (p2.y - p1.y) / mult)
            for p1, p2 in zip(
                list(sp.flattening(distance=0.01 * mult)),
                list(sp.flattening(distance=0.01 * mult))[1:],
                strict=False,
            )
        )
        fp = tmp_path / f"spline_{label}.dxf"
        doc.saveas(fp)

        parsed = intake_chain._parse_dxf_cpu(fp)
        walls = [e for e in parsed["cpu_elements"] if e["category"] == "wall"]
        assert len(walls) == 1
        assert walls[0]["layer"] == "A-WALL-BRK"
        assert walls[0]["quantity"] == pytest.approx(expected_len_m * 3.0, abs=0.15)


def test_room_union_hole_subtraction_duplicates_and_alias_subtypes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db = tmp_path / "boq_state.db"
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    state_store.init_state_store(state_db)

    # 1. Overlapping rooms: 60 + 42 - 30 = 72 m2
    doc_ov = ezdxf.new("R2010")
    doc_ov.header["$INSUNITS"] = 6
    doc_ov.layers.add("A-ROOM")
    msp = doc_ov.modelspace()
    msp.add_lwpolyline([(0, 0), (10, 0), (10, 6), (0, 6)], close=True, dxfattribs={"layer": "A-ROOM"})
    msp.add_lwpolyline([(5, 0), (12, 0), (12, 6), (5, 6)], close=True, dxfattribs={"layer": "A-ROOM"})
    fp_ov = tmp_path / "overlap.dxf"
    doc_ov.saveas(fp_ov)
    p_ov = intake_chain._parse_dxf_cpu(fp_ov)
    rm_ov = [e for e in p_ov["cpu_elements"] if e["category"] == "room"]
    assert len(rm_ov) == 1 and rm_ov[0]["quantity"] == pytest.approx(72.0, abs=0.05)
    assert any("ROOM_OVERLAP_DEDUPLICATED" in w for w in p_ov["warnings"])

    # 2. Inner courtyard/shaft hole: 10x10 - 2x2 = 96 m2
    doc_hole = ezdxf.new("R2010")
    doc_hole.header["$INSUNITS"] = 6
    doc_hole.layers.add("A-ROOM")
    hmsp = doc_hole.modelspace()
    hmsp.add_lwpolyline([(0, 0), (10, 0), (10, 10), (0, 10)], close=True, dxfattribs={"layer": "A-ROOM"})
    hmsp.add_lwpolyline([(4, 4), (6, 4), (6, 6), (4, 6)], close=True, dxfattribs={"layer": "A-ROOM"})
    fp_hole = tmp_path / "hole.dxf"
    doc_hole.saveas(fp_hole)
    p_hole = intake_chain._parse_dxf_cpu(fp_hole)
    rm_hole = [e for e in p_hole["cpu_elements"] if e["category"] == "room"]
    assert len(rm_hole) == 1 and rm_hole[0]["quantity"] == pytest.approx(96.0, abs=0.05)
    assert any("ROOM_HOLE_SUBTRACTED" in w for w in p_hole["warnings"])

    # 3. Identical duplicate polygons: 20 + 20 -> 20 m2 (NOT 0 m2)
    doc_dup = ezdxf.new("R2010")
    doc_dup.header["$INSUNITS"] = 6
    doc_dup.layers.add("A-ROOM")
    dmsp = doc_dup.modelspace()
    dmsp.add_lwpolyline([(0, 0), (5, 0), (5, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    dmsp.add_lwpolyline([(0, 0), (5, 0), (5, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    fp_dup = tmp_path / "dup.dxf"
    doc_dup.saveas(fp_dup)
    p_dup = intake_chain._parse_dxf_cpu(fp_dup)
    rm_dup = [e for e in p_dup["cpu_elements"] if e["category"] == "room"]
    assert len(rm_dup) == 1 and rm_dup[0]["quantity"] == pytest.approx(20.0, abs=0.05)
    assert any("ROOM_OVERLAP_DEDUPLICATED" in w for w in p_dup["warnings"])

    # 4. Firm-alias subtypes preserved verbatim for flooring & ceiling
    state_store.add_layer_alias(
        layer_pattern="CUSTOM_WOOD_FLR",
        category="flooring",
        subtype="laminate_wood_flooring",
        db_path=state_db,
    )
    state_store.add_layer_alias(
        layer_pattern="CUSTOM_GYP_CLG",
        category="ceiling",
        subtype="gypsum_false_ceiling",
        db_path=state_db,
    )
    doc_al = ezdxf.new("R2010")
    doc_al.header["$INSUNITS"] = 6
    amsp = doc_al.modelspace()
    amsp.add_lwpolyline([(0, 0), (5, 0), (5, 3), (0, 3)], close=True, dxfattribs={"layer": "CUSTOM_WOOD_FLR"})
    amsp.add_lwpolyline([(10, 0), (14, 0), (14, 3), (10, 3)], close=True, dxfattribs={"layer": "CUSTOM_GYP_CLG"})
    fp_al = tmp_path / "alias_sub.dxf"
    doc_al.saveas(fp_al)
    p_al = intake_chain._parse_dxf_cpu(fp_al)
    by_sub = {e["subtype"]: e for e in p_al["cpu_elements"]}
    assert "laminate_wood_flooring" in by_sub
    assert by_sub["laminate_wood_flooring"]["category"] == "flooring"
    assert by_sub["laminate_wood_flooring"]["quantity"] == pytest.approx(15.0, abs=0.05)
    assert "gypsum_false_ceiling" in by_sub
    assert by_sub["gypsum_false_ceiling"]["category"] == "ceiling"
    assert by_sub["gypsum_false_ceiling"]["quantity"] == pytest.approx(12.0, abs=0.05)


def test_token_block_matching_domain_marker_and_led_panel(tmp_path: Path) -> None:
    assert intake_chain._infer_block_meta("DOMAIN_MARKER", "0") == ("other", "domain_marker")
    assert intake_chain._infer_block_meta("FIX-LED-PNL", "A-FIXTURE") == ("fixture", "led_panel_18w")
    assert intake_chain._infer_block_meta("DOOR-PNL-1000", "A-DOOR") == ("door", "teak_panel_door_1000mm")
    assert intake_chain._infer_block_meta("DOOR-GLS-1200", "A-DOOR") == ("door", "glass_door_1200mm")
    assert intake_chain._infer_block_meta("DOOR-FIRE-900", "A-DOOR") == ("door", "fire_door_900mm")
    assert intake_chain._infer_block_meta("WIN-FIX-900", "A-WINDOW") == ("window", "fixed_ventilator_900mm")
    assert intake_chain._infer_block_meta("CUSTOM_OPENING", "FIRM_OPN_X01") == ("other", "custom_opening")
    assert intake_chain._infer_block_meta("BLK_TIMBER_01", "DR_TIMBER_900") == ("other", "blk_timber_01")

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.blocks.new("DOMAIN_MARKER")
    doc.modelspace().add_blockref("DOMAIN_MARKER", (0, 0), dxfattribs={"layer": "0"})
    fp = tmp_path / "domain_marker.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    assert len(parsed["cpu_elements"]) == 1
    el = parsed["cpu_elements"][0]
    assert el["category"] == "other"
    assert el["subtype"] == "domain_marker"
    assert any("UNMAPPED_BLOCK_INSERT" in w for w in parsed["warnings"])
    assert rates_db.find_best_rate("other", "domain_marker", "nos", allow_fallback=False) is None


# ---------------------------------------------------------------------------
# 3. Rate Catalog Integrity (Normalization, Ambiguity & Non-Destructive Init)
# ---------------------------------------------------------------------------


def test_rates_db_case_insensitive_ambiguity_and_non_destructive_init(tmp_path: Path) -> None:
    db_file = tmp_path / "rates_test.db"
    json_file = tmp_path / "rates_test.json"
    rates_db.init_rates_db(db_path=db_file, json_path=json_file)

    # Case-insensitive rate_book_id across helpers
    assert rates_db.get_rate_book("in-base-2026", db_path=db_file)["rate_book_id"] == "IN-BASE-2026"
    assert rates_db.get_rate_book(" in-blr-std-2026 ", db_path=db_file)["rate_book_id"] == "IN-BLR-STD-2026"
    assert len(rates_db.get_all_rates(db_file, rate_book_id="in-base-2026")) == 27
    assert rates_db.get_rate_by_code("WALL-BRK-200", db_file, rate_book_id=" in-base-2026 ")["unit_rate"] == 1450.0
    assert rates_db.find_exact_rate("wall", "brick_wall_200mm", "m2", db_file, rate_book_id="in-base-2026") is not None
    assert rates_db.find_best_rate("wall", "brick_wall_200mm", "m2", db_file, rate_book_id="in-base-2026") is not None
    assert len(rates_db.search_rate_catalog_fts("brick wall", category="wall", rate_book_id="in-base-2026", db_path=db_file)) >= 1
    assert rates_db.get_assembly("ASM-WALL-BRK-115", db_file, rate_book_id="in-base-2026") is not None

    # import_rate_book normalizes target rate_book_id to uppercase
    csv_file = tmp_path / "custom.csv"
    csv_file.write_text(
        "rate_code,category,subtype,description,keywords,unit,unit_rate,wastage_pct,gst_pct\n"
        "CUST-A,other,zebra_widget_a,Special widget alpha,zebra tie,nos,100.0,0,18\n"
        "CUST-B,other,zebra_widget_b,Special widget beta,zebra tie,nos,120.0,0,18\n",
        encoding="utf-8",
    )
    rep = rates_db.import_rate_book(csv_file, rate_book_id=" in-cust-2026 ", db_path=db_file)
    assert rep.rate_book_id == "IN-CUST-2026"

    # Ambiguous FTS5 tied score returns deterministic rate_code ASC winner + metadata
    tied_hit = rates_db.find_best_rate(
        "other", "zebra_tie", "nos", db_path=db_file, rate_book_id="in-cust-2026"
    )
    assert tied_hit is not None
    assert tied_hit["rate_code"] == "CUST-A"
    assert tied_hit["ambiguous"] is True
    assert "AMBIGUOUS_RATE_MATCH" in tied_hit["ambiguity_warning"]
    assert tied_hit["candidate_rate_codes"] == ["CUST-A", "CUST-B"]

    # Ambiguous category-only lookup
    amb_wall = rates_db.find_best_rate("wall", "", "m2", db_path=db_file, rate_book_id="in-base-2026")
    assert amb_wall is not None
    assert amb_wall["rate_code"] == "WALL-BLK-150"
    assert amb_wall["ambiguous"] is True
    assert "AMBIGUOUS_RATE_MATCH" in amb_wall["ambiguity_warning"]
    assert len(amb_wall["candidate_rate_codes"]) >= 2

    # Non-destructive init_rates_db(): customize WALL-BRK-200 and delete WIN-FIX-900
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "UPDATE material_rates_v2 SET unit_rate = 1999.0 WHERE rate_book_id = 'IN-BASE-2026' AND rate_code = 'WALL-BRK-200'"
        )
        conn.execute(
            "DELETE FROM material_rates_v2 WHERE rate_book_id = 'IN-BASE-2026' AND rate_code = 'WIN-FIX-900'"
        )
        conn.commit()

    rates_db.init_rates_db(db_path=db_file, json_path=json_file, force_reseed=False)
    assert rates_db.get_rate_by_code("WALL-BRK-200", db_file)["unit_rate"] == 1999.0
    assert rates_db.get_rate_by_code("WIN-FIX-900", db_file) is not None

    # force_reseed=True resets customized row back to baseline 1450.0
    rates_db.init_rates_db(db_path=db_file, json_path=json_file, force_reseed=True)
    assert rates_db.get_rate_by_code("WALL-BRK-200", db_file)["unit_rate"] == 1450.0


# ---------------------------------------------------------------------------
# 4. Server Security, Upload Magic Bytes, Concurrency, TTL, Atomic & Recovery
# ---------------------------------------------------------------------------


def test_server_path_allowlist_and_boq_allowed_roots(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_server(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            for bad_path in ("/etc/passwd", r"C:\Windows\win.ini", "../server.py"):
                resp = client.post("/generate-boq", json={"file_path": bad_path})
                assert resp.status_code == 403, f"Expected 403 for {bad_path}, got {resp.status_code}"

            missing_ok_root = client.post("/generate-boq", json={"file_path": "samples/does_not_exist.dxf"})
            assert missing_ok_root.status_code == 404

            # Custom BOQ_ALLOWED_ROOTS permits reading inside that root
            extra_root = tmp_path / "extra_blueprints"
            extra_root.mkdir()
            valid_dxf = extra_root / "ok.dxf"
            valid_dxf.write_bytes(Path("samples/case_01_studio.dxf").read_bytes())
            monkeypatch.setenv("BOQ_ALLOWED_ROOTS", str(extra_root))
            with patch.object(server, "run_boq_workflow", return_value={"next": [], "state": {}}):
                allowed_resp = client.post("/generate-boq", json={"file_path": str(valid_dxf), "wait": True})
                assert allowed_resp.status_code == 200, allowed_resp.text
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_upload_magic_bytes_async_dwg_and_ttl_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _state_db, _ckpt_db, _out_dir, up_dir = _isolate_server(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            # Spoofed uploads rejected with HTTP 400 and temp file deleted
            for fname, payload in (
                ("fake.pdf", b"hello world"),
                ("fake.dwg", b"NOT_A_DWG"),
                ("fake.dxf", b"\x89PNG\r\n\x1a\n" + b"0" * 32),
                ("fake_txt.dxf", b"plain text not a dxf"),
            ):
                r = client.post(
                    "/generate-boq/upload",
                    files={"file": (fname, payload, "application/octet-stream")},
                )
                assert r.status_code == 400, f"Expected 400 for {fname}, got {r.status_code}: {r.text}"
            assert list(up_dir.iterdir()) == []

            # Valid %PDF- header passes magic check
            with patch.object(server, "run_boq_workflow", return_value={"next": [], "state": {}}):
                r_pdf = client.post(
                    "/generate-boq/upload",
                    files={"file": ("ok.pdf", b"%PDF-1.4\n%%EOF\n", "application/pdf")},
                )
                assert r_pdf.status_code == 200, r_pdf.text

            # Oversized upload still returns HTTP 413 before magic check
            monkeypatch.setenv("MAX_UPLOAD_BYTES", "1024")
            r_big = client.post(
                "/generate-boq/upload",
                files={"file": ("big.dxf", b"0" * 2048, "application/octet-stream")},
            )
            assert r_big.status_code == 413

            # DWG conversion runs via asyncio.to_thread
            to_thread_calls: list[object] = []
            orig_to_thread = asyncio.to_thread

            async def _spy_to_thread(fn, *args, **kwargs):
                to_thread_calls.append(fn)
                return await orig_to_thread(fn, *args, **kwargs)

            with (
                patch.object(server.asyncio, "to_thread", side_effect=_spy_to_thread),
                patch.object(server, "convert_dwg_to_dxf_cpu", side_effect=intake_chain.DWGConversionError("DWG_CONVERTER_MISSING", "missing")),
            ):
                r_dwg = client.post(
                    "/generate-boq/upload",
                    files={"file": ("valid.dwg", b"AC1032FAKE", "application/acad")},
                )
                assert r_dwg.status_code == 422
                assert server.convert_dwg_to_dxf_cpu in to_thread_calls
    finally:
        master_graph._MASTER_GRAPH = old_graph

    # Stale upload TTL cleanup
    stale_file = up_dir / "old_plan.dxf"
    stale_file.write_bytes(b"0\nSECTION\n")
    stale_dir = up_dir / "conv_old123"
    stale_dir.mkdir()
    (stale_dir / "out.dxf").write_bytes(b"0\nSECTION\n")
    fresh_file = up_dir / "fresh_plan.dxf"
    fresh_file.write_bytes(b"0\nSECTION\n")

    old_ts = time.time() - 7200.0
    os.utime(stale_file, (old_ts, old_ts))
    os.utime(stale_dir, (old_ts, old_ts))

    removed = server.cleanup_stale_uploads(up_dir, max_age_hours=1.0)
    assert removed == 2
    assert not stale_file.exists()
    assert not stale_dir.exists()
    assert fresh_file.exists()


def test_full_entropy_thread_id_and_concurrent_double_resume_409(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_server(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    inv_unknown = RawCADInventory(
        file_path="samples/case_05_corrupted_edge.pdf",
        drawing_type="pdf_vector",
        units_detected="unknown",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                quantity=10.0,
                unit="m2",
            )
        ],
    )
    boq, _, _ = compute_boq_from_selections(
        [BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=10.0, unit="m2")],
        inv_unknown,
        project_name="Entropy HITL",
    )

    try:
        with (
            patch.object(master_graph, "_run_intake_node", return_value={"raw_inventory": inv_unknown.model_dump(), "execution_log": ["in"]}),
            patch.object(master_graph, "_run_boq_estimator_node", return_value={"boq_draft": boq.model_dump(), "retry_count": 0, "agent_todos": [], "agent_mode": "mock", "execution_log": ["est"]}),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                r = client.post(
                    "/generate-boq",
                    json={"file_path": "samples/case_05_corrupted_edge.pdf", "skip_llm_audit": True, "wait": True},
                )
                assert r.status_code == 200, r.text
                body = r.json()
                tid = body["thread_id"]
                assert re.fullmatch(r"boq-[0-9a-f]{32}", tid), f"Unexpected thread_id format: {tid}"
                assert body["status"] == "interrupted"

                # Simulate an already-claimed concurrent resume on the same thread_id -> HTTP 409
                assert server.gpu_guard.try_claim_resume(tid) is True
                try:
                    r_dup = client.post(
                        "/resume-boq",
                        json={"thread_id": tid, "decision": {"action": "approve"}, "wait": False},
                    )
                    assert r_dup.status_code == 409
                finally:
                    server.gpu_guard.release_resume(tid)

                # Once released, normal resume succeeds
                r_ok = client.post(
                    "/resume-boq",
                    json={"thread_id": tid, "decision": {"action": "approve"}, "wait": True},
                )
                assert r_ok.status_code == 200, r_ok.text
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_atomic_xlsx_and_svg_writes(tmp_path: Path) -> None:
    inv = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                quantity=10.0,
                unit="m2",
            )
        ],
    )
    boq, _, _ = compute_boq_from_selections(
        [BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=10.0, unit="m2")],
        inv,
        project_name="Atomic Test",
    )

    xlsx_path = tmp_path / "atomic.xlsx"
    xlsx_path.write_bytes(b"ORIGINAL_XLSX")
    with patch("export_xlsx.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            export_xlsx.build_boq_workbook(
                boq=boq,
                inventory=inv,
                validation_report=None,
                human_decision=None,
                agent_todos=[],
                execution_log=[],
                out_path=xlsx_path,
                thread_id="atomic-x",
            )
    assert xlsx_path.read_bytes() == b"ORIGINAL_XLSX"
    assert list(tmp_path.glob("*.tmp.xlsx")) == []

    replaced_xlsx: list[tuple[Path, Path]] = []
    orig_replace = os.replace

    def _spy_replace(src, dst):
        replaced_xlsx.append((Path(src), Path(dst)))
        return orig_replace(src, dst)

    with patch("export_xlsx.os.replace", side_effect=_spy_replace):
        export_xlsx.build_boq_workbook(
            boq=boq,
            inventory=inv,
            validation_report=None,
            human_decision=None,
            agent_todos=[],
            execution_log=[],
            out_path=xlsx_path,
            thread_id="atomic-x",
        )
    assert len(replaced_xlsx) == 1
    assert replaced_xlsx[0][0].parent == tmp_path
    assert replaced_xlsx[0][1] == xlsx_path
    assert xlsx_path.read_bytes().startswith(b"PK")

    # SVG atomic write failure preserves existing file and leaves zero temp files
    svg_path = tmp_path / "atomic-s_overlay.svg"
    svg_path.write_text("<svg>OLD</svg>", encoding="utf-8")
    with patch("overlay_renderer.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError, match="disk full"):
            overlay_renderer.render_traceability_overlay(
                file_path="samples/case_01_studio.dxf",
                inventory=inv,
                boq=boq,
                out_dir=tmp_path,
                thread_id="atomic-s",
            )
    assert svg_path.read_text(encoding="utf-8") == "<svg>OLD</svg>"
    assert list(tmp_path.glob("*.tmp.svg")) == []


def test_startup_reconciles_orphaned_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db, _ckpt_db, _out_dir, _up_dir = _isolate_server(tmp_path, monkeypatch)
    now_ts = time.time()
    for jid, st in (
        ("j-queued", "queued"),
        ("j-running", "running"),
        ("j-interrupted", "interrupted"),
        ("j-completed", "completed"),
    ):
        state_store.upsert_job(
            job_id=jid,
            thread_id=f"th-{jid}",
            status=st,
            created_at=now_ts,
            db_path=state_db,
        )

    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app):
            pass
    finally:
        master_graph._MASTER_GRAPH = old_graph

    assert state_store.get_job("j-queued", state_db)["status"] == "failed"
    assert state_store.get_job("j-queued", state_db)["finished_at"] is not None
    assert "JobRecoveryError" in (state_store.get_job("j-queued", state_db)["error"] or "")
    assert state_store.get_job("j-running", state_db)["status"] == "failed"
    assert state_store.get_job("j-interrupted", state_db)["status"] == "interrupted"
    assert state_store.get_job("j-completed", state_db)["status"] == "completed"


# ---------------------------------------------------------------------------
# 5. Lockfile Encoding & CI Gates
# ---------------------------------------------------------------------------


def test_lockfile_utf8_and_ci_gates() -> None:
    raw = Path("requirements.lock.txt").read_bytes()
    assert not raw.startswith((b"\xff\xfe", b"\xfe\xff"))
    text = raw.decode("utf-8")
    assert "--extra-index-url https://download.pytorch.org/whl/cu124" in text
    assert "torch==2.6.0+cu124" in text

    ci_text = Path(".github/workflows/ci-cpu.yml").read_text(encoding="utf-8")
    assert "python -m pip check" in ci_text
    assert "python evals.py --offline --deterministic --subset all" in ci_text
    assert "torch" not in sys.modules

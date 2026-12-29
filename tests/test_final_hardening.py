"""Feature 010 deterministic hardening & negative-case tests (zero-GPU, zero-network, zero torch)."""

from __future__ import annotations

import asyncio
import csv
import json
import math
import sys
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock, patch

import ezdxf
import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook

import boq_agent
import evals
import export_xlsx
import gpu_guard
import intake_chain
import master_graph
import rates_db
import sample_generator
import server
import state_store
import validator
from schemas import (
    BOQEstimate,
    BOQLineItem,
    BOQLineSelection,
    ExtractedElement,
    HumanDecision,
    RawCADInventory,
)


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
# 1. Cross-Platform POSIX Paths & Eval Normalization
# ---------------------------------------------------------------------------


def test_cross_platform_posix_paths_and_eval_normalization(tmp_path: Path) -> None:
    gt = json.loads(Path("samples/ground_truth.json").read_text(encoding="utf-8"))
    assert len(gt) == 20
    for name, meta in gt.items():
        fp = meta["file_path"]
        assert "\\" not in fp, f"Backslash found in {name}: {fp}"
        assert fp.startswith("samples/"), f"Unexpected prefix in {name}: {fp}"

    gen_manifest = sample_generator.generate_all_samples(
        out_dir=tmp_path, include_adversarial=True, overwrite_baseline=True
    )
    assert len(gen_manifest) == 20
    for name, meta in gen_manifest.items():
        assert "\\" not in meta["file_path"], f"Generator emitted backslash in {name}"
        assert "/" in meta["file_path"]

    # evals._load_examples & _run_deterministic_case normalize Windows backslashes cleanly.
    fake_gt = tmp_path / "gt_win.json"
    fake_gt.write_text(
        json.dumps(
            {
                "case_01_studio.dxf": {
                    "file_path": r"samples\case_01_studio.dxf",
                    "suite": "baseline",
                    "modality": "vector",
                    "expected_elements": [],
                }
            }
        ),
        encoding="utf-8",
    )
    with patch.object(evals, "SAMPLES_GT_PATH", fake_gt):
        examples = evals._load_examples(subset="baseline")
    assert examples[0]["inputs"]["file_path"] == "samples/case_01_studio.dxf"
    det = evals._run_deterministic_case({"file_path": r"samples\case_01_studio.dxf", "project_name": "Norm"})
    assert det["status"] == "approved"


# ---------------------------------------------------------------------------
# 2. Override & Cache Laundering (H1, H2, H5, #5, #9, #10, Per-Line GST)
# ---------------------------------------------------------------------------


def test_h1_scoped_override_relaxation_never_masks_siblings() -> None:
    rates_db.init_rates_db()
    inv = RawCADInventory(
        file_path="h1.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(element_id="OTH-001", category="other", subtype="misc", quantity=1.0, unit="nos"),
            ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=10.0, unit="m2"),
        ],
    )
    # Valid baseline: OTH-001 overridden to PROV-MISC-NOS (1500), W-001 untouched at DB rate 1450.
    oth_item = BOQLineItem(
        item_no=1,
        element_id="OTH-001",
        rate_code="PROV-MISC-NOS",
        description="Provisional allowance",
        category="other",
        unit="nos",
        quantity=1.0,
        unit_rate=1500.0,
        total_price=1500.0,
        gst_pct=18.0,
        gst_amount=round(1500.0 * 1.05 * 0.18, 2),
    )
    w_ok = BOQLineItem(
        item_no=2,
        element_id="W-001",
        rate_code="WALL-BRK-200",
        description="Brick wall",
        category="wall",
        unit="m2",
        quantity=10.0,
        unit_rate=1450.0,
        total_price=14500.0,
        gst_pct=18.0,
        gst_amount=round(14500.0 * 1.05 * 0.18, 2),
    )

    def _mk_boq(it1: BOQLineItem, it2: BOQLineItem) -> BOQEstimate:
        sub = round(it1.total_price + it2.total_price, 2)
        cont = round(sub * 0.05, 2)
        tax = round((sub + cont) * 0.18, 2)
        return BOQEstimate(
            project_name="H1",
            currency="INR",
            items=[it1, it2],
            subtotal=sub,
            contingency_pct=5.0,
            contingency_amount=cont,
            tax_pct=18.0,
            tax_amount=tax,
            grand_total=round(sub + cont + tax, 2),
        )

    ok_base, iss_base, _, _ = validator.run_deterministic_validation(
        inv, _mk_boq(oth_item, w_ok), allow_rate_override=True, allow_unit_override=True, overridden_element_ids=["OTH-001"]
    )
    assert ok_base is True, f"Expected valid scoped override, got {iss_base}"

    # 1. Sibling RATE_DRIFT (1350 vs 1450)
    w_drift = w_ok.model_copy(update={"unit_rate": 1350.0, "total_price": 13500.0, "gst_amount": round(13500.0 * 1.05 * 0.18, 2)})
    ok_d, iss_d, _, _ = validator.run_deterministic_validation(
        inv, _mk_boq(oth_item, w_drift), allow_rate_override=True, overridden_element_ids=["OTH-001"]
    )
    assert ok_d is False
    assert any(i.code == "RATE_DRIFT" and i.item_no == 2 for i in iss_d)

    # 2. Sibling CATEGORY_MISMATCH
    w_cat = w_ok.model_copy(update={"category": "door"})
    ok_c, iss_c, _, _ = validator.run_deterministic_validation(
        inv, _mk_boq(oth_item, w_cat), allow_rate_override=True, overridden_element_ids=["OTH-001"]
    )
    assert ok_c is False
    assert any(i.code == "CATEGORY_MISMATCH" and i.item_no == 2 for i in iss_c)

    # 3. Sibling provisional rate code NOT allowed on non-overridden line
    w_prov = w_ok.model_copy(
        update={
            "rate_code": "PROV-MISC-M2",
            "category": "other",
            "unit_rate": 650.0,
            "total_price": 6500.0,
            "gst_amount": round(6500.0 * 1.05 * 0.18, 2),
        }
    )
    ok_p, iss_p, _, _ = validator.run_deterministic_validation(
        inv, _mk_boq(oth_item, w_prov), allow_rate_override=True, overridden_element_ids=["OTH-001"]
    )
    assert ok_p is False
    assert any(i.code == "RATE_CODE_NOT_FOUND" and i.item_no == 2 for i in iss_p)


def test_h2_assembly_child_id_cannot_spoof_real_inventory_coverage() -> None:
    rates_db.init_rates_db()
    inv = RawCADInventory(
        file_path="h2.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(element_id="W-001", category="wall", subtype="115mm_brick_wall", quantity=10.0, unit="m2", assembly_hint="ASM-WALL-BRK-115"),
            ExtractedElement(element_id="RM-001", category="room", subtype="vitrified_tile_flooring", quantity=24.0, unit="m2"),
        ],
    )
    boq_asm, _, _ = boq_agent.compute_boq_from_selections(
        [], inv.model_copy(update={"elements": [inv.elements[0]]}), project_name="H2", expand_assemblies=True
    )
    # Collide child #1 element_id with real room RM-001.
    spoof_items = list(boq_asm.items)
    spoof_items[0] = spoof_items[0].model_copy(update={"element_id": "RM-001"})
    spoof_items[1] = spoof_items[1].model_copy(update={"element_id": "CHILD-1"})
    spoof_boq = boq_asm.model_copy(update={"items": spoof_items})

    ok, issues, _, _ = validator.run_deterministic_validation(inv, spoof_boq)
    assert ok is False
    codes = {i.code for i in issues}
    assert "ASSEMBLY_CHILD_ID_INVALID" in codes
    assert "ELEMENT_MISSING" in codes
    assert any("RM-001" in i.message for i in issues if i.code == "ELEMENT_MISSING")
    assert any("CHILD-1" in i.message for i in issues if i.code == "ASSEMBLY_CHILD_ID_INVALID")


def test_h5_override_labeling_cache_exclusion_retry_isolation_and_selective_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db, _ckpt_db, out_dir, _up_dir = _isolate_server(tmp_path, monkeypatch)
    inv = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=10.0, unit="m2"),
            ExtractedElement(element_id="CH-001", category="other", subtype="chiller_a", quantity=1.0, unit="nos"),
            ExtractedElement(element_id="CH-002", category="other", subtype="chiller_b", quantity=1.0, unit="nos"),
        ],
    )
    boq_all, unres, _ = boq_agent.compute_boq_from_selections(
        [
            BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=10.0, unit="m2"),
            BOQLineSelection(element_id="CH-001", rate_code="FIX-WC-STD", quantity=1.0, unit="nos"),
        ],
        inv,
        project_name="H5",
    )
    assert unres == ["CH-002"]

    # 1. Partial override resolving CH-001 keeps CH-002 in unresolved_elements (#9).
    upd = master_graph._run_human_approval_node(
        {
            "thread_id": "t-h5-partial",
            "client_id": "default",
            "boq_draft": boq_all.model_dump(),
            "unresolved_elements": ["CH-001", "CH-002"],
            "human_decision": HumanDecision(
                action="override_items", reviewer="qa", override_boq=boq_all
            ).model_dump(),
        }
    )
    assert upd["unresolved_elements"] == ["CH-002"]
    assert upd["override_validation_pending"] is True

    # 2. Failed override routing into _run_boq_estimator_node resets override flags (#5).
    with patch.object(
        master_graph,
        "run_boq_estimator",
        return_value={
            "boq_draft": boq_all.model_dump(),
            "agent_mode": "mock",
            "agent_fallback_used": False,
            "agent_steps": 1,
            "agent_todos": [],
            "unresolved_elements": [],
            "partitions": [],
        },
    ):
        est_upd = master_graph._run_boq_estimator_node(
            {
                "raw_inventory": inv.model_dump(),
                "validation_errors": ["err"],
                "retry_count": 0,
                "override_validation_pending": True,
                "overridden_element_ids": ["CH-001"],
                "validated_with_override": True,
            }
        )
    assert est_upd["override_validation_pending"] is False
    assert est_upd["overridden_element_ids"] == []
    assert est_upd["validated_with_override"] is False

    # 3. Override-validated BOQ terminates as approved_with_override and is excluded from run_cache (H5 / C1).
    fin = master_graph._run_finalize_node(
        {
            "thread_id": "t-h5-fin",
            "client_id": "default",
            "file_path": "samples/case_01_studio.dxf",
            "raw_inventory": inv.model_dump(),
            "boq_draft": boq_all.model_dump(),
            "validation_report": {"passed": True, "issues": []},
            "human_decision": {"action": "override_items", "reviewer": "qa"},
            "validated_with_override": True,
            "unresolved_elements": [],
            "requires_human_approval": False,
            "expand_assemblies": False,
            "enable_wastage": False,
            "retry_count": 0,
        }
    )
    assert fin["final_status"] == "approved_with_override"
    with state_store._connect(state_db) as conn:
        assert conn.execute("SELECT COUNT(*) FROM run_cache").fetchone()[0] == 0


def test_cache_key_version_010_and_partition_max_items_and_gst_math() -> None:
    rates_db.init_rates_db()
    assert state_store.ENGINE_CODE_VERSION == "010.0"
    k12 = state_store.compute_cache_key(
        file_sha256="abc",
        rate_book_id="IN-BASE-2026",
        rate_book_version="1.0.0",
        expand_assemblies=False,
        enable_wastage=False,
        alias_revision=0,
        partition_max_items=12,
    )
    k6 = state_store.compute_cache_key(
        file_sha256="abc",
        rate_book_id="IN-BASE-2026",
        rate_book_version="1.0.0",
        expand_assemblies=False,
        enable_wastage=False,
        alias_revision=0,
        partition_max_items=6,
    )
    assert k12 != k6

    # Per-line GST math check (C2 Option A) + category_slab tax_pct consistency.
    inv = RawCADInventory(
        file_path="gst.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=10.0, unit="m2"),
            ExtractedElement(element_id="RM-001", category="room", subtype="vitrified_tile_flooring", quantity=10.0, unit="m2"),
        ],
    )
    boq_flat, _, _ = boq_agent.compute_boq_from_selections([], inv, project_name="GST Flat", rate_book_id="IN-BASE-2026")
    bad_flat_items = list(boq_flat.items)
    bad_flat_items[0] = bad_flat_items[0].model_copy(update={"gst_amount": bad_flat_items[0].gst_amount + 0.50})
    ok_f, iss_f, _, _ = validator.run_deterministic_validation(inv, boq_flat.model_copy(update={"items": bad_flat_items}))
    assert ok_f is False
    assert any(i.code == "MATH_LINE_GST_MISMATCH" for i in iss_f)

    boq_slab, _, _ = boq_agent.compute_boq_from_selections(
        [], inv, project_name="GST Slab", rate_book_id="IN-MUM-PREM-2026"
    )
    ok_s_good, iss_s_good, _, _ = validator.run_deterministic_validation(
        inv, boq_slab, rate_book_id="IN-MUM-PREM-2026"
    )
    assert ok_s_good is True, f"Unexpected slab issues: {iss_s_good}"
    ok_s_bad, iss_s_bad, _, _ = validator.run_deterministic_validation(
        inv, boq_slab.model_copy(update={"tax_pct": boq_slab.tax_pct + 1.0}), rate_book_id="IN-MUM-PREM-2026"
    )
    assert ok_s_bad is False
    assert any(i.code == "GST_PCT_MISMATCH" for i in iss_s_bad)


# ---------------------------------------------------------------------------
# 3. Intake Undercount, Scale & Opening Guards (H3, H4, H7, H8, #3, #7)
# ---------------------------------------------------------------------------


def test_h8_empty_pdf_triggers_no_elements_review() -> None:
    empty_boq = BOQEstimate(
        project_name="Blank",
        currency="INR",
        items=[],
        subtotal=0.0,
        contingency_amount=0.0,
        tax_amount=0.0,
        grand_total=0.0,
    )
    for dtype in ("pdf_vector", "pdf_raster"):
        inv = RawCADInventory(file_path="blank.pdf", drawing_type=dtype, units_detected="m", elements=[])
        ok, issues, _, _ = validator.run_deterministic_validation(inv, empty_boq)
        assert ok is False
        assert any(i.code == "NO_ELEMENTS_REVIEW" for i in issues)

    inv_unk = RawCADInventory(file_path="blank_unk.pdf", drawing_type="pdf_vector", units_detected="unknown", elements=[])
    ok_u, iss_u, _, _ = validator.run_deterministic_validation(inv_unk, empty_boq)
    assert ok_u is False
    assert any(i.code == "SCALE_UNKNOWN_REVIEW" for i in iss_u)


def test_h3_double_line_wall_collapse_guards_and_segmented_non_regression() -> None:
    def _total_len(segs):
        return sum(math.hypot(p2[0] - p1[0], p2[1] - p1[1]) for p1, p2, _, _ in segs)

    # 1. 3 parallel lines at 0.0, 0.2, 0.4 (15m total) MUST NOT collapse to 5m; emits WALL_COLLAPSE_REVIEW.
    warns3: list[str] = []
    segs3 = [
        ((0.0, 0.0), (5.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((0.0, 0.2), (5.0, 0.2), "brick_wall_200mm", "A-WALL"),
        ((0.0, 0.4), (5.0, 0.4), "brick_wall_200mm", "A-WALL"),
    ]
    out3, pairs3, _ = intake_chain._collapse_double_line_walls(segs3, warnings_out=warns3)
    assert pairs3 == 0
    assert math.isclose(_total_len(out3), 15.0, abs_tol=1e-3)
    assert any("WALL_COLLAPSE_REVIEW" in w for w in warns3)

    # 2. Distinct parallel walls 0.30m apart MUST NOT collapse (max_sep_m=0.25 default).
    segs30 = [
        ((0.0, 0.0), (5.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((0.0, 0.30), (5.0, 0.30), "brick_wall_200mm", "A-WALL"),
    ]
    out30, pairs30, _ = intake_chain._collapse_double_line_walls(segs30)
    assert pairs30 == 0
    assert math.isclose(_total_len(out30), 10.0, abs_tol=1e-3)

    # 3. Continuous 10m outer face + two disjoint 4m inner faces at 0.1524m (02_architectural_example-imperial.dwg pattern).
    segs_imp = [
        ((0.0, 0.0), (10.0, 0.0), "brick_wall_200mm", "A-WALL"),
        ((0.5, 0.1524), (4.5, 0.1524), "brick_wall_200mm", "A-WALL"),
        ((5.5, 0.1524), (9.5, 0.1524), "brick_wall_200mm", "A-WALL"),
    ]
    out_imp, pairs_imp, saved_imp = intake_chain._collapse_double_line_walls(segs_imp)
    assert pairs_imp == 2
    assert math.isclose(saved_imp, 8.0, abs_tol=1e-3)
    assert math.isclose(_total_len(out_imp), 10.0, abs_tol=1e-3)


def test_h4_legacy_polyline_walls_and_dropped_circle_ellipse_warnings(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-WALL-BRK")
    msp = doc.modelspace()
    # Legacy 2D POLYLINE wall (6m)
    msp.add_polyline2d([(0, 0), (4, 0), (4, 2)], dxfattribs={"layer": "A-WALL-BRK"})
    # Unsupported CIRCLE and ELLIPSE on wall layer
    msp.add_circle((1, 1), radius=1.0, dxfattribs={"layer": "A-WALL-BRK"})
    msp.add_ellipse(center=(3, 3), major_axis=(2, 0), ratio=0.5, dxfattribs={"layer": "A-WALL-BRK"})
    fp = tmp_path / "legacy_poly.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    walls = [e for e in parsed["cpu_elements"] if e["category"] == "wall"]
    assert len(walls) == 1
    assert math.isclose(walls[0]["quantity"], 18.0, abs_tol=0.1)
    drop_warns = [w for w in parsed["warnings"] if "UNSUPPORTED_WALL_ENTITIES_DROPPED" in w]
    assert drop_warns
    assert "CIRCLE=1" in drop_warns[0]
    assert "ELLIPSE=1" in drop_warns[0]
    assert "A-WALL-BRK" in drop_warns[0]


def test_h7_opening_dim_cliff_fix_and_plausibility_bounds(tmp_path: Path) -> None:
    assert intake_chain._dim_to_meters("90", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("20", 1.0) is None
    assert intake_chain._dim_to_meters("21", 1.0) is None
    assert intake_chain._dim_to_meters("36", 0.0254) == pytest.approx(0.9144, abs=1e-4)
    assert intake_chain._dim_to_meters("90cm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("900mm", 1.0) == pytest.approx(0.90)
    assert intake_chain._dim_to_meters("3'-0\"", 1.0) == pytest.approx(0.9144, abs=1e-4)

    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-DOOR")
    doc.blocks.new("DOOR-FLS-900")
    msp = doc.modelspace()
    for idx, bad_w in enumerate(("20", "21", "50m")):
        bref = msp.add_blockref("DOOR-FLS-900", (idx * 3.0, 0.0), dxfattribs={"layer": "A-DOOR"})
        bref.add_attrib("WIDTH", bad_w)
    fp = tmp_path / "bad_openings.dxf"
    doc.saveas(fp)

    parsed = intake_chain._parse_dxf_cpu(fp)
    oob = [w for w in parsed["warnings"] if "OPENING_DIM_OUT_OF_BOUNDS" in w]
    assert len(oob) == 3
    for el in parsed["cpu_elements"]:
        assert el["width_m"] is None


def test_strict_pdf_units_llm_lock_full_8000_budget_and_linear_dim_consensus() -> None:
    # 1. Strict PDF unit detection rejects area labels
    assert intake_chain._detect_pdf_units_strict("AREA 45 M2") == "unknown"
    assert intake_chain._detect_pdf_units_strict("45 m²") == "unknown"
    assert intake_chain._detect_pdf_units_strict("UNITS: METERS") == "m"

    # 2. LLM cannot flip scale_verified False -> True or relabel units_detected, and full 6000-char text passes.
    captured_payloads: list[dict] = []
    long_text = "UNITS: MM\n" + ("A" * 6000)

    def _fake_invoke(arg):
        captured_payloads.append(json.loads(arg["payload_json"]))
        return RawCADInventory(
            file_path="p.pdf",
            drawing_type="pdf_vector",
            units_detected="m",
            scale_factor_to_m=1.0,
            scale_verified=True,
            elements=[],
        )

    fake_llm = MagicMock()
    with patch.object(intake_chain, "build_chat_ollama", return_value=fake_llm), patch.object(
        intake_chain, "INTAKE_PROMPT"
    ) as mock_prompt:
        chain_mock = MagicMock()
        chain_mock.invoke.side_effect = _fake_invoke
        mock_prompt.__or__.return_value = chain_mock
        inv_locked = intake_chain._normalize_inventory(
            {
                "file_path": "p.pdf",
                "drawing_type": "pdf_vector",
                "units_detected": "mm",
                "scale_factor_to_m": 0.001,
                "scale_verified": False,
                "scale_source": "missing",
                "cpu_elements": [],
                "pdf_text": long_text,
                "pdf_text_char_budget": 8000,
                "warnings": [],
            }
        )
    assert len(captured_payloads[0]["pdf_text"]) == len(long_text)
    assert inv_locked.units_detected == "mm"
    assert inv_locked.scale_factor_to_m == 0.001
    assert inv_locked.scale_verified is False
    assert any("NO_ARCHITECTURAL_ELEMENTS" in w for w in inv_locked.warnings)

    # 3. Single linear DIMENSION on unknown header -> provisional (NOT verified).
    doc_unk = ezdxf.new("R2010")
    doc_unk.header["$INSUNITS"] = 0
    doc_unk.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(6000, 0), text="6000mm").render()
    u1, _, v1, s1, _, w1 = intake_chain._verify_dxf_scale(doc_unk.modelspace(), "unknown", 1.0, doc=doc_unk)
    assert (u1, v1, s1) == ("unknown", False, "provisional_single_dim")
    assert any("SCALE_PROVISIONAL_SINGLE_DIM" in w for w in w1)

    # 4. Single disagreeing linear DIMENSION on metre header -> provisional.
    doc_dis = ezdxf.new("R2010")
    doc_dis.header["$INSUNITS"] = 6
    doc_dis.modelspace().add_linear_dim(base=(0, 2), p1=(0, 0), p2=(6000, 0), text="6000mm").render()
    u2, _, v2, s2, _, w2 = intake_chain._verify_dxf_scale(doc_dis.modelspace(), "m", 1.0, doc=doc_dis)
    assert (u2, v2, s2) == ("unknown", False, "provisional_single_dim")
    assert any("SCALE_PROVISIONAL_SINGLE_DIM" in w for w in w2)

    # 5. Radial/diameter/angular text and dimtype 3/4 ignored; unlabeled "3000" on metre drawing NOT 1000x rescaled.
    for non_lin in ("R3000", "Ø1200", "%%c1200", "45°", "45%%d"):
        assert intake_chain._parse_dim_text_to_meters(non_lin, 1.0) is None
    assert intake_chain._parse_dim_text_to_meters("3000", 1.0) == 3000.0
    assert intake_chain._parse_dim_text_to_meters("3000", 1.0, header_units_known=False) is None


# ---------------------------------------------------------------------------
# 4. Security, Export, Worker Timeout & Fallback Honesty (H6, H9, #12–#15)
# ---------------------------------------------------------------------------


def test_h9_csv_and_xlsx_formula_injection_and_ui_api_key_contract(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_server(tmp_path, monkeypatch)
    for bad in ('=HYPERLINK("http://x","y")', "+CMD", "\t=SUM(1,2)", "\r-2+3", "@SUM(1,2)"):
        assert export_xlsx._safe_excel_text(bad).startswith("'")

    inv = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=10.0, unit="m2")],
    )
    boq, _, _ = boq_agent.compute_boq_from_selections([], inv, project_name="Safe CSV")
    boq.items[0] = boq.items[0].model_copy(update={"description": "\t=SUM(1,2)"})
    fin = master_graph._run_finalize_node(
        {
            "thread_id": "safe-csv-t1",
            "client_id": "default",
            "file_path": "samples/case_01_studio.dxf",
            "raw_inventory": inv.model_dump(),
            "boq_draft": boq.model_dump(),
            "validation_report": {"passed": True, "issues": []},
        }
    )
    rows = list(csv.reader(Path(fin["output_artifacts"]["csv"]).open("r", encoding="utf-8")))
    assert rows[1][3] == "'\t=SUM(1,2)"
    wb = load_workbook(fin["output_artifacts"]["xlsx"], data_only=False)
    assert wb["Detailed BOQ"]["D2"].value == "'\t=SUM(1,2)"

    # Static UI contract check for optional BOQ_API_KEY
    app_js = Path("static/app.js").read_text(encoding="utf-8")
    assert "sessionStorage" in app_js
    assert "X-API-Key" in app_js
    assert "401" in app_js
    assert "URL.createObjectURL" in app_js
    for js_file in ("static/app.js", "static/hitl_drawer.js", "static/svg_viewer.js"):
        src = Path(js_file).read_text(encoding="utf-8")
        code_only = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("//"))
        assert "innerHTML" not in code_only
        assert "http://" not in code_only
        assert "https://" not in code_only


def test_upload_bom_long_filename_and_dwg_failure_cleanup(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _state_db, _ckpt_db, _out_dir, up_dir = _isolate_server(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            # 1. UTF-8 BOM ASCII DXF accepted
            bom_dxf = b"\xef\xbb\xbf0\r\nSECTION\r\n2\r\nHEADER\r\n0\r\nEOF\r\n"
            with patch.object(server, "run_boq_workflow", return_value={"next": [], "state": {}}):
                r_bom = client.post(
                    "/generate-boq/upload",
                    files={"file": ("bom.dxf", bom_dxf, "application/octet-stream")},
                )
                assert r_bom.status_code == 200, r_bom.text

                # 2. >255-byte upload filename sanitized & truncated < 120 chars with 16-hex prefix
                long_name = ("a" * 300) + ".dxf"
                r_long = client.post(
                    "/generate-boq/upload",
                    files={"file": (long_name, bom_dxf, "application/octet-stream")},
                )
                assert r_long.status_code == 200, r_long.text
                saved_files = [p for p in up_dir.iterdir() if p.is_file() and p.suffix == ".dxf"]
                assert all(len(p.name) < 120 for p in saved_files)
                assert any(len(p.name.split("_", 1)[0]) == 16 for p in saved_files)

            # 3. DWG conversion failure unlinks uploaded .dwg and removes conv_* directory
            for p in list(up_dir.iterdir()):
                if p.is_file():
                    p.unlink()
            with patch.object(
                server,
                "convert_dwg_to_dxf_cpu",
                side_effect=intake_chain.DWGConversionError("DWG_CONVERSION_FAILED", "boom"),
            ):
                r_dwg = client.post(
                    "/generate-boq/upload",
                    files={"file": ("broken.dwg", b"AC1032FAKE", "application/acad")},
                )
                assert r_dwg.status_code == 422
            assert list(up_dir.glob("*.dwg")) == []
            assert list(up_dir.glob("conv_*")) == []
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_h6_and_15_safe_env_future_order_and_timeout_zombie_thread_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("MAX_VRAM_MB_WARN", "abc")
    monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "oops")
    assert gpu_guard.safe_env_int("MAX_VRAM_MB_WARN", 3584, min_val=1) == 3584
    assert gpu_guard.safe_env_float("JOB_TIMEOUT_SECONDS", 600.0, min_val=0.01) == 600.0
    # Does not crash get_vram_snapshot even with invalid MAX_VRAM_MB_WARN
    snap = gpu_guard.get_vram_snapshot(stage="env-guard")
    assert "stage" in snap

    async def _run() -> None:
        guard = gpu_guard.GPUGuard()
        monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "0.15")
        order_log: list[str] = []
        release_evt = threading.Event()
        job2_started = threading.Event()

        def _slow_worker() -> dict:
            release_evt.wait(timeout=3.0)
            return {"next": [], "state": {}}

        def _job2_worker() -> dict:
            job2_started.set()
            return {"next": [], "state": {}}

        def _spy_flush(stage: str = ""):
            order_log.append(f"flush:{stage}:fut_done={f1.done()}")
            raise RuntimeError("simulated flush error")

        monkeypatch.setattr(gpu_guard, "flush_cuda_cache", _spy_flush)
        assert guard.try_claim_resume("zombie-th") is True
        _, f1 = await guard.submit("zombie-th", lambda: guard.run_blocking(_slow_worker), job_id="z-1")
        r1 = await asyncio.wait_for(f1, timeout=5.0)
        assert r1.status == "failed" and "JobTimeoutError" in (r1.error or "")
        # Future was resolved BEFORE flush_cuda_cache ran (#15).
        assert any("flush:job_done:z-1:fut_done=True" in e for e in order_log)

        # Zombie thread is STILL alive: semaphore & resume claim MUST remain held (H6).
        assert guard.try_claim_resume("zombie-th") is False
        monkeypatch.setenv("JOB_TIMEOUT_SECONDS", "5.0")
        _, f2 = await guard.submit("other-th", lambda: guard.run_blocking(_job2_worker), job_id="z-2")
        await asyncio.sleep(0.15)
        assert not job2_started.is_set(), "Job 2 overlapped with timed-out zombie worker thread!"

        # Release zombie thread -> Job 2 runs and completes cleanly, resume claim released.
        release_evt.set()
        r2 = await asyncio.wait_for(f2, timeout=5.0)
        assert r2.status == "completed"
        assert job2_started.is_set()
        assert guard.try_claim_resume("zombie-th") is True
        guard.release_resume("zombie-th")
        await guard.stop()

    asyncio.run(asyncio.wait_for(_run(), timeout=15.0))


def test_12_and_14_bridge_substitution_honesty_and_ambiguity_propagation(tmp_path: Path) -> None:
    db_file = tmp_path / "rates_amb.db"
    json_file = tmp_path / "rates_amb.json"
    rates_db.init_rates_db(db_path=db_file, json_path=json_file)
    csv_file = tmp_path / "amb.csv"
    csv_file.write_text(
        "rate_code,category,subtype,description,keywords,unit,unit_rate,wastage_pct,gst_pct\n"
        "AMB-A,other,zebra_tie_a,Widget alpha,zebra tie,nos,100.0,0,18\n"
        "AMB-B,other,zebra_tie_b,Widget beta,zebra tie,nos,120.0,0,18\n",
        encoding="utf-8",
    )
    rates_db.import_rate_book(csv_file, rate_book_id="IN-AMB-2026", db_path=db_file)

    # 1. #12: Invalid LLM selection rescued by FTS5 sets bridge_substitutions + agent_fallback_used=True (C4 Option A).
    inv = RawCADInventory(
        file_path="b.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=10.0, unit="m2")],
    )
    bad_sel = [BOQLineSelection(element_id="W-001", rate_code="DOOR-FLS-900", quantity=10.0, unit="m2")]
    with patch.object(
        boq_agent,
        "_invoke_deep_agent_for_selections",
        return_value=(bad_sel, [], [], "mock_bad_llm", {"partition_id": "P-001", "mode": "mock_bad_llm", "fallback_used": False, "agent_steps": 1, "tool_calls": 0}),
    ):
        est = boq_agent.run_boq_estimator(inv, project_name="Bridge Test", rate_book_id="IN-BASE-2026")
    assert est["agent_fallback_used"] is True
    assert len(est["bridge_substitutions"]) == 1
    assert est["bridge_substitutions"][0]["requested_rate_code"] == "DOOR-FLS-900"
    assert est["bridge_substitutions"][0]["substituted_rate_code"] == "WALL-BRK-200"
    assert any("DETERMINISTIC_BRIDGE_SUBSTITUTION" in a for a in est["boq_draft"]["assumptions"])

    # 2. #14: Ambiguous tie propagates AMBIGUOUS_RATE_MATCH into boq.assumptions AND ValidationReport.issues.
    amb_inv = RawCADInventory(
        file_path="amb.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[ExtractedElement(element_id="OTH-001", category="other", subtype="zebra_tie", quantity=1.0, unit="nos")],
    )
    with patch.dict("os.environ", {"RATES_DB_PATH": str(db_file)}):
        amb_boq, amb_unres, _ = boq_agent.compute_boq_from_selections(
            [], amb_inv, project_name="Amb Test", rate_book_id="IN-AMB-2026"
        )
        assert not amb_unres
        assert any("AMBIGUOUS_RATE_MATCH" in a for a in amb_boq.assumptions)
        rep = validator.validate_boq(amb_inv, amb_boq, run_llm_audit=False, rate_book_id="IN-AMB-2026")
        assert any(i.code == "AMBIGUOUS_RATE_MATCH" and i.severity == "warning" for i in rep.issues)

    assert "torch" not in sys.modules

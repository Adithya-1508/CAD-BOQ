"""Feature 001 tests: zero-arithmetic LLM selections, wastage, GST slabs, assemblies & CATALOG_MISS_REVIEW."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import pytest

import master_graph
from boq_agent import compute_boq_from_selections
from rates_db import init_rates_db
from schemas import (
    BOQLineSelection,
    BOQSelectionDraft,
    ExtractedElement,
    RawCADInventory,
)
from validator import has_non_retryable_error, validate_boq


def _base_inventory(elements: list[ExtractedElement]) -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/synthetic.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=elements,
    )


def test_selection_aliases_and_json_schema() -> None:
    sel = BOQLineSelection.model_validate(
        {
            "cad_element_id": "W-001",
            "rate_id": "WALL-BRK-200",
            "quantity": 60.0,
            "unit": "m2",
            "notes": "alias test",
        }
    )
    assert sel.element_id == "W-001"
    assert sel.rate_code == "WALL-BRK-200"
    schema = BOQSelectionDraft.model_json_schema()
    assert "selections" in schema["properties"]


def test_zero_math_costing_baseline_vs_wastage_vs_mumbai_slabs() -> None:
    init_rates_db()
    inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=100.0,
                unit="m2",
            ),
            ExtractedElement(
                element_id="RM-001",
                category="room",
                subtype="vitrified_tile_flooring",
                layer="A-ROOM",
                quantity=50.0,
                unit="m2",
            ),
            ExtractedElement(
                element_id="SLB-001",
                category="slab",
                subtype="rcc_slab_150mm",
                layer="A-SLAB",
                quantity=50.0,
                unit="m2",
            ),
        ]
    )
    sels = [
        BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=100.0, unit="m2"),
        BOQLineSelection(element_id="RM-001", rate_code="FLR-TILE-600", quantity=50.0, unit="m2"),
        BOQLineSelection(element_id="SLB-001", rate_code="SLB-RCC-150", quantity=50.0, unit="m2"),
    ]

    # 1. Baseline IN-BASE-2026: flat 18% GST, 0% wastage
    base_boq, unresolved, _ = compute_boq_from_selections(
        sels, inv, project_name="Base Test", rate_book_id="IN-BASE-2026"
    )
    assert unresolved == []
    assert base_boq.wastage_enabled is False
    assert base_boq.gst_mode == "flat"
    assert all(it.wastage_qty == 0.0 for it in base_boq.items)
    rep_base = validate_boq(inv, base_boq, run_llm_audit=False, rate_book_id="IN-BASE-2026")
    assert rep_base.passed is True

    # 2. Opt-in wastage on IN-BASE-2026 increases billable qty & totals deterministically
    wast_boq, _, _ = compute_boq_from_selections(
        sels, inv, project_name="Wastage Test", rate_book_id="IN-BASE-2026", enable_wastage=True
    )
    assert wast_boq.wastage_enabled is True
    assert wast_boq.grand_total > base_boq.grand_total
    rep_wast = validate_boq(inv, wast_boq, run_llm_audit=False, rate_book_id="IN-BASE-2026")
    assert rep_wast.passed is True

    # 3. Mumbai Premium IN-MUM-PREM-2026: category_slab GST (12%/18%/28%) + default wastage ON
    mum_boq, _, _ = compute_boq_from_selections(
        sels, inv, project_name="Mumbai Test", rate_book_id="IN-MUM-PREM-2026"
    )
    assert mum_boq.wastage_enabled is True
    assert mum_boq.gst_mode == "category_slab"
    gst_by_el = {it.element_id: it.gst_pct for it in mum_boq.items}
    assert gst_by_el["SLB-001"] == 12.0
    assert gst_by_el["W-001"] == 18.0
    assert gst_by_el["RM-001"] == 28.0
    rep_mum = validate_boq(inv, mum_boq, run_llm_audit=False, rate_book_id="IN-MUM-PREM-2026")
    assert rep_mum.passed is True


def test_composite_assembly_expansion_115mm_wall() -> None:
    init_rates_db()
    inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-115",
                category="wall",
                subtype="115mm_brick_wall",
                layer="A-WALL-BRK",
                quantity=20.0,
                unit="m2",
                assembly_hint="ASM-WALL-BRK-115",
            )
        ]
    )
    boq, unresolved, _ = compute_boq_from_selections(
        [],
        inv,
        project_name="Assembly Test",
        rate_book_id="IN-BASE-2026",
        expand_assemblies=True,
    )
    assert unresolved == []
    assert boq.assemblies_expanded is True
    assert len(boq.items) == 3
    by_code = {it.rate_code: it for it in boq.items}
    assert by_code["WALL-BRK-115"].quantity == 20.0
    assert by_code["PLS-INT-12MM"].quantity == 40.0
    assert by_code["PNT-INT-EMUL"].quantity == 40.0
    assert all(it.parent_element_id == "W-115" for it in boq.items)
    assert all(it.assembly_code == "ASM-WALL-BRK-115" for it in boq.items)

    # Expected subtotal: 20*1050 + 40*320 + 40*260 = 21000 + 12800 + 10400 = 44200.00
    assert boq.subtotal == 44200.00
    report = validate_boq(inv, boq, run_llm_audit=False, rate_book_id="IN-BASE-2026")
    assert report.passed is True


def test_out_of_catalog_triggers_fail_fast_hitl_without_retries(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(tmp_path / "boq_state.db"))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(tmp_path / "checkpoints.db"))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    init_rates_db()
    specialty_inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=10.0,
                unit="m2",
            ),
            ExtractedElement(
                element_id="CH-001",
                category="fixture",
                subtype="chiller_unit_50tr",
                layer="M-HVAC",
                quantity=1.0,
                unit="nos",
            ),
        ]
    )

    def fake_intake(_state):
        return {"raw_inventory": specialty_inv.model_dump(), "execution_log": ["specialty intake"]}

    def fake_deep_agent(**_kwargs):
        return [], [], ["/workspace/batch_inventory.json"], "mock_empty"

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch("boq_agent._invoke_deep_agent_for_selections", side_effect=fake_deep_agent),
    ):
        graph = master_graph.build_master_graph(checkpointer_type="memory")
        config = {"configurable": {"thread_id": "test-catalog-miss-1"}}
        graph.invoke(
            {
                "thread_id": "test-catalog-miss-1",
                "file_path": "samples/synthetic.dxf",
                "project_name": "Catalog Miss Test",
                "currency": "INR",
                "rate_book_id": "IN-BASE-2026",
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )
        paused = graph.get_state(config)
        assert paused.next == ("human_approval",)
        assert paused.values["retry_count"] == 0
        assert paused.values["unresolved_elements"] == ["CH-001"]
        assert "CH-001" in paused.values["catalog_miss_hints"]
        assert has_non_retryable_error(paused.values["validation_report"]) is True
        codes = {i["code"] for i in paused.values["validation_report"]["issues"]}
        assert "CATALOG_MISS_REVIEW" in codes
        # Must NOT silently substitute OTHER-MISC!
        item_codes = {it["rate_code"] for it in paused.values["boq_draft"]["items"]}
        assert "OTHER-MISC" not in item_codes


def test_explicit_unresolved_not_overridden_by_fuzzy_fts() -> None:
    init_rates_db()
    # 'textured_acoustic_brick_wall' fuzzy-matches walls via FTS5, NOT exact subtype.
    inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-FZY",
                category="wall",
                subtype="textured_acoustic_brick_wall",
                layer="A-WALL-SPEC",
                quantity=15.0,
                unit="m2",
            )
        ]
    )
    sels = [
        BOQLineSelection(
            element_id="W-FZY",
            rate_code="UNRESOLVED",
            quantity=15.0,
            unit="m2",
            unresolved=True,
        )
    ]
    boq, unresolved, hints = compute_boq_from_selections(
        sels, inv, project_name="Unresolved Guard", rate_book_id="IN-BASE-2026"
    )
    assert unresolved == ["W-FZY"]
    assert "W-FZY" in hints
    assert boq.items == []


def test_patch_boq_items_rejects_unit_mismatch_and_qty_mutation() -> None:
    from boq_agent import patch_boq_items

    init_rates_db()
    inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
            ),
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                layer="A-DOOR",
                quantity=2.0,
                unit="nos",
            ),
        ]
    )
    boq, _, _ = compute_boq_from_selections([], inv, project_name="Patch Guard", rate_book_id="IN-BASE-2026")
    # Try to patch item 1 (m2 wall) with a 'nos' door rate_code AND mutated qty=999.0!
    bad_sel = BOQLineSelection(
        element_id="W-001",
        rate_code="DOOR-FLS-900",  # unit='nos' != 'm2'
        quantity=999.0,            # must remain anchored to src_el.quantity=60.0
        unit="nos",
    )
    patched, unresolved, _ = patch_boq_items(boq, inv, [bad_sel], [1], rate_book_id="IN-BASE-2026")
    assert unresolved == []
    item1 = patched.items[0]
    assert item1.rate_code == "WALL-BRK-200"
    assert item1.unit == "m2"
    assert item1.quantity == 60.0
    assert patched.items[1] == boq.items[1]


def test_duplicate_element_ids_deduped_in_costing_and_partition() -> None:
    from boq_agent import partition_inventory

    init_rates_db()
    # RawCADInventory rejects duplicates on normal validation; use model_construct
    # to verify _dedupe_elements() still protects costing/partitioning on untrusted dicts.
    el_dup = ExtractedElement(
        element_id="W-001",
        category="wall",
        subtype="brick_wall_200mm",
        layer="A-WALL-BRK",
        quantity=30.0,
        unit="m2",
    )
    dup_inv = RawCADInventory.model_construct(
        file_path="samples/synthetic.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[el_dup, el_dup.model_copy()],
        ocr_notes=[],
        warnings=[],
        scale_verified=False,
        scale_source="header",
        candidate_scale_ratios=[],
        schedule_entries=[],
        deduction_policy="is1200_separate_net_for_finishes",
    )
    parts = partition_inventory(dup_inv, max_items=12)
    assert sum(p.element_count for p, _ in parts) == 1
    boq, _, _ = compute_boq_from_selections([], dup_inv, project_name="Dedup Test", rate_book_id="IN-BASE-2026")
    assert len(boq.items) == 1
    assert boq.subtotal == 30.0 * 1450.0


def test_assembly_uses_net_area_for_plaster_and_paint() -> None:
    init_rates_db()
    inv = _base_inventory(
        [
            ExtractedElement(
                element_id="W-NET",
                category="wall",
                subtype="115mm_brick_wall",
                layer="A-WALL-BRK",
                quantity=20.0,
                unit="m2",
                assembly_hint="ASM-WALL-BRK-115",
                gross_area_m2=20.0,
                opening_deduction_m2=3.33,
                net_area_m2=16.67,
            )
        ]
    )
    boq, unresolved, _ = compute_boq_from_selections(
        [],
        inv,
        project_name="IS1200 Net Assembly",
        rate_book_id="IN-BASE-2026",
        expand_assemblies=True,
    )
    assert unresolved == []
    by_code = {it.rate_code: it for it in boq.items}
    # Masonry uses gross area (20.0 m2); plaster & paint use net_area_m2 (16.67 * 2 = 33.34 m2)
    assert by_code["WALL-BRK-115"].quantity == 20.0
    assert by_code["PLS-INT-12MM"].quantity == 33.34
    assert by_code["PNT-INT-EMUL"].quantity == 33.34


def test_canonicalize_llm_elements_and_enum_shortlist_schema() -> None:
    from unittest.mock import MagicMock, patch

    import boq_agent
    from intake_chain import _canonicalize_llm_elements

    raw = [
        ExtractedElement(element_id="WALL", category="wall", subtype="brick", quantity=84.0, unit="m2"),
        ExtractedElement(element_id="ZONE A", category="flooring", subtype="area", quantity=20.0, unit="m2"),
        ExtractedElement(element_id="ZONE B", category="flooring", subtype="area", quantity=20.0, unit="m2"),
    ]
    canon = _canonicalize_llm_elements(raw, default_source="ocr")
    assert [e.element_id for e in canon] == ["W-001", "FLR-001", "FLR-002"]
    assert all(e.source == "ocr" for e in canon)

    shortlist = {
        "W-001": [{"rate_code": "WALL-BRK-200", "unit": "m2"}],
        "FLR-001": [{"rate_code": "FLR-TILE-AREA", "unit": "m2"}],
        "FLR-002": [{"rate_code": "FLR-TILE-AREA", "unit": "m2"}],
    }
    txt = boq_agent._format_shortlist_lines(canon, shortlist)
    assert '"WALL-BRK-200"' in txt
    assert "WALL-BRK-200(m2)" not in txt

    from langchain_core.runnables import RunnableLambda

    captured: dict = {}
    fake_llm = MagicMock()
    fake_llm.with_structured_output.side_effect = lambda cls, method="json_schema": (
        captured.update({"schema": cls.model_json_schema(), "method": method}) or RunnableLambda(lambda _x: None)
    )
    with patch.object(boq_agent, "build_chat_ollama", return_value=fake_llm):
        boq_agent._synthesize_selections_json_schema(
            partition_id="P-001",
            elements=canon,
            shortlist=shortlist,
            shortlist_text=txt,
            tool_notes="",
            prior_errors=None,
        )

    assert captured["method"] == "json_schema"
    sel_props = captured["schema"]["$defs"]["StrictBOQLineSelection"]["properties"]
    assert set(sel_props["element_id"]["enum"]) == {"W-001", "FLR-001", "FLR-002"}
    assert sel_props["rate_code"]["enum"] == ["WALL-BRK-200", "FLR-TILE-AREA", "UNRESOLVED"]

    # Ranked shortlist order preserved (WALL-BRK-200 / WALL-DRY-100 stay ahead of WALL-BRK-115)
    ranked_sl = {
        "W-001": [
            {"rate_code": "WALL-BRK-200", "unit": "m2"},
            {"rate_code": "WALL-BRK-115", "unit": "m2"},
        ],
        "W-002": [
            {"rate_code": "WALL-DRY-100", "unit": "m2"},
            {"rate_code": "WALL-BLK-150", "unit": "m2"},
            {"rate_code": "WALL-BRK-115", "unit": "m2"},
        ],
    }
    w_els = [
        ExtractedElement(element_id="W-001", category="wall", subtype="brick_wall_200mm", quantity=60.0, unit="m2"),
        ExtractedElement(element_id="W-002", category="wall", subtype="drywall_partition_100mm", quantity=18.0, unit="m2"),
    ]
    captured2: dict = {}
    fake_llm2 = MagicMock()
    fake_llm2.with_structured_output.side_effect = lambda cls, method="json_schema": (
        captured2.update({"schema": cls.model_json_schema()}) or RunnableLambda(lambda _x: None)
    )
    with patch.object(boq_agent, "build_chat_ollama", return_value=fake_llm2):
        boq_agent._synthesize_selections_json_schema(
            partition_id="P-001",
            elements=w_els,
            shortlist=ranked_sl,
            shortlist_text=boq_agent._format_shortlist_lines(w_els, ranked_sl),
            tool_notes="",
            prior_errors=None,
        )
    assert captured2["schema"]["$defs"]["StrictBOQLineSelection"]["properties"]["rate_code"]["enum"] == [
        "WALL-BRK-200",
        "WALL-BRK-115",
        "WALL-DRY-100",
        "WALL-BLK-150",
        "UNRESOLVED",
    ]

    # Verified DXF vector intake skips redundant LLM normalization (Article I)
    import intake_chain

    with patch.object(intake_chain, "build_chat_ollama", side_effect=AssertionError("Should skip LLM!")):
        inv_out = intake_chain._normalize_inventory(
            {
                "file_path": "samples/case_01_studio.dxf",
                "drawing_type": "dxf",
                "units_detected": "m",
                "scale_factor_to_m": 1.0,
                "scale_verified": True,
                "scale_source": "header",
                "cpu_elements": [e.model_dump() for e in w_els],
                "ocr_notes": [],
                "warnings": [],
            }
        )
    assert len(inv_out.elements) == 2

    # Mixed PDF restricts OCR strictly to raster_page_indices
    seen_ocr_targets: list[str] = []
    with (
        patch.object(intake_chain, "_run_yolo_sequential", return_value=[]),
        patch.object(
            intake_chain,
            "_run_tiled_paddleocr_cpu",
            side_effect=lambda imgs, tile_enabled=True: (seen_ocr_targets.extend(imgs) or []),
        ),
        patch.object(intake_chain, "flush_cuda_cache", return_value={}),
    ):
        intake_chain.run_sequential_vision_and_ocr(
            {
                "drawing_type": "pdf_vector",
                "run_vision": True,
                "rendered_images": ["p0_nonexistent.png", "p1_nonexistent.png", "p2_nonexistent.png"],
                "raster_page_indices": [1],
                "warnings": [],
                "units_detected": "m",
            }
        )
    assert seen_ocr_targets == ["p1_nonexistent.png"]


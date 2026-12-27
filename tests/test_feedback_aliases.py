"""Feature 003 tests: HITL corrections, firm layer-alias precedence, and cache invalidation."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import ezdxf
import pytest
from fastapi.testclient import TestClient

import master_graph
import server
import state_store
from boq_agent import compute_boq_from_selections
from intake_chain import _parse_dxf_cpu
from rates_db import init_rates_db
from schemas import BOQLineSelection, ExtractedElement, RawCADInventory


def _build_custom_layers_dxf(path: Path) -> Path:
    doc = ezdxf.new("R2018")
    doc.header["$INSUNITS"] = 6  # meters
    msp = doc.modelspace()

    # Non-standard firm wall layer
    msp.add_line((0, 0), (5, 0), dxfattribs={"layer": "ARCH_MASONRY_INT"})
    # Built-in keyword wall layer (must be overridden by exact firm alias)
    msp.add_line((0, 4), (5, 4), dxfattribs={"layer": "A-WALL-EXT"})
    # Closed polyline on custom firm room layer (no built-in ROOM/FLR/CEIL keyword)
    msp.add_lwpolyline(
        [(0, 0), (5, 0), (5, 4), (0, 4)],
        close=True,
        dxfattribs={"layer": "CUSTOM_AREA_Z01"},
    )
    # Custom block INSERT on firm opening layer (no built-in keyword match)
    blk = doc.blocks.new(name="CUSTOM_OPENING")
    blk.add_line((0, 0), (1.2, 0))
    msp.add_blockref("CUSTOM_OPENING", (2.0, 0.0), dxfattribs={"layer": "FIRM_OPN_X01"})

    doc.saveas(str(path))
    return path


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    state_store.init_state_store(state_db)
    return state_db, ckpt_db, out_dir


def test_firm_layer_alias_strict_precedence_and_provenance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    dxf_path = _build_custom_layers_dxf(tmp_path / "firm_layers.dxf")

    # Baseline without aliases: ARCH_MASONRY_INT ignored, A-WALL-EXT -> external_brick_wall_230mm
    before = _parse_dxf_cpu(dxf_path, client_id="default")
    by_layer_before = {el["layer"]: el for el in before["cpu_elements"]}
    assert "ARCH_MASONRY_INT" not in by_layer_before
    assert by_layer_before["A-WALL-EXT"]["subtype"] == "external_brick_wall_230mm"
    assert by_layer_before["FIRM_OPN_X01"]["category"] == "other"
    assert "CUSTOM_AREA_Z01" not in by_layer_before

    with TestClient(server.app) as client:
        rev0 = client.get("/health").json()["alias_revision"]
        a1 = client.post(
            "/layer-aliases",
            json={
                "layer_pattern": "A-WALL-EXT",
                "category": "wall",
                "subtype": "brick_wall_115mm",
                "notes": "Firm uses 115mm cladding override",
            },
        ).json()
        a2 = client.post(
            "/layer-aliases",
            json={
                "layer_pattern": "ARCH_MASONRY_*",
                "category": "wall",
                "subtype": "aac_block_150mm",
            },
        ).json()
        a3 = client.post(
            "/layer-aliases",
            json={
                "layer_pattern": "FIRM_OPN_X01",
                "category": "door",
                "subtype": "glass_door_1200mm",
            },
        ).json()
        a4 = client.post(
            "/layer-aliases",
            json={
                "layer_pattern": "CUSTOM_AREA_Z01",
                "category": "room",
                "subtype": "vitrified_tile_flooring",
            },
        ).json()
        assert a4["alias_revision"] == rev0 + 4

        listed = client.get("/layer-aliases").json()
        assert len(listed["aliases"]) == 4

        after = _parse_dxf_cpu(dxf_path, client_id="default")
        by_layer_after = {el["layer"]: el for el in after["cpu_elements"]}

        # Strict precedence + provenance in dimensions_note and warnings
        assert by_layer_after["A-WALL-EXT"]["subtype"] == "brick_wall_115mm"
        assert "alias:A-WALL-EXT" in by_layer_after["A-WALL-EXT"]["dimensions_note"]
        assert by_layer_after["ARCH_MASONRY_INT"]["subtype"] == "aac_block_150mm"
        assert "alias:ARCH_MASONRY_*" in by_layer_after["ARCH_MASONRY_INT"]["dimensions_note"]
        assert by_layer_after["FIRM_OPN_X01"]["category"] == "door"
        assert by_layer_after["FIRM_OPN_X01"]["subtype"] == "glass_door_1200mm"
        assert "alias:FIRM_OPN_X01" in by_layer_after["FIRM_OPN_X01"]["dimensions_note"]
        assert by_layer_after["CUSTOM_AREA_Z01"]["category"] == "room"
        assert "alias:CUSTOM_AREA_Z01" in by_layer_after["CUSTOM_AREA_Z01"]["dimensions_note"]
        assert any("FIRM_ALIAS_APPLIED" in w for w in after["warnings"])

        # Deactivating alias bumps alias_revision and removes it from active list
        del_resp = client.delete(f"/layer-aliases/{a1['alias_id']}")
        assert del_resp.status_code == 200
        assert del_resp.json()["deactivated"] is True
        assert del_resp.json()["alias_revision"] == rev0 + 5
        active_ids = {row["alias_id"] for row in client.get("/layer-aliases").json()["aliases"]}
        assert a1["alias_id"] not in active_ids
        assert {a2["alias_id"], a3["alias_id"], a4["alias_id"]} == active_ids


def test_hitl_resume_persists_corrections_aliases_and_invalidates_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    calls = {"count": 0}

    inv_ok = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
            )
        ],
    )
    inv_unknown = inv_ok.model_copy(update={"units_detected": "unknown"})
    boq_orig, _, _ = compute_boq_from_selections(
        [BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=60.0, unit="m2")],
        inv_ok,
        project_name="Alias HITL Test",
        rate_book_id="IN-BASE-2026",
    )
    boq_override, _, _ = compute_boq_from_selections(
        [BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-115", quantity=60.0, unit="m2")],
        inv_ok,
        project_name="Alias HITL Test",
        rate_book_id="IN-BASE-2026",
    )

    state_switch = {"unknown": False}

    def fake_intake(_state):
        inv = inv_unknown if state_switch["unknown"] else inv_ok
        return {"raw_inventory": inv.model_dump(), "execution_log": ["intake"]}

    def fake_estimator(_state):
        calls["count"] += 1
        return {
            "boq_draft": boq_orig.model_dump(),
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": [f"est={calls['count']}"],
        }

    try:
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                # 1. Seed cache with approved case_01 run
                r1 = client.post(
                    "/generate-boq",
                    json={
                        "file_path": "samples/case_01_studio.dxf",
                        "skip_llm_audit": True,
                        "wait": True,
                    },
                ).json()
                assert r1["cache_hit"] is False
                assert calls["count"] == 1

                # 2. Trigger HITL pause on a separate blueprint
                state_switch["unknown"] = True
                r_pause = client.post(
                    "/generate-boq",
                    json={
                        "file_path": "samples/case_05_corrupted_edge.pdf",
                        "skip_llm_audit": True,
                        "wait": True,
                    },
                ).json()
                assert r_pause["status"] == "interrupted"
                tid = r_pause["thread_id"]
                rev_before = client.get("/health").json()["alias_revision"]

                # 3. Resume with override_items + firm layer alias
                r_resume = client.post(
                    "/resume-boq",
                    json={
                        "thread_id": tid,
                        "wait": True,
                        "decision": {
                            "action": "override_items",
                            "reviewer": "chief-qs",
                            "notes": "Switch wall to 115mm & remember firm layer",
                            "override_boq": boq_override.model_dump(),
                            "layer_aliases": [
                                {
                                    "layer_pattern": "ARCH_CUSTOM_*",
                                    "category": "wall",
                                    "subtype": "brick_wall_115mm",
                                    "notes": "Learned during HITL",
                                }
                            ],
                        },
                    },
                )
                assert r_resume.status_code == 200, r_resume.text

                # Verify persisted correction, alias, and atomic revision bumps
                corrs = client.get("/corrections").json()
                assert corrs["alias_revision"] == rev_before + 2
                assert len(corrs["corrections"]) == 1
                assert corrs["corrections"][0]["element_id"] == "W-001"
                assert corrs["corrections"][0]["original_rate_code"] == "WALL-BRK-200"
                assert corrs["corrections"][0]["corrected_rate_code"] == "WALL-BRK-115"

                aliases = client.get("/layer-aliases").json()
                assert any(a["layer_pattern"] == "ARCH_CUSTOM_*" for a in aliases["aliases"])

                # 4. Re-running case_01 must MISS stale cache because alias_revision bumped
                state_switch["unknown"] = False
                calls_before_rerun = calls["count"]
                r_after = client.post(
                    "/generate-boq",
                    json={
                        "file_path": "samples/case_01_studio.dxf",
                        "skip_llm_audit": True,
                        "wait": True,
                    },
                ).json()
                assert r_after["cache_hit"] is False
                assert calls["count"] == calls_before_rerun + 1
    finally:
        master_graph._MASTER_GRAPH = old_graph

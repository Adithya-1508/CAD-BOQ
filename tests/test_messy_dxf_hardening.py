"""Feature 006 tests: nested INSERT blocks, cycle guard, HATCH room fallback, XREF & PAPERSPACE filtering."""

from __future__ import annotations

import sys
from pathlib import Path

import ezdxf

from intake_chain import _parse_dxf_cpu
from sample_generator import generate_all_samples


def test_adv_13_14_15_messy_dxf_fixtures(tmp_path: Path) -> None:
    manifest = generate_all_samples(out_dir=tmp_path, include_adversarial=True, overwrite_baseline=True)

    # adv_13: nested composite block inserted 2x (incl. 90 deg rotation)
    p13 = _parse_dxf_cpu(Path(manifest["adv_13_nested_blocks.dxf"]["file_path"]))
    els13 = {(e["category"], e["subtype"]): e["quantity"] for e in p13["cpu_elements"]}
    assert els13[("door", "flush_door_900mm")] == 2.0
    assert els13[("window", "aluminum_sliding_1200mm")] == 2.0
    assert els13[("fixture", "wc_wall_hung")] == 2.0
    assert els13[("fixture", "wash_basin")] == 2.0
    assert any("NESTED_BLOCKS_EXPANDED" in w for w in p13["warnings"])

    # adv_14: HATCH-only room boundaries with 1 m2 island hole subtracted (29 + 12 = 41 m2)
    p14 = _parse_dxf_cpu(Path(manifest["adv_14_hatched_rooms.dxf"]["file_path"]))
    rm14 = [e for e in p14["cpu_elements"] if e["category"] == "room"]
    assert len(rm14) == 1
    assert abs(rm14[0]["quantity"] - 41.0) < 0.05
    assert any("HATCH_ROOM_FALLBACK" in w for w in p14["warnings"])

    # adv_15: unresolved XREF surfaced as warning; PAPERSPACE fake geometry strictly excluded
    p15 = _parse_dxf_cpu(Path(manifest["adv_15_xref_paperspace.dxf"]["file_path"]))
    els15 = {(e["category"], e["subtype"]): e["quantity"] for e in p15["cpu_elements"]}
    assert els15[("wall", "brick_wall_200mm")] == 60.0
    assert els15[("room", "vitrified_tile_flooring")] == 24.0
    assert els15[("door", "flush_door_900mm")] == 1.0
    assert any("XREF_UNRESOLVED" in w and "site_grid.dwg" in w for w in p15["warnings"])
    assert any("PAPERSPACE_IGNORED" in w for w in p15["warnings"])
    assert any("TITLE BLOCK" in t for t in p15["dxf_texts"])
    assert "torch" not in sys.modules


def test_hatch_ignored_when_closed_room_polyline_exists(tmp_path: Path) -> None:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6
    doc.layers.add("A-ROOM")
    msp = doc.modelspace()
    msp.add_lwpolyline([(0, 0), (5, 0), (5, 4), (0, 4)], close=True, dxfattribs={"layer": "A-ROOM"})
    h = msp.add_hatch(color=5, dxfattribs={"layer": "A-ROOM"})
    h.paths.add_polyline_path([(0, 0), (5, 0), (5, 4), (0, 4)], is_closed=True)
    fp = tmp_path / "no_double_count.dxf"
    doc.saveas(fp)

    parsed = _parse_dxf_cpu(fp)
    rm = [e for e in parsed["cpu_elements"] if e["category"] == "room"]
    assert len(rm) == 1
    assert rm[0]["quantity"] == 20.0
    assert not any("HATCH_ROOM_FALLBACK" in w for w in parsed["warnings"])


def test_nested_block_cycle_and_depth_cap(tmp_path: Path) -> None:
    # 1. Circular block definition: BLK_A -> BLK_B -> BLK_A
    doc_cyc = ezdxf.new("R2010")
    doc_cyc.header["$INSUNITS"] = 6
    ba = doc_cyc.blocks.new("BLK_A")
    bb = doc_cyc.blocks.new("BLK_B")
    ba.add_blockref("BLK_B", (0, 0))
    bb.add_blockref("BLK_A", (0, 0))
    doc_cyc.modelspace().add_blockref("BLK_A", (0, 0))
    fp_cyc = tmp_path / "cycle.dxf"
    doc_cyc.saveas(fp_cyc)

    parsed_cyc = _parse_dxf_cpu(fp_cyc)
    assert any("BLOCK_CYCLE_DETECTED" in w for w in parsed_cyc["warnings"])

    # 2. Deep chain exceeding max_block_depth=1
    doc_deep = ezdxf.new("R2010")
    doc_deep.header["$INSUNITS"] = 6
    doc_deep.layers.add("A-DOOR")
    leaf = doc_deep.blocks.new("DOOR-FLS-900")
    leaf.add_lwpolyline([(0, 0), (0.9, 0), (0.9, 0.2), (0, 0.2)], close=True)
    l2 = doc_deep.blocks.new("LVL2")
    l2.add_blockref("DOOR-FLS-900", (0, 0), dxfattribs={"layer": "A-DOOR"})
    l1 = doc_deep.blocks.new("LVL1")
    l1.add_blockref("LVL2", (0, 0))
    doc_deep.modelspace().add_blockref("LVL1", (0, 0))
    fp_deep = tmp_path / "deep.dxf"
    doc_deep.saveas(fp_deep)

    parsed_capped = _parse_dxf_cpu(fp_deep, max_block_depth=1)
    assert any("BLOCK_DEPTH_CAPPED" in w for w in parsed_capped["warnings"])
    parsed_full = _parse_dxf_cpu(fp_deep, max_block_depth=4)
    assert not any("BLOCK_DEPTH_CAPPED" in w for w in parsed_full["warnings"])
    assert any(e["category"] == "door" and e["quantity"] == 1.0 for e in parsed_full["cpu_elements"])

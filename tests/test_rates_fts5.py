"""Feature 001 tests: SQLite FTS5 BM25 search, legacy migration, assemblies & regional rate books."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from fastapi.testclient import TestClient

from rates_db import (
    DEFAULT_RATE_BOOK_ID,
    batch_search_rate_catalog,
    find_best_rate,
    get_all_rates,
    get_assembly,
    get_catalog_hints,
    get_rate_book,
    init_rates_db,
    list_rate_books,
    prefetch_shortlist,
    search_rate_catalog_fts,
)
from server import app


def test_seeded_rate_books_and_baseline_counts() -> None:
    init_rates_db()
    books = {b["rate_book_id"]: b for b in list_rate_books()}
    assert set(books.keys()) == {"IN-BASE-2026", "IN-BLR-STD-2026", "IN-MUM-PREM-2026"}

    base = books["IN-BASE-2026"]
    assert base["is_default"] is True
    assert base["gst_mode"] == "flat"
    assert base["wastage_enabled"] is False

    blr = books["IN-BLR-STD-2026"]
    assert blr["gst_mode"] == "flat"
    assert blr["wastage_enabled"] is False

    mum = books["IN-MUM-PREM-2026"]
    assert mum["gst_mode"] == "category_slab"
    assert mum["wastage_enabled"] is True

    # Baseline rates: original 25 + 2 assembly components (WALL-BRK-115, PLS-INT-12MM)
    assert len(get_all_rates(rate_book_id=DEFAULT_RATE_BOOK_ID)) == 27
    # Regional books apply higher pricing than baseline
    base_wall = find_best_rate("wall", "brick_wall_200mm", "m2", rate_book_id="IN-BASE-2026")
    blr_wall = find_best_rate("wall", "brick_wall_200mm", "m2", rate_book_id="IN-BLR-STD-2026")
    mum_wall = find_best_rate("wall", "brick_wall_200mm", "m2", rate_book_id="IN-MUM-PREM-2026")
    assert base_wall and blr_wall and mum_wall
    assert base_wall["unit_rate"] == 1450.00
    assert blr_wall["unit_rate"] > base_wall["unit_rate"]
    assert mum_wall["unit_rate"] > blr_wall["unit_rate"]

    # Mumbai premium uses Indian category GST slabs (12% RCC slab, 18% walls, 28% vitrified tiles/WC)
    mum_slab = find_best_rate("slab", "rcc_slab_150mm", "m2", rate_book_id="IN-MUM-PREM-2026")
    mum_tile = find_best_rate("room", "vitrified_tile_flooring", "m2", rate_book_id="IN-MUM-PREM-2026")
    assert mum_slab and mum_slab["gst_pct"] == 12.0
    assert mum_wall["gst_pct"] == 18.0
    assert mum_tile and mum_tile["gst_pct"] == 28.0


def test_legacy_rates_db_migration_preserves_view(tmp_path: Path) -> None:
    legacy_db = tmp_path / "legacy_rates.db"
    mirror_json = tmp_path / "mirror.json"
    with sqlite3.connect(legacy_db) as conn:
        conn.execute(
            """
            CREATE TABLE material_rates (
                rate_code TEXT PRIMARY KEY,
                category TEXT NOT NULL,
                subtype TEXT NOT NULL,
                description TEXT NOT NULL,
                unit TEXT NOT NULL,
                unit_rate REAL NOT NULL,
                currency TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            "INSERT INTO material_rates VALUES ('WALL-BRK-200','wall','brick_wall_200mm','Old desc','m2',1450.0,'INR','2026-01-01')"
        )
        conn.commit()

    init_rates_db(legacy_db, mirror_json)
    with sqlite3.connect(legacy_db) as conn:
        obj_type = conn.execute(
            "SELECT type FROM sqlite_master WHERE name='material_rates'"
        ).fetchone()[0]
        assert obj_type == "view"
        row = conn.execute(
            "SELECT unit_rate FROM material_rates WHERE rate_code='WALL-BRK-200'"
        ).fetchone()
        assert row and row[0] == 1450.0
        fts_count = conn.execute("SELECT COUNT(*) FROM material_rates_fts").fetchone()[0]
        assert fts_count == 27 * 3  # 27 rates x 3 rate books


def test_fts5_top3_recall_and_sanitization() -> None:
    init_rates_db()
    variants = [
        ("half brick partition wall", "WALL-BRK-115"),
        ("115mm-brick (partition!)", "WALL-BRK-115"),
        ("200mm clay brick masonry", "WALL-BRK-200"),
        ("external 230mm brick perimeter", "WALL-EXT-230"),
        ("lightweight aac block wall", "WALL-BLK-150"),
        ("gypsum stud drywall office", "WALL-DRY-100"),
        ("solid core flush wooden door", "DOOR-FLS-900"),
        ("teak main entrance door", "DOOR-PNL-1000"),
        ("frameless toughened glass cabin door", "DOOR-GLS-1200"),
        ("2 hour fire rated steel door", "DOOR-FIRE-900"),
        ("powder coated aluminium sliding window", "WIN-ALU-1200"),
        ("upvc double glazed casement", "WIN-UPVC-1500"),
        ("bathroom fixed ventilator louver", "WIN-FIX-900"),
        ("600x600 vitrified room flooring", "FLR-TILE-600"),
        ("laminated wooden plank floor", "FLR-WOOD-LAM"),
        ("m25 rcc slab shuttering steel", "SLB-RCC-150"),
        ("ready mix concrete cubic meter", "SLB-CONC-M25"),
        ("gypsum false ceiling board", "CLG-GYP-12"),
        ("acoustic modular grid ceiling", "CLG-GRID-600"),
        ("wall hung ceramic toilet commode", "FIX-WC-STD"),
    ]
    hits = 0
    for query, expected_code in variants:
        top3 = search_rate_catalog_fts(query, rate_book_id="IN-BASE-2026", limit=3)
        if any(r["rate_code"] == expected_code for r in top3):
            hits += 1
    recall = hits / len(variants)
    assert recall >= 0.90, f"FTS5 top-3 recall too low: {hits}/{len(variants)} ({recall:.2%})"

    # Special characters & FTS5 operators must not raise OperationalError
    safe = search_rate_catalog_fts('brick" OR NEAR (115mm-wall)*', rate_book_id="IN-BASE-2026", limit=5)
    assert len(safe) >= 1


def test_out_of_catalog_specialty_returns_none_with_hints() -> None:
    init_rates_db()
    for cat, sub, unit in [
        ("fixture", "chiller_unit_50tr", "nos"),
        ("door", "automatic_revolving_door", "nos"),
        ("wall", "curtain_glass_wall", "m2"),
    ]:
        miss = find_best_rate(cat, sub, unit, rate_book_id="IN-BASE-2026")
        assert miss is None, f"Expected catalog miss for {cat}/{sub} ({unit}), got {miss}"
        hints = get_catalog_hints(cat, sub, unit, rate_book_id="IN-BASE-2026")
        assert isinstance(hints, list) and len(hints) >= 1


def test_connect_enforces_foreign_keys_and_closes() -> None:
    import sqlite3 as _sqlite3
    from rates_db import _connect

    init_rates_db()
    with _connect() as conn:
        fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert fk == 1
    # Connection must be closed after exiting context manager.
    try:
        conn.execute("SELECT 1")
        raise AssertionError("Expected ProgrammingError on closed SQLite connection")
    except _sqlite3.ProgrammingError:
        pass


def test_composite_assembly_lookup() -> None:
    init_rates_db()
    asm = get_assembly("ASM-WALL-BRK-115", rate_book_id="IN-BASE-2026")
    assert asm is not None
    child_codes = [m["child_rate_code"] for m in asm["members"]]
    assert child_codes == ["WALL-BRK-115", "PLS-INT-12MM", "PNT-INT-EMUL"]
    multipliers = {m["child_rate_code"]: m["qty_multiplier"] for m in asm["members"]}
    assert multipliers == {"WALL-BRK-115": 1.0, "PLS-INT-12MM": 2.0, "PNT-INT-EMUL": 2.0}


def test_prefetch_shortlist_and_batch_search_tool() -> None:
    init_rates_db()
    elements = [
        {"element_id": "W-001", "category": "wall", "subtype": "brick_wall_200mm", "unit": "m2"},
        {"element_id": "D-001", "category": "door", "subtype": "flush_door_900mm", "unit": "nos"},
        {"element_id": "CH-001", "category": "fixture", "subtype": "chiller_unit_50tr", "unit": "nos"},
    ]
    sl = prefetch_shortlist(elements, rate_book_id="IN-BASE-2026", limit=3)
    assert sl["W-001"][0]["rate_code"] == "WALL-BRK-200"
    assert len(sl["W-001"]) <= 3
    assert sl["D-001"][0]["rate_code"] == "DOOR-FLS-900"
    assert sl["CH-001"] == []  # Out-of-catalog specialty returns empty shortlist

    batch_out = batch_search_rate_catalog.invoke(
        {"queries": ["115mm brick partition", "acoustic grid ceiling"], "rate_book_id": "IN-BASE-2026"}
    )
    assert any(h["rate_code"] == "WALL-BRK-115" for h in batch_out["115mm brick partition"])
    assert any(h["rate_code"] == "CLG-GRID-600" for h in batch_out["acoustic grid ceiling"])


def test_server_rate_books_endpoint_and_unknown_rejection() -> None:
    init_rates_db()
    client = TestClient(app)
    r = client.get("/rate-books")
    assert r.status_code == 200
    body = r.json()
    assert body["default_rate_book_id"] == "IN-BASE-2026"
    assert len(body["rate_books"]) == 3

    bad = client.post(
        "/generate-boq",
        json={
            "file_path": "samples/case_01_studio.dxf",
            "rate_book_id": "IN-DOES-NOT-EXIST",
        },
    )
    assert bad.status_code == 400
    assert "Unknown rate_book_id" in bad.json()["detail"]
    assert get_rate_book("IN-DOES-NOT-EXIST") is None

"""Feature 006 tests: CPWD/SOR bulk CSV/JSON importer, rollback, isolation & 1,000-row FTS5 benchmark."""

from __future__ import annotations

import csv
import json
import sys
from pathlib import Path

import pytest

from evals import run_fts1000_benchmark
from rates_db import (
    _cli_main,
    get_all_rates,
    get_rate_by_code,
    import_rate_book,
    init_rates_db,
)


def _write_csv(path: Path, rows: list[dict], *, utf8_bom: bool = False) -> None:
    enc = "utf-8-sig" if utf8_bom else "utf-8"
    fieldnames = [
        "rate_code",
        "category",
        "subtype",
        "description",
        "keywords",
        "unit",
        "unit_rate",
        "wastage_pct",
        "gst_pct",
    ]
    with path.open("w", encoding=enc, newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=fieldnames)
        writer.writeheader()
        for r in rows:
            writer.writerow(r)


def test_bulk_import_csv_bom_upsert_dry_run_and_base_isolation(tmp_path: Path) -> None:
    db_file = tmp_path / "rates.db"
    init_rates_db(db_path=db_file, json_path=tmp_path / "rates_fallback.json")
    base_before = get_all_rates(db_file, rate_book_id="IN-BASE-2026")

    csv_path = tmp_path / "cpwd_sample.csv"
    rows = [
        {
            "rate_code": "CPWD-W-01",
            "category": "wall",
            "subtype": "flyash_brick_200mm",
            "description": "200mm flyash brick masonry wall CM 1:6",
            "keywords": "flyash brick masonry 200mm",
            "unit": "m2",
            "unit_rate": 1325.50,
            "wastage_pct": 4.0,
            "gst_pct": 18.0,
        },
        {
            "rate_code": "CPWD-F-01",
            "category": "flooring",
            "subtype": "kota_stone_flooring",
            "description": "25mm Kota stone polished flooring",
            "keywords": "kota stone natural floor",
            "unit": "m2",
            "unit_rate": 980.0,
            "wastage_pct": 5.0,
            "gst_pct": 12.0,
        },
    ]
    _write_csv(csv_path, rows, utf8_bom=True)

    # 1. --dry-run validates without mutating rates.db
    dry = import_rate_book(
        csv_path,
        rate_book_id="IN-CPWD-TEST",
        region="Delhi-CPWD",
        tier="standard",
        gst_mode="category_slab",
        dry_run=True,
        db_path=db_file,
    )
    assert dry.dry_run is True
    assert dry.inserted == 2
    assert get_rate_by_code("CPWD-W-01", db_path=db_file, rate_book_id="IN-CPWD-TEST") is None

    # 2. Real import commits cleanly and updates on re-run upsert
    rep1 = import_rate_book(
        csv_path,
        rate_book_id="IN-CPWD-TEST",
        region="Delhi-CPWD",
        tier="standard",
        gst_mode="category_slab",
        db_path=db_file,
    )
    assert rep1.inserted == 2
    assert rep1.updated == 0
    assert rep1.fts_rows_indexed == 2
    assert get_rate_by_code("CPWD-W-01", db_path=db_file, rate_book_id="IN-CPWD-TEST")["unit_rate"] == 1325.50

    rows[0]["unit_rate"] = 1400.0
    _write_csv(csv_path, rows, utf8_bom=False)
    rep2 = import_rate_book(csv_path, rate_book_id="IN-CPWD-TEST", db_path=db_file)
    assert rep2.inserted == 0
    assert rep2.updated == 2
    assert get_rate_by_code("CPWD-W-01", db_path=db_file, rate_book_id="IN-CPWD-TEST")["unit_rate"] == 1400.0

    # 3. IN-BASE-2026 remains 100% untouched
    base_after = get_all_rates(db_file, rate_book_id="IN-BASE-2026")
    assert base_after == base_before


def test_bulk_import_atomic_rollback_and_cli_exit_codes(tmp_path: Path) -> None:
    db_file = tmp_path / "rates.db"
    init_rates_db(db_path=db_file, json_path=tmp_path / "rates_fallback.json")

    good_json = tmp_path / "good.json"
    good_json.write_text(
        json.dumps(
            [
                {
                    "rate_code": "SOR-001",
                    "category": "wall",
                    "subtype": "stone_masonry_300mm",
                    "description": "300mm random rubble stone masonry",
                    "unit": "m3",
                    "unit_rate": 4200.0,
                }
            ]
        ),
        encoding="utf-8",
    )
    assert (
        _cli_main(
            [
                "import-rates",
                "--file",
                str(good_json),
                "--rate-book-id",
                "IN-SOR-2026",
                "--db-path",
                str(db_file),
            ]
        )
        == 0
    )

    # Malformed file (row 2 has negative unit_rate + invalid unit) must reject atomically.
    bad_json = tmp_path / "bad.json"
    bad_json.write_text(
        json.dumps(
            [
                {
                    "rate_code": "SOR-002",
                    "category": "wall",
                    "subtype": "valid_wall",
                    "description": "Valid row that must NOT commit",
                    "unit": "m2",
                    "unit_rate": 1000.0,
                },
                {
                    "rate_code": "SOR-BAD",
                    "category": "wall",
                    "subtype": "bad_wall",
                    "description": "Invalid negative rate and unit",
                    "unit": "tonnes",
                    "unit_rate": -50.0,
                },
            ]
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="Row 2"):
        import_rate_book(bad_json, rate_book_id="IN-SOR-2026", db_path=db_file)
    assert get_rate_by_code("SOR-002", db_path=db_file, rate_book_id="IN-SOR-2026") is None
    assert get_rate_by_code("SOR-001", db_path=db_file, rate_book_id="IN-SOR-2026") is not None

    assert (
        _cli_main(
            [
                "import-rates",
                "--file",
                str(bad_json),
                "--rate-book-id",
                "IN-SOR-2026",
                "--db-path",
                str(db_file),
            ]
        )
        == 2
    )


def test_fts5_1000_item_cpwd_benchmark_in_tmp_path(tmp_path: Path) -> None:
    res = run_fts1000_benchmark(work_dir=tmp_path, count=1000)
    assert res["catalog_size"] == 1000
    assert res["latency_p95_ms"] < 50.0, f"p95 too slow: {res}"
    assert res["top3_recall"] >= 0.95, f"top3_recall too low: {res}"
    assert res["catalog_miss_fp_rate"] == 0.0, f"False positives detected: {res}"
    assert res["passed"] is True
    assert "torch" not in sys.modules

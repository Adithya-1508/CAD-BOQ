"""Local SQLite material rate catalog (INR / metric units) and LangChain @tool definitions."""

from __future__ import annotations

import json
import os
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langchain_core.tools import tool

load_dotenv()

DEFAULT_DB_PATH = Path(os.getenv("RATES_DB_PATH", "rates.db"))
DEFAULT_JSON_PATH = Path(os.getenv("RATES_JSON_PATH", "rates_fallback.json"))
DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "INR")

# Realistic Indian civil/interior benchmark unit rates in INR (metric units).
SEED_RATES: list[dict[str, Any]] = [
    # --- Walls (m2) ---
    {
        "rate_code": "WALL-BRK-200",
        "category": "wall",
        "subtype": "brick_wall_200mm",
        "description": "200mm burnt clay brick masonry wall with CM 1:6 mortar",
        "unit": "m2",
        "unit_rate": 1450.00,
    },
    {
        "rate_code": "WALL-EXT-230",
        "category": "wall",
        "subtype": "external_brick_wall_230mm",
        "description": "230mm external brick masonry wall incl. plaster prep",
        "unit": "m2",
        "unit_rate": 1650.00,
    },
    {
        "rate_code": "WALL-BLK-150",
        "category": "wall",
        "subtype": "aac_block_150mm",
        "description": "150mm AAC block internal partition wall with adhesive mortar",
        "unit": "m2",
        "unit_rate": 1150.00,
    },
    {
        "rate_code": "WALL-DRY-100",
        "category": "wall",
        "subtype": "drywall_partition_100mm",
        "description": "100mm GI-stud double-skinned gypsum drywall partition",
        "unit": "m2",
        "unit_rate": 980.00,
    },
    # --- Doors (nos) ---
    {
        "rate_code": "DOOR-FLS-900",
        "category": "door",
        "subtype": "flush_door_900mm",
        "description": "900x2100mm solid-core flush door with frame and SS hardware",
        "unit": "nos",
        "unit_rate": 9500.00,
    },
    {
        "rate_code": "DOOR-PNL-1000",
        "category": "door",
        "subtype": "teak_panel_door_1000mm",
        "description": "1000x2100mm teak-paneled main entrance door with brass lockset",
        "unit": "nos",
        "unit_rate": 18500.00,
    },
    {
        "rate_code": "DOOR-GLS-1200",
        "category": "door",
        "subtype": "glass_door_1200mm",
        "description": "1200x2100mm 12mm toughened frameless glass office door",
        "unit": "nos",
        "unit_rate": 22000.00,
    },
    {
        "rate_code": "DOOR-FIRE-900",
        "category": "door",
        "subtype": "fire_door_900mm",
        "description": "900x2100mm 2-hour fire-rated hollow metal door",
        "unit": "nos",
        "unit_rate": 16500.00,
    },
    # --- Windows (nos) ---
    {
        "rate_code": "WIN-ALU-1200",
        "category": "window",
        "subtype": "aluminum_sliding_1200mm",
        "description": "1200x1200mm powder-coated aluminum 2-track sliding window",
        "unit": "nos",
        "unit_rate": 7200.00,
    },
    {
        "rate_code": "WIN-UPVC-1500",
        "category": "window",
        "subtype": "upvc_dgu_1500mm",
        "description": "1500x1200mm uPVC double-glazed casement window",
        "unit": "nos",
        "unit_rate": 11800.00,
    },
    {
        "rate_code": "WIN-FIX-900",
        "category": "window",
        "subtype": "fixed_ventilator_900mm",
        "description": "900x1200mm aluminum fixed glass ventilator window",
        "unit": "nos",
        "unit_rate": 4800.00,
    },
    # --- Rooms / Flooring / Slabs / Ceiling / Finishes ---
    {
        "rate_code": "FLR-TILE-600",
        "category": "room",
        "subtype": "vitrified_tile_flooring",
        "description": "600x600mm vitrified tile flooring with adhesive bedding",
        "unit": "m2",
        "unit_rate": 1120.00,
    },
    {
        "rate_code": "FLR-TILE-AREA",
        "category": "flooring",
        "subtype": "vitrified_tile_600mm",
        "description": "600x600mm double-charged vitrified tile flooring",
        "unit": "m2",
        "unit_rate": 1180.00,
    },
    {
        "rate_code": "FLR-WOOD-LAM",
        "category": "flooring",
        "subtype": "laminate_wood_flooring",
        "description": "AC4 laminated wooden plank flooring with foam underlay",
        "unit": "m2",
        "unit_rate": 1650.00,
    },
    {
        "rate_code": "SLB-RCC-150",
        "category": "slab",
        "subtype": "rcc_slab_150mm",
        "description": "150mm thick M25 RCC slab incl. shuttering and Fe500D steel",
        "unit": "m2",
        "unit_rate": 2850.00,
    },
    {
        "rate_code": "SLB-CONC-M25",
        "category": "slab",
        "subtype": "concrete_m25_volume",
        "description": "M25 grade ready-mix concrete supply, pour, and vibration",
        "unit": "m3",
        "unit_rate": 8900.00,
    },
    {
        "rate_code": "CLG-GYP-12",
        "category": "ceiling",
        "subtype": "gypsum_false_ceiling",
        "description": "12.5mm gypsum board false ceiling on GI channel grid",
        "unit": "m2",
        "unit_rate": 850.00,
    },
    {
        "rate_code": "CLG-GRID-600",
        "category": "ceiling",
        "subtype": "acoustic_grid_ceiling",
        "description": "600x600mm mineral fiber acoustic modular grid ceiling",
        "unit": "m2",
        "unit_rate": 720.00,
    },
    {
        "rate_code": "PNT-INT-EMUL",
        "category": "other",
        "subtype": "interior_emulsion_paint",
        "description": "Interior acrylic emulsion paint (2 coats + wall putty + primer)",
        "unit": "m2",
        "unit_rate": 260.00,
    },
    {
        "rate_code": "SKR-TILE-100",
        "category": "other",
        "subtype": "tile_skirting_100mm",
        "description": "100mm high vitrified tile skirting flush with plaster",
        "unit": "m",
        "unit_rate": 220.00,
    },
    # --- Fixtures (nos) & Lump Sum ---
    {
        "rate_code": "FIX-WC-STD",
        "category": "fixture",
        "subtype": "wc_wall_hung",
        "description": "Wall-hung ceramic WC with concealed flushing cistern",
        "unit": "nos",
        "unit_rate": 14500.00,
    },
    {
        "rate_code": "FIX-BASIN",
        "category": "fixture",
        "subtype": "wash_basin",
        "description": "Countertop ceramic wash basin with CP single-lever mixer",
        "unit": "nos",
        "unit_rate": 6800.00,
    },
    {
        "rate_code": "FIX-SINK-SS",
        "category": "fixture",
        "subtype": "kitchen_sink_ss",
        "description": "SS 304 single-bowl kitchen sink with drainboard",
        "unit": "nos",
        "unit_rate": 5400.00,
    },
    {
        "rate_code": "FIX-LED-PNL",
        "category": "fixture",
        "subtype": "led_panel_18w",
        "description": "18W recessed LED ceiling light panel",
        "unit": "nos",
        "unit_rate": 850.00,
    },
    {
        "rate_code": "OTHER-MISC",
        "category": "other",
        "subtype": "misc_civil_allowance",
        "description": "Miscellaneous civil/edge-case allowance",
        "unit": "ls",
        "unit_rate": 5000.00,
    },
]


def init_rates_db(
    db_path: Path | str | None = None,
    json_path: Path | str | None = None,
    currency: str | None = None,
) -> Path:
    """Create and idempotently seed rates.db plus its JSON mirror."""
    db_file = Path(db_path or os.getenv("RATES_DB_PATH", str(DEFAULT_DB_PATH)))
    json_file = Path(json_path or os.getenv("RATES_JSON_PATH", str(DEFAULT_JSON_PATH)))
    curr = currency or os.getenv("DEFAULT_CURRENCY", DEFAULT_CURRENCY)
    now_iso = datetime.now(timezone.utc).isoformat()

    db_file.parent.mkdir(parents=True, exist_ok=True)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS material_rates (
                rate_code   TEXT PRIMARY KEY,
                category    TEXT NOT NULL,
                subtype     TEXT NOT NULL,
                description TEXT NOT NULL,
                unit        TEXT NOT NULL,
                unit_rate   REAL NOT NULL,
                currency    TEXT NOT NULL,
                updated_at  TEXT NOT NULL
            )
            """
        )
        for row in SEED_RATES:
            conn.execute(
                """
                INSERT INTO material_rates
                    (rate_code, category, subtype, description, unit, unit_rate, currency, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rate_code) DO UPDATE SET
                    category=excluded.category,
                    subtype=excluded.subtype,
                    description=excluded.description,
                    unit=excluded.unit,
                    unit_rate=excluded.unit_rate,
                    currency=excluded.currency,
                    updated_at=excluded.updated_at
                """,
                (
                    row["rate_code"],
                    row["category"],
                    row["subtype"],
                    row["description"],
                    row["unit"],
                    float(row["unit_rate"]),
                    curr,
                    now_iso,
                ),
            )
        conn.commit()

    mirror = get_all_rates(db_file)
    json_file.write_text(json.dumps(mirror, indent=2), encoding="utf-8")
    return db_file


def _connect(db_path: Path | str | None = None) -> sqlite3.Connection:
    target = Path(db_path or os.getenv("RATES_DB_PATH", str(DEFAULT_DB_PATH)))
    if not target.exists():
        init_rates_db(target)
    conn = sqlite3.connect(target)
    conn.row_factory = sqlite3.Row
    return conn


def get_all_rates(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT rate_code, category, subtype, description, unit, unit_rate, currency "
            "FROM material_rates ORDER BY category, rate_code"
        ).fetchall()
    return [dict(r) for r in rows]


def get_rate_by_code(rate_code: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT rate_code, category, subtype, description, unit, unit_rate, currency "
            "FROM material_rates WHERE UPPER(rate_code) = UPPER(?)",
            (rate_code.strip(),),
        ).fetchone()
    return dict(row) if row else None


def find_best_rate(
    category: str,
    subtype: str = "",
    unit: str | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Deterministic helper matching category/subtype/unit to the closest rate row."""
    with _connect(db_path) as conn:
        rows = [
            dict(r)
            for r in conn.execute(
                "SELECT rate_code, category, subtype, description, unit, unit_rate, currency "
                "FROM material_rates WHERE LOWER(category) = LOWER(?)",
                (category.strip(),),
            ).fetchall()
        ]
        if not rows:
            rows = [
                dict(r)
                for r in conn.execute(
                    "SELECT rate_code, category, subtype, description, unit, unit_rate, currency "
                    "FROM material_rates"
                ).fetchall()
            ]

    sub_l = (subtype or "").lower().replace("-", "_")
    scored: list[tuple[int, dict[str, Any]]] = []
    for row in rows:
        score = 0
        if row["category"].lower() == category.lower():
            score += 4
        if unit and row["unit"].lower() == unit.lower():
            score += 5
        r_sub = row["subtype"].lower()
        r_desc = row["description"].lower()
        if sub_l and (sub_l in r_sub or r_sub in sub_l):
            score += 6
        else:
            tokens = [tok for tok in sub_l.split("_") if len(tok) >= 3]
            score += sum(2 for tok in tokens if tok in r_sub or tok in r_desc)
        scored.append((score, row))

    scored.sort(key=lambda item: (-item[0], item[1]["rate_code"]))
    return scored[0][1] if scored else None


# --- LangChain @tool definitions (compact schemas tuned for qwen2.5:3b) ---


@tool
def lookup_material_rate(rate_code: str) -> dict[str, Any]:
    """Look up an exact material unit rate from local rates.db by rate_code (e.g., WALL-BRK-200)."""
    row = get_rate_by_code(rate_code)
    if row is None:
        return {"found": False, "rate_code": rate_code, "error": "Rate code not found in rates.db"}
    return {"found": True, **row}


@tool
def search_rate_catalog(category: str, keyword: str = "") -> list[dict[str, Any]]:
    """Search rates.db by category (wall, door, window, room, slab, ceiling, flooring, fixture, other). Returns top 5 matches."""
    cat = category.strip().lower()
    kw = keyword.strip().lower()
    with _connect() as conn:
        if kw:
            like = f"%{kw}%"
            rows = conn.execute(
                """
                SELECT rate_code, category, subtype, description, unit, unit_rate, currency
                FROM material_rates
                WHERE LOWER(category) = ?
                  AND (LOWER(subtype) LIKE ? OR LOWER(description) LIKE ? OR LOWER(rate_code) LIKE ?)
                ORDER BY rate_code LIMIT 5
                """,
                (cat, like, like, like),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT rate_code, category, subtype, description, unit, unit_rate, currency
                FROM material_rates
                WHERE LOWER(category) = ?
                ORDER BY rate_code LIMIT 5
                """,
                (cat,),
            ).fetchall()
    return [dict(r) for r in rows]


@tool
def list_rate_categories() -> list[str]:
    """List all distinct architectural rate categories available in rates.db."""
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT category FROM material_rates ORDER BY category"
        ).fetchall()
    return [r["category"] for r in rows]


RATE_TOOLS = [lookup_material_rate, search_rate_catalog, list_rate_categories]


if __name__ == "__main__":
    out_db = init_rates_db()
    all_rows = get_all_rates(out_db)
    print(f"Initialized {out_db} with {len(all_rows)} rates (currency={os.getenv('DEFAULT_CURRENCY', DEFAULT_CURRENCY)}).")

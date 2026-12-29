"""Local SQLite material rate catalog (INR / metric) with FTS5 BM25 search, composite assemblies,
versioned regional/tiered rate books, and compact LangChain @tool definitions.
"""

from __future__ import annotations

import argparse
import csv
import json
import logging
import os
import re
import sqlite3
import sys
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from dotenv import load_dotenv
from langchain_core.tools import tool
from pydantic import ValidationError

from schemas import RateImportReport, RateImportRow

load_dotenv()
logger = logging.getLogger(__name__)

DEFAULT_DB_PATH = Path(os.getenv("RATES_DB_PATH", "rates.db"))
DEFAULT_JSON_PATH = Path(os.getenv("RATES_JSON_PATH", "rates_fallback.json"))
DEFAULT_CURRENCY = os.getenv("DEFAULT_CURRENCY", "INR")
DEFAULT_RATE_BOOK_ID = "IN-BASE-2026"
MIN_FTS_RELEVANCE = 0.05
MIGRATION_VERSION = "001_fts5_assemblies_ratebooks"


def _normalize_rate_book_id(rate_book_id: str | None) -> str:
    val = (rate_book_id or DEFAULT_RATE_BOOK_ID).strip().upper()
    return val or DEFAULT_RATE_BOOK_ID


def _annotate_ambiguous(
    winner: dict[str, Any],
    candidates: list[dict[str, Any]],
    context: str,
) -> dict[str, Any]:
    """Attach explicit ambiguity metadata + warning when multiple candidates tie or match."""
    if len(candidates) <= 1:
        return winner
    codes = [str(c["rate_code"]) for c in candidates]
    warn_msg = (
        f"AMBIGUOUS_RATE_MATCH: {context} matched {len(codes)} candidates {codes}; "
        f"deterministically selected '{codes[0]}'."
    )
    logger.warning(warn_msg)
    return {
        **winner,
        "ambiguous": True,
        "ambiguity_warning": warn_msg,
        "candidate_rate_codes": codes,
    }

_FTS_STOP_WORDS = {
    "with", "and", "the", "for", "incl", "from", "into", "over", "each", "per",
    "of", "in", "to", "on", "by", "at", "or", "as", "an",
}

_GENERIC_CATEGORY_TOKENS = {
    "wall", "walls", "door", "doors", "window", "windows", "room", "rooms",
    "floor", "flooring", "ceiling", "slab", "slabs", "fixture", "fixtures",
    "other", "misc", "unit", "units", "area", "nos",
}

# Versioned Indian regional/tiered rate books.
SEED_RATE_BOOKS: list[dict[str, Any]] = [
    {
        "rate_book_id": "IN-BASE-2026",
        "region": "India-Baseline",
        "tier": "standard",
        "version": "1.0.0",
        "currency": "INR",
        "gst_mode": "flat",
        "default_gst_pct": 18.0,
        "wastage_enabled": 0,
        "effective_date": "2026-01-01",
        "is_default": 1,
    },
    {
        "rate_book_id": "IN-BLR-STD-2026",
        "region": "Bengaluru",
        "tier": "standard",
        "version": "1.0.0",
        "currency": "INR",
        "gst_mode": "flat",
        "default_gst_pct": 18.0,
        "wastage_enabled": 0,
        "effective_date": "2026-01-01",
        "is_default": 0,
    },
    {
        "rate_book_id": "IN-MUM-PREM-2026",
        "region": "Mumbai",
        "tier": "premium",
        "version": "1.0.0",
        "currency": "INR",
        "gst_mode": "category_slab",
        "default_gst_pct": 18.0,
        "wastage_enabled": 1,
        "effective_date": "2026-01-01",
        "is_default": 0,
    },
]

# Locked C3 (Option A2): Isolated provisional allowance rates for HITL overrides only.
# Never inserted into material_rates_v2 / material_rates_fts, keeping IN-BASE-2026 at 27 baseline rows.
SEED_PROVISIONAL_RATES: list[dict[str, Any]] = [
    {
        "rate_code": "PROV-MISC-NOS",
        "category": "other",
        "subtype": "provisional_allowance_nos",
        "description": "Provisional allowance per item (operator-verified count)",
        "keywords": "provisional allowance misc item count nos",
        "unit": "nos",
        "unit_rate": 1500.00,
        "wastage_pct": 0.0,
        "gst_pct": 18.0,
        "currency": "INR",
    },
    {
        "rate_code": "PROV-MISC-M",
        "category": "other",
        "subtype": "provisional_allowance_m",
        "description": "Provisional allowance per running metre",
        "keywords": "provisional allowance misc linear meter m",
        "unit": "m",
        "unit_rate": 450.00,
        "wastage_pct": 0.0,
        "gst_pct": 18.0,
        "currency": "INR",
    },
    {
        "rate_code": "PROV-MISC-M2",
        "category": "other",
        "subtype": "provisional_allowance_m2",
        "description": "Provisional allowance per square metre",
        "keywords": "provisional allowance misc area m2 sqm",
        "unit": "m2",
        "unit_rate": 650.00,
        "wastage_pct": 0.0,
        "gst_pct": 18.0,
        "currency": "INR",
    },
    {
        "rate_code": "PROV-MISC-M3",
        "category": "other",
        "subtype": "provisional_allowance_m3",
        "description": "Provisional allowance per cubic metre",
        "keywords": "provisional allowance misc volume m3 cum",
        "unit": "m3",
        "unit_rate": 4500.00,
        "wastage_pct": 0.0,
        "gst_pct": 18.0,
        "currency": "INR",
    },
]

# Original 25 baseline INR rates preserved EXACTLY for 0.00% regression on case_01/case_02,
# plus 2 assembly component rates (WALL-BRK-115, PLS-INT-12MM) for ASM-WALL-BRK-115.
SEED_RATES: list[dict[str, Any]] = [
    # --- Walls (m2) ---
    {
        "rate_code": "WALL-BRK-200",
        "category": "wall",
        "subtype": "brick_wall_200mm",
        "description": "200mm burnt clay brick masonry wall with CM 1:6 mortar",
        "keywords": "brick masonry wall 200mm full brick clay wall external internal",
        "unit": "m2",
        "unit_rate": 1450.00,
        "wastage_pct": 5.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WALL-EXT-230",
        "category": "wall",
        "subtype": "external_brick_wall_230mm",
        "description": "230mm external brick masonry wall incl. plaster prep",
        "keywords": "external exterior brick wall 230mm 9 inch masonry perimeter",
        "unit": "m2",
        "unit_rate": 1650.00,
        "wastage_pct": 5.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WALL-BRK-115",
        "category": "wall",
        "subtype": "115mm_brick_wall",
        "description": "115mm half-brick burnt clay masonry partition wall with CM 1:4 mortar",
        "keywords": "half brick wall 115mm 4.5 inch partition masonry clay brick",
        "unit": "m2",
        "unit_rate": 1050.00,
        "wastage_pct": 5.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WALL-BLK-150",
        "category": "wall",
        "subtype": "aac_block_150mm",
        "description": "150mm AAC block internal partition wall with adhesive mortar",
        "keywords": "aac autoclaved aerated concrete block wall 150mm partition lightweight",
        "unit": "m2",
        "unit_rate": 1150.00,
        "wastage_pct": 4.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WALL-DRY-100",
        "category": "wall",
        "subtype": "drywall_partition_100mm",
        "description": "100mm GI-stud double-skinned gypsum drywall partition",
        "keywords": "drywall gypsum partition 100mm office stud board",
        "unit": "m2",
        "unit_rate": 980.00,
        "wastage_pct": 3.0,
        "slab_gst_pct": 18.0,
    },
    # --- Doors (nos) ---
    {
        "rate_code": "DOOR-FLS-900",
        "category": "door",
        "subtype": "flush_door_900mm",
        "description": "900x2100mm solid-core flush door with frame and SS hardware",
        "keywords": "flush door 900mm timber wooden internal bedroom bathroom",
        "unit": "nos",
        "unit_rate": 9500.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "DOOR-PNL-1000",
        "category": "door",
        "subtype": "teak_panel_door_1000mm",
        "description": "1000x2100mm teak-paneled main entrance door with brass lockset",
        "keywords": "teak panel main entrance door 1000mm wooden solid",
        "unit": "nos",
        "unit_rate": 18500.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "DOOR-GLS-1200",
        "category": "door",
        "subtype": "glass_door_1200mm",
        "description": "1200x2100mm 12mm toughened frameless glass office door",
        "keywords": "toughened frameless glass door 1200mm office meeting cabin",
        "unit": "nos",
        "unit_rate": 22000.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "DOOR-FIRE-900",
        "category": "door",
        "subtype": "fire_door_900mm",
        "description": "900x2100mm 2-hour fire-rated hollow metal door",
        "keywords": "fire rated steel metal door 900mm emergency exit",
        "unit": "nos",
        "unit_rate": 16500.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    # --- Windows (nos) ---
    {
        "rate_code": "WIN-ALU-1200",
        "category": "window",
        "subtype": "aluminum_sliding_1200mm",
        "description": "1200x1200mm powder-coated aluminum 2-track sliding window",
        "keywords": "aluminum aluminium sliding window 1200mm 2 track glass",
        "unit": "nos",
        "unit_rate": 7200.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WIN-UPVC-1500",
        "category": "window",
        "subtype": "upvc_dgu_1500mm",
        "description": "1500x1200mm uPVC double-glazed casement window",
        "keywords": "upvc double glazed dgu casement window 1500mm acoustic",
        "unit": "nos",
        "unit_rate": 11800.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "WIN-FIX-900",
        "category": "window",
        "subtype": "fixed_ventilator_900mm",
        "description": "900x1200mm aluminum fixed glass ventilator window",
        "keywords": "fixed glass ventilator bathroom louver window 900mm",
        "unit": "nos",
        "unit_rate": 4800.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    # --- Rooms / Flooring / Slabs / Ceiling / Finishes ---
    {
        "rate_code": "FLR-TILE-600",
        "category": "room",
        "subtype": "vitrified_tile_flooring",
        "description": "600x600mm vitrified tile flooring with adhesive bedding",
        "keywords": "vitrified tile flooring room floor 600x600 ceramic",
        "unit": "m2",
        "unit_rate": 1120.00,
        "wastage_pct": 7.0,
        "slab_gst_pct": 28.0,
    },
    {
        "rate_code": "FLR-TILE-AREA",
        "category": "flooring",
        "subtype": "vitrified_tile_600mm",
        "description": "600x600mm double-charged vitrified tile flooring",
        "keywords": "double charged vitrified tile flooring 600mm finish",
        "unit": "m2",
        "unit_rate": 1180.00,
        "wastage_pct": 7.0,
        "slab_gst_pct": 28.0,
    },
    {
        "rate_code": "FLR-WOOD-LAM",
        "category": "flooring",
        "subtype": "laminate_wood_flooring",
        "description": "AC4 laminated wooden plank flooring with foam underlay",
        "keywords": "laminate laminated wooden timber plank flooring ac4 bedroom",
        "unit": "m2",
        "unit_rate": 1650.00,
        "wastage_pct": 7.0,
        "slab_gst_pct": 28.0,
    },
    {
        "rate_code": "SLB-RCC-150",
        "category": "slab",
        "subtype": "rcc_slab_150mm",
        "description": "150mm thick M25 RCC slab incl. shuttering and Fe500D steel",
        "keywords": "rcc slab 150mm m25 reinforced concrete shuttering steel",
        "unit": "m2",
        "unit_rate": 2850.00,
        "wastage_pct": 2.0,
        "slab_gst_pct": 12.0,
    },
    {
        "rate_code": "SLB-CONC-M25",
        "category": "slab",
        "subtype": "concrete_m25_volume",
        "description": "M25 grade ready-mix concrete supply, pour, and vibration",
        "keywords": "ready mix concrete rmc m25 volume cubic meter structural",
        "unit": "m3",
        "unit_rate": 8900.00,
        "wastage_pct": 2.0,
        "slab_gst_pct": 12.0,
    },
    {
        "rate_code": "CLG-GYP-12",
        "category": "ceiling",
        "subtype": "gypsum_false_ceiling",
        "description": "12.5mm gypsum board false ceiling on GI channel grid",
        "keywords": "gypsum false ceiling board 12.5mm channel residential",
        "unit": "m2",
        "unit_rate": 850.00,
        "wastage_pct": 3.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "CLG-GRID-600",
        "category": "ceiling",
        "subtype": "acoustic_grid_ceiling",
        "description": "600x600mm mineral fiber acoustic modular grid ceiling",
        "keywords": "acoustic modular grid ceiling mineral fiber office 600x600",
        "unit": "m2",
        "unit_rate": 720.00,
        "wastage_pct": 3.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "PLS-INT-12MM",
        "category": "other",
        "subtype": "cement_plaster_12mm",
        "description": "12mm internal/external cement plaster CM 1:4 smooth finish",
        "keywords": "cement plaster plastering 12mm smooth mortar finish wall",
        "unit": "m2",
        "unit_rate": 320.00,
        "wastage_pct": 3.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "PNT-INT-EMUL",
        "category": "other",
        "subtype": "interior_emulsion_paint",
        "description": "Interior acrylic emulsion paint (2 coats + wall putty + primer)",
        "keywords": "paint painting emulsion acrylic primer putty interior wall finish",
        "unit": "m2",
        "unit_rate": 260.00,
        "wastage_pct": 3.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "SKR-TILE-100",
        "category": "other",
        "subtype": "tile_skirting_100mm",
        "description": "100mm high vitrified tile skirting flush with plaster",
        "keywords": "skirting tile 100mm linear running meter border",
        "unit": "m",
        "unit_rate": 220.00,
        "wastage_pct": 5.0,
        "slab_gst_pct": 18.0,
    },
    # --- Fixtures (nos) & Lump Sum ---
    {
        "rate_code": "FIX-WC-STD",
        "category": "fixture",
        "subtype": "wc_wall_hung",
        "description": "Wall-hung ceramic WC with concealed flushing cistern",
        "keywords": "wc toilet commode wall hung ceramic cistern sanitary bathroom",
        "unit": "nos",
        "unit_rate": 14500.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 28.0,
    },
    {
        "rate_code": "FIX-BASIN",
        "category": "fixture",
        "subtype": "wash_basin",
        "description": "Countertop ceramic wash basin with CP single-lever mixer",
        "keywords": "wash basin sink countertop ceramic vanity mixer sanitary",
        "unit": "nos",
        "unit_rate": 6800.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 28.0,
    },
    {
        "rate_code": "FIX-SINK-SS",
        "category": "fixture",
        "subtype": "kitchen_sink_ss",
        "description": "SS 304 single-bowl kitchen sink with drainboard",
        "keywords": "kitchen sink stainless steel ss304 drainboard bowl",
        "unit": "nos",
        "unit_rate": 5400.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "FIX-LED-PNL",
        "category": "fixture",
        "subtype": "led_panel_18w",
        "description": "18W recessed LED ceiling light panel",
        "keywords": "led light recessed ceiling panel 18w electrical fixture",
        "unit": "nos",
        "unit_rate": 850.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 18.0,
    },
    {
        "rate_code": "OTHER-MISC",
        "category": "other",
        "subtype": "misc_civil_allowance",
        "description": "Miscellaneous civil/edge-case allowance",
        "keywords": "miscellaneous civil lump sum provisional allowance",
        "unit": "ls",
        "unit_rate": 5000.00,
        "wastage_pct": 0.0,
        "slab_gst_pct": 12.0,
    },
]

# Composite construction assembly recipes (seeded per rate book).
SEED_ASSEMBLIES: list[dict[str, Any]] = [
    {
        "assembly_code": "ASM-WALL-BRK-115",
        "category": "wall",
        "subtype": "115mm_brick_wall",
        "description": "115mm half-brick partition complete with both-side plaster, putty, primer & emulsion paint",
        "base_unit": "m2",
        "members": [
            {"child_rate_code": "WALL-BRK-115", "qty_multiplier": 1.0, "notes": "115mm brick masonry core"},
            {"child_rate_code": "PLS-INT-12MM", "qty_multiplier": 2.0, "notes": "12mm plaster (both faces)"},
            {"child_rate_code": "PNT-INT-EMUL", "qty_multiplier": 2.0, "notes": "Putty + primer + 2 coats emulsion (both faces)"},
        ],
    },
    {
        "assembly_code": "ASM-WALL-BRK-200",
        "category": "wall",
        "subtype": "brick_wall_200mm",
        "description": "200mm brick wall complete with both-side plaster and interior emulsion paint",
        "base_unit": "m2",
        "members": [
            {"child_rate_code": "WALL-BRK-200", "qty_multiplier": 1.0, "notes": "200mm brick masonry core"},
            {"child_rate_code": "PLS-INT-12MM", "qty_multiplier": 2.0, "notes": "12mm plaster (both faces)"},
            {"child_rate_code": "PNT-INT-EMUL", "qty_multiplier": 2.0, "notes": "Putty + primer + 2 coats emulsion (both faces)"},
        ],
    },
]

# Regional multiplier & pricing-policy map per rate book.
_BOOK_MULTIPLIERS: dict[str, float] = {
    "IN-BASE-2026": 1.00,
    "IN-BLR-STD-2026": 1.08,
    "IN-MUM-PREM-2026": 1.22,
}


def _round_to_10(value: float) -> float:
    return float(round(value / 10.0) * 10)


def _book_rate_value(base_rate: float, rate_book_id: str) -> float:
    if rate_book_id == "IN-BASE-2026":
        return float(base_rate)
    return _round_to_10(base_rate * _BOOK_MULTIPLIERS.get(rate_book_id, 1.0))


def _sanitize_fts_query(text: str) -> tuple[str, set[str]]:
    """Convert raw user/LLM text into a safe FTS5 OR-prefix query and meaningful token set."""
    raw_tokens = re.findall(r"[a-zA-Z0-9]+", (text or "").lower())
    tokens: list[str] = []
    seen: set[str] = set()
    for tok in raw_tokens:
        if len(tok) < 2 or tok in _FTS_STOP_WORDS or tok in seen:
            continue
        seen.add(tok)
        tokens.append(tok)
    if not tokens:
        return "", set()
    # Quote each token safely and append prefix wildcard for stem coverage (e.g. "plaster"*).
    query = " OR ".join(f'"{t}"*' for t in tokens[:12])
    return query, seen


def _count_token_overlap(query_tokens: set[str], row: dict[str, Any]) -> int:
    if not query_tokens:
        return 0
    haystack = " ".join(
        [
            str(row.get("rate_code", "")),
            str(row.get("category", "")),
            str(row.get("subtype", "")),
            str(row.get("description", "")),
            str(row.get("keywords", "")),
        ]
    ).lower()
    hay_tokens = set(re.findall(r"[a-zA-Z0-9]+", haystack))
    overlap = 0
    for qt in query_tokens:
        if qt in hay_tokens or any(
            ht.startswith(qt) or (len(qt) >= 4 and qt.startswith(ht) and len(ht) >= 4)
            for ht in hay_tokens
        ):
            overlap += 1
    return overlap


def _count_non_category_overlap(query_tokens: set[str], row: dict[str, Any]) -> tuple[int, int]:
    """Return (non_category_query_token_count, matched_non_category_tokens).

    Excludes the `category` column and generic trade nouns (e.g., wall, door, window)
    so out-of-catalog specialty items like 'automatic_revolving_door' or 'curtain_glass_wall'
    cannot falsely match generic category entries.
    """
    non_cat_tokens = {t for t in query_tokens if t not in _GENERIC_CATEGORY_TOKENS}
    if not non_cat_tokens:
        return 0, 0
    haystack = " ".join(
        [
            str(row.get("rate_code", "")),
            str(row.get("subtype", "")),
            str(row.get("description", "")),
            str(row.get("keywords", "")),
        ]
    ).lower()
    hay_tokens = set(re.findall(r"[a-zA-Z0-9]+", haystack)) - _GENERIC_CATEGORY_TOKENS
    matched = 0
    for qt in non_cat_tokens:
        if qt in hay_tokens or any(
            ht.startswith(qt) or (len(qt) >= 4 and qt.startswith(ht) and len(ht) >= 4)
            for ht in hay_tokens
        ):
            matched += 1
    return len(non_cat_tokens), matched


def _ensure_schema_and_migrate(conn: sqlite3.Connection) -> None:
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS schema_migrations (
            version    TEXT PRIMARY KEY,
            applied_at TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rate_books (
            rate_book_id    TEXT PRIMARY KEY,
            region          TEXT NOT NULL,
            tier            TEXT NOT NULL CHECK (tier IN ('economy', 'standard', 'premium')),
            version         TEXT NOT NULL,
            currency        TEXT NOT NULL DEFAULT 'INR',
            gst_mode        TEXT NOT NULL DEFAULT 'flat' CHECK (gst_mode IN ('flat', 'category_slab')),
            default_gst_pct REAL NOT NULL DEFAULT 18.0,
            wastage_enabled INTEGER NOT NULL DEFAULT 0,
            effective_date  TEXT NOT NULL,
            is_default      INTEGER NOT NULL DEFAULT 0
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS material_rates_v2 (
            rate_book_id TEXT NOT NULL REFERENCES rate_books(rate_book_id),
            rate_code    TEXT NOT NULL,
            category     TEXT NOT NULL,
            subtype      TEXT NOT NULL,
            description  TEXT NOT NULL,
            keywords     TEXT NOT NULL DEFAULT '',
            unit         TEXT NOT NULL,
            unit_rate    REAL NOT NULL CHECK (unit_rate >= 0),
            gst_pct      REAL NOT NULL DEFAULT 18.0,
            wastage_pct  REAL NOT NULL DEFAULT 0.0,
            currency     TEXT NOT NULL DEFAULT 'INR',
            updated_at   TEXT NOT NULL,
            PRIMARY KEY (rate_book_id, rate_code)
        )
        """
    )
    conn.execute(
        """
        CREATE VIRTUAL TABLE IF NOT EXISTS material_rates_fts USING fts5(
            rate_book_id UNINDEXED,
            rate_code,
            category,
            subtype,
            description,
            keywords,
            content='material_rates_v2',
            content_rowid='rowid',
            tokenize='porter unicode61'
        )
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS mr_v2_ai AFTER INSERT ON material_rates_v2 BEGIN
            INSERT INTO material_rates_fts(rowid, rate_book_id, rate_code, category, subtype, description, keywords)
            VALUES (new.rowid, new.rate_book_id, new.rate_code, new.category, new.subtype, new.description, new.keywords);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS mr_v2_ad AFTER DELETE ON material_rates_v2 BEGIN
            INSERT INTO material_rates_fts(material_rates_fts, rowid, rate_book_id, rate_code, category, subtype, description, keywords)
            VALUES ('delete', old.rowid, old.rate_book_id, old.rate_code, old.category, old.subtype, old.description, old.keywords);
        END
        """
    )
    conn.execute(
        """
        CREATE TRIGGER IF NOT EXISTS mr_v2_au AFTER UPDATE ON material_rates_v2 BEGIN
            INSERT INTO material_rates_fts(material_rates_fts, rowid, rate_book_id, rate_code, category, subtype, description, keywords)
            VALUES ('delete', old.rowid, old.rate_book_id, old.rate_code, old.category, old.subtype, old.description, old.keywords);
            INSERT INTO material_rates_fts(rowid, rate_book_id, rate_code, category, subtype, description, keywords)
            VALUES (new.rowid, new.rate_book_id, new.rate_code, new.category, new.subtype, new.description, new.keywords);
        END
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rate_assemblies (
            assembly_code TEXT NOT NULL,
            rate_book_id  TEXT NOT NULL REFERENCES rate_books(rate_book_id),
            category      TEXT NOT NULL,
            subtype       TEXT NOT NULL,
            description   TEXT NOT NULL,
            base_unit     TEXT NOT NULL,
            PRIMARY KEY (rate_book_id, assembly_code)
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS rate_assembly_members (
            rate_book_id    TEXT NOT NULL,
            assembly_code   TEXT NOT NULL,
            child_rate_code TEXT NOT NULL,
            qty_multiplier  REAL NOT NULL CHECK (qty_multiplier > 0),
            unit_override   TEXT,
            notes           TEXT NOT NULL DEFAULT '',
            PRIMARY KEY (rate_book_id, assembly_code, child_rate_code),
            FOREIGN KEY (rate_book_id, assembly_code) REFERENCES rate_assemblies(rate_book_id, assembly_code),
            FOREIGN KEY (rate_book_id, child_rate_code) REFERENCES material_rates_v2(rate_book_id, rate_code)
        )
        """
    )

    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS provisional_rates (
            rate_code    TEXT PRIMARY KEY,
            category     TEXT NOT NULL,
            subtype      TEXT NOT NULL,
            description  TEXT NOT NULL,
            keywords     TEXT NOT NULL DEFAULT '',
            unit         TEXT NOT NULL CHECK (unit IN ('m', 'm2', 'm3', 'nos', 'ls')),
            unit_rate    REAL NOT NULL CHECK (unit_rate >= 0),
            wastage_pct  REAL NOT NULL DEFAULT 0.0,
            gst_pct      REAL NOT NULL DEFAULT 18.0,
            currency     TEXT NOT NULL DEFAULT 'INR'
        )
        """
    )

    # Upgrade legacy physical `material_rates` table into a backward-compatible VIEW over IN-BASE-2026.
    obj = conn.execute(
        "SELECT type FROM sqlite_master WHERE name='material_rates'"
    ).fetchone()
    if obj and obj[0] == "table":
        now_iso = datetime.now(timezone.utc).isoformat()
        conn.execute(
            """
            INSERT OR IGNORE INTO rate_books
                (rate_book_id, region, tier, version, currency, gst_mode, default_gst_pct, wastage_enabled, effective_date, is_default)
            VALUES ('IN-BASE-2026', 'India-Baseline', 'standard', '1.0.0', 'INR', 'flat', 18.0, 0, '2026-01-01', 1)
            """
        )
        legacy_rows = conn.execute(
            "SELECT rate_code, category, subtype, description, unit, unit_rate, currency, updated_at FROM material_rates"
        ).fetchall()
        for r in legacy_rows:
            conn.execute(
                """
                INSERT OR IGNORE INTO material_rates_v2
                    (rate_book_id, rate_code, category, subtype, description, keywords, unit, unit_rate, gst_pct, wastage_pct, currency, updated_at)
                VALUES ('IN-BASE-2026', ?, ?, ?, ?, '', ?, ?, 18.0, 0.0, ?, ?)
                """,
                (r[0], r[1], r[2], r[3], r[4], float(r[5]), r[6], r[7] or now_iso),
            )
        conn.execute("DROP TABLE material_rates")
        obj = None

    if obj is None:
        conn.execute(
            """
            CREATE VIEW IF NOT EXISTS material_rates AS
            SELECT rate_code, category, subtype, description, unit, unit_rate, currency, updated_at
            FROM material_rates_v2
            WHERE rate_book_id = 'IN-BASE-2026'
            """
        )


def init_rates_db(
    db_path: Path | str | None = None,
    json_path: Path | str | None = None,
    currency: str | None = None,
    *,
    force_reseed: bool = False,
) -> Path:
    """Create, migrate, and idempotently seed rates.db (FTS5, assemblies, 3 rate books) + JSON mirror."""
    db_file = Path(db_path or os.getenv("RATES_DB_PATH", str(DEFAULT_DB_PATH)))
    json_file = Path(json_path or os.getenv("RATES_JSON_PATH", str(DEFAULT_JSON_PATH)))
    curr = currency or os.getenv("DEFAULT_CURRENCY", DEFAULT_CURRENCY)

    if not force_reseed and db_file.exists() and json_file.exists():
        chk = sqlite3.connect(db_file)
        try:
            has_mig = chk.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='schema_migrations'"
            ).fetchone()
            if has_mig is not None:
                mig_ok = chk.execute(
                    "SELECT 1 FROM schema_migrations WHERE version=?", (MIGRATION_VERSION,)
                ).fetchone()
                if mig_ok is not None:
                    seed_book_ids = tuple(b["rate_book_id"] for b in SEED_RATE_BOOKS)
                    ph = ",".join("?" for _ in seed_book_ids)
                    rb_cnt = chk.execute(
                        f"SELECT COUNT(*) FROM rate_books WHERE rate_book_id IN ({ph})",
                        seed_book_ids,
                    ).fetchone()[0]
                    r_cnt = chk.execute(
                        f"SELECT COUNT(*) FROM material_rates_v2 WHERE rate_book_id IN ({ph})",
                        seed_book_ids,
                    ).fetchone()[0]
                    a_cnt = chk.execute(
                        f"SELECT COUNT(*) FROM rate_assemblies WHERE rate_book_id IN ({ph})",
                        seed_book_ids,
                    ).fetchone()[0]
                    if (
                        rb_cnt >= len(SEED_RATE_BOOKS)
                        and r_cnt >= len(SEED_RATES) * len(SEED_RATE_BOOKS)
                        and a_cnt >= len(SEED_ASSEMBLIES) * len(SEED_RATE_BOOKS)
                    ):
                        return db_file
        except sqlite3.Error:
            pass
        finally:
            chk.close()

    now_iso = datetime.now(timezone.utc).isoformat()

    db_file.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(db_file)
    try:
        conn.execute("PRAGMA foreign_keys = ON")
        _ensure_schema_and_migrate(conn)

        rb_sql = (
            """
            INSERT INTO rate_books
                (rate_book_id, region, tier, version, currency, gst_mode, default_gst_pct, wastage_enabled, effective_date, is_default)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rate_book_id) DO UPDATE SET
                region=excluded.region,
                tier=excluded.tier,
                version=excluded.version,
                currency=excluded.currency,
                gst_mode=excluded.gst_mode,
                default_gst_pct=excluded.default_gst_pct,
                wastage_enabled=excluded.wastage_enabled,
                effective_date=excluded.effective_date,
                is_default=excluded.is_default
            """
            if force_reseed
            else """
            INSERT OR IGNORE INTO rate_books
                (rate_book_id, region, tier, version, currency, gst_mode, default_gst_pct, wastage_enabled, effective_date, is_default)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        mr_sql = (
            """
            INSERT INTO material_rates_v2
                (rate_book_id, rate_code, category, subtype, description, keywords, unit, unit_rate, gst_pct, wastage_pct, currency, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rate_book_id, rate_code) DO UPDATE SET
                category=excluded.category,
                subtype=excluded.subtype,
                description=excluded.description,
                keywords=excluded.keywords,
                unit=excluded.unit,
                unit_rate=excluded.unit_rate,
                gst_pct=excluded.gst_pct,
                wastage_pct=excluded.wastage_pct,
                currency=excluded.currency,
                updated_at=excluded.updated_at
            """
            if force_reseed
            else """
            INSERT OR IGNORE INTO material_rates_v2
                (rate_book_id, rate_code, category, subtype, description, keywords, unit, unit_rate, gst_pct, wastage_pct, currency, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )
        asm_sql = (
            """
            INSERT INTO rate_assemblies
                (assembly_code, rate_book_id, category, subtype, description, base_unit)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(rate_book_id, assembly_code) DO UPDATE SET
                category=excluded.category,
                subtype=excluded.subtype,
                description=excluded.description,
                base_unit=excluded.base_unit
            """
            if force_reseed
            else """
            INSERT OR IGNORE INTO rate_assemblies
                (assembly_code, rate_book_id, category, subtype, description, base_unit)
            VALUES (?, ?, ?, ?, ?, ?)
            """
        )
        mem_sql = (
            """
            INSERT INTO rate_assembly_members
                (rate_book_id, assembly_code, child_rate_code, qty_multiplier, unit_override, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(rate_book_id, assembly_code, child_rate_code) DO UPDATE SET
                qty_multiplier=excluded.qty_multiplier,
                unit_override=excluded.unit_override,
                notes=excluded.notes
            """
            if force_reseed
            else """
            INSERT OR IGNORE INTO rate_assembly_members
                (rate_book_id, assembly_code, child_rate_code, qty_multiplier, unit_override, notes)
            VALUES (?, ?, ?, ?, ?, ?)
            """
        )
        prov_sql = (
            """
            INSERT INTO provisional_rates
                (rate_code, category, subtype, description, keywords, unit, unit_rate, wastage_pct, gst_pct, currency)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(rate_code) DO UPDATE SET
                category=excluded.category,
                subtype=excluded.subtype,
                description=excluded.description,
                keywords=excluded.keywords,
                unit=excluded.unit,
                unit_rate=excluded.unit_rate,
                wastage_pct=excluded.wastage_pct,
                gst_pct=excluded.gst_pct,
                currency=excluded.currency
            """
            if force_reseed
            else """
            INSERT OR IGNORE INTO provisional_rates
                (rate_code, category, subtype, description, keywords, unit, unit_rate, wastage_pct, gst_pct, currency)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """
        )

        for book in SEED_RATE_BOOKS:
            conn.execute(
                rb_sql,
                (
                    book["rate_book_id"],
                    book["region"],
                    book["tier"],
                    book["version"],
                    curr if book["is_default"] else book["currency"],
                    book["gst_mode"],
                    float(book["default_gst_pct"]),
                    int(book["wastage_enabled"]),
                    book["effective_date"],
                    int(book["is_default"]),
                ),
            )

        for book in SEED_RATE_BOOKS:
            rb_id = book["rate_book_id"]
            book_curr = curr if book["is_default"] else book["currency"]
            use_slabs = book["gst_mode"] == "category_slab"
            for row in SEED_RATES:
                gst_pct = float(row["slab_gst_pct"]) if use_slabs else float(book["default_gst_pct"])
                conn.execute(
                    mr_sql,
                    (
                        rb_id,
                        row["rate_code"],
                        row["category"],
                        row["subtype"],
                        row["description"],
                        row["keywords"],
                        row["unit"],
                        _book_rate_value(row["unit_rate"], rb_id),
                        gst_pct,
                        float(row["wastage_pct"]),
                        book_curr,
                        now_iso,
                    ),
                )

            for asm in SEED_ASSEMBLIES:
                conn.execute(
                    asm_sql,
                    (
                        asm["assembly_code"],
                        rb_id,
                        asm["category"],
                        asm["subtype"],
                        asm["description"],
                        asm["base_unit"],
                    ),
                )
                for mem in asm["members"]:
                    conn.execute(
                        mem_sql,
                        (
                            rb_id,
                            asm["assembly_code"],
                            mem["child_rate_code"],
                            float(mem["qty_multiplier"]),
                            mem.get("unit_override"),
                            mem.get("notes", ""),
                        ),
                    )

        # Seed isolated provisional_rates table (Option A2 — never mixed into material_rates_v2 / FTS).
        for prow in SEED_PROVISIONAL_RATES:
            conn.execute(
                prov_sql,
                (
                    prow["rate_code"],
                    prow["category"],
                    prow["subtype"],
                    prow["description"],
                    prow["keywords"],
                    prow["unit"],
                    float(prow["unit_rate"]),
                    float(prow["wastage_pct"]),
                    float(prow["gst_pct"]),
                    prow["currency"],
                ),
            )

        # Ensure FTS index matches content table cleanly on every migration/seed.
        conn.execute("INSERT INTO material_rates_fts(material_rates_fts) VALUES('rebuild')")
        conn.execute(
            "INSERT OR REPLACE INTO schema_migrations(version, applied_at) VALUES (?, ?)",
            (MIGRATION_VERSION, now_iso),
        )
        conn.commit()
    except Exception:
        conn.rollback()
        raise
    finally:
        conn.close()

    mirror = get_all_rates(db_file, rate_book_id=DEFAULT_RATE_BOOK_ID)
    json_file.write_text(json.dumps(mirror, indent=2), encoding="utf-8")
    return db_file


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a SQLite connection with foreign keys enforced and guaranteed close()."""
    target = Path(db_path or os.getenv("RATES_DB_PATH", str(DEFAULT_DB_PATH)))
    if not target.exists():
        init_rates_db(target)
    conn = sqlite3.connect(target)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA foreign_keys = ON")
        # Auto-upgrade an existing pre-001 rates.db transparently on first access.
        has_v2 = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='material_rates_v2'"
        ).fetchone()
        if has_v2 is None:
            conn.close()
            conn = None
            init_rates_db(target)
            conn = sqlite3.connect(target)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA foreign_keys = ON")
        yield conn
    finally:
        if conn is not None:
            conn.close()


def list_rate_books(db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT rate_book_id, region, tier, version, currency, gst_mode,
                   default_gst_pct, wastage_enabled, effective_date, is_default
            FROM rate_books
            ORDER BY is_default DESC, rate_book_id ASC
            """
        ).fetchall()
    result = []
    for r in rows:
        d = dict(r)
        d["wastage_enabled"] = bool(d["wastage_enabled"])
        d["is_default"] = bool(d["is_default"])
        result.append(d)
    return result


def get_rate_book(rate_book_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    rb_id = _normalize_rate_book_id(rate_book_id)
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT rate_book_id, region, tier, version, currency, gst_mode,
                   default_gst_pct, wastage_enabled, effective_date, is_default
            FROM rate_books
            WHERE UPPER(rate_book_id) = ?
            """,
            (rb_id,),
        ).fetchone()
    if row is None:
        return None
    d = dict(row)
    d["wastage_enabled"] = bool(d["wastage_enabled"])
    d["is_default"] = bool(d["is_default"])
    return d


def get_all_rates(
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> list[dict[str, Any]]:
    rb_id = _normalize_rate_book_id(rate_book_id)
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT rate_book_id, rate_code, category, subtype, description, unit,
                   unit_rate, gst_pct, wastage_pct, currency
            FROM material_rates_v2
            WHERE rate_book_id = ?
            ORDER BY category, rate_code
            """,
            (rb_id,),
        ).fetchall()
    return [dict(r) for r in rows]


def list_provisional_rates(
    *,
    unit: str | None = None,
    db_path: Path | str | None = None,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> list[dict[str, Any]]:
    """Return unit-compatible provisional allowance rates (HITL overrides only, isolated from IN-BASE-2026)."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    rows: list[dict[str, Any]] = []
    try:
        with _connect(db_path) as conn:
            has_tbl = conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name='provisional_rates'"
            ).fetchone()
            if has_tbl is not None:
                if unit:
                    db_rows = conn.execute(
                        "SELECT * FROM provisional_rates WHERE LOWER(unit) = LOWER(?) ORDER BY rate_code",
                        (unit.strip(),),
                    ).fetchall()
                else:
                    db_rows = conn.execute(
                        "SELECT * FROM provisional_rates ORDER BY rate_code"
                    ).fetchall()
                rows = [dict(r) for r in db_rows]
    except sqlite3.Error:
        rows = []

    if not rows:
        rows = [
            dict(r)
            for r in SEED_PROVISIONAL_RATES
            if (not unit or r["unit"].lower() == unit.strip().lower())
        ]
    return [{**r, "rate_book_id": rb_id, "is_provisional": True} for r in rows]


def get_provisional_rate_by_code(
    rate_code: str,
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, Any] | None:
    rb_id = _normalize_rate_book_id(rate_book_id)
    target = rate_code.strip().upper()
    for row in list_provisional_rates(db_path=db_path, rate_book_id=rb_id):
        if row["rate_code"].upper() == target:
            return row
    return None


def get_rate_by_code(
    rate_code: str,
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    include_provisional: bool = False,
) -> dict[str, Any] | None:
    rb_id = _normalize_rate_book_id(rate_book_id)
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT rate_book_id, rate_code, category, subtype, description, keywords,
                   unit, unit_rate, gst_pct, wastage_pct, currency
            FROM material_rates_v2
            WHERE rate_book_id = ? AND UPPER(rate_code) = UPPER(?)
            """,
            (rb_id, rate_code.strip()),
        ).fetchone()
    if row:
        return dict(row)
    if include_provisional:
        return get_provisional_rate_by_code(rate_code, db_path=db_path, rate_book_id=rb_id)
    return None


def get_assembly(
    assembly_code: str,
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, Any] | None:
    rb_id = _normalize_rate_book_id(rate_book_id)
    with _connect(db_path) as conn:
        header = conn.execute(
            """
            SELECT assembly_code, rate_book_id, category, subtype, description, base_unit
            FROM rate_assemblies
            WHERE rate_book_id = ? AND UPPER(assembly_code) = UPPER(?)
            """,
            (rb_id, assembly_code.strip()),
        ).fetchone()
        if header is None:
            return None
        members = conn.execute(
            """
            SELECT m.assembly_code, m.child_rate_code, m.qty_multiplier, m.unit_override, m.notes,
                   r.unit AS child_unit, r.unit_rate AS child_unit_rate, r.description AS child_description,
                   r.category AS child_category, r.gst_pct AS child_gst_pct, r.wastage_pct AS child_wastage_pct
            FROM rate_assembly_members m
            LEFT JOIN material_rates_v2 r
              ON r.rate_book_id = m.rate_book_id AND r.rate_code = m.child_rate_code
            WHERE m.rate_book_id = ? AND m.assembly_code = ?
            ORDER BY m.rowid ASC
            """,
            (rb_id, header["assembly_code"]),
        ).fetchall()
    return {**dict(header), "members": [dict(m) for m in members]}


def find_assembly_for_element(
    category: str,
    subtype: str,
    unit: str,
    *,
    assembly_hint: str | None = None,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    rb_id = _normalize_rate_book_id(rate_book_id)
    if assembly_hint:
        exact = get_assembly(assembly_hint, db_path, rate_book_id=rb_id)
        if exact is not None:
            return exact
    with _connect(db_path) as conn:
        row = conn.execute(
            """
            SELECT assembly_code
            FROM rate_assemblies
            WHERE rate_book_id = ?
              AND LOWER(category) = LOWER(?)
              AND LOWER(subtype) = LOWER(?)
              AND LOWER(base_unit) = LOWER(?)
            ORDER BY assembly_code ASC
            LIMIT 1
            """,
            (rb_id, category.strip(), subtype.strip(), unit.strip()),
        ).fetchone()
    if row is None:
        return None
    return get_assembly(row["assembly_code"], db_path, rate_book_id=rb_id)


def search_rate_catalog_fts(
    query: str,
    *,
    category: str = "",
    unit: str | None = None,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    limit: int = 5,
    min_relevance: float = MIN_FTS_RELEVANCE,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """BM25-ranked SQLite FTS5 catalog search with sanitization & overlap gating."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    fts_expr, query_tokens = _sanitize_fts_query(query)
    if not fts_expr:
        return []

    sql = """
        SELECT r.rate_book_id, r.rate_code, r.category, r.subtype, r.description, r.keywords,
               r.unit, r.unit_rate, r.gst_pct, r.wastage_pct, r.currency,
               bm25(material_rates_fts, 0.0, 3.0, 2.5, 2.5, 1.5, 1.5) AS raw_bm25
        FROM material_rates_fts
        JOIN material_rates_v2 r ON r.rowid = material_rates_fts.rowid
        WHERE material_rates_fts MATCH ?
          AND r.rate_book_id = ?
    """
    params: list[Any] = [fts_expr, rb_id]
    if category:
        sql += " AND LOWER(r.category) = LOWER(?)"
        params.append(category.strip())
    if unit:
        sql += " AND LOWER(r.unit) = LOWER(?)"
        params.append(unit.strip())
    sql += " ORDER BY raw_bm25 ASC LIMIT ?"
    params.append(max(1, min(limit * 3, 25)))

    with _connect(db_path) as conn:
        rows = conn.execute(sql, params).fetchall()

    results: list[dict[str, Any]] = []
    require_non_cat = bool(category)
    for r in rows:
        d = dict(r)
        overlap = _count_token_overlap(query_tokens, d)
        non_cat_total, non_cat_hits = _count_non_category_overlap(query_tokens, d)
        relevance = round(max(0.0, -float(d.pop("raw_bm25"))), 4)
        d.pop("keywords", None)
        d["relevance"] = relevance
        d["token_overlap"] = overlap
        d["non_cat_overlap"] = non_cat_hits
        descriptor_ok = (non_cat_hits >= 1) if (require_non_cat and non_cat_total > 0) else (overlap >= 1)
        d["match_ok"] = bool(descriptor_ok and relevance >= min_relevance)
        if d["match_ok"]:
            results.append(d)

    results.sort(
        key=lambda item: (-item["non_cat_overlap"], -item["token_overlap"], -item["relevance"], item["rate_code"])
    )
    return results[:limit]


def get_catalog_hints(
    category: str,
    subtype: str = "",
    unit: str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    limit: int = 3,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    """Return closest candidate hints (best-effort) for HITL CATALOG_MISS_REVIEW inspection."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    hints = search_rate_catalog_fts(
        f"{category} {subtype}",
        category="",
        unit=None,
        rate_book_id=rb_id,
        limit=limit,
        min_relevance=0.0,
        db_path=db_path,
    )
    if hints:
        return hints
    with _connect(db_path) as conn:
        rows = conn.execute(
            """
            SELECT rate_book_id, rate_code, category, subtype, description, unit, unit_rate, currency
            FROM material_rates_v2
            WHERE rate_book_id = ? AND (LOWER(category) = LOWER(?) OR (? IS NOT NULL AND LOWER(unit) = LOWER(?)))
            ORDER BY rate_code LIMIT ?
            """,
            (rb_id, category.strip(), unit, unit or "", limit),
        ).fetchall()
    return [dict(r) for r in rows]


def find_exact_rate(
    category: str,
    subtype: str,
    unit: str | None = None,
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, Any] | None:
    """Return an exact (category, subtype, [unit]) DB hit with deterministic tie-break metadata, or None."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    cat_l = (category or "").strip().lower()
    sub_l = (subtype or "").strip().lower().replace("-", "_")
    if not sub_l:
        return None
    with _connect(db_path) as conn:
        if unit:
            rows = conn.execute(
                """
                SELECT rate_book_id, rate_code, category, subtype, description, unit,
                       unit_rate, gst_pct, wastage_pct, currency
                FROM material_rates_v2
                WHERE rate_book_id = ? AND LOWER(category) = ? AND LOWER(subtype) = ? AND LOWER(unit) = LOWER(?)
                ORDER BY rate_code ASC
                LIMIT 5
                """,
                (rb_id, cat_l, sub_l, unit.strip()),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT rate_book_id, rate_code, category, subtype, description, unit,
                       unit_rate, gst_pct, wastage_pct, currency
                FROM material_rates_v2
                WHERE rate_book_id = ? AND LOWER(category) = ? AND LOWER(subtype) = ?
                ORDER BY rate_code ASC
                LIMIT 5
                """,
                (rb_id, cat_l, sub_l),
            ).fetchall()
    if not rows:
        return None
    dicts = [dict(r) for r in rows]
    return _annotate_ambiguous(
        dicts[0],
        dicts,
        f"exact lookup ({rb_id}, {cat_l}/{sub_l}, unit={unit or '*'})",
    )


def find_best_rate(
    category: str,
    subtype: str = "",
    unit: str | None = None,
    db_path: Path | str | None = None,
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    min_relevance: float = MIN_FTS_RELEVANCE,
    allow_fallback: bool = False,
) -> dict[str, Any] | None:
    """Match category/subtype/unit via exact subtype first, then FTS5 BM25.

    Returns None when no credible category+unit-compatible match meets threshold
    (never silently falls back to OTHER-MISC unless allow_fallback=True).
    On ambiguous ties / category-only multi-matches, deterministically picks ORDER BY rate_code ASC
    and attaches ambiguous=True, ambiguity_warning, and candidate_rate_codes.
    """
    rb_id = _normalize_rate_book_id(rate_book_id)
    cat_l = (category or "").strip().lower()
    sub_l = (subtype or "").strip().lower().replace("-", "_")

    # 1. Exact category + subtype (+ unit if provided) match for 100% determinism on known specs.
    if sub_l:
        exact = find_exact_rate(cat_l, sub_l, unit, db_path=db_path, rate_book_id=rb_id)
        if exact is not None:
            return exact

    # 2. FTS5 BM25 ranked search strictly scoped to compatible category + unit.
    if sub_l:
        fts_hits = search_rate_catalog_fts(
            sub_l.replace("_", " "),
            category=cat_l,
            unit=unit,
            rate_book_id=rb_id,
            limit=5,
            min_relevance=min_relevance,
            db_path=db_path,
        )
        if fts_hits:
            top = fts_hits[0]
            tied = [
                h
                for h in fts_hits
                if h["non_cat_overlap"] == top["non_cat_overlap"]
                and h["token_overlap"] == top["token_overlap"]
                and abs(h["relevance"] - top["relevance"]) <= 1e-4
            ]
            return _annotate_ambiguous(
                top,
                tied,
                f"FTS5 lookup ({rb_id}, {cat_l}/{sub_l}, unit={unit or '*'})",
            )

    # 3. No subtype provided: deterministic ORDER BY rate_code ASC with ambiguity metadata.
    if not sub_l and cat_l:
        with _connect(db_path) as conn:
            params: list[Any] = [rb_id, cat_l]
            sql = """
                SELECT rate_book_id, rate_code, category, subtype, description, unit,
                       unit_rate, gst_pct, wastage_pct, currency
                FROM material_rates_v2
                WHERE rate_book_id = ? AND LOWER(category) = ?
            """
            if unit:
                sql += " AND LOWER(unit) = LOWER(?)"
                params.append(unit.strip())
            sql += " ORDER BY rate_code ASC LIMIT 10"
            rows = conn.execute(sql, params).fetchall()
            if rows:
                dicts = [dict(r) for r in rows]
                return _annotate_ambiguous(
                    dicts[0],
                    dicts,
                    f"category-only lookup ({rb_id}, {cat_l}, unit={unit or '*'})",
                )

    if allow_fallback:
        return get_rate_by_code("OTHER-MISC", db_path, rate_book_id=rb_id)
    return None


# --- LangChain @tool definitions (compact schemas tuned for qwen2.5:3b) ---


@tool
def lookup_material_rate(
    rate_code: str,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, Any]:
    """Look up an exact material unit rate from local rates.db by rate_code and rate_book_id."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    row = get_rate_by_code(rate_code, rate_book_id=rb_id)
    if row is None:
        return {
            "found": False,
            "rate_book_id": rb_id,
            "rate_code": rate_code,
            "error": "Rate code not found in rates.db",
        }
    return {"found": True, **row}


@tool
def search_rate_catalog(
    category: str,
    keyword: str = "",
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> list[dict[str, Any]]:
    """BM25-ranked FTS5 search over rates.db by category and natural-language keyword. Returns top 5 matches."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    cat = category.strip().lower()
    kw = keyword.strip()
    if kw:
        return search_rate_catalog_fts(
            kw,
            category=cat,
            rate_book_id=rb_id,
            limit=5,
        )
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT rate_book_id, rate_code, category, subtype, description, unit,
                   unit_rate, gst_pct, wastage_pct, currency
            FROM material_rates_v2
            WHERE rate_book_id = ? AND LOWER(category) = ?
            ORDER BY rate_code LIMIT 5
            """,
            (rb_id, cat),
        ).fetchall()
    return [dict(r) for r in rows]


@tool
def list_rate_categories(rate_book_id: str = DEFAULT_RATE_BOOK_ID) -> list[str]:
    """List all distinct architectural rate categories available in the selected rate book."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    with _connect() as conn:
        rows = conn.execute(
            "SELECT DISTINCT category FROM material_rates_v2 WHERE rate_book_id = ? ORDER BY category",
            (rb_id,),
        ).fetchall()
    return [r["category"] for r in rows]


def prefetch_shortlist(
    elements: list[Any],
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    limit: int = 3,
    db_path: Path | str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Deterministically query exact + FTS5 BM25 matches to build a compact top-K shortlist per element.

    Respects rate_book_id, category, unit compatibility, and CATALOG_MISS_REVIEW thresholds
    (returns [] for out-of-catalog specialty items so the agent marks unresolved=true).
    """
    rb_id = _normalize_rate_book_id(rate_book_id)
    shortlist: dict[str, list[dict[str, Any]]] = {}
    for el in elements:
        el_id = el.element_id if hasattr(el, "element_id") else str(el["element_id"])
        cat = el.category if hasattr(el, "category") else str(el["category"])
        sub = el.subtype if hasattr(el, "subtype") else str(el.get("subtype", ""))
        unit = el.unit if hasattr(el, "unit") else str(el["unit"])

        exact = find_best_rate(
            cat,
            sub,
            unit,
            db_path=db_path,
            rate_book_id=rb_id,
            allow_fallback=False,
        )
        fts_hits = search_rate_catalog_fts(
            sub.replace("_", " "),
            category=cat,
            unit=unit,
            rate_book_id=rb_id,
            limit=limit,
            db_path=db_path,
        )

        merged: list[dict[str, Any]] = []
        seen_codes: set[str] = set()
        for row in ([exact] if exact is not None else []) + fts_hits:
            code = row["rate_code"]
            if code in seen_codes:
                continue
            seen_codes.add(code)
            entry = {
                "rate_code": code,
                "subtype": row["subtype"],
                "unit": row["unit"],
                "category": row["category"],
            }
            if row.get("ambiguous"):
                entry["ambiguous"] = True
                entry["ambiguity_warning"] = row.get("ambiguity_warning", "")
            merged.append(entry)
            if len(merged) >= limit:
                break
        shortlist[el_id] = merged
    return shortlist


@tool
def batch_search_rate_catalog(
    queries: list[str],
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, list[dict[str, Any]]]:
    """Run multiple natural-language FTS5 BM25 searches in a single tool call. Returns top 3 hits per query."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    results: dict[str, list[dict[str, Any]]] = {}
    for raw_q in queries[:8]:
        q = str(raw_q).strip()
        if not q:
            continue
        hits = search_rate_catalog_fts(q, rate_book_id=rb_id, limit=3)
        results[q] = [
            {
                "rate_code": h["rate_code"],
                "category": h["category"],
                "subtype": h["subtype"],
                "unit": h["unit"],
            }
            for h in hits
        ]
    return results


@tool
def lookup_rate_assembly(
    assembly_code: str,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
) -> dict[str, Any]:
    """Look up a composite construction assembly recipe (e.g., ASM-WALL-BRK-115) and its child rate multipliers."""
    rb_id = _normalize_rate_book_id(rate_book_id)
    asm = get_assembly(assembly_code, rate_book_id=rb_id)
    if asm is None:
        return {"found": False, "rate_book_id": rb_id, "assembly_code": assembly_code, "members": []}
    return {"found": True, **asm}


RATE_TOOLS = [
    lookup_material_rate,
    search_rate_catalog,
    batch_search_rate_catalog,
    list_rate_categories,
    lookup_rate_assembly,
]


def _load_and_validate_import_rows(file_path: Path) -> tuple[list[RateImportRow], list[str]]:
    """Parse CSV (utf-8-sig) or JSON and strictly validate every row before touching SQLite."""
    suffix = file_path.suffix.lower()
    raw_records: list[dict[str, Any]] = []
    errors: list[str] = []

    if suffix == ".csv":
        required_cols = {"rate_code", "category", "subtype", "description", "unit", "unit_rate"}
        with file_path.open("r", encoding="utf-8-sig", newline="") as fh:
            reader = csv.DictReader(fh)
            headers = {str(h).strip() for h in (reader.fieldnames or []) if h}
            missing_cols = sorted(required_cols - headers)
            if missing_cols:
                return [], [f"CSV missing required column(s): {missing_cols}"]
            for row in reader:
                cleaned = {str(k).strip(): (v.strip() if isinstance(v, str) else v) for k, v in row.items() if k}
                # Normalize empty optional numeric strings so Pydantic defaults apply cleanly.
                for opt_num in ("wastage_pct", "gst_pct"):
                    if cleaned.get(opt_num, "") == "":
                        cleaned.pop(opt_num, None)
                if cleaned.get("keywords") is None:
                    cleaned["keywords"] = ""
                raw_records.append(cleaned)
    elif suffix == ".json":
        payload = json.loads(file_path.read_text(encoding="utf-8-sig"))
        if isinstance(payload, list):
            raw_records = payload
        elif isinstance(payload, dict) and isinstance(payload.get("rates"), list):
            raw_records = payload["rates"]
        else:
            return [], ["JSON import file must be a list of rate objects or {'rates': [...]}."]
    else:
        return [], [f"Unsupported import format '{suffix}'. Expected .csv or .json."]

    if not raw_records:
        return [], ["Import file contains zero rate rows."]

    validated: list[RateImportRow] = []
    seen_codes: dict[str, int] = {}
    for idx, raw in enumerate(raw_records, start=1):
        if not isinstance(raw, dict):
            errors.append(f"Row {idx}: expected JSON object, got {type(raw).__name__}")
            continue
        try:
            item = RateImportRow.model_validate(raw)
        except ValidationError as exc:
            msg = "; ".join(f"{'.'.join(str(p) for p in e['loc'])}: {e['msg']}" for e in exc.errors())
            errors.append(f"Row {idx}: {msg}")
            continue
        if item.rate_code in seen_codes:
            errors.append(
                f"Row {idx}: duplicate rate_code '{item.rate_code}' (first seen on row {seen_codes[item.rate_code]})"
            )
            continue
        seen_codes[item.rate_code] = idx
        validated.append(item)

    return validated, errors


def import_rate_book(
    file_path: str | Path,
    *,
    rate_book_id: str,
    mode: Literal["upsert", "insert_only"] = "upsert",
    dry_run: bool = False,
    create_book: bool = True,
    region: str = "India-Custom",
    tier: Literal["economy", "standard", "premium"] = "standard",
    currency: str = "INR",
    gst_mode: Literal["flat", "category_slab"] = "flat",
    default_gst_pct: float = 18.0,
    wastage_enabled: bool = False,
    version: str | None = None,
    db_path: Path | str | None = None,
) -> RateImportReport:
    """Atomically import a validated CSV/JSON CPWD/SOR schedule into a target rate book.

    All rows are strictly validated before opening a write transaction. On ANY error
    (schema mismatch, duplicate key, SQLite constraint), the transaction rolls back
    completely leaving prior rates and FTS5 index untouched.
    """
    t0 = time.perf_counter()
    rate_book_id = _normalize_rate_book_id(rate_book_id)
    src = Path(file_path)
    if not src.exists():
        raise FileNotFoundError(f"Rate import file not found: {src}")

    rows, errors = _load_and_validate_import_rows(src)
    if errors:
        raise ValueError(f"Rate import validation failed ({len(errors)} error(s)): " + " | ".join(errors[:10]))

    target_db = Path(db_path or os.getenv("RATES_DB_PATH", str(DEFAULT_DB_PATH)))
    if not target_db.exists():
        init_rates_db(db_path=target_db)

    now_iso = datetime.now(timezone.utc).isoformat()
    effective_date = datetime.now(timezone.utc).strftime("%Y-%m-%d")

    inserted = 0
    updated = 0
    skipped = 0
    final_version = version or "1.0.0"

    with _connect(target_db) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            book_row = conn.execute(
                "SELECT version, currency FROM rate_books WHERE rate_book_id = ?",
                (rate_book_id,),
            ).fetchone()
            if book_row is None:
                if not create_book:
                    raise ValueError(f"Rate book '{rate_book_id}' does not exist and create_book=False.")
                conn.execute(
                    """
                    INSERT INTO rate_books
                        (rate_book_id, region, tier, version, currency, gst_mode,
                         default_gst_pct, wastage_enabled, effective_date, is_default)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, 0)
                    """,
                    (
                        rate_book_id,
                        region,
                        tier,
                        final_version,
                        currency,
                        gst_mode,
                        float(default_gst_pct),
                        int(bool(wastage_enabled)),
                        effective_date,
                    ),
                )
            else:
                final_version = version or str(book_row["version"])
                if version is not None:
                    conn.execute(
                        "UPDATE rate_books SET version = ? WHERE rate_book_id = ?",
                        (final_version, rate_book_id),
                    )
                currency = str(book_row["currency"])

            existing_codes = {
                str(r[0])
                for r in conn.execute(
                    "SELECT rate_code FROM material_rates_v2 WHERE rate_book_id = ?",
                    (rate_book_id,),
                ).fetchall()
            }

            for item in rows:
                exists = item.rate_code in existing_codes
                if exists and mode == "insert_only":
                    raise ValueError(
                        f"Duplicate rate_code '{item.rate_code}' already exists in '{rate_book_id}' (mode=insert_only)."
                    )
                if not dry_run:
                    conn.execute(
                        """
                        INSERT INTO material_rates_v2
                            (rate_book_id, rate_code, category, subtype, description, keywords,
                             unit, unit_rate, gst_pct, wastage_pct, currency, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(rate_book_id, rate_code) DO UPDATE SET
                            category=excluded.category,
                            subtype=excluded.subtype,
                            description=excluded.description,
                            keywords=excluded.keywords,
                            unit=excluded.unit,
                            unit_rate=excluded.unit_rate,
                            gst_pct=excluded.gst_pct,
                            wastage_pct=excluded.wastage_pct,
                            currency=excluded.currency,
                            updated_at=excluded.updated_at
                        """,
                        (
                            rate_book_id,
                            item.rate_code,
                            item.category,
                            item.subtype,
                            item.description,
                            item.keywords,
                            item.unit,
                            float(item.unit_rate),
                            float(item.gst_pct),
                            float(item.wastage_pct),
                            currency,
                            now_iso,
                        ),
                    )
                if exists:
                    updated += 1
                else:
                    inserted += 1

            if dry_run:
                fts_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM material_rates_fts WHERE rate_book_id = ?",
                        (rate_book_id,),
                    ).fetchone()[0]
                )
                conn.rollback()
            else:
                # Rebuild external-content FTS5 index atomically inside the same transaction.
                conn.execute("INSERT INTO material_rates_fts(material_rates_fts) VALUES ('rebuild')")
                fts_count = int(
                    conn.execute(
                        "SELECT COUNT(*) FROM material_rates_fts WHERE rate_book_id = ?",
                        (rate_book_id,),
                    ).fetchone()[0]
                )
                conn.commit()
        except Exception:
            conn.rollback()
            raise

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
    return RateImportReport(
        rate_book_id=rate_book_id,
        rate_book_version=final_version,
        source_file=str(src),
        mode=mode,
        dry_run=dry_run,
        total_rows=len(rows),
        inserted=inserted,
        updated=updated,
        skipped=skipped,
        fts_rows_indexed=fts_count,
        duration_ms=elapsed_ms,
        errors=[],
    )


def _cli_main(argv: list[str] | None = None) -> int:
    args_list = list(sys.argv[1:] if argv is None else argv)
    if args_list and args_list[0] == "import-rates":
        parser = argparse.ArgumentParser(prog="rates_db.py import-rates")
        parser.add_argument("--file", required=True, help="Path to CSV or JSON rate file.")
        parser.add_argument("--rate-book-id", required=True, help="Target rate_book_id.")
        parser.add_argument("--mode", choices=["upsert", "insert_only"], default="upsert")
        parser.add_argument("--region", default="India-CPWD")
        parser.add_argument("--tier", choices=["economy", "standard", "premium"], default="standard")
        parser.add_argument("--gst-mode", choices=["flat", "category_slab"], default="flat")
        parser.add_argument("--default-gst-pct", type=float, default=18.0)
        parser.add_argument("--wastage-enabled", action="store_true")
        parser.add_argument("--version", default=None)
        parser.add_argument("--dry-run", action="store_true")
        parser.add_argument("--db-path", default=None)
        parsed = parser.parse_args(args_list[1:])
        try:
            report = import_rate_book(
                parsed.file,
                rate_book_id=parsed.rate_book_id,
                mode=parsed.mode,
                dry_run=parsed.dry_run,
                create_book=True,
                region=parsed.region,
                tier=parsed.tier,
                gst_mode=parsed.gst_mode,
                default_gst_pct=parsed.default_gst_pct,
                wastage_enabled=parsed.wastage_enabled,
                version=parsed.version,
                db_path=parsed.db_path,
            )
            print(report.model_dump_json(indent=2))
            return 0
        except Exception as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2

    out_db = init_rates_db()
    books = list_rate_books(out_db)
    base_rows = get_all_rates(out_db, rate_book_id=DEFAULT_RATE_BOOK_ID)
    print(
        f"Initialized {out_db} | books={[b['rate_book_id'] for b in books]} | "
        f"{DEFAULT_RATE_BOOK_ID} rates={len(base_rows)} | assemblies={len(SEED_ASSEMBLIES)}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())

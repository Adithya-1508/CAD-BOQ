# Tool I/O Contracts — `rates_db.py` (`RATE_TOOLS`)

All tools maintain compact JSON outputs (top 5 hits max) to protect `num_ctx=4096` on `qwen2.5:3b`.

## 1. `lookup_material_rate`
- **Input:** `rate_code: str`, `rate_book_id: str = "IN-BASE-2026"`
- **Output (found):** `{"found": true, "rate_book_id": "...", "rate_code": "WALL-BRK-200", "category": "wall", "subtype": "brick_wall_200mm", "description": "...", "unit": "m2", "unit_rate": 1450.0, "gst_pct": 18.0, "wastage_pct": 0.0, "currency": "INR"}`
- **Output (missing):** `{"found": false, "rate_book_id": "...", "rate_code": "...", "error": "Rate code not found"}`

## 2. `search_rate_catalog` (Upgraded to FTS5 BM25)
- **Input:** `category: str`, `keyword: str = ""`, `rate_book_id: str = "IN-BASE-2026"`
- **Behavior:** Sanitizes `keyword` for FTS5 safety; runs BM25-ranked match filtered by `rate_book_id` (and `category` when provided); returns top 5 rows with normalized `bm25_score` (lower raw SQLite BM25 = stronger match, exposed as `relevance` float) and `match_ok: bool`.
- **Output:** `list[dict[str, Any]]` (≤ 5 entries; empty list when nothing meets minimum match threshold — never fabricates a fallback row).

## 3. `list_rate_categories`
- **Input:** `rate_book_id: str = "IN-BASE-2026"`
- **Output:** `list[str]` sorted alphabetically.

## 4. `lookup_rate_assembly` (New)
- **Input:** `assembly_code: str`, `rate_book_id: str = "IN-BASE-2026"`
- **Output (found):**
  ```json
  {
    "found": true,
    "assembly_code": "ASM-WALL-BRK-115",
    "base_unit": "m2",
    "members": [
      {"child_rate_code": "WALL-BRK-115", "qty_multiplier": 1.0, "unit": "m2"},
      {"child_rate_code": "PLS-INT-12MM", "qty_multiplier": 2.0, "unit": "m2"},
      {"child_rate_code": "PNT-INT-EMUL", "qty_multiplier": 2.0, "unit": "m2"}
    ]
  }
  ```
- **Output (missing):** `{"found": false, "assembly_code": "...", "members": []}`

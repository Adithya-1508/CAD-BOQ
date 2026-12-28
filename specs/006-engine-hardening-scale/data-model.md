# Data Model: Engine Hardening & Scale

**Feature ID:** `006-engine-hardening-scale`

---

## 1. Pydantic v2 Additions (`schemas.py`)

Strictly additive (`ConfigDict(extra="forbid")`), zero breaking changes to existing models or `BOQWorkflowState`:

```python
class RateImportRow(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rate_code: str = Field(..., min_length=2, max_length=64)
    category: Literal["wall", "door", "window", "room", "slab", "flooring", "ceiling", "fixture", "other"]
    subtype: str = Field(..., min_length=1, max_length=128)
    description: str = Field(..., min_length=2, max_length=500)
    keywords: str = Field(default="")
    unit: Literal["m", "m2", "m3", "nos", "ls"]
    unit_rate: float = Field(..., ge=0)
    wastage_pct: float = Field(default=0.0, ge=0.0, le=50.0)
    gst_pct: float = Field(default=18.0, ge=0.0, le=28.0)


class RateImportReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    rate_book_id: str
    rate_book_version: str
    source_file: str
    mode: Literal["upsert", "insert_only"]
    dry_run: bool = False
    total_rows: int = Field(..., ge=0)
    inserted: int = Field(..., ge=0)
    updated: int = Field(..., ge=0)
    skipped: int = Field(..., ge=0)
    fts_rows_indexed: int = Field(..., ge=0)
    duration_ms: float = Field(..., ge=0.0)
    errors: list[str] = Field(default_factory=list)
```

*(Note: confirm allowed `unit` values against existing `rates_db.py` / `schemas.py` unit literals during implementation so metric standard units remain consistent — no `cum`/`sqm` drift unless mapped deterministically to `m3`/`m2`!)*

---

## 2. SQLite Schema & Transaction Semantics (`rates.db`)

**No destructive schema migration required.** Feature `006` reuses the existing `001_fts5_assemblies_ratebooks` tables:

- `rate_books(rate_book_id, region, tier, version, currency, gst_mode, default_gst_pct, wastage_enabled, effective_date, is_default)`
- `material_rates_v2(rate_book_id, rate_code, category, subtype, description, keywords, unit, unit_rate, gst_pct, wastage_pct, currency, PRIMARY KEY (rate_book_id, rate_code))`
- `material_rates_fts` (FTS5 virtual table indexing `rate_book_id`, `rate_code`, `category`, `subtype`, `description`, `keywords`, `unit`)

### Atomic Import Transaction Flow
1. Parse and validate **all** rows from CSV (`utf-8-sig`) or JSON into `list[RateImportRow]` in memory first. If any row fails Pydantic validation or has duplicate `rate_code` within the file, abort immediately before touching SQLite.
2. Open connection via `_connect(db_path)` (`PRAGMA foreign_keys = ON`, guaranteed `conn.close()`).
3. Execute `BEGIN IMMEDIATE`:
   - Confirm `rate_book_id` exists in `rate_books` (or insert metadata row when `--create-book` flags are supplied).
   - Check existing `rate_code` set for `rate_book_id`:
     - `insert_only`: raise rollback error if any code already exists.
     - `upsert`: insert new rows and update existing rows (`inserted` / `updated` counters tracked).
   - Delete stale FTS5 rows for `rate_book_id` and re-insert all `material_rates_v2` rows for that book (or run `INSERT INTO material_rates_fts(material_rates_fts) VALUES ('rebuild')` if external-content backed — verify exact DDL in `rates_db.py` during implementation).
   - Optionally bump `rate_books.version` (per resolved clarification) so `state_store.compute_cache_key()` invalidates stale cached BOQs automatically.
   - `COMMIT`; on any exception, `ROLLBACK` and re-raise with row diagnostics.

---

## 3. Telemetry & Fixture Data (`evals.py`, `sample_generator.py`)

### Extended Ground-Truth Entries (`samples/ground_truth.json`)
Add 3 new entries following the exact existing schema:
- `adv_13_nested_blocks.dxf`: nested apartment block with doors, windows, fixtures (2× rotated insertions).
- `adv_14_hatched_rooms.dxf`: hatched room slabs/floors (with island hole deduction), zero `A-ROOM` polylines.
- `adv_15_xref_paperspace.dxf`: valid modelspace studio + unresolved `XREF` warning + ignored `PAPERSPACE` duplicate geometry.

### FTS5 1,000-Item Benchmark Report Payload
```json
{
  "rate_book_id": "IN-CPWD-SYNTH-1000",
  "catalog_size": 1000,
  "queries_run": 100,
  "latency_p50_ms": 0.0,
  "latency_p95_ms": 0.0,
  "top3_recall": 0.0,
  "catalog_miss_fp_rate": 0.0,
  "passed": true
}
```

# Contracts: Deep Agent Trimming, Rate Importer CLI & DXF Hardening

**Feature ID:** `006-engine-hardening-scale`

---

## 1. CLI Contract — `rates_db.py import-rates`

```powershell
# Default bare invocation preserved (backward-compatible):
.\.venv\Scripts\python.exe rates_db.py

# Bulk import subcommand (CSV or JSON, atomic transaction):
.\.venv\Scripts\python.exe rates_db.py import-rates `
  --file data/cpwd_dsr_2026.csv `
  --rate-book-id IN-CPWD-2026 `
  --region India-CPWD `
  --tier standard `
  --gst-mode flat `
  --dry-run `
  --db-path rates.db
```

### Exit Codes
- `0`: Import committed cleanly; prints JSON summary matching `RateImportReport`.
- `2`: Schema/file validation error or SQLite constraint violation; transaction rolled back (`rates.db` untouched); failing row indices printed to `stderr`.

### Library API
```python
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
    db_path: str | Path | None = None,
) -> RateImportReport: ...
```

### Accepted Input Formats
- **CSV (`.csv`, `utf-8-sig`):** Header row with required columns `rate_code,category,subtype,description,unit,unit_rate` and optional `keywords,wastage_pct,gst_pct`.
- **JSON (`.json`, `utf-8-sig`):** Either a JSON array `[ { ... }, ... ]` or an object `{"rates": [ { ... }, ... ]}`.

---

## 2. Phase A Deep Agent Filter Contract (`boq_agent.py`)

- **Allowed outbound tool names during Phase A model call:**
  - `write_todos` (slim description `≤ 45` chars)
  - `batch_search_rate_catalog`
  - `lookup_rate_assembly`
- **Stripped from outbound model request (kept off LLM context):**
  - `ls`, `read_file`, `write_file`, `edit_file`, `delete`, `glob`, `grep`, `execute`, `task`, `lookup_material_rate`, `search_rate_catalog`, `list_rate_categories`
- **Budget invariant (12-element batch):**
  - Total serialized tool schemas + system prompt + user shortlist message `< 8,192` chars (**`< 2,048` approx tokens**, `< 50%` of `num_ctx=4096`) — guaranteeing `truncated=0` in Ollama logs.
  - Target live Ollama telemetry: **`truncated=0`** and **`agent_fallback_rate == 0.00%`** across all 20 cases (incl. `adv_12` and `adv_13`–`adv_15`).

---

## 3. DXF Intake Hardening Warning Codes (`intake_chain.py`)

All warnings are appended to `RawCADInventory.warnings` (existing `list[str]` field — zero breaking schema changes):

| Warning Prefix | Trigger | Behavior |
| :--- | :--- | :--- |
| `BLOCK_DEPTH_CAPPED:` | Nested `INSERT` depth exceeds `MAX_BLOCK_DEPTH` | Stop descending that branch; continue parsing remaining entities |
| `BLOCK_CYCLE_DETECTED:` | Block definition references an ancestor in active stack | Break cycle safely; continue parsing |
| `HATCH_ROOM_FALLBACK:` | Room areas derived from `HATCH` boundaries (no closed room polyline) | Emit `RM-001` (or room element) with hole/island deductions applied |
| `XREF_DETECTED:` / `XREF_UNRESOLVED:` | External reference block present (path missing locally) | Surface filename/block name without failing intake |
| `PAPERSPACE_IGNORED:` | Non-modelspace layouts contain drawing entities | Exclude strictly from quantities; record ignored count |
| `NON_UNIFORM_BLOCK_SCALE:` | `abs(abs(xscale) - abs(yscale)) > 1e-3` | Warning recorded; transform applied per resolved clarification |

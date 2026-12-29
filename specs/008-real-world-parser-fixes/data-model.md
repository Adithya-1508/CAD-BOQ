# Data Model Changes: Real-World CAD/PDF Parser Fixes & HITL Unit Overrides

**Feature ID:** `008-real-world-parser-fixes`  
**Milestone:** `M8`  
**Schema Policy:** Strictly additive optional fields and non-destructive SQLite table creation (zero changes to existing checkpoints or `material_rates_v2` baseline rows under recommended Option A2).

---

## 1. Pydantic v2 & TypedDict Additions (`schemas.py`)

### 1.1 `IntakeRequest`
| Field | Type | Default | Constraint | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `pdf_text_char_budget` | `int` | `8000` | `ge=1000, le=32000` | Replaces hard `2,500`-char PDF text cap (`07_bit_mesra_brickwork_2pages.pdf`: `5,055` chars) |

### 1.2 `HumanDecision`
| Field | Type | Default | Purpose |
| :--- | :--- | :--- | :--- |
| `allow_unit_override` | `bool` | `True` | Permits operator `override_items` to change an element's `unit`, `category`, or converted `quantity` strictly for `overridden_element_ids` |

### 1.3 `BOQWorkflowState` (`TypedDict, total=False`)
| Key | Type | Purpose |
| :--- | :--- | :--- |
| `overridden_element_ids` | `list[str]` | Element IDs explicitly modified during `HumanDecision(action="override_items")` so `validator.py` scopes override relaxation strictly to those elements |

---

## 2. Provisional Allowance Table (`rates_db.py` — Option A2 Locked, `C3`)

Isolated from `material_rates_v2` and `material_rates_fts` so `IN-BASE-2026` remains at exactly `27` baseline rows and LLM rate retrieval never auto-assigns provisional lump sums:

```sql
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
);
```

### Seeded Rows
| `rate_code` | `category` | `subtype` | `unit` | `unit_rate` (INR) | `description` |
| :--- | :--- | :--- | :---: | ---: | :--- |
| `PROV-MISC-NOS` | `other` | `provisional_allowance_nos` | `nos` | `1500.00` | Provisional allowance per item (operator-verified count) |
| `PROV-MISC-M` | `other` | `provisional_allowance_m` | `m` | `450.00` | Provisional allowance per running metre |
| `PROV-MISC-M2` | `other` | `provisional_allowance_m2` | `m2` | `650.00` | Provisional allowance per square metre |
| `PROV-MISC-M3` | `other` | `provisional_allowance_m3` | `m3` | `4500.00` | Provisional allowance per cubic metre |

*(Note: `OTHER-MISC` (`ls`, `₹5,000.00`) remains in `material_rates_v2` unchanged for full backward compatibility.)*

---

## 3. Standalone OCR Subprocess JSON Contract (`ocr_worker.py`)

### Input (`stdin`, UTF-8 JSON)
```json
{
  "images": ["C:\\...\\page_1.png"],
  "tile_enabled": true,
  "max_dim": 2400,
  "grid": 2,
  "overlap_frac": 0.15,
  "lang": "en",
  "ocr_version": "PP-OCRv4"
}
```

### Output (`stdout`, UTF-8 JSON — diagnostics written strictly to `stderr`)
```json
{
  "lines": ["Brickwork Plan - Ground Floor", "SCALE 1:100"],
  "warnings": []
}
```

---

## 4. Structured Intake & Overlay Warning Codes

| Prefix | Emitter | Meaning |
| :--- | :--- | :--- |
| `OCR_SUBPROCESS_CRASHED` | `intake_chain.py` | Child `ocr_worker.py` exited non-zero (e.g., native PaddlePaddle C++ abort) or emitted invalid JSON |
| `OCR_SUBPROCESS_TIMEOUT` | `intake_chain.py` | Child `ocr_worker.py` exceeded `OCR_SUBPROCESS_TIMEOUT_SEC` (`90s`) and was terminated |
| `NO_ARCHITECTURAL_ELEMENTS` | `intake_chain.py` | DXF yielded `0` billable elements (cover/title-block sheet); LLM intake skipped |
| `NO_ELEMENTS_REVIEW` | `validator.py` | Non-retryable HITL escalation for empty DXF inventory (`C4` locked) |
| `BLOCK_ENTITY_BUDGET_CAPPED` | `intake_chain.py` | Nested `INSERT` expansion hit `MAX_EXPANDED_ENTITIES=5000` |
| `ELEMENT_COUNT_CAPPED` | `intake_chain.py` | Extracted element list hit `MAX_EXTRACTED_ELEMENTS=250` |
| `DOUBLE_LINE_WALLS_MERGED` | `intake_chain.py` | Parallel double-line wall pair(s) collapsed to single centerline segment(s) |
| `SCALE_DIM_OUTLIERS_IGNORED` | `intake_chain.py` | Outlier `DIMENSION` ratio(s) discarded under `>= 60%` median consensus |
| `ROOM_AREA_FROM_IDEN_TEXT` | `intake_chain.py` | Room area(s) derived from `A-AREA-IDEN` text annotations when closed room polylines/hatches absent |
| `SVG_SIMPLIFIED` | `overlay_renderer.py` | DXF SVG overlay simplified (Stage 1/2/3) to enforce `<= 122,880 bytes` |

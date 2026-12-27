# Data Model: Context-Scale Resilience & Deterministic Pricing

**Feature ID:** `001-context-scale-resilience`

---

## 1. Pydantic v2 Schema Additions / Diffs (`schemas.py`)

All models retain `model_config = ConfigDict(extra="forbid")` unless an explicit alias rule is noted.

### New Models

```python
class BOQLineSelection(BaseModel):
    """Mapping-only output emitted by qwen2.5:3b (ZERO arithmetic fields)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    element_id: str = Field(..., alias="cad_element_id", description="Matches ExtractedElement.element_id")
    rate_code: str = Field(..., validation_alias=AliasChoices("rate_code", "rate_id"))
    quantity: float = Field(..., gt=0)
    unit: UnitType
    notes: str = Field(default="")
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    unresolved: bool = Field(
        default=False,
        description="Set True when no credible catalog rate matches; triggers CATALOG_MISS_REVIEW HITL.",
    )


class BOQSelectionDraft(BaseModel):
    """Batch of mapping selections returned by a single partition or diff-only repair pass."""

    model_config = ConfigDict(extra="forbid")

    partition_id: str = Field(default="P-001")
    selections: list[BOQLineSelection] = Field(default_factory=list)
    assumptions: list[str] = Field(default_factory=list)


class BOQPartition(BaseModel):
    """Deterministic trade/zone slice of RawCADInventory sized for num_ctx=4096."""

    model_config = ConfigDict(extra="forbid")

    partition_id: str
    trade: ElementCategory | Literal["mixed"]
    zone: str = Field(default="DEFAULT")
    element_ids: list[str] = Field(default_factory=list)
    element_count: int = Field(..., ge=0)


class RateBookMeta(BaseModel):
    """Versioned regional/tiered rate book header."""

    model_config = ConfigDict(extra="forbid")

    rate_book_id: str
    region: str
    tier: Literal["economy", "standard", "premium"]
    version: str
    currency: str = "INR"
    gst_mode: Literal["flat", "category_slab"] = "flat"
    default_gst_pct: float = Field(default=18.0, ge=0.0, le=28.0)
    wastage_enabled: bool = False
    effective_date: str
    is_default: bool = False


class RateAssemblyMember(BaseModel):
    """Child material/finish component inside a composite construction assembly."""

    model_config = ConfigDict(extra="forbid")

    assembly_code: str
    child_rate_code: str
    qty_multiplier: float = Field(..., gt=0, description="e.g., 2.0 for two-face plaster on 1 m2 wall")
    unit_override: UnitType | None = None
    notes: str = ""
```

### Additive Field Diffs on Existing Models

| Existing Model | Added Optional Fields (Backward-Compatible Defaults) |
| :--- | :--- |
| `ExtractedElement` | `zone: str = "DEFAULT"`, `assembly_hint: str \| None = None` |
| `BOQLineItem` | `wastage_pct: float = 0.0`, `wastage_qty: float = 0.0`, `gst_pct: float = 18.0`, `gst_amount: float = 0.0`, `parent_element_id: str \| None = None`, `assembly_code: str \| None = None`, `rate_book_id: str = "IN-BASE-2026"`, `zone: str = "DEFAULT"` |
| `BOQEstimate` | `rate_book_id: str = "IN-BASE-2026"`, `gst_mode: Literal["flat", "category_slab"] = "flat"`, `wastage_enabled: bool = False`, `assemblies_expanded: bool = False`, `partition_count: int = 1` |
| `GenerateBOQRequest` | `rate_book_id: str = "IN-BASE-2026"`, `expand_assemblies: bool = False`, `enable_wastage: bool = False`, `partition_max_items: int = Field(default=12, ge=1, le=25)` |
| `BOQWorkflowState` | `rate_book_id: str`, `expand_assemblies: bool`, `enable_wastage: bool`, `partition_max_items: int`, `partitions: list[dict[str, Any]]`, `repair_target_item_nos: list[int]`, `unresolved_elements: list[str]`, `catalog_miss_hints: dict[str, list[dict[str, Any]]]`, `selection_draft: dict[str, Any]` |

---

## 2. SQLite DDL & Migration Strategy (`rates.db`, SQLite 3.42.0 + FTS5)

### Schema Version Table

```sql
CREATE TABLE IF NOT EXISTS schema_migrations (
    version    TEXT PRIMARY KEY,
    applied_at TEXT NOT NULL
);
```

### New / Upgraded Tables (`migration: 001_fts5_assemblies_ratebooks`)

```sql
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
);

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
);

-- Legacy compatibility view/table strategy:
-- During migration, existing rows from `material_rates` are copied into `material_rates_v2`
-- with rate_book_id='IN-BASE-2026', gst_pct=18.0, wastage_pct=0.0.
-- `material_rates` table is kept synced for IN-BASE-2026 or exposed as a read-only compatibility VIEW
-- so any external SQLite reader querying `SELECT * FROM material_rates` continues working.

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
);

-- Sync triggers
CREATE TRIGGER IF NOT EXISTS mr_v2_ai AFTER INSERT ON material_rates_v2 BEGIN
    INSERT INTO material_rates_fts(rowid, rate_book_id, rate_code, category, subtype, description, keywords)
    VALUES (new.rowid, new.rate_book_id, new.rate_code, new.category, new.subtype, new.description, new.keywords);
END;

CREATE TRIGGER IF NOT EXISTS mr_v2_ad AFTER DELETE ON material_rates_v2 BEGIN
    INSERT INTO material_rates_fts(material_rates_fts, rowid, rate_book_id, rate_code, category, subtype, description, keywords)
    VALUES ('delete', old.rowid, old.rate_book_id, old.rate_code, old.category, old.subtype, old.description, old.keywords);
END;

CREATE TRIGGER IF NOT EXISTS mr_v2_au AFTER UPDATE ON material_rates_v2 BEGIN
    INSERT INTO material_rates_fts(material_rates_fts, rowid, rate_book_id, rate_code, category, subtype, description, keywords)
    VALUES ('delete', old.rowid, old.rate_book_id, old.rate_code, old.category, old.subtype, old.description, old.keywords);
    INSERT INTO material_rates_fts(rowid, rate_book_id, rate_code, category, subtype, description, keywords)
    VALUES (new.rowid, new.rate_book_id, new.rate_code, new.category, new.subtype, new.description, new.keywords);
END;

CREATE TABLE IF NOT EXISTS rate_assemblies (
    assembly_code TEXT NOT NULL,
    rate_book_id  TEXT NOT NULL REFERENCES rate_books(rate_book_id),
    category      TEXT NOT NULL,
    subtype       TEXT NOT NULL,
    description   TEXT NOT NULL,
    base_unit     TEXT NOT NULL,
    PRIMARY KEY (rate_book_id, assembly_code)
);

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
);
```

### Seed Composite Assembly Example (`IN-BASE-2026`)

| `assembly_code` | `subtype` | Child `rate_code` | `qty_multiplier` | Purpose |
| :--- | :--- | :--- | :--- | :--- |
| `ASM-WALL-BRK-115` | `115mm_brick_wall` | `WALL-BLK-150` *(or new `WALL-BRK-115`)* | `1.0` | Half-brick masonry core |
| `ASM-WALL-BRK-115` | `115mm_brick_wall` | `PLS-INT-12MM` *(new seed rate)* | `2.0` | 12mm cement plaster (both faces) |
| `ASM-WALL-BRK-115` | `115mm_brick_wall` | `PNT-INT-EMUL` | `2.0` | Primer + putty + 2 coats emulsion (both faces) |

> **Migration Safety:** Adding new seed rows (`WALL-BRK-115`, `PLS-INT-12MM`) does NOT alter any of the 25 existing `IN-BASE-2026` rates, preserving `0.00%` error on `case_01_studio.dxf` and `case_02_2bhk.dxf`.

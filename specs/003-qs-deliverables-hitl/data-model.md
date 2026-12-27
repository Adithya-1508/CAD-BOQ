# Data Model: QS Deliverables, Traceability Overlays & Persistent HITL Learning

**Feature ID:** `003-qs-deliverables-hitl`

---

## 1. Pydantic v2 Schema Additions / Diffs (`schemas.py`)

### New Models

```python
class LayerAlias(BaseModel):
    """Firm-specific CAD layer-to-trade mapping learned via HITL review."""

    model_config = ConfigDict(extra="forbid")

    layer_pattern: str = Field(..., description="Exact layer name (case-insensitive) or glob, e.g., ARCH_MASONRY_*")
    category: ElementCategory
    subtype: str
    default_rate_code: str | None = None
    client_id: str = Field(default="default")
    notes: str = ""


class CorrectionEntry(BaseModel):
    """Audit record persisted whenever a human overrides BOQ items via /resume-boq."""

    model_config = ConfigDict(extra="forbid")

    correction_id: str
    thread_id: str
    element_id: str
    original_rate_code: str | None = None
    corrected_rate_code: str
    original_unit: UnitType | None = None
    corrected_unit: UnitType
    reviewer: str
    notes: str = ""
    created_at: str
```

### Additive Field Diffs on Existing Models

| Existing Model | Added Optional Fields |
| :--- | :--- |
| `HumanDecision` | `layer_aliases: list[LayerAlias] = Field(default_factory=list)` |
| `GenerateBOQRequest` | `force_refresh: bool = False`, `client_id: str = "default"` |
| `BOQWorkflowState` | `cache_hit: bool`, `file_sha256: str`, `overlay_artifacts: dict[str, str]` |

---

## 2. SQLite DDL (`boq_state.db`, WAL Mode)

Keeping `boq_state.db` separate from `rates.db` (catalog) and `checkpoints.db` (LangGraph `SqliteSaver`) prevents write-lock contention.

```sql
PRAGMA journal_mode=WAL;
PRAGMA busy_timeout=5000;

CREATE TABLE IF NOT EXISTS jobs (
    job_id       TEXT PRIMARY KEY,
    thread_id    TEXT NOT NULL,
    status       TEXT NOT NULL CHECK (status IN ('queued', 'running', 'interrupted', 'completed', 'failed')),
    file_path    TEXT NOT NULL,
    file_sha256  TEXT,
    rate_book_id TEXT NOT NULL DEFAULT 'IN-BASE-2026',
    cache_hit    INTEGER NOT NULL DEFAULT 0,
    next_nodes   TEXT NOT NULL DEFAULT '[]',   -- JSON array
    error        TEXT,
    artifacts    TEXT NOT NULL DEFAULT '{}',   -- JSON dict
    created_at   REAL NOT NULL,
    started_at   REAL,
    finished_at  REAL
);
CREATE INDEX IF NOT EXISTS idx_jobs_thread ON jobs(thread_id);

CREATE TABLE IF NOT EXISTS run_cache (
    cache_key         TEXT PRIMARY KEY,        -- SHA-256 of (file_bytes + rate_book_id + rate_book_version + flags + alias_rev)
    file_sha256       TEXT NOT NULL,
    rate_book_id      TEXT NOT NULL,
    rate_book_version TEXT NOT NULL,
    alias_revision    INTEGER NOT NULL DEFAULT 0,
    thread_id         TEXT NOT NULL,
    boq_json_path     TEXT NOT NULL,
    artifacts_json    TEXT NOT NULL,
    created_at        TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS corrections (
    correction_id       TEXT PRIMARY KEY,
    client_id           TEXT NOT NULL DEFAULT 'default',
    thread_id           TEXT NOT NULL,
    element_id          TEXT NOT NULL,
    original_rate_code  TEXT,
    corrected_rate_code TEXT NOT NULL,
    original_unit       TEXT,
    corrected_unit      TEXT NOT NULL,
    reviewer            TEXT NOT NULL,
    notes               TEXT NOT NULL DEFAULT '',
    created_at          TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_corrections_element ON corrections(client_id, element_id);

CREATE TABLE IF NOT EXISTS layer_aliases (
    alias_id          INTEGER PRIMARY KEY AUTOINCREMENT,
    client_id         TEXT NOT NULL DEFAULT 'default',
    layer_pattern     TEXT NOT NULL,
    category          TEXT NOT NULL,
    subtype           TEXT NOT NULL,
    default_rate_code TEXT,
    reviewer          TEXT NOT NULL,
    notes             TEXT NOT NULL DEFAULT '',
    active            INTEGER NOT NULL DEFAULT 1,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_aliases_active ON layer_aliases(client_id, active, layer_pattern);

CREATE TABLE IF NOT EXISTS meta_counters (
    key   TEXT PRIMARY KEY,
    value INTEGER NOT NULL
);
INSERT OR IGNORE INTO meta_counters(key, value) VALUES ('alias_revision', 0);
```

## 3. Excel Workbook Schema (4 Tabs, `openpyxl`)

1. **`Executive Summary`**: Project metadata, `rate_book_id`, `file_sha256`, editable Contingency `%` (`B8`), GST `%` (`B9`), formula-linked Subtotal / Contingency / GST / Grand Total (`₹#,##0.00`), trade breakdown table using `=SUMIF(...)`.
2. **`Detailed BOQ`**: Columns `Item No | Element ID | Rate Code | Description | Category | Unit | Qty | Wastage % | Billable Qty | Unit Rate (INR) | Total (INR) | Notes`; live Excel formulas `=G2*(1+H2)` and `=I2*J2`, footer `=SUM(K2:K{n+1})`.
3. **`Assumptions & Deductions`**: `gross_area_m2`, `opening_deduction_m2`, `net_area_m2`, `scale_source`, `candidate_scale_ratios`, `firm_aliases_applied`, warnings.
4. **`Audit Trail`**: Validation checks & severities, retry count, Deep Agent `write_todos`, human decision record, timestamped `execution_log`.

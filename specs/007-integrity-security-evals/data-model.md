# Data Model Changes: Costing Integrity, Security & Honest Evals

**Feature ID:** `007-integrity-security-evals`  
**Milestone:** `M7`  
**Schema Version:** Additive backward-compatible extensions + stricter numeric/domain validation (zero destructive SQLite migrations)

---

## 1. Pydantic v2 Schema Tightening (`schemas.py`)

### 1.1 `ExtractedElement`
| Field | Current | Feature `007` Constraint |
| :--- | :--- | :--- |
| `quantity` | `float = Field(..., gt=0)` | `Field(..., gt=0, allow_inf_nan=False)` |
| `confidence` | `float = Field(default=0.85, ge=0.0, le=1.0)` | add `allow_inf_nan=False` |
| `gross_area_m2` | `float \| None = None` | `Field(default=None, ge=0.0, allow_inf_nan=False)` |
| `opening_deduction_m2` | `float = 0.0` | `Field(default=0.0, ge=0.0, allow_inf_nan=False)` |
| `net_area_m2` | `float \| None = None` | `Field(default=None, ge=0.0, allow_inf_nan=False)` |
| `width_m`, `height_m` | `float \| None = None` | `Field(default=None, gt=0.0, allow_inf_nan=False)` |
| Cross-field validator | *(none)* | If `gross_area_m2 is not None and net_area_m2 is not None and net_area_m2 > gross_area_m2 + 1e-6`: raise `ValueError` |

### 1.2 `RawCADInventory`
| Field / Validator | Current | Feature `007` Constraint |
| :--- | :--- | :--- |
| `scale_factor_to_m` | `Field(default=1.0, gt=0)` | add `allow_inf_nan=False` |
| `elements` uniqueness | *(none)* | Reject duplicate `element_id` values *(confirm duplicate-dedup test uses `model_construct` or adjust per `plan.md` Risk #5)* |

### 1.3 `BOQLineItem` & `BOQEstimate`
- All `float` fields gain `allow_inf_nan=False` (non-negative `ge=0.0`, `quantity > 0.0`, `wastage_pct ∈ [0, 50]`, `gst_pct ∈ [0, 28]`, `contingency_pct ∈ [0, 30]`, `tax_pct ∈ [0, 30]`).
- `BOQEstimate`: reject duplicate `item_no` values across `items`.
- `BOQLineItem.round_numeric_fields`: continues NOT auto-recomputing `total_price` (preserves validator math detection).

### 1.4 `HumanDecision`
- New `@model_validator(mode="after")`:
  - If `action == "override_items"` and `override_boq is None`: raise `ValueError("override_boq is required when action='override_items'.")`.

### 1.5 `BOQWorkflowState`
- `final_status`: `Literal["pending", "approved", "approved_with_override", "rejected", "failed"]` (`C2` locked).

---

## 2. Persistent Cache Key Schema (`state_store.py`)

**Zero SQLite table DDL changes required** — `run_cache.cache_key` is already an opaque SHA-256 `TEXT PRIMARY KEY`.

```json
{
  "alias_revision": 0,
  "client_id": "default",
  "code_version": "007.1",
  "currency": "INR",
  "enable_wastage": false,
  "expand_assemblies": false,
  "file_sha256": "<sha256>",
  "model_name": "qwen2.5:3b",
  "overlay_version": "2",
  "project_name": "Studio Floor Plan",
  "rate_book_id": "IN-BASE-2026",
  "rate_book_version": "1.0.0",
  "run_vision": true,
  "skip_llm_audit": false
}
```
Hashed canonically with `json.dumps(..., sort_keys=True, separators=(",", ":"))` → SHA-256 hex digest.

---

## 3. Evaluation Summary Additions (`evals.py`)

Additive fields on `EvalSummaryReport` (defaults preserve JSON deserialization of older `eval_reports/*.json` files):

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `vram_source` | `Literal["compute", "device_fallback", "unavailable"]` | `"unavailable"` | Identifies whether `overall_vram_peak_mb` came from non-zero compute PIDs, WDDM device fallback, or CPU-only mode |
| `overall_steady_vram_mb` | `int \| None` | `None` | Max steady-state VRAM baseline across cases |
| `headline_vector_count` | `int` | `0` | Count of clean non-HITL, non-alias-assisted vector cases powering headline F1/rate gates |
| `hitl_summary` | `dict[str, float]` | `{}` | Isolated metrics for `expects_hitl_interrupt=True` fixtures (`adv_04`, `adv_11`, etc.) |
| `alias_assisted_summary` | `dict[str, float]` | `{}` | Isolated metrics for fixtures pre-loading `suggested_aliases` (e.g., `adv_06_nonstandard_layers.dxf`) |

`EvalCaseReport` adds:
- `is_hitl_case: bool = False`
- `is_alias_assisted: bool = False`
- `vram_source: Literal["compute", "device_fallback", "unavailable"] = "unavailable"`

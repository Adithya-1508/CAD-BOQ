# Data Model: Adversarial Evaluations & Telemetry

**Feature ID:** `004-adversarial-evals-telemetry`

---

## 1. Ground-Truth Manifest Extensions (`samples/ground_truth.json`)

Additive fields on each case entry (existing `case_01`–`case_05` entries remain 100% compatible):

| Field | Type | Default | Description |
| :--- | :--- | :--- | :--- |
| `suite` | `"baseline" \| "adversarial"` | `"baseline"` | Enables `--subset` filtering |
| `modality` | `"vector" \| "raster" \| "mixed"` | `"vector"` | Drives vector vs. raster latency segmentation |
| `tags` | `list[str]` | `[]` | e.g., `["imperial", "scale_mismatch", "catalog_miss"]` |
| `expects_hitl_interrupt` | `bool` | `false` | True for unscaled, conflicting-scale, and out-of-catalog cases |
| `expected_hitl_codes` | `list[str]` | `[]` | e.g., `["SCALE_UNKNOWN_REVIEW"]`, `["CATALOG_MISS_REVIEW"]` |
| `expected_max_retries` | `int` | `2` | `0` for non-retryable fail-fast HITL cases |
| `expected_min_elements` | `int \| None` | `None` | Used for `adv_12_large_120_elements.dxf` |

## 2. Evaluation Report Schema (`eval_reports/eval_<timestamp>.json`)

```python
class EvalCaseReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_name: str
    suite: Literal["baseline", "adversarial"]
    modality: Literal["vector", "raster", "mixed"]
    status: str
    retry_count: int
    first_pass_validator_ok: bool
    agent_fallback_used: bool = False
    hitl_codes: list[str] = Field(default_factory=list)
    latency_sec: float
    vram_steady_mb: int | None = None
    vram_peak_mb: int | None = None
    vram_budget_ok: bool | None = None
    scores: dict[str, float] = Field(default_factory=dict)
    # Keys: schema_validity, math_accuracy, line_item_precision, line_item_recall,
    #       line_item_f1, rate_mapping_accuracy, total_mape_score,
    #       hitl_escalation_accuracy, retry_efficiency


class EvalSummaryReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: str
    model: str
    rate_book_id: str
    subset: str
    mode: Literal["offline_deterministic", "live_llm", "offline_live_llm"] = "live_llm"
    steady_vram_mb_limit: int = 2200
    max_vram_mb: int = 2300
    total_cases: int
    overall_vram_peak_mb: int | None
    all_vram_within_budget: bool | None
    agent_fallback_rate: float = 0.0
    go_no_go_checks: dict[str, bool] = Field(default_factory=dict)
    aggregate_scores: dict[str, float]
    latency_by_modality: dict[str, dict[str, float]]  # {"vector": {"p50": ..., "p95": ..., "max": ...}, "raster": ...}
    cases: list[EvalCaseReport]
```

## 3. Database Impact
- **No schema changes** to `rates.db`, `checkpoints.db`, or `boq_state.db`.

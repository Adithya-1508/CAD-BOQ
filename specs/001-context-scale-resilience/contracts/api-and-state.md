# API & LangGraph State Contracts — Feature `001-context-scale-resilience`

## 1. Modified FastAPI Route: `POST /generate-boq`

**Request Body Additions (`GenerateBOQRequest` — all optional, backward-compatible):**

```json
{
  "file_path": "samples/case_02_2bhk.dxf",
  "project_name": "2BHK Estimate",
  "currency": "INR",
  "rate_book_id": "IN-BASE-2026",
  "expand_assemblies": false,
  "enable_wastage": false,
  "partition_max_items": 12,
  "run_vision": false,
  "force_math_fault_once": false,
  "skip_llm_audit": false,
  "wait": true
}
```

**Error Response (Unknown `rate_book_id`):**
- `HTTP 400 Bad Request`: `{"detail": "Unknown rate_book_id 'IN-UNKNOWN'. Available: ['IN-BASE-2026', ...]"}`

**Response Additions (`_format_job_response`):**
- `boq_draft.rate_book_id`: active rate book ID
- `boq_draft.partition_count`: integer number of sequential batches executed
- `boq_draft.assemblies_expanded`: boolean
- `unresolved_elements`: list of `element_id`s escalated via `CATALOG_MISS_REVIEW`
- `catalog_miss_hints`: mapping of unresolved `element_id` → top candidate rows (if any) for HITL reviewer inspection

## 2. New FastAPI Read Route: `GET /rate-books`

Returns all configured regional/tiered rate books from `rates.db`:

```json
{
  "default_rate_book_id": "IN-BASE-2026",
  "rate_books": [
    {
      "rate_book_id": "IN-BASE-2026",
      "region": "India-Baseline",
      "tier": "standard",
      "version": "1.0.0",
      "currency": "INR",
      "gst_mode": "flat",
      "default_gst_pct": 18.0,
      "wastage_enabled": false,
      "effective_date": "2026-01-01",
      "is_default": true
    },
    {
      "rate_book_id": "IN-BLR-STD-2026",
      "region": "Bengaluru",
      "tier": "standard",
      "version": "1.0.0",
      "currency": "INR",
      "gst_mode": "flat",
      "default_gst_pct": 18.0,
      "wastage_enabled": false,
      "effective_date": "2026-01-01",
      "is_default": false
    },
    {
      "rate_book_id": "IN-MUM-PREM-2026",
      "region": "Mumbai",
      "tier": "premium",
      "version": "1.0.0",
      "currency": "INR",
      "gst_mode": "category_slab",
      "default_gst_pct": 18.0,
      "wastage_enabled": true,
      "effective_date": "2026-01-01",
      "is_default": false
    }
  ]
}
```

## 3. LangGraph State Key Contract (`BOQWorkflowState`)

| Key | Producer | Consumer(s) | Notes |
| :--- | :--- | :--- | :--- |
| `rate_book_id` | Caller / default `"IN-BASE-2026"` | `boq_estimator_node`, `validator_node`, `finalize_node` | Immutable per thread |
| `expand_assemblies` | Caller / default `False` | `boq_estimator_node` | Opt-in composite expansion |
| `enable_wastage` | Caller / default `False` | `boq_estimator_node`, `validator_node` | Opt-in wastage math |
| `partition_max_items` | Caller / default `12` | `boq_estimator_node` | Bounds batch size for `num_ctx=4096` |
| `partitions` | `boq_estimator_node` | Observability / LangSmith / `/jobs/{id}` | Serialized `list[BOQPartition]` |
| `repair_target_item_nos` | `validator_node` | `boq_estimator_node` | Diff-only subset indices for retry |
| `unresolved_elements` | `boq_estimator_node` | `validator_node` → `CATALOG_MISS_REVIEW` | Non-retryable HITL trigger |
| `catalog_miss_hints` | `boq_estimator_node` | HITL operator UI / `/jobs/{id}` | Closest candidate rate hints per unresolved element |
| `selection_draft` | `boq_estimator_node` | Audit / debug trace | Mapping-only LLM selections before Python costing |

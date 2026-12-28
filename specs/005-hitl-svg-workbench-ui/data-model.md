# Data Model: HITL SVG Workbench UI

**Feature ID:** `005-hitl-svg-workbench-ui`

---

## 1. Additive `boq_state.db` Migration (`jobs` table)

Existing `jobs` table rows are preserved in place. `_init_schema()` checks `PRAGMA table_info(jobs)` and runs idempotent `ALTER TABLE` statements if columns are absent:

```sql
ALTER TABLE jobs ADD COLUMN project_name TEXT NOT NULL DEFAULT '';
ALTER TABLE jobs ADD COLUMN grand_total REAL;
```

## 2. Derived API Summary Fields (`GET /jobs?limit=25`)

| Field | Type | Source |
| :--- | :--- | :--- |
| `job_id` | `str` | `jobs.job_id` |
| `thread_id` | `str` | `jobs.thread_id` |
| `client_id` | `str` | `jobs.client_id` |
| `project_name` | `str` | `jobs.project_name` |
| `filename` | `str` | `Path(jobs.file_path).name` |
| `status` | `str` | `queued \| running \| interrupted \| completed \| failed` |
| `rate_book_id` | `str` | `jobs.rate_book_id` |
| `grand_total` | `float \| None` | `jobs.grand_total` |
| `cache_hit` | `bool` | `bool(jobs.cache_hit)` |
| `created_at` | `float` | `jobs.created_at` (Unix epoch seconds) |

## 3. SVG Tag Semantics (`overlay_renderer.py`)

Each rendered callout badge is wrapped in:
```xml
<g class="boq-tag" data-item-no="1" data-boq-tag="BOQ-001" data-category="wall" style="cursor:pointer">
  ...
</g>
```
Allows deterministic bidirectional cross-highlighting and trade filtering in `svg_viewer.js` while keeping the SVG 100% valid standalone XML.

## 4. Database Impact
- No changes to `rates.db` or `checkpoints.db`.
- Additive-only columns on `boq_state.db` `jobs` table.

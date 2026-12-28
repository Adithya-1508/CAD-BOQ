# Workbench API Contracts — Feature `005-hitl-svg-workbench-ui`

## 1. Static UI Mount & Root Redirect
- `GET /` → `307 Temporary Redirect` to `/ui`
- `GET /ui` → `200 text/html` (`static/index.html`)
- `GET /ui/{asset}` → `200` (`styles.css`, `app.js`, `svg_viewer.js`, `hitl_drawer.js`)

## 2. Recent Jobs List
- `GET /jobs?limit=25` (`1 <= limit <= 100`)
- Response `200`:
```json
{
  "jobs": [
    {
      "job_id": "a1b2c3d4e5f6",
      "thread_id": "boq-0123456789",
      "client_id": "default",
      "project_name": "Studio Plan",
      "filename": "case_01_studio.dxf",
      "status": "completed",
      "rate_book_id": "IN-BASE-2026",
      "grand_total": 179754.12,
      "cache_hit": false,
      "created_at": 1798470000.0
    }
  ]
}
```

## 3. Safe Artifact Download by Job ID
- `GET /jobs/{job_id}/artifacts/{kind}`
- `kind`: strictly `Literal["xlsx", "csv", "json", "svg"]` (invalid values return `422`).
- Path resolution: reads persisted artifact path from `gpu_guard.jobs[job_id]` or `boq_state.db` `jobs.artifacts` (never accepts query-param paths). Ensures `candidate.resolve().is_relative_to(outputs_dir.resolve())`; returns `400` if traversal detected, `404` if job or artifact does not exist yet.
- `svg` is served both while `status == "interrupted"` and after approval.
- Media types: `image/svg+xml`, `application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, `text/csv`, `application/json`.

## 4. Live FTS5 Rate Search
- `GET /rates/search?q=&rate_book_id=IN-BASE-2026&category=&unit=&limit=8` (`1 <= limit <= 25`)
- Returns `400` if `rate_book_id` is unknown.
- Empty `q` returns top `limit` entries from `rate_book_id` (filtered by `category`/`unit` if supplied).
- Non-empty `q` executes `rates_db.search_rate_catalog_fts(..., min_relevance=0.0)` strictly on CPU SQLite.
- Response `200`: `{"rate_book_id": "...", "query": "...", "results": [...]}`.

## 5. Firm Layer Aliases (UI Convenience Aliases)
- `GET /aliases?client_id=default` → `{"client_id": "default", "alias_revision": 3, "aliases": [...]}`
- `DELETE /aliases/{alias_id}` → `{"alias_id": 1, "deactivated": true, "alias_revision": 4}` (`404` if not found/already inactive). Atomically increments `alias_revision`, invalidating stale SHA-256 cache entries.
- Existing `/layer-aliases` endpoints remain unchanged.

## 6. Backward-Compatible Additive Enhancements
- `POST /generate-boq/upload` adds optional `client_id: str = Form("default")`.
- `GET /jobs/{job_id}` adds `project_name`, `client_id`, `grand_total`, and `raw_inventory` (plus falls back cleanly to SQLite checkpoint when needed for paused threads).

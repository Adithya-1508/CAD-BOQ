# Deliverables, Caching & HITL Feedback Contracts — Feature `003-qs-deliverables-hitl`

## 1. Modified Route: `POST /generate-boq`
- **New Optional Request Fields:** `force_refresh: bool = false`, `export_png_overlay: bool = true`.
- **New Response Fields:**
  - `cache_hit: bool` (`true` when served directly from `run_cache` with zero GPU inference)
  - `file_sha256: str`
  - `output_artifacts`: `{"json": "...", "csv": "...", "xlsx": "...", "svg": "...", "png": "..."}`

## 2. Modified Route: `POST /resume-boq`
Accepts optional `decision.layer_aliases` list alongside `override_boq`:
```json
{
  "thread_id": "boq-09592689fb",
  "decision": {
    "action": "override_items",
    "reviewer": "sr-qs-lead",
    "notes": "Mapped firm layer ARCH_MASONRY_INT to brick_wall_200mm.",
    "override_boq": { "...": "..." },
    "layer_aliases": [
      {
        "layer_pattern": "ARCH_MASONRY_INT",
        "category": "wall",
        "subtype": "brick_wall_200mm",
        "default_rate_code": "WALL-BRK-200",
        "notes": "Standard residential project template"
      }
    ]
  },
  "wait": true
}
```
Side effects on resume: persists item diffs into `corrections`, inserts aliases into `layer_aliases`, increments `meta_counters.alias_revision`.

## 3. New Route: `GET /artifacts/{thread_id}/{kind}`
- `kind`: `json | csv | xlsx | svg | png`
- Returns `FileResponse` with appropriate `media_type` (`application/vnd.openxmlformats-officedocument.spreadsheetml.sheet`, `image/svg+xml`, `image/png`, `text/csv`, `application/json`).
- Security: validates `thread_id` pattern (`^[a-zA-Z0-9_-]+$`) and verifies target file stays inside `OUTPUTS_DIR`. Returns `HTTP 404` if missing, `HTTP 400` on invalid `kind` / traversal attempt.

## 4. New Routes: Firm Corrections & Layer Aliases
- `GET /corrections?limit=50` → returns recent `CorrectionEntry` records.
- `GET /layer-aliases` → returns active `LayerAlias` rows + current `alias_revision`.
- `POST /layer-aliases` → inserts/activates a `LayerAlias` and bumps `alias_revision`.
- `DELETE /layer-aliases/{alias_id}` → soft-deactivates (`active=0`) and bumps `alias_revision`.

## 5. LangGraph State Key Additions (`BOQWorkflowState`)
- `cache_hit: bool`
- `file_sha256: str`
- `overlay_artifacts: dict[str, str]`

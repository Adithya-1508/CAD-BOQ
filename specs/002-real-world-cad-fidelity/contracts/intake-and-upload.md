# Intake & Upload Contracts — Feature `002-real-world-cad-fidelity`

## 1. Modified Route: `POST /generate-boq/upload`
- **Accepted Extensions:** `.dxf`, `.pdf`, **`.dwg`**
- **Error Responses:**
  - `HTTP 400`: unsupported extension (`"Only .dxf, .dwg, and .pdf blueprints are supported."`)
  - `HTTP 422` (`DWG_CONVERTER_MISSING`):
    ```json
    {
      "error_code": "DWG_CONVERTER_MISSING",
      "detail": "No .dwg converter binary found (checked DWG_CONVERTER_PATH, ODAFileConverter, LibreCAD).",
      "install_hint": "Install ODA File Converter or LibreCAD CLI and set DWG_CONVERTER_PATH in .env."
    }
    ```
  - `HTTP 422` (`DWG_CONVERSION_FAILED`): subprocess non-zero exit or timeout (`30s`).

## 2. Modified LangServe Route: `/parse/invoke` (`IntakeRequest` → `RawCADInventory`)
- Input adds optional `snap_tolerance_mm` (`3.0`), `deduct_openings_from_walls` (`false`), `ocr_tile_dpi` (`250`).
- Output (`RawCADInventory`) adds:
  - `scale_verified` (`bool`) & `scale_source` (`"header" | "dxf_dimension" | "pdf_scale_bar" | "door_swing_900mm"`)
  - `candidate_scale_ratios` (`list[ScaleCandidate]`) — surfaced to operators on `SCALE_UNKNOWN_REVIEW` HITL pause
  - `schedule_entries` (`list[ScheduleEntry]`)
  - Per-element `gross_area_m2`, `opening_deduction_m2`, `net_area_m2`, `width_m`, `height_m`, `schedule_tag`

## 3. LangGraph State Keys Impact
- No breaking additions required to `BOQWorkflowState`: all new intake telemetry rides inside `state["raw_inventory"]` (`RawCADInventory.model_dump()`), which is already persisted by the checkpointer and returned via `/status/{thread_id}` and `/jobs/{job_id}`.

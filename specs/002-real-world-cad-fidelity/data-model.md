# Data Model: Real-World CAD Fidelity & Geometry Cleanup

**Feature ID:** `002-real-world-cad-fidelity`

---

## 1. Pydantic v2 Schema Additions / Diffs (`schemas.py`)

### New Models

```python
class ScaleCandidate(BaseModel):
    """Proposed scale factor derived from DIMENSION entities, scale bars, or door-swing anchors."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["insunits", "dxf_dimension", "pdf_scale_bar", "door_swing_900mm", "ocr_text"]
    ratio_to_m: float = Field(..., gt=0, description="Multiplier converting raw drawing units/px to meters")
    confidence: float = Field(..., ge=0.0, le=1.0)
    evidence: str = Field(..., description="e.g., 'DIM=6000mm across 6000.0 units' or 'door arc r=42px -> 0.9m'")


class ScheduleEntry(BaseModel):
    """Parsed door/window/finish specification from DXF INSERT ATTRIBs or TABLE entities."""

    model_config = ConfigDict(extra="forbid")

    tag: str
    category: ElementCategory
    subtype: str = ""
    width_m: float | None = Field(default=None, gt=0)
    height_m: float | None = Field(default=None, gt=0)
    area_m2: float | None = Field(default=None, gt=0)
    source: Literal["dxf_attrib", "dxf_table"] = "dxf_attrib"
    raw_attrs: dict[str, str] = Field(default_factory=dict)
```

### Additive Field Diffs on Existing Models

| Existing Model | Added Optional Fields (Backward-Compatible Defaults) |
| :--- | :--- |
| `IntakeRequest` | `snap_tolerance_mm: float = Field(default=3.0, ge=0.0, le=20.0)`, `deduct_openings_from_walls: bool = False`, `ocr_tile_dpi: int = Field(default=250, ge=150, le=400)` |
| `ExtractedElement` | `gross_area_m2: float \| None = None`, `opening_deduction_m2: float = 0.0`, `net_area_m2: float \| None = None`, `width_m: float \| None = None`, `height_m: float \| None = None`, `schedule_tag: str \| None = None` |
| `RawCADInventory` | `scale_verified: bool = False`, `scale_source: str = "header"`, `candidate_scale_ratios: list[ScaleCandidate] = Field(default_factory=list)`, `schedule_entries: list[ScheduleEntry] = Field(default_factory=list)`, `deduction_policy: str = "separate_net_for_finishes"` |

---

## 2. Database Impact

- **No changes to `rates.db` schema** in Feature `002`. (Avoids migration collision with Feature `001`.)

---

## 3. Environment Variables (`.env.example` documentation)

| Variable | Default | Purpose |
| :--- | :--- | :--- |
| `DWG_CONVERTER_PATH` | `""` | Explicit path to `ODAFileConverter.exe` or `librecad.exe`/`dwg2dxf` |
| `DWG_CONVERTER_TYPE` | `auto` | `auto \| oda \| librecad` |
| `DWG_CONVERT_TIMEOUT_SEC` | `30` | Hard subprocess timeout |
| `SNAP_TOLERANCE_MM` | `3.0` | Default `shapely` endpoint snapping tolerance |
| `MAX_PDF_PAGES` | `10` | Configurable sequential PDF page limit |
| `OCR_TILE_DPI` | `250` | High-DPI render setting for tiled CPU OCR on raster PDFs |

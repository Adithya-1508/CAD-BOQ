"""Shared Pydantic v2 schemas and LangGraph TypedDict state for the CAD-to-BOQ engine."""

from __future__ import annotations

from operator import add
from typing import Annotated, Any, Literal, TypedDict

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, model_validator

ElementCategory = Literal[
    "wall", "door", "window", "room", "slab", "ceiling", "flooring", "fixture", "other"
]
UnitType = Literal["m", "m2", "m3", "nos", "ls"]
GSTMode = Literal["flat", "category_slab"]


class IntakeRequest(BaseModel):
    """Input payload for the stateless LangChain/LangServe intake pipeline."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(..., description="Path to a .dxf, .dwg, or .pdf blueprint file.")
    run_vision: bool = Field(
        default=True,
        description="Run sequential YOLOv11n + PaddleOCR(CPU) extraction when images are rendered.",
    )
    # Feature 002 additive optional parameters
    snap_tolerance_mm: float = Field(default=3.0, ge=0.0, le=20.0)
    deduct_openings_from_walls: bool = Field(
        default=False,
        description="If False (default), preserves gross masonry qty and exposes net_area_m2 separately (IS 1200).",
    )
    ocr_tile_dpi: int = Field(default=250, ge=150, le=400)
    pdf_text_char_budget: int = Field(default=8000, ge=1000, le=32000)
    # Feature 003 additive optional client scope for firm layer aliases
    client_id: str = Field(default="default")


class ScaleCandidate(BaseModel):
    """Proposed scale factor derived from DIMENSION entities, scale bars, or door-swing anchors."""

    model_config = ConfigDict(extra="forbid")

    source: Literal["insunits", "dxf_dimension", "pdf_scale_bar", "door_swing_900mm", "ocr_text"]
    ratio_to_m: float = Field(..., gt=0, description="Multiplier converting raw drawing units/px to meters")
    confidence: float = Field(..., ge=0.0, le=1.0)
    evidence: str = Field(..., description="e.g., 'DIM=6000mm across 6000.0 units'")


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


class ExtractedElement(BaseModel):
    """Atomic architectural element extracted from DXF/PDF + vision/OCR."""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(..., description="Unique tag, e.g., W-001, D-001, WIN-001, RM-001")
    category: ElementCategory
    subtype: str = Field(..., description="e.g., brick_wall_200mm, flush_door_900mm")
    layer: str = Field(default="UNKNOWN")
    quantity: float = Field(..., gt=0, allow_inf_nan=False, description="Measured quantity in canonical metric unit")
    unit: UnitType
    dimensions_note: str = Field(default="", description="e.g., L=4.5m x H=3.0m")
    confidence: float = Field(default=0.85, ge=0.0, le=1.0, allow_inf_nan=False)
    source: Literal["dxf_vector", "pdf_vector", "yolo", "ocr", "inferred"] = "dxf_vector"
    # Feature 001 additive fields
    zone: str = Field(default="DEFAULT", description="Optional zone/wing identifier for partitioning")
    assembly_hint: str | None = Field(
        default=None, description="Optional composite assembly code hint, e.g., ASM-WALL-BRK-115"
    )
    # Feature 002 additive geometry / IS 1200 deduction / schedule fields
    gross_area_m2: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    opening_deduction_m2: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    net_area_m2: float | None = Field(default=None, ge=0.0, allow_inf_nan=False)
    width_m: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    height_m: float | None = Field(default=None, gt=0.0, allow_inf_nan=False)
    schedule_tag: str | None = None

    @model_validator(mode="after")
    def validate_area_bounds(self) -> "ExtractedElement":
        if (
            self.gross_area_m2 is not None
            and self.net_area_m2 is not None
            and self.net_area_m2 > self.gross_area_m2 + 1e-6
        ):
            raise ValueError(
                f"Element '{self.element_id}': net_area_m2 ({self.net_area_m2}) "
                f"cannot exceed gross_area_m2 ({self.gross_area_m2})."
            )
        return self


class RawCADInventory(BaseModel):
    """Structured output of the stateless LangChain LCEL intake pipeline."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    drawing_type: Literal["dxf", "pdf_vector", "pdf_raster"]
    units_detected: Literal["mm", "cm", "m", "ft", "in", "unknown"] = "m"
    # Feature 011: bounded so a poisoned scale can never yield inf/huge quantities.
    scale_factor_to_m: float = Field(default=1.0, ge=1e-9, le=1e3, allow_inf_nan=False)
    elements: list[ExtractedElement] = Field(default_factory=list)
    ocr_notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)
    # Feature 002 additive fields
    scale_verified: bool = False
    scale_source: str = "header"
    candidate_scale_ratios: list[ScaleCandidate] = Field(default_factory=list)
    schedule_entries: list[ScheduleEntry] = Field(default_factory=list)
    deduction_policy: str = "is1200_separate_net_for_finishes"

    @model_validator(mode="after")
    def validate_unique_element_ids(self) -> "RawCADInventory":
        seen: set[str] = set()
        dups: list[str] = []
        for el in self.elements:
            if el.element_id in seen:
                dups.append(el.element_id)
            seen.add(el.element_id)
        if dups:
            raise ValueError(f"Duplicate element_id(s) in RawCADInventory: {sorted(set(dups))}")
        return self


# --- Feature 001: Mapping-Only LLM Selections, Partitions, Assemblies & Rate Books ---


class BOQLineSelection(BaseModel):
    """Mapping-only output emitted by qwen2.5:3b (ZERO arithmetic fields)."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)

    element_id: str = Field(
        ...,
        validation_alias=AliasChoices("element_id", "cad_element_id"),
        description="Matches ExtractedElement.element_id",
    )
    rate_code: str = Field(
        ...,
        validation_alias=AliasChoices("rate_code", "rate_id"),
        description="Canonical rate_code from rates.db (or assembly_code when expanding assemblies)",
    )
    quantity: float = Field(..., gt=0, allow_inf_nan=False)
    unit: UnitType
    notes: str = Field(default="")
    confidence: float = Field(default=0.85, ge=0.0, le=1.0, allow_inf_nan=False)
    unresolved: bool = Field(
        default=False,
        description="Set True when no credible catalog rate matches; triggers CATALOG_MISS_REVIEW HITL.",
    )


class BOQSelectionDraft(BaseModel):
    """Batch of mapping selections returned for a single partition or diff-only repair pass."""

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
    gst_mode: GSTMode = "flat"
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


class BOQLineItem(BaseModel):
    """Bill of Quantities line item mapped to a rate_code in rates.db."""

    model_config = ConfigDict(extra="forbid")

    item_no: int = Field(..., ge=1)
    element_id: str
    rate_code: str = Field(..., description="Primary key from rates.db, e.g., WALL-BRK-200")
    description: str
    category: ElementCategory
    unit: UnitType
    quantity: float = Field(..., gt=0, allow_inf_nan=False)
    unit_rate: float = Field(..., ge=0, allow_inf_nan=False)
    total_price: float = Field(..., ge=0, allow_inf_nan=False)
    source_note: str = Field(default="")
    # Feature 001 additive fields (defaults preserve full backward compatibility)
    wastage_pct: float = Field(default=0.0, ge=0.0, le=50.0, allow_inf_nan=False)
    wastage_qty: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    gst_pct: float = Field(default=18.0, ge=0.0, le=28.0, allow_inf_nan=False)
    gst_amount: float = Field(default=0.0, ge=0.0, allow_inf_nan=False)
    parent_element_id: str | None = None
    assembly_code: str | None = None
    rate_book_id: str = Field(default="IN-BASE-2026")
    zone: str = Field(default="DEFAULT")

    @model_validator(mode="after")
    def round_numeric_fields(self) -> "BOQLineItem":
        # Intentionally do NOT auto-recompute total_price so the Validator Gate
        # can genuinely detect and retry arithmetic errors.
        self.quantity = round(self.quantity, 4)
        self.unit_rate = round(self.unit_rate, 2)
        self.total_price = round(self.total_price, 2)
        self.wastage_qty = round(self.wastage_qty, 4)
        self.gst_amount = round(self.gst_amount, 2)
        return self


class BOQEstimate(BaseModel):
    """Complete Bill of Quantities estimate produced by the Deep Agent estimator."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="Untitled CAD Project")
    currency: str = Field(default="INR")
    items: list[BOQLineItem] = Field(default_factory=list)
    subtotal: float = Field(..., ge=0, allow_inf_nan=False)
    contingency_pct: float = Field(default=5.0, ge=0.0, le=30.0, allow_inf_nan=False)
    contingency_amount: float = Field(..., ge=0, allow_inf_nan=False)
    tax_pct: float = Field(default=18.0, ge=0.0, le=30.0, allow_inf_nan=False)
    tax_amount: float = Field(..., ge=0, allow_inf_nan=False)
    grand_total: float = Field(..., ge=0, allow_inf_nan=False)
    assumptions: list[str] = Field(default_factory=list)
    # Feature 001 additive metadata fields
    rate_book_id: str = Field(default="IN-BASE-2026")
    gst_mode: GSTMode = "flat"
    wastage_enabled: bool = False
    assemblies_expanded: bool = False
    partition_count: int = Field(default=1, ge=1)

    @model_validator(mode="after")
    def validate_unique_item_nos(self) -> "BOQEstimate":
        seen: set[int] = set()
        dups: list[int] = []
        for it in self.items:
            if it.item_no in seen:
                dups.append(it.item_no)
            seen.add(it.item_no)
        if dups:
            raise ValueError(f"Duplicate item_no(s) in BOQEstimate: {sorted(set(dups))}")
        return self


class ValidationIssue(BaseModel):
    """Single validation finding emitted by deterministic math or LLM semantic audit."""

    model_config = ConfigDict(extra="forbid")

    severity: Literal["error", "warning"]
    code: str = Field(..., description="e.g., MATH_LINE_MISMATCH, RATE_NOT_FOUND, UNIT_MISMATCH")
    item_no: int | None = None
    message: str
    expected: str | None = None
    actual: str | None = None


class SemanticAuditResult(BaseModel):
    """Structured output from the qwen2.5:3b semantic audit pass."""

    model_config = ConfigDict(extra="forbid")

    audit_passed: bool
    issues: list[ValidationIssue] = Field(default_factory=list)
    summary: str = Field(default="")


class ValidationReport(BaseModel):
    """Combined deterministic math + DB integrity + LLM semantic audit report."""

    model_config = ConfigDict(extra="forbid")

    math_passed: bool
    llm_audit_passed: bool
    passed: bool
    issues: list[ValidationIssue] = Field(default_factory=list)
    recomputed_subtotal: float = 0.0
    recomputed_grand_total: float = 0.0
    audit_summary: str = ""
    # Feature 011 (N-H4): intake drop/collapse/OCR-skip telemetry, rendered in HITL drawer.
    intake_warnings: list[str] = Field(default_factory=list)


class LayerAlias(BaseModel):
    """Firm-specific CAD layer-to-trade mapping learned via HITL review."""

    model_config = ConfigDict(extra="forbid")

    layer_pattern: str = Field(..., description="Exact layer name (case-insensitive) or glob, e.g., ARCH_MASONRY_*")
    category: ElementCategory
    subtype: str
    default_rate_code: str | None = None
    client_id: str = Field(default="default")
    notes: str = ""


class RateImportRow(BaseModel):
    """Validated row schema for bulk CSV/JSON CPWD/SOR rate-book imports."""

    model_config = ConfigDict(extra="forbid")

    rate_code: str = Field(..., min_length=2, max_length=64)
    category: ElementCategory
    subtype: str = Field(..., min_length=1, max_length=128)
    description: str = Field(..., min_length=2, max_length=500)
    keywords: str = Field(default="")
    unit: UnitType
    unit_rate: float = Field(..., ge=0.0)
    wastage_pct: float = Field(default=0.0, ge=0.0, le=50.0)
    gst_pct: float = Field(default=18.0, ge=0.0, le=28.0)


class RateImportReport(BaseModel):
    """Transactional summary returned by rates_db.import_rate_book()."""

    model_config = ConfigDict(extra="forbid")

    rate_book_id: str
    rate_book_version: str
    source_file: str
    mode: Literal["upsert", "insert_only"]
    dry_run: bool = False
    total_rows: int = Field(..., ge=0)
    inserted: int = Field(..., ge=0)
    updated: int = Field(..., ge=0)
    skipped: int = Field(..., ge=0)
    fts_rows_indexed: int = Field(..., ge=0)
    duration_ms: float = Field(..., ge=0.0)
    errors: list[str] = Field(default_factory=list)


class CorrectionEntry(BaseModel):
    """Audit record persisted whenever a human overrides BOQ items via /resume-boq."""

    model_config = ConfigDict(extra="forbid")

    correction_id: str
    client_id: str = "default"
    thread_id: str
    element_id: str
    original_rate_code: str | None = None
    corrected_rate_code: str
    original_unit: UnitType | None = None
    corrected_unit: UnitType
    reviewer: str
    notes: str = ""
    created_at: str


class HumanDecision(BaseModel):
    """Operator decision payload for resuming an interrupted HITL workflow."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "override_items", "reestimate", "reject", "confirm_scale"]
    reviewer: str = Field(default="local-operator")
    notes: str = Field(default="")
    override_boq: BOQEstimate | None = None
    layer_aliases: list[LayerAlias] = Field(default_factory=list)
    # Feature 008 additive: allow HITL override_items to change element unit/category/qty
    allow_unit_override: bool = Field(default=True)
    # Real-world HITL upgrades: explicit scale/unit confirmation & non-billable exclusions
    # Feature 011: scale_factor_to_m semantics (mm=0.001 .. m=1.0); bound prevents
    # unbounded rescale -> inf quantities via model_copy bypass in intake rescale.
    custom_scale_factor: float | None = Field(
        default=None, ge=1e-6, le=100.0, allow_inf_nan=False
    )
    unit_override: Literal["mm", "cm", "m", "ft", "in"] | None = None
    excluded_element_ids: list[str] = Field(default_factory=list)

    @model_validator(mode="after")
    def validate_override_payload(self) -> "HumanDecision":
        # Feature 011 (N-H6): forbid mixed payloads so one action can never hijack
        # or silently discard another (e.g. reject+custom_scale_factor rescaling).
        has_scale = self.custom_scale_factor is not None or self.unit_override is not None
        if self.action == "override_items" and self.override_boq is None:
            raise ValueError("override_boq is required when action='override_items'.")
        if self.action != "override_items" and self.override_boq is not None:
            raise ValueError(f"override_boq is only allowed when action='override_items', not '{self.action}'.")
        if self.action == "confirm_scale" and not has_scale:
            raise ValueError("custom_scale_factor or unit_override is required when action='confirm_scale'.")
        if self.action != "confirm_scale" and has_scale:
            raise ValueError(
                "custom_scale_factor/unit_override are only allowed when "
                f"action='confirm_scale', not '{self.action}'."
            )
        if self.action == "reject" and self.excluded_element_ids:
            raise ValueError("excluded_element_ids are not allowed when action='reject'.")
        if self.action == "reject" and self.layer_aliases:
            raise ValueError("layer_aliases are not allowed when action='reject'.")
        if self.custom_scale_factor is not None and self.unit_override is not None:
            unit_map = {"mm": 0.001, "cm": 0.01, "m": 1.0, "ft": 0.3048, "in": 0.0254}
            expected = unit_map[self.unit_override]
            if abs(self.custom_scale_factor - expected) > 1e-9 + 1e-6 * expected:
                raise ValueError(
                    f"custom_scale_factor {self.custom_scale_factor} does not match "
                    f"unit_override '{self.unit_override}' (expected {expected}); send only one."
                )
        return self


class GenerateBOQRequest(BaseModel):
    """Request body for POST /generate-boq."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    project_name: str = Field(default="CAD-to-BOQ Project")
    currency: str | None = Field(default=None, description="Defaults to DEFAULT_CURRENCY env var.")
    run_vision: bool = True
    force_math_fault_once: bool = Field(
        default=False,
        description="Test hook: perturbs item #1 total_price on attempt 0 to verify cyclic self-correction.",
    )
    skip_llm_audit: bool = Field(
        default=False,
        description="Optional fast mode for unit smoke tests; defaults to False (full audit enabled).",
    )
    wait: bool = Field(
        default=False,
        description="If true, waits for the queued job to finish or pause at HITL interrupt.",
    )
    # Feature 001 additive request controls
    rate_book_id: str = Field(default="IN-BASE-2026")
    expand_assemblies: bool = False
    enable_wastage: bool = False
    partition_max_items: int = Field(default=12, ge=1, le=25)
    # Feature 003 additive controls
    force_refresh: bool = False
    client_id: str = Field(default="default")


class ResumeBOQRequest(BaseModel):
    """Request body for POST /resume-boq."""

    model_config = ConfigDict(extra="forbid")

    thread_id: str
    decision: HumanDecision
    wait: bool = True


class BOQWorkflowState(TypedDict, total=False):
    """Master LangGraph state shared across nodes and persisted by checkpointer."""

    thread_id: str
    file_path: str
    project_name: str
    currency: str
    run_vision: bool
    force_math_fault_once: bool
    skip_llm_audit: bool

    # Feature 001 controls & telemetry
    rate_book_id: str
    expand_assemblies: bool
    enable_wastage: bool
    partition_max_items: int
    partitions: list[dict[str, Any]]
    repair_target_item_nos: list[int]
    unresolved_elements: list[str]
    catalog_miss_hints: dict[str, list[dict[str, Any]]]
    selection_draft: dict[str, Any]

    # Layer 1 output (LangChain LCEL intake)
    raw_inventory: dict[str, Any]

    # Layer 2 output (Deep Agents BOQ estimator)
    boq_draft: dict[str, Any]
    agent_todos: list[dict[str, Any]]
    virtual_fs_snapshot: list[str]
    agent_mode: str
    agent_fallback_used: bool
    agent_steps: int
    partition_telemetry: list[dict[str, Any]]

    # Layer 3 validation & self-correction
    validation_report: dict[str, Any]
    validation_errors: list[str]
    retry_count: int
    max_retries: int

    # Human-in-the-loop (interrupt_before=["human_approval"])
    requires_human_approval: bool
    human_decision: dict[str, Any] | None
    overridden_element_ids: list[str]
    excluded_element_ids: list[str]
    # Feature 010 additive override isolation & bridge substitution tracking
    override_validation_pending: bool
    validated_with_override: bool
    # Feature 011 (N-H4): intake telemetry propagated for HITL drawer rendering.
    intake_warnings: list[str]
    intake_drops_acknowledged: bool
    bridge_substitutions: list[dict[str, Any]]

    # Final output & telemetry
    final_status: Literal["pending", "approved", "approved_with_override", "rejected", "failed"]
    output_artifacts: dict[str, str]
    overlay_artifacts: dict[str, str]
    cache_hit: bool
    file_sha256: str
    client_id: str
    vram_peaks_mb: Annotated[list[dict[str, Any]], add]
    execution_log: Annotated[list[str], add]

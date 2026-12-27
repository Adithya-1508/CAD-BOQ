"""Shared Pydantic v2 schemas and LangGraph TypedDict state for the CAD-to-BOQ engine."""

from __future__ import annotations

from operator import add
from typing import Annotated, Any, Literal, TypedDict

from pydantic import BaseModel, ConfigDict, Field, model_validator

ElementCategory = Literal[
    "wall", "door", "window", "room", "slab", "ceiling", "flooring", "fixture", "other"
]
UnitType = Literal["m", "m2", "m3", "nos", "ls"]


class IntakeRequest(BaseModel):
    """Input payload for the stateless LangChain/LangServe intake pipeline."""

    model_config = ConfigDict(extra="forbid")

    file_path: str = Field(..., description="Path to a .dxf or .pdf blueprint file.")
    run_vision: bool = Field(
        default=True,
        description="Run sequential YOLOv11n + PaddleOCR(CPU) extraction when images are rendered.",
    )


class ExtractedElement(BaseModel):
    """Atomic architectural element extracted from DXF/PDF + vision/OCR."""

    model_config = ConfigDict(extra="forbid")

    element_id: str = Field(..., description="Unique tag, e.g., W-001, D-001, WIN-001, RM-001")
    category: ElementCategory
    subtype: str = Field(..., description="e.g., brick_wall_200mm, flush_door_900mm")
    layer: str = Field(default="UNKNOWN")
    quantity: float = Field(..., gt=0, description="Measured quantity in canonical metric unit")
    unit: UnitType
    dimensions_note: str = Field(default="", description="e.g., L=4.5m x H=3.0m")
    confidence: float = Field(default=0.85, ge=0.0, le=1.0)
    source: Literal["dxf_vector", "pdf_vector", "yolo", "ocr", "inferred"] = "dxf_vector"


class RawCADInventory(BaseModel):
    """Structured output of the stateless LangChain LCEL intake pipeline."""

    model_config = ConfigDict(extra="forbid")

    file_path: str
    drawing_type: Literal["dxf", "pdf_vector", "pdf_raster"]
    units_detected: Literal["mm", "cm", "m", "ft", "in", "unknown"] = "m"
    scale_factor_to_m: float = Field(default=1.0, gt=0)
    elements: list[ExtractedElement] = Field(default_factory=list)
    ocr_notes: list[str] = Field(default_factory=list)
    warnings: list[str] = Field(default_factory=list)


class BOQLineItem(BaseModel):
    """Bill of Quantities line item mapped to a rate_code in rates.db."""

    model_config = ConfigDict(extra="forbid")

    item_no: int = Field(..., ge=1)
    element_id: str
    rate_code: str = Field(..., description="Primary key from rates.db, e.g., WALL-BRK-200")
    description: str
    category: ElementCategory
    unit: UnitType
    quantity: float = Field(..., gt=0)
    unit_rate: float = Field(..., ge=0)
    total_price: float = Field(..., ge=0)
    source_note: str = Field(default="")

    @model_validator(mode="after")
    def round_numeric_fields(self) -> "BOQLineItem":
        # Intentionally do NOT auto-recompute total_price so the Validator Gate
        # can genuinely detect and retry arithmetic errors.
        self.quantity = round(self.quantity, 4)
        self.unit_rate = round(self.unit_rate, 2)
        self.total_price = round(self.total_price, 2)
        return self


class BOQEstimate(BaseModel):
    """Complete Bill of Quantities estimate produced by the Deep Agent estimator."""

    model_config = ConfigDict(extra="forbid")

    project_name: str = Field(default="Untitled CAD Project")
    currency: str = Field(default="INR")
    items: list[BOQLineItem] = Field(default_factory=list)
    subtotal: float = Field(..., ge=0)
    contingency_pct: float = Field(default=5.0, ge=0.0, le=30.0)
    contingency_amount: float = Field(..., ge=0)
    tax_pct: float = Field(default=18.0, ge=0.0, le=30.0)
    tax_amount: float = Field(..., ge=0)
    grand_total: float = Field(..., ge=0)
    assumptions: list[str] = Field(default_factory=list)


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


class HumanDecision(BaseModel):
    """Operator decision payload for resuming an interrupted HITL workflow."""

    model_config = ConfigDict(extra="forbid")

    action: Literal["approve", "override_items", "reestimate", "reject"]
    reviewer: str = Field(default="local-operator")
    notes: str = Field(default="")
    override_boq: BOQEstimate | None = None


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

    # Layer 1 output (LangChain LCEL intake)
    raw_inventory: dict[str, Any]

    # Layer 2 output (Deep Agents BOQ estimator)
    boq_draft: dict[str, Any]
    agent_todos: list[dict[str, Any]]
    virtual_fs_snapshot: list[str]
    agent_mode: str

    # Layer 3 validation & self-correction
    validation_report: dict[str, Any]
    validation_errors: list[str]
    retry_count: int
    max_retries: int

    # Human-in-the-loop (interrupt_before=["human_approval"])
    requires_human_approval: bool
    human_decision: dict[str, Any] | None

    # Final output & telemetry
    final_status: Literal["pending", "approved", "rejected", "failed"]
    output_artifacts: dict[str, str]
    vram_peaks_mb: Annotated[list[dict[str, Any]], add]
    execution_log: Annotated[list[str], add]

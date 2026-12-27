"""Dual Validator Gate: pure Python deterministic math/DB checks + qwen2.5:3b semantic audit."""

from __future__ import annotations

import json
import logging
from typing import Any

from langchain_core.prompts import ChatPromptTemplate

from gpu_guard import build_chat_ollama
from rates_db import get_rate_by_code
from schemas import (
    BOQEstimate,
    RawCADInventory,
    SemanticAuditResult,
    ValidationIssue,
    ValidationReport,
)

logger = logging.getLogger(__name__)

LINE_TOLERANCE = 0.01
TOTAL_TOLERANCE = 0.05


def run_deterministic_validation(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    allow_rate_override: bool = False,
) -> tuple[bool, list[ValidationIssue], float, float]:
    """Run exact arithmetic, rate-DB integrity, unit alignment, and element coverage checks."""
    issues: list[ValidationIssue] = []

    if inventory.elements and not boq.items:
        issues.append(
            ValidationIssue(
                severity="error",
                code="EMPTY_BOQ",
                message=f"Raw inventory has {len(inventory.elements)} elements, but BOQ has 0 items.",
            )
        )
        return False, issues, 0.0, 0.0

    recomputed_subtotal = 0.0
    covered_element_ids: set[str] = set()
    inventory_by_id = {el.element_id: el for el in inventory.elements}

    for item in boq.items:
        covered_element_ids.add(item.element_id)

        # 1. Exact line arithmetic: qty * unit_rate == total_price
        expected_total = round(item.quantity * item.unit_rate, 2)
        if abs(expected_total - item.total_price) > LINE_TOLERANCE:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="MATH_LINE_MISMATCH",
                    item_no=item.item_no,
                    message=(
                        f"Item {item.item_no} ({item.rate_code}): "
                        f"{item.quantity} * {item.unit_rate} = {expected_total}, got {item.total_price}"
                    ),
                    expected=f"{expected_total:.2f}",
                    actual=f"{item.total_price:.2f}",
                )
            )
        recomputed_subtotal += item.total_price

        # 2. Rate database integrity
        db_row = get_rate_by_code(item.rate_code)
        if db_row is None:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="RATE_CODE_NOT_FOUND",
                    item_no=item.item_no,
                    message=f"Item {item.item_no}: rate_code '{item.rate_code}' does not exist in rates.db.",
                )
            )
        else:
            if not allow_rate_override and abs(float(db_row["unit_rate"]) - item.unit_rate) > LINE_TOLERANCE:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="RATE_DRIFT",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.rate_code}): unit_rate {item.unit_rate} "
                            f"differs from rates.db rate {db_row['unit_rate']}."
                        ),
                        expected=f"{float(db_row['unit_rate']):.2f}",
                        actual=f"{item.unit_rate:.2f}",
                    )
                )
            if db_row["unit"] != item.unit:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="UNIT_MISMATCH",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.rate_code}): unit '{item.unit}' "
                            f"does not match rates.db unit '{db_row['unit']}'."
                        ),
                        expected=db_row["unit"],
                        actual=item.unit,
                    )
                )

        # 3. Element unit alignment
        src_el = inventory_by_id.get(item.element_id)
        if src_el is not None and src_el.unit != item.unit:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="INVENTORY_UNIT_MISMATCH",
                    item_no=item.item_no,
                    message=(
                        f"Item {item.item_no} ({item.element_id}): unit '{item.unit}' "
                        f"does not match extracted element unit '{src_el.unit}'."
                    ),
                    expected=src_el.unit,
                    actual=item.unit,
                )
            )

    recomputed_subtotal = round(recomputed_subtotal, 2)
    if abs(recomputed_subtotal - boq.subtotal) > TOTAL_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity="error",
                code="MATH_SUBTOTAL_MISMATCH",
                message=f"Subtotal mismatch: sum of line items is {recomputed_subtotal:.2f}, got {boq.subtotal:.2f}.",
                expected=f"{recomputed_subtotal:.2f}",
                actual=f"{boq.subtotal:.2f}",
            )
        )

    expected_contingency = round(recomputed_subtotal * (boq.contingency_pct / 100.0), 2)
    if abs(expected_contingency - boq.contingency_amount) > TOTAL_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity="error",
                code="MATH_CONTINGENCY_MISMATCH",
                message=(
                    f"Contingency mismatch: {boq.contingency_pct}% of {recomputed_subtotal:.2f} "
                    f"is {expected_contingency:.2f}, got {boq.contingency_amount:.2f}."
                ),
                expected=f"{expected_contingency:.2f}",
                actual=f"{boq.contingency_amount:.2f}",
            )
        )

    taxable_base = recomputed_subtotal + expected_contingency
    expected_tax = round(taxable_base * (boq.tax_pct / 100.0), 2)
    if abs(expected_tax - boq.tax_amount) > TOTAL_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity="error",
                code="MATH_TAX_MISMATCH",
                message=(
                    f"Tax mismatch: {boq.tax_pct}% of {taxable_base:.2f} "
                    f"is {expected_tax:.2f}, got {boq.tax_amount:.2f}."
                ),
                expected=f"{expected_tax:.2f}",
                actual=f"{boq.tax_amount:.2f}",
            )
        )

    recomputed_grand_total = round(recomputed_subtotal + expected_contingency + expected_tax, 2)
    if abs(recomputed_grand_total - boq.grand_total) > TOTAL_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity="error",
                code="MATH_GRAND_TOTAL_MISMATCH",
                message=(
                    f"Grand total mismatch: {recomputed_subtotal:.2f} + {expected_contingency:.2f} + "
                    f"{expected_tax:.2f} = {recomputed_grand_total:.2f}, got {boq.grand_total:.2f}."
                ),
                expected=f"{recomputed_grand_total:.2f}",
                actual=f"{boq.grand_total:.2f}",
            )
        )

    # 4. Element coverage check
    for el in inventory.elements:
        if el.element_id not in covered_element_ids:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="ELEMENT_MISSING",
                    message=f"Extracted element '{el.element_id}' ({el.category}/{el.subtype}) is missing from BOQ.",
                )
            )

    # 5. Edge-case / low-confidence gate (escalates to HITL review if inventory flagged unknown scale)
    if inventory.units_detected == "unknown":
        issues.append(
            ValidationIssue(
                severity="error",
                code="SCALE_UNKNOWN_REVIEW",
                message="Drawing units/scale could not be confirmed automatically; human review required.",
            )
        )
    low_conf = [el.element_id for el in inventory.elements if el.confidence < 0.5]
    if low_conf:
        issues.append(
            ValidationIssue(
                severity="warning",
                code="LOW_CONFIDENCE_ELEMENTS",
                message=f"Low-confidence elements flagged for review: {', '.join(low_conf[:8])}.",
            )
        )

    math_passed = not any(issue.severity == "error" for issue in issues)
    return math_passed, issues, recomputed_subtotal, recomputed_grand_total


AUDIT_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "You are a senior Quantity Surveyor auditing a draft Bill of Quantities (BOQ). "
            "Pure-Python math already verified qty * unit_rate == total_price. "
            "Audit ONLY for domain plausibility: double-counted walls, obvious missing openings, "
            "unrealistic room quantities, or unit-vs-element mismatches. "
            "If the BOQ looks reasonable, return audit_passed=true with an empty issues list. "
            "Return concise, strictly structured JSON.",
        ),
        (
            "human",
            "RAW INVENTORY:\n{inventory_json}\n\nDRAFT BOQ:\n{boq_json}\n\n"
            "Return your audit assessment.",
        ),
    ]
)


def run_llm_semantic_audit(
    inventory: RawCADInventory,
    boq: BOQEstimate,
) -> SemanticAuditResult:
    """Run lightweight qwen2.5:3b semantic audit (only called after deterministic math passes)."""
    compact_inv = {
        "drawing_type": inventory.drawing_type,
        "units_detected": inventory.units_detected,
        "warnings": inventory.warnings[:5],
        "elements": [
            {
                "id": el.element_id,
                "cat": el.category,
                "sub": el.subtype,
                "qty": el.quantity,
                "unit": el.unit,
                "conf": el.confidence,
            }
            for el in inventory.elements[:25]
        ],
    }
    compact_boq = {
        "currency": boq.currency,
        "subtotal": boq.subtotal,
        "grand_total": boq.grand_total,
        "items": [
            {
                "no": it.item_no,
                "el": it.element_id,
                "code": it.rate_code,
                "qty": it.quantity,
                "unit": it.unit,
                "rate": it.unit_rate,
                "total": it.total_price,
            }
            for it in boq.items[:25]
        ],
    }
    try:
        llm = build_chat_ollama(temperature=0.0)
        chain = AUDIT_PROMPT | llm.with_structured_output(SemanticAuditResult, method="json_schema")
        result = chain.invoke(
            {
                "inventory_json": json.dumps(compact_inv, separators=(",", ":")),
                "boq_json": json.dumps(compact_boq, separators=(",", ":")),
            }
        )
        if isinstance(result, SemanticAuditResult):
            return result
        return SemanticAuditResult(audit_passed=True, summary="Audit returned non-typed response; defaulted to pass.")
    except Exception as exc:
        logger.warning("LLM semantic audit fallback (non-fatal): %s", exc)
        return SemanticAuditResult(
            audit_passed=True,
            issues=[
                ValidationIssue(
                    severity="warning",
                    code="AUDIT_LLM_FALLBACK",
                    message=f"Semantic LLM audit skipped due to parse/runtime error: {exc}",
                )
            ],
            summary="Deterministic math passed; semantic LLM audit fell back cleanly.",
        )


def validate_boq(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    run_llm_audit: bool = True,
    allow_rate_override: bool = False,
) -> ValidationReport:
    """Execute the full Validator Gate: pure Python math checks first, then optional LLM audit."""
    math_passed, issues, recomputed_sub, recomputed_grand = run_deterministic_validation(
        inventory, boq, allow_rate_override=allow_rate_override
    )

    if not math_passed:
        # Save GTX 1650 VRAM/latency by skipping semantic audit when arithmetic already failed.
        return ValidationReport(
            math_passed=False,
            llm_audit_passed=False,
            passed=False,
            issues=issues,
            recomputed_subtotal=recomputed_sub,
            recomputed_grand_total=recomputed_grand,
            audit_summary="Skipped LLM semantic audit because deterministic validation failed.",
        )

    if not run_llm_audit:
        return ValidationReport(
            math_passed=True,
            llm_audit_passed=True,
            passed=True,
            issues=issues,
            recomputed_subtotal=recomputed_sub,
            recomputed_grand_total=recomputed_grand,
            audit_summary="Deterministic validation passed (LLM semantic audit skipped).",
        )

    audit = run_llm_semantic_audit(inventory, boq)
    combined_issues = issues + audit.issues
    has_blocking_audit_error = any(i.severity == "error" for i in audit.issues)
    llm_ok = audit.audit_passed and not has_blocking_audit_error
    return ValidationReport(
        math_passed=True,
        llm_audit_passed=llm_ok,
        passed=math_passed and llm_ok,
        issues=combined_issues,
        recomputed_subtotal=recomputed_sub,
        recomputed_grand_total=recomputed_grand,
        audit_summary=audit.summary or ("Semantic audit passed." if llm_ok else "Semantic audit flagged issues."),
    )


def format_validation_errors(report: ValidationReport) -> list[str]:
    """Produce concise actionable error messages injected back into retry prompts."""
    lines: list[str] = []
    for issue in report.issues:
        if issue.severity == "error":
            prefix = f"[{issue.code}]"
            if issue.item_no is not None:
                prefix += f" item {issue.item_no}"
            extra = ""
            if issue.expected is not None and issue.actual is not None:
                extra = f" (expected={issue.expected}, actual={issue.actual})"
            lines.append(f"{prefix}: {issue.message}{extra}")
    return lines

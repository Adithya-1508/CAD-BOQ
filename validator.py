"""Dual Validator Gate: pure Python deterministic math/DB/assembly checks + batched qwen2.5:3b semantic audit."""

from __future__ import annotations

import json
import logging
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from langchain_core.prompts import ChatPromptTemplate

from gpu_guard import build_chat_ollama
from rates_db import DEFAULT_RATE_BOOK_ID, get_assembly, get_rate_book, get_rate_by_code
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
AUDIT_BATCH_SIZE = 20
NON_RETRYABLE_ERROR_CODES = frozenset({"SCALE_UNKNOWN_REVIEW", "CATALOG_MISS_REVIEW"})


def _q2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def run_deterministic_validation(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    allow_rate_override: bool = False,
    rate_book_id: str | None = None,
    unresolved_elements: list[str] | None = None,
) -> tuple[bool, list[ValidationIssue], float, float]:
    """Run exact arithmetic (incl. wastage + GST modes), rate-DB integrity, assembly & coverage checks."""
    issues: list[ValidationIssue] = []
    rb_id = rate_book_id or boq.rate_book_id or DEFAULT_RATE_BOOK_ID
    book = get_rate_book(rb_id)
    unresolved_set = set(unresolved_elements or [])

    # Emit non-retryable CATALOG_MISS_REVIEW issues first for out-of-catalog specialty items.
    for el_id in sorted(unresolved_set):
        issues.append(
            ValidationIssue(
                severity="error",
                code="CATALOG_MISS_REVIEW",
                message=(
                    f"Element '{el_id}' has no credible match in rate book '{rb_id}'; "
                    "escalated immediately for human rate assignment."
                ),
            )
        )

    if inventory.elements and not boq.items and not unresolved_set:
        issues.append(
            ValidationIssue(
                severity="error",
                code="EMPTY_BOQ",
                message=f"Raw inventory has {len(inventory.elements)} elements, but BOQ has 0 items.",
            )
        )
        return False, issues, 0.0, 0.0

    recomputed_subtotal_d = Decimal("0.00")
    recomputed_slab_tax_d = Decimal("0.00")
    covered_element_ids: set[str] = set()
    checked_assemblies: set[str] = set()
    inventory_by_id = {el.element_id: el for el in inventory.elements}
    cont_pct_d = Decimal(str(boq.contingency_pct))

    for item in boq.items:
        covered_element_ids.add(item.element_id)
        if item.parent_element_id:
            covered_element_ids.add(item.parent_element_id)

        # 1. Exact line arithmetic: (qty + wastage_qty) * unit_rate == total_price
        billable_qty = _q4(Decimal(str(item.quantity)) + Decimal(str(item.wastage_qty)))
        expected_total = _q2(Decimal(str(billable_qty)) * Decimal(str(item.unit_rate)))
        if abs(expected_total - item.total_price) > LINE_TOLERANCE:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="MATH_LINE_MISMATCH",
                    item_no=item.item_no,
                    message=(
                        f"Item {item.item_no} ({item.rate_code}): "
                        f"{billable_qty} * {item.unit_rate} = {expected_total}, got {item.total_price}"
                    ),
                    expected=f"{expected_total:.2f}",
                    actual=f"{item.total_price:.2f}",
                )
            )
        recomputed_subtotal_d += Decimal(str(item.total_price))

        line_taxable_d = Decimal(str(item.total_price)) * (Decimal("1") + cont_pct_d / Decimal("100"))
        recomputed_slab_tax_d += (line_taxable_d * Decimal(str(item.gst_pct)) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )

        # 2. Rate database integrity scoped to active rate_book_id
        db_row = get_rate_by_code(item.rate_code, rate_book_id=rb_id)
        if db_row is None:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="RATE_CODE_NOT_FOUND",
                    item_no=item.item_no,
                    message=f"Item {item.item_no}: rate_code '{item.rate_code}' does not exist in rate book '{rb_id}'.",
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
                            f"differs from '{rb_id}' rate {db_row['unit_rate']}."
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

        # 3. Element unit alignment (for non-expanded direct items)
        if item.parent_element_id is None:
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
        elif item.assembly_code and item.assembly_code not in checked_assemblies:
            checked_assemblies.add(item.assembly_code)
            asm = get_assembly(item.assembly_code, rate_book_id=rb_id)
            if asm is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ASSEMBLY_MEMBER_MISSING",
                        item_no=item.item_no,
                        message=f"Assembly '{item.assembly_code}' not found in rate book '{rb_id}'.",
                    )
                )
            else:
                for mem in asm["members"]:
                    if mem.get("child_unit_rate") is None:
                        issues.append(
                            ValidationIssue(
                                severity="error",
                                code="ASSEMBLY_MEMBER_MISSING",
                                item_no=item.item_no,
                                message=(
                                    f"Assembly '{item.assembly_code}' references missing child "
                                    f"'{mem['child_rate_code']}' in '{rb_id}'."
                                ),
                            )
                        )

    recomputed_subtotal = _q2(recomputed_subtotal_d)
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

    expected_contingency = _q2(Decimal(str(recomputed_subtotal)) * cont_pct_d / Decimal("100"))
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

    taxable_base = _q2(Decimal(str(recomputed_subtotal)) + Decimal(str(expected_contingency)))
    gst_mode = boq.gst_mode or (book["gst_mode"] if book else "flat")
    if gst_mode == "category_slab":
        expected_tax = _q2(recomputed_slab_tax_d)
    else:
        expected_tax = _q2(Decimal(str(taxable_base)) * Decimal(str(boq.tax_pct)) / Decimal("100"))

    if abs(expected_tax - boq.tax_amount) > TOTAL_TOLERANCE:
        issues.append(
            ValidationIssue(
                severity="error",
                code="MATH_TAX_MISMATCH",
                message=(
                    f"Tax mismatch ({gst_mode}): expected {expected_tax:.2f} on base {taxable_base:.2f}, "
                    f"got {boq.tax_amount:.2f}."
                ),
                expected=f"{expected_tax:.2f}",
                actual=f"{boq.tax_amount:.2f}",
            )
        )

    recomputed_grand_total = _q2(
        Decimal(str(recomputed_subtotal)) + Decimal(str(expected_contingency)) + Decimal(str(expected_tax))
    )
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

    # 4. Element coverage check (skip elements already escalated via CATALOG_MISS_REVIEW)
    for el in inventory.elements:
        if el.element_id not in covered_element_ids and el.element_id not in unresolved_set:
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
            "You are a senior Quantity Surveyor auditing a draft Bill of Quantities (BOQ) batch. "
            "Pure-Python math already verified qty * unit_rate == total_price. "
            "Audit ONLY for domain plausibility: double-counted walls, obvious missing openings, "
            "unrealistic room quantities, or unit-vs-element mismatches. "
            "If the batch looks reasonable, return audit_passed=true with an empty issues list. "
            "Return concise, strictly structured JSON.",
        ),
        (
            "human",
            "BATCH {batch_idx}/{batch_total}\nRAW INVENTORY:\n{inventory_json}\n\n"
            "DRAFT BOQ ITEMS:\n{boq_json}\n\nReturn your audit assessment.",
        ),
    ]
)


def run_llm_semantic_audit(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    batch_size: int = AUDIT_BATCH_SIZE,
) -> SemanticAuditResult:
    """Run batched sequential qwen2.5:3b semantic audit across ALL BOQ items (no [:25] truncation)."""
    chunk_sz = max(1, int(batch_size))
    items = boq.items
    if not items:
        return SemanticAuditResult(audit_passed=True, summary="No items to semantically audit.")

    inv_by_id = {el.element_id: el for el in inventory.elements}
    chunks = [items[i : i + chunk_sz] for i in range(0, len(items), chunk_sz)]
    all_issues: list[ValidationIssue] = []
    summaries: list[str] = []
    overall_ok = True

    llm = build_chat_ollama(temperature=0.0)
    chain = AUDIT_PROMPT | llm.with_structured_output(SemanticAuditResult, method="json_schema")

    for idx, chunk in enumerate(chunks, start=1):
        referenced_ids: list[str] = []
        for it in chunk:
            el_key = it.parent_element_id or it.element_id
            if el_key not in referenced_ids:
                referenced_ids.append(el_key)

        compact_inv = {
            "drawing_type": inventory.drawing_type,
            "units_detected": inventory.units_detected,
            "elements": [
                {
                    "id": inv_by_id[eid].element_id,
                    "cat": inv_by_id[eid].category,
                    "sub": inv_by_id[eid].subtype,
                    "qty": inv_by_id[eid].quantity,
                    "unit": inv_by_id[eid].unit,
                }
                for eid in referenced_ids
                if eid in inv_by_id
            ],
        }
        compact_boq = {
            "currency": boq.currency,
            "rate_book_id": boq.rate_book_id,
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
                for it in chunk
            ],
        }
        try:
            result = chain.invoke(
                {
                    "batch_idx": idx,
                    "batch_total": len(chunks),
                    "inventory_json": json.dumps(compact_inv, separators=(",", ":")),
                    "boq_json": json.dumps(compact_boq, separators=(",", ":")),
                }
            )
            if isinstance(result, SemanticAuditResult):
                if not result.audit_passed or any(i.severity == "error" for i in result.issues):
                    overall_ok = False
                all_issues.extend(result.issues)
                if result.summary:
                    summaries.append(f"B{idx}: {result.summary}")
        except Exception as exc:
            logger.warning("LLM semantic audit batch %d/%d fallback (non-fatal): %s", idx, len(chunks), exc)
            all_issues.append(
                ValidationIssue(
                    severity="warning",
                    code="AUDIT_LLM_FALLBACK",
                    message=f"Semantic audit batch {idx}/{len(chunks)} skipped due to runtime error: {exc}",
                )
            )
            summaries.append(f"B{idx}: fallback")

    return SemanticAuditResult(
        audit_passed=overall_ok,
        issues=all_issues,
        summary=" | ".join(summaries) or (
            f"Audited {len(items)} items across {len(chunks)} batch(es)."
        ),
    )


def validate_boq(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    run_llm_audit: bool = True,
    allow_rate_override: bool = False,
    rate_book_id: str | None = None,
    unresolved_elements: list[str] | None = None,
) -> ValidationReport:
    """Execute the full Validator Gate: pure Python checks first, then optional batched LLM audit."""
    math_passed, issues, recomputed_sub, recomputed_grand = run_deterministic_validation(
        inventory,
        boq,
        allow_rate_override=allow_rate_override,
        rate_book_id=rate_book_id,
        unresolved_elements=unresolved_elements,
    )

    if not math_passed:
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


def extract_failing_item_nos(report: ValidationReport | dict[str, Any]) -> list[int]:
    """Return sorted unique line item numbers carrying blocking errors for diff-only retries."""
    parsed = report if isinstance(report, ValidationReport) else ValidationReport.model_validate(report)
    nums = {
        int(issue.item_no)
        for issue in parsed.issues
        if issue.severity == "error" and issue.item_no is not None
    }
    return sorted(nums)


def has_non_retryable_error(report: ValidationReport | dict[str, Any]) -> bool:
    """Return True if validation contains a fail-fast non-retryable HITL escalation code."""
    parsed = report if isinstance(report, ValidationReport) else ValidationReport.model_validate(report)
    return any(
        issue.severity == "error" and issue.code in NON_RETRYABLE_ERROR_CODES
        for issue in parsed.issues
    )


def format_validation_errors(report: ValidationReport) -> list[str]:
    """Produce concise actionable error messages injected back into diff-only retry prompts."""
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

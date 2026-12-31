"""Dual Validator Gate: pure Python deterministic math/DB/assembly checks + batched qwen2.5:3b semantic audit."""

from __future__ import annotations

import json
import logging
import os
import re
from decimal import ROUND_HALF_UP, Decimal
from typing import Any

from langchain_core.prompts import ChatPromptTemplate

from gpu_guard import build_chat_ollama
from rates_db import DEFAULT_RATE_BOOK_ID, find_best_rate, get_assembly, get_rate_book, get_rate_by_code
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
QTY_TOLERANCE = 1e-3
AUDIT_BATCH_SIZE = 20
NON_RETRYABLE_ERROR_CODES = frozenset(
    {
        "SCALE_UNKNOWN_REVIEW",
        "CATALOG_MISS_REVIEW",
        "CURRENCY_MISMATCH",
        "NO_ELEMENTS_REVIEW",
        # Feature 011 (N-H4): intake drops are a human decision, never auto-approved
        # and never fixed by an estimator retry (geometry is simply absent).
        "INTAKE_DROPS_REVIEW",
    }
)

# Feature 011 (N-H4, verifier repair): DEFAULT-DENY telemetry gate. Every
# intake warning gates the BOQ to HITL unless its code is on the explicit
# benign allowlist below (informational telemetry where nothing was dropped,
# skipped, capped, downgraded or left ambiguous). Unknown/new warning codes
# therefore fail safe and gate. Adding a benign code requires proving the
# warning cannot hide missing/altered geometry or OCR.
_BENIGN_INTAKE_WARNING_CODES = frozenset(
    {
        "DOUBLE_LINE_WALLS_MERGED",
        "HYBRID_PDF_OCR_TRIGGERED",
        "FIRM_ALIAS_APPLIED",
        "NESTED_BLOCKS_EXPANDED",
        "ROOM_HOLE_SUBTRACTED",
        "ROOM_OVERLAP_DEDUPLICATED",
        "SCALE_DIM_DUPLICATES_IGNORED",
        "SCALE_CONFIRMED_BY_HUMAN",
        "SOFT_NON_BILLABLE_TOKEN_OVERRIDDEN",
    }
)
# Benign free-text warnings (no CODE: prefix), matched by exact prefix.
_BENIGN_INTAKE_WARNING_PREFIXES = (
    "IS 1200:",
    "Polygonized ",
    "Mixed PDF:",
    "Converted from .dwg",
)
_WARNING_CODE_RE = re.compile(r"^([A-Z][A-Z0-9_]+):")
# VECTOR_PDF_OCR_SKIPPED is benign only when there was no embedded raster to
# OCR (embedded_image_count == 0); with images below the hybrid threshold it
# gates, since raster content may carry unextracted callouts.
_VECTOR_OCR_SKIPPED_ZERO_IMAGES_RE = re.compile(r"\b0 image\(s\)|embedded_image_count=0\b")

# Owner decision (PR #2 residual): skipped non-billable inserts/geometry are
# routine content on real drawings (furniture blocks, excluded-layer
# drafting), so gating on any occurrence trains rubber-stamping and destroys
# the gate's signal. They are benign up to a magnitude threshold and gate
# above it: mass skipping means the drawing's layer conventions differ from
# intake's assumptions, which is exactly when a human must look. The warning
# itself always remains in intake_warnings (drawer-visible with samples);
# only the forced HITL interrupt is thresholded. Env-tunable; the env keys
# are in state_store.ENGINE_ENV_KEYS so a threshold change cannot serve a
# BOQ cached under the old gate.
NON_BILLABLE_INSERTS_BENIGN_MAX = 20
NON_BILLABLE_GEOM_BENIGN_MAX = 50
_BENIGN_SKIP_THRESHOLDS = {
    "NON_BILLABLE_INSERTS_SKIPPED": (
        "NON_BILLABLE_INSERTS_BENIGN_MAX",
        NON_BILLABLE_INSERTS_BENIGN_MAX,
    ),
    "NON_BILLABLE_GEOM_SKIPPED": (
        "NON_BILLABLE_GEOM_BENIGN_MAX",
        NON_BILLABLE_GEOM_BENIGN_MAX,
    ),
}
# Anchored to the producer format ("CODE: skipped N ...") so a count buried
# in layer/sample text later in the warning can never be read as the total.
# The count must be a plain integer followed by whitespace: "skipped 20.5"
# or "skipped many" do not parse and gate (fail safe).
_SKIPPED_COUNT_RE = re.compile(
    r"^(NON_BILLABLE_(?:INSERTS|GEOM)_SKIPPED): skipped ([0-9]+)(?=\s)"
)


def _benign_skip_threshold(code: str) -> int:
    env_key, default = _BENIGN_SKIP_THRESHOLDS[code]
    raw = os.getenv(env_key, "").strip()
    if not raw:
        return default
    try:
        return max(0, int(raw))
    except ValueError:
        # Misconfigured threshold fails safe: gate on any skip rather than
        # silently widening the benign allowance or crashing validation.
        return 0


def _is_benign_intake_warning(warning: str) -> bool:
    text = str(warning).strip()
    if text.startswith(_BENIGN_INTAKE_WARNING_PREFIXES):
        return True
    m = _WARNING_CODE_RE.match(text)
    if not m:
        return False
    code = m.group(1)
    if code == "VECTOR_PDF_OCR_SKIPPED":
        return bool(_VECTOR_OCR_SKIPPED_ZERO_IMAGES_RE.search(text))
    if code in _BENIGN_SKIP_THRESHOLDS:
        # Magnitude-thresholded in intake_drop_warnings (counts aggregate
        # across warnings of the same code); never benign by code alone.
        return False
    return code in _BENIGN_INTAKE_WARNING_CODES


def intake_drop_warnings(warnings: list[str] | None) -> list[str]:
    """Return intake warnings that must gate the BOQ to HITL (default-deny)."""
    items = [str(w) for w in (warnings or [])]
    # Aggregate skipped counts per thresholded code over distinct warnings
    # (exact duplicates are the same aggregated event propagated twice, not
    # two events; distinct warnings summing over the threshold gate, so
    # splitting a mass skip across warnings cannot evade the gate).
    totals: dict[str, int] = {}
    unparseable: set[str] = set()
    for text in dict.fromkeys(w.strip() for w in items):
        m = _WARNING_CODE_RE.match(text)
        if not m or m.group(1) not in _BENIGN_SKIP_THRESHOLDS:
            continue
        code = m.group(1)
        count_match = _SKIPPED_COUNT_RE.match(text)
        if count_match is None:
            unparseable.add(code)
        else:
            totals[code] = totals.get(code, 0) + int(count_match.group(2))
    gating_skip_codes = {
        code
        for code in _BENIGN_SKIP_THRESHOLDS
        if code in unparseable or totals.get(code, 0) > _benign_skip_threshold(code)
    }

    def _gates(warning: str) -> bool:
        text = warning.strip()
        m = _WARNING_CODE_RE.match(text)
        if m and m.group(1) in _BENIGN_SKIP_THRESHOLDS:
            return m.group(1) in gating_skip_codes
        return not _is_benign_intake_warning(text)

    return [w for w in items if _gates(w)]


def _q2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def run_deterministic_validation(
    inventory: RawCADInventory,
    boq: BOQEstimate,
    *,
    allow_rate_override: bool = False,
    allow_unit_override: bool = False,
    overridden_element_ids: list[str] | None = None,
    rate_book_id: str | None = None,
    unresolved_elements: list[str] | None = None,
    excluded_element_ids: list[str] | None = None,
    enable_wastage: bool | None = None,
    intake_drops_acknowledged: bool = False,
) -> tuple[bool, list[ValidationIssue], float, float]:
    """Run exact arithmetic (incl. wastage + GST modes), inventory truth, rate-DB, assembly & coverage checks."""
    issues: list[ValidationIssue] = []
    rb_id = rate_book_id or boq.rate_book_id or DEFAULT_RATE_BOOK_ID
    book = get_rate_book(rb_id)
    unresolved_set = set(unresolved_elements or [])
    excluded_set = set(excluded_element_ids or [])
    override_set = set(overridden_element_ids or [])

    # Currency match check against active rate book (C1: no silent relabeling).
    if book is not None and boq.currency.strip().upper() != str(book["currency"]).strip().upper():
        issues.append(
            ValidationIssue(
                severity="error",
                code="CURRENCY_MISMATCH",
                message=(
                    f"BOQ currency '{boq.currency}' does not match rate book '{rb_id}' "
                    f"currency '{book['currency']}'."
                ),
                expected=str(book["currency"]),
                actual=boq.currency,
            )
        )

    # GST mode consistency check against active rate book.
    if book is not None and boq.gst_mode != book["gst_mode"]:
        issues.append(
            ValidationIssue(
                severity="error",
                code="GST_MODE_MISMATCH",
                message=(
                    f"BOQ gst_mode '{boq.gst_mode}' does not match rate book '{rb_id}' "
                    f"gst_mode '{book['gst_mode']}'."
                ),
                expected=str(book["gst_mode"]),
                actual=boq.gst_mode,
            )
        )

    effective_wastage_on = bool(
        (boq.wastage_enabled if enable_wastage is None else enable_wastage)
        or (book["wastage_enabled"] if book else False)
    )
    if enable_wastage is not None and boq.wastage_enabled != effective_wastage_on:
        issues.append(
            ValidationIssue(
                severity="error",
                code="WASTAGE_MISMATCH",
                message=(
                    f"BOQ wastage_enabled={boq.wastage_enabled} conflicts with expected "
                    f"wastage_enabled={effective_wastage_on} for rate book '{rb_id}'."
                ),
                expected=str(effective_wastage_on),
                actual=str(boq.wastage_enabled),
            )
        )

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

    # Emit audit warning when human reviewer excluded non-billable elements.
    if excluded_set:
        issues.append(
            ValidationIssue(
                severity="warning",
                code="HITL_EXCLUDED_NON_BILLABLE",
                message=(
                    f"Human reviewer excluded {len(excluded_set)} non-billable element(s): "
                    f"{', '.join(sorted(excluded_set))}."
                ),
            )
        )

    # Feature 011 (N-H4): drop/collapse/OCR-skip and scale/dimension-anomaly
    # telemetry (e.g. SCALE_AUTO_NORMALIZED) is a HITL gate, not a footnote.
    # Threshold is any such warning: dropped geometry cannot be priced or
    # retried back into existence, and a re-derived scale must be confirmed,
    # so a human must acknowledge the shortfall/anomaly.
    drop_warns = intake_drop_warnings(list(inventory.warnings or []))
    if drop_warns and not intake_drops_acknowledged:
        issues.append(
            ValidationIssue(
                severity="error",
                code="INTAKE_DROPS_REVIEW",
                message=(
                    "Intake dropped/skipped geometry or OCR, or reported "
                    f"scale/dimension anomalies ({len(drop_warns)} warning(s)); "
                    "BOQ may undercount or be mis-scaled and requires human "
                    "review: " + "; ".join(drop_warns)
                ),
                expected="human acknowledgement of intake drops/anomalies",
                actual=f"{len(drop_warns)} gating warning(s)",
            )
        )

    # Feature 010 (H8): Fail-fast escalation for zero-geometry DXFs AND empty PDFs
    # (keeps SCALE_UNKNOWN_REVIEW intact when units_detected == 'unknown').
    if not inventory.elements and inventory.units_detected != "unknown":
        inv_warns = list(inventory.warnings or [])
        if any(w.startswith("PDF_LLM_TIMEOUT") for w in inv_warns):
            no_el_msg = (
                "PDF structured intake timed out (PDF_LLM_TIMEOUT) before billable elements "
                "could be extracted; human review required."
            )
        elif any(w.startswith(("OCR_SUBPROCESS_TIMEOUT", "OCR_SUBPROCESS_CRASHED")) for w in inv_warns):
            no_el_msg = (
                "OCR subprocess timed out or crashed (OCR_SUBPROCESS_TIMEOUT) before elements "
                "could be extracted; human review required."
            )
        else:
            no_el_msg = (
                "Drawing contains zero billable architectural elements (blank/cover/annotation-only sheet); "
                "human review required."
            )
        issues.append(
            ValidationIssue(
                severity="error",
                code="NO_ELEMENTS_REVIEW",
                message=no_el_msg,
            )
        )
        return False, issues, 0.0, 0.0

    has_billable_elements = any(el.element_id not in excluded_set for el in inventory.elements)
    if has_billable_elements and not boq.items and not unresolved_set:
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
    seen_direct_ids: set[str] = set()
    seen_assembly_parents: set[str] = set()
    seen_child_pairs: set[tuple[str, str]] = set()
    children_by_parent: dict[str, list[Any]] = {}
    inventory_by_id = {el.element_id: el for el in inventory.elements}
    cont_pct_d = Decimal(str(boq.contingency_pct))
    seen_ambig_msgs: set[str] = set()

    # Feature 010 (#14): Surface any AMBIGUOUS_RATE_MATCH assumptions as visible validation warnings.
    for assump in boq.assumptions:
        if "AMBIGUOUS_RATE_MATCH" in assump and assump not in seen_ambig_msgs:
            seen_ambig_msgs.add(assump)
            issues.append(
                ValidationIssue(
                    severity="warning",
                    code="AMBIGUOUS_RATE_MATCH",
                    message=assump,
                )
            )

    for item in boq.items:
        # 0. Fabricated & duplicate element checks
        if item.parent_element_id is None:
            src_el = inventory_by_id.get(item.element_id)
            if src_el is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ELEMENT_FABRICATED",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: element_id '{item.element_id}' does not exist "
                            "in RawCADInventory."
                        ),
                    )
                )
            if item.element_id in seen_direct_ids or item.element_id in seen_assembly_parents:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="DUPLICATE_ELEMENT_BILLING",
                        item_no=item.item_no,
                        message=f"Item {item.item_no}: element_id '{item.element_id}' is billed more than once.",
                    )
                )
            seen_direct_ids.add(item.element_id)
            covered_element_ids.add(item.element_id)
        else:
            parent_id = item.parent_element_id
            src_el = inventory_by_id.get(parent_id)
            if src_el is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ELEMENT_FABRICATED",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: parent_element_id '{parent_id}' does not exist "
                            "in RawCADInventory."
                        ),
                    )
                )
            if parent_id in seen_direct_ids:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="DUPLICATE_ELEMENT_BILLING",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: element_id '{parent_id}' is billed both directly "
                            "and via assembly expansion."
                        ),
                    )
                )
            pair = (parent_id, item.rate_code)
            if pair in seen_child_pairs:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="DUPLICATE_ELEMENT_BILLING",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: duplicate assembly child '{item.rate_code}' "
                            f"for parent '{parent_id}'."
                        ),
                    )
                )
            seen_child_pairs.add(pair)
            seen_assembly_parents.add(parent_id)
            children_by_parent.setdefault(parent_id, []).append(item)
            covered_element_ids.add(parent_id)
            # Feature 010 (H2): Assembly child element_id must be synthetic (scoped to parent_id:)
            # and must NEVER collide with or mark another real RawCADInventory element as covered.
            if item.element_id in inventory_by_id:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ASSEMBLY_CHILD_ID_INVALID",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: assembly child element_id '{item.element_id}' "
                            "collides with a real RawCADInventory element."
                        ),
                    )
                )
            elif not item.element_id.startswith(f"{parent_id}:"):
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ASSEMBLY_CHILD_ID_INVALID",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no}: assembly child element_id '{item.element_id}' "
                            f"must be synthetic and scoped to parent '{parent_id}:'."
                        ),
                    )
                )

        # Feature 011 (N-H5): an excluded element must never be billed, directly
        # or as an assembly parent.
        if item.element_id in excluded_set or (
            item.parent_element_id is not None and item.parent_element_id in excluded_set
        ):
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="EXCLUDED_ELEMENT_BILLED",
                    item_no=item.item_no,
                    message=(
                        f"Item {item.item_no}: element "
                        f"'{item.parent_element_id or item.element_id}' was excluded as "
                        "non-billable but is billed in the BOQ."
                    ),
                )
            )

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
        expected_line_gst_d = (line_taxable_d * Decimal(str(item.gst_pct)) / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        recomputed_slab_tax_d += expected_line_gst_d
        # Feature 010 (C2 Option A): Unconditionally verify per-line gst_amount across both flat & category_slab.
        if abs(float(expected_line_gst_d) - item.gst_amount) > 0.02:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="MATH_LINE_GST_MISMATCH",
                    item_no=item.item_no,
                    message=(
                        f"Item {item.item_no} ({item.rate_code}): gst_amount {item.gst_amount:.2f} "
                        f"differs from expected {float(expected_line_gst_d):.2f}."
                    ),
                    expected=f"{float(expected_line_gst_d):.2f}",
                    actual=f"{item.gst_amount:.2f}",
                )
            )

        # Feature 010 (H1): Scope override relaxation STRICTLY to overridden element_ids (never global).
        is_item_overridden = bool(
            allow_rate_override
            and (
                item.element_id in override_set
                or (item.parent_element_id is not None and item.parent_element_id in override_set)
            )
        )

        # 2. Rate database integrity scoped to active rate_book_id (provisional allowed only on overridden item)
        db_row = get_rate_by_code(
            item.rate_code, rate_book_id=rb_id, include_provisional=is_item_overridden
        )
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
            if not is_item_overridden and abs(float(db_row["unit_rate"]) - item.unit_rate) > LINE_TOLERANCE:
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
            if not is_item_overridden and str(db_row["category"]).lower() != item.category.lower():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="CATEGORY_MISMATCH",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.rate_code}): category '{item.category}' "
                            f"does not match rates.db category '{db_row['category']}'."
                        ),
                        expected=str(db_row["category"]),
                        actual=item.category,
                    )
                )

            # Wastage validation against active enable_wastage + rate row wastage_pct
            expected_wastage_pct = float(db_row.get("wastage_pct", 0.0)) if effective_wastage_on else 0.0
            expected_wastage_qty = _q4(
                Decimal(str(item.quantity)) * Decimal(str(expected_wastage_pct)) / Decimal("100")
            )
            if (
                abs(item.wastage_pct - expected_wastage_pct) > 1e-4
                or abs(item.wastage_qty - expected_wastage_qty) > QTY_TOLERANCE
            ):
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="WASTAGE_MISMATCH",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.rate_code}): expected wastage "
                            f"{expected_wastage_pct}% ({expected_wastage_qty}), got "
                            f"{item.wastage_pct}% ({item.wastage_qty})."
                        ),
                        expected=f"{expected_wastage_pct}%/{expected_wastage_qty}",
                        actual=f"{item.wastage_pct}%/{item.wastage_qty}",
                    )
                )

            # Per-line GST % validation against rate book gst_mode
            if book is not None:
                expected_gst_pct = (
                    float(db_row.get("gst_pct", book["default_gst_pct"]))
                    if book["gst_mode"] == "category_slab"
                    else float(book["default_gst_pct"])
                )
                if abs(item.gst_pct - expected_gst_pct) > 1e-4:
                    issues.append(
                        ValidationIssue(
                            severity="error",
                            code="GST_PCT_MISMATCH",
                            item_no=item.item_no,
                            message=(
                                f"Item {item.item_no} ({item.rate_code}): gst_pct {item.gst_pct}% "
                                f"does not match '{rb_id}' ({book['gst_mode']}) expected {expected_gst_pct}%."
                            ),
                            expected=f"{expected_gst_pct:.2f}",
                            actual=f"{item.gst_pct:.2f}",
                        )
                    )

        # 3. Direct element alignment: unit, category, and quantity vs RawCADInventory
        # (Relaxed strictly for element_ids explicitly approved with allow_unit_override=True;
        # db_row["unit"] == item.unit, math, fabricated ID, dedup, and currency remain STRICT.)
        is_unit_overridden = bool(
            item.parent_element_id is None and is_item_overridden and allow_unit_override
        )
        if item.parent_element_id is None and src_el is not None:
            amb = find_best_rate(
                src_el.category,
                src_el.subtype,
                src_el.unit,
                rate_book_id=rb_id,
                allow_fallback=False,
            )
            if amb is not None and amb.get("ambiguous") and amb.get("rate_code") == item.rate_code:
                amb_msg = str(amb.get("ambiguity_warning") or f"AMBIGUOUS_RATE_MATCH: {item.rate_code}")
                if amb_msg not in seen_ambig_msgs:
                    seen_ambig_msgs.add(amb_msg)
                    issues.append(
                        ValidationIssue(
                            severity="warning",
                            code="AMBIGUOUS_RATE_MATCH",
                            item_no=item.item_no,
                            message=amb_msg,
                        )
                    )
        if item.parent_element_id is None and src_el is not None and not is_unit_overridden:
            if src_el.unit != item.unit:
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
            if src_el.category.lower() != item.category.lower():
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="CATEGORY_MISMATCH",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.element_id}): category '{item.category}' "
                            f"does not match extracted element category '{src_el.category}'."
                        ),
                        expected=src_el.category,
                        actual=item.category,
                    )
                )
            if abs(item.quantity - src_el.quantity) > QTY_TOLERANCE:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="INVENTORY_QTY_MISMATCH",
                        item_no=item.item_no,
                        message=(
                            f"Item {item.item_no} ({item.element_id}): quantity {item.quantity} "
                            f"does not match extracted element quantity {src_el.quantity}."
                        ),
                        expected=f"{src_el.quantity:.4f}",
                        actual=f"{item.quantity:.4f}",
                    )
                )

    # 3b. Assembly completeness, category match, and multiplier verification per parent element
    for parent_id, child_items in children_by_parent.items():
        src_el = inventory_by_id.get(parent_id)
        asm_codes = {it.assembly_code for it in child_items if it.assembly_code}
        if not asm_codes:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="ASSEMBLY_INCOMPLETE",
                    item_no=child_items[0].item_no,
                    message=f"Expanded children for '{parent_id}' are missing assembly_code metadata.",
                )
            )
            continue
        if len(asm_codes) > 1:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="DUPLICATE_ELEMENT_BILLING",
                    item_no=child_items[0].item_no,
                    message=f"Element '{parent_id}' mixes multiple assemblies: {sorted(asm_codes)}.",
                )
            )
            continue
        asm_code = next(iter(asm_codes))
        asm = get_assembly(asm_code, rate_book_id=rb_id)
        if asm is None:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="ASSEMBLY_MEMBER_MISSING",
                    item_no=child_items[0].item_no,
                    message=f"Assembly '{asm_code}' not found in rate book '{rb_id}'.",
                )
            )
            continue
        if src_el is not None and str(asm.get("category", "")).lower() != src_el.category.lower():
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="ASSEMBLY_CATEGORY_MISMATCH",
                    item_no=child_items[0].item_no,
                    message=(
                        f"Assembly '{asm_code}' (category '{asm.get('category')}') does not match "
                        f"element '{parent_id}' category '{src_el.category}'."
                    ),
                    expected=src_el.category,
                    actual=str(asm.get("category")),
                )
            )
        expected_members = {m["child_rate_code"]: m for m in asm["members"]}
        for mem_code, mem in expected_members.items():
            if mem.get("child_unit_rate") is None:
                issues.append(
                    ValidationIssue(
                        severity="error",
                        code="ASSEMBLY_MEMBER_MISSING",
                        item_no=child_items[0].item_no,
                        message=(
                            f"Assembly '{asm_code}' references missing child "
                            f"'{mem_code}' in '{rb_id}'."
                        ),
                    )
                )
        actual_codes = {it.rate_code for it in child_items}
        missing_codes = sorted(set(expected_members) - actual_codes)
        extra_codes = sorted(actual_codes - set(expected_members))
        if missing_codes or extra_codes:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="ASSEMBLY_INCOMPLETE",
                    item_no=child_items[0].item_no,
                    message=(
                        f"Assembly '{asm_code}' on '{parent_id}' mismatch: "
                        f"missing={missing_codes}, extra={extra_codes}."
                    ),
                    expected=str(sorted(expected_members)),
                    actual=str(sorted(actual_codes)),
                )
            )
        if src_el is not None:
            for ch in child_items:
                mem = expected_members.get(ch.rate_code)
                if mem is None:
                    continue
                if ch.rate_code.upper().startswith(("PLS-", "PNT-")) and src_el.net_area_m2 is not None:
                    base_qty = src_el.net_area_m2
                else:
                    base_qty = src_el.quantity
                expected_qty = _q4(Decimal(str(base_qty)) * Decimal(str(mem["qty_multiplier"])))
                if abs(ch.quantity - expected_qty) > QTY_TOLERANCE:
                    issues.append(
                        ValidationIssue(
                            severity="error",
                            code="ASSEMBLY_MULTIPLIER_MISMATCH",
                            item_no=ch.item_no,
                            message=(
                                f"Item {ch.item_no} ({ch.rate_code} in {asm_code}): expected qty "
                                f"{expected_qty} ({mem['qty_multiplier']}x {base_qty}), got {ch.quantity}."
                            ),
                            expected=f"{expected_qty:.4f}",
                            actual=f"{ch.quantity:.4f}",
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
        expected_eff_tax_pct = (
            _q2(Decimal(str(expected_tax)) * Decimal("100") / Decimal(str(taxable_base)))
            if taxable_base > 0
            else 0.0
        )
        if abs(boq.tax_pct - expected_eff_tax_pct) > 0.05:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="GST_PCT_MISMATCH",
                    message=(
                        f"BOQ category_slab effective tax_pct {boq.tax_pct}% does not match "
                        f"expected effective rate {expected_eff_tax_pct:.2f}%."
                    ),
                    expected=f"{expected_eff_tax_pct:.2f}",
                    actual=f"{boq.tax_pct:.2f}",
                )
            )
    else:
        if book is not None and abs(boq.tax_pct - float(book["default_gst_pct"])) > 1e-4:
            issues.append(
                ValidationIssue(
                    severity="error",
                    code="GST_PCT_MISMATCH",
                    message=(
                        f"BOQ flat tax_pct {boq.tax_pct}% does not match rate book '{rb_id}' "
                        f"default_gst_pct {book['default_gst_pct']}%."
                    ),
                    expected=f"{float(book['default_gst_pct']):.2f}",
                    actual=f"{boq.tax_pct:.2f}",
                )
            )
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

    # 4. Element coverage check (skip elements escalated via CATALOG_MISS_REVIEW or excluded non-billable)
    for el in inventory.elements:
        if el.element_id not in covered_element_ids and el.element_id not in unresolved_set and el.element_id not in excluded_set:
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

    try:
        llm = build_chat_ollama(temperature=0.0)
        chain = AUDIT_PROMPT | llm.with_structured_output(SemanticAuditResult, method="json_schema")
    except Exception as exc:
        logger.error("LLM semantic audit initialization failed (failing closed): %s", exc)
        return SemanticAuditResult(
            audit_passed=False,
            issues=[
                ValidationIssue(
                    severity="error",
                    code="AUDIT_LLM_ERROR",
                    message=f"Semantic audit failed closed during initialization: {exc}",
                )
            ],
            summary="Semantic audit init error (fail closed).",
        )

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
            logger.error("LLM semantic audit batch %d/%d failed (failing closed): %s", idx, len(chunks), exc)
            overall_ok = False
            all_issues.append(
                ValidationIssue(
                    severity="error",
                    code="AUDIT_LLM_ERROR",
                    message=f"Semantic audit batch {idx}/{len(chunks)} failed closed due to runtime error: {exc}",
                )
            )
            summaries.append(f"B{idx}: error")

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
    allow_unit_override: bool = False,
    overridden_element_ids: list[str] | None = None,
    rate_book_id: str | None = None,
    unresolved_elements: list[str] | None = None,
    excluded_element_ids: list[str] | None = None,
    enable_wastage: bool | None = None,
    intake_drops_acknowledged: bool = False,
) -> ValidationReport:
    """Execute the full Validator Gate: pure Python checks first, then optional batched LLM audit."""
    math_passed, issues, recomputed_sub, recomputed_grand = run_deterministic_validation(
        inventory,
        boq,
        allow_rate_override=allow_rate_override,
        allow_unit_override=allow_unit_override,
        overridden_element_ids=overridden_element_ids,
        rate_book_id=rate_book_id,
        unresolved_elements=unresolved_elements,
        excluded_element_ids=excluded_element_ids,
        enable_wastage=enable_wastage,
        intake_drops_acknowledged=intake_drops_acknowledged,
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
            intake_warnings=list(inventory.warnings or []),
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
            intake_warnings=list(inventory.warnings or []),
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
        intake_warnings=list(inventory.warnings or []),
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

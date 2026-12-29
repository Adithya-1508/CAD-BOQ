"""Deep Agents autonomous BOQ Estimator Subagent (Feature 001 upgraded).

Key architectural guarantees:
  - ZERO arithmetic performed by qwen2.5:3b: LLM emits mapping-only BOQSelectionDraft
    (element_id, rate_code, quantity, unit, notes, unresolved). Pure Python (Decimal
    ROUND_HALF_UP) computes wastage, line totals, GST (flat or category_slab), contingency,
    subtotals, and grand totals.
  - Deterministic trade/zone map-reduce partitioning sized for num_ctx=4096 (sequential
    execution, pure Python merge & cross-footing).
  - Diff-only repair loops: retries send ONLY failing BOQLineItem subsets and patch
    repaired items back without mutating passing items.
  - Fail-fast catalog miss escalation: out-of-catalog specialty items emit
    unresolved_elements + catalog_miss_hints (no silent fallback to OTHER-MISC).
  - Preserves create_deep_agent() + StateBackend() + explicit TodoListMiddleware()
    (verified absent by default in deepagents==0.7.56).
"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import datetime, timezone
from decimal import ROUND_HALF_UP, Decimal
from typing import Any, Literal

from deepagents import create_deep_agent
from deepagents.backends import StateBackend
from deepagents.middleware import FilesystemMiddleware
from dotenv import load_dotenv
from langchain.agents.middleware import TodoListMiddleware
from langchain.agents.middleware.types import AgentMiddleware
from langchain_core.messages import AIMessage, HumanMessage, SystemMessage, ToolMessage
from langchain_core.prompts import ChatPromptTemplate
from langchain_core.utils.function_calling import convert_to_openai_tool
from pydantic import BaseModel, ConfigDict, Field, create_model

from gpu_guard import build_chat_ollama, safe_env_int
from rates_db import (
    DEFAULT_RATE_BOOK_ID,
    batch_search_rate_catalog,
    find_assembly_for_element,
    find_best_rate,
    find_exact_rate,
    get_assembly,
    get_catalog_hints,
    get_rate_book,
    get_rate_by_code,
    lookup_rate_assembly,
    prefetch_shortlist,
)
from schemas import (
    BOQEstimate,
    BOQLineItem,
    BOQLineSelection,
    BOQPartition,
    BOQSelectionDraft,
    ExtractedElement,
    RawCADInventory,
)

load_dotenv()
logger = logging.getLogger(__name__)

_TRADE_ORDER: dict[str, int] = {
    "wall": 0,
    "slab": 1,
    "room": 2,
    "flooring": 3,
    "ceiling": 4,
    "door": 5,
    "window": 6,
    "fixture": 7,
    "other": 8,
}

BOQ_ESTIMATOR_PROMPT = """You are a fast Quantity Surveyor Planning & Lookup Agent (zero arithmetic, NO JSON output).
Each row already includes its pre-fetched FTS5 `best_match` and top-3 `allowed_rate_codes`.
1. Call `write_todos` ONCE with a 2-step plan (`Verify shortlist -> READY for Phase B`). Never update todos again.
2. Call `batch_search_rate_catalog` (at most once) ONLY if a row has `NONE` candidates, or `lookup_rate_assembly` if needed.
3. Reply with ONLY the single word `READY`. Do NOT emit JSON, markdown tables, or element lists."""

# Minimal Phase A tool subset keeping outbound prompt strictly < 2048 tokens on qwen2.5:3b (num_ctx=4096).
PHASE_A_RATE_TOOLS = [batch_search_rate_catalog, lookup_rate_assembly]
PHASE_A_ALLOWED_TOOL_NAMES = frozenset({"write_todos", "batch_search_rate_catalog", "lookup_rate_assembly"})
PHASE_A_TODO_SYSTEM_PROMPT = "Call write_todos ONCE with a 2-step plan before emitting JSON."
PHASE_A_TODO_TOOL_DESC = "Record a 2-step plan (call once)."


class _SlimPhaseAMiddleware(AgentMiddleware):
    """Strip unused Filesystem/SubAgent tools & bloat prompts right before calling qwen2.5:3b."""

    name = "SlimPhaseAMiddleware"

    @staticmethod
    def _trim_request(request: Any) -> Any:
        raw_tools = list(getattr(request, "tools", None) or [])
        filtered_tools = [
            t
            for t in raw_tools
            if (getattr(t, "name", None) or (t.get("function", {}).get("name") if isinstance(t, dict) else None))
            in PHASE_A_ALLOWED_TOOL_NAMES
        ]
        compact_sys = SystemMessage(content=f"{BOQ_ESTIMATOR_PROMPT}\n\n{PHASE_A_TODO_SYSTEM_PROMPT}")
        return request.override(tools=filtered_tools, system_message=compact_sys)

    def wrap_model_call(self, request: Any, handler: Any) -> Any:
        return handler(self._trim_request(request))

    async def awrap_model_call(self, request: Any, handler: Any) -> Any:
        return await handler(self._trim_request(request))


def _dec(value: Any) -> Decimal:
    return Decimal(str(value))


def _q2(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _q4(value: Decimal) -> float:
    return float(value.quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP))


def _make_virtual_file(content: str) -> dict[str, Any]:
    now = datetime.now(timezone.utc).isoformat()
    return {
        "content": content.splitlines(),
        "created_at": now,
        "modified_at": now,
    }


def _read_virtual_file_text(files: dict[str, Any], path: str) -> str | None:
    entry = files.get(path)
    if entry is None:
        return None
    if isinstance(entry, str):
        return entry
    if isinstance(entry, dict):
        content = entry.get("content")
        if isinstance(content, list):
            return "\n".join(str(line) for line in content)
        if isinstance(content, str):
            return content
    return None


def _extract_json_block(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    text = text.strip()
    fence = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, flags=re.DOTALL | re.IGNORECASE)
    candidate = fence.group(1) if fence else None
    if candidate is None:
        start = text.find("{")
        end = text.rfind("}")
        if start != -1 and end > start:
            candidate = text[start : end + 1]
    if not candidate:
        return None
    try:
        parsed = json.loads(candidate)
        return parsed if isinstance(parsed, dict) else None
    except json.JSONDecodeError:
        return None


def _require_rate_book(rate_book_id: str) -> dict[str, Any]:
    book = get_rate_book(rate_book_id)
    if book is None:
        raise ValueError(f"Unknown rate_book_id: {rate_book_id}")
    return book


def _dedupe_elements(elements: list[ExtractedElement]) -> list[ExtractedElement]:
    """Deterministically deduplicate duplicate CAD element_ids (first occurrence wins)."""
    seen_ids: set[str] = set()
    unique: list[ExtractedElement] = []
    for el in elements:
        if el.element_id in seen_ids:
            logger.warning("Duplicate element_id '%s' skipped to prevent double-billing.", el.element_id)
            continue
        seen_ids.add(el.element_id)
        unique.append(el)
    return unique


def partition_inventory(
    inventory: RawCADInventory,
    max_items: int = 12,
) -> list[tuple[BOQPartition, list[ExtractedElement]]]:
    """Deterministically partition inventory by (trade, zone) capped at max_items per batch."""
    limit = max(1, int(max_items))
    unique_elements = _dedupe_elements(inventory.elements)

    if len(unique_elements) <= limit:
        ordered = sorted(
            unique_elements,
            key=lambda e: (_TRADE_ORDER.get(e.category, 99), e.zone, e.element_id),
        )
        part = BOQPartition(
            partition_id="P-001",
            trade="mixed",
            zone="ALL",
            element_ids=[e.element_id for e in ordered],
            element_count=len(ordered),
        )
        return [(part, ordered)]

    groups: dict[tuple[str, str], list[ExtractedElement]] = {}
    for el in unique_elements:
        key = (el.category, el.zone or "DEFAULT")
        groups.setdefault(key, []).append(el)

    sorted_keys = sorted(groups.keys(), key=lambda k: (_TRADE_ORDER.get(k[0], 99), k[1]))
    partitions: list[tuple[BOQPartition, list[ExtractedElement]]] = []
    seq = 1
    for trade, zone in sorted_keys:
        els = sorted(groups[(trade, zone)], key=lambda e: e.element_id)
        for offset in range(0, len(els), limit):
            chunk = els[offset : offset + limit]
            part = BOQPartition(
                partition_id=f"P-{seq:03d}",
                trade=trade,  # type: ignore[arg-type]
                zone=zone,
                element_ids=[e.element_id for e in chunk],
                element_count=len(chunk),
            )
            partitions.append((part, chunk))
            seq += 1
    return partitions


def _recompute_totals(
    items: list[BOQLineItem],
    *,
    book: dict[str, Any],
    contingency_pct: float = 5.0,
) -> tuple[list[BOQLineItem], float, float, float, float, float]:
    """Deterministically cross-foot line items, contingency, GST (flat or category_slab), and grand total."""
    cont_pct = _dec(contingency_pct)
    gst_mode = book["gst_mode"]
    default_gst_pct = _dec(book["default_gst_pct"])

    subtotal_d = Decimal("0.00")
    recomputed_items: list[BOQLineItem] = []

    for idx, item in enumerate(items, start=1):
        subtotal_d += _dec(item.total_price)
        recomputed_items.append(item.model_copy(update={"item_no": idx}))

    subtotal_d = subtotal_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    contingency_d = (subtotal_d * cont_pct / Decimal("100")).quantize(
        Decimal("0.01"), rounding=ROUND_HALF_UP
    )
    taxable_base_d = subtotal_d + contingency_d

    if gst_mode == "category_slab":
        tax_sum_d = Decimal("0.00")
        final_items: list[BOQLineItem] = []
        for item in recomputed_items:
            line_taxable = _dec(item.total_price) * (Decimal("1") + cont_pct / Decimal("100"))
            item_gst = (line_taxable * _dec(item.gst_pct) / Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            tax_sum_d += item_gst
            final_items.append(item.model_copy(update={"gst_amount": float(item_gst)}))
        tax_d = tax_sum_d.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
        effective_tax_pct = (
            _q2(tax_d * Decimal("100") / taxable_base_d) if taxable_base_d > 0 else 0.0
        )
        recomputed_items = final_items
    else:
        tax_d = (taxable_base_d * default_gst_pct / Decimal("100")).quantize(
            Decimal("0.01"), rounding=ROUND_HALF_UP
        )
        effective_tax_pct = float(default_gst_pct)
        final_items = []
        for item in recomputed_items:
            line_taxable = _dec(item.total_price) * (Decimal("1") + cont_pct / Decimal("100"))
            item_gst = (line_taxable * default_gst_pct / Decimal("100")).quantize(
                Decimal("0.01"), rounding=ROUND_HALF_UP
            )
            final_items.append(
                item.model_copy(update={"gst_pct": float(default_gst_pct), "gst_amount": float(item_gst)})
            )
        recomputed_items = final_items

    grand_d = (subtotal_d + contingency_d + tax_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    return (
        recomputed_items,
        float(subtotal_d),
        float(contingency_d),
        effective_tax_pct,
        float(tax_d),
        float(grand_d),
    )


def _price_single_rate(
    *,
    item_no: int,
    element_id: str,
    rate_row: dict[str, Any],
    category: str,
    quantity: float,
    zone: str,
    book: dict[str, Any],
    wastage_on: bool,
    source_note: str,
    parent_element_id: str | None = None,
    assembly_code: str | None = None,
) -> BOQLineItem:
    qty_d = _dec(quantity)
    raw_wastage_pct = _dec(rate_row.get("wastage_pct", 0.0)) if wastage_on else Decimal("0")
    wastage_qty_d = (qty_d * raw_wastage_pct / Decimal("100")).quantize(
        Decimal("0.0001"), rounding=ROUND_HALF_UP
    )
    billable_qty_d = (qty_d + wastage_qty_d).quantize(Decimal("0.0001"), rounding=ROUND_HALF_UP)
    unit_rate_d = _dec(rate_row["unit_rate"]).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    total_d = (billable_qty_d * unit_rate_d).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
    gst_pct = (
        float(rate_row.get("gst_pct", book["default_gst_pct"]))
        if book["gst_mode"] == "category_slab"
        else float(book["default_gst_pct"])
    )

    return BOQLineItem(
        item_no=item_no,
        element_id=element_id,
        rate_code=rate_row["rate_code"],
        description=rate_row["description"],
        category=category,  # type: ignore[arg-type]
        unit=rate_row["unit"],
        quantity=float(qty_d),
        unit_rate=float(unit_rate_d),
        total_price=float(total_d),
        source_note=source_note,
        wastage_pct=float(raw_wastage_pct),
        wastage_qty=float(wastage_qty_d),
        gst_pct=gst_pct,
        gst_amount=0.0,
        parent_element_id=parent_element_id,
        assembly_code=assembly_code,
        rate_book_id=book["rate_book_id"],
        zone=zone,
    )


def compute_boq_from_selections(
    selections: list[BOQLineSelection],
    inventory: RawCADInventory,
    *,
    project_name: str,
    currency: str | None = None,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    expand_assemblies: bool = False,
    enable_wastage: bool = False,
    contingency_pct: float = 5.0,
    partition_count: int = 1,
    diagnostics: dict[str, Any] | None = None,
    track_omissions: bool = False,
) -> tuple[BOQEstimate, list[str], dict[str, list[dict[str, Any]]]]:
    """Pure Python deterministic costing engine turning mapping selections into a verified BOQEstimate.

    Returns (boq_estimate, unresolved_elements, catalog_miss_hints).
    Optional `diagnostics` dict receives `bridge_substitutions` and `ambiguity_warnings` (Feature 010).
    """
    book = _require_rate_book(rate_book_id)
    effective_currency = (currency or book["currency"]).strip().upper()
    book_currency = str(book["currency"]).strip().upper()
    if effective_currency != book_currency:
        raise ValueError(
            f"Currency mismatch: requested '{effective_currency}' but rate book "
            f"'{rate_book_id}' is denominated in '{book_currency}'. "
            "FX conversion is not supported; pass matching currency."
        )
    wastage_on = bool(enable_wastage or book["wastage_enabled"])

    selection_by_el: dict[str, BOQLineSelection] = {sel.element_id: sel for sel in selections}
    items: list[BOQLineItem] = []
    unresolved_elements: list[str] = []
    catalog_miss_hints: dict[str, list[dict[str, Any]]] = {}
    bridge_subs: list[dict[str, Any]] = []
    ambiguity_warnings: list[str] = []
    any_assembly_expanded = False

    ordered_elements = sorted(
        _dedupe_elements(inventory.elements),
        key=lambda e: (_TRADE_ORDER.get(e.category, 99), e.zone, e.element_id),
    )

    for el in ordered_elements:
        sel = selection_by_el.get(el.element_id)

        # Optional composite assembly expansion (e.g. 115mm_brick_wall -> brick + plaster + paint)
        if expand_assemblies:
            asm = None
            if sel is not None and not sel.unresolved and sel.rate_code.upper().startswith("ASM-"):
                candidate_asm = get_assembly(sel.rate_code, rate_book_id=rate_book_id)
                if (
                    candidate_asm is not None
                    and str(candidate_asm.get("category", "")).lower() == el.category.lower()
                ):
                    asm = candidate_asm
                elif candidate_asm is not None:
                    logger.warning(
                        "Rejecting cross-category assembly hint %s (%s) for element %s (%s)",
                        sel.rate_code,
                        candidate_asm.get("category"),
                        el.element_id,
                        el.category,
                    )
            if asm is None:
                candidate_asm = find_assembly_for_element(
                    el.category,
                    el.subtype,
                    el.unit,
                    assembly_hint=el.assembly_hint,
                    rate_book_id=rate_book_id,
                )
                if (
                    candidate_asm is not None
                    and str(candidate_asm.get("category", "")).lower() == el.category.lower()
                ):
                    asm = candidate_asm
                elif candidate_asm is not None:
                    logger.warning(
                        "Rejecting cross-category element assembly_hint %s (%s) for element %s (%s)",
                        el.assembly_hint,
                        candidate_asm.get("category"),
                        el.element_id,
                        el.category,
                    )
            if asm is not None:
                staged_children: list[BOQLineItem] = []
                member_failed = False
                for mem in asm["members"]:
                    child_row = get_rate_by_code(mem["child_rate_code"], rate_book_id=rate_book_id)
                    if child_row is None:
                        member_failed = True
                        break
                    expected_unit = mem.get("unit_override") or child_row["unit"]
                    if child_row["unit"] != expected_unit:
                        member_failed = True
                        break
                    child_code_u = mem["child_rate_code"].upper()
                    # IS 1200 cross-feature rule: masonry core (WALL-*) uses gross area;
                    # plaster/paint finish children (PLS-*, PNT-*) use net_area_m2 when present.
                    if child_code_u.startswith(("PLS-", "PNT-")) and el.net_area_m2 is not None:
                        base_qty = el.net_area_m2
                        area_basis = "net_area_m2"
                    else:
                        base_qty = el.quantity
                        area_basis = "gross_area_m2"
                    child_qty = _q4(_dec(base_qty) * _dec(mem["qty_multiplier"]))
                    staged_children.append(
                        _price_single_rate(
                            item_no=len(items) + len(staged_children) + 1,
                            element_id=f"{el.element_id}:{mem['child_rate_code']}",
                            rate_row=child_row,
                            category=child_row["category"],
                            quantity=child_qty,
                            zone=el.zone,
                            book=book,
                            wastage_on=wastage_on,
                            source_note=(
                                f"Assembly {asm['assembly_code']} ({mem['qty_multiplier']}x {area_basis}): "
                                f"{mem.get('notes', '')}"
                            ).strip(),
                            parent_element_id=el.element_id,
                            assembly_code=asm["assembly_code"],
                        )
                    )
                if not member_failed and staged_children:
                    items.extend(staged_children)
                    any_assembly_expanded = True
                    continue
                # Atomic rollback: discard staged_children so element is never both billed and unresolved.
                unresolved_elements.append(el.element_id)
                catalog_miss_hints[el.element_id] = get_catalog_hints(
                    el.category, el.subtype, el.unit, rate_book_id=rate_book_id
                )
                continue

        # Standard single-line resolution (NO silent fallback to OTHER-MISC)
        rate_row: dict[str, Any] | None = None
        bridge_reason: str | None = None
        explicitly_unresolved = bool(
            sel is not None and (sel.unresolved or sel.rate_code.upper() == "UNRESOLVED")
        )
        if explicitly_unresolved:
            # Respect explicit unresolved flag: only an exact (category, subtype, unit) hit may override it.
            rate_row = find_exact_rate(el.category, el.subtype, el.unit, rate_book_id=rate_book_id)
        else:
            if sel is not None:
                candidate = get_rate_by_code(sel.rate_code, rate_book_id=rate_book_id)
                if (
                    candidate is not None
                    and candidate["unit"] == el.unit
                    and candidate["category"].lower() == el.category.lower()
                ):
                    rate_row = candidate
                elif candidate is not None and candidate["unit"] == el.unit and el.category == "other":
                    rate_row = candidate
                else:
                    bridge_reason = (
                        "unknown_rate_code"
                        if candidate is None
                        else f"incompatible_rate_code({candidate['category']}/{candidate['unit']} vs {el.category}/{el.unit})"
                    )
            elif track_omissions:
                bridge_reason = "omitted_by_agent"

            if rate_row is None:
                # Verify via deterministic exact + FTS5 BM25 search with non-category overlap cutoff.
                rate_row = find_best_rate(
                    el.category,
                    el.subtype,
                    el.unit,
                    rate_book_id=rate_book_id,
                    allow_fallback=False,
                )
                if rate_row is not None and bridge_reason is not None:
                    bridge_subs.append(
                        {
                            "element_id": el.element_id,
                            "requested_rate_code": sel.rate_code if sel is not None else None,
                            "substituted_rate_code": rate_row["rate_code"],
                            "reason": bridge_reason,
                        }
                    )

        if rate_row is not None and rate_row.get("ambiguous"):
            amb_msg = str(
                rate_row.get("ambiguity_warning")
                or f"AMBIGUOUS_RATE_MATCH: element '{el.element_id}' matched multiple candidates; selected '{rate_row['rate_code']}'."
            )
            if amb_msg not in ambiguity_warnings:
                ambiguity_warnings.append(amb_msg)

        if rate_row is None:
            unresolved_elements.append(el.element_id)
            catalog_miss_hints[el.element_id] = get_catalog_hints(
                el.category, el.subtype, el.unit, rate_book_id=rate_book_id
            )
            continue

        note = (
            sel.notes
            if sel is not None and sel.notes
            else f"Matched {el.subtype} via FTS5/rates.db [{rate_book_id}] ({el.source})"
        )
        items.append(
            _price_single_rate(
                item_no=len(items) + 1,
                element_id=el.element_id,
                rate_row=rate_row,
                category=el.category,
                quantity=el.quantity,
                zone=el.zone,
                book=book,
                wastage_on=wastage_on,
                source_note=note,
            )
        )

    final_items, subtotal, contingency_amount, tax_pct, tax_amount, grand_total = _recompute_totals(
        items, book=book, contingency_pct=contingency_pct
    )

    assumptions = [
        f"Rate book: {rate_book_id} ({book['region']} / {book['tier']} / v{book['version']}).",
        f"Currency: {effective_currency}; metric measurement standard.",
        f"GST mode: {book['gst_mode']} (effective {tax_pct:.2f}%); contingency {contingency_pct:.1f}%.",
        f"Wastage enabled: {wastage_on}.",
    ]
    if any_assembly_expanded:
        assumptions.append("Composite construction assemblies expanded into child material/finish lines.")
    if inventory.units_detected == "unknown":
        assumptions.append("WARNING: Drawing units/scale are unknown; manual approval required.")
    if unresolved_elements:
        assumptions.append(
            f"WARNING: Unresolved out-of-catalog elements escalated for HITL review: {', '.join(unresolved_elements)}."
        )
    if bridge_subs:
        sub_summary = ", ".join(
            f"{b['element_id']}:{b['requested_rate_code']}->{b['substituted_rate_code']}"
            for b in bridge_subs[:8]
        )
        assumptions.append(
            f"DETERMINISTIC_BRIDGE_SUBSTITUTION: substituted {len(bridge_subs)} selection(s) via FTS5 ({sub_summary})."
        )
    for amb_msg in ambiguity_warnings:
        assumptions.append(amb_msg)

    if diagnostics is not None:
        diagnostics.setdefault("bridge_substitutions", []).extend(bridge_subs)
        diagnostics.setdefault("ambiguity_warnings", []).extend(ambiguity_warnings)

    boq = BOQEstimate(
        project_name=project_name,
        currency=effective_currency,
        items=final_items,
        subtotal=subtotal,
        contingency_pct=contingency_pct,
        contingency_amount=contingency_amount,
        tax_pct=tax_pct,
        tax_amount=tax_amount,
        grand_total=grand_total,
        assumptions=assumptions,
        rate_book_id=rate_book_id,
        gst_mode=book["gst_mode"],
        wastage_enabled=wastage_on,
        assemblies_expanded=any_assembly_expanded,
        partition_count=max(1, partition_count),
    )
    return boq, unresolved_elements, catalog_miss_hints


def _build_deterministic_selections(
    elements: list[ExtractedElement],
    *,
    rate_book_id: str,
) -> list[BOQLineSelection]:
    """Deterministic FTS5/DB selection bridge when the 3B model omits or malforms selections."""
    selections: list[BOQLineSelection] = []
    for el in elements:
        match = find_best_rate(el.category, el.subtype, el.unit, rate_book_id=rate_book_id, allow_fallback=False)
        if match is None:
            selections.append(
                BOQLineSelection(
                    element_id=el.element_id,
                    rate_code="UNRESOLVED",
                    quantity=el.quantity,
                    unit=el.unit,
                    notes=f"No credible match in {rate_book_id} for {el.category}/{el.subtype} ({el.unit})",
                    confidence=0.0,
                    unresolved=True,
                )
            )
        else:
            selections.append(
                BOQLineSelection(
                    element_id=el.element_id,
                    rate_code=match["rate_code"],
                    quantity=el.quantity,
                    unit=el.unit,
                    notes=f"Matched {el.subtype} via rates.db [{rate_book_id}] ({el.source})",
                    confidence=0.95,
                    unresolved=False,
                )
            )
    return selections


def patch_boq_items(
    existing_boq: BOQEstimate,
    inventory: RawCADInventory,
    repaired_selections: list[BOQLineSelection],
    repair_item_nos: list[int],
    *,
    rate_book_id: str | None = None,
    enable_wastage: bool | None = None,
    diagnostics: dict[str, Any] | None = None,
) -> tuple[BOQEstimate, list[str], dict[str, list[dict[str, Any]]]]:
    """Patch ONLY failing line items (repair_item_nos) and leave passing items byte-for-byte unchanged."""
    rb_id = rate_book_id or existing_boq.rate_book_id
    book = _require_rate_book(rb_id)
    wastage_on = existing_boq.wastage_enabled if enable_wastage is None else bool(enable_wastage or book["wastage_enabled"])

    target_set = set(repair_item_nos)
    sel_by_el = {sel.element_id: sel for sel in repaired_selections}
    inv_by_id = {el.element_id: el for el in inventory.elements}

    unresolved_elements: list[str] = []
    catalog_miss_hints: dict[str, list[dict[str, Any]]] = {}
    bridge_subs: list[dict[str, Any]] = []
    ambiguity_warnings: list[str] = []
    patched_items: list[BOQLineItem] = []

    for item in existing_boq.items:
        if item.item_no not in target_set:
            # Strictly preserve passing items unchanged!
            patched_items.append(item.model_copy())
            continue

        lookup_id = item.parent_element_id or item.element_id
        src_el = inv_by_id.get(lookup_id)
        sel = sel_by_el.get(item.element_id) or sel_by_el.get(lookup_id)

        rate_row: dict[str, Any] | None = None
        bridge_reason: str | None = None
        if sel is not None and not sel.unresolved and sel.rate_code.upper() != "UNRESOLVED":
            candidate = get_rate_by_code(sel.rate_code, rate_book_id=rb_id)
            if candidate is not None and candidate["unit"] == item.unit:
                rate_row = candidate
            elif candidate is not None:
                bridge_reason = f"unit_mismatch({candidate['unit']}!={item.unit})"
                logger.warning(
                    "Diff-only repair rejected unit mismatch for item %d (%s: %s != %s).",
                    item.item_no,
                    candidate["rate_code"],
                    candidate["unit"],
                    item.unit,
                )
            else:
                bridge_reason = "unknown_rate_code"
        elif sel is None:
            bridge_reason = "omitted_by_agent"
        if rate_row is None:
            existing_row = get_rate_by_code(item.rate_code, rate_book_id=rb_id)
            if existing_row is not None and existing_row["unit"] == item.unit:
                rate_row = existing_row
        if rate_row is None and src_el is not None:
            rate_row = find_best_rate(src_el.category, src_el.subtype, item.unit, rate_book_id=rb_id)

        if rate_row is not None and bridge_reason is not None and (sel is None or sel.rate_code != rate_row["rate_code"]):
            bridge_subs.append(
                {
                    "element_id": item.element_id,
                    "requested_rate_code": sel.rate_code if sel is not None else None,
                    "substituted_rate_code": rate_row["rate_code"],
                    "reason": bridge_reason,
                }
            )
        if rate_row is not None and rate_row.get("ambiguous"):
            amb_msg = str(
                rate_row.get("ambiguity_warning")
                or f"AMBIGUOUS_RATE_MATCH: element '{item.element_id}' selected '{rate_row['rate_code']}'."
            )
            if amb_msg not in ambiguity_warnings:
                ambiguity_warnings.append(amb_msg)

        if rate_row is None:
            unresolved_elements.append(lookup_id)
            if src_el is not None:
                catalog_miss_hints[lookup_id] = get_catalog_hints(
                    src_el.category, src_el.subtype, src_el.unit, rate_book_id=rb_id
                )
            patched_items.append(item.model_copy())
            continue

        # Anchor quantity strictly to deterministic CAD source (never trust LLM quantity mutation).
        if item.parent_element_id is None and src_el is not None:
            repaired_qty = src_el.quantity
        else:
            repaired_qty = item.quantity
        patched_items.append(
            _price_single_rate(
                item_no=item.item_no,
                element_id=item.element_id,
                rate_row=rate_row,
                category=item.category,
                quantity=repaired_qty,
                zone=item.zone,
                book=book,
                wastage_on=wastage_on,
                source_note=(sel.notes if sel and sel.notes else f"Patched on diff-only retry ({rb_id})"),
                parent_element_id=item.parent_element_id,
                assembly_code=item.assembly_code,
            )
        )

    final_items, subtotal, contingency_amount, tax_pct, tax_amount, grand_total = _recompute_totals(
        patched_items, book=book, contingency_pct=existing_boq.contingency_pct
    )
    assumptions = list(existing_boq.assumptions)
    if bridge_subs:
        sub_summary = ", ".join(
            f"{b['element_id']}:{b['requested_rate_code']}->{b['substituted_rate_code']}"
            for b in bridge_subs[:8]
        )
        assumptions.append(
            f"DETERMINISTIC_BRIDGE_SUBSTITUTION: patched {len(bridge_subs)} selection(s) via fallback ({sub_summary})."
        )
    for amb_msg in ambiguity_warnings:
        if amb_msg not in assumptions:
            assumptions.append(amb_msg)
    if diagnostics is not None:
        diagnostics.setdefault("bridge_substitutions", []).extend(bridge_subs)
        diagnostics.setdefault("ambiguity_warnings", []).extend(ambiguity_warnings)
    updated_boq = existing_boq.model_copy(
        update={
            "items": final_items,
            "subtotal": subtotal,
            "contingency_amount": contingency_amount,
            "tax_pct": tax_pct,
            "tax_amount": tax_amount,
            "grand_total": grand_total,
            "assumptions": assumptions,
        }
    )
    return updated_boq, unresolved_elements, catalog_miss_hints


def create_boq_deep_agent():
    """Instantiate the slimmed Deep Agent BOQ estimator with explicit TodoListMiddleware (< 2048 tok Phase A)."""
    return create_deep_agent(
        model=build_chat_ollama(temperature=0.0),
        tools=PHASE_A_RATE_TOOLS,
        backend=StateBackend(),
        middleware=[
            FilesystemMiddleware(
                backend=StateBackend(),
                tools=["read_file"],
                system_prompt="",
                custom_tool_descriptions={"read_file": "Read virtual file."},
            ),
            TodoListMiddleware(
                system_prompt=PHASE_A_TODO_SYSTEM_PROMPT,
                tool_description=PHASE_A_TODO_TOOL_DESC,
            ),
            _SlimPhaseAMiddleware(),
        ],
        system_prompt=BOQ_ESTIMATOR_PROMPT,
        name="boq_estimator_deep_agent",
    )


def estimate_phase_a_budget(
    elements: list[ExtractedElement],
    *,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    partition_id: str = "P-001",
    project_name: str = "Budget Check",
) -> dict[str, Any]:
    """Pure-CPU estimate of outbound Phase A tool schemas + system prompt + user batch size."""
    todo_mw = TodoListMiddleware(
        system_prompt=PHASE_A_TODO_SYSTEM_PROMPT,
        tool_description=PHASE_A_TODO_TOOL_DESC,
    )
    active_tools = list(PHASE_A_RATE_TOOLS) + list(todo_mw.tools)
    tool_names = [t.name for t in active_tools]
    tool_chars = sum(len(json.dumps(convert_to_openai_tool(t))) for t in active_tools)
    sys_chars = len(BOQ_ESTIMATOR_PROMPT) + 2 + len(PHASE_A_TODO_SYSTEM_PROMPT)
    shortlist = prefetch_shortlist(elements, rate_book_id=rate_book_id, limit=3)
    user_text = (
        f"partition_id={partition_id} | rate_book_id={rate_book_id} | project={project_name}\n"
        f"Pre-fetched FTS5 top-3 candidates ({len(elements)} elements):\n"
        f"{_format_shortlist_lines(elements, shortlist)}\n"
        "Call write_todos ONCE, then reply with fenced BOQSelectionDraft JSON (no arithmetic)."
    )
    user_chars = len(user_text)
    total_chars = tool_chars + sys_chars + user_chars
    return {
        "tool_names": tool_names,
        "tool_chars": tool_chars,
        "system_chars": sys_chars,
        "user_chars": user_chars,
        "total_chars": total_chars,
        "estimated_tokens": round(total_chars / 4.0),
    }


def _format_shortlist_lines(
    elements: list[ExtractedElement],
    shortlist: dict[str, list[dict[str, Any]]],
) -> str:
    lines: list[str] = []
    for el in elements:
        cands = shortlist.get(el.element_id, [])
        if cands:
            best = f'"{cands[0]["rate_code"]}"'
            cand_str = ", ".join(f'"{c["rate_code"]}"' for c in cands)
        else:
            best = '"UNRESOLVED"'
            cand_str = "NONE (set rate_code=\"UNRESOLVED\", unresolved=true)"
        lines.append(
            f'- element_id="{el.element_id}" | category="{el.category}" | subtype="{el.subtype}" '
            f'| quantity={el.quantity} | unit="{el.unit}" | best_match={best} | allowed_rate_codes=[{cand_str}]'
        )
    return "\n".join(lines)


def _normalize_agent_outcome(
    raw: tuple[Any, ...],
    partition_id: str,
) -> tuple[list[BOQLineSelection], list[dict[str, Any]], list[str], str, dict[str, Any]]:
    """Accept both 4-tuple (legacy test mocks) and 5-tuple (with telemetry dict)."""
    if len(raw) == 5:
        sels, todos, vfs_keys, mode, meta = raw
        return sels, todos, vfs_keys, mode, dict(meta)
    sels, todos, vfs_keys, mode = raw
    return (
        sels,
        todos,
        vfs_keys,
        mode,
        {
            "partition_id": partition_id,
            "mode": mode,
            "fallback_used": "reconciled" in mode or "bridge" in mode,
            "agent_steps": 0,
            "tool_calls": 0,
        },
    )


_SELECTION_FINALIZER_PROMPT = ChatPromptTemplate.from_messages(
    [
        (
            "system",
            "Emit a strictly valid BOQSelectionDraft JSON matching the schema (ZERO arithmetic). "
            "Rules:\n"
            "1. Emit EXACTLY one selection per input row.\n"
            "2. Copy `element_id`, `quantity` (> 0), and `unit` EXACTLY verbatim from each row. "
            "NEVER put a rate_code inside `element_id` and NEVER rename or omit an element.\n"
            "3. Copy `rate_code` as a bare string (NO unit parentheses). "
            "Unless `TOOL LOOKUPS` explicitly overrides a row, set `rate_code` to THAT row's `best_match` "
            "(exact subtype / #1 BM25 hit). NEVER borrow a `rate_code` from another row. "
            "If `best_match` is \"UNRESOLVED\" / `allowed_rate_codes` is NONE, set `rate_code=\"UNRESOLVED\"` "
            "and `unresolved=true` while keeping the row's verbatim `element_id`, `quantity`, and `unit`.\n"
            "4. Never invent rate codes or substitute OTHER-MISC.",
        ),
        (
            "human",
            "partition_id=\"{partition_id}\"\n"
            "INPUT ROWS ({element_count} total):\n{shortlist_text}\n"
            "TOOL LOOKUPS:\n{tool_notes}\n"
            "{retry_note}"
            "Return BOQSelectionDraft with ALL {element_count} input rows.",
        ),
    ]
)


def _synthesize_selections_json_schema(
    *,
    partition_id: str,
    elements: list[ExtractedElement],
    shortlist: dict[str, list[dict[str, Any]]] | None = None,
    shortlist_text: str,
    tool_notes: str,
    prior_errors: list[str] | None,
) -> list[BOQLineSelection]:
    """Constitution Article II enum-constrained BOQSelectionDraft call on qwen2.5:3b.

    Uses dynamic Pydantic Literal[...] enums so Ollama's GBNF grammar makes hallucinated
    rate_codes (e.g., 'WOK-BRK-200') or renamed element_ids (e.g., 'WUL-WALL') impossible.
    """
    retry_note = ""
    if prior_errors:
        retry_note = "REPAIR ERRORS:\n" + "\n".join(f"- {e}" for e in prior_errors[:8]) + "\n"

    schema_cls: type[BaseModel] = BOQSelectionDraft
    if elements and shortlist is not None:
        el_ids = tuple(dict.fromkeys(el.element_id for el in elements))
        # Preserve ranked shortlist order (do NOT sort alphabetically, or WALL-BRK-115 precedes WALL-BRK-200/WALL-DRY-100).
        ordered_codes: list[str] = []
        for el in elements:
            for c in shortlist.get(el.element_id, []):
                rc = c.get("rate_code")
                if rc and str(rc) not in ordered_codes:
                    ordered_codes.append(str(rc))
        if "UNRESOLVED" not in ordered_codes:
            ordered_codes.append("UNRESOLVED")
        allowed_codes_list = ordered_codes
        # Also allow any rate_code returned by tool lookups if present in text.
        if tool_notes:
            for tok in sorted(set(re.findall(r"\b[A-Z]{2,5}-[A-Z0-9-]{2,}\b", tool_notes))):
                if tok not in allowed_codes_list:
                    allowed_codes_list.append(tok)
        allowed_codes = tuple(allowed_codes_list)

        el_id_lit = Literal.__getitem__(el_ids) if len(el_ids) > 1 else Literal.__getitem__(el_ids[0])
        rc_lit = Literal.__getitem__(allowed_codes) if len(allowed_codes) > 1 else Literal.__getitem__(allowed_codes[0])
        units_tuple = tuple(dict.fromkeys(el.unit for el in elements))
        units_lit = Literal.__getitem__(units_tuple) if len(units_tuple) > 1 else Literal.__getitem__(units_tuple[0])

        strict_sel = create_model(
            "StrictBOQLineSelection",
            __config__=ConfigDict(extra="forbid"),
            element_id=(el_id_lit, ...),
            rate_code=(rc_lit, ...),
            quantity=(float, Field(..., gt=0)),
            unit=(units_lit, ...),
            notes=(str, Field(default="")),
            confidence=(float, Field(default=0.85, ge=0.0, le=1.0)),
            unresolved=(bool, Field(default=False)),
        )
        schema_cls = create_model(
            "StrictBOQSelectionDraft",
            __config__=ConfigDict(extra="forbid"),
            partition_id=(str, Field(default=partition_id)),
            selections=(list[strict_sel], Field(default_factory=list)),  # type: ignore[valid-type]
            assumptions=(list[str], Field(default_factory=list)),
        )

    llm = build_chat_ollama(temperature=0.0)
    chain = _SELECTION_FINALIZER_PROMPT | llm.with_structured_output(
        schema_cls, method="json_schema"
    )
    res = chain.invoke(
        {
            "partition_id": partition_id,
            "shortlist_text": shortlist_text,
            "tool_notes": tool_notes[:1500] or "(none)",
            "retry_note": retry_note,
            "element_count": len(elements),
        }
    )
    if res is not None and hasattr(res, "selections"):
        return [BOQLineSelection.model_validate(s.model_dump()) for s in res.selections]
    return []


def _invoke_deep_agent_for_selections(
    *,
    partition_id: str,
    elements: list[ExtractedElement],
    rate_book_id: str,
    project_name: str,
    prior_errors: list[str] | None = None,
    retry_count: int = 0,
) -> tuple[list[BOQLineSelection], list[dict[str, Any]], list[str], str, dict[str, Any]]:
    """Run one bounded sequential Deep Agent pass with pre-fetched FTS5 shortlist."""
    shortlist = prefetch_shortlist(elements, rate_book_id=rate_book_id, limit=3)
    batch_payload = {
        "partition_id": partition_id,
        "rate_book_id": rate_book_id,
        "project_name": project_name,
        "elements": [el.model_dump() for el in elements],
        "fts5_shortlist": shortlist,
    }
    virtual_files: dict[str, Any] = {
        "/workspace/batch_inventory.json": _make_virtual_file(json.dumps(batch_payload, indent=2)),
    }
    if prior_errors:
        virtual_files["/workspace/repair_targets.json"] = _make_virtual_file(
            json.dumps(prior_errors, indent=2)
        )

    shortlist_text = _format_shortlist_lines(elements, shortlist)
    user_prompt = (
        f"partition_id={partition_id} | rate_book_id={rate_book_id} | project={project_name}\n"
        f"Pre-fetched FTS5 top-3 candidates ({len(elements)} elements):\n{shortlist_text}\n"
    )
    if prior_errors:
        user_prompt += (
            f"\nDIFF-ONLY RETRY #{retry_count}. Repair ONLY these errors:\n"
            + "\n".join(f"- {err}" for err in prior_errors[:8])
            + "\n"
        )
    user_prompt += (
        "\nCall write_todos ONCE (and batch_search_rate_catalog ONLY if a row shows NONE). "
        "Then reply with ONLY `READY` — do NOT emit JSON here."
    )

    # Bounded recursion limit (default 24, matching middleware overhead: ~7 steps per tool turn).
    recursion_limit = safe_env_int("DEEPAGENT_RECURSION_LIMIT", 24, min_val=1)
    todos: list[dict[str, Any]] = []
    vfs_keys: list[str] = []
    mode = "deepagent_zero_math"
    selections: list[BOQLineSelection] = []
    fallback_used = False
    agent_steps = 0
    tool_calls_count = 0
    expected_ids = {el.element_id for el in elements}

    try:
        agent = create_boq_deep_agent()
        result = agent.invoke(
            {
                "messages": [HumanMessage(content=user_prompt)],
                "files": virtual_files,
            },
            config={"recursion_limit": recursion_limit},
        )
        msgs = list(result.get("messages") or [])
        agent_steps = sum(1 for m in msgs if isinstance(m, AIMessage))
        tool_calls_count = sum(
            len(getattr(m, "tool_calls", None) or []) for m in msgs if isinstance(m, AIMessage)
        )
        todos = list(result.get("todos") or [])
        files_out = result.get("files") or {}
        vfs_keys = sorted(files_out.keys())

        # Phase A is strictly planning/lookup-only (replies "READY", zero JSON generation).
        # Always finalize via Phase B grammar-constrained method="json_schema" on qwen2.5:3b
        # so double-generation latency is eliminated and ranked Literal enums apply uniformly.
        tool_notes_list = [
            str(m.content)[:500]
            for m in msgs
            if isinstance(m, ToolMessage) and "Updated todo list" not in str(m.content)
        ]
        synthesized = _synthesize_selections_json_schema(
            partition_id=partition_id,
            elements=elements,
            shortlist=shortlist,
            shortlist_text=shortlist_text,
            tool_notes="\n".join(tool_notes_list),
            prior_errors=prior_errors,
        )
        agent_steps += 1
        got_ids = {s.element_id for s in synthesized}
        if synthesized and expected_ids.issubset(got_ids):
            selections = synthesized
            mode = "deepagent_plus_json_schema"
            fallback_used = False
        else:
            logger.warning(
                "json_schema synthesis for %s incomplete (missing=%s); falling back to FTS5 bridge.",
                partition_id,
                sorted(expected_ids - got_ids),
            )
    except Exception as exc:
        logger.warning(
            "Deep Agent partition %s fell back to FTS5 deterministic selection: %s",
            partition_id,
            exc,
        )
        mode = f"deepagent_fts5_reconciled:{type(exc).__name__}"
        fallback_used = True

    if not selections:
        fallback_used = True
        selections = _build_deterministic_selections(elements, rate_book_id=rate_book_id)
        if not mode.startswith("deepagent_fts5_reconciled"):
            mode = "deepagent_plus_fts5_bridge"
        if not todos:
            todos = [
                {"content": f"Pre-fetch FTS5 shortlist for {partition_id}", "status": "completed"},
                {"content": f"Map {len(elements)} elements via FTS5 bridge ({rate_book_id})", "status": "completed"},
            ]
        if not vfs_keys:
            vfs_keys = sorted(virtual_files.keys())

    telemetry = {
        "partition_id": partition_id,
        "mode": mode,
        "fallback_used": fallback_used,
        "agent_steps": agent_steps,
        "tool_calls": tool_calls_count,
    }
    return selections, todos, vfs_keys, mode, telemetry


def run_boq_estimator(
    inventory: RawCADInventory,
    *,
    project_name: str,
    currency: str | None = None,
    validation_errors: list[str] | None = None,
    retry_count: int = 0,
    force_math_fault_once: bool = False,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    expand_assemblies: bool = False,
    enable_wastage: bool = False,
    partition_max_items: int = 12,
    existing_boq: dict[str, Any] | BOQEstimate | None = None,
    repair_item_nos: list[int] | None = None,
) -> dict[str, Any]:
    """Orchestrate sequential partitioned mapping or diff-only retry repair + deterministic Python costing."""
    book = _require_rate_book(rate_book_id)
    effective_currency = currency or book["currency"]
    prior_errors = validation_errors or []

    # Fast-path escalation for unscaled/ambiguous or empty drafts (no wasted Deep Agent spins).
    if inventory.units_detected == "unknown" or not inventory.elements:
        boq, unresolved, hints = compute_boq_from_selections(
            [],
            inventory,
            project_name=project_name,
            currency=effective_currency,
            rate_book_id=rate_book_id,
            expand_assemblies=expand_assemblies,
            enable_wastage=enable_wastage,
            partition_count=1,
        )
        todo_msg = (
            "Escalate unscaled blueprint to human approval"
            if inventory.units_detected == "unknown"
            else "Escalate empty/cover-sheet DXF to human approval"
        )
        return {
            "boq_draft": boq.model_dump(),
            "agent_todos": [{"content": todo_msg, "status": "completed"}],
            "virtual_fs_snapshot": ["/workspace/batch_inventory.json"],
            "agent_mode": "edge_case_fast_path",
            "agent_fallback_used": False,
            "bridge_substitutions": [],
            "agent_steps": 0,
            "partition_telemetry": [],
            "partitions": [],
            "unresolved_elements": unresolved,
            "catalog_miss_hints": hints,
            "selection_draft": {"selections": []},
        }

    # --- Diff-Only Retry Path (Partitioned at partition_max_items to protect num_ctx=4096) ---
    if prior_errors and existing_boq is not None and repair_item_nos:
        prev = (
            existing_boq
            if isinstance(existing_boq, BOQEstimate)
            else BOQEstimate.model_validate(existing_boq)
        )
        target_set = set(repair_item_nos)
        inv_by_id = {el.element_id: el for el in inventory.elements}
        failing_elements: list[ExtractedElement] = []
        el_item_nos: dict[str, set[int]] = {}
        seen_el: set[str] = set()
        for it in prev.items:
            if it.item_no in target_set:
                lookup_id = it.parent_element_id or it.element_id
                el_item_nos.setdefault(lookup_id, set()).add(it.item_no)
                if lookup_id not in seen_el and lookup_id in inv_by_id:
                    seen_el.add(lookup_id)
                    failing_elements.append(inv_by_id[lookup_id])

        chunk_sz = max(1, int(partition_max_items))
        chunks = [
            failing_elements[i : i + chunk_sz]
            for i in range(0, len(failing_elements), chunk_sz)
        ] or [[]]
        single_chunk = len(chunks) == 1

        all_repaired_sels: list[BOQLineSelection] = []
        all_todos: list[dict[str, Any]] = []
        all_vfs_keys: list[str] = []
        repair_telemetry: list[dict[str, Any]] = []
        repair_partitions: list[dict[str, Any]] = []
        modes: list[str] = []
        any_fallback = False
        total_steps = 0

        for idx, chunk in enumerate(chunks, start=1):
            part_id = f"REPAIR-R{retry_count}" if single_chunk else f"REPAIR-R{retry_count}-P{idx:02d}"
            chunk_ids = {e.element_id for e in chunk}
            chunk_item_tokens = {
                f"item {ino}"
                for eid in chunk_ids
                for ino in el_item_nos.get(eid, set())
            }
            if single_chunk:
                chunk_errors = prior_errors
            else:
                chunk_errors = [
                    err
                    for err in prior_errors
                    if any(eid in err for eid in chunk_ids)
                    or any(tok in err.lower() for tok in chunk_item_tokens)
                ]
                if not chunk_errors:
                    chunk_errors = prior_errors[:8]

            raw_out = _invoke_deep_agent_for_selections(
                partition_id=part_id,
                elements=chunk,
                rate_book_id=rate_book_id,
                project_name=project_name,
                prior_errors=chunk_errors,
                retry_count=retry_count,
            )
            c_sels, c_todos, c_vfs, c_mode, c_tel = _normalize_agent_outcome(raw_out, part_id)
            all_repaired_sels.extend(c_sels)
            all_todos.extend(c_todos)
            all_vfs_keys.extend(c_vfs)
            modes.append(c_mode)
            repair_telemetry.append(c_tel)
            any_fallback = any_fallback or bool(c_tel["fallback_used"])
            total_steps += int(c_tel["agent_steps"])
            repair_partitions.append(
                BOQPartition(
                    partition_id=part_id,
                    trade="mixed",
                    zone="DIFF",
                    element_ids=[e.element_id for e in chunk],
                    element_count=len(chunk),
                ).model_dump()
            )

        repair_diagnostics: dict[str, Any] = {}
        patched_boq, unresolved, hints = patch_boq_items(
            prev,
            inventory,
            all_repaired_sels,
            repair_item_nos,
            rate_book_id=rate_book_id,
            enable_wastage=enable_wastage,
            diagnostics=repair_diagnostics,
        )
        repair_bridge_subs = list(repair_diagnostics.get("bridge_substitutions") or [])
        if repair_bridge_subs:
            any_fallback = True
        dedup_vfs = sorted(set(all_vfs_keys))
        return {
            "boq_draft": patched_boq.model_dump(),
            "agent_todos": all_todos,
            "virtual_fs_snapshot": dedup_vfs,
            "agent_mode": f"diff_repair:{modes[0]}" if single_chunk else f"diff_repair:chunked({len(chunks)})",
            "agent_fallback_used": any_fallback,
            "bridge_substitutions": repair_bridge_subs,
            "agent_steps": total_steps,
            "partition_telemetry": repair_telemetry,
            "partitions": repair_partitions,
            "unresolved_elements": unresolved,
            "catalog_miss_hints": hints,
            "selection_draft": {"selections": [s.model_dump() for s in all_repaired_sels]},
        }

    # --- Full Sequential Map-Reduce Partition Path ---
    partitions = partition_inventory(inventory, max_items=partition_max_items)
    all_selections: list[BOQLineSelection] = []
    all_todos: list[dict[str, Any]] = []
    all_vfs_keys: list[str] = []
    modes: list[str] = []
    part_telemetry: list[dict[str, Any]] = []

    for part, chunk in partitions:
        raw_out = _invoke_deep_agent_for_selections(
            partition_id=part.partition_id,
            elements=chunk,
            rate_book_id=rate_book_id,
            project_name=project_name,
            prior_errors=prior_errors if prior_errors else None,
            retry_count=retry_count,
        )
        sels, todos, vfs_keys, mode, telemetry = _normalize_agent_outcome(raw_out, part.partition_id)
        all_selections.extend(sels)
        all_todos.extend(todos)
        all_vfs_keys.extend(k for k in vfs_keys if k not in all_vfs_keys)
        modes.append(mode)
        part_telemetry.append(telemetry)

    cost_diagnostics: dict[str, Any] = {}
    boq, unresolved, hints = compute_boq_from_selections(
        all_selections,
        inventory,
        project_name=project_name,
        currency=effective_currency,
        rate_book_id=rate_book_id,
        expand_assemblies=expand_assemblies,
        enable_wastage=enable_wastage,
        partition_count=len(partitions),
        diagnostics=cost_diagnostics,
        track_omissions=True,
    )
    bridge_subs = list(cost_diagnostics.get("bridge_substitutions") or [])

    agent_mode = modes[0] if len(set(modes)) == 1 else f"multi_partition({len(partitions)}):{modes[0]}"
    any_fallback = any(bool(t["fallback_used"]) for t in part_telemetry) or bool(bridge_subs)
    total_steps = sum(int(t["agent_steps"]) for t in part_telemetry)

    # Deterministic verification hook for exercising cyclic diff-only retry loop end-to-end.
    if force_math_fault_once and retry_count == 0 and not prior_errors and boq.items:
        faulty_items = [item.model_copy() for item in boq.items]
        faulty_items[0].total_price = round(faulty_items[0].total_price + 50.0, 2)
        boq = boq.model_copy(update={"items": faulty_items})
        agent_mode = f"{agent_mode}+fault_injected"

    return {
        "boq_draft": boq.model_dump(),
        "agent_todos": all_todos,
        "virtual_fs_snapshot": all_vfs_keys,
        "agent_mode": agent_mode,
        "agent_fallback_used": any_fallback,
        "bridge_substitutions": bridge_subs,
        "agent_steps": total_steps,
        "partition_telemetry": part_telemetry,
        "partitions": [p.model_dump() for p, _ in partitions],
        "unresolved_elements": unresolved,
        "catalog_miss_hints": hints,
        "selection_draft": {"selections": [s.model_dump() for s in all_selections]},
    }

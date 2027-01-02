"""LangGraph master StateGraph orchestrating intake, partitioned Deep Agent BOQ, diff-only retries, and HITL.

Checkpointer:
  - Default: MemorySaver()
  - Optional: SqliteSaver (checkpoints.db) when CHECKPOINTER_TYPE=sqlite in .env
Interrupt:
  - interrupt_before=["human_approval"]
"""

from __future__ import annotations

import csv
import json
import math
import logging
import os
import sqlite3
import uuid
from decimal import ROUND_HALF_UP, Decimal
from pathlib import Path
from typing import Any, Literal

from dotenv import load_dotenv
from langgraph.checkpoint.memory import MemorySaver
from langgraph.checkpoint.sqlite import SqliteSaver
from langgraph.graph import END, START, StateGraph

from boq_agent import run_boq_estimator
from export_xlsx import _safe_excel_text, build_boq_workbook
from gpu_guard import flush_cuda_cache, get_vram_snapshot, gpu_guard, safe_env_float, safe_env_int
from intake_chain import intake_chain, rescale_raw_inventory
from overlay_renderer import render_traceability_overlay
from rates_db import DEFAULT_RATE_BOOK_ID, get_rate_book, list_rate_books
from schemas import (
    BOQEstimate,
    BOQWorkflowState,
    HumanDecision,
    IntakeRequest,
    RawCADInventory,
)
from state_store import (
    add_layer_alias,
    compute_cache_key,
    compute_file_sha256,
    get_alias_revision,
    record_corrections,
    store_cached_run,
)
from validator import (
    extract_failing_item_nos,
    intake_drop_warnings,
    format_validation_errors,
    has_non_retryable_error,
    validate_boq,
)

load_dotenv()
logger = logging.getLogger(__name__)


def _create_checkpointer(checkpointer_type: str | None = None):
    mode = (checkpointer_type or os.getenv("CHECKPOINTER_TYPE", "sqlite")).strip().lower()
    if mode == "sqlite":
        db_path = Path(os.getenv("CHECKPOINTS_DB_PATH", "checkpoints.db"))
        db_path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(str(db_path), check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("PRAGMA busy_timeout=5000")
        logger.info("Using SqliteSaver checkpointer at %s", db_path)
        return SqliteSaver(conn)
    logger.info("Using MemorySaver checkpointer")
    return MemorySaver()


def _q2(val: Decimal) -> float:
    return float(val.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _strip_excluded_from_boq(boq: BOQEstimate, excluded_ids: list[str] | set[str]) -> BOQEstimate:
    """Feature 011 (N-H5): remove excluded elements (direct or assembly parent)
    from a BOQ and deterministically recompute totals. No-op if none billed."""
    excluded = set(excluded_ids or [])
    if not excluded:
        return boq
    kept = [
        it
        for it in boq.items
        if it.element_id not in excluded and (it.parent_element_id or "") not in excluded
    ]
    if len(kept) == len(boq.items):
        return boq
    kept = [it.model_copy(update={"item_no": idx}) for idx, it in enumerate(kept, start=1)]
    subtotal = _q2(sum((Decimal(str(it.total_price)) for it in kept), Decimal("0")))
    contingency = _q2(Decimal(str(subtotal)) * Decimal(str(boq.contingency_pct)) / Decimal("100"))
    tax_pct = boq.tax_pct
    if boq.gst_mode == "category_slab":
        tax = _q2(sum((Decimal(str(it.gst_amount)) for it in kept), Decimal("0")))
        # Effective rate must follow the kept lines (Codex P2, PR #2):
        # retaining the pre-exclusion rate fails GST_PCT_MISMATCH on
        # override and exports an inconsistent rate on approve.
        taxable_base = Decimal(str(subtotal)) + Decimal(str(contingency))
        tax_pct = _q2(Decimal(str(tax)) * Decimal("100") / taxable_base) if taxable_base > 0 else 0.0
    else:
        tax = _q2(
            (Decimal(str(subtotal)) + Decimal(str(contingency)))
            * Decimal(str(boq.tax_pct))
            / Decimal("100")
        )
    grand = _q2(Decimal(str(subtotal)) + Decimal(str(contingency)) + Decimal(str(tax)))
    assumptions = list(boq.assumptions)
    note = f"HITL excluded non-billable element(s): {', '.join(sorted(excluded))}."
    if note not in assumptions:
        assumptions.append(note)
    return boq.model_copy(
        update={
            "items": kept,
            "subtotal": subtotal,
            "contingency_amount": contingency,
            "tax_pct": tax_pct,
            "tax_amount": tax,
            "grand_total": grand,
            "assumptions": assumptions,
        }
    )


def _commit_layer_aliases(decision: HumanDecision, client_id: str) -> None:
    """Persist firm layer aliases (bumping alias_revision).

    Callers must invoke this only after the decision itself has been
    validated: a rejected decision (e.g. out-of-range confirm_scale, or
    approve whose exclusions empty the BOQ) must not write aliases or
    bump alias_revision as a side effect.
    """
    for alias in decision.layer_aliases:
        add_layer_alias(
            layer_pattern=alias.layer_pattern,
            category=alias.category,
            subtype=alias.subtype,
            default_rate_code=alias.default_rate_code,
            reviewer=decision.reviewer,
            notes=alias.notes or decision.notes,
            client_id=alias.client_id or client_id,
        )


def _run_intake_node(state: BOQWorkflowState) -> dict[str, Any]:
    req = IntakeRequest(
        file_path=state["file_path"],
        run_vision=bool(state.get("run_vision", True)),
        client_id=state.get("client_id", "default"),
    )
    # Unified GPU exclusion (011 verifier repair): re-enters the semaphore
    # already held by the job thread via gpu_guard.run_blocking; when the
    # workflow runs outside a job it acquires it, excluding /parse intake.
    with gpu_guard.thread_semaphore.hold(
        timeout=safe_env_float("GPU_EXCLUSION_TIMEOUT_SEC", 600.0, min_val=0.01)
    ):
        inv: RawCADInventory = intake_chain.invoke(req)
    vram = flush_cuda_cache(stage="post_intake_node")
    return {
        "raw_inventory": inv.model_dump(),
        # Feature 011 (N-H4): surface intake telemetry in state for HITL drawer.
        "intake_warnings": list(inv.warnings or []),
        "intake_drops_acknowledged": False,
        "vram_peaks_mb": [vram],
        "execution_log": [
            f"intake_node: parsed {inv.drawing_type}, units={inv.units_detected}, elements={len(inv.elements)}"
        ],
    }


def _run_boq_estimator_node(state: BOQWorkflowState) -> dict[str, Any]:
    inv = RawCADInventory.model_validate(state["raw_inventory"])
    # Feature 011 (N-H5): exclusions are honoured by the estimator itself --
    # excluded elements are removed from the inventory it sees (boq_agent has
    # no exclusion parameter), so reestimate/confirm_scale cannot re-bill them.
    excluded_ids = sorted(set(state.get("excluded_element_ids") or []))
    if excluded_ids:
        inv = inv.model_copy(
            update={"elements": [el for el in inv.elements if el.element_id not in set(excluded_ids)]}
        )
    prior_errors = state.get("validation_errors", [])
    retry_count = int(state.get("retry_count", 0))
    if prior_errors:
        retry_count += 1

    rate_book_id = state.get("rate_book_id", DEFAULT_RATE_BOOK_ID)
    repair_item_nos = state.get("repair_target_item_nos", []) if prior_errors else []
    existing_boq = state.get("boq_draft") if prior_errors else None
    if existing_boq and excluded_ids:
        existing_boq = _strip_excluded_from_boq(
            BOQEstimate.model_validate(existing_boq), excluded_ids
        ).model_dump()

    out = run_boq_estimator(
        inv,
        project_name=state.get("project_name", "CAD-to-BOQ Project"),
        currency=state.get("currency"),
        validation_errors=prior_errors,
        retry_count=retry_count,
        force_math_fault_once=bool(state.get("force_math_fault_once", False)),
        rate_book_id=rate_book_id,
        expand_assemblies=bool(state.get("expand_assemblies", False)),
        enable_wastage=bool(state.get("enable_wastage", False)),
        partition_max_items=int(state.get("partition_max_items", 12)),
        existing_boq=existing_boq,
        repair_item_nos=repair_item_nos,
    )
    if excluded_ids and out.get("boq_draft"):
        out = {
            **out,
            "boq_draft": _strip_excluded_from_boq(
                BOQEstimate.model_validate(out["boq_draft"]), excluded_ids
            ).model_dump(),
            "unresolved_elements": [
                eid for eid in (out.get("unresolved_elements") or []) if eid not in set(excluded_ids)
            ],
        }
    vram = flush_cuda_cache(stage=f"post_boq_estimator_retry_{retry_count}")
    unresolved_count = len(out.get("unresolved_elements") or [])
    part_count = len(out.get("partitions") or [])
    return {
        **out,
        "retry_count": retry_count,
        # Feature 010 (H5/#5): Never leak HITL override relaxation into subsequent agent retry loops.
        "override_validation_pending": False,
        "overridden_element_ids": [],
        "validated_with_override": False,
        "excluded_element_ids": excluded_ids,
        "intake_warnings": list(inv.warnings or []),
        # A fresh estimate has not had its intake drops acknowledged yet.
        "intake_drops_acknowledged": False,
        "vram_peaks_mb": [vram],
        "execution_log": [
            f"boq_estimator_node: mode={out['agent_mode']}, fallback={out.get('agent_fallback_used', False)}, "
            f"steps={out.get('agent_steps', 0)}, book={rate_book_id}, "
            f"partitions={part_count}, retry={retry_count}, "
            f"items={len(out['boq_draft']['items'])}, unresolved={unresolved_count}, "
            f"todos={len(out['agent_todos'])}"
        ],
    }


def _run_validator_node(state: BOQWorkflowState) -> dict[str, Any]:
    inv = RawCADInventory.model_validate(state["raw_inventory"])
    boq = BOQEstimate.model_validate(state["boq_draft"])
    decision = state.get("human_decision") or {}
    # Feature 010 (H5/#5): Single-pass override relaxation; never stays active past this validation call.
    allow_override = bool(state.get("override_validation_pending", False))
    allow_unit_override = bool(decision.get("allow_unit_override", True)) if allow_override else False
    overridden_ids = list(state.get("overridden_element_ids") or []) if allow_override else []
    skip_audit = bool(state.get("skip_llm_audit", False))
    rate_book_id = state.get("rate_book_id") or boq.rate_book_id or DEFAULT_RATE_BOOK_ID
    unresolved = state.get("unresolved_elements") or []
    excluded_ids = state.get("excluded_element_ids") or []

    report = validate_boq(
        inv,
        boq,
        run_llm_audit=not skip_audit,
        allow_rate_override=allow_override,
        allow_unit_override=allow_unit_override,
        overridden_element_ids=overridden_ids,
        rate_book_id=rate_book_id,
        unresolved_elements=unresolved,
        excluded_element_ids=excluded_ids,
        enable_wastage=bool(state.get("enable_wastage", False)),
        intake_drops_acknowledged=bool(state.get("intake_drops_acknowledged", False)),
    )
    errors = format_validation_errors(report)
    repair_item_nos = extract_failing_item_nos(report)
    retry_count = int(state.get("retry_count", 0))
    max_retries = int(state.get("max_retries", safe_env_int("MAX_RETRIES", 2, min_val=0)))
    non_retryable = has_non_retryable_error(report)
    needs_hitl = (not report.passed) and (non_retryable or retry_count >= max_retries)
    overlay_artifacts: dict[str, str] = dict(state.get("overlay_artifacts") or {})
    if needs_hitl:
        try:
            out_dir = Path(os.getenv("OUTPUTS_DIR", "outputs"))
            svg_path = render_traceability_overlay(
                file_path=state.get("file_path", ""),
                inventory=inv,
                boq=boq,
                out_dir=out_dir,
                thread_id=state.get("thread_id", "boq-hitl"),
            )
            overlay_artifacts["svg"] = str(svg_path)
        except Exception as exc:
            logger.warning("HITL SVG overlay skipped: %s", exc)
    vram = get_vram_snapshot(stage="post_validator_node")

    return {
        "validation_report": report.model_dump(),
        "validation_errors": errors,
        "repair_target_item_nos": repair_item_nos,
        "requires_human_approval": needs_hitl,
        "override_validation_pending": False,
        "validated_with_override": bool(allow_override and report.passed),
        "excluded_element_ids": sorted(set(excluded_ids)),
        "intake_warnings": list(inv.warnings or []),
        "overlay_artifacts": overlay_artifacts,
        "vram_peaks_mb": [vram],
        "execution_log": [
            f"validator_node: math={report.math_passed}, llm_audit={report.llm_audit_passed}, "
            f"passed={report.passed}, errors={len(errors)}, diff_items={repair_item_nos}, hitl={needs_hitl}"
        ],
    }


def _run_human_approval_node(state: BOQWorkflowState) -> dict[str, Any]:
    """Executed ONLY after graph resumes past interrupt_before=['human_approval']."""
    raw_decision = state.get("human_decision") or {"action": "approve", "reviewer": "auto"}
    decision = HumanDecision.model_validate(raw_decision)
    client_id = state.get("client_id", "default")
    thread_id = state.get("thread_id", "boq-run")
    # Feature 011 (N-H5): exclusions accumulate across HITL rounds and survive
    # reestimate/confirm_scale; they are never silently cleared or re-billed.
    excluded_ids = sorted(
        set(state.get("excluded_element_ids") or []) | set(decision.excluded_element_ids or [])
    )
    inv_warnings = list((state.get("raw_inventory") or {}).get("warnings") or [])

    updates: dict[str, Any] = {
        "human_decision": decision.model_dump(),
        "requires_human_approval": False,
        "excluded_element_ids": excluded_ids,
        "intake_warnings": inv_warnings,
        "execution_log": [
            f"human_approval: action={decision.action}, reviewer={decision.reviewer}, notes={decision.notes}"
        ],
    }

    # Feature 003/011 review repair: layer aliases are committed via
    # _commit_layer_aliases only AFTER the decision validates (confirm_scale
    # ratio + rescaled RawCADInventory, non-empty approve, present
    # override_boq). Schema forbids aliases on reject; they never trigger
    # another action (N-H6).

    # Feature 011 (N-H6): confirm_scale ONLY for its own action. Schema already
    # rejects scale fields on other actions; routing mirrors this exactly.
    if decision.action == "confirm_scale":
        cur_inv = RawCADInventory.model_validate(state["raw_inventory"])
        unit_map = {"mm": 0.001, "cm": 0.01, "m": 1.0, "ft": 0.3048, "in": 0.0254}
        new_scale = (
            decision.custom_scale_factor
            if decision.custom_scale_factor is not None
            else unit_map.get(decision.unit_override or "")
        )
        old_scale = float(cur_inv.scale_factor_to_m or 1.0)
        ratio = (new_scale / old_scale) if new_scale else math.inf
        if (
            new_scale is None
            or not math.isfinite(ratio)
            or ratio > 1e6
            or ratio < 1e-6
        ):
            updates["final_status"] = "failed"
            updates["validation_errors"] = [
                f"[INVALID_SCALE] rescale ratio {ratio!r} is outside the sane "
                "range [1e-6, 1e6]; refusing to produce unbounded quantities."
            ]
            updates["execution_log"].append("human_approval: rejected out-of-range rescale")
            return updates
        rescaled = rescale_raw_inventory(
            cur_inv,
            custom_scale_factor=decision.custom_scale_factor,
            unit_override=decision.unit_override,
            reviewer=decision.reviewer,
        )
        # rescale uses model_copy (validation bypass): re-validate so inf/nan
        # quantities can never enter state.
        try:
            rescaled = RawCADInventory.model_validate(rescaled.model_dump())
        except Exception as exc:
            updates["final_status"] = "failed"
            updates["validation_errors"] = [f"[INVALID_SCALE] rescaled inventory invalid: {exc}"]
            updates["execution_log"].append("human_approval: rejected invalid rescaled inventory")
            return updates
        updates["raw_inventory"] = rescaled.model_dump()
        updates["intake_warnings"] = list(rescaled.warnings or [])
        updates["retry_count"] = 0
        updates["validation_errors"] = []
        updates["repair_target_item_nos"] = []
        updates["unresolved_elements"] = [
            eid
            for eid in (state.get("unresolved_elements") or [])
            if eid not in set(excluded_ids)
        ]
        updates["catalog_miss_hints"] = {}
        updates["overridden_element_ids"] = []
        updates["override_validation_pending"] = False
        updates["validated_with_override"] = False
        updates["intake_drops_acknowledged"] = False
        # Ratio and rescaled inventory validated above: only now may the
        # alias DB commit (and alias_revision bump) happen.
        _commit_layer_aliases(decision, client_id)
        updates["execution_log"].append(
            f"human_approval: rescaled inventory to units={rescaled.units_detected}, "
            f"scale_factor_to_m={rescaled.scale_factor_to_m} (routing back to boq_estimator_node); "
            f"excluded retained: {excluded_ids}"
        )
        return updates

    if decision.action == "override_items":
        if decision.override_boq is None:
            updates["final_status"] = "failed"
            updates["validation_errors"] = ["[INVALID_OVERRIDE] override_boq is required when action='override_items'."]
            updates["execution_log"].append("human_approval: rejected empty override_boq (preventing retry loop)")
            return updates
        prev_items = {it["element_id"]: it for it in (state.get("boq_draft") or {}).get("items", [])}
        corr_entries: list[dict[str, Any]] = []
        overridden_ids: list[str] = []
        for new_it in decision.override_boq.items:
            old_it = prev_items.get(new_it.element_id)
            qty_changed = old_it is not None and abs(float(old_it.get("quantity", 0.0)) - new_it.quantity) > 1e-3
            rate_changed = old_it is not None and abs(float(old_it.get("unit_rate", 0.0)) - new_it.unit_rate) > 1e-2
            cat_changed = (
                old_it is not None and str(old_it.get("category", "")).lower() != new_it.category.lower()
            )
            if (
                old_it is None
                or old_it.get("rate_code") != new_it.rate_code
                or old_it.get("unit") != new_it.unit
                or qty_changed
                or rate_changed
                or cat_changed
            ):
                overridden_ids.append(new_it.element_id)
            if old_it is None or old_it.get("rate_code") != new_it.rate_code or old_it.get("unit") != new_it.unit:
                corr_entries.append(
                    {
                        "element_id": new_it.element_id,
                        "original_rate_code": old_it.get("rate_code") if old_it else None,
                        "corrected_rate_code": new_it.rate_code,
                        "original_unit": old_it.get("unit") if old_it else None,
                        "corrected_unit": new_it.unit,
                        "notes": decision.notes,
                    }
                )
        if corr_entries:
            record_corrections(
                thread_id=thread_id,
                entries=corr_entries,
                reviewer=decision.reviewer,
                notes=decision.notes,
                client_id=client_id,
            )
        # Feature 011 (N-H5): exclusions win over override_boq contents -- an
        # excluded element present in the override is stripped, not re-billed
        # and not un-excluded.
        resolved_ids = {
            (it.parent_element_id or it.element_id) for it in decision.override_boq.items
        } - set(excluded_ids)
        remaining_unresolved = [
            eid
            for eid in (state.get("unresolved_elements") or [])
            if eid not in resolved_ids and eid not in set(excluded_ids)
        ]
        override_boq = _strip_excluded_from_boq(decision.override_boq, excluded_ids)
        override_boq_dump = override_boq.model_dump()
        if excluded_ids:
            excl_note = f"HITL excluded non-billable element(s): {', '.join(excluded_ids)}."
            assumptions = list(override_boq_dump.get("assumptions") or [])
            if excl_note not in assumptions:
                assumptions.append(excl_note)
            override_boq_dump["assumptions"] = assumptions
            updates["execution_log"].append(
                f"human_approval: excluded {len(excluded_ids)} non-billable element(s): {', '.join(excluded_ids)}"
            )
        updates["boq_draft"] = override_boq_dump
        # Feature 011 (second-round override trap): union with prior rounds so
        # resubmitting the same approved rate stays overridden instead of
        # failing closed forever because it no longer differs from boq_draft.
        updates["overridden_element_ids"] = sorted(
            set(state.get("overridden_element_ids") or []) | set(overridden_ids)
        )
        updates["override_validation_pending"] = True
        # Submitting an explicit human BOQ acknowledges intake drops shown in HITL.
        updates["intake_drops_acknowledged"] = True
        updates["validation_errors"] = []
        updates["repair_target_item_nos"] = []
        updates["unresolved_elements"] = remaining_unresolved
    elif decision.action == "reestimate":
        updates["retry_count"] = 0
        updates["validation_errors"] = []
        updates["repair_target_item_nos"] = []
        updates["overridden_element_ids"] = []
        updates["override_validation_pending"] = False
        updates["validated_with_override"] = False
        updates["intake_drops_acknowledged"] = False
        updates["unresolved_elements"] = [
            eid
            for eid in (state.get("unresolved_elements") or [])
            if eid not in set(excluded_ids)
        ]
    elif decision.action == "reject":
        updates["override_validation_pending"] = False
        updates["final_status"] = "rejected"
    else:  # approve
        updates["override_validation_pending"] = False
        # Approving after HITL acknowledges intake drops (labelled override).
        updates["intake_drops_acknowledged"] = True
        # Feature 011 (N-H5 + review repair): approve+exclusions is applied,
        # not ignored -- strip excluded items, recompute totals, drop the
        # excluded ids from unresolved, and route through validator_node
        # (see _route_after_human) so the stripped BOQ/report are re-checked
        # instead of finalizing on the stale pre-exclusion report.
        if excluded_ids:
            remaining_unresolved = [
                eid
                for eid in (state.get("unresolved_elements") or [])
                if eid not in set(excluded_ids)
            ]
            unresolved_changed = remaining_unresolved != list(
                state.get("unresolved_elements") or []
            )
            updates["unresolved_elements"] = remaining_unresolved
            boq_draft = state.get("boq_draft") or {}
            stripped = (
                _strip_excluded_from_boq(
                    BOQEstimate.model_validate(boq_draft), excluded_ids
                )
                if boq_draft
                else None
            )
            if stripped is None or not stripped.items:
                # Empty-after-exclusion must never silently finalize (the
                # validator passes an all-excluded empty BOQ), and a
                # rejected approve must not commit layer aliases.
                updates["final_status"] = "failed"
                updates["validation_errors"] = [
                    "[EMPTY_BOQ] approve with excluded_element_ids "
                    f"{excluded_ids} leaves no billable BOQ items; "
                    "refusing to finalize an empty BOQ."
                ]
                updates["execution_log"].append(
                    "human_approval: rejected approve with exclusions "
                    f"leaving empty BOQ: {', '.join(excluded_ids)}"
                )
                return updates
            items_changed = len(stripped.items) != len(boq_draft.get("items") or [])
            updates["boq_draft"] = stripped.model_dump()
            updates["execution_log"].append(
                f"human_approval: approve with exclusions applied: {', '.join(excluded_ids)}"
            )
            if decision.excluded_element_ids or items_changed or unresolved_changed:
                # Pre-exclusion report is stale for the stripped BOQ.
                # Clearing it (plus the decision's excluded ids) is the
                # signal _route_after_human uses to re-validate; a later
                # plain approve after that validation finalizes instead
                # of looping validator -> HITL -> approve forever.
                updates["validation_report"] = {}
                updates["validation_errors"] = []
    # Decision validated (confirm_scale returns earlier, after its own
    # validation; empty approve / empty override return before here).
    _commit_layer_aliases(decision, client_id)
    return updates


def _run_finalize_node(state: BOQWorkflowState) -> dict[str, Any]:
    out_dir = Path(os.getenv("OUTPUTS_DIR", "outputs"))
    out_dir.mkdir(parents=True, exist_ok=True)
    thread_id = state.get("thread_id", "boq-run")

    boq = BOQEstimate.model_validate(state["boq_draft"])
    inv = RawCADInventory.model_validate(state["raw_inventory"]) if state.get("raw_inventory") else None
    file_path = state.get("file_path", "")
    file_sha = state.get("file_sha256") or ""
    if not file_sha and file_path and Path(file_path).exists():
        try:
            file_sha = compute_file_sha256(file_path)
        except OSError:
            file_sha = ""

    json_path = out_dir / f"{thread_id}_boq.json"
    csv_path = out_dir / f"{thread_id}_boq.csv"
    xlsx_path = out_dir / f"{thread_id}_boq.xlsx"

    vrep = state.get("validation_report")
    validation_ok = isinstance(vrep, dict) and vrep.get("passed") is True
    decision = state.get("human_decision") or {}
    validated_with_override = bool(state.get("validated_with_override", False))
    used_override_action = decision.get("action") == "override_items"
    excluded_ids_final = sorted(set(state.get("excluded_element_ids") or []))
    intake_warnings_final = list(
        state.get("intake_warnings") or (inv.warnings if inv is not None else []) or []
    )
    has_intake_drops = bool(intake_drop_warnings(intake_warnings_final))
    # Feature 010 (C1 Option A / H5): Every override_items completion (and any failed-validation approve)
    # terminates as approved_with_override and is strictly excluded from run_cache.
    # Feature 011 (N-H4/N-H5): exclusions and intake drops likewise never carry
    # the plain "approved" label.
    final_status: Literal["approved", "approved_with_override"] = (
        "approved"
        if (
            validation_ok
            and not validated_with_override
            and not used_override_action
            and not excluded_ids_final
            and not has_intake_drops
        )
        else "approved_with_override"
    )

    json_payload = {
        "thread_id": thread_id,
        "project_name": boq.project_name,
        "currency": boq.currency,
        "rate_book_id": boq.rate_book_id,
        "gst_mode": boq.gst_mode,
        "wastage_enabled": boq.wastage_enabled,
        "assemblies_expanded": boq.assemblies_expanded,
        "partition_count": boq.partition_count,
        "file_sha256": file_sha,
        "final_status": final_status,
        "boq": boq.model_dump(),
        "validation_report": state.get("validation_report"),
        "human_decision": state.get("human_decision"),
        "intake_warnings": intake_warnings_final,
        "excluded_element_ids": excluded_ids_final,
        "agent_todos": state.get("agent_todos", []),
        "agent_fallback_used": bool(state.get("agent_fallback_used", False)),
        "bridge_substitutions": state.get("bridge_substitutions", []),
        "agent_steps": int(state.get("agent_steps", 0)),
        "partition_telemetry": state.get("partition_telemetry", []),
        "retry_count": int(state.get("retry_count", 0)),
    }
    json_path.write_text(json.dumps(json_payload, indent=2), encoding="utf-8")

    with csv_path.open("w", newline="", encoding="utf-8") as fh:
        writer = csv.writer(fh)
        writer.writerow(
            [
                "item_no",
                "element_id",
                "rate_code",
                "description",
                "category",
                "unit",
                "quantity",
                "unit_rate",
                "total_price",
                "currency",
            ]
        )
        for it in boq.items:
            writer.writerow(
                [
                    it.item_no,
                    _safe_excel_text(it.element_id),
                    _safe_excel_text(it.rate_code),
                    _safe_excel_text(it.description),
                    _safe_excel_text(it.category),
                    _safe_excel_text(it.unit),
                    it.quantity,
                    it.unit_rate,
                    it.total_price,
                    _safe_excel_text(boq.currency),
                ]
            )
        writer.writerow(["", "", "", _safe_excel_text("SUBTOTAL"), "", "", "", "", boq.subtotal, _safe_excel_text(boq.currency)])
        writer.writerow(
            [
                "",
                "",
                "",
                _safe_excel_text(f"CONTINGENCY ({boq.contingency_pct}%)"),
                "",
                "",
                "",
                "",
                boq.contingency_amount,
                _safe_excel_text(boq.currency),
            ]
        )
        writer.writerow(
            [
                "",
                "",
                "",
                _safe_excel_text(f"GST/TAX ({boq.tax_pct}% - {boq.gst_mode})"),
                "",
                "",
                "",
                "",
                boq.tax_amount,
                _safe_excel_text(boq.currency),
            ]
        )
        writer.writerow(
            ["", "", "", _safe_excel_text("GRAND TOTAL"), "", "", "", "", boq.grand_total, _safe_excel_text(boq.currency)]
        )

    # Feature 003: Formula-live 4-tab .xlsx deliverable + CPU .svg visual traceability overlay
    build_boq_workbook(
        boq=boq,
        inventory=inv,
        validation_report=state.get("validation_report"),
        human_decision=state.get("human_decision"),
        agent_todos=state.get("agent_todos"),
        execution_log=state.get("execution_log"),
        file_sha256=file_sha,
        retry_count=int(state.get("retry_count", 0)),
        out_path=xlsx_path,
        thread_id=thread_id,
    )
    svg_path = render_traceability_overlay(
        file_path=file_path,
        inventory=inv,
        boq=boq,
        out_dir=out_dir,
        thread_id=thread_id,
    )

    artifacts = {
        "json": str(json_path),
        "csv": str(csv_path),
        "xlsx": str(xlsx_path),
        "svg": str(svg_path),
    }

    # Cache ONLY fully approved, validated BOQs with zero unresolved elements (never overrides/human scale).
    unresolved = state.get("unresolved_elements") or []
    excluded_ids = state.get("excluded_element_ids") or []
    human_rescaled = inv is not None and str(inv.scale_source).startswith("human_override:")
    can_cache = (
        bool(file_sha)
        and not bool(state.get("force_math_fault_once", False))
        and final_status == "approved"
        and validation_ok
        and not validated_with_override
        and not used_override_action
        and not unresolved
        and not excluded_ids
        and not has_intake_drops
        and not human_rescaled
        and bool(boq.items)
        and not bool(state.get("requires_human_approval", False))
    )
    if can_cache:
        try:
            book = get_rate_book(boq.rate_book_id)
            if book is not None:
                alias_rev = get_alias_revision()
                cache_key = compute_cache_key(
                    file_sha256=file_sha,
                    rate_book_id=boq.rate_book_id,
                    rate_book_version=book["version"],
                    expand_assemblies=bool(state.get("expand_assemblies", False)),
                    enable_wastage=bool(state.get("enable_wastage", False)),
                    alias_revision=alias_rev,
                    client_id=state.get("client_id", "default"),
                    currency=boq.currency,
                    project_name=str(state.get("project_name") or boq.project_name),
                    run_vision=bool(state.get("run_vision", True)),
                    skip_llm_audit=bool(state.get("skip_llm_audit", False)),
                    model_name=os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
                    partition_max_items=int(state.get("partition_max_items", 12)),
                )
                store_cached_run(
                    cache_key=cache_key,
                    file_sha256=file_sha,
                    rate_book_id=boq.rate_book_id,
                    rate_book_version=book["version"],
                    alias_revision=alias_rev,
                    thread_id=thread_id,
                    boq_json_path=str(json_path),
                    artifacts=artifacts,
                    client_id=state.get("client_id", "default"),
                )
        except Exception as exc:
            logger.warning("Cache write skipped: %s", exc)

    return {
        "final_status": final_status,
        "intake_warnings": intake_warnings_final,
        "excluded_element_ids": excluded_ids_final,
        "file_sha256": file_sha,
        "output_artifacts": artifacts,
        "overlay_artifacts": {"svg": str(svg_path)},
        "execution_log": [
            f"finalize_node: {final_status} grand_total={boq.grand_total:.2f} {boq.currency} "
            f"(book={boq.rate_book_id}) -> {json_path.name}, {xlsx_path.name}, {svg_path.name}"
        ],
    }


def _route_after_validator(
    state: BOQWorkflowState,
) -> Literal["finalize_node", "boq_estimator_node", "human_approval"]:
    report = state.get("validation_report") or {}
    if report.get("passed", False):
        return "finalize_node"
    # Non-retryable ambiguity (SCALE_UNKNOWN_REVIEW / CATALOG_MISS_REVIEW) escalates immediately to HITL.
    if state.get("requires_human_approval", False):
        return "human_approval"
    retry_count = int(state.get("retry_count", 0))
    max_retries = int(state.get("max_retries", safe_env_int("MAX_RETRIES", 2, min_val=0)))
    if retry_count < max_retries:
        return "boq_estimator_node"
    return "human_approval"


def _route_after_human(
    state: BOQWorkflowState,
) -> Literal["finalize_node", "validator_node", "boq_estimator_node", "__end__"]:
    # Feature 011 (N-H6): route on action alone; scale fields on other actions
    # are rejected by schema and must never hijack routing here either.
    if state.get("final_status") in ("failed", "rejected"):
        return END
    decision = state.get("human_decision") or {}
    action = decision.get("action", "approve")
    if action == "confirm_scale":
        return "boq_estimator_node"
    if action == "approve":
        # Approve carrying NEW exclusions (or exclusions the human node
        # just applied, which clears the stale validation_report) must be
        # re-validated on the stripped BOQ before finalize. A subsequent
        # plain approve -- exclusions already in state, fresh report
        # present -- finalizes (approved_with_override), so a still-failing
        # report cannot trap the thread in validator -> HITL -> approve.
        if decision.get("excluded_element_ids"):
            return "validator_node"
        if state.get("excluded_element_ids") and not state.get("validation_report"):
            return "validator_node"
        return "finalize_node"
    if action == "override_items":
        if decision.get("override_boq") is None:
            return END
        return "validator_node"
    if action == "reestimate":
        return "boq_estimator_node"
    return END


def build_master_graph(checkpointer_type: str | None = None):
    """Build and compile the master LangGraph StateGraph with HITL interrupt."""
    builder = StateGraph(BOQWorkflowState)
    builder.add_node("intake_node", _run_intake_node)
    builder.add_node("boq_estimator_node", _run_boq_estimator_node)
    builder.add_node("validator_node", _run_validator_node)
    builder.add_node("human_approval", _run_human_approval_node)
    builder.add_node("finalize_node", _run_finalize_node)

    builder.add_edge(START, "intake_node")
    builder.add_edge("intake_node", "boq_estimator_node")
    builder.add_edge("boq_estimator_node", "validator_node")
    builder.add_conditional_edges(
        "validator_node",
        _route_after_validator,
        {
            "finalize_node": "finalize_node",
            "boq_estimator_node": "boq_estimator_node",
            "human_approval": "human_approval",
        },
    )
    builder.add_conditional_edges(
        "human_approval",
        _route_after_human,
        {
            "finalize_node": "finalize_node",
            "validator_node": "validator_node",
            "boq_estimator_node": "boq_estimator_node",
            END: END,
        },
    )
    builder.add_edge("finalize_node", END)

    checkpointer = _create_checkpointer(checkpointer_type)
    return builder.compile(
        checkpointer=checkpointer,
        interrupt_before=["human_approval"],
    )


_MASTER_GRAPH = None


def close_graph_checkpointer(graph: Any) -> None:
    """Close underlying SQLite connection on a compiled graph's SqliteSaver, if any."""
    if graph is None:
        return
    saver = getattr(graph, "checkpointer", None)
    conn = getattr(saver, "conn", None)
    if conn is not None:
        try:
            conn.close()
        except Exception as exc:  # pragma: no cover - defensive shutdown
            logger.debug("Failed to close checkpointer conn: %s", exc)


def close_master_graph() -> None:
    """Cleanly close the singleton master graph's SQLite checkpointer connection."""
    global _MASTER_GRAPH
    if _MASTER_GRAPH is not None:
        close_graph_checkpointer(_MASTER_GRAPH)
        _MASTER_GRAPH = None


def get_master_graph():
    global _MASTER_GRAPH
    if _MASTER_GRAPH is None:
        _MASTER_GRAPH = build_master_graph()
    return _MASTER_GRAPH


def run_boq_workflow(
    *,
    file_path: str,
    project_name: str = "CAD-to-BOQ Project",
    currency: str | None = None,
    thread_id: str | None = None,
    run_vision: bool = True,
    force_math_fault_once: bool = False,
    skip_llm_audit: bool = False,
    rate_book_id: str = DEFAULT_RATE_BOOK_ID,
    expand_assemblies: bool = False,
    enable_wastage: bool = False,
    partition_max_items: int = 12,
    client_id: str = "default",
    file_sha256: str = "",
) -> dict[str, Any]:
    """Synchronously execute master_graph and return state + next paused nodes."""
    book = get_rate_book(rate_book_id)
    if book is None:
        available = [b["rate_book_id"] for b in list_rate_books()]
        raise ValueError(f"Unknown rate_book_id '{rate_book_id}'. Available: {available}")
    effective_currency = (currency or book["currency"]).strip().upper()
    book_currency = str(book["currency"]).strip().upper()
    if effective_currency != book_currency:
        raise ValueError(
            f"Currency mismatch: requested '{effective_currency}' but rate book "
            f"'{rate_book_id}' is denominated in '{book_currency}'. "
            "FX conversion is not supported; pass matching currency."
        )

    graph = get_master_graph()
    canonical_rb = str(book["rate_book_id"])
    tid = thread_id or f"boq-{uuid.uuid4().hex}"
    config = {"configurable": {"thread_id": tid}}
    initial_state: BOQWorkflowState = {
        "thread_id": tid,
        "client_id": client_id,
        "file_path": file_path,
        "file_sha256": file_sha256,
        "cache_hit": False,
        "project_name": project_name,
        "currency": effective_currency,
        "run_vision": run_vision,
        "force_math_fault_once": force_math_fault_once,
        "skip_llm_audit": skip_llm_audit,
        "rate_book_id": canonical_rb,
        "expand_assemblies": expand_assemblies,
        "enable_wastage": enable_wastage,
        "partition_max_items": partition_max_items,
        "partitions": [],
        "repair_target_item_nos": [],
        "unresolved_elements": [],
        "catalog_miss_hints": {},
        "overlay_artifacts": {},
        "retry_count": 0,
        "max_retries": safe_env_int("MAX_RETRIES", 2, min_val=0),
        "requires_human_approval": False,
        "override_validation_pending": False,
        "validated_with_override": False,
        "excluded_element_ids": [],
        "overridden_element_ids": [],
        "intake_warnings": [],
        "intake_drops_acknowledged": False,
        "bridge_substitutions": [],
        "final_status": "pending",
        "vram_peaks_mb": [],
        "execution_log": [],
    }
    graph.invoke(initial_state, config=config)
    snap = graph.get_state(config)
    return {
        "thread_id": tid,
        "next": list(snap.next),
        "state": dict(snap.values),
    }


def resume_boq_workflow(thread_id: str, decision: HumanDecision) -> dict[str, Any]:
    """Resume an interrupted thread paused before human_approval."""
    graph = get_master_graph()
    config = {"configurable": {"thread_id": thread_id}}
    snap = graph.get_state(config)
    if not snap.values:
        raise KeyError(f"Unknown thread_id: {thread_id}")
    if "human_approval" not in snap.next:
        raise ValueError(f"Thread '{thread_id}' is not paused at human_approval (next={snap.next}).")

    graph.update_state(config, {"human_decision": decision.model_dump()})
    graph.invoke(None, config=config)
    final_snap = graph.get_state(config)
    return {
        "thread_id": thread_id,
        "next": list(final_snap.next),
        "state": dict(final_snap.values),
    }

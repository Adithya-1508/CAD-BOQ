"""Formula-live 4-tab Excel (.xlsx) BOQ deliverable generator via openpyxl (CPU-only).

Tabs:
  1. Executive Summary       (project metadata, editable Contingency % & Flat GST %, live summary formulas)
  2. Detailed BOQ            (live =ROUND(G*...,4), =ROUND(I*J,2), =SUM(...), ₹#,##0.00 formatting)
  3. Assumptions & Deductions (IS 1200 gross/deduction/net areas, scale source, warnings, aliases)
  4. Audit Trail             (validator checks, retry count, agent telemetry, todos, human decision, logs)
"""

from __future__ import annotations

import logging
import os
import tempfile
import time
from pathlib import Path
from typing import Any

from openpyxl import Workbook
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter

from schemas import BOQEstimate, RawCADInventory

logger = logging.getLogger(__name__)

INR_FMT = '"₹"#,##0.00'
PCT_FMT = "0.0%"
QTY_FMT = "#,##0.00"

_HEADER_FILL = PatternFill(start_color="1F4E78", end_color="1F4E78", fill_type="solid")
_HEADER_FONT = Font(bold=True, color="FFFFFF", size=11)
_SECTION_FILL = PatternFill(start_color="D9E1F2", end_color="D9E1F2", fill_type="solid")
_SECTION_FONT = Font(bold=True, color="1F4E78", size=11)
_INPUT_FILL = PatternFill(start_color="FFF9C4", end_color="FFF9C4", fill_type="solid")
_INPUT_FONT = Font(bold=True, color="0033CC", size=11)
_TOTAL_FILL = PatternFill(start_color="E2EFDA", end_color="E2EFDA", fill_type="solid")
_TOTAL_FONT = Font(bold=True, color="1B5E20", size=11)
_THIN = Side(style="thin", color="BFBFBF")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)


def _style_header_row(ws, row_idx: int, col_count: int) -> None:
    for c in range(1, col_count + 1):
        cell = ws.cell(row=row_idx, column=c)
        cell.fill = _HEADER_FILL
        cell.font = _HEADER_FONT
        cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
        cell.border = _BORDER
    ws.row_dimensions[row_idx].height = 24


def _safe_excel_text(value: Any) -> Any:
    """Neutralize Excel/CSV formula injection on untrusted string cells while leaving numbers/None intact."""
    if not isinstance(value, str):
        return value
    if value.startswith(("=", "+", "-", "@")) or value.lstrip(" \t\r\n").startswith(("=", "+", "-", "@")):
        return f"'{value}"
    return value


def _autofit_columns(ws, min_width: int = 12, max_width: int = 48) -> None:
    for col in ws.columns:
        max_len = 0
        col_letter = get_column_letter(col[0].column)
        for cell in col:
            val = cell.value
            if val is None or (isinstance(val, str) and val.startswith("=")):
                continue
            max_len = max(max_len, len(str(val)))
        ws.column_dimensions[col_letter].width = max(min_width, min(max_width, max_len + 4))


def build_boq_workbook(
    *,
    boq: BOQEstimate,
    inventory: RawCADInventory | None,
    validation_report: dict[str, Any] | None,
    human_decision: dict[str, Any] | None,
    agent_todos: list[dict[str, Any]] | None,
    execution_log: list[str] | None,
    file_sha256: str = "",
    retry_count: int = 0,
    out_path: Path | str,
    thread_id: str = "boq-run",
) -> Path:
    """Create a formatted 4-tab formula-live .xlsx workbook and save to out_path."""
    target = Path(out_path)
    target.parent.mkdir(parents=True, exist_ok=True)

    wb = Workbook()
    ws_exec = wb.active
    ws_exec.title = "Executive Summary"
    ws_det = wb.create_sheet("Detailed BOQ")
    ws_assump = wb.create_sheet("Assumptions & Deductions")
    ws_audit = wb.create_sheet("Audit Trail")

    # =========================================================================
    # Tab 2: Detailed BOQ (build first so we know exact footer row numbers)
    # =========================================================================
    det_headers = [
        "Item No",
        "Element ID",
        "Rate Code",
        "Description",
        "Category",
        "Unit",
        "Qty",
        "Wastage %",
        "Billable Qty",
        "Unit Rate (INR)",
        "Total (INR)",
        "GST %",
        "Line GST (INR)",
        "Source / Notes",
    ]
    ws_det.append(det_headers)
    _style_header_row(ws_det, 1, len(det_headers))

    first_data_row = 2
    for idx, it in enumerate(boq.items):
        r = first_data_row + idx
        ws_det.cell(row=r, column=1, value=it.item_no)
        ws_det.cell(row=r, column=2, value=_safe_excel_text(it.element_id))
        ws_det.cell(row=r, column=3, value=_safe_excel_text(it.rate_code))
        ws_det.cell(row=r, column=4, value=_safe_excel_text(it.description))
        ws_det.cell(row=r, column=5, value=_safe_excel_text(it.category))
        ws_det.cell(row=r, column=6, value=_safe_excel_text(it.unit))
        c_qty = ws_det.cell(row=r, column=7, value=float(it.quantity))
        c_wast = ws_det.cell(row=r, column=8, value=round(float(it.wastage_pct) / 100.0, 6))
        c_bqty = ws_det.cell(row=r, column=9, value=f"=ROUND(G{r}*(1+H{r}),4)")
        c_rate = ws_det.cell(row=r, column=10, value=float(it.unit_rate))
        c_tot = ws_det.cell(row=r, column=11, value=f"=ROUND(I{r}*J{r},2)")

        if boq.gst_mode == "category_slab":
            c_gst_pct = ws_det.cell(row=r, column=12, value=round(float(it.gst_pct) / 100.0, 6))
            c_gst_pct.fill = _INPUT_FILL
            c_gst_pct.font = _INPUT_FONT
        else:
            c_gst_pct = ws_det.cell(row=r, column=12, value="='Executive Summary'!$B$9")

        c_line_gst = ws_det.cell(
            row=r,
            column=13,
            value=f"=ROUND(K{r}*(1+'Executive Summary'!$B$8)*L{r},2)",
        )
        ws_det.cell(row=r, column=14, value=_safe_excel_text(it.source_note))

        c_qty.number_format = QTY_FMT
        c_wast.number_format = PCT_FMT
        c_bqty.number_format = QTY_FMT
        c_rate.number_format = INR_FMT
        c_tot.number_format = INR_FMT
        c_gst_pct.number_format = PCT_FMT
        c_line_gst.number_format = INR_FMT
        for c in range(1, len(det_headers) + 1):
            ws_det.cell(row=r, column=c).border = _BORDER

    last_data_row = first_data_row + len(boq.items) - 1
    sub_row = max(first_data_row, last_data_row + 1)
    cont_row = sub_row + 1
    tax_row = sub_row + 2
    grand_row = sub_row + 3

    def _add_footer(row_num: int, label: str, formula: str, is_grand: bool = False) -> None:
        ws_det.cell(row=row_num, column=4, value=label).font = _TOTAL_FONT if is_grand else Font(bold=True)
        val_cell = ws_det.cell(row=row_num, column=11, value=formula)
        val_cell.number_format = INR_FMT
        val_cell.font = _TOTAL_FONT if is_grand else Font(bold=True)
        if is_grand:
            for c in range(1, len(det_headers) + 1):
                ws_det.cell(row=row_num, column=c).fill = _TOTAL_FILL
        for c in range(1, len(det_headers) + 1):
            ws_det.cell(row=row_num, column=c).border = _BORDER

    if boq.items:
        _add_footer(sub_row, "SUBTOTAL", f"=SUM(K{first_data_row}:K{last_data_row})")
        _add_footer(
            cont_row,
            "CONTINGENCY (from Executive Summary!B8)",
            f"=ROUND(K{sub_row}*'Executive Summary'!$B$8,2)",
        )
        if boq.gst_mode == "category_slab":
            tax_formula = f"=SUM(M{first_data_row}:M{last_data_row})"
            tax_label = "GST / TAX (Category Slabs — SUM of Line GST)"
        else:
            tax_formula = f"=ROUND((K{sub_row}+K{cont_row})*'Executive Summary'!$B$9,2)"
            tax_label = "GST / TAX (Flat % from Executive Summary!B9)"
        _add_footer(tax_row, tax_label, tax_formula)
    else:
        _add_footer(sub_row, "SUBTOTAL", "=0")
        _add_footer(cont_row, "CONTINGENCY", "=0")
        _add_footer(tax_row, "GST / TAX", "=0")

    _add_footer(grand_row, "GRAND TOTAL (INR)", f"=ROUND(K{sub_row}+K{cont_row}+K{tax_row},2)", is_grand=True)
    ws_det.freeze_panes = "A2"
    ws_det.auto_filter.ref = f"A1:{get_column_letter(len(det_headers))}{max(1, last_data_row)}"
    _autofit_columns(ws_det)

    # =========================================================================
    # Tab 1: Executive Summary (Editable parameter cells + live linked formulas)
    # =========================================================================
    ws_exec["A1"] = "CAD-to-BOQ EXECUTIVE SUMMARY"
    ws_exec["A1"].font = Font(bold=True, size=14, color="1F4E78")
    ws_exec.merge_cells("A1:D1")

    meta_rows = [
        ("Project Name", _safe_excel_text(boq.project_name)),
        ("Thread ID", _safe_excel_text(thread_id)),
        ("Rate Book ID", _safe_excel_text(boq.rate_book_id)),
        ("GST Mode", _safe_excel_text(boq.gst_mode)),
        ("Blueprint SHA-256", _safe_excel_text(file_sha256[:16] + "..." if len(file_sha256) > 16 else file_sha256)),
    ]
    for offset, (k, v) in enumerate(meta_rows, start=2):
        ws_exec.cell(row=offset, column=1, value=k).font = Font(bold=True)
        ws_exec.cell(row=offset, column=2, value=v)

    ws_exec["A7"] = "EDITABLE PARAMETERS (Blue = Editable Input)"
    ws_exec["A7"].fill = _SECTION_FILL
    ws_exec["A7"].font = _SECTION_FONT
    ws_exec.merge_cells("A7:C7")

    # B8 = Contingency % (referenced by Detailed BOQ)
    ws_exec["A8"] = "Contingency %"
    ws_exec["A8"].font = Font(bold=True)
    c_cont_in = ws_exec["B8"]
    c_cont_in.value = round(float(boq.contingency_pct) / 100.0, 6)
    c_cont_in.number_format = PCT_FMT
    c_cont_in.fill = _INPUT_FILL
    c_cont_in.font = _INPUT_FONT
    c_cont_in.border = _BORDER
    ws_exec["C8"] = "Adjust to run live sensitivity"

    # B9 = Flat GST % (referenced by Detailed BOQ when gst_mode == 'flat')
    ws_exec["A9"] = "Flat GST %" if boq.gst_mode == "flat" else "Effective GST % (Slabs)"
    ws_exec["A9"].font = Font(bold=True)
    c_gst_in = ws_exec["B9"]
    if boq.gst_mode == "flat":
        c_gst_in.value = round(float(boq.tax_pct) / 100.0, 6)
        c_gst_in.fill = _INPUT_FILL
        c_gst_in.font = _INPUT_FONT
        ws_exec["C9"] = "Linked to Detailed BOQ GST % column"
    else:
        c_gst_in.value = f"=IF((B12+B13)>0,B14/(B12+B13),0)"
        ws_exec["C9"] = "Edit per-line GST % on Detailed BOQ tab"
    c_gst_in.number_format = PCT_FMT
    c_gst_in.border = _BORDER

    ws_exec["A11"] = "COST SUMMARY (INR)"
    ws_exec["A11"].fill = _SECTION_FILL
    ws_exec["A11"].font = _SECTION_FONT
    ws_exec.merge_cells("A11:B11")

    summary_links = [
        (12, "Subtotal", f"='Detailed BOQ'!K{sub_row}", False),
        (13, "Contingency", f"='Detailed BOQ'!K{cont_row}", False),
        (14, "GST / Tax", f"='Detailed BOQ'!K{tax_row}", False),
        (15, "GRAND TOTAL (INR)", f"='Detailed BOQ'!K{grand_row}", True),
    ]
    for row_i, lbl, formula, is_grand in summary_links:
        lc = ws_exec.cell(row=row_i, column=1, value=lbl)
        vc = ws_exec.cell(row=row_i, column=2, value=formula)
        vc.number_format = INR_FMT
        lc.border = _BORDER
        vc.border = _BORDER
        if is_grand:
            lc.fill = _TOTAL_FILL
            vc.fill = _TOTAL_FILL
            lc.font = _TOTAL_FONT
            vc.font = _TOTAL_FONT
        else:
            lc.font = Font(bold=True)

    # Trade breakdown via live SUMIF
    ws_exec["A17"] = "TRADE BREAKDOWN"
    ws_exec["A17"].fill = _SECTION_FILL
    ws_exec["A17"].font = _SECTION_FONT
    ws_exec.merge_cells("A17:B17")
    ws_exec.cell(row=18, column=1, value="Category")
    ws_exec.cell(row=18, column=2, value="Subtotal (INR)")
    _style_header_row(ws_exec, 18, 2)

    trades = sorted({it.category for it in boq.items}) or ["wall"]
    for t_idx, cat in enumerate(trades):
        tr = 19 + t_idx
        ws_exec.cell(row=tr, column=1, value=cat).border = _BORDER
        tc = ws_exec.cell(
            row=tr,
            column=2,
            value=(
                f"=SUMIF('Detailed BOQ'!$E${first_data_row}:$E${last_data_row},A{tr},"
                f"'Detailed BOQ'!$K${first_data_row}:$K${last_data_row})"
                if boq.items
                else "=0"
            ),
        )
        tc.number_format = INR_FMT
        tc.border = _BORDER
    _autofit_columns(ws_exec, min_width=18)

    # =========================================================================
    # Tab 3: Assumptions & Deductions (IS 1200 gross/deduction/net + scale)
    # =========================================================================
    ws_assump.append(["SECTION", "KEY / ELEMENT", "GROSS (m2)", "DEDUCTION (m2)", "NET (m2)", "DETAILS / POLICY"])
    _style_header_row(ws_assump, 1, 6)

    for a in boq.assumptions:
        ws_assump.append(["Assumption", "-", "", "", "", _safe_excel_text(a)])
    if inventory is not None:
        ws_assump.append(["Scale", _safe_excel_text(inventory.units_detected), "", "", "", _safe_excel_text(f"source={inventory.scale_source}, verified={inventory.scale_verified}, factor={inventory.scale_factor_to_m}")])
        ws_assump.append(["Policy", "deduction_policy", "", "", "", _safe_excel_text(inventory.deduction_policy)])
        for el in inventory.elements:
            ws_assump.append(
                [
                    "Element",
                    _safe_excel_text(el.element_id),
                    el.gross_area_m2 if el.gross_area_m2 is not None else "",
                    el.opening_deduction_m2 if el.opening_deduction_m2 else 0.0,
                    el.net_area_m2 if el.net_area_m2 is not None else "",
                    _safe_excel_text(el.dimensions_note),
                ]
            )
        for w in inventory.warnings:
            ws_assump.append(["Warning", "-", "", "", "", _safe_excel_text(w)])
    _autofit_columns(ws_assump, min_width=14)

    # =========================================================================
    # Tab 4: Audit Trail
    # =========================================================================
    ws_audit.append(["EVENT TYPE", "CODE / STEP", "SEVERITY", "MESSAGE"])
    _style_header_row(ws_audit, 1, 4)

    ws_audit.append(["Summary", "retry_count", "info", str(retry_count)])
    if validation_report:
        ws_audit.append(
            [
                "Validation",
                "summary",
                "info" if validation_report.get("passed") else "error",
                _safe_excel_text(validation_report.get("audit_summary", "")),
            ]
        )
        for iss in validation_report.get("issues", []):
            ws_audit.append(
                [
                    "Issue",
                    _safe_excel_text(iss.get("code", "")),
                    _safe_excel_text(iss.get("severity", "")),
                    _safe_excel_text(iss.get("message", "")),
                ]
            )
    for todo in agent_todos or []:
        ws_audit.append(
            [
                "AgentTodo",
                _safe_excel_text(todo.get("status", "")),
                "info",
                _safe_excel_text(todo.get("content", "")),
            ]
        )
    if human_decision:
        ws_audit.append(
            [
                "HumanDecision",
                _safe_excel_text(human_decision.get("action", "")),
                "info",
                _safe_excel_text(
                    f"reviewer={human_decision.get('reviewer', '')} | {human_decision.get('notes', '')}"
                ),
            ]
        )
    for log_line in execution_log or []:
        ws_audit.append(["ExecutionLog", "-", "info", _safe_excel_text(log_line)])
    _autofit_columns(ws_audit, min_width=14)

    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.stem}_",
        suffix=".tmp.xlsx",
    )
    os.close(fd)
    tmp_path = Path(tmp_name)
    try:
        wb.save(tmp_path)
        replaced = False
        last_perm_err: PermissionError | None = None
        for attempt in range(1, 6):
            try:
                os.replace(tmp_path, target)
                replaced = True
                break
            except PermissionError as exc:
                last_perm_err = exc
                time.sleep(0.15 * attempt)
        if not replaced:
            logger.warning(
                "os.replace locked for %s (%s); falling back to direct save.",
                target,
                last_perm_err,
            )
            wb.save(target)
            tmp_path.unlink(missing_ok=True)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise
    return target

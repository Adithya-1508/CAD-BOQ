"""Feature 004 zero-GPU CI guard: verifies vector/export paths never import torch & rates.db stays untouched."""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from rates_db import init_rates_db


def test_zero_torch_import_in_fresh_cpu_vector_subprocess(tmp_path: Path) -> None:
    script = f"""
import sys
from pathlib import Path
from intake_chain import _parse_dxf_cpu
from schemas import RawCADInventory, ExtractedElement, BOQLineSelection
from rates_db import find_best_rate, init_rates_db
from boq_agent import compute_boq_from_selections
from validator import validate_boq
from export_xlsx import build_boq_workbook
from overlay_renderer import render_traceability_overlay

init_rates_db()
parsed = _parse_dxf_cpu(Path("samples/case_01_studio.dxf"))
inv = RawCADInventory(
    file_path="samples/case_01_studio.dxf",
    drawing_type="dxf",
    units_detected=parsed["units_detected"],
    scale_factor_to_m=parsed["scale_factor_to_m"],
    elements=[ExtractedElement.model_validate(e) for e in parsed["cpu_elements"]],
)
sels = []
for el in inv.elements:
    r = find_best_rate(el.category, el.subtype, el.unit, rate_book_id="IN-BASE-2026")
    sels.append(BOQLineSelection(element_id=el.element_id, rate_code=r["rate_code"], quantity=el.quantity, unit=el.unit))
boq, _, _ = compute_boq_from_selections(sels, inv, project_name="ZeroGPU", rate_book_id="IN-BASE-2026")
rep = validate_boq(inv, boq, run_llm_audit=False, rate_book_id="IN-BASE-2026")
assert rep.passed
build_boq_workbook(
    boq=boq, inventory=inv, validation_report=rep.model_dump(),
    human_decision=None, agent_todos=[], execution_log=[],
    out_path=Path(r"{tmp_path}") / "zero_gpu.xlsx", thread_id="zg",
)
render_traceability_overlay(
    file_path="samples/case_01_studio.dxf", inventory=inv, boq=boq,
    out_dir=Path(r"{tmp_path}"), thread_id="zg",
)
assert "torch" not in sys.modules, "torch was unexpectedly imported!"
print("OK_ZERO_TORCH")
"""
    proc = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True, check=False)
    assert proc.returncode == 0, f"stderr:\n{proc.stderr}\nstdout:\n{proc.stdout}"
    assert "OK_ZERO_TORCH" in proc.stdout


def test_init_rates_db_is_noop_when_already_seeded() -> None:
    rates_path = Path("rates.db")
    json_path = Path("rates_fallback.json")
    assert rates_path.exists() and json_path.exists()
    mtime_db_before = rates_path.stat().st_mtime_ns
    mtime_json_before = json_path.stat().st_mtime_ns

    init_rates_db()

    assert rates_path.stat().st_mtime_ns == mtime_db_before
    assert json_path.stat().st_mtime_ns == mtime_json_before

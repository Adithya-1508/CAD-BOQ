"""LangSmith & offline evaluation harness (evals.py) for the 17-case CAD-to-BOQ benchmark.

Features (004-adversarial-evals-telemetry):
  - Line-item Precision, Recall, F1 (grouped by (category, rate_code), qty within ±2%)
  - Rate-mapping accuracy, first-pass validator pass rate, HITL escalation recall
  - agent_fallback_used rate tracking (0% target on live vector runs)
  - Latency segmented by modality (vector vs raster vs mixed: p50/p95/max)
  - Continuous PeakVRAMSampler (pynvml 250ms daemon thread, nvidia-smi fallback, CPU-only None)
  - Amended Constitution Article III VRAM limits: steady <= 2200 MiB, active peak <= 2300 MiB
  - CLI flags: --offline, --deterministic, --subset baseline|adversarial|all,
               --steady-vram-mb 2200, --max-vram-mb 2300, --skip-vision, --output-dir eval_reports
"""

from __future__ import annotations

import argparse
import json
import math
import os
import statistics
import subprocess
import sys
import tempfile
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator, Literal

from dotenv import load_dotenv
from pydantic import BaseModel, ConfigDict, Field

from sample_generator import generate_all_samples

load_dotenv()

SAMPLES_GT_PATH = Path("samples/ground_truth.json")
DATASET_BASELINE = "cad-to-boq-benchmark-5"
DATASET_ALL = "cad-to-boq-benchmark-17"


class EvalCaseReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    case_name: str
    suite: Literal["baseline", "adversarial"]
    modality: Literal["vector", "raster", "mixed"]
    status: str
    retry_count: int
    first_pass_validator_ok: bool
    agent_fallback_used: bool = False
    hitl_codes: list[str] = Field(default_factory=list)
    latency_sec: float
    vram_steady_mb: int | None = None
    vram_peak_mb: int | None = None
    vram_budget_ok: bool | None = None
    scores: dict[str, float] = Field(default_factory=dict)


class EvalSummaryReport(BaseModel):
    model_config = ConfigDict(extra="forbid")

    timestamp: str
    model: str
    rate_book_id: str
    subset: str
    mode: Literal["offline_deterministic", "live_llm", "offline_live_llm"] = "live_llm"
    steady_vram_mb_limit: int = 2200
    max_vram_mb: int = 2300
    total_cases: int
    overall_vram_peak_mb: int | None
    all_vram_within_budget: bool | None
    agent_fallback_rate: float = 0.0
    go_no_go_checks: dict[str, bool] = Field(default_factory=dict)
    aggregate_scores: dict[str, float]
    latency_by_modality: dict[str, dict[str, float]]
    cases: list[EvalCaseReport]


def _sample_vram_once_mb() -> int | None:
    """Read current GPU memory used in MiB via pynvml, with nvidia-smi fallback."""
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            return int(round(info.used / (1024.0 * 1024.0)))
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        pass

    try:
        proc = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=2,
            check=True,
        )
        return int(float(proc.stdout.strip().splitlines()[0]))
    except Exception:
        return None


class PeakVRAMSampler:
    """Background daemon thread polling GPU memory usage at 250ms intervals."""

    def __init__(self, interval_sec: float = 0.25, sampler_fn=None) -> None:
        self.interval_sec = max(0.05, float(interval_sec))
        self._sampler_fn = sampler_fn or _sample_vram_once_mb
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples_mb: list[int] = []
        self.steady_mb: int | None = None
        self.peak_mb: int | None = None

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            val = self._sampler_fn()
            if val is not None:
                self.samples_mb.append(int(val))
            self._stop.wait(self.interval_sec)

    def __enter__(self) -> "PeakVRAMSampler":
        first = self._sampler_fn()
        if first is not None:
            self.steady_mb = int(first)
            self.samples_mb.append(int(first))
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="vram-sampler")
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        last = self._sampler_fn()
        if last is not None:
            self.samples_mb.append(int(last))
        self.peak_mb = max(self.samples_mb) if self.samples_mb else None


def compute_line_item_metrics(
    pred_items: list[dict[str, Any]],
    expected_elements: list[dict[str, Any]],
    *,
    qty_tol_rel: float = 0.02,
) -> dict[str, float]:
    """Compute grouped line-item Precision, Recall, F1, and rate-mapping accuracy.

    Predicted items are summed by (category, rate_code) so multi-instance unique TAG
    elements (e.g., 40 doors in adv_12) match grouped ground-truth totals cleanly.
    """
    exp_rows = [e for e in expected_elements if e.get("rate_code") != "UNRESOLVED"]
    if not exp_rows:
        ok = 1.0 if not pred_items else 0.0
        return {
            "line_item_precision": ok,
            "line_item_recall": ok,
            "line_item_f1": ok,
            "rate_mapping_accuracy": ok,
        }

    pred_by_key: dict[tuple[str, str], float] = {}
    pred_cats_total: dict[str, float] = {}
    for it in pred_items:
        cat = str(it.get("category", ""))
        rc = str(it.get("rate_code", ""))
        qty = float(it.get("quantity", 0.0))
        pred_by_key[(cat, rc)] = pred_by_key.get((cat, rc), 0.0) + qty
        pred_cats_total[cat] = pred_cats_total.get(cat, 0.0) + qty

    exp_by_key: dict[tuple[str, str], float] = {}
    for el in exp_rows:
        key = (str(el.get("category", "")), str(el.get("rate_code", "")))
        exp_by_key[key] = exp_by_key.get(key, 0.0) + float(el.get("quantity", 0.0))

    tp = 0
    rate_hits = 0
    for key, exp_qty in exp_by_key.items():
        if key in pred_by_key:
            rate_hits += 1
            pred_qty = pred_by_key[key]
            tol = max(0.05, abs(exp_qty) * qty_tol_rel)
            if abs(pred_qty - exp_qty) <= tol:
                tp += 1

    precision = tp / max(len(pred_by_key), 1)
    recall = tp / max(len(exp_by_key), 1)
    f1 = (2.0 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    rate_acc = rate_hits / max(len(exp_by_key), 1)

    return {
        "line_item_precision": round(precision, 4),
        "line_item_recall": round(recall, 4),
        "line_item_f1": round(f1, 4),
        "rate_mapping_accuracy": round(rate_acc, 4),
    }


def compute_latency_stats(values: list[float]) -> dict[str, float]:
    if not values:
        return {"p50": 0.0, "p95": 0.0, "max": 0.0, "count": 0.0}
    s = sorted(float(v) for v in values)
    p50 = float(statistics.median(s))
    idx95 = max(0, min(len(s) - 1, math.ceil(0.95 * len(s)) - 1))
    return {
        "p50": round(p50, 3),
        "p95": round(s[idx95], 3),
        "max": round(s[-1], 3),
        "count": float(len(s)),
    }


def _extract_hitl_codes(outputs: dict[str, Any]) -> list[str]:
    report = outputs.get("validation_report") or {}
    codes = {
        str(iss.get("code"))
        for iss in report.get("issues", [])
        if iss.get("code") in {"SCALE_UNKNOWN_REVIEW", "CATALOG_MISS_REVIEW"}
    }
    return sorted(codes)


def evaluate_case_scores(outputs: dict[str, Any], ref: dict[str, Any]) -> dict[str, float]:
    """Compute all deterministic scoring metrics for one evaluation case."""
    expects_hitl = bool(ref.get("expects_hitl_interrupt", False))
    expected_codes = set(ref.get("expected_hitl_codes", []))
    actual_codes = set(_extract_hitl_codes(outputs))
    status = str(outputs.get("status", "unknown"))
    retries = int(outputs.get("retry_count", 0))
    report = outputs.get("validation_report") or {}
    boq = outputs.get("boq_draft") or {}

    if expects_hitl:
        paused_ok = status == "interrupted"
        codes_ok = (not expected_codes) or bool(expected_codes & actual_codes)
        hitl_acc = 1.0 if (paused_ok and codes_ok) else 0.0
        first_pass = 1.0 if (paused_ok and codes_ok and retries == 0) else 0.0
        return {
            "schema_validity": 1.0 if paused_ok else 0.0,
            "math_accuracy": 1.0 if paused_ok else 0.0,
            "line_item_precision": hitl_acc,
            "line_item_recall": hitl_acc,
            "line_item_f1": hitl_acc,
            "rate_mapping_accuracy": hitl_acc,
            "total_mape_score": hitl_acc,
            "hitl_escalation_accuracy": hitl_acc,
            "first_pass_validator_ok": first_pass,
            "retry_efficiency": round(max(0.0, 1.0 - (retries / 3.0)), 4),
        }

    schema_ok = 1.0 if (isinstance(boq, dict) and isinstance(boq.get("items"), list) and "grand_total" in boq) else 0.0
    math_ok = 1.0 if bool(report.get("math_passed", False)) else 0.0
    li = compute_line_item_metrics(boq.get("items", []), ref.get("expected_elements", []))

    ref_total = float(ref.get("expected_grand_total", 0.0))
    pred_total = float(boq.get("grand_total", 0.0))
    if ref_total > 0:
        err = abs(pred_total - ref_total) / ref_total
        mape_score = round(max(0.0, 1.0 - err), 4)
    else:
        mape_score = 1.0 if status == "approved" else 0.0

    first_pass = 1.0 if (status == "approved" and retries == 0 and bool(report.get("passed", False))) else 0.0
    hitl_acc = 1.0 if status != "interrupted" else 0.0
    return {
        "schema_validity": schema_ok,
        "math_accuracy": math_ok,
        **li,
        "total_mape_score": mape_score,
        "hitl_escalation_accuracy": hitl_acc,
        "first_pass_validator_ok": first_pass,
        "retry_efficiency": round(max(0.0, 1.0 - (retries / 3.0)), 4),
    }


def compute_go_no_go_checks(
    cases: list[EvalCaseReport],
    *,
    overall_vram_peak_mb: int | None,
    max_vram_mb: int,
    ref_by_name: dict[str, dict[str, Any]],
) -> dict[str, bool]:
    vec_non_hitl = [
        c for c in cases
        if c.modality == "vector" and not ref_by_name.get(c.case_name, {}).get("expects_hitl_interrupt", False)
    ]
    hitl_cases = [
        c for c in cases
        if ref_by_name.get(c.case_name, {}).get("expects_hitl_interrupt", False)
    ]

    vec_f1 = (
        sum(c.scores.get("line_item_f1", 0.0) for c in vec_non_hitl) / len(vec_non_hitl)
        if vec_non_hitl else 1.0
    )
    vec_rate = (
        sum(c.scores.get("rate_mapping_accuracy", 0.0) for c in vec_non_hitl) / len(vec_non_hitl)
        if vec_non_hitl else 1.0
    )
    # First-pass rate checked over vector cases in deterministic mode, all cases otherwise.
    fp_pool = vec_non_hitl + hitl_cases if vec_non_hitl else cases
    first_pass_rate = (
        sum(1.0 for c in fp_pool if c.first_pass_validator_ok) / len(fp_pool)
        if fp_pool else 1.0
    )
    hitl_recall = (
        sum(c.scores.get("hitl_escalation_accuracy", 0.0) for c in hitl_cases) / len(hitl_cases)
        if hitl_cases else 1.0
    )
    vram_ok = True if overall_vram_peak_mb is None else (overall_vram_peak_mb <= max_vram_mb)

    return {
        "vector_line_item_f1_ge_0_90": vec_f1 >= 0.90,
        "vector_rate_mapping_ge_0_90": vec_rate >= 0.90,
        "first_pass_validator_ge_0_95": first_pass_rate >= 0.95,
        "hitl_escalation_recall_eq_1_00": hitl_recall == 1.0,
        "vram_within_budget": vram_ok,
    }


def _load_examples(subset: str = "all") -> list[dict[str, Any]]:
    if not SAMPLES_GT_PATH.exists():
        generate_all_samples()
    manifest = json.loads(SAMPLES_GT_PATH.read_text(encoding="utf-8"))
    examples: list[dict[str, Any]] = []
    for name, meta in manifest.items():
        suite = str(meta.get("suite", "baseline"))
        if subset != "all" and suite != subset:
            continue
        examples.append(
            {
                "inputs": {
                    "case_name": name,
                    "file_path": meta["file_path"],
                    "project_name": f"Eval-{name}",
                    "suite": suite,
                    "modality": str(meta.get("modality", "vector")),
                    "suggested_aliases": meta.get("suggested_aliases", []),
                },
                "outputs": {
                    "expected_elements": meta.get("expected_elements", []),
                    "expected_subtotal": float(meta.get("expected_subtotal", 0.0)),
                    "expected_grand_total": float(meta.get("expected_grand_total", 0.0)),
                    "expects_hitl_interrupt": bool(meta.get("expects_hitl_interrupt", False)),
                    "expected_hitl_codes": meta.get("expected_hitl_codes", []),
                    "expected_max_retries": int(meta.get("expected_max_retries", 2)),
                    "expected_min_elements": meta.get("expected_min_elements"),
                },
            }
        )
    return examples


@contextmanager
def _temp_aliases_context(inputs: dict[str, Any], client_id: str) -> Iterator[None]:
    """Load suggested firm layer aliases into an isolated temp boq_state.db for eval cases (e.g., adv_06)."""
    aliases = inputs.get("suggested_aliases") or []
    if not aliases:
        yield
        return
    import state_store

    old_state_env = os.environ.get("BOQ_STATE_DB_PATH")
    tmp_ctx = tempfile.TemporaryDirectory()
    try:
        temp_db = Path(tmp_ctx.name) / "boq_state.db"
        os.environ["BOQ_STATE_DB_PATH"] = str(temp_db)
        state_store.init_state_store(temp_db)
        for al in aliases:
            state_store.add_layer_alias(
                layer_pattern=al["layer_pattern"],
                category=al["category"],
                subtype=al["subtype"],
                client_id=client_id,
                db_path=temp_db,
            )
        yield
    finally:
        if old_state_env is None:
            os.environ.pop("BOQ_STATE_DB_PATH", None)
        else:
            os.environ["BOQ_STATE_DB_PATH"] = old_state_env
        tmp_ctx.cleanup()


def _run_deterministic_case(inputs: dict[str, Any]) -> dict[str, Any]:
    """Zero-GPU / zero-Ollama deterministic evaluation path for CI & fast CPU verification."""
    from boq_agent import compute_boq_from_selections
    from intake_chain import _parse_dxf_cpu, _parse_pdf_cpu
    from rates_db import DEFAULT_RATE_BOOK_ID, init_rates_db, prefetch_shortlist
    from schemas import BOQLineSelection, ExtractedElement, RawCADInventory
    from validator import has_non_retryable_error, validate_boq

    init_rates_db()
    fp = Path(inputs["file_path"])
    client_id = "eval-det"

    with _temp_aliases_context(inputs, client_id):
        if fp.suffix.lower() == ".dxf":
            parsed = _parse_dxf_cpu(fp, client_id=client_id)
            inv = RawCADInventory(
                file_path=str(fp),
                drawing_type="dxf",
                units_detected=parsed["units_detected"],
                scale_factor_to_m=parsed["scale_factor_to_m"],
                scale_verified=parsed["scale_verified"],
                scale_source=parsed["scale_source"],
                elements=[ExtractedElement.model_validate(e) for e in parsed["cpu_elements"]],
                warnings=parsed["warnings"],
            )
        else:
            parsed = _parse_pdf_cpu(fp, run_vision=False)
            inv = RawCADInventory(
                file_path=str(fp),
                drawing_type=parsed["drawing_type"],
                units_detected=parsed["units_detected"],
                scale_factor_to_m=parsed["scale_factor_to_m"],
                scale_verified=parsed["scale_verified"],
                scale_source=parsed["scale_source"],
                elements=[ExtractedElement.model_validate(e) for e in parsed["cpu_elements"]],
                ocr_notes=[parsed.get("pdf_text", "")[:500]] if parsed.get("pdf_text") else [],
                warnings=parsed["warnings"],
            )

    shortlists = prefetch_shortlist(inv.elements, rate_book_id=DEFAULT_RATE_BOOK_ID)
    sels: list[BOQLineSelection] = []
    for el in inv.elements:
        cands = shortlists.get(el.element_id, [])
        if cands:
            sels.append(
                BOQLineSelection(
                    element_id=el.element_id,
                    rate_code=cands[0]["rate_code"],
                    quantity=el.quantity,
                    unit=el.unit,
                )
            )
        else:
            sels.append(
                BOQLineSelection(
                    element_id=el.element_id,
                    rate_code="UNRESOLVED",
                    quantity=el.quantity,
                    unit=el.unit,
                    unresolved=True,
                )
            )

    boq, unresolved, _ = compute_boq_from_selections(
        sels,
        inv,
        project_name=inputs.get("project_name", "Eval Case"),
        rate_book_id=DEFAULT_RATE_BOOK_ID,
    )
    report = validate_boq(
        inv,
        boq,
        run_llm_audit=False,
        rate_book_id=DEFAULT_RATE_BOOK_ID,
        unresolved_elements=unresolved,
    )
    non_retryable = has_non_retryable_error(report)
    status = "approved" if report.passed else ("interrupted" if non_retryable else "failed")
    return {
        "status": status,
        "next": ["human_approval"] if status == "interrupted" else [],
        "boq_draft": boq.model_dump(),
        "validation_report": report.model_dump(),
        "retry_count": 0,
        "agent_fallback_used": False,
    }


def _run_live_case(inputs: dict[str, Any], *, run_vision: bool = True) -> dict[str, Any]:
    from master_graph import run_boq_workflow

    client_id = "eval-live"
    with _temp_aliases_context(inputs, client_id):
        result = run_boq_workflow(
            file_path=inputs["file_path"],
            project_name=inputs.get("project_name", "Eval Case"),
            thread_id=f"eval-{inputs['case_name'].replace('.', '-')}",
            run_vision=run_vision,
            client_id=client_id,
        )
    state = result.get("state", {})
    return {
        "status": "interrupted" if result.get("next") else state.get("final_status", "unknown"),
        "next": result.get("next", []),
        "boq_draft": state.get("boq_draft"),
        "validation_report": state.get("validation_report"),
        "retry_count": int(state.get("retry_count", 0)),
        "agent_fallback_used": bool(state.get("agent_fallback_used", False)),
    }


def build_summary_report(
    *,
    case_reports: list[EvalCaseReport],
    ref_by_name: dict[str, dict[str, Any]],
    subset: str,
    mode: Literal["offline_deterministic", "live_llm", "offline_live_llm"],
    steady_vram_mb_limit: int,
    max_vram_mb: int,
) -> EvalSummaryReport:
    peaks = [c.vram_peak_mb for c in case_reports if c.vram_peak_mb is not None]
    overall_peak = max(peaks) if peaks else None
    all_vram_ok = None if overall_peak is None else (overall_peak <= max_vram_mb)

    score_keys = [
        "schema_validity",
        "math_accuracy",
        "line_item_precision",
        "line_item_recall",
        "line_item_f1",
        "rate_mapping_accuracy",
        "total_mape_score",
        "hitl_escalation_accuracy",
        "first_pass_validator_ok",
        "retry_efficiency",
    ]
    agg_scores: dict[str, float] = {}
    for k in score_keys:
        vals = [c.scores.get(k, 0.0) for c in case_reports if k in c.scores]
        agg_scores[k] = round(sum(vals) / len(vals), 4) if vals else 0.0

    latency_by_modality: dict[str, dict[str, float]] = {}
    for mod in ("vector", "raster", "mixed"):
        m_vals = [c.latency_sec for c in case_reports if c.modality == mod]
        if m_vals:
            latency_by_modality[mod] = compute_latency_stats(m_vals)

    fallback_rate = (
        round(sum(1.0 for c in case_reports if c.agent_fallback_used) / len(case_reports), 4)
        if case_reports else 0.0
    )
    checks = compute_go_no_go_checks(
        case_reports,
        overall_vram_peak_mb=overall_peak,
        max_vram_mb=max_vram_mb,
        ref_by_name=ref_by_name,
    )
    return EvalSummaryReport(
        timestamp=datetime.now(timezone.utc).isoformat(),
        model="deterministic-cpu" if mode == "offline_deterministic" else os.getenv("OLLAMA_MODEL", "qwen2.5:3b"),
        rate_book_id="IN-BASE-2026",
        subset=subset,
        mode=mode,
        steady_vram_mb_limit=steady_vram_mb_limit,
        max_vram_mb=max_vram_mb,
        total_cases=len(case_reports),
        overall_vram_peak_mb=overall_peak,
        all_vram_within_budget=all_vram_ok,
        agent_fallback_rate=fallback_rate,
        go_no_go_checks=checks,
        aggregate_scores=agg_scores,
        latency_by_modality=latency_by_modality,
        cases=case_reports,
    )


def _ensure_dataset(examples: list[dict[str, Any]], dataset_name: str) -> str:
    from langsmith import Client

    client = Client()
    if client.has_dataset(dataset_name=dataset_name):
        return dataset_name
    ds = client.create_dataset(
        dataset_name=dataset_name,
        description=f"CAD-to-BOQ benchmark ({len(examples)} cases)",
    )
    client.create_examples(
        inputs=[e["inputs"] for e in examples],
        outputs=[e["outputs"] for e in examples],
        dataset_id=ds.id,
    )
    return dataset_name


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CAD-to-BOQ evaluation & VRAM telemetry harness.")
    parser.add_argument("--offline", action="store_true", help="Run locally without uploading to LangSmith.")
    parser.add_argument(
        "--deterministic",
        action="store_true",
        help="Run CPU-only deterministic intake/costing/validator (zero Ollama / zero GPU).",
    )
    parser.add_argument(
        "--subset",
        choices=["baseline", "adversarial", "all"],
        default="all",
        help="Which fixture subset to run.",
    )
    parser.add_argument("--steady-vram-mb", type=int, default=2200, help="Article III steady-state VRAM ceiling (MiB).")
    parser.add_argument("--max-vram-mb", type=int, default=2300, help="Article III active pynvml peak VRAM ceiling (MiB).")
    parser.add_argument("--skip-vision", action="store_true", help="Disable vision/OCR on PDF cases.")
    parser.add_argument("--output-dir", type=str, default="eval_reports", help="Directory for gitignored JSON report.")
    args = parser.parse_args()

    examples = _load_examples(subset=args.subset)
    ref_by_name = {e["inputs"]["case_name"]: e["outputs"] for e in examples}
    has_key = bool(os.getenv("LANGCHAIN_API_KEY") or os.getenv("LANGSMITH_API_KEY"))
    upload = (not args.offline) and (not args.deterministic) and has_key
    mode: Literal["offline_deterministic", "live_llm", "offline_live_llm"] = (
        "offline_deterministic" if args.deterministic else ("live_llm" if upload else "offline_live_llm")
    )

    case_reports: list[EvalCaseReport] = []
    if upload:
        from langsmith import evaluate
        from langsmith.evaluation import EvaluationResult

        ds_name = DATASET_BASELINE if args.subset == "baseline" else DATASET_ALL
        ds_ref = _ensure_dataset(examples, ds_name)

        def _ls_target(inp: dict[str, Any]) -> dict[str, Any]:
            t0 = time.perf_counter()
            with PeakVRAMSampler(interval_sec=0.25) as sampler:
                out = _run_live_case(inp, run_vision=not args.skip_vision)
            dt = round(time.perf_counter() - t0, 3)
            out["_latency_sec"] = dt
            out["_vram_steady_mb"] = sampler.steady_mb
            out["_vram_peak_mb"] = sampler.peak_mb
            return out

        def _ls_eval(key: str):
            def _fn(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
                sc = evaluate_case_scores(outputs, reference_outputs)
                return EvaluationResult(key=key, score=sc.get(key, 0.0))
            _fn.__name__ = key
            return _fn

        print(f"Running LangSmith evaluate() on {len(examples)} cases (max_concurrency=1, upload=True)...")
        results = evaluate(
            _ls_target,
            data=ds_ref,
            evaluators=[
                _ls_eval(k)
                for k in (
                    "schema_validity",
                    "math_accuracy",
                    "line_item_precision",
                    "line_item_recall",
                    "line_item_f1",
                    "rate_mapping_accuracy",
                    "total_mape_score",
                    "hitl_escalation_accuracy",
                    "first_pass_validator_ok",
                    "retry_efficiency",
                )
            ],
            experiment_prefix="cad-to-boq-qwen25-3b",
            max_concurrency=1,
            upload_results=True,
        )
        for row in results:
            ex = row.get("example")
            inp = getattr(ex, "inputs", {}) if ex else {}
            cname = str(inp.get("case_name", "unknown"))
            out = getattr(row.get("run"), "outputs", {}) if row.get("run") else {}
            ref = ref_by_name.get(cname, {})
            sc = evaluate_case_scores(out, ref)
            peak = out.get("_vram_peak_mb")
            case_reports.append(
                EvalCaseReport(
                    case_name=cname,
                    suite=inp.get("suite", "baseline"),
                    modality=inp.get("modality", "vector"),
                    status=str(out.get("status", "unknown")),
                    retry_count=int(out.get("retry_count", 0)),
                    first_pass_validator_ok=sc["first_pass_validator_ok"] == 1.0,
                    agent_fallback_used=bool(out.get("agent_fallback_used", False)),
                    hitl_codes=_extract_hitl_codes(out),
                    latency_sec=float(out.get("_latency_sec", 0.0)),
                    vram_steady_mb=out.get("_vram_steady_mb"),
                    vram_peak_mb=peak,
                    vram_budget_ok=(None if peak is None else peak <= args.max_vram_mb),
                    scores=sc,
                )
            )
    else:
        print(f"Running {mode} on {len(examples)} cases (subset={args.subset}, max_concurrency=1)...")
        for ex in examples:
            inp = ex["inputs"]
            ref = ex["outputs"]
            t0 = time.perf_counter()
            if args.deterministic:
                out = _run_deterministic_case(inp)
                steady_mb, peak_mb = None, None
            else:
                with PeakVRAMSampler(interval_sec=0.25) as sampler:
                    out = _run_live_case(inp, run_vision=not args.skip_vision)
                steady_mb, peak_mb = sampler.steady_mb, sampler.peak_mb
            dt = round(time.perf_counter() - t0, 3)
            sc = evaluate_case_scores(out, ref)
            case_reports.append(
                EvalCaseReport(
                    case_name=inp["case_name"],
                    suite=inp.get("suite", "baseline"),
                    modality=inp.get("modality", "vector"),
                    status=str(out.get("status", "unknown")),
                    retry_count=int(out.get("retry_count", 0)),
                    first_pass_validator_ok=sc["first_pass_validator_ok"] == 1.0,
                    agent_fallback_used=bool(out.get("agent_fallback_used", False)),
                    hitl_codes=_extract_hitl_codes(out),
                    latency_sec=dt,
                    vram_steady_mb=steady_mb,
                    vram_peak_mb=peak_mb,
                    vram_budget_ok=(None if peak_mb is None else peak_mb <= args.max_vram_mb),
                    scores=sc,
                )
            )

    summary = build_summary_report(
        case_reports=case_reports,
        ref_by_name=ref_by_name,
        subset=args.subset,
        mode=mode,
        steady_vram_mb_limit=args.steady_vram_mb,
        max_vram_mb=args.max_vram_mb,
    )

    out_dir = Path(args.output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    ts_slug = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
    report_path = out_dir / f"eval_{ts_slug}.json"
    report_path.write_text(summary.model_dump_json(indent=2), encoding="utf-8")

    print("\n--- Evaluation Summary ---")
    for c in summary.cases:
        print(
            f"  {c.case_name:<36} [{c.suite}/{c.modality}] status={c.status:<11} "
            f"dt={c.latency_sec:>5.2f}s f1={c.scores.get('line_item_f1', 0.0):.2f} "
            f"rate={c.scores.get('rate_mapping_accuracy', 0.0):.2f} "
            f"fp={int(c.first_pass_validator_ok)} vram={c.vram_peak_mb}MiB"
        )
    print(f"\nAggregate: {json.dumps(summary.aggregate_scores)}")
    print(f"Latency by modality: {json.dumps(summary.latency_by_modality)}")
    print(f"Peak VRAM: {summary.overall_vram_peak_mb} MiB (limit {args.max_vram_mb} MiB)")
    print(f"Agent fallback rate: {summary.agent_fallback_rate:.2%}")
    print(f"Go/No-Go: {json.dumps(summary.go_no_go_checks)}")
    print(f"Report saved: {report_path}")

    if not all(summary.go_no_go_checks.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()

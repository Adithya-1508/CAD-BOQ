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
import urllib.request
import uuid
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
    is_hitl_case: bool = False
    is_alias_assisted: bool = False
    hitl_codes: list[str] = Field(default_factory=list)
    latency_sec: float
    vram_steady_mb: int | None = None
    compute_steady_mb: int | None = None
    steady_vram_source: Literal["compute", "ollama_ps_fallback", "device_fallback", "unavailable"] = "unavailable"
    vram_peak_mb: int | None = None
    device_peak_mb: int | None = None
    compute_peak_mb: int | None = None
    vram_source: Literal["compute", "device_fallback", "unavailable"] = "unavailable"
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
    headline_vector_count: int = 0
    overall_steady_vram_mb: int | None = None
    steady_vram_source: Literal["compute", "ollama_ps_fallback", "device_fallback", "unavailable"] = "unavailable"
    overall_vram_peak_mb: int | None
    overall_device_peak_mb: int | None = None
    overall_compute_peak_mb: int | None = None
    vram_source: Literal["compute", "device_fallback", "unavailable"] = "unavailable"
    all_vram_within_budget: bool | None
    agent_fallback_rate: float = 0.0
    hitl_summary: dict[str, float] = Field(default_factory=dict)
    alias_assisted_summary: dict[str, float] = Field(default_factory=dict)
    go_no_go_checks: dict[str, bool] = Field(default_factory=dict)
    aggregate_scores: dict[str, float]
    latency_by_modality: dict[str, dict[str, float]]
    cases: list[EvalCaseReport]


def _sample_vram_pair_mb() -> tuple[int | None, int | None]:
    """Read (device_used_mb, compute_apps_used_mb) via pynvml, with nvidia-smi fallback.

    Separates system-wide WDDM desktop/browser spikes (`device_used_mb`) from actual
    compute process allocations such as llama-server.exe + Python (`compute_apps_used_mb`).
    """
    device_mb: int | None = None
    compute_mb: int | None = None
    try:
        import pynvml

        pynvml.nvmlInit()
        try:
            handle = pynvml.nvmlDeviceGetHandleByIndex(0)
            info = pynvml.nvmlDeviceGetMemoryInfo(handle)
            device_mb = int(round(info.used / (1024.0 * 1024.0)))
            try:
                procs = pynvml.nvmlDeviceGetComputeRunningProcesses(handle)
                total_bytes = sum(
                    int(p.usedGpuMemory)
                    for p in procs
                    if getattr(p, "usedGpuMemory", None) is not None and int(p.usedGpuMemory) > 0
                )
                # Under Windows WDDM, nvmlDeviceGetComputeRunningProcesses may return rows with
                # usedGpuMemory == 0; treat 0 as unavailable (None) and fall back to device_mb.
                if total_bytes > 0:
                    compute_mb = int(round(total_bytes / (1024.0 * 1024.0)))
            except Exception:
                compute_mb = None
        finally:
            pynvml.nvmlShutdown()
    except Exception:
        pass

    if device_mb is None:
        try:
            proc = subprocess.run(
                ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            )
            device_mb = int(float(proc.stdout.strip().splitlines()[0]))
        except Exception:
            device_mb = None

    if compute_mb is None and device_mb is not None:
        try:
            cproc = subprocess.run(
                ["nvidia-smi", "--query-compute-apps=used_memory", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                timeout=2,
                check=True,
            )
            vals = []
            for ln in cproc.stdout.splitlines():
                txt = ln.strip()
                if not txt or "N/A" in txt.upper():
                    continue
                vals.append(float(txt))
            if vals:
                compute_mb = int(round(sum(vals)))
        except Exception:
            compute_mb = None

    return device_mb, compute_mb


def _query_ollama_ps_vram_mb(base_url: str | None = None, timeout: float = 2.0) -> int | None:
    """Query Ollama GET /api/ps and sum models[].size_vram (bytes -> MiB) for WDDM steady VRAM."""
    url = f"{(base_url or os.getenv('OLLAMA_BASE_URL', 'http://127.0.0.1:11434')).rstrip('/')}/api/ps"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        total_bytes = 0
        for model in payload.get("models") or []:
            if not isinstance(model, dict):
                continue
            size_vram = model.get("size_vram")
            if isinstance(size_vram, (int, float)) and not isinstance(size_vram, bool) and size_vram > 0:
                total_bytes += int(size_vram)
        if total_bytes > 0:
            return int(round(total_bytes / (1024.0 * 1024.0)))
        return None
    except Exception:
        return None


def _sample_vram_once_mb() -> int | None:
    """Backward-compatible single device-wide GPU memory reading in MiB."""
    device_mb, _ = _sample_vram_pair_mb()
    return device_mb


class PeakVRAMSampler:
    """Background daemon thread polling device-wide and compute-process VRAM at 250ms intervals."""

    def __init__(self, interval_sec: float = 0.25, sampler_fn=None, ollama_ps_fn=None) -> None:
        self.interval_sec = max(0.05, float(interval_sec))
        self._sampler_fn = sampler_fn or _sample_vram_pair_mb
        self._ollama_ps_fn = (
            ollama_ps_fn
            if ollama_ps_fn is not None
            else (_query_ollama_ps_vram_mb if sampler_fn is None else None)
        )
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self.samples_mb: list[int] = []
        self.compute_samples_mb: list[int] = []
        self.steady_mb: int | None = None
        self.peak_mb: int | None = None
        self.device_peak_mb: int | None = None
        self.compute_steady_mb: int | None = None
        self.compute_peak_mb: int | None = None
        self.steady_vram_source: Literal[
            "compute", "ollama_ps_fallback", "device_fallback", "unavailable"
        ] = "unavailable"

    def _read_pair(self) -> tuple[int | None, int | None]:
        raw = self._sampler_fn()
        if isinstance(raw, tuple):
            dev_v, cmp_v = raw[0], raw[1]
            return (
                int(dev_v) if dev_v is not None else None,
                int(cmp_v) if cmp_v is not None else None,
            )
        return (int(raw) if raw is not None else None), None

    def _record(self, dev_v: int | None, cmp_v: int | None, *, is_initial: bool = False) -> None:
        if dev_v is not None:
            if is_initial and self.steady_mb is None:
                self.steady_mb = dev_v
            self.samples_mb.append(dev_v)
        if cmp_v is not None and cmp_v > 0:
            if is_initial and self.compute_steady_mb is None:
                self.compute_steady_mb = cmp_v
            self.compute_samples_mb.append(cmp_v)

    def _poll_loop(self) -> None:
        while not self._stop.is_set():
            dev_v, cmp_v = self._read_pair()
            self._record(dev_v, cmp_v)
            self._stop.wait(self.interval_sec)

    def __enter__(self) -> "PeakVRAMSampler":
        dev_v, cmp_v = self._read_pair()
        self._record(dev_v, cmp_v, is_initial=True)
        self._stop.clear()
        self._thread = threading.Thread(target=self._poll_loop, daemon=True, name="vram-sampler")
        self._thread.start()
        return self

    def __exit__(self, *_exc) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
        dev_v, cmp_v = self._read_pair()
        self._record(dev_v, cmp_v)
        self.peak_mb = max(self.samples_mb) if self.samples_mb else None
        self.device_peak_mb = self.peak_mb
        self.compute_peak_mb = max(self.compute_samples_mb) if self.compute_samples_mb else None
        if self.compute_steady_mb is not None and self.compute_steady_mb > 0:
            self.steady_vram_source = "compute"
        elif self.device_peak_mb is not None and self._ollama_ps_fn is not None:
            ps_mb = self._ollama_ps_fn()
            if ps_mb is not None and ps_mb > 0:
                self.compute_steady_mb = ps_mb
                self.steady_vram_source = "ollama_ps_fallback"
            else:
                self.steady_vram_source = "device_fallback"
        elif self.steady_mb is not None:
            self.steady_vram_source = "device_fallback"
        else:
            self.steady_vram_source = "unavailable"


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
        if iss.get("code") in {"SCALE_UNKNOWN_REVIEW", "CATALOG_MISS_REVIEW", "INTAKE_DROPS_REVIEW"}
    }
    return sorted(codes)


def _solely_intake_drops_escalation(status: str, report: dict[str, Any]) -> bool:
    """True when HITL escalation is solely the feature-011 telemetry gate.

    INTAKE_DROPS_REVIEW means the validator correctly refused to auto-approve
    a BOQ whose intake dropped/skipped geometry or OCR, or reported a
    scale/dimension anomaly. That is the gate working, not a validator
    failure: every other deterministic check passed (any genuine failure
    would add its own error issue and break the "solely" condition).
    Warning-severity issues do not block approval and do not affect this
    classification. Callers must additionally gate this allowance on the
    ground-truth ``allows_intake_drops_review`` flag, so an unexpected
    escalation on a case that should approve clean is never excused.
    """
    if status != "interrupted":
        return False
    blocking_codes = {
        str(iss.get("code"))
        for iss in report.get("issues", [])
        if iss.get("severity") != "warning"
    }
    return blocking_codes == {"INTAKE_DROPS_REVIEW"}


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
        # Do NOT emit synthetic 1.0 line-item/rate/MAPE scores on HITL-pause cases.
        return {
            "schema_validity": 1.0 if paused_ok else 0.0,
            "hitl_escalation_accuracy": hitl_acc,
            "first_pass_validator_ok": first_pass,
            "retry_efficiency": round(max(0.0, 1.0 - (retries / 3.0)), 4),
        }

    schema_ok = 1.0 if (isinstance(boq, dict) and isinstance(boq.get("items"), list) and "grand_total" in boq) else 0.0
    # Drops-only allowance only where ground truth says this case
    # legitimately escalates (allows_intake_drops_review); elsewhere a
    # solely-drops interruption is an unexpected escalation and scores 0.
    drops_only = _solely_intake_drops_escalation(status, report) and bool(
        ref.get("allows_intake_drops_review", False)
    )
    # math_passed is False whenever any error issue exists, including the
    # telemetry gate alone; solely-drops proves the arithmetic checks passed.
    math_ok = 1.0 if (bool(report.get("math_passed", False)) or drops_only) else 0.0
    li = compute_line_item_metrics(boq.get("items", []), ref.get("expected_elements", []))

    ref_total = float(ref.get("expected_grand_total", 0.0))
    pred_total = float(boq.get("grand_total", 0.0))
    if ref_total > 0:
        err = abs(pred_total - ref_total) / ref_total
        mape_score = round(max(0.0, 1.0 - err), 4)
    else:
        # Consistent with first-pass/hitl/math: a flagged drops-only
        # escalation is accepted here too, not just clean approval.
        mape_score = 1.0 if (status == "approved" or drops_only) else 0.0

    # First-pass validator-ok: approved clean on first pass, OR correctly
    # escalated to HITL solely by the intake-drops gate on first pass.
    # Genuine validation failures (any other error code, retries, malformed
    # BOQ) still count against the metric; threshold unchanged.
    first_pass = (
        1.0
        if (
            retries == 0
            and (
                (status == "approved" and bool(report.get("passed", False)))
                or (drops_only and schema_ok == 1.0)
            )
        )
        else 0.0
    )
    hitl_acc = 1.0 if (status != "interrupted" or drops_only) else 0.0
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
    mode: Literal["offline_deterministic", "live_llm", "offline_live_llm"] = "offline_live_llm",
    overall_steady_vram_mb: int | None = None,
    steady_vram_mb_limit: int = 2200,
    subset: str = "all",
) -> dict[str, bool]:
    def _is_hitl(c: EvalCaseReport) -> bool:
        return bool(c.is_hitl_case or ref_by_name.get(c.case_name, {}).get("expects_hitl_interrupt", False))

    def _is_alias(c: EvalCaseReport) -> bool:
        return bool(c.is_alias_assisted or ref_by_name.get(c.case_name, {}).get("suggested_aliases"))

    vec_clean = [c for c in cases if c.modality == "vector" and not _is_hitl(c) and not _is_alias(c)]
    hitl_cases = [c for c in cases if _is_hitl(c)]
    manifest_has_hitl = any(bool(v.get("expects_hitl_interrupt", False)) for v in ref_by_name.values())

    vec_f1_ok = (
        (sum(c.scores.get("line_item_f1", 0.0) for c in vec_clean) / len(vec_clean)) >= 0.90
        if vec_clean
        else False
    )
    vec_rate_ok = (
        (sum(c.scores.get("rate_mapping_accuracy", 0.0) for c in vec_clean) / len(vec_clean)) >= 0.90
        if vec_clean
        else False
    )
    fp_pool = vec_clean
    first_pass_ok = (
        (sum(1.0 for c in fp_pool if c.first_pass_validator_ok) / len(fp_pool)) >= 0.95
        if fp_pool
        else False
    )
    if hitl_cases:
        hitl_ok = (sum(c.scores.get("hitl_escalation_accuracy", 0.0) for c in hitl_cases) / len(hitl_cases)) == 1.0
    else:
        hitl_ok = (not manifest_has_hitl) and (subset == "baseline") and bool(cases)

    if mode == "offline_deterministic":
        fallback_ok = True
        steady_ok = True
        vram_ok = True
    else:
        fallback_ok = (
            all(not c.agent_fallback_used for c in vec_clean)
            if vec_clean
            else False
        )
        steady_ok = (
            overall_steady_vram_mb is not None and overall_steady_vram_mb <= steady_vram_mb_limit
        )
        vram_ok = (
            overall_vram_peak_mb is not None and overall_vram_peak_mb <= max_vram_mb
        )

    return {
        "vector_line_item_f1_ge_0_90": vec_f1_ok,
        "vector_rate_mapping_ge_0_90": vec_rate_ok,
        "first_pass_validator_ge_0_95": first_pass_ok,
        "hitl_escalation_recall_eq_1_00": hitl_ok,
        "agent_fallback_rate_ok": fallback_ok,
        "steady_vram_within_budget": steady_ok,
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
                    "file_path": str(meta["file_path"]).replace("\\", "/"),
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
                    "allows_intake_drops_review": bool(
                        meta.get("allows_intake_drops_review", False)
                    ),
                    "expected_hitl_codes": meta.get("expected_hitl_codes", []),
                    "expected_max_retries": int(meta.get("expected_max_retries", 2)),
                    "expected_min_elements": meta.get("expected_min_elements"),
                    "suggested_aliases": meta.get("suggested_aliases", []),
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
    fp = Path(str(inputs["file_path"]).replace("\\", "/"))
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
            file_path=str(inputs["file_path"]).replace("\\", "/"),
            project_name=inputs.get("project_name", "Eval Case"),
            thread_id=f"eval-{inputs['case_name'].replace('.', '-')}-{uuid.uuid4().hex[:8]}",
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
    device_peaks = [
        (c.device_peak_mb if c.device_peak_mb is not None else c.vram_peak_mb)
        for c in case_reports
        if c.device_peak_mb is not None or c.vram_peak_mb is not None
    ]
    compute_peaks = [c.compute_peak_mb for c in case_reports if c.compute_peak_mb is not None and c.compute_peak_mb > 0]
    compute_steady_vals = [
        c.compute_steady_mb for c in case_reports if c.compute_steady_mb is not None and c.compute_steady_mb > 0
    ]
    device_steady_vals = [c.vram_steady_mb for c in case_reports if c.vram_steady_mb is not None]
    overall_device_peak = max(device_peaks) if device_peaks else overall_peak
    overall_compute_peak = max(compute_peaks) if compute_peaks else None
    if compute_steady_vals:
        overall_steady_vram: int | None = max(compute_steady_vals)
        steady_sources = {
            c.steady_vram_source
            for c in case_reports
            if c.compute_steady_mb is not None and c.compute_steady_mb > 0
        }
        steady_vram_source: Literal["compute", "ollama_ps_fallback", "device_fallback", "unavailable"] = (
            "ollama_ps_fallback" if "ollama_ps_fallback" in steady_sources else "compute"
        )
    elif device_steady_vals:
        overall_steady_vram = max(device_steady_vals)
        steady_vram_source = "device_fallback"
    else:
        overall_steady_vram = None
        steady_vram_source = "unavailable"
    if overall_compute_peak is not None:
        vram_source: Literal["compute", "device_fallback", "unavailable"] = "compute"
        gating_peak: int | None = overall_compute_peak
    elif overall_device_peak is not None:
        vram_source = "device_fallback"
        gating_peak = overall_device_peak
    else:
        vram_source = "unavailable"
        gating_peak = None
    all_vram_ok = None if gating_peak is None else (gating_peak <= max_vram_mb)

    hitl_cases = [
        c for c in case_reports
        if c.is_hitl_case or ref_by_name.get(c.case_name, {}).get("expects_hitl_interrupt", False)
    ]
    alias_cases = [
        c for c in case_reports
        if c.is_alias_assisted or ref_by_name.get(c.case_name, {}).get("suggested_aliases")
    ]
    clean_cases = [
        c for c in case_reports
        if c not in hitl_cases and c not in alias_cases
    ]
    headline_vector_count = sum(1 for c in clean_cases if c.modality == "vector")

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
    # Aggregate non-HITL, non-alias-assisted cases separately from HITL/alias sub-metrics.
    agg_scores: dict[str, float] = {}
    for k in score_keys:
        pool = hitl_cases if k == "hitl_escalation_accuracy" and hitl_cases else clean_cases
        vals = [c.scores.get(k, 0.0) for c in pool if k in c.scores]
        agg_scores[k] = round(sum(vals) / len(vals), 4) if vals else 0.0

    hitl_summary: dict[str, float] = {}
    if hitl_cases:
        hitl_summary = {
            "count": float(len(hitl_cases)),
            "hitl_escalation_accuracy": round(
                sum(c.scores.get("hitl_escalation_accuracy", 0.0) for c in hitl_cases) / len(hitl_cases), 4
            ),
            "first_pass_validator_ok": round(
                sum(1.0 for c in hitl_cases if c.first_pass_validator_ok) / len(hitl_cases), 4
            ),
        }

    alias_summary: dict[str, float] = {}
    if alias_cases:
        alias_summary = {
            "count": float(len(alias_cases)),
            "line_item_f1": round(
                sum(c.scores.get("line_item_f1", 0.0) for c in alias_cases) / len(alias_cases), 4
            ),
            "rate_mapping_accuracy": round(
                sum(c.scores.get("rate_mapping_accuracy", 0.0) for c in alias_cases) / len(alias_cases), 4
            ),
            "first_pass_validator_ok": round(
                sum(1.0 for c in alias_cases if c.first_pass_validator_ok) / len(alias_cases), 4
            ),
        }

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
        overall_vram_peak_mb=gating_peak,
        max_vram_mb=max_vram_mb,
        ref_by_name=ref_by_name,
        mode=mode,
        overall_steady_vram_mb=overall_steady_vram,
        steady_vram_mb_limit=steady_vram_mb_limit,
        subset=subset,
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
        headline_vector_count=headline_vector_count,
        overall_steady_vram_mb=overall_steady_vram,
        steady_vram_source=steady_vram_source,
        overall_vram_peak_mb=gating_peak,
        overall_device_peak_mb=overall_device_peak,
        overall_compute_peak_mb=overall_compute_peak,
        vram_source=vram_source,
        all_vram_within_budget=all_vram_ok,
        agent_fallback_rate=fallback_rate,
        hitl_summary=hitl_summary,
        alias_assisted_summary=alias_summary,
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


def build_synthetic_cpwd_1000_rows(count: int = 1000) -> list[dict[str, Any]]:
    """Generate a deterministic synthetic Indian CPWD/DSR-style schedule (used inside tmp_path only)."""
    templates = [
        ("wall", "m2", "brick", "burnt clay brick masonry wall mortar"),
        ("wall", "m2", "aac", "autoclaved aerated concrete block partition wall"),
        ("wall", "m2", "rcc", "reinforced cement concrete shear wall formwork"),
        ("wall", "m2", "drywall", "gypsum board drywall partition GI stud"),
        ("door", "nos", "flush", "solid core flush door shutter frame hardware"),
        ("door", "nos", "teak", "seasoned teakwood panel entrance door lockset"),
        ("door", "nos", "fire", "fire rated steel door panic bar closer"),
        ("window", "nos", "alu", "powder coated aluminium sliding window glazing"),
        ("window", "nos", "upvc", "upvc casement window double glazed mesh"),
        ("room", "m2", "tile", "vitrified ceramic floor tile adhesive grout"),
        ("flooring", "m2", "granite", "polished granite slab flooring mirror finish"),
        ("flooring", "m2", "marble", "makrana italian marble flooring diamond polish"),
        ("flooring", "m2", "epoxy", "self levelling industrial epoxy floor coating"),
        ("slab", "m3", "conc", "ready mix concrete M25 M30 pour vibration"),
        ("slab", "m2", "shutter", "plywood steel centering shuttering slab beam"),
        ("ceiling", "m2", "gypsum", "false ceiling gypsum board peripheral channel"),
        ("ceiling", "m2", "acoustic", "mineral fiber acoustic grid ceiling tile"),
        ("fixture", "nos", "wc", "ceramic water closet concealed cistern sanitary"),
        ("fixture", "nos", "basin", "wash basin mixer vanity countertop plumbing"),
        ("fixture", "nos", "led", "recessed led luminaire ceiling panel electrical"),
        ("other", "m2", "plaster", "cement sand plaster smooth trowel finish"),
        ("other", "m2", "paint", "acrylic emulsion primer putty interior paint"),
        ("other", "m", "skirting", "ceramic vitrified skirting running meter"),
        ("other", "m", "pipe", "cpvc upvc water supply drainage pipeline"),
        ("other", "ls", "testing", "hydrostatic pressure testing commissioning allowance"),
    ]
    grades = ["M15", "M20", "M25", "M30", "100mm", "115mm", "150mm", "200mm", "230mm", "300mm"]
    finishes = ["matt", "gloss", "satin", "textured", "natural", "anodized", "laminated", "marine", "heavy", "standard"]
    specs = ["alpha", "beta", "gamma", "delta", "series1", "series2", "gradeA", "gradeB", "type1", "type2"]
    rows: list[dict[str, Any]] = []
    for i in range(count):
        cat, unit, slug, kw = templates[i % len(templates)]
        g = grades[(i // len(templates)) % len(grades)]
        f = finishes[(i // (len(templates) * 2)) % len(finishes)]
        s = specs[(i // (len(templates) * 4)) % len(specs)]
        variant = f"v{i:04d}"
        rows.append(
            {
                "rate_code": f"CPWD-{cat[:3].upper()}-{i + 1:04d}",
                "category": cat,
                "subtype": f"{slug}_{g.lower()}_{f}_{s}_{variant}",
                "description": f"CPWD DSR item {i + 1:04d} {g} {f} {s} {kw}",
                "keywords": f"cpwd dsr {kw} {g.lower()} {f} {s} {variant}",
                "unit": unit,
                "unit_rate": round(180.0 + (i % 50) * 145.5, 2),
                "wastage_pct": float(i % 6),
                "gst_pct": 12.0 if cat in {"slab", "room"} else (28.0 if slug in {"wc", "basin"} else 18.0),
            }
        )
    return rows


def run_fts1000_benchmark(work_dir: Path | None = None, *, count: int = 1000) -> dict[str, Any]:
    """Benchmark FTS5 BM25 latency, top-3 recall, and CATALOG_MISS_REVIEW false positives at 1,000-row scale."""
    import tempfile

    from rates_db import find_best_rate, import_rate_book, init_rates_db, search_rate_catalog_fts

    def _exec(root: Path) -> dict[str, Any]:
        db_file = root / "cpwd_bench.db"
        init_rates_db(db_path=db_file, json_path=root / "rates_fallback.json")
        src_json = root / "cpwd_1000.json"
        rows = build_synthetic_cpwd_1000_rows(count)
        src_json.write_text(json.dumps(rows), encoding="utf-8")

        rb_id = "IN-CPWD-SYNTH-1000"
        report = import_rate_book(
            src_json,
            rate_book_id=rb_id,
            region="India-CPWD",
            tier="standard",
            gst_mode="category_slab",
            db_path=db_file,
        )

        # Sample 100 deterministic queries spanning all 25 templates.
        step = max(1, count // 100)
        sample_rows = rows[::step][:100]
        latencies_ms: list[float] = []
        top3_hits = 0
        for r in sample_rows:
            query_txt = r["subtype"].replace("_", " ")
            t0 = time.perf_counter()
            hits = search_rate_catalog_fts(
                query_txt,
                category=r["category"],
                unit=r["unit"],
                rate_book_id=rb_id,
                limit=3,
                db_path=db_file,
            )
            latencies_ms.append((time.perf_counter() - t0) * 1000.0)
            if any(h["rate_code"] == r["rate_code"] for h in hits):
                top3_hits += 1

        # Verify 0% false positives on clearly out-of-catalog specialty items.
        specialty_queries = [
            ("fixture", "centrifugal_chiller_50tr", "nos"),
            ("door", "automatic_revolving_door", "nos"),
            ("wall", "curtain_glass_wall", "m2"),
            ("other", "passenger_elevator_10p", "nos"),
            ("fixture", "diesel_generator_500kva", "nos"),
            ("room", "cleanroom_iso5_epoxy_pod", "m2"),
            ("window", "motorized_skylight_dome", "nos"),
            ("slab", "helipad_post_tension_deck", "m3"),
            ("ceiling", "holographic_baffle_array", "m2"),
            ("other", "cryogenic_storage_tank", "nos"),
        ]
        false_positives = 0
        for cat, sub, unit in specialty_queries:
            if find_best_rate(cat, sub, unit, rate_book_id=rb_id, allow_fallback=False, db_path=db_file) is not None:
                false_positives += 1

        latencies_ms.sort()
        p50 = round(latencies_ms[len(latencies_ms) // 2], 3)
        p95 = round(latencies_ms[min(len(latencies_ms) - 1, int(0.95 * len(latencies_ms)))], 3)
        top3_recall = round(top3_hits / len(sample_rows), 4)
        fp_rate = round(false_positives / len(specialty_queries), 4)
        passed = p95 < 50.0 and top3_recall >= 0.95 and fp_rate == 0.0
        return {
            "rate_book_id": rb_id,
            "catalog_size": report.total_rows,
            "import_duration_ms": report.duration_ms,
            "queries_run": len(sample_rows),
            "latency_p50_ms": p50,
            "latency_p95_ms": p95,
            "top3_recall": top3_recall,
            "catalog_miss_fp_rate": fp_rate,
            "passed": passed,
        }

    if work_dir is not None:
        return _exec(work_dir)
    with tempfile.TemporaryDirectory() as td:
        return _exec(Path(td))


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CAD-to-BOQ evaluation & VRAM telemetry harness.")
    parser.add_argument("--offline", action="store_true", help="Run locally without uploading to LangSmith.")
    parser.add_argument(
        "--deterministic",
        action="store_true",
        help="Run CPU-only deterministic intake/costing/validator (zero Ollama / zero GPU).",
    )
    parser.add_argument(
        "--benchmark-fts1000",
        action="store_true",
        help="Run deterministic 1,000-row CPWD/DSR FTS5 benchmark in a temp directory.",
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

    if args.benchmark_fts1000:
        res = run_fts1000_benchmark()
        print(json.dumps(res, indent=2))
        if not res["passed"]:
            sys.exit(1)
        return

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
            out["_compute_steady_mb"] = sampler.compute_steady_mb
            out["_steady_vram_source"] = sampler.steady_vram_source
            out["_vram_peak_mb"] = sampler.peak_mb
            out["_device_peak_mb"] = sampler.device_peak_mb
            out["_compute_peak_mb"] = sampler.compute_peak_mb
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
            dev_peak = out.get("_device_peak_mb", peak)
            cmp_peak = out.get("_compute_peak_mb")
            if cmp_peak is not None and cmp_peak > 0:
                case_src: Literal["compute", "device_fallback", "unavailable"] = "compute"
                gating = cmp_peak
            elif dev_peak is not None:
                case_src = "device_fallback"
                gating = dev_peak
            else:
                case_src = "unavailable"
                gating = None
            case_reports.append(
                EvalCaseReport(
                    case_name=cname,
                    suite=inp.get("suite", "baseline"),
                    modality=inp.get("modality", "vector"),
                    status=str(out.get("status", "unknown")),
                    retry_count=int(out.get("retry_count", 0)),
                    first_pass_validator_ok=sc["first_pass_validator_ok"] == 1.0,
                    agent_fallback_used=bool(out.get("agent_fallback_used", False)),
                    is_hitl_case=bool(ref.get("expects_hitl_interrupt", False)),
                    is_alias_assisted=bool(inp.get("suggested_aliases")),
                    hitl_codes=_extract_hitl_codes(out),
                    latency_sec=float(out.get("_latency_sec", 0.0)),
                    vram_steady_mb=out.get("_vram_steady_mb"),
                    compute_steady_mb=out.get("_compute_steady_mb"),
                    steady_vram_source=out.get("_steady_vram_source", "unavailable"),
                    vram_peak_mb=peak,
                    device_peak_mb=dev_peak,
                    compute_peak_mb=cmp_peak,
                    vram_source=case_src,
                    vram_budget_ok=(None if gating is None else gating <= args.max_vram_mb),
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
                steady_mb, cmp_steady, steady_src, peak_mb, dev_peak, cmp_peak = (
                    None, None, "unavailable", None, None, None
                )
            else:
                with PeakVRAMSampler(interval_sec=0.25) as sampler:
                    out = _run_live_case(inp, run_vision=not args.skip_vision)
                steady_mb = sampler.steady_mb
                cmp_steady = sampler.compute_steady_mb
                steady_src = sampler.steady_vram_source
                peak_mb = sampler.peak_mb
                dev_peak = sampler.device_peak_mb
                cmp_peak = sampler.compute_peak_mb
            dt = round(time.perf_counter() - t0, 3)
            if cmp_peak is not None and cmp_peak > 0:
                case_src = "compute"
                gating = cmp_peak
            elif dev_peak is not None:
                case_src = "device_fallback"
                gating = dev_peak
            else:
                case_src = "unavailable"
                gating = None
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
                    is_hitl_case=bool(ref.get("expects_hitl_interrupt", False)),
                    is_alias_assisted=bool(inp.get("suggested_aliases")),
                    hitl_codes=_extract_hitl_codes(out),
                    latency_sec=dt,
                    vram_steady_mb=steady_mb,
                    compute_steady_mb=cmp_steady,
                    steady_vram_source=steady_src,
                    vram_peak_mb=peak_mb,
                    device_peak_mb=dev_peak,
                    compute_peak_mb=cmp_peak,
                    vram_source=case_src,
                    vram_budget_ok=(None if gating is None else gating <= args.max_vram_mb),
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
            f"fp={int(c.first_pass_validator_ok)} dev={c.device_peak_mb}MiB cmp={c.compute_peak_mb}MiB"
        )
    print(f"\nHeadline clean vector cases: {summary.headline_vector_count}")
    print(f"Aggregate (clean): {json.dumps(summary.aggregate_scores)}")
    if summary.hitl_summary:
        print(f"HITL sub-metric: {json.dumps(summary.hitl_summary)}")
    if summary.alias_assisted_summary:
        print(f"Alias-assisted sub-metric: {json.dumps(summary.alias_assisted_summary)}")
    print(f"Latency by modality: {json.dumps(summary.latency_by_modality)}")
    print(
        f"VRAM ({summary.vram_source}): steady={summary.overall_steady_vram_mb} MiB "
        f"({summary.steady_vram_source}, limit {args.steady_vram_mb}) | "
        f"device={summary.overall_device_peak_mb} MiB | "
        f"compute={summary.overall_compute_peak_mb} MiB (peak limit {args.max_vram_mb} MiB)"
    )
    print(f"Agent fallback rate: {summary.agent_fallback_rate:.2%}")
    print(f"Go/No-Go: {json.dumps(summary.go_no_go_checks)}")
    print(f"Report saved: {report_path}")

    if not all(summary.go_no_go_checks.values()):
        sys.exit(1)


if __name__ == "__main__":
    main()

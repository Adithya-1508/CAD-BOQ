"""LangSmith evaluation harness (evals.py) benchmarking all 5 CAD/PDF test cases.

Runs strictly with max_concurrency=1 to honor GTX 1650 (4GB VRAM) constraints.
Usage:
  python evals.py             # Uploads results to LangSmith if LANGCHAIN_API_KEY is configured
  python evals.py --offline   # Runs locally without uploading to LangSmith
"""

from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
from typing import Any

from dotenv import load_dotenv
from langsmith import Client, evaluate
from langsmith.evaluation import EvaluationResult

from gpu_guard import get_vram_snapshot
from master_graph import run_boq_workflow
from sample_generator import generate_all_samples

load_dotenv()

SAMPLES_GT_PATH = Path("samples/ground_truth.json")
DATASET_NAME = "cad-to-boq-benchmark-5"


def _load_examples() -> list[dict[str, Any]]:
    if not SAMPLES_GT_PATH.exists():
        generate_all_samples()
    manifest = json.loads(SAMPLES_GT_PATH.read_text(encoding="utf-8"))
    examples: list[dict[str, Any]] = []
    for name, meta in manifest.items():
        examples.append(
            {
                "inputs": {
                    "case_name": name,
                    "file_path": meta["file_path"],
                    "project_name": f"Eval-{name}",
                },
                "outputs": {
                    "expected_elements": meta.get("expected_elements", []),
                    "expected_subtotal": float(meta.get("expected_subtotal", 0.0)),
                    "expected_grand_total": float(meta.get("expected_grand_total", 0.0)),
                    "expects_hitl_interrupt": bool(meta.get("expects_hitl_interrupt", False)),
                },
            }
        )
    return examples


def target_fn(inputs: dict[str, Any]) -> dict[str, Any]:
    """Run the full LangGraph master workflow sequentially on a single blueprint."""
    result = run_boq_workflow(
        file_path=inputs["file_path"],
        project_name=inputs.get("project_name", "Eval Case"),
        thread_id=f"eval-{inputs['case_name'].replace('.', '-')}",
        run_vision=True,
    )
    state = result.get("state", {})
    vram_now = get_vram_snapshot(stage=f"eval:{inputs['case_name']}")
    return {
        "status": "interrupted" if result.get("next") else state.get("final_status", "unknown"),
        "next": result.get("next", []),
        "boq_draft": state.get("boq_draft"),
        "validation_report": state.get("validation_report"),
        "retry_count": int(state.get("retry_count", 0)),
        "vram_used_mb": vram_now.get("used_mb"),
    }


def schema_validity(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
    if reference_outputs.get("expects_hitl_interrupt"):
        ok = outputs.get("status") == "interrupted"
        return EvaluationResult(key="schema_validity", score=1.0 if ok else 0.0, comment="Expected HITL pause")
    boq = outputs.get("boq_draft")
    ok = isinstance(boq, dict) and isinstance(boq.get("items"), list) and "grand_total" in boq
    return EvaluationResult(key="schema_validity", score=1.0 if ok else 0.0)


def math_accuracy(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
    if reference_outputs.get("expects_hitl_interrupt"):
        ok = outputs.get("status") == "interrupted"
        return EvaluationResult(key="math_accuracy", score=1.0 if ok else 0.0, comment="HITL gate triggered")
    report = outputs.get("validation_report") or {}
    ok = bool(report.get("math_passed", False))
    return EvaluationResult(key="math_accuracy", score=1.0 if ok else 0.0)


def element_recall(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
    expected = reference_outputs.get("expected_elements", [])
    if not expected:
        return EvaluationResult(key="element_recall", score=1.0 if outputs.get("status") == "interrupted" else 0.0)
    boq = outputs.get("boq_draft") or {}
    pred_cats = {it.get("category") for it in boq.get("items", [])}
    exp_cats = {el.get("category") for el in expected}
    recall = len(pred_cats & exp_cats) / max(len(exp_cats), 1)
    return EvaluationResult(key="element_recall", score=round(recall, 4))


def total_mape_score(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
    ref_total = float(reference_outputs.get("expected_grand_total", 0.0))
    if ref_total <= 0:
        return EvaluationResult(key="total_mape_score", score=1.0 if outputs.get("status") == "interrupted" else 0.0)
    boq = outputs.get("boq_draft") or {}
    pred_total = float(boq.get("grand_total", 0.0))
    err = abs(pred_total - ref_total) / ref_total
    score = max(0.0, 1.0 - err)
    return EvaluationResult(
        key="total_mape_score",
        score=round(score, 4),
        comment=f"pred={pred_total:.2f}, ref={ref_total:.2f}",
    )


def retry_efficiency(outputs: dict[str, Any], reference_outputs: dict[str, Any]) -> EvaluationResult:
    retries = int(outputs.get("retry_count", 0))
    score = max(0.0, 1.0 - (retries / 3.0))
    return EvaluationResult(key="retry_efficiency", score=round(score, 4), comment=f"retries={retries}")


def _ensure_dataset(examples: list[dict[str, Any]]) -> str:
    client = Client()
    if client.has_dataset(dataset_name=DATASET_NAME):
        return DATASET_NAME
    ds = client.create_dataset(dataset_name=DATASET_NAME, description="5-case synthetic CAD-to-BOQ benchmark")
    client.create_examples(
        inputs=[e["inputs"] for e in examples],
        outputs=[e["outputs"] for e in examples],
        dataset_id=ds.id,
    )
    return DATASET_NAME


def main() -> None:
    parser = argparse.ArgumentParser(description="Run CAD-to-BOQ LangSmith evaluation benchmark.")
    parser.add_argument("--offline", action="store_true", help="Run locally without uploading to LangSmith.")
    args = parser.parse_args()

    examples = _load_examples()
    has_key = bool(os.getenv("LANGCHAIN_API_KEY") or os.getenv("LANGSMITH_API_KEY"))
    upload = (not args.offline) and has_key

    data_source: Any = _ensure_dataset(examples) if upload else examples
    print(f"Running evaluate() on {len(examples)} cases (upload_results={upload}, max_concurrency=1)...")

    results = evaluate(
        target_fn,
        data=data_source,
        evaluators=[schema_validity, math_accuracy, element_recall, total_mape_score, retry_efficiency],
        experiment_prefix="cad-to-boq-qwen25-3b",
        max_concurrency=1,
        upload_results=upload,
    )

    print("\n--- Evaluation Summary ---")
    for row in results:
        run_in = row.get("example", None)
        case = getattr(run_in, "inputs", {}).get("case_name", "case") if run_in else "case"
        evals = row.get("evaluation_results", {}).get("results", [])
        scores = ", ".join(f"{r.key}={r.score}" for r in evals)
        out = row.get("run", None)
        out_dict = getattr(out, "outputs", {}) if out else {}
        print(f"  {case}: status={out_dict.get('status')} vram={out_dict.get('vram_used_mb')}MiB | {scores}")


if __name__ == "__main__":
    main()

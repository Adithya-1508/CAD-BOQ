"""Feature 004 tests: evals Precision/Recall/F1, latency stats, PeakVRAMSampler, and Go/No-Go gating."""

from __future__ import annotations

import time

from evals import (
    EvalCaseReport,
    PeakVRAMSampler,
    compute_go_no_go_checks,
    compute_latency_stats,
    compute_line_item_metrics,
    evaluate_case_scores,
)


def test_line_item_precision_recall_f1_grouped_and_tolerance() -> None:
    expected = [
        {"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 60.0},
        {"category": "door", "rate_code": "DOOR-FLS-900", "quantity": 40.0},
    ]
    # 40 individual door rows sum cleanly to 40.0 matching grouped expected row
    pred_exact = [{"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 60.5}] + [
        {"category": "door", "rate_code": "DOOR-FLS-900", "quantity": 1.0} for _ in range(40)
    ]
    m_ok = compute_line_item_metrics(pred_exact, expected)
    assert m_ok["line_item_precision"] == 1.0
    assert m_ok["line_item_recall"] == 1.0
    assert m_ok["line_item_f1"] == 1.0
    assert m_ok["rate_mapping_accuracy"] == 1.0

    # Wrong rate code + extra false positive item
    pred_bad = [
        {"category": "wall", "rate_code": "WALL-BRK-115", "quantity": 60.0},
        {"category": "door", "rate_code": "DOOR-FLS-900", "quantity": 40.0},
        {"category": "fixture", "rate_code": "FIX-WC-STD", "quantity": 1.0},
    ]
    m_bad = compute_line_item_metrics(pred_bad, expected)
    assert m_bad["line_item_recall"] == 0.5
    assert round(m_bad["line_item_precision"], 4) == round(1.0 / 3.0, 4)
    assert m_bad["rate_mapping_accuracy"] == 0.5


def test_latency_stats_and_hitl_scoring() -> None:
    stats = compute_latency_stats([0.2, 0.5, 1.0, 2.0, 5.0])
    assert stats["p50"] == 1.0
    assert stats["max"] == 5.0
    assert stats["p95"] == 5.0

    empty_stats = compute_latency_stats([])
    assert empty_stats["count"] == 0.0

    ref_hitl = {"expects_hitl_interrupt": True, "expected_hitl_codes": ["CATALOG_MISS_REVIEW"]}
    good_out = {
        "status": "interrupted",
        "retry_count": 0,
        "validation_report": {"issues": [{"code": "CATALOG_MISS_REVIEW"}]},
    }
    sc_good = evaluate_case_scores(good_out, ref_hitl)
    assert sc_good["hitl_escalation_accuracy"] == 1.0
    assert sc_good["first_pass_validator_ok"] == 1.0

    wrong_out = {
        "status": "approved",
        "retry_count": 1,
        "validation_report": {"issues": []},
    }
    sc_bad = evaluate_case_scores(wrong_out, ref_hitl)
    assert sc_bad["hitl_escalation_accuracy"] == 0.0
    assert sc_bad["first_pass_validator_ok"] == 0.0


def test_peak_vram_sampler_and_cpu_only_fallback() -> None:
    readings = iter([2050, 2120, 2243, 2190, 2080])

    def fake_sample() -> int | None:
        return next(readings, 2080)

    with PeakVRAMSampler(interval_sec=0.05, sampler_fn=fake_sample) as sampler:
        time.sleep(0.16)
    assert sampler.steady_mb == 2050
    assert sampler.peak_mb == 2243

    # CPU-only fallback returns None without raising
    with PeakVRAMSampler(interval_sec=0.05, sampler_fn=lambda: None) as cpu_sampler:
        time.sleep(0.06)
    assert cpu_sampler.steady_mb is None
    assert cpu_sampler.peak_mb is None

    # Dual (device_mb, compute_mb) telemetry separates desktop spikes from compute VRAM
    from evals import build_summary_report

    pair_readings = iter([(2200, 1980), (4088, 2002), (2400, 1995)])
    with PeakVRAMSampler(interval_sec=0.05, sampler_fn=lambda: next(pair_readings, (2300, 1995))) as dual:
        time.sleep(0.14)
    assert dual.device_peak_mb == 4088
    assert dual.compute_peak_mb == 2002
    rep = build_summary_report(
        case_reports=[
            EvalCaseReport(
                case_name="case_01.dxf",
                suite="baseline",
                modality="vector",
                status="approved",
                retry_count=0,
                first_pass_validator_ok=True,
                latency_sec=0.2,
                vram_steady_mb=2050,
                vram_peak_mb=dual.device_peak_mb,
                device_peak_mb=dual.device_peak_mb,
                compute_peak_mb=dual.compute_peak_mb,
                vram_source="compute",
                vram_budget_ok=True,
                scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
            )
        ],
        ref_by_name={"case_01.dxf": {"expects_hitl_interrupt": False}},
        subset="baseline",
        mode="offline_live_llm",
        steady_vram_mb_limit=2200,
        max_vram_mb=2300,
    )
    assert rep.overall_device_peak_mb == 4088
    assert rep.overall_compute_peak_mb == 2002
    assert rep.vram_source == "compute"
    assert rep.go_no_go_checks["vram_within_budget"] is True
    assert rep.go_no_go_checks["steady_vram_within_budget"] is True
    assert rep.go_no_go_checks["agent_fallback_rate_ok"] is True


def test_go_no_go_flags_vram_breach() -> None:
    ref = {
        "case_01.dxf": {"expects_hitl_interrupt": False},
        "adv_11.dxf": {"expects_hitl_interrupt": True, "expected_hitl_codes": ["CATALOG_MISS_REVIEW"]},
    }
    cases = [
        EvalCaseReport(
            case_name="case_01.dxf",
            suite="baseline",
            modality="vector",
            status="approved",
            retry_count=0,
            first_pass_validator_ok=True,
            latency_sec=0.2,
            vram_peak_mb=2450,
            vram_budget_ok=False,
            scores={"line_item_f1": 1.0, "rate_mapping_accuracy": 1.0},
        ),
        EvalCaseReport(
            case_name="adv_11.dxf",
            suite="adversarial",
            modality="vector",
            status="interrupted",
            retry_count=0,
            first_pass_validator_ok=True,
            hitl_codes=["CATALOG_MISS_REVIEW"],
            latency_sec=0.1,
            vram_peak_mb=2100,
            vram_budget_ok=True,
            scores={"hitl_escalation_accuracy": 1.0},
        ),
    ]
    checks = compute_go_no_go_checks(
        cases,
        overall_vram_peak_mb=2450,
        max_vram_mb=2300,
        ref_by_name=ref,
        mode="offline_live_llm",
        overall_steady_vram_mb=2100,
        steady_vram_mb_limit=2200,
        subset="all",
    )
    assert checks["vector_line_item_f1_ge_0_90"] is True
    assert checks["hitl_escalation_recall_eq_1_00"] is True
    assert checks["agent_fallback_rate_ok"] is True
    assert checks["steady_vram_within_budget"] is True
    assert checks["vram_within_budget"] is False


def test_first_pass_intake_drops_escalation_counts_as_validator_ok() -> None:
    """Feature 011: correct INTAKE_DROPS_REVIEW escalation is not a validator failure."""
    ref = {
        "expects_hitl_interrupt": False,
        "allows_intake_drops_review": True,
        "expected_elements": [{"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 10.0}],
        "expected_grand_total": 1000.0,
    }
    boq = {
        "items": [{"category": "wall", "rate_code": "WALL-BRK-200", "quantity": 10.0}],
        "grand_total": 1000.0,
    }

    def out(issues: list[dict], *, status: str = "interrupted", retries: int = 0) -> dict:
        return {
            "status": status,
            "retry_count": retries,
            "boq_draft": boq,
            "validation_report": {"passed": False, "math_passed": False, "issues": issues},
        }

    drops = {"severity": "error", "code": "INTAKE_DROPS_REVIEW"}
    warn = {"severity": "warning", "code": "HITL_EXCLUDED_NON_BILLABLE"}

    # Solely the telemetry gate (warnings allowed): validator behaved correctly.
    sc = evaluate_case_scores(out([drops, warn]), ref)
    assert sc["first_pass_validator_ok"] == 1.0
    assert sc["math_accuracy"] == 1.0
    assert sc["hitl_escalation_accuracy"] == 1.0

    # Genuine validation failure alongside drops still counts against.
    genuine = {"severity": "error", "code": "TOTAL_MISMATCH"}
    sc = evaluate_case_scores(out([drops, genuine]), ref)
    assert sc["first_pass_validator_ok"] == 0.0
    assert sc["math_accuracy"] == 0.0
    assert sc["hitl_escalation_accuracy"] == 0.0

    # Genuine failure alone, retries, and non-escalated drops all still fail.
    assert evaluate_case_scores(out([genuine]), ref)["first_pass_validator_ok"] == 0.0
    assert evaluate_case_scores(out([drops], retries=1), ref)["first_pass_validator_ok"] == 0.0
    assert evaluate_case_scores(out([drops], status="failed"), ref)["first_pass_validator_ok"] == 0.0

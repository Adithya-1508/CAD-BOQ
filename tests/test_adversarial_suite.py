"""Feature 004/006 tests: 20-case adversarial fixture suite integrity & deterministic checks."""

from __future__ import annotations

from pathlib import Path

from evals import _run_deterministic_case
from intake_chain import _parse_dxf_cpu
from sample_generator import generate_all_samples


def test_generate_17_fixtures_reproducibly_and_baseline_unchanged(tmp_path: Path) -> None:
    manifest = generate_all_samples(out_dir=tmp_path, include_adversarial=True, overwrite_baseline=True)
    assert len(manifest) == 20

    baseline = {k: v for k, v in manifest.items() if v.get("suite") == "baseline"}
    adv = {k: v for k, v in manifest.items() if v.get("suite") == "adversarial"}
    assert len(baseline) == 5
    assert len(adv) == 15

    for name, meta in manifest.items():
        assert Path(meta["file_path"]).exists(), f"Missing fixture file {name}"

    assert baseline["case_01_studio.dxf"]["expected_grand_total"] == 179754.12
    assert baseline["case_02_2bhk.dxf"]["expected_grand_total"] == 484263.15

    # Out-of-catalog DXF fixture uses FIX-CHILLER-50TR / centrifugal_chiller_50tr
    chiller = adv["adv_11_out_of_catalog_specialty.dxf"]
    assert chiller["expects_hitl_interrupt"] is True
    assert "CATALOG_MISS_REVIEW" in chiller["expected_hitl_codes"]
    assert any(el["subtype"] == "centrifugal_chiller_50tr" for el in chiller["expected_elements"])

    conflict = adv["adv_04_conflicting_scale.dxf"]
    assert conflict["expects_hitl_interrupt"] is True
    assert "SCALE_UNKNOWN_REVIEW" in conflict["expected_hitl_codes"]


def test_adversarial_dxf_cases_parse_and_escalate_deterministically(tmp_path: Path) -> None:
    manifest = generate_all_samples(out_dir=tmp_path, include_adversarial=True, overwrite_baseline=True)

    # adv_12 yields >= 120 distinct extracted elements
    p12 = _parse_dxf_cpu(Path(manifest["adv_12_large_120_elements.dxf"]["file_path"]))
    assert len(p12["cpu_elements"]) >= 120

    # adv_11 triggers fail-fast CATALOG_MISS_REVIEW with 0 retries
    out11 = _run_deterministic_case(
        {
            "case_name": "adv_11_out_of_catalog_specialty.dxf",
            "file_path": manifest["adv_11_out_of_catalog_specialty.dxf"]["file_path"],
            "project_name": "Chiller Test",
            "suggested_aliases": [],
        }
    )
    assert out11["status"] == "interrupted"
    assert out11["retry_count"] == 0
    codes11 = {i["code"] for i in out11["validation_report"]["issues"]}
    assert "CATALOG_MISS_REVIEW" in codes11

    # adv_04 triggers fail-fast SCALE_UNKNOWN_REVIEW with 0 retries
    out04 = _run_deterministic_case(
        {
            "case_name": "adv_04_conflicting_scale.dxf",
            "file_path": manifest["adv_04_conflicting_scale.dxf"]["file_path"],
            "project_name": "Conflict Scale Test",
            "suggested_aliases": [],
        }
    )
    assert out04["status"] == "interrupted"
    assert out04["retry_count"] == 0
    codes04 = {i["code"] for i in out04["validation_report"]["issues"]}
    assert "SCALE_UNKNOWN_REVIEW" in codes04

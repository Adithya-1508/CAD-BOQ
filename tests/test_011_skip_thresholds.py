"""Owner decision (PR #2 residual): NON_BILLABLE_*_SKIPPED benign below a
magnitude threshold, gating above it. Routine furniture/annotation skips on
real drawings must not force HITL (rubber-stamping destroys the gate);
mass skipping signals layer-convention mismatch and must interrupt.
Warnings remain visible either way; only the forced interrupt thresholds.
"""

from __future__ import annotations

from pathlib import Path

import ezdxf
import pytest

import intake_chain
import state_store
from validator import (
    NON_BILLABLE_GEOM_BENIGN_MAX,
    NON_BILLABLE_INSERTS_BENIGN_MAX,
    intake_drop_warnings,
)


def _inserts(count: int) -> str:
    return (
        f"NON_BILLABLE_INSERTS_SKIPPED: skipped {count} non-architectural "
        "annotation/drafting/furniture INSERT(s) across layer(s) ['A-ANNO'] "
        "(samples: ['CHAIR'])."
    )


def _geom(count: int) -> str:
    return (
        f"NON_BILLABLE_GEOM_SKIPPED: skipped {count} non-billable geometry "
        "entities on excluded layers ['A-GRID']."
    )


@pytest.mark.parametrize("count", [1, NON_BILLABLE_INSERTS_BENIGN_MAX - 1, NON_BILLABLE_INSERTS_BENIGN_MAX])
def test_inserts_at_or_below_threshold_benign(count: int) -> None:
    assert intake_drop_warnings([_inserts(count)]) == []


def test_inserts_above_threshold_gates() -> None:
    warning = _inserts(NON_BILLABLE_INSERTS_BENIGN_MAX + 1)
    assert intake_drop_warnings([warning]) == [warning]


@pytest.mark.parametrize("count", [1, NON_BILLABLE_GEOM_BENIGN_MAX - 1, NON_BILLABLE_GEOM_BENIGN_MAX])
def test_geom_at_or_below_threshold_benign(count: int) -> None:
    assert intake_drop_warnings([_geom(count)]) == []


def test_geom_above_threshold_gates() -> None:
    warning = _geom(NON_BILLABLE_GEOM_BENIGN_MAX + 1)
    assert intake_drop_warnings([warning]) == [warning]


@pytest.mark.parametrize(
    "warning",
    [
        "NON_BILLABLE_INSERTS_SKIPPED: skipped many INSERT(s)",
        "NON_BILLABLE_INSERTS_SKIPPED: INSERT(s) were skipped",
        "NON_BILLABLE_GEOM_SKIPPED: skipped 20.5 geometry entities",
        "NON_BILLABLE_GEOM_SKIPPED: skipped -3 geometry entities",
        # Count buried in sample text is not the producer total.
        "NON_BILLABLE_INSERTS_SKIPPED: samples: ['skipped 2']",
    ],
)
def test_unparseable_count_gates_fail_safe(warning: str) -> None:
    assert intake_drop_warnings([warning]) == [warning]


def test_split_warnings_aggregate_over_threshold() -> None:
    # Two distinct warnings each under the threshold but summing over it
    # must gate: splitting a mass skip cannot evade the magnitude check.
    warnings = [_inserts(15), _inserts(10).replace("CHAIR", "TABLE")]
    assert intake_drop_warnings(warnings) == warnings


def test_exact_duplicate_warning_not_double_counted() -> None:
    warning = _inserts(NON_BILLABLE_INSERTS_BENIGN_MAX)
    assert intake_drop_warnings([warning, warning]) == []


def test_threshold_env_tunable(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("NON_BILLABLE_INSERTS_BENIGN_MAX", "5")
    assert intake_drop_warnings([_inserts(5)]) == []
    assert intake_drop_warnings([_inserts(6)]) == [_inserts(6)]
    # Misconfigured threshold fails safe (gates on any skip), never widens.
    monkeypatch.setenv("NON_BILLABLE_GEOM_BENIGN_MAX", "not-a-number")
    assert intake_drop_warnings([_geom(1)]) == [_geom(1)]


def test_threshold_env_keys_in_cache_fingerprint() -> None:
    fp = state_store.engine_env_fingerprint(
        {"NON_BILLABLE_INSERTS_BENIGN_MAX": "5", "NON_BILLABLE_GEOM_BENIGN_MAX": "9"}
    )
    assert fp["NON_BILLABLE_INSERTS_BENIGN_MAX"] == "5"
    assert fp["NON_BILLABLE_GEOM_BENIGN_MAX"] == "9"


def _dxf(tmp_path: Path, name: str) -> tuple[ezdxf.document.Drawing, Path]:
    doc = ezdxf.new("R2010")
    doc.header["$INSUNITS"] = 6  # metres
    return doc, tmp_path / name


def test_routine_furniture_dxf_no_interrupt_warning_still_visible(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "furniture.dxf")
    doc.blocks.new("CHAIR").add_line((0, 0), (0.5, 0))
    msp = doc.modelspace()
    for i in range(5):
        msp.add_blockref("CHAIR", (i, 0), dxfattribs={"layer": "A-ANNO"})
    msp.add_line((0, 5), (5, 5), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    # Warning remains visible for the drawer...
    assert any("NON_BILLABLE_INSERTS_SKIPPED: skipped 5" in w for w in parsed["warnings"])
    # ...but routine furniture does not force a HITL interrupt.
    assert intake_drop_warnings(parsed["warnings"]) == []


def test_mass_skip_dxf_gates(tmp_path: Path) -> None:
    doc, fp = _dxf(tmp_path, "mass_skip.dxf")
    doc.blocks.new("CHAIR").add_line((0, 0), (0.5, 0))
    msp = doc.modelspace()
    for i in range(NON_BILLABLE_INSERTS_BENIGN_MAX + 1):
        msp.add_blockref("CHAIR", (i, 0), dxfattribs={"layer": "A-ANNO"})
    for i in range(NON_BILLABLE_GEOM_BENIGN_MAX + 1):
        msp.add_line((0, i), (5, i), dxfattribs={"layer": "A-GRID"})
    msp.add_line((0, 100), (5, 100), dxfattribs={"layer": "A-WALL"})
    doc.saveas(fp)
    parsed = intake_chain._parse_dxf_cpu(fp)
    gating = intake_drop_warnings(parsed["warnings"])
    assert any(w.startswith("NON_BILLABLE_INSERTS_SKIPPED") for w in gating)
    assert any(w.startswith("NON_BILLABLE_GEOM_SKIPPED") for w in gating)

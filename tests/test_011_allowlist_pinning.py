"""Seeded-defect audit survivor M1 (2027-01-02): adding an invented code
to the benign allowlist passed silently, so a future producer emitting
that code for dropped geometry would be pre-benigned. Pin the allowlist
to producer reality: every benign code/prefix must be emitted by intake,
benign must not intersect known gating codes, and every producer code
must be classified (benign, thresholded, conditional, or gating) so a
new warning code forces an explicit review instead of inheriting a
default classification by omission.
"""

from __future__ import annotations

import re
from pathlib import Path

import validator

_ROOT = Path(__file__).resolve().parent.parent
_PRODUCER_FILES = ("intake_chain.py", "ocr_worker.py")
_CODE_RE = re.compile(r'"([A-Z][A-Z0-9_]+):')

# Producer codes reviewed as gating: each can hide dropped, capped,
# downgraded or ambiguous geometry/OCR, so intake_drop_warnings must
# route them to HITL. Moving a code out of this set requires proving
# the warning cannot hide missing/altered content.
_KNOWN_GATING_CODES = frozenset(
    {
        "BLOCK_CYCLE_DETECTED",
        "BLOCK_DEPTH_CAPPED",
        "BLOCK_ENTITY_BUDGET_CAPPED",
        "BLOCK_EXPAND_FAILED",
        "ELEMENT_COUNT_CAPPED",
        "HATCH_ROOM_FALLBACK",
        "HYBRID_OCR_FAILED_DOWNGRADED",
        "HYBRID_OCR_SKIPPED_NO_RENDER",
        "NO_ARCHITECTURAL_ELEMENTS",
        "OCR_CRASHED",
        "OCR_SKIPPED_NO_RENDER",
        "OCR_SUBPROCESS_CRASHED",
        "OCR_SUBPROCESS_TIMEOUT",
        "OCR_TARGET_MISSING",
        "OCR_TILE_FAILED",
        "OPENING_DIM_OUT_OF_BOUNDS",
        "OPENING_EXCEEDS_WALL",
        "PAPERSPACE_IGNORED",
        "PDF_LLM_TIMEOUT",
        "PDF_OCR_SKIPPED_PAGE",
        "PDF_PAGE_CAP_EXCEEDED",
        "PDF_TEXT_BUDGET_CAPPED",
        "POLYLINE_PARSE_FAILED",
        "ROOM_AREA_FROM_IDEN_TEXT",
        "SCALE_AUTO_NORMALIZED",
        "SCALE_CONFLICT",
        "SCALE_DIM_OUTLIERS_IGNORED",
        "SCALE_PROVISIONAL_NONSTANDARD_DIM",
        "SCALE_PROVISIONAL_SINGLE_DIM",
        "SPLINE_FLATTEN_FAILED",
        "UNHANDLED_ENTITIES_DROPPED",
        "UNMAPPED_BLOCK_INSERT",
        "UNSUPPORTED_WALL_ENTITIES_DROPPED",
        "WALL_COLLAPSE_REVIEW",
        "XREF_DETECTED",
        "XREF_UNRESOLVED",
    }
)
# Benign only under a condition checked in _is_benign_intake_warning
# (zero embedded images), never by code alone.
_CONDITIONAL_CODES = frozenset({"VECTOR_PDF_OCR_SKIPPED"})


def _producer_source() -> str:
    return "\n".join((_ROOT / name).read_text(encoding="utf-8") for name in _PRODUCER_FILES)


def _producer_codes() -> set[str]:
    return {code for code in _CODE_RE.findall(_producer_source()) if "_" in code}


def test_every_benign_code_is_emitted_by_a_producer() -> None:
    invented = validator._BENIGN_INTAKE_WARNING_CODES - _producer_codes()
    assert not invented, (
        f"benign allowlist codes no producer emits: {sorted(invented)}; "
        "an invented code pre-benigns a future producer warning — remove "
        "it or land the producer first with a reviewed classification"
    )


def test_every_benign_prefix_is_emitted_by_a_producer() -> None:
    source = _producer_source()
    missing = [p for p in validator._BENIGN_INTAKE_WARNING_PREFIXES if p not in source]
    assert not missing, f"benign prefixes no producer emits: {missing}"


def test_benign_allowlist_disjoint_from_gating_and_thresholded() -> None:
    benign = validator._BENIGN_INTAKE_WARNING_CODES
    assert not benign & _KNOWN_GATING_CODES, (
        f"benign allowlist contains gating codes: {sorted(benign & _KNOWN_GATING_CODES)}"
    )
    assert not benign & set(validator._BENIGN_SKIP_THRESHOLDS)
    assert not benign & _CONDITIONAL_CODES


def test_every_producer_code_is_classified() -> None:
    classified = (
        set(validator._BENIGN_INTAKE_WARNING_CODES)
        | set(validator._BENIGN_SKIP_THRESHOLDS)
        | set(_CONDITIONAL_CODES)
        | set(_KNOWN_GATING_CODES)
    )
    unclassified = _producer_codes() - classified
    assert not unclassified, (
        f"producer warning codes with no reviewed classification: "
        f"{sorted(unclassified)}; classify each as benign (with proof it "
        "cannot hide dropped content), thresholded, conditional, or gating"
    )
    stale = classified - _producer_codes()
    assert not stale, f"classified codes no producer emits any more: {sorted(stale)}"


def test_known_gating_codes_actually_gate() -> None:
    for code in sorted(_KNOWN_GATING_CODES):
        assert validator.intake_drop_warnings([f"{code}: probe"]) == [f"{code}: probe"], code

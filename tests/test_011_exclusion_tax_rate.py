"""Codex P2 (PR #2): excluding lines from a category_slab BOQ must
recompute the effective tax_pct from the kept lines, or override fails
GST_PCT_MISMATCH and approve exports an inconsistent rate.
"""

from __future__ import annotations

from master_graph import _strip_excluded_from_boq
from schemas import BOQEstimate, BOQLineItem


def _item(no: int, element_id: str, total: float, gst_pct: float) -> BOQLineItem:
    return BOQLineItem(
        item_no=no,
        element_id=element_id,
        rate_code=f"R-{element_id}",
        description=element_id,
        category="wall",
        unit="m2",
        quantity=1.0,
        unit_rate=total,
        total_price=total,
        gst_pct=gst_pct,
        gst_amount=round(total * gst_pct / 100.0, 2),
    )


def test_exclusion_recomputes_effective_slab_tax_pct() -> None:
    # Equal-value lines at 5% and 18%: effective 11.5% before exclusion.
    boq = BOQEstimate(
        project_name="slab",
        currency="INR",
        gst_mode="category_slab",
        items=[_item(1, "A-001", 100.0, 5.0), _item(2, "B-001", 100.0, 18.0)],
        subtotal=200.0,
        contingency_pct=0.0,
        contingency_amount=0.0,
        tax_pct=11.5,
        tax_amount=23.0,
        grand_total=223.0,
    )
    stripped = _strip_excluded_from_boq(boq, {"B-001"})
    assert [it.element_id for it in stripped.items] == ["A-001"]
    assert stripped.tax_amount == 5.0
    assert stripped.tax_pct == 5.0
    assert stripped.grand_total == 105.0

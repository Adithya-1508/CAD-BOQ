"""Feature 006 tests: Phase A Deep Agent prompt/tool trimming (< 2048 est. tokens, zero torch)."""

from __future__ import annotations

import sys
from unittest.mock import MagicMock

import boq_agent
from rates_db import init_rates_db
from schemas import ExtractedElement


def test_phase_a_budget_under_2048_tokens_and_slim_middleware() -> None:
    init_rates_db()
    els = [
        ExtractedElement(
            element_id=f"W-{i + 1:03d}",
            category="wall",
            subtype="brick_wall_200mm",
            layer="A-WALL-BRK",
            quantity=float(18 + i),
            unit="m2",
        )
        for i in range(12)
    ]
    budget = boq_agent.estimate_phase_a_budget(els, rate_book_id="IN-BASE-2026")
    assert set(budget["tool_names"]) == {
        "write_todos",
        "batch_search_rate_catalog",
        "lookup_rate_assembly",
    }
    assert budget["estimated_tokens"] < 2048, f"Phase A exceeded budget: {budget}"
    assert budget["total_chars"] < 8192

    # Verify _SlimPhaseAMiddleware strips unused Filesystem/SubAgent/extra rate tools from live ModelRequest.
    fake_tools = []
    for name in (
        "write_todos",
        "batch_search_rate_catalog",
        "lookup_rate_assembly",
        "read_file",
        "write_file",
        "edit_file",
        "delete",
        "ls",
        "glob",
        "grep",
        "execute",
        "task",
        "lookup_material_rate",
        "search_rate_catalog",
        "list_rate_categories",
    ):
        t = MagicMock()
        t.name = name
        fake_tools.append(t)

    fake_req = MagicMock()
    fake_req.tools = fake_tools
    captured: dict = {}

    def fake_override(**kwargs):
        captured.update(kwargs)
        return "overridden"

    fake_req.override.side_effect = fake_override
    handler = MagicMock(return_value="ok")

    mw = boq_agent._SlimPhaseAMiddleware()
    assert mw.wrap_model_call(fake_req, handler) == "ok"
    kept_names = {t.name for t in captured["tools"]}
    assert kept_names == {"write_todos", "batch_search_rate_catalog", "lookup_rate_assembly"}
    assert len(captured["system_message"].content) < 900

    # Confirm create_boq_deep_agent() still registers write_todos (explicit TodoListMiddleware)
    agent = boq_agent.create_boq_deep_agent()
    tools_node = agent.nodes["tools"]
    assert "write_todos" in tools_node.bound.tools_by_name
    assert "batch_search_rate_catalog" in tools_node.bound.tools_by_name
    assert "lookup_rate_assembly" in tools_node.bound.tools_by_name
    # Confirm Phase A is strictly planning/lookup-only (READY, no JSON output)
    assert "READY" in boq_agent.BOQ_ESTIMATOR_PROMPT
    assert "NO JSON" in boq_agent.BOQ_ESTIMATOR_PROMPT
    assert "best_match=" in boq_agent._format_shortlist_lines(els[:1], {els[0].element_id: [{"rate_code": "WALL-BRK-200"}]})
    assert "torch" not in sys.modules

"""Feature 005 tests: HITL SVG Workbench UI static mount, APIs, traversal guards & full HITL lifecycle."""

from __future__ import annotations

import sys
import time
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import master_graph
import server
import state_store
import validator
from boq_agent import compute_boq_from_selections
from gpu_guard import gpu_guard
from rates_db import get_rate_by_code, init_rates_db
from schemas import BOQLineSelection, ExtractedElement, RawCADInventory, SemanticAuditResult


def _isolate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path, Path]:
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    out_dir = tmp_path / "outputs"
    up_dir = tmp_path / "uploads"
    out_dir.mkdir(parents=True, exist_ok=True)
    up_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    monkeypatch.setenv("UPLOADS_DIR", str(up_dir))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    state_store.init_state_store(state_db)
    return state_db, ckpt_db, out_dir, up_dir


def test_root_redirect_and_static_assets_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    try:
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            root = client.get("/", follow_redirects=False)
            assert root.status_code in {302, 307}
            assert root.headers["location"] == "/ui"

            for asset in ("/ui/", "/ui/styles.css", "/ui/app.js", "/ui/svg_viewer.js", "/ui/hitl_drawer.js"):
                resp = client.get(asset)
                assert resp.status_code == 200, f"{asset} returned {resp.status_code}"
                body = resp.text
                # Guarantee zero external CDN URLs and zero innerHTML sinks in JS.
                assert "https://" not in body
                assert "http://" not in body
                if asset.endswith(".js"):
                    code_lines = [ln for ln in body.splitlines() if not ln.lstrip().startswith("//")]
                    code_only = "\n".join(code_lines)
                    assert "innerHTML" not in code_only
                    assert "outerHTML" not in code_only
                    assert "insertAdjacentHTML" not in code_only
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_jobs_rates_search_and_aliases_endpoints(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_db, _ckpt_db, _out_dir, _up_dir = _isolate(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    try:
        # Also test additive migration on a jobs row
        state_store.upsert_job(
            job_id="job-old",
            thread_id="th-old",
            status="completed",
            file_path="samples/case_01_studio.dxf",
            project_name="Old Studio",
            grand_total=179754.12,
            cache_hit=False,
            created_at=time.time() - 10,
            db_path=state_db,
        )
        state_store.upsert_job(
            job_id="job-new",
            thread_id="th-new",
            status="completed",
            file_path="samples/case_02_2bhk.dxf",
            project_name="New 2BHK",
            grand_total=484263.15,
            cache_hit=True,
            created_at=time.time(),
            db_path=state_db,
        )
        alias_id, rev1 = state_store.add_layer_alias(
            layer_pattern="FIRM_WALL_*",
            category="wall",
            subtype="brick_wall_200mm",
            client_id="default",
            db_path=state_db,
        )

        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            jobs_resp = client.get("/jobs?limit=25")
            assert jobs_resp.status_code == 200
            jobs = jobs_resp.json()["jobs"]
            assert [j["job_id"] for j in jobs] == ["job-new", "job-old"]
            assert jobs[0]["filename"] == "case_02_2bhk.dxf"
            assert jobs[0]["project_name"] == "New 2BHK"
            assert jobs[0]["grand_total"] == 484263.15
            assert jobs[0]["cache_hit"] is True

            # Live FTS5 search
            r_brick = client.get("/rates/search?q=brick&rate_book_id=IN-BASE-2026&limit=8")
            assert r_brick.status_code == 200
            codes = [r["rate_code"] for r in r_brick.json()["results"]]
            assert "WALL-BRK-200" in codes

            r_empty = client.get("/rates/search?q=&rate_book_id=IN-BASE-2026&category=door&limit=5")
            assert r_empty.status_code == 200
            assert all(r["category"] == "door" for r in r_empty.json()["results"])

            assert client.get("/rates/search?q=brick&rate_book_id=NO-SUCH-BOOK").status_code == 400

            # Aliases list & delete bumps alias_revision atomically
            al_resp = client.get("/aliases?client_id=default")
            assert al_resp.status_code == 200
            assert al_resp.json()["alias_revision"] == rev1
            assert any(a["alias_id"] == alias_id for a in al_resp.json()["aliases"])

            del_resp = client.delete(f"/aliases/{alias_id}")
            assert del_resp.status_code == 200
            assert del_resp.json()["deactivated"] is True
            assert del_resp.json()["alias_revision"] == rev1 + 1
            assert client.delete(f"/aliases/{alias_id}").status_code == 404
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_job_artifact_endpoint_guards_and_traversal(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state_db, _ckpt_db, _out_dir, _up_dir = _isolate(tmp_path, monkeypatch)
    outside = tmp_path / "secret.txt"
    outside.write_text("do not leak", encoding="utf-8")

    state_store.upsert_job(
        job_id="job-evil",
        thread_id="th-evil",
        status="completed",
        file_path="samples/case_01_studio.dxf",
        artifacts={"json": str(outside)},
        created_at=time.time(),
        db_path=state_db,
    )
    old_graph = master_graph._MASTER_GRAPH
    try:
        gpu_guard.jobs.clear()
        master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
        with TestClient(server.app) as client:
            assert client.get("/jobs/job-evil/artifacts/pdf").status_code == 422
            assert client.get("/jobs/missing-job/artifacts/svg").status_code == 404
            assert client.get("/jobs/job-evil/artifacts/json").status_code == 400
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_full_ui_hitl_lifecycle_upload_to_xlsx(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _state_db, _ckpt_db, _out_dir, _up_dir = _isolate(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH

    inv = RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected="m",
        scale_factor_to_m=1.0,
        scale_verified=True,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
            ),
            ExtractedElement(
                element_id="CH-001",
                category="other",
                subtype="centrifugal_chiller_50tr",
                layer="MECH_HVAC_CHILLER",
                quantity=1.0,
                unit="nos",
            ),
        ],
    )

    def fake_intake(state):
        return {
            "raw_inventory": inv.model_copy(update={"file_path": state["file_path"]}).model_dump(),
            "execution_log": ["fake_intake"],
        }

    def fake_estimator(state):
        cur_inv = RawCADInventory.model_validate(state["raw_inventory"])
        sels = [
            BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=60.0, unit="m2"),
            BOQLineSelection(
                element_id="CH-001",
                rate_code="UNRESOLVED",
                quantity=1.0,
                unit="nos",
                unresolved=True,
            ),
        ]
        boq, unresolved, hints = compute_boq_from_selections(
            sels,
            cur_inv,
            project_name=state["project_name"],
            rate_book_id=state["rate_book_id"],
        )
        return {
            "boq_draft": boq.model_dump(),
            "unresolved_elements": unresolved,
            "catalog_miss_hints": hints,
            "partitions": [{"partition_id": "P-001", "trade": "mixed", "zone": "ALL", "element_ids": ["W-001", "CH-001"], "element_count": 2}],
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "agent_fallback_used": False,
            "execution_log": ["fake_estimator"],
        }

    try:
        gpu_guard.jobs.clear()
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
            patch.object(
                validator,
                "run_llm_semantic_audit",
                return_value=SemanticAuditResult(
                    audit_passed=True,
                    summary="Mock semantic audit passed.",
                    issues=[],
                ),
            ),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                dxf_bytes = Path("samples/case_01_studio.dxf").read_bytes()
                up = client.post(
                    "/generate-boq/upload",
                    data={
                        "project_name": "Workbench Lifecycle",
                        "client_id": "acme",
                        "rate_book_id": "IN-BASE-2026",
                        "wait": "true",
                    },
                    files={"file": ("case_01_studio.dxf", dxf_bytes, "application/octet-stream")},
                )
                assert up.status_code == 200, up.text
                paused = up.json()
                assert paused["status"] == "interrupted"
                assert "CH-001" in paused["unresolved_elements"]
                job_id = paused["job_id"]
                tid = paused["thread_id"]
                codes = {i["code"] for i in paused["validation_report"]["issues"]}
                assert "CATALOG_MISS_REVIEW" in codes

                # SVG MUST be downloadable while interrupted; .xlsx not available yet.
                svg_paused = client.get(f"/jobs/{job_id}/artifacts/svg")
                assert svg_paused.status_code == 200
                assert "image/svg+xml" in svg_paused.headers["content-type"]
                ET.fromstring(svg_paused.text)
                assert 'data-boq-tag="BOQ-001"' in svg_paused.text
                assert client.get(f"/jobs/{job_id}/artifacts/xlsx").status_code == 404

                # Search FTS5 catalog for override rate.
                srch = client.get("/rates/search?q=wc&rate_book_id=IN-BASE-2026&limit=5")
                assert srch.status_code == 200
                wc_row = get_rate_by_code("FIX-WC-STD")
                assert wc_row is not None
                assert any(r["rate_code"] == "FIX-WC-STD" for r in srch.json()["results"])

                override_boq, override_unres, _ = compute_boq_from_selections(
                    [
                        BOQLineSelection(element_id="W-001", rate_code="WALL-BRK-200", quantity=60.0, unit="m2"),
                        BOQLineSelection(element_id="CH-001", rate_code="FIX-WC-STD", quantity=1.0, unit="nos"),
                    ],
                    inv,
                    project_name="Workbench Lifecycle",
                    rate_book_id="IN-BASE-2026",
                )
                assert not override_unres

                # Simulate an older duplicate stale interrupted row + server restart before /resume-boq.
                state_store.upsert_job(
                    job_id="stale-dup-int",
                    thread_id=tid,
                    client_id="acme",
                    status="interrupted",
                    next_nodes=["human_approval"],
                    created_at=time.time() - 60,
                    db_path=_state_db,
                )
                gpu_guard.jobs.clear()
                gpu_guard.thread_to_job.clear()

                resumed = client.post(
                    "/resume-boq",
                    json={
                        "thread_id": tid,
                        "wait": True,
                        "decision": {
                            "action": "override_items",
                            "reviewer": "qs-lead",
                            "notes": "Mapped specialty item via Workbench UI",
                            "override_boq": override_boq.model_dump(),
                            "layer_aliases": [
                                {
                                    "layer_pattern": "MECH_HVAC_CHILLER",
                                    "category": "fixture",
                                    "subtype": "wc_wall_hung",
                                    "default_rate_code": "FIX-WC-STD",
                                    "client_id": "acme",
                                }
                            ],
                        },
                    },
                )
                assert resumed.status_code == 200, resumed.text
                done = resumed.json()
                assert done["status"] == "completed"
                assert done["final_status"] == "approved_with_override"
                final_job_id = done["job_id"]
                # In-place job lifecycle transition: same job_id, zero duplicate stale INTERRUPTED cards.
                assert final_job_id == job_id
                all_jobs = client.get("/jobs?limit=25").json()["jobs"]
                thread_jobs = [j for j in all_jobs if j["thread_id"] == tid]
                assert len(thread_jobs) == 1
                assert thread_jobs[0]["job_id"] == job_id
                assert thread_jobs[0]["status"] == "completed"
                assert thread_jobs[0]["grand_total"] == override_boq.grand_total
                assert client.get(f"/status/{tid}").json()["next"] == []

                for kind, expected_ct in (
                    ("xlsx", "spreadsheetml"),
                    ("csv", "text/csv"),
                    ("json", "application/json"),
                    ("svg", "image/svg+xml"),
                ):
                    art = client.get(f"/jobs/{final_job_id}/artifacts/{kind}")
                    assert art.status_code == 200, f"{kind} returned {art.status_code}"
                    assert expected_ct in art.headers["content-type"]

                # Firm alias persisted for client "acme"
                aliases = client.get("/aliases?client_id=acme").json()
                assert any(a["layer_pattern"] == "MECH_HVAC_CHILLER" for a in aliases["aliases"])

                # Verify UI bundles handle approved_with_override warning badge cleanly.
                js_text = client.get("/ui/app.js").text
                css_text = client.get("/ui/styles.css").text
                assert "approved_with_override" in js_text
                assert "APPROVED WITH OVERRIDE" in js_text
                assert ".badge-approved_with_override" in css_text
                assert "torch" not in sys.modules
    finally:
        master_graph._MASTER_GRAPH = old_graph

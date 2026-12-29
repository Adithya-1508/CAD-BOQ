"""Feature 003 tests: persistent boq_state.db, SQLite checkpointer survival, and SHA-256 caching."""

from __future__ import annotations

import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

import master_graph
import server
import state_store
from gpu_guard import gpu_guard
from rates_db import get_rate_by_code, init_rates_db
from schemas import BOQEstimate, BOQLineItem, ExtractedElement, HumanDecision, RawCADInventory


def _make_inv(units: str = "m") -> RawCADInventory:
    return RawCADInventory(
        file_path="samples/case_01_studio.dxf",
        drawing_type="dxf",
        units_detected=units,  # type: ignore[arg-type]
        scale_factor_to_m=1.0,
        elements=[
            ExtractedElement(
                element_id="W-001",
                category="wall",
                subtype="brick_wall_200mm",
                layer="A-WALL-BRK",
                quantity=60.0,
                unit="m2",
                confidence=0.95,
                source="dxf_vector",
            ),
            ExtractedElement(
                element_id="D-001",
                category="door",
                subtype="flush_door_900mm",
                layer="A-DOOR",
                quantity=1.0,
                unit="nos",
                confidence=0.95,
                source="dxf_vector",
            ),
        ],
    )


def _make_boq(rate_book_id: str = "IN-BASE-2026") -> BOQEstimate:
    w_row = get_rate_by_code("WALL-BRK-200", rate_book_id=rate_book_id)
    d_row = get_rate_by_code("DOOR-FLS-900", rate_book_id=rate_book_id)
    assert w_row and d_row
    w_tot = round(60.0 * float(w_row["unit_rate"]), 2)
    d_tot = round(1.0 * float(d_row["unit_rate"]), 2)
    subtotal = round(w_tot + d_tot, 2)
    contingency = round(subtotal * 0.05, 2)
    tax = round((subtotal + contingency) * 0.18, 2)
    grand = round(subtotal + contingency + tax, 2)
    return BOQEstimate(
        project_name="State Store Test",
        currency="INR",
        rate_book_id=rate_book_id,
        items=[
            BOQLineItem(
                item_no=1,
                element_id="W-001",
                rate_code="WALL-BRK-200",
                description=w_row["description"],
                category="wall",
                unit="m2",
                quantity=60.0,
                unit_rate=float(w_row["unit_rate"]),
                total_price=w_tot,
                gst_pct=18.0,
                gst_amount=round(w_tot * 1.05 * 0.18, 2),
                rate_book_id=rate_book_id,
            ),
            BOQLineItem(
                item_no=2,
                element_id="D-001",
                rate_code="DOOR-FLS-900",
                description=d_row["description"],
                category="door",
                unit="nos",
                quantity=1.0,
                unit_rate=float(d_row["unit_rate"]),
                total_price=d_tot,
                gst_pct=18.0,
                gst_amount=round(d_tot * 1.05 * 0.18, 2),
                rate_book_id=rate_book_id,
            ),
        ],
        subtotal=subtotal,
        contingency_pct=5.0,
        contingency_amount=contingency,
        tax_pct=18.0,
        tax_amount=tax,
        grand_total=grand,
    )


def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[Path, Path, Path]:
    state_db = tmp_path / "boq_state.db"
    ckpt_db = tmp_path / "checkpoints.db"
    out_dir = tmp_path / "outputs"
    out_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("BOQ_STATE_DB_PATH", str(state_db))
    monkeypatch.setenv("CHECKPOINTS_DB_PATH", str(ckpt_db))
    monkeypatch.setenv("OUTPUTS_DIR", str(out_dir))
    monkeypatch.setenv("CHECKPOINTER_TYPE", "sqlite")
    init_rates_db()
    state_store.init_state_store(state_db)
    return state_db, ckpt_db, out_dir


def test_state_store_fk_check_constraint_and_connection_close(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    state_store.init_state_store(db_path)

    with state_store._connect(db_path) as conn:
        wal_mode = conn.execute("PRAGMA journal_mode").fetchone()[0]
        fk_on = conn.execute("PRAGMA foreign_keys").fetchone()[0]
        assert str(wal_mode).lower() == "wal"
        assert fk_on == 1
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                "INSERT INTO jobs (job_id, thread_id, status, created_at) VALUES ('j1','t1','bogus',1.0)"
            )
        held_conn = conn

    # Connection must be deterministically closed on context exit.
    with pytest.raises(sqlite3.ProgrammingError):
        held_conn.execute("SELECT 1")


def test_job_persistence_across_simulated_restart(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    _isolate_env(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH

    def fake_intake(_state):
        return {"raw_inventory": _make_inv().model_dump(), "execution_log": ["fake_intake ok"]}

    def fake_estimator(state):
        rb = state.get("rate_book_id", "IN-BASE-2026")
        return {
            "boq_draft": _make_boq(rb).model_dump(),
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": ["fake_estimator ok"],
        }

    try:
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                resp = client.post(
                    "/generate-boq",
                    json={
                        "file_path": "samples/case_01_studio.dxf",
                        "project_name": "Restart Persist",
                        "skip_llm_audit": True,
                        "wait": True,
                    },
                )
                assert resp.status_code == 200, resp.text
                body = resp.json()
                job_id = body["job_id"]
                assert body["status"] == "completed"
                assert body["cache_hit"] is False
                assert Path(body["output_artifacts"]["xlsx"]).exists()
                assert Path(body["output_artifacts"]["svg"]).exists()

                # Simulate process restart by clearing in-memory job dictionary.
                gpu_guard.jobs.clear()
                persisted = client.get(f"/jobs/{job_id}")
                assert persisted.status_code == 200, persisted.text
                pbody = persisted.json()
                assert pbody["job_id"] == job_id
                assert pbody["thread_id"] == body["thread_id"]
                assert pbody["status"] == "completed"
                assert pbody["file_sha256"] == body["file_sha256"]
                assert "xlsx" in pbody["output_artifacts"]
                assert "svg" in pbody["output_artifacts"]
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_sqlite_checkpointer_survives_fresh_graph_instance(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _isolate_env(tmp_path, monkeypatch)

    def fake_intake(_state):
        return {"raw_inventory": _make_inv(units="unknown").model_dump(), "execution_log": ["unknown units"]}

    def fake_estimator(_state):
        return {
            "boq_draft": _make_boq().model_dump(),
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": ["mock estimator"],
        }

    with (
        patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
        patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
    ):
        config = {"configurable": {"thread_id": "sqlite-survive-1"}}
        graph1 = master_graph.build_master_graph("sqlite")
        graph1.invoke(
            {
                "thread_id": "sqlite-survive-1",
                "file_path": "samples/case_05_corrupted_edge.pdf",
                "project_name": "SQLite Survival",
                "currency": "INR",
                "run_vision": False,
                "skip_llm_audit": True,
                "retry_count": 0,
                "max_retries": 2,
                "vram_peaks_mb": [],
                "execution_log": [],
            },
            config=config,
        )
        paused = graph1.get_state(config)
        assert paused.next == ("human_approval",)
        assert paused.values["retry_count"] == 0
        assert Path(paused.values["overlay_artifacts"]["svg"]).exists()

        # Simulate restart with a brand-new compiled graph instance backed by checkpoints.db.
        graph2 = master_graph.build_master_graph("sqlite")
        paused2 = graph2.get_state(config)
        assert paused2.next == ("human_approval",)

        decision = HumanDecision(action="approve", reviewer="lead-qs", notes="Scale verified.")
        graph2.update_state(config, {"human_decision": decision.model_dump()})
        resumed = graph2.invoke(None, config=config)
        final_snap = graph2.get_state(config)
        assert final_snap.next == ()
        assert resumed["final_status"] == "approved_with_override"
        assert Path(resumed["output_artifacts"]["xlsx"]).exists()
        assert Path(resumed["output_artifacts"]["svg"]).exists()


def test_sha256_cache_hit_miss_force_refresh_and_alias_invalidation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db, _ckpt_db, _out_dir = _isolate_env(tmp_path, monkeypatch)
    old_graph = master_graph._MASTER_GRAPH
    calls = {"count": 0}

    def fake_intake(_state):
        return {"raw_inventory": _make_inv().model_dump(), "execution_log": ["fake_intake"]}

    def fake_estimator(state):
        calls["count"] += 1
        rb = state.get("rate_book_id", "IN-BASE-2026")
        return {
            "boq_draft": _make_boq(rb).model_dump(),
            "retry_count": 0,
            "agent_todos": [],
            "agent_mode": "mock",
            "execution_log": [f"call={calls['count']}"],
        }

    try:
        with (
            patch.object(master_graph, "_run_intake_node", side_effect=fake_intake),
            patch.object(master_graph, "_run_boq_estimator_node", side_effect=fake_estimator),
        ):
            master_graph._MASTER_GRAPH = master_graph.build_master_graph("sqlite")
            with TestClient(server.app) as client:
                base_payload = {
                    "file_path": "samples/case_01_studio.dxf",
                    "project_name": "Cache Test",
                    "rate_book_id": "IN-BASE-2026",
                    "skip_llm_audit": True,
                    "wait": True,
                }
                # 1. Cold run populates cache
                r1 = client.post("/generate-boq", json=base_payload).json()
                assert r1["cache_hit"] is False
                assert calls["count"] == 1

                # 2. Identical request hits cache without invoking workflow
                t0 = time.perf_counter()
                r2 = client.post("/generate-boq", json=base_payload).json()
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert r2["cache_hit"] is True
                assert r2["thread_id"] == r1["thread_id"]
                assert calls["count"] == 1
                assert elapsed_ms < 500.0

                # 3. force_refresh bypasses cache
                r3 = client.post("/generate-boq", json={**base_payload, "force_refresh": True}).json()
                assert r3["cache_hit"] is False
                assert calls["count"] == 2

                # 4. Different rate book misses cache
                r4 = client.post(
                    "/generate-boq",
                    json={**base_payload, "rate_book_id": "IN-BLR-STD-2026"},
                ).json()
                assert r4["cache_hit"] is False
                assert calls["count"] == 3

                # 5. Adding a firm alias bumps alias_revision and invalidates stale IN-BASE-2026 cache
                state_store.add_layer_alias(
                    layer_pattern="CUSTOM_WALL_*",
                    category="wall",
                    subtype="brick_wall_115mm",
                    db_path=state_db,
                )
                r5 = client.post("/generate-boq", json=base_payload).json()
                assert r5["cache_hit"] is False
                assert calls["count"] == 4

                # 6. Deleting an artifact on disk invalidates cache entry
                Path(r5["output_artifacts"]["xlsx"]).unlink()
                r6 = client.post("/generate-boq", json=base_payload).json()
                assert r6["cache_hit"] is False
                assert calls["count"] == 5
    finally:
        master_graph._MASTER_GRAPH = old_graph


def test_finalize_skips_cache_when_unvalidated_or_unresolved(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    state_db, _ckpt_db, _out_dir = _isolate_env(tmp_path, monkeypatch)
    boq = _make_boq("IN-BASE-2026")
    inv = _make_inv("m")
    file_path = "samples/case_01_studio.dxf"

    # 1. Bypassed HITL approve (validation_report.passed=False) MUST NOT pollute run_cache.
    master_graph._run_finalize_node(
        {
            "thread_id": "nocache-failed-val",
            "client_id": "default",
            "file_path": file_path,
            "raw_inventory": inv.model_dump(),
            "boq_draft": boq.model_dump(),
            "validation_report": {"passed": False, "issues": [{"code": "SCALE_UNKNOWN_REVIEW"}]},
            "unresolved_elements": [],
            "requires_human_approval": False,
            "expand_assemblies": False,
            "enable_wastage": False,
            "retry_count": 0,
        }
    )
    # 2. Unresolved elements present MUST NOT pollute run_cache.
    master_graph._run_finalize_node(
        {
            "thread_id": "nocache-unresolved",
            "client_id": "default",
            "file_path": file_path,
            "raw_inventory": inv.model_dump(),
            "boq_draft": boq.model_dump(),
            "validation_report": {"passed": True, "issues": []},
            "unresolved_elements": ["CH-001"],
            "requires_human_approval": False,
            "expand_assemblies": False,
            "enable_wastage": False,
            "retry_count": 0,
        }
    )
    with state_store._connect(state_db) as conn:
        count = conn.execute("SELECT COUNT(*) FROM run_cache").fetchone()[0]
    assert count == 0

    # 3. Clean approved run with passed=True and unresolved=[] IS cached.
    master_graph._run_finalize_node(
        {
            "thread_id": "cache-ok-approved",
            "client_id": "default",
            "file_path": file_path,
            "raw_inventory": inv.model_dump(),
            "boq_draft": boq.model_dump(),
            "validation_report": {"passed": True, "issues": []},
            "unresolved_elements": [],
            "requires_human_approval": False,
            "expand_assemblies": False,
            "enable_wastage": False,
            "retry_count": 0,
        }
    )
    with state_store._connect(state_db) as conn:
        count_after = conn.execute("SELECT COUNT(*) FROM run_cache").fetchone()[0]
    assert count_after == 1
    assert state_store.OVERLAY_VERSION == "2"
    k_v1 = state_store.compute_cache_key(
        file_sha256="abc", rate_book_id="IN-BASE-2026", rate_book_version="1.0.0",
        expand_assemblies=False, enable_wastage=False, alias_revision=0, overlay_version="1",
    )
    k_v2 = state_store.compute_cache_key(
        file_sha256="abc", rate_book_id="IN-BASE-2026", rate_book_version="1.0.0",
        expand_assemblies=False, enable_wastage=False, alias_revision=0,
    )
    assert k_v1 != k_v2


def test_supersede_interrupted_jobs_and_find_by_thread(tmp_path: Path) -> None:
    db_path = tmp_path / "state.db"
    state_store.init_state_store(db_path)
    now = time.time()
    state_store.upsert_job(
        job_id="j-old-int",
        thread_id="th-dup",
        status="interrupted",
        created_at=now - 20,
        next_nodes=["human_approval"],
        db_path=db_path,
    )
    state_store.upsert_job(
        job_id="j-new-int",
        thread_id="th-dup",
        status="interrupted",
        created_at=now - 10,
        next_nodes=["human_approval"],
        db_path=db_path,
    )
    found = state_store.find_job_by_thread("th-dup", statuses=("interrupted",), db_path=db_path)
    assert found is not None and found["job_id"] == "j-new-int"

    removed = state_store.supersede_thread_interrupted_jobs("th-dup", "j-new-int", db_path=db_path)
    assert removed == 1
    assert state_store.get_job("j-old-int", db_path=db_path) is None
    assert state_store.get_job("j-new-int", db_path=db_path) is not None

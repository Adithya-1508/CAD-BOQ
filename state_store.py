"""Persistent SQLite store (boq_state.db) for jobs, SHA-256 caching, corrections, and firm layer aliases.

Uses @contextmanager connections with PRAGMA foreign_keys = ON, WAL mode, busy_timeout,
and guaranteed conn.close() in finally: to prevent leaked handles on Windows/OneDrive.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import sqlite3
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from dotenv import load_dotenv

load_dotenv()

DEFAULT_STATE_DB_PATH = Path(os.getenv("BOQ_STATE_DB_PATH", "boq_state.db"))
DEFAULT_CLIENT_ID = "default"
OVERLAY_VERSION = "2"
# Feature 011 (N-H7): bump on every engine/intake behaviour change; pre-011 cached
# BOQs must never be served after the intake/validator fixes.
ENGINE_CODE_VERSION = "011.0"

# Env inputs that change intake/estimation output and therefore belong in the
# cache key. Secrets are excluded; model/converter paths are included
# because they change output (011 verifier repair).
ENGINE_ENV_KEYS = (
    "MAX_PDF_PAGES",
    "PDF_TEXT_CHAR_BUDGET",
    "OCR_TILE_DPI",
    "OCR_MAX_IMAGE_DIM",
    "OCR_SUBPROCESS_TIMEOUT_SEC",
    "OCR_DEVICE",
    "PADDLE_OCR_VERSION",
    "ENABLE_YOLO_GPU",
    "YOLO_DEVICE",
    "MAX_EXTRACTED_ELEMENTS",
    "MAX_EXPANDED_ENTITIES",
    "MAX_BLOCK_RECURSION_DEPTH",
    "DEFAULT_WALL_HEIGHT_M",
    "DEFAULT_SNAP_TOLERANCE_MM",
    "DWG_CONVERTER_TYPE",
    "DWG_CONVERTER_PATH",
    "YOLO_MODEL_PATH",
    "OLLAMA_MODEL",
    "OLLAMA_NUM_CTX",
    "OLLAMA_NUM_BATCH",
    "OLLAMA_INTAKE_NUM_PREDICT",
    "DEEPAGENT_RECURSION_LIMIT",
    "MAX_RETRIES",
    # Validator HITL-gate thresholds: changing them changes whether a cached
    # BOQ was auto-approved, so they belong in the cache key.
    "NON_BILLABLE_INSERTS_BENIGN_MAX",
    "NON_BILLABLE_GEOM_BENIGN_MAX",
)


def engine_env_fingerprint(env: dict[str, str] | None = None) -> dict[str, str | None]:
    """Snapshot of output-affecting env inputs for the cache key (None = unset)."""
    source = os.environ if env is None else env
    return {
        key: (str(source[key]).strip() if source.get(key) not in (None, "") else None)
        for key in ENGINE_ENV_KEYS
    }


def _db_file(db_path: Path | str | None = None) -> Path:
    return Path(db_path or os.getenv("BOQ_STATE_DB_PATH", str(DEFAULT_STATE_DB_PATH)))


def _init_schema(conn: sqlite3.Connection) -> None:
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS jobs (
            job_id       TEXT PRIMARY KEY,
            thread_id    TEXT NOT NULL,
            client_id    TEXT NOT NULL DEFAULT 'default',
            project_name TEXT NOT NULL DEFAULT '',
            grand_total  REAL,
            status       TEXT NOT NULL CHECK (status IN ('queued', 'running', 'interrupted', 'completed', 'failed')),
            final_status TEXT,
            file_path    TEXT NOT NULL DEFAULT '',
            file_sha256  TEXT,
            rate_book_id TEXT NOT NULL DEFAULT 'IN-BASE-2026',
            cache_hit    INTEGER NOT NULL DEFAULT 0,
            next_nodes   TEXT NOT NULL DEFAULT '[]',
            error        TEXT,
            artifacts    TEXT NOT NULL DEFAULT '{}',
            created_at   REAL NOT NULL,
            started_at   REAL,
            finished_at  REAL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_thread ON jobs(thread_id)")
    # Idempotent additive migration for Feature 005 on pre-existing boq_state.db files.
    existing_job_cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
    if "project_name" not in existing_job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN project_name TEXT NOT NULL DEFAULT ''")
    if "grand_total" not in existing_job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN grand_total REAL")
    if "final_status" not in existing_job_cols:
        conn.execute("ALTER TABLE jobs ADD COLUMN final_status TEXT")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS run_cache (
            cache_key         TEXT PRIMARY KEY,
            file_sha256       TEXT NOT NULL,
            client_id         TEXT NOT NULL DEFAULT 'default',
            rate_book_id      TEXT NOT NULL,
            rate_book_version TEXT NOT NULL,
            alias_revision    INTEGER NOT NULL DEFAULT 0,
            thread_id         TEXT NOT NULL,
            boq_json_path     TEXT NOT NULL,
            artifacts_json    TEXT NOT NULL,
            created_at        TEXT NOT NULL
        )
        """
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS corrections (
            correction_id       TEXT PRIMARY KEY,
            client_id           TEXT NOT NULL DEFAULT 'default',
            thread_id           TEXT NOT NULL,
            element_id          TEXT NOT NULL,
            original_rate_code  TEXT,
            corrected_rate_code TEXT NOT NULL,
            original_unit       TEXT,
            corrected_unit      TEXT NOT NULL,
            reviewer            TEXT NOT NULL,
            notes               TEXT NOT NULL DEFAULT '',
            created_at          TEXT NOT NULL
        )
        """
    )
    conn.execute("CREATE INDEX IF NOT EXISTS idx_corrections_element ON corrections(client_id, element_id)")
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS layer_aliases (
            alias_id          INTEGER PRIMARY KEY AUTOINCREMENT,
            client_id         TEXT NOT NULL DEFAULT 'default',
            layer_pattern     TEXT NOT NULL,
            category          TEXT NOT NULL,
            subtype           TEXT NOT NULL,
            default_rate_code TEXT,
            reviewer          TEXT NOT NULL,
            notes             TEXT NOT NULL DEFAULT '',
            active            INTEGER NOT NULL DEFAULT 1,
            created_at        TEXT NOT NULL
        )
        """
    )
    conn.execute(
        "CREATE INDEX IF NOT EXISTS idx_aliases_active ON layer_aliases(client_id, active, layer_pattern)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS meta_counters (
            key   TEXT PRIMARY KEY,
            value INTEGER NOT NULL
        )
        """
    )
    conn.execute("INSERT OR IGNORE INTO meta_counters(key, value) VALUES ('alias_revision', 0)")
    conn.commit()


def init_state_store(db_path: Path | str | None = None) -> Path:
    target = _db_file(db_path)
    target.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(target)
    try:
        _init_schema(conn)
    finally:
        conn.close()
    return target


@contextmanager
def _connect(db_path: Path | str | None = None) -> Iterator[sqlite3.Connection]:
    """Yield a WAL SQLite connection with foreign keys ON and guaranteed close()."""
    target = _db_file(db_path)
    if not target.exists():
        init_state_store(target)
    conn = sqlite3.connect(target)
    try:
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA busy_timeout=5000")
        conn.execute("PRAGMA foreign_keys=ON")
        has_tbl = conn.execute(
            "SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta_counters'"
        ).fetchone()
        if has_tbl is None:
            _init_schema(conn)
        else:
            job_cols = {row[1] for row in conn.execute("PRAGMA table_info(jobs)").fetchall()}
            if "project_name" not in job_cols or "grand_total" not in job_cols or "final_status" not in job_cols:
                _init_schema(conn)
        yield conn
    finally:
        conn.close()


# --- SHA-256 Hashing & Content-Hash Cache ---


def compute_file_sha256(file_path: Path | str) -> str:
    digest = hashlib.sha256()
    with Path(file_path).open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def compute_cache_key(
    *,
    file_sha256: str,
    rate_book_id: str,
    rate_book_version: str,
    expand_assemblies: bool,
    enable_wastage: bool,
    alias_revision: int,
    client_id: str = DEFAULT_CLIENT_ID,
    overlay_version: str = OVERLAY_VERSION,
    currency: str = "INR",
    project_name: str = "",
    run_vision: bool = True,
    skip_llm_audit: bool = False,
    model_name: str = "",
    code_version: str = ENGINE_CODE_VERSION,
    partition_max_items: int = 12,
    engine_env: dict[str, str | None] | None = None,
) -> str:
    payload = json.dumps(
        {
            "file_sha256": file_sha256,
            "client_id": client_id,
            "rate_book_id": rate_book_id,
            "rate_book_version": rate_book_version,
            "expand_assemblies": bool(expand_assemblies),
            "enable_wastage": bool(enable_wastage),
            "alias_revision": int(alias_revision),
            "overlay_version": str(overlay_version),
            "currency": str(currency).strip().upper(),
            "project_name": str(project_name).strip(),
            "run_vision": bool(run_vision),
            "skip_llm_audit": bool(skip_llm_audit),
            "model_name": str(model_name).strip(),
            "code_version": str(code_version),
            "partition_max_items": int(partition_max_items),
            # Feature 011 (N-H7): hash engine inputs, not just the file.
            "engine_env": engine_env_fingerprint() if engine_env is None else engine_env,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def get_cached_run(cache_key: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    """Return cached approved run only if its artifact JSON still exists on disk."""
    with _connect(db_path) as conn:
        row = conn.execute(
            "SELECT * FROM run_cache WHERE cache_key = ?",
            (cache_key,),
        ).fetchone()
    if row is None:
        return None
    data = dict(row)
    artifacts = json.loads(data.get("artifacts_json") or "{}")
    json_path = Path(data["boq_json_path"])
    if not json_path.exists():
        return None
    for art_path in artifacts.values():
        if not Path(art_path).exists():
            return None
    data["artifacts"] = artifacts
    return data


def store_cached_run(
    *,
    cache_key: str,
    file_sha256: str,
    rate_book_id: str,
    rate_book_version: str,
    alias_revision: int,
    thread_id: str,
    boq_json_path: str,
    artifacts: dict[str, str],
    client_id: str = DEFAULT_CLIENT_ID,
    db_path: Path | str | None = None,
) -> None:
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT OR REPLACE INTO run_cache
                (cache_key, file_sha256, client_id, rate_book_id, rate_book_version,
                 alias_revision, thread_id, boq_json_path, artifacts_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                cache_key,
                file_sha256,
                client_id,
                rate_book_id,
                rate_book_version,
                int(alias_revision),
                thread_id,
                boq_json_path,
                json.dumps(artifacts),
                now_iso,
            ),
        )
        conn.commit()


# --- Persistent Job Store ---


def upsert_job(
    *,
    job_id: str,
    thread_id: str,
    status: str,
    created_at: float,
    file_path: str = "",
    file_sha256: str | None = None,
    rate_book_id: str = "IN-BASE-2026",
    project_name: str = "",
    grand_total: float | None = None,
    final_status: str | None = None,
    cache_hit: bool = False,
    next_nodes: list[str] | None = None,
    error: str | None = None,
    artifacts: dict[str, str] | None = None,
    started_at: float | None = None,
    finished_at: float | None = None,
    client_id: str = DEFAULT_CLIENT_ID,
    db_path: Path | str | None = None,
) -> None:
    with _connect(db_path) as conn:
        conn.execute(
            """
            INSERT INTO jobs
                (job_id, thread_id, client_id, project_name, grand_total, status, final_status, file_path, file_sha256,
                 rate_book_id, cache_hit, next_nodes, error, artifacts,
                 created_at, started_at, finished_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(job_id) DO UPDATE SET
                status=excluded.status,
                final_status=CASE
                    WHEN excluded.status IN ('queued', 'running', 'interrupted') THEN NULL
                    ELSE COALESCE(excluded.final_status, jobs.final_status)
                END,
                project_name=CASE WHEN excluded.project_name != '' THEN excluded.project_name ELSE jobs.project_name END,
                grand_total=COALESCE(excluded.grand_total, jobs.grand_total),
                file_path=CASE WHEN excluded.file_path != '' THEN excluded.file_path ELSE jobs.file_path END,
                file_sha256=COALESCE(excluded.file_sha256, jobs.file_sha256),
                cache_hit=excluded.cache_hit,
                next_nodes=excluded.next_nodes,
                error=excluded.error,
                artifacts=CASE WHEN excluded.artifacts != '{}' THEN excluded.artifacts ELSE jobs.artifacts END,
                started_at=COALESCE(excluded.started_at, jobs.started_at),
                finished_at=CASE
                    WHEN excluded.status IN ('queued', 'running') THEN NULL
                    ELSE COALESCE(excluded.finished_at, jobs.finished_at)
                END
            """,
            (
                job_id,
                thread_id,
                client_id,
                project_name,
                (float(grand_total) if grand_total is not None else None),
                status,
                final_status,
                file_path,
                file_sha256,
                rate_book_id,
                int(cache_hit),
                json.dumps(next_nodes or []),
                error,
                json.dumps(artifacts or {}),
                float(created_at),
                started_at,
                finished_at,
            ),
        )
        conn.commit()


def _hydrate_job_row(row: sqlite3.Row) -> dict[str, Any]:
    d = dict(row)
    d["cache_hit"] = bool(d["cache_hit"])
    d["next_nodes"] = json.loads(d.get("next_nodes") or "[]")
    d["artifacts"] = json.loads(d.get("artifacts") or "{}")
    d["filename"] = Path(d.get("file_path") or "").name if d.get("file_path") else ""
    d.setdefault("project_name", "")
    d.setdefault("grand_total", None)
    d.setdefault("final_status", None)
    return d


def get_job(job_id: str, db_path: Path | str | None = None) -> dict[str, Any] | None:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT * FROM jobs WHERE job_id = ?", (job_id,)).fetchone()
    if row is None:
        return None
    return _hydrate_job_row(row)


def find_job_by_thread(
    thread_id: str,
    *,
    statuses: tuple[str, ...] | None = None,
    db_path: Path | str | None = None,
) -> dict[str, Any] | None:
    """Return the most recent persisted job row for a LangGraph thread_id."""
    with _connect(db_path) as conn:
        if statuses:
            placeholders = ",".join("?" for _ in statuses)
            row = conn.execute(
                f"SELECT * FROM jobs WHERE thread_id = ? AND status IN ({placeholders}) ORDER BY created_at DESC LIMIT 1",
                (thread_id, *statuses),
            ).fetchone()
        else:
            row = conn.execute(
                "SELECT * FROM jobs WHERE thread_id = ? ORDER BY created_at DESC LIMIT 1",
                (thread_id,),
            ).fetchone()
    if row is None:
        return None
    return _hydrate_job_row(row)


def supersede_thread_interrupted_jobs(
    thread_id: str,
    keep_job_id: str,
    db_path: Path | str | None = None,
) -> int:
    """Remove stale duplicate interrupted rows for a thread when updating keep_job_id in place."""
    with _connect(db_path) as conn:
        cur = conn.execute(
            "DELETE FROM jobs WHERE thread_id = ? AND job_id != ? AND status = 'interrupted'",
            (thread_id, keep_job_id),
        )
        conn.commit()
        return int(cur.rowcount)


def list_jobs(limit: int = 25, db_path: Path | str | None = None) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        rows = conn.execute(
            "SELECT * FROM jobs ORDER BY created_at DESC LIMIT ?", (max(1, min(int(limit), 100)),)
        ).fetchall()
    return [_hydrate_job_row(r) for r in rows]


def reconcile_orphaned_jobs(
    db_path: Path | str | None = None,
    *,
    reason: str = "JobRecoveryError: Server restarted before job completed.",
) -> int:
    """Mark crash-orphaned queued/running jobs as failed on server startup (preserves interrupted/completed)."""
    now_ts = datetime.now(timezone.utc).timestamp()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                UPDATE jobs
                SET status = 'failed',
                    error = COALESCE(error, ?),
                    finished_at = COALESCE(finished_at, ?)
                WHERE status IN ('queued', 'running')
                """,
                (reason, now_ts),
            )
            conn.commit()
            return int(cur.rowcount)
        except Exception:
            conn.rollback()
            raise


# --- Corrections, Layer Aliases & Atomic alias_revision Counter ---


def get_alias_revision(db_path: Path | str | None = None) -> int:
    with _connect(db_path) as conn:
        row = conn.execute("SELECT value FROM meta_counters WHERE key = 'alias_revision'").fetchone()
    return int(row[0]) if row else 0


def record_corrections(
    *,
    thread_id: str,
    entries: list[dict[str, Any]],
    reviewer: str,
    notes: str = "",
    client_id: str = DEFAULT_CLIENT_ID,
    db_path: Path | str | None = None,
) -> int:
    """Persist human BOQ item overrides and atomically bump alias_revision."""
    if not entries:
        return get_alias_revision(db_path)
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            for e in entries:
                cid = f"corr-{uuid.uuid4().hex[:12]}"
                conn.execute(
                    """
                    INSERT INTO corrections
                        (correction_id, client_id, thread_id, element_id, original_rate_code,
                         corrected_rate_code, original_unit, corrected_unit, reviewer, notes, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        cid,
                        client_id,
                        thread_id,
                        str(e["element_id"]),
                        e.get("original_rate_code"),
                        str(e["corrected_rate_code"]),
                        e.get("original_unit"),
                        str(e["corrected_unit"]),
                        reviewer,
                        e.get("notes") or notes,
                        now_iso,
                    ),
                )
            conn.execute("UPDATE meta_counters SET value = value + 1 WHERE key = 'alias_revision'")
            rev = int(
                conn.execute("SELECT value FROM meta_counters WHERE key = 'alias_revision'").fetchone()[0]
            )
            conn.commit()
            return rev
        except Exception:
            conn.rollback()
            raise


def list_corrections(
    limit: int = 50,
    client_id: str | None = None,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        if client_id:
            rows = conn.execute(
                "SELECT * FROM corrections WHERE client_id = ? ORDER BY created_at DESC LIMIT ?",
                (client_id, max(1, int(limit))),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM corrections ORDER BY created_at DESC LIMIT ?",
                (max(1, int(limit)),),
            ).fetchall()
    return [dict(r) for r in rows]


def add_layer_alias(
    *,
    layer_pattern: str,
    category: str,
    subtype: str,
    default_rate_code: str | None = None,
    reviewer: str = "local-operator",
    notes: str = "",
    client_id: str = DEFAULT_CLIENT_ID,
    db_path: Path | str | None = None,
) -> tuple[int, int]:
    """Insert an active firm layer alias and atomically bump alias_revision.

    Returns (alias_id, new_alias_revision).
    """
    now_iso = datetime.now(timezone.utc).isoformat()
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                """
                INSERT INTO layer_aliases
                    (client_id, layer_pattern, category, subtype, default_rate_code,
                     reviewer, notes, active, created_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, 1, ?)
                """,
                (
                    client_id,
                    layer_pattern.strip(),
                    category.strip().lower(),
                    subtype.strip(),
                    default_rate_code,
                    reviewer,
                    notes,
                    now_iso,
                ),
            )
            alias_id = int(cur.lastrowid)
            conn.execute("UPDATE meta_counters SET value = value + 1 WHERE key = 'alias_revision'")
            rev = int(
                conn.execute("SELECT value FROM meta_counters WHERE key = 'alias_revision'").fetchone()[0]
            )
            conn.commit()
            return alias_id, rev
        except Exception:
            conn.rollback()
            raise


def deactivate_layer_alias(alias_id: int, db_path: Path | str | None = None) -> tuple[bool, int]:
    """Soft-deactivate a firm layer alias and atomically bump alias_revision if changed."""
    with _connect(db_path) as conn:
        conn.execute("BEGIN IMMEDIATE")
        try:
            cur = conn.execute(
                "UPDATE layer_aliases SET active = 0 WHERE alias_id = ? AND active = 1",
                (int(alias_id),),
            )
            changed = cur.rowcount > 0
            if changed:
                conn.execute("UPDATE meta_counters SET value = value + 1 WHERE key = 'alias_revision'")
            rev = int(
                conn.execute("SELECT value FROM meta_counters WHERE key = 'alias_revision'").fetchone()[0]
            )
            conn.commit()
            return changed, rev
        except Exception:
            conn.rollback()
            raise


def list_layer_aliases(
    *,
    client_id: str = DEFAULT_CLIENT_ID,
    active_only: bool = True,
    db_path: Path | str | None = None,
) -> list[dict[str, Any]]:
    with _connect(db_path) as conn:
        if active_only:
            rows = conn.execute(
                """
                SELECT * FROM layer_aliases
                WHERE client_id = ? AND active = 1
                ORDER BY alias_id DESC
                """,
                (client_id,),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM layer_aliases WHERE client_id = ? ORDER BY alias_id DESC",
                (client_id,),
            ).fetchall()
    return [{**dict(r), "active": bool(r["active"])} for r in rows]


def match_layer_alias(
    layer_name: str,
    aliases: list[dict[str, Any]],
) -> dict[str, Any] | None:
    """Return highest-precedence matching firm alias (exact match first, then glob; newest wins)."""
    layer_u = (layer_name or "").strip().upper()
    if not layer_u or not aliases:
        return None
    # Aliases are ordered newest-first (alias_id DESC). Check exact matches before globs.
    for alias in aliases:
        pat = str(alias.get("layer_pattern", "")).strip().upper()
        if pat == layer_u:
            return alias
    for alias in aliases:
        pat = str(alias.get("layer_pattern", "")).strip().upper()
        if ("*" in pat or "?" in pat) and fnmatch.fnmatchcase(layer_u, pat):
            return alias
    return None

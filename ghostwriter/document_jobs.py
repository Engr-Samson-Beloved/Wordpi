"""Durable background jobs for whole-document rewriting."""

import base64
import json
import os
from pathlib import Path
import threading
import time
import uuid

from . import billing

_schema_lock = threading.Lock()
_schema_target = None


def ensure_schema():
    global _schema_target
    target = os.getenv("WORDPI_DATABASE_URL", "").strip() or str(Path(billing.DB_PATH).resolve())
    if _schema_target == target:
        return
    with _schema_lock:
        if _schema_target == target:
            return
        _create_schema()
        _schema_target = target


def _create_schema():
    with billing._connect() as connection:
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_rewrite_jobs (
                job_id TEXT PRIMARY KEY,
                owner_id TEXT,
                filename TEXT NOT NULL,
                file_format TEXT NOT NULL,
                source_b64 TEXT NOT NULL,
                system_prompt TEXT NOT NULL,
                model TEXT NOT NULL,
                use_examples INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL,
                pause_requested INTEGER NOT NULL DEFAULT 0,
                current_part INTEGER,
                error TEXT,
                worker_id TEXT,
                lease_expires_at DOUBLE PRECISION,
                created_at DOUBLE PRECISION NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL,
                started_at DOUBLE PRECISION,
                completed_at DOUBLE PRECISION,
                run_started_at DOUBLE PRECISION,
                active_seconds DOUBLE PRECISION NOT NULL DEFAULT 0
            )"""
        )
        connection.execute(
            """CREATE TABLE IF NOT EXISTS document_rewrite_parts (
                job_id TEXT NOT NULL,
                part_index INTEGER NOT NULL,
                title TEXT NOT NULL,
                heading INTEGER NOT NULL DEFAULT 0,
                source_text TEXT NOT NULL,
                feedback_text TEXT NOT NULL DEFAULT '',
                block_indexes_json TEXT NOT NULL,
                status TEXT NOT NULL,
                rewritten_text TEXT,
                error TEXT,
                attempts INTEGER NOT NULL DEFAULT 0,
                elapsed_seconds DOUBLE PRECISION,
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (job_id, part_index)
            )"""
        )
        if billing.shared_database_configured():
            connection.execute(
                "ALTER TABLE document_rewrite_parts ADD COLUMN IF NOT EXISTS "
                "heading INTEGER NOT NULL DEFAULT 0"
            )
        else:
            columns = {
                row["name"] for row in connection.execute(
                    "PRAGMA table_info(document_rewrite_parts)"
                ).fetchall()
            }
            if "heading" not in columns:
                connection.execute(
                    "ALTER TABLE document_rewrite_parts ADD COLUMN "
                    "heading INTEGER NOT NULL DEFAULT 0"
                )
            if "feedback_text" not in columns:
                connection.execute(
                    "ALTER TABLE document_rewrite_parts ADD COLUMN "
                    "feedback_text TEXT NOT NULL DEFAULT ''"
                )
        if billing.shared_database_configured():
            connection.execute(
                "ALTER TABLE document_rewrite_parts ADD COLUMN IF NOT EXISTS "
                "feedback_text TEXT NOT NULL DEFAULT ''"
            )
            connection.execute(
                "ALTER TABLE document_rewrite_jobs ADD COLUMN IF NOT EXISTS worker_id TEXT"
            )
            connection.execute(
                "ALTER TABLE document_rewrite_jobs ADD COLUMN IF NOT EXISTS "
                "lease_expires_at DOUBLE PRECISION"
            )
        else:
            columns = {
                row["name"] for row in connection.execute(
                    "PRAGMA table_info(document_rewrite_jobs)"
                ).fetchall()
            }
            if "worker_id" not in columns:
                connection.execute("ALTER TABLE document_rewrite_jobs ADD COLUMN worker_id TEXT")
            if "lease_expires_at" not in columns:
                connection.execute(
                    "ALTER TABLE document_rewrite_jobs ADD COLUMN lease_expires_at DOUBLE PRECISION"
                )
        connection.execute(
            "CREATE INDEX IF NOT EXISTS document_rewrite_jobs_owner_time "
            "ON document_rewrite_jobs(owner_id, created_at)"
        )


def _decode_job(row):
    if row is None:
        return None
    return dict(row)


def create_job(*, owner_id, filename, file_format, source_bytes, system_prompt, model,
               sections, use_examples=False):
    ensure_schema()
    job_id = uuid.uuid4().hex
    now = time.time()
    payload = base64.b64encode(source_bytes).decode("ascii")
    with billing._connect() as connection:
        connection.execute(
            """INSERT INTO document_rewrite_jobs
               (job_id, owner_id, filename, file_format, source_b64, system_prompt, model,
                use_examples, status, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'queued', ?, ?)""",
            (job_id, owner_id, filename, file_format, payload, system_prompt, model,
             int(bool(use_examples)), now, now),
        )
        for index, section in enumerate(sections):
            block_map = [
                {
                    "docx_index": item.get("docx_index"),
                    "source_text": str(item.get("text") or ""),
                }
                for item in section.get("blocks", [])
                if isinstance(item.get("docx_index"), int)
            ]
            connection.execute(
                """INSERT INTO document_rewrite_parts
                   (job_id, part_index, title, heading, source_text, feedback_text, block_indexes_json,
                    status, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, 'pending', ?)""",
                (job_id, index, section["title"], int(bool(section.get("heading"))), section["source"],
                 str(section.get("feedback") or "")[:2000],
                 json.dumps(block_map), now),
            )
    return job_id


def get_job(job_id, *, include_source=False):
    ensure_schema()
    with billing._connect() as connection:
        columns = "*" if include_source else (
            "job_id, owner_id, filename, file_format, system_prompt, model, use_examples, "
                "status, pause_requested, current_part, error, worker_id, lease_expires_at, created_at, updated_at, "
            "started_at, completed_at, run_started_at, active_seconds"
        )
        job = connection.execute(
            f"SELECT {columns} FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None:
            return None
        part_columns = "*" if include_source else (
            "job_id, part_index, title, block_indexes_json, status, rewritten_text, "
            "error, attempts, elapsed_seconds, updated_at"
        )
        parts = connection.execute(
            f"SELECT {part_columns} FROM document_rewrite_parts "
            "WHERE job_id=? ORDER BY part_index", (job_id,),
        ).fetchall()
    value = _decode_job(job)
    if include_source:
        value["source_bytes"] = base64.b64decode(value.pop("source_b64"))
    value["sections"] = []
    for part in parts:
        item = dict(part)
        block_map = json.loads(item.pop("block_indexes_json") or "[]")
        if block_map and isinstance(block_map[0], dict):
            item["blocks"] = block_map
        else:
            item["blocks"] = [
                {"docx_index": value, "source_text": ""} for value in block_map
            ]
        item["block_indexes"] = [
            block.get("docx_index") for block in item["blocks"]
            if isinstance(block.get("docx_index"), int)
        ]
        value["sections"].append(item)
    return value


def list_queued_jobs():
    ensure_schema()
    with billing._connect() as connection:
        rows = connection.execute(
            "SELECT job_id FROM document_rewrite_jobs WHERE status='queued' ORDER BY created_at"
        ).fetchall()
    return [row["job_id"] for row in rows]


def list_user_jobs(owner_id, limit=25):
    if not owner_id:
        return []
    ensure_schema()
    with billing._connect() as connection:
        rows = connection.execute(
            """SELECT j.job_id, j.filename, j.file_format, j.status, j.error,
                      j.created_at, j.updated_at,
                      COUNT(p.part_index) AS total_parts,
                      SUM(CASE WHEN p.status='completed' THEN 1 ELSE 0 END) AS completed_parts
               FROM document_rewrite_jobs AS j
               LEFT JOIN document_rewrite_parts AS p ON p.job_id=j.job_id
               WHERE j.owner_id=?
               GROUP BY j.job_id, j.filename, j.file_format, j.status, j.error,
                        j.created_at, j.updated_at
               ORDER BY j.created_at DESC LIMIT ?""",
            (owner_id, max(1, min(50, int(limit)))),
        ).fetchall()
    result = []
    for row in rows:
        item = dict(row)
        item["completed_parts"] = int(item["completed_parts"] or 0)
        item["total_parts"] = int(item["total_parts"] or 0)
        item["partial_export_ready"] = item["completed_parts"] > 0
        result.append(item)
    return result


def recover_interrupted_jobs():
    """Make work interrupted by a process restart eligible for another worker."""
    ensure_schema()
    now = time.time()
    with billing._connect() as connection:
        connection.execute(
            "UPDATE document_rewrite_parts SET status='pending', error=NULL, updated_at=? "
            "WHERE status='running' AND job_id IN "
            "(SELECT job_id FROM document_rewrite_jobs WHERE status='running' "
            "AND (lease_expires_at IS NULL OR lease_expires_at<=?))",
            (now, now),
        )
        connection.execute(
            "UPDATE document_rewrite_jobs SET status='queued', pause_requested=0, "
            "current_part=NULL, active_seconds=active_seconds + "
            "CASE WHEN run_started_at IS NULL THEN 0 ELSE ? - run_started_at END, "
            "run_started_at=NULL, worker_id=NULL, lease_expires_at=NULL, "
            "updated_at=? WHERE status='running' AND (lease_expires_at IS NULL OR lease_expires_at<=?)",
            (now, now, now),
        )


def claim_job(job_id, worker_id, lease_seconds=120):
    ensure_schema()
    now = time.time()
    with billing._connect() as connection:
        cursor = connection.execute(
            "UPDATE document_rewrite_jobs SET status='running', pause_requested=0, "
            "started_at=COALESCE(started_at, ?), run_started_at=?, worker_id=?, "
            "lease_expires_at=?, updated_at=? "
            "WHERE job_id=? AND status='queued'",
            (now, now, worker_id, now + lease_seconds, now, job_id),
        )
        row = connection.execute(
            "SELECT status FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
    return bool(cursor.rowcount and row and row["status"] == "running")


def heartbeat(job_id, worker_id, lease_seconds=120):
    ensure_schema()
    now = time.time()
    with billing._connect() as connection:
        cursor = connection.execute(
            "UPDATE document_rewrite_jobs SET lease_expires_at=?, updated_at=? "
            "WHERE job_id=? AND status='running' AND worker_id=?",
            (now + lease_seconds, now, job_id, worker_id),
        )
    return bool(cursor.rowcount)


def next_pending_part(job_id):
    ensure_schema()
    with billing._connect() as connection:
        row = connection.execute(
            "SELECT * FROM document_rewrite_parts WHERE job_id=? AND status='pending' "
            "ORDER BY part_index LIMIT 1", (job_id,)
        ).fetchone()
    if row is None:
        return None
    item = dict(row)
    block_map = json.loads(item.pop("block_indexes_json") or "[]")
    if block_map and isinstance(block_map[0], dict):
        item["blocks"] = block_map
    else:
        item["blocks"] = [{"docx_index": value, "source_text": ""} for value in block_map]
    item["block_indexes"] = [
        block.get("docx_index") for block in item["blocks"]
        if isinstance(block.get("docx_index"), int)
    ]
    return item


def begin_part(job_id, part_index, worker_id=None):
    now = time.time()
    with billing._connect() as connection:
        if worker_id:
            owner = connection.execute(
                "SELECT 1 FROM document_rewrite_jobs WHERE job_id=? AND status='running' AND worker_id=?",
                (job_id, worker_id),
            ).fetchone()
            if not owner:
                return False
        connection.execute(
            "UPDATE document_rewrite_parts SET status='running', attempts=attempts+1, "
            "error=NULL, updated_at=? WHERE job_id=? AND part_index=? AND status='pending'",
            (now, job_id, part_index),
        )
        connection.execute(
            "UPDATE document_rewrite_jobs SET current_part=?, updated_at=? WHERE job_id=?",
            (part_index, now, job_id),
        )
    return True


def complete_part(job_id, part_index, rewritten_text, elapsed_seconds, worker_id=None):
    now = time.time()
    with billing._connect() as connection:
        if worker_id:
            owner = connection.execute(
                "SELECT 1 FROM document_rewrite_jobs WHERE job_id=? AND status='running' AND worker_id=?",
                (job_id, worker_id),
            ).fetchone()
            if not owner:
                return False
        connection.execute(
            "UPDATE document_rewrite_parts SET status='completed', rewritten_text=?, "
            "error=NULL, elapsed_seconds=?, updated_at=? WHERE job_id=? AND part_index=?",
            (rewritten_text, float(elapsed_seconds), now, job_id, part_index),
        )
        connection.execute(
            "UPDATE document_rewrite_jobs SET updated_at=? WHERE job_id=?",
            (now, job_id),
        )
    return True


def _finish_run(connection, job, status, *, error=None):
    now = time.time()
    elapsed = float(job["active_seconds"] or 0)
    if job["run_started_at"] is not None:
        elapsed += max(0, now - float(job["run_started_at"]))
    completed_at = now if status in ("completed", "failed") else None
    connection.execute(
        "UPDATE document_rewrite_jobs SET status=?, error=?, pause_requested=0, "
        "current_part=NULL, active_seconds=?, run_started_at=NULL, completed_at=?, "
        "worker_id=NULL, lease_expires_at=NULL, updated_at=? "
        "WHERE job_id=?",
        (status, error, elapsed, completed_at, now, job["job_id"]),
    )


def pause_job(job_id):
    ensure_schema()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT * FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None:
            return False
        if job["status"] == "queued":
            _finish_run(connection, job, "paused")
        elif job["status"] == "running":
            connection.execute(
                "UPDATE document_rewrite_jobs SET pause_requested=1, updated_at=? WHERE job_id=?",
                (time.time(), job_id),
            )
        return True


def pause_if_requested(job_id, worker_id=None):
    ensure_schema()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT * FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None or job["status"] != "running":
            return False
        if worker_id and job["worker_id"] != worker_id:
            return False
        if not job["pause_requested"]:
            return True
        _finish_run(connection, job, "paused")
    return False


def fail_job(job_id, part_index, error, worker_id=None):
    ensure_schema()
    now = time.time()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT * FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None or (worker_id and job["worker_id"] != worker_id):
            return False
        if part_index is not None:
            connection.execute(
                "UPDATE document_rewrite_parts SET status='failed', error=?, "
                "elapsed_seconds=COALESCE(elapsed_seconds, 0), updated_at=? "
                "WHERE job_id=? AND part_index=?",
                (error, now, job_id, part_index),
            )
        _finish_run(connection, job, "failed", error=error)
    return True


def complete_job(job_id, worker_id=None):
    ensure_schema()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT * FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None or (worker_id and job["worker_id"] != worker_id):
            return False
        _finish_run(connection, job, "completed")
    return True


def resume_job(job_id):
    ensure_schema()
    now = time.time()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT status FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None or job["status"] not in ("paused", "failed"):
            return False
        connection.execute(
            "UPDATE document_rewrite_parts SET status='pending', error=NULL, updated_at=? "
            "WHERE job_id=? AND status='failed'",
            (now, job_id),
        )
        connection.execute(
            "UPDATE document_rewrite_jobs SET status='queued', error=NULL, "
            "pause_requested=0, current_part=NULL, completed_at=NULL, worker_id=NULL, "
            "lease_expires_at=NULL, updated_at=? "
            "WHERE job_id=?",
            (now, job_id),
        )
    return True


def delete_job(job_id):
    ensure_schema()
    with billing._connect() as connection:
        job = connection.execute(
            "SELECT status FROM document_rewrite_jobs WHERE job_id=?", (job_id,)
        ).fetchone()
        if job is None:
            return False
        if job["status"] in ("queued", "running"):
            raise ValueError("Pause the background rewrite before removing it.")
        connection.execute("DELETE FROM document_rewrite_parts WHERE job_id=?", (job_id,))
        connection.execute("DELETE FROM document_rewrite_jobs WHERE job_id=?", (job_id,))
    return True


def elapsed_seconds(job, now=None):
    now = time.time() if now is None else now
    elapsed = float(job.get("active_seconds") or 0)
    if job.get("status") == "running" and job.get("run_started_at") is not None:
        elapsed += max(0, now - float(job["run_started_at"]))
    return elapsed

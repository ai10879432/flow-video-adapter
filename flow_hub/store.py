"""Durable Cloud Hub routing ledger (`job_id -> owner_node_id`) and 24h cache index."""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import dataclass
import json
from pathlib import Path
import re
import sqlite3
import threading
import time
from typing import Any, Iterator


_PREFIXED_JOB_ID_RE = re.compile(r"^flow-([a-z0-9_-]{1,24})-[0-9a-f]{32}$")


def parse_node_from_job_id(job_id: str) -> str | None:
    """Fallback owner extraction from `flow-<node_id>-<32hex>` job IDs."""
    m = _PREFIXED_JOB_ID_RE.match((job_id or "").strip().lower())
    return m.group(1) if m else None


@dataclass
class HubJobRecord:
    job_id: str
    owner_node_id: str
    profile_id: int
    model: str
    status: str
    progress: int
    submitted_locked: bool
    reassigned_count: int
    duration: int | None
    policy_error: str | None
    public_payload: dict[str, Any]
    pending_request: dict[str, Any] | None
    created_at: int
    updated_at: int


@dataclass
class HubScheduleControl:
    node_id: str
    profile_id: int
    sub2api_account_id: int
    phase: str
    reason: str
    disabled_revision: int | None
    updated_at: float


class HubRouteStore:
    """Thread-safe SQLite WAL routing store ensuring 100% deterministic `job_id` stickiness."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        if str(self.db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None
        if str(self.db_path) == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=15.0)
            self._mem_conn.row_factory = sqlite3.Row
        self._ensure_schema()

    @contextmanager
    def _conn(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            if self._mem_conn is not None:
                try:
                    yield self._mem_conn
                    self._mem_conn.commit()
                except Exception:
                    self._mem_conn.rollback()
                    raise
                return
            conn = sqlite3.connect(str(self.db_path), timeout=15.0)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA busy_timeout=10000")
            try:
                yield conn
                conn.commit()
            except Exception:
                conn.rollback()
                raise
            finally:
                conn.close()

    def _ensure_schema(self) -> None:
        with self._conn() as conn:
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hub_jobs (
                    job_id TEXT PRIMARY KEY,
                    owner_node_id TEXT NOT NULL,
                    profile_id INTEGER NOT NULL DEFAULT 0,
                    model TEXT NOT NULL DEFAULT 'omni-1.2-flash',
                    status TEXT NOT NULL DEFAULT 'pending',
                    progress INTEGER NOT NULL DEFAULT 0,
                    submitted_locked INTEGER NOT NULL DEFAULT 0,
                    reassigned_count INTEGER NOT NULL DEFAULT 0,
                    duration INTEGER,
                    policy_error TEXT,
                    public_json TEXT NOT NULL DEFAULT '{}',
                    pending_request_json TEXT,
                    created_at INTEGER NOT NULL,
                    updated_at INTEGER NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hub_jobs_owner ON hub_jobs (owner_node_id, status)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hub_video_cache (
                    job_id TEXT PRIMARY KEY,
                    owner_node_id TEXT NOT NULL,
                    file_path TEXT NOT NULL,
                    size_bytes INTEGER NOT NULL,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    last_accessed_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hub_cache_expires ON hub_video_cache (expires_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hub_idempotency (
                    idem_key TEXT PRIMARY KEY,
                    job_id TEXT NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE INDEX IF NOT EXISTS idx_hub_idem_expires ON hub_idempotency (expires_at)"
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS hub_schedule_controls (
                    node_id TEXT NOT NULL,
                    profile_id INTEGER NOT NULL,
                    sub2api_account_id INTEGER NOT NULL,
                    phase TEXT NOT NULL,
                    reason TEXT NOT NULL DEFAULT '',
                    disabled_revision INTEGER,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY (node_id, profile_id)
                )
                """
            )

    @staticmethod
    def _row_to_record(row: sqlite3.Row) -> HubJobRecord:
        pub = json.loads(row["public_json"] or "{}")
        pending_raw = row["pending_request_json"]
        pending = json.loads(pending_raw) if pending_raw else None
        return HubJobRecord(
            job_id=str(row["job_id"]),
            owner_node_id=str(row["owner_node_id"]),
            profile_id=int(row["profile_id"]),
            model=str(row["model"]),
            status=str(row["status"]),
            progress=int(row["progress"]),
            submitted_locked=bool(row["submitted_locked"]),
            reassigned_count=int(row["reassigned_count"]),
            duration=(int(row["duration"]) if row["duration"] is not None else None),
            policy_error=(str(row["policy_error"]) if row["policy_error"] else None),
            public_payload=pub if isinstance(pub, dict) else {},
            pending_request=pending if isinstance(pending, dict) else None,
            created_at=int(row["created_at"]),
            updated_at=int(row["updated_at"]),
        )

    def create_job(
        self,
        *,
        job_id: str,
        owner_node_id: str,
        profile_id: int,
        model: str,
        duration: int | None,
        normalized_request: dict[str, Any],
    ) -> HubJobRecord:
        now = int(time.time())
        public_init = {
            "request_id": job_id,
            "id": job_id,
            "status": "pending",
            "progress": 0,
            "created_at": now,
        }
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO hub_jobs (
                    job_id, owner_node_id, profile_id, model, status, progress,
                    submitted_locked, reassigned_count, duration, policy_error,
                    public_json, pending_request_json, created_at, updated_at
                ) VALUES (?, ?, ?, ?, 'pending', 0, 0, 0, ?, NULL, ?, ?, ?, ?)
                """,
                (
                    job_id,
                    owner_node_id,
                    int(profile_id),
                    model,
                    duration,
                    json.dumps(public_init, ensure_ascii=False),
                    json.dumps(normalized_request, ensure_ascii=False),
                    now,
                    now,
                ),
            )
        rec = self.get_job(job_id)
        assert rec is not None
        return rec

    def get_job(self, job_id: str) -> HubJobRecord | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM hub_jobs WHERE job_id = ?", (job_id,)
            ).fetchone()
            return self._row_to_record(row) if row is not None else None

    def resolve_owner_node(self, job_id: str, known_nodes: set[str] | None = None) -> str | None:
        rec = self.get_job(job_id)
        if rec is not None:
            return rec.owner_node_id
        fallback = parse_node_from_job_id(job_id)
        if fallback and (known_nodes is None or fallback in known_nodes):
            return fallback
        return None

    def update_from_node_poll(
        self,
        job_id: str,
        *,
        profile_id: int | None = None,
        status: str,
        progress: int,
        submitted: bool,
        duration: int | None,
        policy_error: str | None,
        public_payload: dict[str, Any],
    ) -> HubJobRecord | None:
        now = int(time.time())
        terminal = status in {"done", "failed"}
        clear_pending = submitted or terminal
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM hub_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            locked = 1 if (row["submitted_locked"] or submitted or status == "done") else 0
            eff_profile = int(profile_id) if profile_id is not None else int(row["profile_id"])
            eff_duration = duration if duration is not None else row["duration"]
            pending_json = None if clear_pending else row["pending_request_json"]
            conn.execute(
                """
                UPDATE hub_jobs
                SET profile_id = ?,
                    status = ?,
                    progress = ?,
                    submitted_locked = ?,
                    duration = ?,
                    policy_error = ?,
                    public_json = ?,
                    pending_request_json = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    eff_profile,
                    status,
                    int(progress),
                    locked,
                    eff_duration,
                    policy_error,
                    json.dumps(public_payload, ensure_ascii=False),
                    pending_json,
                    now,
                    job_id,
                ),
            )
        return self.get_job(job_id)

    def try_reassign_owner_unbilled(
        self,
        job_id: str,
        *,
        expected_old_node: str,
        new_node_id: str,
        new_profile_id: int,
    ) -> dict[str, Any] | None:
        """Atomically move an unbilled, never-submitted job to `new_node_id` (max 1 failover).

        Returns the saved `pending_request` dict if failover succeeded, or `None` if locked/ineligible.
        """
        now = int(time.time())
        with self._conn() as conn:
            row = conn.execute("SELECT * FROM hub_jobs WHERE job_id = ?", (job_id,)).fetchone()
            if row is None:
                return None
            if (
                str(row["owner_node_id"]) != expected_old_node
                or bool(row["submitted_locked"])
                or int(row["reassigned_count"]) >= 1
                or not row["pending_request_json"]
            ):
                return None
            pending_req = json.loads(row["pending_request_json"])
            public_reset = {
                "request_id": job_id,
                "id": job_id,
                "status": "pending",
                "progress": 0,
                "created_at": int(row["created_at"]),
            }
            conn.execute(
                """
                UPDATE hub_jobs
                SET owner_node_id = ?,
                    profile_id = ?,
                    status = 'pending',
                    progress = 0,
                    reassigned_count = reassigned_count + 1,
                    policy_error = NULL,
                    public_json = ?,
                    updated_at = ?
                WHERE job_id = ?
                """,
                (
                    new_node_id,
                    int(new_profile_id),
                    json.dumps(public_reset, ensure_ascii=False),
                    now,
                    job_id,
                ),
            )
            return pending_req if isinstance(pending_req, dict) else None

    # -- 24h Video Cache metadata -------------------------------------------
    def upsert_cache_entry(
        self,
        *,
        job_id: str,
        owner_node_id: str,
        file_path: Path,
        size_bytes: int,
        ttl_seconds: int,
    ) -> None:
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO hub_video_cache (
                    job_id, owner_node_id, file_path, size_bytes, created_at, expires_at, last_accessed_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (job_id) DO UPDATE SET
                    owner_node_id = EXCLUDED.owner_node_id,
                    file_path = EXCLUDED.file_path,
                    size_bytes = EXCLUDED.size_bytes,
                    created_at = EXCLUDED.created_at,
                    expires_at = EXCLUDED.expires_at,
                    last_accessed_at = EXCLUDED.last_accessed_at
                """,
                (
                    job_id,
                    owner_node_id,
                    str(file_path),
                    int(size_bytes),
                    now,
                    now + float(ttl_seconds),
                    now,
                ),
            )

    def get_cache_entry(self, job_id: str) -> dict[str, Any] | None:
        now = time.time()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM hub_video_cache WHERE job_id = ?", (job_id,)
            ).fetchone()
            if row is None:
                return None
            entry = dict(row)
            if float(entry["expires_at"]) > now:
                conn.execute(
                    "UPDATE hub_video_cache SET last_accessed_at = ? WHERE job_id = ?",
                    (now, job_id),
                )
            return entry

    def delete_cache_entry(self, job_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM hub_video_cache WHERE job_id = ?", (job_id,))

    def list_cache_entries(self) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM hub_video_cache ORDER BY last_accessed_at ASC"
            ).fetchall()
            return [dict(r) for r in rows]

    def get_idempotent_job(self, idem_key: str) -> HubJobRecord | None:
        clean = (idem_key or "").strip()
        if not clean:
            return None
        now = time.time()
        with self._conn() as conn:
            row = conn.execute(
                "SELECT job_id, expires_at FROM hub_idempotency WHERE idem_key = ?",
                (clean,),
            ).fetchone()
            if row is None:
                return None
            if float(row["expires_at"]) <= now:
                conn.execute("DELETE FROM hub_idempotency WHERE idem_key = ?", (clean,))
                return None
            job_id = str(row["job_id"])
        return self.get_job(job_id)

    def save_idempotent_job(self, idem_key: str, job_id: str, *, ttl_seconds: int = 900) -> None:
        clean = (idem_key or "").strip()
        if not clean or not job_id:
            return
        now = time.time()
        with self._conn() as conn:
            conn.execute("DELETE FROM hub_idempotency WHERE expires_at <= ?", (now,))
            conn.execute(
                """
                INSERT INTO hub_idempotency (idem_key, job_id, expires_at)
                VALUES (?, ?, ?)
                ON CONFLICT (idem_key) DO UPDATE SET
                    job_id = EXCLUDED.job_id,
                    expires_at = EXCLUDED.expires_at
                """,
                (clean, job_id, now + float(ttl_seconds)),
            )

    def stats(self) -> dict[str, Any]:
        with self._conn() as conn:
            by_node = conn.execute(
                "SELECT owner_node_id, status, COUNT(*) AS cnt FROM hub_jobs GROUP BY owner_node_id, status"
            ).fetchall()
            cache_row = conn.execute(
                "SELECT COUNT(*) AS files, COALESCE(SUM(size_bytes), 0) AS bytes FROM hub_video_cache WHERE expires_at > ?",
                (time.time(),),
            ).fetchone()
        summary: dict[str, dict[str, int]] = {}
        for r in by_node:
            summary.setdefault(str(r["owner_node_id"]), {})[str(r["status"])] = int(r["cnt"])
        return {
            "jobs_by_node": summary,
            "cached_videos": int(cache_row["files"]) if cache_row else 0,
            "cached_bytes": int(cache_row["bytes"]) if cache_row else 0,
        }

    def recent_jobs(self, limit: int = 25) -> list[dict[str, Any]]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM hub_jobs ORDER BY created_at DESC LIMIT ?",
                (max(1, min(100, int(limit))),),
            ).fetchall()
        items: list[dict[str, Any]] = []
        for row in rows:
            rec = self._row_to_record(row)
            req = rec.pending_request or {}
            pub = rec.public_payload or {}
            err_val = rec.policy_error
            if not err_val and isinstance(pub.get("error"), dict):
                err_val = pub["error"].get("message")
            elif not err_val and isinstance(pub.get("error"), str):
                err_val = pub["error"]
            items.append(
                {
                    "job_id": rec.job_id,
                    "node_id": rec.owner_node_id,
                    "profile_id": rec.profile_id,
                    "status": rec.status,
                    "progress": rec.progress,
                    "created_at": rec.created_at,
                    "updated_at": rec.updated_at,
                    "model": str(req.get("requested_model") or rec.model or "omni-1.2-flash"),
                    "duration": rec.duration,
                    "aspect_ratio": req.get("aspect_ratio") or pub.get("aspect_ratio") or "16:9",
                    "mode": req.get("mode") or "",
                    "prompt": str(req.get("prompt") or "")[:180],
                    "error_category": "policy" if rec.policy_error else None,
                    "error": err_val,
                    "timings": {},
                }
            )
        return items

    # -- Sub2API schedule switch ownership tracking -------------------------
    @staticmethod
    def _row_to_schedule_control(row: sqlite3.Row) -> HubScheduleControl:
        rev_raw = row["disabled_revision"]
        return HubScheduleControl(
            node_id=str(row["node_id"]),
            profile_id=int(row["profile_id"]),
            sub2api_account_id=int(row["sub2api_account_id"]),
            phase=str(row["phase"]),
            reason=str(row["reason"] or ""),
            disabled_revision=(int(rev_raw) if rev_raw is not None else None),
            updated_at=float(row["updated_at"]),
        )

    def get_schedule_control(self, node_id: str, profile_id: int) -> HubScheduleControl | None:
        with self._conn() as conn:
            row = conn.execute(
                "SELECT * FROM hub_schedule_controls WHERE node_id = ? AND profile_id = ?",
                (str(node_id), int(profile_id)),
            ).fetchone()
            return self._row_to_schedule_control(row) if row is not None else None

    def upsert_schedule_control(
        self,
        *,
        node_id: str,
        profile_id: int,
        sub2api_account_id: int,
        phase: str,
        reason: str = "",
        disabled_revision: int | None = None,
    ) -> HubScheduleControl:
        now = time.time()
        with self._conn() as conn:
            conn.execute(
                """
                INSERT INTO hub_schedule_controls (
                    node_id, profile_id, sub2api_account_id, phase, reason, disabled_revision, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT (node_id, profile_id) DO UPDATE SET
                    sub2api_account_id = EXCLUDED.sub2api_account_id,
                    phase = EXCLUDED.phase,
                    reason = EXCLUDED.reason,
                    disabled_revision = EXCLUDED.disabled_revision,
                    updated_at = EXCLUDED.updated_at
                """,
                (
                    str(node_id),
                    int(profile_id),
                    int(sub2api_account_id),
                    str(phase),
                    str(reason),
                    (int(disabled_revision) if disabled_revision is not None else None),
                    now,
                ),
            )
        ctrl = self.get_schedule_control(node_id, profile_id)
        assert ctrl is not None
        return ctrl

    def delete_schedule_control(self, node_id: str, profile_id: int) -> None:
        with self._conn() as conn:
            conn.execute(
                "DELETE FROM hub_schedule_controls WHERE node_id = ? AND profile_id = ?",
                (str(node_id), int(profile_id)),
            )

    def list_schedule_controls(self) -> list[HubScheduleControl]:
        with self._conn() as conn:
            rows = conn.execute(
                "SELECT * FROM hub_schedule_controls ORDER BY node_id ASC, profile_id ASC"
            ).fetchall()
            return [self._row_to_schedule_control(r) for r in rows]

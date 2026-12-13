"""Shared LAN database storage layer (PostgreSQL / SQLite) for multi-node Flow Adapter clusters.

Allows multiple LAN execution machines (e.g., `node_id="mac"` and `node_id="win"`) to:
1. Share a unified `cluster_jobs` ledger while scoping startup crash-reconciliation strictly
   to `WHERE node_id = current_node_id` (restarting Mac never interrupts running Windows jobs).
2. Namespace browser profiles by `(node_id, profile_id)` and enforce cross-machine mutual
   exclusion on active `project_id` so the same Google Flow project is never driven on two
   machines simultaneously.
3. Share per-project submission pacing (`cluster_pacing`) and uploaded image SHA-256 cache
   (`cluster_asset_cache`) across machines.
"""
from __future__ import annotations

from contextlib import contextmanager
from dataclasses import asdict, fields
from datetime import datetime, timezone
import json
import logging
import platform as py_platform
import sqlite3
import threading
import time
import uuid
from pathlib import Path
from typing import Any, Iterator

from .asset_cache import AssetCache, AssetCacheEntry, _UUID_RE, enabled as asset_cache_enabled
from .gemini_video import redact_request_for_storage
from .jobs import Job, JobStore
from .pacing import DAY, PacingPolicy, ProfilePacing

log = logging.getLogger(__name__)

NODE_HEARTBEAT_TTL_S = 120.0


class ClusterProjectConflictError(RuntimeError):
    """Raised when an active Flow project_id is already claimed by another online node."""


class ClusterDB:
    """Dialect-agnostic thin wrapper over PostgreSQL (`psycopg`) or SQLite (`sqlite3`)."""

    def __init__(self, dsn: str) -> None:
        self.dsn = dsn.strip()
        if not self.dsn:
            raise ValueError("Cluster database URL cannot be empty")
        lower = self.dsn.lower()
        if lower.startswith(("postgresql://", "postgres://")):
            self.kind = "postgres"
            self._sqlite_path: str | None = None
        elif lower.startswith("sqlite:///"):
            self.kind = "sqlite"
            raw_path = self.dsn[len("sqlite:///") :]
            if raw_path != ":memory:":
                Path(raw_path).parent.mkdir(parents=True, exist_ok=True)
            self._sqlite_path = raw_path
        else:
            raise ValueError(
                f"Unsupported cluster_database_url scheme in {self.dsn!r}; "
                "expected postgresql://... or sqlite:///..."
            )
        self._sqlite_lock = threading.RLock()
        self._mem_conn: sqlite3.Connection | None = None
        if self.kind == "sqlite" and self._sqlite_path == ":memory:":
            self._mem_conn = sqlite3.connect(":memory:", check_same_thread=False, timeout=15.0)
            self._mem_conn.row_factory = sqlite3.Row

    @property
    def ph(self) -> str:
        return "%s" if self.kind == "postgres" else "?"

    def _sql(self, query: str) -> str:
        if self.kind == "postgres":
            return query
        return query.replace("%s", "?")

    @contextmanager
    def connect(self) -> Iterator[Any]:
        if self.kind == "postgres":
            import psycopg

            with psycopg.connect(self.dsn, connect_timeout=8) as conn:
                yield conn
            return

        with self._sqlite_lock:
            if self._mem_conn is not None:
                try:
                    yield self._mem_conn
                    self._mem_conn.commit()
                except Exception:
                    self._mem_conn.rollback()
                    raise
                return
            assert self._sqlite_path is not None
            conn = sqlite3.connect(self._sqlite_path, timeout=15.0)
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

    def execute(self, query: str, params: tuple[Any, ...] = ()) -> None:
        sql = self._sql(query)
        with self.connect() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)

    def fetchone(self, query: str, params: tuple[Any, ...] = ()) -> tuple[Any, ...] | None:
        sql = self._sql(query)
        with self.connect() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            row = cur.fetchone()
            return tuple(row) if row is not None else None

    def fetchall(self, query: str, params: tuple[Any, ...] = ()) -> list[tuple[Any, ...]]:
        sql = self._sql(query)
        with self.connect() as conn:
            cur = conn.cursor()
            cur.execute(sql, params)
            return [tuple(r) for r in cur.fetchall()]

    def ensure_schema(self) -> None:
        id_col = (
            "BIGSERIAL PRIMARY KEY"
            if self.kind == "postgres"
            else "INTEGER PRIMARY KEY AUTOINCREMENT"
        )
        statements = (
            """
            CREATE TABLE IF NOT EXISTS cluster_nodes (
                node_id TEXT PRIMARY KEY,
                host TEXT NOT NULL DEFAULT '',
                port INTEGER NOT NULL DEFAULT 18110,
                platform TEXT NOT NULL DEFAULT '',
                accounts_count INTEGER NOT NULL DEFAULT 0,
                last_heartbeat DOUBLE PRECISION NOT NULL,
                meta_json TEXT NOT NULL DEFAULT '{}'
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cluster_profiles (
                node_id TEXT NOT NULL,
                profile_id INTEGER NOT NULL,
                name TEXT NOT NULL DEFAULT '',
                project_id TEXT,
                schedulable INTEGER NOT NULL DEFAULT 1,
                cooldown_until DOUBLE PRECISION NOT NULL DEFAULT 0,
                quota_json TEXT,
                recovery_json TEXT NOT NULL DEFAULT '{}',
                updated_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (node_id, profile_id)
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cluster_active_projects (
                project_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                profile_id INTEGER NOT NULL,
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cluster_jobs (
                job_id TEXT PRIMARY KEY,
                node_id TEXT NOT NULL,
                profile_id INTEGER NOT NULL,
                status TEXT NOT NULL,
                progress INTEGER NOT NULL DEFAULT 0,
                created_at BIGINT NOT NULL,
                updated_at BIGINT NOT NULL,
                flow_project_id TEXT,
                flow_media_id TEXT,
                video_path TEXT,
                generation_completed INTEGER NOT NULL DEFAULT 0,
                submitted INTEGER NOT NULL DEFAULT 0,
                error_category TEXT,
                error TEXT,
                payload_json TEXT NOT NULL
            )
            """,
            """
            CREATE INDEX IF NOT EXISTS idx_cluster_jobs_node_status
            ON cluster_jobs (node_id, status)
            """,
            """
            CREATE TABLE IF NOT EXISTS cluster_pacing (
                scope_key TEXT PRIMARY KEY,
                state_json TEXT NOT NULL DEFAULT '{}',
                updated_at DOUBLE PRECISION NOT NULL
            )
            """,
            """
            CREATE TABLE IF NOT EXISTS cluster_asset_cache (
                project_id TEXT NOT NULL,
                sha256 TEXT NOT NULL,
                media_id TEXT NOT NULL,
                display_name TEXT NOT NULL,
                created_at DOUBLE PRECISION NOT NULL,
                last_used_at DOUBLE PRECISION NOT NULL,
                PRIMARY KEY (project_id, sha256)
            )
            """,
            f"""
            CREATE TABLE IF NOT EXISTS cluster_events (
                id {id_col},
                ts TEXT NOT NULL,
                node_id TEXT NOT NULL,
                profile_id INTEGER NOT NULL,
                event TEXT NOT NULL,
                details_json TEXT NOT NULL
            )
            """,
        )
        with self.connect() as conn:
            cur = conn.cursor()
            for stmt in statements:
                cur.execute(stmt)


class ClusterJobStore(JobStore):
    """Shared DB-backed JobStore with strict `node_id` startup isolation and local file mirror."""

    def __init__(self, root: Path, *, db: ClusterDB, node_id: str) -> None:
        self.db = db
        self.node_id = node_id.strip() or "local"
        super().__init__(root)

    def _load(self) -> None:
        # 1. Reconcile ONLY this node's own records from the shared database.
        try:
            rows = self.db.fetchall(
                "SELECT job_id, payload_json FROM cluster_jobs WHERE node_id = %s",
                (self.node_id,),
            )
            for job_id, payload_json in rows:
                try:
                    raw = json.loads(payload_json)
                    job = self._hydrate_and_reconcile_own(raw)
                    self._jobs[job.id] = job
                except Exception:
                    log.warning("flow.cluster.job_load_failed node=%s job_id=%s", self.node_id, job_id)
        except Exception:
            log.warning("flow.cluster.db_load_fallback_local node=%s", self.node_id, exc_info=True)

        # 2. Import any local files not yet in memory (for smooth single->cluster migration).
        for path in self.jobs_dir.glob("*.json"):
            if path.stem in self._jobs or path.stat().st_size > self._EAGER_LOAD_LIMIT:
                continue
            try:
                raw = json.loads(path.read_text(encoding="utf-8"))
                owner = str(raw.get("node_id") or self.node_id)
                if owner != self.node_id:
                    continue
                job = self._hydrate_and_reconcile_own(raw)
                self._jobs[job.id] = job
            except Exception:
                continue

    def _hydrate_from_dict(self, raw: dict[str, Any]) -> Job:
        job = Job(
            **{
                k: v
                for k, v in raw.items()
                if k in Job.__dataclass_fields__ and k != "submitted" and not k.startswith("_")
            }
        )
        if raw.get("_submitted"):
            job.submitted.set()
        return job

    def _hydrate_and_reconcile_own(self, raw: dict[str, Any]) -> Job:
        job = self._hydrate_from_dict(raw)
        mutated = False
        if job.status == "download_recovering":
            job.status = "download_pending"
            mutated = True
        elif job.status in {"pending", "running", "configuring", "submitting", "generating", "downloading"}:
            job.status = "failed"
            job.error = "adapter restarted before the generation completed"
            job.error_category = "interrupted"
            job.progress = 100
            mutated = True
        job.submitted.set()
        if mutated:
            try:
                self.save(job)
            except Exception:
                pass
        return job

    def create(
        self,
        profile_id: int,
        request: dict[str, Any],
        *,
        job_id: str | None = None,
    ) -> Job:
        assigned_id = (job_id or "").strip() or f"flow-{self.node_id}-{uuid.uuid4().hex}"
        job = Job(id=assigned_id, profile_id=profile_id, request=request)
        with self._lock:
            self._jobs[job.id] = job
            self.save(job)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            local = self._jobs.get(job_id)
            if local is not None:
                return local
        # Read-only lookup across cluster_jobs without mutating foreign nodes' jobs!
        try:
            row = self.db.fetchone(
                "SELECT node_id, payload_json FROM cluster_jobs WHERE job_id = %s",
                (job_id,),
            )
            if row is not None:
                owner_node, payload_json = str(row[0]), str(row[1])
                raw = json.loads(payload_json)
                if owner_node == self.node_id:
                    with self._lock:
                        job = self._hydrate_and_reconcile_own(raw)
                        self._jobs[job.id] = job
                        return job
                return self._hydrate_from_dict(raw)
        except Exception:
            log.warning("flow.cluster.job_get_db_failed job_id=%s", job_id)
        return super().get(job_id)

    def get_owner_node(self, job_id: str) -> str | None:
        try:
            row = self.db.fetchone(
                "SELECT node_id FROM cluster_jobs WHERE job_id = %s",
                (job_id,),
            )
            if row is not None:
                return str(row[0])
        except Exception:
            pass
        return self.node_id if job_id in self._jobs else None

    def save(self, job: Job) -> None:
        with self._lock:
            job.updated_at = int(time.time())
            request = redact_request_for_storage(job.request)
            raw = {
                item.name: getattr(job, item.name)
                for item in fields(job)
                if item.name != "submitted" and not item.name.startswith("_")
            }
            raw["request"] = request
            raw["node_id"] = self.node_id
            raw["_submitted"] = bool(job.submitted.is_set())
            payload_str = json.dumps(raw, ensure_ascii=False, indent=2)

            # Local atomic mirror
            path = self.jobs_dir / f"{job.id}.json"
            temp = path.with_suffix(".tmp")
            temp.write_text(payload_str, encoding="utf-8")
            temp.replace(path)

            # Shared DB upsert
            try:
                self.db.execute(
                    """
                    INSERT INTO cluster_jobs (
                        job_id, node_id, profile_id, status, progress,
                        created_at, updated_at, flow_project_id, flow_media_id,
                        video_path, generation_completed, submitted,
                        error_category, error, payload_json
                    ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
                    ON CONFLICT (job_id) DO UPDATE SET
                        node_id = EXCLUDED.node_id,
                        profile_id = EXCLUDED.profile_id,
                        status = EXCLUDED.status,
                        progress = EXCLUDED.progress,
                        updated_at = EXCLUDED.updated_at,
                        flow_project_id = EXCLUDED.flow_project_id,
                        flow_media_id = EXCLUDED.flow_media_id,
                        video_path = EXCLUDED.video_path,
                        generation_completed = EXCLUDED.generation_completed,
                        submitted = EXCLUDED.submitted,
                        error_category = EXCLUDED.error_category,
                        error = EXCLUDED.error,
                        payload_json = EXCLUDED.payload_json
                    """,
                    (
                        job.id,
                        self.node_id,
                        int(job.profile_id),
                        str(job.status),
                        int(job.progress),
                        int(job.created_at),
                        int(job.updated_at),
                        job.flow_project_id,
                        job.flow_media_id,
                        job.video_path,
                        1 if job.generation_completed else 0,
                        1 if job.submitted.is_set() else 0,
                        job.error_category,
                        job.error,
                        payload_str,
                    ),
                )
            except Exception:
                log.warning("flow.cluster.job_save_db_failed job_id=%s", job.id, exc_info=True)


class ClusterAssetCache(AssetCache):
    """Shared `(project_id, sha256)` asset cache across all LAN nodes with local fallback."""

    def __init__(self, path: Path, *, db: ClusterDB, max_per_project: int = 500) -> None:
        self.db = db
        super().__init__(path, max_per_project=max_per_project)

    def get(self, profile_id: int, project_id: str, sha256: str) -> AssetCacheEntry | None:
        if not asset_cache_enabled() or not project_id or not sha256:
            return None
        proj = project_id.strip().lower()
        digest = sha256.strip().lower()
        try:
            row = self.db.fetchone(
                """
                SELECT media_id, display_name, created_at, last_used_at
                FROM cluster_asset_cache
                WHERE project_id = %s AND sha256 = %s
                """,
                (proj, digest),
            )
            if row is not None:
                media_id, display_name, created_at, _ = (
                    str(row[0]).strip(),
                    str(row[1]).strip(),
                    float(row[2]),
                    float(row[3]),
                )
                if _UUID_RE.fullmatch(media_id) and display_name:
                    now = time.time()
                    self.db.execute(
                        "UPDATE cluster_asset_cache SET last_used_at = %s WHERE project_id = %s AND sha256 = %s",
                        (now, proj, digest),
                    )
                    return AssetCacheEntry(
                        media_id=media_id,
                        display_name=display_name,
                        sha256=digest,
                        created_at=created_at,
                        last_used_at=now,
                    )
            # Authoritative DB miss (e.g., evicted by another node): purge any stale local copy.
            super().evict(profile_id, project_id, sha256)
            return None
        except Exception:
            log.warning("flow.cluster.asset_cache_get_failed project_id=%s", proj)
            return super().get(profile_id, project_id, sha256)

    def put(
        self,
        profile_id: int,
        project_id: str,
        sha256: str,
        *,
        media_id: str,
        display_name: str,
    ) -> AssetCacheEntry | None:
        entry = super().put(
            profile_id,
            project_id,
            sha256,
            media_id=media_id,
            display_name=display_name,
        )
        if entry is None:
            return None
        proj = project_id.strip().lower()
        try:
            self.db.execute(
                """
                INSERT INTO cluster_asset_cache (
                    project_id, sha256, media_id, display_name, created_at, last_used_at
                ) VALUES (%s, %s, %s, %s, %s, %s)
                ON CONFLICT (project_id, sha256) DO UPDATE SET
                    media_id = EXCLUDED.media_id,
                    display_name = EXCLUDED.display_name,
                    last_used_at = EXCLUDED.last_used_at
                """,
                (
                    proj,
                    entry.sha256,
                    entry.media_id,
                    entry.display_name,
                    entry.created_at,
                    entry.last_used_at,
                ),
            )
        except Exception:
            log.warning("flow.cluster.asset_cache_put_failed project_id=%s", proj)
        return entry

    def evict(self, profile_id: int, project_id: str, sha256: str) -> bool:
        local_removed = super().evict(profile_id, project_id, sha256)
        proj = (project_id or "").strip().lower()
        digest = (sha256 or "").strip().lower()
        db_removed = False
        if proj and digest:
            try:
                existing = self.db.fetchone(
                    "SELECT 1 FROM cluster_asset_cache WHERE project_id = %s AND sha256 = %s",
                    (proj, digest),
                )
                if existing is not None:
                    self.db.execute(
                        "DELETE FROM cluster_asset_cache WHERE project_id = %s AND sha256 = %s",
                        (proj, digest),
                    )
                    db_removed = True
            except Exception:
                log.warning("flow.cluster.asset_cache_evict_failed project_id=%s", proj)
        return local_removed or db_removed


class ClusterPacing(ProfilePacing):
    """Cluster-synchronized submission pacing keyed by Flow `project_id` (or `node:profile`)."""

    def __init__(
        self,
        path: Path,
        *,
        db: ClusterDB,
        node_id: str,
        profile_projects: dict[int, str | None] | None = None,
        policy: PacingPolicy | None = None,
        jobs_dir: Path | None = None,
    ) -> None:
        self.db = db
        self.node_id = node_id
        self._profile_projects: dict[int, str | None] = dict(profile_projects or {})
        super().__init__(path, policy=policy, jobs_dir=jobs_dir)

    def set_profile_project(self, profile_id: int, project_id: str | None) -> None:
        with self._lock:
            self._profile_projects[int(profile_id)] = project_id

    def _scope_key(self, profile_id: int) -> str:
        proj = (self._profile_projects.get(int(profile_id)) or "").strip().lower()
        if proj:
            return f"project:{proj}"
        return f"node:{self.node_id}:profile:{int(profile_id)}"

    def _pull_remote(self, profile_id: int) -> None:
        scope = self._scope_key(profile_id)
        try:
            row = self.db.fetchone(
                "SELECT state_json FROM cluster_pacing WHERE scope_key = %s",
                (scope,),
            )
            if row is None:
                return
            remote = json.loads(str(row[0]))
            if not isinstance(remote, dict):
                return
            now = time.time()
            local = self._item(profile_id)
            merged_attempts = sorted(
                {
                    round(float(t), 6)
                    for t in (list(local.get("attempts", [])) + list(remote.get("attempts", [])))
                    if now - float(t) < DAY
                }
            )
            local["attempts"] = merged_attempts
            local["successes"] = max(
                int(local.get("successes", 0)), int(remote.get("successes", 0))
            )
            first_candidates = [
                float(v)
                for v in (local.get("first_success_at"), remote.get("first_success_at"))
                if v is not None
            ]
            if first_candidates:
                local["first_success_at"] = min(first_candidates)
            local["last_dispatched_at"] = max(
                float(local.get("last_dispatched_at") or 0.0),
                float(remote.get("last_dispatched_at") or 0.0),
            )
        except Exception:
            log.debug("flow.cluster.pacing_pull_failed profile_id=%s", profile_id, exc_info=True)

    def _push_remote(self, profile_id: int) -> None:
        scope = self._scope_key(profile_id)
        try:
            state_str = json.dumps(self._item(profile_id), ensure_ascii=False)
            now = time.time()
            self.db.execute(
                """
                INSERT INTO cluster_pacing (scope_key, state_json, updated_at)
                VALUES (%s, %s, %s)
                ON CONFLICT (scope_key) DO UPDATE SET
                    state_json = EXCLUDED.state_json,
                    updated_at = EXCLUDED.updated_at
                """,
                (scope, state_str, now),
            )
        except Exception:
            log.warning("flow.cluster.pacing_push_failed scope=%s", scope)

    def record_dispatch(self, profile_id: int) -> float:
        with self._lock:
            self._pull_remote(profile_id)
            val = super().record_dispatch(profile_id)
            self._push_remote(profile_id)
            return val

    def record_attempt(self, profile_id: int) -> None:
        with self._lock:
            self._pull_remote(profile_id)
            super().record_attempt(profile_id)
            item = self._item(profile_id)
            atts = list(item.get("attempts") or [])
            if len(atts) >= 2 and atts[-1] <= atts[-2]:
                atts[-1] = round(float(atts[-2]) + 1e-4, 6)
                item["attempts"] = atts
            self._push_remote(profile_id)

    def record_success(self, profile_id: int) -> None:
        with self._lock:
            self._pull_remote(profile_id)
            super().record_success(profile_id)
            self._push_remote(profile_id)

    def wait_seconds(self, profile_id: int, *, probation: bool = False, extra_queued: int = 0) -> float:
        with self._lock:
            self._pull_remote(profile_id)
            return super().wait_seconds(profile_id, probation=probation, extra_queued=extra_queued)


class ClusterCoordinator:
    """Node heartbeat, `(node_id, profile_id)` state sync, and cross-node `project_id` lock."""

    def __init__(self, db: ClusterDB, *, node_id: str, host: str, port: int) -> None:
        self.db = db
        self.node_id = node_id.strip() or "local"
        self.host = host
        self.port = int(port)

    def heartbeat(self, *, accounts_count: int, meta: dict[str, Any] | None = None) -> None:
        now = time.time()
        meta_str = json.dumps(meta or {}, ensure_ascii=False)
        self.db.execute(
            """
            INSERT INTO cluster_nodes (
                node_id, host, port, platform, accounts_count, last_heartbeat, meta_json
            ) VALUES (%s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (node_id) DO UPDATE SET
                host = EXCLUDED.host,
                port = EXCLUDED.port,
                platform = EXCLUDED.platform,
                accounts_count = EXCLUDED.accounts_count,
                last_heartbeat = EXCLUDED.last_heartbeat,
                meta_json = EXCLUDED.meta_json
            """,
            (
                self.node_id,
                self.host,
                self.port,
                py_platform.platform(),
                int(accounts_count),
                now,
                meta_str,
            ),
        )

    def claim_project(self, profile_id: int, project_id: str | None, *, schedulable: bool) -> str | None:
        """Return conflicting `owner_node_id` if another live node already claims `project_id`, else None."""
        clean_proj = (project_id or "").strip().lower()
        if not clean_proj:
            return None
        now = time.time()
        if not schedulable:
            self.db.execute(
                """
                DELETE FROM cluster_active_projects
                WHERE project_id = %s AND node_id = %s AND profile_id = %s
                """,
                (clean_proj, self.node_id, int(profile_id)),
            )
            return None

        row = self.db.fetchone(
            """
            SELECT p.node_id, p.profile_id, p.updated_at, COALESCE(n.last_heartbeat, p.updated_at)
            FROM cluster_active_projects p
            LEFT JOIN cluster_nodes n ON n.node_id = p.node_id
            WHERE p.project_id = %s
            """,
            (clean_proj,),
        )
        if row is not None:
            owner_node, owner_profile, _, owner_hb = (
                str(row[0]),
                int(row[1]),
                float(row[2]),
                float(row[3]),
            )
            if owner_node != self.node_id and (now - owner_hb) < NODE_HEARTBEAT_TTL_S:
                return owner_node
            if owner_node == self.node_id and owner_profile != int(profile_id):
                return f"{self.node_id}:profile-{owner_profile}"

        self.db.execute(
            """
            INSERT INTO cluster_active_projects (project_id, node_id, profile_id, updated_at)
            VALUES (%s, %s, %s, %s)
            ON CONFLICT (project_id) DO UPDATE SET
                node_id = EXCLUDED.node_id,
                profile_id = EXCLUDED.profile_id,
                updated_at = EXCLUDED.updated_at
            """,
            (clean_proj, self.node_id, int(profile_id), now),
        )
        return None

    def sync_profile(
        self,
        *,
        profile_id: int,
        name: str,
        project_id: str | None,
        schedulable: bool,
        cooldown_until: float,
        quota_snapshot: Any | None,
        recovery_item: dict[str, Any] | None,
    ) -> None:
        now = time.time()
        quota_str = json.dumps(asdict(quota_snapshot), ensure_ascii=False) if quota_snapshot is not None else None
        recovery_str = json.dumps(recovery_item or {}, ensure_ascii=False)
        self.db.execute(
            """
            INSERT INTO cluster_profiles (
                node_id, profile_id, name, project_id, schedulable,
                cooldown_until, quota_json, recovery_json, updated_at
            ) VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s)
            ON CONFLICT (node_id, profile_id) DO UPDATE SET
                name = EXCLUDED.name,
                project_id = EXCLUDED.project_id,
                schedulable = EXCLUDED.schedulable,
                cooldown_until = EXCLUDED.cooldown_until,
                quota_json = EXCLUDED.quota_json,
                recovery_json = EXCLUDED.recovery_json,
                updated_at = EXCLUDED.updated_at
            """,
            (
                self.node_id,
                int(profile_id),
                name,
                project_id,
                1 if schedulable else 0,
                float(cooldown_until),
                quota_str,
                recovery_str,
                now,
            ),
        )

    def record_event(self, event: str, profile_id: int, **details: Any) -> None:
        try:
            self.db.execute(
                """
                INSERT INTO cluster_events (ts, node_id, profile_id, event, details_json)
                VALUES (%s, %s, %s, %s, %s)
                """,
                (
                    datetime.now(timezone.utc).isoformat(),
                    self.node_id,
                    int(profile_id),
                    event,
                    json.dumps(details, ensure_ascii=False),
                ),
            )
        except Exception:
            pass

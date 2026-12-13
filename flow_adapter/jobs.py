from __future__ import annotations

import json
import threading
import time
import uuid
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any

from .gemini_video import redact_request_for_storage


@dataclass
class Job:
    id: str
    profile_id: int
    request: dict[str, Any] = field(default_factory=dict)
    status: str = "pending"
    progress: int = 0
    created_at: int = field(default_factory=lambda: int(time.time()))
    updated_at: int = field(default_factory=lambda: int(time.time()))
    video_path: str | None = None
    flow_media_id: str | None = None
    flow_project_id: str | None = None
    error: str | None = None
    error_category: str | None = None
    error_stage: str | None = None
    error_details: dict[str, Any] = field(default_factory=dict)
    quota_exhausted: bool = False
    generation_completed: bool = False
    cloud_cached: bool = False
    pre_submit_unbilled: bool = False
    download_record: dict[str, Any] = field(default_factory=dict)
    download_errors: list[dict[str, Any]] = field(default_factory=list)
    download_attempts: int = 0
    next_download_at: float = 0.0
    timings: dict[str, Any] = field(default_factory=dict)
    submitted: threading.Event = field(default_factory=threading.Event, repr=False, compare=False)
    _created_mono: float = field(default_factory=time.monotonic, repr=False, compare=False)

    def public(self, base_url: str) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "request_id": self.id,
            "id": self.id,
            "status": ("pending" if self.status in {"download_pending", "download_recovering"}
                       else "failed" if self.status == "download_failed" else self.status),
            "progress": self.progress,
            "created_at": self.created_at,
        }
        if self.status == "done":
            video_meta: dict[str, Any] = {"url": f"{base_url}/v1/videos/{self.id}/content"}
            duration = (self.request or {}).get("duration")
            if isinstance(duration, int) and not isinstance(duration, bool) and duration > 0:
                video_meta["duration"] = duration
            payload["video"] = video_meta
        if self.status in {"failed", "download_failed"}:
            payload["error"] = {
                "message": "Video generation failed",
                "type": "server_error",
            }
        return payload


class JobStore:
    _EAGER_LOAD_LIMIT = 256 * 1024

    def __init__(self, root: Path) -> None:
        self.root = root
        self.jobs_dir = root / "jobs"
        self.videos_dir = root / "videos"
        self.inputs_dir = root / "inputs"
        for path in (self.jobs_dir, self.videos_dir, self.inputs_dir):
            path.mkdir(parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._jobs: dict[str, Job] = {}
        self._load()

    def _load(self) -> None:
        for path in self.jobs_dir.glob("*.json"):
            # Legacy job files embed every base64 reference image and can be
            # several megabytes each. Loading thousands of them delayed the HTTP
            # listener for minutes. New files contain metadata only; retain lazy
            # compatibility for an old job when its status endpoint is queried.
            if path.stat().st_size > self._EAGER_LOAD_LIMIT:
                continue
            try:
                self._jobs[path.stem] = self._read(path)
            except Exception:
                continue

    def _read(self, path: Path) -> Job:
        raw = json.loads(path.read_text(encoding="utf-8"))
        job = Job(
            **{
                k: v
                for k, v in raw.items()
                if k in Job.__dataclass_fields__ and k != "submitted" and not k.startswith("_")
            }
        )
        if job.status == "download_recovering":
            job.status = "download_pending"
            self.save(job)
        if job.status in {"pending", "running", "configuring", "submitting", "generating", "downloading"}:
            job.status = "failed"
            job.error = "adapter restarted before the generation completed"
            job.error_category = "interrupted"
            job.progress = 100
            # Persist the terminal state so a client never sees the same stale
            # pending job after every service restart.
            try:
                self.save(job)
            except Exception:
                pass
        job.submitted.set()
        return job

    def cancel_queued(self, profile_id: int, *, category: str = "profile_cooldown",
                      reason: str = "queued task cancelled after profile rejection; no submission attempted") -> list[str]:
        cancelled = []
        with self._lock:
            for job in self._jobs.values():
                if (job.profile_id == profile_id and job.status == "pending"
                        and not job.submitted.is_set() and not job.flow_media_id):
                    job.status = "failed"
                    job.progress = 100
                    job.error = reason
                    job.error_category = category
                    job.submitted.set()
                    self.save(job)
                    cancelled.append(job.id)
        return cancelled

    def recoverable_downloads(self) -> list[Job]:
        with self._lock:
            return [job for job in self._jobs.values() if job.status == "download_pending"
                    and job.generation_completed and job.flow_media_id and job.flow_project_id]

    def redistribute_pending(self, profile_id: int, targets: list[int]) -> list[Job]:
        """Move only unsubmitted jobs, retaining IDs and in-memory image inputs."""
        if not targets or profile_id in targets:
            raise ValueError("redistribution requires other target profiles")
        with self._lock:
            queued = sorted(
                (job for job in self._jobs.values()
                 if job.profile_id == profile_id and job.status == "pending"
                 and not job.submitted.is_set() and not job.flow_media_id),
                key=lambda job: (job.created_at, job.id),
            )
            for index, job in enumerate(queued):
                job.profile_id = targets[index % len(targets)]
                self.save(job)
            return queued

    def pending_count(self, profile_id: int, *, exclude: str | None = None) -> int:
        """Unsubmitted jobs waiting for one profile (used for load balancing)."""
        with self._lock:
            return sum(
                1 for job in self._jobs.values()
                if job.profile_id == profile_id and job.status == "pending"
                and not job.submitted.is_set() and not job.flow_media_id and job.id != exclude
            )

    def move_pending(self, job: Job, target_profile_id: int) -> bool:
        """Move one unsubmitted job to another profile; False if it already started."""
        with self._lock:
            if job.status != "pending" or job.submitted.is_set() or job.flow_media_id:
                return False
            job.profile_id = target_profile_id
            self.save(job)
            return True

    def create(
        self,
        profile_id: int,
        request: dict[str, Any],
        *,
        job_id: str | None = None,
    ) -> Job:
        assigned_id = (job_id or "").strip() or f"flow-{uuid.uuid4().hex}"
        job = Job(id=assigned_id, profile_id=profile_id, request=request)
        with self._lock:
            self._jobs[job.id] = job
            self.save(job)
        return job

    def get(self, job_id: str) -> Job | None:
        with self._lock:
            job = self._jobs.get(job_id)
            if job is not None:
                return job
            path = self.jobs_dir / f"{job_id}.json"
            if not path.is_file():
                return None
            try:
                job = self._read(path)
            except Exception:
                return None
            self._jobs[job.id] = job
            # Convert a legacy base64-heavy record to the metadata format after
            # its first lookup. The in-memory request is retained for this process.
            self.save(job)
            return job

    def save(self, job: Job) -> None:
        # Response listeners can update progress and media id concurrently.
        # Serialize the atomic temp-file replacement; sharing one .tmp path
        # without the lock intermittently raises WinError 5 on Windows.
        with self._lock:
            job.updated_at = int(time.time())
            # Keep the request metadata for diagnostics/recovery, but never write
            # base64 or remote image payloads into the job record.
            request = redact_request_for_storage(job.request)
            raw = {
                item.name: getattr(job, item.name)
                for item in fields(job)
                if item.name != "submitted" and not item.name.startswith("_")
            }
            raw["request"] = request
            path = self.jobs_dir / f"{job.id}.json"
            temp = path.with_suffix(".tmp")
            temp.write_text(json.dumps(raw, ensure_ascii=False, indent=2), encoding="utf-8")
            temp.replace(path)

"""Shared model catalog and async image task tracker for Flow Adapter & Flow Cloud Hub."""
from __future__ import annotations

from dataclasses import dataclass, field
import secrets
import threading
import time
from typing import Any, Callable

from .gemini_image import (
    FLOW_IMAGE_MODEL_LABELS,
    SUPPORTED_IMAGE_MODELS,
    is_image_model,
    normalize_image_model,
)
from .gemini_video import (
    OFFICIAL_VEO_MODEL_ALIASES,
    SUPPORTED_VIDEO_MODELS,
    is_video_model,
    normalize_video_model,
)

CREATED_TS = 1764547200


def build_openai_models_list(*, include_image_models: bool = False) -> dict[str, Any]:
    items: list[dict[str, Any]] = []
    for vid in (*SUPPORTED_VIDEO_MODELS, *OFFICIAL_VEO_MODEL_ALIASES):
        items.append(
            {
                "id": vid,
                "object": "model",
                "created": CREATED_TS,
                "owned_by": "google",
                "supported_endpoint_types": ["openai-video", "gemini"],
            }
        )
    if include_image_models:
        for img_id in SUPPORTED_IMAGE_MODELS:
            items.append(
                {
                    "id": img_id,
                    "object": "model",
                    "created": CREATED_TS,
                    "owned_by": "google",
                    "display_name": FLOW_IMAGE_MODEL_LABELS[img_id],
                    "supported_endpoint_types": ["image-generation", "openai", "gemini"],
                }
            )
    return {"object": "list", "data": items}


def build_gemini_models_list(*, include_image_models: bool = False) -> dict[str, Any]:
    models: list[dict[str, Any]] = []
    for vid in (*SUPPORTED_VIDEO_MODELS, *OFFICIAL_VEO_MODEL_ALIASES):
        models.append(
            {
                "name": f"models/{vid}",
                "baseModelId": vid,
                "version": "1.0",
                "displayName": vid,
                "supportedGenerationMethods": ["predictLongRunning", "generateVideos"],
            }
        )
    if include_image_models:
        for img_id in SUPPORTED_IMAGE_MODELS:
            models.append(
                {
                    "name": f"models/{img_id}",
                    "baseModelId": img_id,
                    "version": "1.0",
                    "displayName": FLOW_IMAGE_MODEL_LABELS[img_id],
                    "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
                }
            )
    return {"models": models}


def lookup_single_model(
    model_id: str,
    *,
    gemini_format: bool = False,
    include_image_models: bool = False,
) -> dict[str, Any] | None:
    clean = (model_id or "").strip()
    if clean.lower().startswith("models/"):
        clean = clean[7:].strip()
    if is_video_model(clean):
        canon = normalize_video_model(clean)
        shown = clean if clean in OFFICIAL_VEO_MODEL_ALIASES or clean in SUPPORTED_VIDEO_MODELS else canon
        if gemini_format:
            return {
                "name": f"models/{shown}",
                "baseModelId": shown,
                "version": "1.0",
                "displayName": shown,
                "supportedGenerationMethods": ["predictLongRunning", "generateVideos"],
            }
        return {
            "id": shown,
            "object": "model",
            "created": CREATED_TS,
            "owned_by": "google",
            "supported_endpoint_types": ["openai-video", "gemini"],
        }
    if include_image_models and is_image_model(clean):
        canon = normalize_image_model(clean)
        if gemini_format:
            return {
                "name": f"models/{canon}",
                "baseModelId": canon,
                "version": "1.0",
                "displayName": FLOW_IMAGE_MODEL_LABELS[canon],
                "supportedGenerationMethods": ["generateContent", "streamGenerateContent", "countTokens"],
            }
        return {
            "id": canon,
            "object": "model",
            "created": CREATED_TS,
            "owned_by": "google",
            "display_name": FLOW_IMAGE_MODEL_LABELS[canon],
            "supported_endpoint_types": ["image-generation", "openai", "gemini"],
        }
    return None


@dataclass
class AsyncImageTask:
    id: str
    status: str = "processing"
    http_status: int = 202
    created_at: int = field(default_factory=lambda: int(time.time()))
    completed_at: int | None = None
    expires_at: int = field(default_factory=lambda: int(time.time()) + 86400)
    prompt: str = ""
    model: str = ""
    images: list[dict[str, Any]] = field(default_factory=list)
    error: dict[str, Any] | None = None


class AsyncImageTaskStore:
    """In-memory + TTL async image task registry implementing the `a6api` `/v1/images/tasks/{id}` contract."""

    def __init__(self, *, ttl_seconds: int = 86400) -> None:
        self.ttl_seconds = ttl_seconds
        self._lock = threading.RLock()
        self._tasks: dict[str, AsyncImageTask] = {}

    def submit(
        self,
        *,
        prompt: str,
        model: str,
        runner: Callable[[], list[dict[str, Any]]],
    ) -> AsyncImageTask:
        now = int(time.time())
        task_id = f"imgtask_{secrets.token_hex(12)}"
        task = AsyncImageTask(
            id=task_id,
            status="processing",
            http_status=202,
            created_at=now,
            expires_at=now + self.ttl_seconds,
            prompt=prompt,
            model=model,
        )
        with self._lock:
            self._prune_locked(now)
            self._tasks[task_id] = task

        def _bg() -> None:
            try:
                imgs = runner()
                done_ts = int(time.time())
                with self._lock:
                    task.images = imgs
                    task.status = "completed"
                    task.http_status = 200
                    task.completed_at = done_ts
                    task.expires_at = done_ts + self.ttl_seconds
            except Exception as exc:
                done_ts = int(time.time())
                with self._lock:
                    task.status = "failed"
                    task.http_status = 500
                    task.completed_at = done_ts
                    task.error = {
                        "code": "image_generation_failed",
                        "message": str(exc)[:400],
                        "type": "server_error",
                    }

        threading.Thread(target=_bg, daemon=True, name=f"async-img-{task_id[:12]}").start()
        return task

    def get(self, task_id: str) -> AsyncImageTask | None:
        now = int(time.time())
        with self._lock:
            self._prune_locked(now)
            return self._tasks.get(task_id)

    def _prune_locked(self, now: int) -> None:
        expired = [k for k, v in self._tasks.items() if v.expires_at < now]
        for k in expired:
            self._tasks.pop(k, None)

    @staticmethod
    def submit_payload(task: AsyncImageTask) -> dict[str, Any]:
        return {
            "id": task.id,
            "task_id": task.id,
            "object": "image.generation.task",
            "status": "processing",
            "created_at": task.created_at,
            "expires_at": task.expires_at,
            "poll_url": f"/v1/images/tasks/{task.id}",
        }

    @staticmethod
    def poll_payload(task: AsyncImageTask, base_url: str, *, url_prefix: str = "/v1/images/files") -> dict[str, Any]:
        payload: dict[str, Any] = {
            "id": task.id,
            "task_id": task.id,
            "object": "image.generation.task",
            "status": task.status,
            "http_status": task.http_status,
            "created_at": task.created_at,
            "expires_at": task.expires_at,
        }
        if task.completed_at is not None:
            payload["completed_at"] = task.completed_at
        if task.status == "completed":
            data_items: list[dict[str, Any]] = []
            for img in task.images:
                img_url = img.get("url") or f"{base_url}{url_prefix}/{img['image_id']}"
                entry: dict[str, Any] = {
                    "url": img_url,
                    "mime_type": img["mime_type"],
                    "revised_prompt": task.prompt,
                }
                if img.get("width") and img.get("height"):
                    entry["width"] = img["width"]
                    entry["height"] = img["height"]
                data_items.append(entry)
            if data_items:
                payload["image_url"] = data_items[0]["url"]
            out_tokens = 1290 * max(1, len(data_items))
            payload["result"] = {
                "created": task.completed_at or task.created_at,
                "data": data_items,
                "usage": {
                    "input_tokens": 32,
                    "output_tokens": out_tokens,
                    "total_tokens": 32 + out_tokens,
                },
            }
        elif task.status == "failed" and task.error:
            payload["error"] = task.error
        return payload

"""Per-project SHA-256 cache for uploaded Flow media assets.

Standing IXBrowser profiles generate inside a persistent Flow project
(``reuse_project=True``). Once an image (character sheet, scene background, or
start/end frame) has been uploaded to ``(profile_id, project_id)``, Flow keeps
that asset in the project's library under its run-unique ``display_name`` and
``media_id``. Reusing that existing project asset on subsequent shots avoids
redundant 10-15s file-chooser uploads and matches how a human creator reuses
ingredients across shots in one project.

If a cached asset is ever missing from Flow's picker (for example, deleted by
hand in the browser), callers evict the stale entry and fall back to a normal
upload transparently.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

_UUID_RE = re.compile(
    r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
    re.IGNORECASE,
)


def enabled() -> bool:
    return os.environ.get("FLOW_ASSET_CACHE", "1").strip().lower() not in {
        "0",
        "false",
        "no",
        "off",
    }


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


@dataclass(frozen=True)
class AssetCacheEntry:
    media_id: str
    display_name: str
    sha256: str
    created_at: float
    last_used_at: float


class AssetCache:
    def __init__(self, path: Path, *, max_per_project: int = 500) -> None:
        self.path = Path(path)
        self.max_per_project = max(16, int(max_per_project))
        self._lock = threading.RLock()
        self._buckets: dict[str, dict[str, dict[str, Any]]] = {}
        self._load()

    @staticmethod
    def _bucket_key(profile_id: int, project_id: str) -> str:
        return f"{int(profile_id)}:{(project_id or '').strip().lower()}"

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
        except Exception:
            return
        if not isinstance(raw, dict):
            return
        buckets = raw.get("buckets")
        if not isinstance(buckets, dict):
            return
        cleaned: dict[str, dict[str, dict[str, Any]]] = {}
        for bucket_key, entries in buckets.items():
            if not isinstance(bucket_key, str) or not isinstance(entries, dict):
                continue
            valid_entries: dict[str, dict[str, Any]] = {}
            for digest, item in entries.items():
                if not isinstance(digest, str) or not isinstance(item, dict):
                    continue
                media_id = str(item.get("media_id") or "").strip()
                display_name = str(item.get("display_name") or "").strip()
                if not _UUID_RE.fullmatch(media_id) or not display_name:
                    continue
                now = time.time()
                valid_entries[digest.lower()] = {
                    "media_id": media_id,
                    "display_name": display_name,
                    "created_at": float(item.get("created_at") or now),
                    "last_used_at": float(item.get("last_used_at") or now),
                }
            if valid_entries:
                cleaned[bucket_key] = valid_entries
        self._buckets = cleaned

    def _save_locked(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temp = self.path.with_name(f"{self.path.name}.{secrets.token_hex(4)}.tmp")
        payload = {"version": 1, "buckets": self._buckets}
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(self.path)

    def get(self, profile_id: int, project_id: str, sha256: str) -> AssetCacheEntry | None:
        if not enabled() or not project_id or not sha256:
            return None
        key = self._bucket_key(profile_id, project_id)
        digest = sha256.strip().lower()
        with self._lock:
            bucket = self._buckets.get(key)
            if not bucket:
                return None
            item = bucket.get(digest)
            if not item:
                return None
            media_id = str(item.get("media_id") or "").strip()
            display_name = str(item.get("display_name") or "").strip()
            if not _UUID_RE.fullmatch(media_id) or not display_name:
                bucket.pop(digest, None)
                return None
            now = time.time()
            item["last_used_at"] = now
            return AssetCacheEntry(
                media_id=media_id,
                display_name=display_name,
                sha256=digest,
                created_at=float(item.get("created_at") or now),
                last_used_at=now,
            )

    def put(
        self,
        profile_id: int,
        project_id: str,
        sha256: str,
        *,
        media_id: str,
        display_name: str,
    ) -> AssetCacheEntry | None:
        if not project_id or not sha256:
            return None
        clean_id = (media_id or "").strip()
        clean_name = (display_name or "").strip()
        if not _UUID_RE.fullmatch(clean_id) or not clean_name:
            return None
        if clean_id.lower() == project_id.strip().lower():
            return None
        key = self._bucket_key(profile_id, project_id)
        digest = sha256.strip().lower()
        now = time.time()
        with self._lock:
            bucket = self._buckets.setdefault(key, {})
            bucket[digest] = {
                "media_id": clean_id,
                "display_name": clean_name,
                "created_at": now,
                "last_used_at": now,
            }
            if len(bucket) > self.max_per_project:
                overflow = len(bucket) - self.max_per_project
                oldest = sorted(
                    bucket.items(),
                    key=lambda kv: float(kv[1].get("last_used_at") or 0.0),
                )[:overflow]
                for stale_digest, _ in oldest:
                    bucket.pop(stale_digest, None)
            self._save_locked()
            return AssetCacheEntry(
                media_id=clean_id,
                display_name=clean_name,
                sha256=digest,
                created_at=now,
                last_used_at=now,
            )

    def evict(self, profile_id: int, project_id: str, sha256: str) -> bool:
        if not project_id or not sha256:
            return False
        key = self._bucket_key(profile_id, project_id)
        digest = sha256.strip().lower()
        with self._lock:
            bucket = self._buckets.get(key)
            if not bucket or digest not in bucket:
                return False
            bucket.pop(digest, None)
            if not bucket:
                self._buckets.pop(key, None)
            self._save_locked()
            return True

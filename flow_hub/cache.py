"""24-hour Cloud Temporary MP4 Video Cache with singleflight pull, Cloud-direct Google CDN ingest,
bounded single-worker watermark removal, and MP4 atom validation."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import logging
from pathlib import Path
import re
import secrets
import threading
import time
from typing import Any, Callable, Iterable
from urllib.parse import urljoin, urlsplit

import requests

from flow_adapter import watermark_remover

from .store import HubRouteStore

log = logging.getLogger(__name__)

ALLOWED_GOOGLE_MEDIA_HOST_SUFFIXES: tuple[str, ...] = (
    "flow-content.google",
    "googleusercontent.com",
    "googleapis.com",
    "googlevideo.com",
)
_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_MAX_DIRECT_DOWNLOAD_BYTES = 250 * 1024 * 1024  # 250 MiB hard cap
_MAX_GOOGLE_CDN_REDIRECTS = 3


def validate_safe_job_id(job_id: str) -> str:
    clean = str(job_id or "").strip()
    if not clean or ".." in clean or not _SAFE_SLUG_RE.fullmatch(clean):
        raise ValueError(f"Invalid job_id: {job_id!r}")
    return clean


def validate_google_media_url(url: str) -> str:
    """Strict SSRF guard: allow only HTTPS URLs on official Google Flow media CDN domains."""
    clean = str(url or "").strip()
    if not clean:
        raise ValueError("signed_url is required")
    try:
        parts = urlsplit(clean)
    except ValueError as exc:
        raise ValueError(f"Malformed signed_url: {exc}") from exc
    if parts.scheme.lower() != "https":
        raise ValueError("signed_url must use https scheme")
    if parts.username is not None or parts.password is not None:
        raise ValueError("signed_url must not contain userinfo credentials")
    try:
        port = parts.port
    except ValueError as exc:
        raise ValueError(f"Invalid signed_url port: {exc}") from exc
    if port not in (None, 443):
        raise ValueError("signed_url must use default HTTPS port 443")
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host or not any(
        host == suffix or host.endswith("." + suffix)
        for suffix in ALLOWED_GOOGLE_MEDIA_HOST_SUFFIXES
    ):
        raise ValueError(f"Disallowed media host {host!r}; only Google media CDNs are permitted")
    return clean


def _validate_mp4(path: Path) -> None:
    """Verify complete MP4 atom boundaries (`ftyp`, `moov`, `mdat`) without browser dependencies."""
    size = path.stat().st_size
    atoms = set()
    with path.open("rb") as stream:
        offset = 0
        while offset + 8 <= size:
            stream.seek(offset)
            header = stream.read(8)
            length = int.from_bytes(header[:4], "big")
            kind = header[4:8]
            header_size = 8
            if length == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    raise RuntimeError("Incomplete MP4 extended header")
                length = int.from_bytes(extended, "big")
                header_size = 16
            elif length == 0:
                length = size - offset
            if length < header_size or offset + length > size:
                raise RuntimeError("Incomplete MP4 download")
            atoms.add(kind)
            offset += length
    if offset != size or not {b"ftyp", b"moov", b"mdat"}.issubset(atoms):
        raise RuntimeError("Cached media is not a complete MP4")


class VideoCache24h:
    """Stores completed MP4 videos on the Cloud Server SSD for `ttl_seconds` (default 24h)."""

    def __init__(
        self,
        cache_dir: Path,
        store: HubRouteStore,
        *,
        ttl_seconds: int = 86400,
        max_bytes: int = 30 * 1024 * 1024 * 1024,
        remove_watermark: bool = True,
        http_session: Any | None = None,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.cache_dir.mkdir(parents=True, exist_ok=True)
        self.store = store
        self.ttl_seconds = max(1, int(ttl_seconds))
        self.max_bytes = max(1024 * 1024, int(max_bytes))
        self.remove_watermark = bool(remove_watermark)
        self._http = http_session
        self._inflight_guard = threading.Lock()
        self._inflight_locks: dict[str, threading.Lock] = {}
        self._prefetching: set[str] = set()
        self._processing_events: dict[str, threading.Event] = {}
        # Strict single-worker queue (`max_workers=1`) so concurrent video completions
        # across cluster nodes never run multiple FFmpeg processes simultaneously on Cloud.
        self._watermark_executor = ThreadPoolExecutor(
            max_workers=1, thread_name_prefix="hub-watermark"
        )
        self._recover_staged_raw_files()

    def _session(self) -> Any:
        if self._http is not None:
            return self._http
        sess = requests.Session()
        sess.trust_env = False
        return sess

    def _job_lock(self, job_id: str) -> threading.Lock:
        with self._inflight_guard:
            lock = self._inflight_locks.get(job_id)
            if lock is None:
                lock = threading.Lock()
                self._inflight_locks[job_id] = lock
            return lock

    def is_processing(self, job_id: str) -> bool:
        """True while a verified raw download is queued or running in the single-worker watermark queue."""
        with self._inflight_guard:
            evt = self._processing_events.get(job_id)
            return evt is not None and not evt.is_set()

    def wait_if_processing(self, job_id: str, timeout: float = 120.0) -> Path | None:
        """Wait for an in-flight Cloud watermark job (if any) to finish and return the cached Path."""
        with self._inflight_guard:
            evt = self._processing_events.get(job_id)
        if evt is not None:
            evt.wait(max(0.1, float(timeout)))
        return self.get_valid_file(job_id)

    def _recover_staged_raw_files(self) -> None:
        """Resume any verified raw MP4s left on disk if `flow-cloud-hub` restarted mid-watermark."""
        for staged in sorted(self.cache_dir.glob(".*.verified_raw.mp4")):
            stem = staged.name[1 : -len(".verified_raw.mp4")]
            job_id, _, owner_node = stem.partition("__")
            owner_node = owner_node or "cloud"
            try:
                safe_job_id = validate_safe_job_id(job_id)
            except ValueError:
                staged.unlink(missing_ok=True)
                continue
            if self.get_valid_file(safe_job_id) is not None:
                staged.unlink(missing_ok=True)
                continue
            try:
                _validate_mp4(staged)
            except Exception:
                staged.unlink(missing_ok=True)
                continue
            done_evt = threading.Event()
            with self._inflight_guard:
                if safe_job_id in self._processing_events:
                    continue
                self._processing_events[safe_job_id] = done_evt
            log.info("hub.cache.recover_staged_raw job_id=%s owner_node=%s", safe_job_id, owner_node)
            self._watermark_executor.submit(
                self._finalize_verified_raw,
                safe_job_id,
                owner_node,
                staged,
                done_evt,
            )

    def get_valid_file(self, job_id: str) -> Path | None:
        """Return local cached MP4 Path if present and within 24h TTL; evict if expired."""
        entry = self.store.get_cache_entry(job_id)
        if entry is None:
            return None
        path = Path(str(entry["file_path"]))
        if float(entry["expires_at"]) <= time.time():
            path.unlink(missing_ok=True)
            self.store.delete_cache_entry(job_id)
            return None
        if not path.is_file():
            self.store.delete_cache_entry(job_id)
            return None
        return path

    def _publish_final_entry(
        self,
        *,
        job_id: str,
        owner_node_id: str,
        source_path: Path,
    ) -> Path:
        final_path = self.cache_dir / f"{job_id}.mp4"
        _validate_mp4(source_path)
        source_path.replace(final_path)
        size_bytes = final_path.stat().st_size
        self.store.upsert_cache_entry(
            job_id=job_id,
            owner_node_id=owner_node_id,
            file_path=final_path,
            size_bytes=size_bytes,
            ttl_seconds=self.ttl_seconds,
        )
        return final_path

    def _finalize_verified_raw(
        self,
        job_id: str,
        owner_node_id: str,
        verified_raw: Path,
        done_evt: threading.Event,
    ) -> None:
        clean_tmp = self.cache_dir / f".{job_id}.{secrets.token_hex(4)}.clean.mp4"
        t0 = time.monotonic()
        wm_removed = False
        try:
            if not verified_raw.is_file():
                return
            try:
                res = watermark_remover.remove_visible_watermark(verified_raw, clean_tmp)
                _validate_mp4(clean_tmp)
                wm_removed = bool(res.removed)
                final_path = self._publish_final_entry(
                    job_id=job_id,
                    owner_node_id=owner_node_id,
                    source_path=clean_tmp,
                )
                verified_raw.unlink(missing_ok=True)
                log.info(
                    "hub.cache.direct_published job_id=%s owner_node=%s bytes=%s "
                    "watermark_detected=%s watermark_removed=%s score=%.4f wm_s=%.2f",
                    job_id,
                    owner_node_id,
                    final_path.stat().st_size,
                    res.detected,
                    wm_removed,
                    res.score,
                    time.monotonic() - t0,
                )
            except Exception as exc:
                clean_tmp.unlink(missing_ok=True)
                log.warning(
                    "hub.cache.watermark_fallback_raw job_id=%s owner_node=%s error=%s",
                    job_id,
                    owner_node_id,
                    str(exc)[:240],
                )
                if verified_raw.is_file():
                    final_path = self._publish_final_entry(
                        job_id=job_id,
                        owner_node_id=owner_node_id,
                        source_path=verified_raw,
                    )
                    log.info(
                        "hub.cache.direct_published_raw_fallback job_id=%s owner_node=%s bytes=%s",
                        job_id,
                        owner_node_id,
                        final_path.stat().st_size,
                    )
            self.cleanup_expired()
        except Exception:
            log.exception("hub.cache.finalize_verified_raw_failed job_id=%s", job_id)
        finally:
            clean_tmp.unlink(missing_ok=True)
            verified_raw.unlink(missing_ok=True)
            with self._inflight_guard:
                self._processing_events.pop(job_id, None)
            done_evt.set()

    def _download_verified_google_mp4(
        self,
        url: str,
        destination: Path,
        *,
        expected_bytes: int | None = None,
        headers: dict[str, str] | None = None,
    ) -> int:
        sess = self._session()
        req_headers: dict[str, str] = {}
        for k, v in (headers or {}).items():
            if k.lower() in {"user-agent", "cookie", "referer"} and isinstance(v, str) and v.strip():
                req_headers[k] = v.strip()

        current_url = validate_google_media_url(url)
        resp = None
        for _ in range(_MAX_GOOGLE_CDN_REDIRECTS + 1):
            resp = sess.get(
                current_url,
                headers=req_headers or None,
                stream=True,
                allow_redirects=False,
                timeout=(8.0, 60.0),
            )
            if resp.status_code in {301, 302, 303, 307, 308}:
                loc = resp.headers.get("Location") or ""
                resp.close()
                if not loc:
                    raise RuntimeError(f"Google media CDN returned HTTP {resp.status_code} without Location")
                current_url = validate_google_media_url(urljoin(current_url, loc))
                continue
            break
        else:
            if resp is not None:
                resp.close()
            raise RuntimeError("Google media CDN exceeded maximum redirect hops")

        assert resp is not None
        try:
            if resp.status_code != 200:
                raise RuntimeError(f"Google media CDN returned HTTP {resp.status_code}")
            total_written = 0
            with destination.open("wb") as fh:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if not chunk:
                        continue
                    total_written += len(chunk)
                    if total_written > _MAX_DIRECT_DOWNLOAD_BYTES:
                        raise RuntimeError(
                            f"Direct download exceeded {_MAX_DIRECT_DOWNLOAD_BYTES} byte limit"
                        )
                    fh.write(chunk)
            if total_written == 0:
                raise RuntimeError("Google media CDN returned an empty body")
            if expected_bytes is not None and int(expected_bytes) > 0 and total_written != int(expected_bytes):
                raise RuntimeError(
                    f"Size mismatch: downloaded {total_written} bytes, expected {int(expected_bytes)} bytes"
                )
            _validate_mp4(destination)
            return total_written
        finally:
            resp.close()

    def ingest_from_signed_url(
        self,
        job_id: str,
        *,
        owner_node_id: str,
        signed_url: str,
        expected_bytes: int | None = None,
        headers: dict[str, str] | None = None,
        remove_watermark: bool | None = None,
        sync_watermark: bool = False,
    ) -> dict[str, Any]:
        """Pull verified original MP4 directly from Google Flow CDN onto Cloud SSD, then queue
        bounded single-worker watermark removal (`max_workers=1`)."""
        safe_job_id = validate_safe_job_id(job_id)
        clean_url = validate_google_media_url(signed_url)
        raw_owner = str(owner_node_id or "cloud").strip().lower() or "cloud"
        safe_owner = re.sub(r"[^a-z0-9._-]+", "-", raw_owner).strip("-") or "cloud"

        hit = self.get_valid_file(safe_job_id)
        if hit is not None:
            return {
                "ok": True,
                "job_id": safe_job_id,
                "already_cached": True,
                "bytes": hit.stat().st_size,
                "download_ms": 0,
                "queued_watermark": False,
            }
        if self.is_processing(safe_job_id):
            if sync_watermark:
                waited = self.wait_if_processing(safe_job_id, timeout=120.0)
                return {
                    "ok": waited is not None,
                    "job_id": safe_job_id,
                    "already_processing": True,
                    "bytes": waited.stat().st_size if waited is not None else 0,
                    "download_ms": 0,
                    "queued_watermark": False,
                }
            return {
                "ok": True,
                "job_id": safe_job_id,
                "already_processing": True,
                "download_ms": 0,
                "queued_watermark": True,
            }

        done_evt: threading.Event | None = None
        lock = self._job_lock(safe_job_id)
        with lock:
            hit = self.get_valid_file(safe_job_id)
            if hit is not None:
                return {
                    "ok": True,
                    "job_id": safe_job_id,
                    "already_cached": True,
                    "bytes": hit.stat().st_size,
                    "download_ms": 0,
                    "queued_watermark": False,
                }
            if self.is_processing(safe_job_id):
                done_evt = self._processing_events.get(safe_job_id)
                dl_ms = 0
                raw_bytes = 0
            else:
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                raw_tmp = self.cache_dir / f".{safe_job_id}.{secrets.token_hex(4)}.raw.part"
                verified_raw = self.cache_dir / f".{safe_job_id}__{safe_owner}.verified_raw.mp4"
                t_dl = time.monotonic()
                try:
                    raw_bytes = self._download_verified_google_mp4(
                        clean_url,
                        raw_tmp,
                        expected_bytes=expected_bytes,
                        headers=headers,
                    )
                    dl_ms = int(round((time.monotonic() - t_dl) * 1000))
                    raw_tmp.replace(verified_raw)
                finally:
                    raw_tmp.unlink(missing_ok=True)

                want_wm = (
                    self.remove_watermark if remove_watermark is None else bool(remove_watermark)
                ) and watermark_remover.enabled(True)
                if not want_wm:
                    final_path = self._publish_final_entry(
                        job_id=safe_job_id,
                        owner_node_id=safe_owner,
                        source_path=verified_raw,
                    )
                    size_bytes = final_path.stat().st_size
                    log.info(
                        "hub.cache.direct_stored_no_wm job_id=%s owner_node=%s bytes=%s dl_ms=%s",
                        safe_job_id,
                        safe_owner,
                        size_bytes,
                        dl_ms,
                    )
                    self.cleanup_expired()
                    return {
                        "ok": True,
                        "job_id": safe_job_id,
                        "bytes": size_bytes,
                        "raw_bytes": raw_bytes,
                        "download_ms": dl_ms,
                        "queued_watermark": False,
                        "watermark_removed": False,
                    }

                done_evt = threading.Event()
                with self._inflight_guard:
                    self._processing_events[safe_job_id] = done_evt
                log.info(
                    "hub.cache.direct_downloaded_queued_wm job_id=%s owner_node=%s raw_bytes=%s dl_ms=%s",
                    safe_job_id,
                    safe_owner,
                    raw_bytes,
                    dl_ms,
                )
                self._watermark_executor.submit(
                    self._finalize_verified_raw,
                    safe_job_id,
                    safe_owner,
                    verified_raw,
                    done_evt,
                )

        if sync_watermark and done_evt is not None:
            done_evt.wait(120.0)
            final = self.get_valid_file(safe_job_id)
            if final is None:
                raise RuntimeError(f"Watermark finalization did not produce cached MP4 for {safe_job_id}")
            return {
                "ok": True,
                "job_id": safe_job_id,
                "bytes": final.stat().st_size,
                "raw_bytes": raw_bytes,
                "download_ms": dl_ms,
                "queued_watermark": False,
            }

        return {
            "ok": True,
            "job_id": safe_job_id,
            "raw_bytes": raw_bytes,
            "download_ms": dl_ms,
            "queued_watermark": True,
        }

    def fetch_and_cache(
        self,
        job_id: str,
        *,
        owner_node_id: str,
        stream_chunks_fn: Callable[[], Iterable[bytes]],
    ) -> Path:
        """Singleflight pull from `owner_node_id`, verify MP4 atoms, and publish to 24h cache."""
        hit = self.get_valid_file(job_id)
        if hit is not None:
            return hit
        waited = self.wait_if_processing(job_id, timeout=120.0)
        if waited is not None:
            return waited

        lock = self._job_lock(job_id)
        with lock:
            hit = self.get_valid_file(job_id)
            if hit is not None:
                return hit
            waited = self.wait_if_processing(job_id, timeout=120.0)
            if waited is not None:
                return waited

            self.cache_dir.mkdir(parents=True, exist_ok=True)
            tmp_path = self.cache_dir / f".{job_id}.{secrets.token_hex(4)}.part"
            final_path = self.cache_dir / f"{job_id}.mp4"
            try:
                total_written = 0
                with tmp_path.open("wb") as f:
                    for chunk in stream_chunks_fn():
                        if chunk:
                            f.write(chunk)
                            total_written += len(chunk)
                if total_written == 0:
                    raise RuntimeError(f"Upstream node {owner_node_id} returned empty video stream")
                _validate_mp4(tmp_path)
                tmp_path.replace(final_path)
                size_bytes = final_path.stat().st_size
                self.store.upsert_cache_entry(
                    job_id=job_id,
                    owner_node_id=owner_node_id,
                    file_path=final_path,
                    size_bytes=size_bytes,
                    ttl_seconds=self.ttl_seconds,
                )
                log.info(
                    "hub.cache.stored job_id=%s owner_node=%s bytes=%s ttl_s=%s",
                    job_id,
                    owner_node_id,
                    size_bytes,
                    self.ttl_seconds,
                )
            finally:
                tmp_path.unlink(missing_ok=True)

        self.cleanup_expired()
        return final_path

    def prefetch_in_background(
        self,
        job_id: str,
        *,
        owner_node_id: str,
        stream_chunks_fn: Callable[[], Iterable[bytes]],
    ) -> None:
        if self.get_valid_file(job_id) is not None or self.is_processing(job_id):
            return
        with self._inflight_guard:
            if job_id in self._prefetching or job_id in self._processing_events:
                return
            self._prefetching.add(job_id)

        def _worker() -> None:
            try:
                self.fetch_and_cache(
                    job_id,
                    owner_node_id=owner_node_id,
                    stream_chunks_fn=stream_chunks_fn,
                )
            except Exception as exc:
                log.warning(
                    "hub.cache.prefetch_failed job_id=%s owner_node=%s error=%s",
                    job_id,
                    owner_node_id,
                    str(exc)[:200],
                )
            finally:
                with self._inflight_guard:
                    self._prefetching.discard(job_id)

        threading.Thread(target=_worker, daemon=True, name=f"hub-prefetch-{job_id[:16]}").start()

    def cleanup_expired(self) -> dict[str, int]:
        """Remove cached files older than `ttl_seconds` (24h) or exceeding `max_bytes` (LRU)."""
        now = time.time()
        entries = self.store.list_cache_entries()
        expired_removed = 0
        lru_removed = 0
        survivors: list[dict] = []

        def _safe_unlink(p: Path) -> None:
            try:
                p.unlink(missing_ok=True)
            except PermissionError:
                import gc

                gc.collect()
                try:
                    p.unlink(missing_ok=True)
                except OSError:
                    pass
            except OSError:
                pass

        for entry in entries:
            jid = str(entry["job_id"])
            path = Path(str(entry["file_path"]))
            if float(entry["expires_at"]) <= now or not path.is_file():
                _safe_unlink(path)
                self.store.delete_cache_entry(jid)
                expired_removed += 1
            else:
                survivors.append(entry)

        total_bytes = sum(int(e["size_bytes"]) for e in survivors)
        for entry in survivors:
            if total_bytes <= self.max_bytes:
                break
            jid = str(entry["job_id"])
            path = Path(str(entry["file_path"]))
            _safe_unlink(path)
            self.store.delete_cache_entry(jid)
            total_bytes -= int(entry["size_bytes"])
            lru_removed += 1

        return {"expired_removed": expired_removed, "lru_removed": lru_removed}

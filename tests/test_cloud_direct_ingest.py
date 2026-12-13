from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path
import threading
import time
from typing import Any

import pytest

from flow_adapter import watermark_remover
from flow_adapter.download_recovery import (
    is_direct_google_cdn_url,
    resolve_signed_url_and_cloud_ingest,
)
from flow_hub.app import create_hub_app
from flow_hub.cache import VideoCache24h, validate_google_media_url, validate_safe_job_id
from flow_hub.config import HubConfig, NodeTarget, RegisteredAccount
from flow_hub.store import HubRouteStore


def _build_valid_mp4(payload: bytes = b"hello-flow-video-payload") -> bytes:
    def _box(kind: bytes, body: bytes) -> bytes:
        return (len(body) + 8).to_bytes(4, "big") + kind + body

    return (
        _box(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41")
        + _box(b"moov", b"mvhd" + b"\x00" * 24)
        + _box(b"mdat", payload)
    )


class _FakeHttpResponse:
    def __init__(self, status_code: int, body: bytes, headers: dict[str, str] | None = None) -> None:
        self.status_code = status_code
        self._body = body
        self.headers = headers or {"Content-Type": "video/mp4"}
        self.closed = False

    def iter_content(self, chunk_size: int = 65536):
        for offset in range(0, len(self._body), chunk_size):
            yield self._body[offset : offset + chunk_size]

    def close(self) -> None:
        self.closed = True


class _FakeHttpSession:
    def __init__(self, routes: dict[str, _FakeHttpResponse | Exception]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    def get(self, url: str, **kwargs: Any) -> _FakeHttpResponse:
        self.calls.append(url)
        item = self.routes.get(url)
        if item is None:
            return _FakeHttpResponse(404, b"not found")
        if isinstance(item, Exception):
            raise item
        return item


class _StubNodeTransport:
    def __init__(self) -> None:
        self.stream_calls = 0
        self.node_status: dict[str, dict[str, Any]] = {}

    def sync_node(self, node: NodeTarget, switches: dict[int, bool]) -> dict[str, Any]:
        return {
            "node_id": node.node_id,
            "profiles": [
                {
                    "profile_id": 18,
                    "schedulable": True,
                    "project_id": True,
                    "dispatch_score_s": 0.0,
                    "busy": False,
                    "pending_count": 0,
                    "in_cooldown": False,
                    "quota_remaining": 1000,
                }
            ],
        }

    def submit_job(
        self,
        node: NodeTarget,
        *,
        job_id: str,
        profile_id: int,
        normalized_request: dict[str, Any],
        disable_local_reassign: bool = False,
    ) -> dict[str, Any]:
        return {"id": job_id, "node_id": node.node_id, "profile_id": profile_id, "status": "pending"}

    def poll_job(self, node: NodeTarget, job_id: str) -> tuple[int, dict[str, Any]]:
        data = self.node_status.get(job_id)
        if data is None:
            return 404, {}
        return 200, data

    def stream_video(self, node: NodeTarget, job_id: str):
        self.stream_calls += 1
        yield _build_valid_mp4(b"legacy-frp-pull")


def test_ssrf_and_google_media_host_validation() -> None:
    ok_url = "https://flow-content.google/video/11111111-2222-3333-4444-555555555555?sig=abc"
    assert validate_google_media_url(ok_url) == ok_url
    assert is_direct_google_cdn_url(ok_url) is True
    assert is_direct_google_cdn_url("https://lh3.googleusercontent.com/abc") is True
    assert is_direct_google_cdn_url("https://rr2---sn-abc.googlevideo.com/videoplayback") is True
    assert is_direct_google_cdn_url("https://flow.google.com/asb/preview/123") is False

    for bad in [
        "",
        "http://flow-content.google/video/123",
        "https://evil.example.com/flow-content.google/video.mp4",
        "https://127.0.0.1/video.mp4",
        "https://admin:pass@flow-content.google/video/123",
        "https://flow-content.google:8443/video/123",
        "https://flow.google.com/asb/123",
    ]:
        with pytest.raises(ValueError):
            validate_google_media_url(bad)

    assert validate_safe_job_id("flow-mac-abcdef123456") == "flow-mac-abcdef123456"
    for bad_id in ["", "../etc/passwd", "flow/../../x", "a b"]:
        with pytest.raises(ValueError):
            validate_safe_job_id(bad_id)


def test_cloud_direct_ingest_holds_status_during_single_queue_watermark(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_mp4 = _build_valid_mp4(b"raw-with-sparkle-watermark-12345")
    clean_mp4 = _build_valid_mp4(b"clean-dewatermarked-video")
    signed_url = "https://flow-content.google/video/wf-123?token=xyz"

    wm_started = threading.Event()
    wm_release = threading.Event()

    def _fake_remove_watermark(src: Path, dst: Path):
        wm_started.set()
        wm_release.wait(timeout=5.0)
        dst.write_bytes(clean_mp4)
        return watermark_remover.WatermarkResult(
            detected=True,
            removed=True,
            score=0.97,
            x0=100,
            y0=100,
            size=96,
            frames=96,
            elapsed_ms=25,
        )

    monkeypatch.setattr(watermark_remover, "enabled", lambda configured=True: bool(configured))
    monkeypatch.setattr(watermark_remover, "remove_visible_watermark", _fake_remove_watermark)

    transport = _StubNodeTransport()
    cfg = HubConfig(
        host="127.0.0.1",
        port=18100,
        cluster_secret="cluster-secret-xyz",
        nodes=(NodeTarget(node_id="mac", base_url="http://127.0.0.1:28111"),),
        accounts=(RegisteredAccount(node_id="mac", profile_id=18, token="tok-18", name="Mac 18"),),
        universal_keys=("sk-client-test",),
        db_path=tmp_path / "hub.sqlite3",
        cache_dir=tmp_path / "cache",
        remove_watermark=True,
    )
    app = create_hub_app(cfg, transport=transport, start_background=False)
    coord = app.extensions["flow_hub_coordinator"]
    coord.cache._http = _FakeHttpSession({signed_url: _FakeHttpResponse(200, raw_mp4)})
    client = app.test_client()

    # Downstream API key CANNOT access cluster ingest endpoint (must require X-Cluster-Secret)
    unauth = client.post(
        "/v1/cluster/cache/ingest",
        headers={"Authorization": "Bearer sk-client-test"},
        json={"job_id": "flow-mac-111", "signed_url": signed_url},
    )
    assert unauth.status_code == 401

    # Submit job so HubRouteStore tracks it on `mac`
    sub = client.post(
        "/v1/videos",
        headers={"Authorization": "Bearer sk-client-test"},
        json={"model": "veo-3.1-fast-generate-preview", "prompt": "ocean waves", "seconds": 4},
    )
    assert sub.status_code == 202
    job_id = sub.get_json()["id"]

    # Size mismatch is rejected with 502 so node can fall back locally
    coord.cache._http = _FakeHttpSession({signed_url: _FakeHttpResponse(200, raw_mp4)})
    mismatch = client.post(
        "/v1/cluster/cache/ingest",
        headers={"X-Cluster-Secret": "cluster-secret-xyz"},
        json={
            "job_id": job_id,
            "node_id": "mac",
            "signed_url": signed_url,
            "expected_bytes": len(raw_mp4) + 999,
        },
    )
    assert mismatch.status_code == 502

    # Valid signed URL ingest returns 200 immediately while watermark removal runs in background queue
    coord.cache._http = _FakeHttpSession({signed_url: _FakeHttpResponse(200, raw_mp4)})
    ing = client.post(
        "/v1/cluster/cache/ingest",
        headers={"X-Cluster-Secret": "cluster-secret-xyz"},
        json={
            "job_id": job_id,
            "node_id": "mac",
            "signed_url": signed_url,
            "expected_bytes": len(raw_mp4),
        },
    )
    assert ing.status_code == 200
    ing_json = ing.get_json()
    assert ing_json["ok"] is True
    assert ing_json["raw_bytes"] == len(raw_mp4)
    assert ing_json["queued_watermark"] is True
    assert wm_started.wait(timeout=3.0)

    # Node immediately marks its local job done (`cloud_cached=True`, no local file) and releases browser!
    transport.node_status[job_id] = {
        "id": job_id,
        "node_id": "mac",
        "profile_id": 18,
        "status": "done",
        "progress": 100,
        "submitted": True,
        "generation_completed": True,
        "cloud_cached": True,
        "video_ready": True,
        "duration": 4,
        "public": {
            "id": job_id,
            "request_id": job_id,
            "status": "done",
            "progress": 100,
            "created_at": int(time.time()),
            "video": {"url": f"http://127.0.0.1:28111/v1/videos/{job_id}/content", "duration": 4},
        },
    }

    # While Cloud FFmpeg watermark queue is still active, Hub holds status at in_progress (98%)
    poll_mid = client.get(
        f"/v1/videos/{job_id}",
        headers={"Authorization": "Bearer sk-client-test"},
    )
    assert poll_mid.status_code == 200
    assert poll_mid.get_json()["status"] == "in_progress"
    assert poll_mid.get_json()["progress"] == 98

    # Release watermark worker and confirm completion + instant HIT with ZERO frp node pulls
    wm_release.set()
    cached_path = coord.cache.wait_if_processing(job_id, timeout=3.0)
    assert cached_path is not None and cached_path.read_bytes() == clean_mp4

    poll_done = client.get(
        f"/v1/videos/{job_id}",
        headers={"Authorization": "Bearer sk-client-test"},
    )
    assert poll_done.status_code == 200
    assert poll_done.get_json()["status"] == "completed"

    dl = client.get(
        f"/v1/videos/{job_id}/content",
        headers={"Authorization": "Bearer sk-client-test"},
    )
    assert dl.status_code == 200
    assert dl.headers.get("X-Flow-Cache") == "HIT"
    assert dl.data == clean_mp4
    assert transport.stream_calls == 0


def test_cloud_watermark_queue_strictly_serializes_concurrent_jobs(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    raw_mp4 = _build_valid_mp4(b"concurrent-raw-clip")
    clean_mp4 = _build_valid_mp4(b"concurrent-clean-clip")

    lock = threading.Lock()
    active = 0
    max_active = 0

    def _serialized_wm(src: Path, dst: Path):
        nonlocal active, max_active
        with lock:
            active += 1
            max_active = max(max_active, active)
        try:
            time.sleep(0.06)
            dst.write_bytes(clean_mp4)
            return watermark_remover.WatermarkResult(
                detected=True, removed=True, score=0.95, x0=10, y0=10, size=96, frames=24, elapsed_ms=60
            )
        finally:
            with lock:
                active -= 1

    monkeypatch.setattr(watermark_remover, "enabled", lambda configured=True: True)
    monkeypatch.setattr(watermark_remover, "remove_visible_watermark", _serialized_wm)

    routes = {
        f"https://flow-content.google/video/wf-{i}": _FakeHttpResponse(200, raw_mp4)
        for i in range(4)
    }
    store = HubRouteStore(tmp_path / "hub.sqlite3")
    cache = VideoCache24h(
        tmp_path / "cache",
        store,
        remove_watermark=True,
        http_session=_FakeHttpSession(routes),
    )

    for i in range(4):
        res = cache.ingest_from_signed_url(
            f"flow-mac-job-{i}",
            owner_node_id="mac",
            signed_url=f"https://flow-content.google/video/wf-{i}",
            expected_bytes=len(raw_mp4),
        )
        assert res["ok"] is True

    for i in range(4):
        p = cache.wait_if_processing(f"flow-mac-job-{i}", timeout=5.0)
        assert p is not None and p.read_bytes() == clean_mp4

    assert max_active == 1


def test_node_signed_url_handoff_and_seamless_fallback_reuse(monkeypatch: pytest.MonkeyPatch) -> None:
    from gflow_cli.api.transports import migrated_recover

    resolved_cdn_url = "https://flow-content.google/video/wf-fallback?sig=1"
    await_calls = 0

    async def _fake_await_signed_record(page: Any, *, media_id: str, project_id: str, wait_s: float):
        nonlocal await_calls
        await_calls += 1
        return {"url": resolved_cdn_url, "size": 10393012, "workflow_id": "wf-fallback"}

    monkeypatch.setattr(migrated_recover, "_await_signed_record", _fake_await_signed_record)

    @dataclass
    class _DummyContext:
        closed_tabs: int = 0

        async def new_page(self):
            ctx = self

            class _Tab:
                async def close(self):
                    ctx.closed_tabs += 1

            return _Tab()

    @dataclass
    class _DummyPage:
        context: _DummyContext

    page = _DummyPage(context=_DummyContext())

    # Case 1: Cloud Hub returns failure -> returns (False, None, resolved_cdn_url, 10393012) cleanly without raising!
    ok1, meta1, url1, sz1 = asyncio.run(
        resolve_signed_url_and_cloud_ingest(
            page,
            project_id="proj-1",
            media_id="media-1",
            initial_url="https://flow.google.com/asb/preview/123",
            initial_size_bytes=None,
            cloud_ingest_fn=lambda u, s: (_ for _ in ()).throw(RuntimeError("Cloud Hub 502")),
        )
    )
    assert ok1 is False
    assert meta1 is None
    assert url1 == resolved_cdn_url
    assert sz1 == 10393012
    assert await_calls == 1
    assert page.context.closed_tabs == 1

    # Case 2: Already has direct flow-content.google URL -> zero extra tab opened and immediate Cloud handoff!
    ok2, meta2, url2, sz2 = asyncio.run(
        resolve_signed_url_and_cloud_ingest(
            page,
            project_id="proj-1",
            media_id="media-2",
            initial_url=resolved_cdn_url,
            initial_size_bytes=10393012,
            cloud_ingest_fn=lambda u, s: {"ok": True, "raw_bytes": s, "download_ms": 1200, "queued_watermark": True},
        )
    )
    assert ok2 is True
    assert meta2 is not None and meta2["download_ms"] == 1200
    assert url2 == resolved_cdn_url
    assert sz2 == 10393012
    assert await_calls == 1  # did not open another /edit/<media_id> tab!

from __future__ import annotations

import json
from pathlib import Path
import struct
import time
from typing import Any, Iterable

import pytest

from flow_adapter.app import create_app, should_init_local_sub2api_db
from flow_adapter.cluster_store import (
    ClusterAssetCache,
    ClusterCoordinator,
    ClusterDB,
    ClusterJobStore,
    ClusterPacing,
)
from flow_adapter.config import Account, Config
from flow_adapter.pacing import PacingPolicy
from flow_adapter.platform_keys import move_to_end_shortcut, select_all_shortcut
from flow_hub.app import create_hub_app
from flow_hub.config import HubConfig, NodeTarget, RegisteredAccount


def _make_valid_mp4(payload: bytes = b"flow-video-stream-bytes" * 32) -> bytes:
    """Build a minimal structurally valid MP4 with ftyp, moov, and mdat atoms."""
    def atom(kind: bytes, body: bytes) -> bytes:
        return struct.pack(">I", 8 + len(body)) + kind + body

    return atom(b"ftyp", b"isom\x00\x00\x02\x00isomiso2mp41") + atom(b"moov", b"\x00" * 32) + atom(b"mdat", payload)


def test_platform_keys_macos_vs_windows():
    assert select_all_shortcut("darwin") == "Meta+a"
    assert move_to_end_shortcut("darwin") == "Meta+ArrowDown"
    assert select_all_shortcut("win32") == "Control+a"
    assert move_to_end_shortcut("win32") == "Control+End"
    assert select_all_shortcut("linux") == "Control+a"
    assert move_to_end_shortcut("linux") == "Control+End"


def test_standalone_and_cluster_skip_local_sub2api_db_init(tmp_path):
    standalone_cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(20, "tok-20", "Flow 20", sub2api_account_id=None),),
        poll_timeout_seconds=60,
        submission_timeout_seconds=30,
    )
    assert should_init_local_sub2api_db(standalone_cfg, env_path=tmp_path / "missing.env") is False

    cluster_cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(20, "tok-20", "Flow 20", sub2api_account_id=1),),
        poll_timeout_seconds=60,
        submission_timeout_seconds=30,
        cluster_secret="sec-123",
    )
    env_file = tmp_path / "sub2api.env"
    env_file.write_text("ADMIN_EMAIL=a@b.c\nADMIN_PASSWORD=secret", encoding="utf-8")
    assert should_init_local_sub2api_db(cluster_cfg, env_path=env_file) is False
    assert should_init_local_sub2api_db(
        Config(
            host="127.0.0.1",
            port=18110,
            ixbrowser_api="http://127.0.0.1:53200",
            accounts=(Account(20, "tok-20", "Flow 20", sub2api_account_id=1),),
            poll_timeout_seconds=60,
            submission_timeout_seconds=30,
        ),
        env_path=env_file,
    ) is True


def test_lan_cluster_db_node_isolation_project_mutex_and_shared_cache(tmp_path):
    dsn = f"sqlite:///{tmp_path / 'lan_cluster.sqlite3'}"
    db = ClusterDB(dsn)
    db.ensure_schema()

    # 1. Node-scoped startup crash recovery: restarting Mac MUST NOT kill Windows' running job!
    win_store = ClusterJobStore(tmp_path / "win-data", db=db, node_id="win")
    mac_store = ClusterJobStore(tmp_path / "mac-data", db=db, node_id="mac")

    win_job = win_store.create(1, {"prompt": "win video", "duration": 8})
    win_job.status = "generating"
    win_job.progress = 45
    win_job.submitted.set()
    win_store.save(win_job)

    mac_job = mac_store.create(20, {"prompt": "mac video", "duration": 6})
    mac_job.status = "generating"
    mac_job.progress = 30
    mac_store.save(mac_job)

    # Simulate Mac process restart
    mac_restarted = ClusterJobStore(tmp_path / "mac-data", db=db, node_id="mac")
    assert mac_restarted.get(mac_job.id).status == "failed"
    assert mac_restarted.get(mac_job.id).error_category == "interrupted"

    # Windows' in-flight job remains "generating" in both DB and cross-node read!
    cross_view = mac_restarted.get(win_job.id)
    assert cross_view is not None
    assert cross_view.status == "generating"
    assert cross_view.progress == 45

    # 2. Cross-machine Flow project_id conflict lock
    coord_mac = ClusterCoordinator(db, node_id="mac", host="192.168.1.6", port=18110)
    coord_win = ClusterCoordinator(db, node_id="win", host="192.168.1.8", port=18110)
    coord_mac.heartbeat(accounts_count=1)
    coord_win.heartbeat(accounts_count=1)

    assert coord_mac.claim_project(20, "11111111-2222-3333-4444-555555555555", schedulable=True) is None
    conflict = coord_win.claim_project(1, "11111111-2222-3333-4444-555555555555", schedulable=True)
    assert conflict == "mac"

    # Once Mac disables that profile, Windows can claim it cleanly
    assert coord_mac.claim_project(20, "11111111-2222-3333-4444-555555555555", schedulable=False) is None
    assert coord_win.claim_project(1, "11111111-2222-3333-4444-555555555555", schedulable=True) is None

    # 3. Shared SHA-256 asset cache across Mac and Windows
    mac_cache = ClusterAssetCache(tmp_path / "mac-assets.json", db=db)
    win_cache = ClusterAssetCache(tmp_path / "win-assets.json", db=db)
    proj_uuid = "aaaaaaaa-bbbb-cccc-dddd-eeeeeeeeeeee"
    media_uuid = "99999999-8888-7777-6666-555555555555"
    sha = "ab" * 32

    mac_cache.put(20, proj_uuid, sha, media_id=media_uuid, display_name="hero-1234abcd.png")
    hit_on_win = win_cache.get(1, proj_uuid, sha)
    assert hit_on_win is not None
    assert hit_on_win.media_id == media_uuid
    assert hit_on_win.display_name == "hero-1234abcd.png"

    assert win_cache.evict(1, proj_uuid, sha) is True
    assert mac_cache.get(20, proj_uuid, sha) is None

    # 4. Shared Pacing across nodes for same project_id
    policy = PacingPolicy(hourly_limit=6, daily_limit=60, warmup_hourly_limit=2, warmup_successes=5)
    mac_pacing = ClusterPacing(
        tmp_path / "mac-pacing.json",
        db=db,
        node_id="mac",
        profile_projects={20: proj_uuid},
        policy=policy,
    )
    win_pacing = ClusterPacing(
        tmp_path / "win-pacing.json",
        db=db,
        node_id="win",
        profile_projects={1: proj_uuid},
        policy=policy,
    )
    mac_pacing.record_attempt(20)
    mac_pacing.record_attempt(20)
    assert win_pacing.wait_seconds(1) > 3000.0


class _InProcessNodeTransport:
    """Routes Cloud Hub internal HTTP calls directly to in-process Mac & Windows Flask test clients."""

    def __init__(self, clients: dict[str, Any], secret: str) -> None:
        self.clients = clients
        self.secret = secret
        self.offline_nodes: set[str] = set()

    def _hdr(self) -> dict[str, str]:
        return {"X-Cluster-Secret": self.secret}

    def sync_node(self, node: NodeTarget, switches: dict[int, bool]) -> dict[str, Any]:
        if node.node_id in self.offline_nodes:
            raise ConnectionError(f"{node.node_id} tunnel offline")
        resp = self.clients[node.node_id].post(
            "/internal/node/sync", json={"switches": switches}, headers=self._hdr()
        )
        assert resp.status_code == 200
        return resp.get_json()

    def submit_job(
        self,
        node: NodeTarget,
        *,
        job_id: str,
        profile_id: int | None,
        normalized_request: dict[str, Any],
        disable_local_reassign: bool = False,
    ) -> dict[str, Any]:
        if node.node_id in self.offline_nodes:
            raise ConnectionError(f"{node.node_id} tunnel offline")
        resp = self.clients[node.node_id].post(
            "/internal/jobs/submit",
            json={
                "job_id": job_id,
                "profile_id": profile_id,
                "request": normalized_request,
                "disable_local_reassign": disable_local_reassign,
            },
            headers=self._hdr(),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"submit failed {resp.status_code}")
        return resp.get_json()

    def poll_job(self, node: NodeTarget, job_id: str) -> tuple[int, dict[str, Any]]:
        if node.node_id in self.offline_nodes:
            raise ConnectionError(f"{node.node_id} tunnel offline")
        resp = self.clients[node.node_id].get(f"/internal/jobs/{job_id}", headers=self._hdr())
        return resp.status_code, (resp.get_json() or {})

    def stream_video(self, node: NodeTarget, job_id: str) -> Iterable[bytes]:
        if node.node_id in self.offline_nodes:
            raise ConnectionError(f"{node.node_id} tunnel offline")
        resp = self.clients[node.node_id].get(f"/internal/jobs/{job_id}/content", headers=self._hdr())
        if resp.status_code != 200:
            raise RuntimeError(f"content HTTP {resp.status_code}")
        data = resp.data
        return [data[:64], data[64:]]


def _build_dual_node_cluster(tmp_path: Path, monkeypatch, *, cache_ttl_s: int = 86400):
    secret = "cluster-shared-secret-xyz"
    dsn = f"sqlite:///{tmp_path / 'shared_lan.sqlite3'}"

    mac_data = tmp_path / "mac-node-data"
    win_data = tmp_path / "win-node-data"

    mac_cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(
            Account(20, "mac-tok-20", "[MAC] Flow 20", sub2api_account_id=101, project_id="proj-mac-20"),
        ),
        poll_timeout_seconds=60,
        submission_timeout_seconds=30,
        node_id="mac",
        cluster_database_url=dsn,
        cluster_secret=secret,
    )
    win_cfg = Config(
        host="127.0.0.1",
        port=18111,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(
            Account(1, "win-tok-1", "[WIN] Flow 1", sub2api_account_id=102, project_id="proj-win-1"),
        ),
        poll_timeout_seconds=60,
        submission_timeout_seconds=30,
        node_id="win",
        cluster_database_url=dsn,
        cluster_secret=secret,
    )

    captured_jobs: dict[str, tuple[Any, Any]] = {}
    monkeypatch.setattr(
        "flow_adapter.app.FlowWorker.start",
        lambda self, job, account: captured_jobs.update({job.id: (self, job)}),
    )

    orig_cjs = ClusterJobStore
    monkeypatch.setattr(
        "flow_adapter.cluster_store.ClusterJobStore",
        lambda _root, *, db, node_id: orig_cjs(
            mac_data if node_id == "mac" else win_data, db=db, node_id=node_id
        ),
    )

    mac_app = create_app(mac_cfg)
    win_app = create_app(win_cfg)
    transport = _InProcessNodeTransport(
        {"mac": mac_app.test_client(), "win": win_app.test_client()}, secret
    )

    hub_cfg = HubConfig(
        host="127.0.0.1",
        port=18100,
        cluster_secret=secret,
        nodes=(
            NodeTarget("mac", "http://127.0.0.1:28111"),
            NodeTarget("win", "http://127.0.0.1:28112"),
        ),
        accounts=(
            RegisteredAccount("mac", 20, "mac-tok-20", "[MAC] Flow 20", sub2api_account_id=101),
            RegisteredAccount("win", 1, "win-tok-1", "[WIN] Flow 1", sub2api_account_id=102),
        ),
        universal_keys=("sk-hub-master",),
        db_path=tmp_path / "hub.sqlite3",
        cache_dir=tmp_path / "hub-cache",
        cache_ttl_seconds=cache_ttl_s,
    )
    hub_app = create_hub_app(hub_cfg, transport=transport)
    return hub_app.test_client(), hub_app, transport, captured_jobs


def test_cloud_hub_sticky_routing_sub2api_compat_and_24h_video_cache(tmp_path, monkeypatch):
    hub_client, hub_app, transport, captured_jobs = _build_dual_node_cluster(tmp_path, monkeypatch)

    # Submit 1st job with Mac's Sub2API token -> lands on Mac
    r1 = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Sunset ocean waves", "duration": 8},
        headers={"Authorization": "Bearer mac-tok-20"},
    )
    assert r1.status_code == 202
    j1 = r1.get_json()
    assert j1["id"].startswith("flow-mac-")

    # Put Mac profile on cooldown so 2nd job automatically dispatches to Windows!
    mac_worker, mac_job = captured_jobs[j1["id"]]
    mac_worker._cooldown.record_for(20, 240.0)
    hub_app.extensions["flow_hub_coordinator"].refresh_all_nodes()

    r2 = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Snowy mountain train", "duration": 10},
        headers={"Authorization": "Bearer mac-tok-20"},  # Even if Sub2API picked Mac's key!
    )
    assert r2.status_code == 202
    j2 = r2.get_json()
    assert j2["id"].startswith("flow-win-")

    # Finish j2 on Windows with a real valid MP4 file
    win_worker, win_job = captured_jobs[j2["id"]]
    mp4_bytes = _make_valid_mp4(b"win-generated-mp4-video-content!" * 64)
    mp4_file = win_worker.store.videos_dir / f"{win_job.id}.mp4"
    mp4_file.write_bytes(mp4_bytes)
    win_job.video_path = str(mp4_file)
    win_job.status = "done"
    win_job.progress = 100
    win_job.generation_completed = True
    win_job.submitted.set()
    win_worker.store.save(win_job)

    # Poll j2 using Mac's token -> MUST route strictly to Windows (`j2` owner) and include duration=10!
    poll = hub_client.get(
        f"/v1/videos/{j2['id']}",
        headers={"Authorization": "Bearer mac-tok-20"},
    )
    assert poll.status_code == 200
    pdata = poll.get_json()
    assert pdata["status"] == "completed"
    poll_legacy = hub_client.get(
        f"/v1/videos/generations/{j2['id']}",
        headers={"Authorization": "Bearer mac-tok-20"},
    )
    assert poll_legacy.get_json()["status"] == "done"
    assert pdata["video"]["duration"] == 10
    assert pdata["video"]["url"].endswith(f"/v1/videos/{j2['id']}/content")

    # Download video (populates 24h Cloud SSD cache if prefetch hasn't finished yet)
    dl1 = hub_client.get(
        f"/v1/videos/{j2['id']}/content",
        headers={"Authorization": "Bearer mac-tok-20"},
    )
    assert dl1.status_code == 200
    assert dl1.data == mp4_bytes

    # Now disconnect Windows node completely! 24h Cloud Cache MUST still serve full & Range 206 requests!
    transport.offline_nodes.add("win")

    dl2 = hub_client.get(
        f"/v1/videos/{j2['id']}/content",
        headers={"Authorization": "Bearer win-tok-1"},
    )
    assert dl2.status_code == 200
    assert dl2.headers["X-Flow-Cache"] == "HIT"
    assert dl2.data == mp4_bytes

    dl_range = hub_client.get(
        f"/v1/videos/{j2['id']}/content",
        headers={"Authorization": "Bearer win-tok-1", "Range": "bytes=0-15"},
    )
    assert dl_range.status_code == 206
    assert dl_range.data == mp4_bytes[:16]


def test_cloud_hub_cache_24h_expiration_evicts_expired_mp4(tmp_path, monkeypatch):
    hub_client, hub_app, _transport, captured_jobs = _build_dual_node_cluster(
        tmp_path, monkeypatch, cache_ttl_s=60
    )
    coord = hub_app.extensions["flow_hub_coordinator"]

    r = hub_client.post(
        "/v1beta/models/omni-1.2-flash:predictLongRunning",
        json={"instances": [{"prompt": "Cyberpunk street"}], "parameters": {"durationSeconds": 6}},
        headers={"x-goog-api-key": "sk-hub-master"},
    )
    assert r.status_code == 200
    op_name = r.get_json()["name"]
    job_id = op_name.rsplit("/", 1)[-1]

    worker, job = captured_jobs[job_id]
    mp4_file = worker.store.videos_dir / f"{job.id}.mp4"
    mp4_file.write_bytes(_make_valid_mp4())
    job.video_path = str(mp4_file)
    job.status = "done"
    job.progress = 100
    job.generation_completed = True
    job.submitted.set()
    worker.store.save(job)

    dl = hub_client.get(f"/v1beta/files/{job_id}:download?alt=media", headers={"x-goog-api-key": "sk-hub-master"})
    assert dl.status_code == 200
    assert coord.cache.get_valid_file(job_id) is not None

    # Force expire entry past TTL
    with coord.store._conn() as conn:
        conn.execute("UPDATE hub_video_cache SET expires_at = ? WHERE job_id = ?", (time.time() - 10, job_id))

    gc_stats = coord.cache.cleanup_expired()
    assert gc_stats["expired_removed"] == 1
    assert coord.cache.get_valid_file(job_id) is None


def test_cloud_hub_pre_submit_unbilled_cross_node_failover_vs_post_submit_lock(tmp_path, monkeypatch):
    hub_client, hub_app, _transport, captured_jobs = _build_dual_node_cluster(tmp_path, monkeypatch)

    # Case 1: Job 1 lands on Mac, fails BEFORE submit (0 credits spent) -> auto-migrates to Windows keeping same job_id!
    r1 = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Unbilled network drop test", "duration": 6},
        headers={"Authorization": "Bearer mac-tok-20"},
    )
    j1_id = r1.get_json()["id"]
    assert j1_id.startswith("flow-mac-")

    mac_worker, mac_job = captured_jobs[j1_id]
    mac_job.status = "failed"
    mac_job.progress = 100
    mac_job.error_category = "network_error"
    mac_job.error = "ERR_SOCKS_CONNECTION_FAILED"
    mac_job.pre_submit_unbilled = True
    mac_worker.store.save(mac_job)
    mac_worker.block_profile(mac_worker.config.accounts[0])
    hub_app.extensions["flow_hub_coordinator"].refresh_all_nodes()

    # Poll j1_id -> Hub detects unbilled failure on Mac, migrates j1_id to Windows transparently!
    p1 = hub_client.get(f"/v1/videos/{j1_id}", headers={"Authorization": "Bearer mac-tok-20"})
    assert p1.status_code == 200
    assert p1.get_json()["status"] == "queued"
    assert hub_app.extensions["flow_hub_coordinator"].store.resolve_owner_node(j1_id) == "win"

    # Complete j1_id on Windows and verify polling j1_id returns "done" from Windows!
    win_worker, win_reassigned_job = captured_jobs[j1_id]
    assert win_worker.config.node_id == "win"
    mp4_path = win_worker.store.videos_dir / f"{j1_id}.mp4"
    mp4_path.write_bytes(_make_valid_mp4())
    win_reassigned_job.video_path = str(mp4_path)
    win_reassigned_job.status = "done"
    win_reassigned_job.progress = 100
    win_reassigned_job.generation_completed = True
    win_reassigned_job.submitted.set()
    win_worker.store.save(win_reassigned_job)

    p1_done = hub_client.get(f"/v1/videos/{j1_id}", headers={"Authorization": "Bearer mac-tok-20"})
    assert p1_done.status_code == 200
    assert p1_done.get_json()["status"] == "completed"

    # Case 2: Job 2 lands on Windows, ALREADY submitted (credits spent), then fails -> NEVER re-submitted!
    r2 = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Post-submit ambiguous failure", "duration": 6},
        headers={"Authorization": "Bearer win-tok-1"},
    )
    j2_id = r2.get_json()["id"]
    w2, j2_obj = captured_jobs[j2_id]
    j2_obj.submitted.set()
    j2_obj.pre_submit_unbilled = False
    j2_obj.status = "failed"
    j2_obj.progress = 100
    j2_obj.error = "submit reply arrived but its body was unreadable"
    w2.store.save(j2_obj)

    p2 = hub_client.get(f"/v1/videos/{j2_id}", headers={"Authorization": "Bearer win-tok-1"})
    assert p2.status_code == 200
    assert p2.get_json()["status"] == "failed"
    assert hub_app.extensions["flow_hub_coordinator"].store.resolve_owner_node(j2_id) == "win"


def test_hub_ambiguous_timeout_reconciles_or_blocks_failover_spray(tmp_path, monkeypatch):
    import requests as req_lib

    hub_client, hub_app, transport, captured_jobs = _build_dual_node_cluster(tmp_path, monkeypatch)
    coord = hub_app.extensions["flow_hub_coordinator"]
    coord._timeout_reconcile_delays = (0.0,)

    orig_submit = transport.submit_job
    submit_calls: list[tuple[str, str]] = []

    # 1. Delayed-landing ReadTimeout: node actually received payload over frp just as Hub read timed out!
    def delayed_landing_submit(node, *, job_id, profile_id, normalized_request, disable_local_reassign=False):
        submit_calls.append((node.node_id, job_id))
        orig_submit(
            node,
            job_id=job_id,
            profile_id=profile_id,
            normalized_request=normalized_request,
            disable_local_reassign=disable_local_reassign,
        )
        raise req_lib.exceptions.ReadTimeout("HTTPConnectionPool(host='127.0.0.1', port=28111): Read timed out.")

    monkeypatch.setattr(transport, "submit_job", delayed_landing_submit)
    r_ok = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "7-image payload delayed landing", "duration": 10},
        headers={
            "Authorization": "Bearer mac-tok-20",
            "X-Client-Request-ID": "crid-delayed-landing-001",
        },
    )
    # Reconciled via poll_job without ever touching Windows!
    assert r_ok.status_code == 202
    assert len(submit_calls) == 1
    assert submit_calls[0][0] == "mac"
    reconciled_id = r_ok.get_json()["id"]
    assert reconciled_id == submit_calls[0][1]

    # Subsequent Sub2API account-failover retry with the SAME X-Client-Request-ID returns exact same job_id!
    r_dup = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "7-image payload delayed landing", "duration": 10},
        headers={
            "Authorization": "Bearer win-tok-1",
            "X-Client-Request-ID": "crid-delayed-landing-001",
        },
    )
    assert r_dup.status_code == 202
    assert r_dup.get_json()["id"] == reconciled_id
    assert len(submit_calls) == 1  # ZERO extra dispatch!

    # 2. Unlanded write-timeout (`('Connection aborted.', TimeoutError('timed out'))`):
    #    MUST NOT spray second node AND MUST return 504 + suppress Sub2API failover spray!
    submit_calls.clear()

    def write_timeout_no_landing(node, *, job_id, profile_id, normalized_request, disable_local_reassign=False):
        submit_calls.append((node.node_id, job_id))
        raise req_lib.exceptions.ConnectionError("('Connection aborted.', TimeoutError('timed out'))")

    monkeypatch.setattr(transport, "submit_job", write_timeout_no_landing)
    r_timeout = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Stuck tunnel write", "duration": 10},
        headers={
            "Authorization": "Bearer win-tok-1",
            "X-Client-Request-ID": "crid-stuck-write-002",
        },
    )
    assert r_timeout.status_code == 504
    assert len(submit_calls) == 1  # Did NOT fail over from win -> mac!

    # Sub2API retries 3 more accounts with the SAME X-Client-Request-ID -> suppressed (0 extra submit_calls)!
    for tok in ("mac-tok-20", "win-tok-1", "sk-hub-master"):
        r_retry = hub_client.post(
            "/v1/videos/generations",
            json={"model": "omni-1.2-flash", "prompt": "Stuck tunnel write", "duration": 10},
            headers={
                "Authorization": f"Bearer {tok}",
                "X-Client-Request-ID": "crid-stuck-write-002",
            },
        )
        assert r_retry.status_code == 504
    assert len(submit_calls) == 1

    # 3. Genuine pre-send Connection Refused MUST still safely fail over win -> mac!
    submit_calls.clear()

    def win_refused_mac_ok(node, *, job_id, profile_id, normalized_request, disable_local_reassign=False):
        submit_calls.append((node.node_id, job_id))
        if node.node_id == "win":
            raise req_lib.exceptions.ConnectionError(
                "HTTPConnectionPool(host='127.0.0.1', port=28112): Max retries exceeded: "
                "NewConnectionError('Failed to establish a new connection: [Errno 111] Connection refused')"
            )
        return orig_submit(
            node,
            job_id=job_id,
            profile_id=profile_id,
            normalized_request=normalized_request,
            disable_local_reassign=disable_local_reassign,
        )

    monkeypatch.setattr(transport, "submit_job", win_refused_mac_ok)
    r_failover = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Safe pre-send connect refused failover", "duration": 6},
        headers={
            "Authorization": "Bearer win-tok-1",
            "X-Client-Request-ID": "crid-safe-failover-003",
        },
    )
    assert r_failover.status_code == 202
    assert [c[0] for c in submit_calls] == ["win", "mac"]
    assert r_failover.get_json()["id"].startswith("flow-mac-")


class _FakeSub2APIForHub:
    def __init__(self, initial: dict[int, bool]) -> None:
        self.state: dict[int, dict[str, Any]] = {
            aid: {"schedulable": bool(on), "revision": 10} for aid, on in initial.items()
        }
        self.quotas: dict[int, tuple[int, int]] = {}
        self.toggle_log: list[tuple[int, bool]] = []

    def get_schedule_state(self, account_id: int) -> dict[str, Any]:
        return dict(self.state[account_id])

    def get_schedulable(self, account_id: int) -> bool:
        return bool(self.state[account_id]["schedulable"])

    def set_schedulable(self, account_id: int, schedulable: bool) -> None:
        cur = self.state[account_id]
        new_val = bool(schedulable)
        if cur["schedulable"] != new_val:
            cur["revision"] += 1
        cur["schedulable"] = new_val
        self.toggle_log.append((account_id, new_val))

    def set_quota(self, account_id: int, total: int, used: int) -> None:
        # Must NOT bump revision!
        self.quotas[account_id] = (total, used)


def test_cloud_hub_unusual_activity_auto_cooldown_and_auto_unfreeze(tmp_path, monkeypatch):
    clock = [20_000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])

    _hub_client, hub_app, transport, _captured = _build_dual_node_cluster(tmp_path, monkeypatch)
    coord = hub_app.extensions["flow_hub_coordinator"]
    fake_sub2 = _FakeSub2APIForHub({101: True, 102: True})
    coord._sub2api = fake_sub2

    mac_worker = transport.clients["mac"].application.extensions["flow_worker"]
    win_worker = transport.clients["win"].application.extensions["flow_worker"]

    # Initial sync: both nodes active and schedulable
    coord.refresh_all_nodes()
    assert len(coord.select_candidates()) == 2

    # 1. Mac profile 20 hits 1st UNUSUAL_ACTIVITY -> 2h cooldown (7200s)
    assert mac_worker.recovery.reject(20, category="unusual_activity") == 1
    coord.refresh_all_nodes()

    assert fake_sub2.get_schedulable(101) is False
    ctrl = coord.store.get_schedule_control("mac", 20)
    assert ctrl is not None and ctrl.phase == "auto_cooldown"
    # Mac immediately dropped from schedulable candidates; Win remains
    cands = coord.select_candidates()
    assert [(n.node_id, pid) for n, pid, _ in cands] == [("win", 1)]

    # Still blocked at +3600s (1h)
    clock[0] += 3600.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    assert [(n.node_id, pid) for n, pid, _ in coord.select_candidates()] == [("win", 1)]

    # 2. Cooldown expires at +7201s -> Hub automatically restores Sub2API switch & Mac rejoins in probation!
    clock[0] += 3601.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is True
    assert coord.store.get_schedule_control("mac", 20) is None
    cands_after = coord.select_candidates()
    assert sorted((n.node_id, pid) for n, pid, _ in cands_after) == [("mac", 20), ("win", 1)]
    assert mac_worker.recovery.in_probation(20) is True


def test_cloud_hub_never_auto_opens_manual_off_or_quota_exhausted_or_3rd_strike(tmp_path, monkeypatch):
    clock = [50_000.0]
    monkeypatch.setattr("flow_adapter.recovery.time.time", lambda: clock[0])

    _hub_client, hub_app, transport, _captured = _build_dual_node_cluster(tmp_path, monkeypatch)
    coord = hub_app.extensions["flow_hub_coordinator"]
    # Win (102) is manually turned OFF by administrator from the start!
    fake_sub2 = _FakeSub2APIForHub({101: True, 102: False})
    coord._sub2api = fake_sub2

    mac_worker = transport.clients["mac"].application.extensions["flow_worker"]
    win_worker = transport.clients["win"].application.extensions["flow_worker"]

    # 1. Manually disabled account (Win 102) gets a local rejection and cools down -> NEVER claimed or opened!
    win_worker.recovery.reject(1, category="unusual_activity")
    coord.refresh_all_nodes()
    assert coord.store.get_schedule_control("win", 1) is None
    clock[0] += 7205.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(102) is False

    # 2. Mac (101) hits cooldown, then admin manually toggles switch ON->OFF during cooldown -> Hub yields!
    assert mac_worker.recovery.reject(20, category="unusual_activity") == 1
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    # Simulate admin toggling ON then OFF in Sub2API UI (bumps revision while staying False)
    fake_sub2.set_schedulable(101, True)
    fake_sub2.set_schedulable(101, False)
    clock[0] += 7205.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    assert coord.store.get_schedule_control("mac", 20).phase == "manual_hold"

    # Admin explicitly re-enables Mac (101) -> manual_hold cleared
    fake_sub2.set_schedulable(101, True)
    coord.refresh_all_nodes()
    assert coord.store.get_schedule_control("mac", 20) is None
    mac_worker.recovery.success(20)

    # 3. Mac (101) hits 3rd consecutive UNUSUAL_ACTIVITY -> review_required=True -> NEVER auto-opens after 24h!
    mac_worker.recovery.items["20"]["rejections"] = 2
    count = mac_worker.recovery.reject(20, category="unusual_activity")
    assert count == 3
    mac_worker.recovery.set_review(20, None)
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    assert coord.store.get_schedule_control("mac", 20).phase == "review_hold"

    # Even 25 hours later, stays locked!
    clock[0] += 90_000.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    assert mac_worker.recovery.review_state(20).get("required") is True

    # Admin explicitly re-enables 101 in Sub2API UI -> clears review_hold AND clears node review_required!
    fake_sub2.set_schedulable(101, True)
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is True
    assert coord.store.get_schedule_control("mac", 20) is None
    assert mac_worker.recovery.review_state(20) == {}
    assert [(n.node_id, pid) for n, pid, _ in coord.select_candidates()] == [("mac", 20)]

    # 4. Quota exhaustion during auto_cooldown upgrades to quota_hold and prevents auto-reopen
    assert mac_worker.recovery.reject(20, category="unusual_activity") == 1
    coord.refresh_all_nodes()
    assert coord.store.get_schedule_control("mac", 20).phase == "auto_cooldown"
    mac_worker.quota.update(20, 1050, 0, "flow_balance")  # 0 remaining -> available=False
    clock[0] += 7205.0
    coord.refresh_all_nodes()
    assert fake_sub2.get_schedulable(101) is False
    assert coord.store.get_schedule_control("mac", 20).phase == "quota_hold"


def test_cloud_hub_cross_node_failover_succeeds_even_after_worker_finally_sets_event(tmp_path, monkeypatch):
    hub_client, hub_app, _transport, captured_jobs = _build_dual_node_cluster(tmp_path, monkeypatch)
    coord = hub_app.extensions["flow_hub_coordinator"]
    coord.refresh_all_nodes()

    # Put Mac on cooldown so initial job lands on Win
    mac_worker = _transport.clients["mac"].application.extensions["flow_worker"]
    mac_worker._cooldown.record_for(20, 300.0)
    coord.refresh_all_nodes()

    r = hub_client.post(
        "/v1/videos/generations",
        json={"model": "omni-1.2-flash", "prompt": "Cross-node unbilled failover test", "duration": 5},
        headers={"Authorization": "Bearer win-tok-1"},
    )
    assert r.status_code == 202
    jid = r.get_json()["id"]
    assert jid.startswith("flow-win-")

    # Simulate FlowWorker._run failing unbilled (e.g. UNUSUAL_ACTIVITY or zero-RPC submit hang)
    # where `finally:` calls `job.submitted.set()` to wake local waiters while `pre_submit_unbilled=True`.
    win_worker, win_job = captured_jobs[jid]
    win_job.status = "failed"
    win_job.progress = 100
    win_job.error = "WAF rejection (HTTP 403): PUBLIC_ERROR_UNUSUAL_ACTIVITY"
    win_job.error_category = "unusual_activity"
    win_job.pre_submit_unbilled = True
    win_job.submitted.set()
    win_worker.store.save(win_job)

    # Clear Mac cooldown so Mac can accept the cross-node failover on poll!
    mac_worker._cooldown.record_for(20, 0.0)
    coord.refresh_all_nodes()

    poll = hub_client.get(f"/v1/videos/{jid}", headers={"Authorization": "Bearer win-tok-1"})
    assert poll.status_code == 200
    pdata = poll.get_json()
    assert pdata["node_id"] == "mac"
    assert pdata["status"] in {"queued", "in_progress"}
    rec = coord.store.get_job(jid)
    assert rec is not None and rec.owner_node_id == "mac" and rec.reassigned_count == 1


def test_cloud_hub_optimistic_spread_queue_cap_and_fingerprint_ambiguous_reconcile(tmp_path, monkeypatch):
    import requests as _requests

    hub_client, hub_app, transport, captured_jobs = _build_dual_node_cluster(tmp_path, monkeypatch)
    coord = hub_app.extensions["flow_hub_coordinator"]
    coord.refresh_all_nodes()

    # 1. Burst submits without intermediate `refresh_all_nodes()` immediately spread across
    #    both idle nodes via optimistic slot reservation, then hit per-profile queue cap (4 each = 8 total).
    dispatched_nodes = []
    for idx in range(8):
        resp = hub_client.post(
            "/v1/videos",
            json={"model": "omni-1.2-flash", "prompt": f"Burst clip {idx}", "duration": 4},
            headers={"Authorization": "Bearer sk-hub-master"},
        )
        assert resp.status_code == 202
        dispatched_nodes.append(resp.get_json()["node_id"])

    # First two burst jobs without any snapshot refresh must pick BOTH `mac` and `win`!
    assert set(dispatched_nodes[:2]) == {"mac", "win"}
    assert dispatched_nodes.count("mac") == 4
    assert dispatched_nodes.count("win") == 4

    # 9th burst job hits per-profile queue cap (4 per profile across 2 profiles) -> fast 503 instead of 60-min pileup!
    capped_resp = hub_client.post(
        "/v1/videos",
        json={"model": "omni-1.2-flash", "prompt": "Overflow clip 9", "duration": 4},
        headers={"Authorization": "Bearer sk-hub-master"},
    )
    assert capped_resp.status_code == 503
    assert "queue capacity" in capped_resp.get_json()["error"]["message"]

    # Complete one job on each node to free queue capacity, then refresh snapshots
    for _w, j_obj in list(captured_jobs.values())[:2]:
        j_obj.status = "done"
        j_obj.progress = 100
        _w.store.save(j_obj)
    coord.refresh_all_nodes()
    coord._timeout_reconcile_delays = (0.0,)

    real_submit = transport.submit_job
    real_poll = transport.poll_job
    delayed_landed_jobs: set[str] = set()
    fail_once = {"armed": True}

    def flaky_submit(node, *, job_id, profile_id, normalized_request, disable_local_reassign=False):
        res = real_submit(
            node,
            job_id=job_id,
            profile_id=profile_id,
            normalized_request=normalized_request,
            disable_local_reassign=disable_local_reassign,
        )
        if fail_once["armed"]:
            fail_once["armed"] = False
            delayed_landed_jobs.add(job_id)
            raise _requests.exceptions.ReadTimeout("simulated frp read timeout after payload landed")
        return res

    def delayed_poll(node, job_id):
        # First immediate reconcile probe sees 404 (still buffered in frp); subsequent retry sees 200!
        if job_id in delayed_landed_jobs:
            delayed_landed_jobs.remove(job_id)
            return 404, {}
        return real_poll(node, job_id)

    monkeypatch.setattr(transport, "submit_job", flaky_submit)
    monkeypatch.setattr(transport, "poll_job", delayed_poll)

    # Attempt 1 with X-Client-Request-ID #1 times out ambiguously -> 504
    r_amb = hub_client.post(
        "/v1/videos",
        json={"model": "omni-1.2-flash", "prompt": "PlayVerse 9:16 showcase retry test", "duration": 6},
        headers={
            "Authorization": "Bearer sk-hub-master",
            "X-Client-Request-ID": "sub2api-conn-attempt-1",
        },
    )
    assert r_amb.status_code == 504

    # Attempt 2 (downstream automatic retry on a brand-new TCP connection -> X-Client-Request-ID #2, no Idempotency-Key!)
    # reconciles via content fingerprint (`fp:...`) to Attempt 1's landed job_id instead of creating a duplicate!
    jobs_before_retry = len(captured_jobs)
    r_retry = hub_client.post(
        "/v1/videos",
        json={"model": "omni-1.2-flash", "prompt": "PlayVerse 9:16 showcase retry test", "duration": 6},
        headers={
            "Authorization": "Bearer sk-hub-master",
            "X-Client-Request-ID": "sub2api-conn-attempt-2",
        },
    )
    assert r_retry.status_code == 202
    assert len(captured_jobs) == jobs_before_retry  # Zero duplicate jobs created!


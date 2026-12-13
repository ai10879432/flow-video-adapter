from __future__ import annotations

import json
from pathlib import Path

from flow_adapter.app import create_app
from flow_adapter.config import Account, Config
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker


class _StubBrowser:
    def open(self, profile_id: int):
        raise AssertionError("browser should not open during unit test")


def _make_cluster_cfg(tmp_path: Path) -> Config:
    return Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(
            Account(
                profile_id=1822922005,
                token="tok-win2-8",
                name="[WIN2] Flow #8",
                sub2api_account_id=101,
                project_id="6a63ab51-cc57-455f-93ff-74bcf3ded76e",
                schedulable=True,
            ),
        ),
        poll_timeout_seconds=600,
        submission_timeout_seconds=120,
        node_id="win2",
        cluster_secret="cluster-secret-xyz",
        browser_provider="hubstudio",
        hubstudio_api="http://127.0.0.1:6873",
    )


def test_internal_logs_recent_requires_cluster_secret_and_returns_jobs(tmp_path: Path):
    cfg = _make_cluster_cfg(tmp_path)
    store = JobStore(tmp_path)
    jobs_dir = tmp_path / "jobs"
    jobs_dir.mkdir(parents=True, exist_ok=True)
    (jobs_dir / "flow-win2-demo1.json").write_text(
        json.dumps(
            {
                "id": "flow-win2-demo1",
                "node_id": "win2",
                "profile_id": 1822922005,
                "status": "done",
                "progress": 100,
                "request": {"model": "omni-1.2-flash", "duration": 4, "prompt": "sunrise sea train"},
                "timings": {"total_s": 42.5},
            }
        ),
        encoding="utf-8",
    )

    app = create_app(cfg, data_dir=tmp_path)
    client = app.test_client()

    r_unauth = client.get("/internal/logs/recent")
    assert r_unauth.status_code == 401

    r_ok = client.get(
        "/internal/logs/recent?lines=50",
        headers={"X-Cluster-Secret": "cluster-secret-xyz"},
    )
    assert r_ok.status_code == 200
    body = r_ok.get_json()
    assert body["node_id"] == "win2"
    assert body["browser_provider"] == "hubstudio"
    assert body["browser_engine"] == "patchright"
    assert any(j["job_id"] == "flow-win2-demo1" for j in body["recent_jobs"])


def test_cluster_mode_ignores_stale_local_sub2api_env(tmp_path: Path, monkeypatch):
    """Even if a stale local data/sub2api.env exists, cluster_secret mode must never query local Sub2API."""
    cfg = _make_cluster_cfg(tmp_path)
    store = JobStore(tmp_path)
    worker = FlowWorker(cfg, store)

    # Simulate stale local sub2api.env that fails if queried
    fake_env = tmp_path / "sub2api.env"
    fake_env.write_text("DATABASE_PORT=15432\n", encoding="utf-8")
    worker.sub2api.env_path = fake_env

    def fail_if_local_sub2api_called(*args, **kwargs):
        raise AssertionError("Local Sub2API should never be queried when cluster_secret is configured")

    monkeypatch.setattr(worker.sub2api, "get_schedulable", fail_if_local_sub2api_called)
    monkeypatch.setattr(worker.sub2api, "set_schedulable", fail_if_local_sub2api_called)

    worker.sync_schedulable_states(force=True)
    assert worker.is_schedulable(cfg.accounts[0]) is True


def test_browser_provider_strictly_isolates_hubstudio_vs_ixbrowser(tmp_path: Path):
    from flow_adapter.ixbrowser import HubstudioClient, IXBrowserClient

    hs_cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=_make_cluster_cfg(tmp_path).accounts,
        poll_timeout_seconds=600,
        submission_timeout_seconds=120,
        node_id="win2",
        cluster_secret="cluster-secret-xyz",
        browser_provider="hubstudio",
        hubstudio_api="http://127.0.0.1:6873",
        hubstudio_api_key="hs-local-tok",
        hubstudio_headless=True,
        hubstudio_cdp_hide=True,
    )
    hs_worker = FlowWorker(hs_cfg, JobStore(tmp_path / "hs"))
    assert isinstance(hs_worker.ix, HubstudioClient)
    assert hs_worker.ix.base_url == "http://127.0.0.1:6873"
    assert hs_worker.ix.local_api_key == "hs-local-tok"
    assert hs_worker.ix.headless is True
    assert hs_worker.ix.cdp_hide is True

    ix_cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=_make_cluster_cfg(tmp_path).accounts,
        poll_timeout_seconds=600,
        submission_timeout_seconds=120,
        node_id="mac",
        cluster_secret="cluster-secret-xyz",
        browser_provider="ixbrowser",
        hubstudio_api="http://127.0.0.1:6873",
        hubstudio_api_key="ignored-on-ixbrowser",
        hubstudio_headless=True,
        hubstudio_cdp_hide=True,
    )
    ix_worker = FlowWorker(ix_cfg, JobStore(tmp_path / "ix"))
    assert isinstance(ix_worker.ix, IXBrowserClient)
    assert ix_worker.ix.base_url == "http://127.0.0.1:53200"


def test_hubstudio_ignores_proxy_public_ip_for_local_cdp_endpoint():
    from flow_adapter.ixbrowser import HubstudioClient

    # Real payload shape from HubStudio when a container uses an overseas proxy exit IP:
    # `data["ip"]` is the proxy's public IP (`103.163.54.83`), while `debuggingPort` listens locally on `127.0.0.1`.
    ep = HubstudioClient._parse_endpoint(
        1822980987,
        {
            "debuggingPort": 13119,
            "ip": "103.163.54.83",
            "ws": {
                "puppeteer": "ws://103.163.54.83:13119/devtools/browser/0123-abcd",
                "selenium": "103.163.54.83:13119",
            },
        },
    )
    assert ep.profile_id == 1822980987
    assert ep.debugging_address == "127.0.0.1:13119"
    assert ep.ws == "ws://127.0.0.1:13119/devtools/browser/0123-abcd"


def test_cdp_timeout_and_browser_open_errors_mark_pre_submit_unbilled(tmp_path: Path, monkeypatch):
    import asyncio
    from flow_adapter.ixbrowser import BrowserEndpoint, IXBrowserError
    from flow_adapter.jobs import Job
    from flow_adapter.worker import classify_error

    cdp_err = RuntimeError(
        "BrowserType.connect_over_cdp: connect ETIMEDOUT 103.163.54.83:13119\n"
        "Call log:\n  - <ws preparing> retrieving websocket url from http://103.163.54.83:13119"
    )
    assert classify_error(cdp_err) == "network_error"
    assert classify_error(IXBrowserError("Hubstudio containerCode 1822980987: start failed")) == "network_error"

    cfg = _make_cluster_cfg(tmp_path)
    store = JobStore(tmp_path / "cdp-failover")
    worker = FlowWorker(cfg, store)
    monkeypatch.setattr(
        worker.ix,
        "open",
        lambda pid: BrowserEndpoint(profile_id=pid, debugging_address="127.0.0.1:13119"),
    )

    class _FailingCdpPlaywright:
        async def start(self):
            raise cdp_err

    monkeypatch.setattr(worker, "_playwright", lambda _acc: _FailingCdpPlaywright())

    job = Job(
        id="flow-win2-unbilled-cdp-timeout",
        profile_id=cfg.accounts[0].profile_id,
        request={"prompt": "cyberpunk rain street", "model": "omni-1.2-flash", "_disable_local_reassign": True},
    )
    store.save(job)
    asyncio.run(worker._run(job, cfg.accounts[0]))

    assert job.status == "failed"
    assert job.error_category == "network_error"
    assert job.pre_submit_unbilled is True



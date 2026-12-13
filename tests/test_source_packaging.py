from __future__ import annotations

import json
import zipfile

import pytest

from flow_adapter.app import create_app
from flow_adapter.config import Account, Config, load_config
from flow_adapter.jobs import JobStore
from scripts.package_source_release import ARCHIVE_PREFIX, build_source_archive


@pytest.fixture(autouse=True)
def isolate_app_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "flow_adapter.app.JobStore", lambda _root: JobStore(tmp_path / "app-data")
    )


def test_standalone_universal_keys_authenticate_openai_and_gemini_endpoints(tmp_path, monkeypatch):
    cfg_file = tmp_path / "adapter.json"
    cfg_file.write_text(
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 18110,
                "ixbrowser_api": "http://127.0.0.1:53200",
                "universal_keys": ["sk-standalone-test-key"],
                "accounts": [
                    {
                        "profile_id": 101,
                        "name": "Flow 101",
                        "token": "internal-token-101",
                        "project_id": "proj-101",
                        "schedulable": True,
                    },
                    {
                        "profile_id": 102,
                        "name": "Flow 102",
                        "token": "internal-token-102",
                        "project_id": "proj-102",
                        "schedulable": True,
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FLOW_ADAPTER_CONFIG", str(cfg_file))
    cfg = load_config()
    assert cfg.universal_keys == ("sk-standalone-test-key",)

    dispatched: list[int] = []
    monkeypatch.setattr(
        "flow_adapter.app.FlowWorker.start",
        lambda self, job, account: dispatched.append(account.profile_id),
    )
    client = create_app(cfg).test_client()

    # Wrong key rejected
    r_bad = client.post(
        "/v1/videos/generations",
        json={"prompt": "test clip"},
        headers={"Authorization": "Bearer wrong-key"},
    )
    assert r_bad.status_code == 401

    # Standalone universal key accepted on OpenAI-style route and load-balances across profiles
    r_ok1 = client.post(
        "/v1/videos/generations",
        json={"prompt": "test clip 1"},
        headers={"Authorization": "Bearer sk-standalone-test-key"},
    )
    assert r_ok1.status_code == 202

    # Standalone universal key also accepted on Gemini official v1beta route
    r_ok2 = client.post(
        "/v1beta/models/omni-1.2-flash:predictLongRunning",
        json={"instances": [{"prompt": "test clip 2"}]},
        headers={"x-goog-api-key": "sk-standalone-test-key"},
    )
    assert r_ok2.status_code == 200
    assert sorted(dispatched) == [101, 102]


def test_source_release_archive_excludes_binaries_and_local_data(tmp_path):
    out_zip = tmp_path / "flow-video-adapter-source.zip"
    summary = build_source_archive(out_zip)
    assert out_zip.is_file()
    assert summary["size_kib"] < 2048

    with zipfile.ZipFile(out_zip, "r") as zf:
        names = set(zf.namelist())
        for expected in (
            f"{ARCHIVE_PREFIX}/START-HERE.md",
            f"{ARCHIVE_PREFIX}/ARCHITECTURE-TECH-CN.md",
            f"{ARCHIVE_PREFIX}/DEPLOY-FROM-SCRATCH-CN.md",
            f"{ARCHIVE_PREFIX}/requirements.txt",
            f"{ARCHIVE_PREFIX}/patches/sub2api-v0.1.185-flow.patch",
            f"{ARCHIVE_PREFIX}/deployment/source/install-venv.ps1",
            f"{ARCHIVE_PREFIX}/deployment/source/configure_standalone.py",
            f"{ARCHIVE_PREFIX}/deployment/source/configure_sub2api_accounts.py",
            f"{ARCHIVE_PREFIX}/deployment/source/start-adapter.ps1",
            f"{ARCHIVE_PREFIX}/data/adapter.example.json",
        ):
            assert expected in names, f"Missing expected entry: {expected}"

        assert f"{ARCHIVE_PREFIX}/data/adapter.json" not in names
        assert not any("/runtime/" in n or "/services/" in n or "/sources/" in n for n in names)
        assert not any(n.endswith((".exe", ".dll", ".env", ".mp4", ".log")) for n in names)

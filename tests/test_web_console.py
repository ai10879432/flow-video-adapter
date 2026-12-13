"""Unit tests for the LAN-accessible Flow Web Test Console."""
from __future__ import annotations

from flow_adapter.test_console import (
    ConsoleSettings,
    create_console_app,
    is_allowed_api_path,
)


def test_console_path_allowlist_blocks_internal_and_traversal():
    assert is_allowed_api_path("/v1/models") is True
    assert is_allowed_api_path("/v1/videos") is True
    assert is_allowed_api_path("/v1/images/generations") is True
    assert is_allowed_api_path("/v1beta/models/gemini-3-pro-image:generateContent") is True
    assert is_allowed_api_path("/internal/jobs/submit") is False
    assert is_allowed_api_path("/admin/accounts") is False
    assert is_allowed_api_path("//evil.example.com/v1/models") is False
    assert is_allowed_api_path("/v1/../internal/node/sync") is False


def test_console_ui_meta_and_proxy_guard():
    cfg = ConsoleSettings(
        host="0.0.0.0",
        port=18120,
        cloud_base_url="https://154.64.246.202",
        cloud_api_key="sk-secret-cloud-test-key-1234567890",
        local_base_url="http://127.0.0.1:18110",
        local_api_key="sk-secret-local-test-key-0987654321",
        cluster_database_url="",
    )
    client = create_console_app(cfg).test_client()

    # 1. Index serves console HTML
    idx = client.get("/")
    assert idx.status_code == 200
    assert "Flow 图片 & 视频生成全协议测试控制台" in idx.get_data(as_text=True)

    # 2. Meta masks secrets and exposes all 3 image models + video aliases
    meta_resp = client.get("/api/console/meta")
    assert meta_resp.status_code == 200
    meta = meta_resp.get_json()
    assert "sk-secret-cloud-test-key-1234567890" not in meta_resp.get_data(as_text=True)
    assert meta["targets"]["cloud"]["has_default_key"] is True
    img_by_id = {m["id"]: m for m in meta["image_models"]}
    assert len(img_by_id["gemini-nano-banana-3"]["aspects"]) == 14
    assert len(img_by_id["gemini-nano-banana-2.1"]["aspects"]) == 14
    assert len(img_by_id["gemini-3-pro-image"]["aspects"]) == 10
    assert len(img_by_id["gemini-3.1-flash-lite-image"]["aspects"]) == 10
    vid_ids = {m["id"] for m in meta["video_models"]}
    assert {"omni-1.2-flash", "gemini-omni-1.2-flash", "gemini-omni-1.1-flash", "omni-flash"} <= vid_ids

    # 3. Proxy rejects forbidden internal paths
    bad = client.post(
        "/api/console/proxy",
        json={"target": "local", "method": "POST", "path": "/internal/node/sync"},
    )
    assert bad.status_code == 400
    assert bad.get_json()["ok"] is False

    # 4. Media endpoint rejects forbidden paths
    bad_media = client.get("/api/console/media?target=local&path=/internal/jobs/abc/content")
    assert bad_media.status_code == 400


def test_hubstudio_client_endpoint_parsing_and_factory():
    from flow_adapter.ixbrowser import HubstudioClient, IXBrowserClient, create_browser_client

    hs = create_browser_client("http://127.0.0.1:6873", provider="hubstudio")
    assert isinstance(hs, HubstudioClient)
    ix = create_browser_client("http://127.0.0.1:53200", provider="ixbrowser")
    assert isinstance(ix, IXBrowserClient)
    auto_hs = create_browser_client("http://127.0.0.1:6873", provider="")
    assert isinstance(auto_hs, HubstudioClient)

    ep = HubstudioClient._parse_endpoint(
        223012801,
        {
            "debuggingPort": 36363,
            "ip": "127.0.0.1",
            "ws": {
                "selenium": "127.0.0.1:36363",
                "webSocketDebuggerUrl": "ws://127.0.0.1:36363/devtools/browser/abc",
            },
        },
    )
    assert ep.profile_id == 223012801
    assert ep.debugging_address == "127.0.0.1:36363"
    assert ep.ws == "ws://127.0.0.1:36363/devtools/browser/abc"


def test_internal_logs_recent_requires_cluster_secret(tmp_path, monkeypatch):
    from flow_adapter.app import create_app
    from flow_adapter.config import Account, Config
    from flow_adapter.jobs import JobStore

    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _r: JobStore(tmp_path / "data"))
    cfg = Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:6873",
        accounts=(Account(223012801, "tok-hs", "[WIN2] Flow 223012801", project_id="123e4567-e89b-42d3-a456-426614174000"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=2,
        node_id="win2",
        cluster_secret="sec-xyz",
        browser_provider="hubstudio",
    )
    client = create_app(cfg).test_client()
    assert client.get("/health").get_json()["browser_provider"] == "hubstudio"
    assert client.get("/internal/logs/recent").status_code == 401
    ok = client.get("/internal/logs/recent", headers={"X-Cluster-Secret": "sec-xyz"})
    assert ok.status_code == 200
    body = ok.get_json()
    assert body["node_id"] == "win2"
    assert body["browser_provider"] == "hubstudio"
    assert isinstance(body["out_log"], list)
    assert isinstance(body["recent_jobs"], list)


def test_api_docs_language_parameter_strictly_separates_cn_and_en():
    cfg = ConsoleSettings(
        host="0.0.0.0",
        port=18120,
        cloud_base_url="https://567531.xyz",
        cloud_api_key="sk-secret-cloud-test-key-1234567890",
        local_base_url="http://127.0.0.1:18110",
        local_api_key="sk-secret-local-test-key-0987654321",
        cluster_database_url="",
    )
    client = create_console_app(cfg).test_client()

    # 1. Chinese docs (?lang=zh, ?lang=cn, and default /docs) render ONLY Chinese video docs on 567531.xyz
    for url in ("/docs", "/docs?lang=zh", "/docs?lang=cn", "/api-docs?locale=zh-CN"):
        zh_resp = client.get(url)
        assert zh_resp.status_code == 200
        zh_html = zh_resp.get_data(as_text=True)
        assert '<html lang="zh-CN">' in zh_html
        assert "Flow 视频生成 API 接入文档" in zh_html
        assert "https://567531.xyz" in zh_html
        assert "https://t.me/vice4piko" in zh_html
        assert "Telegram 联系" in zh_html
        assert "omni-1.2-flash" in zh_html
        assert "154.64.246.202" not in zh_html
        assert "gemini-nano-banana" not in zh_html
        assert "/v1/images" not in zh_html
        assert "Developer Integration Guide" not in zh_html

    # 2. English docs (?lang=en, ?locale=en-US) render ONLY English video docs on 567531.xyz
    for url in ("/docs?lang=en", "/docs?locale=en-US", "/api-docs?hl=en"):
        en_resp = client.get(url)
        assert en_resp.status_code == 200
        en_html = en_resp.get_data(as_text=True)
        assert '<html lang="en">' in en_html
        assert "Flow Video Generation API" in en_html
        assert "https://567531.xyz" in en_html
        assert "https://t.me/vice4piko" in en_html
        assert "Telegram" in en_html
        assert "omni-1.2-flash" in en_html
        assert "154.64.246.202" not in en_html
        assert "gemini-nano-banana" not in en_html
        assert "/v1/images" not in en_html
        assert "Flow 视频生成 API 接入文档" not in en_html

    # 3. Raw single-language Markdown & download attachment headers
    zh_md = client.get("/docs?lang=zh&format=md")
    assert zh_md.status_code == 200
    assert "text/markdown" in zh_md.content_type
    assert "# Flow 视频生成 API 接入文档" in zh_md.get_data(as_text=True)
    assert "gemini-nano-banana" not in zh_md.get_data(as_text=True)
    assert "Developer Integration Guide" not in zh_md.get_data(as_text=True)

    en_dl = client.get("/docs?lang=en&format=md&download=1")
    assert en_dl.status_code == 200
    assert "flow-downstream-api-guide-en.md" in (en_dl.headers.get("Content-Disposition") or "")
    assert "# Flow Video Generation API" in en_dl.get_data(as_text=True)
    assert "gemini-nano-banana" not in en_dl.get_data(as_text=True)
    assert "Flow 视频生成 API 接入文档" not in en_dl.get_data(as_text=True)


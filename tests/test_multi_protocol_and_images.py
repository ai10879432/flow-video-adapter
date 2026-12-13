"""Unit & integration tests for Gemini official, OpenAI, a6api video/image protocols & Flow 3 image models."""
from __future__ import annotations

import base64
import io
import time
from pathlib import Path

from PIL import Image
import pytest

from flow_adapter.app import create_app
from flow_adapter.config import Account, Config
from flow_adapter.gemini_image import (
    FLOW_IMAGE_MODEL_LABELS,
    SUPPORTED_IMAGE_MODELS,
    normalize_image_model,
)
from flow_adapter.gemini_video import normalize_video_model
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker
from flow_hub.app import create_hub_app
from flow_hub.config import HubConfig, NodeTarget, RegisteredAccount


def _make_png_bytes() -> bytes:
    buf = io.BytesIO()
    Image.new("RGB", (64, 64), (20, 120, 220)).save(buf, format="PNG")
    return buf.getvalue()


PNG_RAW = _make_png_bytes()
PNG_B64 = base64.b64encode(PNG_RAW).decode("ascii")


def _adapter_cfg() -> Config:
    return Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(18, "tok-18", "[MAC] Flow 18", project_id="123e4567-e89b-42d3-a456-426614174000"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=2,
        node_id="mac",
        cluster_secret="sec-123",
    )


def test_official_gemini_image_model_mappings():
    assert SUPPORTED_IMAGE_MODELS == (
        "gemini-nano-banana-3",
        "gemini-nano-banana-2.1",
        "gemini-3.1-flash-lite-image",
        "gemini-3-pro-image",
    )
    assert normalize_image_model("gemini-nano-banana-3") == "gemini-nano-banana-3"
    assert normalize_image_model("models/gemini-nano-banana-3") == "gemini-nano-banana-3"
    assert normalize_image_model("nano-banana-3") == "gemini-nano-banana-3"
    assert normalize_image_model("nano3") == "gemini-nano-banana-3"
    assert normalize_image_model("gemini-3-pro-image") == "gemini-3-pro-image"
    assert normalize_image_model("models/gemini-3-pro-image-preview") == "gemini-3-pro-image"
    assert normalize_image_model("nano-banana-pro") == "gemini-3-pro-image"
    assert normalize_image_model("gemini-3.1-flash-lite-image") == "gemini-3.1-flash-lite-image"
    assert normalize_image_model("nano-banana-2-lite") == "gemini-3.1-flash-lite-image"
    assert normalize_image_model("gemini-nano-banana-2.1") == "gemini-nano-banana-2.1"
    assert normalize_image_model("gemini-3.1-flash-image") == "gemini-nano-banana-2.1"
    assert FLOW_IMAGE_MODEL_LABELS["gemini-nano-banana-3"] == "Nano Banana 3"
    assert FLOW_IMAGE_MODEL_LABELS["gemini-3-pro-image"] == "Nano Banana Pro"
    assert FLOW_IMAGE_MODEL_LABELS["gemini-3.1-flash-lite-image"] == "Nano Banana 2 Lite"
    assert FLOW_IMAGE_MODEL_LABELS["gemini-nano-banana-2.1"] == "Nano Banana 2.1"
    assert normalize_video_model("gemini-omni-1.1-flash") == "omni-1.2-flash"
    assert normalize_video_model("gemini-omni-1.2-flash") == "omni-1.2-flash"
    assert normalize_video_model("models/gemini-omni-1.1-flash") == "omni-1.2-flash"
    assert normalize_video_model("models/gemini-omni-1.2-flash") == "omni-1.2-flash"


def test_a6api_and_openai_video_lifecycle_and_remix(tmp_path, monkeypatch):
    cfg = _adapter_cfg()
    store = JobStore(tmp_path / "data")
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _r: store)
    monkeypatch.setattr(FlowWorker, "start", lambda self, job, account: None)
    client = create_app(cfg).test_client()

    # 1. Default model discovery (image_generation_enabled=False) exposes ONLY video models
    models_resp = client.get("/v1/models", headers={"Authorization": "Bearer tok-18"})
    assert models_resp.status_code == 200
    by_id = {m["id"]: m for m in models_resp.get_json()["data"]}
    assert "openai-video" in by_id["omni-1.2-flash"]["supported_endpoint_types"]
    assert "openai-video" in by_id["gemini-omni-1.1-flash"]["supported_endpoint_types"]
    assert "openai-video" in by_id["gemini-omni-1.2-flash"]["supported_endpoint_types"]
    assert "openai-video" in by_id["veo-3.1-fast-generate-preview"]["supported_endpoint_types"]
    for img_model in SUPPORTED_IMAGE_MODELS:
        assert img_model not in by_id

    # 2. Submit via POST /v1/videos with a6api `seconds` ("5s") and `size` ("1280x720")
    sub = client.post(
        "/v1/videos",
        json={
            "model": "veo-3.1-fast-generate-preview",
            "prompt": "Orange cat walking in neon rain",
            "seconds": "5s",
            "size": "1280x720",
        },
        headers={"Authorization": "Bearer tok-18", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "154.64.246.202"},
    )
    assert sub.status_code == 202
    sub_json = sub.get_json()
    assert sub_json["status"] == "queued"
    assert sub_json["object"] == "video"
    assert sub_json["id"] == sub_json["task_id"]
    assert sub_json["seconds"] == "5"
    assert sub_json["size"] == "1280x720"
    assert sub_json["model"] == "veo-3.1-fast-generate-preview"

    job_id = sub_json["id"]
    job = store.get(job_id)
    job.status = "generating"
    job.progress = 40
    store.save(job)

    # 3. Poll via legacy singular /v1/video/generations/{id}
    poll1 = client.get(f"/v1/video/generations/{job_id}", headers={"Authorization": "Bearer tok-18"})
    assert poll1.status_code == 200
    assert poll1.get_json()["status"] == "in_progress"
    assert poll1.get_json()["progress"] == 40

    # 4. Complete & verify HTTPS URL rewrite
    vid_file = tmp_path / "out.mp4"
    vid_file.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 64)
    job.status = "done"
    job.progress = 100
    job.video_path = str(vid_file)
    store.save(job)

    poll2 = client.get(
        f"/v1/videos/{job_id}",
        headers={"Authorization": "Bearer tok-18", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "154.64.246.202"},
    )
    p2 = poll2.get_json()
    assert p2["status"] == "completed"
    assert p2["url"] == f"https://154.64.246.202/v1/videos/{job_id}/content"
    assert p2["video_url"] == p2["url"]
    assert "completed_at" in p2 and "expires_at" in p2

    # 5. Remix endpoint POST /v1/videos/{id}/remix
    rmx = client.post(
        f"/v1/videos/{job_id}/remix",
        json={"prompt": "Same cat jumping over puddle"},
        headers={"Authorization": "Bearer tok-18"},
    )
    assert rmx.status_code == 202
    assert rmx.get_json()["status"] == "queued"
    assert rmx.get_json()["seconds"] == "5"

    # 6. Auto duration (-1) returns a6api error code `video_duration_auto_unsupported`
    auto_err = client.post(
        "/v1/videos",
        json={"model": "omni-1.2-flash", "prompt": "test", "duration": -1},
        headers={"Authorization": "Bearer tok-18"},
    )
    assert auto_err.status_code == 400
    assert auto_err.get_json()["error"]["code"] == "video_duration_auto_unsupported"

    # 7. Sending image model to video endpoint returns HTTP 400 maintenance (`image_generation_maintenance`)
    wrong_ep = client.post(
        "/v1/videos",
        json={"model": "gemini-3-pro-image", "prompt": "test"},
        headers={"Authorization": "Bearer tok-18"},
    )
    assert wrong_ep.status_code == 400
    assert wrong_ep.get_json()["error"]["code"] == "image_generation_maintenance"
    assert "维护中" in wrong_ep.get_json()["error"]["message"]


def test_hub_image_generation_all_protocols_and_24h_cache(tmp_path):
    class FakeHubTransport:
        def __init__(self):
            self.calls = []

        def sync_node(self, node, switches):
            return {
                "node_id": node.node_id,
                "status": "ok",
                "profiles": [
                    {
                        "profile_id": 18,
                        "project_id": "proj-18",
                        "schedulable": True,
                        "dispatch_score_s": 0.0,
                        "busy": False,
                    }
                ],
            }

        def generate_images(self, node, *, profile_id, normalized_request):
            self.calls.append((node.node_id, profile_id, normalized_request))
            img_id = f"mac-img-{len(self.calls)}.png"
            return {
                "node_id": node.node_id,
                "profile_id": profile_id,
                "images": [
                    {
                        "image_id": img_id,
                        "mime_type": "image/png",
                        "width": 64,
                        "height": 64,
                        "b64_json": PNG_B64,
                    }
                ],
            }

    hub_cfg = HubConfig(
        host="127.0.0.1",
        port=18100,
        cluster_secret="sec-123",
        universal_keys=("sk-hub-test",),
        nodes=(NodeTarget("mac", "http://127.0.0.1:28111"),),
        accounts=(RegisteredAccount("mac", 18, "tok-18", 1, "[MAC] Flow 18", True),),
        cache_dir=tmp_path / "hub-cache",
        db_path=tmp_path / "hub.sqlite3",
        cache_ttl_seconds=86400,
        image_generation_enabled=True,
    )
    fake_tr = FakeHubTransport()
    app = create_hub_app(hub_cfg, transport=fake_tr, start_background=False)
    app.extensions["flow_hub_coordinator"].refresh_all_nodes()
    client = app.test_client()

    # 1. Gemini native POST /v1beta/models/gemini-3-pro-image:generateContent
    gem_resp = client.post(
        "/v1beta/models/gemini-3-pro-image:generateContent",
        json={
            "contents": [{"role": "user", "parts": [{"text": "Studio portrait of an owl"}]}],
            "generationConfig": {"imageConfig": {"aspectRatio": "3:4"}},
        },
        headers={"x-goog-api-key": "tok-18"},
    )
    assert gem_resp.status_code == 200
    gem_json = gem_resp.get_json()
    assert gem_json["modelVersion"] == "gemini-3-pro-image"
    assert gem_json["candidates"][0]["content"]["parts"][0]["inlineData"]["data"] == PNG_B64
    assert fake_tr.calls[-1][2]["aspect_ratio"] == "3:4"

    # 2. OpenAI / a6api sync POST /v1/images/generations + 24h Cloud SSD image cache URL download
    oai_resp = client.post(
        "/v1/images/generations",
        json={
            "model": "gemini-3.1-flash-lite-image",
            "prompt": "Minimalist icon",
            "size": "1792x1024",
            "response_format": "url",
        },
        headers={"Authorization": "Bearer tok-18", "X-Forwarded-Proto": "https", "X-Forwarded-Host": "154.64.246.202"},
    )
    assert oai_resp.status_code == 200
    oai_url = oai_resp.get_json()["data"][0]["url"]
    assert oai_url.startswith("https://154.64.246.202/v1/images/files/mac-img-")
    assert fake_tr.calls[-1][2]["aspect_ratio"] == "16:9"

    rel_path = "/v1/images/files/" + oai_url.rsplit("/", 1)[-1]
    dl = client.get(rel_path)
    assert dl.status_code == 200
    assert dl.data == PNG_RAW
    assert dl.headers.get("X-Flow-Cache") == "HIT"

    # 3. a6api async POST /v1/images/generations/async -> GET /v1/images/tasks/{id}
    async_sub = client.post(
        "/v1/images/generations/async",
        json={"model": "gemini-nano-banana-2.1", "prompt": "Wide banner", "aspect_ratio": "4:1"},
        headers={"Authorization": "Bearer tok-18"},
    )
    assert async_sub.status_code == 202
    task_id = async_sub.get_json()["task_id"]
    for _ in range(20):
        poll = client.get(f"/v1/images/tasks/{task_id}", headers={"Authorization": "Bearer tok-18"}).get_json()
        if poll["status"] == "completed":
            break
        time.sleep(0.05)
    assert poll["status"] == "completed"
    assert poll["image_url"].endswith(".png")

    # 4. OpenAI Chat Completions POST /v1/chat/completions with google.image_config
    chat_resp = client.post(
        "/v1/chat/completions",
        json={
            "model": "gemini-nano-banana-2.1",
            "messages": [{"role": "user", "content": "Cyberpunk skyline"}],
            "google": {"image_config": {"aspect_ratio": "21:9"}},
        },
        headers={"Authorization": "Bearer tok-18"},
    )
    assert chat_resp.status_code == 200
    assert "![Generated Image 1]" in chat_resp.get_json()["choices"][0]["message"]["content"]
    assert fake_tr.calls[-1][2]["aspect_ratio"] == "21:9"

    # 5. Nano Banana 3 official Gemini API model (`gemini-nano-banana-3`) supports extended 8:1 banner ratio
    nb3_resp = client.post(
        "/v1beta/models/gemini-nano-banana-3:generateContent",
        json={
            "contents": [{"parts": [{"text": "Panoramic mountain sunrise"}]}],
            "generationConfig": {"imageConfig": {"aspectRatio": "8:1"}},
        },
        headers={"x-goog-api-key": "tok-18"},
    )
    assert nb3_resp.status_code == 200
    assert nb3_resp.get_json()["modelVersion"] == "gemini-nano-banana-3"
    assert fake_tr.calls[-1][2]["model"] == "gemini-nano-banana-3"
    assert fake_tr.calls[-1][2]["aspect_ratio"] == "8:1"


def test_default_image_maintenance_mode_returns_400_across_all_protocols(tmp_path, monkeypatch):
    cfg = _adapter_cfg()  # default: image_generation_enabled=False
    assert cfg.image_generation_enabled is False
    store = JobStore(tmp_path / "data_maint")
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _r: store)
    adapter_client = create_app(cfg).test_client()

    hub_cfg = HubConfig(
        host="127.0.0.1",
        port=18100,
        cluster_secret="sec-123",
        universal_keys=("tok-18",),
        nodes=(NodeTarget("mac", "http://127.0.0.1:28111"),),
        accounts=(RegisteredAccount("mac", 18, "tok-18", "[MAC] Flow 18", 1, True),),
        cache_dir=tmp_path / "hub-cache-maint",
        db_path=tmp_path / "hub-maint.sqlite3",
    )
    assert hub_cfg.image_generation_enabled is False
    hub_client = create_hub_app(hub_cfg, start_background=False).test_client()

    for client in (adapter_client, hub_client):
        # 1. OpenAI sync /v1/images/generations & /v1/images/edits (with or without explicit model)
        for path, body in (
            ("/v1/images/generations", {"model": "gemini-nano-banana-3", "prompt": "a cat"}),
            ("/v1/images/generations", {"prompt": "a cat"}),
            ("/v1/images/edits", {"model": "gemini-nano-banana-2.1", "prompt": "edit"}),
            ("/v1/images/generations/async", {"model": "gemini-3.1-flash-lite-image", "prompt": "banner"}),
            ("/v1/chat/completions", {"model": "gemini-nano-banana-3", "messages": [{"role": "user", "content": "cat"}]}),
            ("/v1/videos", {"model": "gemini-nano-banana-3", "prompt": "cat"}),
            ("/v1/video/generations", {"model": "dall-e-3", "prompt": "cat"}),
        ):
            resp = client.post(path, json=body, headers={"Authorization": "Bearer tok-18"})
            assert resp.status_code == 400, f"Expected 400 on {path}, got {resp.status_code}"
            err = resp.get_json()["error"]
            assert err["code"] == "image_generation_maintenance"
            assert "维护中" in err["message"]

        # 2. Gemini Official :generateContent & :predictLongRunning with image model
        for gpath in (
            "/v1beta/models/gemini-nano-banana-3:generateContent",
            "/v1beta/models/gemini-3-pro-image:streamGenerateContent",
            "/v1beta/models/gemini-nano-banana-3:predictLongRunning",
        ):
            gresp = client.post(
                gpath,
                json={"contents": [{"parts": [{"text": "cat"}]}]},
                headers={"x-goog-api-key": "tok-18"},
            )
            assert gresp.status_code == 400, f"Expected 400 on {gpath}, got {gresp.status_code}"
            assert "维护中" in gresp.get_json()["error"]["message"]

        # 3. Direct lookup of an image model returns 400 maintenance
        mresp = client.get("/v1/models/gemini-nano-banana-3", headers={"Authorization": "Bearer tok-18"})
        assert mresp.status_code == 400
        assert "维护中" in mresp.get_json()["error"]["message"]


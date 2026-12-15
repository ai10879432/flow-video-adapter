from __future__ import annotations

import asyncio
import base64
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from gflow_cli.api.video import Aspect, Mode, VideoModel

from flow_adapter.app import create_app
from flow_adapter.config import Account, Config
from flow_adapter.extension_backend import ExtensionBackend
from flow_adapter.gflow_compat import (
    _clear_stale_frame_chips,
    _upload_text_with_browser_fallback,
)
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker, _attach_flow_rpc_diagnostics


PNG_BYTES = b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR" + b"\x00" * 32
JPEG_BYTES = b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01" + b"\x00" * 32
PNG_B64 = base64.b64encode(PNG_BYTES).decode("ascii")
JPEG_B64 = base64.b64encode(JPEG_BYTES).decode("ascii")


@pytest.fixture(autouse=True)
def isolate_app_jobs(tmp_path, monkeypatch):
    monkeypatch.setattr(
        "flow_adapter.app.JobStore", lambda _root: JobStore(tmp_path / "app-data")
    )


def _make_config() -> Config:
    return Config(
        host="127.0.0.1",
        port=18110,
        ixbrowser_api="http://127.0.0.1:53200",
        accounts=(Account(1, "test-token", "test", project_id="proj-1"),),
        poll_timeout_seconds=10,
        submission_timeout_seconds=1,
    )


def test_gemini_frames_first_frame_only_routes_to_i2v(tmp_path, monkeypatch):
    cfg = _make_config()
    created_jobs = []
    monkeypatch.setattr(
        FlowWorker, "start", lambda self, job, account: created_jobs.append(job)
    )
    client = create_app(cfg).test_client()

    payload = {
        "model": "omni-1.2-flash",
        "instances": [
            {
                "prompt": "Camera slowly pushes into the cabin",
                "image": {
                    "bytesBase64Encoded": PNG_B64,
                    "mimeType": "image/png",
                },
            }
        ],
        "parameters": {
            "aspectRatio": "9:16",
            "resolution": "720p",
            "durationSeconds": 12,
            "sampleCount": 1,
        },
    }
    resp = client.post(
        "/v1/videos/generations",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 202
    job = created_jobs[-1]
    assert job.request["mode"] == "i2v"
    assert job.request["duration"] == 12
    assert job.request["aspect_ratio"] == "9:16"
    assert job.request["resolution"] == "720p"
    assert "lastFrame" not in job.request

    captured = {}
    worker = FlowWorker(cfg, JobStore(tmp_path / "worker-store"))
    monkeypatch.setattr(worker.ix, "open", lambda _: object())

    def capture(**kwargs):
        captured.update(kwargs)
        raise ValueError("stop after request construction")

    monkeypatch.setattr("flow_adapter.worker.GenerateVideoRequest", capture)
    asyncio.run(worker._run(job, cfg.accounts[0]))

    assert captured["mode"] is Mode.I2V
    assert captured["aspect"] is Aspect.PORTRAIT
    assert captured["model"] is VideoModel.OMNI_1_2_FLASH
    assert captured["duration"] == 12
    assert captured["resolution"] == "720p"
    assert isinstance(captured["start_image"], Path)
    assert captured["start_image"].suffix == ".png"
    assert captured["start_image"].read_bytes() == PNG_BYTES
    assert captured["end_image"] is None
    assert captured["reference_images"] == ()


def test_gemini_frames_first_and_last_frame_routes_to_i2v_interpolation(tmp_path, monkeypatch):
    cfg = _make_config()
    created_jobs = []
    monkeypatch.setattr(
        FlowWorker, "start", lambda self, job, account: created_jobs.append(job)
    )
    client = create_app(cfg).test_client()

    payload = {
        "model": "omni-1.2-flash",
        "instances": [
            {
                "prompt": "Smooth transition from dawn to dusk",
                "image": {
                    "bytesBase64Encoded": PNG_B64,
                    "mimeType": "image/png",
                },
                "lastFrame": {
                    "bytesBase64Encoded": JPEG_B64,
                    "mimeType": "image/jpeg",
                },
            }
        ],
        "parameters": {
            "aspectRatio": "16:9",
            "resolution": "720p",
            "durationSeconds": 10,
        },
    }
    resp = client.post(
        "/v1/videos",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 202
    job = created_jobs[-1]
    assert job.request["mode"] == "i2v"
    assert "image" in job.request
    assert "lastFrame" in job.request

    captured = {}
    worker = FlowWorker(cfg, JobStore(tmp_path / "worker-store"))
    monkeypatch.setattr(worker.ix, "open", lambda _: object())

    def capture(**kwargs):
        captured.update(kwargs)
        raise ValueError("stop after request construction")

    monkeypatch.setattr("flow_adapter.worker.GenerateVideoRequest", capture)
    asyncio.run(worker._run(job, cfg.accounts[0]))

    assert captured["mode"] is Mode.I2V
    assert captured["aspect"] is Aspect.LANDSCAPE
    assert captured["duration"] == 10
    assert captured["start_image"].suffix == ".png"
    assert captured["start_image"].read_bytes() == PNG_BYTES
    assert captured["end_image"].suffix == ".jpg"
    assert captured["end_image"].read_bytes() == JPEG_BYTES
    assert captured["reference_images"] == ()


def test_gemini_sdk_flat_and_config_shape_for_frames_and_inline_data(tmp_path, monkeypatch):
    cfg = _make_config()
    created_jobs = []
    monkeypatch.setattr(
        FlowWorker, "start", lambda self, job, account: created_jobs.append(job)
    )
    client = create_app(cfg).test_client()

    payload = {
        "model": "omni-flash",
        "prompt": "A paper lantern rises into the night sky",
        "image": {
            "inlineData": {
                "data": PNG_B64,
                "mimeType": "image/png",
            }
        },
        "config": {
            "last_frame": {
                "image_bytes": JPEG_B64,
                "mime_type": "image/jpeg",
            },
            "aspect_ratio": "9:16",
            "duration_seconds": 8,
            "resolution": "720p",
        },
    }
    resp = client.post(
        "/v1/videos/generations",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 202
    job = created_jobs[-1]
    assert job.request["mode"] == "i2v"
    assert job.request["duration"] == 8
    assert job.request["aspect_ratio"] == "9:16"


def test_gemini_reference_images_ingredients_mode_compatibility(tmp_path, monkeypatch):
    cfg = _make_config()
    created_jobs = []
    monkeypatch.setattr(
        FlowWorker, "start", lambda self, job, account: created_jobs.append(job)
    )
    client = create_app(cfg).test_client()

    payload = {
        "model": "omni-1.2-flash",
        "instances": [
            {
                "prompt": "Character walks through neon street",
                "referenceImages": [
                    {
                        "referenceType": "asset",
                        "image": {
                            "bytesBase64Encoded": PNG_B64,
                            "mimeType": "image/png",
                        },
                    },
                    {
                        "referenceType": "STYLE",
                        "image": {
                            "bytesBase64Encoded": JPEG_B64,
                            "mimeType": "image/jpeg",
                        },
                    },
                ],
            }
        ],
        "parameters": {
            "aspectRatio": "9:16",
            "durationSeconds": 10,
            "resolution": "720p",
        },
    }
    resp = client.post(
        "/v1/videos/generations",
        json=payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 202
    job = created_jobs[-1]
    assert job.request["mode"] == "r2v"

    captured = {}
    worker = FlowWorker(cfg, JobStore(tmp_path / "worker-store"))
    monkeypatch.setattr(worker.ix, "open", lambda _: object())

    def capture(**kwargs):
        captured.update(kwargs)
        raise ValueError("stop after request construction")

    monkeypatch.setattr("flow_adapter.worker.GenerateVideoRequest", capture)
    asyncio.run(worker._run(job, cfg.accounts[0]))

    assert captured["mode"] is Mode.R2V
    assert captured["start_image"] is None
    assert captured["end_image"] is None
    assert len(captured["reference_images"]) == 2
    assert captured["reference_images"][0].read_bytes() == PNG_BYTES
    assert captured["reference_images"][1].read_bytes() == JPEG_BYTES


@pytest.mark.parametrize(
    "bad_payload,expected_substring",
    [
        (
            {
                "model": "omni-1.2-flash",
                "instances": [
                    {
                        "prompt": "Missing first frame",
                        "lastFrame": {"bytesBase64Encoded": JPEG_B64, "mimeType": "image/jpeg"},
                    }
                ],
            },
            "image (first frame) is required",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Explicit frames mode without image",
                "mode": "frames",
            },
            "image (first frame) is required",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Mixing frames and referenceImages",
                "image": {"bytesBase64Encoded": PNG_B64, "mimeType": "image/png"},
                "referenceImages": [
                    {
                        "referenceType": "asset",
                        "image": {"bytesBase64Encoded": JPEG_B64, "mimeType": "image/jpeg"},
                    }
                ],
            },
            "cannot be combined",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Omni 1.2 end frame > 10s",
                "image": {"bytesBase64Encoded": PNG_B64, "mimeType": "image/png"},
                "lastFrame": {"bytesBase64Encoded": JPEG_B64, "mimeType": "image/jpeg"},
                "durationSeconds": 12,
            },
            "3 to 10 seconds",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Invalid base64",
                "image": {"bytesBase64Encoded": "not-valid-base64!!!", "mimeType": "image/png"},
            },
            "invalid base64",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Unsupported GCS URI",
                "image": {"gcsUri": "gs://my-bucket/frame.png"},
            },
            "gs://",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Bad referenceType",
                "referenceImages": [
                    {
                        "referenceType": "audio",
                        "image": {"bytesBase64Encoded": PNG_B64, "mimeType": "image/png"},
                    }
                ],
            },
            "referenceType",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Unsupported aspectRatio",
                "aspectRatio": "4:3",
            },
            "aspectRatio",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "prompt": "Unsupported sampleCount",
                "parameters": {"sampleCount": 2},
            },
            "sampleCount",
        ),
        (
            {
                "model": "omni-1.2-flash",
                "instances": [],
            },
            "instances",
        ),
    ],
)
def test_gemini_validation_rejects_invalid_requests(monkeypatch, bad_payload, expected_substring):
    cfg = _make_config()
    monkeypatch.setattr(
        FlowWorker, "start", lambda *_: pytest.fail("worker must not start on 400")
    )
    resp = create_app(cfg).test_client().post(
        "/v1/videos/generations",
        json=bad_payload,
        headers={"Authorization": "Bearer test-token"},
    )
    assert resp.status_code == 400
    assert expected_substring in resp.get_json()["error"]["message"]


def test_gemini_v1beta_predict_long_running_lifecycle_and_auth(tmp_path, monkeypatch):
    cfg = _make_config()
    store = JobStore(tmp_path / "gemini-v1beta")
    monkeypatch.setattr("flow_adapter.app.JobStore", lambda _: store)
    monkeypatch.setattr(FlowWorker, "start", lambda self, job, account: None)
    client = create_app(cfg).test_client()

    create_resp = client.post(
        "/v1beta/models/omni-1.2-flash:predictLongRunning",
        json={
            "instances": [
                {
                    "prompt": "Ocean waves hitting basalt cliffs",
                    "image": {"bytesBase64Encoded": PNG_B64, "mimeType": "image/png"},
                    "lastFrame": {"bytesBase64Encoded": JPEG_B64, "mimeType": "image/jpeg"},
                }
            ],
            "parameters": {
                "aspectRatio": "16:9",
                "resolution": "720p",
                "durationSeconds": 8,
            },
        },
        headers={"x-goog-api-key": "test-token"},
    )
    assert create_resp.status_code == 200
    op = create_resp.get_json()
    assert op["done"] is False
    assert op["name"].startswith("models/omni-1.2-flash/operations/flow-")
    job_id = op["name"].rsplit("/", 1)[-1]

    running_resp = client.get(f"/v1beta/{op['name']}", headers={"x-goog-api-key": "test-token"})
    assert running_resp.status_code == 200
    assert running_resp.get_json()["done"] is False

    mp4_file = tmp_path / "out.mp4"
    mp4_bytes = b"\x00\x00\x00\x20ftypisom" + b"v" * 64
    mp4_file.write_bytes(mp4_bytes)
    job = store.get(job_id)
    job.status = "done"
    job.progress = 100
    job.video_path = str(mp4_file)
    store.save(job)

    done_resp = client.get(f"/v1beta/operations/{job_id}?key=test-token")
    assert done_resp.status_code == 200
    done_payload = done_resp.get_json()
    assert done_payload["done"] is True
    video_uri = done_payload["response"]["generateVideoResponse"]["generatedSamples"][0]["video"]["uri"]
    assert f"/v1beta/files/{job_id}:download?alt=media" in video_uri

    dl_path = video_uri.split("http://localhost", 1)[-1]
    dl_resp = client.get(f"{dl_path}&key=test-token")
    assert dl_resp.status_code == 200
    assert dl_resp.data == mp4_bytes

    status_v1 = client.get(f"/v1/videos/{job_id}", headers={"x-goog-api-key": "test-token"}).get_json()
    assert status_v1["video"]["duration"] == 8


def test_job_store_redacts_frames_and_nested_gemini_payload_without_mutating_memory(tmp_path):
    store = JobStore(tmp_path / "redact-store")
    in_memory_req = {
        "model": "omni-1.2-flash",
        "prompt": "test",
        "mode": "i2v",
        "image": {"bytesBase64Encoded": PNG_B64, "mimeType": "image/png"},
        "lastFrame": {"bytesBase64Encoded": JPEG_B64, "mimeType": "image/jpeg"},
        "instances": [
            {
                "prompt": "test",
                "image": {"bytesBase64Encoded": PNG_B64},
                "lastFrame": {"bytesBase64Encoded": JPEG_B64},
            }
        ],
    }
    job = store.create(1, in_memory_req)

    disk_json = json.loads((tmp_path / "redact-store" / "jobs" / f"{job.id}.json").read_text(encoding="utf-8"))
    assert disk_json["request"]["image"] == {"omitted": True}
    assert disk_json["request"]["lastFrame"] == {"omitted": True}
    assert disk_json["request"]["instances"][0]["image"] == {"omitted": True}
    assert disk_json["request"]["instances"][0]["lastFrame"] == {"omitted": True}
    assert job.request["image"]["bytesBase64Encoded"] == PNG_B64
    assert job.request["lastFrame"]["bytesBase64Encoded"] == JPEG_B64


def test_bare_url_nprqif_interpolation_submit_recovers_body_and_logs_diagnostics():
    body_payload = ")]}'\n\n50\n[[\"wrb.fr\",\"nprQif\",\"[\\\"wf-1\\\",\\\"proj-1\\\"]\",null,null,null,\"generic\"]]\n"

    class FakePage:
        def __init__(self):
            self.listeners = {}

        def on(self, event, callback):
            self.listeners[event] = callback

        def remove_listener(self, event, callback):
            del self.listeners[event]

        async def wait_for_function(self, _finder, *, arg, timeout):
            assert arg["rpc"] == "nprQif"
            assert arg["bucket"] == "__flowAdapterSubmitReplies"
            return SimpleNamespace(json_value=lambda: asyncio.sleep(0, result=body_payload))

    page = FakePage()
    req = SimpleNamespace(
        url="https://flow.google.com/_/LabsTailwindUi/data/batchexecute?hl=en",
        post_data='f.req=%5B%5B%5B%22nprQif%22%2C%22%5B1%5D%22%2Cnull%2C%22generic%22%5D%5D%5D',
        frame=SimpleNamespace(page=page),
    )
    resp = SimpleNamespace(
        url=req.url,
        request=req,
        status=200,
    )

    async def lost_body(_response):
        raise RuntimeError("Protocol error (Network.getResponseBody): No data found")

    recovered = asyncio.run(_upload_text_with_browser_fallback(lost_body, resp))
    assert "nprQif" in recovered

    detach = _attach_flow_rpc_diagnostics(page, job_id="flow-1", profile_id=13)
    page.listeners["request"](req)
    page.listeners["response"](resp)
    detach()


def test_clear_stale_frame_chips_and_extension_backend_guard():
    state = {"bound": 1, "cleared": False}

    class BoundLocator:
        async def count(self):
            return state["bound"]

    class ClearButtonLocator:
        @property
        def first(self):
            return self

        async def count(self):
            return 1

        async def click(self, timeout=5000):
            state["bound"] = 0
            state["cleared"] = True

    class FakePage:
        def locator(self, selector):
            if "chip-container" in selector:
                return BoundLocator()
            if "clear-button" in selector:
                return ClearButtonLocator()
            raise AssertionError(selector)

        async def wait_for_function(self, _fn, timeout=5000):
            assert state["bound"] == 0

    asyncio.run(_clear_stale_frame_chips(FakePage()))
    assert state["cleared"] is True

    ext = ExtensionBackend(extension_id="ext", downloads_root=Path("."))
    with pytest.raises(RuntimeError, match="gflow-cli"):
        asyncio.run(ext.prepare(None, {"mode": "i2v", "prompt": "hi"}, "flow-1"))


def test_webp_gif_bmp_inputs_auto_transcode_to_deterministic_png(tmp_path: Path):
    import hashlib
    import io
    from PIL import Image
    from flow_adapter.gemini_video import decode_image_input

    # 1. RGBA WebP (including mislabeled as image/jpeg) -> lossless RGBA .png with deterministic SHA-256
    buf_webp = io.BytesIO()
    img_rgba = Image.new("RGBA", (48, 32), (20, 140, 240, 180))
    img_rgba.save(buf_webp, format="WEBP", lossless=True)
    webp_b64 = base64.b64encode(buf_webp.getvalue()).decode("ascii")

    out1 = decode_image_input(
        f"data:image/webp;base64,{webp_b64}",
        tmp_path / "ref-1",
        field_name="referenceImages[0]",
    )
    out2 = decode_image_input(
        {"bytesBase64Encoded": webp_b64, "mimeType": "image/jpeg"},
        tmp_path / "ref-2",
        field_name="referenceImages[1]",
    )
    assert out1.suffix == ".png"
    assert out2.suffix == ".png"
    assert out1.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")
    assert hashlib.sha256(out1.read_bytes()).hexdigest() == hashlib.sha256(out2.read_bytes()).hexdigest()
    with Image.open(out1) as decoded_png:
        assert decoded_png.format == "PNG"
        assert decoded_png.size == (48, 32)
        assert decoded_png.mode == "RGBA"

    # 2. GIF & BMP -> normalized .png
    for fmt in ("GIF", "BMP"):
        buf = io.BytesIO()
        Image.new("RGB", (24, 24), (200, 80, 40)).save(buf, format=fmt)
        b64 = base64.b64encode(buf.getvalue()).decode("ascii")
        out = decode_image_input(b64, tmp_path / f"img-{fmt.lower()}", field_name="image")
        assert out.suffix == ".png"
        assert out.read_bytes().startswith(b"\x89PNG\r\n\x1a\n")

    # 3. Native magic-byte PNG and JPEG pass through untouched without altering bytes
    p_png = decode_image_input(PNG_B64, tmp_path / "native-png", field_name="image")
    p_jpg = decode_image_input(JPEG_B64, tmp_path / "native-jpg", field_name="lastFrame")
    assert p_png.suffix == ".png" and p_png.read_bytes() == PNG_BYTES
    assert p_jpg.suffix == ".jpg" and p_jpg.read_bytes() == JPEG_BYTES


def test_oversized_opaque_png_compacts_to_jpeg_while_transparent_png_preserves_alpha(tmp_path: Path):
    import io
    import os
    from PIL import Image
    from flow_adapter.gemini_video import decode_image_input, normalize_video_request

    # 1. Build a ~1.3 MB opaque RGB PNG (2400x1600 high-entropy raster)
    raw_rgb = os.urandom(2400 * 1600 * 3)
    opaque_img = Image.frombytes("RGB", (2400, 1600), raw_rgb)
    buf_opaque = io.BytesIO()
    opaque_img.save(buf_opaque, format="PNG", compress_level=1)
    opaque_png_bytes = buf_opaque.getvalue()
    assert len(opaque_png_bytes) > 1_200_000
    opaque_b64 = base64.b64encode(opaque_png_bytes).decode("ascii")

    norm = normalize_video_request(
        {
            "model": "omni-1.2-flash",
            "prompt": "Animate mobile showcase",
            "image": f"data:image/png;base64,{opaque_b64}",
            "duration": 6,
        }
    )
    compacted_spec = norm["image"]
    assert isinstance(compacted_spec, str) and compacted_spec.startswith("data:image/jpeg;base64,")
    compacted_bytes = base64.b64decode(compacted_spec.split(",", 1)[1])
    assert len(compacted_bytes) < len(opaque_png_bytes) * 0.45

    decoded_path = decode_image_input(compacted_spec, tmp_path / "compacted-frame", field_name="image")
    assert decoded_path.suffix == ".jpg"
    with Image.open(decoded_path) as out_im:
        assert out_im.format == "JPEG"
        assert max(out_im.size) == 1920

    # 2. Genuine transparent RGBA PNG > 350 KB stays PNG with alpha channel preserved
    raw_rgba = bytearray(os.urandom(1200 * 900 * 4))
    raw_rgba[3] = 64  # genuine translucent pixel
    trans_img = Image.frombytes("RGBA", (1200, 900), bytes(raw_rgba))
    buf_trans = io.BytesIO()
    trans_img.save(buf_trans, format="PNG", compress_level=1)
    trans_bytes = buf_trans.getvalue()
    assert len(trans_bytes) > 360_000

    norm_ref = normalize_video_request(
        {
            "model": "omni-1.2-flash",
            "prompt": "Overlay transparent logo",
            "reference_images": [
                {
                    "image": {
                        "bytesBase64Encoded": base64.b64encode(trans_bytes).decode("ascii"),
                        "mimeType": "image/png",
                    },
                    "referenceType": "asset",
                }
            ],
        }
    )
    ref0 = norm_ref["reference_images"][0]
    assert ref0["referenceType"] == "asset"
    assert ref0["image"]["mimeType"] == "image/png"



from __future__ import annotations

from pathlib import Path
import subprocess

import pytest

from flow_adapter import watermark_remover
from flow_adapter.config import Account, Config
from flow_adapter.download_recovery import _validate_mp4
from flow_adapter.jobs import JobStore
from flow_adapter.worker import FlowWorker


def test_geometry_scales_proportionally_and_stays_even():
    assert watermark_remover.geometry_for_resolution(720, 1280) == (96, 72)
    assert watermark_remover.geometry_for_resolution(1280, 720) == (96, 72)
    assert watermark_remover.geometry_for_resolution(640, 360) == (48, 36)
    assert watermark_remover.geometry_for_resolution(360, 640) == (48, 36)
    assert watermark_remover.geometry_for_resolution(1080, 1920) == (144, 108)
    assert watermark_remover.geometry_for_resolution(1920, 1080) == (144, 108)


def test_enabled_respects_env_and_config(monkeypatch):
    monkeypatch.delenv("FLOW_REMOVE_WATERMARK", raising=False)
    assert watermark_remover.enabled(True) is True
    assert watermark_remover.enabled(False) is False

    monkeypatch.setenv("FLOW_REMOVE_WATERMARK", "0")
    assert watermark_remover.enabled(True) is False

    monkeypatch.setenv("FLOW_REMOVE_WATERMARK", "1")
    assert watermark_remover.enabled(False) is True


def test_stub_mp4_passes_through_untouched(tmp_path):
    src = tmp_path / "stub.mp4"
    dst = tmp_path / "out.mp4"
    payload = b"\0\0\0\x20ftypisom" + b"x" * 24
    src.write_bytes(payload)

    res = watermark_remover.remove_visible_watermark(src, dst)
    assert res.detected is False
    assert res.removed is False
    assert dst.read_bytes() == payload


def test_worker_publish_video_falls_back_to_copy_on_unexpected_error(tmp_path, monkeypatch):
    account = Account(1, "token", "test", project_id="project")
    store = JobStore(tmp_path)
    worker = FlowWorker(Config("localhost", 1, "unused", (account,), 60, 60, remove_watermark=True), store)

    src = tmp_path / "raw.mp4"
    dst = store.videos_dir / "job-1.mp4"
    src.write_bytes(b"\0\0\0\x18ftypmp42\0\0\0\x08moov\0\0\0\x08mdat")

    def boom(*_args, **_kwargs):
        raise RuntimeError("simulated ffmpeg failure")

    monkeypatch.setattr(watermark_remover, "remove_visible_watermark", boom)
    worker._publish_video(src, dst, job_id="job-1", profile_id=1)
    assert dst.read_bytes() == src.read_bytes()


def test_end_to_end_synthetic_mp4_detection_removal_and_idempotency(tmp_path):
    ffmpeg_bin, ffprobe_bin = watermark_remover.resolve_ffmpeg_binaries()
    if not ffmpeg_bin or not ffprobe_bin:
        pytest.skip("ffmpeg/ffprobe not installed")

    vw, vh = 640, 360
    n_frames = 12
    frame_sz = (vw * vh * 3) // 2
    u_base = vw * vh
    v_base = u_base + (vw // 2) * (vh // 2)

    # Build a clean gradient yuv420p stream
    clean_frames = bytearray()
    for f in range(n_frames):
        buf = bytearray(frame_sz)
        for y in range(vh):
            row = y * vw
            for x in range(vw):
                buf[row + x] = 45 + ((x + y + f * 3) % 90)
        for p in range(u_base, v_base):
            buf[p] = 110
        for p in range(v_base, frame_sz):
            buf[p] = 148
        clean_frames.extend(buf)

    clean_mp4 = tmp_path / "clean.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "yuv420p",
            "-s",
            f"{vw}x{vh}",
            "-r",
            "24",
            "-i",
            "pipe:0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.5",
            "-shortest",
            "-c:v",
            "libx264",
            "-crf",
            "14",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(clean_mp4),
        ],
        input=bytes(clean_frames),
        check=True,
    )

    # 1. Clean video must NOT be re-encoded
    clean_out = tmp_path / "clean_out.mp4"
    clean_res = watermark_remover.remove_visible_watermark(clean_mp4, clean_out)
    assert clean_res.detected is False
    assert clean_res.removed is False
    assert clean_out.read_bytes() == clean_mp4.read_bytes()

    # 2. Apply forward sparkle watermark at canonical 360p (size=48, margin=36 -> x0=556, y0=276)
    ay48, auv24 = watermark_remover._resampled_masks(48)
    x0, y0 = vw - 36 - 48, vh - 36 - 48
    wm_frames = bytearray(clean_frames)
    for f in range(n_frames):
        base = f * frame_sz
        for y in range(48):
            r_off = base + (y0 + y) * vw + x0
            for x in range(48):
                a = ay48[y][x]
                if a > 0.0:
                    orig_y = wm_frames[r_off + x]
                    wm_frames[r_off + x] = min(255, max(0, int(round(235.0 * a + (1.0 - a) * orig_y))))
        uv_w = vw // 2
        ux0, uy0 = x0 // 2, y0 // 2
        for y in range(24):
            off = (uy0 + y) * uv_w + ux0
            for x in range(24):
                a = auv24[y][x]
                if a > 0.0:
                    u_idx = base + u_base + off + x
                    v_idx = base + v_base + off + x
                    wm_frames[u_idx] = min(255, max(0, int(round(128.0 * a + (1.0 - a) * wm_frames[u_idx]))))
                    wm_frames[v_idx] = min(255, max(0, int(round(128.0 * a + (1.0 - a) * wm_frames[v_idx]))))

    wm_mp4 = tmp_path / "watermarked.mp4"
    subprocess.run(
        [
            ffmpeg_bin,
            "-y",
            "-v",
            "error",
            "-f",
            "rawvideo",
            "-pix_fmt",
            "yuv420p",
            "-s",
            f"{vw}x{vh}",
            "-r",
            "24",
            "-i",
            "pipe:0",
            "-f",
            "lavfi",
            "-i",
            "sine=frequency=440:duration=0.5",
            "-shortest",
            "-c:v",
            "libx264",
            "-crf",
            "16",
            "-pix_fmt",
            "yuv420p",
            "-c:a",
            "aac",
            str(wm_mp4),
        ],
        input=bytes(wm_frames),
        check=True,
    )

    restored_mp4 = tmp_path / "restored.mp4"
    wm_res = watermark_remover.remove_visible_watermark(wm_mp4, restored_mp4)
    assert wm_res.detected is True
    assert wm_res.removed is True
    assert wm_res.score > 0.75
    assert (wm_res.x0, wm_res.y0) == (556, 276)
    assert wm_res.size == 48
    assert wm_res.frames == n_frames
    _validate_mp4(restored_mp4)

    # Audio track must still be present
    probe = subprocess.check_output(
        [ffprobe_bin, "-v", "error", "-select_streams", "a:0", "-show_entries", "stream=codec_name", "-of", "csv=p=0", str(restored_mp4)],
        text=True,
    ).strip()
    assert probe == "aac"

    # 3. Second pass must detect no remaining watermark (idempotent)
    pass2_mp4 = tmp_path / "restored_pass2.mp4"
    pass2_res = watermark_remover.remove_visible_watermark(restored_mp4, pass2_mp4)
    assert pass2_res.detected is False
    assert pass2_res.removed is False
    assert pass2_res.score < 0.35

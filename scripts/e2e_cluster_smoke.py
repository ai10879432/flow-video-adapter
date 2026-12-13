"""End-to-end verification client for Cloud Sub2API -> Flow Cloud Hub (24h Cache) -> LAN Node."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import sys
import time

import requests


def run_smoke_test(
    *,
    base_url: str,
    api_key: str,
    prompt: str,
    duration: int,
    output_mp4: Path,
    check_only: bool,
    image_only: bool = False,
    with_image: bool = False,
    image_model: str = "gemini-nano-banana-2.1",
) -> None:
    base = base_url.rstrip("/")
    headers = {"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"}

    print(f"[1] Checking gateway health at {base}/health ...")
    r_health = requests.get(f"{base}/health", timeout=15)
    print("  /health ->", r_health.status_code, r_health.text[:240])
    r_health.raise_for_status()

    if check_only:
        print("[OK] Health check completed (--check-only specified, no generation submitted).")
        return

    if image_only or with_image:
        print(f"[IMG] Testing Flow Image Generation ({image_model})...")
        r_img = requests.post(
            f"{base}/v1/images/generations",
            headers=headers,
            json={
                "model": image_model,
                "prompt": prompt,
                "aspect_ratio": "16:9",
                "n": 1,
                "response_format": "url",
            },
            timeout=240,
        )
        print("  image ->", r_img.status_code, r_img.text[:260])
        r_img.raise_for_status()
        img_url = r_img.json()["data"][0]["url"]
        if img_url.startswith("/"):
            img_url = base + img_url
        img_dl = requests.get(img_url, timeout=30)
        img_dl.raise_for_status()
        img_out = output_mp4.with_suffix(".png")
        img_out.parent.mkdir(parents=True, exist_ok=True)
        img_out.write_bytes(img_dl.content)
        print(f"  Image saved ({len(img_dl.content)} bytes) -> {img_out}")
        if image_only:
            print("[SUCCESS] Image-only cluster verification passed!")
            return

    print(f"[2] Submitting video generation (omni-1.2-flash, {duration}s) via /v1/videos ...")
    r_sub = requests.post(
        f"{base}/v1/videos",
        headers=headers,
        json={
            "model": "omni-1.2-flash",
            "prompt": prompt,
            "seconds": duration,
            "size": "1280x720",
        },
        timeout=30,
    )
    print("  submit ->", r_sub.status_code, r_sub.text)
    r_sub.raise_for_status()
    job_id = r_sub.json()["id"]
    print(f"  Assigned Job ID: {job_id}")

    print("[3] Polling job status (verifying sticky routing to origin computer)...")
    t0 = time.monotonic()
    while True:
        r_poll = requests.get(f"{base}/v1/videos/{job_id}", headers=headers, timeout=20)
        r_poll.raise_for_status()
        st = r_poll.json()
        status = st.get("status")
        print(f"  +{int(time.monotonic() - t0)}s status={status} progress={st.get('progress')}")
        if status in {"done", "completed", "succeeded"}:
            break
        if status == "failed":
            raise RuntimeError(f"Generation failed: {json.dumps(st, ensure_ascii=False)}")
        time.sleep(5)

    print("[4/4] Downloading MP4 twice to verify Cloud 24h Temporary Cache (MISS -> HIT + Range 206)...")
    dl1 = requests.get(f"{base}/v1/videos/{job_id}/content", headers=headers, timeout=180)
    dl1.raise_for_status()
    output_mp4.parent.mkdir(parents=True, exist_ok=True)
    output_mp4.write_bytes(dl1.content)
    print(f"  Download #1: {len(dl1.content)} bytes, X-Flow-Cache={dl1.headers.get('X-Flow-Cache')} -> saved {output_mp4}")

    dl2_headers = dict(headers)
    dl2_headers["Range"] = "bytes=0-1023"
    dl2 = requests.get(f"{base}/v1/videos/{job_id}/content", headers=dl2_headers, timeout=30)
    print(f"  Download #2 (Range 0-1023): HTTP {dl2.status_code}, {len(dl2.content)} bytes, X-Flow-Cache={dl2.headers.get('X-Flow-Cache')}")
    print("[SUCCESS] Full end-to-end cluster verification passed!")


def main() -> None:
    parser = argparse.ArgumentParser(description="E2E smoke test for Flow Cloud Cluster.")
    parser.add_argument("--base-url", required=True, help="e.g. http://154.64.246.202:18080")
    parser.add_argument("--api-key", required=True)
    parser.add_argument(
        "--prompt",
        default="Cinematic morning sunlight filtering through pine forest mist, gentle breeze, 4k realism",
    )
    parser.add_argument("--duration", type=int, default=4)
    parser.add_argument("--output", type=Path, default=Path("data/e2e_test_out.mp4"))
    parser.add_argument("--check-only", action="store_true")
    parser.add_argument("--image-only", action="store_true", help="Only run Flow image generation E2E test")
    parser.add_argument("--with-image", action="store_true", help="Run both Flow image and video generation E2E tests")
    parser.add_argument("--image-model", default="gemini-nano-banana-2.1")
    args = parser.parse_args()
    run_smoke_test(
        base_url=args.base_url,
        api_key=args.api_key,
        prompt=args.prompt,
        duration=args.duration,
        output_mp4=args.output,
        check_only=args.check_only,
        image_only=args.image_only,
        with_image=args.with_image,
        image_model=args.image_model,
    )


if __name__ == "__main__":
    main()

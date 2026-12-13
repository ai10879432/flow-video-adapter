from __future__ import annotations

import base64
import argparse
import io
import json
import os
import time
from datetime import datetime
from pathlib import Path
from typing import Any

import requests
from PIL import Image, ImageDraw

from flow_adapter.sub2api import Sub2APIClient


BASE = os.environ.get("FLOW_TEST_BASE", "http://127.0.0.1:18080")
API = BASE + "/api/v1"
ENV = Path(r"D:\TikTokAIVideoFactory\sub2api\app.env")
OUT = Path(__file__).resolve().parents[1] / "data" / "gray-tests" / datetime.now().strftime("%Y%m%d-%H%M%S")


def unwrap(response: requests.Response) -> Any:
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", payload)


def make_ref(color: tuple[int, int, int], accent: tuple[int, int, int], label: str) -> str:
    image = Image.new("RGB", (1024, 576), color)
    draw = ImageDraw.Draw(image)
    draw.ellipse((330, 110, 690, 470), fill=accent)
    draw.rectangle((80, 70, 270, 500), fill=(245, 245, 245))
    draw.text((105, 265), label, fill=(20, 20, 20))
    buffer = io.BytesIO()
    image.save(buffer, format="PNG", optimize=True)
    return "data:image/png;base64," + base64.b64encode(buffer.getvalue()).decode("ascii")


def submit(api_key: str, body: dict[str, Any]) -> str:
    response = requests.post(
        BASE + "/v1/videos/generations",
        json=body,
        headers={"Authorization": f"Bearer {api_key}"},
        timeout=240,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"submit HTTP {response.status_code}: {response.text[:500]}")
    payload = response.json()
    request_id = payload.get("request_id") or payload.get("id")
    if not request_id:
        raise RuntimeError(f"submission returned no request id: {payload}")
    return str(request_id)


def await_video(api_key: str, request_id: str, name: str, model: str = "flow-omni") -> dict[str, Any]:
    headers = {"Authorization": f"Bearer {api_key}"}
    deadline = time.monotonic() + 20 * 60
    last_status = ""
    while time.monotonic() < deadline:
        response = requests.get(BASE + f"/v1/videos/{request_id}", params={"model": model}, headers=headers, timeout=60)
        if response.status_code >= 400:
            raise RuntimeError(f"poll HTTP {response.status_code}: {response.text[:500]}")
        payload = response.json()
        status = str(payload.get("status") or "").lower()
        if status != last_status:
            print(json.dumps({"case": name, "request_id": request_id, "status": status}, ensure_ascii=False), flush=True)
            last_status = status
        if status in {"done", "completed", "succeeded"}:
            video = requests.get(BASE + f"/v1/videos/{request_id}/content", params={"model": model}, headers=headers, timeout=180)
            video.raise_for_status()
            OUT.mkdir(parents=True, exist_ok=True)
            path = OUT / f"{name}.mp4"
            path.write_bytes(video.content)
            return {"case": name, "request_id": request_id, "status": "done", "path": str(path), "bytes": len(video.content)}
        if status in {"failed", "error", "cancelled"}:
            raise RuntimeError(f"generation failed: {json.dumps(payload, ensure_ascii=False)[:1000]}")
        time.sleep(10)
    raise TimeoutError(f"generation timed out: {request_id}")


def main(group_id: int = 2, case: str = "both", duration: int = 8, reference_count: int = 2) -> None:
    admin = Sub2APIClient(ENV, API)
    direct_token = os.environ.get("FLOW_TEST_TOKEN", "").strip()
    admin_token = admin._token() if not direct_token else ""
    admin_headers = {"Authorization": f"Bearer {admin_token}"} if admin_token else {}
    created: dict[str, Any] | None = None
    results: list[dict[str, Any]] = []
    try:
        if direct_token:
            api_key = direct_token
        else:
            created = unwrap(
                requests.post(
                    API + "/keys",
                    json={"name": "Flow gray test temporary", "group_id": group_id},
                    headers=admin_headers,
                    timeout=30,
                )
            )
            api_key = str(created.get("key") or created.get("api_key") or "")
        if not api_key:
            raise RuntimeError("temporary API key was not returned")

        if case in {"both", "t2v"}:
            t2v_id = submit(
                api_key,
                {
                    "model": "flow-omni",
                    "prompt": "A small red paper airplane glides slowly across a calm blue studio background, smooth cinematic camera movement, no text.",
                    "duration": duration,
                    "aspect_ratio": "16:9",
                },
            )
            results.append(await_video(api_key, t2v_id, "text-to-video"))

        palettes = [
            ((72, 126, 176), (220, 65, 60)),
            ((228, 185, 92), (60, 105, 190)),
            ((98, 166, 112), (205, 80, 155)),
            ((145, 105, 180), (238, 155, 55)),
            ((80, 165, 175), (190, 75, 70)),
            ((185, 120, 95), (75, 115, 205)),
            ((115, 145, 90), (205, 95, 170)),
        ]
        refs = [make_ref(*palettes[index], chr(65 + index)) for index in range(reference_count)]
        if case in {"both", "r2v"}:
            reference_case_name = f"{len(refs)}-reference-to-video"
            r2v_id = submit(
                api_key,
                {
                    "model": "flow-omni",
                    "prompt": "Use both reference compositions: the two colored circular objects gently orbit each other in a clean studio scene, smooth motion, no added text.",
                    "duration": duration,
                    "aspect_ratio": "16:9",
                    "reference_images": refs,
                },
            )
            results.append(await_video(api_key, r2v_id, reference_case_name))
    finally:
        if created and created.get("id"):
            requests.delete(API + f"/keys/{created['id']}", headers=admin_headers, timeout=30).raise_for_status()
    expected = 2 if case == "both" else 1
    print(json.dumps({"ok": len(results) == expected, "results": results}, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--group-id", type=int, default=2)
    parser.add_argument("--case", choices=("both", "t2v", "r2v"), default="both")
    parser.add_argument("--duration", type=int, choices=(4, 6, 8, 10), default=8)
    parser.add_argument("--reference-count", type=int, choices=range(1, 8), default=2)
    args = parser.parse_args()
    main(args.group_id, args.case, args.duration, args.reference_count)

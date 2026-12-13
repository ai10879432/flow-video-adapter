from __future__ import annotations

import argparse
import json
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime
from pathlib import Path

import requests

from flow_adapter.config import Account, load_config


BASE = "http://127.0.0.1:18110"
OUT = Path(__file__).resolve().parents[1] / "data" / "gray-tests" / datetime.now().strftime("%Y%m%d-%H%M%S-accounts")


def test_account(account: Account) -> dict[str, object]:
    if not account.project_id:
        raise RuntimeError(f"account {account.sub2api_account_id} has no Flow project")
    headers = {"Authorization": f"Bearer {account.token}"}
    response = requests.post(
        BASE + "/v1/videos/generations",
        headers=headers,
        json={
            "model": "omni-flash",
            "prompt": (
                "A single white paper boat floating gently on still blue water in a minimal studio scene, "
                "subtle smooth camera movement, clean background, no text."
            ),
            "duration": 8,
            "aspect_ratio": "16:9",
        },
        timeout=240,
    )
    if response.status_code >= 400:
        raise RuntimeError(f"submit HTTP {response.status_code}: {response.text[:300]}")
    request_id = str(response.json().get("request_id") or response.json().get("id") or "")
    if not request_id:
        raise RuntimeError("submission returned no request id")
    deadline = time.monotonic() + 20 * 60
    while time.monotonic() < deadline:
        status_response = requests.get(BASE + f"/v1/videos/{request_id}", headers=headers, timeout=60)
        status_response.raise_for_status()
        payload = status_response.json()
        status = str(payload.get("status") or "").lower()
        if status in {"done", "completed", "succeeded"}:
            video = requests.get(BASE + f"/v1/videos/{request_id}/content", headers=headers, timeout=180)
            video.raise_for_status()
            OUT.mkdir(parents=True, exist_ok=True)
            path = OUT / f"account-{account.sub2api_account_id}-profile-{account.profile_id}.mp4"
            path.write_bytes(video.content)
            return {
                "account_id": account.sub2api_account_id,
                "profile_id": account.profile_id,
                "request_id": request_id,
                "status": "done",
                "path": str(path),
                "bytes": len(video.content),
            }
        if status in {"failed", "error", "cancelled"}:
            raise RuntimeError(json.dumps(payload.get("error") or payload, ensure_ascii=False)[:500])
        time.sleep(10)
    raise TimeoutError(f"generation timed out: {request_id}")


def main(account_ids: list[int]) -> None:
    config = load_config()
    selected = []
    for account_id in account_ids:
        account = next((item for item in config.accounts if item.sub2api_account_id == account_id), None)
        if account is None:
            raise RuntimeError(f"Sub2API account {account_id} is not configured")
        selected.append(account)
    results: list[dict[str, object]] = []
    errors: list[dict[str, object]] = []
    with ThreadPoolExecutor(max_workers=len(selected)) as executor:
        pending = {executor.submit(test_account, account): account for account in selected}
        for future in as_completed(pending):
            account = pending[future]
            try:
                result = future.result()
                results.append(result)
                print(json.dumps(result, ensure_ascii=False), flush=True)
            except Exception as exc:
                error = {
                    "account_id": account.sub2api_account_id,
                    "profile_id": account.profile_id,
                    "status": "failed",
                    "error": str(exc)[:500],
                }
                errors.append(error)
                print(json.dumps(error, ensure_ascii=False), flush=True)
    print(json.dumps({"ok": not errors, "results": results, "errors": errors}, ensure_ascii=False), flush=True)
    if errors:
        raise SystemExit(1)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("account_ids", nargs="+", type=int)
    main(parser.parse_args().account_ids)

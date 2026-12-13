from __future__ import annotations

import argparse
import json
from pathlib import Path

import requests

from flow_adapter.config import CONFIG_PATH
from flow_adapter.sub2api import Sub2APIClient


BASE = "http://127.0.0.1:18080/api/v1"
ENV = Path(r"D:\TikTokAIVideoFactory\sub2api\app.env")


def main(profile_id: int, groups: list[int]) -> None:
    document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    account = next(item for item in document["accounts"] if int(item["profile_id"]) == profile_id)
    account_id = int(account["sub2api_account_id"])
    admin = Sub2APIClient(ENV, BASE)
    headers = {"Authorization": f"Bearer {admin._token()}"}
    body = {
        "name": account["name"],
        "notes": f"Google Flow Omni via IXBrowser profile {profile_id}",
        "type": "apikey",
        "credentials": {
            "api_key": account["token"],
            "base_url": "http://127.0.0.1:18110",
            "model_mapping": {
                "omni": "omni-flash",
                "omni-flash": "omni-flash",
                "flow-omni": "omni-flash",
                "flow-omni-flash": "omni-flash",
                "omni-1.2-flash": "omni-1.2-flash",
                "omni-1.2": "omni-1.2-flash",
                "flow-omni-1.2": "omni-1.2-flash",
                "flow-omni-1.2-flash": "omni-1.2-flash",
            },
        },
        "extra": {"grok_media_eligible": True, "quota_limit": 1050, "quota_used": 0},
        "concurrency": 1,
        "priority": 10,
        "rate_multiplier": 0,
        "group_ids": groups,
    }
    response = requests.put(f"{BASE}/admin/accounts/{account_id}", json=body, headers=headers, timeout=20)
    response.raise_for_status()
    print(json.dumps({"account_id": account_id, "profile_id": profile_id, "group_ids": groups}))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_id", type=int)
    parser.add_argument("group_ids", nargs="+", type=int)
    args = parser.parse_args()
    main(args.profile_id, args.group_ids)

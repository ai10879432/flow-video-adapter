from __future__ import annotations

import argparse
import json
import secrets
from pathlib import Path
from typing import Any

import requests

from flow_adapter.config import CONFIG_PATH, ensure_config
from flow_adapter.sub2api import Sub2APIClient


SUB2API_ENV = Path(r"D:\TikTokAIVideoFactory\sub2api\app.env")
BASE_URL = "http://127.0.0.1:18080/api/v1"
FLOW_GROUP_NAME = "flow"
UNIVERSAL_GROUP_NAME = "universal"


def unwrap(response: requests.Response) -> Any:
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", payload)


def main(profile_id: int | None = None) -> None:
    ensure_config()
    config_doc = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    if profile_id is not None and not any(int(item["profile_id"]) == profile_id for item in config_doc["accounts"]):
        config_doc["accounts"].append(
            {
                "profile_id": profile_id,
                "schedulable": False,
                "name": f"Flow Omni - gemini{len(config_doc['accounts']) + 1}",
                "token": secrets.token_urlsafe(32),
                "quota_total": 1050,
            }
        )
    admin = Sub2APIClient(SUB2API_ENV, BASE_URL)
    token = admin._token()
    headers = {"Authorization": f"Bearer {token}"}
    groups_listing = unwrap(requests.get(BASE_URL + "/admin/groups", params={"page": 1, "page_size": 100}, headers=headers, timeout=20))
    groups = {item["name"]: item for item in groups_listing.get("items", [])}
    missing_groups = [name for name in (FLOW_GROUP_NAME, UNIVERSAL_GROUP_NAME) if name not in groups]
    if missing_groups:
        raise RuntimeError(f"Sub2API groups are missing: {', '.join(missing_groups)}")
    flow_group_id = int(groups[FLOW_GROUP_NAME]["id"])
    universal_group_id = int(groups[UNIVERSAL_GROUP_NAME]["id"])
    listing = unwrap(requests.get(BASE_URL + "/admin/accounts", params={"page": 1, "page_size": 500}, headers=headers, timeout=20))
    existing = {item["name"]: item for item in listing.get("items", [])}
    provisioned: list[dict[str, Any]] = []
    for account in config_doc["accounts"]:
        if profile_id is not None and int(account["profile_id"]) != profile_id:
            continue
        name = str(account["name"])
        body = {
            "name": name,
            "notes": f"Google Flow Omni via IXBrowser profile {account['profile_id']}",
            "platform": "gemini",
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
            "extra": {
                "grok_media_eligible": True,
                "quota_limit": int(account.get("quota_total", 1050)),
                "quota_used": 0,
            },
            "concurrency": 1,
            "priority": 10,
            "rate_multiplier": 0,
            "group_ids": [flow_group_id, universal_group_id],
            "confirm_mixed_channel_risk": True,
        }
        current = existing.get(name)
        if current:
            account_id = int(current["id"])
            update = {key: value for key, value in body.items() if key != "confirm_mixed_channel_risk"}
            unwrap(requests.put(f"{BASE_URL}/admin/accounts/{account_id}", json=update, headers=headers, timeout=20))
        else:
            result = unwrap(requests.post(BASE_URL + "/admin/accounts", json=body, headers=headers, timeout=20))
            account_id = int(result["id"])
        unwrap(
            requests.post(
                f"{BASE_URL}/admin/accounts/{account_id}/schedulable",
                json={"schedulable": bool(account.get("project_id")) and bool(account.get("schedulable", True))},
                headers=headers,
                timeout=20,
            )
        )
        account["sub2api_account_id"] = account_id
        provisioned.append({"id": account_id, "name": name, "profile_id": int(account["profile_id"])})
    CONFIG_PATH.write_text(json.dumps(config_doc, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"ok": True, "accounts": provisioned}, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-id", type=int)
    args = parser.parse_args()
    main(args.profile_id)

"""Register multi-node (`mac` + `win`) Flow browser accounts in Cloud Sub2API and `hub.json`."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import secrets
import sys
from typing import Any

import requests

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from flow_adapter.sub2api import Sub2APIClient


MODEL_MAPPING = {
    # Video models & official Veo aliases (all mapped to canonical omni-1.2-flash / omni-flash for unified per-second billing)
    "omni": "omni-flash",
    "omni-flash": "omni-flash",
    "flow-omni": "omni-flash",
    "flow-omni-flash": "omni-flash",
    "omni-1.1-flash": "omni-flash",
    "veo-2.0-generate-001": "omni-flash",
    "veo-2": "omni-flash",
    "omni-1.2-flash": "omni-1.2-flash",
    "omni-1-2-flash": "omni-1.2-flash",
    "gemini-omni-1.2-flash": "omni-1.2-flash",
    "gemini-omni-1-2-flash": "omni-1.2-flash",
    "gemini-omni-1.1-flash": "omni-1.2-flash",
    "gemini-omni-1-1-flash": "omni-1.2-flash",
    "omni-1.2": "omni-1.2-flash",
    "flow-omni-1.2": "omni-1.2-flash",
    "flow-omni-1.2-flash": "omni-1.2-flash",
    "veo-3.1-fast-generate-preview": "omni-1.2-flash",
    "veo-3.1-generate-preview": "omni-1.2-flash",
    "veo-3.1-fast": "omni-1.2-flash",
    "veo-3.1-lite": "omni-1.2-flash",
    "veo-3.1-quality": "omni-1.2-flash",
    "veo-3.0-fast-generate-001": "omni-1.2-flash",
    "veo-3.0-generate-001": "omni-1.2-flash",
    "veo-3.1": "omni-1.2-flash",
    "veo-3": "omni-1.2-flash",
    "veo-fast": "omni-1.2-flash",
    "veo-lite": "omni-1.2-flash",
    # Official Gemini API Image models (mapped to Flow's 4 Nano Banana models)
    "gemini-nano-banana-3": "gemini-nano-banana-3",
    "gemini-nano-banana-2.1": "gemini-nano-banana-2.1",
    "gemini-3.1-flash-lite-image": "gemini-3.1-flash-lite-image",
    "gemini-3-pro-image": "gemini-3-pro-image",
    # Common official preview & Nano Banana aliases
    "gemini-nano-banana-3-preview": "gemini-nano-banana-3",
    "gemini-nano-banana-3.0": "gemini-nano-banana-3",
    "nano-banana-3": "gemini-nano-banana-3",
    "nanobanana-3": "gemini-nano-banana-3",
    "nano-3": "gemini-nano-banana-3",
    "nano3": "gemini-nano-banana-3",
    "gemini-3-pro-image-preview": "gemini-3-pro-image",
    "gemini-3.1-flash-lite-image-preview": "gemini-3.1-flash-lite-image",
    "gemini-3.1-flash-image": "gemini-nano-banana-2.1",
    "gemini-3.1-flash-image-preview": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image": "gemini-nano-banana-2.1",
    "gemini-2.5-flash-image-preview": "gemini-nano-banana-2.1",
    "nano-banana-pro": "gemini-3-pro-image",
    "nano-banana-2-lite": "gemini-3.1-flash-lite-image",
    "nano-banana-2.1": "gemini-nano-banana-2.1",
    "nano-banana-2": "gemini-nano-banana-2.1",
    "nano-banana": "gemini-nano-banana-2.1",
    # Extra common image model IDs routed to Hub so Hub returns HTTP 400 maintenance cleanly
    "imagen-3.0-generate-002": "gemini-nano-banana-3",
    "imagen-3.0-fast-generate-001": "gemini-nano-banana-3",
    "imagen-4.0-generate-001": "gemini-nano-banana-3",
    "dall-e-3": "gemini-nano-banana-3",
    "dall-e-2": "gemini-nano-banana-3",
    "gpt-image-1": "gemini-nano-banana-3",
    "grok-2-image": "gemini-nano-banana-3",
    "grok-imagine": "gemini-nano-banana-3",
}


def _unwrap(response: requests.Response) -> Any:
    if response.status_code == 423 and "ADMIN_COMPLIANCE_ACK_REQUIRED" in response.text:
        raise RuntimeError(
            "Sub2API requires one-time administrator compliance acknowledgment in Web UI first."
        )
    response.raise_for_status()
    payload = response.json()
    return payload.get("data", payload)


def ensure_flow_groups(client: Sub2APIClient, headers: dict[str, str]) -> list[int]:
    listing = _unwrap(
        requests.get(
            client.base_url + "/admin/groups",
            params={"page": 1, "page_size": 100},
            headers=headers,
            timeout=20,
        )
    )
    existing = {g["name"]: g["id"] for g in (listing.get("items") or ())}
    for name, platform in (("flow", "gemini"), ("universal", "composite")):
        if name not in existing:
            group = _unwrap(
                requests.post(
                    client.base_url + "/admin/groups",
                    headers=headers,
                    json={
                        "name": name,
                        "platform": platform,
                        "rate_multiplier": 1,
                        "is_exclusive": False,
                        "subscription_type": "standard",
                        "allow_image_generation": True,
                    },
                    timeout=20,
                )
            )
            existing[name] = group["id"]
        else:
            _unwrap(
                requests.put(
                    f"{client.base_url}/admin/groups/{existing[name]}",
                    headers=headers,
                    json={"allow_image_generation": True},
                    timeout=20,
                )
            )
    return [int(existing["flow"]), int(existing["universal"])]


def provision_accounts(
    *,
    hub_config_path: Path,
    sub2api_env: Path,
    sub2api_base_url: str,
    node_id: str,
    profiles: list[dict[str, Any]],
    remote_port: int | None = None,
) -> list[dict[str, Any]]:
    hub_doc = json.loads(hub_config_path.read_text(encoding="utf-8"))
    hub_port = int(hub_doc.get("port", 18100))
    hub_base_url = f"http://127.0.0.1:{hub_port}"

    if remote_port and int(remote_port) > 0:
        hub_nodes: list[dict[str, Any]] = list(hub_doc.get("nodes") or [])
        target_node = next(
            (n for n in hub_nodes if str(n.get("node_id", "")).strip().lower() == node_id.lower()),
            None,
        )
        node_url = f"http://127.0.0.1:{int(remote_port)}"
        if target_node is None:
            hub_nodes.append({"node_id": node_id.lower(), "base_url": node_url, "enabled": True})
        else:
            target_node["base_url"] = node_url
            target_node["enabled"] = True
        hub_doc["nodes"] = hub_nodes

    s2 = Sub2APIClient(env_path=sub2api_env, base_url=sub2api_base_url)
    try:
        s2.ensure_schedule_versions()
    except Exception:
        pass
    headers = {"Authorization": f"Bearer {s2._token()}"}
    groups = ensure_flow_groups(s2, headers)

    acc_list = _unwrap(
        requests.get(
            s2.base_url + "/admin/accounts",
            params={"page": 1, "page_size": 500},
            headers=headers,
            timeout=20,
        )
    )
    remote_by_name = {item["name"]: item for item in (acc_list.get("items") or ())}
    hub_accounts: list[dict[str, Any]] = list(hub_doc.get("accounts") or [])
    provisioned: list[dict[str, Any]] = []

    for p in profiles:
        pid = int(p["profile_id"])
        token = str(p.get("token") or secrets.token_urlsafe(32))
        display_name = str(p.get("name") or f"[{node_id.upper()}] Flow Profile {pid}")
        sched = bool(p.get("schedulable", True))

        existing_entry = next(
            (
                item
                for item in hub_accounts
                if str(item.get("node_id", "")).lower() == node_id.lower()
                and int(item.get("profile_id", -1)) == pid
            ),
            None,
        )
        if existing_entry is None:
            existing_entry = {
                "node_id": node_id.lower(),
                "profile_id": pid,
                "token": token,
                "name": display_name,
                "schedulable": sched,
            }
            hub_accounts.append(existing_entry)
        else:
            token = str(existing_entry.get("token") or token)
            existing_entry["token"] = token
            existing_entry["name"] = display_name
            existing_entry["schedulable"] = sched

        body: dict[str, Any] = {
            "name": display_name,
            "notes": f"Flow Cluster node={node_id} ixBrowser profile={pid}",
            "platform": "gemini",
            "type": "apikey",
            "credentials": {
                "api_key": token,
                "base_url": hub_base_url,
                "model_mapping": MODEL_MAPPING,
            },
            "extra": {
                "grok_media_eligible": True,
                "quota_limit": 1050,
                "quota_used": 0,
            },
            "concurrency": 1,
            "priority": 10,
            "rate_multiplier": 0,
            "group_ids": groups,
        }
        s2_id = existing_entry.get("sub2api_account_id") or (
            remote_by_name.get(display_name, {}).get("id")
        )
        if s2_id:
            s2_id = int(s2_id)
            _unwrap(
                requests.put(
                    f"{s2.base_url}/admin/accounts/{s2_id}",
                    json=body,
                    headers=headers,
                    timeout=20,
                )
            )
        else:
            body["confirm_mixed_channel_risk"] = True
            created = _unwrap(
                requests.post(
                    s2.base_url + "/admin/accounts",
                    json=body,
                    headers=headers,
                    timeout=20,
                )
            )
            s2_id = int(created["id"])

        existing_entry["sub2api_account_id"] = s2_id
        s2.set_schedulable(s2_id, sched)
        provisioned.append(
            {
                "node_id": node_id.lower(),
                "profile_id": pid,
                "sub2api_account_id": s2_id,
                "name": display_name,
                "token": token,
            }
        )

    hub_doc["accounts"] = hub_accounts
    hub_config_path.write_text(
        json.dumps(hub_doc, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    return provisioned


def main() -> None:
    parser = argparse.ArgumentParser(description="Register node profiles in Cloud Sub2API + hub.json")
    parser.add_argument("--hub-config", type=Path, required=True)
    parser.add_argument("--sub2api-env", type=Path, required=True)
    parser.add_argument("--sub2api-url", default="http://127.0.0.1:18080/api/v1")
    parser.add_argument("--node-id", required=True)
    parser.add_argument("--remote-port", type=int, default=0, help="Optional FRP remote port on cloud (e.g. 28113)")
    parser.add_argument(
        "--profiles-json",
        required=True,
        help='JSON list e.g. \'[{"profile_id": 20, "name": "[MAC] Flow 20", "token": "..."}]\'',
    )
    args = parser.parse_args()
    out = provision_accounts(
        hub_config_path=args.hub_config,
        sub2api_env=args.sub2api_env,
        sub2api_base_url=args.sub2api_url,
        node_id=args.node_id,
        profiles=json.loads(args.profiles_json),
        remote_port=(args.remote_port if args.remote_port > 0 else None),
    )
    print(json.dumps({"ok": True, "provisioned": out}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

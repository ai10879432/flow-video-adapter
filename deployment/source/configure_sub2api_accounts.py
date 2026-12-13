"""Bind IXBrowser profiles to an external Sub2API instance and data/adapter.json."""
from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
import sys
from pathlib import Path

import requests
from playwright.async_api import async_playwright

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from gflow_cli.api.transports.migrated_composer import MigratedComposer
from flow_adapter import gflow_compat
from flow_adapter.ixbrowser import IXBrowserClient
from flow_adapter.sub2api import Sub2APIClient


def unwrap(response: requests.Response):
    if response.status_code == 423 and "ADMIN_COMPLIANCE_ACK_REQUIRED" in response.text:
        raise RuntimeError(
            "Log in to the Sub2API web admin first and acknowledge its compliance notice, then re-run this script."
        )
    response.raise_for_status()
    return response.json()["data"]


def ensure_groups(client: Sub2APIClient, headers: dict[str, str]) -> list[int]:
    listing = unwrap(
        requests.get(client.base_url + "/admin/groups", params={"page": 1, "page_size": 100}, headers=headers, timeout=20)
    )
    existing = {g["name"]: g["id"] for g in listing["items"]}
    for name, platform in [("flow", "gemini"), ("universal", "composite")]:
        if name not in existing:
            group = unwrap(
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
            unwrap(
                requests.put(
                    f"{client.base_url}/admin/groups/{existing[name]}",
                    headers=headers,
                    json={"allow_image_generation": True},
                    timeout=20,
                )
            )
    return [existing["flow"], existing["universal"]]


async def main() -> None:
    gflow_compat.install()
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "adapter.json"
    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        config = {
            "host": "127.0.0.1",
            "port": 18110,
            "ixbrowser_api": "http://127.0.0.1:53200",
            "accounts": [],
            "backend": "gflow-cli",
            "poll_timeout_seconds": 1800,
            "submission_timeout_seconds": 180,
            "quota_refresh_interval_seconds": 3600,
            "profile_cooldown_seconds": 180,
            "profile_cooldown_max_seconds": 300,
            "round_robin_bound_accounts": True,
            "reuse_project": True,
            "remove_watermark": True,
        }

    default_s2_url = os.getenv("FLOW_SUB2API_BASE_URL", "http://127.0.0.1:18080/api/v1")
    s2_url = input(f"Sub2API API v1 Base URL [{default_s2_url}]: ").strip() or default_s2_url
    env_file = os.getenv("FLOW_SUB2API_ENV", "")
    env_input = input(
        f"Path to Sub2API .env containing ADMIN_EMAIL/ADMIN_PASSWORD [{env_file or 'data/sub2api.env'}]: "
    ).strip()
    env_path = Path(env_input) if env_input else (Path(env_file) if env_file else data_dir / "sub2api.env")

    client = Sub2APIClient(env_path=env_path, base_url=s2_url)
    headers = {"Authorization": "Bearer " + client._token()}
    groups = ensure_groups(client, headers)

    ix = IXBrowserClient(config["ixbrowser_api"])
    opened = ix._post("/api/v2/native-client-profile-opened-list").get("data") or []
    print("Currently API-opened IXBrowser profile IDs:", ", ".join(str(p["profile_id"]) for p in opened) or "(none)")
    selected = [int(p.strip()) for p in input("Profile IDs to bind (comma separated): ").split(",") if p.strip()]
    if not selected:
        raise ValueError("Select at least one profile")

    adapter_port = int(config.get("port", 18110))
    async with async_playwright() as pw:
        for profile_id in dict.fromkeys(selected):
            ep = ix.open(profile_id)
            browser = await pw.chromium.connect_over_cdp("http://" + ep.debugging_address)
            found = next(
                (
                    m.group(1)
                    for ctx in browser.contexts
                    for page in ctx.pages
                    if (m := re.search(r"https://flow\.google\.com/project/([a-zA-Z0-9-]+)", page.url))
                ),
                None,
            )
            project = found or input(f"Flow project ID for profile {profile_id}: ").strip()
            if not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", project):
                raise ValueError("Invalid Flow project ID")
            page = await browser.contexts[0].new_page()
            try:
                await MigratedComposer().ensure_editor(page, project, timeout_s=35)
            finally:
                await page.close()

            account = next((a for a in config["accounts"] if int(a["profile_id"]) == profile_id), None)
            if account is None:
                account = {
                    "profile_id": profile_id,
                    "name": f"Flow {profile_id}",
                    "token": secrets.token_urlsafe(32),
                }
                config["accounts"].append(account)
            account.update(project_id=project, schedulable=True, backend="gflow-cli", quota_total=1050)

            body = {
                "name": account["name"],
                "notes": f"Flow IXBrowser profile {profile_id}",
                "platform": "gemini",
                "type": "apikey",
                "credentials": {
                    "api_key": account["token"],
                    "base_url": f"http://127.0.0.1:{adapter_port}",
                    "model_mapping": {
                        "omni": "omni-flash",
                        "omni-flash": "omni-flash",
                        "flow-omni": "omni-flash",
                        "flow-omni-flash": "omni-flash",
                        "omni-1.2-flash": "omni-1.2-flash",
                        "gemini-omni-1.2-flash": "omni-1.2-flash",
                        "gemini-omni-1.1-flash": "omni-1.2-flash",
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
            if account.get("sub2api_account_id"):
                account_id = account["sub2api_account_id"]
                unwrap(requests.put(f"{client.base_url}/admin/accounts/{account_id}", json=body, headers=headers, timeout=20))
            else:
                body["confirm_mixed_channel_risk"] = True
                remote = unwrap(requests.post(client.base_url + "/admin/accounts", json=body, headers=headers, timeout=20))
                account_id = account["sub2api_account_id"] = remote["id"]

            config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
            client.set_schedulable(account_id, True)
            print(f"  [OK] Profile {profile_id} bound to Sub2API account #{account_id}")

    print("\nAll profiles configured! Create a client API key in Sub2API Admin assigned to group 'flow'.")


if __name__ == "__main__":
    asyncio.run(main())

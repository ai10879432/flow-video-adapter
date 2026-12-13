"""Interactive zero-database setup for Standalone Flow Adapter mode.

Connects to locally running IXBrowser (default http://127.0.0.1:53200),
verifies each selected profile's Google Flow project editor without spending
credits, writes data/adapter.json, and generates a client API key that
automatically load-balances across all configured browsers.
"""
from __future__ import annotations

import asyncio
import json
import re
import secrets
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.async_api import async_playwright
from gflow_cli.api.transports.migrated_composer import MigratedComposer

from flow_adapter import gflow_compat
from flow_adapter.ixbrowser import IXBrowserClient


def _default_config(ix_api: str) -> dict:
    return {
        "host": "127.0.0.1",
        "port": 18110,
        "ixbrowser_api": ix_api,
        "universal_keys": [f"sk-flow-{secrets.token_urlsafe(24)}"],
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


async def main() -> None:
    gflow_compat.install()
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "adapter.json"

    if config_path.exists():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        config = _default_config("http://127.0.0.1:53200")

    if not config.get("universal_keys"):
        config["universal_keys"] = [f"sk-flow-{secrets.token_urlsafe(24)}"]

    ix_api = input(f"IXBrowser Local API URL [{config.get('ixbrowser_api', 'http://127.0.0.1:53200')}]: ").strip()
    if ix_api:
        config["ixbrowser_api"] = ix_api.rstrip("/")

    ix = IXBrowserClient(config["ixbrowser_api"])
    opened = ix._post("/api/v2/native-client-profile-opened-list").get("data") or []
    print("Currently API-opened IXBrowser profile IDs:", ", ".join(str(p["profile_id"]) for p in opened) or "(none)")
    raw_ids = input("Enter IXBrowser Profile IDs to bind (comma separated, e.g. 1,2,3): ").strip()
    selected = [int(p.strip()) for p in raw_ids.split(",") if p.strip()]
    if not selected:
        raise ValueError("Please specify at least one IXBrowser Profile ID.")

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
            project_id = found or input(f"Enter Flow project UUID for profile {profile_id}: ").strip()
            if not re.fullmatch(r"[a-zA-Z0-9-]{8,80}", project_id):
                raise ValueError(f"Invalid Flow project ID: {project_id!r}")

            page = await browser.contexts[0].new_page()
            try:
                await MigratedComposer().ensure_editor(page, project_id, timeout_s=35)
            finally:
                await page.close()

            existing = next((a for a in config["accounts"] if int(a["profile_id"]) == profile_id), None)
            if existing is None:
                existing = {
                    "profile_id": profile_id,
                    "name": f"Flow {profile_id}",
                    "token": secrets.token_urlsafe(32),
                }
                config["accounts"].append(existing)
            existing.update(
                {
                    "project_id": project_id,
                    "sub2api_account_id": None,
                    "schedulable": True,
                    "backend": "gflow-cli",
                    "quota_total": 1050,
                }
            )
            print(f"  [OK] Profile {profile_id} bound to Flow project {project_id}")

    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    master_key = config["universal_keys"][0]
    port = config.get("port", 18110)
    print("\n============================================================")
    print(f"Saved configuration to: {config_path}")
    print(f"Adapter Listen URL:     http://127.0.0.1:{port}")
    print(f"Client Master API Key:  {master_key}")
    print("============================================================")
    print("Start the service with:")
    if sys.platform == "win32":
        print("  powershell -ExecutionPolicy Bypass -File deployment\\source\\start-adapter.ps1")
    else:
        print("  ./deployment/macos/start-adapter.sh")


if __name__ == "__main__":
    asyncio.run(main())

"""Non-interactive / CLI helper to bind an ixBrowser profile (e.g. Profile 20) to Flow Adapter.

Safely checks Google Flow authentication without submitting any billable generation:
- If the profile is not signed in to `flow.google.com`, opens `https://flow.google.com/`
  in that ixBrowser window and exits with code 2 (`AUTH_REQUIRED`) so the user can sign in.
- Once signed in, discovers or creates a standing Flow project UUID, verifies the editor
  loads cleanly, and writes `data/adapter.json`.
"""
from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
import re
import secrets
import sys

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from playwright.async_api import async_playwright
from gflow_cli.api.transports.migrated_composer import MigratedComposer, create_project
from gflow_cli.api.transports._common import extract_project_id

from flow_adapter import gflow_compat, page_guard
from flow_adapter.ixbrowser import create_browser_client


async def bind_profiles(
    *,
    profile_ids: list[int],
    node_id: str,
    ix_api: str,
    db_url: str,
    cluster_secret: str,
    port: int,
    browser_provider: str = "ixbrowser",
    hubstudio_app_id: str = "",
    hubstudio_private_key: str = "",
) -> int:
    gflow_compat.install()
    data_dir = ROOT / "data"
    data_dir.mkdir(parents=True, exist_ok=True)
    config_path = data_dir / "adapter.json"

    if config_path.is_file():
        config = json.loads(config_path.read_text(encoding="utf-8"))
    else:
        config = {
            "host": "127.0.0.1",
            "port": port,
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
            "browser_engine": "patchright",
            "remove_watermark": True,
        }

    config["port"] = port
    config["browser_engine"] = str(config.get("browser_engine") or "patchright")
    config["ixbrowser_api"] = ix_api.rstrip("/")
    clean_provider = (browser_provider or str(config.get("browser_provider") or "")).strip().lower()
    if not clean_provider:
        clean_provider = "hubstudio" if ":6873" in ix_api else "ixbrowser"
    config["browser_provider"] = clean_provider
    if hubstudio_app_id:
        config["hubstudio_app_id"] = hubstudio_app_id.strip()
    if hubstudio_private_key:
        config["hubstudio_private_key"] = hubstudio_private_key.strip()
    config["node_id"] = node_id
    if db_url:
        config["cluster_database_url"] = db_url
    if cluster_secret:
        config["cluster_secret"] = cluster_secret
    if not config.get("universal_keys"):
        config["universal_keys"] = [f"sk-flow-{secrets.token_urlsafe(24)}"]

    ix = create_browser_client(
        config["ixbrowser_api"],
        provider=clean_provider,
        hubstudio_app_id=str(config.get("hubstudio_app_id") or ""),
        hubstudio_private_key=str(config.get("hubstudio_private_key") or ""),
    )
    auth_needed: list[int] = []

    async with async_playwright() as pw:
        for pid in dict.fromkeys(profile_ids):
            ep = ix.open(pid)
            browser = await pw.chromium.connect_over_cdp("http://" + ep.debugging_address)
            if not browser.contexts:
                raise RuntimeError(f"Profile {pid} returned no browser context")
            ctx = browser.contexts[0]

            # Check existing Flow project tab first
            project_id = next(
                (
                    m.group(1)
                    for page in ctx.pages
                    if (m := re.search(r"https://flow\.google\.com/project/([a-zA-Z0-9-]{8,80})", page.url))
                    and "/404" not in page.url
                ),
                None,
            )

            probe_page = next((p for p in ctx.pages if "flow.google.com" in p.url), None)
            owns_probe = False
            if probe_page is None:
                probe_page = await ctx.new_page()
                owns_probe = True
                last_nav_err: Exception | None = None
                for attempt in range(3):
                    try:
                        await probe_page.goto("https://flow.google.com/", wait_until="domcontentloaded", timeout=45_000)
                        last_nav_err = None
                        break
                    except Exception as nav_exc:
                        last_nav_err = nav_exc
                        await probe_page.wait_for_timeout(2500)
                if last_nav_err is not None:
                    print(
                        f"[PROXY_ERROR] Profile {pid} could not reach https://flow.google.com/ "
                        f"({last_nav_err}). Check Profile {pid}'s proxy settings in ixBrowser."
                    )
                    auth_needed.append(pid)
                    continue
                await probe_page.wait_for_timeout(3000)

            url_now = probe_page.url
            is_logged_out = (
                "accounts.google.com" in url_now
                or "/signin" in url_now
                or "/about" in url_now
            )
            if is_logged_out:
                print(
                    f"[AUTH_REQUIRED] Profile {pid} is not logged into Google Flow (current URL: {url_now}). "
                    f"Please sign in inside the opened ixBrowser Profile {pid} window and enter a Flow project."
                )
                auth_needed.append(pid)
                continue

            await page_guard.dismiss_popups(probe_page, at="bind_profile")
            if not project_id:
                project_id = extract_project_id(probe_page.url)
            if not project_id:
                link = probe_page.locator('a[href*="/project/"]').first
                if await link.count():
                    href = await link.get_attribute("href") or ""
                    m = re.search(r"/project/([0-9a-fA-F-]{8,80})", href)
                    if m:
                        project_id = m.group(1)
            if not project_id:
                html = await probe_page.content()
                m = re.search(r"/project/([0-9a-fA-F-]{36})", html)
                if m:
                    project_id = m.group(1)
            if not project_id:
                created = await create_project(probe_page, "", timeout_s=35.0)
                project_id = str(getattr(created, "project_id", "") or "") or extract_project_id(probe_page.url)

            if not project_id:
                print(
                    f"[AUTH_REQUIRED] Profile {pid} could not locate/create a Flow project (URL: {probe_page.url}). "
                    f"Please check Google Flow access in ixBrowser Profile {pid}."
                )
                auth_needed.append(pid)
                continue

            verify_page = await ctx.new_page()
            try:
                await MigratedComposer().ensure_editor(verify_page, project_id, timeout_s=40.0)
            finally:
                await verify_page.close()
                if owns_probe and len(ctx.pages) > 1:
                    await probe_page.close()

            existing = next((a for a in config["accounts"] if int(a["profile_id"]) == pid), None)
            if existing is None:
                existing = {
                    "profile_id": pid,
                    "name": f"[{node_id.upper()}] Flow {pid}",
                    "token": secrets.token_urlsafe(32),
                }
                config["accounts"].append(existing)
            existing.update(
                {
                    "project_id": project_id,
                    "schedulable": True,
                    "backend": "gflow-cli",
                    "quota_total": 1050,
                }
            )
            print(f"[OK] Bound Profile {pid} -> Flow project_id={project_id}")

    if auth_needed:
        return 2

    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"[SAVED] {config_path}")
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Bind ixBrowser or Hubstudio profiles on local node.")
    parser.add_argument("--profiles", required=True, help="Comma-separated Profile/containerCode IDs")
    parser.add_argument("--node-id", default="mac")
    parser.add_argument("--ix-api", default="")
    parser.add_argument("--browser-api", default="")
    parser.add_argument("--browser-provider", choices=["ixbrowser", "hubstudio"], default="")
    parser.add_argument("--hubstudio-app-id", default="")
    parser.add_argument("--hubstudio-private-key", default="")
    parser.add_argument("--db-url", default="")
    parser.add_argument("--cluster-secret", default="")
    parser.add_argument("--port", type=int, default=18110)
    args = parser.parse_args()
    provider = args.browser_provider or ("hubstudio" if ":6873" in (args.browser_api or args.ix_api) else "ixbrowser")
    default_api = "http://127.0.0.1:6873" if provider == "hubstudio" else "http://127.0.0.1:53200"
    resolved_api = args.browser_api or args.ix_api or default_api
    pids = [int(x.strip()) for x in args.profiles.split(",") if x.strip()]
    rc = asyncio.run(
        bind_profiles(
            profile_ids=pids,
            node_id=args.node_id,
            ix_api=resolved_api,
            db_url=args.db_url,
            cluster_secret=args.cluster_secret,
            port=args.port,
            browser_provider=provider,
            hubstudio_app_id=args.hubstudio_app_id,
            hubstudio_private_key=args.hubstudio_private_key,
        )
    )
    sys.exit(rc)


if __name__ == "__main__":
    main()

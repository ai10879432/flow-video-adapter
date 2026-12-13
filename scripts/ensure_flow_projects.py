from __future__ import annotations

import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.config import CONFIG_PATH, ensure_config
from flow_adapter.ixbrowser import IXBrowserClient


async def create_project(profile_id: int) -> str:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    page = None
    created_page = False
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        for candidate in context.pages:
            if "flow.google.com/project/" in candidate.url:
                parts = [part for part in candidate.url.split("?")[0].split("/") if part]
                return parts[parts.index("project") + 1]
        for candidate in context.pages:
            link = candidate.locator("a[aria-label='Open project']").first
            if await link.count():
                page = candidate
                href = await link.get_attribute("href")
                break
        else:
            page = next((p for p in context.pages if "flow.google.com/404" in p.url), None)
            if page is not None:
                await page.go_back(wait_until="domcontentloaded", timeout=45_000)
                await page.wait_for_timeout(5000)
            else:
                page = await context.new_page()
                created_page = True
                await page.goto("https://flow.google.com/?hl=en", wait_until="domcontentloaded", timeout=90_000)
                await page.wait_for_timeout(5000)
            link = page.locator("a[aria-label='Open project']").first
            await link.wait_for(state="visible", timeout=30_000)
            href = await link.get_attribute("href")
        if not href:
            raise RuntimeError("Flow project card returned no link")
        parts = [part for part in href.split("?")[0].split("/") if part]
        project_index = parts.index("project")
        project_id = parts[project_index + 1]
        if not project_id:
            raise RuntimeError("Flow created a project but returned no project id")
        return project_id
    finally:
        if page is not None and created_page:
            await page.close()
        await pw.stop()


async def main() -> None:
    ensure_config()
    document = json.loads(CONFIG_PATH.read_text(encoding="utf-8"))
    summary = []
    for account in document["accounts"]:
        if not account.get("project_id"):
            account["project_id"] = await create_project(int(account["profile_id"]))
        summary.append({"profile_id": int(account["profile_id"]), "project_ready": bool(account.get("project_id"))})
    CONFIG_PATH.write_text(json.dumps(document, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))


if __name__ == "__main__":
    asyncio.run(main())

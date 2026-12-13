from __future__ import annotations

import argparse
import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def main(profile_id: int, click: bool) -> None:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    page = None
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = await context.new_page()
        await page.goto("https://flow.google.com/about", wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_timeout(3000)
        controls = await page.locator("a,button").evaluate_all(
            "els => els.map(e => ({tag:e.tagName, text:(e.innerText||'').trim(), href:e.href||'', aria:e.getAttribute('aria-label')||''})).filter(x => x.text || x.aria)"
        )
        result = {"url": page.url, "controls": controls}
        if click:
            entry = page.locator("button").filter(has_text="Google Flow").first
            await entry.click(timeout=5000)
            await page.wait_for_timeout(5000)
            result["after_click_url"] = page.url
            result["pages"] = [item.url for item in context.pages]
        print(json.dumps(result, ensure_ascii=True, indent=2))
    finally:
        if page is not None:
            await page.close()
        await pw.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_id", type=int)
    parser.add_argument("--click", action="store_true")
    args = parser.parse_args()
    asyncio.run(main(args.profile_id, args.click))

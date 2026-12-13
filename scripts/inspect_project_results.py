from __future__ import annotations

import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def main() -> None:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, 368077)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        page = browser.contexts[0].pages[-1]
        await page.goto("https://flow.google.com/project/c7d9624c-855c-4bd6-a27a-36d188475aab", wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_timeout(8000)
        body = await page.locator("body").inner_text()
        buttons = [(x or "").strip() for x in await page.locator("button").all_text_contents()]
        print(json.dumps({
            "has_orbit_prompt": "gently orbit each other" in body,
            "has_reference_prompt": "both reference compositions" in body,
            "running_markers": sum(1 for x in buttons if any(k in x.lower() for k in ("cancel", "progress", "stop"))),
            "video_cards": sum(1 for x in buttons if "videocam" in x),
            "image_cards": sum(1 for x in buttons if "image" in x),
        }, ensure_ascii=True))
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())

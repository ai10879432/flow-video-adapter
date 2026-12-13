from __future__ import annotations

import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.config import load_config
from flow_adapter.ixbrowser import IXBrowserClient


async def inspect(profile_id: int) -> dict[str, object]:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    page = None
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "flow.google.com" in p.url), None)
        if page is None:
            page = await context.new_page()
            await page.goto("https://flow.google.com/", wait_until="domcontentloaded", timeout=90_000)
        elif "/404" in page.url:
            await page.goto("https://flow.google.com/", wait_until="domcontentloaded", timeout=90_000)
        await page.wait_for_timeout(5000)
        card = page.locator("flow-project-card").first
        return {
            "profile_id": profile_id,
            "pages": [p.url for p in context.pages],
            "url_host": page.url.split("/", 3)[:3],
            "title": (await page.title())[:120],
            "buttons": [(s or "").strip()[:120] for s in await page.locator("button").all_text_contents() if (s or "").strip()][:30],
            "links": [(s or "").strip()[:120] for s in await page.locator("a").all_text_contents() if (s or "").strip()][:30],
            "file_inputs": await page.locator("input[type=file]").count(),
            "card_html": (await card.evaluate("e => e.outerHTML"))[:8000] if await card.count() else "",
            "card_props": await card.evaluate("e => Object.getOwnPropertyNames(e).filter(k => !k.startsWith('__')).slice(0,100)") if await card.count() else [],
            "text": (await page.locator("body").inner_text())[:1200],
        }
    finally:
        await pw.stop()


async def main() -> None:
    config = load_config()
    print(json.dumps([await inspect(a.profile_id) for a in config.accounts], ensure_ascii=True, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

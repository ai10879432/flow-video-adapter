from __future__ import annotations

import argparse
import asyncio
import json
import re
from urllib.parse import urlparse

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def inspect(profile_id: int) -> dict[str, object]:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        if not any("flow.google.com" in p.url for p in context.pages):
            page = await context.new_page()
            await page.goto("https://flow.google.com/?hl=en", wait_until="domcontentloaded", timeout=90_000)
            await page.wait_for_timeout(7000)
        result: dict[str, object] = {"profile_id": profile_id, "cdp": True, "project_id": None}
        result["hosts"] = sorted({urlparse(p.url).hostname or p.url.split(":", 1)[0] for p in context.pages})
        for page in context.pages:
            candidates = [page.url]
            try:
                candidates.extend(await page.locator("a[href*='/project/']").evaluate_all("els => els.map(e => e.href)"))
            except Exception:
                pass
            for candidate in candidates:
                match = re.search(r"/project/([0-9a-f-]{20,})", str(candidate), re.IGNORECASE)
                if match:
                    result["project_id"] = match.group(1)
                    result["dashboard"] = True
                    return result
        result["dashboard"] = False
        return result
    finally:
        await pw.stop()


async def main(profile_id: int) -> None:
    print(json.dumps(await inspect(profile_id), ensure_ascii=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_id", type=int)
    asyncio.run(main(parser.parse_args().profile_id))

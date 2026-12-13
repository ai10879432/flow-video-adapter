from __future__ import annotations

import asyncio
import json
from urllib.parse import urlparse

from playwright.async_api import Page, async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def restore(profile_id: int) -> dict[str, object]:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page: Page = next((p for p in context.pages if p.url.startswith("http")), context.pages[-1])
        await page.goto("https://labs.google/fx/tools/flow?hl=en", wait_until="domcontentloaded", timeout=90_000)
        for _ in range(6):
            await page.wait_for_timeout(3000)
            host = urlparse(page.url).hostname or ""
            if host == "labs.google":
                try:
                    session = await page.evaluate(
                        """async () => { const r=await fetch('/fx/api/auth/session',{credentials:'include'}); let d={}; try{d=await r.json()}catch(e){}; return {status:r.status, ok:Boolean(d.access_token)}; }"""
                    )
                except Exception:
                    continue
                if session["ok"]:
                    return {"profile_id": profile_id, "authenticated": True, "host": host}
            if host == "accounts.google.com":
                account = page.locator("[data-identifier]").first
                if await account.count() and await account.is_visible():
                    await account.click(force=True, timeout=5000)
                    continue
                for label in ("Continue", "Allow", "Confirm"):
                    button = page.get_by_role("button", name=label, exact=False).last
                    if await button.count() and await button.is_visible():
                        await button.click()
                        break
                else:
                    return {"profile_id": profile_id, "authenticated": False, "host": host, "needs_user": True}
                continue
            return {"profile_id": profile_id, "authenticated": False, "host": host, "needs_user": True}
        return {"profile_id": profile_id, "authenticated": False, "host": urlparse(page.url).hostname or "", "needs_user": True}
    finally:
        await pw.stop()


async def main() -> None:
    print(json.dumps([await restore(i) for i in (368075, 368076)], ensure_ascii=True))


if __name__ == "__main__":
    asyncio.run(main())

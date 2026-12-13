from __future__ import annotations

import asyncio
import argparse
import json

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def main(profile_id: int) -> None:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "flow.google.com" in p.url), None)
        if page is None:
            raise RuntimeError("No existing Flow page")
        if "/about" in page.url:
            await page.locator("button").filter(has_text="Google Flow").first.click()
            await page.wait_for_timeout(10_000)
            page = context.pages[-1]
        if "/project/" in page.url:
            print(json.dumps({
                "profile_id": profile_id,
                "url": page.url,
                "dialogs": [(x or "").strip()[:3000] for x in await page.locator("[role='dialog']").all_inner_texts()],
                "dialog_html": [(x or "")[:15000] for x in await page.locator("[role='dialog']").evaluate_all("els => els.map(e => e.outerHTML)")],
                "buttons": [(x or "").strip()[:300] for x in await page.locator("button").all_inner_texts() if (x or "").strip()][:80],
                "file_inputs": await page.locator("input[type=file]").count(),
                "composers": await page.locator("[contenteditable='true']").evaluate_all("""els => els.map(e => ({
                    tag: e.tagName,
                    classes: String(e.className || ''),
                    role: e.getAttribute('role'),
                    child_nodes: Array.from(e.childNodes).map(n => ({
                        type: n.nodeType,
                        tag: n.nodeType === 1 ? n.tagName : null,
                        classes: n.nodeType === 1 ? String(n.className || '') : null,
                        text_length: (n.textContent || '').length,
                        text_prefix: (n.textContent || '').slice(0, 120),
                    })),
                }))"""),
                "visible_overlays": await page.locator(".cdk-overlay-pane:visible").evaluate_all("""els => els.map(e => ({
                    classes: String(e.className || ''),
                    dialogs: e.querySelectorAll('[role=dialog]').length,
                    options: e.querySelectorAll("button.asset-item[role=option]").length,
                    inputs: e.querySelectorAll('input').length,
                }))"""),
                "body": (await page.locator("body").inner_text())[:5000],
            }, ensure_ascii=True, indent=2))
            return
        href = None
        for _ in range(4):
            href = await page.evaluate("() => document.querySelector(\"a[aria-label='Open project']\")?.getAttribute('href') || null")
            if href:
                break
            await page.go_back(wait_until="domcontentloaded", timeout=45_000)
            await page.wait_for_timeout(5000)
        if not href:
            print(json.dumps({
                "url": page.url,
                "pages": [p.url.split("?", 1)[0] for p in context.pages],
                "buttons": [(x or "").strip()[:100] for x in await page.locator("button").all_text_contents() if (x or "").strip()][:30],
                "text": (await page.locator("body").inner_text())[:1200],
            }, ensure_ascii=True, indent=2))
            return
        await page.evaluate("() => document.querySelector(\"a[aria-label='Open project']\").click()")
        await page.wait_for_timeout(10_000)
        print(json.dumps({
            "href": href,
            "url": page.url,
            "settings": await page.locator(".settings-trigger-button").count(),
            "file_inputs": await page.locator("input[type=file]").count(),
            "buttons": [(x or "").strip()[:100] for x in await page.locator("button").all_text_contents() if (x or "").strip()][:40],
            "text": (await page.locator("body").inner_text())[:1600],
        }, ensure_ascii=True, indent=2))
    finally:
        await pw.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-id", type=int, default=368076)
    args = parser.parse_args()
    asyncio.run(main(args.profile_id))

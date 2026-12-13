from __future__ import annotations

import asyncio
import argparse
import json
import re

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def check(profile_id: int) -> dict[str, object]:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((item for item in context.pages if "labs.google" in item.url), None)
        if page is None:
            page = await context.new_page()
            await page.goto("https://labs.google/fx/tools/flow?hl=en", wait_until="domcontentloaded", timeout=90_000)
        probe = await page.evaluate(
            """async () => {
                const r = await fetch('/fx/api/auth/session', {credentials: 'include'});
                let d = {};
                try { d = await r.json(); } catch (_) {}
                return {status: r.status, authenticated: Boolean(d.user || d.accessToken)};
            }"""
        )
        project_ids: list[str] = []
        for candidate in [page.url, *await page.locator("a[href*='/project/']").evaluate_all("els => els.map(e => e.href)")]:
            match = re.search(r"/project/([0-9a-f-]{20,})", str(candidate), re.IGNORECASE)
            if match and match.group(1) not in project_ids:
                project_ids.append(match.group(1))
        return {
            "profile_id": profile_id,
            "cdp": True,
            "http_status": int(probe["status"]),
            "flow_authenticated": bool(probe["authenticated"]),
            "project_ids": project_ids[:5],
        }
    finally:
        await pw.stop()


async def main(profile_ids: list[int]) -> None:
    results = [await check(profile_id) for profile_id in profile_ids]
    print(json.dumps(results, ensure_ascii=True))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_ids", type=int, nargs="*", default=[368075, 368076])
    asyncio.run(main(parser.parse_args().profile_ids))

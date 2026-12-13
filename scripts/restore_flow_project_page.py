from __future__ import annotations

import argparse
import asyncio

from playwright.async_api import async_playwright

from flow_adapter.config import load_config
from flow_adapter.ixbrowser import IXBrowserClient


async def main(profile_id: int) -> None:
    account = next(a for a in load_config().accounts if a.profile_id == profile_id)
    if not account.project_id:
        raise RuntimeError(f"profile {profile_id} has no configured Flow project")
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, profile_id)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "flow.google.com" in p.url), None)
        if page is None:
            page = context.pages[-1] if context.pages else await context.new_page()
        await page.goto(
            f"https://flow.google.com/project/{account.project_id}",
            wait_until="domcontentloaded",
            timeout=45_000,
        )
        await page.locator(".settings-trigger-button").first.wait_for(state="visible", timeout=60_000)
        for candidate in list(context.pages):
            if candidate is not page and (
                candidate.url == "about:blank"
                or "flow.google.com" in candidate.url
                or "labs.google" in candidate.url
            ):
                await candidate.close()
        print(f"profile {profile_id}: Flow editor ready; one Flow page retained")
    finally:
        await pw.stop()


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_id", type=int)
    asyncio.run(main(parser.parse_args().profile_id))

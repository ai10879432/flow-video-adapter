from __future__ import annotations

import asyncio
import json
import re

from playwright.async_api import async_playwright

from flow_adapter.config import load_config
from flow_adapter.ixbrowser import IXBrowserClient
from gflow_cli.api.transports.migrated_composer import MigratedComposer
from gflow_cli.api.video import VideoModel


async def probe(account, ixbrowser_api: str) -> dict[str, object]:
    endpoint = await asyncio.to_thread(IXBrowserClient(ixbrowser_api).open, account.profile_id)
    pw = await async_playwright().start()
    composer = MigratedComposer()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "flow.google.com" in p.url), None)
        if page is None:
            page = await context.new_page()
        await page.goto(
            f"https://flow.google.com/project/{account.project_id}",
            wait_until="domcontentloaded",
            timeout=45_000,
        )
        await composer.ensure_editor(page, account.project_id)
        pane = await composer._open_pane(page)
        try:
            await composer._select_model(page, pane, VideoModel.OMNI_FLASH)
            labels = [text.strip() for text in await pane.locator("[role='radio']").all_text_contents()]
            durations = sorted(
                {int(match.group(1)) for text in labels if (match := re.fullmatch(r"\s*(\d+)\s*s\s*", text, re.I))}
            )
            return {"profile_id": account.profile_id, "durations": durations, "radio_labels": labels}
        finally:
            await composer._close_pane(page)
    except Exception as exc:
        return {"profile_id": account.profile_id, "error": str(exc)[:500]}
    finally:
        await pw.stop()


async def main() -> None:
    config = load_config()
    results = []
    for account in config.accounts:
        if account.profile_id == 368079:
            continue
        results.append(await probe(account, config.ixbrowser_api))
    print(json.dumps(results, ensure_ascii=True, indent=2))


if __name__ == "__main__":
    asyncio.run(main())

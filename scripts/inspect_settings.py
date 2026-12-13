from __future__ import annotations

import asyncio
import json
import re

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient


async def main() -> None:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, 368077)
    pw = await async_playwright().start()
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        context = browser.contexts[0]
        page = next((p for p in context.pages if "flow.google.com" in p.url), context.pages[-1])
        await page.goto("https://flow.google.com/project/c7d9624c-855c-4bd6-a27a-36d188475aab", wait_until="domcontentloaded", timeout=45_000)
        banner = page.locator("#glue-cookie-notification-bar-1")
        try:
            await banner.wait_for(state="visible", timeout=3000)
        except Exception:
            pass
        if await banner.count() and await banner.is_visible() and await banner.locator("button").count():
            await banner.locator("button").last.click(force=True)
        trigger = page.locator(".settings-trigger-button").first
        await trigger.click(timeout=5000)
        pane = page.locator(".cdk-overlay-pane").filter(has=page.locator("[role='radiogroup']")).last
        await pane.locator("[role='radiogroup']").first.wait_for(state="visible", timeout=8000)
        groups = []
        for i in range(await pane.locator("[role='radiogroup']").count()):
            group = pane.locator("[role='radiogroup']").nth(i)
            groups.append([(x or "").strip() for x in await group.locator("[role='radio']").all_text_contents()])
        material = pane.locator("[role='radiogroup']").nth(1).locator("[role='radio']").nth(1)
        await material.click()
        await page.keyboard.press("Escape")
        await page.wait_for_timeout(1000)
        controls = await page.locator("button").evaluate_all(
            "els => els.map(e => ({text:(e.innerText||'').trim().slice(0,100), aria:e.getAttribute('aria-label')||'', title:e.getAttribute('title')||''})).filter(x => x.text || x.aria || x.title).slice(-50)"
        )
        inputs = await page.locator("input").evaluate_all(
            "els => els.map(e => ({type:e.type, accept:e.accept||'', multiple:e.multiple, aria:e.getAttribute('aria-label')||''}))"
        )
        add_buttons = page.locator("button").filter(has=page.locator("mat-icon").filter(has_text="add"))
        await add_buttons.last.click()
        await page.wait_for_timeout(500)
        menu = await page.locator("[role='menuitem'], [role='option'], .cdk-overlay-pane button").evaluate_all(
            "els => els.map(e => ({text:(e.innerText||'').trim().slice(0,120), aria:e.getAttribute('aria-label')||''})).filter(x => x.text || x.aria).slice(-50)"
        )
        inputs_after = await page.locator("input").evaluate_all(
            "els => els.map(e => ({type:e.type, accept:e.accept||'', multiple:e.multiple, aria:e.getAttribute('aria-label')||''}))"
        )
        upload = page.locator("button").filter(has=page.locator("mat-icon").filter(has_text="upload")).last
        async with page.expect_file_chooser(timeout=5000) as chooser_info:
            await upload.click()
        chooser = await chooser_info.value
        await chooser.set_files(str((__import__('pathlib').Path(__file__).resolve().parents[1] / 'data' / 'inputs' / 'flow-fe40153333c24b95a203354cde602dea' / 'ref-1.png')))
        await page.wait_for_timeout(10_000)
        after_upload = await page.locator("button").evaluate_all(
            "els => els.map(e => ({text:(e.innerText||'').trim().slice(0,120), aria:e.getAttribute('aria-label')||''})).filter(x => x.text || x.aria).slice(-60)"
        )
        agree = page.locator("button").filter(has_text=re.compile(r"Agree|同意する", re.IGNORECASE)).last
        if await agree.count() and await agree.is_visible():
            await agree.click()
            await page.wait_for_timeout(10_000)
        after_agree = await page.locator("button").evaluate_all(
            "els => els.map(e => ({text:(e.innerText||'').trim().slice(0,120), aria:e.getAttribute('aria-label')||''})).filter(x => x.text || x.aria).slice(-60)"
        )
        images = await page.locator("img").evaluate_all(
            "els => els.map(e => ({alt:e.alt||'', cls:e.className||'', src:(e.src||'').split('?')[0].slice(-100)})).slice(-30)"
        )
        print(json.dumps({"groups": groups, "controls": controls, "inputs": inputs, "menu": menu, "inputs_after": inputs_after, "after_upload": after_upload, "after_agree": after_agree, "images": images}, ensure_ascii=True))
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())

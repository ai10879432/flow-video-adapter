from __future__ import annotations

import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.ixbrowser import IXBrowserClient
from gflow_cli.api.transports.batchexecute import generation_record, parse_frames


async def main() -> None:
    endpoint = await asyncio.to_thread(IXBrowserClient("http://127.0.0.1:53200").open, 368077)
    pw = await async_playwright().start()
    records: dict[str, dict[str, object]] = {}
    try:
        browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        page = browser.contexts[0].pages[-1]

        async def on_response(response) -> None:
            if "batchexecute" not in response.url:
                return
            try:
                body = await response.text()
            except Exception:
                return
            for rpcid, payload in parse_frames(body):
                try:
                    record = generation_record(rpcid, payload)
                except Exception:
                    continue
                records[record.workflow_id] = {
                    "rpcid": rpcid,
                    "workflow_id": record.workflow_id,
                    "media_id": record.media_id,
                    "status": record.status,
                    "has_video_url": bool(record.video_url),
                    "bytes": record.size_bytes,
                }

        page.on("response", on_response)
        await page.goto("https://flow.google.com/project/c7d9624c-855c-4bd6-a27a-36d188475aab", wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_timeout(15_000)
        print(json.dumps({"records": list(records.values())}, ensure_ascii=True))
    finally:
        await pw.stop()


if __name__ == "__main__":
    asyncio.run(main())

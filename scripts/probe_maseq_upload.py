"""Probe one Flow asset upload without submitting a generation.

Prints only response metadata, never the response body, credentials, or media id.
Only a profile enabled in the Sub2API admin scheduler may be opened.
"""

from __future__ import annotations

import argparse
import asyncio
import json
from pathlib import Path
from typing import Any

from playwright.async_api import async_playwright

from flow_adapter.config import load_config
from flow_adapter.gflow_compat import _upload_reply_diagnostic, install as install_gflow_compat
from flow_adapter.ixbrowser import IXBrowserClient
from flow_adapter.sub2api import Sub2APIClient
from gflow_cli.api.transports import migrated_composer
from gflow_cli.api.transports.migrated_composer import MigratedComposer


def _error_category(exc: Exception) -> str:
    message = str(exc).lower()
    for category, marker in (
        ("no_resource", "no resource with given identifier"),
        ("target_closed", "target page, context or browser has been closed"),
        ("request_failed", "requestfailed"),
        ("response_unavailable", "response body is unavailable"),
        ("protocol_error", "protocol error"),
        ("timeout", "timeout"),
        ("connection_closed", "connection closed"),
    ):
        if marker in message:
            return category
    return "other"


async def probe(profile_id: int, image: Path) -> dict[str, Any]:
    config = load_config()
    account = next((item for item in config.accounts if item.profile_id == profile_id), None)
    if account is None or account.sub2api_account_id is None or not account.project_id:
        raise RuntimeError("profile has no configured Sub2API account/project")
    admin = Sub2APIClient(Path(r"D:\TikTokAIVideoFactory\sub2api\app.env"))
    if not await asyncio.to_thread(admin.get_schedulable, account.sub2api_account_id):
        raise RuntimeError("profile is disabled in Sub2API; no browser was opened")
    endpoint = await asyncio.to_thread(IXBrowserClient(config.ixbrowser_api).open, profile_id)
    observations: list[dict[str, Any]] = []
    observed = asyncio.Event()
    async with async_playwright() as playwright:
        browser = await playwright.chromium.connect_over_cdp(
            f"http://{endpoint.debugging_address}"
        )
        context = browser.contexts[0]
        page = next((item for item in context.pages if "flow.google.com" in item.url), None)
        if page is None:
            page = await context.new_page()
        await page.goto(
            f"https://flow.google.com/project/{account.project_id}",
            wait_until="domcontentloaded",
            timeout=45_000,
        )
        composer = MigratedComposer()
        await composer.ensure_editor(page, account.project_id)

        async def observe(response: Any) -> None:
            if migrated_composer._rpcid(str(response.url)) != migrated_composer.UPLOAD_RPC:
                return
            entry: dict[str, Any] = {"status": response.status}
            observations.append(entry)
            try:
                try:
                    entry["content_type"] = (
                        (await response.header_value("content-type") or "").split(";", 1)[0]
                    )
                    entry["content_length"] = await response.header_value("content-length")
                    entry["from_service_worker"] = response.from_service_worker
                except Exception as exc:
                    entry["headers_exception"] = type(exc).__name__
                try:
                    body_task = asyncio.create_task(response.body())
                    body = await asyncio.wait_for(asyncio.shield(body_task), timeout=20)
                    entry["body_bytes"] = len(body)
                except Exception as exc:
                    entry["body_exception"] = type(exc).__name__
                    entry["body_error_category"] = _error_category(exc)
            finally:
                observed.set()

        page.on("response", observe)
        error_type = None
        try:
            await composer.upload(page, account.project_id, image)
        except Exception as exc:
            error_type = type(exc).__name__
        finally:
            try:
                await asyncio.wait_for(observed.wait(), timeout=25)
            except TimeoutError:
                pass
            page.remove_listener("response", observe)
        browser_replies = await page.evaluate(
            "() => window.__flowAdapterMaseqReplies || []"
        )
        return {
            "profile_id": profile_id,
            "upload_result": "ok" if error_type is None else error_type,
            "maseQ_responses": observations,
            "browser_replies": [
                {
                    "summary": _upload_reply_diagnostic(200, item.get("body") or ""),
                }
                for item in browser_replies
            ],
        }


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("profile_id", type=int)
    parser.add_argument("image", type=Path)
    args = parser.parse_args()
    image = args.image.resolve(strict=True)
    root = (Path(__file__).resolve().parents[1] / "data" / "inputs").resolve()
    if not image.is_relative_to(root):
        raise SystemExit("image must be an existing adapter input under data/inputs")
    install_gflow_compat()
    print(json.dumps(asyncio.run(probe(args.profile_id, image)), ensure_ascii=True))


if __name__ == "__main__":
    main()

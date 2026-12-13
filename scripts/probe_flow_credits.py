from __future__ import annotations

import argparse
import asyncio
import json

from playwright.async_api import async_playwright

from flow_adapter.config import load_config
from flow_adapter.ixbrowser import IXBrowserClient
from gflow_cli.api.transports.batchexecute import parse_frames


def numeric_candidates(node: object, path: str = "$") -> list[dict[str, object]]:
    found: list[dict[str, object]] = []
    if isinstance(node, bool):
        return found
    if isinstance(node, int) and 0 <= node <= 2_000:
        return [{"path": path, "value": node}]
    if isinstance(node, list):
        for index, value in enumerate(node):
            found.extend(numeric_candidates(value, f"{path}[{index}]"))
    elif isinstance(node, dict):
        for key, value in node.items():
            found.extend(numeric_candidates(value, f"{path}.{key}"))
    return found


async def probe(profile_id: int, project_id: str) -> dict[str, object]:
    config = load_config()
    endpoint = await asyncio.to_thread(IXBrowserClient(config.ixbrowser_api).open, profile_id)
    playwright = await async_playwright().start()
    page = None
    try:
        browser = await playwright.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        if not browser.contexts:
            return {"ok": False, "reason": "no_browser_context"}
        page = await browser.contexts[0].new_page()
        await page.goto("https://labs.google/fx/tools/flow?hl=en", wait_until="domcontentloaded", timeout=90_000)
        await page.wait_for_timeout(3_000)
        host = await page.evaluate("location.hostname")
        if host != "labs.google":
            return {"ok": False, "reason": "labs_session_unavailable", "host": host}
        result = await page.evaluate(
            """async ({projectId}) => {
                const session = await fetch('/fx/api/auth/session', {credentials: 'include'});
                let sessionData = {};
                try { sessionData = await session.json(); } catch (_) {}
                const authenticated = session.status === 200 && Boolean(
                    sessionData.user || sessionData.accessToken || sessionData.access_token
                );
                if (!authenticated) {
                    return {ok: false, reason: 'not_authenticated', session_status: session.status};
                }
                const input = encodeURIComponent(JSON.stringify({json: {projectId, toolName: 'PINHOLE'}}));
                const response = await fetch('/fx/api/trpc/flow.projectInitialData?input=' + input, {
                    credentials: 'include'
                });
                let payload = {};
                try { payload = await response.json(); } catch (_) {}
                const root = payload?.result?.data?.json?.result ?? payload?.result?.data?.json ?? payload;
                const credits = root?.userData?.credits;
                return {
                    ok: response.ok && Number.isFinite(Number(credits)),
                    reason: response.ok ? (credits == null ? 'credits_missing' : 'ok') : 'listing_failed',
                    listing_status: response.status,
                    credits: Number.isFinite(Number(credits)) ? Number(credits) : null
                };
            }""",
            {"projectId": project_id},
        )
        return dict(result)
    finally:
        if page is not None:
            await page.close()
        await playwright.stop()


async def probe_migrated(profile_id: int, project_id: str) -> dict[str, object]:
    config = load_config()
    endpoint = await asyncio.to_thread(IXBrowserClient(config.ixbrowser_api).open, profile_id)
    playwright = await async_playwright().start()
    page = None
    frames: list[dict[str, object]] = []
    try:
        browser = await playwright.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
        if not browser.contexts:
            return {"ok": False, "reason": "no_browser_context"}
        page = await browser.contexts[0].new_page()

        async def on_response(response: object) -> None:
            url = getattr(response, "url", "")
            if "batchexecute" not in url:
                return
            try:
                body = await response.text()
            except Exception:
                return
            for rpcid, payload in parse_frames(body):
                candidates = numeric_candidates(payload)
                frames.append({"rpcid": rpcid, "numbers": candidates[:100]})

        page.on("response", on_response)
        await page.goto(
            f"https://flow.google.com/project/{project_id}",
            wait_until="domcontentloaded",
            timeout=90_000,
        )
        await page.wait_for_timeout(12_000)
        matches = await page.locator("body").evaluate(
            """body => (body.innerText || '').split(String.fromCharCode(10))
                .map(s => s.trim())
                .filter(s => /credit|credits|remaining/i.test(s))
                .map(s => s.slice(0, 160)).slice(0, 30)"""
        )
        return {"ok": False, "reason": "migrated_discovery", "dom_matches": matches, "frames": frames}
    finally:
        if page is not None:
            await page.close()
        await playwright.stop()


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--profile-id", type=int, required=True)
    parser.add_argument("--project-id", required=True)
    args = parser.parse_args()
    try:
        result = asyncio.run(probe(args.profile_id, args.project_id))
        if not result.get("ok"):
            result["migrated"] = asyncio.run(probe_migrated(args.profile_id, args.project_id))
    except Exception as exc:
        detail = str(exc).splitlines()[0][:200]
        result = {"ok": False, "reason": type(exc).__name__, "detail": detail}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()

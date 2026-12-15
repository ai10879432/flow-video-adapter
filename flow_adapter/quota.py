from __future__ import annotations

import asyncio
import json
import re
import threading
import time
from dataclasses import asdict, dataclass
from pathlib import Path

from playwright.async_api import BrowserContext, Page

from gflow_cli.api.transports.batchexecute import parse_frames


MIGRATED_CREDITS_RPC = "nzlxg"
MIN_GENERATION_CREDITS = 15


def _is_zero_balance_frame(payload: list[object]) -> bool:
    """Detect Google JSPB omitted-default-0 `nzlxg` balance frames."""
    return (
        len(payload) >= 7
        and payload[0] is None
        and payload[5] is None
        and (payload[1] is None or (isinstance(payload[1], int) and not isinstance(payload[1], bool)))
        and isinstance(payload[2], int)
        and not isinstance(payload[2], bool)
        and isinstance(payload[3], int)
        and not isinstance(payload[3], bool)
        and isinstance(payload[6], list)
    )


def _credits_from_payload(payload: object) -> int | None:
    if not isinstance(payload, list) or len(payload) < 6:
        return None
    if _is_zero_balance_frame(payload):
        return 0
    first, repeated = payload[0], payload[5]
    if isinstance(first, bool) or not isinstance(first, int) or first != repeated:
        return None
    return first if first >= 0 else None


def _credits_from_ui_text(text: str) -> int | None:
    match = re.match(r"^\s*(\d[\d,\.\u00a0\u202f ]*)", text)
    return int(re.sub(r"\D", "", match.group(1))) if match else None


async def read_migrated_credit_ui(page: Page) -> int | None:
    """Read the account panel's dedicated balance, never numbers in prompts."""
    count = page.locator(".flow-account-panel-overlay .credits-count:visible").first
    opened = False
    try:
        if not await count.count():
            button = page.locator(".header-user-button").first
            if not await button.count():
                return None
            await button.click(force=True, timeout=3000)
            opened = True
        await count.wait_for(state="visible", timeout=4000)
        return _credits_from_ui_text(await count.inner_text())
    except Exception:
        return None
    finally:
        if opened:
            try:
                close_btn = page.locator(
                    ".flow-account-panel-overlay button[aria-label*='Close' i], "
                    ".flow-account-panel-overlay button[aria-label*='关闭']"
                ).first
                if await close_btn.count():
                    await close_btn.click(force=True, timeout=1500)
                else:
                    await page.keyboard.press("Escape")
            except Exception:
                pass


def _reusable_project_page(
    context: BrowserContext, *, authuser: int | None = None
) -> Page | None:
    """Find an already-open, healthy Flow project tab to avoid new-tab/reload churn."""
    from .config import flow_base_url

    expected_prefix = f"{flow_base_url(authuser)}/project/"
    for candidate in getattr(context, "pages", ()) or ():
        try:
            if callable(getattr(candidate, "is_closed", None)) and candidate.is_closed():
                continue
            url = str(getattr(candidate, "url", "") or "")
        except Exception:
            continue
        if (
            url.startswith(expected_prefix)
            and "/404" not in url
            and "reason=project" not in url
            and "/about" not in url
            and "/edit/" not in url
        ):
            return candidate
    return None


async def fetch_migrated_credits(
    context: BrowserContext,
    project_id: str,
    timeout_seconds: float = 30.0,
    *,
    authuser: int | None = None,
) -> int:
    """Read the migrated Flow credit balance without submitting a generation.

    Prefer reading the account panel on an already-open Flow project tab so
    hourly background polling does not spawn new tabs or reload Angular.
    """
    from .config import flow_project_url

    existing_page = _reusable_project_page(context, authuser=authuser)
    if existing_page is not None:
        credits = await read_migrated_credit_ui(existing_page)
        if credits is not None:
            return credits

    loop = asyncio.get_running_loop()
    result: asyncio.Future[int] = loop.create_future()
    page: Page = await context.new_page()

    async def inspect(response: object) -> None:
        if "batchexecute" not in str(getattr(response, "url", "")):
            return
        try:
            body = await response.text()
        except Exception:
            return
        for rpcid, payload in parse_frames(body):
            if rpcid != MIGRATED_CREDITS_RPC:
                continue
            credits = _credits_from_payload(payload)
            if credits is not None and not result.done():
                result.set_result(credits)

    page.on("response", inspect)
    try:
        await page.goto(
            flow_project_url(project_id, authuser),
            wait_until="domcontentloaded",
            timeout=int(timeout_seconds * 1000),
        )
        first_budget = timeout_seconds / 2
        try:
            return await asyncio.wait_for(asyncio.shield(result), timeout=first_budget)
        except TimeoutError:
            # Current Flow may no longer emit the old balance RPC/shape. The
            # already-loaded account panel exposes the same numeric balance.
            credits = await read_migrated_credit_ui(page)
            if credits is not None:
                return credits
            # Persistent Chromium profiles can satisfy a new tab from Angular's
            # in-memory/cache state without emitting nzlxg. One reload reliably
            # causes the account bootstrap RPC on those profiles.
            await page.reload(
                wait_until="domcontentloaded",
                timeout=int(timeout_seconds * 1000),
            )
            return await asyncio.wait_for(
                asyncio.shield(result), timeout=timeout_seconds - first_budget
            )
    finally:
        await page.close()


@dataclass(frozen=True)
class QuotaSnapshot:
    profile_id: int
    total: int
    remaining: int
    used: int
    source: str
    updated_at: int

    @property
    def usage_percent(self) -> float:
        return round((self.used / self.total) * 100, 2) if self.total else 100.0

    @property
    def available(self) -> bool:
        return self.remaining >= MIN_GENERATION_CREDITS


class QuotaStore:
    def __init__(self, path: Path) -> None:
        self.path = path
        self._lock = threading.RLock()
        self._items: dict[int, QuotaSnapshot] = {}
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            raw = json.loads(self.path.read_text(encoding="utf-8"))
            for key, value in raw.items():
                self._items[int(key)] = QuotaSnapshot(**value)
        except Exception:
            self._items = {}

    def get(self, profile_id: int) -> QuotaSnapshot | None:
        with self._lock:
            return self._items.get(profile_id)

    def update(self, profile_id: int, total: int, remaining: int, source: str) -> QuotaSnapshot:
        remaining = max(0, min(total, int(remaining)))
        snapshot = QuotaSnapshot(
            profile_id=profile_id,
            total=total,
            remaining=remaining,
            used=total - remaining,
            source=source,
            updated_at=int(time.time()),
        )
        with self._lock:
            self._items[profile_id] = snapshot
            self.path.parent.mkdir(parents=True, exist_ok=True)
            temp = self.path.with_suffix(".tmp")
            temp.write_text(
                json.dumps({str(k): asdict(v) for k, v in self._items.items()}, ensure_ascii=False, indent=2),
                encoding="utf-8",
            )
            temp.replace(self.path)
        return snapshot

    def exhausted(self, profile_id: int, total: int) -> QuotaSnapshot:
        return self.update(profile_id, total, 0, "generation_error")

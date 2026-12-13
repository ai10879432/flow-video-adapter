from __future__ import annotations

import asyncio
import logging
import shutil
import time
from pathlib import Path
from typing import Any

from .policy_errors import MinorsPolicyError, MINORS_POLICY_MESSAGE, has_minors_policy_error, unusual_activity_count


class ExtensionTaskError(RuntimeError):
    """An extension task failed; its cause may be unknown."""


class ExtensionRateLimitError(ExtensionTaskError):
    """The extension rendered an explicit Flow task error/rate-limit state."""


class ExtensionBackend:
    """Plan-B adapter for the Flow Automation side panel.

    The extension owns the Flow page automation. This class only drives its
    public side-panel controls and observes the download directory; it never
    calls Flow RPCs or duplicates a submitted task.
    """

    def __init__(self, *, extension_id: str, downloads_root: Path, timeout_s: float = 1800) -> None:
        self._group_ids_before = {}
        self._job_groups = {}
        self._flow_context = None
        self._flow_rejections = {}
        self._flow_policy_rejections = {}
        self.extension_id = extension_id
        self.downloads_root = downloads_root
        self.timeout_s = timeout_s
        self._task_dirs: dict[str, Path] = {}
        self._before: dict[str, set[Path]] = {}

    @staticmethod
    def _is_mp4_file(path: Path) -> bool:
        try:
            with path.open("rb") as stream:
                header = stream.read(12)
        except OSError:
            return False
        return len(header) >= 12 and header[4:8] == b"ftyp"

    async def _page(self, context: Any) -> Any:
        prefix = f"chrome-extension://{self.extension_id}/"
        for page in context.pages:
            if page.url.startswith(prefix) and "side-panel" in page.url:
                return page
        raise RuntimeError("Flow Automation side panel is not open in this browser")

    async def _select_setting(self, page: Any, label_text: str, option_text: str) -> None:
        label = page.locator("label").filter(has_text=label_text).first
        if not await label.count():
            return
        combo = label.locator("xpath=..//*[@role='combobox']").first
        if not await combo.count():
            combo = label.locator("xpath=../..//*[@role='combobox']").first
        if not await combo.count():
            return
        try:
            await combo.click(timeout=5000)
        except Exception:
            return
        option = page.get_by_role("option", name=option_text, exact=True).first
        if await option.count():
            try:
                await option.click(timeout=5000)
            except Exception:
                await page.keyboard.press("Escape")
        else:
            await page.keyboard.press("Escape")

    async def _clear_uploaded_images(self, page: Any) -> int:
        """Remove every image chip; the extension's Clear only clears prompts."""
        removed = 0
        tiles = page.locator("img[alt]").locator("xpath=..").locator("button")
        while await tiles.count():
            before = await tiles.count()
            await tiles.last.click(force=True)
            try:
                await page.wait_for_timeout(150)
            except Exception:
                pass
            after = await tiles.count()
            if after >= before:
                break
            removed += 1
        if removed:
            logging.info("flow.extension.images_cleared count=%s", removed)
        return removed

    async def _configure_task_folder(self, page: Any, job_id: str) -> Path:
        if not job_id or not all(
            char.isascii() and (char.isalnum() or char in "_-") for char in job_id
        ):
            raise ValueError("task id is not safe for the extension download folder")
        task_dir = self.downloads_root / job_id
        task_dir.mkdir(parents=True, exist_ok=True)
        folder_input = page.locator('input[placeholder="e.g. my-project"]').first
        if not await folder_input.count():
            raise RuntimeError("Flow Automation Save to folder field is unavailable")
        await folder_input.fill(job_id)
        await folder_input.press("Tab")
        await page.wait_for_timeout(300)
        actual_value = await folder_input.input_value()
        if actual_value != job_id:
            raise RuntimeError("Flow Automation did not retain the task-specific download folder")
        self._task_dirs[job_id] = task_dir
        self._before[job_id] = {
            path.resolve() for path in task_dir.rglob("*") if path.is_file()
        }
        logging.info("flow.extension.task_folder_configured job_id=%s path=%s", job_id, task_dir)
        return task_dir

    async def _configure_browser_downloads(self, context: Any, page: Any) -> None:
        """Restore native Chrome downloads after Playwright attaches over CDP.

        ``connect_over_cdp`` initializes Chromium with ``allowAndName`` and a
        temporary ``playwright-artifacts-*`` directory. The extension owns
        download naming and its Save to folder value is relative to Chrome's
        download root, so let Chrome write natively under Downloads without
        Playwright download-event interception.
        """
        session = await context.new_cdp_session(page)
        try:
            await session.send(
                "Browser.setDownloadBehavior",
                {
                    "behavior": "allow",
                    "downloadPath": str(self.downloads_root),
                    "eventsEnabled": False,
                },
            )
        finally:
            await session.detach()
        logging.info("flow.extension.download_behavior_configured root=%s", self.downloads_root)

    async def _enable_auto_change_filename(self, page: Any) -> bool:
        """Enable the optional filename setting without blocking Run."""
        labels = page.locator("label")
        for index in range(await labels.count()):
            label = labels.nth(index)
            label_text = " ".join((await label.inner_text()).split()).lower()
            if "auto change file name" not in label_text:
                continue
            checkbox = label.locator('input[type="checkbox"]').first
            if not await checkbox.count():
                checkbox = label.locator("xpath=..").locator('input[type="checkbox"]').first
            if not await checkbox.count():
                checkbox = label.locator("xpath=../..").locator('input[type="checkbox"]').first
            if not await checkbox.count():
                break
            if not await checkbox.is_checked():
                await checkbox.check(force=True)
            enabled = await checkbox.is_checked()
            if enabled:
                logging.info("flow.extension.auto_filename_enabled")
                return True
            break

        # The plugin has changed its checkbox/label markup in past versions.
        # Search checkbox containers by visible text before giving up.
        checkboxes = page.locator('input[type="checkbox"]')
        for index in range(await checkboxes.count()):
            checkbox = checkboxes.nth(index)
            for selector in ("xpath=..", "xpath=../..", "xpath=../../.."):
                container = checkbox.locator(selector)
                try:
                    text = " ".join((await container.inner_text()).split()).lower()
                except Exception:
                    continue
                if "auto change file name" not in text:
                    continue
                if not await checkbox.is_checked():
                    await checkbox.check(force=True)
                enabled = await checkbox.is_checked()
                if enabled:
                    logging.info("flow.extension.auto_filename_enabled")
                    return True
                break

        logging.warning("flow.extension.auto_filename_control_unavailable continuing=true")
        return False

    async def _check_flow_rejections(self, *, baseline: bool = False) -> None:
        # The extension may expose only maxretries while Flow shows the cause.
        if self._flow_context is None:
            return
        for page in self._flow_context.pages:
            if not (page.url.startswith("https://flow.google.com/") or
                    page.url.startswith("https://labs.google/")):
                continue
            try:
                text = (await page.locator("body").inner_text(timeout=3000)).lower()
            except Exception:
                continue
            policy_count = text.count(MINORS_POLICY_MESSAGE.lower())
            previous_policy = self._flow_policy_rejections.get(page, 0)
            self._flow_policy_rejections[page] = policy_count
            if not baseline and policy_count > previous_policy:
                raise MinorsPolicyError(MINORS_POLICY_MESSAGE)
            count = unusual_activity_count(text)
            previous = self._flow_rejections.get(page, 0)
            self._flow_rejections[page] = count
            if not baseline and count > previous:
                raise ExtensionRateLimitError("Flow page reported PUBLIC_ERROR_UNUSUAL_ACTIVITY")

    async def prepare(
        self, context: Any, request: dict[str, Any], job_id: str
    ) -> tuple[Any, Path]:
        if request.get("mode") == "i2v" or request.get("image") is not None or request.get("lastFrame") is not None:
            raise RuntimeError("Frames (first/last frame) mode requires backend='gflow-cli'")
        self._flow_context = context
        await self._check_flow_rejections(baseline=True)
        page = await self._page(context)
        await page.bring_to_front()
        body = (await page.locator("body").inner_text()).lower()
        if "running" in body or "queued" in body or "processing" in body:
            raise RuntimeError("Flow Automation side panel already has an active task")
        control = page.locator("button").filter(has_text="Control").first
        if await control.count():
            await control.click()
            await page.wait_for_timeout(300)
        clear = page.get_by_role("button", name="Clear", exact=True)
        if await clear.count():
            await clear.click()
            await page.wait_for_timeout(300)
        await self._clear_uploaded_images(page)
        mode = page.get_by_role("button", name="Ingredients to Video", exact=True)
        if await mode.count():
            await mode.click()
        prompt = str(request.get("prompt") or "").strip()
        if not prompt:
            raise ValueError("prompt is required")
        textarea = page.locator("textarea").first
        await textarea.fill(prompt)
        refs = request.get("_extension_reference_paths") or []
        if refs:
            file_input = page.locator('input[type="file"]').first
            await file_input.set_input_files([str(Path(item)) for item in refs])
        task_dir = await self._configure_task_folder(page, job_id)
        await self._configure_browser_downloads(context, page)
        # This is a filename convenience; task-folder isolation is the actual
        # attribution mechanism. A markup change must not prevent Run.
        await self._enable_auto_change_filename(page)
        return page, task_dir

    async def _queue_groups(self, page: Any) -> list[dict[str, str]]:
        return await page.locator("span").evaluate_all("""elements => {
            const isId = e => /^group-[a-zA-Z0-9-]+$/.test(e.textContent.trim());
            return elements.filter(isId).map(label => {
                let card = label.parentElement;
                while (card.parentElement &&
                       [...card.parentElement.querySelectorAll('span')].filter(isId).length === 1) {
                    card = card.parentElement;
                }
                return {id: label.textContent.trim(), text: card.innerText};
            });
        }""")

    async def _task_body(self, page: Any, job_id: str) -> str:
        groups = await self._queue_groups(page)
        before = self._group_ids_before.get(job_id, set())
        current = self._job_groups.get(job_id)
        if current is None:
            new = [group for group in groups if group["id"] not in before]
            if new:
                current = new[-1]["id"]
                self._job_groups[job_id] = current
        if current is not None:
            return next((group["text"] for group in groups if group["id"] == current), "")
        if groups:
            # Historical Error cards must not fail or acknowledge a new Run.
            return ""
        return await page.locator("body").inner_text()

    async def submit(self, page: Any, *, job_id: str) -> None:
        """Click Run and verify that the extension accepted the submission."""
        run = page.get_by_role("button", name="Run", exact=True)
        count = await run.count()
        if count != 1:
            raise RuntimeError(f"Flow Automation Run button unavailable (count={count})")
        if hasattr(run, "is_visible") and not await run.is_visible():
            raise RuntimeError("Flow Automation Run button is not visible")
        if hasattr(run, "is_enabled") and not await run.is_enabled():
            raise RuntimeError("Flow Automation Run button is disabled")

        logging.info("flow.extension.submit_click job_id=%s", job_id)
        self._group_ids_before[job_id] = {group["id"] for group in await self._queue_groups(page)}
        await run.click(timeout=10_000)

        # A successful click changes the side-panel state before the file is
        # downloaded. Do not mark the job generating until that transition is
        # observable; this catches clicks swallowed by overlays or stale UI.
        accepted_markers = ("pending", "queued", "running", "processing", "generating", "submitted", "downloading")
        error_markers = ("error", "unusual activity", "maxretries")
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            await self._check_flow_rejections()
            body = " ".join((await self._task_body(page, job_id)).lower().split())
            if unusual_activity_count(body):
                raise ExtensionRateLimitError("Flow Automation extension reported PUBLIC_ERROR_UNUSUAL_ACTIVITY: " + body)
            if has_minors_policy_error(body):
                raise MinorsPolicyError(MINORS_POLICY_MESSAGE)
            if any(marker in body for marker in error_markers):
                raise (ExtensionRateLimitError if any(marker in body for marker in ("unusual activity", "public_error_unusual_activity", "too quickly", "rate limit")) else ExtensionTaskError)(
                    f"Flow Automation extension reported Error after Run: {body}"
                )
            if any(marker in body for marker in accepted_markers):
                logging.info("flow.extension.submit_accepted job_id=%s", job_id)
                return
            await asyncio.sleep(0.5)
        raise RuntimeError(
            f"Flow Automation Run click was not acknowledged within 20s (job_id={job_id})"
        )

    async def wait(self, page: Any, folder: Path, *, job_id: str) -> Path:
        deadline = time.monotonic() + self.timeout_s
        task_dir = self._task_dirs[job_id]
        before = self._before.get(job_id, set())
        last_sizes: dict[Path, int] = {}
        stable_counts: dict[Path, int] = {}

        while time.monotonic() < deadline:
            await self._check_flow_rejections()
            task_files = [path for path in task_dir.rglob("*") if path.is_file()]
            downloading = any(path.name.lower().endswith(".crdownload") for path in task_files)
            for path in task_files:
                if not path.is_file() or path.resolve() in before:
                    continue
                try:
                    size = path.stat().st_size
                except OSError:
                    continue
                if size > 0 and size == last_sizes.get(path):
                    stable_counts[path] = stable_counts.get(path, 0) + 1
                else:
                    stable_counts[path] = 0
                last_sizes[path] = size
                if not downloading and stable_counts[path] >= 5 and self._is_mp4_file(path):
                    logging.info(
                        "flow.extension.task_download_ready job_id=%s path=%s bytes=%s",
                        job_id,
                        path,
                        size,
                    )
                    return path
            body = (await self._task_body(page, job_id)).lower()
            if unusual_activity_count(body):
                raise ExtensionRateLimitError("Flow Automation extension reported PUBLIC_ERROR_UNUSUAL_ACTIVITY: " + body)
            if has_minors_policy_error(body):
                raise MinorsPolicyError(MINORS_POLICY_MESSAGE)
            if any(marker in body for marker in ("error", "unusual activity", "maxretries")):
                excerpt = " ".join(body.split())
                raise (ExtensionRateLimitError if any(marker in body for marker in ("unusual activity", "public_error_unusual_activity", "too quickly", "rate limit")) else ExtensionTaskError)(
                    f"Flow Automation extension reported Error: {excerpt}"
                )
            await asyncio.sleep(3)
        raise TimeoutError(f"Flow Automation download did not complete within {int(self.timeout_s)}s")

    async def download(self, source: Path, destination: Path, *, job_id: str) -> Path:
        destination.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, destination)
        logging.info("flow.extension.downloaded source=%s destination=%s", source, destination)
        return destination

    async def cleanup(self, page: Any) -> None:
        # Keep the side panel open for the next request; the extension owns its
        # queue and closing it can lose a download notification.
        return None

    async def detach(self, job_id: str) -> None:
        self._task_dirs.pop(job_id, None)
        self._before.pop(job_id, None)

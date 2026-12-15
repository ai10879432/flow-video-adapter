"""Recover only the already-created media; never submit a generation."""
from __future__ import annotations

import asyncio
import logging
import re
import secrets
import tempfile
from dataclasses import asdict, replace
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

from gflow_cli.api.transports.batchexecute import GenerationRecord, generation_record, parse_frames
from gflow_cli.api.transports.migrated_composer import MigratedComposer


class CompletedVideoDownloadError(RuntimeError):
    def __init__(self, record, cause):
        super().__init__(str(cause))
        self.record = {key: value for key, value in asdict(record).items()
                       if key not in {"video_url", "poster_url"}}


def _verify_viewer(page, target: str) -> None:
    if page.url.split("?")[0].rstrip("/") != target:
        raise RuntimeError("Original media viewer redirected; identity not verified")


def _validate_mp4(path: Path) -> None:
    """Reject HTML, GIF and incomplete downloads before publishing the clip."""
    size = path.stat().st_size
    atoms = set()
    with path.open("rb") as stream:
        offset = 0
        while offset + 8 <= size:
            stream.seek(offset)
            header = stream.read(8)
            length = int.from_bytes(header[:4], "big")
            kind = header[4:8]
            header_size = 8
            if length == 1:
                extended = stream.read(8)
                if len(extended) != 8:
                    raise RuntimeError("Incomplete MP4 extended header")
                length = int.from_bytes(extended, "big")
                header_size = 16
            elif length == 0:
                length = size - offset
            if length < header_size or offset + length > size:
                raise RuntimeError("Incomplete MP4 download")
            atoms.add(kind)
            offset += length
    if offset != size or not {b"ftyp", b"moov", b"mdat"}.issubset(atoms):
        raise RuntimeError("Downloaded original media is not a complete MP4")


async def _download_original_viewer(page, target: str, media_id: str, out_dir: Path) -> Path:
    """Use only the original-size action; never choose an upscale or Generate."""
    _verify_viewer(page, target)
    button = page.get_by_role('button', name=re.compile(r'^(Download media|下载媒体)$', re.I))
    if not await button.count():
        button = page.locator("button:visible").filter(has_text=re.compile(r"^\s*download\s*$"))
    if await button.count() == 1 and await button.is_visible():
        await button.click(timeout=10_000)
    else:
        # Current legacy-style viewer nests Download media inside More options.
        more = page.locator("button:visible").filter(has_text=re.compile(r"^\s*more_vert\s*$"))
        if await more.count() != 1:
            raise RuntimeError("Original media More options button is missing or ambiguous")
        await more.click(timeout=10_000)
        item = page.get_by_role("menuitem").filter(
            has=page.locator("mat-icon").filter(has_text=re.compile(r"^\s*download\s*$"))
        )
        await item.first.wait_for(state="visible", timeout=10_000)
        if await item.count() != 1:
            raise RuntimeError("Download media menu action is ambiguous")
        _verify_viewer(page, target)
        await item.click(timeout=10_000)
    original = page.get_by_role("menuitem").filter(
        has_text=re.compile(r"original(?:\s+size)?|原始(?:尺寸|大小)|原尺寸", re.I)
    )
    await original.first.wait_for(state="visible", timeout=15_000)
    if await original.count() != 1:
        raise RuntimeError("Original-size download action is ambiguous")
    _verify_viewer(page, target)
    async with page.expect_download(timeout=60_000) as pending:
        await original.click(timeout=10_000)
    download = await pending.value
    out_dir.mkdir(parents=True, exist_ok=True)
    temporary = out_dir / f"{media_id}.{secrets.token_hex(4)}.part"
    try:
        await download.save_as(temporary)
        _verify_viewer(page, target)
        _validate_mp4(temporary)
        destination = out_dir / f"{media_id}.mp4"
        temporary.replace(destination)
        logging.info("flow.download.original_viewer media_id=%s bytes=%s", media_id, destination.stat().st_size)
        return destination
    finally:
        temporary.unlink(missing_ok=True)


def _resolve_context_authuser(
    context: Any, project_id: str, authuser: int | None = None
) -> int | None:
    from .gflow_compat import active_flow_authuser

    if authuser is not None:
        return int(authuser)
    scoped = active_flow_authuser()
    if scoped is not None:
        return int(scoped)
    for page in getattr(context, "pages", ()) or ():
        url = str(getattr(page, "url", "") or "")
        m = re.match(r"^https://flow\.google\.com/u/(\d+)/", url)
        if m and (not project_id or project_id in url):
            return int(m.group(1))
    return None


async def download_browser_original(
    context,
    project_id: str,
    media_id: str,
    out_dir: Path,
    *,
    authuser: int | None = None,
) -> Path:
    """Download an existing original through Flow's own UI, including blob downloads.

    This deliberately never reads or follows the player's preview URL: the /asb/
    preview may fail while Flow's original-size export still works.
    """
    from .config import flow_clip_url

    eff_user = _resolve_context_authuser(context, project_id, authuser)
    page = await context.new_page()
    target = flow_clip_url(project_id, media_id, eff_user)
    try:
        await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
        _verify_viewer(page, target)
        await page.wait_for_function(
            """() => [...document.querySelectorAll('button')].some(b =>
                ['download', 'more_vert'].includes(b.innerText.trim()) &&
                b.getClientRects().length && !b.disabled)""", timeout=30_000
        )
        return await _download_original_viewer(page, target, media_id, out_dir)
    finally:
        await page.close()


_DIRECT_GOOGLE_CDN_HOST_SUFFIXES = (
    "flow-content.google",
    "googleusercontent.com",
    "googleapis.com",
    "googlevideo.com",
)


def is_direct_google_cdn_url(url: str | None) -> bool:
    clean = str(url or "").strip()
    if not clean:
        return False
    try:
        parts = urlsplit(clean)
    except ValueError:
        return False
    if parts.scheme.lower() != "https" or parts.username is not None or parts.password is not None:
        return False
    host = (parts.hostname or "").strip().lower().rstrip(".")
    if not host:
        return False
    return any(
        host == suffix or host.endswith("." + suffix)
        for suffix in _DIRECT_GOOGLE_CDN_HOST_SUFFIXES
    )


async def resolve_signed_url_and_cloud_ingest(
    page,
    *,
    project_id: str | None,
    media_id: str | None,
    initial_url: str | None,
    initial_size_bytes: int | None,
    cloud_ingest_fn: Callable[[str, int | None], dict[str, Any]],
    wait_s: float = 35.0,
) -> tuple[bool, dict[str, Any] | None, str | None, int | None]:
    """Resolve a direct `flow-content.google` signed URL and hand it off to Cloud Hub.

    Returns `(ingested_ok, ingest_meta, resolved_signed_url, resolved_size_bytes)`.
    Never raises: on any error, returns `(False, None, resolved_url, resolved_size)` so the
    caller immediately falls back to local download (reusing `resolved_url` if obtained).
    """
    from gflow_cli.api.transports import migrated_recover

    signed_url: str | None = initial_url if is_direct_google_cdn_url(initial_url) else None
    expected_bytes: int | None = initial_size_bytes if signed_url else None

    if not signed_url and project_id and media_id:
        ctx = getattr(page, "context", None)
        open_tab = getattr(ctx, "new_page", None)
        clip_page = None
        try:
            target_page = await open_tab() if callable(open_tab) else page
            if target_page is not page:
                clip_page = target_page
            found = await migrated_recover._await_signed_record(
                target_page,
                project_id=str(project_id),
                media_id=str(media_id),
                wait_s=float(wait_s),
            )
            cand_url = str(found.get("url") or "").strip()
            if is_direct_google_cdn_url(cand_url):
                signed_url = cand_url
                raw_sz = found.get("size")
                expected_bytes = int(raw_sz) if isinstance(raw_sz, int) and raw_sz > 0 else initial_size_bytes
        except Exception as exc:
            logging.warning(
                "flow.cloud_ingest.resolve_url_failed media_id=%s error_type=%s err=%s",
                media_id,
                type(exc).__name__,
                str(exc)[:200],
            )
            return False, None, None, None
        finally:
            if clip_page is not None:
                try:
                    await clip_page.close()
                except Exception:
                    pass

    if not signed_url:
        return False, None, None, None

    try:
        res = await asyncio.to_thread(cloud_ingest_fn, signed_url, expected_bytes)
        if isinstance(res, dict) and res.get("ok"):
            logging.info(
                "flow.cloud_ingest.succeeded media_id=%s raw_bytes=%s dl_ms=%s queued_wm=%s",
                media_id,
                res.get("raw_bytes") or res.get("bytes"),
                res.get("download_ms"),
                res.get("queued_watermark"),
            )
            return True, res, signed_url, expected_bytes
        logging.warning(
            "flow.cloud_ingest.rejected media_id=%s reply=%s",
            media_id,
            str(res)[:200],
        )
    except Exception as exc:
        logging.warning(
            "flow.cloud_ingest.fallback_local media_id=%s error_type=%s err=%s",
            media_id,
            type(exc).__name__,
            str(exc)[:220],
        )
    return False, None, signed_url, expected_bytes


async def download_adaptive(page, record, out_dir: Path, direct_download) -> Path:
    """Choose by available media/UI, with bounded fallbacks and no generation.

    gflow-cli 0.97+ retrieves missing signed URLs natively via ``migrated_recover.read_clip``
    (observing ``as29s`` on an isolated ``/edit/<media_id>`` tab in ~10-16s without waiting
    for Angular menus or client-side blob export). Strip any ``/asb/`` preview proxy or
    poster URL so ``signed_url`` only ever streams a verified ``flow-content.google`` MP4,
    and retain ``original_ui`` as the secondary fallback.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    url = record.video_url or ''
    parsed = urlsplit(url)
    preview = parsed.hostname == 'flow.google.com' and parsed.path.startswith('/asb/')
    needs_clip_route = not url or preview
    effective_record = (
        replace(record, video_url=None, poster_url=None) if needs_clip_route else record
    )
    signed_budget_s = 60 if needs_clip_route else 30
    methods = ['signed_url', 'original_ui']
    errors = []
    for method in methods:
        try:
            if method == 'original_ui':
                async with asyncio.timeout(90):
                    path = await download_browser_original(page.context, record.project_id, record.media_id, out_dir)
            else:
                with tempfile.TemporaryDirectory(prefix='.flow-download-', dir=out_dir) as staging:
                    async with asyncio.timeout(signed_budget_s):
                        ctx = getattr(page, 'context', None)
                        open_tab = getattr(ctx, 'new_page', None) if needs_clip_route else None
                        if callable(open_tab):
                            clip_page = await open_tab()
                            try:
                                source = await direct_download(clip_page, effective_record, Path(staging))
                            finally:
                                await clip_page.close()
                        else:
                            source = await direct_download(page, effective_record, Path(staging))
                    if source is None:
                        raise RuntimeError('Completed media download returned no file')
                    source = Path(source)
                    _validate_mp4(source)
                    path = out_dir / (record.media_id + '.mp4')
                    source.replace(path)
            _validate_mp4(path)
            logging.info('flow.download.selected media_id=%s method=%s bytes=%s', record.media_id, method, path.stat().st_size)
            return path
        except Exception as exc:
            errors.append(method + ':' + type(exc).__name__)
            logging.warning('flow.download.method_failed media_id=%s method=%s error_type=%s', record.media_id, method, type(exc).__name__)
    raise RuntimeError('Completed media download methods failed (' + ', '.join(errors) + ')')


async def recover_clip(
    context,
    project_id: str,
    media_id: str,
    out_dir: Path,
    *,
    authuser: int | None = None,
) -> Path:
    """Observe fresh result URLs from the original project's own traffic."""
    from .config import flow_clip_url, flow_project_url

    eff_user = _resolve_context_authuser(context, project_id, authuser)
    ready = asyncio.get_running_loop().create_future()
    page = await context.new_page()

    async def inspect(response):
        if "batchexecute" not in str(response.url) or ready.done():
            return
        try:
            frames = parse_frames(await response.text())
            for rpc, payload in frames:
                try:
                    record = generation_record(rpc, payload, media_id=media_id)
                except Exception:
                    continue
                if (record.media_id == media_id and record.project_id == project_id
                        and record.is_done and (record.video_url or record.poster_url)):
                    ready.set_result(record)
                    return
        except Exception:
            return

    page.on("response", inspect)
    try:
        await page.goto(flow_project_url(project_id, eff_user),
                        wait_until="domcontentloaded", timeout=45_000)
        try:
            record = await asyncio.wait_for(asyncio.shield(ready), timeout=5)
        except TimeoutError:
            # The library does not fetch a clip's signed URL until its viewer
            # opens. Address the original media directly, never click Generate.
            target = flow_clip_url(project_id, media_id, eff_user)
            await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
            _verify_viewer(page, target)
            record = None
            if ready.done():
                record = ready.result()
            else:
                try:
                    record = await asyncio.wait_for(asyncio.shield(ready), timeout=12)
                except TimeoutError:
                    record = None
            if record is None:
                video = page.locator("video.main-video").first
                try:
                    await video.wait_for(state="attached", timeout=10_000)
                    await page.wait_for_function(
                        "() => !!document.querySelector('video.main-video')?.currentSrc", timeout=10_000
                    )
                    url = await video.evaluate("element => element.currentSrc")
                except PlaywrightTimeoutError:
                    # Reload the exact same media once, then wait for either the
                    # legacy player, an observed as29s signed URL, or the viewer UI.
                    logging.info("flow.download.viewer_reload media_id=%s", media_id)
                    await page.reload(wait_until="domcontentloaded", timeout=45_000)
                    _verify_viewer(page, target)
                    if ready.done():
                        record = ready.result()
                        path = await MigratedComposer().download(page, record, out_dir)
                        if path is not None:
                            return path
                    try:
                        await page.wait_for_function(
                            """() => !!document.querySelector('video.main-video')?.currentSrc ||
                                [...document.querySelectorAll('button')].some(b =>
                                    ['download', 'more_vert'].includes(b.innerText.trim()) && b.getClientRects().length && !b.disabled)""",
                            timeout=45_000,
                        )
                    except PlaywrightTimeoutError:
                        if ready.done():
                            record = ready.result()
                            path = await MigratedComposer().download(page, record, out_dir)
                            if path is not None:
                                return path
                        raise
                    _verify_viewer(page, target)
                    if ready.done():
                        record = ready.result()
                        path = await MigratedComposer().download(page, record, out_dir)
                        if path is not None:
                            return path
                    url = await page.evaluate("() => document.querySelector('video.main-video')?.currentSrc || ''")
                    if not url:
                        return await _download_original_viewer(page, target, media_id, out_dir)
                # fetch_mp4 validates the download host and MP4 header. The verified
                # /edit/<media_id> route binds this viewer URL to the original task.
                record = GenerationRecord("", project_id, media_id, 3, video_url=url)
        path = await MigratedComposer().download(page, record, out_dir)
        if path is None:
            raise RuntimeError("Completed media download returned no file")
        return path
    finally:
        page.remove_listener("response", inspect)
        if not ready.done():
            ready.cancel()
        await page.close()


async def probe_or_recover_submitted_clip(
    context,
    project_id: str,
    media_id: str,
    out_dir: Path,
    *,
    wait_s: float = 45.0,
) -> Path | None:
    """Recover an already-submitted video clip when status polling dropped or timed out (#1509/#1698).

    Opens `/project/<project_id>/edit/<media_id>` in an isolated tab (never clicks Generate):
    - If Flow reports the record failed (`status=4`), returns `None` immediately.
    - If Flow reports the record is still running (`status in {2, 6}`), re-probes up to `wait_s`.
    - Once `record.is_done`, downloads and validates the full original MP4; if the clip is
      confirmed `done` on Flow's backend but CDN transfer fails, raises `CompletedVideoDownloadError`
      so `worker.py` preserves `media_id` in `download_pending` rather than discarding a billed clip.
    """
    if not project_id or not media_id:
        return None
    from .config import flow_clip_url

    eff_user = _resolve_context_authuser(context, project_id)
    loop = asyncio.get_running_loop()
    deadline = loop.time() + max(8.0, float(wait_s))
    target = flow_clip_url(project_id, media_id, eff_user)
    latest_state: dict[str, GenerationRecord | None] = {"record": None}
    page = await context.new_page()

    async def _on_response(response):
        if "batchexecute" not in str(getattr(response, "url", "")):
            return
        try:
            text = await response.text()
        except Exception:
            return
        for rpc, payload in parse_frames(text):
            try:
                rec = generation_record(rpc, payload, media_id=media_id)
            except Exception:
                continue
            if rec.media_id == media_id:
                prev = latest_state["record"]
                if prev is None or rec.is_done or rec.is_failed or (rec.video_url and not prev.video_url):
                    latest_state["record"] = rec

    page.on("response", _on_response)
    try:
        attempt = 0
        while loop.time() < deadline:
            attempt += 1
            try:
                if attempt == 1:
                    await page.goto(target, wait_until="domcontentloaded", timeout=35_000)
                else:
                    await page.reload(wait_until="domcontentloaded", timeout=35_000)
            except Exception as nav_exc:
                logging.warning(
                    "flow.recover.post_submit_nav_failed media_id=%s attempt=%s err=%s",
                    media_id,
                    attempt,
                    type(nav_exc).__name__,
                )
                break

            # Wait up to 8s per load for `as29s` / listing status frame
            probe_end = min(deadline, loop.time() + 8.0)
            while loop.time() < probe_end:
                rec = latest_state["record"]
                if rec is not None and (rec.is_done or rec.is_failed):
                    break
                await page.wait_for_timeout(500)

            rec = latest_state["record"]
            if rec is not None and rec.is_failed:
                logging.info(
                    "flow.recover.post_submit_confirmed_failed media_id=%s status=%s",
                    media_id,
                    rec.status,
                )
                return None
            if rec is not None and rec.is_done:
                logging.warning(
                    "flow.recover.post_submit_found_done media_id=%s workflow_id=%s bytes=%s",
                    media_id,
                    rec.workflow_id,
                    rec.size_bytes,
                )
                try:
                    path = await MigratedComposer().download(page, rec, out_dir)
                    if path is None:
                        raise RuntimeError("Recovered done record returned no local file")
                    _validate_mp4(Path(path))
                    return Path(path)
                except CompletedVideoDownloadError:
                    raise
                except Exception as dl_exc:
                    raise CompletedVideoDownloadError(rec, dl_exc) from dl_exc

            # Fallback check: did `<video class="main-video">` already attach with a playable src?
            try:
                vid_src = await page.evaluate(
                    "() => document.querySelector('video.main-video')?.currentSrc || ''"
                )
            except Exception:
                vid_src = ""
            if isinstance(vid_src, str) and vid_src.startswith("https://"):
                synth = GenerationRecord("", project_id, media_id, 3, video_url=vid_src)
                try:
                    path = await MigratedComposer().download(page, synth, out_dir)
                    if path is not None:
                        _validate_mp4(Path(path))
                        return Path(path)
                except CompletedVideoDownloadError:
                    raise
                except Exception as dl_exc:
                    raise CompletedVideoDownloadError(synth, dl_exc) from dl_exc

            if loop.time() + 2.0 < deadline:
                await page.wait_for_timeout(3_000)
        return None
    finally:
        page.remove_listener("response", _on_response)
        try:
            await page.close()
        except Exception:
            pass

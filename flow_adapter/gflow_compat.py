from __future__ import annotations

import asyncio
from collections import OrderedDict
import contextlib
from contextvars import ContextVar
from dataclasses import dataclass, field, replace as dc_replace
import logging
import os
import re
import tempfile
import threading
import time
from pathlib import Path
from typing import Any, Callable

os.environ.setdefault("GFLOW_CLI_TELEMETRY", "0")
os.environ.setdefault("GFLOW_CLI_UPDATE_CHECK", "0")

from gflow_cli.errors import MediaUploadRejectedError, TransportTimeoutError

from . import asset_cache, humanize, page_guard
from .platform_keys import move_to_end_shortcut, select_all_shortcut


KNOWN_SUBMIT_RPCS: frozenset[str] = frozenset(
    {"YhhmEf", "eb1hJf", "MZZa6b", "nprQif", "fZytfe", "ogiZ0b"}
)
KNOWN_NON_SUBMIT_RPCS: frozenset[str] = frozenset(
    {
        "WuwhI",
        "HTrJv",
        "nzlxg",
        "DTaVef",
        "o30O0e",
        "UpteDb",
        "eAenfb",
        "Zzl0ze",
        "jwpduf",
        "as29s",
        "maseQ",
        "jHPbke",
        "o8DA4",
        "SPrCad",
        "p0UkFb",
        "rqZuUc",
        "uwAyfb",
        "tRARke",
        "yBhWQ",
        "mrlkwd",
        "qJcgMc",
        "ve2Lsc",
        "NfrxTb",
        "Yizz8d",
        "cPZSdc",
        "KV2T2d",
        "LPzVkd",
        "ngNC2",
    }
)
_STALE_EDITOR_IDLE_MS = 30 * 60 * 1000
_STALE_EDITOR_MAX_AGE_MS = 2 * 60 * 60 * 1000
_SUBMIT_DISPATCH_WATCHDOG_S = 32.0
_CHECK_EDITOR_AGE_JS = """() => {
    const now = Date.now();
    const origin = Number((typeof performance !== 'undefined' && performance.timeOrigin) || now);
    const prev = Number(window.__flowAdapterLastActiveAt || origin);
    window.__flowAdapterLastActiveAt = now;
    return {
        idleMs: Math.max(0, now - prev),
        ageMs: Math.max(0, now - origin),
    };
}"""


_R2V_DURATION_LOCK = threading.Lock()
_FLOW_RECORD_FAILURES_LOCK = threading.Lock()
_FLOW_RECORD_FAILURES: OrderedDict[str, str] = OrderedDict()
_FLOW_RECORD_FAILURES_MAX = 256
_UPLOAD_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)
_SAFE_RPC_REASON_RE = re.compile(r"^[A-Z0-9_]{1,80}$")
_INSTALLED = False
_UPLOAD_ATTEMPT: ContextVar = ContextVar("flow_upload_attempt", default=None)
_JOB_RUN_CONTEXT: ContextVar["JobRunScope | None"] = ContextVar("flow_job_run_context", default=None)
_ACTIVE_AUTHUSER: ContextVar[int | None] = ContextVar("flow_active_authuser", default=None)
_FLOW_URL_USER_RE = re.compile(r"^https://flow\.google\.com/u/(\d+)/")


@dataclass
class JobRunScope:
    job_id: str
    profile_id: int
    project_id: str
    authuser: int | None = None
    asset_cache: asset_cache.AssetCache | None = None
    request: Any = None
    prompt: str = ""
    fresh_upload_ids: list[str] = field(default_factory=list)
    images_uploaded: int = 0
    images_cached: int = 0
    settings_s: float = 0.0
    upload_s: float = 0.0
    attach_s: float = 0.0
    prompt_s: float = 0.0
    submitted_mono: float | None = None
    cloud_done_mono: float | None = None
    url_grace_s: float = 0.0
    download_s: float = 0.0
    cloud_ingest_fn: Callable[[str, int | None], dict[str, Any]] | None = None
    cloud_cached: bool = False
    cloud_ingest_meta: dict[str, Any] = field(default_factory=dict)


def active_flow_authuser() -> int | None:
    scope = _JOB_RUN_CONTEXT.get()
    if scope is not None and scope.authuser is not None:
        return int(scope.authuser)
    return _ACTIVE_AUTHUSER.get()


@contextlib.contextmanager
def flow_authuser_scope(authuser: int | None):
    norm = int(authuser) if authuser is not None else None
    token = _ACTIVE_AUTHUSER.set(norm)
    try:
        yield norm
    finally:
        _ACTIVE_AUTHUSER.reset(token)


class _FlowUrlTemplate(str):
    """Concurrency-safe str template injecting ``/u/<N>`` for multi-account tabs."""

    def format(self, *args: Any, **kwargs: Any) -> str:
        rendered = super().format(*args, **kwargs)
        u_idx = active_flow_authuser()
        if u_idx is not None and int(u_idx) > 0 and rendered.startswith("https://flow.google.com/project/"):
            return rendered.replace(
                "https://flow.google.com/project/",
                f"https://flow.google.com/u/{int(u_idx)}/project/",
                1,
            )
        return rendered


@contextlib.contextmanager
def job_run_scope(scope: JobRunScope):
    token = _JOB_RUN_CONTEXT.set(scope)
    auth_token = _ACTIVE_AUTHUSER.set(int(scope.authuser) if scope.authuser is not None else None)
    try:
        yield scope
    finally:
        _ACTIVE_AUTHUSER.reset(auth_token)
        _JOB_RUN_CONTEXT.reset(token)


class UploadDiagnosticError(MediaUploadRejectedError):
    def __init__(self, cause: BaseException, diagnostics: dict):
        super().__init__(detail=str(cause), status=getattr(cause, "status", None))
        self.diagnostics = diagnostics


class SubmitRequestNeverDispatchedError(TransportTimeoutError):
    submit_request_never_sent = True

    def __init__(self, detail: str):
        super().__init__(detail=detail)
        self.submit_request_never_sent = True



def _rpcid(url: str) -> str | None:
    """Bridge the RPC URL helper rename in gflow-cli 0.86.0."""
    from gflow_cli.api.transports import migrated_composer

    parser = getattr(migrated_composer, "_rpcid", None)
    if parser is None:
        parser = migrated_composer.url_rpcid
    return parser(url)


def _jitter_ms(base_ms: int, variance: float = 0.25) -> int:
    """Match gflow-cli's UI timing jitter for adapter-owned gestures."""
    from gflow_cli.api.transports.ui_automation import _jitter_ms as gflow_jitter_ms

    return gflow_jitter_ms(base_ms, variance=variance)


async def _wait_jitter(page: Any, base_ms: int, variance: float = 0.25) -> None:
    delay = _jitter_ms(base_ms, variance)
    if delay:
        await page.wait_for_timeout(delay)

_CAPTURE_RPC_FETCH_JS = """() => {
    if (!window.__flowAdapterMaseqCapture) {
        const originalFetch = window.fetch;
        const wrappedFetch = async function(...args) {
            const response = await originalFetch.apply(this, args);
            const url = String(args[0]?.url || args[0] || '');
            let bodyRpc = '';
            if (url.includes('batchexecute') && !/[?&]rpcids=/.test(url)) {
                try {
                    const rawBody = args[1]?.body;
                    const textBody = typeof rawBody === 'string'
                        ? decodeURIComponent(rawBody.replace(/\\+/g, ' '))
                        : (rawBody && typeof rawBody.toString === 'function'
                            ? decodeURIComponent(String(rawBody).replace(/\\+/g, ' '))
                            : '');
                    const m = textBody.match(/f\\.req=\\[\\[\\["([A-Za-z0-9]+)"/);
                    if (m) bodyRpc = m[1];
                } catch (_) { /* ignore non-text bodies */ }
            }
            const rpcId = (url.match(/[?&]rpcids=([^&]+)/) || [])[1] || bodyRpc;
            const isUpload = rpcId === 'maseQ';
            const isSubmit = /^(?:YhhmEf|eb1hJf|MZZa6b|nprQif)$/.test(rpcId);
            const isStatus = /^(?:jwpduf|as29s)$/.test(rpcId);
            const isProject = rpcId === 'jHPbke';
            const isImage = /^(?:ogiZ0b|Z9cAtf|iFxMud)$/.test(rpcId);
            if (isUpload || isSubmit || isStatus || isProject || isImage) {
                try {
                    response.clone().text().then(
                        body => {
                            const replies = isUpload
                                ? window.__flowAdapterMaseqReplies
                                : isSubmit
                                    ? window.__flowAdapterSubmitReplies
                                    : isStatus
                                        ? window.__flowAdapterStatusReplies
                                        : isImage
                                            ? window.__flowAdapterImageReplies
                                            : window.__flowAdapterProjectReplies;
                            const rpc = isUpload ? 'maseQ' : rpcId;
                            replies.push({url, responseUrl: response.url, rpc, body});
                            if (replies.length > 48) replies.shift();
                        },
                        () => { /* CDP may still have the body. */ }
                    );
                } catch (_) { /* Never interfere with Flow's own fetch. */ }
            }
            return response;
        };
        // Present the observer as the native function it wraps.
        try {
            Object.defineProperty(wrappedFetch, 'name', {value: originalFetch.name});
            Object.defineProperty(wrappedFetch, 'length', {value: originalFetch.length});
            const nativeText = Function.prototype.toString.call(originalFetch);
            Object.defineProperty(wrappedFetch, 'toString', {
                value: function toString() { return nativeText; },
                writable: true, configurable: true,
            });
        } catch (_) { /* cosmetic only */ }
        window.fetch = wrappedFetch;
        window.__flowAdapterMaseqCapture = true;
    }
    window.__flowAdapterMaseqReplies = [];
    window.__flowAdapterSubmitReplies = [];
    window.__flowAdapterStatusReplies = [];
    window.__flowAdapterProjectReplies = [];
    window.__flowAdapterImageReplies = [];
}"""


def _is_patchright(obj: Any) -> bool:
    return type(obj).__module__.startswith("patchright")


async def main_world_evaluate(page: Any, expression: str, arg: Any = None) -> Any:
    """Evaluate in the page's own JS world.

    Patchright evaluates in an isolated world by default, where the page's
    ``window.fetch`` and globals written by the capture script are invisible.
    The RPC-body fallback must observe Flow's real fetch, so it runs in the
    main world on both engines.
    """
    if _is_patchright(page):
        return await page.evaluate(expression, arg, isolated_context=False)
    if arg is None:
        return await page.evaluate(expression)
    return await page.evaluate(expression, arg)


async def _upload_text_with_browser_fallback(original: Any, response: Any) -> str:
    """Read critical Flow replies via the page when CDP loses the response body."""
    from gflow_cli.api.transports.migrated_composer import (
        STATUS_RPCS,
        SUBMIT_RPCS,
        UPLOAD_RPC,
        CREATE_PROJECT_RPC,
    )

    IMAGE_RPCS = ("ogiZ0b", "Z9cAtf", "iFxMud")
    url = str(getattr(response, "url", ""))
    rpcid = _rpcid(url)
    if rpcid is None and "batchexecute" in url:
        from gflow_cli.api.transports import migrated_composer

        req = getattr(response, "request", None)
        if req is not None:
            rpcid = migrated_composer.body_rpcid(migrated_composer.request_body(req))
    if (
        rpcid != UPLOAD_RPC
        and rpcid not in SUBMIT_RPCS
        and rpcid not in STATUS_RPCS
        and rpcid != CREATE_PROJECT_RPC
        and rpcid not in IMAGE_RPCS
    ):
        return await original(response)
    reply_bucket = (
        "__flowAdapterMaseqReplies"
        if rpcid == UPLOAD_RPC
        else "__flowAdapterSubmitReplies"
        if rpcid in SUBMIT_RPCS
        else "__flowAdapterStatusReplies"
        if rpcid in STATUS_RPCS
        else "__flowAdapterImageReplies"
        if rpcid in IMAGE_RPCS
        else "__flowAdapterProjectReplies"
    )
    original_error: Exception | None = None
    try:
        body = await original(response)
        if body:
            if rpcid == UPLOAD_RPC:
                return body
            from gflow_cli.api.transports.batchexecute import parse_frames, rpc_errors

            if any(rid == rpcid for rid, _ in parse_frames(body)) or any(
                error.rpcid == rpcid for error in rpc_errors(body)
            ):
                return body
    except Exception as exc:
        original_error = exc
    try:
        page = response.request.frame.page
        finder = """({url, rpc, bucket}) => {
                const replies = window[bucket] || [];
                const hit = replies.find(item => item.body && (
                    item.url === url || item.responseUrl === url || item.rpc === rpc));
                return hit ? hit.body : false;
            }"""
        finder_arg = {"url": url, "rpc": rpcid, "bucket": reply_bucket}
        budget = 20.0 if rpcid in {UPLOAD_RPC, CREATE_PROJECT_RPC} else 10.0
        captured = None
        if _is_patchright(page):
            # Patchright's wait_for_function cannot target the main world.
            deadline = asyncio.get_running_loop().time() + budget
            while asyncio.get_running_loop().time() < deadline:
                captured = await main_world_evaluate(page, finder, finder_arg)
                if isinstance(captured, str) and captured:
                    break
                await asyncio.sleep(0.25)
        else:
            handle = await page.wait_for_function(finder, arg=finder_arg, timeout=int(budget * 1000))
            captured = await handle.json_value()
        if isinstance(captured, str) and captured:
            logging.info("migrated.rpc_body_recovered rpc=%s source=browser_fetch body_bytes=%s", rpcid, len(captured.encode("utf-8")))
            return captured
    except Exception:
        pass
    if original_error is not None:
        logging.warning("migrated.rpc_body_unavailable rpc=%s read_error=%s", rpcid, type(original_error).__name__)
        raise original_error
    return body


def _upload_reply_diagnostic(status: int, text: str) -> dict[str, Any]:
    """Summarize a Flow upload response without retaining its contents or IDs."""
    from gflow_cli.api.transports.batchexecute import parse_frames, rpc_errors

    frames = parse_frames(text)
    errors = rpc_errors(text)
    rpc_ids = sorted(
        {rpcid for rpcid, _ in frames}
        | {error.rpcid for error in errors}
    )
    shapes = sorted(
        {
            f"{type(payload).__name__}[{len(payload)}]"
            if isinstance(payload, (list, dict))
            else type(payload).__name__
            for _, payload in frames
        }
    )
    reasons = sorted(
        {
            reason
            for error in errors
            for reason in error.reasons
            if _SAFE_RPC_REASON_RE.fullmatch(reason)
        }
    )
    return {
        "status": status,
        "body_bytes": len(text.encode("utf-8", errors="replace")),
        "xssi": text.lstrip().startswith(")]}'"),
        "html": bool(re.match(r"\s*(?:<!doctype\s+html|<html)\b", text, re.IGNORECASE)),
        "rpc_ids": rpc_ids,
        "frame_shapes": shapes,
        "frame_count": len(frames),
        "uuid_count": len(set(_UPLOAD_UUID_RE.findall(text))),
        "rpc_error_codes": sorted({error.code for error in errors if error.code is not None}),
        "rpc_error_reasons": reasons,
    }


def _log_upload_reply_diagnostic(summary: dict[str, Any]) -> None:
    """Log only protocol shape and allow-listed RPC error identifiers."""
    logging.warning(
        "migrated.upload_reply_diagnostic status=%s body_bytes=%s xssi=%s html=%s "
        "rpc_ids=%s frame_shapes=%s frame_count=%s uuid_count=%s "
        "rpc_error_codes=%s rpc_error_reasons=%s",
        summary["status"],
        summary["body_bytes"],
        summary["xssi"],
        summary["html"],
        summary["rpc_ids"],
        summary["frame_shapes"],
        summary["frame_count"],
        summary["uuid_count"],
        summary["rpc_error_codes"],
        summary["rpc_error_reasons"],
    )


def _duration_number(label: str) -> int | None:
    """Read the leading duration number from any localized Flow label."""
    match = re.match(r"^\s*(4|6|8|10)(?:\D|$)", label)
    return int(match.group(1)) if match else None


_COUNT_DURATION_UNIT_RE = re.compile(
    r"^\s*(?:s|sec\w*|sek\w*|seg\w*|giây|秒|초|сек\w*)\.?\s*$",
    re.IGNORECASE,
)


def _count_number(label: str) -> int | None:
    """Read a video/image count radio label across locales ('x1', '1-mal', '1 vez', '1 lần')."""
    cleaned = (label or "").strip()
    if not cleaned or ":" in cleaned or "/" in cleaned or "." in cleaned:
        return None
    match = re.match(r"^[x×]?\s*([1-4])(?![0-9pPkK])(.*)$", cleaned, re.IGNORECASE)
    if not match:
        return None
    number = int(match.group(1))
    rest = match.group(2).strip()
    if not rest:
        return number
    if re.search(r"\d", rest):
        return None
    if _COUNT_DURATION_UNIT_RE.match(rest):
        return None
    if re.match(r"^(?:[x×]|[-\s]*[^\W\d_]+(?:\s+[^\W\d_]+)?)$", rest, re.UNICODE):
        return number
    return None


def _record_flow_failure(workflow_id: str | None, media_id: str | None, message: str) -> None:
    if not message:
        return
    with _FLOW_RECORD_FAILURES_LOCK:
        for key in (workflow_id, media_id):
            if not key:
                continue
            _FLOW_RECORD_FAILURES[key] = message
            _FLOW_RECORD_FAILURES.move_to_end(key)
        while len(_FLOW_RECORD_FAILURES) > _FLOW_RECORD_FAILURES_MAX:
            _FLOW_RECORD_FAILURES.popitem(last=False)


def _lookup_flow_failure(workflow_id: str | None, media_id: str | None) -> str | None:
    with _FLOW_RECORD_FAILURES_LOCK:
        for key in (workflow_id, media_id):
            if key and key in _FLOW_RECORD_FAILURES:
                return _FLOW_RECORD_FAILURES[key]
    return None


def _extract_record_failure_message(
    payload: Any,
    *,
    workflow_id: str | None = None,
    media_id: str | None = None,
) -> str | None:
    """Extract Flow's real failure (code, text) from rec[5][8] = [status, [code, text], ...]."""
    from gflow_cli.api.transports import batchexecute

    want: tuple[int, str] | None = None
    if workflow_id is not None:
        want = (0, workflow_id)
    elif media_id is not None:
        want = (2, media_id)
    rec = batchexecute.find_record(payload, want)
    if rec is None:
        return None
    status_cell = batchexecute._as_list(batchexecute._at(rec, 5, 8))
    if not status_cell or len(status_cell) < 2:
        return None
    status = status_cell[0]
    if isinstance(status, int) and status == 3:
        return None
    pair = batchexecute._as_list(status_cell[1])
    if not pair:
        return None
    code = pair[0] if isinstance(pair[0], int) and not isinstance(pair[0], bool) else None
    text = pair[1].strip() if len(pair) >= 2 and isinstance(pair[1], str) else ""
    if code is not None and text:
        return f"Flow failed the generation (code {code}): {text}"
    if text:
        return f"Flow failed the generation: {text}"
    if code is not None:
        return f"Flow failed the generation (code {code})"
    return None


async def _select_with_localized_duration(
    original: Any,
    self: Any,
    page: Any,
    pane: Any,
    *,
    axis: str,
    lig: str | None = None,
    text: str | None = None,
) -> None:
    if axis not in {"duration", "count"} or not text:
        return await original(self, page, pane, axis=axis, lig=lig, text=text)

    parser = _duration_number if axis == "duration" else _count_number
    requested = parser(text)
    if requested is None:
        return await original(self, page, pane, axis=axis, lig=lig, text=text)
    radios = pane.locator("[role='radio']")
    for index, label in enumerate(await radios.all_text_contents()):
        if parser(label) != requested:
            continue
        target = radios.nth(index)
        if await target.get_attribute("aria-checked") == "true":
            return
        await target.click(timeout=4000)
        await asyncio.sleep(_jitter_ms(200) / 1000)
        if await radios.nth(index).get_attribute("aria-checked") == "true":
            return
        break
    # Preserve gflow-cli's detailed capability error when the requested number
    # truly is not offered for the selected account/model.
    return await original(self, page, pane, axis=axis, lig=lig, text=text)


async def _attach_reference_images(self: Any, page: Any, paths: tuple[Path, ...]) -> None:
    """Attach references on flow.google.com across localized consent dialogs.

    gflow-cli 0.67 only recognizes a small set of translated affirmative labels.
    IXBrowser profiles can render Vietnamese (and other locales), so identify the
    nested upload-consent dialog structurally and choose its final action.
    """
    from gflow_cli.api.transports.migrated_composer import _ligature

    ingredient_chips = page.locator(
        ".base-prompt-box flow-ingredient-bar flow-ingredient-chip"
    )

    # A persistent IXBrowser tab keeps an unfinished draft even across reloads.
    # Never let ingredients left by a failed/diagnostic job leak into this one.
    if await ingredient_chips.count():
        clear = page.locator(".base-prompt-box button.clear-button:visible").first
        await clear.click(timeout=5000)
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('.base-prompt-box flow-ingredient-bar flow-ingredient-chip').length === 0",
                timeout=10_000,
            )
        except Exception as exc:
            raise RuntimeError(
                "Flow reference attachment error: stale composer ingredients could not be cleared"
            ) from exc

    for expected_count, path in enumerate(paths, 1):
        add = page.locator(
            ".base-prompt-box button.add-menu-trigger:visible"
        ).first
        await _wait_jitter(page, 800, variance=0.4)
        await add.click(timeout=5000)
        picker = page.locator("[role='dialog'].mobile-overlay:visible").first
        await picker.wait_for(state="visible", timeout=8000)
        upload = picker.locator("button.upload-button:visible").first
        await upload.wait_for(state="visible", timeout=8000)
        dialog_count = await page.locator("[role='dialog']:visible").count()
        async with page.expect_file_chooser(timeout=5000) as chooser_info:
            await upload.click(timeout=5000)
        chooser = await chooser_info.value
        await _wait_jitter(page, 600, variance=0.35)
        await chooser.set_files(str(path))

        # A first upload may open a localized confirmation above the asset
        # picker. It is the newly-added, top-most dialog and its last button is
        # the affirmative action; this does not depend on UI language.
        try:
            await page.wait_for_function(
                "count => Array.from(document.querySelectorAll('[role=dialog]')).filter(e => e.offsetParent !== null).length > count",
                arg=dialog_count,
                timeout=10_000,
            )
        except Exception:
            pass
        visible_dialogs = page.locator("[role='dialog']:visible")
        if await visible_dialogs.count() > dialog_count:
            actions = visible_dialogs.last.locator("button:visible")
            if await actions.count() >= 2:
                await actions.last.click(timeout=5000)

        exact_name = re.compile(rf"^\s*{re.escape(path.name)}\s*$", re.IGNORECASE)
        asset = picker.locator("button.asset-item").filter(
            has=page.locator(".asset-title").filter(has_text=exact_name)
        ).first
        await asset.wait_for(state="visible", timeout=60_000)

        # The asset row is inserted immediately, while its media upload is still
        # running. Clicking that loading row only selects it in the single-select
        # list; it does *not* attach an ingredient. Wait for the thumbnail that
        # marks the completed upload before clicking.
        spinner = asset.locator("mat-spinner")
        if await spinner.count():
            await spinner.wait_for(state="hidden", timeout=90_000)
        await asset.locator("img.asset-thumbnail-image").wait_for(
            state="visible", timeout=90_000
        )

        attached = False
        for _ in range(3):
            await _wait_jitter(page, 800, variance=0.4)
            await asset.click(timeout=5000)
            try:
                await picker.wait_for(state="hidden", timeout=10_000)
                await page.wait_for_function(
                    "expected => document.querySelectorAll('.base-prompt-box flow-ingredient-bar flow-ingredient-chip').length === expected",
                    arg=expected_count,
                    timeout=10_000,
                )
                attached = True
                break
            except Exception:
                # If the picker stayed open, Angular had not committed the
                # selection yet. Retry the ready row; never advance to the next
                # file until this ingredient is visible in the composer.
                if not await picker.count() or not await picker.is_visible():
                    break
                await _wait_jitter(page, 2000 + _ * 500, variance=0.3)
        if not attached:
            actual = await ingredient_chips.count()
            raise RuntimeError(
                "Flow reference attachment incomplete: "
                f"expected {expected_count} composer ingredient(s) after {path.name}, got {actual}; "
                "generation was not submitted"
            )

    actual = await ingredient_chips.count()
    if actual != len(paths):
        raise RuntimeError(
            "Flow reference attachment incomplete before submit: "
            f"expected {len(paths)}, got {actual}; generation was not submitted"
        )


async def _open_pane_resilient(original: Any, self: Any, page: Any) -> Any:
    """Retry a settings overlay that opened before Angular hydrated its radios."""
    from gflow_cli.errors import UiSelectorDriftError

    try:
        return await original(self, page)
    except UiSelectorDriftError:
        groups = page.locator("[role='radiogroup']:visible")
        try:
            await groups.first.wait_for(state="visible", timeout=15_000)
            return page.locator("body")
        except Exception:
            pass

        await page.keyboard.press("Escape")
        await _wait_jitter(page, 500)
        await page.locator(".settings-trigger-button").first.click(timeout=5000)
        pane = page.locator(".cdk-overlay-pane").filter(
            has=page.locator("[role='radiogroup']")
        ).last
        await pane.locator("[role='radiogroup']").first.wait_for(
            state="visible", timeout=15_000
        )
        return pane


def _reference_picker(page: Any) -> Any:
    # New Flow cohorts render the same asset picker without role=dialog.
    return page.locator("[role='dialog']:visible, flow-add-menu-popover-content:visible").last


async def _plain_composer_text(composer: Any) -> str:
    return await page_guard.read_composer_plain_text(composer)

PICKER_SEARCH_SUFFIX_LEN = 8


def _picker_search_query(name: str, *, suffix_len: int = PICKER_SEARCH_SUFFIX_LEN) -> str:
    """Return a compact, high-entropy tail query for Flow's asset-picker search.

    gflow names uploaded files ``<stem>-<8-hex><.ext>`` (56+ chars with job IDs).
    Flow's ``UpteDb`` asset search matches substrings, whereas file extensions
    (``.jpg`` / ``.png``) add keystrokes without uniqueness. Taking the trailing
    8 characters of the filename stem captures the full 32-bit random hex tag in
    8 keystrokes while option selection still filters on the full ``name``.
    """
    cleaned = (name or "").strip()
    if len(cleaned) <= suffix_len:
        return cleaned
    stem = Path(cleaned).stem
    if len(stem) >= suffix_len:
        return stem[-suffix_len:]
    return cleaned[-max(suffix_len, 12):]


async def _remove_failed_mention_query(
    page: Any, composer: Any, before_text: str, name: str, query: str | None = None
) -> None:
    await page.keyboard.press("Escape")
    await composer.click(timeout=5000)
    # click() places the caret at the pointer coordinates in ProseMirror. The
    # old code then backspaced from the middle of the paragraph, corrupting the
    # filename and preventing every later '@' gesture from opening its picker.
    await page.keyboard.press(move_to_end_shortcut())
    current_text = await _plain_composer_text(composer)
    if not current_text.startswith(before_text):
        raise RuntimeError("migrated host: @mention text changed unexpectedly; refusing destructive cleanup")
    # Search text lives in the picker's INPUT, not the composer. Delete
    # only the actual appended text, never len(filename) worth of chips.
    suffix = current_text[len(before_text):]
    short = query if query is not None else _picker_search_query(name)
    if suffix.strip() not in {"", "@", "@" + name, "@" + short}:
        raise RuntimeError("migrated host: unknown @mention suffix; generation was not submitted")
    for _ in range(len(suffix)):
        await page.keyboard.press("Backspace")
    await _wait_jitter(page, 500)
    after_text = await _plain_composer_text(composer)
    if after_text != before_text:
        raise RuntimeError(
            "migrated host: failed @mention query cleanup changed existing "
            "composer text; generation was not submitted"
        )


async def _close_picker_or_confirm(
    page: Any,
    picker: Any,
    confirm: Any,
    *,
    grace_ms: int = 3000,
    hide_timeout_ms: int = 15_000,
) -> bool:
    """Wait concurrently for picker auto-close or a detail-view confirm button."""
    hide_task = asyncio.create_task(picker.wait_for(state="hidden", timeout=grace_ms))
    confirm_task = asyncio.create_task(confirm.wait_for(state="visible", timeout=grace_ms))
    clicked_confirm = False
    try:
        done, pending = await asyncio.wait(
            {hide_task, confirm_task}, return_when=asyncio.FIRST_COMPLETED
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)
        if hide_task in done and hide_task.exception() is None:
            return False
        if confirm_task in done and confirm_task.exception() is None:
            is_vis = getattr(confirm, "is_visible", None)
            if not callable(is_vis) or await is_vis():
                await _wait_jitter(page, 180, variance=0.3)
                await confirm.click(timeout=5000)
                clicked_confirm = True
    finally:
        for task in (hide_task, confirm_task):
            if not task.done():
                task.cancel()
            else:
                with contextlib.suppress(BaseException):
                    task.exception()
    await picker.wait_for(state="hidden", timeout=hide_timeout_ms)
    return clicked_confirm


async def _mention_by_name_resilient(
    original: Any,
    self: Any,
    page: Any,
    name: str,
    *,
    expect_chips: int,
    max_attempts: int | None = None,
) -> None:
    """Commit migrated R2V assets on cohorts whose picker ignores Enter.

    The picker can list the freshly uploaded asset correctly, but Enter only changes
    the highlighted option on some Flow cohorts.  Clicking the option opens its
    detail view; that view exposes the stable ``detail-add-to-prompt-btn`` commit
    control.  The chip count remains the guard against submitting an unbound R2V.
    """
    import gflow_cli.api.transports.migrated_composer as migrated_composer

    option_selector = migrated_composer.PICKER_OPTION + ":visible"
    confirm_selector = migrated_composer.PICKER_CONFIRM
    # Fresh uploads are eventually indexed by Flow's mention search.  The
    # upstream three-attempt budget is too short for batches of 3+ images and
    # commonly returns an empty picker even though the upload RPC succeeded.
    attempts = (
        max(1, int(max_attempts))
        if max_attempts is not None
        else max(6, migrated_composer.FRAME_SEARCH_ATTEMPTS)
    )
    pause = (
        1.5
        if max_attempts is not None
        else max(4.0, migrated_composer.FRAME_SEARCH_RETRY_PAUSE_S)
    )
    offered: list[str] = []
    short_query = _picker_search_query(name)
    use_full_name = False

    for attempt in range(1, attempts + 1):
        query = name if use_full_name else short_query
        before = len(await self.read_chips(page))
        composer = page.locator(migrated_composer.COMPOSER).first
        await composer.click(timeout=5000)
        await page.keyboard.press(move_to_end_shortcut())
        await _wait_jitter(page, 320, variance=0.35)
        before_text = await _plain_composer_text(composer)
        await page.keyboard.type("@", delay=_jitter_ms(110))
        picker = _reference_picker(page)
        try:
            await picker.wait_for(state="visible", timeout=5000)
            await _wait_jitter(page, 220, variance=0.35)
        except Exception:
            if attempt < attempts:
                await _remove_failed_mention_query(page, composer, before_text, name, query)
                await _wait_jitter(page, int(pause * 1000))
                continue
            raise RuntimeError(
                f"migrated host: typing '@' did not open the reference picker "
                f"after {attempts} attempts ({before} chip(s)); generation was not submitted"
            ) from None
        # Flow opens the mention dialog after '@', but focus can remain on the
        # composer (or nowhere) on some cohorts. Keyboard input is then lost
        # unless the dialog's top search field is explicitly clicked.
        search_box = None
        for selector in (
            "input[placeholder*='Search']:visible",
            "input[aria-label*='Search']:visible",
            "input[type='search']:visible",
            "input:visible",
        ):
            candidate = picker.locator(selector).first
            if await candidate.count():
                search_box = candidate
                break
        if search_box is None:
            raise RuntimeError(
                "migrated host: reference picker opened but its top search box "
                "was not found; generation was not submitted"
            )
        await search_box.click(timeout=5000)
        await _wait_jitter(page, 250, variance=0.3)
        await page.keyboard.type(query, delay=_jitter_ms(75))
        # Allow Angular's search debounce + server-side UpteDb query to replace
        # the pre-search asset list, resolving as soon as the unique match renders.
        await _wait_jitter(page, 280, variance=0.25)
        options = picker.locator(option_selector).filter(has_text=name)
        try:
            await options.first.wait_for(state="visible", timeout=3200)
        except Exception:
            pass
        offered = [t.strip() for t in await picker.locator(option_selector).all_text_contents()]
        if await options.count():
            await _wait_jitter(page, 260, variance=0.3)
            await options.first.click(timeout=5000)
            await _close_picker_or_confirm(
                page,
                picker,
                page.locator(confirm_selector).last,
                grace_ms=3000,
                hide_timeout_ms=15_000,
            )
            try:
                await page.wait_for_function(
                    "expected => document.querySelectorAll('.mention-chip').length === expected",
                    arg=expect_chips,
                    timeout=10_000,
                )
            except Exception:
                # The option click can close the picker before Angular commits
                # the mention. Treat this as a retryable commit miss, preserving
                # already attached chips.
                if attempt >= attempts:
                    raise
                await _remove_failed_mention_query(page, composer, before_text, name, query)
                await _wait_jitter(page, 1000)
                continue
            await page.keyboard.type(" ", delay=_jitter_ms(80))
            return
        if offered and query != name:
            # Suffix query returned candidates without the full name; fall back
            # to typing the full display name on subsequent attempts.
            use_full_name = True
        if attempt < attempts:
            await _remove_failed_mention_query(page, composer, before_text, name, query)
            await _wait_jitter(page, int(pause * 1000))
    raise RuntimeError(
        f"migrated host: {name!r} did not attach as a reference in {attempts} attempts "
        f"({len(await self.read_chips(page))} chip(s), expected {expect_chips}); "
        f"picker offered: {', '.join(offered[:6]) or '<nothing>'}"
    )


async def _pick_frame_by_name_resilient(
    original: Any,
    self: Any,
    page: Any,
    name: str,
    media_id: str,
    *,
    chip_label: str = "Start",
    expect_bound_chips: int = 1,
    max_attempts: int | None = None,
) -> None:
    """Search the Frames picker using the compact 8-char stem suffix while matching full name."""
    import gflow_cli.api.transports.migrated_composer as migrated_composer

    short_query = _picker_search_query(name)
    use_full_name = False
    attempts = (
        max(1, int(max_attempts))
        if max_attempts is not None
        else max(5, migrated_composer.FRAME_SEARCH_ATTEMPTS)
    )
    retry_pause = (
        1.5 if max_attempts is not None else migrated_composer.FRAME_SEARCH_RETRY_PAUSE_S
    )

    for attempt in range(1, attempts + 1):
        query = name if use_full_name else short_query
        picker = await self._open_frame_picker(page, chip_label)
        search = picker.locator(migrated_composer.PICKER_SEARCH).first
        await search.click(timeout=4000)
        if humanize.enabled():
            await _wait_jitter(page, 240, variance=0.3)
            await page.keyboard.type(query, delay=_jitter_ms(75))
        else:
            await page.keyboard.insert_text(query)
        await _wait_jitter(page, 300, variance=0.25)
        options = picker.locator(migrated_composer.PICKER_OPTION).filter(has_text=name)
        try:
            await options.first.wait_for(
                state="visible", timeout=int(migrated_composer.FRAME_PICKER_OPEN_S * 1000)
            )
        except Exception as exc:
            listed = [
                t.strip()
                for t in await picker.locator(migrated_composer.PICKER_OPTION).all_text_contents()
            ]
            if listed and query != name:
                use_full_name = True
            await page.keyboard.press("Escape")
            if attempt < attempts:
                migrated_composer.log.info(
                    "migrated.frame_search_miss", attempt=attempt, listed=len(listed)
                )
                await asyncio.sleep(retry_pause)
                continue
            raise migrated_composer.ReferenceNotFoundError(
                detail=(
                    f"migrated host: the frame picker lists no asset named {name!r} after "
                    f"{attempts} searches of {migrated_composer.FRAME_PICKER_OPEN_S:.0f}s "
                    f"(media {media_id}). The picker listed: "
                    f"{', '.join(repr(t) for t in listed[:8]) or 'nothing'}"
                ),
            ) from exc
        else:
            await options.first.click(timeout=4000)
            break

    pane = migrated_composer._picker_pane(page)
    confirm = pane.locator(migrated_composer.PICKER_CONFIRM).first
    had_confirm = False
    try:
        had_confirm = await _close_picker_or_confirm(
            page,
            pane,
            confirm,
            grace_ms=int(migrated_composer.FRAME_COMMIT_GRACE_S * 1000),
            hide_timeout_ms=int(migrated_composer.FRAME_COMMIT_HIDDEN_S * 1000),
        )
        if had_confirm:
            migrated_composer.log.info("migrated.frame_confirm_clicked", media_id=media_id, issue_ref="#792")
    except Exception as exc:
        why = (
            "even after its confirm was clicked"
            if had_confirm
            else f"and carries no confirm ({migrated_composer.PICKER_CONFIRM})"
        )
        raise migrated_composer.UiSelectorDriftError(
            detail=(
                "migrated host: the frame picker stayed open "
                f"{migrated_composer.FRAME_COMMIT_GRACE_S + migrated_composer.FRAME_COMMIT_HIDDEN_S:.1f}s "
                f"after picking {name!r} {why} (host=migrated)"
            ),
        ) from exc
    try:
        await (
            page.locator(migrated_composer.BOUND_CHIP)
            .nth(expect_bound_chips - 1)
            .wait_for(state="visible", timeout=int(migrated_composer.FRAME_THUMB_VISIBLE_S * 1000))
        )
    except Exception as exc:
        raise migrated_composer.UiSelectorDriftError(
            detail=(
                f"migrated host: the {chip_label} chip did not bind {name!r} — "
                f"fewer than {expect_bound_chips} bound chip(s) within "
                f"{migrated_composer.FRAME_THUMB_VISIBLE_S:.0f}s of the pick; refusing to submit what "
                "would go out as text-to-video (host=migrated)"
            ),
        ) from exc
    migrated_composer.log.info("migrated.frame_bound", media_id=media_id)


async def _committed_upload_from_grid(page: Any, display_name: str) -> str | None:
    if not display_name:
        return None
    matches = await page.locator("flow-image-tile").evaluate_all(
        r"""(tiles, name) => tiles.filter(tile => tile.innerText.split('\n').some(line => line.trim() === name))
        .map(tile => { const image = tile.querySelector('img[data-media-id]');
            if (!image || !image.complete || !image.naturalWidth || tile.querySelector('[role=progressbar]')) return null;
            const id = image.getAttribute('data-media-id');
            const url = new URL(image.src);
            const committed = (url.origin === location.origin && url.pathname.startsWith('/asb/')) ||
                (url.origin === 'https://flow-content.google' && url.pathname.startsWith('/image/' + id));
            return committed ? id : null; }).filter(Boolean)""",
        display_name,
    )
    ids = set(matches)
    if len(ids) == 1 and _UPLOAD_UUID_RE.fullmatch(next(iter(ids))):
        return next(iter(ids))
    return None


async def _upload_with_reconciliation(original: Any, self: Any, page: Any, project_id: str, image_path: Path) -> tuple[str, str]:
    # The page's own fetch can read the upload body even when IXBrowser's
    # CDP Network.getResponseBody fails. Arm it before the file chooser;
    # Upload replies are retained only until the next upload.
    await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)
    await _wait_jitter(page, 800, variance=0.4)
    state: dict[str, Any] = {}
    token = _UPLOAD_ATTEMPT.set(state)
    try:
        uploaded = await original(self, page, project_id, image_path)
        await _wait_jitter(page, 900, variance=0.4)
        return uploaded
    except Exception as exc:
        from gflow_cli.errors import MediaUploadRejectedError
        if not isinstance(exc, MediaUploadRejectedError):
            raise
        # The exact run-unique display name prevents adopting a prior upload.
        name = state.get("display_name", "")
        inspection_errors = []
        try:
            media_id = await _committed_upload_from_grid(page, name)
        except Exception as inspection_error:
            media_id = None
            inspection_errors.append(type(inspection_error).__name__)
        if media_id and media_id != project_id:
            logging.warning("flow.upload_reply_reconciled media_id=%s name=%s", media_id, name)
            return media_id, name
        try:
            dialogs = await page.locator("[role=dialog]:visible").all_text_contents()
            replies = await main_world_evaluate(page, "() => window.__flowAdapterMaseqReplies || []")
        except Exception as inspection_error:
            dialogs, replies = [], []
            inspection_errors.append(type(inspection_error).__name__)
        if not replies and "no maseQ reply" in str(exc):
            max_retries = 1 if "no upload request ever left the page" in str(exc) else 3
            for retry_idx in range(1, max_retries + 1):
                logging.warning("flow.upload_retrying_transient_miss attempt=%s name=%s", retry_idx, name)
                with contextlib.suppress(Exception):
                    await page_guard.dismiss_popups(page, at="upload_retry")
                await _wait_jitter(page, 4000, variance=0.3)
                await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)
                try:
                    uploaded = await original(self, page, project_id, image_path)
                    await _wait_jitter(page, 900, variance=0.4)
                    return uploaded
                except Exception:
                    retry_name = state.get("display_name", "")
                    try:
                        retry_media_id = await _committed_upload_from_grid(page, retry_name)
                    except Exception:
                        retry_media_id = None
                    if retry_media_id and retry_media_id != project_id:
                        logging.warning("flow.upload_reply_reconciled media_id=%s name=%s", retry_media_id, retry_name)
                        return retry_media_id, retry_name
        diagnostics = {"display_name": name, "dialogs": dialogs, "inspection_errors": inspection_errors,
                       "rpc_replies": [_upload_reply_diagnostic(200, str(item.get("body", ""))) for item in replies]}
        logging.warning("flow.upload_failed_diagnostic details=%s", diagnostics)
        raise UploadDiagnosticError(exc, diagnostics) from exc
    finally:
        _UPLOAD_ATTEMPT.reset(token)


def _install_agent_video_compat() -> None:
    import gflow_cli.api.transports.agent_only_composer as agent_composer

    original_ready_video = agent_composer.AgentOnlyComposer._ready_video
    original_await_video = agent_composer.AgentOnlyComposer._await_video

    async def await_agent_video(self, page, run, count, baseline, baseline_head, on_first_media):
        notified = False
        async def notify(media_id):
            nonlocal notified
            notified = True
            if on_first_media is not None:
                await agent_composer._maybe_await(on_first_media(media_id))
        results = await original_await_video(self, page, run, count, baseline, baseline_head, notify)
        if results and not notified:
            await notify(results[0].uuid)
        return results

    async def ready_agent_video(self, page, state, named, baseline_head):
        result = await original_ready_video(self, page, state, named, baseline_head)
        if result is not None:
            return result
        head = state['finished'][0] if state['finished'] else None
        if named or not head or state['pending'] or agent_composer._tile_key(head) == baseline_head:
            return None
        # New Flow renders opaque /asb/ URLs in both grid and chat. Bind the
        # new tile to its exact viewer route rather than guessing its UUID.
        probe = await page.context.new_page()
        try:
            await probe.goto(page.url, wait_until='domcontentloaded', timeout=45000)
            tile = probe.locator(agent_composer.FINISHED_VIDEO_TILE).first
            await tile.wait_for(timeout=15000)
            observed = await tile.evaluate("e => {const v=e.querySelector('video'), i=e.querySelector('img'); return {video:v?(v.currentSrc||v.src):'',img:i?(i.currentSrc||i.src):''}}")
            if (observed.get('img') or agent_composer._tile_key(observed)) != (head.get('img') or agent_composer._tile_key(head)):
                return None
            await tile.dblclick(timeout=5000)
            await probe.wait_for_url('**/edit/*', timeout=10000)
            match = re.fullmatch(r'(https://flow\.google\.com/project/[a-zA-Z0-9-]+)/edit/([a-fA-F0-9-]{36})', probe.url)
            if not match or match.group(1) != page.url.split('?')[0].rstrip('/'):
                return None
            return agent_composer.TileMedia(match.group(2), head['video'] or head['img'])
        finally:
            await probe.close()

    async def download_agent_video(page, src, uuid, save_or_out_dir=None):
        from .download_recovery import CompletedVideoDownloadError, recover_clip
        from gflow_cli.api.transports.batchexecute import GenerationRecord
        project = re.search(r'/project/([a-zA-Z0-9-]+)', page.url)
        if not project:
            raise RuntimeError('Agent video project identity unavailable')
        record = GenerationRecord('', project.group(1), uuid, 3, video_url=src)
        out_dir, is_saver = _extract_out_dir_and_saver(save_or_out_dir)
        try:
            if is_saver and out_dir is None:
                with tempfile.TemporaryDirectory(prefix='.flow-agent-clip-') as staging:
                    recovered = await recover_clip(page.context, project.group(1), uuid, Path(staging))
                    return await save_or_out_dir(uuid, Path(recovered).read_bytes())
            return await recover_clip(page.context, project.group(1), uuid, out_dir or Path.cwd())
        except Exception as exc:
            raise CompletedVideoDownloadError(record, exc) from exc

    agent_composer.AgentOnlyComposer._ready_video = ready_agent_video
    agent_composer.AgentOnlyComposer._await_video = await_agent_video
    agent_composer.download_video = download_agent_video


def _normalized(text: str) -> str:
    return page_guard.normalize_prompt_text(text)


def _extract_out_dir_and_saver(save_or_out_dir: Any) -> tuple[Path | None, bool]:
    """Bridge gflow-cli 0.86 (Path | None) and 0.97+ (ClipSaver callable)."""
    if callable(save_or_out_dir):
        kw_out = (getattr(save_or_out_dir, "keywords", None) or {}).get("out_dir")
        return (Path(kw_out) if kw_out is not None else None), True
    if save_or_out_dir is not None:
        return Path(save_or_out_dir), False
    return None, False


async def _save_bytes_to_dir(directory: Path, media_id: str, body: bytes) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    destination = directory / f"{media_id}.mp4"
    destination.write_bytes(body)
    return destination


async def _send_prompt_humanized(
    original: Any, self: Any, page: Any, prompt: str, *, append: bool
) -> None:
    """Type the prompt in human-sized chunks; fall back to gflow's single insert.

    The composer's plain text is read back afterwards. If the editor transformed
    the chunked input in any way, the typed text is removed and the prompt is
    entered exactly as gflow does, so the submitted prompt never differs.
    """
    import gflow_cli.api.transports.migrated_composer as migrated_composer

    composer = page.locator(migrated_composer.COMPOSER).first
    if not humanize.enabled() or not await composer.count():
        return await original(self, page, prompt, append=append)
    if not append:
        await self._click(page, composer, named=migrated_composer.COMPOSER, timeout=5000)
        # The profile's standing project is reused, and Flow keeps an unsent
        # draft (text or mention chips) across reloads: start from empty.
        leftover = (await _plain_composer_text(composer)).strip()
        chips = await page.locator(".mention-chip").count()
        if leftover or chips:
            await page.keyboard.press(select_all_shortcut())
            await _wait_jitter(page, 180, variance=0.4)
            await page.keyboard.press("Backspace")
            await _wait_jitter(page, 400, variance=0.4)
            logging.warning("migrated.stale_draft_cleared chars=%s chips=%s", len(leftover), chips)
    await page_guard.type_and_verify_composer_prompt(
        page,
        composer,
        prompt,
        preserve_chips=append,
        humanize_insert=humanize.insert_text if humanize.enabled() else None,
        read_plain_fn=_plain_composer_text,
    )
    logging.info("migrated.prompt_typed chars=%s mode=humanized_verified", len(prompt))


def _install_page_guard() -> None:
    """Route every gflow pop-up checkpoint through the generic pop-up guard."""
    import gflow_cli.api.transports.agent_only_composer as agent_composer
    import gflow_cli.api.transports.migrated_composer as migrated_composer
    from gflow_cli.api.transports.migrated_composer import MigratedComposer

    async def dismiss_dialog(page: Any) -> None:
        await page_guard.dismiss_popups(page, at="gflow.dismiss_dialog")

    original_ensure_editor = MigratedComposer.ensure_editor

    async def ensure_editor(self: Any, page: Any, project_id: str, *, timeout_s: float = 30.0) -> Any:
        current_url = str(getattr(page, "url", "") or "")
        inferred_authuser = active_flow_authuser()
        if inferred_authuser is None:
            m_user = _FLOW_URL_USER_RE.match(current_url)
            if m_user and f"/project/{project_id}" in current_url:
                inferred_authuser = int(m_user.group(1))
        with flow_authuser_scope(inferred_authuser):
            target = migrated_composer.MIGRATED_PROJECT_URL.format(project_id=project_id)
            if "/404" in current_url or "reason=project" in current_url:
                raise RuntimeError(f"Flow project not found (404): {current_url}")
            navigated = False
            if not current_url.startswith(target):
                logging.info("migrated.navigate url=%s", target)
                await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
                navigated = True
            else:
                try:
                    age_info = await main_world_evaluate(page, _CHECK_EDITOR_AGE_JS)
                except Exception:
                    age_info = None
                if isinstance(age_info, dict):
                    idle_ms = int(age_info.get("idleMs") or 0)
                    age_ms = int(age_info.get("ageMs") or 0)
                    if idle_ms >= _STALE_EDITOR_IDLE_MS or age_ms >= _STALE_EDITOR_MAX_AGE_MS:
                        logging.info(
                            "migrated.reload_stale_editor url=%s idle_s=%d age_s=%d",
                            target,
                            idle_ms // 1000,
                            age_ms // 1000,
                        )
                        await page.goto(target, wait_until="domcontentloaded", timeout=45_000)
                        navigated = True
            if navigated:
                with contextlib.suppress(Exception):
                    await main_world_evaluate(
                        page, "() => { window.__flowAdapterLastActiveAt = Date.now(); }"
                    )
            current_url = str(getattr(page, "url", "") or "")
            if "/404" in current_url or "reason=project" in current_url:
                raise RuntimeError(f"Flow project not found (404): {current_url}")
            try:
                if navigated:
                    await page_guard.prepare_editor(page, at="ensure_editor")
                else:
                    await page_guard.dismiss_popups(page, at="ensure_editor")
                    await page_guard.prefer_classic_composer(page)
            except Exception as exc:  # the readiness gate below reports what is left
                logging.warning("flow.page_guard_failed at=ensure_editor error=%s", str(exc)[:200])
            current_url = str(getattr(page, "url", "") or "")
            if "/404" in current_url or "reason=project" in current_url:
                raise RuntimeError(f"Flow project not found (404): {current_url}")
            return await original_ensure_editor(self, page, project_id, timeout_s=timeout_s)

    original_agent_submit = agent_composer.AgentOnlyComposer._submit

    async def agent_submit(self: Any, page: Any, directive: str) -> None:
        await page_guard.dismiss_popups(page, at="agent_before_submit")
        if not humanize.enabled():
            return await original_agent_submit(self, page, directive)
        editor = page.locator(agent_composer.EDITOR).last
        if not await editor.count():
            return await original_agent_submit(self, page, directive)
        await agent_composer._click(editor, "the editor", timeout_ms=5000)
        await page.keyboard.press("ControlOrMeta+a")
        await page.keyboard.press("Delete")
        await humanize.insert_text(page, directive)
        if _normalized(await editor.inner_text()) != _normalized(directive):
            await page.keyboard.press("ControlOrMeta+a")
            await page.keyboard.press("Delete")
            await page.keyboard.insert_text(directive)
        await _wait_jitter(page, 1500, variance=0.4)
        submit = page.locator(agent_composer.SUBMIT).last
        if not await submit.count():
            await agent_composer._raise_if_out_of_credits(page)
            raise agent_composer.UiSelectorDriftError(
                detail=f"agent-only composer: submit ({agent_composer.SUBMIT}) missing"
            )
        await agent_composer._click(submit, "submit", timeout_ms=5000)

    migrated_composer.AGENT_MODE_CHIP = page_guard.AGENT_CHIP_PRESSED
    migrated_composer.AGENT_MODE_CHIP_ANY = page_guard.AGENT_CHIP_ANY
    if hasattr(migrated_composer, "AGENT_PANEL_CLOSE"):
        migrated_composer.AGENT_PANEL_CLOSE = page_guard.AGENT_PANEL_CLOSE
    MigratedComposer._dismiss_dialog = staticmethod(dismiss_dialog)
    MigratedComposer.ensure_editor = ensure_editor
    agent_composer.AgentOnlyComposer._submit = agent_submit


async def _clear_stale_frame_chips(page: Any) -> None:
    """Clear any leftover Start/End bound chips from a prior unfinished run."""
    bound = page.locator("flow-prompt-box button.chip-container")
    if not await bound.count():
        return
    clear_btn = page.locator("flow-prompt-box button.clear-button:visible").first
    if await clear_btn.count():
        await clear_btn.click(timeout=5000)
        try:
            await page.wait_for_function(
                "() => document.querySelectorAll('flow-prompt-box button.chip-container').length === 0",
                timeout=5000,
            )
            logging.warning("migrated.stale_frame_chips_cleared")
        except Exception:
            pass


async def _attach_references_with_cache(
    original_attach_references: Any,
    original_mention: Any,
    self: Any,
    page: Any,
    project_id: str,
    paths: tuple[Path, ...],
) -> tuple[str, ...]:
    """Attach R2V reference images, reusing per-project SHA-256 cached uploads when available."""
    import gflow_cli.api.transports.migrated_composer as migrated_composer

    scope = _JOB_RUN_CONTEXT.get()
    cache = scope.asset_cache if scope is not None else None
    if scope is None or cache is None or not asset_cache.enabled() or not project_id:
        t0 = time.monotonic()
        result = await original_attach_references(self, page, project_id, paths)
        if scope is not None:
            scope.attach_s += time.monotonic() - t0
        return result

    digests = [await asyncio.to_thread(asset_cache.sha256_file, path) for path in paths]
    entries: list[dict[str, Any]] = []
    for path, digest in zip(paths, digests):
        cached = cache.get(scope.profile_id, project_id, digest)
        if cached is not None:
            scope.images_cached += 1
            logging.info(
                "flow.asset_cache.hit job_id=%s profile_id=%s mode=r2v media_id=%s name=%s",
                scope.job_id,
                scope.profile_id,
                cached.media_id,
                cached.display_name,
            )
            entries.append(
                {
                    "path": path,
                    "digest": digest,
                    "media_id": cached.media_id,
                    "display_name": cached.display_name,
                    "is_cached": True,
                }
            )
            continue
        up_t0 = time.monotonic()
        media_id, display_name = await self._upload_via_toolbar(page, project_id, path)
        scope.upload_s += time.monotonic() - up_t0
        scope.images_uploaded += 1
        scope.fresh_upload_ids.append(media_id)
        cache.put(
            scope.profile_id,
            project_id,
            digest,
            media_id=media_id,
            display_name=display_name,
        )
        entries.append(
            {
                "path": path,
                "digest": digest,
                "media_id": media_id,
                "display_name": display_name,
                "is_cached": False,
            }
        )

    attach_t0 = time.monotonic()
    try:
        while True:
            await self.clear_composer(page)
            restarted_for_stale_cache = False
            for idx, entry in enumerate(entries, 1):
                try:
                    await _mention_by_name_resilient(
                        original_mention,
                        self,
                        page,
                        entry["display_name"],
                        expect_chips=idx,
                        max_attempts=2 if entry["is_cached"] else None,
                    )
                except Exception:
                    if not entry["is_cached"]:
                        raise
                    cache.evict(scope.profile_id, project_id, entry["digest"])
                    logging.warning(
                        "flow.asset_cache.stale_evicted job_id=%s profile_id=%s mode=r2v media_id=%s name=%s",
                        scope.job_id,
                        scope.profile_id,
                        entry["media_id"],
                        entry["display_name"],
                    )
                    scope.images_cached = max(0, scope.images_cached - 1)
                    up_t0 = time.monotonic()
                    new_media_id, new_display_name = await self._upload_via_toolbar(
                        page, project_id, entry["path"]
                    )
                    scope.upload_s += time.monotonic() - up_t0
                    scope.images_uploaded += 1
                    scope.fresh_upload_ids.append(new_media_id)
                    cache.put(
                        scope.profile_id,
                        project_id,
                        entry["digest"],
                        media_id=new_media_id,
                        display_name=new_display_name,
                    )
                    entry["media_id"] = new_media_id
                    entry["display_name"] = new_display_name
                    entry["is_cached"] = False
                    restarted_for_stale_cache = True
                    break
            if not restarted_for_stale_cache:
                break
    finally:
        scope.attach_s += time.monotonic() - attach_t0

    media_ids = [entry["media_id"] for entry in entries]
    migrated_composer.log.info(
        "migrated.references_attached", count=len(paths), media_ids=media_ids
    )
    return tuple(media_ids)


async def _attach_frame_with_cache(
    original_attach_frame: Any,
    original_pick_frame: Any,
    self: Any,
    page: Any,
    project_id: str,
    image_path: Path,
    *,
    chip_label: str,
    expect_bound_chips: int,
    clear_first: bool,
) -> str:
    """Attach Start or End frame in Frames mode, reusing per-project SHA-256 cached uploads."""
    if clear_first:
        await _clear_stale_frame_chips(page)
    scope = _JOB_RUN_CONTEXT.get()
    cache = scope.asset_cache if scope is not None else None
    if scope is None or cache is None or not asset_cache.enabled() or not project_id:
        t0 = time.monotonic()
        result = await original_attach_frame(self, page, project_id, image_path)
        if scope is not None:
            scope.attach_s += time.monotonic() - t0
        return result

    from gflow_cli.api.client import validate_image_file

    await validate_image_file(image_path)
    digest = await asyncio.to_thread(asset_cache.sha256_file, image_path)
    cached = cache.get(scope.profile_id, project_id, digest)
    if cached is not None:
        pick_t0 = time.monotonic()
        try:
            await _pick_frame_by_name_resilient(
                original_pick_frame,
                self,
                page,
                cached.display_name,
                cached.media_id,
                chip_label=chip_label,
                expect_bound_chips=expect_bound_chips,
                max_attempts=2,
            )
            scope.attach_s += time.monotonic() - pick_t0
            scope.images_cached += 1
            logging.info(
                "flow.asset_cache.hit job_id=%s profile_id=%s mode=i2v slot=%s media_id=%s name=%s",
                scope.job_id,
                scope.profile_id,
                chip_label.lower(),
                cached.media_id,
                cached.display_name,
            )
            return cached.media_id
        except Exception:
            scope.attach_s += time.monotonic() - pick_t0
            cache.evict(scope.profile_id, project_id, digest)
            logging.warning(
                "flow.asset_cache.stale_evicted job_id=%s profile_id=%s mode=i2v slot=%s media_id=%s name=%s",
                scope.job_id,
                scope.profile_id,
                chip_label.lower(),
                cached.media_id,
                cached.display_name,
            )
            if clear_first:
                await _clear_stale_frame_chips(page)

    up_t0 = time.monotonic()
    media_id, display_name = await self._upload_via_toolbar(page, project_id, image_path)
    scope.upload_s += time.monotonic() - up_t0
    scope.images_uploaded += 1
    scope.fresh_upload_ids.append(media_id)
    cache.put(
        scope.profile_id,
        project_id,
        digest,
        media_id=media_id,
        display_name=display_name,
    )
    pick_t0 = time.monotonic()
    try:
        await self._pick_frame_by_name(
            page,
            display_name,
            media_id,
            chip_label=chip_label,
            expect_bound_chips=expect_bound_chips,
        )
    finally:
        scope.attach_s += time.monotonic() - pick_t0
    return media_id


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    from playwright.async_api import Response
    import gflow_cli.api.transports.batchexecute as batchexecute
    from gflow_cli.api.transports.migrated_composer import MigratedComposer
    import gflow_cli.api.transports.migrated_composer as migrated_composer

    humanize.install()
    _install_agent_video_compat()
    _install_page_guard()

    original_unique_name = migrated_composer._unique_display_name
    original_download = MigratedComposer.download
    original_select = MigratedComposer._select
    original_open_pane = MigratedComposer._open_pane
    original_mention = MigratedComposer._mention_by_name
    original_pick_frame = MigratedComposer._pick_frame_by_name
    original_attach_start_frame = MigratedComposer.attach_start_frame
    original_attach_end_frame = MigratedComposer.attach_end_frame
    original_send_prompt = MigratedComposer.send_prompt
    original_attach_references = MigratedComposer.attach_references
    original_apply_video_settings = MigratedComposer.apply_video_settings
    original_upload_via_toolbar = MigratedComposer._upload_via_toolbar
    original_submit_and_observe = MigratedComposer.submit_and_observe
    original_await_terminal = MigratedComposer._await_terminal
    original_first_uuid = migrated_composer._first_uuid
    original_generation_record = batchexecute.generation_record
    original_run_video = migrated_composer.run_video
    original_response_text = Response.text
    migrated_composer.SUBMIT_REPLY_BUDGET_S = 120.0
    # IXBrowser/Flow occasionally takes longer than the upstream 60s upload
    # budget while the request is already in flight. Waiting longer is safe:
    # the upload is observed once and is never replayed.
    migrated_composer.FRAME_UPLOAD_S = 120.0
    # Since 2026-11-05 Flow status replies no longer carry signed video URLs
    # (gflow #1153); waiting 20s after status=3 wastes 18s on every generation.
    # Keep a 2.0s grace so an immediate as29s URL reply (~1s) is still caught.
    migrated_composer.RESULT_URL_GRACE_S = float(
        os.environ.get("FLOW_RESULT_URL_GRACE_S", "2.0")
    )

    async def await_terminal(
        terminal: Any,
        done_no_url: Any,
        *,
        deadline: float,
        workflow_id: str,
    ) -> Any:
        scope = _JOB_RUN_CONTEXT.get()
        if scope is not None:
            def _mark_done(_fut: Any) -> None:
                if scope.cloud_done_mono is None:
                    scope.cloud_done_mono = time.monotonic()

            terminal.add_done_callback(_mark_done)
            done_no_url.add_done_callback(_mark_done)
        result = await original_await_terminal(
            terminal, done_no_url, deadline=deadline, workflow_id=workflow_id
        )
        if scope is not None and scope.cloud_done_mono is not None:
            scope.url_grace_s = max(0.0, time.monotonic() - scope.cloud_done_mono)
        return result

    MigratedComposer._await_terminal = staticmethod(await_terminal)

    async def response_text(self: Any) -> str:
        return await _upload_text_with_browser_fallback(original_response_text, self)

    def unique_name(path: Path) -> str:
        name = original_unique_name(path)
        state = _UPLOAD_ATTEMPT.get()
        if state is not None:
            state["display_name"] = name
        return name

    migrated_composer._unique_display_name = unique_name

    async def upload_via_toolbar(self: Any, page: Any, project_id: str, image_path: Path) -> tuple[str, str]:
        return await _upload_with_reconciliation(original_upload_via_toolbar, self, page, project_id, image_path)

    async def submit_and_observe(self: Any, page: Any, **kwargs: Any) -> Any:
        scope = _JOB_RUN_CONTEXT.get()
        if scope is not None and kwargs.get("adopt_ids"):
            # Cached assets already appear in older project clips; narrow
            # lost-reply adoption to fresh uploads from THIS run (or fall back
            # to prompt+timestamp adoption if every asset came from cache).
            if scope.fresh_upload_ids:
                kwargs["adopt_ids"] = tuple(scope.fresh_upload_ids)
            elif scope.images_cached > 0:
                kwargs["adopt_ids"] = ()
                if not kwargs.get("adopt_prompt") and scope.prompt:
                    kwargs["adopt_prompt"] = scope.prompt
        # A pop-up that appeared while the prompt was being built would swallow
        # the submit click; clear it first (nothing has been sent yet).
        await page_guard.dismiss_popups(page, at="before_submit")
        # Arm before the credit-spending click. Never repeat the click merely
        # because CDP lost its response body: that can double-bill a generation.
        await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)
        await _wait_jitter(page, 2400, variance=0.45)
        expected_submit_rpcs = tuple(
            kwargs.get("submit_rpcs") or ("YhhmEf", "eb1hJf", "MZZa6b", "nprQif")
        )
        active_submit_rpcs = KNOWN_SUBMIT_RPCS | set(expected_submit_rpcs)
        seen_outgoing_rpcs: set[str] = set()
        submit_dispatched = asyncio.Event()
        can_watch_requests = callable(getattr(page, "on", None)) and callable(
            getattr(page, "remove_listener", None)
        )

        def _on_outgoing_request(request: Any) -> None:
            try:
                url = str(getattr(request, "url", "") or "")
                if "batchexecute" not in url:
                    return
                body = migrated_composer.request_body(request)
                rpcid = migrated_composer.url_rpcid(url) or migrated_composer.body_rpcid(body)
                if rpcid is not None:
                    seen_outgoing_rpcs.add(rpcid)
                if (
                    rpcid is None
                    or rpcid in active_submit_rpcs
                    or rpcid not in KNOWN_NON_SUBMIT_RPCS
                ):
                    submit_dispatched.set()
            except Exception:
                # Fail-closed: never misclassify an uninspectable request as unsent.
                submit_dispatched.set()

        if can_watch_requests:
            page.on("request", _on_outgoing_request)
        try:
            poll_budget = float(kwargs.get("poll_timeout_s") or 0.0)
            if can_watch_requests and poll_budget > _SUBMIT_DISPATCH_WATCHDOG_S:
                submit_task = asyncio.create_task(
                    original_submit_and_observe(self, page, **kwargs)
                )
                dispatched_task = asyncio.create_task(submit_dispatched.wait())
                try:
                    done, _ = await asyncio.wait(
                        {submit_task, dispatched_task},
                        timeout=_SUBMIT_DISPATCH_WATCHDOG_S,
                        return_when=asyncio.FIRST_COMPLETED,
                    )
                    if submit_task in done or submit_dispatched.is_set():
                        return await submit_task
                    submit_task.cancel()
                    with contextlib.suppress(BaseException):
                        await submit_task
                    seen_text = ", ".join(sorted(seen_outgoing_rpcs)) or "none"
                    raise SubmitRequestNeverDispatchedError(
                        f"migrated host: no {'/'.join(expected_submit_rpcs)} request left the page "
                        f"within {_SUBMIT_DISPATCH_WATCHDOG_S:.0f}s of clicking submit — "
                        f"no submit request ever left the page (rpcs seen: {seen_text})"
                    )
                finally:
                    if not dispatched_task.done():
                        dispatched_task.cancel()
                        with contextlib.suppress(BaseException):
                            await dispatched_task
                    if not submit_task.done():
                        submit_task.cancel()
                        with contextlib.suppress(BaseException):
                            await submit_task
            return await original_submit_and_observe(self, page, **kwargs)
        except Exception as exc:
            from .policy_errors import (
                FlowModelQuotaReachedError,
                has_model_daily_quota_error,
                model_quota_reason,
            )
            from gflow_cli.api.transports.batchexecute import rpc_errors

            try:
                replies = await main_world_evaluate(page, "() => window.__flowAdapterSubmitReplies || []")
            except Exception:
                replies = []

            if (
                can_watch_requests
                and not submit_dispatched.is_set()
                and not replies
                and "no YhhmEf/eb1hJf/MZZa6b/nprQif reply" in str(exc)
            ):
                try:
                    exc.submit_request_never_sent = True  # type: ignore[attr-defined]
                except Exception:
                    pass

            for item in replies:
                body_txt = str(item.get("body") or "")
                for err_frame in rpc_errors(body_txt):
                    q_reason = model_quota_reason(err_frame.reasons)
                    if q_reason:
                        model_val = str(getattr(getattr(getattr(scope, "request", None), "model", None), "value", "") or "")
                        raise FlowModelQuotaReachedError(
                            f"Flow daily limit for model {model_val or 'video'} reached ({q_reason})",
                            model=model_val,
                            reason=q_reason,
                        ) from exc

            if has_model_daily_quota_error(str(exc)):
                model_val = str(getattr(getattr(getattr(scope, "request", None), "model", None), "value", "") or "")
                raise FlowModelQuotaReachedError(
                    str(exc),
                    model=model_val,
                ) from exc

            if (
                "no YhhmEf/eb1hJf/MZZa6b/nprQif reply" in str(exc)
                or "no submit request ever left the page" in str(exc)
            ):
                try:
                    logging.warning(
                        "migrated.submit_reply_diagnostic replies=%s dispatched=%s seen_out=%s",
                        [
                            {
                                "rpc": item.get("rpc") or _rpcid(str(item.get("url", ""))),
                                **_upload_reply_diagnostic(200, str(item.get("body", ""))),
                            }
                            for item in replies
                        ],
                        submit_dispatched.is_set(),
                        sorted(seen_outgoing_rpcs),
                    )
                except Exception:
                    logging.warning("migrated.submit_reply_diagnostic unavailable")
            raise
        finally:
            if can_watch_requests:
                with contextlib.suppress(Exception):
                    page.remove_listener("request", _on_outgoing_request)

    async def send_prompt(self: Any, page: Any, prompt: str, *, append: bool = False) -> None:
        # Leave a short variable pause after settings/references settle before
        # entering the prompt, then allow the editor to process the completed text.
        scope = _JOB_RUN_CONTEXT.get()
        t0 = time.monotonic()
        try:
            await page_guard.dismiss_popups(page, at="before_prompt")
            await _wait_jitter(page, 1200, variance=0.4)
            await _send_prompt_humanized(original_send_prompt, self, page, prompt, append=append)
            await _wait_jitter(page, 1500, variance=0.4)
        finally:
            if scope is not None:
                scope.prompt_s += time.monotonic() - t0

    Response.text = response_text
    globals()["_RESPONSE_TEXT_WRAPPER"] = _upload_text_with_browser_fallback
    MigratedComposer._upload_via_toolbar = upload_via_toolbar
    MigratedComposer.send_prompt = send_prompt
    MigratedComposer.submit_and_observe = submit_and_observe

    def first_uuid_with_diagnostics(text: str) -> str | None:
        media_id = original_first_uuid(text)
        if media_id is None:
            _log_upload_reply_diagnostic(_upload_reply_diagnostic(200, text))
        return media_id

    migrated_composer._first_uuid = first_uuid_with_diagnostics

    def generation_record_with_failure_detail(
        rpcid: str,
        payload: Any,
        *,
        workflow_id: str | None = None,
        media_id: str | None = None,
    ) -> Any:
        record = original_generation_record(
            rpcid, payload, workflow_id=workflow_id, media_id=media_id
        )
        if not record.is_done:
            detail = _extract_record_failure_message(
                payload,
                workflow_id=record.workflow_id or workflow_id,
                media_id=record.media_id or media_id,
            )
            if detail:
                _record_flow_failure(record.workflow_id, record.media_id, detail)
                logging.warning(
                    "migrated.status_failure_detail rpc=%s workflow_id=%s media_id=%s detail=%s",
                    rpcid,
                    record.workflow_id,
                    record.media_id,
                    detail[:240],
                )
        return record

    batchexecute.generation_record = generation_record_with_failure_detail
    migrated_composer.generation_record = generation_record_with_failure_detail

    async def run_video_with_failure_detail(page: Any, request: Any, **kwargs: Any) -> Any:
        result = await original_run_video(page, request, **kwargs)
        if not result.status.succeeded:
            current_err = result.status.error_message or ""
            if not current_err or current_err.startswith("migrated host reported status"):
                detail = _lookup_flow_failure(result.workflow_id, result.status.media_id)
                if detail:
                    result = dc_replace(
                        result,
                        status=dc_replace(result.status, error_message=detail),
                    )
        return result

    migrated_composer.run_video = run_video_with_failure_detail

    async def apply_video_settings(self: Any, page: Any, request: Any) -> None:
        # gflow 0.97+ natively exempts omni_flash and omni_1_2_flash from the
        # R2V_DURATION_S guard and drives Omni 1.2's slider directly. Keep the
        # legacy constant lock only for non-Omni R2V requests.
        from gflow_cli.api.video import VideoModel
        from gflow_cli.errors import ConfigurationError

        async def _apply_once(req: Any) -> None:
            model_val = getattr(getattr(req, "model", None), "value", None)
            if (
                getattr(getattr(req, "mode", None), "value", None) == "r2v"
                and model_val not in {"omni_flash", "omni_1_2_flash"}
            ):
                with _R2V_DURATION_LOCK:
                    previous = migrated_composer.R2V_DURATION_S
                    migrated_composer.R2V_DURATION_S = 10 if req.duration == 10 else 8
                    try:
                        return await original_apply_video_settings(self, page, req)
                    finally:
                        migrated_composer.R2V_DURATION_S = previous
            return await original_apply_video_settings(self, page, req)

        scope = _JOB_RUN_CONTEXT.get()
        t0 = time.monotonic()
        try:
            try:
                return await _apply_once(request)
            except ConfigurationError as exc:
                model_val = getattr(getattr(request, "model", None), "value", None)
                if (
                    model_val == "omni_flash"
                    and "model 'omni_flash' is not offered" in str(exc)
                ):
                    logging.warning(
                        "flow.model.retired_fallback from=omni-flash to=omni-1.2-flash detail=%s",
                        str(exc)[:240],
                    )
                    fallback_req = dc_replace(request, model=VideoModel.OMNI_1_2_FLASH)
                    if scope is not None:
                        scope.request = fallback_req
                    return await _apply_once(fallback_req)
                raise
        finally:
            if scope is not None:
                scope.settings_s += time.monotonic() - t0

    async def attach_references(self: Any, page: Any, project_id: str, paths: tuple[Path, ...]) -> tuple[str, ...]:
        from gflow_cli.errors import MediaUploadRejectedError

        try:
            return await _attach_references_with_cache(
                original_attach_references, original_mention, self, page, project_id, paths
            )
        except Exception as first_error:
            # A 200 response without a parseable id is ambiguous: Flow may have
            # accepted the asset even though the adapter cannot bind it. Do not
            # blindly upload every reference a second time and create duplicates.
            if isinstance(first_error, MediaUploadRejectedError):
                raise
            # A persistent IXBrowser tab can hold a stale asset-search snapshot:
            # uploads succeed but the @ picker returns zero rows forever. Reload
            # the project once and rebuild mentions (reusing cached uploads).
            scope = _JOB_RUN_CONTEXT.get()
            try:
                await page.reload(wait_until="domcontentloaded", timeout=45_000)
                await self.ensure_editor(page, project_id)
                if scope is not None and scope.request is not None:
                    await apply_video_settings(self, page, scope.request)
                return await _attach_references_with_cache(
                    original_attach_references, original_mention, self, page, project_id, paths
                )
            except Exception:
                raise first_error

    async def select(self: Any, page: Any, pane: Any, **kwargs: Any) -> None:
        return await _select_with_localized_duration(original_select, self, page, pane, **kwargs)

    async def download(self: Any, page: Any, record: Any, save_or_out_dir: Any = None) -> Path | None:
        from .download_recovery import (
            CompletedVideoDownloadError,
            download_adaptive,
            resolve_signed_url_and_cloud_ingest,
        )

        scope = _JOB_RUN_CONTEXT.get()
        dl_t0 = time.monotonic()
        out_dir, is_saver = _extract_out_dir_and_saver(save_or_out_dir)

        async def _direct(target_page: Any, media: Any, output_dir: Path) -> Path | None:
            return await original_download(
                self,
                target_page,
                media,
                lambda mid, body: _save_bytes_to_dir(Path(output_dir), mid, body),
            )

        try:
            if record.is_done:
                effective_rec = record
                if scope is not None and scope.cloud_ingest_fn is not None:
                    ok_cloud, ingest_meta, resolved_url, resolved_sz = (
                        await resolve_signed_url_and_cloud_ingest(
                            page,
                            project_id=getattr(record, "project_id", None) or scope.project_id,
                            media_id=getattr(record, "media_id", None),
                            initial_url=getattr(record, "video_url", None),
                            initial_size_bytes=getattr(record, "size_bytes", None),
                            cloud_ingest_fn=scope.cloud_ingest_fn,
                        )
                    )
                    if ok_cloud:
                        scope.cloud_cached = True
                        scope.cloud_ingest_meta = dict(ingest_meta or {})
                        return None
                    if resolved_url:
                        try:
                            effective_rec = dc_replace(
                                record,
                                video_url=resolved_url,
                                size_bytes=resolved_sz if resolved_sz is not None else getattr(record, "size_bytes", None),
                            )
                        except Exception:
                            effective_rec = record

                if is_saver and out_dir is None:
                    with tempfile.TemporaryDirectory(prefix=".flow-clip-") as staging:
                        recovered = await download_adaptive(page, effective_rec, Path(staging), _direct)
                        return await save_or_out_dir(effective_rec.media_id, Path(recovered).read_bytes())
                return await download_adaptive(page, effective_rec, out_dir or Path.cwd(), _direct)
            saver = (
                save_or_out_dir
                if is_saver
                else (lambda mid, body: _save_bytes_to_dir(out_dir or Path.cwd(), mid, body))
            )
            return await original_download(self, page, record, saver)
        except Exception as exc:
            if record.is_done:
                raise CompletedVideoDownloadError(record, exc) from exc
            raise
        finally:
            if scope is not None:
                scope.download_s += time.monotonic() - dl_t0

    async def attach_start_frame(self: Any, page: Any, project_id: str, image_path: Path) -> str:
        return await _attach_frame_with_cache(
            original_attach_start_frame,
            original_pick_frame,
            self,
            page,
            project_id,
            image_path,
            chip_label="Start",
            expect_bound_chips=1,
            clear_first=True,
        )

    async def attach_end_frame(self: Any, page: Any, project_id: str, image_path: Path) -> str:
        return await _attach_frame_with_cache(
            original_attach_end_frame,
            original_pick_frame,
            self,
            page,
            project_id,
            image_path,
            chip_label="End",
            expect_bound_chips=2,
            clear_first=False,
        )

    async def clear_composer(self: Any, page: Any) -> None:
        await page.locator(migrated_composer.COMPOSER).first.click(timeout=5000)
        await page.keyboard.press(select_all_shortcut())
        await page.keyboard.press("Backspace")
        await page.wait_for_timeout(600)

    MigratedComposer.clear_composer = clear_composer
    MigratedComposer.download = download
    MigratedComposer._select = select
    MigratedComposer.apply_video_settings = apply_video_settings
    MigratedComposer.attach_references = attach_references
    MigratedComposer.attach_start_frame = attach_start_frame
    MigratedComposer.attach_end_frame = attach_end_frame
    MigratedComposer._open_pane = lambda self, page: _open_pane_resilient(
        original_open_pane, self, page
    )
    MigratedComposer._mention_by_name = lambda self, page, name, *, expect_chips: _mention_by_name_resilient(
        original_mention, self, page, name, expect_chips=expect_chips
    )
    MigratedComposer._pick_frame_by_name = (
        lambda self, page, name, media_id, *, chip_label="Start", expect_bound_chips=1: _pick_frame_by_name_resilient(
            original_pick_frame,
            self,
            page,
            name,
            media_id,
            chip_label=chip_label,
            expect_bound_chips=expect_bound_chips,
        )
    )
    try:
        from gflow_cli.api.transports import agent_only_composer as _agent_comp

        original_agent_download_video = getattr(_agent_comp, "download_video", None)
        if callable(original_agent_download_video):
            async def agent_download_video(page: Any, src: str, uuid: str, save: Any) -> Any:
                from .download_recovery import resolve_signed_url_and_cloud_ingest

                scope = _JOB_RUN_CONTEXT.get()
                dl_t0 = time.monotonic()
                try:
                    if scope is not None and scope.cloud_ingest_fn is not None:
                        ok_cloud, ingest_meta, resolved_url, _ = (
                            await resolve_signed_url_and_cloud_ingest(
                                page,
                                project_id=scope.project_id,
                                media_id=uuid,
                                initial_url=src,
                                initial_size_bytes=None,
                                cloud_ingest_fn=scope.cloud_ingest_fn,
                            )
                        )
                        if ok_cloud:
                            scope.cloud_cached = True
                            scope.cloud_ingest_meta = dict(ingest_meta or {})
                            return None
                        if resolved_url:
                            src = resolved_url
                    return await original_agent_download_video(page, src, uuid, save)
                finally:
                    if scope is not None:
                        scope.download_s += time.monotonic() - dl_t0

            _agent_comp.download_video = agent_download_video
    except Exception:
        pass
    try:
        from gflow_cli.api.transports import migrated_recover as _mig_rec

        if not isinstance(migrated_composer.MIGRATED_PROJECT_URL, _FlowUrlTemplate):
            migrated_composer.MIGRATED_PROJECT_URL = _FlowUrlTemplate(
                str(migrated_composer.MIGRATED_PROJECT_URL)
            )
        if not isinstance(_mig_rec.MIGRATED_CLIP_URL, _FlowUrlTemplate):
            _mig_rec.MIGRATED_CLIP_URL = _FlowUrlTemplate(str(_mig_rec.MIGRATED_CLIP_URL))
    except Exception:
        pass
    _INSTALLED = True


def patch_response_class(response_cls: Any) -> None:
    """Give another engine's Response.text the same browser-capture fallback."""
    if getattr(response_cls, "_flow_text_fallback", False):
        return
    original = response_cls.text

    async def text(self: Any) -> str:
        return await _upload_text_with_browser_fallback(original, self)

    response_cls.text = text
    response_cls._flow_text_fallback = True

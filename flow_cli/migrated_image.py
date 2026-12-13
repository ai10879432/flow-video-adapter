"""在新版 flow.google.com 页面上生成图片。"""

from __future__ import annotations

import argparse
import asyncio
import io
import json
import logging
import re
import sys
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import parse_qs, urlsplit

from PIL import Image
from gflow_cli import auth as gflow_auth
from gflow_cli import profile_store
from gflow_cli.api.client import FlowApiClient

from flow_adapter.platform_keys import move_to_end_shortcut, select_all_shortcut
from flow_adapter.policy_errors import (
    CONTENT_SAFETY_REASONS,
    FlowContentPolicyError,
    FlowModelQuotaReachedError,
    has_model_daily_quota_error,
    model_quota_reason,
)

MIGRATED_PROJECT_URL = "https://flow.google.com/project/{project_id}"
READY_ANCHOR = ".settings-trigger-button"
OVERLAY = ".cdk-overlay-pane"
RADIOGROUP = "[role='radiogroup']"
RADIO = "[role='radio']"
MENU_ITEM = "[role='menuitem']"
COMPOSER = "[contenteditable='true']"

MODEL_LABELS = {
    "nano3": "Nano Banana 3",
    "nano-pro": "Nano Banana Pro",
    "nano2": "Nano Banana 2.1",
    "nano2-lite": "Nano Banana 2 Lite",
}
_RETIRED_MODEL_FALLBACKS = {
    "Nano Banana Pro": "Nano Banana 3",
}
ASPECT_ICONS = {
    "16:9": "crop_16_9",
    "4:3": "crop_landscape",
    "1:1": "crop_square",
    "3:4": "crop_portrait",
    "9:16": "crop_9_16",
    "3:2": "crop_landscape",
    "2:3": "crop_portrait",
    "5:4": "crop_landscape",
    "4:5": "crop_portrait",
    "21:9": "crop_16_9",
    "4:1": "crop_16_9",
    "1:4": "crop_9_16",
    "8:1": "crop_16_9",
    "1:8": "crop_9_16",
}
_ALLOWED_IMAGE_HOSTS = {
    "flow.google.com",
    "flow-content.google",
    "storage.googleapis.com",
}


def _is_allowed_generated_image_url(source: str) -> bool:
    parsed = urlsplit(source)
    if parsed.scheme != "https" or not parsed.hostname:
        return False
    host = parsed.hostname.lower()
    if host in _ALLOWED_IMAGE_HOSTS or host.endswith(".googleusercontent.com"):
        # Exclude Google account avatar thumbnails (e.g. lh3.googleusercontent.com/a/...)
        if host.endswith(".googleusercontent.com") and parsed.path.startswith("/a/"):
            return False
        return True
    return False
_PROJECT_ID_PATTERN = re.compile(
    r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-" r"[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$"
)
_UUID_ANY_RE = re.compile(
    r"[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}"
)
_ID_TRIPLE_RE = re.compile(
    rf'"({_UUID_ANY_RE.pattern})"\s*,\s*"({_UUID_ANY_RE.pattern})"\s*,\s*"({_UUID_ANY_RE.pattern})"'
)
_WIRE_ASB_URL_RE = re.compile(
    r"https://(?:lh3\.googleusercontent\.com|flow\.google\.com)/asb/[A-Za-z0-9_-]+"
)
IMAGE_SUBMIT_RPC = "ogiZ0b"
IMAGE_STATUS_SUBMIT_RPC = "Z9cAtf"
IMAGE_STATUS_RPC = "iFxMud"
IMAGE_WIRE_RPCS = frozenset({IMAGE_SUBMIT_RPC, IMAGE_STATUS_SUBMIT_RPC, IMAGE_STATUS_RPC})


def _asb_token_from_url(url: str | None) -> str | None:
    try:
        path = urlsplit(url or "").path
    except ValueError:
        return None
    _, sep, rest = path.partition("/asb/")
    token = rest.split("=", 1)[0].split("/", 1)[0]
    return token if sep and token else None


def _image_dedup_key(url: str) -> str:
    return _asb_token_from_url(url) or url


def _extract_batchexecute_rpcids(url: str) -> list[str]:
    if "batchexecute" not in url:
        return []
    raw = parse_qs(urlsplit(url).query).get("rpcids", [])
    out: list[str] = []
    for item in raw:
        for part in item.split(","):
            clean = part.strip()
            if clean:
                out.append(clean)
    return out


@dataclass
class _ImageWireObserver:
    """Observes Flow's single-stage `ogiZ0b` AND new 2-stage `Z9cAtf` + `iFxMud` image wire (#1954/#2023)."""

    request: ImageRequest
    before_uuids: set[str]
    before_tokens: set[str]
    wire_urls: list[str] = field(default_factory=list)
    fatal_error: BaseException | None = None
    submit_seen: bool = False
    submit_reply_read: bool = False
    submit_ids: set[str] = field(default_factory=set)
    seen_projects: set[str] = field(default_factory=set)
    _processed_signatures: set[tuple[str, int, str]] = field(default_factory=set)
    _pending_tasks: set[asyncio.Task[Any]] = field(default_factory=set)

    def _add_wire_url(self, raw_url: str) -> None:
        from gflow_cli.api.transports import agent_only_composer as agent

        full = agent._full_size_src(raw_url)
        if not _is_allowed_generated_image_url(full):
            return
        tok = _asb_token_from_url(full)
        if tok and tok in self.before_tokens:
            return
        existing_keys = {_image_dedup_key(u) for u in self.wire_urls}
        if _image_dedup_key(full) not in existing_keys:
            self.wire_urls.append(full)

    def process_rpc_body(self, rpcids: Sequence[str], text: str) -> None:
        if not text:
            return
        sig = (",".join(sorted(rpcids)), len(text), text[:96])
        if sig in self._processed_signatures:
            return
        self._processed_signatures.add(sig)

        from gflow_cli.api.transports import batchexecute

        # 1. Inspect typed error frames (daily model quota, unusual activity, content safety)
        for err in batchexecute.rpc_errors(text):
            if err.rpcid not in IMAGE_WIRE_RPCS:
                continue
            q_reason = model_quota_reason(err.reasons)
            if q_reason:
                model_label = MODEL_LABELS.get(self.request.model, self.request.model)
                size_note = f" ({self.request.image_size})" if self.request.image_size else ""
                self.fatal_error = FlowModelQuotaReachedError(
                    f"Flow 当前账号模型 {model_label}{size_note} 每日生图配额已达上限 ({q_reason})",
                    model=self.request.model,
                    image_size=self.request.image_size,
                    reason=q_reason,
                )
                return
            if "PUBLIC_ERROR_UNUSUAL_ACTIVITY" in err.reasons:
                self.fatal_error = RuntimeError(
                    "Flow rejected this browser with We noticed some unusual activity"
                )
                return
            safety = next((r for r in err.reasons if r in CONTENT_SAFETY_REASONS), None)
            if safety:
                self.fatal_error = FlowContentPolicyError(
                    f"Flow 图片生成因内容安全策略被拒绝: {safety}",
                    reason=safety,
                )
                return

        if IMAGE_STATUS_SUBMIT_RPC in rpcids:
            self.submit_seen = True
            self.submit_reply_read = True
            self.submit_ids.update(m.lower() for m in _UUID_ANY_RE.findall(text))

        # 2. Decode completed image frames from `ogiZ0b` and `Z9cAtf` / `iFxMud`
        for rid, payload in batchexecute.parse_frames(text):
            if rid == IMAGE_SUBMIT_RPC:
                try:
                    recs = batchexecute.image_records(rid, payload)
                except Exception:
                    recs = []
                for rec in recs:
                    if rec.media_id.lower() in self.before_uuids:
                        continue
                    self._add_wire_url(rec.image_url)
            elif rid in {IMAGE_STATUS_SUBMIT_RPC, IMAGE_STATUS_RPC}:
                if rid == IMAGE_STATUS_SUBMIT_RPC:
                    self.submit_seen = True
                    self.submit_reply_read = True
                    self.submit_ids.update(m.lower() for m in _UUID_ANY_RE.findall(text))
                self._extract_status_frame_urls(rid, payload)

    def _extract_status_frame_urls(self, rpcid: str, payload: Any) -> None:
        try:
            serialized = json.dumps(payload)
        except (TypeError, ValueError):
            return
        triples = [(m.start(), m.groups()) for m in _ID_TRIPLE_RE.finditer(serialized)]
        urls = list(_WIRE_ASB_URL_RE.finditer(serialized))
        for idx, m in enumerate(urls):
            after = urls[idx - 1].end() if idx > 0 else 0
            candidates = [t for pos, t in triples if after <= pos < m.start()]
            if not candidates:
                continue
            wf_id, proj_id, media_id = (x.lower() for x in candidates[-1])
            self.seen_projects.add(proj_id)
            if media_id in self.before_uuids:
                continue
            tok = _asb_token_from_url(m.group(0))
            if tok and tok in self.before_tokens:
                continue
            owns = (
                rpcid == IMAGE_STATUS_SUBMIT_RPC
                or bool({wf_id, media_id} & self.submit_ids)
                or (
                    self.submit_reply_read
                    and not (self.submit_ids - self.seen_projects - self.before_uuids)
                )
            )
            if owns:
                self._add_wire_url(m.group(0) + "=s0")

    def on_request(self, raw_req: Any) -> None:
        url = str(getattr(raw_req, "url", "") or "")
        rpcids = _extract_batchexecute_rpcids(url)
        if any(r in {IMAGE_SUBMIT_RPC, IMAGE_STATUS_SUBMIT_RPC} for r in rpcids):
            self.submit_seen = True

    def on_response(self, response: Any) -> None:
        url = str(getattr(response, "url", "") or "")
        rpcids = [r for r in _extract_batchexecute_rpcids(url) if r in IMAGE_WIRE_RPCS]
        if not rpcids:
            return

        async def _read() -> None:
            try:
                status = int(getattr(response, "status", 0) or 0)
                if status != 200:
                    return
                txt = await response.text()
                self.process_rpc_body(rpcids, txt)
            except Exception:
                return

        task = asyncio.create_task(_read())
        self._pending_tasks.add(task)
        task.add_done_callback(self._pending_tasks.discard)

    async def drain_browser_captured(self, page: Any) -> None:
        """Read main-world `window.__flowAdapterImageReplies` fallback when CDP evicts bodies."""
        if not hasattr(page, "evaluate"):
            return
        try:
            from flow_adapter.gflow_compat import main_world_evaluate

            captured = await main_world_evaluate(
                page, "() => (window.__flowAdapterImageReplies || []).slice()"
            )
        except Exception:
            return
        if not isinstance(captured, list):
            return
        for item in captured:
            if not isinstance(item, dict):
                continue
            rpc = str(item.get("rpc") or "")
            url = str(item.get("url") or "")
            rpcids = [r for r in ([rpc] if rpc else _extract_batchexecute_rpcids(url)) if r in IMAGE_WIRE_RPCS]
            body = str(item.get("body") or "")
            if rpcids and body:
                self.process_rpc_body(rpcids, body)


@dataclass(frozen=True)
class ImageRequest:
    prompt: str
    model: str
    aspect: str
    count: int
    output: Path | None = None
    out_dir: Path | None = None
    profile: str | None = None
    project_id: str = ""
    as_json: bool = False
    reference_paths: tuple[Path, ...] = ()
    image_size: str | None = None
    thinking_level: str | None = None


def _exact(text: str) -> re.Pattern[str]:
    return re.compile(r"^\s*" + re.escape(text) + r"\s*$")


def _model_menu_matches(label: str, item_text: str) -> bool:
    """菜单项是否就是所请求的模型。Lite / 小版本号不能被父名称子串误命中。"""
    label_text = " ".join(label.split()).lower()
    item = " ".join(item_text.split()).lower()
    if not re.search(rf"(?:^|[^a-z0-9.]){re.escape(label_text)}(?:$|[^a-z0-9.])", item):
        return False
    if "lite" not in label_text and "lite" in item:
        return False
    return True


def _icon(page: Any, name: str) -> Any:
    return page.locator("mat-icon").filter(has_text=_exact(name))


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="flow-cli image t2i",
        description="在当前 Flow 网页中生成图片",
    )
    parser.add_argument("prompt", help="图片描述提示词")
    parser.add_argument(
        "--model",
        choices=tuple(MODEL_LABELS),
        default="nano2",
        help="图片模型（默认: nano2）",
    )
    parser.add_argument(
        "--aspect",
        choices=tuple(ASPECT_ICONS),
        default="9:16",
        help="图片画幅（默认: 9:16）",
    )
    parser.add_argument("-n", "--count", type=int, choices=range(1, 5), default=1)
    parser.add_argument(
        "--image-size",
        choices=("1K", "2K", "1k", "2k"),
        default=None,
        help="Nano Banana 3 分辨率档位（1K 或 2K）",
    )
    parser.add_argument(
        "--thinking-level",
        choices=("low", "medium", "high"),
        default=None,
        help="Nano Banana 3 思考深度（low / medium / high）",
    )
    parser.add_argument("-o", "--output", type=Path)
    parser.add_argument("--out", dest="out_dir", type=Path)
    parser.add_argument("--profile")
    parser.add_argument("--project", required=True, help="已有 Flow 项目 ID")
    parser.add_argument("--json", action="store_true", dest="as_json")
    return parser


def parse_t2i_request(arguments: Sequence[str]) -> ImageRequest:
    args = _parser().parse_args(list(arguments))
    if not _PROJECT_ID_PATTERN.fullmatch(args.project):
        raise ValueError("项目 ID 格式不正确")
    if args.output is not None and args.count != 1:
        raise ValueError("使用 -o/--output 时只能生成 1 张；多张请改用 --out")
    return ImageRequest(
        prompt=args.prompt,
        model=args.model,
        aspect=args.aspect,
        count=args.count,
        output=args.output,
        out_dir=args.out_dir,
        profile=args.profile,
        project_id=args.project,
        as_json=args.as_json,
        image_size=args.image_size.upper() if args.image_size else None,
        thinking_level=args.thinking_level.lower() if args.thinking_level else None,
    )


def _profile_dir(profile_name: str | None) -> Path:
    resolved = profile_name or profile_store.get_default_profile()
    if not resolved:
        raise RuntimeError(
            "没有可用的 Flow 登录，请先运行 flow-cli auth login --browser chrome"
        )
    path = gflow_auth.profile_dir(resolved)
    if not path.exists():
        raise RuntimeError(f"Flow 登录资料不存在: {resolved}")
    return path


def _image_format(data: bytes) -> str:
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith(b"RIFF") and data[8:12] == b"WEBP":
        return "WEBP"
    raise RuntimeError("Flow 返回的内容不是可识别的图片")


def _default_output_dir() -> Path:
    return Path.cwd() / "output" / "images" / time.strftime("%Y-%m-%d")


def _output_paths(request: ImageRequest) -> list[Path]:
    if request.output is not None:
        return [request.output]
    base = request.out_dir or _default_output_dir()
    stamp = time.strftime("%Y%m%d_%H%M%S")
    return [
        base / f"flow_{request.model}_{stamp}_{index}.png"
        for index in range(1, request.count + 1)
    ]


def _save_image(data: bytes, output: Path) -> Path:
    source_format = _image_format(data)
    output = output.expanduser().resolve()
    output.parent.mkdir(parents=True, exist_ok=True)
    suffix = output.suffix.lower()
    wanted_format = {
        ".png": "PNG",
        ".jpg": "JPEG",
        ".jpeg": "JPEG",
        ".webp": "WEBP",
    }.get(suffix)
    if wanted_format is None:
        output = output.with_suffix(
            {"PNG": ".png", "JPEG": ".jpg", "WEBP": ".webp"}[source_format]
        )
        wanted_format = source_format
    if wanted_format == source_format:
        output.write_bytes(data)
        return output
    with Image.open(io.BytesIO(data)) as image:
        if wanted_format == "JPEG" and image.mode not in {"RGB", "L"}:
            image = image.convert("RGB")
        image.save(output, format=wanted_format)
    return output


class MigratedImageComposer:
    async def ensure_editor(self, page: Any, project_id: str) -> None:
        target = MIGRATED_PROJECT_URL.format(project_id=project_id)
        if not str(page.url).startswith(target):
            await page.goto(target, wait_until="domcontentloaded", timeout=60_000)
        try:
            await page.locator(READY_ANCHOR).first.wait_for(
                state="visible", timeout=30_000
            )
        except Exception as error:
            raise RuntimeError("新版 Flow 图片编辑器没有正常打开") from error
        await page.wait_for_timeout(1_000)

    async def _ensure_open_pane(self, page: Any) -> Any:
        pane = page.locator(OVERLAY).filter(has=page.locator(RADIOGROUP)).last
        if await pane.count() and await pane.is_visible():
            return pane
        trigger = page.locator(READY_ANCHOR).first
        await trigger.click(timeout=5_000)
        pane = page.locator(OVERLAY).filter(has=page.locator(RADIOGROUP)).last
        try:
            await pane.locator(RADIOGROUP).first.wait_for(
                state="visible", timeout=8_000
            )
        except Exception as error:
            raise RuntimeError("新版 Flow 图片设置面板没有正常打开") from error
        return pane

    async def _dismiss_submenus_keep_pane(self, page: Any) -> None:
        """If a nested mat-menu (model or aspect) left a menu/backdrop open over the pane, close just that submenu."""
        for _ in range(3):
            has_menu = await page.locator("[role='menu']").count()
            has_menu_bd = await page.locator(".settings-menu-backdrop.cdk-overlay-backdrop-showing").count()
            if not has_menu and not has_menu_bd:
                return
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(250)

    async def apply_settings(self, page: Any, request: ImageRequest) -> None:
        await self._close_settings(page, page.locator(OVERLAY))
        pane = await self._ensure_open_pane(page)
        try:
            await self._select_radio(page, pane, icon_name="image")
            await page.wait_for_timeout(250)
            # Select model BEFORE aspect/size/thinking so Nano Banana 3 / 2.1 controls & 14 ratios unlock
            await self._select_model(page, pane, MODEL_LABELS[request.model])
            await page.wait_for_timeout(300)
            await self._dismiss_submenus_keep_pane(page)
            pane = await self._ensure_open_pane(page)
            if request.image_size:
                await self._select_image_size(page, pane, request.image_size)
                await page.wait_for_timeout(200)
            if request.thinking_level:
                await self._select_thinking_level(page, pane, request.thinking_level)
                await page.wait_for_timeout(200)
            await self._select_aspect(page, pane, request.aspect)
            await page.wait_for_timeout(300)
            await self._dismiss_submenus_keep_pane(page)
            pane = await self._ensure_open_pane(page)
            await self._select_radio(page, pane, text=f"x{request.count}")
        finally:
            await self._close_settings(page, pane)

    async def _select_aspect(self, page: Any, pane: Any, aspect: str) -> None:
        ar_btn = pane.locator("button.aspect-ratio-menu-trigger").first
        if await ar_btn.count() and await ar_btn.is_visible():
            current_txt = " ".join((await ar_btn.inner_text()).split())
            if re.search(rf"(?:^|\s){re.escape(aspect)}(?:\s|$)", current_txt):
                return
            await ar_btn.click(timeout=5_000)
            await page.wait_for_timeout(350)
            items = page.locator("[role='menuitem'], [role='menuitemradio'], [role='option']")
            try:
                await items.first.wait_for(state="attached", timeout=5_000)
            except Exception as error:
                raise RuntimeError("新版 Flow 图片比例下拉菜单没有正常打开") from error
            offered = [" ".join(item.split()) for item in await items.all_inner_texts()]
            hits = [
                idx
                for idx, txt in enumerate(offered)
                if re.match(rf"^\s*{re.escape(aspect)}(?:\s|$)", txt)
            ]
            if not hits:
                await page.keyboard.press("Escape")
                raise RuntimeError(
                    f"当前模型不支持画幅比例 {aspect}；可用比例: {', '.join(offered)}"
                )
            await items.nth(hits[0]).click(timeout=5_000, force=True)
            await page.wait_for_timeout(250)
            return

        await self._select_radio(page, pane, icon_name=ASPECT_ICONS[aspect])

    async def _select_image_size(self, page: Any, pane: Any, image_size: str) -> None:
        normalized = image_size.strip().upper()
        if normalized not in {"1K", "2K"}:
            raise ValueError(f"不支持的图片分辨率档位: {image_size}")
        label = "1k" if normalized == "1K" else "2k"
        radios = pane.locator(RADIO).filter(has_text=re.compile(rf"^\s*{label}\s*$", re.IGNORECASE))
        if not await radios.count():
            raise RuntimeError(f"当前图片模型没有提供 {normalized} 分辨率切换控件")
        target = radios.first
        if await target.get_attribute("aria-checked") != "true":
            await target.click(timeout=5_000)
            await page.wait_for_timeout(200)
        if await target.get_attribute("aria-checked") != "true":
            raise RuntimeError(f"Flow 没有接受图片分辨率档位: {normalized}")

    async def _find_thinking_level_group(self, pane: Any) -> Any:
        """Locale-invariant structural locator for Flow's Low / Medium / High thinking-level radiogroup."""
        groups = pane.locator(RADIOGROUP)
        group_count = await groups.count()
        candidates: list[Any] = []
        for idx in range(group_count):
            group = groups.nth(idx)
            if await group.locator("mat-icon, .google-symbols").count():
                continue
            radios = group.locator(RADIO)
            if await radios.count() not in (2, 3):
                continue
            labels = [" ".join(t.split()) for t in await radios.all_text_contents()]
            if any(any(ch.isdigit() for ch in lbl) for lbl in labels):
                continue
            candidates.append(group)
        if not candidates:
            raise RuntimeError("当前图片模型没有提供思考深度 (Thinking level) 切换控件")
        if len(candidates) > 1:
            raise RuntimeError(f"Flow 图片设置面板中思考深度单选组不唯一 ({len(candidates)} 个)")
        return candidates[0]

    async def _select_thinking_level(self, page: Any, pane: Any, thinking_level: str) -> None:
        lvl = thinking_level.strip().lower()
        if lvl not in {"low", "medium", "high"}:
            raise ValueError(f"不支持的思考深度档位: {thinking_level}")
        group = await self._find_thinking_level_group(pane)
        radios = group.locator(RADIO)
        n_radios = await radios.count()
        if n_radios == 3:
            target_idx = {"low": 0, "medium": 1, "high": 2}[lvl]
        elif n_radios == 2:
            if lvl == "medium":
                raise RuntimeError("当前账号的思考深度控件仅提供 Low 与 High 两档（不支持 Medium）")
            target_idx = 0 if lvl == "low" else 1
        else:
            raise RuntimeError(f"异常的思考深度选项数量: {n_radios}")
        target = radios.nth(target_idx)
        if await target.get_attribute("aria-checked") == "true":
            return
        await target.click(timeout=5_000)
        for _ in range(15):
            if await radios.nth(target_idx).get_attribute("aria-checked") == "true":
                return
            await page.wait_for_timeout(150)
        raise RuntimeError(f"Flow 没有接受图片思考深度档位: {thinking_level}")

    async def _select_radio(
        self,
        page: Any,
        pane: Any,
        *,
        icon_name: str | None = None,
        text: str | None = None,
    ) -> None:
        radios = pane.locator(RADIO)
        target = (
            radios.filter(has=_icon(page, icon_name)).first
            if icon_name is not None
            else radios.filter(has_text=_exact(text or "")).first
        )
        if not await target.count():
            raise RuntimeError(f"当前 Flow 页面没有提供设置项: {text or icon_name}")
        if await target.get_attribute("aria-checked") != "true":
            await target.click(timeout=5_000)
            await page.wait_for_timeout(200)
        if await target.get_attribute("aria-checked") != "true":
            raise RuntimeError(f"Flow 没有接受设置项: {text or icon_name}")

    async def _select_model(self, page: Any, pane: Any, label: str) -> None:
        button = pane.locator("button[aria-haspopup='menu']:not(.aspect-ratio-menu-trigger)").first
        if not await button.count():
            button = pane.locator("button").filter(has=_icon(page, "arrow_drop_down")).last
        if not await button.count():
            raise RuntimeError("新版 Flow 图片模型选择器不存在")
        current = " ".join((await button.inner_text()).split())
        if _model_menu_matches(label, current):
            return
        await button.click(timeout=5_000)
        items = page.locator(MENU_ITEM)
        try:
            await items.first.wait_for(state="visible", timeout=5_000)
        except Exception as error:
            raise RuntimeError("新版 Flow 图片模型列表没有正常打开") from error
        offered = [" ".join(item.split()) for item in await items.all_text_contents()]
        matching_indexes = [
            index
            for index, item_text in enumerate(offered)
            if _model_menu_matches(label, item_text)
        ]
        if not matching_indexes and label in _RETIRED_MODEL_FALLBACKS:
            fallback_label = _RETIRED_MODEL_FALLBACKS[label]
            matching_indexes = [
                index
                for index, item_text in enumerate(offered)
                if _model_menu_matches(fallback_label, item_text)
            ]
            if matching_indexes:
                logging.getLogger(__name__).warning(
                    "Flow account retired %s; automatically falling back to %s",
                    label,
                    fallback_label,
                )
        if not matching_indexes:
            await page.keyboard.press("Escape")
            raise RuntimeError(
                f"当前账号没有提供 {label}；可用模型: {', '.join(offered)}"
            )
        target = items.nth(matching_indexes[0])
        await target.click(timeout=5_000)

    async def _close_settings(self, page: Any, pane: Any) -> None:
        for _ in range(4):
            vis = await page.locator(f"{OVERLAY}:visible").filter(
                has=page.locator(f"{RADIOGROUP}, {MENU_ITEM}")
            ).count()
            bd = await page.locator(".cdk-overlay-backdrop-showing").count()
            if not vis and not bd:
                return
            await page.keyboard.press("Escape")
            await page.wait_for_timeout(250)

    async def generate(self, page: Any, request: ImageRequest) -> list[bytes]:
        from gflow_cli.api.transports.migrated_composer import MigratedComposer

        # Dismiss any late promo/changelog overlay before clearing or attaching references
        try:
            from flow_adapter import page_guard

            await page_guard.dismiss_popups(page, at="image_before_prepare")
        except Exception:
            pass

        mc = MigratedComposer()
        try:
            await mc.clear_composer(page)
        except Exception:
            composer = page.locator(COMPOSER).first
            await composer.click(timeout=5_000)
            await page.keyboard.press(select_all_shortcut())
            await page.keyboard.press("Backspace")

        if request.reference_paths:
            if not request.project_id:
                raise RuntimeError("参考图生图需要有效的 Flow project_id")
            await mc.attach_references(page, request.project_id, tuple(request.reference_paths))

        # Scroll virtualized project grid to top and snapshot existing tiles right before clicking submit
        await self._scroll_grid_to_top(page)
        before_tiles = await self._grid_image_tiles(page)
        before_sources = await self._image_sources(page)
        before_errors = await self._error_tile_count(page)

        composer = page.locator(COMPOSER).first
        await composer.click(timeout=5_000)
        try:
            from flow_adapter import humanize, page_guard

            await page_guard.dismiss_popups(page, at="image_before_prompt")
            await page_guard.type_and_verify_composer_prompt(
                page,
                composer,
                request.prompt,
                preserve_chips=bool(request.reference_paths),
                humanize_insert=humanize.insert_text if humanize.enabled() else None,
            )
            await page_guard.dismiss_popups(page, at="image_before_submit")
        except RuntimeError:
            raise
        except Exception:
            await page.keyboard.press(move_to_end_shortcut())
            await page.keyboard.insert_text(request.prompt)
        await page.wait_for_timeout(300)

        before_uuids = {str(k).lower() for k in before_tiles if _UUID_ANY_RE.fullmatch(str(k))}
        before_tokens = {
            tok
            for u in (*before_sources, *before_tiles.values())
            if (tok := _asb_token_from_url(u))
        }
        wire_observer = _ImageWireObserver(
            request=request,
            before_uuids=before_uuids,
            before_tokens=before_tokens,
        )
        can_listen = callable(getattr(page, "on", None)) and callable(
            getattr(page, "remove_listener", None)
        )
        if can_listen:
            page.on("request", wire_observer.on_request)
            page.on("response", wire_observer.on_response)

        try:
            submit = page.locator("button").filter(has=_icon(page, "arrow_forward")).first
            if not await submit.count() or not await submit.is_enabled():
                raise RuntimeError("新版 Flow 图片生成按钮不可用")
            await submit.click(timeout=5_000)

            return await self._wait_and_download_new_images(
                page,
                before_tiles,
                before_sources,
                request.count,
                before_errors=before_errors,
                wire_observer=wire_observer,
            )
        finally:
            if can_listen:
                try:
                    page.remove_listener("request", wire_observer.on_request)
                    page.remove_listener("response", wire_observer.on_response)
                except Exception:
                    pass

    async def _error_tile_count(self, page: Any) -> int:
        try:
            return int(await page.locator("flow-image-tile flow-error-tile").count())
        except Exception:
            return 0

    async def _latest_error_tile_message(self, page: Any) -> str:
        try:
            err = page.locator("flow-image-tile flow-error-tile").first
            if not await err.count():
                return ""
            msg_loc = err.locator(".error-message-text, .error-subtitle, .error-title")
            parts = [
                " ".join(t.split())
                for t in await msg_loc.all_inner_texts()
                if t and t.strip()
            ]
            if parts:
                return ": ".join(dict.fromkeys(parts))
            return " ".join((await err.inner_text()).split())[:240]
        except Exception:
            return ""

    async def _grid_image_tiles(self, page: Any) -> dict[str, str]:
        from gflow_cli.api.transports import agent_only_composer as agent

        try:
            tiles = await page.evaluate(agent._TILES_JS)
        except Exception:
            return {}
        if not isinstance(tiles, list):
            return {}
        found: dict[str, str] = {}
        for tile in tiles:
            if not isinstance(tile, dict) or tile.get("tile") != "flow-image-tile":
                continue
            src = str(tile.get("poster") or "").strip()
            if not src:
                continue
            uid = agent._tile_uuid(tile, "image") or src
            found.setdefault(uid, agent._full_size_src(src))
        return found

    async def _image_sources(self, page: Any) -> set[str]:
        from gflow_cli.api.transports import agent_only_composer as agent

        sources: set[str] = set()
        images = page.locator("flow-image-tile img")
        for index in range(await images.count()):
            source = await images.nth(index).get_attribute("src") or ""
            if source:
                sources.add(agent._full_size_src(source))
        return sources

    async def _scroll_grid_to_top(self, page: Any) -> None:
        if not hasattr(page, "evaluate"):
            return
        try:
            scrolled = await page.evaluate(
                """() => {
                    let moved = false;
                    for (const el of document.querySelectorAll('.cdk-virtual-scrollable, .page-container')) {
                        if (el.scrollTop > 0) {
                            el.scrollTop = 0;
                            moved = true;
                        }
                    }
                    return moved;
                }"""
            )
            if scrolled:
                await page.wait_for_timeout(200)
        except Exception:
            pass

    async def _ordered_dom_tiles(self, page: Any) -> list[dict[str, Any]] | None:
        if not hasattr(page, "evaluate"):
            return None
        from gflow_cli.api.transports import agent_only_composer as agent

        try:
            raw_items = await page.evaluate(
                """() => Array.from(document.querySelectorAll('flow-image-tile')).map((tile) => {
                    const img = tile.querySelector('img');
                    const err = tile.querySelector('flow-error-tile');
                    let errorText = '';
                    if (err) {
                        const parts = Array.from(
                            err.querySelectorAll('.error-message-text, .error-subtitle, .error-title')
                        )
                            .map((n) => (n.innerText || '').trim().replace(/\\s+/g, ' '))
                            .filter(Boolean);
                        errorText = parts.length
                            ? Array.from(new Set(parts)).join(': ')
                            : (err.innerText || '').trim().replace(/\\s+/g, ' ').slice(0, 240);
                    }
                    return {
                        src: img ? (img.getAttribute('src') || img.currentSrc || '') : '',
                        hasError: Boolean(err),
                        errorText,
                    };
                })"""
            )
        except Exception:
            return None
        if not isinstance(raw_items, list):
            return None
        out: list[dict[str, Any]] = []
        for item in raw_items:
            if not isinstance(item, dict):
                continue
            raw_src = str(item.get("src") or "").strip()
            full_src = agent._full_size_src(raw_src) if raw_src else ""
            uid = (agent._tile_uuid({"poster": raw_src}, "image") or full_src) if raw_src else ""
            out.append(
                {
                    "uid": uid,
                    "full_src": full_src,
                    "has_error": bool(item.get("hasError")),
                    "error_text": str(item.get("errorText") or "").strip(),
                }
            )
        return out

    @staticmethod
    def _is_existing_tile(
        tile: dict[str, Any],
        before_tiles: dict[str, str],
        before_sources: set[str],
    ) -> bool:
        full_src = str(tile.get("full_src") or "")
        uid = str(tile.get("uid") or "")
        if not full_src:
            return False
        return full_src in before_sources or (bool(uid) and uid in before_tiles)

    async def _wait_and_download_new_images(
        self,
        page: Any,
        before_tiles: dict[str, str],
        before_sources: set[str],
        count: int,
        *,
        before_errors: int = 0,
        wire_observer: _ImageWireObserver | None = None,
    ) -> list[bytes]:
        deadline = asyncio.get_running_loop().time() + 240
        seen_bad: set[str] = set()
        downloaded: dict[str, bytes] = {}
        has_before = bool(before_sources or before_tiles)
        while asyncio.get_running_loop().time() < deadline:
            await page.wait_for_timeout(1_500 if wire_observer is not None else 2_000)
            if wire_observer is not None:
                await wire_observer.drain_browser_captured(page)
                if wire_observer.fatal_error is not None:
                    raise wire_observer.fatal_error

            ordered = await self._ordered_dom_tiles(page)
            head_error_detail = ""
            if ordered is not None:
                if has_before:
                    anchor_idx = next(
                        (
                            idx
                            for idx, t in enumerate(ordered)
                            if self._is_existing_tile(t, before_tiles, before_sources)
                        ),
                        None,
                    )
                    if anchor_idx is None and ordered:
                        await self._scroll_grid_to_top(page)
                        ordered = await self._ordered_dom_tiles(page) or ordered
                        anchor_idx = next(
                            (
                                idx
                                for idx, t in enumerate(ordered)
                                if self._is_existing_tile(t, before_tiles, before_sources)
                            ),
                            None,
                        )
                    head_slice = ordered[:anchor_idx] if anchor_idx is not None else ordered[:count]
                else:
                    head_slice = ordered

                dom_urls = [
                    str(t["full_src"])
                    for t in head_slice
                    if t.get("full_src") and not self._is_existing_tile(t, before_tiles, before_sources)
                ]
                new_errors = sum(1 for t in head_slice if t.get("has_error"))
                head_error_detail = next(
                    (str(t["error_text"]) for t in head_slice if t.get("has_error") and t.get("error_text")),
                    "",
                )
            else:
                current_tiles = await self._grid_image_tiles(page)
                dom_urls = [
                    url
                    for uid, url in current_tiles.items()
                    if uid not in before_tiles and url not in before_sources
                ]
                if not dom_urls:
                    current_sources = await self._image_sources(page)
                    dom_urls = list(current_sources - before_sources)
                new_errors = max(0, (await self._error_tile_count(page)) - before_errors)

            candidate_urls: list[str] = []
            if wire_observer is not None and wire_observer.wire_urls:
                candidate_urls.extend(wire_observer.wire_urls)
            candidate_urls.extend(dom_urls)

            for source in candidate_urls:
                dedup_key = _image_dedup_key(source)
                if dedup_key in downloaded or source in seen_bad or not _is_allowed_generated_image_url(source):
                    continue
                try:
                    response = await page.request.get(source, timeout=120_000, max_redirects=5)
                    if response.status >= 300:
                        continue
                    body = await response.body()
                    if len(body) < 1024:
                        seen_bad.add(source)
                        continue
                    _image_format(body)
                    downloaded[dedup_key] = body
                    if len(downloaded) >= count:
                        return list(downloaded.values())[:count]
                except Exception:
                    continue

            if wire_observer is not None and wire_observer.fatal_error is not None:
                raise wire_observer.fatal_error

            if new_errors > 0 and len(downloaded) + new_errors >= count:
                if downloaded:
                    return list(downloaded.values())[:count]
                detail = head_error_detail or await self._latest_error_tile_message(page)
                if detail and has_model_daily_quota_error(detail):
                    req_model = wire_observer.request.model if wire_observer else ""
                    req_size = wire_observer.request.image_size if wire_observer else None
                    raise FlowModelQuotaReachedError(
                        f"Flow 图片生成每日模型配额已满: {detail}",
                        model=req_model,
                        image_size=req_size,
                    )
                raise RuntimeError(
                    f"Flow 图片生成失败: {detail}" if detail else "Flow 图片生成失败（内容策略或服务端拒绝）"
                )
        if downloaded:
            return list(downloaded.values())
        raise RuntimeError(
            "图片生成已提交，但等待结果超时；请到 Flow 项目中查看任务状态"
        )


async def generate_images(request: ImageRequest) -> list[Path]:
    profile_dir = _profile_dir(request.profile)
    outputs = _output_paths(request)
    composer = MigratedImageComposer()
    async with FlowApiClient(profile_dir=profile_dir, headless=True) as client:
        page = client.page
        await composer.ensure_editor(page, request.project_id)
        await composer.apply_settings(page, request)
        image_data = await composer.generate(page, request)
    return [
        _save_image(data, output)
        for data, output in zip(image_data, outputs, strict=True)
    ]


def run_migrated_t2i(arguments: Sequence[str]) -> int:
    try:
        request = parse_t2i_request(arguments)
        paths = asyncio.run(generate_images(request))
    except SystemExit as error:
        return int(error.code or 0)
    except Exception as error:
        print(f"错误: 图片生成失败: {error}")
        return 1

    if request.as_json:
        print(json.dumps({"files": [str(path) for path in paths]}, ensure_ascii=False))
    else:
        print("完成: 图片生成成功")
        for path in paths:
            print(f"  {path}")
    return 0


def print_current_models() -> int:
    print("当前图片模型:")
    print("  nano2-lite  Nano Banana 2 Lite（成本最低）")
    print("  nano2       Nano Banana 2.1")
    print("  nano3       Nano Banana 3")
    print("  nano-pro    Nano Banana Pro")
    print("\n当前视频模型:")
    print("  omni-flash  Omni 1.1 Flash")
    print("  veo-lite    Veo 3.1 Lite")
    print("  veo-fast    Veo 3.1 Fast")
    print("  veo-quality Veo 3.1 Quality")
    return 0


if __name__ == "__main__":
    sys.exit(run_migrated_t2i(sys.argv[1:]))

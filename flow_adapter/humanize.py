"""Human-like pointer and keyboard input for the Flow browser automation.

Playwright already dispatches trusted CDP input events, but its defaults have a
recognisable shape: the pointer teleports to the exact centre of every target,
mouse-down/up happen in the same millisecond and long prompts land in a single
``insertText`` transaction.  This module keeps Playwright's own actionability
checks (so error behaviour is unchanged) and only changes *how* the pointer and
the text get there:

* the pointer travels along a slightly curved, eased path from where it last was,
* it lands on a random point inside the inner part of the target, not its centre,
* the button is held for a short, variable time,
* prompts are entered in word/phrase sized chunks with variable pauses.

Set ``FLOW_HUMANIZE=0`` to fall back to stock Playwright behaviour.
"""
from __future__ import annotations

import asyncio
import datetime
import math
import os
import random
import re
import weakref
from typing import Any

_INSTALLED = False
_POINTER: "weakref.WeakKeyDictionary[Any, tuple[float, float]]" = weakref.WeakKeyDictionary()
# Short budget for the extra geometry read; the real click keeps its own timeout.
_GEOMETRY_TIMEOUT_MS = 1500


def enabled() -> bool:
    return os.environ.get("FLOW_HUMANIZE", "1").strip().lower() not in {"0", "false", "no", "off"}


def _timeout_ms(value: Any, default: float = 30_000) -> float:
    if value is None:
        return default
    if isinstance(value, datetime.timedelta):
        return value.total_seconds() * 1000
    return float(value)


def _target_point(box: dict[str, float]) -> tuple[float, float]:
    """A random point biased towards the middle, never near the edges."""
    w, h = box["width"], box["height"]
    # Gaussian around the centre, clamped to the inner 60% (small controls: inner 40%).
    spread_x = 0.3 if w > 24 else 0.2
    spread_y = 0.3 if h > 24 else 0.2
    fx = min(max(random.gauss(0.5, spread_x / 2), 0.5 - spread_x), 0.5 + spread_x)
    fy = min(max(random.gauss(0.5, spread_y / 2), 0.5 - spread_y), 0.5 + spread_y)
    return box["x"] + w * fx, box["y"] + h * fy


async def _viewport(page: Any) -> tuple[float, float]:
    size = getattr(page, "viewport_size", None)
    if size:
        return float(size["width"]), float(size["height"])
    try:
        w, h = await page.evaluate("() => [innerWidth, innerHeight]")
        return float(w), float(h)
    except Exception:
        return 1280.0, 900.0


async def move_pointer(page: Any, x: float, y: float) -> None:
    """Move the mouse to (x, y) along an eased, slightly curved path."""
    mouse = page.mouse
    try:
        start = _POINTER.get(mouse)
    except TypeError:
        start = None
    if start is None:
        vw, vh = await _viewport(page)
        start = (vw * random.uniform(0.35, 0.65), vh * random.uniform(0.35, 0.65))
    sx, sy = start
    distance = math.hypot(x - sx, y - sy)
    if distance < 2:
        return
    steps = int(min(38, max(8, distance / random.uniform(18, 30))))
    # One control point offset perpendicular to the straight line gives a gentle arc.
    mx, my = (sx + x) / 2, (sy + y) / 2
    nx, ny = -(y - sy) / distance, (x - sx) / distance
    bend = random.uniform(-0.18, 0.18) * distance
    cx, cy = mx + nx * bend, my + ny * bend
    for i in range(1, steps + 1):
        t = i / steps
        t = t * t * (3 - 2 * t)  # ease in/out
        px = (1 - t) ** 2 * sx + 2 * (1 - t) * t * cx + t * t * x
        py = (1 - t) ** 2 * sy + 2 * (1 - t) * t * cy + t * t * y
        if i < steps:
            px += random.uniform(-0.6, 0.6)
            py += random.uniform(-0.6, 0.6)
        await mouse.move(px if i < steps else x, py if i < steps else y)
        await asyncio.sleep(random.uniform(0.006, 0.018))


async def _approach(locator: Any, timeout: Any) -> dict[str, float] | None:
    """Scroll the target into view and glide the pointer onto it; None = use stock click."""
    budget = min(_GEOMETRY_TIMEOUT_MS, _timeout_ms(timeout))
    try:
        box = await locator.bounding_box(timeout=budget)
        if not box or box["width"] < 2 or box["height"] < 2:
            return None
        vw, vh = await _viewport(locator.page)
        if box["y"] < 0 or box["y"] + box["height"] > vh or box["x"] < 0 or box["x"] + box["width"] > vw:
            await locator.scroll_into_view_if_needed(timeout=budget)
            await asyncio.sleep(random.uniform(0.15, 0.35))
            box = await locator.bounding_box(timeout=budget)
            if not box or box["width"] < 2 or box["height"] < 2:
                return None
        x, y = _target_point(box)
        await move_pointer(locator.page, x, y)
        await asyncio.sleep(random.uniform(0.05, 0.16))
        return {"x": x - box["x"], "y": y - box["y"]}
    except Exception:
        return None


def install() -> None:
    global _INSTALLED
    if _INSTALLED:
        return
    from playwright.async_api import Locator, Mouse

    install_on(Locator, Mouse)
    _INSTALLED = True


def install_on(Locator: Any, Mouse: Any) -> None:
    """Patch one engine's Locator/Mouse classes (Playwright or Patchright)."""
    if getattr(Locator, "_flow_humanized", False):
        return
    original_click = Locator.click
    original_hover = Locator.hover
    original_mouse_move = Mouse.move

    async def click(self: Any, **kwargs: Any) -> None:
        if (
            not enabled()
            or kwargs.get("force")
            or kwargs.get("trial")
            or kwargs.get("position") is not None
            or kwargs.get("button") not in (None, "left")
        ):
            return await original_click(self, **kwargs)
        position = await _approach(self, kwargs.get("timeout"))
        if position is not None:
            kwargs["position"] = position
            if kwargs.get("delay") is None:
                kwargs["delay"] = random.uniform(45, 125)
        return await original_click(self, **kwargs)

    async def hover(self: Any, **kwargs: Any) -> None:
        if enabled() and not kwargs.get("force") and not kwargs.get("trial") and kwargs.get("position") is None:
            position = await _approach(self, kwargs.get("timeout"))
            if position is not None:
                kwargs["position"] = position
        return await original_hover(self, **kwargs)

    async def mouse_move(self: Any, x: float, y: float, **kwargs: Any) -> None:
        # Keep the remembered pointer position in sync with every move, including
        # gflow's direct page.mouse.move calls, so the next glide starts there.
        await original_mouse_move(self, x, y, **kwargs)
        try:
            _POINTER[self] = (float(x), float(y))
        except TypeError:
            pass

    Locator.click = click
    Locator.hover = hover
    Mouse.move = mouse_move
    Locator._flow_humanized = True


_TOKEN_RE = re.compile(
    r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]{1,4}"
    r"|\s+|[^\s\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]+"
)


def chunk_text(text: str, *, max_chunks: int = 90) -> list[str]:
    """Split text into IME/word sized chunks whose concatenation is exactly ``text``."""
    tokens = _TOKEN_RE.findall(text)
    if "".join(tokens) != text:  # never risk altering the prompt
        return [text]
    chunks: list[str] = []
    for token in tokens:
        if chunks and (token.isspace() or len(chunks[-1]) < random.randint(2, 6)):
            chunks[-1] += token
        else:
            chunks.append(token)
    if len(chunks) > max_chunks:
        size = math.ceil(len(chunks) / max_chunks)
        chunks = ["".join(chunks[i:i + size]) for i in range(0, len(chunks), size)]
    return chunks


async def insert_text(page: Any, text: str) -> None:
    """Enter text like a person typing with an IME: chunk by chunk, with pauses.

    Each chunk is an ``insertText`` (no key events), so a newline never submits,
    exactly like gflow's single ``insert_text``.  Text that contains editor
    trigger characters (``@`` mentions, ``/`` commands) is inserted in one go so
    that a pause can never leave a picker open on a partial query.
    """
    if not enabled() or not text or "@" in text or "/" in text or "\n" in text or "\r" in text or len(text) < 12:
        await page.keyboard.insert_text(text)
        return
    chunks = chunk_text(text)
    # Keep the total typing time bounded for very long prompts (~4-25 s).
    per_chunk = min(0.32, max(0.05, 22.0 / max(1, len(chunks))))
    for index, chunk in enumerate(chunks):
        await page.keyboard.insert_text(chunk)
        if index == len(chunks) - 1:
            break
        pause = random.uniform(0.5, 1.5) * per_chunk
        if chunk.rstrip().endswith((".", ",", "!", "?", "。", "，", "！", "？", ";", "；")):
            pause += random.uniform(0.1, 0.45)
        elif random.random() < 0.04:
            pause += random.uniform(0.4, 1.1)  # an occasional hesitation
        await asyncio.sleep(pause)

"""Clear unexpected Flow pop-ups and normalise the responsive composer layout.

Flow regularly shows modal pop-ups over a freshly opened project or the
projects page: the "what's new" changelog with a *Get started* button, promo
cards, onboarding tips, survey prompts, consent bars... New ones appear without
notice, so this module does not look for one specific pop-up.  At *checkpoints*
where the adapter itself has no dialog open (editor ready, before the settings
pane, before typing, before submit) any visible modal surface is foreign and is
closed the way a person would close it:

1. its close (X) / Cancel button,
2. a harmless acknowledge button ("Get started", "Got it", "OK", "Not now"...),
3. the Escape key,
4. a click on the dimmed backdrop beside the dialog.

Buttons that could change data, spend credits or answer consent / rights
questions ("I agree", "Accept", ...) are never clicked.  Every pop-up that is
dismissed (or could not be dismissed) is logged with a short text sample so new
kinds can be reviewed.

Layout: Flow switches its composer with the window width.  Narrow windows show
the classic prompt box; wide windows open the Agent side panel whose chat box
hides the classic settings trigger.  The classic composer supports every
request form the adapter serves (references, resolution, exact duration), so
when the Agent side panel hides it, the panel is closed with its own close
button and the "Agent" chip is switched off, which is what a person would do.
"""
from __future__ import annotations

import asyncio
import logging
import random
import re
from typing import Any, Awaitable, Callable
import unicodedata
import weakref

from .platform_keys import move_to_end_shortcut, select_all_shortcut

log = logging.getLogger(__name__)

# Modal surfaces only: tooltips, menus and snack-bars do not block clicks.
MODAL_SELECTOR = (
    "mat-dialog-container, [role='dialog'], [role='alertdialog'], [aria-modal='true'], dialog[open]"
)
BACKDROP_SELECTOR = ".cdk-overlay-backdrop.cdk-overlay-backdrop-showing"
COOKIE_BAR = "#glue-cookie-notification-bar-1, .glue-cookie-notification-bar"
COOKIE_BAR_REJECT = "button.glue-cookie-notification-bar__reject"
COOKIE_BAR_ACCEPT = "button.glue-cookie-notification-bar__accept"

# Specific late-arriving Flow overlays measured upstream (#1557, #1641, #1933):
# - Bonus-credit promo dialog: only click its own close button (never claim/no-thanks).
# - What's New changelog dialog (`#changelog-dialog`): has no X icon; `[cdkfocusinitial]`
#   dismisses it whereas the sibling button navigates out of the project.
PROMO_DIALOG_CLOSE = "flow-g1-promo-dialog button.close-button"
CHANGELOG_DISMISS = "#changelog-dialog button[cdkfocusinitial]"
COMPOSER_CHIP_SELECTOR = ".mention-chip, flow-mention-chip, [data-mention], [contenteditable='false']"

_PERSISTENT_GUARDS: weakref.WeakKeyDictionary[Any, set[str]] = weakref.WeakKeyDictionary()

CLASSIC_TRIGGER = ".settings-trigger-button"
AGENT_PANEL = "flow-agent-panel"
AGENT_PANEL_CLOSE = (
    "flow-agent-panel button:not(flow-creative-agent-prompt-box button)"
    ":has(mat-icon:text-is('right_panel_close')), "
    "flow-agent-panel button:not(flow-creative-agent-prompt-box button)"
    ":has(mat-icon:text-is('close')), "
    "flow-agent-panel button[aria-label='Close']"
)
AGENT_CHIP_PRESSED = (
    "button.agent-mode-chip[aria-pressed='true'], "
    "flow-agent-mode-switch button.switch[aria-pressed='true']"
)
AGENT_CHIP_ANY = "button.agent-mode-chip, flow-agent-mode-switch button.switch"

# Closing / declining: always safe, also for sensitive pop-ups.
_CLOSE_LABEL = re.compile(
    r"^\s*(close|dismiss|cancel|关闭|關閉|取消|閉じる|キャンセル|닫기|취소|đóng|hủy|cerrar|cancelar|"
    r"fermer|annuler|schließen|abbrechen|fechar|chiudi|annulla|закрыть|отмена)\s*$",
    re.IGNORECASE,
)
_ACK_LABEL = re.compile(
    r"^\s*("
    r"get started|got it|ok(ay)?|ok,? got it|dismiss|close|done|continue|skip|skip for now|"
    r"not now|maybe later|later|no,? thanks|no thanks|remind me later|try it now|let'?s go|start|"
    r"开始使用|开始|知道了|我知道了|好的|好|确定|关闭|跳过|以后再说|稍后|不用了|继续|"
    r"開始使用|關閉|略過|稍後|"
    r"bắt đầu|đã hiểu|ok, đã hiểu|đóng|bỏ qua|để sau|tiếp tục|"
    r"始める|閉じる|スキップ|後で|"
    r"comenzar|empezar|entendido|cerrar|omitir|ahora no|"
    r"commencer|compris|fermer|plus tard|"
    r"los geht'?s|verstanden|schließen|später"
    r")\s*[.!]?\s*$",
    re.IGNORECASE,
)
# Never pressed, even when it is the only button.
_DENY_LABEL = re.compile(
    r"delete|remove|trash|discard|sign ?out|log ?out|upgrade|subscribe|buy|purchase|pay|"
    r"credit|generate|create|submit|send|allow|accept|agree|consent|report|share|publish|"
    r"删除|移除|丢弃|退出|升级|订阅|购买|支付|积分|生成|创建|提交|发送|允许|接受|同意|举报|分享|"
    r"xóa|nâng cấp|mua|đồng ý|chấp nhận|tạo",
    re.IGNORECASE,
)
# Pop-ups that are diagnostics for the worker, not clutter.
_KEEP_TEXT = re.compile(r"unusual activity|异常活动|bất thường", re.IGNORECASE)
# Pop-ups about money, data or rights: only X / Cancel / Escape may close them.
_SENSITIVE_TEXT = re.compile(
    r"credit|billing|payment|subscri|delete|permanently|rights|terms|policy|consent|"
    r"积分|付款|订阅|删除|永久|权利|条款|政策|同意|tín dụng|xóa|quyền|điều khoản",
    re.IGNORECASE,
)

_FOREIGN_MODALS_JS = r"""
({modal, keepPattern}) => {
  const keep = new RegExp(keepPattern, 'i');
  const visible = e => {
    if (!e || !e.isConnected) return false;
    const s = getComputedStyle(e);
    if (s.display === 'none' || s.visibility === 'hidden' || Number(s.opacity) === 0) return false;
    const r = e.getBoundingClientRect();
    return r.width > 8 && r.height > 8 && r.bottom > 0 && r.right > 0 &&
           r.top < innerHeight && r.left < innerWidth;
  };
  const ours = e => e.closest('flow-settings-view') ||
                    e.querySelector('[role=radiogroup], flow-settings-view');
  const all = [...document.querySelectorAll(modal)];
  const found = [];
  for (const e of all) {
    if (!visible(e) || ours(e)) continue;
    // Only the outermost modal element of each pop-up.
    if (found.some(f => f.contains(e))) continue;
    for (let i = found.length - 1; i >= 0; i--) if (e.contains(found[i])) found.splice(i, 1);
    found.push(e);
  }
  // Report document-order indexes so the page DOM is never annotated.
  return found.map(e => {
    const text = (e.innerText || '').replace(/\s+/g, ' ').trim();
    return {index: all.indexOf(e), text: text.slice(0, 160), keep: keep.test(text)};
  });
}
"""


async def _pause(low: float, high: float) -> None:
    await asyncio.sleep(random.uniform(low, high))


async def _visible(locator: Any) -> bool:
    try:
        return await locator.count() > 0 and await locator.first.is_visible()
    except Exception:
        return False


async def dismiss_cookie_bar(page: Any) -> bool:
    bar = page.locator(COOKIE_BAR).first
    if not await _visible(bar):
        return False
    try:
        reject = bar.locator(COOKIE_BAR_REJECT)
        button = reject if await reject.count() else bar.locator(COOKIE_BAR_ACCEPT)
        if not await button.count():
            return False
        await _pause(0.4, 1.0)
        await button.first.click(timeout=4000)
        await bar.wait_for(state="hidden", timeout=4000)
        log.warning("flow.popup.cookie_bar_dismissed")
        return True
    except Exception as exc:
        log.warning("flow.popup.cookie_bar_not_dismissed error=%s", str(exc)[:160])
        return False


async def _choose_button(dialog: Any, *, sensitive: bool = False) -> Any | None:
    """Close/Cancel button first, then (for non-sensitive pop-ups) an acknowledge button."""
    buttons = dialog.locator("button:visible, [role='button']:visible")
    count = await buttons.count()
    labels: list[tuple[int, str, str]] = []
    for i in range(min(count, 12)):
        button = buttons.nth(i)
        try:
            text = (await button.inner_text(timeout=1000)).strip()
            aria = (await button.get_attribute("aria-label", timeout=1000) or "").strip()
            icon = ""
            icons = button.locator("mat-icon")
            if await icons.count():
                icon = (await icons.first.inner_text(timeout=1000)).strip()
        except Exception:
            continue
        labels.append((i, text, aria or icon))
    for i, text, aria in labels:
        if _CLOSE_LABEL.match(aria) or (_CLOSE_LABEL.match(text) and not _DENY_LABEL.search(text)):
            return buttons.nth(i)
    if sensitive:
        return None
    for i, text, aria in labels:
        label = text or aria
        if label and _ACK_LABEL.match(label) and not _DENY_LABEL.search(label):
            return buttons.nth(i)
    return None


async def _gone(page: Any, dialog: Any, timeout_s: float = 2.5) -> bool:
    deadline = asyncio.get_running_loop().time() + timeout_s
    while asyncio.get_running_loop().time() < deadline:
        try:
            if not await dialog.count() or not await dialog.is_visible():
                return True
        except Exception:
            return True
        await asyncio.sleep(0.2)
    return False


async def _click_backdrop(page: Any, dialog: Any) -> bool:
    backdrop = page.locator(BACKDROP_SELECTOR).last
    if not await _visible(backdrop):
        return False
    try:
        box = await dialog.bounding_box(timeout=1000)
        size = await page.evaluate("() => [innerWidth, innerHeight]")
    except Exception:
        return False
    if not box:
        return False
    width, height = size
    # A point in the dimmed area left or right of the dialog, away from the edges.
    left_space = box["x"]
    right_space = width - (box["x"] + box["width"])
    if max(left_space, right_space) < 40:
        return False
    if left_space >= right_space:
        x = random.uniform(left_space * 0.25, left_space * 0.75)
    else:
        x = box["x"] + box["width"] + random.uniform(right_space * 0.25, right_space * 0.75)
    y = random.uniform(height * 0.3, height * 0.7)
    from .humanize import move_pointer

    await move_pointer(page, x, y)
    await _pause(0.05, 0.15)
    await page.mouse.down()
    await _pause(0.05, 0.12)
    await page.mouse.up()
    return True


async def dismiss_targeted_late_overlays(page: Any, *, at: str) -> int:
    """Dismiss Flow's known late bonus-credit promo or What's New changelog dialog safely."""
    closed = 0
    for name, selector in (
        ("changelog_dialog", CHANGELOG_DISMISS),
        ("g1_promo_dialog", PROMO_DIALOG_CLOSE),
    ):
        try:
            btn = page.locator(selector).first
            if await _visible(btn):
                await btn.click(timeout=3000)
                closed += 1
                log.warning("flow.popup.targeted_dismissed kind=%s at=%s", name, at)
                await _pause(0.2, 0.5)
        except Exception as exc:
            log.warning("flow.popup.targeted_dismiss_failed kind=%s at=%s error=%s", name, at, str(exc)[:160])
    return closed


async def install_persistent_overlay_guards(page: Any) -> None:
    """Install Playwright/Patchright page-life locator handlers for late promo & changelog dialogs."""
    add_handler = getattr(page, "add_locator_handler", None)
    if not callable(add_handler):
        return
    try:
        installed = _PERSISTENT_GUARDS.setdefault(page, set())
    except TypeError:
        return
    for name, selector in (
        ("g1_promo_dialog", PROMO_DIALOG_CLOSE),
        ("changelog_dialog", CHANGELOG_DISMISS),
    ):
        if selector in installed:
            continue
        try:
            loc = page.locator(selector).first

            async def _handler(_loc: Any = loc, _name: str = name) -> None:
                try:
                    await _loc.click(timeout=3000)
                    log.warning("flow.popup.handler_dismissed kind=%s", _name)
                except Exception:
                    pass

            await add_handler(loc, _handler, no_wait_after=True)
            installed.add(selector)
        except Exception:
            return


async def dismiss_popups(page: Any, *, at: str, max_rounds: int = 4) -> int:
    """Close every foreign modal pop-up currently on the page; returns how many closed."""
    await install_persistent_overlay_guards(page)
    closed = 0
    try:
        if await dismiss_cookie_bar(page):
            closed += 1
    except Exception:
        pass
    try:
        closed += await dismiss_targeted_late_overlays(page, at=at)
    except Exception:
        pass
    for _ in range(max_rounds):
        try:
            popups = await page.evaluate(
                _FOREIGN_MODALS_JS, {"modal": MODAL_SELECTOR, "keepPattern": _KEEP_TEXT.pattern}
            )
        except Exception:
            return closed
        popups = [p for p in popups if not p["keep"]]
        if not popups:
            return closed
        # Top-most pop-up last in DOM order (CDK appends new overlays at the end).
        popup = popups[-1]
        dialog = page.locator(MODAL_SELECTOR).nth(popup["index"])
        await _pause(0.6, 1.6)  # a person glances at it before closing
        via = None
        try:
            sensitive = bool(_SENSITIVE_TEXT.search(popup["text"]))
            button = await _choose_button(dialog, sensitive=sensitive)
            if button is not None:
                try:
                    await button.click(timeout=4000)
                except Exception:
                    await button.dispatch_event("click")
                via = "button"
                if not await _gone(page, dialog):
                    via = None
            if via is None:
                await page.keyboard.press("Escape")
                via = "escape"
                if not await _gone(page, dialog):
                    via = None
            if via is None and await _click_backdrop(page, dialog):
                via = "backdrop"
                if not await _gone(page, dialog):
                    via = None
        except Exception as exc:
            log.warning("flow.popup.dismiss_error at=%s error=%s", at, str(exc)[:160])
            via = None
        if via is None:
            log.warning("flow.popup.not_dismissed at=%s text=%r", at, popup["text"])
            return closed
        closed += 1
        log.warning("flow.popup.dismissed at=%s via=%s text=%r", at, via, popup["text"])
        await _pause(0.3, 0.8)
    return closed


async def wait_for_app(page: Any, timeout_s: float = 12.0) -> None:
    """Wait until Flow has mounted a composer (classic or agent), like a person waiting for load."""
    try:
        await page.locator(
            f"{CLASSIC_TRIGGER}, {AGENT_PANEL}, [contenteditable='true']"
        ).first.wait_for(state="attached", timeout=int(timeout_s * 1000))
    except Exception:
        return
    # Pop-ups such as the changelog are mounted shortly after the app itself.
    await _pause(1.2, 2.2)


async def prefer_classic_composer(page: Any) -> str:
    """Make the classic composer usable on wide layouts. Returns what was done."""
    trigger = page.locator(CLASSIC_TRIGGER).first
    if await _visible(trigger):
        return "classic"
    action = "none"
    panel_close = page.locator(AGENT_PANEL_CLOSE).first
    if await _visible(page.locator(AGENT_PANEL)) and await _visible(panel_close):
        await _pause(0.5, 1.2)
        try:
            await panel_close.click(timeout=4000)
            await page.locator(AGENT_PANEL).first.wait_for(state="hidden", timeout=5000)
            action = "agent_panel_closed"
        except Exception as exc:
            log.warning("flow.layout.agent_panel_close_failed error=%s", str(exc)[:160])
            return "agent_panel_stuck"
        await _pause(0.4, 0.9)
    chip = page.locator(AGENT_CHIP_PRESSED).first
    if action == "agent_panel_closed" and not await _visible(trigger) and not await _visible(chip):
        try:
            await chip.wait_for(state="visible", timeout=2500)
        except Exception:
            pass
    if await _visible(chip):
        await _pause(0.4, 1.0)
        try:
            await chip.click(timeout=4000)
            await trigger.wait_for(state="visible", timeout=6000)
            action = "agent_mode_off" if action == "none" else action + "+agent_mode_off"
        except Exception as exc:
            log.warning("flow.layout.agent_chip_failed error=%s", str(exc)[:160])
    if action != "none":
        log.warning("flow.layout.normalized action=%s classic=%s", action, await _visible(trigger))
    return action


async def prepare_editor(page: Any, *, at: str) -> None:
    """Checkpoint used when a Flow project editor has just been opened."""
    await wait_for_app(page)
    await install_persistent_overlay_guards(page)
    await dismiss_popups(page, at=at)
    await prefer_classic_composer(page)
    # Closing the panel can reveal pop-ups queued behind it.
    await dismiss_popups(page, at=at + ".after_layout")


def normalize_prompt_text(text: str | None) -> str:
    """Collapse whitespace and strip Unicode Cf zero-width format characters around mention chips."""
    visible = "".join(ch for ch in (text or "") if unicodedata.category(ch) != "Cf")
    return " ".join(visible.split())


async def read_composer_plain_text(composer: Any) -> str:
    """Read a ProseMirror prompt box's plain text while excluding attached @mention chips."""
    return await composer.evaluate(
        """el => {
            const clone = el.cloneNode(true);
            clone.querySelectorAll(
                '.mention-chip, flow-mention-chip, [data-mention], [contenteditable="false"], br.ProseMirror-trailingBreak'
            ).forEach(node => node.remove());
            clone.querySelectorAll('br').forEach(br => br.replaceWith('\\n'));
            const blocks = clone.querySelectorAll('p, div');
            if (blocks.length > 1) {
                blocks.forEach((b, idx) => {
                    if (idx + 1 < blocks.length) b.appendChild(document.createTextNode('\\n'));
                });
            }
            return clone.textContent || '';
        }"""
    )


async def _place_caret_at_end(composer: Any, page: Any) -> None:
    try:
        await composer.evaluate(
            """el => {
                el.focus();
                const r = document.createRange();
                r.selectNodeContents(el);
                r.collapse(false);
                const s = window.getSelection();
                if (s) {
                    s.removeAllRanges();
                    s.addRange(r);
                }
            }"""
        )
    except Exception:
        await page.keyboard.press(move_to_end_shortcut())


async def _clear_trailing_text_preserving_chips(composer: Any, page: Any) -> bool:
    """Delete any partial trailing text after the last @mention chip via Selection + Backspace."""
    try:
        selected = await composer.evaluate(
            """el => {
                el.focus();
                const chips = el.querySelectorAll(
                    '.mention-chip, flow-mention-chip, [data-mention], [contenteditable="false"]'
                );
                const s = window.getSelection();
                if (!s) return {ok: false, hasChips: chips.length > 0, collapsed: true};
                const r = document.createRange();
                if (chips.length > 0) {
                    r.setStartAfter(chips[chips.length - 1]);
                    r.setEnd(el, el.childNodes.length);
                } else {
                    r.selectNodeContents(el);
                }
                s.removeAllRanges();
                s.addRange(r);
                return {ok: true, hasChips: chips.length > 0, collapsed: s.isCollapsed};
            }"""
        )
    except Exception:
        return False
    if not isinstance(selected, dict) or not selected.get("ok"):
        return False
    if not selected.get("collapsed"):
        await page.keyboard.press("Backspace")
        await asyncio.sleep(0.15)
    if selected.get("hasChips"):
        await _place_caret_at_end(composer, page)
        await page.keyboard.insert_text(" ")
    return True


async def type_and_verify_composer_prompt(
    page: Any,
    composer: Any,
    prompt: str,
    *,
    preserve_chips: bool = False,
    humanize_insert: Callable[[Any, str], Awaitable[None]] | None = None,
    read_plain_fn: Callable[[Any], Awaitable[str]] = read_composer_plain_text,
) -> None:
    """Type *prompt*, read back the composer, and recover once if a late popup stole focus (#1958)."""
    chip_loc = page.locator(COMPOSER_CHIP_SELECTOR)
    try:
        before_chips = await chip_loc.count()
    except Exception:
        before_chips = 0
    keep_chips = preserve_chips or before_chips > 0
    before_text = await read_plain_fn(composer)
    expected = normalize_prompt_text((before_text or "") + prompt)

    await _place_caret_at_end(composer, page)
    if humanize_insert is not None:
        await humanize_insert(page, prompt)
    else:
        await page.keyboard.insert_text(prompt)

    after_text = await read_plain_fn(composer)
    if normalize_prompt_text(after_text) == expected:
        return

    log.warning(
        "flow.prompt.focus_stolen_recovering wanted_chars=%s got_chars=%s preserve_chips=%s",
        len(prompt),
        len(after_text or ""),
        keep_chips,
    )
    dismissed = await dismiss_popups(page, at="prompt_focus_stolen")
    await composer.click(timeout=5000)

    if not keep_chips and not (before_text or "").strip():
        await page.keyboard.press(select_all_shortcut())
        await page.keyboard.press("Backspace")
        await asyncio.sleep(0.15)
        expected = normalize_prompt_text(prompt)
    elif (after_text or "").startswith(before_text or "") and normalize_prompt_text(after_text) == normalize_prompt_text(before_text):
        # Zero characters landed in the composer because the popup held focus the whole time
        await _place_caret_at_end(composer, page)
    elif (after_text or "").startswith(before_text or ""):
        suffix = (after_text or "")[len(before_text or "") :]
        if not await _clear_trailing_text_preserving_chips(composer, page):
            await _place_caret_at_end(composer, page)
            for _ in range(len(suffix)):
                await page.keyboard.press("Backspace")
        cleaned_base = await read_plain_fn(composer)
        expected = normalize_prompt_text((cleaned_base or "") + prompt)
    else:
        if not await _clear_trailing_text_preserving_chips(composer, page):
            if keep_chips:
                raise RuntimeError("Flow composer text changed unexpectedly while references were attached; generation was not submitted")
            await page.keyboard.press(select_all_shortcut())
            await page.keyboard.press("Backspace")
        cleaned_base = await read_plain_fn(composer)
        expected = normalize_prompt_text((cleaned_base or "") + prompt)

    await _place_caret_at_end(composer, page)
    await page.keyboard.insert_text(prompt)
    final_text = await read_plain_fn(composer)
    try:
        final_chips = await chip_loc.count()
    except Exception:
        final_chips = before_chips
    if final_chips < before_chips:
        raise RuntimeError(
            f"Flow composer lost attached reference chip(s) during popup recovery ({final_chips} < {before_chips}); generation was not submitted"
        )
    if normalize_prompt_text(final_text) != expected:
        raise RuntimeError(
            "Flow composer did not accept the prompt verbatim after popup recovery; generation was not submitted"
        )
    log.warning(
        "flow.prompt.typing_recovered dismissed=%s chips=%s chars=%s",
        dismissed,
        final_chips,
        len(prompt),
    )

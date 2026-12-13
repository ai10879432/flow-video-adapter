"""Cross-platform Playwright keyboard shortcuts for Chromium on macOS and Windows/Linux.

On macOS (`darwin`), native Chromium (`ixBrowser.app`) binds Cocoa editing shortcuts:
- Select All in `contenteditable` (ProseMirror) / `<input>` is `Meta+a` (`Cmd+A`), whereas
  `Control+a` moves the caret to the start of the line without selecting text.
- Move caret to end of document in `contenteditable` is `Meta+ArrowDown` (`Cmd+Down`),
  whereas `Control+End` is a no-op on macOS.
"""
from __future__ import annotations

import sys


def select_all_shortcut(platform: str | None = None) -> str:
    """Return the platform-appropriate Select-All shortcut (`Meta+a` on macOS, `Control+a` elsewhere)."""
    plat = platform if platform is not None else sys.platform
    return "Meta+a" if plat == "darwin" else "Control+a"


def move_to_end_shortcut(platform: str | None = None) -> str:
    """Return the platform-appropriate Move-To-End shortcut (`Meta+ArrowDown` on macOS, `Control+End` elsewhere)."""
    plat = platform if platform is not None else sys.platform
    return "Meta+ArrowDown" if plat == "darwin" else "Control+End"

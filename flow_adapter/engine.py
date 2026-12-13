"""Select the CDP automation engine per profile: Playwright (default) or Patchright.

Patchright is a drop-in patched Playwright that avoids the ``Runtime.enable`` CDP
leak reCAPTCHA Enterprise can observe (gflow-cli ``GFLOW_CLI_BROWSER_ENGINE``).
Two compatibility shims are installed the first time it is used:

* Patchright raises its own ``Error``/``TimeoutError`` classes; gflow-cli and this
  adapter catch Playwright's.  Patchright's classes are re-based onto Playwright's
  so every existing ``except PlaywrightTimeoutError`` keeps working.
* The human-like click/hover/mouse patches are applied to Patchright's API
  classes as well.
"""
from __future__ import annotations

import logging
import threading
from typing import Any

from playwright.async_api import async_playwright as _playwright_factory

_LOCK = threading.Lock()
_PATCHRIGHT_READY = False


def _prepare_patchright() -> Any:
    global _PATCHRIGHT_READY
    from patchright.async_api import async_playwright as factory  # type: ignore[import-not-found]

    with _LOCK:
        if not _PATCHRIGHT_READY:
            import patchright._impl._errors as pr_errors  # type: ignore[import-not-found]
            import patchright._impl._helper as pr_helper  # type: ignore[import-not-found]
            import playwright._impl._errors as pw_errors

            # Errors that come back from the driver are built by _helper.parse_error.
            # Build them from hybrid classes that are BOTH Patchright's and
            # Playwright's, so `except playwright.TimeoutError` in gflow-cli still
            # catches a Patchright action timeout (re-basing is refused by CPython).
            hybrid_error = type("Error", (pr_errors.Error, pw_errors.Error), {"__module__": __name__})
            hybrid_timeout = type(
                "TimeoutError", (pr_errors.TimeoutError, pw_errors.TimeoutError), {"__module__": __name__}
            )
            hybrid_closed = type(
                "TargetClosedError", (pr_errors.TargetClosedError, pw_errors.TargetClosedError),
                {"__module__": __name__},
            )
            pr_helper.Error = hybrid_error
            pr_helper.TimeoutError = hybrid_timeout
            pr_helper.TargetClosedError = hybrid_closed
            from . import humanize
            import patchright.async_api as pr_api  # type: ignore[import-not-found]

            humanize.install_on(pr_api.Locator, pr_api.Mouse)
            from . import gflow_compat

            gflow_compat.patch_response_class(pr_api.Response)
            _PATCHRIGHT_READY = True
    return factory


def async_playwright_for(engine: str) -> Any:
    """Return an ``async_playwright()`` context manager for the requested engine."""
    if engine == "patchright":
        try:
            return _prepare_patchright()()
        except ImportError:
            logging.error("flow.engine.patchright_missing; falling back to playwright")
    return _playwright_factory()

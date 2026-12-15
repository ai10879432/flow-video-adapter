from __future__ import annotations

import asyncio
import base64
import binascii
import logging
import mimetypes
import os
import re
import secrets
import shutil
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlparse

os.environ.setdefault("GFLOW_CLI_TELEMETRY", "0")
os.environ.setdefault("GFLOW_CLI_UPDATE_CHECK", "0")

import requests
from playwright.async_api import async_playwright

_DEFAULT_ASYNC_PLAYWRIGHT = async_playwright

from gflow_cli.api.transports.ui_automation import UiAutomationTransport
from gflow_cli.api.video import Aspect, GenerateVideoRequest, Mode, VideoModel
from gflow_cli.errors import UiSelectorDriftError

from .config import Account, Config, flow_project_url, persist_account_project_id
from .cooldown import ProfileCooldown
from .recovery import RecoveryState
from .download_recovery import (
    CompletedVideoDownloadError,
    probe_or_recover_submitted_clip,
    recover_clip,
)
from .policy_errors import (
    FlowContentPolicyError,
    FlowModelQuotaReachedError,
    MinorsPolicyError,
    MINORS_POLICY_MESSAGE,
    has_minors_policy_error,
    has_model_daily_quota_error,
    image_quota_pool,
    unusual_activity_count,
)
from .policy_errors import ProminentPeoplePolicyError, PROMINENT_PEOPLE_POLICY_MESSAGE, has_prominent_people_policy_error
from .policy_errors import minors_policy_count, prominent_people_policy_count
from .pacing import PacingPolicy, ProfilePacing
from .recovery import MANUAL_REVIEW_AFTER
from .asset_cache import AssetCache
from .engine import async_playwright_for
from . import page_guard
from .gflow_compat import (
    KNOWN_NON_SUBMIT_RPCS,
    KNOWN_SUBMIT_RPCS,
    JobRunScope,
    _CAPTURE_RPC_FETCH_JS,
    UploadDiagnosticError,
    flow_authuser_scope,
    install as install_gflow_compat,
    job_run_scope,
)
from .gemini_video import (
    SUPPORTED_VIDEO_MODELS,
    decode_image_input,
    normalize_video_model,
    normalize_video_request,
    validate_video_duration,
)
from .ixbrowser import IXBrowserClient, IXBrowserError, create_browser_client
from .jobs import Job, JobStore
from .platform_keys import select_all_shortcut
from .quota import QuotaSnapshot, QuotaStore, fetch_migrated_credits
from .sub2api import Sub2APIClient
from .extension_backend import ExtensionBackend, ExtensionRateLimitError
from . import watermark_remover


_MAX_IMAGE_BYTES = 20 * 1024 * 1024
_NETWORK_FAILURE_COOLDOWN_S = 300.0
_UI_DRIFT_COOLDOWN_S = 60.0
_REBALANCE_MIN_WAIT_S = 45.0
_REBALANCE_MIN_GAIN_S = 25.0
_FLOW_GENERATION_RPCS = frozenset(
    {"YhhmEf", "eb1hJf", "MZZa6b", "nprQif", "jwpduf", "as29s", "maseQ"}
)
_QUOTA_MARKERS = (
    "quota", "credit", "credits", "not enough", "insufficient", "resource exhausted",
    "额度", "积分不足", "没有积分",
)
_NETWORK_ERROR_MARKERS = (
    "ERR_SOCKS_CONNECTION_FAILED",
    "ERR_PROXY_CONNECTION_FAILED",
    "ERR_TUNNEL_CONNECTION_FAILED",
    "ERR_CONNECTION_CLOSED",
    "ERR_CONNECTION_RESET",
    "ERR_CONNECTION_TIMED_OUT",
    "ERR_TIMED_OUT",
    "ERR_NAME_NOT_RESOLVED",
    "ERR_INTERNET_DISCONNECTED",
    "ERR_SSL_PROTOCOL_ERROR",
    "connect_over_cdp",
    "connect ETIMEDOUT",
    "connect ECONNREFUSED",
    "ECONNRESET",
    "EHOSTUNREACH",
)

_VIDEO_MODEL_ENUMS = {
    "omni-flash": VideoModel.OMNI_FLASH,
    "omni-1.2-flash": VideoModel.OMNI_1_2_FLASH,
}


install_gflow_compat()


class FlowAuthenticationRequiredError(RuntimeError):
    pass


class PersistentFlowTransport(UiAutomationTransport):
    async def _park_composer_page(self, page: Any, *, event: str) -> None:
        # The adapter reloads the project before every job and owns this
        # persistent IXBrowser tab. Parking it would strand the visible tab.
        return None


def _is_authentication_url(url: str) -> bool:
    return "accounts.google.com" in url or "/signin" in url


def is_quota_error(exc: BaseException) -> bool:
    text = f"{type(exc).__name__}: {exc}".lower()
    return any(marker in text for marker in _QUOTA_MARKERS)


def is_unusual_activity_error(exc: BaseException) -> bool:
    """Flow's submit-time bot rejection is scoped to one browser profile."""
    return unusual_activity_count(str(exc)) > 0


def _is_pre_send_ui_or_guard_error(exc: BaseException) -> bool:
    if isinstance(exc, UiSelectorDriftError):
        return True
    from gflow_cli.api.transports import migrated_composer

    marker = getattr(migrated_composer, "ABORTED_BEFORE_SEND", "")
    if marker and (
        getattr(exc, "remediation_hint", None) == marker or marker in str(exc)
    ):
        return True
    return False


def classify_error(exc: BaseException) -> str:
    if isinstance(exc, MinorsPolicyError) or has_minors_policy_error(str(exc)):
        return "minors_policy"
    if isinstance(exc, ProminentPeoplePolicyError) or has_prominent_people_policy_error(str(exc)):
        return "prominent_people_policy"
    if isinstance(exc, FlowContentPolicyError):
        return "content_policy"
    if is_unusual_activity_error(exc):
        return "unusual_activity"
    if isinstance(exc, FlowModelQuotaReachedError) or has_model_daily_quota_error(str(exc)):
        return "model_quota_reached"
    if (getattr(exc, "status", None) == 403 or getattr(exc, "status_code", None) == 403
            or re.search(r"(?:http(?:_status)?[ :=]*|status[ :=]+)403\b", str(exc), re.I)):
        return "http_403"
    if is_unsent_submit_timeout(exc):
        return "network_error"
    if not is_ambiguous_submit_timeout(exc) and (
        isinstance(exc, IXBrowserError)
        or any(marker in str(exc) for marker in _NETWORK_ERROR_MARKERS)
    ):
        return "network_error"
    if isinstance(exc, UploadDiagnosticError):
        return "upload_error"
    if not is_ambiguous_submit_timeout(exc) and _is_pre_send_ui_or_guard_error(exc):
        return "ui_drift"
    if isinstance(exc, ExtensionRateLimitError):
        return "rate_limit"
    if is_quota_error(exc):
        return "quota_exhausted"
    if isinstance(exc, FlowAuthenticationRequiredError):
        return "authentication"
    return "generation_error"


def _unusual_activity_count(text: str) -> int:
    return unusual_activity_count(text)


async def _watch_flow_rejection(page: Any, baseline_count: int) -> None:
    """Surface explicit Flow UI rejections even when its status RPC is missed."""
    while not page.is_closed():
        try:
            text = await page.locator("body").inner_text(timeout=3000)
        except Exception:
            text = ""
        if _unusual_activity_count(text) > baseline_count:
            raise RuntimeError(
                "Flow rejected this browser with We noticed some unusual activity"
            )
        await page.wait_for_timeout(3000)


def _attach_flow_rpc_diagnostics(
    page: Any, *, job_id: str, profile_id: int
) -> Callable[[], None]:
    """Log protocol metadata for generation, upload, and status RPCs only."""
    from gflow_cli.api.transports import migrated_composer

    request_times: dict[int, float] = {}
    request_rpcs: dict[int, str] = {}

    def rpc_from_request(request: Any, url: str) -> str | None:
        if "batchexecute" not in url:
            return None
        values = parse_qs(urlparse(url).query).get("rpcids", [])
        rpcid = values[0] if values else None
        if rpcid is None and request is not None:
            rpcid = migrated_composer.body_rpcid(migrated_composer.request_body(request))
        return rpcid if rpcid in _FLOW_GENERATION_RPCS else None

    def on_request(request: Any) -> None:
        rpcid = rpc_from_request(request, str(getattr(request, "url", "")))
        if rpcid is None:
            return
        request_times[id(request)] = time.monotonic()
        request_rpcs[id(request)] = rpcid
        logging.info(
            "flow.rpc.request job_id=%s profile_id=%s rpc=%s",
            job_id,
            profile_id,
            rpcid,
        )

    def on_response(response: Any) -> None:
        request = getattr(response, "request", None)
        rpcid = request_rpcs.pop(id(request), None) or rpc_from_request(
            request, str(getattr(response, "url", ""))
        )
        if rpcid is None:
            return
        started = request_times.pop(id(request), None)
        elapsed_ms = int((time.monotonic() - started) * 1000) if started else None
        logging.info(
            "flow.rpc.response job_id=%s profile_id=%s rpc=%s http_status=%s "
            "elapsed_ms=%s",
            job_id,
            profile_id,
            rpcid,
            response.status,
            elapsed_ms,
        )

    page.on("request", on_request)
    page.on("response", on_response)

    def detach() -> None:
        page.remove_listener("request", on_request)
        page.remove_listener("response", on_response)

    return detach


_SUBMIT_TIMEOUT_SEEN_RE = re.compile(
    r"no ([A-Za-z0-9/]+) (?:reply|request[^\n]*?) within \d+(?:\.\d+)?s of clicking submit"
    r".*?\(rpcs seen:\s*([^)]+)\)",
    re.IGNORECASE,
)


def is_ambiguous_submit_timeout(exc: BaseException) -> bool:
    """A click may have spent credits even though its reply was not observed."""
    msg = str(exc)
    return (
        "no YhhmEf/eb1hJf/MZZa6b/nprQif reply" in msg
        or "no submit request ever left the page" in msg
        or "submit reply arrived but its body was unreadable" in msg
    )


def is_unsent_submit_timeout(exc: BaseException) -> bool:
    """Return True iff a submit timeout provably transmitted zero generation submit RPCs.

    Flow clears the composer box immediately on clicking ``arrow_forward`` (sending
    ``WuwhI``) *before* ``grecaptcha.enterprise.execute()`` completes and *before*
    ``YhhmEf``/``eb1hJf``/``MZZa6b``/``nprQif`` leaves Chromium. When the wire
    observer recorded only known non-submit read/telemetry RPCs (e.g.
    ``rpcs seen: HTrJv, WuwhI, nzlxg`` or ``rpcs seen: none``), Flow's generation
    backend never received a submit request and 0 credits were spent.
    """
    if bool(getattr(exc, "submit_request_never_sent", False)):
        return True
    msg = str(exc)
    if "no submit request ever left the page" in msg:
        return True
    if "submit reply arrived but its body was unreadable" in msg:
        return False
    match = _SUBMIT_TIMEOUT_SEEN_RE.search(msg)
    if not match:
        return False
    expected = {tok.strip() for tok in match.group(1).split("/") if tok.strip()}
    seen = {
        tok.strip()
        for tok in match.group(2).split(",")
        if tok.strip() and tok.strip().lower() != "none"
    }
    if seen & (expected | KNOWN_SUBMIT_RPCS):
        return False
    # Fail-closed: treat any unrecognized RPC id as potentially billed so a
    # future Flow submit RPC rename never triggers an automatic resubmit.
    return seen.issubset(KNOWN_NON_SUBMIT_RPCS)


async def _composer_retains_unsent_prompt(page: Any, prompt: str) -> bool:
    """Return True iff the Flow composer still holds this job's unsent prompt draft.

    Flow clears the contenteditable composer only when its submit RPC succeeds
    and creates a workflow. When ``submit_and_observe`` has already polled
    status/listing for 120s without seeing a matching workflow AND the exact
    prompt prefix is still sitting in the composer box, the submit request was
    dropped on the network/proxy before Flow accepted it (0 credits spent).
    """
    from .gflow_compat import _plain_composer_text

    norm_prompt = re.sub(r"\s+", " ", (prompt or "")).strip()
    if len(norm_prompt) < 8:
        return False
    probe = norm_prompt[: min(48, len(norm_prompt))]
    try:
        composer = page.locator("[contenteditable='true']").first
        if not await composer.count():
            return False
        raw = await _plain_composer_text(composer)
    except Exception:
        return False
    norm_comp = re.sub(r"\s+", " ", (raw or "")).strip()
    if not norm_comp or probe not in norm_comp:
        return False
    # Clean up the unsent draft so it never leaks into a later run on this tab.
    try:
        await composer.click(timeout=3000)
        await page.keyboard.press(select_all_shortcut())
        await page.keyboard.press("Backspace")
    except Exception:
        pass
    return True


def _decode_image(value: Any, target: Path) -> Path:
    return decode_image_input(value, target)


class FlowWorker:
    def __init__(self, config: Config, store: JobStore) -> None:
        self.config = config
        self.store = store
        browser_api_url = (
            (config.hubstudio_api or config.ixbrowser_api)
            if config.browser_provider == "hubstudio"
            else config.ixbrowser_api
        )
        self.ix = create_browser_client(
            browser_api_url,
            provider=config.browser_provider,
            hubstudio_app_id=config.hubstudio_app_id,
            hubstudio_private_key=config.hubstudio_private_key or config.hubstudio_app_secret,
            hubstudio_api_key=config.hubstudio_api_key,
            hubstudio_headless=config.hubstudio_headless,
            hubstudio_cdp_hide=config.hubstudio_cdp_hide,
        )
        self.sub2api = Sub2APIClient()
        self.quota = QuotaStore(self.store.root / "quota.json")
        self._locks = {a.profile_id: threading.Lock() for a in config.accounts}
        self._model_quota_lock = threading.Lock()
        self._model_quota_cooldowns: dict[tuple[int, str], float] = {}
        self._cooldown = ProfileCooldown(
            store.root / "profile-cooldowns.json", config.profile_cooldown_seconds, config.profile_cooldown_max_seconds
        )
        self.recovery = RecoveryState(store.root, tiers=config.rejection_cooldown_tiers)
        self._cluster_db = None
        self._coordinator = None
        if config.cluster_database_url:
            from .cluster_store import ClusterAssetCache, ClusterCoordinator, ClusterDB, ClusterPacing

            self._cluster_db = ClusterDB(config.cluster_database_url)
            self._cluster_db.ensure_schema()
            self._coordinator = ClusterCoordinator(
                self._cluster_db, node_id=config.node_id, host=config.host, port=config.port
            )
            self.asset_cache: AssetCache = ClusterAssetCache(
                store.root / "asset-cache.json", db=self._cluster_db
            )
            self.pacing: ProfilePacing = ClusterPacing(
                store.root / "profile-pacing.json",
                db=self._cluster_db,
                node_id=config.node_id,
                profile_projects={a.profile_id: a.project_id for a in config.accounts},
                policy=PacingPolicy(
                    hourly_limit=config.pacing_hourly_limit,
                    daily_limit=config.pacing_daily_limit,
                    warmup_hourly_limit=config.warmup_hourly_limit,
                    warmup_successes=config.warmup_successes,
                    warmup_min_days=config.warmup_min_days,
                ),
                jobs_dir=store.jobs_dir,
            )
            try:
                self._coordinator.heartbeat(accounts_count=len(config.accounts))
            except Exception:
                logging.warning("flow.cluster.initial_heartbeat_failed node=%s", config.node_id)
        else:
            self.asset_cache = AssetCache(store.root / "asset-cache.json")
            self.pacing = ProfilePacing(
                store.root / "profile-pacing.json",
                PacingPolicy(
                    hourly_limit=config.pacing_hourly_limit,
                    daily_limit=config.pacing_daily_limit,
                    warmup_hourly_limit=config.warmup_hourly_limit,
                    warmup_successes=config.warmup_successes,
                    warmup_min_days=config.warmup_min_days,
                ),
                jobs_dir=store.jobs_dir,
            )
        self._blocked_profiles: set[int] = set()
        self._blocked_lock = threading.Lock()
        self._remote_schedulable: dict[int, bool] = {}
        self._hub_switches: dict[int, bool] = {}
        self._hub_switches_at = 0.0
        self._project_conflicts: dict[int, str] = {}
        self._scheduler_sync_at = 0.0
        self._scheduler_sync_lock = threading.Lock()
        self._quota_refresher_started = False
        self._universal_cursor = 0
        self._universal_select_lock = threading.Lock()
        self._dispatch_lock = threading.RLock()
        self._remote_control_lock = threading.Lock()
        self._download_threads: set[str] = set()
        self._download_threads_lock = threading.Lock()

    def sync_schedulable_states(self, *, force: bool = False) -> None:
        now = time.monotonic()
        if not force and now - self._scheduler_sync_at < 30:
            return
        with self._scheduler_sync_lock:
            now = time.monotonic()
            if not force and now - self._scheduler_sync_at < 30:
                return
            states: dict[int, bool] = {}
            conflicts: dict[int, str] = {}
            use_hub_push = bool(self._hub_switches) or bool(self.config.cluster_secret)
            for account in self.config.accounts:
                if account.sub2api_account_id is None:
                    enabled = account.schedulable
                elif use_hub_push:
                    enabled = bool(self._hub_switches.get(account.profile_id, account.schedulable))
                else:
                    try:
                        enabled = self.sub2api.get_schedulable(account.sub2api_account_id)
                    except Exception:
                        # Sub2API is authoritative. If its switch cannot be read,
                        # fail closed so a locally stale setting never opens a
                        # window that an administrator disabled.
                        enabled = False
                if self._coordinator is not None and account.project_id:
                    try:
                        conflict_owner = self._coordinator.claim_project(
                            account.profile_id, account.project_id, schedulable=enabled
                        )
                        if conflict_owner:
                            conflicts[account.profile_id] = conflict_owner
                            enabled = False
                            logging.error(
                                "flow.cluster.project_conflict node=%s profile_id=%s project_id=%s owner=%s",
                                self.config.node_id,
                                account.profile_id,
                                account.project_id,
                                conflict_owner,
                            )
                    except Exception:
                        logging.warning(
                            "flow.cluster.claim_project_failed profile_id=%s", account.profile_id
                        )
                states[account.profile_id] = enabled
            with self._blocked_lock:
                self._project_conflicts = conflicts
                self._remote_schedulable = states
                # A profile is quarantined locally after Flow reports an
                # unusual-activity rejection.  The administrator can test
                # the profile manually and re-enable it in Sub2API; once the
                # authoritative switch is back on, allow it to rejoin the
                # scheduler.  Profiles still disabled remotely remain blocked.
                self._blocked_profiles.intersection_update(
                    {profile_id for profile_id, enabled in states.items() if not enabled}
                )
            self._scheduler_sync_at = now

    def apply_hub_switches(self, switches: dict[int, bool]) -> None:
        """Apply Sub2API switch states pushed from Flow Cloud Hub."""
        parsed = {int(k): bool(v) for k, v in switches.items()}
        for pid, enabled in parsed.items():
            review = self.recovery.review_state(pid)
            if not review.get("required"):
                continue
            if not enabled:
                self.recovery.acknowledge_review_disabled(pid)
            elif review.get("acknowledged_disabled"):
                self.recovery.clear_review(pid, source="hub_admin_reenabled")
        with self._scheduler_sync_lock:
            self._hub_switches = parsed
            self._hub_switches_at = time.monotonic()
            self._scheduler_sync_at = 0.0
        self.sync_schedulable_states(force=True)

    def node_snapshot(self) -> dict[str, Any]:
        """Return live node capacity, per-profile wait scores, quotas, and switch requests."""
        self.sync_schedulable_states()
        if self._coordinator is not None:
            try:
                self._coordinator.heartbeat(accounts_count=len(self.config.accounts))
            except Exception:
                pass
        profiles_out: list[dict[str, Any]] = []
        for account in self.config.accounts:
            lock = self._locks.get(account.profile_id)
            busy = bool(lock is not None and lock.locked())
            pending_cnt = self.store.pending_count(account.profile_id)
            cd_rem = round(self._cooldown.remaining(account.profile_id), 2)
            sched = self.is_schedulable(account)
            score = round(self.dispatch_score(account), 2) if sched else None
            q_snap = self.quota.get(account.profile_id)
            rec_item = dict(self.recovery.items.get(str(account.profile_id), {}))
            with self._blocked_lock:
                remote_sw = self._remote_schedulable.get(account.profile_id, account.schedulable)
                conflict = self._project_conflicts.get(account.profile_id)
            if self._coordinator is not None:
                try:
                    self._coordinator.sync_profile(
                        profile_id=account.profile_id,
                        name=account.name,
                        project_id=account.project_id,
                        schedulable=sched,
                        cooldown_until=time.time() + cd_rem if cd_rem > 0 else 0.0,
                        quota_snapshot=q_snap,
                        recovery_item=rec_item,
                    )
                except Exception:
                    pass
            profiles_out.append(
                {
                    "profile_id": account.profile_id,
                    "name": account.name,
                    "sub2api_account_id": account.sub2api_account_id,
                    "project_id": account.project_id,
                    "schedulable": sched,
                    "remote_schedulable": remote_sw,
                    "busy": busy,
                    "pending_jobs": pending_cnt,
                    "cooldown_remaining_s": cd_rem,
                    "dispatch_score_s": score,
                    "in_warmup": self.pacing.in_warmup(account.profile_id),
                    "in_probation": self.recovery.in_probation(account.profile_id),
                    "blocked": self.recovery.blocked(account.profile_id)
                    or (account.profile_id in self._blocked_profiles),
                    "review_required": bool((rec_item.get("review") or {}).get("required")),
                    "rejection_count": self.recovery.rejection_count(account.profile_id),
                    "project_conflict": conflict,
                    "quota": (
                        {
                            "total": q_snap.total,
                            "remaining": q_snap.remaining,
                            "used": q_snap.used,
                            "usage_percent": q_snap.usage_percent,
                            "available": q_snap.available,
                            "source": q_snap.source,
                            "updated_at": q_snap.updated_at,
                        }
                        if q_snap is not None
                        else None
                    ),
                }
            )
        eligible_scores = [
            p["dispatch_score_s"]
            for p in profiles_out
            if p["schedulable"] and p["project_id"] and p["dispatch_score_s"] is not None
        ]
        return {
            "node_id": self.config.node_id,
            "status": "ok",
            "timestamp": time.time(),
            "accounts_total": len(profiles_out),
            "accounts_schedulable": len(eligible_scores),
            "best_wait_s": min(eligible_scores) if eligible_scores else None,
            "profiles": profiles_out,
        }

    def is_schedulable(self, account: Account) -> bool:
        snapshot = self.quota.get(account.profile_id)
        if snapshot is not None and not snapshot.available:
            return False
        return self.can_probe_quota(account)

    def can_probe_quota(self, account: Account) -> bool:
        """A manually re-enabled low-credit account may verify its new balance."""
        self.sync_schedulable_states()
        with self._blocked_lock:
            remote = self._remote_schedulable.get(account.profile_id, False)
            return remote and account.profile_id not in self._blocked_profiles and not self.recovery.blocked(account.profile_id)

    def _halt_for_quota(self, account: Account, snapshot: QuotaSnapshot, reason: str) -> None:
        self.recovery.set_quota_control(account.profile_id, {
            "phase": "pending_disable", "remaining": snapshot.remaining,
            "reason": reason, "detected_at": time.time(),
        })
        with self._blocked_lock:
            self._remote_schedulable[account.profile_id] = False
        self.recovery.event("quota_schedule_hold", account.profile_id,
                            remaining=snapshot.remaining, reason=reason)
        try:
            self._sync_quota_disable(account)
        except Exception:
            logging.exception("flow.quota_schedule_sync_failed profile_id=%s", account.profile_id)
            self.recovery.event("quota_schedule_sync_failed", account.profile_id)
        # Moving the queue must not depend on the availability of the admin API.
        self._redistribute_queued(account)

    def _sync_quota_disable(self, account: Account) -> None:
        with self._remote_control_lock:
            control = self.recovery.quota_control(account.profile_id)
            if control.get("phase") != "pending_disable":
                return
            previous = self.recovery.remote_control(account.profile_id)
            if previous.get("reason") != "quota_below_minimum":
                self.recovery.set_remote_control(account.profile_id, {
                    "phase": "manual_hold", "reason": "quota_below_minimum",
                    "previous_control": previous,
                })
            # This also prevents a prior unusual-activity cooldown from
            # automatically reopening an account now known to lack credits.
            if account.sub2api_account_id is not None and not self.config.cluster_secret:
                self.sub2api.set_schedulable(account.sub2api_account_id, False)
                if self.sub2api.get_schedulable(account.sub2api_account_id):
                    raise RuntimeError("Sub2API did not confirm quota scheduling disabled")
            control["phase"] = "disabled"
            self.recovery.set_quota_control(account.profile_id, control)
            with self._blocked_lock:
                self._remote_schedulable[account.profile_id] = False
            self.recovery.event("quota_schedule_disabled", account.profile_id,
                                remaining=control["remaining"], reason=control["reason"])

    def _sync_quota_state(self, account: Account) -> None:
        snapshot = self.quota.get(account.profile_id)
        control = self.recovery.quota_control(account.profile_id)
        if snapshot is None:
            return
        if snapshot.available:
            if control:
                self.recovery.set_quota_control(account.profile_id, {})
                self.recovery.event("quota_balance_recovered", account.profile_id,
                                    remaining=snapshot.remaining)
            return  # Never enable a scheduling switch automatically.
        if not control:
            self._halt_for_quota(account, snapshot, "cached_balance_below_minimum")
        elif control.get("phase") == "pending_disable":
            self._sync_quota_disable(account)

    def _playwright(self, account: Account) -> Any:
        """async_playwright() for this profile's engine (Playwright or Patchright)."""
        if async_playwright is not _DEFAULT_ASYNC_PLAYWRIGHT:
            return async_playwright()
        engine = self.config.engine_for(account.profile_id)
        if engine == "playwright":
            return async_playwright()
        return async_playwright_for(engine)

    def submission_wait(self, account: Account) -> float:
        """Seconds before this profile may submit its next job (gap + caps)."""
        probation = self.recovery.in_probation(account.profile_id)
        return max(
            self._cooldown.remaining(account.profile_id),
            self.pacing.wait_seconds(account.profile_id, probation=probation),
        )

    def dispatch_score(self, account: Account, *, exclude_job: str | None = None) -> float:
        """Estimated wait before a NEW job on this profile could be submitted."""
        queued = self.store.pending_count(account.profile_id, exclude=exclude_job)
        probation = self.recovery.in_probation(account.profile_id)
        active_lock = self._locks.get(account.profile_id)
        busy_floor = 60.0 if (active_lock is not None and active_lock.locked()) else 0.0
        gap = max(self._cooldown.remaining(account.profile_id), busy_floor) + queued * self.config.profile_cooldown_max_seconds
        return max(gap, self.pacing.wait_seconds(account.profile_id, probation=probation, extra_queued=queued))

    def best_account(self, preferred: Account | None = None, *, exclude: set[int] | frozenset[int] = frozenset(),
                     exclude_job: str | None = None, record: bool = True) -> Account | None:
        """Least-loaded eligible profile; ties broken by Least Recently Used (LRU)."""
        candidates = [
            account for account in self.config.accounts
            if (account.project_id or account is preferred)
            and account.profile_id not in exclude and self.is_schedulable(account)
        ]
        if not candidates:
            return None
        scores = {a.profile_id: self.dispatch_score(a, exclude_job=exclude_job) for a in candidates}
        best = min(scores.values())
        if preferred is not None and preferred.profile_id in scores and scores[preferred.profile_id] <= best + 1:
            if record:
                self.pacing.record_dispatch(preferred.profile_id)
            return preferred
        ties = [a for a in candidates if scores[a.profile_id] <= best + 1]
        with self._universal_select_lock:
            ties.sort(key=lambda a: (self.pacing.last_activity_at(a.profile_id), a.profile_id))
            account = ties[0]
            if record:
                self.pacing.record_dispatch(account.profile_id)
            self._universal_cursor += 1
            return account

    def resolve_account(self, bound: Account) -> Account | None:
        self.sync_schedulable_states()
        return self.best_account(bound)

    def resolve_submission_account(self, bound: Account) -> Account | None:
        """Resolve the profile for a new job after Sub2API account routing.

        Sub2API forwards its selected account's private adapter key, not the
        original client key (for example, ``universal``). When enabled, those
        keys authorize the Flow pool and must not pin every asynchronous job to
        the one Sub2API account chosen for its short-lived submission request.
        """
        if self.config.round_robin_bound_accounts and self.is_schedulable(bound):
            return self.resolve_universal_account()
        return self.resolve_account(bound)

    def is_universal_key(self, token: str) -> bool:
        if not token:
            return False
        env_key = os.getenv("FLOW_ADAPTER_API_KEY", "").strip()
        if env_key and secrets.compare_digest(env_key, token):
            return True
        for configured_key in self.config.universal_keys:
            if configured_key and secrets.compare_digest(configured_key, token):
                return True
        if self.config.cluster_secret:
            return False
        try:
            universal = self.sub2api.key_by_name("universal")
            return bool(universal and secrets.compare_digest(universal, token))
        except Exception:
            return False

    def resolve_universal_account(self) -> Account | None:
        """Round-robin the administrator key across usable Flow profiles."""
        self.sync_schedulable_states()
        return self.best_account(None)

    def block_profile(self, account: Account) -> None:
        with self._blocked_lock:
            self._blocked_profiles.add(account.profile_id)

    def start_quota_refresher(self) -> None:
        """Refresh Flow balances in the background at a deliberately low rate."""
        if self._quota_refresher_started:
            return
        self._quota_refresher_started = True
        threading.Thread(target=self._recovery_log_loop, daemon=True, name="flow-recovery-log").start()
        threading.Thread(
            target=self._quota_refresh_loop,
            daemon=True,
            name="flow-quota-refresh",
        ).start()

    def _recovery_log_loop(self) -> None:
        while True:
            for account in self.config.accounts:
                try:
                    self._sync_quota_state(account)
                    self._sync_remote_cooldown(account)
                except Exception:
                    logging.exception("flow.recovery.log_failed profile_id=%s", account.profile_id)
            self._start_pending_downloads()
            time.sleep(30)

    def _start_pending_downloads(self) -> None:
        accounts = {a.profile_id: a for a in self.config.accounts}
        for job in self.store.recoverable_downloads():
            account = accounts.get(job.profile_id)
            if account is None or job.next_download_at > time.time() or not self.is_schedulable(account):
                continue
            with self._download_threads_lock:
                if job.id in self._download_threads:
                    continue
                self._download_threads.add(job.id)
            threading.Thread(target=self._recover_download_thread, args=(job, account),
                             daemon=True, name="download-" + job.id).start()

    def _recover_download_thread(self, job: Job, account: Account) -> None:
        try:
            with self._locks[account.profile_id]:
                if job.status != "download_pending" or not self.is_schedulable(account):
                    return
                job.status = "download_recovering"
                job.download_attempts += 1
                self.store.save(job)
                try:
                    source = asyncio.run(self._recover_download(job, account))
                    destination = self.store.videos_dir / (job.id + ".mp4")
                    self._publish_video(Path(source), destination, job_id=job.id, profile_id=account.profile_id)
                    job.video_path = str(destination.resolve())
                    job.status = "done"
                    job.progress = 100
                    job.error = job.error_category = job.error_stage = None
                    self.recovery.event("download_recovered", account.profile_id, job_id=job.id,
                                        attempts=job.download_attempts)
                except Exception as exc:
                    job.error = type(exc).__name__ + ": " + str(exc)
                    job.download_errors.append({"timestamp": time.time(), "error": job.error})
                    job.error_category = "download_error"
                    job.error_stage = "downloading"
                    job.status = "download_failed" if job.download_attempts >= 3 else "download_pending"
                    job.progress = 100 if job.status == "download_failed" else 90
                    job.next_download_at = time.time() + (60 if job.download_attempts == 1 else 180)
                    self.recovery.event("download_recovery_failed", account.profile_id, job_id=job.id,
                                        attempts=job.download_attempts, status=job.status)
                self.store.save(job)
        finally:
            with self._download_threads_lock:
                self._download_threads.discard(job.id)

    def _publish_video(
        self, source: Path, destination: Path, *, job_id: str, profile_id: int
    ) -> tuple[float, bool]:
        t0 = time.monotonic()
        source_path = Path(source)
        destination.parent.mkdir(parents=True, exist_ok=True)
        if watermark_remover.enabled(self.config.remove_watermark):
            try:
                wm_res = watermark_remover.remove_visible_watermark(source_path, destination)
                elapsed_s = max(0.0, time.monotonic() - t0)
                if wm_res.removed:
                    logging.info(
                        "flow.watermark.removed job_id=%s profile_id=%s ncc=%.4f pos=%s,%s size=%s frames=%s elapsed_ms=%s",
                        job_id,
                        profile_id,
                        wm_res.score,
                        wm_res.x0,
                        wm_res.y0,
                        wm_res.size,
                        wm_res.frames,
                        wm_res.elapsed_ms,
                    )
                    return elapsed_s, True
                logging.info(
                    "flow.watermark.clean job_id=%s profile_id=%s ncc=%.4f elapsed_ms=%s",
                    job_id,
                    profile_id,
                    wm_res.score,
                    wm_res.elapsed_ms,
                )
                return elapsed_s, False
            except Exception as exc:
                logging.warning(
                    "flow.watermark.failed job_id=%s profile_id=%s error_type=%s error=%s",
                    job_id,
                    profile_id,
                    type(exc).__name__,
                    str(exc)[:200],
                )
        if source_path.resolve() != destination.resolve():
            shutil.copy2(source_path, destination)
        return max(0.0, time.monotonic() - t0), False

    async def _recover_download(self, job: Job, account: Account) -> Path:
        endpoint = await asyncio.to_thread(self.ix.open, account.profile_id)
        async with self._playwright(account) as pw:
            browser = await pw.chromium.connect_over_cdp("http://" + endpoint.debugging_address)
            return await recover_clip(
                browser.contexts[0],
                job.flow_project_id,
                job.flow_media_id,
                self.store.videos_dir,
                authuser=account.authuser,
            )

    def _sync_remote_cooldown(self, account: Account) -> None:
        """Mirror cooldowns while retaining ownership of automatic disables."""
        if self.config.cluster_secret:
            return
        with self._remote_control_lock:
            review = self.recovery.review_state(account.profile_id)
            if review.get("required") and account.sub2api_account_id is not None:
                remote = self.sub2api.get_schedule_state(account.sub2api_account_id)
                if remote["schedulable"] and remote["revision"] != review.get("revision"):
                    # An administrator re-enabled the account after reviewing it.
                    self.recovery.clear_review(account.profile_id, observed_revision=remote["revision"])
                    self.recovery.set_remote_control(account.profile_id, {})
                    self._scheduler_sync_at = 0.0
                elif remote["schedulable"]:
                    # The earlier disable did not stick: keep the switch off.
                    self.sub2api.set_schedulable(account.sub2api_account_id, False)
                    confirmed = self.sub2api.get_schedule_state(account.sub2api_account_id)
                    self.recovery.set_review(account.profile_id, confirmed["revision"])
                return
            blocked = self.recovery.blocked(account.profile_id)
            control = self.recovery.remote_control(account.profile_id)
            if account.sub2api_account_id is None or (not blocked and not control):
                return
            remote = self.sub2api.get_schedule_state(account.sub2api_account_id)
            if control.get("phase") in {"manual_hold", "review_required"}:
                if not blocked and remote["schedulable"]:
                    self.recovery.set_remote_control(account.profile_id, {})
                    self.recovery.event("remote_schedule_hold_resolved", account.profile_id)
                return
            if blocked:
                if not remote["schedulable"]:
                    if control.get("phase") == "disabled" and remote["revision"] != control.get("revision"):
                        self.recovery.set_remote_control(account.profile_id, {"phase": "manual_hold", "reason": "schedule_switch_changed", "previous_control": control})
                        self.recovery.event("remote_schedule_manual_change", account.profile_id)
                    elif control.get("phase") == "disabling":
                        # A crash/timeout after POST leaves ownership uncertain.
                        # Keep disabled rather than later enabling a manual pause.
                        self.recovery.set_remote_control(account.profile_id, {"phase": "review_required", "reason": "disable_ownership_uncertain", "previous_control": control})
                        self.recovery.event("remote_schedule_ownership_uncertain", account.profile_id)
                    return  # Never claim an account already disabled manually.
                self.recovery.set_remote_control(account.profile_id, {"phase": "disabling"})
                self.sub2api.set_schedulable(account.sub2api_account_id, False)
                confirmed = self.sub2api.get_schedule_state(account.sub2api_account_id)
                if confirmed["schedulable"]:
                    raise RuntimeError("Sub2API did not confirm scheduling disabled")
                if isinstance(remote["revision"], int) and confirmed["revision"] != remote["revision"] + 1:
                    self.recovery.set_remote_control(account.profile_id, {"phase": "review_required", "reason": "concurrent_schedule_write"})
                    self.recovery.event("remote_schedule_ownership_uncertain", account.profile_id)
                    return
                self.recovery.set_remote_control(account.profile_id,
                                                 {"phase": "disabled", "revision": confirmed["revision"]})
                with self._blocked_lock:
                    self._remote_schedulable[account.profile_id] = False
                self.recovery.event("remote_schedule_disabled", account.profile_id,
                                    sub2api_account_id=account.sub2api_account_id)
            elif control:
                if (control.get("phase") == "disabled" and not remote["schedulable"]
                        and remote["revision"] is not None
                        and remote["revision"] == control.get("revision")):
                    self.sub2api.set_schedulable(account.sub2api_account_id, True)
                    self.recovery.event("remote_schedule_restored", account.profile_id,
                                        sub2api_account_id=account.sub2api_account_id)
                    self._scheduler_sync_at = 0.0
                    self.recovery.set_remote_control(account.profile_id, {})
                elif remote["schedulable"]:
                    self.recovery.set_remote_control(account.profile_id, {})
                else:
                    self.recovery.event("remote_schedule_restore_skipped", account.profile_id,
                                        reason="ownership_unverified_or_switch_changed")
                    self.recovery.set_remote_control(account.profile_id, {
                        "phase": "review_required", "reason": "ownership_unverified_or_switch_changed",
                        "previous_control": control, "observed_revision": remote["revision"],
                    })

    def _quota_refresh_loop(self) -> None:
        # Let the HTTP service and IXBrowser settle after a machine/service
        # restart. Each probe opens one short-lived Flow tab and submits nothing.
        time.sleep(60)
        while True:
            for account in self.config.accounts:
                if not account.project_id or not self.can_probe_quota(account):
                    continue
                lock = self._locks[account.profile_id]
                if not lock.acquire(timeout=1):
                    continue
                try:
                    asyncio.run(self._refresh_quota(account))
                except Exception:
                    # Quota display is best effort and must never affect video
                    # scheduling. The next hourly cycle will retry.
                    pass
                finally:
                    lock.release()
                # Stagger browser work so all Flow accounts are not touched at
                # once, which is friendlier to both IXBrowser and Flow.
                time.sleep(15)
            time.sleep(self.config.quota_refresh_interval_seconds)

    def start(self, job: Job, account: Account) -> None:
        thread = threading.Thread(target=self._run_thread, args=(job, account), daemon=True, name=job.id)
        thread.start()

    def record_model_pool_exhausted(
        self, profile_id: int, pool: str, *, cooldown_s: float = 1800.0
    ) -> None:
        """Temporarily cool down one per-model daily quota pool on a profile without touching Veo credits."""
        until = time.time() + max(60.0, float(cooldown_s))
        with self._model_quota_lock:
            self._model_quota_cooldowns[(int(profile_id), str(pool))] = until
        logging.warning(
            "flow.model_quota.pool_cooled profile_id=%s pool=%s cooldown_s=%.0f",
            profile_id,
            pool,
            cooldown_s,
        )

    def is_model_pool_available(self, profile_id: int, pool: str) -> bool:
        now = time.time()
        with self._model_quota_lock:
            key = (int(profile_id), str(pool))
            until = self._model_quota_cooldowns.get(key)
            if until is None:
                return True
            if now >= until:
                self._model_quota_cooldowns.pop(key, None)
                return True
            return False

    def check_session(self, account: Account) -> bool:
        with self._locks[account.profile_id]:
            return asyncio.run(self._check_session(account))

    def refresh_quota(self, account: Account) -> QuotaSnapshot:
        with self._locks[account.profile_id]:
            try:
                return asyncio.run(self._refresh_quota(account))
            except Exception:
                cached = self.quota.get(account.profile_id)
                if cached is not None:
                    return cached
                raise

    async def _refresh_quota(self, account: Account) -> QuotaSnapshot:
        if (not account.project_id or not self.can_probe_quota(account)
                or not self.recovery.claim_quota_probe(account.profile_id)):
            cached = self.quota.get(account.profile_id)
            if cached is not None:
                return cached
            return self.quota.update(account.profile_id, account.quota_total, account.quota_total, "initial")
        endpoint = await asyncio.to_thread(self.ix.open, account.profile_id)
        pw = await self._playwright(account).start()
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
            if not browser.contexts:
                raise RuntimeError("IXBrowser has no browser context")
            remaining = await fetch_migrated_credits(
                browser.contexts[0], account.project_id, authuser=account.authuser
            )
            snapshot = self.quota.update(account.profile_id, account.quota_total, remaining, "flow_balance")
            if not snapshot.available:
                await asyncio.to_thread(self._halt_for_quota, account, snapshot, "balance_below_minimum")
            else:
                self._sync_quota_state(account)
            if account.sub2api_account_id and not self.config.cluster_secret:
                await asyncio.to_thread(
                    self.sub2api.set_quota,
                    account.sub2api_account_id,
                    snapshot.total,
                    snapshot.used,
                )
            return snapshot
        finally:
            await pw.stop()

    async def _check_session(self, account: Account) -> bool:
        endpoint = await asyncio.to_thread(self.ix.open, account.profile_id)
        pw = await self._playwright(account).start()
        page = None
        owns_page = False
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
            if not browser.contexts:
                return False
            context = browser.contexts[0]
            open_pages = [
                item
                for item in context.pages
                if not (callable(getattr(item, "is_closed", None)) and item.is_closed())
            ]
            page = next(
                (item for item in open_pages if "flow.google.com" in str(getattr(item, "url", "") or "")),
                None,
            )
            if page is None:
                if any(_is_authentication_url(str(getattr(item, "url", "") or "")) for item in open_pages):
                    return False
                page = await context.new_page()
                owns_page = True
                target_url = (
                    account.project_url()
                    if account.project_id
                    else account.home_url()
                )
                await page.goto(target_url, wait_until="domcontentloaded", timeout=45_000)
            for _ in range(10):
                current_url = str(getattr(page, "url", "") or "")
                if _is_authentication_url(current_url) or "/about" in current_url:
                    return False
                probe = await page.evaluate(
                    """() => {
                        if (location.hostname !== 'flow.google.com') return false;
                        if (location.pathname.startsWith('/about') || location.pathname.startsWith('/signin')) {
                            return false;
                        }
                        const wiz = window.WIZ_global_data || {};
                        if (typeof wiz.SNlM0e === 'string' && wiz.SNlM0e.length > 0) {
                            return true;
                        }
                        return Boolean(
                            document.querySelector(
                                '.header-user-button, .settings-trigger-button, flow-agent-panel, [contenteditable="true"]'
                            )
                        );
                    }"""
                )
                if probe:
                    return True
                if not owns_page:
                    break
                await page.wait_for_timeout(1000)
            return False
        finally:
            if owns_page and page is not None:
                try:
                    await page.close()
                except Exception:
                    pass
            await pw.stop()

    def _run_thread(self, job: Job, account: Account) -> None:
        lock = self._locks[account.profile_id]
        while not lock.acquire(timeout=5.0):
            # While queued behind an active browser, jump to another eligible
            # profile if one finishes and cools down much sooner.
            if job.profile_id != account.profile_id or job.status != "pending":
                return
            if not self.is_schedulable(account):
                self._redistribute_queued(account)
                return
            estimated_wait = self.dispatch_score(account, exclude_job=job.id)
            if self._rebalance_waiting_job(job, account, estimated_wait):
                return
        try:
            # An old queued thread can wake after this job moved to another
            # browser. Only its new owner is allowed to run or finish it.
            if job.profile_id != account.profile_id or job.status != "pending":
                return
            if not self.is_schedulable(account):
                self._redistribute_queued(account)
                return
            asyncio.run(self._run(job, account))
        finally:
            lock.release()

    def _redistribute_queued(self, account: Account) -> None:
        with self._dispatch_lock:
            candidates = [
                target for target in self.config.accounts
                if target.profile_id != account.profile_id and target.project_id
                and self.is_schedulable(target)
                and (self.quota.get(target.profile_id) is None
                     or self.quota.get(target.profile_id).available)
            ]
            if not candidates:
                quota = self.quota.get(account.profile_id)
                category = "quota_exhausted" if quota is not None and not quota.available else "profile_cooldown"
                reason = ("queued task cancelled after insufficient credits; no submission attempted"
                          if category == "quota_exhausted" else
                          "queued task cancelled after profile rejection; no submission attempted")
                cancelled = self.store.cancel_queued(account.profile_id, category=category, reason=reason)
                self.recovery.event("queued_tasks_no_available_browser", account.profile_id,
                                    job_ids=cancelled, category=category)
                return
            moved = self.store.redistribute_pending(
                account.profile_id, [target.profile_id for target in candidates]
            )
            targets = {target.profile_id: target for target in candidates}
            for queued in moved:
                self.recovery.event("queued_task_reassigned", account.profile_id,
                                    job_id=queued.id, target_profile_id=queued.profile_id)
                self.start(queued, targets[queued.profile_id])

    def _rebalance_waiting_job(self, job: Job, account: Account, remaining: float) -> bool:
        """Hand a job stuck behind this profile's caps to a profile free much sooner."""
        if remaining < _REBALANCE_MIN_WAIT_S:
            return False
        with self._dispatch_lock:
            if job.status != "pending" or job.profile_id != account.profile_id:
                return False
            target = self.best_account(None, exclude={account.profile_id}, exclude_job=job.id, record=False)
            if target is None or self.dispatch_score(target, exclude_job=job.id) > remaining - _REBALANCE_MIN_GAIN_S:
                return False
            if not self.store.move_pending(job, target.profile_id):
                return False
            self.pacing.record_dispatch(target.profile_id)
        self.recovery.event("queued_task_rebalanced", account.profile_id, job_id=job.id,
                            target_profile_id=target.profile_id, wait_avoided_s=int(remaining))
        self.start(job, target)
        return True

    async def _wait_profile_cooldown(self, job: Job, account: Account) -> bool:
        with self._dispatch_lock:
            if job.status != "pending" or job.profile_id != account.profile_id:
                return False
            remaining = self.submission_wait(account)
            if remaining > 0:
                job.progress = 0
                self.store.save(job)
        if remaining > 0:
            logging.info(
                "flow.profile.cooldown job_id=%s profile_id=%s remaining_s=%.1f",
                job.id, account.profile_id, remaining,
            )
        checked_at = 0.0
        while remaining > 0:
            if job.status == "failed" or job.profile_id != account.profile_id:
                return False
            if not self.is_schedulable(account):
                self._redistribute_queued(account)
                return False
            if time.monotonic() - checked_at >= 5:
                checked_at = time.monotonic()
                if self._rebalance_waiting_job(job, account, remaining):
                    return False
            await asyncio.sleep(min(1.0, remaining))
            remaining = self.submission_wait(account)
        return job.status != "failed" and job.profile_id == account.profile_id

    def _reassignment_target(self, job: Job, account: Account, *, max_reassignments: int = 1) -> Account | None:
        """Another eligible profile for a refused, never-generated, never-charged job."""
        if not self.config.reassign_rejected_once:
            return None
        prior = list(job.error_details.get("reassignments", []))
        legacy_from = job.request.get("_reassigned_from")
        prior_count = max(len(prior), 1 if legacy_from is not None else 0)
        if (job.flow_media_id or job.generation_completed or job.submitted.is_set()
                or prior_count >= max_reassignments):
            return None
        tried = {int(item["from_profile_id"]) for item in prior if "from_profile_id" in item} | {account.profile_id}
        if legacy_from is not None:
            tried.add(int(legacy_from))
        return self.best_account(None, exclude=tried, exclude_job=job.id)

    def _reassign_rejected_job(
        self,
        job: Job,
        account: Account,
        target: Account,
        exc: BaseException,
        *,
        reason: str = "unusual_activity",
    ) -> None:
        with self._dispatch_lock:
            job.request["_reassigned_from"] = account.profile_id
            job.error_details.setdefault("reassignments", []).append({
                "from_profile_id": account.profile_id, "to_profile_id": target.profile_id,
                "reason": reason, "error": str(exc)[:300], "timestamp": time.time(),
            })
            job.status = "pending"
            job.progress = 0
            job.error = None
            job.error_category = None
            job.error_stage = None
            job.flow_project_id = None
            job.profile_id = target.profile_id
            self.store.save(job)
        self.recovery.event("rejected_job_reassigned", account.profile_id, job_id=job.id,
                            target_profile_id=target.profile_id, reason=reason)

    async def _handle_rejection(self, account: Account, job: Job, category: str, *, stage: str | None) -> None:
        """Cool the profile down, mirror the switch, move its queue, escalate repeats."""
        count = self.recovery.reject(account.profile_id, job_id=job.id, category=category, stage=stage,
                                     backend=account.backend, engine=self.config.engine_for(account.profile_id))
        try:
            await asyncio.to_thread(self._sync_remote_cooldown, account)
        except Exception:
            logging.exception("flow.remote_schedule_sync_failed profile_id=%s", account.profile_id)
            self.recovery.event("remote_schedule_sync_failed", account.profile_id)
        if count >= MANUAL_REVIEW_AFTER:
            revision = None
            if account.sub2api_account_id is not None and not self.config.cluster_secret:
                try:
                    revision = (await asyncio.to_thread(
                        self.sub2api.get_schedule_state, account.sub2api_account_id))["revision"]
                except Exception:
                    logging.exception("flow.review_revision_unavailable profile_id=%s", account.profile_id)
            self.recovery.set_review(account.profile_id, revision)
            logging.warning("flow.profile.manual_review_required profile_id=%s rejections=%s",
                            account.profile_id, count)
        self._redistribute_queued(account)

    async def _create_request_project(self, page: Any, job: Job) -> str:
        from gflow_cli.api.transports.migrated_composer import create_project
        from gflow_cli.api.transports._common import extract_project_id

        await page.add_init_script(_CAPTURE_RPC_FETCH_JS)
        from .gflow_compat import main_world_evaluate
        await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)
        try:
            project = await create_project(page, "")
            project_id = str(getattr(project, "project_id", "") or "")
        except Exception:
            # Flow can navigate into the new project even when CDP loses the
            # create RPC response body. Recover that committed project instead
            # of creating another one on retry.
            project_id = extract_project_id(str(getattr(page, "url", "") or "")) or ""
            if not project_id:
                raise
            logging.warning(
                "flow.project.create_reply_recovered job_id=%s profile_id=%s project_id=%s",
                job.id,
                job.profile_id,
                project_id,
            )
        if not project_id:
            raise RuntimeError("gflow-cli created a Flow project without returning its ID")
        job.flow_project_id = project_id
        self.store.save(job)
        logging.info(
            "flow.project.created job_id=%s profile_id=%s project_id=%s",
            job.id,
            job.profile_id,
            project_id,
        )
        return project_id

    @staticmethod
    async def _ensure_flow_editor(page: Any, project_url: str, *, timeout_s: float) -> None:
        from gflow_cli.api.transports.migrated_composer import MigratedComposer
        from gflow_cli.api.transports._common import extract_project_id

        project_id = extract_project_id(project_url)
        if not project_id:
            raise RuntimeError("Flow editor requires a project URL")
        m_user = re.search(r"/u/(\d+)/", project_url)
        u_idx = int(m_user.group(1)) if m_user else None
        with flow_authuser_scope(u_idx):
            await MigratedComposer().ensure_editor(page, project_id, timeout_s=timeout_s)

    async def _recover_missing_project(self, page: Any, account: Account | None) -> str | None:
        """Select an existing project on flow.google.com or create one when a project_id returns 404."""
        from gflow_cli.api.transports import migrated_composer
        from gflow_cli.api.transports._common import extract_project_id
        from . import page_guard
        from .gflow_compat import main_world_evaluate

        home_url = account.home_url() if account is not None else "https://flow.google.com/"
        await page.goto(home_url, wait_until="domcontentloaded", timeout=45_000)
        await page.wait_for_timeout(3000)
        await page_guard.dismiss_popups(page, at="recover_missing_project")
        new_id: str | None = extract_project_id(str(page.url))
        if not new_id:
            link = page.locator('a[href*="/project/"]').first
            if await link.count():
                href = await link.get_attribute("href")
                match = re.search(r"/project/([0-9a-f-]{36})", href or "", re.IGNORECASE)
                if match:
                    new_id = match.group(1)
        if not new_id:
            try:
                html = await page.content()
                candidates = [
                    m.lower()
                    for m in re.findall(r"/project/([0-9a-f-]{36})", html or "", re.IGNORECASE)
                ]
                old_id = (account.project_id or "").lower() if account is not None else ""
                for candidate in candidates:
                    if candidate != old_id:
                        new_id = candidate
                        break
                if not new_id and candidates:
                    new_id = candidates[0]
            except Exception:
                pass
        if not new_id:
            await page.add_init_script(_CAPTURE_RPC_FETCH_JS)
            await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)
            try:
                created = await migrated_composer.create_project(page, "", timeout_s=30.0)
                new_id = str(getattr(created, "project_id", "") or "")
            except Exception:
                await page.wait_for_timeout(2500)
                new_id = extract_project_id(str(page.url))
        if new_id and account is not None:
            with self._dispatch_lock:
                self.config, _ = self.config.with_account_project_id(account.profile_id, new_id)
            try:
                persist_account_project_id(account.profile_id, new_id)
            except Exception:
                logging.exception("flow.project.persist_failed profile_id=%s project_id=%s", account.profile_id, new_id)
            logging.warning(
                "flow.project.recovered_from_404 profile_id=%s old_project_id=%s new_project_id=%s",
                account.profile_id,
                account.project_id,
                new_id,
            )
        return new_id

    async def _open_project_editor(
        self, context: Any, page: Any, project_url: str, *, account: Account | None = None
    ) -> Any:
        """Recover transient Flow /about redirects or stale 404 project IDs before starting a job."""
        last_url = str(page.url)
        last_state = ""
        if "/404" in last_url or "reason=project" in last_url:
            try:
                recovered_id = await self._recover_missing_project(page, account)
                if recovered_id:
                    project_url = flow_project_url(
                        recovered_id, account.authuser if account is not None else None
                    )
            except Exception:
                pass
        started_on_project = last_url.split("?")[0].rstrip("/") == project_url.rstrip("/")
        for attempt in range(3):
            try:
                if not (attempt == 0 and started_on_project):
                    await page.goto(project_url, wait_until="domcontentloaded", timeout=45_000)
                await FlowWorker._ensure_flow_editor(page, project_url, timeout_s=60)
                return page
            except Exception:
                last_url = str(page.url)
                last_state = (
                    f"settings={await page.locator('.settings-trigger-button').count()}, "
                    f"composer={await page.locator('[contenteditable=true]').count()}, "
                    f"attempt={attempt + 1}"
                )
                if _is_authentication_url(last_url):
                    raise FlowAuthenticationRequiredError(
                        f"Flow account requires Google sign-in ({last_url})"
                    )
                if "/404" in last_url or "reason=project" in last_url:
                    recovered_id = await self._recover_missing_project(page, account)
                    if recovered_id:
                        project_url = flow_project_url(
                            recovered_id, account.authuser if account is not None else None
                        )
                        continue
                if "/about" not in last_url:
                    await page.wait_for_timeout(1000)
                    continue

                # The marketing page keeps the product name untranslated. Its
                # first Google Flow action re-enters the authenticated app.
                entry = page.locator("button").filter(has_text="Google Flow").first
                if await entry.count() and await entry.is_visible():
                    existing_pages = set(context.pages)
                    await entry.click(timeout=5000)
                    await page.wait_for_timeout(5000)
                    opened = [candidate for candidate in context.pages if candidate not in existing_pages]
                    if opened:
                        page = opened[-1]
                    last_url = str(page.url)
                    if _is_authentication_url(last_url):
                        raise FlowAuthenticationRequiredError(
                            f"Flow account requires Google sign-in ({last_url})"
                        )
        if "/about" in last_url or _is_authentication_url(last_url):
            raise FlowAuthenticationRequiredError(
                f"Flow account could not enter the authenticated editor after 3 attempts ({last_url})"
            )
        raise RuntimeError(
            f"Flow project editor did not become ready after 3 attempts ({last_url}; {last_state})"
        )

    async def _keep_single_flow_page(
        self,
        context: Any,
        page: Any,
        project_url: str,
        *,
        editor_verified: bool = False,
    ) -> Any:
        if page.is_closed():
            page = await context.new_page()
            editor_verified = False
        if page.url.split("?")[0].rstrip("/") != project_url.rstrip("/"):
            await page.goto(project_url, wait_until="domcontentloaded", timeout=45_000)
            editor_verified = False
        if not editor_verified:
            await FlowWorker._ensure_flow_editor(page, project_url, timeout_s=30)
        for other in list(context.pages):
            if other is page:
                continue
            if other.url == "about:blank" or "flow.google.com" in other.url or "labs.google" in other.url:
                await other.close()
        return page

    @staticmethod
    def _build_timings(
        *,
        created_mono: float,
        browser_start_mono: float | None,
        open_done_mono: float | None = None,
        decode_done_mono: float | None,
        editor_ready_mono: float | None,
        submitted_mono: float | None,
        run_scope: JobRunScope | None,
        watermark_s: float | None,
        watermark_removed: bool | None,
        images_total: int,
    ) -> dict[str, Any]:
        now = time.monotonic()
        timings: dict[str, Any] = {}
        if browser_start_mono is not None:
            timings["queue_wait_s"] = round(max(0.0, browser_start_mono - created_mono), 2)
        if browser_start_mono is not None and open_done_mono is not None:
            timings["ix_open_s"] = round(max(0.0, open_done_mono - browser_start_mono), 2)
        if open_done_mono is not None and decode_done_mono is not None:
            timings["input_decode_s"] = round(max(0.0, decode_done_mono - open_done_mono), 2)
        if decode_done_mono is not None and editor_ready_mono is not None:
            timings["browser_ready_s"] = round(max(0.0, editor_ready_mono - decode_done_mono), 2)
        if run_scope is not None:
            timings["settings_s"] = round(run_scope.settings_s, 2)
            timings["upload_s"] = round(run_scope.upload_s, 2)
            timings["attach_s"] = round(run_scope.attach_s, 2)
            timings["prompt_s"] = round(run_scope.prompt_s, 2)
            timings["images_total"] = int(images_total)
            timings["images_uploaded"] = int(run_scope.images_uploaded)
            timings["images_cached"] = int(run_scope.images_cached)
        if submitted_mono is not None:
            timings["pre_submit_total_s"] = round(max(0.0, submitted_mono - created_mono), 2)
            if editor_ready_mono is not None:
                timings["composer_to_submit_s"] = round(max(0.0, submitted_mono - editor_ready_mono), 2)
        if (
            submitted_mono is not None
            and run_scope is not None
            and run_scope.cloud_done_mono is not None
        ):
            timings["cloud_generate_s"] = round(
                max(0.0, run_scope.cloud_done_mono - submitted_mono), 2
            )
            timings["url_grace_s"] = round(run_scope.url_grace_s, 2)
        if run_scope is not None and run_scope.download_s > 0:
            timings["download_s"] = round(run_scope.download_s, 2)
        if run_scope is not None and run_scope.cloud_cached:
            timings["cloud_direct_ingest"] = True
            dl_ms = run_scope.cloud_ingest_meta.get("download_ms")
            if dl_ms is not None:
                timings["cloud_download_ms"] = int(dl_ms)
            raw_b = run_scope.cloud_ingest_meta.get("raw_bytes") or run_scope.cloud_ingest_meta.get("bytes")
            if raw_b is not None:
                timings["cloud_raw_bytes"] = int(raw_b)
        if watermark_s is not None:
            timings["watermark_s"] = round(watermark_s, 2)
        if watermark_removed is not None:
            timings["watermark_removed"] = bool(watermark_removed)
        timings["total_s"] = round(max(0.0, now - created_mono), 2)
        return timings

    def _ingest_signed_url_to_cloud_hub(
        self,
        job: Job,
        account: Account,
        signed_url: str,
        expected_bytes: int | None,
    ) -> dict[str, Any]:
        hub_url = self.config.cloud_hub_url.rstrip("/")
        if not hub_url or not self.config.cluster_secret:
            raise RuntimeError("cloud_hub_url or cluster_secret is not configured")
        payload: dict[str, Any] = {
            "job_id": job.id,
            "node_id": self.config.node_id,
            "profile_id": account.profile_id,
            "signed_url": signed_url,
            "expected_bytes": expected_bytes,
            "remove_watermark": bool(self.config.remove_watermark),
        }
        headers = {
            "X-Cluster-Secret": self.config.cluster_secret,
            "Content-Type": "application/json",
        }
        custom_post = getattr(self, "_cloud_ingest_post", None)
        if callable(custom_post):
            return custom_post(f"{hub_url}/v1/cluster/cache/ingest", payload, headers)

        sess = requests.Session()
        sess.trust_env = False
        try:
            resp = sess.post(
                f"{hub_url}/v1/cluster/cache/ingest",
                json=payload,
                headers=headers,
                timeout=(6.0, 75.0),
            )
            if resp.status_code >= 400:
                raise RuntimeError(f"Cloud Hub ingest HTTP {resp.status_code}: {resp.text[:240]}")
            data = resp.json()
            if not isinstance(data, dict):
                raise RuntimeError("Cloud Hub ingest returned non-object JSON")
            return data
        finally:
            sess.close()

    async def _run(self, job: Job, account: Account) -> None:
        transport: UiAutomationTransport | None = None
        submitted_at: float | None = None
        request_project_id: str | None = None
        browser_work_started = False
        created_mono = getattr(job, "_created_mono", None) or time.monotonic()
        browser_start_mono: float | None = None
        open_done_mono: float | None = None
        decode_done_mono: float | None = None
        editor_ready_mono: float | None = None
        run_scope: JobRunScope | None = None
        watermark_s: float | None = None
        watermark_removed: bool | None = None
        images_total = 0
        confirmed_unsent_submit = False
        try:
            if not await self._wait_profile_cooldown(job, account):
                return
            with self._dispatch_lock:
                if job.profile_id != account.profile_id or job.status != "pending":
                    return
                if not self.is_schedulable(account):
                    self._redistribute_queued(account)
                    return
                job.status = "running"
                job.progress = 5
                self.store.save(job)
            # A project URL is required for the authenticated Flow editor. Do
            # not open an IXBrowser profile and let the CLI operate on its
            # default about:blank page when provisioning is incomplete.
            if not account.project_id:
                raise RuntimeError(
                    f"Flow profile {account.profile_id} has no configured project_id; refusing to submit from about:blank"
                )
            self._cooldown.record(account.profile_id)
            self.pacing.record_attempt(account.profile_id)
            self.recovery.event("generation_started", account.profile_id, job_id=job.id, backend=account.backend,
                                engine=self.config.engine_for(account.profile_id),
                                probation=self.recovery.in_probation(account.profile_id),
                                warmup=self.pacing.in_warmup(account.profile_id))
            browser_work_started = True
            browser_start_mono = time.monotonic()
            endpoint = await asyncio.to_thread(self.ix.open, account.profile_id)
            open_done_mono = time.monotonic()
            job_dir = self.store.inputs_dir / job.id
            job_dir.mkdir(parents=True, exist_ok=True)
            normalized_req = normalize_video_request(job.request)
            mode_str = normalized_req["mode"]
            start_frame_path: Path | None = None
            end_frame_path: Path | None = None
            refs: list[Path] = []
            if mode_str == "i2v":
                mode = Mode.I2V
                start_frame_path = await asyncio.to_thread(
                    decode_image_input,
                    normalized_req["image"],
                    job_dir / f"{job.id}-start",
                    field_name="image",
                    allow_ref_wrapper=False,
                )
                if normalized_req.get("lastFrame") is not None:
                    end_frame_path = await asyncio.to_thread(
                        decode_image_input,
                        normalized_req["lastFrame"],
                        job_dir / f"{job.id}-end",
                        field_name="lastFrame",
                        allow_ref_wrapper=False,
                    )
                images_total = 1 + (1 if end_frame_path is not None else 0)
            elif mode_str == "r2v":
                mode = Mode.R2V
                refs = [
                    await asyncio.to_thread(
                        decode_image_input,
                        item,
                        job_dir / f"{job.id}-ref-{index}",
                        field_name=f"referenceImages[{index - 1}]",
                        allow_ref_wrapper=True,
                    )
                    for index, item in enumerate(normalized_req.get("reference_images") or (), 1)
                ]
                images_total = len(refs)
            else:
                mode = Mode.T2V
            decode_done_mono = time.monotonic()
            aspect = Aspect.from_cli(normalized_req["aspect_ratio"])
            model_name = normalized_req["model"]
            video_model = _VIDEO_MODEL_ENUMS[model_name]
            validated_duration = normalized_req.get("duration")
            duration = validated_duration if validated_duration is not None else 8
            request = GenerateVideoRequest(
                prompt=normalized_req["prompt"],
                mode=mode,
                aspect=aspect,
                model=video_model,
                duration=duration,
                count=1,
                start_image=start_frame_path,
                end_image=end_frame_path,
                reference_images=tuple(refs),
                resolution=normalized_req.get("resolution"),
            )
            pw = await self._playwright(account).start()
            page = None
            context = None
            project_url = None
            baseline_text = ""
            try:
                browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
                if not browser.contexts:
                    raise RuntimeError("IXBrowser has no browser context")
                context = browser.contexts[0]
                use_extension = account.backend == "extension" or self.config.backend == "extension"
                if use_extension:
                    backend = ExtensionBackend(
                        extension_id=self.config.extension_id,
                        downloads_root=self.config.plugin_download_root,
                        timeout_s=float(self.config.poll_timeout_seconds),
                    )
                    job.request["_extension_reference_paths"] = [str(path) for path in refs]
                    job.status = "configuring"
                    job.progress = 10
                    self.store.save(job)
                    extension_page, download_dir = await backend.prepare(
                        context, job.request, job.id
                    )
                    job.status = "submitting"
                    job.progress = 15
                    self.store.save(job)
                    await backend.submit(extension_page, job_id=job.id)
                    job.submitted.set()
                    job.status = "generating"
                    job.progress = 20
                    self.store.save(job)
                    try:
                        source = await backend.wait(extension_page, download_dir, job_id=job.id)
                        job.status = "downloading"
                        job.progress = 90
                        self.store.save(job)
                        destination = self.store.videos_dir / f"{job.id}{source.suffix or '.mp4'}"
                        await backend.download(source, destination, job_id=job.id)
                        await asyncio.to_thread(
                            self._publish_video,
                            destination,
                            destination,
                            job_id=job.id,
                            profile_id=account.profile_id,
                        )
                        job.video_path = str(destination.resolve())
                        job.status = "done"
                        job.progress = 100
                        self.store.save(job)
                        return
                    finally:
                        await backend.detach(job.id)
                page = next((p for p in context.pages if "labs.google" in p.url or "flow.google" in p.url), None)
                if page is None:
                    page = next((p for p in context.pages if p.url == "about:blank"), None)
                if page is None:
                    page = await context.new_page()
                if account.project_id:
                    landing_url = account.project_url()
                    # IXBrowser pages are persistent. A failed upload can leave
                    # a modal/backdrop open and poison the next job. Start from
                    # the configured authenticated project, then create a new
                    # project for this request before any upload or submission.
                    page = await self._open_project_editor(context, page, landing_url, account=account)
                    account = next((a for a in self.config.accounts if a.profile_id == account.profile_id), account)
                    landing_url = account.project_url()
                    page = await self._keep_single_flow_page(
                        context, page, landing_url, editor_verified=True
                    )
                    if self.config.reuse_project:
                        # Generate in the profile's standing project: creating a
                        # project per request is a bot-like signal (gflow-cli
                        # DEBUGGING "WAF cadence"). Media is bound by its id.
                        request_project_id = account.project_id
                        job.flow_project_id = request_project_id
                        self.store.save(job)
                        project_url = landing_url
                    else:
                        request_project_id = await self._create_request_project(page, job)
                        project_url = account.project_url(request_project_id)
                        page = await self._keep_single_flow_page(context, page, project_url)
                cookie_banner = page.locator("#glue-cookie-notification-bar-1")
                try:
                    if await cookie_banner.count() and await cookie_banner.is_visible():
                        buttons = cookie_banner.locator("button")
                        if await buttons.count():
                            await buttons.last.click(force=True, timeout=5000)
                            try:
                                await cookie_banner.wait_for(state="hidden", timeout=5000)
                            except Exception:
                                pass
                except Exception:
                    pass
                await page.keyboard.press("Escape")
                await page.wait_for_timeout(150)
                transport = PersistentFlowTransport()
                await transport.setup(Path("."), page=page)
                editor_ready_mono = time.monotonic()

                cloud_ingest_cb = None
                if (
                    self.config.cloud_direct_download
                    and self.config.cloud_hub_url
                    and self.config.cluster_secret
                    and bool((job.request or {}).get("_cluster_dispatched"))
                ):
                    cloud_ingest_cb = lambda s_url, exp_b: self._ingest_signed_url_to_cloud_hub(
                        job, account, s_url, exp_b
                    )

                run_scope = JobRunScope(
                    job_id=job.id,
                    profile_id=account.profile_id,
                    project_id=request_project_id or account.project_id or "",
                    authuser=account.authuser,
                    asset_cache=self.asset_cache if self.config.reuse_project else None,
                    request=request,
                    prompt=normalized_req["prompt"],
                    cloud_ingest_fn=cloud_ingest_cb,
                )

                async def on_started(started: Any) -> None:
                    nonlocal submitted_at
                    submitted_at = time.monotonic()
                    if run_scope is not None:
                        run_scope.submitted_mono = submitted_at
                    job.status = "generating"
                    job.flow_media_id = str(getattr(started, "media_id", ""))
                    job.progress = 15
                    job.timings = self._build_timings(
                        created_mono=created_mono,
                        browser_start_mono=browser_start_mono,
                        open_done_mono=open_done_mono,
                        decode_done_mono=decode_done_mono,
                        editor_ready_mono=editor_ready_mono,
                        submitted_mono=submitted_at,
                        run_scope=run_scope,
                        watermark_s=None,
                        watermark_removed=None,
                        images_total=images_total,
                    )
                    self.store.save(job)
                    job.submitted.set()
                    logging.info(
                        "flow.generation.started job_id=%s profile_id=%s media_id=%s "
                        "workflow_id=%s pre_submit_s=%.2f",
                        job.id,
                        account.profile_id,
                        job.flow_media_id,
                        getattr(started, "workflow_id", None),
                        job.timings.get("pre_submit_total_s", 0.0),
                    )

                try:
                    baseline_text = await page.locator("body").inner_text(timeout=3000)
                except Exception:
                    baseline_text = ""
                baseline_rejections = _unusual_activity_count(baseline_text)
                result = None
                for submit_attempt in range(2):
                    detach_rpc_diagnostics = _attach_flow_rpc_diagnostics(
                        page, job_id=job.id, profile_id=account.profile_id
                    )
                    try:
                        with job_run_scope(run_scope):
                            generation = asyncio.create_task(
                                transport.generate_video(
                                    request=request,
                                    project_id=request_project_id,
                                    out_dir=self.store.videos_dir,
                                    poll_timeout_s=float(self.config.poll_timeout_seconds),
                                    download=True,
                                    on_started=on_started,
                                )
                            )
                            rejection_watch = asyncio.create_task(
                                _watch_flow_rejection(page, baseline_rejections)
                            )
                            try:
                                done, _ = await asyncio.wait(
                                    {generation, rejection_watch},
                                    return_when=asyncio.FIRST_COMPLETED,
                                )
                                if rejection_watch in done:
                                    await rejection_watch
                                result = await generation
                                break
                            finally:
                                detach_rpc_diagnostics()
                                for task in (generation, rejection_watch):
                                    if not task.done():
                                        task.cancel()
                                await asyncio.gather(
                                    generation, rejection_watch, return_exceptions=True
                                )
                    except Exception as attempt_exc:
                        can_reload_retry = (
                            submit_attempt == 0
                            and is_unsent_submit_timeout(attempt_exc)
                            and submitted_at is None
                            and not job.flow_media_id
                            and not job.generation_completed
                            and not job.submitted.is_set()
                        )
                        if not can_reload_retry:
                            raise
                        reload_url = (
                            account.project_url(request_project_id)
                            if request_project_id
                            else (project_url or str(getattr(page, "url", "") or ""))
                        )
                        logging.warning(
                            "flow.submit.reloading_after_unsent_click job_id=%s profile_id=%s url=%s err=%s",
                            job.id,
                            account.profile_id,
                            reload_url,
                            str(attempt_exc)[:240],
                        )
                        try:
                            if reload_url and callable(getattr(page, "goto", None)):
                                await page.goto(
                                    reload_url,
                                    wait_until="domcontentloaded",
                                    timeout=45_000,
                                )
                            await page_guard.prepare_editor(
                                page, at="reload_after_unsent_submit"
                            )
                            try:
                                baseline_text = await page.locator("body").inner_text(
                                    timeout=3000
                                )
                            except Exception:
                                baseline_text = ""
                            baseline_rejections = _unusual_activity_count(baseline_text)
                        except Exception as reload_exc:
                            logging.warning(
                                "flow.submit.reload_failed job_id=%s profile_id=%s err=%s",
                                job.id,
                                account.profile_id,
                                str(reload_exc)[:200],
                            )
                            raise attempt_exc from reload_exc
                assert result is not None
                status = result.status
                if not status.succeeded or (result.local_path is None and not run_scope.cloud_cached):
                    detail = status.error_message or "; ".join(status.failure_reasons) or "Flow generation failed"
                    raise RuntimeError(str(detail))
                if run_scope.cloud_cached:
                    job.video_path = None
                    job.cloud_cached = True
                    watermark_s = None
                    watermark_removed = None
                else:
                    source = Path(result.local_path)
                    destination = self.store.videos_dir / f"{job.id}{source.suffix or '.mp4'}"
                    watermark_s, watermark_removed = await asyncio.to_thread(
                        self._publish_video,
                        source,
                        destination,
                        job_id=job.id,
                        profile_id=account.profile_id,
                    )
                    job.video_path = str(destination.resolve())
                job.generation_completed = True
                job.status = "done"
                job.progress = 100
                job.timings = self._build_timings(
                    created_mono=created_mono,
                    browser_start_mono=browser_start_mono,
                    open_done_mono=open_done_mono,
                    decode_done_mono=decode_done_mono,
                    editor_ready_mono=editor_ready_mono,
                    submitted_mono=submitted_at,
                    run_scope=run_scope,
                    watermark_s=watermark_s,
                    watermark_removed=watermark_removed,
                    images_total=images_total,
                )
                self.store.save(job)
                logging.info(
                    "flow.job.timings job_id=%s profile_id=%s status=done timings=%s",
                    job.id,
                    account.profile_id,
                    job.timings,
                )
                self.pacing.record_success(account.profile_id)
                self.recovery.success(account.profile_id)
            except Exception as exc:
                # A4 (#1509/#1698): If the video was ALREADY accepted by Flow (`job.flow_media_id`
                # set), never discard the billed clip on a lost status reply, poll timeout, or
                # unexpected collection failure without probing `/edit/<media_id>` first!
                active_proj = request_project_id or job.flow_project_id
                definitive_backend_fail = (
                    "Flow failed the generation" in str(exc)
                    or "migrated host reported status 4" in str(exc)
                )
                if (
                    context is not None
                    and job.flow_media_id
                    and active_proj
                    and not job.generation_completed
                    and not definitive_backend_fail
                    and not isinstance(
                        exc,
                        (
                            CompletedVideoDownloadError,
                            MinorsPolicyError,
                            ProminentPeoplePolicyError,
                            FlowContentPolicyError,
                            FlowAuthenticationRequiredError,
                            FlowModelQuotaReachedError,
                        ),
                    )
                    and not is_unusual_activity_error(exc)
                ):
                    job.error_details["accepted_media_id"] = job.flow_media_id
                    job.error_details["accepted_project_id"] = active_proj
                    logging.warning(
                        "flow.recover.attempting_post_submit job_id=%s profile_id=%s media_id=%s after_err=%s",
                        job.id,
                        account.profile_id,
                        job.flow_media_id,
                        str(exc)[:200],
                    )
                    recovered_source = await probe_or_recover_submitted_clip(
                        context,
                        active_proj,
                        job.flow_media_id,
                        self.store.videos_dir,
                        wait_s=45.0,
                    )
                    if recovered_source is not None:
                        destination = self.store.videos_dir / f"{job.id}{recovered_source.suffix or '.mp4'}"
                        watermark_s, watermark_removed = await asyncio.to_thread(
                            self._publish_video,
                            recovered_source,
                            destination,
                            job_id=job.id,
                            profile_id=account.profile_id,
                        )
                        job.video_path = str(destination.resolve())
                        job.generation_completed = True
                        job.status = "done"
                        job.progress = 100
                        job.timings = self._build_timings(
                            created_mono=created_mono,
                            browser_start_mono=browser_start_mono,
                            open_done_mono=open_done_mono,
                            decode_done_mono=decode_done_mono,
                            editor_ready_mono=editor_ready_mono,
                            submitted_mono=submitted_at,
                            run_scope=run_scope,
                            watermark_s=watermark_s,
                            watermark_removed=watermark_removed,
                            images_total=images_total,
                        )
                        self.store.save(job)
                        logging.warning(
                            "flow.generation.recovered_after_stream_loss job_id=%s profile_id=%s media_id=%s",
                            job.id,
                            account.profile_id,
                            job.flow_media_id,
                        )
                        self.pacing.record_success(account.profile_id)
                        self.recovery.success(account.profile_id)
                        return

                unbilled_submit_candidate = (
                    is_ambiguous_submit_timeout(exc)
                    and submitted_at is None
                    and not job.flow_media_id
                    and not job.generation_completed
                    and not job.submitted.is_set()
                )
                if unbilled_submit_candidate and is_unsent_submit_timeout(exc):
                    confirmed_unsent_submit = True
                # status=4 loses Flow's user-visible policy reason. Read only
                # the current job's project, never infer policy from status 4.
                if page is not None and request_project_id and request_project_id in page.url:
                    if unbilled_submit_candidate:
                        retained_draft = await _composer_retains_unsent_prompt(
                            page, request.prompt
                        )
                        confirmed_unsent_submit = confirmed_unsent_submit or retained_draft
                        if confirmed_unsent_submit:
                            logging.warning(
                                "flow.submit.confirmed_unsent_stream_drop job_id=%s profile_id=%s",
                                job.id,
                                account.profile_id,
                            )
                    try:
                        text = await page.locator("body").inner_text(timeout=3000)
                    except Exception:
                        text = ""
                    job.error_details.update({"page_text": text, "page_url": page.url})
                    # A reused project keeps earlier refusal cards: only a card
                    # that appeared during this job is this job's reason.
                    if minors_policy_count(text) > minors_policy_count(baseline_text):
                        raise MinorsPolicyError(f"{exc}; {MINORS_POLICY_MESSAGE}") from exc
                    if prominent_people_policy_count(text) > prominent_people_policy_count(baseline_text):
                        raise ProminentPeoplePolicyError(f"{exc}; {PROMINENT_PEOPLE_POLICY_MESSAGE}") from exc
                elif confirmed_unsent_submit:
                    logging.warning(
                        "flow.submit.confirmed_unsent_no_rpc job_id=%s profile_id=%s",
                        job.id,
                        account.profile_id,
                    )
                raise
            finally:
                if transport is not None:
                    await transport.teardown()
                if context is not None and page is not None and project_url is not None:
                    try:
                        await self._keep_single_flow_page(context, page, project_url)
                    except Exception as exc:
                        logging.warning("Could not restore a single Flow project tab: %s", exc)
                await pw.stop()
        except BaseException as exc:
            logging.error(
                "flow.generation.failed job_id=%s profile_id=%s media_id=%s "
                "error_type=%s seconds_since_submit=%s error=%s",
                job.id,
                account.profile_id,
                job.flow_media_id,
                type(exc).__name__,
                int(time.monotonic() - submitted_at) if submitted_at is not None else None,
                str(exc)[:500],
            )
            category = "network_error" if confirmed_unsent_submit else classify_error(exc)
            pre_submit_unbilled = (
                submitted_at is None
                and not job.flow_media_id
                and not job.generation_completed
                and not job.submitted.is_set()
                and (confirmed_unsent_submit or not is_ambiguous_submit_timeout(exc))
            )
            quota_already_halted = False
            reassign_to = None
            if pre_submit_unbilled:
                if category == "unusual_activity":
                    reassign_to = self._reassignment_target(
                        job,
                        account,
                        max_reassignments=2 if confirmed_unsent_submit else 1,
                    )
                elif category == "quota_exhausted":
                    snapshot = self.quota.exhausted(account.profile_id, account.quota_total)
                    await asyncio.to_thread(self._halt_for_quota, account, snapshot, "insufficient_credits_error")
                    try:
                        if account.sub2api_account_id is not None and not self.config.cluster_secret:
                            await asyncio.to_thread(
                                self.sub2api.set_exhausted,
                                account.sub2api_account_id,
                                account.quota_total,
                            )
                    except Exception:
                        logging.exception("flow.quota_exhausted_mirror_failed profile_id=%s", account.profile_id)
                    quota_already_halted = True
                    reassign_to = self._reassignment_target(
                        job,
                        account,
                        max_reassignments=2 if confirmed_unsent_submit else 1,
                    )
                elif category == "model_quota_reached":
                    req_model = str(job.request.get("model") or "video")
                    self.record_model_pool_exhausted(account.profile_id, req_model)
                    reassign_to = self._reassignment_target(
                        job,
                        account,
                        max_reassignments=2 if confirmed_unsent_submit else 1,
                    )
                elif category in {"network_error", "upload_error", "ui_drift"}:
                    if category in {"network_error", "ui_drift"}:
                        cooldown_s = (
                            _NETWORK_FAILURE_COOLDOWN_S
                            if category == "network_error"
                            else _UI_DRIFT_COOLDOWN_S
                        )
                        try:
                            self._cooldown.record_for(account.profile_id, cooldown_s)
                            self.recovery.event(
                                f"{category}_cooldown",
                                account.profile_id,
                                job_id=job.id,
                                cooldown_seconds=cooldown_s,
                            )
                        except OSError:
                            logging.exception("flow.profile.cooldown_save_failed profile_id=%s", account.profile_id)
                    reassign_to = self._reassignment_target(
                        job,
                        account,
                        max_reassignments=2 if confirmed_unsent_submit else 1,
                    )
            if reassign_to is not None and not job.request.get("_disable_local_reassign"):
                self._reassign_rejected_job(job, account, reassign_to, exc, reason=category)
                if category == "unusual_activity":
                    await self._handle_rejection(account, job, category, stage="running")
                self.start(job, reassign_to)
                return
            job.pre_submit_unbilled = bool(
                pre_submit_unbilled
                and category
                in {
                    "unusual_activity",
                    "quota_exhausted",
                    "model_quota_reached",
                    "network_error",
                    "upload_error",
                    "ui_drift",
                }
            )
            if job.flow_media_id:
                job.error_details.setdefault("accepted_media_id", job.flow_media_id)
            if job.flow_project_id:
                job.error_details.setdefault("accepted_project_id", job.flow_project_id)
            job.error_details.update(getattr(exc, "diagnostics", {}))
            job.error_stage = job.status
            job.error_category = category
            job.status = "failed"
            job.progress = 100
            job.error = str(exc)
            job.quota_exhausted = (category == "quota_exhausted")
            if isinstance(exc, CompletedVideoDownloadError):
                job.generation_completed = True
                job.download_errors.append({"timestamp": time.time(), "error": str(exc)})
                job.download_record = exc.record
                job.flow_media_id = exc.record["media_id"]
                job.flow_project_id = exc.record["project_id"]
                job.status = "download_pending"
                job.progress = 90
                job.error_category = "download_error"
                job.error_stage = "downloading"
                job.quota_exhausted = False
                self.recovery.event("download_recovery_queued", account.profile_id, job_id=job.id,
                                    media_id=job.flow_media_id)
            job.timings = self._build_timings(
                created_mono=created_mono,
                browser_start_mono=browser_start_mono,
                open_done_mono=open_done_mono,
                decode_done_mono=decode_done_mono,
                editor_ready_mono=editor_ready_mono,
                submitted_mono=submitted_at,
                run_scope=run_scope,
                watermark_s=watermark_s,
                watermark_removed=watermark_removed,
                images_total=images_total,
            )
            self.store.save(job)
            logging.info(
                "flow.job.timings job_id=%s profile_id=%s status=%s timings=%s",
                job.id,
                account.profile_id,
                job.status,
                job.timings,
            )
            if is_ambiguous_submit_timeout(exc) and not confirmed_unsent_submit:
                # Do not allow already-queued jobs to keep spending on an
                # unobservable profile. The admin scheduling switch is left
                # untouched; only this adapter process quarantines it.
                self.block_profile(account)
            if job.error_category in {"unusual_activity", "http_403"}:
                await self._handle_rejection(account, job, job.error_category, stage=job.error_stage)
            if job.quota_exhausted and not quota_already_halted:
                snapshot = self.quota.exhausted(account.profile_id, account.quota_total)
                await asyncio.to_thread(self._halt_for_quota, account, snapshot, "insufficient_credits_error")
                try:
                    if account.sub2api_account_id is not None:
                        await asyncio.to_thread(
                            self.sub2api.set_exhausted,
                            account.sub2api_account_id,
                            account.quota_total,
                        )
                except Exception:
                    logging.exception("flow.quota_exhausted_mirror_failed profile_id=%s", account.profile_id)
            if isinstance(exc, FlowAuthenticationRequiredError) and account.sub2api_account_id:
                # Authentication failures remain locally quarantined; unlike
                # explicit unusual-activity rejections, they do not currently
                # trigger an automatic change to the admin scheduling switch.
                self.block_profile(account)
        finally:
            if browser_work_started:
                try:
                    duration = self._cooldown.record(account.profile_id)
                    self.recovery.event("generation_finished", account.profile_id, job_id=job.id,
                                        status=job.status, category=job.error_category,
                                        stage=job.error_stage, cooldown_seconds=duration,
                                        backend=account.backend)
                except OSError:
                    logging.exception("flow.profile.cooldown_save_failed profile_id=%s", account.profile_id)
            if job.profile_id == account.profile_id:
                job.submitted.set()

    def generate_images_sync(
        self, account: Account, normalized_req: dict[str, Any], *, timeout_s: float = 300.0
    ) -> list[dict[str, Any]]:
        """Synchronously generate 1..4 images in Flow using this profile's serialized lock."""
        lock = self._locks[account.profile_id]
        if not lock.acquire(timeout=timeout_s):
            raise RuntimeError(f"Profile {account.profile_id} is busy; timed out waiting for browser lock")
        try:
            if not self.is_schedulable(account):
                raise RuntimeError(f"Profile {account.profile_id} is not schedulable")
            if not account.project_id:
                raise RuntimeError(f"Profile {account.profile_id} has no configured project_id")
            return asyncio.run(self._run_image_generation(account, normalized_req))
        finally:
            lock.release()

    async def _run_image_generation(
        self, account: Account, normalized_req: dict[str, Any]
    ) -> list[dict[str, Any]]:
        from flow_cli.migrated_image import ImageRequest, MigratedImageComposer
        from .gemini_image import (
            FLOW_IMAGE_MODEL_KEYS,
            convert_image_bytes,
            detect_image_mime_and_dims,
            normalize_image_model,
        )

        req_id = f"img-{secrets.token_hex(8)}"
        model_id = normalize_image_model(normalized_req.get("model"))
        flow_model_key = FLOW_IMAGE_MODEL_KEYS[model_id]
        aspect_ratio = str(normalized_req.get("aspect_ratio") or "1:1")
        count = int(normalized_req.get("count") or 1)
        output_format = normalized_req.get("output_format")
        prompt = str(normalized_req["prompt"])

        work_dir = self.store.inputs_dir / req_id
        images_dir = self.store.root / "images"
        images_dir.mkdir(parents=True, exist_ok=True)
        ref_paths: list[Path] = []
        raw_refs = normalized_req.get("reference_images") or []
        if raw_refs:
            work_dir.mkdir(parents=True, exist_ok=True)
            for idx, item in enumerate(raw_refs, 1):
                decoded = await asyncio.to_thread(
                    decode_image_input,
                    item,
                    work_dir / f"{req_id}-ref-{idx}",
                    field_name=f"reference_images[{idx - 1}]",
                    allow_ref_wrapper=True,
                )
                ref_paths.append(decoded)

        if self._coordinator is not None and account.project_id:
            conflict = self._coordinator.claim_project(
                account.profile_id,
                account.project_id,
                schedulable=True,
            )
            if conflict:
                raise RuntimeError(
                    f"Flow project {account.project_id} is already claimed by active node {conflict}"
                )

        endpoint = await asyncio.to_thread(self.ix.open, account.profile_id)
        pw = await self._playwright(account).start()
        try:
            browser = await pw.chromium.connect_over_cdp(f"http://{endpoint.debugging_address}")
            if not browser.contexts:
                raise RuntimeError("IXBrowser has no browser context")
            context = browser.contexts[0]
            page = next((p for p in context.pages if "labs.google" in p.url or "flow.google" in p.url), None)
            if page is None:
                page = next((p for p in context.pages if p.url == "about:blank"), None)
            if page is None:
                page = await context.new_page()

            landing_url = account.project_url()
            page = await self._open_project_editor(context, page, landing_url, account=account)
            account = next((a for a in self.config.accounts if a.profile_id == account.profile_id), account)
            landing_url = account.project_url()
            page = await self._keep_single_flow_page(context, page, landing_url, editor_verified=True)
            await page.add_init_script(_CAPTURE_RPC_FETCH_JS)
            from .gflow_compat import main_world_evaluate

            await main_world_evaluate(page, _CAPTURE_RPC_FETCH_JS)

            img_req = ImageRequest(
                prompt=prompt,
                model=flow_model_key,
                aspect=aspect_ratio,
                count=count,
                project_id=account.project_id,
                reference_paths=tuple(ref_paths),
                image_size=normalized_req.get("image_size"),
                thinking_level=normalized_req.get("thinking_level"),
            )
            composer = MigratedImageComposer()
            await composer.apply_settings(page, img_req)
            try:
                raw_images = await composer.generate(page, img_req)
            except FlowModelQuotaReachedError as q_exc:
                pool = image_quota_pool(model_id, normalized_req.get("image_size"))
                q_exc.model = model_id
                q_exc.image_size = normalized_req.get("image_size")
                q_exc.pool = pool
                self.record_model_pool_exhausted(account.profile_id, pool)
                raise
            except Exception as img_exc:
                if has_model_daily_quota_error(str(img_exc)):
                    pool = image_quota_pool(model_id, normalized_req.get("image_size"))
                    self.record_model_pool_exhausted(account.profile_id, pool)
                    raise FlowModelQuotaReachedError(
                        str(img_exc),
                        model=model_id,
                        image_size=normalized_req.get("image_size"),
                    ) from img_exc
                if is_unusual_activity_error(img_exc):
                    try:
                        self._cooldown.record_for(account.profile_id, 300.0)
                    except OSError:
                        pass
                raise

            results: list[dict[str, Any]] = []
            for idx, raw_bytes in enumerate(raw_images, 1):
                final_bytes, mime_type = await asyncio.to_thread(
                    convert_image_bytes, raw_bytes, output_format
                )
                _, width, height = await asyncio.to_thread(detect_image_mime_and_dims, final_bytes)
                ext = {
                    "image/png": ".png",
                    "image/jpeg": ".jpg",
                    "image/webp": ".webp",
                }.get(mime_type, ".png")
                img_id = f"{self.config.node_id}-{req_id}-{idx}{ext}"
                out_path = images_dir / img_id
                await asyncio.to_thread(out_path.write_bytes, final_bytes)
                results.append(
                    {
                        "image_id": img_id,
                        "path": str(out_path.resolve()),
                        "mime_type": mime_type,
                        "width": width,
                        "height": height,
                        "b64_json": base64.b64encode(final_bytes).decode("ascii"),
                    }
                )
            return results
        finally:
            if work_dir.exists():
                shutil.rmtree(work_dir, ignore_errors=True)
            await pw.stop()

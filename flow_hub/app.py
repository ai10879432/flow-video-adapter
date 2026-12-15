"""Flow Cloud Hub HTTP service: global scheduler, sticky router, Sub2API bridge, and 24h cache."""
from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
import json
import logging
import mimetypes
from pathlib import Path
import secrets
import threading
import time
from typing import Any, Callable, Iterable
import uuid

from flask import Flask, Response, jsonify, request, send_file
import requests
from requests.adapters import HTTPAdapter

from flow_adapter.api_docs import register_docs_routes
from flow_adapter.gemini_image import (
    DEFAULT_IMAGE_MODEL,
    IMAGE_MAINTENANCE_CODE,
    IMAGE_MAINTENANCE_MESSAGE,
    SUPPORTED_IMAGE_MODELS,
    format_chat_image_response,
    format_gemini_generate_content_response,
    format_openai_images_response,
    is_image_like_model,
    is_image_model,
    normalize_chat_image_request,
    normalize_gemini_image_request,
    normalize_openai_image_request,
)
from flow_adapter.gemini_video import (
    DEFAULT_VIDEO_MODEL,
    SUPPORTED_VIDEO_MODELS,
    EndpointModelMismatchError,
    format_video_task_payload,
    gemini_operation_name,
    is_video_model,
    normalize_video_request,
    parse_flask_request_payload,
)
from flow_adapter.model_catalog import (
    AsyncImageTaskStore,
    build_gemini_models_list,
    build_openai_models_list,
    lookup_single_model,
)
from flow_adapter.sub2api import Sub2APIClient
from .cache import VideoCache24h
from .config import HubConfig, NodeTarget, RegisteredAccount, load_hub_config
from .store import HubJobRecord, HubRouteStore

log = logging.getLogger(__name__)


@dataclass
class NodeRuntimeState:
    node_id: str
    online: bool = False
    last_sync_at: float = 0.0
    last_error: str | None = None
    snapshot: dict[str, Any] | None = None


class AmbiguousSubmitTimeoutError(TimeoutError):
    """Raised when a job payload was sent (or partially sent) over tunnel and timed out waiting for reply.

    Must NEVER trigger cross-node failover or blind retry, because the buffered tunnel payload may still
    finish landing on the target node and submit a billable Flow generation.
    """


def _is_ambiguous_post_connect_timeout(exc: BaseException) -> bool:
    """Distinguish post-connect read/write timeouts from safe pre-send connection failures."""
    if isinstance(exc, requests.exceptions.ConnectTimeout):
        return False
    if isinstance(exc, requests.exceptions.ReadTimeout):
        return True

    msg = str(exc).lower()
    pre_send_markers = (
        "connect timeout",
        "connection timed out",
        "connection refused",
        "failed to establish a new connection",
        "name or service not known",
        "no route to host",
        "network is unreachable",
    )
    if any(m in msg for m in pre_send_markers):
        return False
    if any(m in msg for m in ("read timed out", "timed out", "timeout")):
        return True

    seen: set[int] = set()
    cur: BaseException | None = exc
    while cur is not None and id(cur) not in seen:
        seen.add(id(cur))
        if isinstance(cur, requests.exceptions.ConnectTimeout):
            return False
        if isinstance(cur, (TimeoutError, requests.exceptions.ReadTimeout)):
            return True
        for arg in getattr(cur, "args", ()):
            if isinstance(arg, BaseException) and not isinstance(arg, requests.exceptions.ConnectTimeout):
                if isinstance(arg, (TimeoutError, requests.exceptions.ReadTimeout)):
                    return True
        cur = cur.__cause__ or cur.__context__
    return False


class HubImageProfileQuotaError(RuntimeError):
    """Raised when a specific browser profile reached its per-model daily quota or profile rate limit (0 credits spent)."""


class HubImageContentPolicyError(RuntimeError):
    """Raised when Flow refused an image prompt under its content safety policy (non-retryable)."""


def _request_fingerprint(normalized_body: dict[str, Any]) -> str:
    """Deterministic SHA-256 fingerprint of a normalized video generation request."""
    h = hashlib.sha256()
    core = {
        "model": normalized_body.get("model"),
        "prompt": normalized_body.get("prompt"),
        "mode": normalized_body.get("mode"),
        "aspect_ratio": normalized_body.get("aspect_ratio"),
        "duration": normalized_body.get("duration"),
        "resolution": normalized_body.get("resolution"),
    }
    h.update(json.dumps(core, sort_keys=True, ensure_ascii=False).encode("utf-8"))
    for key in ("image", "lastFrame", "reference_images"):
        if key in normalized_body and normalized_body[key] is not None:
            h.update(key.encode("utf-8"))
            h.update(
                json.dumps(normalized_body[key], sort_keys=True, ensure_ascii=False).encode(
                    "utf-8"
                )
            )
    return h.hexdigest()


class HubNodeTransport:
    """HTTP transport from Cloud Hub to LAN Adapter nodes (over `frp` loopback tunnels)."""

    def __init__(
        self,
        secret: str,
        *,
        connect_timeout: float = 5.0,
        req_timeout: float = 20.0,
        submit_timeout: float = 20.0,
        dl_timeout: float = 180.0,
    ) -> None:
        self.secret = secret
        self.connect_timeout = connect_timeout
        self.req_timeout = req_timeout
        self.submit_timeout = submit_timeout
        self.dl_timeout = dl_timeout
        self._session = requests.Session()
        adapter = HTTPAdapter(pool_connections=16, pool_maxsize=32)
        self._session.mount("http://", adapter)
        self._session.mount("https://", adapter)

    def _headers(self) -> dict[str, str]:
        return {"X-Cluster-Secret": self.secret}

    def sync_node(self, node: NodeTarget, switches: dict[int, bool]) -> dict[str, Any]:
        resp = self._session.post(
            f"{node.base_url}/internal/node/sync",
            json={"switches": {str(k): bool(v) for k, v in switches.items()}},
            headers=self._headers(),
            timeout=(self.connect_timeout, min(self.req_timeout, 6.0)),
        )
        resp.raise_for_status()
        return resp.json()

    def submit_job(
        self,
        node: NodeTarget,
        *,
        job_id: str,
        profile_id: int | None,
        normalized_request: dict[str, Any],
        disable_local_reassign: bool = False,
    ) -> dict[str, Any]:
        resp = self._session.post(
            f"{node.base_url}/internal/jobs/submit",
            json={
                "job_id": job_id,
                "profile_id": profile_id,
                "request": normalized_request,
                "disable_local_reassign": disable_local_reassign,
            },
            headers=self._headers(),
            timeout=(self.connect_timeout, self.submit_timeout),
        )
        if resp.status_code >= 400:
            raise RuntimeError(f"Node {node.node_id} submit HTTP {resp.status_code}: {resp.text[:240]}")
        return resp.json()

    def poll_job(self, node: NodeTarget, job_id: str) -> tuple[int, dict[str, Any]]:
        resp = self._session.get(
            f"{node.base_url}/internal/jobs/{job_id}",
            headers=self._headers(),
            timeout=self.req_timeout,
        )
        if resp.status_code == 404:
            return 404, {}
        resp.raise_for_status()
        return resp.status_code, resp.json()

    def stream_video(self, node: NodeTarget, job_id: str) -> Iterable[bytes]:
        resp = self._session.get(
            f"{node.base_url}/internal/jobs/{job_id}/content",
            headers=self._headers(),
            stream=True,
            timeout=self.dl_timeout,
        )
        resp.raise_for_status()

        def _gen() -> Iterable[bytes]:
            try:
                for chunk in resp.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                resp.close()

        return _gen()

    def generate_images(
        self,
        node: NodeTarget,
        *,
        profile_id: int | None,
        normalized_request: dict[str, Any],
    ) -> dict[str, Any]:
        resp = self._session.post(
            f"{node.base_url}/internal/images/generate",
            json={
                "profile_id": profile_id,
                "request": normalized_request,
            },
            headers=self._headers(),
            timeout=max(240.0, self.dl_timeout),
        )
        if resp.status_code >= 400:
            err_code = ""
            err_msg = resp.text[:240]
            try:
                parsed = resp.json()
                err_obj = parsed.get("error") if isinstance(parsed, dict) else None
                if isinstance(err_obj, dict):
                    err_code = str(err_obj.get("code") or "")
                    err_msg = str(err_obj.get("message") or err_msg)
            except Exception:
                pass
            if resp.status_code == 429 or err_code in {"model_daily_quota_reached", "profile_unusual_activity"}:
                raise HubImageProfileQuotaError(err_msg)
            if err_code == "content_policy_violation":
                raise HubImageContentPolicyError(err_msg)
            raise RuntimeError(
                f"Node {node.node_id} image generate HTTP {resp.status_code}: {err_msg}"
            )
        return resp.json()

    def fetch_node_diagnostics(self, node: NodeTarget, *, lines: int = 120) -> dict[str, Any]:
        resp = self._session.get(
            f"{node.base_url}/internal/logs/recent",
            params={"lines": max(20, min(500, int(lines)))},
            headers=self._headers(),
            timeout=self.req_timeout,
        )
        resp.raise_for_status()
        return resp.json()


class FlowCloudCoordinator:
    """Coordinates global browser slot selection, Sub2API sync, sticky routing, and 24h cache."""

    def __init__(
        self,
        cfg: HubConfig,
        store: HubRouteStore,
        cache: VideoCache24h,
        transport: HubNodeTransport | Any | None = None,
    ) -> None:
        self.cfg = cfg
        self.store = store
        self.cache = cache
        self.image_cache_dir = cfg.cache_dir / "images"
        self.image_cache_dir.mkdir(parents=True, exist_ok=True)
        self.transport = transport or HubNodeTransport(
            cfg.cluster_secret,
            connect_timeout=cfg.node_connect_timeout_seconds,
            req_timeout=cfg.node_request_timeout_seconds,
            submit_timeout=cfg.node_submit_timeout_seconds,
            dl_timeout=cfg.node_download_timeout_seconds,
        )
        self._lock = threading.RLock()
        self._mirror_lock = threading.Lock()
        self._idem_lock = threading.Lock()
        self._inflight_idem: dict[str, threading.Event] = {}
        self._inflight_idem_results: dict[str, HubJobRecord | BaseException] = {}
        # Tracks `(node_id, job_id, profile_id, expires_at)` for requests that timed out ambiguously
        self._ambiguous_idem: dict[str, tuple[str, str, int, float]] = {}
        self._timeout_reconcile_delays: tuple[float, ...] = (0.5, 1.5)
        # Tracks monotonic timestamps of in-flight/recent dispatches per `(node_id, profile_id)`
        # until the next post-dispatch `sync_node` snapshot incorporates them.
        self._optimistic_dispatches: dict[tuple[str, int], list[float]] = {}
        self._nodes: dict[str, NodeRuntimeState] = {
            n.node_id: NodeRuntimeState(node_id=n.node_id) for n in cfg.nodes if n.enabled
        }
        self._rr_cursor = 0
        self._last_quota_mirrored: dict[tuple[str, int], tuple[int, int]] = {}
        self._sub2api: Sub2APIClient | None = None
        if cfg.sub2api_base_url and cfg.sub2api_env_path and cfg.sub2api_env_path.is_file():
            self._sub2api = Sub2APIClient(
                env_path=cfg.sub2api_env_path, base_url=cfg.sub2api_base_url
            )
            try:
                self._sub2api.ensure_schedule_versions()
            except Exception:
                log.warning("hub.sub2api.schedule_versions_init_failed", exc_info=True)
        self._bg_started = False

    def start_background_loops(self) -> None:
        if self._bg_started:
            return
        self._bg_started = True
        threading.Thread(target=self._poll_loop, daemon=True, name="flow-hub-poller").start()
        threading.Thread(target=self._cache_janitor_loop, daemon=True, name="flow-hub-cache-gc").start()

    def _poll_loop(self) -> None:
        while True:
            try:
                self.refresh_all_nodes()
            except Exception:
                log.exception("hub.poll_loop.error")
            time.sleep(self.cfg.node_poll_interval_seconds)

    def _cache_janitor_loop(self) -> None:
        while True:
            time.sleep(600)
            try:
                res = self.cache.cleanup_expired()
                img_removed = self.cleanup_expired_images()
                if res["expired_removed"] or res["lru_removed"] or img_removed:
                    log.info("hub.cache.gc video=%s img_removed=%s", res, img_removed)
            except Exception:
                log.exception("hub.cache.gc_error")

    def cleanup_expired_images(self) -> int:
        now = time.time()
        removed = 0
        for p in self.image_cache_dir.glob("*"):
            if not p.is_file():
                continue
            try:
                if now - p.stat().st_mtime > self.cfg.cache_ttl_seconds:
                    p.unlink(missing_ok=True)
                    removed += 1
            except OSError:
                continue
        return removed

    def generate_images(
        self,
        normalized_request: dict[str, Any],
        *,
        preferred_account: RegisteredAccount | None = None,
    ) -> list[dict[str, Any]]:
        ranked = self.select_candidates(preferred_account=preferred_account)
        if not ranked:
            self.refresh_all_nodes()
            ranked = self.select_candidates(preferred_account=preferred_account)
        if not ranked:
            raise LookupError("No schedulable Flow browser profiles available across cluster nodes")

        last_exc: Exception | None = None
        dead_nodes: set[str] = set()
        tried_profiles: set[tuple[str, int]] = set()
        for node_target, profile_id, _score in ranked:
            if node_target.node_id in dead_nodes or (node_target.node_id, profile_id) in tried_profiles:
                continue
            tried_profiles.add((node_target.node_id, profile_id))
            try:
                resp = self.transport.generate_images(
                    node_target,
                    profile_id=profile_id,
                    normalized_request=normalized_request,
                )
                images = list(resp.get("images") or [])
                for item in images:
                    img_id = Path(str(item.get("image_id") or "")).name
                    b64 = item.get("b64_json")
                    if img_id and isinstance(b64, str) and b64:
                        dst = self.image_cache_dir / img_id
                        tmp = dst.with_suffix(dst.suffix + ".tmp")
                        tmp.write_bytes(base64.b64decode(b64))
                        tmp.replace(dst)
                return images
            except HubImageContentPolicyError:
                raise
            except HubImageProfileQuotaError as q_exc:
                last_exc = q_exc
                log.warning(
                    "hub.images.profile_quota_failover node=%s profile=%s detail=%s",
                    node_target.node_id,
                    profile_id,
                    str(q_exc)[:200],
                )
                continue
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "hub.images.node_failed node=%s profile=%s error=%s",
                    node_target.node_id,
                    profile_id,
                    str(exc)[:200],
                )
                if _is_ambiguous_post_connect_timeout(exc):
                    break
                dead_nodes.add(node_target.node_id)
                continue
        if isinstance(last_exc, HubImageProfileQuotaError):
            raise last_exc
        raise RuntimeError(f"All candidate cluster nodes failed image generation: {last_exc}")

    def resolve_cached_image(self, image_id: str) -> Path | None:
        safe_name = Path(image_id).name
        if not safe_name:
            return None
        target = (self.image_cache_dir / safe_name).resolve()
        if not target.is_file():
            return None
        if (time.time() - target.stat().st_mtime) > self.cfg.cache_ttl_seconds:
            target.unlink(missing_ok=True)
            return None
        return target

    def _get_sub2api_schedule_state(self, account_id: int) -> dict[str, Any]:
        assert self._sub2api is not None
        getter = getattr(self._sub2api, "get_schedule_state", None)
        if callable(getter):
            state = getter(account_id)
            return {
                "schedulable": bool(state.get("schedulable", False)),
                "revision": state.get("revision"),
            }
        return {
            "schedulable": bool(self._sub2api.get_schedulable(account_id)),
            "revision": None,
        }

    def _disable_sub2api_with_control(
        self,
        *,
        node_id: str,
        profile_id: int,
        account_id: int,
        phase: str,
        reason: str,
    ) -> bool:
        """Disable a Sub2API account switch and persist ownership + post-disable revision."""
        assert self._sub2api is not None
        self._sub2api.set_schedulable(account_id, False)
        confirmed = self._get_sub2api_schedule_state(account_id)
        if confirmed["schedulable"]:
            raise RuntimeError(f"Sub2API did not confirm account {account_id} disabled")
        rev = confirmed["revision"] if isinstance(confirmed["revision"], int) else None
        self.store.upsert_schedule_control(
            node_id=node_id,
            profile_id=profile_id,
            sub2api_account_id=account_id,
            phase=phase,
            reason=reason,
            disabled_revision=rev,
        )
        return True

    def _switches_for_node(self, node_id: str) -> dict[int, bool]:
        switches: dict[int, bool] = {}
        for acc in self.cfg.accounts:
            if acc.node_id != node_id:
                continue
            if acc.sub2api_account_id is not None and self._sub2api is not None:
                try:
                    state = self._get_sub2api_schedule_state(acc.sub2api_account_id)
                    enabled = bool(state["schedulable"])
                    ctrl = self.store.get_schedule_control(node_id, acc.profile_id)
                    if ctrl is not None and ctrl.phase == "review_hold" and enabled:
                        # Only release a 3rd-strike manual-review lock if an administrator
                        # explicitly toggled the switch after Hub disabled it.
                        if (
                            ctrl.disabled_revision is None
                            or not isinstance(state["revision"], int)
                            or state["revision"] != ctrl.disabled_revision
                        ):
                            self.store.delete_schedule_control(node_id, acc.profile_id)
                            log.info(
                                "hub.sub2api.review_hold_cleared_by_admin node=%s profile=%s sub2api_id=%s",
                                node_id,
                                acc.profile_id,
                                acc.sub2api_account_id,
                            )
                        else:
                            self._disable_sub2api_with_control(
                                node_id=node_id,
                                profile_id=acc.profile_id,
                                account_id=acc.sub2api_account_id,
                                phase="review_hold",
                                reason="manual_review_required",
                            )
                            enabled = False
                    switches[acc.profile_id] = enabled
                    continue
                except Exception:
                    switches[acc.profile_id] = False
                    continue
            switches[acc.profile_id] = acc.schedulable
        return switches

    def _mirror_node_state_to_sub2api(self, node_id: str, snapshot: dict[str, Any]) -> bool:
        """Mirror quota, temporary unusual-activity cooldowns, and auto-unfreeze to Sub2API.

        Returns True when any Sub2API `schedulable` switch was changed so the caller can
        immediately push updated switches back to the node.
        """
        if self._sub2api is None:
            return False
        changed = False
        acc_by_profile = {
            a.profile_id: a
            for a in self.cfg.accounts
            if a.node_id == node_id and a.sub2api_account_id is not None
        }
        for prof in snapshot.get("profiles") or ():
            pid = int(prof.get("profile_id", -1))
            reg = acc_by_profile.get(pid)
            if reg is None or reg.sub2api_account_id is None:
                continue
            acc_id = reg.sub2api_account_id
            quota = prof.get("quota")
            quota_available = True
            if isinstance(quota, dict):
                total = int(quota.get("total", 1050))
                used = int(quota.get("used", 0))
                quota_available = bool(quota.get("available", True))
                sig = (total, used)
                if self._last_quota_mirrored.get((node_id, pid)) != sig:
                    try:
                        self._sub2api.set_quota(acc_id, total, used)
                        self._last_quota_mirrored[(node_id, pid)] = sig
                    except Exception:
                        log.warning("hub.sub2api.quota_mirror_failed node=%s profile=%s", node_id, pid)

            blocked = bool(prof.get("blocked", False))
            review_required = bool(prof.get("review_required", False))
            remote_sched = bool(prof.get("remote_schedulable", False))
            ctrl = self.store.get_schedule_control(node_id, pid)

            try:
                # 1. Quota exhausted -> disable and prevent cooldown expiry from auto-opening.
                if not quota_available:
                    if remote_sched:
                        self._disable_sub2api_with_control(
                            node_id=node_id,
                            profile_id=pid,
                            account_id=acc_id,
                            phase="quota_hold",
                            reason="quota_exhausted",
                        )
                        changed = True
                        log.info(
                            "hub.sub2api.quota_disabled node=%s profile=%s sub2api_id=%s",
                            node_id,
                            pid,
                            acc_id,
                        )
                    elif ctrl is not None and ctrl.phase == "auto_cooldown":
                        self.store.upsert_schedule_control(
                            node_id=node_id,
                            profile_id=pid,
                            sub2api_account_id=acc_id,
                            phase="quota_hold",
                            reason="quota_exhausted",
                            disabled_revision=ctrl.disabled_revision,
                        )
                    continue

                # 2. 3rd+ unusual-activity rejection -> hold for explicit admin review.
                if review_required:
                    if remote_sched or ctrl is None or ctrl.phase != "review_hold":
                        state = self._get_sub2api_schedule_state(acc_id)
                        if state["schedulable"]:
                            self._disable_sub2api_with_control(
                                node_id=node_id,
                                profile_id=pid,
                                account_id=acc_id,
                                phase="review_hold",
                                reason="manual_review_required",
                            )
                            changed = True
                        else:
                            rev = state["revision"] if isinstance(state["revision"], int) else None
                            self.store.upsert_schedule_control(
                                node_id=node_id,
                                profile_id=pid,
                                sub2api_account_id=acc_id,
                                phase="review_hold",
                                reason="manual_review_required",
                                disabled_revision=rev,
                            )
                        log.warning(
                            "hub.sub2api.manual_review_hold node=%s profile=%s sub2api_id=%s rejections=%s",
                            node_id,
                            pid,
                            acc_id,
                            prof.get("rejection_count"),
                        )
                    continue

                # 3. Temporary unusual-activity cooldown (tier 1 = 2h, tier 2 = 6h).
                if blocked:
                    if remote_sched:
                        state = self._get_sub2api_schedule_state(acc_id)
                        if state["schedulable"]:
                            self._disable_sub2api_with_control(
                                node_id=node_id,
                                profile_id=pid,
                                account_id=acc_id,
                                phase="auto_cooldown",
                                reason="unusual_activity_cooldown",
                            )
                            changed = True
                            log.info(
                                "hub.sub2api.auto_cooldown_disabled node=%s profile=%s sub2api_id=%s rejections=%s",
                                node_id,
                                pid,
                                acc_id,
                                prof.get("rejection_count"),
                            )
                    elif ctrl is not None and ctrl.phase == "auto_cooldown":
                        state = self._get_sub2api_schedule_state(acc_id)
                        if (
                            ctrl.disabled_revision is not None
                            and isinstance(state["revision"], int)
                            and state["revision"] != ctrl.disabled_revision
                        ):
                            self.store.upsert_schedule_control(
                                node_id=node_id,
                                profile_id=pid,
                                sub2api_account_id=acc_id,
                                phase="manual_hold",
                                reason="switch_changed_during_cooldown",
                                disabled_revision=state["revision"],
                            )
                            log.info(
                                "hub.sub2api.cooldown_manual_override node=%s profile=%s sub2api_id=%s",
                                node_id,
                                pid,
                                acc_id,
                            )
                    continue

                # 4. Cooldown elapsed (`not blocked`, `not review_required`, `quota_available`).
                if ctrl is None:
                    continue
                if ctrl.phase in {"manual_hold", "quota_hold"}:
                    if remote_sched:
                        self.store.delete_schedule_control(node_id, pid)
                    continue
                if ctrl.phase == "auto_cooldown":
                    state = self._get_sub2api_schedule_state(acc_id)
                    if state["schedulable"]:
                        self.store.delete_schedule_control(node_id, pid)
                    elif (
                        ctrl.disabled_revision is None
                        or not isinstance(state["revision"], int)
                        or state["revision"] == ctrl.disabled_revision
                    ):
                        self._sub2api.set_schedulable(acc_id, True)
                        self.store.delete_schedule_control(node_id, pid)
                        changed = True
                        log.info(
                            "hub.sub2api.auto_cooldown_restored node=%s profile=%s sub2api_id=%s",
                            node_id,
                            pid,
                            acc_id,
                        )
                    else:
                        self.store.upsert_schedule_control(
                            node_id=node_id,
                            profile_id=pid,
                            sub2api_account_id=acc_id,
                            phase="manual_hold",
                            reason="switch_changed_during_cooldown",
                            disabled_revision=state["revision"],
                        )
                        log.info(
                            "hub.sub2api.auto_restore_skipped_manual_change node=%s profile=%s sub2api_id=%s",
                            node_id,
                            pid,
                            acc_id,
                        )
            except Exception:
                log.warning(
                    "hub.sub2api.schedule_sync_failed node=%s profile=%s",
                    node_id,
                    pid,
                    exc_info=True,
                )
        return changed

    def _refresh_one_node(self, node: NodeTarget) -> None:
        switches = self._switches_for_node(node.node_id)
        sync_started = time.monotonic()
        try:
            snap = self.transport.sync_node(node, switches)
            with self._lock:
                st = self._nodes.setdefault(node.node_id, NodeRuntimeState(node_id=node.node_id))
                st.online = True
                st.last_sync_at = time.monotonic()
                st.last_error = None
                st.snapshot = snap
                for slot_key in list(self._optimistic_dispatches.keys()):
                    if slot_key[0] == node.node_id:
                        kept = [
                            ts
                            for ts in self._optimistic_dispatches[slot_key]
                            if ts >= sync_started and (st.last_sync_at - ts) < 30.0
                        ]
                        if kept:
                            self._optimistic_dispatches[slot_key] = kept
                        else:
                            self._optimistic_dispatches.pop(slot_key, None)
            with self._mirror_lock:
                mirrored_change = self._mirror_node_state_to_sub2api(node.node_id, snap)
            if mirrored_change:
                updated_switches = self._switches_for_node(node.node_id)
                snap2 = self.transport.sync_node(node, updated_switches)
                with self._lock:
                    st2 = self._nodes.setdefault(node.node_id, NodeRuntimeState(node_id=node.node_id))
                    st2.last_sync_at = time.monotonic()
                    st2.snapshot = snap2
        except Exception as exc:
            with self._lock:
                st = self._nodes.setdefault(node.node_id, NodeRuntimeState(node_id=node.node_id))
                st.online = False
                st.last_error = str(exc)[:240]

    def refresh_all_nodes(self) -> None:
        enabled_nodes = [node for node in self.cfg.nodes if node.enabled]
        if len(enabled_nodes) <= 1:
            for node in enabled_nodes:
                self._refresh_one_node(node)
            return
        with ThreadPoolExecutor(max_workers=len(enabled_nodes)) as pool:
            futures = [pool.submit(self._refresh_one_node, node) for node in enabled_nodes]
            for fut in futures:
                fut.result()

    def ensure_fresh_snapshots(self, max_age_s: float | None = None) -> None:
        effective_max_age = (
            max_age_s
            if max_age_s is not None
            else (12.0 if self._bg_started else 5.0)
        )
        now = time.monotonic()
        with self._lock:
            stale = any((now - st.last_sync_at) > effective_max_age for st in self._nodes.values())
        if stale:
            self.refresh_all_nodes()

    def _reserve_optimistic_slot(self, node_id: str, profile_id: int) -> float:
        ts = time.monotonic()
        with self._lock:
            bucket = self._optimistic_dispatches.setdefault((node_id, profile_id), [])
            bucket.append(ts)
        return ts

    def _release_optimistic_slot(self, node_id: str, profile_id: int, ts: float) -> None:
        with self._lock:
            bucket = self._optimistic_dispatches.get((node_id, profile_id))
            if not bucket:
                return
            try:
                bucket.remove(ts)
            except ValueError:
                pass
            if not bucket:
                self._optimistic_dispatches.pop((node_id, profile_id), None)

    def _has_capacity_capped_slots(self, *, exclude_nodes: set[str] | None = None) -> bool:
        excluded = exclude_nodes or set()
        nodes_by_id = self.cfg.node_map()
        max_pending = max(1, int(getattr(self.cfg, "max_pending_jobs_per_profile", 4)))
        now_mono = time.monotonic()
        with self._lock:
            for nid, st in self._nodes.items():
                if nid in excluded or not st.online or not st.snapshot or nid not in nodes_by_id:
                    continue
                for prof in st.snapshot.get("profiles") or ():
                    if not prof.get("schedulable") or not prof.get("project_id") or prof.get("dispatch_score_s") is None:
                        continue
                    pid = int(prof["profile_id"])
                    opt_extra = sum(
                        1
                        for ts in self._optimistic_dispatches.get((nid, pid), ())
                        if (now_mono - ts) < 30.0
                    )
                    base_pending = int(prof.get("pending_jobs") or (1 if prof.get("busy") else 0))
                    if (base_pending + opt_extra) >= max_pending:
                        return True
        return False

    def select_candidates(
        self,
        *,
        preferred_account: RegisteredAccount | None = None,
        exclude_nodes: set[str] | None = None,
    ) -> list[tuple[NodeTarget, int, float]]:
        """Rank all eligible `(NodeTarget, profile_id, dispatch_score_s)` slots globally."""
        self.ensure_fresh_snapshots()
        excluded = exclude_nodes or set()
        nodes_by_id = self.cfg.node_map()
        max_pending = max(1, int(getattr(self.cfg, "max_pending_jobs_per_profile", 4)))
        candidates: list[tuple[float, int, int, NodeTarget, int]] = []
        now_mono = time.monotonic()

        with self._lock:
            cursor = self._rr_cursor
            self._rr_cursor += 1
            for idx, (nid, st) in enumerate(sorted(self._nodes.items())):
                if nid in excluded or not st.online or not st.snapshot or nid not in nodes_by_id:
                    continue
                target_node = nodes_by_id[nid]
                for prof in st.snapshot.get("profiles") or ():
                    if not prof.get("schedulable") or not prof.get("project_id"):
                        continue
                    score_raw = prof.get("dispatch_score_s")
                    if score_raw is None:
                        continue
                    pid = int(prof["profile_id"])
                    opt_extra = sum(
                        1
                        for ts in self._optimistic_dispatches.get((nid, pid), ())
                        if (now_mono - ts) < 30.0
                    )
                    base_pending = int(prof.get("pending_jobs") or (1 if prof.get("busy") else 0))
                    if (base_pending + opt_extra) >= max_pending:
                        continue
                    score = float(score_raw) + (opt_extra * 95.0)
                    busy_rank = 1 if (prof.get("busy") or opt_extra > 0) else 0
                    # Break ties cleanly via rotating cursor across nodes & profiles
                    tie = (idx + pid + cursor) % 997
                    # Slight preference (<1s tie window) for the Sub2API-selected account if equally idle
                    if (
                        preferred_account is not None
                        and preferred_account.node_id == nid
                        and preferred_account.profile_id == pid
                    ):
                        tie = -1
                    candidates.append((round(score, 1), busy_rank, tie, target_node, pid))

        candidates.sort(key=lambda item: (item[0], item[1], item[2]))
        return [(item[3], item[4], item[0]) for item in candidates]

    def _reconcile_ambiguous_submit(
        self,
        node_target: NodeTarget,
        *,
        job_id: str,
        profile_id: int,
        normalized_body: dict[str, Any],
        delays: tuple[float, ...],
    ) -> HubJobRecord | None:
        """Check if a timed-out submit payload actually finished landing on `node_target`."""
        for wait_s in delays:
            if wait_s > 0:
                time.sleep(wait_s)
            try:
                code, polled = self.transport.poll_job(node_target, job_id)
            except Exception:
                continue
            if code == 200 and isinstance(polled, dict):
                actual_profile = int(polled.get("profile_id", profile_id))
                existing = self.store.get_job(job_id)
                if existing is not None:
                    return existing
                rec = self.store.create_job(
                    job_id=job_id,
                    owner_node_id=node_target.node_id,
                    profile_id=actual_profile,
                    model=str(normalized_body.get("model") or DEFAULT_VIDEO_MODEL),
                    duration=normalized_body.get("duration"),
                    normalized_request=normalized_body,
                )
                log.warning(
                    "hub.submit.reconciled_after_timeout job_id=%s node=%s profile=%s",
                    job_id,
                    node_target.node_id,
                    actual_profile,
                )
                return rec
        return None

    def _dispatch_new_job_once(
        self,
        normalized_body: dict[str, Any],
        *,
        preferred_account: RegisteredAccount | None = None,
        idempotency_key: str | None = None,
    ) -> HubJobRecord:
        fp_amb_key = f"fp:{_request_fingerprint(normalized_body)}"
        amb_lookup_keys = [k for k in (idempotency_key, fp_amb_key) if k]
        if idempotency_key:
            cached_rec = self.store.get_idempotent_job(idempotency_key)
            if cached_rec is not None:
                log.info("hub.submit.idempotent_hit key=%s job_id=%s", idempotency_key, cached_rec.job_id)
                return cached_rec
        for amb_k in amb_lookup_keys:
            amb = self._ambiguous_idem.get(amb_k)
            if amb is not None:
                amb_node_id, amb_job_id, amb_pid, amb_exp = amb
                if time.time() < amb_exp:
                    amb_target = self.cfg.node_map().get(amb_node_id)
                    if amb_target is not None:
                        reconciled = self._reconcile_ambiguous_submit(
                            amb_target,
                            job_id=amb_job_id,
                            profile_id=amb_pid,
                            normalized_body=normalized_body,
                            delays=(0.0,),
                        )
                        if reconciled is not None:
                            for k in amb_lookup_keys:
                                self._ambiguous_idem.pop(k, None)
                            if idempotency_key:
                                self.store.save_idempotent_job(idempotency_key, reconciled.job_id)
                            return reconciled
                    raise AmbiguousSubmitTimeoutError(
                        f"Previous attempt for request {amb_k} timed out ambiguously on node "
                        f"{amb_node_id} (job_id={amb_job_id}); suppressing duplicate failover dispatch"
                    )
                self._ambiguous_idem.pop(amb_k, None)

        ranked = self.select_candidates(preferred_account=preferred_account)
        if not ranked:
            # Force one immediate refresh in case nodes just came online or freed queue slots
            self.refresh_all_nodes()
            ranked = self.select_candidates(preferred_account=preferred_account)
        if not ranked:
            if self._has_capacity_capped_slots():
                raise LookupError(
                    "All online Flow browser profiles are currently at queue capacity; please retry shortly"
                )
            raise LookupError("No schedulable Flow browser profiles available across cluster nodes")

        last_exc: Exception | None = None
        tried_nodes: set[str] = set()
        for node_target, profile_id, _score in ranked:
            if node_target.node_id in tried_nodes:
                continue
            if len(tried_nodes) >= 2:
                break
            tried_nodes.add(node_target.node_id)
            job_id = f"flow-{node_target.node_id}-{uuid.uuid4().hex}"
            opt_ts = self._reserve_optimistic_slot(node_target.node_id, profile_id)
            try:
                resp = self.transport.submit_job(
                    node_target,
                    job_id=job_id,
                    profile_id=profile_id,
                    normalized_request=normalized_body,
                )
                actual_profile = int(resp.get("profile_id", profile_id))
                if actual_profile != profile_id:
                    self._release_optimistic_slot(node_target.node_id, profile_id, opt_ts)
                    self._reserve_optimistic_slot(node_target.node_id, actual_profile)
                rec = self.store.create_job(
                    job_id=job_id,
                    owner_node_id=node_target.node_id,
                    profile_id=actual_profile,
                    model=str(normalized_body.get("model") or DEFAULT_VIDEO_MODEL),
                    duration=normalized_body.get("duration"),
                    normalized_request=normalized_body,
                )
                if idempotency_key:
                    self.store.save_idempotent_job(idempotency_key, rec.job_id)
                return rec
            except Exception as exc:
                last_exc = exc
                log.warning(
                    "hub.submit.node_failed node=%s profile=%s error=%s",
                    node_target.node_id,
                    profile_id,
                    str(exc)[:200],
                )
                if _is_ambiguous_post_connect_timeout(exc):
                    reconciled = self._reconcile_ambiguous_submit(
                        node_target,
                        job_id=job_id,
                        profile_id=profile_id,
                        normalized_body=normalized_body,
                        delays=self._timeout_reconcile_delays,
                    )
                    if reconciled is not None:
                        if idempotency_key:
                            self.store.save_idempotent_job(idempotency_key, reconciled.job_id)
                        return reconciled
                    exp_at = time.time() + 900.0
                    for amb_k in amb_lookup_keys:
                        self._ambiguous_idem[amb_k] = (
                            node_target.node_id,
                            job_id,
                            profile_id,
                            exp_at,
                        )
                    raise AmbiguousSubmitTimeoutError(
                        f"Node {node_target.node_id} timed out after receiving submit stream "
                        f"(job_id={job_id}); aborted cross-node retry to prevent duplicate billing: {exc}"
                    ) from exc
                self._release_optimistic_slot(node_target.node_id, profile_id, opt_ts)
                continue

        raise RuntimeError(f"All candidate cluster nodes failed dispatch: {last_exc}")

    def submit_new_job(
        self,
        normalized_body: dict[str, Any],
        *,
        preferred_account: RegisteredAccount | None = None,
        idempotency_key: str | None = None,
    ) -> HubJobRecord:
        clean_key = (idempotency_key or "").strip() or None
        if not clean_key:
            return self._dispatch_new_job_once(
                normalized_body, preferred_account=preferred_account, idempotency_key=None
            )

        cached = self.store.get_idempotent_job(clean_key)
        if cached is not None:
            log.info("hub.submit.idempotent_hit key=%s job_id=%s", clean_key, cached.job_id)
            return cached

        leader = False
        with self._idem_lock:
            wait_ev = self._inflight_idem.get(clean_key)
            if wait_ev is None:
                wait_ev = threading.Event()
                self._inflight_idem[clean_key] = wait_ev
                leader = True

        if not leader:
            wait_ev.wait(timeout=max(30.0, self.cfg.node_submit_timeout_seconds + 15.0))
            cached_after = self.store.get_idempotent_job(clean_key)
            if cached_after is not None:
                return cached_after
            with self._idem_lock:
                outcome = self._inflight_idem_results.get(clean_key)
            if isinstance(outcome, HubJobRecord):
                return outcome
            if isinstance(outcome, BaseException):
                raise outcome

        try:
            rec = self._dispatch_new_job_once(
                normalized_body,
                preferred_account=preferred_account,
                idempotency_key=clean_key,
            )
            with self._idem_lock:
                self._inflight_idem_results[clean_key] = rec
            return rec
        except BaseException as exc:
            with self._idem_lock:
                self._inflight_idem_results[clean_key] = exc
            raise
        finally:
            wait_ev.set()
            with self._idem_lock:
                self._inflight_idem.pop(clean_key, None)
                if len(self._inflight_idem_results) > 512:
                    self._inflight_idem_results.clear()

    def poll_job(self, job_id: str, public_base_url: str) -> tuple[int, dict[str, Any], HubJobRecord | None]:
        """Poll `job_id` strictly from its `owner_node_id` (with unbilled cross-node failover)."""
        nodes_by_id = self.cfg.node_map()
        owner_id = self.store.resolve_owner_node(job_id, known_nodes=set(nodes_by_id.keys()))
        rec = self.store.get_job(job_id)
        if owner_id is None or owner_id not in nodes_by_id:
            return 404, {"error": {"message": "video request not found", "type": "not_found_error"}}, None

        owner_node = nodes_by_id[owner_id]
        try:
            code, node_data = self.transport.poll_job(owner_node, job_id)
        except Exception as exc:
            # Tunnel transient hiccup: return last persisted status instead of 502!
            log.warning("hub.poll.tunnel_transient job_id=%s node=%s err=%s", job_id, owner_id, str(exc)[:160])
            if rec is not None:
                return 200, self._rewrite_public_urls(job_id, rec.public_payload, public_base_url, rec.duration), rec
            return 503, {"error": {"message": "Origin node temporarily unreachable", "type": "server_error"}}, None

        if code == 404:
            return 404, {"error": {"message": "video request not found", "type": "not_found_error"}}, None

        status = str(node_data.get("status") or "pending")
        submitted = bool(node_data.get("submitted", False))
        pre_submit_unbilled = bool(node_data.get("pre_submit_unbilled", False))
        policy_error = node_data.get("policy_error")

        # Cross-PC pre-submit unbilled single failover (`mac` <-> `win`)!
        if (
            self.cfg.enable_cross_node_failover
            and status == "failed"
            and pre_submit_unbilled
            and not submitted
            and not policy_error
            and rec is not None
            and not rec.submitted_locked
            and rec.reassigned_count < 1
        ):
            alt_candidates = self.select_candidates(exclude_nodes={owner_id})
            if alt_candidates:
                alt_node, alt_profile, _ = alt_candidates[0]
                saved_req = self.store.try_reassign_owner_unbilled(
                    job_id,
                    expected_old_node=owner_id,
                    new_node_id=alt_node.node_id,
                    new_profile_id=alt_profile,
                )
                if saved_req is not None:
                    try:
                        self.transport.submit_job(
                            alt_node,
                            job_id=job_id,
                            profile_id=alt_profile,
                            normalized_request=saved_req,
                            disable_local_reassign=True,
                        )
                        log.warning(
                            "hub.failover.cross_node_reassigned job_id=%s from=%s to=%s profile=%s",
                            job_id,
                            owner_id,
                            alt_node.node_id,
                            alt_profile,
                        )
                        updated = self.store.get_job(job_id)
                        assert updated is not None
                        return 200, updated.public_payload, updated
                    except Exception as failover_exc:
                        log.error(
                            "hub.failover.dispatch_failed job_id=%s target=%s err=%s",
                            job_id,
                            alt_node.node_id,
                            str(failover_exc)[:200],
                        )

        raw_public = dict(node_data.get("public") or {})
        duration = node_data.get("duration") or (rec.duration if rec else None)
        cloud_cached = bool(node_data.get("cloud_cached", False))

        # If the node already handed off the signed URL to Cloud Hub and Cloud's
        # single-worker FFmpeg watermark queue is still finalizing the MP4 (~3-7s),
        # hold downstream status at `in_progress` (98%) until Cloud SSD publish completes.
        if status == "done" and self.cache.is_processing(job_id):
            pending_public = {
                "id": job_id,
                "request_id": job_id,
                "status": "pending",
                "progress": 98,
                "created_at": raw_public.get("created_at") or (rec.created_at if rec else int(time.time())),
            }
            updated_rec = self.store.update_from_node_poll(
                job_id,
                profile_id=node_data.get("profile_id"),
                status="pending",
                progress=98,
                submitted=True,
                duration=duration,
                policy_error=None,
                public_payload=pending_public,
            )
            return 200, pending_public, updated_rec

        rewritten_public = self._rewrite_public_urls(job_id, raw_public, public_base_url, duration)
        updated_rec = self.store.update_from_node_poll(
            job_id,
            profile_id=node_data.get("profile_id"),
            status=status,
            progress=int(node_data.get("progress", 0)),
            submitted=submitted,
            duration=duration,
            policy_error=policy_error,
            public_payload=rewritten_public,
        )

        # Trigger proactive 24h Cloud SSD cache prefetch for legacy nodes that did not
        # push a Cloud-direct signed URL.
        if (
            status == "done"
            and node_data.get("video_ready")
            and not cloud_cached
            and not self.cache.is_processing(job_id)
            and self.cache.get_valid_file(job_id) is None
        ):
            self.cache.prefetch_in_background(
                job_id,
                owner_node_id=owner_id,
                stream_chunks_fn=lambda: self.transport.stream_video(owner_node, job_id),
            )

        if status == "failed" and policy_error:
            return (
                403,
                {"error": {"message": str(policy_error), "type": "content_policy_violation"}},
                updated_rec,
            )
        return 200, rewritten_public, updated_rec

    def resolve_video_file(self, job_id: str, public_base_url: str) -> tuple[int, Path | dict[str, Any], bool]:
        """Return `(200, local_cached_mp4_path, cache_hit)` or `(err_status, err_payload, False)`."""
        # 1. Fast path: 24h Cloud SSD Cache Hit (or wait on in-flight Cloud watermark finalizer)!
        cached = self.cache.get_valid_file(job_id)
        if cached is not None:
            return 200, cached, True
        waited = self.cache.wait_if_processing(job_id, timeout=120.0)
        if waited is not None:
            return 200, waited, True

        # 2. Verify job status & owner node
        poll_code, poll_payload, rec = self.poll_job(job_id, public_base_url)
        if poll_code == 404:
            return 404, {"error": {"message": "video request not found", "type": "not_found_error"}}, False
        if poll_code == 403:
            return 403, poll_payload, False

        owner_id = (
            rec.owner_node_id
            if rec is not None
            else self.store.resolve_owner_node(job_id, known_nodes=set(self.cfg.node_map().keys()))
        )
        nodes_by_id = self.cfg.node_map()
        if not owner_id or owner_id not in nodes_by_id:
            return 404, {"error": {"message": "video request not found", "type": "not_found_error"}}, False
        if rec is not None and rec.status != "done":
            return 409, {"error": {"message": "video is not ready", "type": "invalid_request_error"}}, False

        owner_node = nodes_by_id[owner_id]
        try:
            fetched_path = self.cache.fetch_and_cache(
                job_id,
                owner_node_id=owner_id,
                stream_chunks_fn=lambda: self.transport.stream_video(owner_node, job_id),
            )
            return 200, fetched_path, False
        except Exception as exc:
            log.error("hub.content.pull_failed job_id=%s node=%s err=%s", job_id, owner_id, str(exc)[:200])
            return 502, {"error": {"message": "Failed to fetch video from origin node", "type": "server_error"}}, False

    @staticmethod
    def _rewrite_public_urls(
        job_id: str,
        public_payload: dict[str, Any],
        public_base_url: str,
        duration: int | None,
    ) -> dict[str, Any]:
        out = dict(public_payload)
        out["id"] = job_id
        out["request_id"] = job_id
        if out.get("status") == "done" or "video" in out:
            vmeta = dict(out.get("video") or {})
            vmeta["url"] = f"{public_base_url}/v1/videos/{job_id}/content"
            if duration and "duration" not in vmeta:
                vmeta["duration"] = int(duration)
            out["video"] = vmeta
        return out

    def overview(self) -> dict[str, Any]:
        with self._lock:
            nodes_view = {
                nid: {
                    "online": st.online,
                    "last_error": st.last_error,
                    "snapshot": st.snapshot,
                }
                for nid, st in self._nodes.items()
            }
        return {
            "status": "ok",
            "cache_ttl_seconds": self.cfg.cache_ttl_seconds,
            "nodes": nodes_view,
            "ledger": self.store.stats(),
            "recent_jobs": self.store.recent_jobs(25),
        }


def create_hub_app(
    config: HubConfig | None = None,
    *,
    transport: Any | None = None,
    start_background: bool = False,
) -> Flask:
    cfg = config or load_hub_config()
    store = HubRouteStore(cfg.db_path)
    cache = VideoCache24h(
        cfg.cache_dir,
        store,
        ttl_seconds=cfg.cache_ttl_seconds,
        max_bytes=cfg.cache_max_bytes,
        remove_watermark=cfg.remove_watermark,
    )
    coordinator = FlowCloudCoordinator(cfg, store, cache, transport=transport)
    if start_background:
        coordinator.start_background_loops()

    app = Flask(__name__)
    register_docs_routes(app, redirect_root_to_en=True)
    app.extensions["flow_hub_coordinator"] = coordinator
    async_images = AsyncImageTaskStore(ttl_seconds=cfg.cache_ttl_seconds)

    @app.after_request
    def add_tracking_header(resp: Response) -> Response:
        if "X-Oneapi-Request-Id" not in resp.headers:
            resp.headers["X-Oneapi-Request-Id"] = secrets.token_hex(12)
        return resp

    def public_base_url() -> str:
        fwd_proto = (request.headers.get("X-Forwarded-Proto") or "").split(",", 1)[0].strip()
        proto = fwd_proto or request.scheme or "http"
        host = (request.headers.get("X-Forwarded-Host") or request.host or "").split(",", 1)[0].strip()
        if host and not host.startswith(("127.0.0.1", "localhost")):
            return f"{proto}://{host}".rstrip("/")
        if cfg.public_base_url:
            if fwd_proto in {"http", "https"} and "://" in cfg.public_base_url:
                return f"{fwd_proto}://{cfg.public_base_url.split('://', 1)[1]}".rstrip("/")
            return cfg.public_base_url.rstrip("/")
        return request.host_url.rstrip("/")

    def wants_openai_video_style() -> bool:
        fmt = (request.args.get("format") or request.args.get("style") or "").strip().lower()
        if fmt in {"openai", "a6api"}:
            return True
        if fmt in {"legacy", "grok"}:
            return False
        inbound = (request.headers.get("X-Inbound-Path") or request.path or "").rstrip("/")
        if "/videos/generations" in inbound:
            return False
        return True

    def extract_token() -> str:
        header = request.headers.get("Authorization", "")
        if header.lower().startswith("bearer "):
            return header[7:].strip()
        goog_key = request.headers.get("x-goog-api-key", "").strip()
        if goog_key:
            return goog_key
        x_api = request.headers.get("x-api-key", "").strip()
        if x_api:
            return x_api
        return (request.args.get("key") or "").strip()

    def authenticate() -> tuple[bool, RegisteredAccount | None]:
        token = extract_token()
        if cfg.is_universal_key(token):
            return True, None
        cluster_hdr = (request.headers.get("X-Cluster-Secret") or "").strip()
        if cfg.cluster_secret and cluster_hdr and secrets.compare_digest(cfg.cluster_secret, cluster_hdr):
            return True, None
        bound = cfg.account_for_token(token)
        if bound is not None:
            return True, bound
        return False, None

    def extract_idempotency_key() -> str | None:
        for hdr in ("Idempotency-Key", "X-Idempotency-Key", "X-Client-Request-ID"):
            val = (request.headers.get(hdr) or "").strip()
            if val:
                inbound = (request.headers.get("X-Inbound-Path") or request.path or "/v1/videos").rstrip("/")
                return f"video:{inbound}:{val[:128]}"
        return None

    def error(message: str, status: int, kind: str = "invalid_request_error", code: str | None = None):
        err_obj: dict[str, object] = {"message": message, "type": kind}
        if code:
            err_obj["code"] = code
        return jsonify({"error": err_obj}), status

    def google_error(message: str, status: int):
        grpc_status = {
            400: "INVALID_ARGUMENT",
            401: "UNAUTHENTICATED",
            403: "PERMISSION_DENIED",
            404: "NOT_FOUND",
            409: "FAILED_PRECONDITION",
            410: "NOT_FOUND",
            429: "RESOURCE_EXHAUSTED",
            502: "UNAVAILABLE",
            503: "UNAVAILABLE",
            504: "DEADLINE_EXCEEDED",
        }.get(status, "INTERNAL")
        return jsonify({"error": {"code": status, "message": message, "status": grpc_status}}), status

    @app.get("/health")
    def health():
        stats = store.stats()
        return jsonify(
            {
                "status": "ok",
                "service": "flow-cloud-hub",
                "nodes_configured": len(cfg.node_map()),
                "model": DEFAULT_VIDEO_MODEL,
                "models": list(SUPPORTED_VIDEO_MODELS),
                "image_generation_enabled": cfg.image_generation_enabled,
                "image_model": DEFAULT_IMAGE_MODEL if cfg.image_generation_enabled else None,
                "image_models": list(SUPPORTED_IMAGE_MODELS) if cfg.image_generation_enabled else [],
                "cache_ttl_seconds": cfg.cache_ttl_seconds,
                "cached_videos": stats["cached_videos"],
                "cached_bytes": stats["cached_bytes"],
            }
        )

    @app.get("/v1/models")
    @app.get("/models")
    def list_models():
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        if request.headers.get("x-goog-api-key") or request.args.get("key"):
            return jsonify(build_gemini_models_list(include_image_models=cfg.image_generation_enabled))
        return jsonify(build_openai_models_list(include_image_models=cfg.image_generation_enabled))

    @app.get("/v1/models/<path:model_id>")
    @app.get("/models/<path:model_id>")
    def get_model(model_id: str):
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled and is_image_like_model(model_id):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        found = lookup_single_model(
            model_id,
            gemini_format=False,
            include_image_models=cfg.image_generation_enabled,
        )
        if found is None:
            return jsonify({"error": {"code": "model_not_found", "message": f"Model {model_id!r} not found"}}), 200
        return jsonify(found)

    @app.get("/v1beta/models")
    def list_gemini_models():
        ok, _ = authenticate()
        if not ok:
            return google_error("Invalid API key", 401)
        return jsonify(build_gemini_models_list(include_image_models=cfg.image_generation_enabled))

    @app.get("/v1beta/models/<model_id>")
    def get_gemini_model(model_id: str):
        ok, _ = authenticate()
        if not ok:
            return google_error("Invalid API key", 401)
        if not cfg.image_generation_enabled and is_image_like_model(model_id):
            return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
        found = lookup_single_model(
            model_id,
            gemini_format=True,
            include_image_models=cfg.image_generation_enabled,
        )
        if found is None:
            return google_error(f"Model {model_id!r} not found", 404)
        return jsonify(found)

    def authenticate_cluster_only() -> bool:
        if not cfg.cluster_secret:
            return False
        cluster_hdr = (request.headers.get("X-Cluster-Secret") or "").strip()
        if not cluster_hdr:
            cluster_hdr = extract_token()
        return bool(cluster_hdr and secrets.compare_digest(cfg.cluster_secret, cluster_hdr))

    @app.post("/v1/cluster/cache/ingest")
    @app.post("/internal/cache/ingest")
    def cluster_cache_ingest():
        if not authenticate_cluster_only():
            return error("invalid cluster secret", 401, "authentication_error")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error("request body must be JSON", 400)
        job_id = str(body.get("job_id") or "").strip()
        signed_url = str(body.get("signed_url") or "").strip()
        node_id = str(body.get("node_id") or "cloud").strip().lower() or "cloud"
        raw_expected = body.get("expected_bytes")
        expected_bytes: int | None = None
        if raw_expected is not None:
            try:
                expected_bytes = int(raw_expected)
            except (TypeError, ValueError):
                return error("expected_bytes must be an integer", 400)
        raw_headers = body.get("headers") if isinstance(body.get("headers"), dict) else None
        req_remove_wm = body.get("remove_watermark")
        remove_wm = cfg.remove_watermark if req_remove_wm is None else (bool(req_remove_wm) and cfg.remove_watermark)
        sync_wm = bool(body.get("sync_watermark", False))
        try:
            res = coordinator.cache.ingest_from_signed_url(
                job_id,
                owner_node_id=node_id,
                signed_url=signed_url,
                expected_bytes=expected_bytes,
                headers=raw_headers,
                remove_watermark=remove_wm,
                sync_watermark=sync_wm,
            )
        except ValueError as exc:
            return error(str(exc), 400)
        except Exception as exc:
            log.warning(
                "hub.cache.direct_ingest_failed job_id=%s node=%s err=%s",
                job_id,
                node_id,
                str(exc)[:240],
            )
            return error(f"cloud direct download failed: {exc}", 502, "upstream_error")
        return jsonify(res), 200

    @app.get("/v1/cluster/cache/content/<job_id>")
    @app.get("/internal/cache/content/<job_id>")
    def cluster_cache_content(job_id: str):
        if not authenticate_cluster_only():
            return error("invalid cluster secret", 401, "authentication_error")
        cached = coordinator.cache.get_valid_file(job_id) or coordinator.cache.wait_if_processing(
            job_id, timeout=120.0
        )
        if cached is None:
            return error("cached video not found", 404, "not_found_error")
        resp = send_file(
            cached,
            mimetype=mimetypes.guess_type(cached.name)[0] or "video/mp4",
            conditional=True,
        )
        resp.headers["X-Flow-Cache"] = "HIT"
        return resp

    @app.get("/admin/cluster/overview")
    @app.get("/v1/cluster/overview")
    def admin_overview():
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        coordinator.ensure_fresh_snapshots(max_age_s=2.0)
        return jsonify(coordinator.overview())

    @app.get("/admin/cluster/nodes/<node_id>/diagnostics")
    @app.get("/v1/cluster/nodes/<node_id>/diagnostics")
    def admin_node_diagnostics(node_id: str):
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        clean_id = (node_id or "").strip().lower()
        target = cfg.node_map().get(clean_id)
        if target is None:
            return error(f"unknown or disabled node_id {clean_id!r}", 404, "not_found_error")
        lines = max(20, min(500, int(request.args.get("lines") or 120)))
        try:
            diag = coordinator.transport.fetch_node_diagnostics(target, lines=lines)
        except Exception as exc:
            return error(f"failed to pull diagnostics from node {clean_id}: {exc}", 502, "upstream_error")
        return jsonify(diag)

    @app.post("/v1/videos")
    @app.post("/videos")
    @app.post("/v1/video/generations")
    @app.post("/video/generations")
    @app.post("/v1/videos/generations")
    @app.post("/videos/generations")
    def generate():
        ok, preferred_acc = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        if not cfg.image_generation_enabled and is_image_like_model(body.get("model")):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        if extra_imgs and "images" not in body and "reference_images" not in body:
            body = dict(body, images=extra_imgs)
        try:
            normalized_body = normalize_video_request(body)
        except EndpointModelMismatchError as exc:
            return error(str(exc), 400, code=exc.code)
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            rec = coordinator.submit_new_job(
                normalized_body,
                preferred_account=preferred_acc,
                idempotency_key=extract_idempotency_key(),
            )
        except LookupError as exc:
            return error(str(exc), 503, "account_unavailable")
        except AmbiguousSubmitTimeoutError as exc:
            return error(str(exc), 504, "gateway_timeout")
        except Exception as exc:
            return error(str(exc), 503, "server_error")
        payload = format_video_task_payload(
            job_id=rec.job_id,
            raw_status="pending",
            progress=0,
            created_at=int(rec.created_at),
            updated_at=int(rec.updated_at),
            req_meta=normalized_body,
            base_url=public_base_url(),
            openai_style=wants_openai_video_style(),
            cache_ttl_seconds=cfg.cache_ttl_seconds,
        )
        payload["node_id"] = rec.owner_node_id
        return jsonify(payload), 202

    @app.post("/v1/videos/<job_id>/remix")
    @app.post("/videos/<job_id>/remix")
    def remix_video(job_id: str):
        ok, preferred_acc = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        source_rec = store.get_job(job_id)
        if source_rec is None:
            return error("source video not found", 404, "not_found_error")
        body, _ = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON", 400)
        if not cfg.image_generation_enabled and is_image_like_model(body.get("model")):
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        prompt = str(body.get("prompt") or "").strip()
        if not prompt:
            return error("prompt is required for remix", 400)
        merged: dict[str, Any] = {
            "model": body.get("model") or source_rec.model or DEFAULT_VIDEO_MODEL,
            "prompt": prompt,
        }
        if body.get("seconds") or body.get("duration") or source_rec.duration:
            merged["duration"] = body.get("seconds") or body.get("duration") or source_rec.duration
        if body.get("aspect_ratio"):
            merged["aspect_ratio"] = body["aspect_ratio"]
        if body.get("resolution"):
            merged["resolution"] = body["resolution"]
        try:
            normalized_body = normalize_video_request(merged)
        except EndpointModelMismatchError as exc:
            return error(str(exc), 400, code=exc.code)
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            rec = coordinator.submit_new_job(
                normalized_body,
                preferred_account=preferred_acc,
                idempotency_key=extract_idempotency_key(),
            )
        except LookupError as exc:
            return error(str(exc), 503, "account_unavailable")
        except AmbiguousSubmitTimeoutError as exc:
            return error(str(exc), 504, "gateway_timeout")
        except Exception as exc:
            return error(str(exc), 503, "server_error")
        payload = format_video_task_payload(
            job_id=rec.job_id,
            raw_status="pending",
            progress=0,
            created_at=int(rec.created_at),
            updated_at=int(rec.updated_at),
            req_meta=normalized_body,
            base_url=public_base_url(),
            openai_style=True,
            cache_ttl_seconds=cfg.cache_ttl_seconds,
        )
        payload["node_id"] = rec.owner_node_id
        return jsonify(payload), 202

    @app.get("/v1/videos/<job_id>")
    @app.get("/videos/<job_id>")
    @app.get("/v1/video/generations/<job_id>")
    @app.get("/video/generations/<job_id>")
    @app.get("/v1/videos/generations/<job_id>")
    @app.get("/videos/generations/<job_id>")
    def status(job_id: str):
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        base = public_base_url()
        code, payload, rec = coordinator.poll_job(job_id, base)
        if code != 200:
            return jsonify(payload), code
        raw_st = str(payload.get("status") or (rec.status if rec else "pending"))
        req_meta = {
            "model": payload.get("model") or (rec.model if rec else DEFAULT_VIDEO_MODEL),
            "duration": payload.get("duration") or (rec.duration if rec else 8),
            "aspect_ratio": payload.get("aspect_ratio") or "16:9",
        }
        formatted = format_video_task_payload(
            job_id=job_id,
            raw_status=raw_st,
            progress=int(payload.get("progress", rec.progress if rec else 0)),
            created_at=int(payload.get("created_at", rec.created_at if rec else time.time())),
            updated_at=int(rec.updated_at if rec else time.time()),
            req_meta=req_meta,
            base_url=base,
            openai_style=wants_openai_video_style(),
            error_obj=payload.get("error") if isinstance(payload.get("error"), dict) else None,
            cache_ttl_seconds=cfg.cache_ttl_seconds,
        )
        if rec is not None:
            formatted["node_id"] = rec.owner_node_id
        return jsonify(formatted), 200

    @app.get("/v1/videos/<job_id>/content")
    @app.get("/videos/<job_id>/content")
    @app.get("/v1/video/generations/<job_id>/content")
    @app.get("/video/generations/<job_id>/content")
    @app.get("/v1/videos/generations/<job_id>/content")
    @app.get("/videos/generations/<job_id>/content")
    def content(job_id: str):
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        base = public_base_url()
        code, res, cache_hit = coordinator.resolve_video_file(job_id, base)
        if code != 200 or not isinstance(res, Path):
            return jsonify(res), code
        resp = send_file(
            res,
            mimetype=mimetypes.guess_type(res.name)[0] or "video/mp4",
            conditional=True,
        )
        resp.headers["X-Flow-Cache"] = "HIT" if cache_hit else "MISS"
        return resp

    def _attach_hub_image_urls(items: list[dict[str, Any]], base: str) -> list[dict[str, Any]]:
        enriched = []
        for it in items:
            copied = dict(it)
            copied["url"] = f"{base}/v1/images/files/{Path(str(it['image_id'])).name}"
            enriched.append(copied)
        return enriched

    def _hub_sync_images(*, require_image: bool):
        ok, preferred_acc = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        try:
            norm = normalize_openai_image_request(
                body,
                uploaded_images=extra_imgs,
                require_image=require_image,
                default_response_format="url",
            )
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            imgs = coordinator.generate_images(norm, preferred_account=preferred_acc)
        except LookupError as exc:
            return error(str(exc), 503, "account_unavailable")
        except HubImageProfileQuotaError as exc:
            return error(str(exc), 429, "rate_limit_error", code="insufficient_quota")
        except HubImageContentPolicyError as exc:
            return error(str(exc), 400, "invalid_request_error", code="content_policy_violation")
        except Exception as exc:
            return error(str(exc), 502, "upstream_error")
        enriched = _attach_hub_image_urls(imgs, public_base_url())
        return jsonify(
            format_openai_images_response(
                enriched,
                response_format=norm["response_format"],
                prompt=norm["prompt"],
            )
        )

    @app.post("/v1/images/generations")
    @app.post("/images/generations")
    def images_generations():
        return _hub_sync_images(require_image=False)

    @app.post("/v1/images/edits")
    @app.post("/images/edits")
    def images_edits():
        return _hub_sync_images(require_image=True)

    def _hub_async_images(*, require_image: bool):
        ok, preferred_acc = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        body, extra_imgs = parse_flask_request_payload(request)
        if not isinstance(body, dict):
            return error("request body must be JSON or multipart/form-data", 400)
        if str(body.get("stream") or "").lower() in {"true", "1"}:
            return error("streaming image requests cannot be submitted as async tasks", 400, code="image_task_stream")
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        try:
            norm = normalize_openai_image_request(
                body,
                uploaded_images=extra_imgs,
                require_image=require_image,
                default_response_format="url",
            )
        except ValueError as exc:
            return error(str(exc), 400)
        task = async_images.submit(
            prompt=norm["prompt"],
            model=norm["model"],
            runner=lambda: coordinator.generate_images(norm, preferred_account=preferred_acc),
        )
        resp = jsonify(AsyncImageTaskStore.submit_payload(task))
        resp.status_code = 202
        resp.headers["Location"] = f"/v1/images/tasks/{task.id}"
        resp.headers["Retry-After"] = "3"
        resp.headers["Cache-Control"] = "no-store"
        return resp

    @app.post("/v1/images/generations/async")
    @app.post("/images/generations/async")
    def images_generations_async():
        return _hub_async_images(require_image=False)

    @app.post("/v1/images/edits/async")
    @app.post("/images/edits/async")
    def images_edits_async():
        return _hub_async_images(require_image=True)

    @app.get("/v1/images/tasks/<task_id>")
    @app.get("/images/tasks/<task_id>")
    def images_task_poll(task_id: str):
        ok, _ = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        task = async_images.get(task_id)
        if task is None:
            return error("image task not found", 404, "not_found_error")
        return jsonify(AsyncImageTaskStore.poll_payload(task, public_base_url()))

    @app.get("/v1/images/files/<path:image_id>")
    @app.get("/images/files/<path:image_id>")
    def serve_cached_image(image_id: str):
        img_path = coordinator.resolve_cached_image(image_id)
        if img_path is None:
            return error("image file not found or expired", 404, "not_found_error")
        resp = send_file(
            img_path,
            mimetype=mimetypes.guess_type(img_path.name)[0] or "image/png",
            conditional=True,
        )
        resp.headers["X-Flow-Cache"] = "HIT"
        return resp

    @app.post("/v1/chat/completions")
    @app.post("/chat/completions")
    def chat_completions_image():
        ok, preferred_acc = authenticate()
        if not ok:
            return error("invalid API key", 401, "authentication_error")
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return error("request body must be JSON", 400)
        raw_model = body.get("model")
        if raw_model and is_video_model(raw_model):
            return error(
                f"model {raw_model!r} is a video model; use /v1/videos",
                400,
                code="video_model_requires_video_endpoint",
            )
        if not cfg.image_generation_enabled:
            return error(IMAGE_MAINTENANCE_MESSAGE, 400, code=IMAGE_MAINTENANCE_CODE)
        try:
            norm = normalize_chat_image_request(body)
        except ValueError as exc:
            return error(str(exc), 400)
        try:
            imgs = coordinator.generate_images(norm, preferred_account=preferred_acc)
        except LookupError as exc:
            return error(str(exc), 503, "account_unavailable")
        except HubImageProfileQuotaError as exc:
            return error(str(exc), 429, "rate_limit_error", code="insufficient_quota")
        except HubImageContentPolicyError as exc:
            return error(str(exc), 400, "invalid_request_error", code="content_policy_violation")
        except Exception as exc:
            return error(str(exc), 502, "upstream_error")
        enriched = _attach_hub_image_urls(imgs, public_base_url())
        return jsonify(format_chat_image_response(enriched, model=norm["model"]))

    @app.post("/v1beta/models/<path:model_action>")
    @app.post("/v1/models/<path:model_action>")
    def gemini_predict_long_running(model_action: str):
        ok, preferred_acc = authenticate()
        if not ok:
            return google_error("Invalid API key", 401)
        if ":" not in model_action:
            return google_error("Unsupported Gemini model action", 404)
        model_segment, action = model_action.rsplit(":", 1)
        if not cfg.image_generation_enabled and is_image_like_model(model_segment):
            return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
        if action == "countTokens":
            return jsonify({"totalTokens": 32}), 200
        body = request.get_json(silent=True)
        if not isinstance(body, dict):
            return google_error("Request body must be JSON", 400)

        if action in {"generateContent", "streamGenerateContent"}:
            if is_video_model(model_segment):
                return google_error(
                    f"Model {model_segment!r} is a video model; use :predictLongRunning", 400
                )
            if not cfg.image_generation_enabled:
                return google_error(IMAGE_MAINTENANCE_MESSAGE, 400)
            try:
                norm_img = normalize_gemini_image_request(body, model_override=model_segment)
            except ValueError as exc:
                return google_error(str(exc), 400)
            try:
                imgs = coordinator.generate_images(norm_img, preferred_account=preferred_acc)
            except LookupError as exc:
                return google_error(str(exc), 503)
            except HubImageProfileQuotaError as exc:
                return google_error(str(exc), 429)
            except HubImageContentPolicyError as exc:
                return google_error(str(exc), 400)
            except Exception as exc:
                return google_error(str(exc), 502)
            return jsonify(
                format_gemini_generate_content_response(imgs, model=norm_img["model"])
            ), 200

        if action not in {"predictLongRunning", "generateVideos"}:
            return google_error(
                f"Unsupported Gemini action {action!r}; use predictLongRunning or generateContent",
                404,
            )
        try:
            normalized_body = normalize_video_request(body, model_override=model_segment)
        except ValueError as exc:
            return google_error(str(exc), 400)
        try:
            rec = coordinator.submit_new_job(
                normalized_body,
                preferred_account=preferred_acc,
                idempotency_key=extract_idempotency_key(),
            )
        except LookupError as exc:
            return google_error(str(exc), 503)
        except AmbiguousSubmitTimeoutError as exc:
            return google_error(str(exc), 504)
        except Exception as exc:
            return google_error(str(exc), 503)
        return (
            jsonify(
                {
                    "name": gemini_operation_name(normalized_body["requested_model"], rec.job_id),
                    "done": False,
                }
            ),
            200,
        )

    @app.get("/v1beta/operations/<job_id>")
    @app.get("/v1beta/models/<model_name>/operations/<job_id>")
    def gemini_operation_status(job_id: str, model_name: str | None = None):
        ok, _ = authenticate()
        if not ok:
            return google_error("Invalid API key", 401)
        base = public_base_url()
        code, payload, rec = coordinator.poll_job(job_id, base)
        if code == 404:
            return google_error("Operation not found", 404)
        model = model_name or (rec.model if rec else DEFAULT_VIDEO_MODEL)
        op_name = gemini_operation_name(model, job_id)
        if code == 403:
            msg = (payload.get("error") or {}).get("message") or "Content policy violation"
            return jsonify(
                {
                    "name": op_name,
                    "done": True,
                    "error": {"code": 403, "message": msg, "status": "PERMISSION_DENIED"},
                }
            )
        st = payload.get("status")
        if st in {"done", "completed"}:
            dur_int = int((rec.duration if rec and rec.duration else payload.get("duration")) or 8)
            canon_model = rec.model if rec and rec.model else DEFAULT_VIDEO_MODEL
            res_tier = str(payload.get("resolution") or "720p")
            return jsonify(
                {
                    "name": op_name,
                    "done": True,
                    "metadata": {
                        "model": canon_model,
                        "requestedModel": model,
                        "duration": dur_int,
                        "durationSeconds": dur_int,
                        "resolution": res_tier,
                    },
                    "response": {
                        "@type": "type.googleapis.com/google.ai.generativelanguage.v1beta.PredictLongRunningResponse",
                        "generateVideoResponse": {
                            "generatedSamples": [
                                {
                                    "video": {
                                        "uri": f"{base}/v1beta/files/{job_id}:download?alt=media",
                                        "mimeType": "video/mp4",
                                    }
                                }
                            ]
                        },
                    },
                }
            )
        if st == "failed":
            return jsonify(
                {
                    "name": op_name,
                    "done": True,
                    "error": {"code": 500, "message": "Video generation failed", "status": "INTERNAL"},
                }
            )
        return jsonify({"name": op_name, "done": False})

    @app.get("/v1beta/files/<path:file_action>")
    def gemini_file_download(file_action: str):
        ok, _ = authenticate()
        if not ok:
            return google_error("Invalid API key", 401)
        job_id = file_action.split(":", 1)[0].split("/", 1)[0].strip()
        base = public_base_url()
        code, res, cache_hit = coordinator.resolve_video_file(job_id, base)
        if code != 200 or not isinstance(res, Path):
            msg = (res.get("error") or {}).get("message", "Video error") if isinstance(res, dict) else "Video error"
            return google_error(msg, code)
        resp = send_file(
            res,
            mimetype=mimetypes.guess_type(res.name)[0] or "video/mp4",
            conditional=True,
        )
        resp.headers["X-Flow-Cache"] = "HIT" if cache_hit else "MISS"
        return resp

    return app


def main() -> None:
    import sys
    from waitress import serve

    logs_dir = Path(__file__).resolve().parents[1] / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    sys.stdout = open(logs_dir / "hub.out.log", "a", encoding="utf-8", buffering=1, errors="replace")
    sys.stderr = open(logs_dir / "hub.err.log", "a", encoding="utf-8", buffering=1, errors="replace")
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    cfg = load_hub_config()
    logging.info(
        "hub.startup host=%s port=%s nodes=%s cache_ttl_s=%s",
        cfg.host,
        cfg.port,
        [n.node_id for n in cfg.nodes if n.enabled],
        cfg.cache_ttl_seconds,
    )
    serve(create_hub_app(cfg, start_background=True), host=cfg.host, port=cfg.port, threads=16)


if __name__ == "__main__":
    main()

"""LAN-accessible Web Test Console for Flow Image & Video Generation.

Runs on `0.0.0.0:18120` (default) so any browser on the local network (Mac, Windows, mobile)
can test image & video generation across all protocols (OpenAI, a6api, Gemini Official)
against either the Cloud Unified Gateway or the local Flow Adapter node, view live dual-node
browser slots/quotas, inspect raw JSON payloads, and play/download generated media.
"""
from __future__ import annotations

from dataclasses import dataclass
import json
import logging
import os
from pathlib import Path
import re
import socket
import time
from typing import Any, Iterable
from urllib.parse import urlsplit

from flask import Flask, Response, jsonify, request
import requests

from .api_docs import register_docs_routes
from .gemini_image import (
    EXTENDED_ASPECT_IMAGE_MODELS,
    FLOW_IMAGE_MODEL_LABELS,
    IMAGE_MODEL_MAX_REFERENCES,
    IMAGE_SIZE_SUPPORTED_MODELS,
    SUPPORTED_IMAGE_ASPECTS,
    SUPPORTED_IMAGE_MODELS,
    SUPPORTED_IMAGE_SIZES,
    SUPPORTED_THINKING_LEVELS,
    THINKING_LEVEL_SUPPORTED_MODELS,
    _EXTENDED_ASPECTS,
)
from .gemini_video import OFFICIAL_VEO_MODEL_ALIASES, SUPPORTED_VIDEO_MODELS

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
CONSOLE_CONFIG_PATH = DATA_DIR / "test-console.json"
ADAPTER_CONFIG_PATH = DATA_DIR / "adapter.json"
FRPC_CONFIG_PATH = DATA_DIR / "frpc.toml"
UI_HTML_PATH = Path(__file__).resolve().parent / "test_console_ui.html"

_ALLOWED_API_PREFIXES = (
    "/v1/",
    "/v1beta/",
    "/videos",
    "/video/",
    "/images",
    "/chat/",
    "/models",
    "/health",
    "/ready",
)

_FLOW_JOB_ID_RE = re.compile(r"(flow-[a-z0-9_-]{1,24}-[0-9a-f]{32})")


@dataclass(frozen=True)
class ConsoleSettings:
    host: str = "0.0.0.0"
    port: int = 18120
    cloud_base_url: str = ""
    cloud_api_key: str = ""
    local_base_url: str = "http://127.0.0.1:18110"
    local_api_key: str = ""
    cluster_database_url: str = ""
    cluster_secret: str = ""
    hub_internal_url: str = ""


def _mask_secret(secret: str) -> str:
    s = (secret or "").strip()
    if not s:
        return ""
    if len(s) <= 12:
        return s[:3] + "***"
    return f"{s[:9]}...{s[-4:]}"


def _discover_lan_ipv4s() -> list[str]:
    ips: list[str] = []
    try:
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
            sock.connect(("192.168.1.1", 80))
            primary = sock.getsockname()[0]
            if primary and not primary.startswith("127."):
                ips.append(primary)
    except OSError:
        pass
    try:
        host_ips = socket.gethostbyname_ex(socket.gethostname())[2]
        for ip in host_ips:
            if ip and not ip.startswith("127.") and ip not in ips:
                ips.append(ip)
    except OSError:
        pass
    return ips or ["127.0.0.1"]


def load_console_settings(
    console_cfg_path: Path | None = None,
    adapter_cfg_path: Path | None = None,
) -> ConsoleSettings:
    c_path = console_cfg_path or Path(
        os.getenv("FLOW_TEST_CONSOLE_CONFIG", str(CONSOLE_CONFIG_PATH))
    )
    a_path = adapter_cfg_path or Path(
        os.getenv("FLOW_ADAPTER_CONFIG", str(ADAPTER_CONFIG_PATH))
    )

    raw_console: dict[str, Any] = {}
    if c_path.is_file():
        try:
            raw_console = json.loads(c_path.read_text(encoding="utf-8"))
        except Exception:
            raw_console = {}

    raw_adapter: dict[str, Any] = {}
    if a_path.is_file():
        try:
            raw_adapter = json.loads(a_path.read_text(encoding="utf-8"))
        except Exception:
            raw_adapter = {}

    adapter_port = int(raw_adapter.get("port") or 18110)
    local_keys = [
        str(k).strip()
        for k in (raw_adapter.get("universal_keys") or ())
        if str(k).strip()
    ]
    if not local_keys:
        for acc in raw_adapter.get("accounts") or ():
            tok = str(acc.get("token") or "").strip()
            if tok:
                local_keys.append(tok)
                break

    cloud_url = str(
        os.getenv("FLOW_TEST_CONSOLE_CLOUD_URL")
        or raw_console.get("cloud_base_url")
        or ""
    ).strip().rstrip("/")
    if not cloud_url and FRPC_CONFIG_PATH.is_file():
        try:
            txt = FRPC_CONFIG_PATH.read_text(encoding="utf-8")
            m = re.search(r'serverAddr\s*=\s*"([^"]+)"', txt)
            if m:
                cloud_url = f"https://{m.group(1).strip()}"
        except Exception:
            pass

    env_local_url = os.getenv("FLOW_TEST_CONSOLE_LOCAL_URL")
    if env_local_url is not None:
        resolved_local_url = env_local_url.strip().rstrip("/")
    elif "local_base_url" in raw_console:
        resolved_local_url = str(raw_console.get("local_base_url") or "").strip().rstrip("/")
    else:
        resolved_local_url = f"http://127.0.0.1:{adapter_port}"

    return ConsoleSettings(
        host=str(os.getenv("FLOW_TEST_CONSOLE_HOST") or raw_console.get("host") or "0.0.0.0"),
        port=int(os.getenv("FLOW_TEST_CONSOLE_PORT") or raw_console.get("port") or 18120),
        cloud_base_url=cloud_url,
        cloud_api_key=str(
            os.getenv("FLOW_TEST_CONSOLE_CLOUD_KEY")
            or raw_console.get("cloud_api_key")
            or ""
        ).strip(),
        local_base_url=resolved_local_url,
        local_api_key=str(
            os.getenv("FLOW_TEST_CONSOLE_LOCAL_KEY")
            or raw_console.get("local_api_key")
            or (local_keys[0] if local_keys else "")
        ).strip(),
        cluster_database_url=str(
            os.getenv("FLOW_CLUSTER_DATABASE_URL")
            or raw_console.get("cluster_database_url")
            or raw_adapter.get("cluster_database_url")
            or ""
        ).strip(),
        cluster_secret=str(
            os.getenv("FLOW_CLUSTER_SECRET")
            or raw_console.get("cluster_secret")
            or raw_adapter.get("cluster_secret")
            or ""
        ).strip(),
        hub_internal_url=str(
            os.getenv("FLOW_TEST_CONSOLE_HUB_URL")
            or raw_console.get("hub_internal_url")
            or ""
        ).strip().rstrip("/"),
    )


def is_allowed_api_path(path: str) -> bool:
    clean = (path or "").strip()
    if not clean.startswith("/") or clean.startswith("//") or ".." in clean:
        return False
    path_only = clean.split("?", 1)[0]
    return any(path_only == p.rstrip("/") or path_only.startswith(p) for p in _ALLOWED_API_PREFIXES)


def _query_cluster_state(dsn: str) -> dict[str, Any]:
    """Read-only snapshot of `cluster_nodes`, `cluster_profiles`, and recent `cluster_jobs`."""
    if not dsn:
        return {"enabled": False, "nodes": [], "profiles": [], "recent_jobs": []}

    from .cluster_store import ClusterDB, NODE_HEARTBEAT_TTL_S

    now = time.time()
    db = ClusterDB(dsn)
    nodes_rows = db.fetchall(
        """
        SELECT node_id, host, port, platform, accounts_count, last_heartbeat
        FROM cluster_nodes
        ORDER BY node_id
        """
    )
    node_online_map: dict[str, bool] = {}
    nodes: list[dict[str, Any]] = []
    for nid, host, port, plat, acc_cnt, hb in nodes_rows:
        age_s = max(0.0, now - float(hb))
        online = age_s < NODE_HEARTBEAT_TTL_S
        node_online_map[str(nid)] = online
        nodes.append(
            {
                "node_id": str(nid),
                "host": str(host),
                "port": int(port),
                "platform": str(plat),
                "accounts_count": int(acc_cnt),
                "online": online,
                "heartbeat_age_s": round(age_s, 1),
            }
        )

    prof_rows = db.fetchall(
        """
        SELECT node_id, profile_id, name, project_id, schedulable, cooldown_until, quota_json, updated_at
        FROM cluster_profiles
        ORDER BY node_id, profile_id
        """
    )
    profiles: list[dict[str, Any]] = []
    for nid, pid, name, proj, sched, cd_until, q_json, up_at in prof_rows:
        # Filter out legacy template placeholder profiles (e.g. 368075/368076) not updated recently
        if int(pid) >= 300000 and (now - float(up_at)) > 3600:
            continue
        quota = None
        if q_json:
            try:
                quota = json.loads(str(q_json))
            except Exception:
                quota = None
        cd_rem = max(0.0, float(cd_until or 0.0) - now)
        profiles.append(
            {
                "node_id": str(nid),
                "node_online": node_online_map.get(str(nid), False),
                "profile_id": int(pid),
                "name": str(name),
                "project_id": str(proj or ""),
                "schedulable": bool(sched) and node_online_map.get(str(nid), False),
                "raw_schedulable": bool(sched),
                "cooldown_remaining_s": round(cd_rem, 1),
                "quota": quota,
                "updated_age_s": round(max(0.0, now - float(up_at)), 1),
            }
        )

    job_rows = db.fetchall(
        """
        SELECT job_id, node_id, profile_id, status, progress, created_at, updated_at,
               error_category, error, payload_json
        FROM cluster_jobs
        ORDER BY created_at DESC
        LIMIT 25
        """
    )
    recent_jobs: list[dict[str, Any]] = []
    for jid, nid, pid, st, prog, c_at, u_at, err_cat, err_txt, p_json in job_rows:
        req_meta: dict[str, Any] = {}
        timings: dict[str, Any] = {}
        try:
            parsed = json.loads(str(p_json))
            req_meta = parsed.get("request") or {}
            timings = parsed.get("timings") or {}
        except Exception:
            pass
        recent_jobs.append(
            {
                "job_id": str(jid),
                "node_id": str(nid),
                "profile_id": int(pid),
                "status": str(st),
                "progress": int(prog or 0),
                "created_at": int(c_at),
                "updated_at": int(u_at),
                "model": str(req_meta.get("requested_model") or req_meta.get("model") or "omni-1.2-flash"),
                "duration": req_meta.get("duration"),
                "aspect_ratio": req_meta.get("aspect_ratio"),
                "mode": req_meta.get("mode"),
                "prompt": str(req_meta.get("prompt") or "")[:180],
                "error_category": err_cat,
                "error": err_txt,
                "timings": timings,
            }
        )

    return {
        "enabled": True,
        "nodes": nodes,
        "profiles": profiles,
        "recent_jobs": recent_jobs,
    }


def create_console_app(settings: ConsoleSettings | None = None) -> Flask:
    cfg = settings or load_console_settings()
    app = Flask(__name__)
    register_docs_routes(app)
    http = requests.Session()
    http.trust_env = False  # Always connect directly to LAN / Cloud IP without local VPN proxy interference

    def resolve_target(
        target_kind: str,
        custom_base_url: str = "",
        custom_api_key: str = "",
    ) -> tuple[str, str]:
        kind = (target_kind or "cloud").strip().lower()
        override_key = (custom_api_key or "").strip()
        if kind == "local":
            base = cfg.local_base_url
            key = override_key or cfg.local_api_key
        elif kind == "custom":
            base = (custom_base_url or "").strip().rstrip("/")
            parsed = urlsplit(base)
            if parsed.scheme not in {"http", "https"} or not parsed.netloc:
                raise ValueError("自定义接口地址必须以 http:// 或 https:// 开头")
            key = override_key
        else:
            base = cfg.cloud_base_url or cfg.local_base_url
            key = override_key or (cfg.cloud_api_key if cfg.cloud_base_url else cfg.local_api_key)
        if not base:
            raise ValueError("目标网关地址未配置")
        return base, key

    @app.get("/")
    def index() -> Response:
        html = UI_HTML_PATH.read_text(encoding="utf-8")
        return Response(html, mimetype="text/html; charset=utf-8")

    @app.get("/health")
    def health():
        return jsonify({"status": "ok", "service": "flow-test-console", "port": cfg.port})

    @app.get("/api/console/meta")
    def console_meta():
        lan_ips = _discover_lan_ipv4s()
        lan_urls = [f"http://{ip}:{cfg.port}" for ip in lan_ips]
        default_target = "cloud" if cfg.cloud_base_url else "local"
        return jsonify(
            {
                "lan_urls": lan_urls,
                "default_target": default_target,
                "targets": {
                    "cloud": {
                        "available": bool(cfg.cloud_base_url),
                        "label": f"云端统一集群网关 ({cfg.cloud_base_url or '未配置'})",
                        "base_url": cfg.cloud_base_url,
                        "has_default_key": bool(cfg.cloud_api_key),
                        "masked_key": _mask_secret(cfg.cloud_api_key),
                    },
                    "local": {
                        "available": bool(cfg.local_base_url),
                        "label": f"本机 Mac 节点直连 ({cfg.local_base_url})",
                        "base_url": cfg.local_base_url,
                        "has_default_key": bool(cfg.local_api_key),
                        "masked_key": _mask_secret(cfg.local_api_key),
                    },
                },
                "image_models": [
                    {
                        "id": m,
                        "flow_label": FLOW_IMAGE_MODEL_LABELS[m],
                        "max_references": IMAGE_MODEL_MAX_REFERENCES.get(m, 10),
                        "image_sizes": list(SUPPORTED_IMAGE_SIZES) if m in IMAGE_SIZE_SUPPORTED_MODELS else [],
                        "thinking_levels": list(SUPPORTED_THINKING_LEVELS) if m in THINKING_LEVEL_SUPPORTED_MODELS else [],
                        "aspects": [
                            a
                            for a in SUPPORTED_IMAGE_ASPECTS
                            if m in EXTENDED_ASPECT_IMAGE_MODELS or a not in _EXTENDED_ASPECTS
                        ],
                    }
                    for m in SUPPORTED_IMAGE_MODELS
                ],
                "video_models": [
                    {"id": "omni-1.2-flash", "label": "omni-1.2-flash（默认，3~15秒整数 / 首尾帧 / 多参考图）"},
                    {"id": "gemini-omni-1.2-flash", "label": "gemini-omni-1.2-flash（映射至 omni-1.2-flash）"},
                    {"id": "gemini-omni-1.1-flash", "label": "gemini-omni-1.1-flash（映射至 omni-1.2-flash）"},
                    *[
                        {"id": alias, "label": f"{alias}（Gemini 官方 Veo 别名）"}
                        for alias in OFFICIAL_VEO_MODEL_ALIASES
                        if not alias.startswith("gemini-omni-")
                    ],
                    {"id": "omni-flash", "label": "omni-flash（4 / 6 / 8 / 10 秒）"},
                ],
                "supported_video_models_raw": list(SUPPORTED_VIDEO_MODELS),
            }
        )

    @app.get("/api/console/cluster")
    def console_cluster():
        try:
            data = _query_cluster_state(cfg.cluster_database_url)
        except Exception as exc:
            data = {
                "enabled": bool(cfg.cluster_database_url),
                "error": str(exc)[:240],
                "nodes": [],
                "profiles": [],
                "recent_jobs": [],
            }

        # Merge live Cloud Hub overview so off-site remote nodes & Cloud-hosted console show full state!
        hub_admin_base = (cfg.hub_internal_url or cfg.cloud_base_url).rstrip("/")
        if hub_admin_base and cfg.cluster_secret:
            try:
                ov_resp = http.get(
                    f"{hub_admin_base}/v1/cluster/overview",
                    headers={"X-Cluster-Secret": cfg.cluster_secret},
                    timeout=(4.0, 10.0),
                )
                if ov_resp.status_code == 200:
                    ov = ov_resp.json()
                    hub_nodes = ov.get("nodes") or {}
                    data["enabled"] = True
                    data.pop("error", None)
                    nodes_by_id = {n["node_id"]: n for n in data.get("nodes") or ()}
                    profs_by_key = {(p["node_id"], int(p["profile_id"])): p for p in data.get("profiles") or ()}
                    for nid, ninfo in hub_nodes.items():
                        snap = ninfo.get("snapshot") or {}
                        online = bool(ninfo.get("online"))
                        nodes_by_id[nid] = {
                            "node_id": nid,
                            "host": nodes_by_id.get(nid, {}).get("host", "frp-tunnel"),
                            "port": 18110,
                            "platform": nodes_by_id.get(nid, {}).get("platform", ""),
                            "accounts_count": int(snap.get("accounts_total") or len(snap.get("profiles") or ())),
                            "online": online,
                            "heartbeat_age_s": 0.0 if online else 999.0,
                        }
                        for sp in snap.get("profiles") or ():
                            pid = int(sp.get("profile_id", -1))
                            profs_by_key[(nid, pid)] = {
                                "node_id": nid,
                                "node_online": online,
                                "profile_id": pid,
                                "name": str(sp.get("name") or f"[{nid.upper()}] Flow {pid}"),
                                "project_id": str(sp.get("project_id") or ""),
                                "schedulable": bool(sp.get("schedulable")) and online,
                                "raw_schedulable": bool(sp.get("remote_schedulable", sp.get("schedulable"))),
                                "cooldown_remaining_s": float(sp.get("cooldown_remaining_s") or 0.0),
                                "quota": sp.get("quota"),
                                "updated_age_s": 0.0,
                            }
                    data["nodes"] = sorted(nodes_by_id.values(), key=lambda x: x["node_id"])
                    data["profiles"] = sorted(profs_by_key.values(), key=lambda x: (x["node_id"], x["profile_id"]))
                    jobs_by_id = {j["job_id"]: j for j in data.get("recent_jobs") or ()}
                    for hj in ov.get("recent_jobs") or ():
                        jid = str(hj.get("job_id") or "")
                        if jid and jid not in jobs_by_id:
                            jobs_by_id[jid] = hj
                    data["recent_jobs"] = sorted(
                        jobs_by_id.values(),
                        key=lambda x: int(x.get("created_at") or 0),
                        reverse=True,
                    )[:25]
            except Exception:
                pass
        return jsonify(data)

    @app.get("/api/console/node-logs/<node_id>")
    def console_node_logs(node_id: str):
        clean_id = re.sub(r"[^a-zA-Z0-9_-]", "", (node_id or "").strip().lower())
        if not clean_id:
            return jsonify({"ok": False, "error": "invalid node_id"}), 400
        hub_admin_base = (cfg.hub_internal_url or cfg.cloud_base_url).rstrip("/")
        if not hub_admin_base or not cfg.cluster_secret:
            return jsonify({"ok": False, "error": "未配置云端集群密钥，无法拉取穿透节点日志"}), 400
        lines = max(20, min(300, int(request.args.get("lines") or 120)))
        try:
            r = http.get(
                f"{hub_admin_base}/v1/cluster/nodes/{clean_id}/diagnostics",
                params={"lines": lines},
                headers={"X-Cluster-Secret": cfg.cluster_secret},
                timeout=(5.0, 20.0),
            )
            if r.status_code != 200:
                return jsonify({"ok": False, "status_code": r.status_code, "error": r.text[:400]}), 200
            return jsonify({"ok": True, "diagnostics": r.json()})
        except Exception as exc:
            return jsonify({"ok": False, "error": str(exc)}), 200

    @app.post("/api/console/proxy")
    def console_proxy():
        envelope = request.get_json(silent=True)
        if not isinstance(envelope, dict):
            return jsonify({"ok": False, "error": "请求体必须是 JSON"}), 400

        method = str(envelope.get("method") or "GET").strip().upper()
        if method not in {"GET", "POST"}:
            return jsonify({"ok": False, "error": f"不支持的 HTTP 方法: {method}"}), 400

        api_path = str(envelope.get("path") or "").strip()
        if not is_allowed_api_path(api_path):
            return jsonify({"ok": False, "error": f"不允许代理的路径: {api_path}"}), 400

        try:
            base_url, api_key = resolve_target(
                str(envelope.get("target") or "cloud"),
                str(envelope.get("custom_base_url") or ""),
                str(envelope.get("custom_api_key") or ""),
            )
        except ValueError as exc:
            return jsonify({"ok": False, "error": str(exc)}), 400

        auth_style = str(envelope.get("auth_style") or "bearer").strip().lower()
        out_headers: dict[str, str] = {"Accept": "application/json"}
        masked_headers: dict[str, str] = {"Accept": "application/json"}
        if api_key:
            if auth_style == "x-goog-api-key":
                out_headers["x-goog-api-key"] = api_key
                masked_headers["x-goog-api-key"] = _mask_secret(api_key)
            else:
                out_headers["Authorization"] = f"Bearer {api_key}"
                masked_headers["Authorization"] = f"Bearer {_mask_secret(api_key)}"

        extra_hdrs = envelope.get("headers")
        if isinstance(extra_hdrs, dict):
            for k, v in extra_hdrs.items():
                ks = str(k).strip()
                vs = str(v).strip()
                if ks and vs and ks.lower() not in {"host", "authorization", "x-goog-api-key"}:
                    out_headers[ks] = vs
                    masked_headers[ks] = vs

        body = envelope.get("body")
        target_url = f"{base_url}{api_path}"
        t0 = time.monotonic()
        try:
            resp = http.request(
                method=method,
                url=target_url,
                headers=out_headers,
                json=body if method == "POST" and body is not None else None,
                timeout=(8.0, 310.0),
            )
        except Exception as exc:
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            return (
                jsonify(
                    {
                        "ok": False,
                        "status_code": 502,
                        "elapsed_ms": elapsed_ms,
                        "resolved_url": target_url,
                        "request_headers_masked": masked_headers,
                        "error": f"{type(exc).__name__}: {exc}",
                    }
                ),
                200,
            )

        elapsed_ms = int((time.monotonic() - t0) * 1000)
        # Fallback to local Mac node if querying a local Mac job that was not created via Sub2API Redis
        if (
            resp.status_code == 404
            and method == "GET"
            and str(envelope.get("target") or "cloud") == "cloud"
            and cfg.local_base_url
            and "flow-mac-" in api_path
        ):
            try:
                local_hdrs = {"Accept": "application/json"}
                if cfg.local_api_key:
                    local_hdrs["Authorization"] = f"Bearer {cfg.local_api_key}"
                alt = http.get(f"{cfg.local_base_url}{api_path}", headers=local_hdrs, timeout=(3.0, 20.0))
                if alt.status_code == 200:
                    resp = alt
                    target_url = f"{cfg.local_base_url}{api_path} (本机回退命中)"
            except Exception:
                pass

        resp_json = None
        resp_text = ""
        try:
            resp_json = resp.json()
        except Exception:
            resp_text = resp.text[:4000]

        return jsonify(
            {
                "ok": 200 <= resp.status_code < 300,
                "status_code": resp.status_code,
                "elapsed_ms": elapsed_ms,
                "resolved_url": target_url,
                "request_headers_masked": masked_headers,
                "response_json": resp_json,
                "response_text": resp_text,
            }
        )

    @app.get("/api/console/media")
    def console_media():
        api_path = str(request.args.get("path") or "").strip()
        if not is_allowed_api_path(api_path):
            return jsonify({"error": "不允许访问的媒体路径"}), 400

        target_kind = str(request.args.get("target") or "cloud")
        try:
            base_url, api_key = resolve_target(
                target_kind,
                str(request.args.get("custom_base_url") or ""),
                str(request.args.get("custom_api_key") or ""),
            )
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

        hdrs: dict[str, str] = {}
        if api_key:
            if "/v1beta/" in api_path:
                hdrs["x-goog-api-key"] = api_key
            else:
                hdrs["Authorization"] = f"Bearer {api_key}"
        range_hdr = request.headers.get("Range")
        if range_hdr:
            hdrs["Range"] = range_hdr

        upstream = None
        m_job = _FLOW_JOB_ID_RE.search(api_path)
        if target_kind == "cloud" and cfg.local_base_url and m_job:
            # Fast LAN shortcut: if this video job was executed on the local Mac node
            # (including cross-node failovers like `flow-win-...` executed on `mac`),
            # stream directly from local loopback (<20ms) instead of round-tripping
            # multi-MB MP4s down through the Cloud VPS's public outbound link.
            try:
                local_hdrs: dict[str, str] = {"X-Flow-Local-Only": "1"}
                if cfg.local_api_key:
                    local_hdrs["Authorization"] = f"Bearer {cfg.local_api_key}"
                if range_hdr:
                    local_hdrs["Range"] = range_hdr
                cand = http.get(
                    f"{cfg.local_base_url}/v1/videos/{m_job.group(1)}/content",
                    headers=local_hdrs,
                    stream=True,
                    timeout=(1.5, 60.0),
                )
                if cand.status_code < 400:
                    upstream = cand
                else:
                    cand.close()
            except Exception:
                upstream = None

        if upstream is None:
            upstream = http.get(f"{base_url}{api_path}", headers=hdrs, stream=True, timeout=(8.0, 240.0))

        if upstream.status_code >= 400:
            body_bytes = upstream.content[:2048]
            ct = upstream.headers.get("Content-Type", "application/json")
            status_code = upstream.status_code
            upstream.close()
            return Response(body_bytes, status=status_code, content_type=ct)

        def generate() -> Iterable[bytes]:
            try:
                for chunk in upstream.iter_content(chunk_size=256 * 1024):
                    if chunk:
                        yield chunk
            finally:
                upstream.close()

        passthrough_headers: dict[str, str] = {}
        for h_name in ("Content-Type", "Content-Length", "Content-Range", "Accept-Ranges", "X-Flow-Cache"):
            val = upstream.headers.get(h_name)
            if val:
                passthrough_headers[h_name] = val

        if request.args.get("download") == "1":
            fname = Path(api_path.split("?", 1)[0]).name
            if fname in {"content", "download"} or ":" in fname:
                m = _FLOW_JOB_ID_RE.search(api_path)
                fname = f"{m.group(1)}.mp4" if m else f"flow-video-{int(time.time())}.mp4"
            passthrough_headers["Content-Disposition"] = f'attachment; filename="{fname}"'

        return Response(
            generate(),
            status=upstream.status_code,
            headers=passthrough_headers,
            direct_passthrough=True,
        )

    return app


def main() -> None:
    import sys
    from waitress import serve

    logs_dir = ROOT / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    if os.getenv("FLOW_TEST_CONSOLE_FOREGROUND") != "1":
        sys.stdout = open(logs_dir / "console.out.log", "a", encoding="utf-8", buffering=1, errors="replace")
        sys.stderr = open(logs_dir / "console.err.log", "a", encoding="utf-8", buffering=1, errors="replace")
    logging.basicConfig(
        stream=sys.stdout,
        level=logging.INFO,
        format="%(asctime)s [%(levelname)-8s] %(message)s",
        datefmt="%Y-%m-%d %H:%M:%S",
        force=True,
    )
    cfg = load_console_settings()
    lan_ips = _discover_lan_ipv4s()
    logging.info(
        "flow.console.startup host=%s port=%s lan_urls=%s cloud=%s local=%s",
        cfg.host,
        cfg.port,
        [f"http://{ip}:{cfg.port}" for ip in lan_ips],
        cfg.cloud_base_url,
        cfg.local_base_url,
    )
    serve(create_console_app(cfg), host=cfg.host, port=cfg.port, threads=12)


if __name__ == "__main__":
    main()

from __future__ import annotations

from dataclasses import dataclass
import json
import os
from pathlib import Path
import secrets
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DEFAULT_HUB_CONFIG_PATH = ROOT / "data" / "hub.json"


@dataclass(frozen=True)
class NodeTarget:
    node_id: str
    base_url: str
    enabled: bool = True


@dataclass(frozen=True)
class RegisteredAccount:
    node_id: str
    profile_id: int
    token: str
    name: str
    sub2api_account_id: int | None = None
    schedulable: bool = True


@dataclass(frozen=True)
class HubConfig:
    host: str
    port: int
    cluster_secret: str
    nodes: tuple[NodeTarget, ...]
    accounts: tuple[RegisteredAccount, ...] = ()
    universal_keys: tuple[str, ...] = ()
    db_path: Path = ROOT / "data" / "hub.sqlite3"
    cache_dir: Path = ROOT / "data" / "hub-video-cache"
    cache_ttl_seconds: int = 86400  # 24 hours
    cache_max_bytes: int = 30 * 1024 * 1024 * 1024  # 30 GiB
    node_poll_interval_seconds: float = 3.0
    node_connect_timeout_seconds: float = 5.0
    node_request_timeout_seconds: float = 20.0
    node_submit_timeout_seconds: float = 20.0
    node_download_timeout_seconds: float = 180.0
    max_pending_jobs_per_profile: int = 4
    enable_cross_node_failover: bool = True
    sub2api_base_url: str = ""
    sub2api_env_path: Path | None = None
    public_base_url: str = ""
    image_generation_enabled: bool = False
    remove_watermark: bool = True

    def node_map(self) -> dict[str, NodeTarget]:
        return {n.node_id: n for n in self.nodes if n.enabled}

    def account_for_token(self, token: str) -> RegisteredAccount | None:
        if not token:
            return None
        return next(
            (a for a in self.accounts if a.token and secrets.compare_digest(a.token, token)),
            None,
        )

    def is_universal_key(self, token: str) -> bool:
        if not token:
            return False
        env_key = os.getenv("FLOW_HUB_API_KEY", "").strip()
        if env_key and secrets.compare_digest(env_key, token):
            return True
        return any(k and secrets.compare_digest(k, token) for k in self.universal_keys)


def load_hub_config(path: Path | None = None) -> HubConfig:
    cfg_path = path or Path(os.getenv("FLOW_HUB_CONFIG", str(DEFAULT_HUB_CONFIG_PATH)))
    raw: dict[str, Any] = json.loads(cfg_path.read_text(encoding="utf-8"))
    nodes = tuple(
        NodeTarget(
            node_id=str(item["node_id"]).strip().lower(),
            base_url=str(item["base_url"]).strip().rstrip("/"),
            enabled=bool(item.get("enabled", True)),
        )
        for item in (raw.get("nodes") or ())
    )
    accounts = tuple(
        RegisteredAccount(
            node_id=str(item["node_id"]).strip().lower(),
            profile_id=int(item["profile_id"]),
            token=str(item["token"]).strip(),
            name=str(item.get("name") or f"[{item['node_id']}] Flow {item['profile_id']}"),
            sub2api_account_id=(
                int(item["sub2api_account_id"])
                if item.get("sub2api_account_id") is not None
                else None
            ),
            schedulable=bool(item.get("schedulable", True)),
        )
        for item in (raw.get("accounts") or ())
    )
    sub2api_env_raw = os.getenv("FLOW_SUB2API_ENV") or raw.get("sub2api_env_path") or ""
    sub2api_env = Path(str(sub2api_env_raw)).expanduser() if str(sub2api_env_raw).strip() else None
    return HubConfig(
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 18100)),
        cluster_secret=str(
            os.getenv("FLOW_CLUSTER_SECRET") or raw.get("cluster_secret") or ""
        ).strip(),
        nodes=nodes,
        accounts=accounts,
        universal_keys=tuple(
            str(k).strip() for k in (raw.get("universal_keys") or ()) if str(k).strip()
        ),
        db_path=Path(str(raw.get("db_path") or (ROOT / "data" / "hub.sqlite3"))),
        cache_dir=Path(str(raw.get("cache_dir") or (ROOT / "data" / "hub-video-cache"))),
        cache_ttl_seconds=max(60, int(raw.get("cache_ttl_seconds", 86400))),
        cache_max_bytes=max(64 * 1024 * 1024, int(raw.get("cache_max_bytes", 30 * 1024**3))),
        node_poll_interval_seconds=max(1.0, float(raw.get("node_poll_interval_seconds", 3.0))),
        node_connect_timeout_seconds=max(
            2.0, float(raw.get("node_connect_timeout_seconds", 5.0))
        ),
        node_request_timeout_seconds=max(3.0, float(raw.get("node_request_timeout_seconds", 20.0))),
        node_submit_timeout_seconds=max(
            5.0, float(raw.get("node_submit_timeout_seconds", 20.0))
        ),
        node_download_timeout_seconds=max(
            15.0, float(raw.get("node_download_timeout_seconds", 180.0))
        ),
        max_pending_jobs_per_profile=max(
            1, int(raw.get("max_pending_jobs_per_profile", 4))
        ),
        enable_cross_node_failover=bool(raw.get("enable_cross_node_failover", True)),
        sub2api_base_url=str(
            os.getenv("FLOW_SUB2API_BASE_URL") or raw.get("sub2api_base_url") or ""
        ).strip().rstrip("/"),
        sub2api_env_path=sub2api_env,
        public_base_url=str(
            os.getenv("FLOW_PUBLIC_BASE_URL") or raw.get("public_base_url") or ""
        ).strip().rstrip("/"),
        image_generation_enabled=(
            str(os.getenv("FLOW_IMAGE_GENERATION_ENABLED")).strip().lower() in {"1", "true", "yes"}
            if os.getenv("FLOW_IMAGE_GENERATION_ENABLED") is not None
            else bool(raw.get("image_generation_enabled", False))
        ),
        remove_watermark=(
            str(os.getenv("FLOW_REMOVE_WATERMARK")).strip().lower() not in {"0", "false", "no", "off"}
            if os.getenv("FLOW_REMOVE_WATERMARK") is not None
            else bool(raw.get("remove_watermark", True))
        ),
    )

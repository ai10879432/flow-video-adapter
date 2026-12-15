from __future__ import annotations

import json
import os
import re
import secrets
from dataclasses import dataclass, replace
from pathlib import Path
import threading
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"
CONFIG_PATH = DATA_DIR / "adapter.json"
FLOW_QUOTA_TOTAL = 1050
_CONFIG_WRITE_LOCK = threading.Lock()


def flow_base_url(authuser: int | None = None) -> str:
    if authuser is not None and int(authuser) > 0:
        return f"https://flow.google.com/u/{int(authuser)}"
    return "https://flow.google.com"


def flow_project_url(project_id: str, authuser: int | None = None) -> str:
    return f"{flow_base_url(authuser)}/project/{project_id}"


def flow_clip_url(project_id: str, media_id: str, authuser: int | None = None) -> str:
    return f"{flow_project_url(project_id, authuser)}/edit/{media_id}"


@dataclass(frozen=True)
class Account:
    profile_id: int
    token: str
    name: str
    sub2api_account_id: int | None = None
    project_id: str | None = None
    quota_total: int = FLOW_QUOTA_TOTAL
    schedulable: bool = True
    backend: str = "gflow-cli"
    authuser: int | None = None

    def home_url(self) -> str:
        return f"{flow_base_url(self.authuser)}/"

    def project_url(self, project_id: str | None = None) -> str:
        return flow_project_url(str(project_id or self.project_id or ""), self.authuser)


@dataclass(frozen=True)
class Config:
    host: str
    port: int
    ixbrowser_api: str
    accounts: tuple[Account, ...]
    poll_timeout_seconds: int
    submission_timeout_seconds: int
    quota_refresh_interval_seconds: int = 60 * 60
    backend: str = "gflow-cli"
    extension_id: str = "fnmijgmnjpealnnadjpjilaanhhambeb"
    plugin_download_root: Path = DATA_DIR / "plugin-downloads"
    round_robin_bound_accounts: bool = False
    profile_cooldown_seconds: float = 180.0
    profile_cooldown_max_seconds: float = 300.0
    # Generate inside each profile's configured project instead of creating a
    # new Flow project per job (project churn is a known bot signal).
    reuse_project: bool = True
    # Per-profile submission caps (sliding windows) and new-account warm-up.
    pacing_hourly_limit: int = 6
    pacing_daily_limit: int = 60
    warmup_hourly_limit: int = 2
    warmup_successes: int = 5
    warmup_min_days: float = 2.0
    # Escalating unusual-activity cooldowns in seconds (2 h, 6 h, 24 h).
    rejection_cooldown_tiers: tuple[int, ...] = (7200, 21600, 86400)
    # Hand a job Flow refused with "unusual activity" (nothing generated, not
    # charged) to one other eligible profile, once.
    reassign_rejected_once: bool = True
    # Browser automation engine: "patchright" (default) or "playwright". Profiles listed
    # in browser_engine_profiles use patchright regardless (A/B comparison).
    browser_engine: str = "patchright"
    browser_engine_profiles: tuple[int, ...] = ()
    remove_watermark: bool = True
    universal_keys: tuple[str, ...] = ()
    node_id: str = "local"
    cluster_database_url: str = ""
    cluster_secret: str = ""
    browser_provider: str = "ixbrowser"
    hubstudio_api: str = "http://127.0.0.1:6873"
    hubstudio_app_id: str = ""
    hubstudio_private_key: str = ""
    hubstudio_app_secret: str = ""
    hubstudio_group_code: int | None = None
    hubstudio_api_key: str = ""
    hubstudio_cdp_hide: bool = False
    hubstudio_headless: bool = False
    image_generation_enabled: bool = False
    cloud_hub_url: str = ""
    cloud_direct_download: bool = True

    def engine_for(self, profile_id: int) -> str:
        if profile_id in self.browser_engine_profiles:
            return "patchright"
        return self.browser_engine if self.browser_engine in {"playwright", "patchright"} else "patchright"

    def account_for_token(self, token: str) -> Account | None:
        return next((a for a in self.accounts if secrets.compare_digest(a.token, token)), None)

    def account_for_request(self, token: str) -> Account | None:
        """Resolve a key to a usable account without opening disabled profiles.

        Sub2API can retain a key/account binding after an administrator disables
        that account. Keep the key valid, but route the request to another
        schedulable Flow account so clients do not need to rotate keys.
        """
        bound = self.account_for_token(token)
        if bound is None:
            return None
        if bound.schedulable:
            return bound
        return next(
            (account for account in self.accounts if account.schedulable and account.project_id),
            None,
        )

    def with_account_project_id(self, profile_id: int, project_id: str) -> tuple[Config, Account | None]:
        updated_account: Account | None = None
        new_accounts: list[Account] = []
        for account in self.accounts:
            if account.profile_id == profile_id:
                updated_account = replace(account, project_id=project_id)
                new_accounts.append(updated_account)
            else:
                new_accounts.append(account)
        return replace(self, accounts=tuple(new_accounts)), updated_account


def persist_account_project_id(profile_id: int, project_id: str) -> None:
    path = Path(os.getenv("FLOW_ADAPTER_CONFIG", str(CONFIG_PATH)))
    if not path.exists():
        return
    with _CONFIG_WRITE_LOCK:
        raw = json.loads(path.read_text(encoding="utf-8"))
        changed = False
        for item in raw.get("accounts", []):
            if int(item.get("profile_id", -1)) == profile_id and item.get("project_id") != project_id:
                item["project_id"] = project_id
                changed = True
        if changed:
            path.write_text(json.dumps(raw, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def _default_document() -> dict[str, Any]:
    return {
        "host": "127.0.0.1",
        "port": 18110,
        "ixbrowser_api": "http://127.0.0.1:53200",
        # Flow video generations can remain queued for more than fifteen
        # minutes.  The migrated transport starts this deadline only after
        # submit and never clicks submit again when it expires.
        "poll_timeout_seconds": 1800,
        "submission_timeout_seconds": 180,
        "round_robin_bound_accounts": False,
        "profile_cooldown_seconds": 180,
        "profile_cooldown_max_seconds": 300,
        "reuse_project": True,
        "pacing_hourly_limit": 6,
        "pacing_daily_limit": 60,
        "warmup_hourly_limit": 2,
        "warmup_successes": 5,
        "warmup_min_days": 2,
        "rejection_cooldown_tiers": [7200, 21600, 86400],
        "reassign_rejected_once": True,
        "browser_engine": "patchright",
        "browser_engine_profiles": [],
        "remove_watermark": True,
        "accounts": [
            {"profile_id": 368075, "name": "Flow Omni - gemini1", "token": secrets.token_urlsafe(32)},
            {"profile_id": 368076, "name": "Flow Omni - gemini2", "token": secrets.token_urlsafe(32)},
        ],
    }


def ensure_config() -> Path:
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not CONFIG_PATH.exists():
        CONFIG_PATH.write_text(json.dumps(_default_document(), ensure_ascii=False, indent=2), encoding="utf-8")
    return CONFIG_PATH


def _discover_cloud_hub_url(config_path: Path, raw: dict[str, Any], cluster_secret: str) -> str:
    env_val = os.getenv("FLOW_CLOUD_HUB_URL")
    if env_val is not None:
        return env_val.strip().rstrip("/")
    if "cloud_hub_url" in raw:
        return str(raw.get("cloud_hub_url") or "").strip().rstrip("/")
    if not cluster_secret:
        return ""
    cfg_dir = config_path.resolve().parent
    proj_root = cfg_dir.parent
    for candidate in (
        cfg_dir / "frpc.toml",
        proj_root / "deployment" / "frpc.toml",
        proj_root / "frpc.toml",
    ):
        if not candidate.is_file():
            continue
        try:
            txt = candidate.read_text(encoding="utf-8")
            m = re.search(r'serverAddr\s*=\s*"([^"]+)"', txt)
            if m:
                addr = m.group(1).strip()
                if addr == "154.64.246.202":
                    return "https://567531.xyz"
                if addr:
                    return f"https://{addr}".rstrip("/")
        except OSError:
            continue
    return ""


def load_config() -> Config:
    path = Path(os.getenv("FLOW_ADAPTER_CONFIG", str(ensure_config())))
    raw = json.loads(path.read_text(encoding="utf-8"))
    accounts = tuple(
        Account(
            profile_id=int(item["profile_id"]),
            token=str(item["token"]),
            name=str(item.get("name") or f"Flow {item['profile_id']}"),
            sub2api_account_id=(int(item["sub2api_account_id"]) if item.get("sub2api_account_id") else None),
            project_id=(str(item["project_id"]) if item.get("project_id") else None),
            # Flow plans used by this adapter all start with 1050 credits. Do
            # not let stale per-account config (the former 1500 value) distort
            # Sub2API's progress bar.
            quota_total=FLOW_QUOTA_TOTAL,
            schedulable=bool(item.get("schedulable", True)),
            backend=str(item.get("backend", raw.get("backend", "gflow-cli"))),
            authuser=(int(item["authuser"]) if item.get("authuser") is not None else None),
        )
        for item in raw["accounts"]
    )
    resolved_cluster_secret = str(
        os.getenv("FLOW_CLUSTER_SECRET") or raw.get("cluster_secret") or ""
    ).strip()
    resolved_provider = str(
        os.getenv("FLOW_BROWSER_PROVIDER")
        or raw.get("browser_provider")
        or (
            "hubstudio"
            if (
                ":6873" in str(raw.get("browser_api") or raw.get("hubstudio_api") or raw.get("ixbrowser_api") or "")
                or ("hubstudio_api" in raw and "ixbrowser_api" not in raw)
            )
            else "ixbrowser"
        )
    ).strip().lower()
    resolved_hs_api = str(
        os.getenv("FLOW_HUBSTUDIO_API")
        or raw.get("hubstudio_api")
        or (raw.get("browser_api") if resolved_provider == "hubstudio" else "")
        or "http://127.0.0.1:6873"
    ).rstrip("/")
    if resolved_provider == "hubstudio":
        resolved_browser_api = str(
            raw.get("browser_api")
            or raw.get("hubstudio_api")
            or (raw.get("ixbrowser_api") if ":53200" not in str(raw.get("ixbrowser_api") or "") else "")
            or resolved_hs_api
        ).rstrip("/")
    else:
        resolved_browser_api = str(
            raw.get("browser_api") or raw.get("ixbrowser_api") or "http://127.0.0.1:53200"
        ).rstrip("/")
    return Config(
        host=str(raw.get("host", "127.0.0.1")),
        port=int(raw.get("port", 18110)),
        ixbrowser_api=resolved_browser_api,
        accounts=accounts,
        poll_timeout_seconds=int(raw.get("poll_timeout_seconds", 900)),
        submission_timeout_seconds=int(raw.get("submission_timeout_seconds", 180)),
        quota_refresh_interval_seconds=max(
            60 * 60, int(raw.get("quota_refresh_interval_seconds", 60 * 60))
        ),
        backend=str(raw.get("backend", "gflow-cli")),
        extension_id=str(raw.get("extension_id", "fnmijgmnjpealnnadjpjilaanhhambeb")),
        plugin_download_root=Path(raw.get("plugin_download_root", str(DATA_DIR / "plugin-downloads"))),
        round_robin_bound_accounts=bool(raw.get("round_robin_bound_accounts", False)),
        profile_cooldown_seconds=float(raw.get("profile_cooldown_seconds", 180)),
        profile_cooldown_max_seconds=float(raw.get("profile_cooldown_max_seconds", 300)),
        reuse_project=bool(raw.get("reuse_project", True)),
        pacing_hourly_limit=max(1, int(raw.get("pacing_hourly_limit", 6))),
        pacing_daily_limit=max(1, int(raw.get("pacing_daily_limit", 60))),
        warmup_hourly_limit=max(1, int(raw.get("warmup_hourly_limit", 2))),
        warmup_successes=max(0, int(raw.get("warmup_successes", 5))),
        warmup_min_days=max(0.0, float(raw.get("warmup_min_days", 2))),
        rejection_cooldown_tiers=tuple(
            max(60, int(v)) for v in (raw.get("rejection_cooldown_tiers") or (7200, 21600, 86400))
        ),
        reassign_rejected_once=bool(raw.get("reassign_rejected_once", True)),
        browser_engine=str(raw.get("browser_engine", "patchright")).lower(),
        browser_engine_profiles=tuple(int(v) for v in raw.get("browser_engine_profiles", []) or ()),
        remove_watermark=bool(raw.get("remove_watermark", True)),
        universal_keys=tuple(
            str(k).strip()
            for k in (raw.get("universal_keys") or raw.get("api_keys") or ())
            if str(k).strip()
        ),
        node_id=str(os.getenv("FLOW_NODE_ID") or raw.get("node_id") or "local").strip() or "local",
        cluster_database_url=str(
            os.getenv("FLOW_CLUSTER_DATABASE_URL") or raw.get("cluster_database_url") or ""
        ).strip(),
        cluster_secret=resolved_cluster_secret,
        browser_provider=resolved_provider,
        hubstudio_api=resolved_hs_api,
        hubstudio_app_id=str(
            os.getenv("FLOW_HUBSTUDIO_APP_ID") or raw.get("hubstudio_app_id") or ""
        ).strip(),
        hubstudio_private_key=str(
            os.getenv("FLOW_HUBSTUDIO_PRIVATE_KEY")
            or raw.get("hubstudio_private_key")
            or raw.get("hubstudio_app_secret")
            or ""
        ).strip(),
        hubstudio_app_secret=str(
            os.getenv("FLOW_HUBSTUDIO_APP_SECRET") or raw.get("hubstudio_app_secret") or ""
        ).strip(),
        hubstudio_group_code=(
            int(gc)
            if (gc := (os.getenv("FLOW_HUBSTUDIO_GROUP_CODE") or raw.get("hubstudio_group_code")))
            not in (None, "", 0)
            else None
        ),
        hubstudio_api_key=str(
            os.getenv("FLOW_HUBSTUDIO_API_KEY") or raw.get("hubstudio_api_key") or ""
        ).strip(),
        hubstudio_cdp_hide=bool(raw.get("hubstudio_cdp_hide", False)),
        hubstudio_headless=bool(raw.get("hubstudio_headless", False)),
        image_generation_enabled=(
            str(os.getenv("FLOW_IMAGE_GENERATION_ENABLED")).strip().lower() in {"1", "true", "yes"}
            if os.getenv("FLOW_IMAGE_GENERATION_ENABLED") is not None
            else bool(raw.get("image_generation_enabled", False))
        ),
        cloud_hub_url=_discover_cloud_hub_url(path, raw, resolved_cluster_secret),
        cloud_direct_download=(
            str(os.getenv("FLOW_CLOUD_DIRECT_DOWNLOAD")).strip().lower() not in {"0", "false", "no", "off"}
            if os.getenv("FLOW_CLOUD_DIRECT_DOWNLOAD") is not None
            else bool(raw.get("cloud_direct_download", True))
        ),
    )

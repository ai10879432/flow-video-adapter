"""One-command cluster account configurator for Mac (`node_id=mac`) & Windows (`node_id=win`).

Matches the original Windows `configure_sub2api_accounts.py` workflow while targeting
the centralized Cloud Sub2API + Flow Cloud Hub architecture:
1. Opens selected local ixBrowser profile(s), verifies Google Flow sign-in, discovers/creates
   standing Flow `project_id`, and updates local `data/adapter.json`.
2. Syncs this node's `accounts[]` over SSH to Cloud Sub2API (`platform=gemini`, `type=apikey`,
   `groups=[flow, universal]`, `concurrency=1`, `extra.grok_media_eligible=true`, `Flow 1050`
   quota bar) AND `/etc/flow-hub/hub.json`, reloads `flow-cloud-hub`, and writes back
   `sub2api_account_id` into local `data/adapter.json`.
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import getpass
import json
import os
from pathlib import Path
import re
import socket
import subprocess
import sys
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from deployment.macos.bind_profile import bind_profiles
from flow_adapter.ixbrowser import IXBrowserClient


def _connect_ssh(host: str, port: int, user: str, password: str):
    import paramiko

    sock = None
    if sys.platform == "darwin":
        try:
            out = subprocess.check_output(["route", "-n", "get", host], text=True, timeout=5)
            m = re.search(r"interface:\s*(\S+)", out)
            iface = m.group(1) if m else ""
            if iface and not iface.startswith("utun"):
                s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
                s.setsockopt(socket.IPPROTO_IP, 25, socket.if_nametoindex(iface))
                s.settimeout(15)
                s.connect((host, port))
                sock = s
        except Exception:
            sock = None

    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(host, port=port, username=user, password=password, timeout=15, sock=sock)
    return ssh


def sync_local_accounts_to_cloud(
    *,
    config_path: Path,
    cloud_host: str,
    cloud_port: int,
    cloud_user: str,
    cloud_password: str,
    remote_port: int = 0,
) -> list[dict[str, Any]]:
    config = json.loads(config_path.read_text(encoding="utf-8"))
    node_id = str(config.get("node_id") or ("mac" if sys.platform == "darwin" else "win")).strip().lower()
    accounts = list(config.get("accounts") or [])
    if not accounts:
        raise RuntimeError(f"No bound accounts found in {config_path}")

    b64_payload = base64.b64encode(json.dumps(accounts, ensure_ascii=False).encode("utf-8")).decode("ascii")
    port_flag = f"--remote-port {int(remote_port)} " if int(remote_port or 0) > 0 else ""
    remote_cmd = (
        f"JSON_DATA=$(echo '{b64_payload}' | base64 -d) && "
        f"/opt/flow-cloud/flow-video-adapter/.venv/bin/python "
        f"/opt/flow-cloud/flow-video-adapter/deployment/cloud/provision_cloud_accounts.py "
        f"--hub-config /etc/flow-hub/hub.json "
        f"--sub2api-env /etc/sub2api/app.env "
        f"--node-id {node_id} "
        f"{port_flag}"
        f"--profiles-json \"$JSON_DATA\" && "
        f"systemctl restart flow-cloud-hub"
    )

    ssh = _connect_ssh(cloud_host, cloud_port, cloud_user, cloud_password)
    try:
        _, stdout, stderr = ssh.exec_command(remote_cmd, timeout=45)
        rc = stdout.channel.recv_exit_status()
        out_text = stdout.read().decode("utf-8", errors="replace").strip()
        err_text = stderr.read().decode("utf-8", errors="replace").strip()
        if rc != 0:
            raise RuntimeError(f"Cloud Sub2API sync failed (exit {rc}): {err_text or out_text}")
    finally:
        ssh.close()

    result = json.loads(out_text)
    provisioned = list(result.get("provisioned") or [])
    by_pid = {int(item["profile_id"]): int(item["sub2api_account_id"]) for item in provisioned}
    for acc in config.get("accounts", []):
        pid = int(acc["profile_id"])
        if pid in by_pid:
            acc["sub2api_account_id"] = by_pid[pid]
    config_path.write_text(json.dumps(config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return provisioned


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Bind local ixBrowser profiles and register them into Cloud Sub2API (Mac & Windows unified)."
    )
    parser.add_argument("--profiles", default="", help="Comma-separated ixBrowser/Hubstudio profile IDs")
    parser.add_argument("--node-id", default="", help="Node ID (e.g. 'mac', 'win', 'win2'); auto-detected if omitted")
    parser.add_argument("--ix-api", default="")
    parser.add_argument("--browser-api", default="", help="Local browser API URL (53200 for ixBrowser, 6873 for Hubstudio)")
    parser.add_argument("--browser-provider", choices=["ixbrowser", "hubstudio"], default="")
    parser.add_argument("--hubstudio-app-id", default="")
    parser.add_argument("--hubstudio-private-key", default="")
    parser.add_argument("--remote-port", type=int, default=0, help="FRP remotePort on cloud (e.g. 28113 for new remote node)")
    parser.add_argument("--cluster-secret", default="", help="Cluster secret when initializing a fresh standalone/remote node")
    parser.add_argument("--cloud-host", default=os.getenv("FLOW_CLOUD_HOST", "154.64.246.202"))
    parser.add_argument("--cloud-port", type=int, default=int(os.getenv("FLOW_CLOUD_PORT", "63238")))
    parser.add_argument("--cloud-user", default=os.getenv("FLOW_CLOUD_USER", "root"))
    parser.add_argument("--cloud-password", default=os.getenv("FLOW_CLOUD_SSH_PASSWORD", ""))
    parser.add_argument(
        "--sync-only",
        action="store_true",
        help="Skip ixBrowser check and sync existing accounts in data/adapter.json directly to Cloud Sub2API.",
    )
    args = parser.parse_args()

    config_path = ROOT / "data" / "adapter.json"
    existing_cfg = json.loads(config_path.read_text(encoding="utf-8")) if config_path.is_file() else {}
    node_id = (
        args.node_id.strip().lower()
        or str(existing_cfg.get("node_id") or "").strip().lower()
        or ("mac" if sys.platform == "darwin" else "win")
    )

    if not args.sync_only:
        provider = (
            args.browser_provider
            or str(existing_cfg.get("browser_provider") or "").strip().lower()
            or ("hubstudio" if ":6873" in (args.browser_api or args.ix_api) else "ixbrowser")
        )
        default_api = "http://127.0.0.1:6873" if provider == "hubstudio" else "http://127.0.0.1:53200"
        resolved_api = args.browser_api or args.ix_api or str(existing_cfg.get("ixbrowser_api") or default_api)
        raw_profiles = args.profiles.strip()
        if not raw_profiles:
            if provider == "ixbrowser":
                try:
                    ix = IXBrowserClient(resolved_api)
                    opened = ix._post("/api/v2/native-client-profile-opened-list").get("data") or []
                    print(
                        "Currently API-opened ixBrowser profile IDs:",
                        ", ".join(str(p["profile_id"]) for p in opened) or "(none)",
                    )
                except Exception as exc:
                    print(f"[WARN] Could not list opened ixBrowser profiles: {exc}")
            raw_profiles = input("Profile / containerCode IDs to bind (comma separated): ").strip()

        pids = [int(p.strip()) for p in raw_profiles.split(",") if p.strip()]
        if not pids:
            raise SystemExit("Please specify at least one profile / containerCode ID.")

        rc = asyncio.run(
            bind_profiles(
                profile_ids=pids,
                node_id=node_id,
                ix_api=resolved_api,
                db_url=str(existing_cfg.get("cluster_database_url") or ""),
                cluster_secret=str(args.cluster_secret or existing_cfg.get("cluster_secret") or ""),
                port=int(existing_cfg.get("port") or 18110),
                browser_provider=provider,
                hubstudio_app_id=str(args.hubstudio_app_id or existing_cfg.get("hubstudio_app_id") or ""),
                hubstudio_private_key=str(
                    args.hubstudio_private_key or existing_cfg.get("hubstudio_private_key") or ""
                ),
            )
        )
        if rc != 0:
            sys.exit(rc)

    cloud_password = args.cloud_password or getpass.getpass(
        f"SSH password for {args.cloud_user}@{args.cloud_host}:{args.cloud_port}: "
    )
    print(f"[SYNC] Syncing [{node_id.upper()}] accounts to Cloud Sub2API ({args.cloud_host}:18080)...")
    provisioned = sync_local_accounts_to_cloud(
        config_path=config_path,
        cloud_host=args.cloud_host,
        cloud_port=args.cloud_port,
        cloud_user=args.cloud_user,
        cloud_password=cloud_password,
        remote_port=args.remote_port,
    )
    for item in provisioned:
        print(
            f"  [OK] {item['name']} (profile_id={item['profile_id']}) -> "
            f"Sub2API Account #{item['sub2api_account_id']}"
        )
    print(
        f"\nAll done! Manage accounts & switches at http://{args.cloud_host}:18080 "
        f"(remember to restart local adapter if you added new profiles while it was running)."
    )


if __name__ == "__main__":
    main()

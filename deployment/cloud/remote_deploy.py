"""Automated SSH/SFTP deployment orchestrator for the Flow Cloud Server (Ubuntu)."""
from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import sys
import tempfile

import paramiko

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.package_source_release import build_source_archive


def _connect_ssh(host: str, port: int, user: str, password: str) -> paramiko.SSHClient:
    # Try physical interface bypass first on macOS if TUN (utun) is active, then default route.
    last_err: Exception | None = None
    if sys.platform == "darwin":
        for iface in ("en1", "en0"):
            try:
                idx = socket.if_nametoindex(iface)
            except OSError:
                continue
            sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            try:
                sock.setsockopt(socket.IPPROTO_IP, 25, idx)
                sock.settimeout(12)
                sock.connect((host, port))
                client = paramiko.SSHClient()
                client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
                client.connect(
                    host,
                    port=port,
                    username=user,
                    password=password,
                    sock=sock,
                    banner_timeout=25,
                    timeout=20,
                )
                return client
            except Exception as exc:
                last_err = exc
                sock.close()

    client = paramiko.SSHClient()
    client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    try:
        client.connect(
            host,
            port=port,
            username=user,
            password=password,
            banner_timeout=25,
            timeout=20,
        )
        return client
    except Exception as exc:
        raise RuntimeError(f"Could not SSH to {host}:{port} ({last_err or exc})") from exc


def _run_remote(ssh: paramiko.SSHClient, cmd: str, *, stream: bool = True) -> int:
    stdin, stdout, stderr = ssh.exec_command(cmd, get_pty=False)
    stdin.close()
    while True:
        line = stdout.readline()
        if not line:
            break
        if stream:
            print(line, end="", flush=True)
    rc = stdout.channel.recv_exit_status()
    if rc != 0:
        err = stderr.read().decode("utf-8", errors="replace")
        if err:
            print(err, file=sys.stderr)
    return rc


def deploy_to_cloud(host: str, port: int, user: str, password: str) -> dict[str, str]:
    with tempfile.TemporaryDirectory(prefix="flow-cloud-bundle-") as tmp:
        bundle_zip = Path(tmp) / "flow-video-adapter-source.zip"
        summary = build_source_archive(bundle_zip)
        print(f"[1/4] Built source archive ({summary['size_kib']} KiB, {summary['file_count']} files)")

        print(f"[2/4] Connecting to Cloud Server {user}@{host}:{port} ...")
        ssh = _connect_ssh(host, port, user, password)
        try:
            _run_remote(ssh, "mkdir -p /opt/flow-cloud", stream=False)
            sftp = ssh.open_sftp()
            try:
                sftp.put(str(bundle_zip), "/opt/flow-cloud/flow-video-adapter-source.zip")
            finally:
                sftp.close()

            print("[3/4] Unpacking source and running deploy_cloud_ubuntu.sh ...")
            unpack_and_run = (
                "set -e && "
                "rm -rf /opt/flow-cloud/unpack && mkdir -p /opt/flow-cloud/unpack && "
                "unzip -q /opt/flow-cloud/flow-video-adapter-source.zip -d /opt/flow-cloud/unpack && "
                "cp -rf /opt/flow-cloud/unpack/flow-video-adapter/. /opt/flow-cloud/flow-video-adapter/ && "
                "rm -rf /opt/flow-cloud/unpack && "
                "chmod +x /opt/flow-cloud/flow-video-adapter/deployment/cloud/deploy_cloud_ubuntu.sh && "
                "bash /opt/flow-cloud/flow-video-adapter/deployment/cloud/deploy_cloud_ubuntu.sh"
            )
            rc = _run_remote(ssh, unpack_and_run, stream=True)
            if rc != 0:
                raise RuntimeError(f"Remote cloud deployment exited with status {rc}")

            print("[4/4] Reading generated cluster credentials from /opt/flow-cloud/secrets.env ...")
            _, out, _ = ssh.exec_command("cat /opt/flow-cloud/secrets.env")
            raw_secrets = out.read().decode("utf-8")
            secrets_map: dict[str, str] = {}
            for line in raw_secrets.splitlines():
                if "=" in line and not line.strip().startswith("#"):
                    k, v = line.split("=", 1)
                    secrets_map[k.strip()] = v.strip()
            return secrets_map
        finally:
            ssh.close()


def main() -> None:
    parser = argparse.ArgumentParser(description="Deploy Flow Cloud Stack over SSH.")
    parser.add_argument("--host", required=True)
    parser.add_argument("--port", type=int, default=22)
    parser.add_argument("--user", default="root")
    parser.add_argument("--password", required=True)
    parser.add_argument("--write-local-frpc", action="store_true")
    args = parser.parse_args()

    creds = deploy_to_cloud(args.host, args.port, args.user, args.password)
    if args.write_local_frpc and creds.get("FRP_AUTH_TOKEN"):
        data_dir = ROOT / "data"
        data_dir.mkdir(parents=True, exist_ok=True)
        frpc_toml = data_dir / "frpc.toml"
        frpc_toml.write_text(
            f'serverAddr = "{args.host}"\n'
            f"serverPort = 7000\n"
            f'auth.method = "token"\n'
            f'auth.token = "{creds["FRP_AUTH_TOKEN"]}"\n'
            f"transport.tls.enable = true\n\n"
            f"[[proxies]]\n"
            f'name = "flow-node-mac"\n'
            f'type = "tcp"\n'
            f'localIP = "127.0.0.1"\n'
            f"localPort = 18110\n"
            f"remotePort = 28111\n",
            encoding="utf-8",
        )
        print(f"[OK] Wrote Mac frpc config to {frpc_toml}")
    print("Cloud Admin URL:", f"http://{args.host}:18080")
    print("Cloud Admin Email:", creds.get("SUB2API_ADMIN_EMAIL", ""))


if __name__ == "__main__":
    main()

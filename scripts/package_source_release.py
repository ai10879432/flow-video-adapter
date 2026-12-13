"""Build a clean, lightweight source-only release ZIP for cross-machine deployment.

Strictly excludes:
- Third-party runtimes, binaries, and cloned upstream repos (runtime/, services/, sources/)
- IXBrowser, Sub2API binaries/source, PostgreSQL, Redis, FFmpeg binaries
- All local state, databases, jobs, videos, caches, logs, and .env secrets (data/, logs/)
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import zipfile

ROOT = Path(__file__).resolve().parents[1]
ARCHIVE_PREFIX = "flow-video-adapter"

INCLUDE_DIRS = (
    "flow_adapter",
    "flow_cli",
    "flow_hub",
    "flow-token-updater",
    "deployment/source",
    "deployment/windows",
    "deployment/macos",
    "deployment/cloud",
    "deployment/windows_cluster",
    "deployment/git",
    "patches",
    "scripts",
    "tests",
)

INCLUDE_ROOT_FILES = (
    "ARCHITECTURE-TECH-CN.md",
    "DEPLOY-FROM-SCRATCH-CN.md",
    "DOWNSTREAM-API-GUIDE-CN.md",
    "DOWNSTREAM-API-GUIDE-EN.md",
    "PROJECT-AI-CN.md",
    "INTEGRATION_CN.md",
    "WINDOWS-CLUSTER-UPGRADE-GUIDE-CN.md",
    "REMOTE-HUBSTUDIO-DEPLOY-GUIDE-CN.md",
    "GIT-COLLABORATION-GUIDE-CN.md",
    ".gitignore",
    ".gitattributes",
    "README.md",
    "README-zh.md",
    "LICENSE",
    "pyproject.toml",
    "requirements.txt",
    "requirements-windows-lock.txt",
    "config.toml",
    "flow_token_server.py",
    "interactive_generate.py",
)

EXCLUDE_FILE_NAMES = frozenset(
    {
        "deploy_sub2api_video_lookup_fix.ps1",
        "direct_url.json",
    }
)

FORBIDDEN_SUFFIXES = frozenset(
    {
        ".pyc",
        ".pyo",
        ".pyd",
        ".exe",
        ".dll",
        ".so",
        ".dylib",
        ".whl",
        ".env",
        ".log",
        ".bak",
        ".tmp",
        ".mp4",
        ".sqlite",
        ".db",
        ".tsbuildinfo",
    }
)

FORBIDDEN_DIR_NAMES = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".git",
        "node_modules",
        "data",
        "logs",
        "runtime",
        "services",
        "sources",
        "dist",
        "build",
    }
)


def _should_skip(path: Path) -> bool:
    if any(part in FORBIDDEN_DIR_NAMES for part in path.parts):
        return True
    if path.name in EXCLUDE_FILE_NAMES:
        return True
    if path.suffix.lower() in FORBIDDEN_SUFFIXES:
        return True
    if path.name.startswith(".env") and not path.name.endswith((".example", ".sample")):
        return True
    return False


def _collect_files(root: Path) -> list[tuple[str, Path]]:
    collected: list[tuple[str, Path]] = []
    for rel_name in INCLUDE_ROOT_FILES:
        candidate = root / rel_name
        if not candidate.is_file():
            raise FileNotFoundError(f"Required root file missing: {candidate}")
        collected.append((rel_name, candidate))

    for folder in INCLUDE_DIRS:
        folder_path = root / folder
        if not folder_path.is_dir():
            raise FileNotFoundError(f"Required source directory missing: {folder_path}")
        for item in sorted(folder_path.rglob("*")):
            if not item.is_file():
                continue
            rel = item.relative_to(root)
            if _should_skip(rel):
                continue
            collected.append((rel.as_posix(), item))

    deduped = dict(collected)
    return sorted(deduped.items(), key=lambda kv: kv[0])


def build_source_archive(output_zip: Path, *, root: Path = ROOT) -> dict:
    output_zip = output_zip.resolve()
    output_zip.parent.mkdir(parents=True, exist_ok=True)
    if output_zip.exists():
        output_zip.unlink()

    files = _collect_files(root)

    start_here = (
        "# Google Flow 视频与图片生成集群网关（纯源码版）\n\n"
        "本压缩包仅包含本项目核心源码、补丁与自动化配置脚本，**不包含 IXBrowser、Sub2API、PostgreSQL、Redis、FFmpeg 或任何历史账号隐私数据**。\n\n"
        "## 阅读与部署顺序\n\n"
        "1. **Windows 局域网集群化改造、多协议视频兼容与 Flow 生图接入指南（联调必读）**：`WINDOWS-CLUSTER-UPGRADE-GUIDE-CN.md`\n"
        "2. **跨电脑从零部署实战手册**：`DEPLOY-FROM-SCRATCH-CN.md`\n"
        "3. **技术方案与架构白皮书**：`ARCHITECTURE-TECH-CN.md`\n"
        "4. **模块细节与维护规范**：`PROJECT-AI-CN.md`\n\n"
        "## Windows 快捷入口（先安装 Python 3.11+、IXBrowser 与 FFmpeg）\n\n"
        "- **并入云端统一调度集群（已有旧版升级）**：运行 `deployment/windows_cluster/upgrade-existing-windows.ps1`（详见 `WINDOWS-CLUSTER-UPGRADE-GUIDE-CN.md`）\n"
        "- **并入云端统一调度集群（全新部署接入）**：运行 `deployment/windows_cluster/join-cluster-windows.ps1`\n"
        "- 双击 `01-install-venv.cmd`：自动创建 `.venv` 并安装锁定的 Python 依赖（`gflow-cli==0.97.0`）\n"
        "- 双击 `02-configure-standalone.cmd`：连接本地 IXBrowser (`:53200`) 绑定 Flow 项目并生成 API Key（单机直连模式）\n"
        "- 双击 `03-start-adapter.cmd`：启动 Flow Adapter (`http://127.0.0.1:18110`)\n"
    ).encode("utf-8")

    example_config = (
        json.dumps(
            {
                "host": "127.0.0.1",
                "port": 18110,
                "ixbrowser_api": "http://127.0.0.1:53200",
                "universal_keys": [],
                "accounts": [],
                "backend": "gflow-cli",
                "poll_timeout_seconds": 1800,
                "submission_timeout_seconds": 180,
                "quota_refresh_interval_seconds": 3600,
                "profile_cooldown_seconds": 180,
                "profile_cooldown_max_seconds": 300,
                "round_robin_bound_accounts": True,
                "reuse_project": True,
                "browser_engine": "patchright",
                "remove_watermark": True,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    build_meta = (
        json.dumps(
            {
                "edition": "source-only",
                "built_at": datetime.now(timezone.utc).isoformat(),
                "gflow_cli_pinned": "0.97.0",
                "third_party_binaries_included": False,
                "ixbrowser_included": False,
                "sub2api_included": False,
                "production_data_included": False,
            },
            ensure_ascii=False,
            indent=2,
        )
        + "\n"
    ).encode("utf-8")

    cmd_wrappers = {
        "01-install-venv.cmd": (
            '@echo off\r\ncd /d "%~dp0"\r\n'
            'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\source\\install-venv.ps1"\r\n'
            "pause\r\n"
        ).encode("ascii"),
        "02-configure-standalone.cmd": (
            '@echo off\r\ncd /d "%~dp0"\r\n'
            '"%~dp0.venv\\Scripts\\python.exe" "%~dp0deployment\\source\\configure_standalone.py"\r\n'
            "pause\r\n"
        ).encode("ascii"),
        "03-start-adapter.cmd": (
            '@echo off\r\ncd /d "%~dp0"\r\n'
            'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\source\\start-adapter.ps1"\r\n'
            "pause\r\n"
        ).encode("ascii"),
        "04-git-update-and-restart.cmd": (
            '@echo off\r\ncd /d "%~dp0"\r\n'
            'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\git\\update-node.ps1"\r\n'
            "pause\r\n"
        ).encode("ascii"),
    }

    manifest_entries: list[str] = []

    def _add_bytes(zf: zipfile.ZipFile, rel_posix: str, payload: bytes) -> None:
        zf.writestr(f"{ARCHIVE_PREFIX}/{rel_posix}", payload)
        digest = hashlib.sha256(payload).hexdigest()
        manifest_entries.append(f"{digest}  {rel_posix}")

    with zipfile.ZipFile(
        output_zip, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9
    ) as zf:
        _add_bytes(zf, "START-HERE.md", start_here)
        _add_bytes(zf, "BUILD.json", build_meta)
        _add_bytes(zf, "data/adapter.example.json", example_config)
        for cmd_name, cmd_bytes in sorted(cmd_wrappers.items()):
            _add_bytes(zf, cmd_name, cmd_bytes)

        for rel_posix, src_path in files:
            raw = src_path.read_bytes()
            zf.writestr(f"{ARCHIVE_PREFIX}/{rel_posix}", raw)
            digest = hashlib.sha256(raw).hexdigest()
            manifest_entries.append(f"{digest}  {rel_posix}")

        manifest_bytes = ("\n".join(sorted(manifest_entries)) + "\n").encode("utf-8")
        zf.writestr(f"{ARCHIVE_PREFIX}/MANIFEST.sha256", manifest_bytes)

    # Strict post-build verification
    with zipfile.ZipFile(output_zip, "r") as zf:
        assert zf.testzip() is None, "Corrupted ZIP entry detected"
        names = zf.namelist()
        for name in names:
            assert name.startswith(f"{ARCHIVE_PREFIX}/"), f"Unexpected prefix: {name}"
            rel = name[len(ARCHIVE_PREFIX) + 1 :]
            parts = Path(rel).parts
            assert ".." not in parts, f"Path traversal in {name}"
            assert not any(
                p in {"runtime", "services", "sources", "logs", "__pycache__", ".git", "node_modules"}
                for p in parts
            ), f"Forbidden directory leaked into archive: {name}"
            if parts and parts[0] == "data":
                assert rel == "data/adapter.example.json", f"Live data file leaked: {name}"
            suffix = Path(rel).suffix.lower()
            assert suffix not in FORBIDDEN_SUFFIXES, f"Forbidden binary/secret suffix in {name}"

        tpl = json.loads(zf.read(f"{ARCHIVE_PREFIX}/data/adapter.example.json").decode("utf-8"))
        assert tpl["accounts"] == [] and tpl["universal_keys"] == []

    zip_sha256 = hashlib.file_digest(output_zip.open("rb"), "sha256").hexdigest()
    sha_file = output_zip.with_name(output_zip.name + ".sha256")
    sha_file.write_text(f"{zip_sha256}  {output_zip.name}\n", encoding="ascii")

    return {
        "archive": str(output_zip),
        "sha256_file": str(sha_file),
        "sha256": zip_sha256,
        "file_count": len(manifest_entries) + 1,
        "size_bytes": output_zip.stat().st_size,
        "size_kib": round(output_zip.stat().st_size / 1024, 1),
    }


def main() -> None:
    parser = argparse.ArgumentParser(description="Package pure-source Flow Video Adapter archive.")
    parser.add_argument(
        "--output",
        type=Path,
        default=ROOT / "dist" / "flow-video-adapter-source.zip",
        help="Destination .zip path",
    )
    args = parser.parse_args()
    summary = build_source_archive(args.output)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

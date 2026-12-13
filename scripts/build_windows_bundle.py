"""Build an offline Windows x64 runtime from the locally installed software.

No production data/configuration is copied. The output directory must be new.
"""
import argparse
import hashlib
import importlib.metadata
import json
import shutil
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
IGNORE = shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', '.pytest_cache', '*.log', 'direct_url.json')


def copy_tree(src, dst, ignore=IGNORE):
    shutil.copytree(src, dst, ignore=ignore)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--ixbrowser', type=Path)
    parser.add_argument('--exclude-ixbrowser', action='store_true',
                        help='Use an independently installed IXBrowser; omit its binaries.')
    parser.add_argument('--postgresql', type=Path, required=True)
    parser.add_argument('--sub2api', type=Path, required=True)
    args = parser.parse_args()
    if not args.exclude_ixbrowser and args.ixbrowser is None:
        parser.error('--ixbrowser is required unless --exclude-ixbrowser is set')
    out = args.output.resolve()
    out.mkdir(parents=True, exist_ok=False)
    for folder in ('flow_adapter', 'flow_cli', 'flow-token-updater', 'scripts', 'tests', 'deployment'):
        copy_tree(ROOT / folder, out / folder)
    for name in ('pyproject.toml', 'requirements.txt', 'uv.lock', 'LICENSE', 'README.md', 'README-zh.md',
                 'INTEGRATION_CN.md', 'config.toml', 'flow_token_server.py', 'interactive_generate.py'):
        shutil.copy2(ROOT / name, out / name)
    runtime = out / 'runtime'
    runtime.mkdir()
    base = Path(sys.base_prefix)
    for pattern in ('python*.exe', 'python*.dll', 'vcruntime*.dll', 'LICENSE.txt'):
        for path in base.glob(pattern):
            shutil.copy2(path, runtime / path.name)
    copy_tree(base / 'DLLs', runtime / 'DLLs')
    copy_tree(base / 'Lib', runtime / 'Lib', shutil.ignore_patterns('site-packages', '__pycache__', '*.pyc', 'test', 'tests', 'idlelib', 'tkinter', 'turtledemo'))
    site_packages = Path(sys.prefix) / 'Lib/site-packages'
    copy_tree(site_packages, runtime / 'Lib/site-packages', shutil.ignore_patterns('__pycache__', '*.pyc', '*.pyo', '__editable__*', 'direct_url.json'))
    (runtime / f'python{sys.version_info.major}{sys.version_info.minor}._pth').write_text(
        '.\nDLLs\nLib\nLib/site-packages\n..\nimport site\n', encoding='ascii')
    requirements = sorted(f'{d.metadata["Name"]}=={d.version}' for d in importlib.metadata.distributions()
                          if d.metadata['Name'].lower() != 'flow-cli')
    (out / 'requirements-windows-lock.txt').write_text('\n'.join(requirements) + '\n', encoding='utf-8')
    print('Runtime and Python dependencies copied.', flush=True)
    services = out / 'services'
    if not args.exclude_ixbrowser:
        copy_tree(args.ixbrowser, services / 'ixbrowser', shutil.ignore_patterns('__pycache__', '*.log', 'Uninstall*'))
    for folder in ('bin', 'lib', 'share'):
        copy_tree(args.postgresql / folder, services / 'postgresql' / folder)
    for path in args.postgresql.glob('*license*'):
        if path.is_file():shutil.copy2(path, services / 'postgresql' / path.name)
    for path in (args.postgresql / 'installer').rglob('vcredist_x64.exe'):
        shutil.copy2(path, services / 'postgresql/bin/vcredist_x64.exe')
        break
    for name in ('sub2api.exe', 'zoneinfo.zip', 'LICENSE', 'README.md', 'README_CN.md'):
        target = services / 'sub2api' / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(args.sub2api / name, target)
    if (args.sub2api / 'resources').exists():copy_tree(args.sub2api / 'resources', services / 'sub2api/resources')
    redis = services / 'redis'
    redis.mkdir()
    for path in (args.sub2api / 'redis').iterdir():
        if path.is_file() and path.suffix.lower() in ('.exe', '.dll', '.md'):
            shutil.copy2(path, redis / path.name)
    print('Sub2API, PostgreSQL and Redis copied; IXBrowser included:', not args.exclude_ixbrowser, flush=True)
    (out / 'data').mkdir()
    (out / 'logs').mkdir()
    config = dict(host='127.0.0.1', port=18110, ixbrowser_api='http://127.0.0.1:53200',
                  accounts=[], backend='gflow-cli', poll_timeout_seconds=1800, submission_timeout_seconds=180,
                  quota_refresh_interval_seconds=3600, profile_cooldown_seconds=180, profile_cooldown_max_seconds=300,
                  round_robin_bound_accounts=False)
    (out / 'data/adapter.json').write_text(json.dumps(config, indent=2), encoding='utf-8')
    shutil.copy2(ROOT / 'deployment/windows/README-DEPLOY-CN.md', out / 'README-DEPLOY-CN.md')
    for name in ('DEPLOYMENT-AI-CN.md', 'PROJECT-AI-CN.md'):
        shutil.copy2(ROOT / 'deployment/windows' / name, out / name)
    if args.exclude_ixbrowser:
        readme = out / 'README-DEPLOY-CN.md'
        text = readme.read_text(encoding='utf-8')
        text = text.replace('# Windows 完整部署包', '# Windows 部署包（不含 IXBrowser）')
        text = text.replace('、IXBrowser 程序及浏览器资源', '')
        text = text.replace('3. 双击 `open-ixbrowser.cmd`，登录 IXBrowser。',
                            '3. 本包不含 IXBrowser，也不含其浏览器内核；请先自行安装 IXBrowser，打开并登录。')
        text = text.replace('Sub2API、IXBrowser、PostgreSQL、Redis 在本包中',
                            'Sub2API、PostgreSQL、Redis 在本包中')
        text += '\n本包不含 services/ixbrowser 或 open-ixbrowser.cmd。使用自行安装的 IXBrowser，本地 API 默认地址为 http://127.0.0.1:53200。\n'
        readme.write_text(text, encoding='utf-8')
    wrappers = {
        '00-install-vc-runtime.cmd': '"%~dp0services\\postgresql\\bin\\vcredist_x64.exe" /install /passive /norestart',
        '01-check.cmd': '"%~dp0runtime\\python.exe" "%~dp0deployment\\windows\\doctor.py"',
        '02-start.cmd': 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\windows\\start-stack.ps1"',
        '03-configure-accounts.cmd': '"%~dp0runtime\\python.exe" "%~dp0deployment\\windows\\configure_accounts.py"\r\nif errorlevel 1 goto end\r\npowershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\windows\\restart-adapter.ps1"',
        '04-stop.cmd': 'powershell.exe -NoProfile -ExecutionPolicy Bypass -File "%~dp0deployment\\windows\\stop-stack.ps1"',
        'open-ixbrowser.cmd': 'start "" "%~dp0services\\ixbrowser\\ixBrowser.exe"',
        'start-adapter.cmd': '"%~dp0runtime\\python.exe" -m flow_adapter.app',
        'flow-cli.cmd': '"%~dp0runtime\\python.exe" -c "from flow_cli.cli import main; main()" %*',
        'gflow-cli.cmd': '"%~dp0runtime\\python.exe" -m gflow_cli %*',
    }
    if args.exclude_ixbrowser:
        del wrappers['open-ixbrowser.cmd']
    for name, body in wrappers.items():
        (out / name).write_bytes(('@echo off\r\ncd /d "%~dp0"\r\n' + body + '\r\n:end\r\npause\r\n').encode('ascii'))
    (out / 'BUILD.json').write_text(json.dumps(dict(built_at=datetime.now().isoformat(),
        python=sys.version, gflow_cli=importlib.metadata.version('gflow-cli'), architecture='Windows x64',
        production_data_included=False, ixbrowser_included=not args.exclude_ixbrowser), indent=2), encoding='utf-8')
    print('Bundle staged at:', out, flush=True)


if __name__ == '__main__':
    main()

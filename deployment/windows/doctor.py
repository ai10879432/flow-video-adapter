import importlib
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
modules = ['ssl', 'sqlite3', 'ctypes', 'curl_cffi', 'PIL', 'requests', 'psycopg', 'psycopg_binary',
           'playwright.async_api', 'gflow_cli', 'flask', 'waitress', 'flow_cli.cli', 'flow_adapter.app']
for name in modules:
    importlib.import_module(name)
    print('OK', name)
from playwright.async_api import async_playwright
import asyncio


async def driver():
    async with async_playwright() as pw:
        assert pw.chromium
        print('OK bundled Playwright/Node driver')


asyncio.run(driver())
print('Python:', sys.version.split()[0])
print('Runtime:', sys.executable)
print('Root:', ROOT)
if '--online' in sys.argv:
    import requests
    from flow_adapter.sub2api import Sub2APIClient
    settings = json.loads((ROOT / 'data/deployment.json').read_text(encoding='utf-8'))
    client = Sub2APIClient(base_url=f"http://127.0.0.1:{settings['sub2api_port']}/api/v1")
    client.ensure_schedule_versions()
    assert client._token()
    r = requests.get(f"http://127.0.0.1:{settings['adapter_port']}/ready", timeout=45)
    payload = r.json()
    if r.status_code == 503 and payload.get('profiles') == []:
        print('Stack is running; no IXBrowser accounts configured yet (expected on first setup).')
    else:
        r.raise_for_status()
    print(json.dumps(payload))
print('CHECK PASSED')

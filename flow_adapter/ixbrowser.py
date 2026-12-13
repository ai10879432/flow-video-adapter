from __future__ import annotations

from dataclasses import dataclass
import ipaddress
from typing import Any
from urllib.parse import urlsplit

import requests


class IXBrowserError(RuntimeError):
    pass


@dataclass(frozen=True)
class BrowserEndpoint:
    profile_id: int
    debugging_address: str
    ws: str | None = None


class IXBrowserClient:
    def __init__(self, base_url: str, timeout: float = 30.0) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout

    def _post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        response = requests.post(
            self.base_url + path,
            json=body or {},
            timeout=self.timeout,
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, dict):
            raise IXBrowserError(f"IXBrowser returned invalid JSON for {path}")
        return payload

    @staticmethod
    def _endpoint(data: dict[str, Any]) -> BrowserEndpoint:
        address = str(data.get("debugging_address") or "").strip()
        if not address:
            raise IXBrowserError("IXBrowser did not return a debugging address")
        return BrowserEndpoint(
            profile_id=int(data["profile_id"]),
            debugging_address=address,
            ws=(str(data["ws"]) if data.get("ws") else None),
        )

    def managed_opened(self, profile_id: int) -> BrowserEndpoint | None:
        payload = self._post("/api/v2/native-client-profile-opened-list")
        for item in payload.get("data") or []:
            if int(item.get("profile_id", 0)) == profile_id:
                return self._endpoint(item)
        return None

    def open(self, profile_id: int) -> BrowserEndpoint:
        current = self.managed_opened(profile_id)
        if current:
            return current
        payload = self._post(
            "/api/v2/profile-open",
            {
                "profile_id": profile_id,
                "args": ["--disable-extension-welcome-page"],
                "load_extensions": False,
                "load_profile_info_page": False,
                "cookies_backup": False,
            },
        )
        error = payload.get("error") or {}
        code = error.get("code", -1)
        if str(code) != "0":
            if str(code) == "111003":
                raise IXBrowserError(
                    f"IXBrowser profile {profile_id} is open outside the local API; "
                    "close it once, then let the Flow adapter reopen it"
                )
            raise IXBrowserError(
                f"IXBrowser profile {profile_id}: {error.get('message', 'open failed')} ({code})"
            )
        return self._endpoint(payload.get("data") or {})

    def close(self, profile_id: int) -> None:
        payload = self._post("/api/v2/profile-close", {"profile_id": profile_id})
        error = payload.get("error") or {}
        if int(error.get("code", -1)) != 0:
            raise IXBrowserError(f"IXBrowser profile {profile_id}: {error.get('message', 'close failed')}")


class HubstudioClient:
    """Local API client for Hubstudio fingerprint browser (default `http://127.0.0.1:6873`).

    Maps Flow Adapter's `profile_id` directly to Hubstudio's `containerCode` (环境 ID) and
    returns `BrowserEndpoint(profile_id, debugging_address, ws)` compatible with `IXBrowserClient`.
    """

    def __init__(
        self,
        base_url: str = "http://127.0.0.1:6873",
        *,
        app_id: str = "",
        private_key: str = "",
        local_api_key: str = "",
        headless: bool = False,
        cdp_hide: bool = False,
        timeout: float = 45.0,
    ) -> None:
        import threading

        self.base_url = (base_url or "http://127.0.0.1:6873").rstrip("/")
        self.app_id = (app_id or "").strip()
        self.private_key = (private_key or "").strip()
        self.local_api_key = (local_api_key or "").strip()
        self.headless = bool(headless)
        self.cdp_hide = bool(cdp_hide)
        self.timeout = timeout
        self._lock = threading.Lock()
        self._endpoints: dict[int, BrowserEndpoint] = {}

    @staticmethod
    def _is_cdp_alive(debugging_address: str) -> bool:
        if not debugging_address:
            return False
        sess = requests.Session()
        sess.trust_env = False
        try:
            resp = sess.get(f"http://{debugging_address}/json/version", timeout=1.5)
            return resp.status_code == 200
        except Exception:
            return False
        finally:
            sess.close()

    def _post(self, path: str, body: dict[str, Any] | None = None) -> dict[str, Any]:
        # Only send HTTP Basic upfront for short Connector keys; huge RSA PKCS#8 appSecrets
        # belong to HubStudio OpenAPI OAuth2 and should not be sent as unsolicited Basic headers.
        use_basic = bool(self.app_id and self.private_key and len(self.private_key) <= 256)
        auth = (self.app_id, self.private_key) if use_basic else None
        headers: dict[str, str] = {"Accept-Language": "zh-CN", "Content-Type": "application/json"}
        if self.local_api_key:
            headers["Authorization"] = self.local_api_key
        sess = requests.Session()
        sess.trust_env = False
        try:
            response = sess.post(
                self.base_url + path,
                headers=headers,
                json=body or {},
                auth=auth,
                timeout=self.timeout,
            )
            if response.status_code in {401, 403} and not use_basic and self.app_id and self.private_key:
                response = sess.post(
                    self.base_url + path,
                    headers=headers,
                    json=body or {},
                    auth=(self.app_id, self.private_key),
                    timeout=self.timeout,
                )
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise IXBrowserError(f"Hubstudio returned invalid JSON for {path}")
            return payload
        finally:
            sess.close()

    @staticmethod
    def _is_loopback_host(host: str) -> bool:
        clean = (host or "").strip().strip("[]")
        if not clean:
            return False
        if clean.lower() == "localhost":
            return True
        try:
            return ipaddress.ip_address(clean).is_loopback
        except ValueError:
            return False

    @staticmethod
    def _is_global_public_ip(host: str) -> bool:
        clean = (host or "").strip().strip("[]")
        if not clean:
            return False
        try:
            addr = ipaddress.ip_address(clean)
            return bool(addr.is_global and not addr.is_loopback and not addr.is_private)
        except ValueError:
            return False

    def _cdp_host(self) -> str:
        try:
            return (urlsplit(self.base_url).hostname or "127.0.0.1").strip() or "127.0.0.1"
        except ValueError:
            return "127.0.0.1"

    @classmethod
    def _parse_endpoint(
        cls,
        profile_id: int,
        data: dict[str, Any],
        *,
        cdp_host: str = "127.0.0.1",
    ) -> BrowserEndpoint:
        # Note: HubStudio's `data["ip"]` field carries the container's outbound proxy
        # public IP (e.g. `103.163.54.83`), NOT the local Chrome DevTools bind address!
        # Chrome's debuggingPort always listens on the HubStudio host (`127.0.0.1`).
        local_host = (cdp_host or "127.0.0.1").strip() or "127.0.0.1"
        raw_ip = str(data.get("ip") or "").strip()
        host = raw_ip if cls._is_loopback_host(raw_ip) else local_host

        port = data.get("debuggingPort") or data.get("debugPort")
        ws_raw = data.get("ws")
        ws_url: str | None = None
        selenium_addr = ""
        address = ""

        if isinstance(ws_raw, dict):
            ws_url = str(
                ws_raw.get("webSocketDebuggerUrl")
                or ws_raw.get("puppeteer")
                or ""
            ).strip() or None
            if ws_raw.get("selenium"):
                selenium_addr = str(ws_raw["selenium"]).strip()
        elif isinstance(ws_raw, str) and ws_raw.strip():
            ws_url = ws_raw.strip()

        if ws_url and "://" in ws_url:
            parts = urlsplit(ws_url)
            ws_host = parts.hostname or ""
            ws_port = parts.port
            if ws_host and cls._is_global_public_ip(ws_host) and ws_port:
                ws_url = f"{parts.scheme}://{local_host}:{ws_port}{parts.path}"
                if parts.query:
                    ws_url += f"?{parts.query}"

        if selenium_addr and ":" in selenium_addr:
            sel_host, sel_port = selenium_addr.rsplit(":", 1)
            if cls._is_global_public_ip(sel_host):
                selenium_addr = f"{local_host}:{sel_port}"

        if port:
            address = f"{host}:{int(port)}"
        elif selenium_addr:
            address = selenium_addr
        elif ws_url and "://" in ws_url:
            host_port = ws_url.split("://", 1)[1].split("/", 1)[0].strip()
            if ":" in host_port:
                address = host_port

        if not address:
            raise IXBrowserError(
                f"Hubstudio containerCode {profile_id} did not return debuggingPort in {data!r}"
            )
        return BrowserEndpoint(profile_id=int(profile_id), debugging_address=address, ws=ws_url)

    def managed_opened(self, profile_id: int) -> BrowserEndpoint | None:
        try:
            payload = self._post(
                "/api/v1/browser/all-browser-status",
                {"containerCodes": [str(profile_id)]},
            )
            if int(payload.get("code", -1)) != 0:
                return None
            data = payload.get("data")
            containers = (
                data.get("containers")
                if isinstance(data, dict)
                else (data if isinstance(data, list) else [])
            )
            for item in containers or []:
                if not isinstance(item, dict):
                    continue
                code_str = str(item.get("containerCode") or "")
                status_val = item.get("status")
                # In Hubstudio status=0 means open/running when debuggingPort is present
                if code_str == str(profile_id) and (
                    item.get("debuggingPort") or item.get("debugPort")
                ) and status_val in (0, "0", "open", "running", True, None):
                    return self._parse_endpoint(profile_id, item, cdp_host=self._cdp_host())
        except Exception:
            return None
        return None

    def open(self, profile_id: int) -> BrowserEndpoint:
        pid = int(profile_id)
        with self._lock:
            cached = self._endpoints.get(pid)
        if cached is not None and self._is_cdp_alive(cached.debugging_address):
            return cached
        start_body: dict[str, Any] = {
            "containerCode": str(pid),
            "isHeadless": self.headless,
            "isWebDriverReadOnlyMode": False,
            "args": ["--disable-extension-welcome-page"],
        }
        if self.cdp_hide:
            start_body["cdpHide"] = True
        payload = self._post("/api/v1/browser/start", start_body)
        code = payload.get("code", -1)
        if str(code) != "0":
            msg = payload.get("msg") or payload.get("message") or "start failed"
            raise IXBrowserError(f"Hubstudio containerCode {pid}: {msg} (code={code})")
        ep = self._parse_endpoint(pid, payload.get("data") or {}, cdp_host=self._cdp_host())
        with self._lock:
            self._endpoints[pid] = ep
        return ep

    def close(self, profile_id: int) -> None:
        pid = int(profile_id)
        with self._lock:
            self._endpoints.pop(pid, None)
        payload = self._post(
            "/api/v1/browser/stop",
            {"containerCode": str(pid)},
        )
        code = payload.get("code", -1)
        if str(code) != "0":
            msg = payload.get("msg") or payload.get("message") or "stop failed"
            raise IXBrowserError(f"Hubstudio containerCode {pid}: {msg} (code={code})")


def create_browser_client(
    api_url: str,
    *,
    provider: str = "ixbrowser",
    hubstudio_app_id: str = "",
    hubstudio_private_key: str = "",
    hubstudio_api_key: str = "",
    hubstudio_headless: bool = False,
    hubstudio_cdp_hide: bool = False,
) -> IXBrowserClient | HubstudioClient:
    clean_provider = (provider or "").strip().lower()
    if clean_provider == "hubstudio" or (not clean_provider and ":6873" in (api_url or "")):
        return HubstudioClient(
            api_url or "http://127.0.0.1:6873",
            app_id=hubstudio_app_id,
            private_key=hubstudio_private_key,
            local_api_key=hubstudio_api_key,
            headless=hubstudio_headless,
            cdp_hide=hubstudio_cdp_hide,
        )
    return IXBrowserClient(api_url or "http://127.0.0.1:53200")

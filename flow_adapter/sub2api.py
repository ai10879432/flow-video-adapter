from __future__ import annotations

import time
import os
import threading
from pathlib import Path

import requests


def default_env_path() -> Path:
    """Resolve deployment credentials without depending on one machine's drive."""
    configured = os.getenv("FLOW_SUB2API_ENV")
    if configured:
        return Path(configured).expanduser().resolve()
    root = Path(__file__).resolve().parents[1]
    local = root / "data" / "sub2api.env"
    return local if local.is_file() else root.parent / "sub2api" / "app.env"


class Sub2APIClient:
    """Small local admin client used only to mirror quota exhaustion in the UI."""

    def __init__(self, env_path: Path | None = None, base_url: str | None = None) -> None:
        self.env_path = env_path if env_path is not None else default_env_path()
        self.base_url = (base_url or os.getenv("FLOW_SUB2API_BASE_URL", "http://127.0.0.1:18080/api/v1")).rstrip("/")
        self._token_value: str | None = None
        self._token_expires_at = 0.0
        self._token_lock = threading.Lock()
        self._keys_cache: dict[str, tuple[str, float]] = {}
        self._keys_cache_lock = threading.Lock()

    def _credentials(self) -> tuple[str, str]:
        values: dict[str, str] = {}
        for raw in self.env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
        return values["ADMIN_EMAIL"], values["ADMIN_PASSWORD"]

    def _environment(self) -> dict[str, str]:
        values: dict[str, str] = {}
        for raw in self.env_path.read_text(encoding="utf-8").splitlines():
            line = raw.strip()
            if not line or line.startswith("#") or "=" not in line:
                continue
            key, value = line.split("=", 1)
            values[key.strip()] = value.strip().strip('"').strip("'")
        return values

    def _set_managed_quota_used(self, account_id: int, used: int) -> None:
        import psycopg

        env = self._environment()
        with psycopg.connect(
            host=env["DATABASE_HOST"],
            port=int(env.get("DATABASE_PORT", "5432")),
            user=env["DATABASE_USER"],
            password=env["DATABASE_PASSWORD"],
            dbname=env["DATABASE_DBNAME"],
            connect_timeout=10,
        ) as connection:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    UPDATE accounts
                    SET extra = jsonb_set(
                        COALESCE(extra, '{}'::jsonb),
                        '{quota_used}',
                        to_jsonb(CAST(%s AS numeric)),
                        true
                    ), updated_at = NOW()
                    WHERE id = %s
                    RETURNING id
                    """,
                    (used, account_id),
                )
                if cursor.fetchone() is None:
                    raise RuntimeError(f"Sub2API account {account_id} was not found")

    def _token(self) -> str:
        with self._token_lock:
            if self._token_value and time.monotonic() < self._token_expires_at:
                return self._token_value
            email, password = self._credentials()
            response = requests.post(
                self.base_url + "/auth/login",
                json={"email": email, "password": password},
                timeout=15,
            )
            response.raise_for_status()
            payload = response.json()
            data = payload.get("data", payload)
            token = str(data["access_token"])
            self._token_value = token
            self._token_expires_at = time.monotonic() + 300
            return token

    def set_quota(self, account_id: int, total: int, used: int) -> None:
        token = self._token()
        current = requests.get(
            f"{self.base_url}/admin/accounts/{account_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        current.raise_for_status()
        payload = current.json()
        account = payload.get("data", payload)
        extra = dict(account.get("extra") or {})
        total = int(total)
        used = max(0, min(total, int(used)))
        extra.update(
            {
                "quota_limit": total,
                "flow_quota_snapshot": {
                    "total": total,
                    "used": used,
                    "remaining": total - used,
                    "usage_percent": round((used / total) * 100, 2) if total else 100.0,
                    "source": "flow_rpc",
                    "updated_at": int(time.time()),
                },
            }
        )
        # Sub2API intentionally protects quota_used from ordinary account edits.
        # Set that single managed JSONB field directly, then use the normal admin
        # update below so its scheduler cache/outbox sees the new value.
        self._set_managed_quota_used(account_id, used)
        response = requests.put(
            f"{self.base_url}/admin/accounts/{account_id}",
            json={"extra": extra},
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        response.raise_for_status()

    def set_exhausted(self, account_id: int, total: int = 1050) -> None:
        self.set_quota(account_id, total, total)

    def set_schedulable(self, account_id: int, schedulable: bool) -> None:
        token = self._token()
        response = requests.post(
            f"{self.base_url}/admin/accounts/{account_id}/schedulable",
            json={"schedulable": bool(schedulable)},
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        response.raise_for_status()

    def get_schedulable(self, account_id: int) -> bool:
        return self.get_schedule_state(account_id)["schedulable"]

    def get_schedule_state(self, account_id: int) -> dict:
        token = self._token()
        response = requests.get(
            f"{self.base_url}/admin/accounts/{account_id}",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        account = payload.get("data", payload)
        with self._database() as connection:
            with connection.cursor() as cursor:
                cursor.execute("SELECT version FROM flow_adapter_schedule_versions WHERE account_id = %s", (account_id,))
                row = cursor.fetchone()
        return {"schedulable": bool(account.get("schedulable", False)),
                "revision": int(row[0]) if row else 0}

    def _database(self):
        import psycopg
        env = self._environment()
        return psycopg.connect(host=env["DATABASE_HOST"], port=int(env.get("DATABASE_PORT", "5432")),
                               user=env["DATABASE_USER"], password=env["DATABASE_PASSWORD"],
                               dbname=env["DATABASE_DBNAME"], connect_timeout=10)

    def ensure_schedule_versions(self) -> None:
        """Track actual switch toggles without false bumps from quota/extra PUTs."""
        with self._database() as connection:
            with connection.cursor() as cursor:
                cursor.execute("""
                    CREATE TABLE IF NOT EXISTS flow_adapter_schedule_versions (
                        account_id bigint PRIMARY KEY REFERENCES accounts(id) ON DELETE CASCADE,
                        version bigint NOT NULL DEFAULT 0
                    );
                    CREATE OR REPLACE FUNCTION flow_adapter_schedule_changed() RETURNS trigger
                    LANGUAGE plpgsql AS $$ BEGIN
                        INSERT INTO flow_adapter_schedule_versions(account_id, version) VALUES (NEW.id, 1)
                        ON CONFLICT (account_id) DO UPDATE
                        SET version = flow_adapter_schedule_versions.version + 1;
                        RETURN NEW;
                    END $$;
                    DROP TRIGGER IF EXISTS flow_adapter_schedule_changed ON accounts;
                    CREATE TRIGGER flow_adapter_schedule_changed AFTER UPDATE OF schedulable ON accounts
                    FOR EACH ROW WHEN (OLD.schedulable IS DISTINCT FROM NEW.schedulable)
                    EXECUTE FUNCTION flow_adapter_schedule_changed();
                """)

    def key_by_name(self, name: str) -> str | None:
        """Return an active API key by its administrator-visible name.

        The adapter deliberately does not persist the universal key. Reading it
        from Sub2API keeps key rotation effective without a client/config edit.
        Results are cached briefly to avoid an admin API call per request.
        """
        now = time.monotonic()
        with self._keys_cache_lock:
            cached = self._keys_cache.get(name)
            if cached and now < cached[1]:
                return cached[0]
        token = self._token()
        response = requests.get(
            f"{self.base_url}/keys",
            headers={"Authorization": f"Bearer {token}"},
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        data = payload.get("data", payload)
        items = data.get("items", []) if isinstance(data, dict) else []
        value = next(
            (
                str(item.get("key"))
                for item in items
                if isinstance(item, dict)
                and item.get("name") == name
                and item.get("status", "active") == "active"
                and item.get("key")
            ),
            None,
        )
        with self._keys_cache_lock:
            if value:
                self._keys_cache[name] = (value, now + 60)
            else:
                self._keys_cache.pop(name, None)
        return value

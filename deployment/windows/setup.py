"""Initialize a fresh deployment, never copy a production database or secrets."""
import argparse
import getpass
import json
import secrets
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]


def configure(email=None, password=None, offset=0):
    data = ROOT / "data"
    data.mkdir(exist_ok=True)
    path = data / "deployment.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    email = email or input("Sub2API admin email: ").strip()
    password = password or getpass.getpass("New Sub2API admin password (12+ characters): ")
    if not email or len(password) < 12 or any(c in email + password for c in "\r\n"):
        raise ValueError("Use an email and a password of at least 12 characters, without newlines")
    settings = dict(db_port=15432 + offset, redis_port=16379 + offset,
                    sub2api_port=18080 + offset, adapter_port=18110 + offset)
    values = dict(AUTO_SETUP="true", DATA_DIR=str(data / "sub2api"),
                  SERVER_HOST="127.0.0.1", SERVER_PORT=str(settings['sub2api_port']), SERVER_MODE="release",
                  DATABASE_HOST="127.0.0.1", DATABASE_PORT=str(settings['db_port']), DATABASE_USER="sub2api",
                  DATABASE_PASSWORD=secrets.token_hex(24), DATABASE_DBNAME="sub2api", DATABASE_SSLMODE="disable",
                  REDIS_HOST="127.0.0.1", REDIS_PORT=str(settings['redis_port']), REDIS_USERNAME="",
                  REDIS_PASSWORD=secrets.token_hex(24), REDIS_DB="0", REDIS_ENABLE_TLS="false",
                  ADMIN_EMAIL=email, ADMIN_PASSWORD=password, JWT_SECRET=secrets.token_hex(32), JWT_EXPIRE_HOUR="24",
                  TOTP_ENCRYPTION_KEY=secrets.token_hex(32), TZ="Asia/Shanghai",
                  ZONEINFO=str(ROOT / "services/sub2api/zoneinfo.zip"))
    for directory in (data / "sub2api", data / "postgres", data / "redis", ROOT / "logs"):
        directory.mkdir(parents=True, exist_ok=True)
    (data / "sub2api.env").write_text("".join(f"{k}={v}\n" for k, v in values.items()), encoding="utf-8")
    (data / "redis.conf").write_text(
        f"bind 127.0.0.1\nport {settings['redis_port']}\nprotected-mode yes\nrequirepass {values['REDIS_PASSWORD']}\nappendonly yes\n",
        encoding="ascii")
    config_path = data / "adapter.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config.update(host="127.0.0.1", port=settings["adapter_port"])
    config_path.write_text(json.dumps(config, indent=2, ensure_ascii=False), encoding="utf-8")
    path.write_text(json.dumps(settings, indent=2), encoding="utf-8")
    print("Configuration created. Credentials are in data/sub2api.env.")
    return settings


if __name__ == "__main__":
    configure()

"""ClickHouse connection shared by the db scripts. Settings come from dashboard/.env or the environment."""
import os
from pathlib import Path

ENV = Path(__file__).resolve().parents[1] / ".env"


def _load_env():
    if ENV.exists():
        for line in ENV.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#") and "=" in line:
                k, v = line.split("=", 1)
                os.environ.setdefault(k.strip(), v.strip())


def database():
    _load_env()
    return os.environ.get("CLICKHOUSE_DATABASE", "nemcast")


def connect(db=None):
    import clickhouse_connect
    _load_env()
    return clickhouse_connect.get_client(
        host=os.environ.get("CLICKHOUSE_HOST", "localhost"),
        port=int(os.environ.get("CLICKHOUSE_PORT", "8124")),
        username=os.environ.get("CLICKHOUSE_USER", "nemcast"),
        password=os.environ.get("CLICKHOUSE_PASSWORD", ""),
        database=db or "default",
        secure=os.environ.get("CLICKHOUSE_SECURE", "0") == "1",
        send_receive_timeout=1800,
    )

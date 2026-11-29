import os
import psycopg2
from psycopg2.extras import RealDictCursor

_pools = {}


def _get_env(*keys: str, default: str | None = None) -> str:
    for key in keys:
        val = os.environ.get(key)
        if val:
            return val
    if default is not None:
        return default
    raise KeyError(f"Missing required environment variable; tried: {', '.join(keys)}")


def get_connection(db_name: str = "db_commerce"):
    """
    Reutiliza la conexión TCP a PostgreSQL en warm starts de AWS Lambda.
    """
    global _pools
    conn = _pools.get(db_name)
    if conn is not None and not conn.closed:
        try:
            if conn.status != psycopg2.extensions.STATUS_READY:
                conn.rollback()
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
            return conn
        except Exception:
            _pools.pop(db_name, None)
            try:
                conn.close()
            except Exception:
                pass

    host = _get_env(
        "RDS_PROXY_PG_HOST",
        "PG_HOST",
        "DB_COMMERCE_USER_HOST",
        "RDS_PROXY_HOST",
        "DB_HOST",
    )
    port = int(_get_env("PG_PORT", "DB_COMMERCE_USER_PORT", default="5432"))
    user = _get_env("PG_USER", "DB_COMMERCE_USER_NAME", "DB_USER")
    password = _get_env(
        "PG_PASSWORD",
        "DB_COMMERCE_USER_PASSWORD",
        "DB_COMMERCE_USER_PASSWOD",
        "DB_PASSWORD",
    )

    conn = psycopg2.connect(
        host=host,
        port=port,
        user=user,
        password=password,
        dbname=db_name,
        cursor_factory=RealDictCursor,
        connect_timeout=5,
    )
    conn.autocommit = False
    _pools[db_name] = conn
    return conn
